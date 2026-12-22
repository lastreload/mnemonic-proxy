# Author: Maurizio Verde — LastReload
"""Nucleo del proxy "contesto virtuale": catena di hash, archivio, masking a pacchetti, segmenti, recall.

Niente HTTP qui: il server (server.py) e il rigioco a secco (replay_dry.py) usano lo stesso codice.

Idee chiave
- La verità è la storia che manda il client. Ogni messaggio ha un hash a catena h_i = H(h_{i-1} || canon(m_i)),
  quindi h_i identifica "questo messaggio in questa posizione dopo questa storia".
- Le decisioni (maschera di un'uscita tool, segmento, eventi interni di recall) sono chiavate da h_i: una volta
  prese si riapplicano identiche a ogni richiesta successiva -> prompt fisico stabile -> la cache a prefisso di
  Strata riusa tutto. Se il client modifica un messaggio vecchio, gli h_i successivi cambiano e le decisioni
  dopo quel punto semplicemente non valgono più (ramo nuovo).
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid

from .lang import IMAGE_NOTE_EN, IMAGE_NOTE_IT, LANG_KEY, CUSTOM_INPUT_DESC_EN, CUSTOM_INPUT_DESC_IT, norm as \
    norm_lang, outcome_text
from .paging import (AUTO_HEAD, AUTO_HEAD_EN, AUTO_HEADS, LEGACY_TOOLS_NAME, TOOLS_NAME, ToolPager, is_tools_result,
                     query_terms, promote_loaded_schemas, tool_desc, tool_name, typed_receipt)
from .render import (def_text, image_source, message_piece, prompt_head, redact_images, render_pieces,
                     template_kwargs, text_runs, volatile_pictures)
from .nativetools import Gate as NativeSplitGate, canonical_tools
from .savedstate import state_available
from .toolheads import EVENT as TOOL_HEADS_EVENT, fingerprint as tools_fingerprint, payload as tool_heads_payload
from .window import find_guard, notes_source, labeled_chat
from .tooldefs import ToolShortener
from . import twin as twinp


class TwinRefused(twinp.Refused):
    """Alias of :class:`ctxproxy.twin.Refused`, re-exported where the rest of the proxy expects it."""


# A proxy-authored internal message whose text the proxy has ALREADY rendered for the physical prompt
# (a recall result, a loaded tool definition, a constant notice). Trust belongs to this tag, never to a
# role: the window's own receipts quote the model's call arguments and must be encoded like any raw text.
TWIN_RENDERED = "_twin_rendered"

# Fixed v1 ingestion ceilings, independent of user-configurable rendering budgets.
TWIN_MARKS_PER_MESSAGE = 64
TWIN_MARKS_PER_SCAN = 512
TWIN_MARK_MAX_CHARS = twinp.MARK_MAX_CHARS
_TWIN_MARK_OPEN = re.compile(r"<\|[ \t]{0,8192}((?a:pin|fact|drop|failed))(?=[ \t]|\|>)", re.I)

# Nomi degli strumenti del proxy (0.2.0: neutri rispetto al motore). Le conversazioni nate prima della 0.2.0 tengono i
# nomi vecchi (strata_recall / strata_tools): il nome entra nel prefisso stabile del prompt (elenco strumenti e
# segnaposti) e cambiarlo invaliderebbe cache e salvataggi. Le chiamate con il nome nuovo o con quello vecchio sono
# sempre risolte dal proxy (alias in ingresso), salvo che il client dichiari lui uno strumento con quel nome.
RECALL_NAME = "recall"
LEGACY_RECALL_NAME = "strata_recall"
RECALL_ALTERNATES = ("history_recall", "archive_recall", "ctx_recall")
TOOLS_ALTERNATES = ("load_tools", "tool_catalog", "ctx_tools")
NAMES_KEY = "tool_names:"       # kv: nomi scelti per conversazione (json {"recall": ..., "tools": ...})
PLACEHOLDER = "[uscita strumento omessa: {n} token \u2014 recall:{rid}]"   # formato vecchio (solo riconoscimento)
THINK_PLACEHOLDER = "[ragionamento omesso: {n} token \u2014 recall:{rid}]"
# Segnaposto con provenienza (NEXT.md punto 10, GPT-ANSWER3): solo nei RISULTATI degli strumenti (il modello li legge
# ma non li scrive), con chiamata/file di origine, inizio vero dell'uscita e istruzione esplicita.
OUT_PLACEHOLDER = ("[gestore del contesto: uscita di {origin} nascosta per spazio ({n} token). Inizio: \u00ab{head}\u00bb. "
                   "Testo esatto: {rn} id={rid}. Per lo stato ATTUALE rileggi il file o riesegui il comando.]")
OUT_PREFIX = "[gestore del contesto: uscita di "
# Ricevuta tipizzata (card t_redacted, ricerca §5 e §19; delimitatore fuori vocabolario come da RICERCA-3): al posto
# dell'«Inizio» una ricevuta secondo il tipo (scrittura/modifica, shell ok/errore, test, lettura). Solo nel RISULTATO
# dello strumento. Il delimitatore ⟪ctx-archive …⟫ non compare nel codice vero: la guardia in uscita (server.py) blocca
# le chiamate con effetti che lo contengono.
RECEIPT_OPEN = "\u27eactx-archive"
OUT_RECEIPT = ("\u27eactx-archive id={rid} \u00b7 uscita di {origin} \u00b7 questo agente \u00b7 nascosta per spazio "
               "({n} token)\u27eb Ricevuta: {receipt}. Testo esatto: {rn} id={rid}. Per lo stato ATTUALE "
               "rileggi il file o riesegui il comando.")
DROP_NOTE = ("\n\n[gestore del contesto: scambio \u00abusa e getta\u00bb concluso e nascosto ({n} token). Effetti: {fx}. "
             "Testo completo: {rn} id={rid}.]")
PIN_HEAD = "[strata-context: punti fermi]"
NOTES_MARK = "[strata-context: richiesta note di passaggio]"
# 0.3.22: ricevute estese, scelte alla prima richiesta e ricordate come la lingua (Manager.receipt_detail)
RECEIPTS_KEY = "receipts:"
SEG_MARK = "[strata-context: segmento {seg}]"
# 0.3.1: English texts for new conversations (prompt_language, see lang.py). The Italian ones above stay verbatim
# for conversations born before 0.3.1 (byte-identical prefix). Recognition always accepts both.
PLACEHOLDER_EN = "[tool output omitted: {n} tokens \u2014 recall:{rid}]"   # recognition only
THINK_PLACEHOLDER_EN = "[reasoning omitted: {n} tokens \u2014 recall:{rid}]"
OUT_PLACEHOLDER_EN = ("[context manager: output of {origin} hidden to save space ({n} tokens). Start: \u00ab{head}\u00bb. "
                      "Exact text: {rn} id={rid}. For the CURRENT state re-read the file or re-run the command.]")
OUT_PREFIX_EN = "[context manager: output of "
OUT_PREFIXES = (OUT_PREFIX, OUT_PREFIX_EN)
OUT_RECEIPT_EN = ("\u27eactx-archive id={rid} \u00b7 output of {origin} \u00b7 this agent \u00b7 hidden to save space "
                  "({n} tokens)\u27eb Receipt: {receipt}. Exact text: {rn} id={rid}. For the CURRENT state "
                  "re-read the file or re-run the command.")
DROP_NOTE_EN = ("\n\n[context manager: \u00abdisposable\u00bb exchange finished and hidden ({n} tokens). Effects: {fx}. "
                "Full text: {rn} id={rid}.]")
PIN_HEAD_EN = "[strata-context: pinned points]"
PIN_HEADS = (PIN_HEAD, PIN_HEAD_EN)
NOTES_MARK_EN = "[strata-context: handoff notes request]"
NOTES_MARKS = (NOTES_MARK, NOTES_MARK_EN)
SEG_MARK_EN = "[strata-context: segment {seg}]"
OMITTED_PREFIXES = ("[uscita strumento omessa:", "[tool output omitted:")
THINK_OMITTED_PREFIXES = ("[ragionamento omesso:", "[reasoning omitted:")


def is_notes_request(text) -> bool:
    """Request for handoff notes (either language)."""
    return isinstance(text, str) and text.startswith(NOTES_MARKS)


def is_placeholder(text) -> bool:
    """Tool result already replaced by the proxy (placeholder or receipt, either language, any version)."""
    return isinstance(text, str) and (text.startswith(OMITTED_PREFIXES) or any(p in text for p in OUT_PREFIXES)
                                      or RECEIPT_OPEN in text)


def recall_tool_def(name: str = RECALL_NAME, lang: str = "it") -> dict:
    """Definizione dello strumento di recall col nome della conversazione (funzione pura del nome e della lingua).
    Conversazioni nate prima della 0.2.0 (nome strata_recall): testo italiano di allora, byte per byte (prefisso
    invariato); nomi nuovi: testo inglese (fino alla 0.3.0 con l'avviso che risultati e ricevute possono essere in
    italiano; dalla 0.3.1, lang="en", senza avviso: risultati e ricevute sono in inglese)."""
    if name != LEGACY_RECALL_NAME:
        return {"type": "function", "function": {
            "name": name,
            "description": (
                "Retrieve the ORIGINAL, exact text of a tool output or message that the context manager removed "
                "from the prompt to save space. Use `id` when you see '" + name + " id=<id>' or an id in the "
                "archive index; use `query` to search (words, path, function name, error message) across "
                "everything archived; use `path` for the history of operations on a file (reads, writes, edits, "
                "with outcome and id). Runs on the server and is cheap: use it instead of guessing or re-running "
                "commands." + (" Results and receipts may be in Italian." if lang == "it" else "")),
            "parameters": {"type": "object", "properties": {
                "id": {"type": "string", "description": "id of the archived block, e.g. r1a2b3c4d5e6"},
                "query": {"type": "string", "description": "text to search in the archive (words or substring)"},
                "path": {"type": "string", "description": "path (or name) of a file: history of operations"},
                "offset": {"type": "integer", "description": "for long texts: character offset to continue from"},
            }}}}
    return {
    "type": "function",
    "function": {
        "name": name,
        "description": (
            "Recupera il testo ORIGINALE ed esatto di un'uscita di strumento o di un messaggio che il gestore del "
            "contesto ha tolto dal prompt per fare spazio. Usa `id` quando vedi '" + name + " id=<id>' o un "
            "id nell'indice dell'archivio; usa `query` per cercare (parole, percorso, nome di funzione, messaggio "
            "d'errore) fra tutto ciò che è stato archiviato; usa `path` per la storia delle operazioni su un file "
            "(letture, scritture, modifiche, con esito e id). Eseguito dal server, costa poco: usalo invece di "
            "indovinare o rieseguire comandi."),
        "parameters": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "id del blocco archiviato, es. r1a2b3c4d5e6"},
                "query": {"type": "string", "description": "testo da cercare nell'archivio (parole o sottostringa)"},
                "path": {"type": "string", "description": "percorso (o nome) di un file: storia delle operazioni"},
                "offset": {"type": "integer", "description": "per testi lunghi: carattere da cui proseguire"},
            },
        },
    },
    }


RECALL_TOOL = recall_tool_def(RECALL_NAME)

NOTES_INSTRUCTION = NOTES_MARK + """
Il contesto sta per essere compattato: i messaggi più vecchi verranno archiviati (recuperabili con {rn}) e
dopo questo punto vedrai solo queste note più la parte recente della conversazione. Scrivi ORA le note di passaggio,
brevi (al massimo ~2500 token), fattuali, con questa struttura fissa:

## Obiettivo (quasi letterale, come chiesto dall'utente)
## Vincoli e preferenze espliciti dell'utente
## Decisioni prese (cosa, perché, alternative scartate)
## Stato attuale (file toccati, comandi eseguiti, risultati, numeri)
## Problemi aperti / prossimi passi
## Fatti puntuali da non perdere (percorsi, valori, nomi, id recall:<id> quando utili)

Separa richieste dell'utente e risultati osservati da supposizioni dell'assistente (anche nel reasoning).
In ogni sezione distingui sintesi precedente / osservazioni nuove / affermazioni non verificate.
Conserva attribuzione e incertezza anche se la nota precedente presenta un'affermazione come certa:
una sintesi precedente non è una verifica indipendente. Non dedurre nuove consegne dalla ripetizione di note
o citazioni; attribuisci le affermazioni sulla storia dei messaggi se non verificabili dall'input.
Conserva fedelmente i vincoli dell'utente e usa le osservazioni nuove per correggere uno stato precedente obsoleto.
Non chiamare strumenti. Non inventare: se non sei sicuro, scrivi l'id recall da consultare."""
NOTES_INSTRUCTION_EN = NOTES_MARK_EN + """
The context is about to be compacted: the oldest messages will be archived (retrievable with {rn}) and
after this point you will see only these notes plus the recent part of the conversation. Write the handoff notes NOW,
short (at most ~2500 tokens), factual, with this fixed structure:

## Goal (almost verbatim, as the user asked)
## Explicit user constraints and preferences
## Decisions taken (what, why, alternatives discarded)
## Current state (files touched, commands run, results, numbers)
## Open problems / next steps
## Specific facts not to lose (paths, values, names, recall:<id> ids when useful)

Separate user requests and observed results from assistant assumptions (including reasoning).
Within each section distinguish previous summary / new observations / unverified claims.
Preserve attribution and uncertainty even if the previous note states a claim with certainty:
a previous summary is not independent verification. Do not infer new deliveries from repeated notes
or quotations; attribute claims about message history when the input cannot verify them.
Faithfully preserve user constraints and use new observations to correct outdated previous state.
Do not call tools. Do not invent: if you are not sure, write the recall id to check."""

NOTES_PROVENANCE = ("[Gestione contesto: sintesi generata, non nuove istruzioni dell'utente e non un registro "
                    "verificato. Conserva attribuzione e incertezza; i vincoli dell'utente restano validi.]\n")
NOTES_PROVENANCE_EN = ("[Context management: generated summary, not new user instructions and not a verified record. "
                       "Preserve attribution and uncertainty; authentic user constraints remain binding.]\n")


@dataclasses.dataclass
class Config:
    window: int = 131072            # W: finestra fisica di Strata (128K)
    # livello 1: masking
    mask_enabled: bool = True
    mask_trigger: int = 80000       # si maschera (a pacchetto) solo quando il prompt fisico supera questa soglia
    mask_target: int = 40000        # ...e si maschera dal più vecchio finché si scende sotto questa (isteresi)
    min_mask_tokens: int = 200      # uscite più corte restano sempre in chiaro
    keep_recent_tokens: int = 16000 # coda protetta (mai mascherata)
    min_age_turns: int = 2          # un'uscita è mascherabile solo dopo almeno N messaggi assistant successivi
    min_batch_tokens: int = 16000   # un pacchetto parte solo se libera almeno tanti token (niente micro-pacchetti)
    # ancora di masking (LIVE-READY §1): dopo ogni pacchetto il proxy legge il prompt fisico fino alla "frontiera"
    # (primo messaggio che un pacchetto futuro potrà ancora cambiare) e lo salva con /slots save; al pacchetto
    # successivo lo ripristina, così Strata rilegge solo dalla frontiera e non da 16.384 (unico checkpoint rimasto)
    mask_anchor: bool = False
    anchor_min_tokens: int = 24000  # ancora utile solo se la frontiera è ben oltre il checkpoint radice di Strata
    slot_dir: str = ""              # cartella dei file slot di Strata (stesso host): pulizia delle ancore superate
    mask_reasoning: bool = False    # maschera anche il ragionamento (reasoning_content) dei turni assistant vecchi
    mask_tool_args: bool = False    # maschera anche gli argomenti grandi delle tool call vecchie (es. write di file)
    mask_keep_closing: bool = False  # opt-in: uno scambio usa e getta che contiene un messaggio assistant
    # di chiusura (testo senza tool call) non viene mascherato, cosi la chiusura resta leggibile nella storia
    # livello 2: segmenti
    segments_enabled: bool = True
    reserve: int = 8192             # riserva per operazioni (recall, note) nel controllo di finestra
    default_response: int = 16384   # se la richiesta non dichiara max_tokens
    response_floor: int = 0         # risposta minima assunta nel controllo di finestra (rigiochi con max_tokens piccolo)
    data_dir: str = ""              # se impostato e slot_save: salva qui il prompt fisico di A (per il consulto)
    tail_max: int = 24000           # coda tenuta in B (token stimati)
    notes_max_tokens: int = 8192
    notes_verbatim_tokens: int = 0  # opt-in: ask handoff notes to quote explicit user rules literally
    auto_pins: bool = False        # opt-in: retain conservative user-rule candidates within pins_max_tokens
    index_max_tokens: int = 2000
    keep_first_user: bool = True
    slot_save: bool = False         # SAVE di A via /slots/0?action=save prima dello switch
    seal_experimental: bool = False # "trucco del sigillo" (CLAUDE-ANSWER2 §1.2-a) prima del SAVE
    # recall
    inject_recall: bool = True
    recall_max_chars: int = 24000
    recall_max_tokens: int = 6000   # tetto in TOKEN per risultato recall (il limite in caratteri non basta)
    max_recall_rounds: int = 4
    # nomi degli strumenti del proxy per le conversazioni NUOVE (quelle nate prima della 0.2.0 tengono strata_recall /
    # strata_tools); se il client dichiara già uno strumento con lo stesso nome se ne usa uno alternativo
    recall_tool_name: str = RECALL_NAME
    tools_tool_name: str = TOOLS_NAME
    # recall strutturato (recall2.py, RECALL-RESULT.md): tutto spento di serie
    recall_struct: bool = False     # passaggi, intestazioni con collegamenti, mode timeline/first/tree..., filtri
    recall_multi: bool = False      # queries: [...] in una sola chiamata (fusione per rango)
    recall_flex: bool = False       # indice normalizzato (identificatori spezzati, radice leggera it/en)
    recall_struct_max_tokens: int = 3500  # tetto in token del risultato strutturato
    # selettore a sotto-blocco foglia (leafsel.py): con id o query su un'uscita strutturata (yaml, toml,
    # xml, json, tabelle) consegna solo le righe-chiave degli antenati + i blocchi foglia scelti dalla query e/o
    # dall'ultima domanda dell'utente, verbatim, con '⋮' e la riga per leggere tutto (offset). Parse incerto, offset
    # esplicito, path o mode -> comportamento di serie. Spento di serie.
    recall_leaf_select: bool = False
    # answerfix.py: rimedi allo stop prematuro della risposta dopo un recall. Spenti di serie.
    answer_thinking_after_recall: bool = False  # T: thinking acceso quando la richiesta termina con un recall
    answer_thinking_budget: int = 512           # T: tetto reasoning_budget_tokens (0 = senza tetto)
    truncation_guard: bool = False              # K: risposta corta che finisce a metà di un token del recall
    truncation_guard_max_tokens: int = 16       # K: solo risposte fino a questi token
    truncation_guard_budget: int = 512          # K: tetto di ragionamento della rigiocata (0 = senza tetto)
    answer_thinking_strip: bool = True          # T/K: il ragionamento non torna al client
    # definizioni strumenti accorciate (tooldefs.py, TOOLDEFS-RESULT.md): 0 = spento (default). Testi deterministici
    # e stabili fra richieste; strumenti in tooldefs_keep mai toccati (recall è del proxy: già corto)
    tooldefs_desc_max: int = 0      # caratteri massimi della description di uno strumento
    tooldefs_param_max: int = 0     # caratteri massimi della description di ogni parametro (anche annidati)
    tooldefs_keep: tuple = (RECALL_NAME, LEGACY_RECALL_NAME, "read", "bash", "edit", "write", "grep", "find", "ls")  # usati sempre, corti
    # strumenti su richiesta (card t_redacted, paging.py): nel prompt solo tools_core + recall + tools;
    # gli altri si caricano con lo strumento tools (definizione nel risultato, in coda: il prefisso non cambia)
    tools_paging: bool = False
    # Modo di compatibilità OPT-IN per i motori la cui grammatica/parser nativi delle chiamate enumerano SOLO
    # l'array `tools` (llama.cpp b11723: misurato, issue #90). Con tools_paging acceso, gli schemi COMPLETI degli
    # strumenti già caricati nel prompt fisico vengono aggiunti in coda all'array `tools`, così la chiamata nativa
    # a uno strumento caricato è ammessa dalla grammatica. Costo: il blocco <tools> sta in TESTA al prompt, quindi
    # ogni nuovo caricamento invalida il prefisso cacheato (vedi IMPACT.md). Nessun autodetect: il percorso Strata
    # non ne ha bisogno e resta quello di serie.
    tools_paging_native_schemas: bool = False
    # Variante che NON invalida il prefisso (issue #90, prova nativa in workspaces/mp-issue90-cache-native):
    # il catalogo visibile va in `chat_template_kwargs.tools` in forma canonica (il template lo rende con
    # precedenza su `tools`, common/chat.cpp:894-902) e l'array `tools` porta catalogo + schemi caricati, cioè
    # SOLO grammatica e parser. Il prompt reso resta identico byte per byte, quindi il prefisso cacheato non si
    # invalida a ogni caricamento. Opt-in e con gate: motore llama.cpp, /props con build_info, template con i
    # marcatori dell'handler dedicato (nativetools.qualify). Gate non superato = comportamento di serie, con
    # diagnostica esplicita: nessun ritorno silenzioso alla promozione costosa.
    tools_paging_native_split: bool = False
    # Stringa attesa dentro `build_info` del motore per accendere la separazione: di serie la REVISIONE
    # misurata (llama.cpp 31288c9c6, build 11723), perché grammatica e parser sono stati qualificati su quella
    # sorgente, non su «un llama.cpp qualunque». Vuota = nessun pin (l'operatore si assume la verifica); un
    # altro valore = un'altra build qualificata da chi la usa.
    tools_paging_native_split_build: str = "31288c9c6"
    # sha256 atteso del `chat_template` del motore, prefisso ammesso (vuoto = solo i marcatori dell'handler
    # dedicato). Il template provato è 7f0e529032c25183bcd66c7f238da2d377f43be754a94e2725a58c4e16d2ed67.
    tools_paging_native_split_template_sha256: str = ""
    # Nomi di base dei client documentati: pi / opencode / Claude Code (read bash edit write grep find ls) e
    # Hermes (read_file write_file patch search_files terminal). Senza i nomi di Hermes il pager mandava in
    # catalogo TUTTO il suo elenco e in testa restavano solo recall e tools (card t_redacted). Un nome che il
    # client non ha non cambia niente: la divisione degli altri client resta identica.
    tools_core: tuple = ("read", "bash", "edit", "write", "grep", "find", "ls",
                         "read_file", "write_file", "patch", "search_files", "terminal")
    tools_load_max: int = 5
    # testa misurabile (card t_redacted, toolheads.py): una riga di giornale `tool_heads` per conversazione e per
    # cambio dell'elenco strumenti, con nomi e peso delle definizioni. SOLO nomi e numeri: nessun testo.
    journal_tool_heads: bool = True
    # ricevute tipizzate al posto dell'«Inizio» nei segnaposti delle uscite nascoste
    typed_receipts: bool = True
    receipt_guard: bool = True           # blocca write/edit/bash che contengono ricevute/segnaposti copiati
    # richiamo automatico bm25 (ricerca §6-8): a ogni nuova richiesta dell'utente, pezzi NASCOSTI pertinenti in coda
    auto_recall: bool = False
    auto_recall_on_error: bool = False   # anche dopo un risultato di strumento fallito
    auto_recall_k: int = 4               # pezzi massimi
    auto_recall_max_tokens: int = 4000   # tetto del messaggio iniettato
    auto_recall_piece_tokens: int = 1200 # tetto per pezzo
    auto_recall_min_score: float = 8.0   # soglia su -bm25 (FTS5)
    auto_recall_min_terms: int = 2       # termini distinti della query presenti nel pezzo (esclusi i comuni)
    auto_recall_common_frac: float = 0.4 # termine comune se compare in più di questa quota dei pezzi trovati
    auto_recall_max_args: int = 1        # argomenti di chiamata al massimo per iniezione
    auto_recall_hint: bool = False       # indizio (una riga con id/messaggi) al posto dei pezzi inseriti
    auto_recall_hint_k: int = 5          # candidati citati nell'indizio
    # Pre-caricamento su CORRISPONDENZA ESATTA, spento di serie. Se il messaggio dell'utente nomina
    # LETTERALMENTE un identificatore (chiave, percorso, nome di variabile) che esiste nell'archivio NASCOSTO
    # di questa conversazione ma non nel prompt fisico, il testo verbatim pertinente viene aggiunto IN CODA
    # (append-only), come già fa auto_recall. Estensione dello stesso meccanismo (_auto_query /
    # auto_candidates / _auto_recall), non un modulo parallelo: cambia solo il modo di scegliere i candidati
    # (sottostringa letterale invece di bm25, perché un identificatore solo non supera auto_recall_min_score).
    # Se l'identificatore ha PIÙ versioni si consegna una cronologia compatta invece di un valore solo: la più
    # vecchia e la più nuova verbatim, le intermedie abbreviate a una riga.
    auto_recall_exact: bool = False
    auto_recall_exact_min_len: int = 6         # lunghezza minima di un identificatore perché conti
    auto_recall_exact_k: int = 3               # pezzi al massimo per identificatore
    auto_recall_exact_max_tokens: int = 1400   # tetto del messaggio aggiunto in coda
    auto_recall_exact_piece_tokens: int = 500  # tetto per pezzo
    auto_recall_exact_idents: int = 4          # identificatori al massimo per richiesta
    auto_recall_exact_scan: int = 8            # quanti identificatori si esaminano, in multipli del tetto sopra
    auto_recall_exact_timeline: int = 8        # voci al massimo della cronologia compatta
    auto_recall_exact_versions: int = 2        # da quante occorrenze distinte si passa alla cronologia
    auto_recall_exact_end_tokens: int = 320    # tetto per ciascuna delle due versioni verbatim della cronologia
    auto_recall_exact_window_back: int = 300   # battute prima della corrispondenza nella finestra verbatim
    auto_recall_exact_window_fwd: int = 1200   # battute dopo la corrispondenza nella finestra verbatim
    # punti fermi / usa e getta (NEXT.md 11-12)
    pins_max_tokens: int = 8192     # tetto del blocco "Punti fermi" copiato al cambio di segmento
    # stima token
    chars_per_token: float = 3.5
    msg_overhead: int = 6
    # One picture's bill, and it has to satisfy the rule the guard enforces: image_tokens >= vision.max_tokens + 2.
    # piece_tokens charges image_tokens for the WHOLE marker region, so the two special tokens that stay in the
    # prompt around the expansion (<|vision_start|>, <|vision_end|>) are inside this number. Strata's GPU default
    # clamp is vision.max_tokens=1024, which therefore needs 1026: the old 1024 under-reserved 2 tokens per picture.
    image_tokens: int = 1026
    reasoning_last_turn_only: bool = False  # template Strata: preserve_thinking indefinito => tiene tutto
    # salvataggio/ripristino automatico del segmento attivo (AUTOSAVE-RESULT.md)
    autosave: bool = False          # salva lo stato di Strata quando la conversazione che lo occupa resta ferma
    autosave_idle_s: float = 180.0  # ...per almeno tanti secondi (e Strata è libero)
    autosave_min_tokens: int = 16384  # sotto questa soglia rileggere costa poco: niente file
    autosave_keep: int = 10         # file di autosalvataggio tenuti (i più recenti)
    autosave_max_gb: float = 25.0   # tetto di disco per i file di autosalvataggio
    autosave_min_free_gb: float = 8.0  # niente salvataggio se sul disco degli slot resta meno di così
    autosave_poll_s: float = 10.0
    autorestore: bool = True        # (con autosave) restore prima di inoltrare se Strata non ha già il prefisso
    autorestore_min_gain: int = 8192  # token di prefisso in più rispetto a quanto Strata ha già, per fare restore
    # archivio freddo dei salvataggi (kvarchive.py): blocchi deduplicati + zstd, originale cancellato solo dopo
    # ricostruzione verificata (sha256); restore di un file archiviato = ricostruzione prima
    kv_archive: bool = False
    kv_archive_dir: str = ""        # vuoto = <cartella madre di slot_dir>/kv-archive
    kv_archive_idle_s: float = 600.0  # Strata fermo (requests invariato, nessuna in_flight) da almeno tanto
    kv_archive_min_age_s: float = 1800.0  # file non modificato da almeno tanto
    kv_archive_min_bytes: int = 64 * 2 ** 20
    kv_archive_poll_s: float = 60.0
    kv_archive_level: int = 3
    kv_archive_threads: int = 4
    # osservabilità
    live_dump: bool = False         # scrive data_dir/live/last_request.json (prompt fisico + risposta) per la dashboard
    # motore (engines.py): auto = rilevato all'avvio; strata | llama.cpp | openai lo forzano
    engine: str = "auto"
    # Pack-template input contract: default PolyStrata unwraps definitions;
    # opt-in OpenAI/llama.cpp preserves wrappers for the template to handle.
    template_tools_format: str = "strata"
    slot_id: int = 0                # slot del motore (llama-server con --parallel N)
    engine_tokenize: bool = False   # conteggio token esatto via /tokenize del motore (llama.cpp), se non c'è --tokenizer
    # 0.3.7 llama-server router mode (router.py): model used when the client's "model" is not served by the router
    # (empty = such a request is refused), and how long to wait for a model to load before refusing the request
    router_model: str = ""
    router_load_timeout_s: float = 600.0
    # streaming only: while the model loads the client gets an SSE comment (": loading model <id>") this often
    router_keepalive_s: float = 10.0
    # 0.3.20: optional per-model profiles (issue #27). Empty = the legacy single-configuration path, unchanged.
    profiles: dict = dataclasses.field(default_factory=dict)
    default_profile: str = ""
    # ds4-server: ds4 rimette nel prompt le tool call campionate prese per id (exact DSML replay), quindi
    # mask_tool_args non serve e viene spento; false solo se ds4-server gira con --disable-exact-dsml-tool-replay
    ds4_exact_tool_replay: bool = True
    # allineamento dei pacchetti di masking ai checkpoint su disco del motore (ds4: --kv-cache-continued-interval-
    # tokens arrotondato a --kv-cache-boundary-align-tokens, di serie 10240). 0 = spento. Con N > 0 il primo
    # messaggio cambiato da un pacchetto viene scelto, fra i primi candidati, in modo da cadere poco dopo un
    # multiplo di N token (meno token da rileggere dopo l'ultimo checkpoint). Ha senso solo con --tokenizer esatto.
    checkpoint_align_tokens: int = 0
    checkpoint_align_slack: float = 0.25   # spreco accettato: frazione di N dopo il multiplo
    # 0.3.1: language of the texts the proxy writes into the prompt (placeholders, receipts, notes, recall results)
    # for NEW conversations: "en" (default) | "it". Saved per conversation at first use; conversations born before
    # 0.3.1 keep Italian (byte-identical prefix). Markers are recognized in both languages everywhere.
    prompt_language: str = "en"
    # 0.3.22: richer receipts for NEW conversations (size of the output, error type, first error line). Saved per
    # conversation at first use like the language: a conversation born before keeps the receipts it was masked with.
    # Off by default until an A/B run shows the model uses them at least as well as the plain ones.
    rich_receipts: bool = False
    # 0.3.3 window guard (window.py): every request to the engine satisfies prompt + max_tokens + window_margin <= W
    window_guard: bool = True
    window_margin: int = 64              # technical margin (Strata itself keeps 8)
    window_estimate_slack: float = 0.0   # without an exact tokenizer: inflate the estimated prompt by this much (0 =
    #                                      trust the calibrated counter; guard events then carry guarantee=estimated)
    answer_min_tokens: int = 512         # INV-2: a thinking budget always leaves at least this much answer
    recall_removal: str = "value"        # order of removal in the recall loop: value | reasoning | age
    final_drop_internal_tools: bool = True   # final call for lack of space: without the proxy's own tools
    notes_thinking: str = "auto"         # handoff notes: auto (Strata: thinking budget < max_tokens) | off | on
    # 0.3.27 handoff notes: tool_choice of the notes request. "none" forbids a call but, on Strata and on llama-server,
    # also drops the tools from the template: the prompt changes and the whole segment is read again first. "keep"
    # (what "auto" resolves to) sends nothing and relies on the recovery of the notes from the reasoning / the call.
    notes_tool_choice: str = "auto"
    # 0.3.23 automatic configuration (autoconfig.py): the options that depend on the engine and on the machine
    # are chosen at startup from harmless reads (engine version/window/saved state, RAM, optional VRAM) and
    # printed with their reason by `check --explain-config` and by the startup banner. A field written in the
    # config file always wins. false = every default is used exactly as written here.
    auto_config: bool = True
    # size of one saved engine state file, per token of window. 19.5 KB/token = the 20000 bytes/token that
    # autosave.py already uses for its disk check, so the two agree; measured values range from 7.6 KB/token
    # (gemma E2B) to ~115 KB/token (llama-server with Qwen3-0.6B), see docs/dev-notes/ROUTER-MODE-RESULT.md and
    # ENGINES-RESULT.md. Used only to check that a state file fits in the free RAM before the saved-state
    # options are switched on by themselves: a floor, not a promise, which is why it is a field.
    state_kb_per_token: float = 19.5
    # ---- 0.3.39 twin protocol v1 (twin.py, docs/twin-protocol.md) ----------------------------------------
    # Extra functions for TWIN models: models trained (or fine-tuned) on the proxy's own marker dialect.
    # Everything is OPT-IN and per conversation: with twin_protocol empty and no accepted handshake header
    # the physical prompt is byte-identical to 0.3.38 (tests/test_default_identity.py,
    # tests/test_twin_identity.py). A non-twin model never sees a single character of difference.
    twin_protocol: str = ""              # "v1" = on for NEW conversations; anything else = off + journal event
    twin_accept_header: bool = False     # accept the "X-Mnemonic-Twin: v1" request header as a handshake
    twin_index_max_tokens: int = 1200    # ceiling of the hidden-block index (oldest lines are dropped first)
    twin_facts_max_tokens: int = 800     # ceiling of the facts register
    twin_keywords: int = 4               # rare terms per placeholder (0 = none, 5 = maximum)
    twin_budget_bucket: int = 5          # percentage points of the budget line's quantization (prefix cache)
    twin_strip_marks: bool = False       # remove the model's own marks from the text sent to the CLIENT

    @classmethod
    def from_dict(cls, d: dict) -> "Config":
        names = {f.name for f in dataclasses.fields(cls)}
        cfg = cls(**{k: v for k, v in d.items() if k in names})
        # Un limite per le immagini che non limita nulla è un errore di battitura, non una scelta: si scoprirebbe
        # solo con un prompt oltre la finestra. Si rifiuta già all'assemblaggio della configurazione (0 resta lecito,
        # significa « immagini fuori»: il guard le rifiuta e l'avvio lo scrive dove tutti lo vedono).
        it = cfg.image_tokens
        if isinstance(it, bool) or not isinstance(it, int) or it < 0:
            raise ValueError("image_tokens must be a non-negative integer (tokens charged for one picture: >= the "
                             "engine's vision.max_tokens + 2), got %r" % (it,))
        return cfg


