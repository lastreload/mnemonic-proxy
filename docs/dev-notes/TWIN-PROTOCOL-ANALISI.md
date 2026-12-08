# ANALISI — protocollo «gemellato» v1 lato proxy

Albero di partenza: `main` = `178da0d` (0.3.38). Ramo: `feat/twin-protocol-v1`.
Tutti i riferimenti `file:riga` sono su `178da0d`.

## 1. Punti di aggancio esistenti

### 1.1 Segnaposti delle uscite nascoste
| cosa | dove | note |
|---|---|---|
| testi dei segnaposti/ricevute | `ctxproxy/core.py:48-89` | `PLACEHOLDER`, `OUT_PLACEHOLDER(_EN)`, `OUT_RECEIPT(_EN)`, `DROP_NOTE(_EN)`, `RECEIPT_OPEN` |
| riconoscimento | `core.py:97-100` `is_placeholder()` | usato dal masking per non ri-mascherare |
| **produzione del segnaposto** | `core.py:1370-1381` `Manager.out_placeholder()` | **unico** punto che genera il testo che il modello legge al posto di un'uscita nascosta; funzione pura di `(info, orig, n, rid, rid_args)` + `self.cfg/lang/rich/rn` |
| ricevuta tipizzata | `ctxproxy/paging.py` `typed_receipt()` | chiamata da `out_placeholder` |
| origine leggibile | `core.py:688-698` `origin_text()` | `read src/a.js`, `bash \`npm test\`` |
| applicazione nel prompt | `core.py:1433-1438` (dentro `build`) | `masks.get(hs[i])` + `role=="tool"` → sostituisce `content` |
| segnaposto del ragionamento | `core.py:1451-1458` | il ragionamento nascosto **spariva** (nessun segnaposto): resta così |
| segnaposto degli argomenti | `core.py:1459-1462`, `masked_calls()` `core.py:532` | `ARGS_SUFFIX` |
| nota dello scambio usa-e-getta | `core.py:1419-1430` | `DROP_NOTE` |

Conseguenza: per la funzione 1 basta intervenire in `out_placeholder` (+ i chiamanti
di `is_placeholder`, che devono riconoscere anche il formato nuovo).

### 1.2 Recall
| cosa | dove |
|---|---|
| ingresso unico | `core.py:2701-2714` `Manager.recall()` → `quote_control_frames(self._recall(...))` |
| scelta del motore | `core.py:2716-2732` `_recall()` (recall2 / leafsel / `_recall_page` / `recall_legacy`) |
| pagina per id | `core.py:2597-2664` `_recall_page()` — `rid` accetta già i prefissi `recall:` e `id=` (riga 2604) |
| righe per query | `core.py:2666-2699` `_recall_lines()` |
| legacy (query/path) | `core.py:2831-2946` `recall_legacy()` |
| filtro di conversazione | `Store.get(rid, conv)` `core.py:979`, `chain_ok()` `core.py:503` |
| chiamata dal server | `ctxproxy/server.py:994-1031` `_fit_result` / `_tools_call` `server.py:1191` |

`Manager.recall()` è **l'unico** punto da cui esce un blocco d'archivio verso il
modello: è lì che va la neutralizzazione (§3) e l'intestazione con `prov`.

`_recall_page` riconosce `id=…` e `recall:…`: un `<|mem id=r…|>` resta quindi
richiamabile anche se il modello copia l'intero marcatore, perché l'id è estratto
dal campo `id`. Per sicurezza il nuovo codice normalizza anche `<|mem id=`.

### 1.3 Marcature (marks), pin, usa-e-getta
| cosa | dove |
|---|---|
| scansione dai messaggi **utente** | `core.py:2089-2107` `_scan_marks()` (idempotente, rivede tutta la storia) |
| grammatica dei pin | `core.py:643-653` `pin_texts()` (`📌`, `!!`, `[[importante]]`) |
| grammatica usa-e-getta | `core.py:645,656-658` `is_disposable()` (`🗑`, `~`) |
| tabelle | `pins`, `drops` in `SCHEMA` `core.py:878-897` |
| API | `server.py:1222-1268` `marks()` / `mark_action()`; HTTP `GET/POST /v1/strata/marks` `server.py:1491,1526` |
| blocco «Punti fermi» | `core.py:2542-2573` `pins_block()` (solo allo switch di segmento) |

`_scan_marks` guarda solo `is_human_user(m)`. Le marcature del **modello** sono una
scansione gemella sui messaggi `role=="assistant"`, con lo stesso punto di chiamata
(`prepare`, `core.py:1618`) e la stessa idempotenza.

