# Author: Maurizio Verde — LastReload
"""Un solo ambito di richiamo per tutti i percorsi del recall (difetti adiacenti alla PR #69).

1. Lettura fuori conversazione: `store.get(rid, conv) or store.get(rid)` in `recall_legacy`, nel
   selettore a foglia e in `Recall2._row` (e `around`, che poi assume la conversazione del record)
   faceva risolvere sul percorso del server un id di UN'ALTRA conversazione dello stesso archivio.
   L'ambito del server è: la conversazione corrente, più gli id del prefisso inviato ORA (la
   deduplica dell'archivio registra un testo identico sotto la prima conversazione proprietaria).
   Nessun ripiego globale; MCP resta consultazione esplicita dell'archivio (risolve la
   conversazione da sé, prima di chiamare il recall).
2. Rami fratelli sotto `max_idx`: `idx < max_idx` lasciava passare un ramo abbandonato con indice
   basso. Con una richiesta in corso l'ambito è l'appartenenza al prefisso inviato ora.
3. `auto_recall` usava un limite diverso dal recall manuale: un id suggerito dall'indizio poteva
   essere rifiutato dal recall che il modello chiama subito dopo.
4. Giornale: l'evento `recall` porta `outcome` (content / link / empty / not_found) e `max_idx`.

Niente GPU, niente inferenza: solo motore finto.   python3 -m unittest -v tests.test_recall_scope
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ctxproxy.core import (Config, Journal, Manager, Store, TokenCounter, aid_for,  # noqa: E402
                           is_human_user, rid_for)

SYSTEM_A = {"role": "system", "content": "You are agent ALPHA. " * 20}
SYSTEM_B = {"role": "system", "content": "You are agent BETA. " * 20}
TOOLS = [{"type": "function", "function": {"name": "read", "description": "read a file",
                                           "parameters": {"type": "object",
                                                          "properties": {"path": {"type": "string"},
                                                                         "offset": {"type": "integer"}}}}}]


def read_round(k: int, size: int, path: str, needle: str = "", body: str | None = None):
    """Una chiamata di lettura e il suo risultato, come il client li rimanda."""
    cid = "call_%d" % k
    text = body if body is not None else ("line %d of %s\n" % (k, path)) * (size // 24)
    if needle:
        text += needle + "\n"
    return [{"role": "assistant", "content": "", "reasoning_content": "step %d on %s" % (k, path),
             "tool_calls": [{"id": cid, "type": "function",
                             "function": {"name": "read",
                                          "arguments": json.dumps({"path": path, "offset": k * 4000})}}]},
            {"role": "tool", "tool_call_id": cid, "content": text}]


def turn(system: dict, question: str, n_rounds: int, path: str, size: int = 3500, first=None):
    """Un messaggio umano e poi n_rounds di traffico di strumenti: la forma di un agente senza interazione."""
    msgs = [system, {"role": "user", "content": question}]
    for k in range(n_rounds):
        msgs += read_round(k, size, path, body=first if k == 0 and first is not None else None)
    return msgs


def two_turns(system: dict, q1: str, q2: str, n_rounds: int, path: str, size: int = 3500, first=None):
    """Due messaggi umani: così l'ultimo messaggio umano NON è all'indice 1 e il taglio per indice
    (`idx < max_idx`) da solo non basta a nascondere i blocchi del primo turno."""
    msgs = turn(system, q1, n_rounds, path, size, first=first)
    msgs.append({"role": "user", "content": q2})
    for k in range(n_rounds, n_rounds + 4):
        msgs += read_round(k, size, path)
    return msgs


class Base(unittest.TestCase):
    cfg_over: dict = {}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cfg = Config.from_dict({"window": 131072, "mask_trigger": 12000, "mask_target": 6000,
                                "keep_recent_tokens": 3000, "min_mask_tokens": 200,
                                "prompt_language": "en", **self.cfg_over})
        self.store = Store(os.path.join(self.tmp.name, "a.sqlite"))
        self.mgr = Manager(cfg, self.store, TokenCounter(3.5), Journal(None))

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    @staticmethod
    def last_user(msgs):
        """Esattamente ciò che server.py calcola e passa come max_idx a ogni recall."""
        return max((i for i, m in enumerate(msgs) if is_human_user(m)), default=None)

    def prepared(self, msgs):
        p = self.mgr.prepare({"messages": msgs, "tools": TOOLS})
        return p, self.last_user(msgs)


# --------------------------------------------------------------------------- 1. fuori conversazione

JSONDOC = json.dumps({"service": {"name": "alpha-api", "secrets": {"token": "ALPHA-ONLY-7f3c"},
                                  "ports": [8080, 8443], "notes": ["alpha private note"] * 4}}, indent=1)


class TestNoReadOutsideTheConversation(Base):
    """Il percorso del server non deve mai consegnare testo di un'altra conversazione."""

    def two_conversations(self):
        a = turn(SYSTEM_A, "Read src/alpha.py and report", 20, "src/alpha.py", first=JSONDOC)
        pa, _ = self.prepared(a)
        b = turn(SYSTEM_B, "Read src/beta.py and report", 20, "src/beta.py")
        pb, lub = self.prepared(b)
        self.assertNotEqual(pa.conv, pb.conv, "le due conversazioni devono essere distinte")
        return pa, a, pb, b, lub

    def test_legacy_id_of_another_conversation_is_not_found(self):
        pa, a, pb, b, lub = self.two_conversations()
        alien = rid_for(3, a[3])
        self.assertIsNotNone(self.store.get(alien, pa.conv), "il testo deve essere nell'archivio di A")
        out = self.mgr.recall(pb.conv, {"id": alien}, max_idx=lub)      # senza max_tokens: recall_legacy
        self.assertIn("not found", out)
        self.assertNotIn("line 1 of src/alpha.py", out)

    def test_paging_id_of_another_conversation_is_not_found(self):
        pa, a, pb, b, lub = self.two_conversations()
        alien = rid_for(3, a[3])
        out = self.mgr.recall(pb.conv, {"id": alien}, max_idx=lub, max_tokens=4000)
        self.assertIn("not found", out)
        self.assertNotIn("line 1 of src/alpha.py", out)

    def test_arguments_id_of_another_conversation_is_not_found(self):
        pa, a, pb, b, lub = self.two_conversations()
        alien = aid_for(2, a[2])
        self.assertIsNotNone(self.store.get(alien, pa.conv))
        for args in ({"id": alien}, {"id": alien, "offset": 0}):
            out = self.mgr.recall(pb.conv, dict(args), max_idx=lub, max_tokens=4000)
            self.assertIn("not found", out, args)
            self.assertNotIn("src/alpha.py", out, args)