def H(*parts: str) -> str:
    h = hashlib.sha256()
    for p in parts:
        b = p.encode("utf-8", "surrogatepass")
        h.update(len(b).to_bytes(8, "little"))  # codifica senza ambiguità di concatenazione
        h.update(b)
    return h.hexdigest()


def content_text(content) -> str:
    """Testo di un campo content OpenAI (stringa o lista di parti). Le immagini diventano un segnaposto con hash."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    out = []
    for p in content:
        if isinstance(p, str):
            out.append(p)
        elif isinstance(p, dict):
            t = p.get("type")
            if t in ("text", "input_text", "output_text"):
                out.append(p.get("text") or "")
            elif t in ("image_url", "input_image", "image"):
                # The same extraction the render side uses (render.image_source): the archive row and a receipt's
                # <immagine:..> have to name the same picture, one value read in one place.
                out.append("<immagine:%s>" % H(str(image_source(p)))[:16])
    return "\n".join(out)


def n_images(content) -> int:
    if isinstance(content, list):
        return sum(1 for p in content if isinstance(p, dict) and p.get("type") in ("image_url", "input_image", "image"))
    return 0


def _args(a):
    if isinstance(a, str):
        try:
            return json.loads(a)
        except ValueError:
            return a
    return a


def canon(m: dict) -> str:
    """Forma canonica di un messaggio per la catena di hash. reasoning_content escluso (molti client non lo
    rimandano identico); ordine delle chiavi JSON degli argomenti normalizzato; \\r\\n e spazi in coda normalizzati."""
    d = {"role": m.get("role"), "content": content_text(m.get("content")).replace("\r\n", "\n").rstrip()}
    if m.get("tool_calls"):
        d["tool_calls"] = [{"id": c.get("id"), "name": (c.get("function") or {}).get("name"),
                            "arguments": _args((c.get("function") or {}).get("arguments"))} for c in m["tool_calls"]]
    if m.get("tool_call_id"):
        d["tool_call_id"] = m["tool_call_id"]
    if m.get("name"):
        d["name"] = m["name"]
    return json.dumps(d, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def chain(messages: list, tools: list | None) -> list[str]:
    h = H("tools", json.dumps(tools or [], sort_keys=True, ensure_ascii=False))
    out = []
    for m in messages:
        h = H(h, canon(m))
        out.append(h)
    return out


def rid_for(idx: int, m: dict) -> str:
    return "r" + H(str(idx), canon(m))[:12]


def tid_for(idx: int, m: dict) -> str:
    """id d'archivio del ragionamento di un messaggio assistant."""
    return "t" + H("think", str(idx), canon(m), m.get("reasoning_content") or "")[:12]


THINK_SUFFIX = ":think"
ARGS_SUFFIX = ":args"
DROP_SUFFIX = ":drop"
AUTO_SUFFIX = ":auto"


def aid_for(idx: int, m: dict) -> str:
    """id d'archivio degli argomenti delle tool call di un messaggio assistant."""
    return "a" + H("args", str(idx), canon(m))[:12]


def raw_fp(msgs: list) -> str:
    """Fingerprint of the exact messages behind a chain hash.

    The chain hash is computed on the canonical form, so two sibling branches can share it while their
    raw reasoning/arguments differ. An internal event replayed under that hash must also be bound to
    the exact prefix, otherwise the first branch's event would be replayed into the second.
    """
    try:
        raw = json.dumps(msgs, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        raw = repr(msgs)
    return H("raw", raw)[:16]


def chain_ok(idx: str = "idx", rid: str = "rid") -> str:
    """Ambito del recall come frammento SQL, uno solo per tutti i percorsi (stessi parametri: un solo `?`).

    `idx < ?` da solo escludeva due cose diverse con la stessa riga: i RAMI FRATELLI (modifiche,
    rigenerazioni) e la domanda in corso -- che è giusto escludere -- ma anche tutto ciò che il
    turno AGENTICO IN CORSO ha prodotto dopo l'ultimo messaggio dell'utente, cioè esattamente i
    blocchi che il proxy ha appena mascherato e di cui ha dato l'id al modello (PR #69).

    Non isolava però i rami fratelli SOTTO il taglio: con una rigenerazione che diverge prima
    dell'ultimo messaggio umano, i blocchi del ramo abbandonato hanno indice basso e passavano.
    `cur_chain` tiene gli id d'archivio del prefisso inviato ORA, con il loro indice (meno la
    domanda in corso, visibile per intero): dove la catena ha autorità -- cioè sugli indici che il
    prefisso di questa richiesta copre -- l'ambito è l'APPARTENENZA alla catena, e un ramo fratello
    ha altri id (rid = hash di indice + contenuto). Sugli indici che la catena non copre, e quindi
    anche con `cur_chain` vuota (MCP in sola lettura, banco, chiamata diretta: nessuna richiesta in
    corso), resta esattamente il taglio per indice di prima.
    """
    return ("(%s IN (SELECT rid FROM cur_chain) OR (%s < ? AND %s NOT IN (SELECT idx FROM cur_chain)))"
            % (rid, idx, idx))


def args_text(m: dict) -> str:
    out = []
    for c in m.get("tool_calls") or []:
        f = c.get("function") or {}
        a = f.get("arguments")
        out.append("%s %s" % (f.get("name"), a if isinstance(a, str) else json.dumps(a, ensure_ascii=False)))
    return "\n".join(out)


ARGS_KEEP_CHARS = 160
_FAKE_OMIT = re.compile(r"\[(?:contenuto|argomenti|uscita strumento|ragionamento) omess[oaie][^\]]*\]"
                        r"|\[gestore del contesto:[^\]]*\]"
                        r"|\[(?:content|arguments|tool output|reasoning) omitted[^\]]*\]"
                        r"|\[context manager:[^\]]*\]")


def masked_calls(m: dict, rid: str, n: int) -> list:
    """Le tool call con i valori VOLUMINOSI accorciati a testo vero (prime righe + '…'), senza formule:
    nome, id, percorso e parametri piccoli restano. La nota con recall va nel RISULTATO dello strumento
    (vedi call_notes), che il modello legge ma non scrive. Fix live 4/10: i segnaposti negli argomenti
    venivano imitati dal modello nei suoi comandi nuovi."""
    out = []
    for c in m.get("tool_calls") or []:
        f = dict(c.get("function") or {})
        a = f.get("arguments")
        try:
            args = json.loads(a) if isinstance(a, str) else dict(a or {})
        except Exception:
            args = None
        if isinstance(args, dict):
            kept = {}
            for k, v in args.items():
                s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
                kept[k] = (s[:ARGS_KEEP_CHARS].rstrip() + "\n…") if len(s) > 300 else v
            f["arguments"] = json.dumps(kept, ensure_ascii=False)
        else:
            s = a if isinstance(a, str) else json.dumps(a, ensure_ascii=False)
            f["arguments"] = s[:ARGS_KEEP_CHARS].rstrip() + "\n…"
        out.append({**c, "function": f})
    return out


def call_notes(m: dict, rid: str) -> dict:
    """tool_call_id -> (nome, percorso, rid) delle chiamate i cui argomenti voluminosi vengono accorciati: build()
    antepone al risultato dello strumento una nota con operazione, file, ESITO (letto dal risultato) e recall."""
    notes = {}
    for c in m.get("tool_calls") or []:
        f = c.get("function") or {}
        a = f.get("arguments")
        try:
            args = json.loads(a) if isinstance(a, str) else dict(a or {})
        except Exception:
            args = {}
        big = [k for k, v in (args or {}).items()
               if len(v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)) > 300]
        if not big and isinstance(args, dict):
            continue
        path = (args or {}).get("path") or (args or {}).get("file_path") or ""
        notes[c.get("id")] = (f.get("name") or "", path, rid)
    return notes


def call_note_text(name: str, path: str, rid: str, result: str, rn: str = RECALL_NAME, lang: str = "it") -> str:
    """GPT-ANSWER3 §game.js: operazione, file, esito accertato o no, accesso allo storico, niente 'modifiche
    esterne' inventate."""
    esito = outcome(name, result)
    if lang != "it":
        what = "%s%s" % (name, (" on " + path) if path else "")
        if esito == "riuscito":
            e = "outcome: succeeded (see the result below)"
        elif esito == "fallito":
            e = "outcome: FAILED (see the result below): that content was NOT applied"
        else:
            e = "outcome not verified"
        return ("(context manager note: call %s made by you in this session, %s. The large arguments are "
                "shortened in the prompt to save space; original text: %s id=%s. For the current state of the "
                "file re-read it; if it differs from what you remember, it is because of your later edits or a "
                "failed outcome: no external change was detected.)\n" % (what, e, rn, rid))
    what = "%s%s" % (name, (" su " + path) if path else "")
    if esito == "riuscito":
        e = "esito: riuscito (vedi il risultato qui sotto)"
    elif esito == "fallito":
        e = "esito: FALLITO (vedi il risultato qui sotto): quel contenuto NON è stato applicato"
    else:
        e = "esito non verificato"
    return ("(nota del gestore del contesto: chiamata %s fatta da te in questa sessione, %s. Gli argomenti voluminosi "
            "sono accorciati nel prompt per spazio; testo originale: %s id=%s. Per lo stato attuale del "
            "file rileggilo; se differisce da ciò che ricordi, è per tue modifiche successive o per un esito "
            "fallito: nessuna modifica esterna è stata rilevata.)\n" % (what, e, rn, rid))


def is_human_user(m: dict) -> bool:
    if m.get("role") != "user":
        return False
    t = content_text(m.get("content")).strip()
    return not (t.startswith("<tool_response>") and t.endswith("</tool_response>"))


# ---------- control frames of the client in re-presented text (issue #61) ----------
# A client can wrap a message in a frame the model is instructed to TRUST. Hermes' mid-turn steering is a
# standalone role:"user" message wrapped in
#   [OUT-OF-BAND USER MESSAGE - a direct message from the user, delivered once at this position; ...]
#   ...
#   [/OUT-OF-BAND USER MESSAGE]
# (agent/prompt_builder.py: STEER_MARKER_OPEN / steer_user_row). When the proxy RE-PRESENTS that text at a
# NEW position - automatic recall, pinned points, the verbatim first request, the handoff notes, a recall
# result - the frame comes along intact, so the model reads the quotation as a FRESH delivery of the same
# instruction and keeps answering it (issue #61: "delivered once, arrived 5+ times").
# Fix: relabel the frame in every copy the proxy itself writes. Same words, visibly a quotation; the real
# delivery, in its own place in the conversation, is never touched. This is the convention Hermes uses when
# it republishes model text as role=user ("[member-quoted OUT-OF-BAND USER MESSAGE").
CONTROL_FRAME_NAMES = ("OUT-OF-BAND USER MESSAGE", "CONTEXT COMPACTION", "CONTEXT SUMMARY", "PRIOR CONTEXT")
QUOTED_PREFIX = "quoted "
_CONTROL_FRAME_RE = re.compile(r"\[(?!%s)(/?)(%s)" % (re.escape(QUOTED_PREFIX),
                                                      "|".join(re.escape(n) for n in CONTROL_FRAME_NAMES)))


def quote_control_frames(text: str) -> str:
    """Rietichetta i marcatori di controllo del client in un testo che il proxy RIPRESENTA in una posizione
    nuova: «[OUT-OF-BAND USER MESSAGE …]» -> «[quoted OUT-OF-BAND USER MESSAGE …]». Pura e idempotente;
    il testo resta leggibile per intero, cambia solo l'etichetta della cornice."""
    if not isinstance(text, str) or "[" not in text:
        return text
    return _CONTROL_FRAME_RE.sub(lambda m: "[%s%s%s" % (QUOTED_PREFIX, m.group(1), m.group(2)), text)


# ---------- 📌 punti fermi / 🗑 usa e getta (NEXT.md 11-12) ----------
_PIN_LINE = re.compile(r"^[ \t]*(?:\U0001F4CC|!!)[ \t]*(.+)$", re.M)
_PIN_BLOCK = re.compile(r"\[\[importante\]\](.*?)\[\[/importante\]\]", re.S | re.I)
_DROP_LINE = re.compile(r"^[ \t]*(?:\U0001F5D1\uFE0F?|~)(?!~)[ \t]*\S", re.M)


def pin_texts(text: str) -> list[str]:
    """Punti fermi scritti dall'utente: righe che iniziano con 📌 o !!, blocchi [[importante]]…[[/importante]]."""
    out = [m.group(1).strip() for m in _PIN_BLOCK.finditer(text or "") if m.group(1).strip()]
    rest = _PIN_BLOCK.sub("", text or "")
    out += [m.group(1).strip() for m in _PIN_LINE.finditer(rest) if m.group(1).strip()]
    return out


def is_disposable(text: str) -> bool:
    """Messaggio utente 'usa e getta': una riga che inizia con 🗑 o ~ (non ~~, che è markdown barrato)."""
    return bool(_DROP_LINE.search(text or ""))


def call_info(m: dict) -> dict:
    """tool_call_id -> {name, args(dict), path, cmd} per le chiamate di un messaggio assistant."""
    out = {}
    for c in m.get("tool_calls") or []:
        f = c.get("function") or {}
        a = _args(f.get("arguments"))
        a = a if isinstance(a, dict) else {}
        path = a.get("path") or a.get("file_path") or a.get("filePath") or ""
        cmd = a.get("command") or a.get("cmd") or ""
        out[c.get("id")] = {"name": f.get("name") or "?", "args": a, "path": str(path), "cmd": str(cmd)}
    return out


_FAIL = re.compile(r"RETRYABLE|not found in the current file|^Error|\bError:|Traceback|No such file|command not found|"
                   r"exit code [1-9]|exited with code [1-9]|ENOENT|EACCES", re.M)
# The same recognizer, case-insensitive, for the PROVENANCE of the twin protocol only. An adapter may hand
# over an explicitly failed result whose body already starts with a lowercase "error:" and therefore keeps
# its own wording (api_anthropic): a failed read must still read as a failure and must never supersede a
# successful one (third review, functional HIGH 9). The released receipts keep the case-sensitive rule.
# Plain error headings can contain leading whitespace and omit the colon. This remains a twin-only
# provenance heuristic; the adapter text and the released receipt/masking behavior stay byte-identical.
_TWIN_FAIL = re.compile(_FAIL.pattern + r"|^\s*error\b", re.M | re.I)


RECALL_OUTCOMES = ("content", "link", "empty", "not_found")


def mark_outcome(info: dict | None, what: str) -> None:
    """Esito di una chiamata di recall per il giornale (`outcome`): `content` = testo d'archivio
    consegnato, `link` = solo un puntatore o un'indicazione di navigazione (il collegamento di
    `mode=output` NON conta come risultato), `empty` = nessun risultato, `not_found` = id fuori
    ambito o sconosciuto. Lo scrive il punto di uscita piu' interno; `Manager.recall` mette il
    valore di base quando nessuno lo ha dichiarato."""
    if info is not None:
        info["outcome"] = what


def outcome(name: str, result: str, is_error: bool | None = None) -> str:
    """Esito di una chiamata dal testo del risultato: 'riuscito' | 'fallito' | 'non verificato'."""
    r = (result or "")[:600]
    if is_error or _FAIL.search(r):
        return "fallito"
    if re.match(r"\s*(Successfully|Created|Updated|Wrote|OK\b)", r):
        return "riuscito"
    return "riuscito" if name in ("read",) and r.strip() else "non verificato"


def origin_text(info: dict | None, lang: str = "it") -> str:
    """Descrizione breve dell'origine di un'uscita: «read src/game.js», «bash `npm test`»."""
    if not info:
        return "uno strumento" if lang == "it" else "a tool"
    if info["path"]:
        return "%s %s" % (info["name"], info["path"])
    if info["cmd"]:
        c = " ".join(info["cmd"].split())
        return "%s `%s`" % (info["name"], c[:90] + ("…" if len(c) > 90 else ""))
    a = json.dumps(info["args"], ensure_ascii=False)
    return "%s %s" % (info["name"], a[:80] + ("…" if len(a) > 80 else ""))


def head_text(text: str, n: int = 140) -> str:
    t = " ".join((text or "").split())
    return t[:n] + ("…" if len(t) > n else "")


# ---------------------------------------------------------------- guards on the estimate's calibration
# The estimate drives masking: estimating *less* than the real prompt makes the proxy mask too late and
# lets the engine cut the prompt in silence, so every guard here is biased towards overestimating.
CALIB_ALPHA = 0.3               # weight of a new sample in the exponential average
CALIB_MIN_EST_TOKENS = 1000     # under this the estimate is too noisy to teach anything
CALIB_MIN_SAMPLES = 5           # accepted samples needed before the factor may be lowered
CALIB_MIN_RATIO = 0.25          # real/estimated outside [MIN, MAX] is not a calibration sample
CALIB_MAX_RATIO = 4.0
CALIB_FLOOR = 0.5               # lower clamp (see CHANGELOG: not raised to 1.0)
CALIB_CEILING = 2.0


def receipt(info: dict | None, result: str, is_error=None, lang: str = "it") -> str:
    """Ricevuta di una riga degli effetti di una chiamata: «write src/a.js: riuscito»."""
    if not info:
        return "?"
    return "%s: %s" % (origin_text(info, lang), outcome_text(outcome(info["name"], result, is_error), lang))


class _TwinEstimate(int):
    """Calibrated planner count carrying an independent, uncalibrated twin-state count.

    Keep numeric planning and JSON behavior unchanged. Carrying the stable count with the value also
    covers internal recall rounds, without a cache keyed only by history or mutable request context.
    """

    stable: int

    def __new__(cls, calibrated: int, stable: int):
        value = super().__new__(cls, calibrated)
        value.stable = stable
        return value

    def __reduce__(self):
        return _TwinEstimate, (int(self), self.stable)


class TokenCounter:
    """Stima token: tokenizer HF (tokenizers) se disponibile, altrimenti caratteri / chars_per_token.
    `scale` si calibra con i prompt_tokens reali restituiti da Strata."""

    def __init__(self, chars_per_token: float = 3.5, tokenizer_path: str | None = None,
                 min_samples: int = CALIB_MIN_SAMPLES, *, template_tools_format: str = "strata"):
        if template_tools_format not in ("strata", "openai"):
            raise ValueError("template_tools_format must be 'strata' or 'openai'")
        self.cpt = chars_per_token
        self.scale = 1.0
        self.samples = 0            # accepted calibration samples (see calibrate)
        self.min_samples = min_samples          # 1 reproduces the pre-0.3.22 rule (tests of old prompts)
        self._pending = 1.0         # factor being learned; may only raise `scale` during warm-up
        self.journal: Journal | None = None   # set by the server so rejected samples are visible
        self.tk = None
        self.kind = "chars/%.1f" % chars_per_token
        if tokenizer_path:
            try:
                self.tk = load_tokenizer(tokenizer_path)
                self.kind = "exact:" + os.path.basename(os.path.abspath(tokenizer_path).rstrip("/"))
            except Exception as e:  # noqa: BLE001
                self.kind += " (tokenizer not loaded: %s)" % e
        self._cache: dict[str, int] = {}
        self.prompt_template = None
        if self.tk is not None and tokenizer_path:
            from .chattemplate import discover
            self.prompt_template = discover(tokenizer_path, tools_format=template_tools_format)

    @property
    def exact(self) -> bool:
        return self.tk is not None

    def raw(self, text: str) -> int:
        if not text:
            return 0
        if self.tk is None:
            return int(len(text) / self.cpt + 0.5)
        key = H(text) if len(text) > 256 else text
        n = self._cache.get(key)
        if n is None:
            n = len(self.tk.encode(text, add_special_tokens=False).ids)
            if len(self._cache) > 200000:
                self._cache.clear()
            self._cache[key] = n
        return n

    def count(self, text: str) -> int:
        return int(self.raw(text) * self.scale + 0.5)

    def calibrate(self, estimated: int, real: int, alpha: float = CALIB_ALPHA) -> None:
        """Teach the scale from the engine's real prompt_tokens, with the guards above.

        Until CALIB_MIN_SAMPLES accepted samples have been seen the factor may only grow: one early sample
        can make the proxy overestimate (it masks a little sooner, costing window) but cannot make it
        underestimate, which would mask too late and let the engine cut the prompt. Samples whose
        real/estimated ratio is implausible are rejected and journalled instead of averaged in.
        """
        if self.tk is not None:
            return          # conteggio esatto (template + tokenizer del pack): nessuna scala da correggere
        if not (estimated > CALIB_MIN_EST_TOKENS and real > 0):
            return
        r = real / estimated
        if not (CALIB_MIN_RATIO <= r <= CALIB_MAX_RATIO):
            if self.journal is not None:
                self.journal.log("calibration_rejected", estimated=int(estimated), prompt_tokens=int(real),
                                 ratio=round(r, 4), min_ratio=CALIB_MIN_RATIO, max_ratio=CALIB_MAX_RATIO,
                                 samples=self.samples, scale=round(self.scale, 4))
            return
        self.samples += 1
        self._pending = min(CALIB_CEILING, max(CALIB_FLOOR, self._pending * ((1 - alpha) + alpha * r)))
        self.scale = self._pending if self.samples >= self.min_samples else max(self.scale, self._pending)


def _pack_descriptor(desc) -> bool:
    """Il descrittore del tokenizer del pack di Strata non è un tokenizer HF: descrive come *costruirne* uno (nome
    del modello come stringa e regex di split del pack), mentre in un file HF `model` è un oggetto."""
    return (isinstance(desc, dict) and isinstance(desc.get("model"), str)
            and isinstance(desc.get("pre_pattern"), str))


def load_tokenizer(path: str):
    """Tokenizer HF (`tokenizers`) per il conteggio esatto. Accetta, indifferentemente come file o come cartella,
    un tokenizer HF (tokenizer.json in formato HF) oppure il tokenizer del pack di Strata (descrittore
    tokenizer.json + vocab.json + merges.txt + token_type.json, che NON è in formato HF): in quel caso lo
    costruisce (tools/make_hf_tokenizer.py, verificato identico a Strata).
    Il formato si riconosce dalla STRUTTURA del tokenizer.json, non dal tipo di percorso (issue #95: la cartella di
    un modello HF veniva scambiata per un pack). Ciò che non si riconosce è un errore fedele al formato che si
    stava leggendo: mai una reinterpretazione nell'altro formato, mai un declassamento silenzioso al conteggio
    stimato (il chiamante, TokenCounter, resta non esatto e con --tokenizer esplicito l'avvio è rifiutato)."""
    from tokenizers import Tokenizer  # type: ignore
    if os.path.isdir(path):
        directory, file = path, os.path.join(path, "tokenizer.json")
        if not os.path.isfile(file):
            raise ValueError("unrecognized tokenizer: %s (no tokenizer.json in the directory: neither a Hugging "
                             "Face tokenizer nor a Strata tokenizer pack)" % path)
    elif os.path.isfile(path):
        directory, file = os.path.dirname(os.path.abspath(path)), path
    else:
        raise ValueError("unrecognized tokenizer: %s (no such file or directory)" % path)
    try:
        with open(file, encoding="utf-8") as f:
            desc = json.load(f)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise ValueError("unrecognized tokenizer: %s is not a valid JSON tokenizer file (%s)" % (file, e)) from e
    if _pack_descriptor(desc):
        missing = [n for n in ("vocab.json", "merges.txt", "token_type.json")
                   if not os.path.isfile(os.path.join(directory, n))]
        if missing:
            raise ValueError("incomplete Strata tokenizer pack %s: missing %s" % (directory, ", ".join(missing)))
        from .packtok import build
        return build(directory)
    try:
        return Tokenizer.from_file(file)
    except Exception as e:  # noqa: BLE001  non è un descrittore di pack: l'errore della libreria è l'errore vero
        raise ValueError("unsupported Hugging Face tokenizer %s: %s" % (file, e)) from e


class Journal:
    def __init__(self, path: str | None, stderr: bool = False):
        self.path = path
        self.stderr = stderr
        self.lock = threading.Lock()
        self.mem: list[dict] = []
        if path:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)

    def log(self, event: str, **kw) -> dict:
        rec = {"ts": round(time.time(), 3), "event": event, **kw}
        with self.lock:
            self.mem.append(rec)
            if len(self.mem) > 5000:
                del self.mem[:1000]
            if self.path:
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    f.flush()
                    os.fsync(f.fileno())
            if self.stderr and event in {"startup", "window_guard", "response_clamped", "mask", "switch",
                                         "switch_skipped", "client_disconnected"}:
                # Only known numeric/enum fields: never print prompts, notes, paths from tools or error bodies.
                fields = ("version", "window", "margin", "guard", "action", "where", "prompt", "counted_prompt",
                          "max_tokens", "requested", "was", "room", "engine_window", "retry", "seg", "count",
                          "tokens_masked", "status", "guarantee", "literal_slack", "template")
                safe = {k: v for k, v in kw.items() if k in fields and isinstance(v, (str, int, float, bool))}
                try:
                    import sys
                    print("[mnemonic-proxy] " + event + " " + json.dumps(safe, ensure_ascii=True),
                          file=sys.stderr, flush=True)
                except OSError:
                    pass  # a closed log sink must not break the request
        return rec


SCHEMA = """
CREATE TABLE IF NOT EXISTS archive(rid TEXT PRIMARY KEY, conv TEXT, idx INT, role TEXT, name TEXT,
    content TEXT, tokens INT, created REAL);
CREATE INDEX IF NOT EXISTS archive_conv ON archive(conv, idx);
CREATE TABLE IF NOT EXISTS chains(h TEXT, conv TEXT, idx INT, PRIMARY KEY(h, conv));
CREATE TABLE IF NOT EXISTS masks(h TEXT PRIMARY KEY, conv TEXT, idx INT, rid TEXT, tokens INT, created REAL);
CREATE TABLE IF NOT EXISTS segments(conv TEXT, seg INT, cut_idx INT, cut_h TEXT, notes_msg TEXT, kind TEXT,
    created REAL, PRIMARY KEY(conv, seg));
CREATE TABLE IF NOT EXISTS inserts(h TEXT, conv TEXT, msgs TEXT, strip_content TEXT,
    strip_reasoning TEXT, rh TEXT, created REAL, PRIMARY KEY(conv, h, rh));
CREATE TABLE IF NOT EXISTS anchors(conv TEXT, seg INT, idx INT, phash TEXT, file TEXT, tokens INT, created REAL,
    PRIMARY KEY(conv, seg));
CREATE TABLE IF NOT EXISTS pins(id INTEGER PRIMARY KEY AUTOINCREMENT, conv TEXT, idx INT, text TEXT, created REAL,
    active INT DEFAULT 1);
CREATE TABLE IF NOT EXISTS autosaves(file TEXT PRIMARY KEY, conv TEXT, seg INT, phash TEXT, plen INT,
    tokens INT, bytes INT, n_saved INT, created REAL, last_used REAL, deleted REAL);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS drops(conv TEXT, idx INT, created REAL, PRIMARY KEY(conv, idx));
CREATE TABLE IF NOT EXISTS fileops(conv TEXT, idx INT, call_id TEXT, op TEXT, path TEXT, outcome TEXT, rid_args TEXT,
    rid_out TEXT, head TEXT, PRIMARY KEY(conv, idx, call_id, rid_args));
"""
# Twin protocol v1 extension tables. NOT part of the base schema: with the protocol off, opening an archive
# must leave its schema exactly as the release leaves it -- same tables, same indexes, same file size, nothing
# a SQL client could see before any request (third review, functional BLOCKER 2). They are created once, on
# activation, by Store.twin_schema().
TWIN_SCHEMA = """
CREATE TABLE IF NOT EXISTS twin_facts(id INTEGER PRIMARY KEY AUTOINCREMENT, conv TEXT, key TEXT, value TEXT,
    src TEXT, idx INT, created REAL, active INT DEFAULT 1, ord INT DEFAULT 0, off INT DEFAULT 0);
CREATE INDEX IF NOT EXISTS twin_facts_conv ON twin_facts(conv, key);
CREATE TABLE IF NOT EXISTS twin_marks(conv TEXT, rid TEXT, kind TEXT, idx INT, created REAL,
    PRIMARY KEY(conv, rid, kind));
CREATE TABLE IF NOT EXISTS twin_keys(conv TEXT, rid TEXT, keys TEXT, created REAL, PRIMARY KEY(conv, rid));
"""
# Ricerca (GPT-ANSWER3 §ricerca): indice FTS5 a contenuto esterno sull'archivio, aggiornato da trigger.
FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS archive_fts USING fts5(content, content='archive', content_rowid='rowid',
    tokenize='unicode61 remove_diacritics 2');
CREATE TRIGGER IF NOT EXISTS archive_ai AFTER INSERT ON archive BEGIN
    INSERT INTO archive_fts(rowid, content) VALUES (new.rowid, new.content); END;
