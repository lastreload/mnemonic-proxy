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


def write_round(k: int, path: str):
    """Una scrittura e il suo esito: le operazioni diverse da `read` sono quelle che compaiono in mode=tree."""
    cid = "wcall_%d_%s" % (k, path)
    return [{"role": "assistant", "content": "", "reasoning_content": "write %s" % path,
             "tool_calls": [{"id": cid, "type": "function",
                             "function": {"name": "write",
                                          "arguments": json.dumps({"path": path, "content": "x" * 200})}}]},
            {"role": "tool", "tool_call_id": cid, "content": "Successfully wrote %s" % path}]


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


# ------------------------------------------------------- 2. rami fratelli sotto l'ultimo messaggio umano


def branch_pair(n_rounds: int = 10, diverge_at_round: int = 2):
    """Due versioni della stessa conversazione che divergono PRIMA dell'ultimo messaggio umano.

    Prefisso comune: sistema, prima domanda, i primi `diverge_at_round` giri. Poi il primo invio
    legge src/core.py e il secondo (rigenerazione) legge src/other.py; entrambi arrivano alla
    SECONDA domanda umana e proseguono. Così i blocchi del ramo abbandonato hanno un indice
    MINORE dell'ultimo messaggio umano e il taglio `idx < max_idx` da solo li lascia passare.
    """
    head = [SYSTEM_A, {"role": "user", "content": "Read the sources and report"}]
    for k in range(diverge_at_round):
        head += read_round(k, 3500, "src/core.py")
    first, second = list(head), list(head)
    for k in range(diverge_at_round, n_rounds):
        first += read_round(k, 3500, "src/core.py")
        second += read_round(k, 3500, "src/other.py")
    first += write_round(0, "docs/dead.md")
    second += write_round(0, "docs/live.md")
    for msgs, path in ((first, "src/core.py"), (second, "src/other.py")):
        msgs.append({"role": "user", "content": "Now write the summary"})
        for k in range(n_rounds, n_rounds + 3):
            msgs += read_round(k, 3500, path)
    return first, second


class TestSiblingBranchBelowLastUser(Base):
    """Il taglio per indice non isola i rami fratelli: con la divergenza prima dell'ultimo messaggio
    umano, i blocchi del ramo abbandonato hanno `idx < max_idx` e passavano."""

    def regenerated(self):
        first, second = branch_pair()
        p1, _ = self.prepared(first)
        p2, lu2 = self.prepared(second)
        self.assertEqual(p1.conv, p2.conv, "la rigenerazione deve restare nella stessa conversazione")
        self.assertTrue(lu2 is not None and lu2 > 6, "l'ultimo messaggio umano deve stare DOPO la divergenza")
        return first, second, p2, lu2

    def test_abandoned_branch_block_below_last_user_is_not_returned(self):
        first, second, p2, lu2 = self.regenerated()
        dead, live = rid_for(7, first[7]), rid_for(7, second[7])
        self.assertNotEqual(dead, live)
        self.assertLess(self.store.get(dead, p2.conv)[2], lu2, "il blocco morto deve stare sotto max_idx")
        self.assertNotIn("not found", self.mgr.recall(p2.conv, {"id": live}, max_idx=lu2, max_tokens=4000))
        out = self.mgr.recall(p2.conv, {"id": dead}, max_idx=lu2, max_tokens=4000)
        self.assertIn("not found", out)
        self.assertNotIn("line 3 of src/core.py", out)

    def test_query_does_not_reach_the_abandoned_branch(self):
        first, second, p2, lu2 = self.regenerated()
        hits: list = []
        out = self.mgr.recall(p2.conv, {"query": "line 3 of src/core.py"}, max_idx=lu2, meta=hits, max_tokens=4000)
        dead = {rid_for(i, m) for i, m in enumerate(first) if i >= 6}
        self.assertEqual([h for h in hits if h.get("rid") in dead], [], out[:400])

    def test_path_timeline_does_not_list_the_abandoned_branch(self):
        first, second, p2, lu2 = self.regenerated()
        ops = self.store.fileops(p2.conv, "src/core.py", max_idx=lu2)
        self.assertTrue(ops, "le letture del prefisso comune devono restare visibili")
        self.assertEqual([i for i, *_ in ops if i >= 6], [],
                         "nessuna operazione del ramo abbandonato nella storia del file")

    def test_shared_prefix_stays_reachable(self):
        """Guardia: la correzione non deve togliere i blocchi del prefisso COMUNE ai due rami."""
        first, second, p2, lu2 = self.regenerated()
        shared = rid_for(3, second[3])
        self.assertEqual(shared, rid_for(3, first[3]))
        out = self.mgr.recall(p2.conv, {"id": shared}, max_idx=lu2, max_tokens=4000)
        self.assertNotIn("not found", out)
        self.assertIn("line 0 of src/core.py", out)