class TestLeafSelectorStaysInTheConversation(Base):
    cfg_over = {"recall_leaf_select": True, "recall_max_tokens": 400}

    def test_leaf_selector_does_not_read_another_conversation(self):
        a = turn(SYSTEM_A, "Read config.json and report", 20, "config.json", first=JSONDOC)
        pa, _ = self.prepared(a)
        alien = rid_for(3, a[3])
        self.assertEqual(self.store.get(alien, pa.conv)[5], JSONDOC)
        b = turn(SYSTEM_B, "Read src/beta.py and report", 20, "src/beta.py")
        pb, lub = self.prepared(b)
        self.mgr.question = "which token does the service use"
        out = self.mgr.recall(pb.conv, {"id": alien, "query": "token"}, max_idx=lub, max_tokens=4000)
        self.assertNotIn("ALPHA-ONLY-7f3c", out, "il selettore a foglia ha letto un'altra conversazione")
        self.assertIn("not found", out)


class TestStructuredPathStaysInTheConversation(Base):
    cfg_over = {"recall_struct": True, "recall_multi": True, "recall_flex": True}

    def test_mode_output_and_neighbors_do_not_cross_conversations(self):
        a = two_turns(SYSTEM_A, "Read src/alpha.py", "Now summarise it", 10, "src/alpha.py", first=JSONDOC)
        pa, lua = self.prepared(a)
        b = two_turns(SYSTEM_B, "Read src/beta.py", "Now summarise it", 10, "src/beta.py")
        pb, lub = self.prepared(b)
        self.assertNotEqual(pa.conv, pb.conv)
        self.assertTrue(lub is not None and lub > 3, "l'ultimo messaggio umano deve stare dopo i blocchi estranei")
        for args in ({"id": aid_for(2, a[2]), "mode": "output"},
                     {"id": rid_for(3, a[3]), "mode": "output"},
                     {"id": rid_for(3, a[3]), "mode": "neighbors"},
                     {"id": rid_for(3, a[3]), "mode": "call"}):
            out = self.mgr.recall(pb.conv, dict(args), max_idx=lub, max_tokens=4000)
            self.assertIn("not found", out, args)
            self.assertNotIn("src/alpha.py", out, args)
            self.assertNotIn("ALPHA-ONLY-7f3c", out, args)


class TestDedupedIdStaysReachable(Base):
    """Perimetro della correzione: gli id d'archivio non contengono la conversazione e l'inserimento è
    INSERT OR IGNORE, quindi un testo identico alla stessa posizione resta registrato sotto la PRIMA
    conversazione proprietaria. Quel testo è però nel prefisso che la seconda conversazione sta
    mandando ORA: il suo id deve continuare a risolvere. Togliere il ripiego globale senza questa
    eccezione renderebbe irraggiungibile un contenuto legittimo (guardia: verde prima e dopo)."""

    def test_id_owned_by_another_conversation_but_present_in_this_prefix_resolves(self):
        shared = "SHARED-OUTPUT-c41a\n" + ("same bytes in both conversations\n" * 40)
        a = turn(SYSTEM_A, "Read shared.log and report", 20, "shared.log", first=shared)
        pa, _ = self.prepared(a)
        b = turn(SYSTEM_B, "Read shared.log and report", 20, "shared.log", first=shared)
        pb, lub = self.prepared(b)
        self.assertNotEqual(pa.conv, pb.conv)
        rid = rid_for(3, b[3])
        self.assertEqual(rid, rid_for(3, a[3]), "stesso indice e stesso testo: stesso id d'archivio")
        row = self.store.get(rid)
        self.assertEqual(row[1], pa.conv, "la deduplica tiene la prima conversazione proprietaria")
        self.assertIsNone(self.store.get(rid, pb.conv))
        for args in ({"id": rid}, {"id": rid, "offset": 0}):
            out = self.mgr.recall(pb.conv, dict(args), max_idx=lub, max_tokens=4000)
            self.assertNotIn("not found", out, args)
            self.assertIn("SHARED-OUTPUT-c41a", out, args)


if __name__ == "__main__":
    unittest.main()