"""
MIGRATIONS = ["ALTER TABLE masks ADD COLUMN saved INT", "ALTER TABLE segments ADD COLUMN pins_msg TEXT"]


class Store:
    """Archivio SQLite: testo originale (fonte di verità), mappa hash->conversazione, decisioni stabili."""

    def __init__(self, path: str = ":memory:"):
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL" if path != ":memory:" else "PRAGMA journal_mode=MEMORY")
        self.db.executescript(SCHEMA)
        for sql in MIGRATIONS:
            try:
                self.db.execute(sql)
            except sqlite3.OperationalError:
                pass                      # colonna già presente
        self._migrate_keys()
        self.fts = True
        try:
            self.db.executescript(FTS_SCHEMA)
            n_fts = self.db.execute("SELECT count(*) FROM archive_fts_docsize").fetchone()[0]
            n_arc = self.db.execute("SELECT count(*) FROM archive").fetchone()[0]
            if n_arc and n_fts < n_arc:   # archivio di una versione precedente: indicizza tutto una volta
                self.db.execute("INSERT INTO archive_fts(archive_fts) VALUES('rebuild')")
        except sqlite3.OperationalError:
            self.fts = False              # SQLite senza FTS5: resta la ricerca per sottostringa
        # 0.3.24: id d'archivio del prefisso della richiesta in corso (vedi chain_ok). Tabella TEMP: vive
        # nella connessione, non tocca il file e non sopravvive al riavvio (è stato di una richiesta).
        self.db.execute("CREATE TEMP TABLE IF NOT EXISTS cur_chain(rid TEXT PRIMARY KEY, idx INT)")
        self.db.execute("CREATE INDEX IF NOT EXISTS temp.cur_chain_idx ON cur_chain(idx)")
        self.chain_epoch = 0              # cambia a ogni set_chain: invalida le cache che dipendono dall'ambito
        self.lock = threading.RLock()
        self._twin_schema = False

    def twin_schema(self) -> None:
        """Create the protocol's own tables, ON ACTIVATION and only then (idempotent, once per connection)."""
        if self._twin_schema:
            return
        with self.lock:
            self.db.executescript(TWIN_SCHEMA)
            self._twin_schema = True

    def _migrate_keys(self) -> None:
        """Chiavi primarie troppo larghe, corrette dalla revisione dell'ambito unico (0.3.39).

        - `inserts` aveva `h` (hash della catena) come chiave GLOBALE e si leggeva senza conversazione.
          L'hash non contiene la conversazione, quindi due conversazioni distinte con lo stesso prefisso
          (per esempio due sessioni tenute separate dal `hint`) si riprendevano a vicenda gli eventi
          interni -- cioè i risultati di recall -- verbatim nel prompt fisico. Chiave ora `(conv, h)`.
        - `fileops` aveva `(conv, idx, call_id)`: due rami con lo stesso id di chiamata alla stessa
          posizione si escludevano a vicenda (`INSERT OR IGNORE`), e restava la riga del ramo
          abbandonato. Chiave ora con anche `rid_args`, che identifica il ramo.

        Le righe esistenti restano, ognuna con la sua conversazione e il suo ramo.
        """
        for name, ddl, cols, key in (
            ("inserts",
             "CREATE TABLE %s(h TEXT, conv TEXT, msgs TEXT, strip_content TEXT, strip_reasoning TEXT, "
             "rh TEXT, created REAL, PRIMARY KEY(conv, h, rh))",
             "h, conv, msgs, strip_content, strip_reasoning, rh, created", "PRIMARY KEY(conv, h, rh)"),
            ("fileops",
             "CREATE TABLE %s(conv TEXT, idx INT, call_id TEXT, op TEXT, path TEXT, outcome TEXT, "
             "rid_args TEXT, rid_out TEXT, head TEXT, PRIMARY KEY(conv, idx, call_id, rid_args))",
             "conv, idx, call_id, op, path, outcome, rid_args, rid_out, head",
             "PRIMARY KEY(conv, idx, call_id, rid_args)"),
            ("chains",
             "CREATE TABLE %s(h TEXT, conv TEXT, idx INT, PRIMARY KEY(h, conv))",
             "h, conv, idx", "PRIMARY KEY(h, conv)"),
        ):
            try:
                sql = (self.db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                                       (name,)).fetchone() or [""])[0] or ""
                if not sql or key in " ".join(sql.split()):
                    continue
                self.db.execute("BEGIN")
                self.db.execute(ddl % (name + "_new"))
                if name == "inserts":
                    # the pre-0.3.39 table has no rh: the copied rows keep NULL and are not replayable
                    have_rh = any(r[1] == "rh" for r in self.db.execute("PRAGMA table_info(%s)" % name))
                    sel = "h, conv, msgs, strip_content, strip_reasoning, " + ("rh" if have_rh else "NULL") + ", created"
                else:
                    sel = cols
                self.db.execute("INSERT OR IGNORE INTO %s_new(%s) SELECT %s FROM %s" % (name, cols, sel, name))
                self.db.execute("DROP TABLE %s" % name)
                self.db.execute("ALTER TABLE %s_new RENAME TO %s" % (name, name))
                self.db.execute("COMMIT")
            except sqlite3.Error:
                try:
                    self.db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass

    def _in(self, sql: str, keys: list, extra: tuple = ()):
        out = []
        for i in range(0, len(keys), 500):
            part = keys[i:i + 500]
            q = sql.replace("(?)", "(" + ",".join("?" * len(part)) + ")")
            out.extend(self.db.execute(q, (*extra, *part)).fetchall())
        return out

    def find_conv(self, hs: list[str]) -> tuple[str | None, int]:
        """Conversazione dell'ultimo hash noto della catena, e la sua posizione (-1 se nessuno)."""
        with self.lock:
            rows = self._in("SELECT h, conv, idx FROM chains WHERE h IN (?)", hs)
        if not rows:
            return None, -1
        best = max(rows, key=lambda r: r[2])
        return best[1], best[2]

    def add_chain(self, conv: str, hs: list[str]) -> None:
        with self.lock:
            self.db.executemany("INSERT OR IGNORE INTO chains VALUES(?,?,?)", [(h, conv, i) for i, h in enumerate(hs)])

    def has_successor(self, conv: str, idx: int) -> bool:
        with self.lock:
            return self.db.execute("SELECT 1 FROM chains WHERE conv=? AND idx=? LIMIT 1",
                                   (conv, idx + 1)).fetchone() is not None

    def archive_many(self, rows: list[tuple], *, twin=False) -> None:
        with self.lock:
            if rows:
                # A rid that did not exist before the batch is new: drop membership keys left by an
                # older partial state (a deleted first owner without its keys), so they cannot resolve
                # the new row for a different conversation.
                existing = {r[0] for r in self.db.execute(
                    "SELECT rid FROM archive WHERE rid IN (%s)" % ",".join("?" * len(rows)),
                    [r[0] for r in rows])}
                for rid, *_ in rows:
                    if rid not in existing:
                        self.db.execute("DELETE FROM kv WHERE k LIKE 'twin-member:%:' || ?", (rid,))
            self.db.executemany("INSERT OR IGNORE INTO archive VALUES(?,?,?,?,?,?,?,?)", rows)
            if twin:
                # Grant membership only from content actually submitted by this conversation. The global
                # archive row remains raw and immutable; a guessed foreign id alone grants no access.
                self.db.executemany(
                    "INSERT OR IGNORE INTO kv(k, v) "
                    "SELECT 'twin-member:' || ? || ':' || rid, '1' FROM archive "
                    "WHERE rid=? AND idx=? AND role IS ? AND name IS ? AND content IS ?",
                    [(conv, rid, idx, role, name, content)
                     for rid, conv, idx, role, name, content, tokens, created in rows])

    def set_chain(self, rows, replace: bool = True) -> None:
        """Gli id d'archivio raggiungibili come «richiesta in corso», con il loro indice (vedi chain_ok):
        sostituiti a ogni richiesta. Accetta coppie (rid, idx) oppure soli rid (indice -1 = nessun indice
        coperto, cioè solo appartenenza). `replace=False` aggiunge all'ambito senza azzerarlo: serve a chi
        popola l'archivio fuori da `prepare` (banchi, replay di tracce reali) per dichiarare che quei
        blocchi appartengono al prefisso inviato ora."""
        pairs = [(r, -1) if isinstance(r, str) else (r[0], r[1]) for r in rows]
        with self.lock:
            if replace:
                self.db.execute("DELETE FROM cur_chain")
            self.db.executemany("INSERT OR IGNORE INTO cur_chain VALUES(?,?)", pairs)
            # chi mette in cache qualcosa che dipende dall'ambito (recall2.Structure.calls) deve poter
            # vedere che la catena è cambiata
            self.chain_epoch += 1

    def in_chain(self, rid: str) -> bool:
        if not rid:
            return False
        with self.lock:
            return self.db.execute("SELECT 1 FROM cur_chain WHERE rid=? LIMIT 1", (rid,)).fetchone() is not None

# Membership clause of the twin protocol. With the protocol OFF it is never added: the released query,
    # its access plan and the order of blocks tied on `idx` must stay exactly as they are, or a request that
    # the baseline answers with two recall hits can come back empty (third review, functional BLOCKER 1).
    _MEMBER = " OR EXISTS (SELECT 1 FROM kv WHERE k='twin-member:' || ? || ':' || %s)"

    def chain_covers(self, idx: int) -> bool:
        """La richiesta in corso ha un proprio record a questo indice? (dove la catena ha autorità)"""
        with self.lock:
            return self.db.execute("SELECT 1 FROM cur_chain WHERE idx=? LIMIT 1", (idx,)).fetchone() is not None

    def scope_ok(self, rid: str, idx: int, max_idx: int | None) -> bool:
        """Lo stesso ambito di chain_ok, per i controlli in Python (lettura per id)."""
        if self.in_chain(rid):
            return True
        if self.chain_covers(idx):
            return False
        return max_idx is None or idx < max_idx

    def get(self, rid: str, conv: str | None = None, *, twin: bool = False):
        with self.lock:
            if conv and twin:
                return self.db.execute("SELECT rid, ?, idx, role, name, content, tokens FROM archive "
                                       "WHERE rid=? AND (conv=?" + (self._MEMBER % "archive.rid") + ")",
                                       (conv, rid, conv, conv)).fetchone()
            if conv:
                return self.db.execute("SELECT rid, conv, idx, role, name, content, tokens FROM archive "
                                       "WHERE rid=? AND conv=?", (rid, conv)).fetchone()
            return self.db.execute("SELECT rid, conv, idx, role, name, content, tokens FROM archive WHERE rid=?",
                                   (rid,)).fetchone()

    def search(self, conv: str, query: str, limit: int = 5, max_idx: int | None = None, *, twin: bool = False):
        """Sottostringa esatta (identificatori, percorsi), più recenti prima. max_idx: esclude i messaggi con indice
        >= max_idx (la domanda corrente e i suoi rami fratelli, che il modello vede già)."""
        scope = ("(conv=?" + (self._MEMBER % "archive.rid") + ")") if twin else "conv=?"
        args: tuple = (conv, conv) if twin else (conv,)
        with self.lock:
            return self.db.execute(
                "SELECT rid, idx, role, name, content, tokens FROM archive WHERE " + scope +
                " AND instr(lower(content), "
                "lower(?)) > 0 AND " + chain_ok() + " ORDER BY idx DESC LIMIT ?",
                args + (query, 10 ** 9 if max_idx is None else max_idx, limit)).fetchall()

    def search_literal(self, conv: str, needle: str, limit: int = 40, max_idx: int | None = None):
        """Pezzi che contengono `needle` come SOTTOSTRINGA letterale (pre-caricamento su corrispondenza
        esatta). FTS5 spezza gli identificatori sui separatori, quindi una ricerca a indice non garantisce la
        corrispondenza esatta: qui serve proprio quella. `search` sopra cerca senza distinguere maiuscole e
        minuscole e consegna i più recenti prima; questa distingue (un identificatore è sensibile alle
        maiuscole) e consegna in ordine di messaggio, perché la cronologia va letta dal più vecchio.
        Stesso filtro di catena del recall. -> righe (rid, idx, role, name, content, tokens)."""
        n = (needle or "").strip()
        if len(n) < 3:
            return []
        with self.lock:
            return self.db.execute(
                "SELECT rid, idx, role, name, content, tokens FROM archive WHERE conv=? AND "
                + chain_ok("idx", "rid") + " AND instr(content, ?) > 0 ORDER BY idx LIMIT ?",
                (conv, 10 ** 9 if max_idx is None else max_idx, n, limit)).fetchall()


    def search_fts(self, conv: str, query: str, limit: int = 20, max_idx: int | None = None, *, twin: bool = False):
        """FTS5 con ranking bm25 sulle parole della domanda (OR): i pezzi con più parole/più rare prima."""
        if not self.fts:
            return []
        terms = [t for t in re.findall(r"\w+", query or "") if len(t) > 1][:16]
        if not terms:
            return []
        q = " OR ".join('"%s"' % t.replace('"', "") for t in terms)
        scope = ("(a.conv=?" + (self._MEMBER % "a.rid") + ")") if twin else "a.conv=?"
        args: tuple = (q, conv, conv) if twin else (q, conv)
        with self.lock:
            try:
                return self.db.execute(
                    "SELECT a.rid, a.idx, a.role, a.name, a.content, a.tokens FROM archive_fts f "
                    "JOIN archive a ON a.rowid = f.rowid WHERE archive_fts MATCH ? AND " + scope + " AND "
                    + chain_ok("a.idx", "a.rid") + " "
                    "ORDER BY bm25(archive_fts) LIMIT ?",
                    args + (10 ** 9 if max_idx is None else max_idx, limit)).fetchall()
            except sqlite3.OperationalError:
                return []

    def search_fts_scored(self, conv: str, terms: list[str], limit: int = 50, max_idx: int | None = None,
                          *, twin: bool = False):
        """FTS5 OR dei termini dati -> righe (rid, idx, role, name, content, tokens, score) con score = -bm25 (più
        alto = più pertinente), ordinate per score e poi per idx (deterministico)."""
        if not self.fts or not terms:
            return []
        q = " OR ".join('"%s"' % t.replace('"', "") for t in terms if t)
        scope = ("(a.conv=?" + (self._MEMBER % "a.rid") + ")") if twin else "a.conv=?"
        args: tuple = (q, conv, conv) if twin else (q, conv)
        with self.lock:
            try:
                rows = self.db.execute(
                    "SELECT a.rid, a.idx, a.role, a.name, a.content, a.tokens, -bm25(archive_fts) AS s "
                    "FROM archive_fts f JOIN archive a ON a.rowid = f.rowid WHERE archive_fts MATCH ? AND " + scope +
                    " AND " + chain_ok("a.idx", "a.rid") + " ORDER BY s DESC, a.idx DESC LIMIT ?",
                    args + (10 ** 9 if max_idx is None else max_idx, limit)).fetchall()
            except sqlite3.OperationalError:
                return []
        return rows

    # ---------- punti fermi / usa e getta ----------
    def pins(self, conv: str, active_only: bool = True):
        with self.lock:
            return self.db.execute("SELECT id, idx, text, created, active FROM pins WHERE conv=?" +
                                   (" AND active=1" if active_only else "") + " ORDER BY idx, id", (conv,)).fetchall()

    def has_pin(self, conv: str, idx: int, text: str) -> bool:
        with self.lock:
            return self.db.execute("SELECT 1 FROM pins WHERE conv=? AND idx=? AND text=?",
                                   (conv, idx, text)).fetchone() is not None

    def add_pin(self, conv: str, idx: int, text: str) -> int:
        with self.lock:
            return self.db.execute("INSERT INTO pins(conv, idx, text, created, active) VALUES(?,?,?,?,1)",
                                   (conv, idx, text, time.time())).lastrowid

    def update_pin(self, pid: int, text: str | None = None, active: bool | None = None,
                   conv: str | None = None) -> bool:
        """Update or deactivate a pin OF THIS CONVERSATION. Without a matching conversation nothing is
        written and the answer is False, so the marks API returns 404 instead of editing a foreign pin."""
        with self.lock:
            if conv is not None and self.db.execute("SELECT 1 FROM pins WHERE id=? AND conv=?",
                                                    (pid, conv)).fetchone() is None:
                return False
            where = " WHERE id=?" + (" AND conv=?" if conv is not None else "")
            args: tuple = (pid,) if conv is None else (pid, conv)
            if text is not None:
                self.db.execute("UPDATE pins SET text=?" + where, (text, *args))
            if active is not None:
                self.db.execute("UPDATE pins SET active=?" + where, (1 if active else 0, *args))
            return self.db.execute("SELECT 1 FROM pins" + where, args).fetchone() is not None

    def drops(self, conv: str) -> set[int]:
        with self.lock:
            return {r[0] for r in self.db.execute("SELECT idx FROM drops WHERE conv=?", (conv,))}

    def add_drop(self, conv: str, idx: int) -> None:
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO drops VALUES(?,?,?)", (conv, idx, time.time()))

    def del_drop(self, conv: str, idx: int) -> None:
        with self.lock:
            self.db.execute("DELETE FROM drops WHERE conv=? AND idx=?", (conv, idx))

    def user_messages(self, conv: str):
        with self.lock:
            return self.db.execute("SELECT idx, content FROM archive WHERE conv=? AND role='user' ORDER BY idx",
                                   (conv,)).fetchall()

    def segment_pins(self, conv: str, seg: int) -> str | None:
        with self.lock:
            r = self.db.execute("SELECT pins_msg FROM segments WHERE conv=? AND seg=?", (conv, seg)).fetchone()
        return r[0] if r else None

    def set_segment_pins(self, conv: str, seg: int, pins_msg: str | None) -> None:
        with self.lock:
            self.db.execute("UPDATE segments SET pins_msg=? WHERE conv=? AND seg=?", (pins_msg, conv, seg))

    def del_masks(self, keys: list[str]) -> None:
        with self.lock:
            self._in("DELETE FROM masks WHERE h IN (?)", keys)

    def add_fileops(self, rows: list[tuple]) -> int:
        """rows: (conv, idx, call_id, op, path, outcome, rid_args, rid_out, head). -> righe nuove."""
        with self.lock:
            before = self.db.total_changes
            self.db.executemany("INSERT OR IGNORE INTO fileops VALUES(?,?,?,?,?,?,?,?,?)", rows)
            return self.db.total_changes - before

    def fileops(self, conv: str, path: str, max_idx: int | None = None):
        """Storia delle operazioni su un file, nello stesso ambito del resto del recall. Devono essere in
        ambito ENTRAMBI gli estremi della riga: con `rid_out` solo, due rami con lo stesso risultato
        generico («Successfully wrote file») hanno lo stesso id d'uscita e la riga del ramo abbandonato
        passava portando il suo percorso (rilievo HIGH della revisione di sicurezza)."""
        p = (path or "").strip()
        mi = 10 ** 9 if max_idx is None else max_idx
        with self.lock:
            return self.db.execute(
                "SELECT idx, op, path, outcome, rid_args, rid_out, head FROM fileops WHERE conv=? AND "
                + chain_ok("idx", "rid_out") + " AND " + chain_ok("idx", "rid_args") + " AND "
                "(path=? OR path LIKE ? OR ? LIKE '%' || path) ORDER BY idx",
                (conv, mi, mi, p, "%" + p, p)).fetchall()

    def anchor(self, conv: str, seg: int):
        with self.lock:
            return self.db.execute("SELECT idx, phash, file, tokens FROM anchors WHERE conv=? AND seg=?",
                                   (conv, seg)).fetchone()

    def set_anchor(self, conv: str, seg: int, idx: int, phash: str, file: str, tokens: int) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO anchors VALUES(?,?,?,?,?,?,?)",
                            (conv, seg, idx, phash, file, tokens, time.time()))

    # ---------- autosalvataggi (autosave.py) ----------
    AS_COLS = ("file", "conv", "seg", "phash", "plen", "tokens", "bytes", "n_saved", "created", "last_used", "deleted")

    def kv_get(self, k: str):
        with self.lock:
            r = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return r[0] if r else None

    def kv_set(self, k: str, v: str) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (k, v))

    def add_autosave(self, file, conv, seg, phash, plen, tokens, nbytes, n_saved) -> None:
        now = time.time()
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO autosaves VALUES(?,?,?,?,?,?,?,?,?,?,NULL)",
                            (file, conv, seg, phash, plen, tokens, nbytes, n_saved, now, now))

    def autosaves(self, active_only: bool = True) -> list[dict]:
        """Autosalvataggi, il più recente (creato o usato) per primo."""
        with self.lock:
            rows = self.db.execute("SELECT %s FROM autosaves %s ORDER BY max(created, coalesce(last_used, 0)) DESC"
                                   % (",".join(self.AS_COLS), "WHERE deleted IS NULL" if active_only else "")
                                   ).fetchall()
        return [dict(zip(self.AS_COLS, r)) for r in rows]

    def autosave_with_phash(self, phash: str):
        with self.lock:
            return self.db.execute("SELECT file FROM autosaves WHERE phash=? AND deleted IS NULL",
                                   (phash,)).fetchone()

    def autosave_state(self, file: str) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT phash, plen, tokens, conv, seg FROM autosaves WHERE file=?", (file,)).fetchone()
        return dict(zip(("phash", "plen", "tokens", "conv", "seg"), r)) if r else None

    def autosave_used(self, file: str) -> None:
        with self.lock:
            self.db.execute("UPDATE autosaves SET last_used=? WHERE file=?", (time.time(), file))

    def autosave_deleted(self, file: str) -> None:
        with self.lock:
            self.db.execute("UPDATE autosaves SET deleted=? WHERE file=?", (time.time(), file))

    def masks_for(self, hs: list[str], conv: str | None = None) -> dict[str, tuple[str, int]]:
        prefix = "twin:" + conv + ":" if conv else ""
        with self.lock:
            rows = self._in("SELECT h, rid, tokens FROM masks WHERE h IN (?)", [prefix + h for h in hs])
        return {h[len(prefix):]: (rid, n) for h, rid, n in rows}

    def masks_saved(self, hs: list[str], conv: str | None = None) -> int:
        prefix = "twin:" + conv + ":" if conv else ""
        with self.lock:
            r = self._in("SELECT coalesce(sum(saved), 0) FROM masks WHERE h IN (?)", [prefix + h for h in hs])
        return sum(x[0] or 0 for x in r)

    def add_masks(self, rows: list[tuple], *, scoped=False) -> None:
        """rows: (h, conv, idx, rid, tokens, created[, saved]); legacy OFF keys stay unchanged."""
        if scoped:
            rows = [("twin:" + r[1] + ":" + r[0], *r[1:]) for r in rows]
        with self.lock:
            self.db.executemany("INSERT OR IGNORE INTO masks(h, conv, idx, rid, tokens, created, saved) "
                                "VALUES(?,?,?,?,?,?,?)", [tuple(r) + (None,) * (7 - len(r)) for r in rows])

    def segments(self, conv: str):
        with self.lock:
            return self.db.execute("SELECT seg, cut_idx, cut_h, notes_msg, kind FROM segments WHERE conv=? "
                                   "ORDER BY seg DESC", (conv,)).fetchall()

    def add_segment(self, conv, seg, cut_idx, cut_h, notes_msg, kind) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO segments(conv, seg, cut_idx, cut_h, notes_msg, kind, created) "
                            "VALUES(?,?,?,?,?,?,?)",
                            (conv, seg, cut_idx, cut_h, notes_msg, kind, time.time()))

    def inserts_for(self, conv: str, items: list[tuple[str, str]], *, twin: bool = False) -> dict[str, dict]:
        """Eventi interni da reinserire, SOLO di questa conversazione: l'hash della catena non la
        contiene, e due sessioni con lo stesso prefisso condividono quegli hash (vedi
        `_migrate_keys`).

        `items` è (hash della catena, fingerprint del prefisso esatto): la riga viene riletta solo se
        entrambe combaciano. Una riga legacy senza `rh` (o con un altro ramo che condivide l'hash
        canonico) non è verificabile e non viene riprodotta.

        Protocol ON (twin): gli insert vivono nella namespace "twin:<conv>:" della conversazione gemella
        (`_twin_conv`), non in quella del messaggio; il prefisso è aggiunto qui.
        """
        prefix = ("twin:" + conv + ":") if (twin and conv) else ""
        wanted = {(prefix + h, rp) for h, rp in items}
        with self.lock:
            rows = self._in("SELECT h, msgs, strip_content, strip_reasoning, rh FROM inserts "
                            "WHERE conv=? AND h IN (?)", [prefix + h for h, _ in items], (conv,))
        return {h[len(prefix):]: {"msgs": json.loads(m), "strip_content": sc or "", "strip_reasoning": sr or ""}
                for h, m, sc, sr, rp in rows if (h, rp) in wanted}

    def add_insert(self, h, conv, msgs, strip_content="", strip_reasoning="", rh=None, *, scoped=False) -> None:
        if scoped:
            h = "twin:" + conv + ":" + h
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO inserts VALUES(?,?,?,?,?,?,?)",
                            (h, conv, json.dumps(msgs, ensure_ascii=False), strip_content, strip_reasoning, rh,
                             time.time()))

    def has_conv(self, conv: str) -> bool:
        with self.lock:
            return self.db.execute("SELECT 1 FROM chains WHERE conv=? LIMIT 1", (conv,)).fetchone() is not None

    # ---------- twin protocol v1 (twin.py) ----------
    # Every read below tolerates a store where the protocol was never activated: the extension tables are
    # created on activation (see twin_schema), so a dashboard or a tool that inspects an off archive finds
    # nothing instead of failing. Every write creates the schema first.
    def twin_facts(self, conv: str, active_only: bool = True, limit: int | None = None):
        """Fact rows by key for recall, or newest first for a bounded state-register page."""
        query = "SELECT id, key, value, src, idx, created, active FROM twin_facts WHERE conv=?" + \
                (" AND active=1" if active_only else "")
        args: tuple = (conv,)
        if limit is None:
            query += " ORDER BY key, id"
        else:
            query += " ORDER BY id DESC LIMIT ?"
            args += (max(0, int(limit)),)
        with self.lock:
            try:
                return self.db.execute(query, args).fetchall()
            except sqlite3.OperationalError:
                return []

    def twin_facts_count(self, conv: str) -> int:
        """Count active facts without materializing their values in Python."""
        with self.lock:
            try:
                return self.db.execute("SELECT count(*) FROM twin_facts WHERE conv=? AND active=1",
                                       (conv,)).fetchone()[0]
            except sqlite3.OperationalError:
                return 0

    def twin_fact_seen(self, conv: str, idx: int, ord: int, off: int, key: str, value: str, src: str) -> bool:
        """Has this exact mark already been applied? Identity is WHERE it was written -- the client index,
        the internal response within the request and the offset inside that text -- together with the
        triple, so a value that comes back after being replaced is a new mark, not a rescan of the old one
        (third review, functional HIGH 7). Keeps the scan idempotent."""
        with self.lock:
            try:
                return self.db.execute("SELECT 1 FROM twin_facts WHERE conv=? AND idx=? AND ord=? AND off=? "
                                       "AND key=? AND value=? AND src=? LIMIT 1",
                                       (conv, idx, ord, off, key, value, src)).fetchone() is not None
            except sqlite3.OperationalError:
                return False

    def twin_add_fact(self, conv: str, key: str, value: str, src: str, idx: int, ord: int = 0,
                      off: int = 0) -> tuple:
        """Record a fact in force. A fact with the same key replaces the previous one, which stays in the
        archive with active=0 (nothing is ever deleted). -> (new id, number of superseded rows).

        One transaction: a failed insert must not leave the conversation without an active value for the
        key it was replacing (third review, functional MEDIUM 17)."""
        self.twin_schema()
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                n = self.db.execute("UPDATE twin_facts SET active=0 WHERE conv=? AND key=? AND active=1",
                                    (conv, key)).rowcount
                cur = self.db.execute("INSERT INTO twin_facts(conv, key, value, src, idx, created, active, ord, off) "
                                      "VALUES(?,?,?,?,?,?,1,?,?)",
                                      (conv, key, value, src, idx, time.time(), ord, off))
            except Exception:
                self.db.execute("ROLLBACK")
                raise
            self.db.execute("COMMIT")
            return cur.lastrowid, max(0, n or 0)

    def twin_marks(self, conv: str) -> dict:
        """-> {rid: kind} for the drop/failed marks accepted in this conversation."""
        with self.lock:
            try:
                rows = self.db.execute("SELECT rid, kind FROM twin_marks WHERE conv=? ORDER BY kind",
                                       (conv,)).fetchall()
            except sqlite3.OperationalError:
                return {}
            out = {}
            for rid, kind in rows:
                if rid not in out or kind == "failed":
                    out[rid] = kind
            return out

    def twin_add_mark(self, conv: str, rid: str, kind: str, idx: int) -> bool:
        """-> True when the mark is new (so the caller logs it once)."""
        self.twin_schema()
        with self.lock:
            cur = self.db.execute("INSERT OR IGNORE INTO twin_marks(conv, rid, kind, idx, created) VALUES(?,?,?,?,?)",
                                  (conv, rid, kind, idx, time.time()))
            return bool(cur.rowcount)

    def twin_keys(self, conv: str, rids: list[str]) -> dict:
        """``{rid: [terms]}`` for the keyword sets already decided in this conversation."""
        if not rids:
            return {}
        with self.lock:
            try:
                rows = self._in("SELECT rid, keys FROM twin_keys WHERE conv=? AND rid IN (?)", list(rids), (conv,))
            except sqlite3.OperationalError:
                return {}
        out = {}
        for rid, keys in rows:
            try:
                out[rid] = json.loads(keys)
            except (ValueError, TypeError):
                pass
        return out

    def twin_set_keys(self, conv: str, rid: str, keys: list) -> None:
        """Remember the keywords of a block. Decided ONCE, like the language and the tool names: the archive
        keeps growing, so recomputing them would change a placeholder already in the prompt and throw away
        the engine's prefix cache from that position on."""
        self.twin_schema()
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO twin_keys(conv, rid, keys, created) VALUES(?,?,?,?)",
                            (conv, rid, json.dumps(list(keys), ensure_ascii=False), time.time()))

    def term_docs(self, terms: list[str], conv: str = "") -> dict:
        """Document frequency of the given terms, over the blocks of THIS conversation only.

        ``archive_vocab`` would answer over the WHOLE shared archive, so another conversation could change
        this one's keywords simply by archiving documents, and read relative frequencies back out of the
        markers it gets (third review, security MEDIUM 12). The count is therefore taken from the archive
        rows of this conversation, through the same FTS index, one bounded query per term.
        """
        if not self.fts or not terms:
            return {}
        out = {}
        with self.lock:
            for t in terms:
                if not t:
                    continue
                try:
                    row = self.db.execute(
                        "SELECT count(*) FROM archive_fts f JOIN archive a ON a.rowid = f.rowid "
                        "WHERE archive_fts MATCH ? AND a.conv=?", ('"%s"' % t.replace('"', ""), conv)).fetchone()
                except sqlite3.OperationalError:
                    return {}
                out[t] = int((row or (0,))[0] or 0)
        return out

    def stats(self, conv: str) -> dict:
        with self.lock:
            a = self.db.execute("SELECT count(*), coalesce(sum(tokens),0) FROM archive WHERE conv=?", (conv,)).fetchone()
            m = self.db.execute("SELECT count(*), coalesce(sum(tokens),0), coalesce(sum(saved),0) FROM masks "
                                "WHERE conv=?", (conv,)).fetchone()
        return {"archived": a[0], "archived_tokens": a[1], "masked": m[0], "masked_tokens": m[1],
                "masked_saved_est": m[2], "segments": len(self.segments(conv))}


@dataclasses.dataclass
class Prepared:
    conv: str
    messages: list            # prompt fisico (lista messaggi OpenAI da mandare a Strata)
    tools: list | None
    hs: list[str]
    seg: int                  # 0 = nessun segmento
    est_tokens: int           # stima del prompt fisico
    virtual_tokens: int       # stima della storia completa del client (senza masking/segmenti)
    events: list[dict]
    masked: int
    masked_tokens: int            # token ARCHIVIATI dei pezzi nascosti (testo originale)
    masked_saved: int = 0         # riduzione fisica misurata (somma dei Δ dei pacchetti)
    response_limit: int | None = None  # generation ceiling after prepare; final window guard may lower it further
    catalog: dict = dataclasses.field(default_factory=dict)      # strumenti caricabili con lo strumento tools
    invalidated: dict = dataclasses.field(default_factory=dict)  # token di cache invalidati e causa
    recall_name: str = RECALL_NAME     # nomi degli strumenti del proxy in questa conversazione
    tools_name: str = TOOLS_NAME
    lang: str = "it"                   # 0.3.1: lingua dei testi del proxy in questa conversazione
    recall_aliases: frozenset = frozenset((RECALL_NAME, LEGACY_RECALL_NAME))  # chiamate risolte come recall
    tools_aliases: frozenset = frozenset((TOOLS_NAME, LEGACY_TOOLS_NAME))
    # issue #90, modo separazione (tools_paging_native_split): array `tools` da mandare al motore = catalogo
    # reso + schemi COMPLETI dei caricati. `tools` sopra resta la lista RESA nel prompt, cioè quella che contano
    # la finestra, la stima e l'invalidazione. None = separazione non attiva (nessun campo nuovo nel corpo).
    grammar_tools: list | None = None
    twin: str = ""                     # twin protocol version in force in this conversation ("" = off)
    # The catalog the ENGINE renders when the client overrides it through `chat_template_kwargs.tools`
    # (render.prompt_tools gives the override precedence). With the protocol on, that list is the one the
    # schema policy must have passed, and the one the occupancy figure must count. None = no override.
    kw_tools: list | None = None
    # Arguments of the LAST build() of this request, so the fixed prefix can be rebuilt when an
    # intermediate mark changes what must be hidden (third review, functional HIGH 3).
    build_args: tuple | None = None