class TestSiblingBranchBelowLastUserStructured(Base):
    cfg_over = {"recall_struct": True, "recall_multi": True, "recall_flex": True}

    def test_structured_paths_agree_with_the_paging_path(self):
        first, second = branch_pair()
        p1, _ = self.prepared(first)
        p2, lu2 = self.prepared(second)
        self.assertEqual(p1.conv, p2.conv)
        dead_args, dead_out = aid_for(6, first[6]), rid_for(7, first[7])
        for args in ({"id": dead_out}, {"id": dead_out, "mode": "output"},
                     {"id": dead_args, "mode": "output"}, {"id": dead_out, "mode": "neighbors"},
                     {"id": dead_out, "mode": "call"}):
            out = self.mgr.recall(p2.conv, dict(args), max_idx=lu2, max_tokens=4000)
            self.assertNotIn("line 3 of src/core.py", out, args)
        live = rid_for(7, second[7])
        self.assertNotIn("not found", self.mgr.recall(p2.conv, {"id": live}, max_idx=lu2, max_tokens=4000))

    def test_tree_map_does_not_show_the_abandoned_branch(self):
        first, second = branch_pair()
        self.prepared(first)
        p2, lu2 = self.prepared(second)
        out = self.mgr.recall(p2.conv, {"mode": "tree"}, max_idx=lu2, max_tokens=4000)
        self.assertIn("docs/live.md", out, out)
        self.assertNotIn("docs/dead.md", out, "la mappa della sessione mostra una scrittura del ramo abbandonato")


class TestArchiveConsultationKeepsTheIndexCut(Base):
    """Senza una richiesta in corso (`cur_chain` vuota: MCP in sola lettura, banco, chiamata diretta)
    l'ambito resta quello di prima, il taglio per indice: la correzione non cambia la consultazione
    esplicita dell'archivio."""

    def test_empty_chain_falls_back_to_the_index_cut(self):
        first, second = branch_pair()
        p1, _ = self.prepared(first)
        p2, lu2 = self.prepared(second)
        dead = rid_for(7, first[7])
        self.store.set_chain([])
        self.assertNotIn("not found", self.mgr.recall(p2.conv, {"id": dead}, max_idx=lu2, max_tokens=4000))
        self.assertIn("not found", self.mgr.recall(p2.conv, {"id": dead}, max_idx=4, max_tokens=4000))


# ------------------------------------------------------------------ 3. auto_recall: lo stesso ambito


class TestAutoRecallSameScope(Base):
    """`auto_recall` cercava i candidati con un limite diverso da quello che il server passa al recall
    manuale (l'indice dell'innesco invece dell'ultimo messaggio umano): con l'innesco «errore» i due
    limiti divergono e l'indizio automatico può citare un id che il recall chiamato subito dopo dal
    modello rifiuta. Il giornale deve dichiarare il limite usato, e deve essere lo stesso."""

    cfg_over = {"auto_recall": True, "auto_recall_hint": True, "auto_recall_on_error": True,
                "auto_recall_min_score": 0.0, "auto_recall_min_terms": 1}

    def failed_turn(self):
        """Un solo messaggio umano, turno lungo (così il proxy maschera) e ultimo messaggio = errore.
        Un identificativo distintivo (ORD-77c1) compare in UNA sola uscita: le parole comuni a tutti i
        pezzi non contano per la soglia dei termini, quindi senza un termine distintivo non ci sono
        candidati e il banco non proverebbe niente."""
        msgs = [SYSTEM_A, {"role": "user",
                           "content": "Find why the deploy of order ORD-77c1 on the billing shard fails and fix it"}]
        for k in range(30):
            needle = "order ORD-77c1 rejected by the billing shard validator" if k == 7 else ""
            msgs += read_round(k, 3500, "src/billing.py", needle=needle)
        cid = "call_fail"
        msgs += [{"role": "assistant", "content": "", "reasoning_content": "run the deploy",
                  "tool_calls": [{"id": cid, "type": "function",
                                  "function": {"name": "bash",
                                               "arguments": json.dumps({"command": "deploy billing"})}}]},
                 {"role": "tool", "tool_call_id": cid,
                  "content": "Error: deploy of the billing shard failed, exit code 3"}]
        return msgs

    def auto_event(self, p):
        ev = [e for e in p.events if e.get("event") == "auto_recall"]
        self.assertTrue(ev, "l'innesco «errore» del richiamo automatico non è scattato")
        return ev[-1]

    def test_journal_declares_the_same_limit_as_the_manual_recall(self):
        msgs = self.failed_turn()
        p, lu = self.prepared(msgs)
        ev = self.auto_event(p)
        self.assertEqual(ev.get("trigger"), "errore")
        self.assertIn("max_idx", ev, "il giornale non dice con quale limite il richiamo automatico ha cercato")
        self.assertEqual(ev["max_idx"], lu, "il richiamo automatico usa un limite diverso dal recall manuale")

    def test_every_proposed_id_is_accepted_by_the_manual_recall(self):
        msgs = self.failed_turn()
        p, lu = self.prepared(msgs)
        ev = self.auto_event(p)
        self.assertTrue(ev["pieces"], "nessun candidato: il banco non prova niente")
        refused = [c["rid"] for c in ev["pieces"]
                   if "not found" in self.mgr.recall(p.conv, {"id": c["rid"]}, max_idx=lu, max_tokens=4000)]
        self.assertEqual(refused, [], "l'indizio automatico cita id che il recall manuale rifiuta")