### 1.4 auto_recall
`core.py:1960-2049` `_auto_recall()`; candidati `auto_candidates()` `core.py:1899`;
query deterministica `_auto_query()` `core.py:1871`; id nascosti `_hidden_rids()`
`core.py:1856-1869` (**riusato per l'indice**, funzione 3); inserti stabili per hash
in `inserts` (`Store.add_insert` `core.py:1188`).

### 1.5 Rendering del prefisso e cache
| cosa | dove |
|---|---|
| costruzione del prompt fisico | `core.py:1389-1487` `Manager.build()` |
| blocco note di segmento | inserito come `role=user` in `build` `core.py:1395-1404` |
| blocco pin | `build` `core.py:1398-1399` (prima delle note) |
| stima/rendering | `core.py:1345-1367` `estimate()` → `render.render_pieces` (template vero) |
| sequenza di `prepare` | `core.py:1577-1765`: build → estimate → mask → build → … → auto_recall → build |
| invalidazione misurata | `core.py:1814-1854` `_invalidation()` (campo `invalidated` di `Prepared`) |
| ancora di masking | `core.py:2969…` `_anchor()`, `anchor_cut()` `core.py:2956` |
| hash del prefisso | `core.py:2966` `prefix_hash()` |
| indice d'archivio (vecchio, testuale) | `core.py:2403-2428` `archive_index()` — usato **solo** nel messaggio di switch |

`_invalidation()` è già lo strumento di misura: dice causa e token di prefisso
invalidati rispetto alla richiesta precedente. Le misure della funzione 3 e 4 si
leggono da lì (eventi `invalidation` del giornale).

### 1.6 Scelte «per conversazione»
`prompt_lang()` `core.py:1263-1273` e `receipt_detail()` `core.py:1275-1285`:
chiave `kv`, decisa alla prima richiesta, `existed=True` (archivio già presente ma
nessuna scelta registrata) → comportamento vecchio. `existed` è calcolato in
`prepare` a `core.py:1586`. La stretta di mano del protocollo usa **esattamente**
questo schema (`twin:<conv>`).

### 1.7 Intestazioni di richiesta
`server.py:1572`: `hint = self.headers.get("X-Strata-Conversation") or req.get("prompt_cache_key")`.
È il solo punto in cui un'intestazione HTTP entra nel percorso gestito; il valore
arriva a `Manager.prepare(req, upstream, hint)` attraverso `Proxy.chat` →
`_chat_managed` → `_prepare` (`server.py:137,246,272`). Gli adattatori
Anthropic/Responses (`api_anthropic.py`, `api_responses.py`) chiamano `proxy.chat`
con il loro `hint`.

### 1.8 Statistiche FTS già presenti
`FTS_SCHEMA` `core.py:900-905`: `archive_fts` (fts5, contenuto esterno su `archive`,
`tokenize='unicode61 remove_diacritics 2'`). `search_fts_scored()` `core.py:1015`
usa `-bm25`. Per le parole chiave rare serve la **frequenza documentale** dei
termini: si ottiene con una tabella `fts5vocab` sullo stesso indice
(`CREATE VIRTUAL TABLE … USING fts5vocab(archive_fts, 'row')` → `(term, doc, cnt)`),
che non è un indice nuovo né un modello nuovo: è una vista sull'indice esistente.

### 1.9 Opzioni per profilo
`profiles.py:78-108` `ProfileSpec.raw_config()`: un profilo può sovrascrivere
**qualunque** campo di `Config` tranne `PROFILE_ONLY`. Quindi i campi nuovi sono
per profilo senza codice aggiuntivo. `PROFILE_ONLY = {"tokenizer",
"window_override", "engine_aliases"}` `profiles.py:36`.

### 1.10 Percorso della risposta (per `twin_strip_marks`)
- non-stream: `server.py:_chat_managed` → messaggio finale restituito al client;
- stream: `server.py:1055-1178` `_round()`, con già un meccanismo di trattenuta del
  contenuto (`held_content`, righe 1070-1106) e `_emit_delta()` `server.py:1044`.
  Una marcatura può arrivare spezzata fra due chunk: serve un filtro con stato
  (automa che trattiene solo un possibile prefisso di marcatore).

## 2. Impatto su chiamanti e test

| intervento | chiamanti toccati | test esistenti a rischio |
|---|---|---|
| `out_placeholder` formato nuovo | `build` `core.py:1437` | `tests/test_default_identity.py`, `test_proxy.py`, `test_protocol_evidence.py`, `test_tool_heads.py`: tutti con protocollo **spento** → nessun cambiamento |
| `is_placeholder` riconosce `<\|mem` | `_mask_batch`, `_mask_current_tools`, `paging` | nessuno (aggiunta) |
| nuovo blocco in `build` | `prepare` (3 punti di ricostruzione) | solo con protocollo acceso |
| `recall()` neutralizza | server, recall2, leafsel | con protocollo spento il testo non cambia (la funzione è l'identità) |
| `_scan_marks_twin` | `prepare` `core.py:1618` | nessuno (nuova chiamata, no-op a protocollo spento) |
| campi nuovi in `Config` | `from_dict`, `profiles` | `test_readme_static.py` controlla che le opzioni documentate esistano → va aggiornata la tabella in `docs/` |
| header `X-Mnemonic-Twin` | `server.py:1572` zona | `test_proxy.py` (handler) — aggiunta compatibile |
| tabelle nuove | `Store.__init__` | `test_forget.py` (cancellazione di una conversazione) → le tabelle nuove vanno aggiunte a `forget.py` |

`ctxproxy/forget.py` cancella per conversazione: le tabelle nuove
(`twin_facts`, `twin_hide`) vanno nel suo elenco, altrimenti `forget` lascia
residui (e il suo test di completezza fallisce).

## 3. Sicurezza: perimetro

Sorgenti **non** generate dal proxy che finiscono nel prompt fisico:
1. `content` dei messaggi del client (`user`, `tool`, `assistant` del client, `system`);
2. argomenti delle tool call del client;
3. risultati dei recall (`Manager.recall`) e degli inserti di auto_recall;
4. testo dei pin e delle note di passaggio (generate dal modello);
5. prima richiesta utente letterale nel messaggio di switch;
6. indice d'archivio (`archive_index`) — contiene nomi e argomenti di chiamata.

Tutte e sei passano per `build()` o per `recall()`. La neutralizzazione va messa:
- in `build()`, su ogni `content` di messaggio che **non** è prodotto dal proxy;
- in `recall()` (un solo punto, già esistente, accanto a `quote_control_frames`);
- in `archive_index()`, `pins_block()`, `_switch()` (testi ricomposti dal proxy a
  partire da contenuto altrui).

Escape scelto: `<|` → `<\|` **solo** davanti a una parola chiave del protocollo
(`mem`, `mnemo`, `budget`, `pin`, `fact`, `drop`, `failed`, `index`, `facts`, con
spazi interni e maiuscole tollerati). Reversibile e documentato; non tocca nessun
altro `<|`, quindi i token speciali del template (`<|im_start|>` ecc.) non cambiano.

Marcature del modello: accettate solo da `role=="assistant"` **senza** `name`
(un messaggio di strumento ha `role=="tool"`), nella conversazione corrente, e con
`src`/`id` risolto con `Store.get(rid, conv)` + `chain_ok` (stesso ambito del recall).

## 4. Opzioni nuove (tutti i default = comportamento di oggi)

| opzione | default | effetto |
|---|---|---|
| `twin_protocol` | `""` | `"v1"` accende il protocollo per le conversazioni nuove |
| `twin_accept_header` | `false` | accetta `X-Mnemonic-Twin: v1` come stretta di mano |
| `twin_index_max_tokens` | `1200` | tetto dell'indice dei blocchi nascosti |
| `twin_facts_max_tokens` | `800` | tetto del registro dei fatti |
| `twin_keywords` | `4` | parole chiave per segnaposto (3-5; 0 = nessuna) |
| `twin_budget_bucket` | `5` | granularità in punti percentuali della riga di budget |
| `twin_strip_marks` | `false` | toglie le marcature dal testo inviato al client |

Chiave `kv` per conversazione: `twin:<conv>` → `"v1"` o `"off"`.

## 5. Posizione dei blocchi e cache dei prefissi (decisione)

- `<|mnemo v1|>`: **costante**, una riga, in testa al blocco di sistema del proxy.
  Non cambia mai → nessuna invalidazione dopo la prima richiesta.
- `<|index|>`/`<|facts|>`/`<|budget|>`: un unico blocco, inserito **dopo l'ultimo
  messaggio nascosto** del prompt fisico (la «frontiera del masking»). Motivo: quel
  blocco cambia esattamente quando un pacchetto di masking nasconde qualcosa, e un
  pacchetto invalida già il prefisso da `first_index` ≤ quella posizione. Costo
  aggiuntivo: zero token di prefisso in più.
- Se non c'è ancora nessun messaggio nascosto, il blocco va **subito prima della
  coda protetta** (`keep_recent_tokens`): l'indice è vuoto e il blocco è piccolo,
  quindi un cambio di bucket del budget fa rileggere al massimo la coda protetta.
- La riga di budget è **quantizzata** (`used` a multipli di `twin_budget_bucket`
  punti, `archived` arrotondato al migliaio): cambia raramente, non a ogni turno.
- Misura: evento `invalidation` già esistente (`_invalidation`, `core.py:1814`) più
  un evento nuovo `twin_block` con posizione, token e hash del blocco.

## 6. Ordine di lavoro (TDD)

1. `ctxproxy/twin.py`: grammatica, escape, parser, rendering (test unitari puri).
2. `Config` + stretta di mano + evento di giornale per valori sconosciuti.
3. `out_placeholder` formato nuovo + parole chiave + `prov` + `superseded`.
4. Indice + budget + registro dei fatti in `build`.
5. Marcature `assistant` → `_scan_marks_twin`.
6. Neutralizzazione (build, recall, archive_index, pins_block, switch).
7. `twin_strip_marks` (non-stream + stream con automa).
8. `forget.py`, README/docs/CHANGELOG, `docs/twin-protocol.md`.
9. Prova end-to-end con `fake_engine.py`, prompt fisici salvati.