class Manager:
    """Decide e applica masking/segmenti; esegue recall. `upstream` (facoltativo) serve solo per le note,
    il sigillo e il SAVE: oggetto con .chat(body)->dict e .slot(action, filename)->dict."""

    def __init__(self, cfg: Config, store: Store, counter: TokenCounter, journal: Journal):
        self.cfg, self.store, self.tc, self.journal = cfg, store, counter, journal
        self.kw: dict = {}        # kwargs del template della richiesta corrente (reasoning_effort, ...)
        self._fileops_seen: dict[str, int] = {}
        self.shorten_tools = ToolShortener(cfg.tooldefs_desc_max, cfg.tooldefs_param_max, cfg.tooldefs_keep)
        self.pager = ToolPager(tuple(cfg.tools_core) + (RECALL_NAME, LEGACY_RECALL_NAME, TOOLS_NAME, LEGACY_TOOLS_NAME,
                                                        cfg.recall_tool_name, cfg.tools_tool_name))
        # nomi degli strumenti del proxy nella conversazione corrente (impostati da prepare)
        self.rn, self.tn = cfg.recall_tool_name or RECALL_NAME, cfg.tools_tool_name or TOOLS_NAME
        # lingua dei testi del proxy nella conversazione corrente (impostata da prepare; 0.3.1)
        self.lang = norm_lang(cfg.prompt_language)
        # ricevute estese nella conversazione corrente (impostata da prepare; 0.3.22)
        self.rich = bool(cfg.rich_receipts)
        self._last_phys: dict = {}   # conv -> ultimo prompt fisico (misura dei token di cache invalidati)
        # issue #90: qualifica del motore per la separazione catalogo-reso / array-di-grammatica (una volta)
        self._split_gate = NativeSplitGate(cfg, journal)
        self._tool_heads_fp: dict = {}   # conv -> impronta dell'elenco strumenti già registrato (evento tool_heads)
        self.question = ""           # ultima domanda dell'utente (recall_leaf_select), impostata dal server
        # ProfileProxy sets the concrete model here. Empty preserves the legacy hashes and conversation ids.
        self.conversation_namespace = ""
        # twin protocol v1: version in force in the CURRENT conversation ("" = off), state block and keyword
        # cache of the current request. All set by prepare; nothing is read anywhere else.
        self.twin = ""
        self._twin_state = ""
        self._twin_conv = ""             # conversation of the current request (keyword memory)
        self._conv = ""                  # conversation of the current request, in both modes
        self._twin_remaining = [TWIN_MARKS_PER_SCAN]   # mark allowance left for the current request
        self._twin_keys: dict = {}       # rid -> keywords already computed in this request
        self._twin_super: dict = {}      # rid -> rid that superseded it, in this request
        self._twin_prov: dict = {}       # rid -> provenance, in this request

    def L(self, it: str, en: str) -> str:
        """Testo nella lingua della conversazione corrente."""
        return it if self.lang == "it" else en

    def prompt_lang(self, conv: str, existed: bool) -> str:
        """Lingua dei testi del proxy per la conversazione (0.3.1). Scelta alla prima richiesta e ricordata (kv), come i
        nomi degli strumenti: conversazione già nell'archivio senza lingua registrata = nata prima della 0.3.1 ->
        italiano (prefisso identico byte per byte); conversazione nuova -> Config.prompt_language."""
        key = LANG_KEY + conv
        v = self.store.kv_get(key)
        if v in ("it", "en"):
            return v
        lang = "it" if existed else norm_lang(self.cfg.prompt_language)
        self.store.kv_set(key, lang)
        return lang

    def receipt_detail(self, conv: str, existed: bool) -> bool:
        """Ricevute estese per la conversazione (0.3.22), con la stessa regola della lingua: la scelta è fatta alla
        prima richiesta e ricordata (kv). Una conversazione che ha già un archivio ma nessuna scelta registrata è
        nata prima: conserva le ricevute con cui è stata mascherata, prefisso identico byte per byte."""
        key = RECEIPTS_KEY + conv
        v = self.store.kv_get(key)
        if v in ("rich", "plain"):
            return v == "rich"
        rich = bool(self.cfg.rich_receipts) and not existed
        self.store.kv_set(key, "rich" if rich else "plain")
        return rich

    # ---------- twin protocol v1 ----------
    def conv_of(self, req: dict, hint: str | None = None) -> tuple[str, bool, list[str]]:
        """(conversation, whether it was already born, chain) WITHOUT writing anything.

        The same resolution ``prepare`` does, so a read-only validation never decides on a different
        conversation than the request will actually use.
        """
        msgs = list(req.get("messages") or [])
        hs = chain(msgs, req.get("tools") or None)
        conv, _known = self.store.find_conv(hs)
        if hint:
            conv = "c-" + H((self.conversation_namespace + "\0" + hint) if self.conversation_namespace else hint)[:16]
        if conv is None:
            return "", False, hs
        return conv, self.store.has_conv(conv) or self.store.kv_get(LANG_KEY + conv) is not None, hs

    def twin_precheck(self, req: dict, hint: str | None = None, twin: str | None = None) -> None:
        """Run the boundary policy BEFORE anything is sent and before any response header is committed.

        The documented refusal of a protocol marker in a structural position is HTTP 400 on every API,
        streaming included; discovering it after a 200 and an SSE error event is not the documented
        behavior (third review, functional HIGH 10). Read-only: it resolves the mode exactly as prepare
        will, writes no kv row, no journal line and no schema, and raises :class:`TwinRefused`.
        """
        conv, born, _hs = self.conv_of(req, hint)
        mode = self.twin_mode(conv, born, twin, record=False)
        if not mode:
            return
        saved, self.twin = self.twin, mode
        try:
            self._twin_safe_tools(list(req.get("tools") or []))
            ctk = req.get("chat_template_kwargs")
            if isinstance(ctk, dict) and "tools" in ctk:
                override = ctk.get("tools")
                if isinstance(override, list):
                    self._twin_safe_tools(list(override))
                elif override:
                    raise TwinRefused("chat_template_kwargs.tools must be a list of tool definitions")
            for m in req.get("messages") or []:
                if isinstance(m, dict):
                    self._twin_safe_call_ids(m)
        finally:
            self.twin = saved

    def twin_mode(self, conv: str, existed: bool, header=None, *, record: bool = True) -> str:
        """Protocol version in force for this conversation: ``"v1"`` or ``""``.

        Same rule as the language and the receipts: the choice is made at the FIRST request and remembered
        (kv), so a conversation already archived never changes prefix. A conversation that has an archive but
        no recorded choice was born before the protocol existed and stays off forever.

        Handshake: ``Config.twin_protocol`` (global or per profile) or, with ``twin_accept_header`` on, the
        ``X-Mnemonic-Twin`` request header. An unknown value = protocol off plus one journal event.

        ``record=False`` resolves the same answer read-only, for the boundary precheck: no kv row, no
        journal line, no schema.
        """
        key = twinp.KV_PREFIX + conv
        v = self.store.kv_get(key)
        if v is not None:
            if v not in (twinp.VERSION, twinp.OFF) and record:
                self._twin_refuse("twin_unknown_version", conv=conv, source="stored", value=v[:40],
                                  known=[twinp.VERSION], note="unknown stored version; the protocol stays off",
                                  fingerprint=H(v))
            if v == twinp.VERSION:
                if record:
                    self.store.twin_schema()
                return twinp.VERSION
            return ""
        mode, source = "", ""
        want = str(self.cfg.twin_protocol or "").strip()
        if want:
            mode, source = twinp.normalize(want), "config"
            if not mode and record:
                self.journal.log("twin_unknown_version", conv=conv, source="config", value=want[:40],
                                 known=[twinp.VERSION],
                                 note="twin_protocol: unknown version; the protocol stays off")
        if not want and self.cfg.twin_accept_header and str(header or "").strip():
            mode, source = twinp.normalize(header), "header"
            if not mode and record:
                self.journal.log("twin_unknown_version", conv=conv, source="header", value=str(header)[:40],
                                 known=[twinp.VERSION],
                                 note="%s: unknown version; the protocol stays off" % twinp.HEADER)
        if mode and existed:
            # The conversation predates this choice: its prefix must not change under it.
            if record:
                self.journal.log("twin_legacy_conversation", conv=conv, version=mode, source=source,
                                 note="conversation already archived without the protocol: it stays off")
            mode = ""
        if not record:
            return mode
        if mode or want or (self.cfg.twin_accept_header and str(header or "").strip()):
            self.store.kv_set(key, mode or twinp.OFF)
        if mode:
            self.store.twin_schema()     # the extension tables exist only once the protocol is in force
            self.journal.log("twin_on", conv=conv, version=mode, source=source)
        return mode

    @staticmethod
    def twin_prov(role: str, text: str, name: str = "", *, failed: bool = False) -> str:
        """Provenance of an archived block, from its role and its own text. Deterministic, no semantics.

        ``tool`` -> ``tool_error`` for an accepted ``failed`` mark or a failure anywhere in the output,
        else ``tool_verified`` (the legacy non-twin receipt heuristic is unchanged);
        ``user`` -> ``user``; ``assistant`` and its reasoning/arguments -> ``assistant``; a block the proxy
        itself generated (handoff notes) -> ``note``. ``pin`` is used only by the pins block.
        """
        if role == "tool":
            return "tool_error" if failed or _TWIN_FAIL.search(text or "") else "tool_verified"
        if role == "user":
            return "user"
        return "assistant"

    def twin_keywords(self, rid: str, text: str) -> list:
        """The rarest terms of a block (``twin_keywords``), decided ONCE and remembered.

        The archive keeps growing, so the document frequencies change from one turn to the next. Recomputing
        the terms would change a placeholder that is already in the prompt, and the engine would read the
        whole prompt again from that position: the choice is therefore made the first time a block is
        described and kept (``twin_keys``), exactly like the language and the tool names.
        """
        if rid in self._twin_keys:
            return self._twin_keys[rid]
        conv = self._twin_conv
        if conv:
            known = self.store.twin_keys(conv, [rid])
            if rid in known:
                self._twin_keys[rid] = known[rid]
                return self._twin_keys[rid]
        n = max(0, min(5, int(getattr(self.cfg, "twin_keywords", 0) or 0)))
        cand = twinp.terms_of(text) if n and text else {}
        out = []
        if cand:
            # Only frequencies of THIS block's terms, counted over THIS conversation's own archive.
            probe = sorted(cand, key=lambda t: (-cand[t], t))[:400]
            df = self.store.term_docs(probe, conv)
            out = twinp.keywords(text, lambda t: df.get(t, 0), n)
        self._twin_keys[rid] = out
        if conv:
            self.store.twin_set_keys(conv, rid, out)
        return out

    def twin_supersede(self, msgs: list) -> dict:
        """``{rid of a tool output: rid of the output that superseded it}`` for the whole client history.

        Deterministic criterion only (:func:`ctxproxy.twin.supersede_key`): the same normalized path, or the
        same command run by the same tool. Each id links to its immediate successful successor; a chain
        of links leads to the latest observation. One forward pass, constant work per resource observation.
        An operation whose outcome reads as a failure never supersedes anything (it observed nothing new),
        and a resource we cannot identify is never marked.
        """
        calls, seen = {}, {}
        marks = self.store.twin_marks(self._twin_conv)
        out: dict = {}
        for i, m in enumerate(msgs):
            if m.get("role") == "assistant":
                calls.update(call_info(m))
                continue
            if m.get("role") != "tool":
                continue
            info = calls.get(m.get("tool_call_id"))
            if not info:
                continue
            key = twinp.supersede_key(info["name"], info["path"], info["cmd"])
            if key is None:
                continue
            text = content_text(m.get("content"))
            rid = rid_for(i, m)
            if self.twin_prov("tool", text, info["name"], failed=marks.get(rid) == "failed") == "tool_error":
                continue                      # a failed re-read/re-run is not a newer version of anything
            older = seen.get(key)
            if older is not None:
                out[older] = rid
            seen[key] = rid
        return out

    # ---------- stima ----------
    def piece_tokens(self, text: str) -> int:
        from .render import VISION
        return self.tc.raw(text.replace(VISION, "")) + text.count(VISION) * self.cfg.image_tokens

    def msg_tokens(self, m: dict, keep_reasoning: bool = True, *, stable: bool = False) -> int:
        if self.tc.exact:
            try:
                return self.piece_tokens(message_piece(m, keep_thinking=keep_reasoning))
            except ValueError:
                pass
        count = self.tc.raw if stable else self.tc.count
        n = self.cfg.msg_overhead + count(content_text(m.get("content")))
        n += n_images(m.get("content")) * self.cfg.image_tokens
        for c in m.get("tool_calls") or []:
            f = c.get("function") or {}
            a = f.get("arguments")
            n += 8 + count((f.get("name") or "") + (a if isinstance(a, str) else json.dumps(a, ensure_ascii=False)))
        if keep_reasoning and isinstance(m.get("reasoning_content"), str):
            n += count(m["reasoning_content"]) + 4
        return n

    def tools_tokens(self, tools, *, stable: bool = False) -> int:
        count = self.tc.raw if stable else self.tc.count
        return count(json.dumps(tools, ensure_ascii=False)) if tools else 0

    def tool_heads(self, conv: str, phys: list, tools: list | None, base=(), catalog=(),
                   paging: bool = False) -> dict | None:
        """Evento `tool_heads`: nomi e peso delle definizioni in testa, UNA riga per conversazione e per cambio
        dell'elenco strumenti (toolheads.py). Di sola lettura: non tocca il prompt inviato al motore.

        La testa è il primo pezzo del prompt reso (impalcatura del template + definizioni + sistema). Con il
        tokenizer del pack il conto è esatto e coincide con quello di `estimate`; senza tokenizer è la stima col
        ripiego caratteri/`chars_per_token`, e l'evento lo dichiara in `counting`.
        """
        fp = tools_fingerprint(tools)
        if self._tool_heads_fp.get(conv) == fp:
            return None
        if len(self._tool_heads_fp) > 1024:
            self._tool_heads_fp.clear()
        self._tool_heads_fp[conv] = fp
        try:
            head, sys_text, tdefs = prompt_head(phys, tools, self.kw)
        except (ValueError, KeyError, TypeError, AttributeError):
            return None                       # testa non rappresentabile: niente evento, nessun rumore nel giornale
        exact = self.tc.exact
        if exact:
            defs_n = [self.piece_tokens(def_text(t)) for t in tdefs]
            sys_n = self.piece_tokens(sys_text) if sys_text else 0
            head_n = self.piece_tokens(head)
        else:
            defs_n = [self.tc.count(json.dumps(t, ensure_ascii=False)) for t in tools or []]
            sys_n = self.tc.count(sys_text) if sys_text else 0
            head_n = self.tools_tokens(tools) + sys_n
        rec = tool_heads_payload(fp, [tool_name(t) for t in tools or []], defs_n,
                                 [self.tc.count(tool_desc(t)) for t in tools or []],
                                 head_n, sys_n, exact, paging=paging,
                                 base=[tool_name(t) for t in base or ()], catalog=list(catalog or ()))
        return self.journal.log(TOOL_HEADS_EVENT, conv=conv, **rec)

    def estimate(self, msgs: list, tools) -> tuple[int, list[int]]:
        """-> (totale, token per messaggio). Con il tokenizer del pack: conteggio ESATTO del prompt che Strata
        tokenizza (render_pieces = template Jinja vero, verificato su 421 richieste di nibble2)."""
        if self.tc.exact:
            try:
                per, fixed = [0] * len(msgs), 0
                for i, t in render_pieces(msgs, tools, self.kw):
                    n = self.piece_tokens(t)
                    if i is None:
                        fixed += n
                    else:
                        per[i] += n
                total = fixed + sum(per)
                if self.tc.prompt_template is not None:
                    # Il template del pack scrive un marcatore visivo per immagine: piece_tokens le assegna il
                    # tetto cfg.image_tokens (il numero vero di token lo conosce solo il motore, a richiesta inviata).
                    total = self.piece_tokens(self.tc.prompt_template.render(msgs, tools, self.kw))
                return total, per
            except ValueError:
                pass
        last_user = max((i for i, m in enumerate(msgs) if is_human_user(m)), default=-1)
        keep = [not self.cfg.reasoning_last_turn_only or i > last_user for i in range(len(msgs))]
        per = [self.msg_tokens(m, k) for m, k in zip(msgs, keep)]
        total = self.tools_tokens(tools) + sum(per) + 3
        if self.twin:
            stable = self.tools_tokens(tools, stable=True) + sum(
                self.msg_tokens(m, k, stable=True) for m, k in zip(msgs, keep)) + 3
            total = _TwinEstimate(total, stable)
        return total, per

    # ---------- costruzione del prompt fisico ----------
    def out_placeholder(self, info: dict | None, orig: str, n: int, rid: str, rid_args: str | None = None,
                        kind: str = "tool", marks: dict | None = None) -> str:
        """Segnaposto di un'uscita nascosta: ricevuta tipizzata (paging.typed_receipt) o, se il tipo non è
        riconosciuto o l'opzione è spenta, l'inizio vero dell'uscita. Funzione pura: stesso pezzo -> stesso testo.

        Twin protocol v1 on: the compact structured form (``<|mem …|>``), with provenance and keywords.
        Supersession belongs only to the dynamic trailing index, never to this frozen placeholder.
        The archive id remains usable by ``recall id=…``.
        """
        if self.twin:
            name = (info or {}).get("name") or ""
            marks = self.store.twin_marks(self._twin_conv) if marks is None else marks
            prov = self.twin_prov("tool" if kind == "tool" else "assistant", orig, name,
                                  failed=marks.get(rid) == "failed")
            # `src` quotes the call's own arguments (a path, a command). twin.quote is the stronger guarantee
            # here than the escape: any value containing "|" is quoted AND its pipes are encoded, so foreign
            # text inside a field can neither close the marker nor open a new one.
            return twinp.mem(rid, kind, n, prov, src=origin_text(info, "en") if info else "",
                             keys=self.twin_keywords(rid, orig))
        if self.cfg.typed_receipts:
            failed = outcome((info or {}).get("name") or "", orig) == "fallito"
            kind, rec = typed_receipt(info, orig, failed, rid_args, self.rn, self.lang, self.rich)
            if rec:
                return self.L(OUT_RECEIPT, OUT_RECEIPT_EN).format(origin=origin_text(info, self.lang), n=n, rid=rid,
                                                                  receipt=rec, rn=self.rn)
        return self.L(OUT_PLACEHOLDER, OUT_PLACEHOLDER_EN).format(
            origin=origin_text(info, self.lang), n=n, rid=rid, rn=self.rn,
            head=head_text(orig).replace("\u00bb", "\"").replace("\u00ab", "\""))
    def _segment_for(self, conv: str, hs: list[str]):
        segs = self.store.segments(conv) if conv else []
        for seg, cut_idx, cut_h, notes_msg, kind in segs:
            if 0 < cut_idx <= len(hs) and hs[cut_idx - 1] == cut_h:
                return seg, cut_idx, notes_msg, kind, bool(segs)
        return None, 0, None, None, bool(segs)

    def _masks_for(self, hs):
        return self.store.masks_for(hs, self._twin_conv if self.twin else None)

    def _add_masks(self, rows):
        self.store.add_masks(rows, scoped=bool(self.twin))

    def build(self, msgs: list, hs: list[str], start: int, notes_msg: str | None, pins_msg: str | None = None,
              conv: str = "", twin_state: str | None = None):
        """-> (fisico, origine) dove origine[j] = indice client del messaggio fisico j, o None (testa/interni).

        Twin protocol v1 on: the constant handshake line opens the proxy's own block, every content the proxy
        did NOT write is neutralized (``twin.neutralize``), and ``twin_state`` (index + facts + budget) is
        appended as the last message, which is the end of the stable prefix.
        """
        if not conv:
            conv = self._conv
        masks = self._masks_for(hs[start:] + [h + THINK_SUFFIX for h in hs[start:]]
                                     + [h + ARGS_SUFFIX for h in hs[start:]] + [h + DROP_SUFFIX for h in hs[start:]])
        # gli eventi interni da reinserire sono SOLO di questa conversazione (vedi inserts_for): la
        # chiave non contiene la conversazione e due sessioni con lo stesso prefisso si sarebbero
        # ripetute a vicenda. In twin mode la namespace è quella della conversazione gemella.
        fp_by_h = {h: raw_fp(msgs[:i + 1]) for i, h in enumerate(hs) if i < len(msgs)}
        inserts = self.store.inserts_for(
            self._twin_conv if self.twin else conv,
            [(h, fp_by_h[h]) for h in hs[start:] if h in fp_by_h]
            + [(h + AUTO_SUFFIX, fp_by_h[h]) for h in hs[start:] if h in fp_by_h],
            twin=self.twin)
        if twin_state is None:
            twin_state = self._twin_state        # set once per request by prepare, after the final estimate
        marks = {}
        if self.twin:
            marks = self.store.twin_marks(self._twin_conv)
            for i, m in enumerate(msgs):
                rid = rid_for(i, m)
                if m.get("role") == "tool" and rid in marks:
                    masks.setdefault(hs[i], (rid, self.msg_tokens(m, False, stable=True)))
        phys, origin = [], []
        if notes_msg is not None:
            if msgs and msgs[0].get("role") in ("system", "developer"):
                phys.append(self._twin_safe(msgs[0])); origin.append(0)
            if self.twin:
                phys.append({"role": "user", "content": twinp.HANDSHAKE}); origin.append(None)
            if pins_msg:
                # The pinned points quote the user's own text (and, with a twin pin, an archived tool output):
                # neutralized here, where the proxy presents them as its own block.
                phys.append({"role": "user", "content": twinp.neutralize(pins_msg) if self.twin else pins_msg})
                origin.append(None)
            # Keep the existing segment frame recognizable to clients and tests.
            frame, newline, text = notes_msg.partition("\n")
            labeled = frame + "\n" + self.L(NOTES_PROVENANCE, NOTES_PROVENANCE_EN) + (text if newline else "")
            if self.twin:
                # The segment block quotes the first user request verbatim, the archive index (tool names and
                # arguments) and the handoff notes: all of it is content the proxy did not author.
                labeled = twinp.neutralize(labeled)
            phys.append({"role": "user", "content": labeled})
            origin.append(None)
        elif self.twin:
            # Segment 0: the handshake opens the proxy's block right after the client's system message, so it
            # is a CONSTANT at a fixed position and never invalidates anything after the first request.
            if msgs and msgs[0].get("role") in ("system", "developer") and start == 0:
                phys.append(self._twin_safe(msgs[0])); origin.append(0)
                start = max(start, 1)
            phys.append({"role": "user", "content": twinp.HANDSHAKE}); origin.append(None)
        strip = None
        pend_notes = {}
        calls: dict = {}          # tool_call_id -> call_info (provenienza delle uscite)
        call_aid: dict = {}       # tool_call_id -> id d'archivio degli argomenti
        hidden_to = -1            # scambio usa e getta nascosto: messaggi client fino a questo indice esclusi
        for i in range(start, len(msgs)):
            m = msgs[i]
            if i < hidden_to:
                continue
            if self.twin and strip and m.get("role") == "assistant":
                m = dict(m)
                c = content_text(m.get("content"))
                if strip["strip_content"] and c.startswith(strip["strip_content"]) and not n_images(m.get("content")):
                    m["content"] = c[len(strip["strip_content"]):]
                r = m.get("reasoning_content")
                if strip["strip_reasoning"] and isinstance(r, str) and r.startswith(strip["strip_reasoning"]):
                    m["reasoning_content"] = r[len(strip["strip_reasoning"]):]
            if self.twin:
                # Strip raw internal prefixes before applying the single rendering layer.
                strip = None
                m = self._twin_safe(m)
            if m.get("role") == "assistant":
                calls.update(call_info(msgs[i]))
                if m.get("tool_calls"):
                    a_id = self.args_id(conv, i, msgs[i])
                    call_aid.update({c.get("id"): a_id for c in m["tool_calls"]})
            dk = masks.get(hs[i] + DROP_SUFFIX)
            if dk and is_human_user(m):
                end = self.exchange_end(msgs, i)
                fx = self.exchange_receipts(msgs, i, end, self.lang)
                if self.twin:
                    fx = twinp.neutralize(fx)   # the receipts quote the calls' own arguments
                n_hidden = sum(self.msg_tokens(x, False) for x in msgs[i + 1:end])
                m = {**m, "content": self._image_note(content_text(m.get("content"))) +
                     self.L(DROP_NOTE, DROP_NOTE_EN).format(n=n_hidden, fx=fx or self.L("nessuna chiamata", "no calls"),
                                                            rid=dk[0], rn=self.rn)}
                phys.append(m); origin.append(i)
                hidden_to = end
                strip = None
                continue
            if self.lang != "it" and m.get("role") in ("user", "tool"):
                m = self._image_note_msg(m)
            mk = masks.get(hs[i])
            if mk and m.get("role") == "tool":
                info = calls.get(m.get("tool_call_id"))
                orig = content_text(msgs[i].get("content"))
                m = {**m, "content": self.out_placeholder(info, orig, mk[1], mk[0],
                                                          call_aid.get(m.get("tool_call_id")),
                                                          marks=marks)}
            if m.get("role") == "tool" and m.get("tool_call_id") in pend_notes:
                c0 = m.get("content")
                name, path, rid = pend_notes.pop(m["tool_call_id"])
                res = content_text(msgs[i].get("content"))
                note = call_note_text(name, path, rid, res, self.rn, self.lang)
                if self.twin:
                    note = twinp.neutralize(note)   # the note quotes the tool's own output
                if isinstance(c0, str) or not n_images(c0):
                    m = {**m, "content": note + (c0 if isinstance(c0, str) else content_text(c0))}
                else:
                    # La nota si antepone come parte di testo, le parti restano. Accorciare gli argomenti
                    # di una chiamata non e' un motivo per togliere un'immagine promessa al motore (content_text
                    # qui lascerebbe solo il suo segnaposto <immagine:hash>).
                    m = {**m, "content": [{"type": "text", "text": note}] + list(c0)}
            tk = masks.get(hs[i] + THINK_SUFFIX)
            if tk and m.get("role") == "assistant" and isinstance(m.get("reasoning_content"), str):
                # fix live 4/10: niente segnaposto nel ragionamento (il modello lo imitava al posto di ragionare);
                # il ragionamento vecchio sparisce e basta, resta in archivio
                m = {**m, "reasoning_content": ""}
            if m.get("role") == "assistant" and isinstance(m.get("reasoning_content"), str) \
                    and m["reasoning_content"].lstrip().startswith(THINK_OMITTED_PREFIXES):
                m = {**m, "reasoning_content": ""}   # segnaposti finti scritti dal modello per imitazione
            ak = masks.get(hs[i] + ARGS_SUFFIX)
            if ak and m.get("role") == "assistant" and m.get("tool_calls"):
                _rid = self.args_id(conv, i, msgs[i])
                pend_notes.update(call_notes(msgs[i], _rid))
                m = {**m, "tool_calls": masked_calls(m, _rid, ak[1])}
            if m.get("role") == "assistant" and m.get("tool_calls") and _FAKE_OMIT.search(json.dumps(m["tool_calls"])):
                # segnaposti imitati dal modello dentro i propri comandi: via (non devono fare da esempio)
                m = {**m, "tool_calls": [{**c, "function": {**(c.get("function") or {}), "arguments":
                     _FAKE_OMIT.sub("…", (c.get("function") or {}).get("arguments") or "")}}
                     for c in m["tool_calls"]]}
            if not self.twin and strip and m.get("role") == "assistant":
                # Preserve the legacy OFF transformation order.
                m = dict(m)
                c = content_text(m.get("content"))
                if strip["strip_content"] and c.startswith(strip["strip_content"]) and not n_images(m.get("content")):
                    m["content"] = c[len(strip["strip_content"]):]
                r = m.get("reasoning_content")
                if strip["strip_reasoning"] and isinstance(r, str) and r.startswith(strip["strip_reasoning"]):
                    m["reasoning_content"] = r[len(strip["strip_reasoning"]):]
            strip = None
            phys.append(m); origin.append(i)
            ains = inserts.get(hs[i] + AUTO_SUFFIX)
            if ains:                   # richiamo automatico deciso a quel turno: reinserito identico
                for x in ains["msgs"]:
                    phys.append(self._twin_safe(x)); origin.append(None)
            ins = inserts.get(hs[i])
            if ins:
                for x in ins["msgs"]:
                    phys.append(self._twin_safe_internal(x)); origin.append(None)
                strip = ins
        if self.twin and twin_state:
            # End of the stable prefix: everything the proxy froze (system, handshake, notes, pins, masked
            # blocks) stays byte-identical before this point, so the engine's prefix cache keeps it. The only
            # prefix this block can invalidate is its own text (see docs/twin-protocol.md, "prefix cache").
            phys.append({"role": "user", "content": twin_state}); origin.append(None)
        return phys, origin

    _TWIN_SAFE_ROLES = ("user", "tool", "system", "developer", "assistant")

    def _twin_safe_tools(self, tools):
        """Tool definitions with every protocol marker neutralized in their human-readable text.

        A tool list comes from the client (and, through MCP, from a third party): a description containing
        ``<|budget used=99%|>`` would be read by the model as a statement of the proxy. Only the free-text
        ``description`` fields are touched — never a name, a type or the structure — so the grammar and the
        parsers the engine builds from this array are bit-for-bit the same. Live markers in any other value
        or schema key are rejected rather than silently changing the grammar.
        """
        if not self.twin or not tools:
            return tools

        def walk(node, descriptions=True, names=False):
            if isinstance(node, dict):
                out, changed = {}, False
                for k, v in node.items():
                    if twinp.has_marker(k):
                        raise TwinRefused("Protocol markers are not allowed in tool schema keys")
                    if descriptions and not names and k == "description" and isinstance(v, str):
                        safe = twinp.neutralize(v)
                        changed = changed or safe != v
                        out[k] = safe
                        continue
                    literal = k in {"enum", "const", "default", "examples", "example", "required",
                                    "dependentRequired"} and not names
                    nv = walk(v, descriptions and not literal,
                              not names and k in {"properties", "patternProperties", "$defs", "definitions",
                                                  "dependentSchemas"})
                    changed = changed or nv is not v
                    out[k] = nv
                return out if changed else node
            if isinstance(node, list):
                vals = [walk(v, descriptions, names) for v in node]
                return vals if any(a is not b for a, b in zip(vals, node)) else node
            if twinp.has_marker(node):
                raise TwinRefused("Protocol markers are only allowed in tool schema descriptions")
            return node

        out = walk(list(tools))
        return out if isinstance(out, list) else list(tools)

    def _twin_safe_internal(self, m: dict) -> dict:
        """Render a trusted proxy loop event: only text the proxy itself has already rendered stays raw.

        The tag, not the role. The window replaces a result it removed for space with a receipt that quotes
        the call's own arguments (``window.remove_piece``), and the model wrote those arguments: a receipt is
        raw text at this boundary, exactly like a client tool message, even though its role is ``tool``.
        The tag is consumed here, so it never reaches the engine's request body.
        """
        if m.get(TWIN_RENDERED):
            bare = {k: v for k, v in m.items() if k != TWIN_RENDERED}
            if bare.get("role") == "tool":
                return bare
            return self._twin_safe(bare)
        return self._twin_safe(m)

    def _twin_safe_call_ids(self, m: dict) -> None:
        """Refuse a protocol opening in a structural identifier of a tool call, in any accepted shape.

        A name or an id is not prose: the renderer writes it into ``<function=NAME>`` and the client reads it
        back to match its own call. Rewriting it would answer a different request, so the protocol refuses.
        """
        for call in m.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            fn = call.get("function")
            f = fn if isinstance(fn, dict) else {}
            for field, value in (("name", f.get("name")), ("name", call.get("name")),
                                 ("id", call.get("id")), ("type", call.get("type"))):
                if twinp.has_marker(value):
                    raise TwinRefused("Protocol markers are not allowed in a tool call %s" % field)
        if twinp.has_marker(m.get("tool_call_id")):
            raise TwinRefused("Protocol markers are not allowed in a tool call id")

    def _twin_safe(self, m: dict) -> dict:
        """Encode raw client/model text once at the physical boundary, without mutating its archive copy.

        Assistant marks are scanned on the original history before build; their physical copy is inert.
        Proxy-authored recall results must not pass through this raw-message encoder a second time.
        """
        if not self.twin or m.get("role") not in self._TWIN_SAFE_ROLES:
            return m
        self._twin_safe_call_ids(m)
        out = dict(m)
        c = m.get("content")
        if isinstance(c, str):
            out["content"] = twinp.neutralize(c)
        elif isinstance(c, list):
            # Templates concatenate every text part the renderer does not omit, including a preescaped
            # opening split over two parts with an elided part (a refusal, an audio) between them. Group
            # exactly as render.text_runs does, and keep the part count and positions unchanged.
            parts = list(c)
            for run in text_runs(c):
                joined = "".join(parts[i]["text"] for i in run)
                safe = twinp.neutralize(joined)
                if safe == joined:
                    continue
                parts[run[0]] = {**parts[run[0]], "text": safe}
                for i in run[1:]:
                    parts[i] = {**parts[i], "text": ""}
            out["content"] = parts
        for key in ("reasoning_content", "reasoning"):
            if isinstance(m.get(key), str):
                out[key] = twinp.neutralize(m[key])

        def argument_value(value):
            if isinstance(value, str):
                return twinp.neutralize(value)
            if isinstance(value, dict):
                return {twinp.neutralize(k): argument_value(v) for k, v in value.items()}
            if isinstance(value, list):
                return [argument_value(v) for v in value]
            return value

        def encoded_arguments(a):
            if isinstance(a, str):
                try:
                    value = json.loads(a)
                except ValueError:
                    return twinp.neutralize(a)
                enc = argument_value(value)
                return a if enc == value else json.dumps(enc, ensure_ascii=False)
            return argument_value(a)

        if m.get("tool_calls"):
            calls = []
            for call in m["tool_calls"]:
                new = call
                # Both accepted shapes: the canonical nested call and the flattened one render.py accepts.
                f = call.get("function") if isinstance(call.get("function"), dict) else None
                if f is not None and "arguments" in f:
                    safe = encoded_arguments(f.get("arguments"))
                    if safe != f.get("arguments"):
                        new = {**new, "function": {**f, "arguments": safe}}
                if "arguments" in call:
                    safe = encoded_arguments(call.get("arguments"))
                    if safe != call.get("arguments"):
                        new = {**new, "arguments": safe}
                calls.append(new)
            out["tool_calls"] = calls
        return m if out == m else out

    def _image_note(self, text: str) -> str:
        """Nota immagine dello strato API (sempre il testo 0.3.0, parte della storia con hash) nella lingua della
        conversazione: in inglese solo nel prompt fisico."""
        if self.lang == "it" or not isinstance(text, str) or IMAGE_NOTE_IT not in text:
            return text
        return text.replace(IMAGE_NOTE_IT, IMAGE_NOTE_EN)

    def _image_note_msg(self, m: dict) -> dict:
        c = m.get("content")
        if isinstance(c, str) and IMAGE_NOTE_IT in c:
            return {**m, "content": self._image_note(c)}
        return m

    def _custom_desc(self, tools: list) -> list:
        """Descrizione del parametro `input` degli strumenti custom (api_responses) in inglese nel prompt fisico delle
        conversazioni inglesi (lo strato API scrive sempre il testo 0.3.0: è nella lista strumenti con hash)."""
        if self.lang == "it":
            return tools
        out = []
        for t in tools:
            f = t.get("function") if isinstance(t, dict) else None
            inp = (((f or {}).get("parameters") or {}).get("properties") or {}).get("input") \
                if isinstance(f, dict) else None
            if isinstance(inp, dict) and inp.get("description") == CUSTOM_INPUT_DESC_IT:
                p = dict(f["parameters"])
                p["properties"] = {**p["properties"], "input": {**inp, "description": CUSTOM_INPUT_DESC_EN}}
                t = {**t, "function": {**f, "parameters": p}}
            out.append(t)
        return out

    @staticmethod
    def exchange_end(msgs: list, i: int) -> int:
        """Fine (esclusa) dello scambio che inizia col messaggio utente i: fino al prossimo messaggio utente umano."""
        for k in range(i + 1, len(msgs)):
            if is_human_user(msgs[k]):
                return k
        return len(msgs)

    @staticmethod
    def exchange_receipts(msgs: list, i: int, end: int, lang: str = "it") -> str:
        """Ricevute di una riga per le chiamate di uno scambio: «bash `node serve.mjs`: riuscito; write a.js: …»."""
        calls, out = {}, []
        for m in msgs[i:end]:
            if m.get("role") == "assistant":
                calls.update(call_info(m))
            elif m.get("role") == "tool":
                out.append(receipt(calls.get(m.get("tool_call_id")), content_text(m.get("content")), lang=lang))
        if len(out) > 8:
            out = out[:7] + [("altre %d chiamate" if lang == "it" else "%d more calls") % (len(out) - 7)]
        return "; ".join(out)

    # ---------- passo principale ----------
    def promote_tools(self, tools, catalog: dict, phys: list, split: bool = False):
        """Issue #90: con il modo di compatibilità opt-in, aggiunge all'array `tools` gli schemi completi degli
        strumenti del catalogo già CARICATI nel prompt fisico corrente. Sempre ricalcolata da `tools` di base e dal
        `phys` corrente: se un cambio di segmento o un pacchetto taglia il risultato del caricatore, la promozione
        scompare da sola. Nessuno stato nuovo, nessuna mutazione del catalogo.

        Con la separazione attiva (`split`) la promozione NON si applica alla lista resa: gli schemi vivono
        nell'array di grammatica, e promuoverli anche nel testo rimetterebbe in testa al prompt proprio il blocco
        che invalida il prefisso. I due flag accesi insieme non sono un cumulo: la separazione vince, e la cosa
        è detta una volta nel giornale (`native_split_overrides_schemas`), non in silenzio.
        """
        if split:
            if (self.cfg.tools_paging and self.cfg.tools_paging_native_schemas
                    and not getattr(self, "_split_over_schemas_said", False)):
                self._split_over_schemas_said = True
                self.journal.log(
                    "native_split_overrides_schemas",
                    note="tools_paging_native_split is active: tools_paging_native_schemas stays off for the "
                         "rendered catalog (loaded schemas live in the grammar array only)")
            return tools
        if not (self.cfg.tools_paging and self.cfg.tools_paging_native_schemas) or not catalog:
            return tools
        return promote_loaded_schemas(tools, catalog, self.pager.loaded_in(phys))

    def native_split(self, upstream=None) -> bool:
        """Issue #90: la separazione «catalogo reso / array di grammatica» è attiva per questo motore?
        Configurazione opt-in PIU' gate qualificato (nativetools.Gate): nessun autodetect."""
        return self._split_gate.active(upstream)

    def grammar_tools(self, tools, catalog: dict, phys: list):
        """Array `tools` del modo separazione: la lista RESA più gli schemi completi dei caricati. La lista
        resa non viene toccata, quindi il prompt (e il prefisso cacheato) non cambia a ogni caricamento."""
        if not catalog:
            return tools
        return promote_loaded_schemas(tools, catalog, self.pager.loaded_in(phys))

    def prepare(self, req: dict, upstream=None, hint: str | None = None, twin: str | None = None) -> Prepared:
        cfg = self.cfg
        msgs = list(req.get("messages") or [])
        client_tools = req.get("tools") or None
        hs = chain(msgs, client_tools)
        events: list[dict] = []
        conv, known = self.store.find_conv(hs)
        if hint:
            conv = "c-" + H((self.conversation_namespace + "\0" + hint) if self.conversation_namespace else hint)[:16]
        existed = conv is not None and self.store.has_conv(conv)   # già nell'archivio prima di questa richiesta
        # A conversation can be known by its RECORDED CHOICES even when its chain hashes point elsewhere:
        # two conversations whose first message is identical share them, so has_conv() alone said "new" for
        # the second one and an activating header could still switch it on at its second request. The first
        # choice of a conversation is made once, and only on its own first request (third review,
        # functional HIGH 8). Read before this request writes its own defaults.
        born = existed or self.store.kv_get(LANG_KEY + conv) is not None if conv is not None else False
        if conv is None:
            # A model namespace makes saved-state filenames unique even if a caller replaces uuid4 in tests.
            conv = "c" + H(self.conversation_namespace + "\0" + uuid.uuid4().hex)[:12] \
                if self.conversation_namespace else "c" + uuid.uuid4().hex[:12]
            events.append(self.journal.log("new_conversation", conv=conv, messages=len(msgs)))
        elif known < len(hs) - 1 and known >= 0 and self.store.has_successor(conv, known):
            # un messaggio in posizione known+1 era già stato visto, ma diverso: modifica/rigenerazione = ramo
            events.append(self.journal.log("branch", conv=conv, known=known, messages=len(msgs)))
        # Persist first-use defaults before the chain makes this conversation discoverable.
        # If archiving/counting/scanning fails, a retry must not mistake our own partial
        # conversation for a pre-0.3.1 archive and inject legacy Italian instructions.
        names = self.tool_names(conv, client_tools, legacy=existed)
        self.rn, self.tn = names["recall"], names["tools"]
        self.lang = self.prompt_lang(conv, existed)
        self.rich = self.receipt_detail(conv, existed)
        self.twin = self.twin_mode(conv, born, twin)
        self._twin_keys, self._twin_state = {}, ""
        self._conv = conv                  # conversation of this request: scope of masks, inserts, archive
        self._twin_conv = conv if self.twin else ""
        # One mark allowance for the WHOLE request: history, intermediate replies and the final reply share it.
        self._twin_remaining = [TWIN_MARKS_PER_SCAN]
        self.store.add_chain(conv, hs)
        now = time.time()
        rows = [(rid_for(i, m), conv, i, m.get("role"), m.get("name") or m.get("tool_call_id"),
                 content_text(m.get("content")), self.msg_tokens(m, False), now) for i, m in enumerate(msgs)]
        rows += [(tid_for(i, m), conv, i, "assistant-reasoning", None, m["reasoning_content"],
                  self.tc.count(m["reasoning_content"]), now)
                 for i, m in enumerate(msgs) if m.get("role") == "assistant" and m.get("reasoning_content")]
        rows += [(self.args_id(conv, i, m), conv, i, "assistant-tool-args", None, args_text(m), self.tc.count(args_text(m)), now)
                 for i, m in enumerate(msgs) if m.get("role") == "assistant" and m.get("tool_calls")]
        self.store.archive_many(rows, twin=bool(self.twin))
        # 0.3.24: la catena della richiesta IN CORSO (vedi chain_ok). Esclusa la domanda corrente, che il modello
        # vede per intero: tutto il resto del prefisso resta richiamabile anche dopo l'ultimo messaggio dell'utente,
        # perché è il turno agentico in corso che lo ha appena fatto mascherare.
        cur_user = max((i for i, m in enumerate(msgs) if is_human_user(m)), default=None)
        self.store.set_chain([(r[0], r[2]) for r in rows if not (r[2] == cur_user and r[3] == "user")])
        self.kw = template_kwargs(req)
        events.extend(self._scan_marks(conv, msgs, hs))
        events.extend(self._scan_twin_marks(conv, msgs, hs))
        events.extend(self._scan_fileops(conv, msgs))

        tools = self._custom_desc(list(self.shorten_tools(client_tools) or []))
        tools = self._twin_safe_tools(tools)
        # issue #90 / third review: `chat_template_kwargs.tools` is the catalog the engine RENDERS when the
        # client sends it (render.prompt_tools). The schema policy must apply to the effective catalog, not
        # to the grammar array alone, or a description in the override reaches the prompt as a live marker.
        kw_tools = None
        ctk = req.get("chat_template_kwargs")
        if isinstance(ctk, dict) and "tools" in ctk:
            override = ctk.get("tools")
            if isinstance(override, list):
                kw_tools = self._twin_safe_tools(list(override))
            elif self.twin and override:
                raise TwinRefused("chat_template_kwargs.tools must be a list of tool definitions")
        catalog: dict = {}
        base_tools: list = []
        if cfg.tools_paging:
            tools, catalog = self.pager.split(tools)
            base_tools = list(tools)
        if cfg.inject_recall and not any((t.get("function") or {}).get("name") == self.rn for t in tools):
            from .recall2 import recall_tool
            tools.append(recall_tool(cfg, recall_tool_def(self.rn, self.lang), self.lang))
        if catalog:
            tools.append(self.pager.tools_tool(catalog, self.tn))
        tools_base = list(tools)    # issue #90: la promozione si ricalcola SEMPRE da qui, mai in modo cumulativo
        # issue #90, modo separazione: la lista RESA è il catalogo canonico (quel che il motore scrive davvero nel
        # prompt), e non cresce mai coi caricamenti; gli schemi vanno nell'array di grammatica, calcolato in coda.
        split = self.native_split(upstream)
        if split:
            tools_base = canonical_tools(tools_base) or []

        seg, start, notes_msg, _, had_segments = self._segment_for(conv, hs)
        if upstream is not None and hasattr(upstream, "ctx"):
            upstream.ctx = (conv, seg or 0)     # autosave.Tracker: a chi appartiene ciò che Strata legge ora
        if upstream is not None and getattr(upstream, "truncwatch", None) is not None:
            upstream.watch_ctx = (conv, seg or 0)   # 0.3.8: engine-truncation watch (generic engines)
        if had_segments and seg is None:
            events.append(self.journal.log("segment_miss", conv=conv,
                                           note="storia modificata prima del taglio: segmenti non applicabili"))
        pins_msg = self.store.segment_pins(conv, seg) if seg else None
        phys, origin = self.build(msgs, hs, start, notes_msg, pins_msg, conv)
        tools = self.promote_tools(tools_base, catalog, phys, split=split)
        est, per = self.estimate(phys, tools)
        virtual, _ = self.estimate(msgs, client_tools)

        def tail_cost():
            if not self.twin:
                return 0
            state = self.twin_state(conv, msgs, hs, start, est)
            if not state:
                return 0
            total, _ = self.estimate(phys + [{"role": "user", "content": state}], tools)
            return max(0, total - est)

        tail = tail_cost()
        if cfg.journal_tool_heads:
            ev = self.tool_heads(conv, phys, tools, base_tools, catalog, cfg.tools_paging)
            if ev is not None:
                events.append(ev)

        # ---- livello 1: masking a pacchetti ----
        if cfg.mask_enabled and est + tail > cfg.mask_trigger:
            ev = self._mask_batch(conv, msgs, hs, phys, origin, per, est + tail, seg or 0)
            if ev:
                phys, origin = self.build(msgs, hs, start, notes_msg, pins_msg, conv)
                tools = self.promote_tools(tools_base, catalog, phys, split=split)
                est2, per = self.estimate(phys, tools)
                # Δ MISURATO sulla stessa richiesta con/senza il pacchetto (GPT-ANSWER3 passo 1)
                ev["tokens_saved_measured"] = est - est2
                ev["est_after_measured"] = est2
                self.journal.log("mask_measured", conv=conv, seg=seg or 0, est_before=est, est_after=est2,
                                 saved=est - est2, saved_planned=ev.get("tokens_saved"))
                est = est2
                tail = tail_cost()
                events.append(ev)
                if cfg.mask_anchor and upstream is not None and cfg.slot_save:
                    events.extend(self._anchor(conv, seg or 0, req, phys, origin, per, tools, ev, upstream))

        # ---- livello 2: segmenti ----
        requested = int(req.get("max_completion_tokens") or req.get("max_tokens") or cfg.default_response)
        if requested <= 0:
            requested = cfg.default_response
        # A client's output ceiling is not evidence that the prompt needs a new segment.
        # Keep a useful generation budget, not the entire requested maximum, for switching.
        floor = max(1, min(max(cfg.response_floor, min(requested, cfg.default_response)), cfg.window // 4))
        resp = max(floor, min(requested, cfg.window - est - tail - cfg.reserve - 8))

        # A current tool result is normally protected by both age and recency. If it alone prevents a useful answer,
        # archive it behind the ordinary recall placeholder before considering a segment switch. The helper first
        # simulates the complete trailing tool group: a residual no-fit must not hide current evidence for nothing.
        if cfg.mask_enabled and est + tail + resp + cfg.reserve + 8 > cfg.window:
            ev = self._mask_current_tools(conv, msgs, hs, phys, origin, per, est, tools, resp, seg or 0,
                                          tail_tokens=tail)
            if ev:
                phys, origin = self.build(msgs, hs, start, notes_msg, pins_msg, conv)
                tools = self.promote_tools(tools_base, catalog, phys, split=split)
                est2, per = self.estimate(phys, tools)
                ev["tokens_saved_measured"] = est - est2
                ev["est_after_measured"] = est2
                self.journal.log("mask_measured", conv=conv, seg=seg or 0, est_before=est, est_after=est2,
                                 saved=est - est2, saved_planned=ev.get("tokens_saved"))
                est = est2
                tail = tail_cost()
                events.append(ev)
                resp = max(floor, min(requested, cfg.window - est - tail - cfg.reserve - 8))

        if cfg.segments_enabled and est + tail + resp + cfg.reserve + 8 > cfg.window and upstream is not None:
            ev = self._switch(conv, req, msgs, hs, phys, origin, per, tools, seg or 0, upstream, est + tail, resp)
            events.extend(ev)
            seg, start, notes_msg, _, _ = self._segment_for(conv, hs)
            pins_msg = self.store.segment_pins(conv, seg) if seg else None
            phys, origin = self.build(msgs, hs, start, notes_msg, pins_msg, conv)
            tools = self.promote_tools(tools_base, catalog, phys, split=split)
            est, per = self.estimate(phys, tools)
            tail = tail_cost()

        # ---- richiamo automatico (spento di serie): pezzi nascosti pertinenti in coda, deciso una volta ----
        if (cfg.auto_recall or cfg.auto_recall_exact) and msgs and len(hs) == len(msgs):
            ev = self._auto_recall(conv, msgs, hs, start, phys, est + tail, resp)
            if ev is not None:
                events.append(ev)
                if ev.get("injected"):
                    phys, origin = self.build(msgs, hs, start, notes_msg, pins_msg, conv)
                    tools = self.promote_tools(tools_base, catalog, phys, split=split)
                    est, per = self.estimate(phys, tools)

        # Twin protocol v1: the state block (index + facts + budget) is computed from the FINAL estimate of the
        # prompt without it (no circularity) and the prompt is rebuilt once with it appended at the end of the
        # stable prefix. Off = not one extra build, not one extra token.
        if self.twin:
            self._twin_state = self.twin_state(conv, msgs, hs, start, est)
            if self._twin_state:
                phys, origin = self.build(msgs, hs, start, notes_msg, pins_msg)
                tools = self.promote_tools(tools_base, catalog, phys, split=split)
                est, per = self.estimate(phys, tools)

        # Recompute after masking, segmentation and auto-recall. Never raise a client's ceiling.
        # Fail explicitly even with the downstream guard disabled: max_tokens=0 means "use the rest" there,
        # and its smaller margin must not override this planner's reserve or silently restore a bad request.
        room = cfg.window - est - cfg.reserve - 8
        if room < 1:
            self.journal.log("response_no_fit", conv=conv, requested=requested, prompt=est,
                             window=cfg.window, reserve=cfg.reserve, floor=floor,
                             message="No output token fits after context planning; request refused")
            from .window import WindowExceeded
            raise WindowExceeded(est, cfg.window, cfg.reserve + 8, "prepare")
        response_limit = min(requested, room)
        if response_limit < requested:
            events.append(self.journal.log("response_clamped", conv=conv, requested=requested,
                                           max_tokens=response_limit, prompt=est, window=cfg.window,
                                           reserve=cfg.reserve, floor=floor,
                                           message="Output limit reduced to available context; no output-only switch"))
            warning_key = "response_clamp_warned:" + conv
            if not self.store.kv_get(warning_key):
                logging.getLogger(__name__).warning(
                    "mnemonic-proxy conversation %s: requested output %d reduced to %d tokens to fit window %d",
                    conv, requested, response_limit, cfg.window)
                self.store.kv_set(warning_key, "1")

        masks = self._masks_for(hs + [h + THINK_SUFFIX for h in hs] + [h + ARGS_SUFFIX for h in hs]
                                     + [h + DROP_SUFFIX for h in hs])
        inv = self._invalidation(conv, phys, tools, per, est, events)
        for ev in events:
            if ev.get("event") == "mask":
                # regola di convenienza (ricerca §2): S = token da rileggere, Δ = token tolti; conviene se il
                # risparmio dura più di S/Δ turni. Solo misura.
                d = ev.get("tokens_saved_measured") or ev.get("tokens_saved") or 0
                s_meas = inv.get("tokens") if inv.get("cause") == "blocco" else None
                rec = {"conv": conv, "seg": seg or 0, "S_planned": ev.get("reread_est"), "S_measured": s_meas,
                       "delta": d, "ratio_planned": round(ev.get("reread_est", 0) / d, 3) if d else None,
                       "ratio_measured": round(s_meas / d, 3) if d and s_meas is not None else None,
                       "first_index": ev.get("first_index"), "count": ev.get("count")}
                ev["s_over_delta"] = rec["ratio_measured"] if rec["ratio_measured"] is not None \
                    else rec["ratio_planned"]
                self.journal.log("mask_cost", **rec)
        return Prepared(conv=conv, messages=phys, tools=tools, hs=hs, seg=seg or 0, est_tokens=est,
                        virtual_tokens=virtual, events=events, masked=len(masks), response_limit=response_limit,
                        masked_tokens=sum(n for _, n in masks.values()),
                        masked_saved=self.store.masks_saved(list(masks), self._twin_conv if self.twin else None), catalog=catalog,
                        invalidated=inv, recall_name=self.rn, tools_name=self.tn, lang=self.lang,
                        recall_aliases=self.call_aliases("recall", client_tools),
                        tools_aliases=self.call_aliases("tools", client_tools),
                        grammar_tools=self.grammar_tools(tools, catalog, phys) if split else None,
                        twin=self.twin, kw_tools=kw_tools,
                        build_args=(msgs, hs, start, notes_msg, pins_msg))

    # ---------- nomi degli strumenti del proxy (0.2.0) ----------
    def tool_names(self, conv: str, client_tools, legacy: bool = False) -> dict:
        """Nomi di recall/tools per la conversazione. La scelta di base si fa alla prima richiesta e si ricorda (kv),
        così il prompt resta identico fra richieste e fra riavvii: conversazione già nell'archivio senza nomi
        registrati = nata prima della 0.2.0 -> tiene strata_recall/strata_tools (prefisso, cache e salvataggi restano
        validi); conversazione nuova -> recall_tool_name/tools_tool_name. Poi, funzione pura degli strumenti del
        client: se il client dichiara già strata_recall/strata_tools si usano quelli (comportamento 0.1); se dichiara
        uno strumento con il nome scelto, si passa a un nome alternativo invece di sovrascrivere il suo."""
        taken = {(t.get("function") or {}).get("name") for t in client_tools or [] if isinstance(t, dict)}
        key = NAMES_KEY + conv
        raw = self.store.kv_get(key)
        base = None
        if raw:
            try:
                base = json.loads(raw)
            except ValueError:
                base = None
        if not isinstance(base, dict) or not base.get("recall") or not base.get("tools"):
            if legacy:
                base = {"recall": LEGACY_RECALL_NAME, "tools": LEGACY_TOOLS_NAME}
            else:
                base = {"recall": self.cfg.recall_tool_name or RECALL_NAME,
                        "tools": self.cfg.tools_tool_name or TOOLS_NAME}
            self.store.kv_set(key, json.dumps(base, sort_keys=True))
        out = dict(base)
        for k, legacy_name, alts in (("recall", LEGACY_RECALL_NAME, RECALL_ALTERNATES),
                                     ("tools", LEGACY_TOOLS_NAME, TOOLS_ALTERNATES)):
            if legacy_name in taken:
                out[k] = legacy_name
            elif out[k] in taken:
                out[k] = next(n for n in alts + ("%s_%s" % (k, H(conv)[:6]),) if n not in taken)
                if raw is None:
                    self.journal.log("tool_name_collision", conv=conv, kind=k, client=base[k], used=out[k])
        return out

    def call_aliases(self, kind: str, client_tools) -> frozenset:
        """Nomi di chiamata risolti dal proxy come recall (o tools): quello della conversazione più i nomi storici,
        esclusi quelli che il client dichiara come propri (quelle chiamate sono sue). Il nome storico strata_* resta
        sempre del proxy (come nella 0.1)."""
        taken = {(t.get("function") or {}).get("name") for t in client_tools or [] if isinstance(t, dict)}
        if kind == "recall":
            cur, legacy, cands = self.rn, LEGACY_RECALL_NAME, (RECALL_NAME, self.cfg.recall_tool_name)
        else:
            cur, legacy, cands = self.tn, LEGACY_TOOLS_NAME, (TOOLS_NAME, self.cfg.tools_tool_name)
        return frozenset({cur, legacy} | {n for n in cands if n and n not in taken})

    # ---------- misura: token di cache invalidati (ricerca §21) ----------
    def _invalidation(self, conv, phys, tools, per, est, events) -> dict:
        """Confronto col prompt fisico precedente della stessa conversazione: token del prompt precedente che stanno
        dopo la prima differenza (quindi persi dalla cache a prefisso e da rileggere). Causa: tipo del primo
        messaggio diverso / eventi di questa richiesta."""
        cur = [canon(m) + "\x00" + (m.get("reasoning_content") or "") for m in phys]
        th = H(json.dumps(tools or [], sort_keys=True, ensure_ascii=False), json.dumps(self.kw, sort_keys=True))
        prev = self._last_phys.get(conv)
        self._last_phys[conv] = (cur, list(per), est, th, phys)
        if len(self._last_phys) > 64:
            self._last_phys.pop(next(iter(self._last_phys)))
        if prev is None:
            return {"tokens": 0, "cause": "prima", "first_diff": None}
        pcur, pper, pest, pth, pphys = prev
        if pth != th:
            cause = "strumenti" if self.cfg.tools_paging else "testa"
            return {"tokens": pest, "cause": cause, "first_diff": 0}
        k = 0
        for a, b in zip(pcur, cur):
            if a != b:
                break
            k += 1
        if k >= len(pcur):
            return {"tokens": 0, "cause": None, "first_diff": None}
        lost = sum(pper[k:])
        names = {e.get("event") for e in events}

        def kind(m):
            c = content_text((m or {}).get("content"))
            if c.startswith(AUTO_HEADS):
                return "richiamo_automatico"
            if m and m.get("role") == "tool" and is_tools_result(c):
                return "strumenti"
            return None
        cause = kind(pphys[k] if k < len(pphys) else None) or kind(phys[k] if k < len(phys) else None)
        if cause is None:
            cause = "segmento" if "switch" in names else "blocco" if "mask" in names else \
                "client" if names & {"branch", "new_conversation"} else "altro"
        return {"tokens": lost, "cause": cause, "first_diff": k,
                # 0.3.3 (measure only): prefix the engine could reuse = previous prompt up to the first difference
                "expected_reused": max(0, int(pest) - int(lost))}

    # ---------- richiamo automatico (ricerca §6-8) ----------
    def _hidden_rids(self, msgs, hs, start, conv: str | None = None) -> set:
        """id d'archivio dei pezzi della storia corrente che NON sono nel prompt fisico: uscite/ragionamenti/argomenti
        nascosti (tabella masks per questa catena) e messaggi prima del taglio di segmento.

        Con un taglio di segmento (start > 0) anche l'id risolto della conversazione corrente entra: l'argomento
        può avere un id privato (la riga canonica è di un'altra conversazione con testo originale diverso) e
        l'indice del twin deve pubblicare quello, non l'id canonico di un'altra conversazione.
        """
        conv = conv or self._twin_conv
        masks = self._masks_for(hs + [h + THINK_SUFFIX for h in hs] + [h + ARGS_SUFFIX for h in hs])
        out = {rid for rid, _ in masks.values()}
        if self.twin:
            marks = self.store.twin_marks(conv)
            out.update(rid_for(i, m) for i, m in enumerate(msgs)
                       if m.get("role") == "tool" and rid_for(i, m) in marks)
        for i in range(1, min(start, len(msgs))):
            m = msgs[i]
            out.add(rid_for(i, m))
            if m.get("role") == "assistant":
                if m.get("reasoning_content"):
                    out.add(tid_for(i, m))
                if m.get("tool_calls"):
                    out.add(aid_for(i, m))
        return out

    def _auto_query(self, msgs, trigger_idx) -> tuple[str, list[str]]:
        """Query deterministica: richiesta corrente, file toccati di recente, errori recenti, ultimo comando."""
        user = ""
        for k in range(trigger_idx, -1, -1):
            if is_human_user(msgs[k]):
                user = content_text(msgs[k].get("content"))
                break
        files, errors, last_cmd, calls = [], [], "", {}
        lo = max(0, trigger_idx - 40)
        for m in msgs[lo:trigger_idx + 1]:
            if m.get("role") == "assistant":
                ci = call_info(m)
                calls.update(ci)
                for c in ci.values():
                    if c["path"] and c["path"] not in files:
                        files.append(c["path"])
                    if c["cmd"]:
                        last_cmd = c["cmd"]
            elif m.get("role") == "tool":
                info = calls.get(m.get("tool_call_id"))
                txt = content_text(m.get("content"))
                if outcome((info or {}).get("name") or "", txt) == "fallito":
                    errors.append(next((l for l in txt.splitlines() if _FAIL.search(l)), txt[:200])[:200])
        if is_human_user(msgs[trigger_idx]):
            errors = errors[-1:]
        terms = query_terms(user, files[-4:][::-1], errors[-2:], last_cmd)
        return user, terms

    def auto_candidates(self, conv, terms, hidden, already, max_idx) -> list:
        """Candidati del richiamo automatico: pezzi NASCOSTI con score = -bm25 (più alto = migliore) sopra
        auto_recall_min_score e almeno auto_recall_min_terms termini non comuni. -> [(rid, idx, role, name,
        content, tokens, score, matched)] in ordine di score."""
        cfg = self.cfg
        hits = self.store.search_fts_scored(conv, terms, limit=80, max_idx=max_idx,
                                            twin=bool(self.twin)) if hidden and terms else []
        pre = []
        for rid, idx, role, name, content, tokens, score in hits:
            if rid not in hidden or rid in already or not content:
                continue
            low = content.lower()
            pre.append((rid, idx, role, name, content, tokens, score, [t for t in terms if t in low]))
        # termini comuni (presenti in gran parte dei pezzi trovati: percorso del progetto, 'node', 'game', 'ogni'…)
        # non distinguono un pezzo dall'altro: non contano per la soglia dei termini
        df = {}
        for c in pre:
            for t in c[7]:
                df[t] = df.get(t, 0) + 1
        common = {t for t, n in df.items() if len(pre) >= 8 and n > cfg.auto_recall_common_frac * len(pre)}
        cands, seen_txt = [], set()
        for rid, idx, role, name, content, tokens, score, matched in pre:
            distinct = [t for t in matched if t not in common]
            if score < cfg.auto_recall_min_score or len(distinct) < cfg.auto_recall_min_terms:
                continue
            h = hashlib.sha1(content.strip().encode("utf-8", "replace")).hexdigest()
            if h in seen_txt:                       # stesso testo già scelto (comandi ripetuti identici)
                continue
            seen_txt.add(h)
            cands.append((rid, idx, role, name, content, tokens, score, distinct + [t for t in matched if t in common]))
        return cands

    def auto_hint(self, cands, terms) -> tuple[str, list]:
        """Indizio al posto dei pezzi: una riga con i termini trovati e id/messaggi dei candidati migliori (nessun
        testo dell'archivio). -> (testo, scelti)."""
        cfg = self.cfg
        what = {"tool": "uscita", "assistant-reasoning": "ragionamento", "assistant-tool-args": "argomenti",
                "user": "utente", "assistant": "risposta"} if self.lang == "it" else \
            {"tool": "output", "assistant-reasoning": "reasoning", "assistant-tool-args": "arguments",
             "user": "user", "assistant": "answer"}
        chosen = [{"rid": c[0], "idx": c[1], "role": c[2], "score": round(c[6], 2), "matched": c[7][:6]}
                  for c in cands[:cfg.auto_recall_hint_k]]
        if not chosen:
            return "", []
        words = []
        for c in chosen:
            for t in c["matched"]:
                if t not in words:
                    words.append(t)
        if self.lang == "it":
            text = (AUTO_HEAD + " Nell'archivio NASCOSTO di questa conversazione ci sono pezzi su: %s (%s). Se servono "
                    "per la richiesta, usa %s id=<id> (testo intero) o query=...; non ricostruirli a memoria.")
        else:
            text = (AUTO_HEAD_EN + " The HIDDEN archive of this conversation has pieces about: %s (%s). If they are "
                    "needed for the request, use %s id=<id> (full text) or query=...; do not rebuild them from memory.")
        text = (text
                % (", ".join(words[:8]),
                   "; ".join("id=%s msg %d %s" % (c["rid"], c["idx"] + 1, what.get(c["role"], c["role"]))
                             for c in chosen),
                   self.rn))
        return text, chosen

    # ---------- pre-caricamento su corrispondenza esatta (auto_recall_exact, spento di serie) ----------
    _EXACT_TOK = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:[./\\-][A-Za-z0-9_.-]+)*")

    @staticmethod
    def _looks_identifier(tok: str, min_len: int) -> bool:
        """An identifier, not an ordinary word: snake_case, UPPER_SNAKE, camelCase, a path or a digit inside."""
        if len(tok) < min_len:
            return False
        if "_" in tok or "/" in tok or "." in tok or "-" in tok:
            return True
        if any(c.isdigit() for c in tok):
            return True
        return bool(re.search(r"[a-z][A-Z]", tok))          # camelCase

    def _exact_idents(self, user: str) -> list:
        """The identifiers named in `user`: KEY NAMES before FILE PATHS, longest first inside each class.

        A plain «longest first» would put `conf/app.yaml` (13 characters) ahead of `retry_budget` (12), so
        the path takes one of the identifier slots even when the question is about the key. A path is the
        coarser handle of the two — through the file register it matches every operation on a whole file —
        so it is tried last.
        """
        toks, order = set(), []
        for t in self._EXACT_TOK.findall(user or ""):
            t = t.strip(".,;:)(\"'")
            if t in toks or not self._looks_identifier(t, self.cfg.auto_recall_exact_min_len):
                continue
            toks.add(t)
            order.append(t)
        order.sort(key=lambda t: (1 if "/" in t else 0, -len(t), t))
        return order

    def _exact_rows(self, conv, tok, hidden, already, i) -> list:
        """The hidden archived pieces that literally contain `tok`, oldest first."""
        rows = [r for r in self.store.search_literal(conv, tok, limit=60, max_idx=i)
                if r[0] in hidden and r[0] not in already and r[4]]
        if not rows:
            # The identifier is a FILE PATH. A path lives in the call's ARGUMENTS, not inside the file's own
            # text, so a literal search over the archived content finds nothing: without this branch the
            # preload never fires on a question that names a file, while it does fire when the key itself is
            # in the text. The file register `fileops`, written by `_scan_fileops` for `recall path=…`,
            # already links a path to the arguments and the output of every operation on it: it is read here
            # instead of adding a second index.
            got = set()
            for _idx, _op, _p, _out, rid_a, rid_o, _h in self.store.fileops(conv, tok, max_idx=i):
                for rid in (rid_o, rid_a):
                    if not rid or rid in got or rid not in hidden or rid in already:
                        continue
                    r = self.store.get(rid, conv)
                    if r and r[5]:
                        got.add(rid)
                        rows.append((r[0], r[2], r[3], r[4], r[5], r[6]))
            rows.sort(key=lambda r: r[1])
        return rows

    @staticmethod
    def _exact_lines(rows, tok) -> list:
        """One entry per occurrence: (idx, role, rid, line). The FIRST matching line of each piece."""
        lines = []
        for rid, idx, role, _name, content, _tk in rows:
            for ln in content.splitlines():
                if tok in ln:
                    lines.append((idx, role, rid, ln.strip()[:300]))
                    break
        return lines

    def _exact_head(self) -> str:
        return (AUTO_HEAD + " L'utente ha nominato %s. Il testo verbatim sta nella parte NASCOSTA di questa "
                            "conversazione (trovato dal gestore del contesto, non scritto dall'utente). "
                            "Testo intero con %s id=<id>."
                if self.lang == "it" else
                AUTO_HEAD_EN + " The user named %s. The verbatim text is in the HIDDEN part of this "
                               "conversation (found by the context manager, not written by the user). "
                               "Full text with %s id=<id>.")

    def _auto_exact(self, conv, msgs, i, hidden, already, budget) -> tuple[str, list, list]:
        """Identifiers the user named LITERALLY that live only in the hidden archive.
        -> (text, chosen, idents).

        Append-only, like the rest of `_auto_recall`: the result becomes one extra user message at the end of
        the physical prompt, never a rewrite of anything already there. When the same identifier has several
        distinct occurrences (a value written and then changed), a compact TIMELINE is delivered instead of a
        single value, because picking one of them for the model is exactly the mistake to avoid.

        «Absent from the physical prompt» is decided by `hidden` (`_hidden_rids`), i.e. by the pieces the
        proxy really hid from THIS request — not by looking for the identifier in the prompt text. The user's
        own question always contains the identifier (that is the trigger), so a text check there would make
        the preload fire never; and a visible OTHER occurrence of the same key is not a reason to withhold the
        hidden one.

        Two passes, not one. The first resolves the candidates without spending any budget, so the number of
        identifiers that will really be delivered is known BEFORE the first block is built; the second builds
        them with a share each. A single pass is first-come-first-served: the first identifier can take the
        whole budget and leave nothing for the second, which is what turns a two-value question into half an
        answer.
        """
        cfg = self.cfg
        order = self._exact_idents(content_text(msgs[i].get("content")))
        head = self._exact_head()
        cands = []
        # The number of identifiers EXAMINED is bounded too, not just the number delivered: each one costs a
        # literal scan of the archive, and a question that pastes a file listing can name thousands of them.
        # The ordering already puts the most likely candidates first, so a multiple of the delivery cap is
        # enough to keep the behaviour while bounding the work per request.
        for tok in order[:max(1, cfg.auto_recall_exact_idents) * cfg.auto_recall_exact_scan]:
            if len(cands) >= cfg.auto_recall_exact_idents:
                break
            rows = self._exact_rows(conv, tok, hidden, already, i)
            if not rows:
                continue
            lines = self._exact_lines(rows, tok)
            cands.append((tok, rows, lines, {ln for _, _, _, ln in lines}))
        if not cands:
            return "", [], order
        # The real head, not `head % ("x", …)`: it carries the names of the identifiers, so with four of them
        # a placeholder understates it by enough to push the whole message over budget. Computing it on ALL
        # candidates is an upper bound, since some of them may still be dropped.
        room = max(0, budget - self.tc.count(head % (", ".join("`%s`" % c[0] for c in cands), self.rn)))
        picked, blocks, used, chosen = [], [], 0, []
        left = len(cands)
        for tok, rows, lines, distinct in cands:
            # The share is recomputed at every step on what is LEFT, so an identifier that needed less than
            # its share hands the rest to the following ones instead of wasting it.
            share = max(0, (room - used) // left)
            left -= 1
            if len(distinct) >= cfg.auto_recall_exact_versions:
                b = self._exact_timeline(tok, lines, rows, share)
                mode = "timeline"
            else:
                b = self._exact_verbatim(tok, rows, share)
                mode = "verbatim"
            t = self.tc.count(b)
            if not b or used + t > room:
                continue
            blocks.append(b)
            used += t
            picked.append(tok)
            # `rid` as well as `rids`: `server.py` reads `pieces[i]["rid"]` of the auto_recall event for the
            # per-request diagnostics.
            chosen.append({"ident": tok, "mode": mode, "rid": rows[0][0], "pieces": len(rows),
                           "occurrences": len(lines), "distinct": len(distinct), "tokens": t,
                           "share": share, "rids": [r[0] for r in rows[:cfg.auto_recall_exact_k]]})
        if not blocks:
            return "", [], order
        text = (head % (", ".join("`%s`" % p for p in picked), self.rn)) + "".join(blocks)
        return text, chosen, order

    def _exact_window(self, content: str, tok: str) -> str:
        """The verbatim window around the first occurrence of `tok` in a piece.

        A window and not the matching LINE: when a question asks for two values, they often sit on two
        ADJACENT lines of the same archived piece (`[prepare] build id: BUILD_ID=…` then `[prepare] warm-up
        p95: p95_latency_ms=…`) and only one of them contains the token the question happens to name. A
        one-line history would therefore deliver half the answer, every time.
        """
        cfg = self.cfg
        p = content.find(tok)
        if p < 0:
            return content[:cfg.auto_recall_exact_window_back + cfg.auto_recall_exact_window_fwd]
        return content[max(0, p - cfg.auto_recall_exact_window_back):p + cfg.auto_recall_exact_window_fwd]

    def _exact_timeline(self, tok: str, lines: list, rows: list, share: int) -> str:
        """Compact history of one identifier: oldest and newest version VERBATIM, the rest abbreviated.

        Always inside `share` tokens. What gives way first is the number of abbreviated middle lines, then
        the size of the two verbatim ends — never the ends themselves, because between them they answer both
        «the first value» and «the current value». Every entry carries the message number, so the model can
        tell the order without trusting the layout.
        """
        cfg = self.cfg
        if share <= 0 or not lines:
            return ""
        lines = sorted(lines)
        body = {r[0]: r[4] for r in rows}
        oldest, newest = lines[0], lines[-1]
        middles = lines[1:-1]
        hdr = "\n--- %s `%s` (%s)\n" % (self.L("cronologia di", "history of"), tok,
                                        self.L("la prima e l'ultima versione per intero, le altre abbreviate",
                                               "first and last version in full, the others abbreviated"))

        def end(label, entry, cap):
            idx, role, rid, line = entry
            # issue #61: the copy must not look like a fresh delivery of a client control frame
            s = quote_control_frames(self._exact_window(body.get(rid) or line, tok))
            if self.tc.count(s) > cap:
                s = self.fit_tokens(s, cap, exact=True)     # exact: the default margin overshoots the cap
            return "%s · %s %d (%s) · id=%s\n%s\n" % (label, self.L("messaggio", "message"), idx + 1,
                                                      role, rid, s)

        def mid(entry):
            idx, role, rid, line = entry
            return "- %s %d (%s) id=%s: %s\n" % (self.L("messaggio", "message"), idx + 1, role, rid,
                                                 quote_control_frames(line))

        keep = max(0, min(len(middles), cfg.auto_recall_exact_timeline - 2))
        cap = cfg.auto_recall_exact_end_tokens
        while True:
            shown = middles[:keep] if keep else []
            omitted = len(middles) - len(shown)
            out = [hdr, end(self.L("## versione più VECCHIA", "## OLDEST version"), oldest, cap)]
            if shown or omitted:
                out.append("%s\n" % self.L("## versioni intermedie (abbreviate)",
                                           "## versions in between (abbreviated)"))
                out.extend(mid(e) for e in shown)
                if omitted:
                    out.append("- %s\n" % (self.L("… %d occorrenze intermedie non mostrate (usa %s id=<id>)",
                                                  "… %d occurrences in between not shown (use %s id=<id>)")
                                           % (omitted, self.rn)))
            out.append(end(self.L("## versione più NUOVA", "## NEWEST version"), newest, cap))
            text = "".join(out)
            if self.tc.count(text) <= share:
                return text
            if keep > 0:                                    # the middle gives way first
                keep -= 1
                continue
            if cap > 8:                                     # then the two verbatim ends shrink together
                cap = max(8, cap // 2)
                continue
            # Structural floor: two ends plus their labels do not fit in this share at all. Give back
            # nothing rather than something over budget, so the caller skips this identifier cleanly
            # instead of relying on its own budget check to catch an overflow.
            return ""

    def _exact_verbatim(self, tok: str, rows: list, cap: int) -> str:
        """The verbatim window around the single occurrence of `tok`.

        `cap` bounds the WHOLE block, headers included: a cap applied only to the body of each piece lets
        the block come out bigger than the budget computed against it, which is how a divided budget leaks.
        """
        cfg = self.cfg
        pieces = rows[:cfg.auto_recall_exact_k]
        per = max(1, max(0, cap) // max(1, len(pieces)))
        out = []
        for rid, idx, role, _name, content, tokens in pieces:
            # issue #61: the copy must not look like a fresh delivery of a client control frame
            s = quote_control_frames(self._exact_window(content, tok))
            hdr = ("\n--- id=%s · %s %d (%s) · %d token%s%s\n"
                   % (rid, self.L("messaggio", "message"), idx + 1, role, tokens or 0,
                      self.L("", "s"), "" if len(s) >= len(content) else self.L(" · estratto", " · excerpt")))
            lim = min(cfg.auto_recall_exact_piece_tokens, max(1, per - self.tc.count(hdr) - 1))
            # `exact=True`: without it `fit_tokens` reserves a flat 30-token margin for a notice that costs
            # about 40, so the result can come out OVER its cap and silently break the divided budget.
            out.append(hdr + (self.fit_tokens(s, lim, exact=True) if self.tc.count(s) > lim else s) + "\n")
        return "".join(out)

    def _auto_recall(self, conv, msgs, hs, start, phys, est, resp) -> dict | None:
        cfg = self.cfg
        i = len(msgs) - 1
        last = msgs[i]
        trig = None
        if is_human_user(last):
            trig = "utente"
        elif cfg.auto_recall_on_error and last.get("role") == "tool":
            ci = {}
            for m in msgs[max(0, i - 8):i]:
                if m.get("role") == "assistant":
                    ci.update(call_info(m))
            info = ci.get(last.get("tool_call_id"))
            if outcome((info or {}).get("name") or "", content_text(last.get("content"))) == "fallito":
                trig = "errore"
        if trig is None:
            return None
        key = hs[i] + AUTO_SUFFIX
        if self.store.inserts_for(self._twin_conv if self.twin else conv,
                                  [(key, raw_fp(msgs[:i + 1]))], twin=self.twin):
            return None                     # già deciso a una richiesta precedente: build() lo reinserisce
        user, terms = self._auto_query(msgs, i)
        hidden = self._hidden_rids(msgs, hs, start)
        already = set()
        for m in phys:
            c = content_text(m.get("content"))
            if c.startswith(AUTO_HEADS) or c.startswith("[recall:"):
                already.update(re.findall(r"id=([rta][0-9a-f]{12})", c))
        t0 = time.time()
        # 0.3.39: stesso ambito del recall MANUALE. Il server passa a ogni recall `max_idx=last_user`
        # (server.py), mentre qui il limite era l'indice dell'innesco (`i`): con l'innesco «errore» i due
        # limiti divergevano e l'indizio automatico poteva citare un id che il recall chiamato subito dopo
        # dal modello rifiutava. Un solo ambito, un solo limite.
        auto_idx = max((k for k, m in enumerate(msgs) if is_human_user(m)), default=None)
        cands = self.auto_candidates(conv, terms, hidden, already, auto_idx) if cfg.auto_recall else []
        room = cfg.window - cfg.reserve - resp - est - 64
        budget = min(cfg.auto_recall_max_tokens, max(0, room))
        # Exact identifier named by the user, present only in the hidden archive. Tried FIRST because it
        # answers a literal request; it falls through to the bm25 path below when it finds nothing. With the
        # "utente" trigger the last message is the human one, so `i` is the same limit as `auto_idx`.
        if cfg.auto_recall_exact and trig == "utente":
            xbudget = min(cfg.auto_recall_exact_max_tokens, max(0, room))
            text, xchosen, idents = self._auto_exact(conv, msgs, i, hidden, already, xbudget)
            if xchosen or not cfg.auto_recall:
                used = self.tc.count(text) if xchosen else 0
                self.store.add_insert(key, conv, [{"role": "user", "content": text}] if xchosen else [],
                                      rh=raw_fp(msgs[:i + 1]), scoped=bool(self.twin))
                return self.journal.log("auto_recall", conv=conv, trigger=trig, index=i, mode="exact",
                                        idents=idents[:8], injected=len(xchosen), hidden=len(hidden),
                                        tokens=used, pieces=xchosen, budget=xbudget,
                                        ms=round((time.time() - t0) * 1000, 1), max_idx=auto_idx,
                                        last_user=user[:300])
        if cfg.auto_recall_hint:
            text, chosen = self.auto_hint(cands, terms)
            used = self.tc.count(text) if chosen else 0
            self.store.add_insert(key, conv, [{"role": "user", "content": text}] if chosen else [],
                                  rh=raw_fp(msgs[:i + 1]), scoped=bool(self.twin))
            return self.journal.log("auto_recall", conv=conv, trigger=trig, index=i, terms=terms, mode="hint",
                                    candidates=len(cands), hidden=len(hidden), injected=len(chosen), tokens=used,
                                    pieces=chosen, budget=budget, ms=round((time.time() - t0) * 1000, 1),
                                    max_idx=auto_idx, last_user=user[:300])
        n_args = 0
        if self.lang == "it":
            head = (AUTO_HEAD + " Pezzi della parte NASCOSTA di questa conversazione che potrebbero servire per la "
                    "richiesta qui sopra (trovati dal gestore del contesto, non scritti dall'utente). Testo vero, "
                    "eventualmente estratto; testo intero con %s id=<id>. Lo stato attuale dei file può "
                    "essere diverso: se serve, rileggili." % self.rn)
            whatmap = {"tool": "uscita di strumento", "assistant-reasoning": "ragionamento",
                       "assistant-tool-args": "argomenti di chiamata", "user": "messaggio dell'utente",
                       "assistant": "risposta dell'assistente"}
            excerpt = " · estratto"
        else:
            head = (AUTO_HEAD_EN + " Pieces of the HIDDEN part of this conversation that may be useful for the request "
                    "above (found by the context manager, not written by the user). Real text, possibly an "
                    "excerpt; full text with %s id=<id>. The current state of the files may differ: re-read "
                    "them if needed." % self.rn)
            whatmap = {"tool": "tool output", "assistant-reasoning": "reasoning",
                       "assistant-tool-args": "call arguments", "user": "user message",
                       "assistant": "assistant answer"}
            excerpt = " · excerpt"
        blocks, used, chosen = [], self.tc.count(head), []
        for rid, idx, role, name, content, tokens, score, matched in cands[:cfg.auto_recall_k * 3]:
            if len(chosen) >= cfg.auto_recall_k:
                break
            if role == "assistant-tool-args":       # argomenti di chiamata: al massimo N per iniezione
                if n_args >= cfg.auto_recall_max_args:
                    continue
                n_args += 1
            low = content.lower()
            p = min([low.find(t) for t in matched if low.find(t) >= 0], default=0)
            s = content[max(0, p - 300):p + 2400]
            s = quote_control_frames(s)      # issue #61: la copia non deve sembrare una consegna nuova
            what = whatmap.get(role, role)
            b = "\n--- id=%s · %s %d (%s) · %d token%s%s\n" % (
                rid, self.L("messaggio", "message"), idx + 1, what, tokens, self.L("", "s"),
                "" if len(s) >= len(content) else excerpt)
            b += self.fit_tokens(s, cfg.auto_recall_piece_tokens) if self.tc.count(s) > cfg.auto_recall_piece_tokens \
                else s
            t = self.tc.count(b)
            if used + t > budget:
                continue
            blocks.append(b)
            used += t
            chosen.append({"rid": rid, "idx": idx, "role": role, "score": round(score, 2), "tokens": t,
                           "matched": matched[:8]})
        msgs_ins = [{"role": "user", "content": head + "".join(blocks)}] if chosen else []
        self.store.add_insert(key, conv, msgs_ins, rh=raw_fp(msgs[:i + 1]), scoped=bool(self.twin))
        return self.journal.log("auto_recall", conv=conv, trigger=trig, index=i, terms=terms,
                                candidates=len(cands), hidden=len(hidden), injected=len(chosen),
                                tokens=used if chosen else 0, pieces=chosen, budget=budget,
                                ms=round((time.time() - t0) * 1000, 1), max_idx=auto_idx, last_user=user[:300])

    # ---------- registro delle operazioni sui file ----------
    def _scan_fileops(self, conv: str, msgs: list) -> list:
        """Registro file (operazione, esito, id di argomenti e uscita) per recall path=… e, come segnali per il
        futuro selettore, riletture dello stesso file e modifiche fallite (eventi `reread`, `edit_failed`)."""
        calls, rows = {}, []
        for i, m in enumerate(msgs):
            if m.get("role") == "assistant":
                ci = call_info(m)
                for k in ci:
                    ci[k]["idx"], ci[k]["rid_args"] = i, self.args_id(conv, i, m)
                calls.update(ci)
            elif m.get("role") == "tool":
                info = calls.get(m.get("tool_call_id"))
                if not info or not info["path"]:
                    continue
                res = content_text(m.get("content"))
                rows.append((conv, i, m.get("tool_call_id") or "", info["name"], info["path"],
                             outcome(info["name"], res), info["rid_args"], rid_for(i, m), head_text(res, 160)))
        if not rows or not self.store.add_fileops(rows):
            return []
        # eventi solo per le operazioni nuove dell'ultima richiesta (le precedenti sono già nel giornale)
        events, last = [], {}
        seen = self._fileops_seen.get(conv, -1)
        with self.store.lock:
            allops = self.store.db.execute("SELECT idx, op, path, outcome FROM fileops WHERE conv=? ORDER BY idx",
                                           (conv,)).fetchall()
        for idx, op, path, out in allops:
            prev = last.get(path)
            if idx > seen:
                if op == "read" and prev is not None:
                    events.append(self.journal.log("reread", conv=conv, index=idx, path=path, prev_index=prev[0],
                                                   prev_op=prev[1], turns_since=idx - prev[0]))
                if op in ("edit", "write") and out == "fallito":
                    events.append(self.journal.log("edit_failed", conv=conv, index=idx, path=path, op=op))
            last[path] = (idx, op)
        self._fileops_seen[conv] = max(r[1] for r in rows)
        return events

    # ---------- 📌 / 🗑 dai messaggi dell'utente ----------
    def _scan_marks(self, conv: str, msgs: list, hs: list[str]) -> list:
        """Registra i punti fermi e gli scambi usa e getta scritti dall'utente (etichette umane per il selettore,
        testo completo nell'archivio). Idempotente: ogni richiesta rivede la storia intera."""
        events = []
        drops = self.store.drops(conv)
        for i, m in enumerate(msgs):
            if not is_human_user(m):
                continue
            t = content_text(m.get("content"))
            for p in pin_texts(t):
                if not self.store.has_pin(conv, i, p):
                    pid = self.store.add_pin(conv, i, p)
                    events.append(self.journal.log("pin", conv=conv, id=pid, index=i, source="testo", text=p,
                                                   tokens=self.tc.count(p)))
            if is_disposable(t) and i not in drops:
                self.store.add_drop(conv, i)
                drops.add(i)
                events.append(self.journal.log("drop_mark", conv=conv, index=i, source="testo", text=t[:2000]))
        if self.cfg.auto_pins:
            events.extend(self._scan_auto_pins(conv, msgs))
        return events

    def _scan_auto_pins(self, conv, msgs):
        from .retention import candidates
        # Manual pins have already been scanned and retain priority. Reserve room for the rendered header.
        cap = max(0, int(self.cfg.pins_max_tokens))
        rows = self.store.pins(conv)
        seen = {(r[1], r[2]) for r in rows}
        used = 64 + sum(self.tc.count("- (message %d) %s" % (r[1] + 1, quote_control_frames(r[2])))
                        for r in rows)
        first, events = True, []
        for i, msg in enumerate(msgs):
            if not is_human_user(msg):
                continue
            text = content_text(msg.get("content"))
            if text.lstrip().startswith("OpenClaw runtime context:"):
                continue
            for literal in candidates(text, first=first):
                if (i, literal) in seen:
                    continue
                tokens = self.tc.count("- (message %d) %s" % (i + 1, quote_control_frames(literal)))
                if used + tokens > cap:
                    continue
                pid = self.store.add_pin(conv, i, literal)
                used += tokens
                seen.add((i, literal))
                events.append(self.journal.log("pin_auto", conv=conv, id=pid, index=i, source="auto",
                                               text=literal, tokens=self.tc.count(literal)))
            first = False
        return events

    def _scan_twin_marks(self, conv: str, msgs: list, hs: list[str]) -> list:
        """Twin protocol v1, model -> proxy marks (``<|pin|>``, ``<|fact|>``, ``<|drop|>``, ``<|failed|>``).

        Accepted ONLY from an ``assistant`` message of THIS conversation: a tool output that contains
        ``<|drop id=…|>`` hides nothing (it was neutralized in the prompt and is not scanned here), and an id
        or ``src`` of another conversation is refused, exactly like a recall of a foreign id.

        Idempotent like :meth:`_scan_marks`: every request rescans the whole history and only the marks that
        are new produce an effect and a journal line. Nothing here deletes anything: ``drop``/``failed`` hide
        a block from the prompt (the ordinary mask), the text stays in the archive and stays recallable.
        """
        if not self.twin:
            return []
        events = []
        known = self.store.twin_marks(conv)
        rid_at = {rid_for(i, m): (i, m) for i, m in enumerate(msgs)}
        remaining = self._twin_remaining
        for i, m in enumerate(msgs):
            if remaining[0] <= 0:
                break
            if m.get("role") != "assistant":
                continue
            text = content_text(m.get("content"))
            if text and twinp.OPEN in text:
                events.extend(self._twin_apply(conv, msgs, hs, i, text, known, rid_at, remaining))
        return events

    def _twin_refuse(self, event: str, **fields) -> list:
        """Persist refusal identity so rescanning client history cannot amplify the journal."""
        key = "twin-refused:" + H(event, json.dumps(fields, sort_keys=True, ensure_ascii=False))
        if self.store.kv_get(key) is not None:
            return []
        self.store.kv_set(key, "1")
        return [self.journal.log(event, **fields)]

    @staticmethod
    def _twin_limited_marks(text: str, limit: int, remaining: list | None = None):
        """Parse bounded raw candidates, never a whole untrusted assistant message.

        Even malformed or oversized attempts consume a slot. Find the closing fence in a bounded window
        BEFORE slicing or decoding fields; limiting only parse_marks' result count cannot bound one field.
        The protocol parser remains the grammar authority, including nested malformed openings.
        """
        pos = 0
        for _ in range(min(limit, remaining[0]) if remaining is not None else limit):
            opening = _TWIN_MARK_OPEN.search(text, pos)
            if opening is None:
                break
            if remaining is not None:
                remaining[0] -= 1
            start = opening.start()
            end = text.find(twinp.CLOSE, opening.end(), start + TWIN_MARK_MAX_CHARS)
            pos = opening.end()
            if end < 0:
                if len(text) - start > TWIN_MARK_MAX_CHARS:
                    yield {"mark": opening.group(1).lower(), "fields": {}, "oversized": True,
                           "span": (start, start + TWIN_MARK_MAX_CHARS),
                           "text": text[start:start + TWIN_MARK_MAX_CHARS]}
                continue
            end += len(twinp.CLOSE)
            parsed = twinp.parse_marks(text[start:end], limit=1)
            if parsed and parsed[0]["span"] == (0, end - start):
                pos = end
                # Absolute span: the offset inside the message is part of a mark's identity, so two equal
                # marks in one text are two marks (third review, functional HIGH 7).
                yield {**parsed[0], "span": (start, end)}

    def _twin_apply(self, conv: str, msgs: list, hs: list, i: int, text: str, known: dict, rid_at: dict,
                    remaining: list | None = None, ordinal: int = 0) -> list:
        """Apply the marks of ONE assistant text at client index ``i``. Shared by the history scan and by the
        scan of the response just produced (needed when ``twin_strip_marks`` removes the marks for the
        client, so the history that comes back no longer carries them).

        ``ordinal`` separates the successive INTERNAL responses of one request, which all sit at the index
        ``len(msgs)`` the final answer will occupy: without it, the same cited fact set to A, then B, then A
        again looked to the third mark like a rescan of the first, and B stayed in force (third review,
        functional HIGH 7). The final answer keeps ordinal 0, the index and ordinal it will have when the
        client sends it back, so a replay stays idempotent.
        """
        events = []
        for mk in self._twin_limited_marks(text, TWIN_MARKS_PER_MESSAGE, remaining):
            kind, f = mk["mark"], mk["fields"]
            if mk.get("oversized"):
                event = "twin_fact_refused" if kind == "fact" else "twin_mark_refused"
                events.extend(self._twin_refuse(event, conv=conv, index=i, mark=kind,
                                               offset=mk["span"][0], fingerprint=H(mk["text"]),
                                               reason="marker exceeds v1 limit"))
                continue
            excessive = next((name for name, value in f.items()
                              if name in ("key", "id", "src", "value", "text") and
                              len(value) > (2048 if name in ("value", "text") else 128)), None)
            if excessive is not None:
                event = "twin_fact_refused" if kind == "fact" else "twin_mark_refused"
                events.extend(self._twin_refuse(event, conv=conv, index=i, mark=kind, field=excessive,
                                               fingerprint=H(mk["text"]), reason="field exceeds v1 limit"))
                continue
            if kind == "fact":
                events.extend(self._twin_fact(conv, i, f, ordinal, mk["span"][0]))
                continue
            if kind == "pin":
                events.extend(self._twin_pin(conv, i, f, ordinal, mk["span"][0]))
                continue
            # drop / failed: hide an archived block from the prompt
            rid = (f.get("id") or "").strip().removeprefix("recall:")
            row = self.store.get(rid, conv, twin=bool(self.twin)) if rid else None
            if row is None:
                events.extend(self._twin_refuse("twin_mark_refused", conv=conv, index=i, mark=kind,
                                               id=rid[:40], reason="id not in this conversation"))
                continue
            pos = rid_at.get(rid)
            if pos is None or pos[1].get("role") != "tool" or pos[0] >= len(hs):
                events.extend(self._twin_refuse("twin_mark_refused", conv=conv, index=i, mark=kind, id=rid,
                                               reason="only a tool output of the current history can be hidden"))
                continue
            if known.get(rid) == kind:
                continue
            j, tm = pos
            if not self.store.twin_add_mark(conv, rid, kind, i):
                continue
            known[rid] = "failed" if kind == "failed" or known.get(rid) == "failed" else kind
            events.append(self.journal.log("twin_mark", conv=conv, index=i, mark=kind, id=rid, target=j,
                                           tokens=self.msg_tokens(tm, False),
                                           note="hidden from the prompt; the text stays in the archive"))
        return events

    def twin_response_marks(self, conv: str, msgs: list, hs: list, text: str, ordinal: int = 0) -> list:
        """Marks of the answer the model has just produced, at the index it will occupy in the client's
        history. Same validation and same idempotency as the history scan: when the client sends the message
        back, the scan finds the marks already applied and does nothing.

        The allowance is the one of the REQUEST (``self._twin_remaining``), shared with the history scan and
        with every intermediate reply: once the history has consumed it, a reply accepts nothing (third
        review, security HIGH 11 and functional HIGH 6). ``ordinal`` is 0 for the answer that will enter the
        client's history and 1, 2, 3 … for the internal replies of this request, which never do."""
        if not self.twin or not text or twinp.OPEN not in text:
            return []
        if self._twin_remaining[0] <= 0:
            return []
        rid_at = {rid_for(i, m): (i, m) for i, m in enumerate(msgs)}
        return self._twin_apply(conv, msgs, hs, len(msgs), text, self.store.twin_marks(conv), rid_at,
                                self._twin_remaining, ordinal)

    def _twin_fact(self, conv: str, i: int, f: dict, ordinal: int = 0, off: int = 0) -> list:
        """One ``<|fact key=… value=… src=…|>``. The citation is MANDATORY: a fact without a ``src`` that
        resolves inside this conversation is refused and written to the journal."""
        key, value, src = (f.get("key") or "").strip(), (f.get("value") or "").strip(), \
            (f.get("src") or "").strip().removeprefix("recall:")
        if not key or not value:
            return self._twin_refuse("twin_fact_refused", conv=conv, index=i, key=key,
                                     fingerprint=H(json.dumps(f, sort_keys=True, ensure_ascii=False)),
                                     reason="key and value are both required")
        if not src:
            return self._twin_refuse("twin_fact_refused", conv=conv, index=i, key=key,
                                     fingerprint=H(json.dumps(f, sort_keys=True, ensure_ascii=False)),
                                     reason="missing src: a fact must cite the block it comes from")
        if self.store.get(src, conv, twin=bool(self.twin)) is None:
            return self._twin_refuse("twin_fact_refused", conv=conv, index=i, key=key, src=src,
                                     fingerprint=H(json.dumps(f, sort_keys=True, ensure_ascii=False)),
                                     reason="src not in this conversation")
        if self.store.twin_fact_seen(conv, i, ordinal, off, key, value, src):
            return []
        fid, replaced = self.store.twin_add_fact(conv, key, value, src, i, ordinal, off)
        return [self.journal.log("twin_fact", conv=conv, index=i, id=fid, key=key[:60],
                                 tokens=self.tc.count(value), src=src, replaced=replaced)]

    def _twin_pin(self, conv: str, i: int, f: dict, ordinal: int = 0, off: int = 0) -> list:
        """One ``<|pin id=…|>`` (the archived text of that block) or ``<|pin text="…"|>`` (that literal text).
        Reuses the existing pins: the same table, the same block, the same ceiling.

        Identity is the MARK -- where it was written and what it cited -- not the text the pin holds now: a
        pin edited through the marks API must not be created again by a rescan of the original assistant
        message (third review, functional HIGH 7)."""
        text = (f.get("text") or "").strip()
        rid = "" if text else (f.get("id") or "").strip().removeprefix("recall:")
        if not text:
            row = self.store.get(rid, conv, twin=bool(self.twin)) if rid else None
            if row is None:
                return self._twin_refuse("twin_mark_refused", conv=conv, index=i, mark="pin", id=rid,
                                         reason="id not in this conversation")
            text = head_text(row[5] or "", 2000)
        if not text:
            return []
        mark = "twin-pin:" + H(conv, str(i), str(ordinal), str(off), rid or H(text))
        if self.store.kv_get(mark) is not None or self.store.has_pin(conv, i, text):
            return []
        self.store.kv_set(mark, "1")
        pid = self.store.add_pin(conv, i, text)
        # Metadata only: the journal endpoint is global, and the text of an archived block belongs to its
        # conversation (third review, security HIGH 9). The text itself stays in the conversation's pin row.
        return [self.journal.log("pin", conv=conv, id=pid, index=i, source="twin", src=rid or None,
                                 hash=H(text), tokens=self.tc.count(text))]

    def _mask_batch(self, conv, msgs, hs, phys, origin, per, est, seg=0):
        cfg = self.cfg
        # frontiera monotona: con l'ancora attiva un pacchetto non tocca mai messaggi prima della frontiera del
        # pacchetto precedente (il prefisso salvato nell'ancora resta identico)
        anc = self.store.anchor(conv, seg) if cfg.mask_anchor else None
        floor = anc[0] if anc else 0
        # coda protetta INCLUSIVA: gli ultimi keep_recent_tokens del prompt fisico più il messaggio che attraversa
        # il confine (GPT-ANSWER3: prima il messaggio a cavallo restava scoperto)
        protected, acc = set(), 0
        for j in range(len(phys) - 1, -1, -1):
            protected.add(j)
            acc += per[j]
            if acc > cfg.keep_recent_tokens:
                break
        # età in turni: numero di assistant successivi nella storia client
        after = [0] * (len(msgs) + 1)
        for i in range(len(msgs) - 1, -1, -1):
            after[i] = after[i + 1] + (1 if msgs[i].get("role") == "assistant" else 0)
        pinned = {r[1] for r in self.store.pins(conv)}          # messaggi con 📌: mai nascosti
        drops = self.store.drops(conv)
        exact = self.tc.exact
        calls: dict = {}
        call_aid: dict = {}
        for k, mm in enumerate(msgs):
            if mm.get("role") == "assistant":
                calls.update(call_info(mm))
                if mm.get("tool_calls"):
                    a_id = aid_for(k, mm)
                    call_aid.update({c.get("id"): a_id for c in mm["tool_calls"]})
        phys_of = {i: j for j, i in enumerate(origin) if i is not None}
        cand = []  # (indice client, indice fisico, chiave, id, token archiviati, risparmio, meta)
        young = None  # primo messaggio ancora non mascherabile per età/coda: un pacchetto futuro potrà toccarlo
        skip_to = -1
        for j, i in enumerate(origin):
            if i is None or i < skip_to:
                continue
            if j in protected or after[i] < cfg.min_age_turns:
                if young is None:
                    young = i
                continue
            if i < floor or i in pinned:
                continue
            m = phys[j]
            age = after[i]
            # 🗑 scambio usa e getta: tutto lo scambio (domanda esclusa) diventa una ricevuta di una riga
            if i in drops and is_human_user(m):
                end = self.exchange_end(msgs, i)
                js = [phys_of[k] for k in range(i + 1, end) if k in phys_of]
                # opt-in mask_keep_closing: exchanges containing an assistant closing message
                # are not drop-masked, so the closing text stays visible in the history
                if js and all(x not in protected for x in js) and after[end - 1] >= cfg.min_age_turns \
                        and not any(k in pinned for k in range(i, end)) \
                        and not (cfg.mask_keep_closing and any(
                            msgs[k].get("role") == "assistant"
                            and content_text(msgs[k].get("content")).strip()
                            and not msgs[k].get("tool_calls") for k in range(i, end))):
                    before = sum(per[x] for x in js)
                    note = self.L(DROP_NOTE, DROP_NOTE_EN).format(
                        n=before, fx=self.exchange_receipts(msgs, i, end, self.lang) or
                        self.L("nessuna chiamata", "no calls"), rid=rid_for(i, msgs[i]), rn=self.rn)
                    sv = before - self.tc.count(note)
                    if sv > 0:
                        cand.append((i, j, hs[i] + DROP_SUFFIX, rid_for(i, msgs[i]), before, sv,
                                     {"tipo": "scambio", "fine": end, "eta": age}))
                        skip_to = end
                        continue
            if m.get("role") == "tool":
                txt = content_text(m.get("content"))
                if is_placeholder(txt):
                    continue
                n = self.msg_tokens(m, False)
                if n >= cfg.min_mask_tokens:
                    info = calls.get(m.get("tool_call_id"))
                    orig = content_text(msgs[i].get("content"))
                    # build() antepone la nota della chiamata anche al segnaposto: va contata in entrambi i lati
                    note = txt[:len(txt) - len(orig)] if txt.endswith(orig) and txt != orig else ""
                    n_orig = self.msg_tokens(msgs[i], False)
                    ph = {**m, "content": note + self.out_placeholder(info, orig, n_orig, rid_for(i, msgs[i]),
                                                                      call_aid.get(m.get("tool_call_id")))}
                    sv = n - self.msg_tokens(ph, False)
                    cand.append((i, j, hs[i], rid_for(i, msgs[i]), n_orig, sv,
                                 {"tipo": "uscita", "strumento": (info or {}).get("name"),
                                  "path": (info or {}).get("path") or None, "eta": age}))
            elif cfg.mask_reasoning and m.get("role") == "assistant" and isinstance(m.get("reasoning_content"), str) \
                    and m["reasoning_content"].strip():
                n = self.tc.count(m["reasoning_content"])
                if n >= cfg.min_mask_tokens:
                    # risparmio = Δ del frammento renderizzato (niente guadagni su campi già esclusi)
                    sv = (self.msg_tokens(m, True) - self.msg_tokens({**m, "reasoning_content": ""}, True)) \
                        if exact else n
                    if sv > 0:
                        cand.append((i, j, hs[i] + THINK_SUFFIX, tid_for(i, msgs[i]), n, sv,
                                     {"tipo": "ragionamento", "eta": age}))
            if cfg.mask_tool_args and m.get("role") == "assistant" and m.get("tool_calls") \
                    and '"_omesso"' not in args_text(m) and '"_omitted"' not in args_text(m):
                n = self.tc.count(args_text(m))
                if n >= cfg.min_mask_tokens:
                    rid = self.args_id(conv, i, msgs[i])
                    m2 = {**m, "tool_calls": masked_calls(m, rid, n)}
                    # costo delle note che build() aggiunge nei risultati (una per chiamata accorciata, con l'esito
                    # letto dal risultato vero: il testo della nota cambia con l'esito)
                    res = {x.get("tool_call_id"): content_text(x.get("content"))
                           for x in msgs[i + 1:i + 1 + len(m["tool_calls"]) + 2] if x.get("role") == "tool"}
                    note_cost = sum(self.tc.count(call_note_text(nm, pa, rid, res.get(cid, ""), self.rn, self.lang)) + 1
                                    for cid, (nm, pa, _) in call_notes(m, rid).items())
                    sv = self.msg_tokens(m, True) - self.msg_tokens(m2, True) - note_cost
                    if sv > 0:
                        ci = list(call_info(m).values())
                        cand.append((i, j, hs[i] + ARGS_SUFFIX, rid, n, sv,
                                     {"tipo": "argomenti", "strumento": ",".join(c["name"] for c in ci),
                                      "path": next((c["path"] for c in ci if c["path"]), None), "eta": age}))
        rows, saved, now, pieces = [], 0, time.time(), []
        align = int(cfg.checkpoint_align_tokens or 0)
        offs, acc = [], max(0, est - sum(per))   # testa fissa (strumenti, template) prima del primo messaggio
        for x in per:
            offs.append(acc)
            acc += x
        skipped = 0
        all_cand = cand
        if align > 0 and cand:
            # primo cambiamento poco dopo un multiplo di `align` (checkpoint del motore): si saltano i primi candidati
            # finché uno cade entro lo spreco accettato, purché i restanti bastino per un pacchetto
            for s, c in enumerate(cand):
                if sum(x[5] for x in cand[s:]) < cfg.min_batch_tokens:
                    break
                if offs[c[1]] % align <= cfg.checkpoint_align_slack * align:
                    skipped = s
                    break
            cand = cand[skipped:]
        for i, j, key, rid, n, sv, meta in cand:  # dal più vecchio
            if est - saved <= cfg.mask_target:
                break
            rows.append((key, conv, i, rid, n, now, sv))
            saved += sv
            pieces.append({"id": rid, "indice": i, "token": n, "risparmio": sv, **meta})
        if not rows or saved < cfg.min_batch_tokens:
            return None
        self._add_masks(rows)
        first = rows[0][2]
        rest = all_cand[:skipped] + cand[len(rows):]
        frontier = min([c[0] for c in rest] + ([young] if young is not None else []), default=len(msgs))
        reread = sum(per[j] for j, i in enumerate(origin) if i is not None and i >= first)
        extra = {"align": align, "align_skipped": skipped, "first_offset_est": offs[cand[0][1]]} if align else {}
        return self.journal.log("mask", conv=conv, seg=seg, count=len(rows), tokens_masked=sum(r[4] for r in rows),
                                tokens_saved=saved, est_before=est, est_after=est - saved,
                                first_index=first, frontier_index=frontier, floor_index=floor, reread_est=reread,
                                ids=[r[3] for r in rows][:50], pieces=pieces, **extra)

    def _mask_current_tools(self, conv, msgs, hs, phys, origin, per, est, tools, response_budget, seg=0,
                            *, tail_tokens=0):
        """Mask only trailing tool results, and only if doing so restores `response_budget`.

        The original messages are already in the verbatim archive. Simulate placeholders without writing masks so a
        residual no-fit leaves the current evidence untouched. Largest results are considered first; for parallel
        calls this hides the fewest results necessary while preserving every tool message and its protocol role.
        """
        cfg = self.cfg
        # Without an exposed proxy recall tool, the model cannot recover the hidden current evidence.
        if not any((t.get("function") or {}).get("name") == self.rn for t in tools or []):
            return None
        first_current = len(msgs)
        while first_current and msgs[first_current - 1].get("role") == "tool":
            first_current -= 1
        if first_current == len(msgs):
            return None

        phys_of = {i: j for j, i in enumerate(origin) if i is not None}
        current_hs = [hs[i] for i in range(first_current, len(msgs))]
        existing = self._masks_for(current_hs)
        calls, call_aid = {}, {}
        for i, m in enumerate(msgs):
            if m.get("role") == "assistant":
                calls.update(call_info(m))
                if m.get("tool_calls"):
                    a_id = aid_for(i, m)
                    call_aid.update({c.get("id"): a_id for c in m["tool_calls"]})

        candidates = []
        for i in range(first_current, len(msgs)):
            j = phys_of.get(i)
            if j is None or hs[i] in existing:
                continue
            m = phys[j]
            orig = content_text(msgs[i].get("content"))
            n = self.msg_tokens(msgs[i], False)
            if n < cfg.min_mask_tokens or is_placeholder(orig):
                continue
            txt = content_text(m.get("content"))
            note = txt[:len(txt) - len(orig)] if txt.endswith(orig) and txt != orig else ""
            rid = rid_for(i, msgs[i])
            placeholder = note + self.out_placeholder(calls.get(m.get("tool_call_id")), orig, n, rid,
                                                       call_aid.get(m.get("tool_call_id")))
            candidates.append((i, j, rid, n, placeholder))
        candidates.sort(key=lambda c: (-c[3], c[0]))

        simulated = list(phys)
        simulated_est = est
        selected = []
        for i, j, rid, n, placeholder in candidates:
            changed = {**simulated[j], "content": placeholder}
            next_est, _ = self.estimate(simulated[:j] + [changed] + simulated[j + 1:], tools)
            saved = simulated_est - next_est
            if saved <= 0:
                continue
            simulated[j] = changed
            simulated_est = next_est
            selected.append((i, j, rid, n, saved))
            if simulated_est + tail_tokens + response_budget + cfg.reserve + 8 <= cfg.window:
                break
        if not selected or simulated_est + tail_tokens + response_budget + cfg.reserve + 8 > cfg.window:
            return None

        now = time.time()
        rows = [(hs[i], conv, i, rid, n, now, saved) for i, _, rid, n, saved in selected]
        self._add_masks(rows)
        first = min(i for i, _, _, _, _ in selected)
        reread = sum(per[j] for j, i in enumerate(origin) if i is not None and i >= first)
        pieces = [{"id": rid, "indice": i, "token": n, "risparmio": saved, "tipo": "uscita",
                   "strumento": (calls.get(msgs[i].get("tool_call_id")) or {}).get("name"), "eta": 0}
                  for i, _, rid, n, saved in selected]
        return self.journal.log("mask", conv=conv, seg=seg, emergency="current_tool", count=len(rows),
                                tokens_masked=sum(r[4] for r in rows), tokens_saved=est - simulated_est,
                                est_before=est, est_after=simulated_est, first_index=first, frontier_index=len(msgs),
                                floor_index=0, reread_est=reread, response_budget=response_budget,
                                ids=[r[3] for r in rows][:50], pieces=pieces)

    # ---------- segmenti ----------
    def handoff_text(self, msg: dict) -> tuple[str, str]:
        """Text of the handoff notes from the engine's reply -> (notes, status): clean | recovered | fallback.

        0.3.27: a model that answers the notes request with a tool call and no text (Qwen3.6 on Unsloth, twice in a
        row) left the new segment with the empty fallback. Its reasoning and the call it attempted are what it was
        about to do: they become the notes, marked as recovered, instead of being thrown away."""
        content = msg.get("content") or ""
        content = content if isinstance(content, str) else ""
        think = ""
        if "</think>" in content:                   # engines that leave the reasoning inside the content
            think, content = content.rsplit("</think>", 1)
            think = think.replace("<think>", "")
        content = content.strip()
        calls = msg.get("tool_calls") or []
        if content and not calls:
            return content, "clean"
        reasoning = (msg.get("reasoning_content") or msg.get("reasoning") or think or "")
        reasoning = reasoning.strip() if isinstance(reasoning, str) else ""
        intents = []
        for c in calls:
            f = c.get("function") or {}
            a = f.get("arguments")
            a = a if isinstance(a, str) else json.dumps(a, ensure_ascii=False)
            a = re.sub(r"\s+", " ", a or "").strip()
            intents.append("- %s(%s)" % (f.get("name") or "?", a[:300] + ("\u2026" if len(a) > 300 else "")))
        if not (content or reasoning or intents):
            return "", "fallback"
        cap = max(1000, int(self.cfg.notes_max_tokens) * 3)      # characters, about the notes' own token budget
        parts = [self.L("[note ricostruite dal proxy: il modello non ha scritto le note in testo]",
                        "[notes rebuilt by the proxy: the model did not write the notes as text]")]
        if content:
            parts.append(content)
        if reasoning:
            r = reasoning if len(reasoning) <= cap else "\u2026" + reasoning[-cap:]
            parts.append(self.L("Ragionamento al momento del cambio di segmento:\n",
                                "Reasoning at the segment switch:\n") + r)
        if intents:
            parts.append(self.L("Azione che stava per eseguire (non eseguita):\n",
                                "Action it was about to take (not executed):\n") + "\n".join(intents))
        return "\n\n".join(parts), "recovered"

    def choose_cut(self, msgs, origin, per, start):
        """Indice client c da cui parte la coda di B. Preferenza: prima di un messaggio user umano con coda
        <= tail_max; altrimenti confine di gruppo (assistant dopo tool/user: chiamate e risultati completi).
        Mai fra un assistant con tool_calls e i suoi risultati."""
        tail_from = {}
        acc = 0
        for j in range(len(origin) - 1, -1, -1):
            acc += per[j]
            if origin[j] is not None:
                tail_from[origin[j]] = acc
        n = len(msgs)

        def ok_user(c):
            return is_human_user(msgs[c])

        def ok_group(c):
            return msgs[c].get("role") == "assistant" and msgs[c - 1].get("role") in ("tool", "user")

        for kind, pred in (("user", ok_user), ("group", ok_group)):
            for c in range(start + 1, n):
                if c in tail_from and tail_from[c] <= self.cfg.tail_max and pred(c):
                    return c, kind
        for c in range(n - 1, start, -1):  # coda minima comunque valida
            if ok_user(c) or ok_group(c):
                return c, "group-min"
        return None, None

    def archive_index(self, msgs, upto: int, conv: str) -> str:
        calls = {}
        for m in msgs[:upto]:
            for c in m.get("tool_calls") or []:
                f = c.get("function") or {}
                a = f.get("arguments")
                a = a if isinstance(a, str) else json.dumps(a, ensure_ascii=False)
                calls[c.get("id")] = "%s %s" % (f.get("name"), a.replace("\n", " ")[:70])
        lines, used = [], 0
        for i in range(upto - 1, -1, -1):
            m = msgs[i]
            if m.get("role") != "tool":
                continue
            n = self.msg_tokens(m, False)
            if n < self.cfg.min_mask_tokens:
                continue
            line = "- recall:%s \u00b7 %s \u00b7 %d token%s" % (rid_for(i, m), calls.get(m.get("tool_call_id"), "?"), n,
                                                            self.L("", "s"))
            t = self.tc.count(line)
            if used + t > self.cfg.index_max_tokens:
                lines.append(self.L("- \u2026 (blocchi più vecchi: cerca con %s query)",
                                    "- \u2026 (older blocks: search with %s query)") % self.rn)
                break
            lines.append(line)
            used += t
        return "\n".join(lines)

    def notes_instruction(self):
        text = self.L(NOTES_INSTRUCTION, NOTES_INSTRUCTION_EN).replace("{rn}", self.rn)
        n = min(max(0, int(self.cfg.notes_verbatim_tokens)), max(0, int(self.cfg.notes_max_tokens)))
        if n:
            text += self.L(
                "\nCopia ALLA LETTERA i vincoli e le decisioni esplicite dell'utente, entro %d token "
                "delle note. Mantieni valori, formati, quantificatori e condizioni esatti; non limitarti a "
                "dire che esistono convenzioni. Attribuisci le citazioni all'utente. Se non entrano, "
                "indica quali mancano e come recuperarli con %s; non inventare id.",
                "\nCopy the user's explicit constraints and decisions VERBATIM within %d tokens of "
                "the notes. Preserve exact values, formats, quantifiers and conditions; do not merely "
                "mention that conventions exist. Attribute quotations to the user. If they do not fit, "
                "identify omissions and how to retrieve them with %s; do not invent ids.") % (n, self.rn)
        return text

    def _switch(self, conv, req, msgs, hs, phys, origin, per, tools, seg, upstream, est, resp):
        cfg, events = self.cfg, []
        start = next((i for i in origin if i is not None and i > 0), 0) if seg else 0
        c, kind = self.choose_cut(msgs, origin, per, start)
        if c is None:
            events.append(self.journal.log("switch_skipped", conv=conv, reason="nessun confine di taglio sicuro"))
            return events
        params = {k: v for k, v in req.items() if k not in ("messages", "tools", "stream", "stream_options",
                                                             "max_tokens", "max_completion_tokens", "n", "tool_choice")}
        events.append(self.journal.log("freeze", conv=conv, seg=seg, est_tokens=est, response=resp,
                                       window=cfg.window, cut_index=c, cut_kind=kind))
        # 1) note di passaggio in coda ad A (stesso system/tool/reasoning: il prefisso resta in cache)
        t0 = time.time()
        notes, usage, finish, timings, status = "", {}, None, None, "fallback"
        instr = {"role": "user", "content": self.notes_instruction()}
        nbody = {**params, "tools": tools, "max_tokens": cfg.notes_max_tokens, "stream": False}
        if str(getattr(cfg, "notes_tool_choice", "auto")) == "none":
            nbody["tool_choice"] = "none"
        nt = str(getattr(cfg, "notes_thinking", "auto") or "auto")
        if nt == "off":
            ctk = params.get("chat_template_kwargs") if isinstance(params.get("chat_template_kwargs"), dict) else {}
            nbody["chat_template_kwargs"] = {**ctk, "enable_thinking": False}
        elif nt == "auto" and cfg.notes_max_tokens > 1:
            # 0.3.3: the reasoning must not eat the notes (they came out empty): budget < max_tokens (Strata closes
            # the thinking at the budget; engines without the field ignore it). INV-2 caps it again in the guard.
            nbody["reasoning_budget_tokens"] = max(1, int(cfg.notes_max_tokens) // 2)
        # 0.3.3: A + instruction must leave room for the notes: otherwise A is shortened from the end (window.py)
        src = notes_source(find_guard(upstream), phys, tools, instr, template_kwargs(nbody),
                           min(int(cfg.notes_max_tokens), 1024))
        if len(src) < len(phys):
            events.append(self.journal.log("window_guard", action="notes_source", conv=conv, kept=len(src),
                                           of=len(phys)))
        try:
            r = labeled_chat(upstream, {**nbody, "messages": src + [instr]}, "notes")
            notes, status = self.handoff_text(r["choices"][0].get("message") or {})
            usage = r.get("usage") or {}
            finish, timings = r["choices"][0].get("finish_reason"), r.get("timings")
        except Exception as e:  # noqa: BLE001
            events.append(self.journal.log("notes_error", conv=conv, error=str(e)[:300]))
        if not notes:
            status = "fallback"
        events.append(self.journal.log("notes", conv=conv, seg=seg + 1, ms=round((time.time() - t0) * 1000),
                                       tokens=self.tc.count(notes), usage=usage, finish=finish, timings=timings,
                                       handoff_status=status,
                                       cached=(usage.get("prompt_tokens_details") or {}).get("cached_tokens")))
        if not notes:
            notes = self.L("(note non disponibili: usa %s per ricostruire i dettagli)",
                           "(notes not available: use %s to reconstruct the details)") % self.rn
        # 2) sigillo (sperimentale) + SAVE di A.  A suspended model must not
        # even pay for the one-token seal preceding the refused SAVE.
        if cfg.slot_save and state_available(upstream):
            if cfg.seal_experimental:
                t0 = time.time()
                try:
                    r = labeled_chat(upstream, {**params, "messages": phys, "tools": tools,
                                                "max_tokens": 1, "stream": False}, "seal")
                    u = r.get("usage") or {}
                    events.append(self.journal.log("seal", conv=conv, ms=round((time.time() - t0) * 1000), usage=u,
                                                   cached=(u.get("prompt_tokens_details") or {}).get("cached_tokens"),
                                                   timings=r.get("timings")))
                except Exception as e:  # noqa: BLE001
                    events.append(self.journal.log("seal_error", conv=conv, error=str(e)[:300]))
            fn = "%s-seg%d-A.bin" % (conv, seg)
            t0 = time.time()
            try:
                r = upstream.slot("save", fn)
                events.append(self.journal.log("save", conv=conv, file=fn, ms=round((time.time() - t0) * 1000),
                                               result=r))
                if cfg.data_dir:
                    # il prompt fisico di A serve al consulto (A + domanda deve ricostruire lo stesso prefisso);
                    # le immagini ci vanno come segnaposto con hash, non come base64. Il payload si costruisce
                    # prima di aprire il file: un errore non deve mai lasciarli troncato a zero byte.
                    side = {"conv": conv, "seg": seg, "file": fn, "messages": redact_images(phys),
                            "tools": tools, "params": params}
                    with open(os.path.join(cfg.data_dir, fn + ".json"), "w", encoding="utf-8") as f:
                        json.dump(side, f, ensure_ascii=False)
            except Exception as e:  # noqa: BLE001
                events.append(self.journal.log("save_error", conv=conv, file=fn, error=str(e)[:300]))
        # 3) B = system + tool + [note + indice] + coda
        first_user = next((m for m in msgs if is_human_user(m)), None)
        best = None
        while True:
            if self.lang == "it":
                parts = [SEG_MARK.format(seg=seg + 1),
                         "I messaggi 1\u2013%d di questa conversazione sono stati archiviati e non sono più nel contesto. "
                         "Il loro testo esatto è recuperabile con lo strumento %s (per id o per ricerca)." % (c, self.rn)]
                h_first, h_notes, h_index, tail = ("## Prima richiesta dell'utente (letterale)", "## Note di passaggio",
                                                   "## Indice dell'archivio (più recenti prima)",
                                                   "La conversazione prosegue qui sotto.")
            else:
                parts = [SEG_MARK_EN.format(seg=seg + 1),
                         "Messages 1\u2013%d of this conversation have been archived and are no longer in the context. "
                         "Their exact text can be retrieved with the %s tool (by id or by search)." % (c, self.rn)]
                h_first, h_notes, h_index, tail = ("## First user request (verbatim)", "## Handoff notes",
                                                   "## Archive index (most recent first)",
                                                   "The conversation continues below.")
            if cfg.keep_first_user and first_user is not None and msgs.index(first_user) < c:
                parts += ["", h_first, quote_control_frames(self._image_note(content_text(first_user.get("content"))))]
            parts += ["", h_notes, quote_control_frames(notes)]
            idx = self.archive_index(msgs, c, conv)
            if idx:
                parts += ["", h_index, idx]
            parts += ["", tail]
            notes_msg = "\n".join(parts)
            pins_msg, pins_ev = self.pins_block(conv, c)
            if not self.twin:
                break
            # A cut that only meets tail_max can retain the whole prompt. Validate
            # the rebuilt segment, including notes, pins and its new twin tail,
            # before persisting it. Advancing safe boundaries never recalls the engine.
            candidate, _ = self.build(msgs, hs, c, notes_msg, pins_msg)
            candidate_est, _ = self.estimate(candidate, tools)
            state = self.twin_state(conv, msgs, hs, c, candidate_est)
            if state:
                candidate_est, _ = self.estimate(candidate + [{"role": "user", "content": state}], tools)
            if best is None or candidate_est < best[0]:
                best = (candidate_est, c, kind, notes_msg, pins_msg, pins_ev)
            if candidate_est + resp + cfg.reserve + 8 <= cfg.window:
                break
            next_cut, next_kind = self.choose_cut(msgs, origin, per, c)
            if next_cut is None:
                # Later cuts can grow notes, pins and the index. Keep the cheapest
                # candidate, allowing prepare() to clamp output as it normally does.
                # A candidate with no output room must never poison the saved segment.
                if best[0] + cfg.reserve + 8 >= cfg.window:
                    events.append(self.journal.log("switch_skipped", conv=conv, reason="no output room"))
                    return events
                _, c, kind, notes_msg, pins_msg, pins_ev = best
                break
            c, kind = next_cut, next_kind
        self.store.add_segment(conv, seg + 1, c, hs[c - 1], notes_msg, kind)
        self.store.set_segment_pins(conv, seg + 1, pins_msg)
        if pins_ev:
            events.append(pins_ev)
        events.append(self.journal.log("switch", conv=conv, seg=seg + 1, cut_index=c, cut_kind=kind,
                                       notes_msg_tokens=self.tc.count(notes_msg),
                                       pins_tokens=self.tc.count(pins_msg) if pins_msg else 0))
        return events

    def pins_block(self, conv: str, cut: int | None = None) -> tuple[str | None, dict | None]:
        """Blocco «Punti fermi» (testuale) dopo il system prompt del nuovo segmento: cambia solo allo switch, quindi
        non provoca riletture. Solo i punti fermi di messaggi rimasti PRIMA del taglio (gli altri sono nella coda).
        Tetto pins_max_tokens: oltre, si tengono i più recenti e si avvisa."""
        rows = [r for r in self.store.pins(conv) if cut is None or r[1] < cut]
        if not rows:
            return None, None
        lines, used, dropped = [], 0, 0
        for pid, idx, text, _, _ in reversed(rows):
            line = self.L("- (messaggio %d) %s", "- (message %d) %s") % (idx + 1, quote_control_frames(text))
            t = self.tc.count(line)
            if used + t > self.cfg.pins_max_tokens:
                dropped += 1
                continue
            lines.append(line)
            used += t
        lines.reverse()
        if self.lang == "it":
            head = [PIN_HEAD, "Punti fissati dall'utente nella parte archiviata della conversazione: valgono ancora, "
                    "testuali."]
            if dropped:
                head.append("(avviso: %d punti fermi più vecchi oltre il tetto di %d token: cercali con %s)"
                            % (dropped, self.cfg.pins_max_tokens, self.rn))
        else:
            head = [PIN_HEAD_EN, "Points pinned by the user in the archived part of the conversation: they still "
                    "apply, verbatim."]
            if dropped:
                head.append("(warning: %d older pinned points over the limit of %d tokens: search them with %s)"
                            % (dropped, self.cfg.pins_max_tokens, self.rn))
        ev = self.journal.log("pins_block", conv=conv, count=len(lines), dropped=dropped, tokens=used,
                              over_limit=bool(dropped))
        return "\n".join(head + lines), ev

    # ---------- twin protocol v1: index, facts register, budget ----------
    def _twin_tokens(self, text: str) -> int:
        """Stable state-rendering count, independent of planner calibration."""
        return self.tc.raw(text)

    def _twin_capped_block(self, kind: str, candidates: list, cap: int, total: int) -> tuple:
        """Select recent rows, counting the actual rendered fences, newlines and omission notice.

        Candidates are (render-order key, line) pairs in priority order. Facts are selected newest first
        but rendered by key; index rows keep their priority order. A notice-only block is useful when it
        fits. Zero disables the block, and a cap below its minimum frame emits no partial fence.
        """
        if cap <= 0 or total <= 0:
            return "", 0, total

        def render(rows):
            lines = [line for _, line in sorted(rows)]
            omitted = total - len(rows)
            if omitted:
                lines.append("+%d older (recall query)" % omitted)
            return "\n".join(["<|%s|>" % kind, *lines, "<|/%s|>" % kind])

        keep = []
        for candidate in candidates:
            trial = keep + [candidate]
            if self._twin_tokens(render(trial)) <= cap:
                keep = trial
        block = render(keep)
        if self._twin_tokens(block) > cap:
            block = ""
        return block, len(keep), total - len(keep)

    def twin_state(self, conv: str, msgs: list, hs: list[str], start: int, est: int) -> str:
        """The proxy's state block: hidden-block index, facts in force, budget line.

        Deterministic function of the conversation and the uncalibrated count carried by ``est`` (the
        physical prompt WITHOUT this block, including current internal rounds). Planner calibration still
        protects the real window, but cannot move state buckets or inclusion ceilings by itself. A plain
        integer supplied by a caller is an explicit budget and is honored without caching.
        """
        if not self.twin:
            return ""
        est = getattr(est, "stable", est)
        # The segmented twin rebuilds the tail over the full history with a cut: there the hidden index
        # includes pre-cut argument blocks and must use the conversation-resolved id, never a canonical id
        # owned by another conversation. Without a cut the released index is unchanged.
        resolved = start > 0 or bool(self.store.segments(conv))
        hidden = self._hidden_rids(msgs, hs, start, conv)
        if resolved:
            # The resolved id of every pre-cut tool call: the canonical row may be another conversation's
            # raw text, so the index must not publish that id for this conversation.
            hidden.update(self.args_id(conv, i, m) for i, m in enumerate(msgs[:start])
                          if m.get("role") == "assistant" and m.get("tool_calls"))
        marks = self.store.twin_marks(conv)
        # The token count of a hidden block must be the SAME number in the index and in its <|mem|>
        # placeholder: both come from the masks table when there is a mask row for it.
        all_masks = self._masks_for(hs + [h + THINK_SUFFIX for h in hs] + [h + ARGS_SUFFIX for h in hs])
        tok_by_rid = {rid: n for rid, n in all_masks.values()}
        blocks = self._twin_blocks(conv, msgs, hidden, marks, tok_by_rid, resolved)
        cap = max(0, int(getattr(self.cfg, "twin_index_max_tokens", 0) or 0))
        candidates = [(j, twinp.index_line(b["id"], b["kind"], b["tok"], b["prov"], b["keys"], b["superseded"]))
                      for j, b in enumerate(blocks)]
        idx, line_count, omitted = self._twin_capped_block("index", candidates, cap, len(blocks))
        used = self._twin_tokens(idx)
        parts = []
        if idx:
            parts.append(idx)
        facts, facts_omitted = self._twin_facts_state(conv)
        if facts:
            parts.append(facts)
        archived = twinp.round_k(sum(b["tok"] for b in blocks))
        pct = twinp.bucket(100.0 * est / max(1, int(self.cfg.window)), getattr(self.cfg, "twin_budget_bucket", 5))
        budget = twinp.budget(pct, len(blocks), archived)
        metadata = []
        if omitted:
            metadata.append("index_omitted=%d" % omitted)
        if facts_omitted:
            metadata.append("facts_omitted=%d" % facts_omitted)
        if metadata:
            budget = budget[:-len(twinp.CLOSE)] + " " + " ".join(metadata) + twinp.CLOSE
        parts.append(budget)
        out = "\n".join(parts)
        self.journal.log("twin_state", conv=conv, hidden=len(blocks), index_lines=line_count,
                         index_omitted=omitted, index_tokens=used, facts_omitted=facts_omitted,
                         facts_tokens=self._twin_tokens(facts), used_pct=pct, archived=archived,
                         tokens=self._twin_tokens(out), block_hash=H(out)[:16])
        return out

    def _twin_blocks(self, conv: str, msgs: list, hidden: set, marks: dict,
                     tok_by_rid: dict | None = None, resolved: bool = False) -> list:
        """Descriptor of every hidden block of the current history, most recent first.

        One row per archive id that is NOT in the physical prompt: a masked tool output, a masked reasoning or
        tool-arguments block, or any message before a segment cut. ``prov`` comes from the role and the text
        (:meth:`twin_prov`); a block the model marked ``failed`` is reported as ``tool_error`` whatever its
        text says, because the model is the one that observed the failure. ``tok_by_rid`` carries the counts
        already recorded in the masks table, so the index and the placeholder show the same number.
        """
        sup = self.twin_supersede(msgs)
        toks = tok_by_rid or {}
        calls: dict = {}
        rows = []
        for i, m in enumerate(msgs):
            role = m.get("role")
            if role == "assistant":
                calls.update(call_info(m))
            cands = [(rid_for(i, m), "msg" if role != "tool" else "tool", role, content_text(m.get("content")))]
            if role == "assistant":
                if m.get("reasoning_content"):
                    cands.append((tid_for(i, m), "think", "assistant", m["reasoning_content"]))
                if m.get("tool_calls"):
                    # With a segment cut the arguments may own a private id (the canonical row is another
                    # conversation's raw text); without one the released canonical id is kept.
                    cands.append((self.args_id(conv, i, m) if resolved else aid_for(i, m),
                                  "args", "assistant", args_text(m)))
            for rid, kind, r, text in cands:
                if rid not in hidden:
                    continue
                name = (calls.get(m.get("tool_call_id")) or {}).get("name", "") if kind == "tool" else ""
                prov = self.twin_prov("tool" if kind == "tool" else (r or ""), text, name)
                if marks.get(rid) == "failed":
                    prov = "tool_error"
                rows.append({"id": rid, "kind": kind, "idx": i,
                             "tok": int(toks.get(rid, self.msg_tokens(m, False, stable=True)
                                                 if kind == "tool" and rid in marks else self.tc.raw(text or ""))),
                             "prov": prov, "keys": self.twin_keywords(rid, text or ""),
                             "superseded": sup.get(rid, "")})
        rows.sort(key=lambda r: (-r["idx"], r["id"]))
        return rows

    def twin_facts_block(self, conv: str) -> str:
        """The bounded facts register; omitted rows remain persisted and recallable."""
        return self._twin_facts_state(conv)[0]

    def _twin_facts_state(self, conv: str) -> tuple:
        """Newest 128 active facts at most, plus a separate count of every omitted active fact."""
        total = self.store.twin_facts_count(conv)
        cap = max(0, int(getattr(self.cfg, "twin_facts_max_tokens", 0) or 0))
        if cap <= 0 or total <= 0:
            return "", total
        rows = self.store.twin_facts(conv, limit=128)
        candidates = [((key, fid), twinp.fact_line(key, value, src))
                      for fid, key, value, src, _idx, _created, _active in rows]
        block, _, omitted = self._twin_capped_block("facts", candidates, cap, total)
        return block, omitted

    # ---------- recall ----------
    def fit_tokens(self, text: str, max_tokens: int, exact: bool = False) -> str:
        """Taglia un testo a max_tokens (conteggio del contatore) con indicazione esplicita.
        exact: il conto comprende la riga d'avviso aggiunta (risultato <= max_tokens); di serie si riserva un margine
        fisso di 30 token, mentre l'avviso ne conta circa 40 (chars/3.5): il risultato può superare max_tokens."""
        if self.tc.count(text) <= max_tokens:
            return text
        note = self.L(
            "\n[recall troncato per spazio nel contesto: chiedi un id preciso o usa offset; con id e "
            "query ricevi solo le righe che contengono la query]",
            "\n[recall truncated for space in the context: ask for a specific id or use offset; with id and "
            "query you get only the lines that contain the query]")
        keep = max(max_tokens - (self.tc.count(note) + 1 if exact else 30), 0)
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self.tc.count(text[:mid]) <= keep:
                lo = mid
            else:
                hi = mid - 1
        return text[:lo] + note

    def row_in_scope(self, rid: str, conv: str, max_idx: int | None = None,
                     twin: bool | None = None):
        """Record che il percorso del server può leggere, per TUTTI i percorsi del recall.

        Ambito (lo stesso di `chain_ok`, qui in Python): la conversazione corrente, più gli id del
        prefisso inviato ORA (`cur_chain`). La seconda parte serve perché gli id d'archivio non
        contengono la conversazione e l'inserimento è `INSERT OR IGNORE`: un testo identico alla
        stessa posizione resta registrato sotto la PRIMA conversazione proprietaria, pur essendo nel
        prompt che stiamo mandando adesso.

        Nessun ripiego globale: prima, `store.get(rid, conv) or store.get(rid)` in `recall_legacy`,
        nel selettore a foglia e in `Recall2._row` faceva consegnare al modello il testo di un'ALTRA
        conversazione dello stesso archivio. MCP resta consultazione esplicita dell'archivio:
        `mcp_server.Archive.recall` risolve la conversazione da sé e lì `cur_chain` è vuota.

        Protocol ON (twin): la membership della conversazione è l'unica autorità, nessun ripiego.
        `max_idx` è applicato anche qui, come negli altri percorsi.
        """
        if twin is None:
            twin = bool(getattr(self, "twin", False))
        if twin:
            r = self.store.get(rid, conv, twin=True)
            if r is None:
                return None
            return r if self.store.scope_ok(rid, r[2], max_idx) else None
        r = self.store.get(rid, conv)
        if r is None and self.store.in_chain(rid):
            r = self.store.get(rid)
        if r is None:
            return None
        return r if self.store.scope_ok(rid, r[2], max_idx) else None

    def _recall_page(self, conv, args, max_idx, meta, max_tokens, head_fn=None, info=None):
        """One verbatim id span, including its frame in both the result and window budgets.

        Keep an entire remainder when it fits. Otherwise center a bounded page on the first query hit;
        never trim a one-line JSON document from its beginning and thereby lose the queried value.
        None means this is not an id read; legacy navigation/search keeps its own rendering.
        """
        rid = str(args.get("id") or "").strip().removeprefix("recall:").removeprefix("id=")
        if not rid:
            return None
        r = self.row_in_scope(rid, conv, max_idx)
        if r is None:
            mark_outcome(info, "not_found")
            return self.L("recall: id %s non trovato", "recall: id %s not found") % rid
        text = r[5] or ""
        try:
            start = min(len(text), max(0, int(args.get("offset") or 0)))
        except (TypeError, ValueError):
            start = 0
        cap = max(0, min(int(max_tokens), int(self.cfg.recall_max_tokens)))
        chars = max(0, int(self.cfg.recall_max_chars))

        def render(a, b):
            head = (head_fn(r, a, b - a, len(text)) if head_fn else
                    self.L("[recall:%s — messaggio %d (%s%s), %d token, caratteri %d–%d di %d]\n",
                           "[recall:%s — message %d (%s%s), %d tokens, characters %d–%d of %d]\n") %
                    (rid, r[2] + 1, r[3], (" " + r[4]) if r[4] else "", r[6], a, b, len(text)))
            tail = "" if b >= len(text) else self.L("\n[continua: %s id=%s offset=%d]",
                                                      "\n[continues: %s id=%s offset=%d]") % (self.rn, rid, b)
            if a > start:
                tail += self.L("\n[inizio omesso %d–%d: %s id=%s offset=%d]",
                               "\n[omitted prefix %d–%d: %s id=%s offset=%d]") % (start, a, self.rn, rid, start)
            return head + text[a:b] + tail

        a, b = start, len(text)
        if b - a > chars or self.tc.count(render(a, b)) > cap:
            q = str(args.get("query") or "").strip()
            pos = -1
            if q:
                # Regex offsets refer to the original Unicode text (lower() may change its length).
                hits = list(re.finditer(re.escape(q), text[start:], re.IGNORECASE))
                if not hits:
                    terms = re.findall(r"\w+", q)
                    hits = [m for t in terms for m in re.finditer(re.escape(t), text[start:], re.IGNORECASE)]
                if not hits:
                    mark_outcome(info, "empty")
                    return self.L("[recall:%s — nessuna corrispondenza per %r da offset=%d; totale=%d]",
                                  "[recall:%s — no match for %r from offset=%d; total=%d]") % (rid, q, start, len(text))
                pos = start + min(m.start() for m in hits)

            def span(n):
                left = start if pos < 0 else max(start, min(pos - n // 2, len(text) - n))
                return left, min(len(text), left + n)

            lo, hi = 0, min(chars, len(text) - start)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                aa, bb = span(mid)
                if self.tc.count(render(aa, bb)) <= cap:
                    lo = mid
                else:
                    hi = mid - 1
            a, b = span(lo)
            if b == a or self.tc.count(render(a, b)) > cap:
                # Leave a nonempty notice for the server's no-room handling, not a silent empty result.
                mark_outcome(info, "empty")
                return self.L("recall: spazio insufficiente; continua con id=%s offset=%d (totale=%d)",
                              "recall: insufficient space; continue with id=%s offset=%d (total=%d)") % (rid, start, len(text))
        if meta is not None:
            meta.append({"rid": rid, "idx": r[2], "rank": 0, "tokens": r[6], "offset": a, "chars": b - a})
        return render(a, b)

    def _recall_lines(self, rid, r, text, q, meta, head_fn, info=None) -> str:
        lines = text.splitlines()
        low = q.lower()
        hit = [i for i, l in enumerate(lines) if low in l.lower()]
        terms = [t.lower() for t in re.findall(r"\w+", q) if len(t) > 1]
        if not hit and terms:
            hit = [i for i, l in enumerate(lines) if all(t in l.lower() for t in terms)]
        if not hit:
            mark_outcome(info, "empty")
            return (self.L("[recall:%s \u2014 nessuna riga contiene %r; il testo ha %d righe, %d caratteri: usa offset]",
                           "[recall:%s \u2014 no line contains %r; the text has %d lines, %d characters: use offset]")
                    % (rid, q, len(lines), len(text)))
        keep = sorted({j for i in hit for j in (i - 1, i, i + 1) if 0 <= j < len(lines)})
        starts, pos = [], 0
        for l in lines:
            starts.append(pos)
            pos += len(l) + 1
        out = [self.L("[recall:%s \u2014 messaggio %d (%s%s): %d righe su %d contengono %r (con una riga di contesto; "
                      "numero di riga e carattere iniziale; per il testo intorno usa offset)]",
                      "[recall:%s \u2014 message %d (%s%s): %d lines of %d contain %r (with one line of context; "
                      "line number and starting character; for the surrounding text use offset)]")
               % (rid, r[2] + 1, r[3], (" " + r[4]) if r[4] else "", len(hit), len(lines), q)]
        prev = None
        for j in keep:
            if prev is not None and j != prev + 1:
                out.append("\u22ee")
            out.append("%s%d@%d: %s" % (">" if j in hit else " ", j + 1, starts[j], lines[j]))
            prev = j
        txt = "\n".join(out)
        fitted = self.fit_tokens(txt, self.cfg.recall_max_tokens)
        if meta is not None:
            # 0.3.5: the exact line set the model received (0-based line indices of the record); cut = shortened
            meta.append({"rid": rid, "idx": r[2], "rank": 0, "tokens": r[6], "query": q, "lines": len(hit),
                         "line_set": keep, **({"cut": True} if fitted != txt else {})})
        return fitted

    def recall(self, conv: str, args, max_idx: int | None = None, meta: list | None = None,
               max_tokens: int | None = None, info: dict | None = None) -> str:
        """id (testo esatto, solo della conversazione corrente), path (storia delle operazioni sul file), query
        (FTS5 bm25 + sottostringa esatta per percorsi/identificatori). Ambito del richiamo: appartenenza al
        prefisso inviato ora e, dove la catena non ha autorità, max_idx (esclude la domanda corrente e i rami
        successivi); l'archivio è per conversazione. Tetto: recall_max_tokens.
        meta (facoltativo): riceve un dict per pezzo restituito {rid, idx, rank, tokens} (giornale recall).
        info (facoltativo): riceve `outcome` (content / link / empty / not_found) e `max_idx` per il giornale.
        max_tokens: remaining context budget for an id page or the optional leaf selector."""
        if isinstance(args, str):
            try:
                args = json.loads(args or "{}")
            except ValueError:
                args = {"query": args}
        args = args if isinstance(args, dict) else {"query": str(args)}
        if not self.twin:
            out = self._recall(conv, args, max_idx, meta, max_tokens, info)
            if info is not None:
                info["max_idx"] = max_idx
                if not info.get("outcome"):
                    # nessun punto d'uscita si è dichiarato: testo d'archivio se è stato restituito un pezzo
                    info["outcome"] = "content" if meta else "empty"
            return quote_control_frames(out)
        rid = str(args.get("id") or "").strip().removeprefix("recall:").removeprefix("id=")
        if rid and self.store.get(rid, conv, twin=True) is None:
            return twinp.neutralize("recall: id not in this conversation: " + rid)
        # Twin protocol v1: the blocks come back with their provenance, and the archived text is neutralized
        # like any other foreign content (a marker stored in the archive must not come back as a live one).
        mine: list = [] if meta is None else meta
        before = len(mine)
        body = twinp.neutralize(quote_control_frames(self._recall(conv, args, max_idx, mine, max_tokens, info)))
        if info is not None:
            info["max_idx"] = max_idx
            if not info.get("outcome"):
                info["outcome"] = "content" if mine else "empty"
        head = self.twin_recall_head(conv, mine[before:])
        return (head + "\n" + body) if head else body

    def twin_recall_head(self, conv: str, meta: list) -> str:
        """Provenance header of a recall result: one ``<|mem …|>`` for a single block, an ``<|index|>`` of the
        returned blocks when there are several. Empty when the engine returned no identified block."""
        rows = []
        marks = self.store.twin_marks(conv)
        for e in meta or []:
            rid = e.get("rid")
            r = self._archive_row(rid, conv) if rid else None
            if r is None:
                continue
            role, text = r[3], r[5] or ""
            kind = {"tool": "tool", "assistant-reasoning": "think", "assistant-tool-args": "args"}.get(role, "msg")
            base = "tool" if kind == "tool" else (role or "")
            rows.append((rid, kind, int(r[6] or 0),
                         self.twin_prov(base, text, failed=marks.get(rid) == "failed"),
                         self.twin_keywords(rid, text)))
        if not rows:
            return ""
        if len(rows) == 1:
            rid, kind, tok, prov, keys = rows[0]
            return twinp.mem(rid, kind, tok, prov, src="", keys=keys)
        return twinp.index_block([twinp.index_line(*r) for r in rows])

    def _recall(self, conv: str, args: dict, max_idx, meta, max_tokens, info=None) -> str:
        """Scelta del motore di recall (il risultato passa da quote_control_frames in `recall`)."""
        if self.cfg.recall_struct or self.cfg.recall_multi or self.cfg.recall_flex:
            if getattr(self, "_recall2", None) is None:
                from .recall2 import Recall2
                self._recall2 = Recall2(self)
            # Recall2.recall tries the leaf selector first when recall_leaf_select is on
            return self._recall2.recall(conv, args, max_idx, meta, max_tokens=max_tokens, info=info)
        if getattr(self.cfg, "recall_leaf_select", False):
            out = self._leaf_recall(conv, args, max_idx, meta, max_tokens)
            if out is not None:
                return out
        if max_tokens is not None:
            out = self._recall_page(conv, args, max_idx, meta, max_tokens, info=info)
            if out is not None:
                return out
        return self.recall_legacy(conv, args, max_idx, meta, info=info)

    _LEAF_RID = re.compile(r"\b([rta][0-9a-f]{12})\b")

    def _leaf_recall(self, conv: str, args: dict, max_idx, meta, max_tokens) -> str | None:
        """recall_leaf_select: estratto a sotto-blocchi foglia (leafsel.py) di UN'uscita strutturata.
        - id (+ query facoltativa), senza offset/mode/path: il testo di quell'id;
        - solo query: la prima uscita di strumento (più recente) che contiene la query come sottostringa;
        - guida: la query e/o l'ultima domanda dell'utente (self.question, impostata dal server; dichiarata
          nell'intestazione). None = comportamento di serie (offset, path, mode, formato incerto, nessuna scelta,
          testo che sta già intero nel budget)."""
        from . import leafsel
        if any(args.get(k) not in (None, "", [], {}) for k in ("offset", "path", "mode", "queries")):
            return None          # offset (anche 0 = lettura sequenziale), path, mode: comportamento di serie
        q = str(args.get("query") or "").strip()
        question = getattr(self, "question", "") or ""
        rid = str(args.get("id") or "").strip().removeprefix("recall:").removeprefix("id=")
        r = None
        note = ""

        def by_question():
            # l'uscita di strumento più recente, prima della domanda, in cui la domanda sceglie dei blocchi
            with self.store.lock:
                cand = self.store.db.execute(
                    "SELECT rid FROM archive WHERE conv=? AND role='tool' AND " + chain_ok()
                    + " ORDER BY idx DESC LIMIT 8",
                    (conv, 10 ** 9 if max_idx is None else max_idx)).fetchall()
            for (c,) in cand:
                rc = self.store.get(c, conv, twin=bool(self.twin))
                if rc is not None and leafsel.select(rc[5] or "", question):
                    return rc
            return None

        if rid:
            r = self.row_in_scope(rid, conv, max_idx)
            if r is None:
                m = self._LEAF_RID.search(rid)
                r = self.row_in_scope(m.group(1), conv, max_idx) if m else None
            if r is None and question:
                # id che non esiste (testo, numero, id senza 'r'): dichiarato nell'intestazione
                r = by_question()
                if r is not None:
                    shown = (rid[:60] + "\u2026") if len(rid) > 60 else rid
                    note = self.L("; «%s» non è un id d'archivio: usato id=%s", "; %r is not an archive id: "
                                  "used id=%s") % (shown, r[0])
        elif q:
            # più candidati: fra le uscite di strumento che contengono la query (fino a 8, le
            # più pertinenti prima) la prima in cui il selettore sceglie dei blocchi; se nessuna, la prima trovata
            first = None
            for h in self.store.search(conv, q, limit=8, max_idx=max_idx, twin=bool(self.twin)):
                if h[2] != "tool":
                    continue
                rc = self.store.get(h[0], conv, twin=bool(self.twin))
                if rc is None:
                    continue
                first = first or rc
                if leafsel.select(rc[5] or "", question, q):
                    r = rc
                    break
            r = r or first
            if r is None and question:
                # query che non compare in nessuna uscita: si sceglie con la domanda, dichiarato nell'intestazione
                r = by_question()
                if r is not None:
                    shown = (q[:60] + "\u2026") if len(q) > 60 else q
                    note = self.L("; la query «%s» non compare in nessuna uscita", "; the query %r appears in no "
                                  "output") % shown
                    q = ""
        if r is None or r[3] != "tool":
            return None
        text = r[5] or ""
        cap = self.cfg.recall_max_tokens if max_tokens is None else min(max_tokens, self.cfg.recall_max_tokens)
        if not q and self.tc.count(text) <= cap - 80:
            return None          # solo id e il testo entra intero: lo legge intero (comportamento di serie)
        where = self.L("messaggio %d (%s%s)", "message %d (%s%s)") % (r[2] + 1, r[3], (" " + r[4]) if r[4] else "") \
            + note
        t0 = time.time()
        out, info = leafsel.leaf_recall(text, question, q, r[0], where, self.tc.count, cap, rn=self.rn,
                                        lang=self.lang)
        ms = round((time.time() - t0) * 1000, 2)
        if out is None:
            self.journal.log("recall_leaf", conv=conv, rid=r[0], used=False, why=info, ms=ms)
            return None
        self.journal.log("recall_leaf", conv=conv, rid=r[0], used=True, ms=ms, **info)
        if meta is not None:
            meta.append({"rid": r[0], "idx": r[2], "rank": 0, "tokens": r[6], "leaf": info["blocks"],
                         "lines": info["lines"][:40], "leaf_lines": list(info["lines"])})
        return out

    def _id_frame_tokens(self, rid: str, r, total: int, head_fn=None) -> int:
        """Upper bound (tokens) of the header + continuation line that recall_legacy adds around an id chunk."""
        head = self.L("[recall:%s \u2014 messaggio %d (%s%s), %d token, caratteri %d\u2013%d di %d]\n",
                      "[recall:%s \u2014 message %d (%s%s), %d tokens, characters %d\u2013%d of %d]\n") % (
            rid, r[2] + 1, r[3], (" " + r[4]) if r[4] else "", r[6], total, total, total)
        if head_fn is not None:
            head = head_fn(r, total, total, total)
        tail = self.L("\n[continua: %s id=%s offset=%d]", "\n[continues: %s id=%s offset=%d]") % (self.rn, rid, total)
        return self.tc.count(head) + self.tc.count(tail) + 2

    def _archive_row(self, rid: str, conv: str, max_idx: int | None = None):
        """The archived block for an id, on the single scope of `row_in_scope`.

        Protocol ON (twin): strictly a block of THIS conversation (what it submitted, or what it was
        granted membership of). Protocol OFF: the current conversation or the prefix being sent now --
        never another conversation of the same archive, even when the id is deduplicated and the record
        is owned by the first conversation that used it.
        """
        return self.row_in_scope(rid, conv, max_idx)

    def recall_legacy(self, conv: str, args: dict, max_idx: int | None = None, meta: list | None = None,
                      head_fn=None, info=None) -> str:
        """recall di serie (id / path / query). head_fn: intestazione alternativa per id (recall2)."""
        rid = str(args.get("id") or "").strip().removeprefix("recall:").removeprefix("id=")
        try:
            off = max(0, int(args.get("offset") or 0))
        except (TypeError, ValueError):
            off = 0
        lim = self.cfg.recall_max_chars
        if rid:
            r = self.row_in_scope(rid, conv, max_idx)
            if r is None:
                mark_outcome(info, "not_found")
                return self.L("recall: id %s non trovato nell'archivio (gli id validi sono quelli scritti dal gestore "
                              "del contesto; prova con query o path)",
                              "recall: id %s not found in the archive (valid ids are the ones written by the context "
                              "manager; try query or path)") % rid
            text = r[5] or ""
            q = str(args.get("query") or "").strip()
            if q:
                # 0.3.0 (t_redacted): id + query = solo le righe di QUESTO testo che contengono la query (con una
                # riga di contesto), non il pezzo dall'inizio. A finestra piccola il pezzo dall'offset non arrivava
                # mai alla riga cercata.
                return self._recall_lines(rid, r, text, q, meta, head_fn, info=info)
            chunk = text[off:off + lim]
            raw = chunk
            if getattr(self.cfg, "recall_leaf_select", False):
                # header and continuation line count against recall_max_tokens (default: only the chunk does)
                frame = self._id_frame_tokens(rid, r, len(text), head_fn)
                chunk = self.fit_tokens(chunk, max(self.cfg.recall_max_tokens - frame, 0), exact=True)
            else:
                chunk = self.fit_tokens(chunk, self.cfg.recall_max_tokens)
            verbatim = True
            if chunk != raw:
                # paging by id: drop fit_tokens' notice, the header and the [continues: ... offset=N] line already say
                # where the page ends. Left in, the notice was counted as data and the next offset skipped as many
                # real characters as the notice is long (146 per page in English).
                cut = max(chunk.rfind("\n[recall troncato"), chunk.rfind("\n[recall truncated"))
                if cut >= 0 and raw.startswith(chunk[:cut]):
                    chunk = chunk[:cut]
                else:
                    verbatim = False
            if meta is not None:
                # 0.3.5: [offset, offset + chars) is exactly what the model received (a page); cut when it is not
                meta.append({"rid": rid, "idx": r[2], "rank": 0, "tokens": r[6], "offset": off, "chars": len(chunk),
                             **({} if verbatim else {"cut": True})})
            head = self.L("[recall:%s \u2014 messaggio %d (%s%s), %d token, caratteri %d\u2013%d di %d]\n",
                          "[recall:%s \u2014 message %d (%s%s), %d tokens, characters %d\u2013%d of %d]\n") % (
                rid, r[2] + 1, r[3], (" " + r[4]) if r[4] else "", r[6], off, off + len(chunk), len(text))
            if head_fn is not None:
                head = head_fn(r, off, len(chunk), len(text))
            tail = "" if off + len(chunk) >= len(text) else \
                self.L("\n[continua: %s id=%s offset=%d]", "\n[continues: %s id=%s offset=%d]") % (
                    self.rn, rid, off + len(chunk))
            return head + chunk + tail
        path = str(args.get("path") or "").strip()
        if path:
            ops = self.store.fileops(conv, path, max_idx=max_idx)
            if not ops:
                mark_outcome(info, "empty")
                return self.L("recall: nessuna operazione registrata sul file %r",
                              "recall: no operation recorded on the file %r") % path
            out = [self.L("[recall: storia del file %r, %d operazioni, dalla più vecchia; per lo stato attuale "
                          "rileggilo]", "[recall: history of the file %r, %d operations, oldest first; for the "
                          "current state re-read it]") % (path, len(ops))]
            for k, (idx, op, p2, esito, ra, ro, head) in enumerate(ops):
                out.append(self.L("- messaggio %d: %s %s \u2014 %s \u00b7 argomenti: id=%s \u00b7 risultato: id=%s "
                                  "\u00b7 %s", "- message %d: %s %s \u2014 %s \u00b7 arguments: id=%s \u00b7 "
                                  "result: id=%s \u00b7 %s")
                           % (idx + 1, op, p2, outcome_text(esito, self.lang), ra, ro, head))
                if meta is not None:
                    meta.append({"rid": ro, "idx": idx, "rank": k, "tokens": 0, "path": p2})
            return self.fit_tokens("\n".join(out), self.cfg.recall_max_tokens)
        q = str(args.get("query") or "").strip()
        if not q:
            mark_outcome(info, "empty")
            return self.L("recall: serve id, path oppure query", "recall: id, path or query is required")
        exact = self.store.search(conv, q, limit=6, max_idx=max_idx, twin=bool(self.twin))
        fts = self.store.search_fts(conv, q, limit=12, max_idx=max_idx, twin=bool(self.twin))
        hits, seen = [], set()
        for h in exact + fts:                       # prima le corrispondenze esatte (più recenti), poi bm25
            if h[0] not in seen:
                seen.add(h[0])
                hits.append((h, h in exact))
        if not hits:
            mark_outcome(info, "empty")
            return self.L("recall: nessun risultato per %r", "recall: no results for %r") % q
        terms = [t.lower() for t in re.findall(r"\w+", q) if len(t) > 1]
        out = [self.L("[recall: %d risultati per %r (prima i testi che contengono la frase esatta, poi per "
                      "pertinenza)]", "[recall: %d results for %r (first the texts that contain the exact phrase, "
                      "then by relevance)]") % (len(hits), q)]
        budget = self.cfg.recall_max_tokens - self.tc.count(out[0])
        for rank, ((rid2, idx, role, name, content, tokens), is_exact) in enumerate(hits):
            low = content.lower()
            p = low.find(q.lower()) if is_exact else min([x for x in (low.find(t) for t in terms) if x >= 0],
                                                         default=0)
            a0 = max(0, p - 400)
            s = content[a0:p + len(q) + 1200]
            block = "\n--- id=%s \u00b7 %s %d (%s%s) \u00b7 %d token%s%s\n%s" % (
                rid2, self.L("messaggio", "message"), idx + 1, role, (" " + name) if name and role == "tool" else "",
                tokens, self.L("", "s"), "" if len(s) >= len(content) else
                self.L(" \u00b7 estratto, testo intero con id", " \u00b7 excerpt, full text with id"), s)
            t = self.tc.count(block)
            was_cut = False
            if t > budget:
                if rank < 2 and budget > 300:
                    block = self.fit_tokens(block, budget)
                    t = budget
                    was_cut = True
                else:
                    out.append(self.L("\n[altri %d risultati non mostrati: affina la query]",
                                      "\n[%d more results not shown: refine the query]") % (len(hits) - rank))
                    break
            out.append(block)
            budget -= t
            if meta is not None:
                # 0.3.5: offset + chars = the excerpt the model received, verbatim (cut when shortened afterwards)
                meta.append({"rid": rid2, "idx": idx, "rank": rank, "tokens": tokens, "chars": len(s),
                             "offset": a0, "exact": is_exact, **({"cut": True} if was_cut else {})})
        return "\n".join(out)

    def args_id(self, conv: str, i: int, m: dict) -> str:
        """Id della riga degli argomenti del messaggio i di conv.

        L'id canonico è condiviso da messaggi che canonicalizzano uguale ma hanno testo diverso
        (chiavi duplicate): la riga della prima conversazione non va riusata per l'altra. Se la riga
        canonica esiste con un altro testo (o in un'altra conversazione), questa conversazione usa
        un id derivato dal testo originale, così il suo prompt contiene i suoi argomenti e non quelli
        del proprietario canonico. Il proprietario (primo inserimento) mantiene l'id canonico.
        Il chiamante inserisce la riga con questo id (il batch insert lo fa).
        """
        canon = aid_for(i, m)
        raw = args_text(m)
        row = self.store.get(canon)
        if row is not None:
            # Same raw text (even in another conversation): the canonical row carries the same
            # content, so reusing it is safe and keeps the released behaviour for genuine ties.
            # Different raw text: the canonical row is another message's arguments, never reuse it.
            if content_text(row[5]) == raw:
                return canon
            return "a" + H("argsraw", str(i), raw)[:12]
        return canon

    def remember_internal(self, conv: str, h_last: str, msgs: list, strip_content: str = "",
                          strip_reasoning: str = "", raw: list | None = None) -> None:
        """Eventi interni (chiamata recall + risultato) inseriti dopo l'ultimo messaggio client, chiavati dal suo
        hash e dal prefisso esatto: alla richiesta successiva vengono reinseriti identici, così il prefisso
        fisico resta stabile. Senza `raw` la riga non è verificabile e non viene riprodotta."""
        rh = raw_fp(raw) if raw is not None else None
        self.store.add_insert(h_last, conv, msgs, strip_content, strip_reasoning, rh=rh,
                              scoped=bool(self.twin))

    # ---------- ancora di masking ----------
    @staticmethod
    def anchor_cut(phys: list, origin: list, frontier: int) -> int:
        """Indice fisico F tale che phys[:F] è un prefisso che nessun pacchetto futuro cambierà e che il template
        rende identico anche dentro il prompt completo: phys[F] è un messaggio client user/assistant (mai tool,
        mai evento interno), e tutto ciò che viene prima ha indice client < frontiera."""
        f = next((j for j, i in enumerate(origin) if i is not None and i >= frontier), len(phys) - 1)
        while f > 1 and (origin[f] is None or phys[f].get("role") not in ("user", "assistant")):
            f -= 1
        return max(f, 0)

    @staticmethod
    def prefix_hash(phys: list, tools, params: dict) -> str:
        return H(json.dumps({"m": phys, "t": tools, "p": params}, sort_keys=True, ensure_ascii=False))

    def _anchor(self, conv, seg, req, phys, origin, per, tools, mask_ev, upstream) -> list:
        """Dopo un pacchetto di mask: (1) se c'è l'ancora del pacchetto precedente ed è ancora prefisso esatto del
        nuovo prompt fisico, RESTORE (Strata riparte dalla vecchia frontiera invece che dal checkpoint radice);
        (2) richiesta di 1 token col prompt fisico fino alla nuova frontiera (Strata mette un checkpoint esattamente
        lì); (3) SAVE in un file nuovo = nuova ancora. La richiesta vera che segue riparte dalla nuova frontiera."""
        cfg, events = self.cfg, []
        if not state_available(upstream):
            return events
        params = {k: v for k, v in req.items() if k not in ("messages", "tools", "stream", "stream_options",
                                                             "max_tokens", "max_completion_tokens", "n",
                                                             "tool_choice")}
        if volatile_pictures(phys):
            # Un'immagine da fuori (url, percorso) può cambiare contenuto sotto lo stesso nome, e il prefisso fisico
            # la hasherebbe uguale: il KV ripristinato sarebbe l'embedding di un'altra immagine. Meglio rifare il
            # prompt intero che riattivare uno stato di cui non si può garantire l'identità (i data: URI, che
            # portano i byte con sé, continuano a essere ancorati).
            events.append(self.journal.log("anchor_skip", conv=conv, seg=seg, reason="volatile_picture"))
            return events
        old = self.store.anchor(conv, seg)
        t0 = time.time()
        if old:
            oidx, ophash, ofile, _ = old
            oF = next((j for j, i in enumerate(origin) if i is not None and i >= oidx), None)
            if oF is not None and self.prefix_hash(phys[:oF], tools, params) == ophash:
                try:
                    r = upstream.slot("restore", ofile)
                    events.append(self.journal.log("anchor_restore", conv=conv, seg=seg, file=ofile, index=oidx,
                                                   ms=round((time.time() - t0) * 1000), result=r))
                except Exception as e:  # noqa: BLE001
                    events.append(self.journal.log("anchor_error", conv=conv, step="restore", error=str(e)[:300]))
                    if not state_available(upstream):
                        return events  # a fatal RESTORE must not fall through to generation and SAVE
            else:
                events.append(self.journal.log("anchor_stale", conv=conv, seg=seg, index=oidx))
        F = self.anchor_cut(phys, origin, mask_ev["frontier_index"])
        ftok = sum(per[:F]) + self.tools_tokens(tools)
        if F <= 1 or ftok < cfg.anchor_min_tokens or origin[F] is None:
            events.append(self.journal.log("anchor_skip", conv=conv, seg=seg, phys_index=F, est_tokens=ftok))
            return events
        idx = origin[F]
        if not state_available(upstream):
            return events
        t1 = time.time()
        try:
            r = labeled_chat(upstream, {**params, "messages": phys[:F], "tools": tools,
                                        "max_tokens": 1, "stream": False}, "anchor")
            u = r.get("usage") or {}
            t2 = time.time()
            fn = "%s-seg%d-anchor%d.bin" % (conv, seg, idx)
            if not state_available(upstream):
                return events
            s = upstream.slot("save", fn)
            self.store.set_anchor(conv, seg, idx, self.prefix_hash(phys[:F], tools, params), fn,
                                  int(u.get("prompt_tokens") or 0))
            events.append(self.journal.log(
                "anchor_save", conv=conv, seg=seg, file=fn, index=idx, phys_index=F, prompt_tokens=u.get("prompt_tokens"),
                cached=(u.get("prompt_tokens_details") or {}).get("cached_tokens"),
                prompt_read=(r.get("timings") or {}).get("prompt_n"), prefill_ms=round((t2 - t1) * 1000),
                save_ms=round((time.time() - t2) * 1000), total_ms=round((time.time() - t0) * 1000), result=s))
            if old and old[2] != fn and cfg.slot_dir:
                try:
                    os.remove(os.path.join(cfg.slot_dir, old[2]))
                except OSError:
                    pass
                if cfg.kv_archive:
                    from .kvarchive import discard
                    discard(cfg, old[2], self.journal)
        except Exception as e:  # noqa: BLE001
            events.append(self.journal.log("anchor_error", conv=conv, step="save", error=str(e)[:300]))
        return events