# ----------------------------------------------------------------- 4. giornale: outcome e max_idx


class TestJournalOutcome(Base):
    """L'evento `recall` del giornale deve dire com'è finita la chiamata: `content` (testo
    d'archivio), `link` (solo un puntatore: il collegamento di mode=output NON conta come
    risultato), `empty` (nessun risultato), `not_found` (id fuori ambito o sconosciuto), e con
    quale limite ha cercato (`max_idx`). Senza questi campi la misura storica si poteva fare solo
    riagganciando il testo dell'ultima domanda all'archivio (vedi la PR #69)."""

    def setUp(self):
        super().setUp()
        from ctxproxy.fake_engine import FakeEngine
        from ctxproxy.server import Proxy
        from ctxproxy.upstream import Upstream
        self.calls: list = []
        self.eng = FakeEngine(self.policy)
        url = self.eng.start()
        cfg = Config.from_dict({"window": 131072, "mask_trigger": 12000, "mask_target": 6000,
                                "keep_recent_tokens": 3000, "min_mask_tokens": 200, "prompt_language": "en",
                                "recall_struct": True, "recall_multi": True, "recall_flex": True})
        self.jpath = os.path.join(self.tmp.name, "j.jsonl")
        self.proxy = Proxy(cfg, Upstream(url), self.store, Journal(self.jpath), TokenCounter(3.5))

    def tearDown(self):
        self.eng.stop()
        super().tearDown()

    def policy(self, body):
        """Una chiamata di recall per giro, nell'ordine di `self.plan`; poi la risposta."""
        if self.step >= len(self.plan):
            return {"role": "assistant", "content": "done"}
        args = self.plan[self.step](self)
        self.step += 1
        return {"role": "assistant", "content": "",
                "tool_calls": [{"id": "rc%d" % self.step, "type": "function",
                                "function": {"name": "recall", "arguments": json.dumps(args)}}]}

    def events(self):
        with open(self.jpath, encoding="utf-8") as f:
            return [json.loads(x) for x in f]

    def run_plan(self, plan):
        self.plan, self.step = plan, 0
        msgs = turn(SYSTEM_A, "Read src/core.py completely and write the architecture notes", 35, "src/core.py")
        self.rids = [rid_for(3, msgs[3]), aid_for(2, msgs[2])]
        st, r, _ = self.proxy.chat({"model": "m", "messages": msgs, "tools": TOOLS, "max_tokens": 1024})
        self.assertEqual(st, 200, r)
        recalls = [e for e in self.events() if e["event"] == "recall"]
        self.assertEqual(len(recalls), len(plan), recalls)
        return recalls

    def test_outcome_and_max_idx_for_every_kind_of_result(self):
        recalls = self.run_plan([
            lambda s: {"id": s.rids[0]},                        # testo d'archivio
            lambda s: {"id": s.rids[0], "mode": "output"},      # solo il puntatore alla chiamata
            lambda s: {"query": "zzqqwwx-nessuna-corrispondenza"},   # nessun risultato
            lambda s: {"id": "r000000000000"},                  # id sconosciuto
        ])
        self.assertEqual([e.get("outcome") for e in recalls], ["content", "link", "empty", "not_found"])
        for e in recalls:
            self.assertEqual(e.get("max_idx"), 1, e)
        # il collegamento non conta come risultato: nessun pezzo d'archivio nei risultati
        self.assertEqual(recalls[1]["results"], [])
        self.assertTrue(recalls[0]["results"])

    def test_arguments_id_with_mode_output_returns_content(self):
        recalls = self.run_plan([lambda s: {"id": s.rids[1], "mode": "output"}])
        self.assertEqual(recalls[0].get("outcome"), "content")


if __name__ == "__main__":
    unittest.main()