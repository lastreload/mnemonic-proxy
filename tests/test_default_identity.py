# Author: Maurizio Verde — LastReload
"""With the default config the new options (recall_leaf_select, answerfix) change nothing: the recall text and what
reaches the engine are byte-identical to 0.3.2 (7ff7e7f), except for the paging fix of recall by id (a cut page no
longer carries the truncation notice and its offsets are exact; see tests/test_recall_paging.py). The golden file
tests/data/recall_default_golden.json was produced by running this module with --compute on the 7ff7e7f tree
(compute() uses only 0.3.2 APIs) and regenerated with that fix (53 cut-page outputs changed, nothing else).
The server.tool page alone is updated for explicit planner no-fit refusal: unsafe bootstrap requests are no longer
sent even with window_guard=False, leaving 31 extra characters in the later recall page; all direct recall snapshots
remain unchanged. Issue #112 intentionally changes the notes instruction and
wrapper, hence physical budget/page boundaries. The original golden is retained
with historical notes constants; a separate candidate golden pins only the
affected server page. Direct recall outputs must still match the old golden.

    python3 -m unittest -v tests.test_default_identity
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from tests.historical_notes import pre112_notes  # noqa: E402
GOLDEN = os.path.join(ROOT, "tests", "data", "recall_default_golden.json")

# recall arguments tried on every format: id (start of the text), id + offset, id + query, query only
ARGS = [{"id": "{rid}"}, {"id": "{rid}", "offset": 200}, {"id": "{rid}", "query": "{needle}"}, {"query": "{needle}"}]
# default config; small cap (the text does not fit); structured recall (recall2) with a small cap
CONFIGS = [{}, {"recall_max_tokens": 300}, {"recall_struct": True, "recall_flex": True, "recall_multi": True,
                                             "recall_max_tokens": 300}]


def compute(inputs: dict) -> dict:
    """Outputs of the recall with the default options, for each format/config/args. Uses only APIs that exist in
    0.3.2 (no recall_leaf_select field), so it runs unchanged on the 7ff7e7f tree to produce the golden file."""
    from ctxproxy import core
    out = {}
    for fmt, (text, needle) in sorted(inputs["formats"].items()):
        rid = "r0123456789ab"
        rows = [("u000000000001", "c", 0, "user", "", "show the file", 3, 0),
                ("r0123456789ab", "c", 1, "tool", "bash", text, max(1, len(text) // 3), 0)]
        for ci, cfg_over in enumerate(CONFIGS):
            cfg = core.Config(**cfg_over)
            st = core.Store(":memory:")
            st.archive_many(rows)
            m = core.Manager(cfg, st, core.TokenCounter(cfg.chars_per_token, None), core.Journal(None))
            m.question = "what is %s in the file?" % needle      # set by the server when the option is on
            for ai, a in enumerate(ARGS):
                args = {k: v.format(rid=rid, needle=needle) if isinstance(v, str) else v for k, v in a.items()}
                out["%s|cfg%d|args%d" % (fmt, ci, ai)] = m.recall("c", args, max_idx=5)
    out["server"] = server_round(inputs["formats"]["yaml"][0], {"window_guard": False})
    out["server"].pop("_guard", None)
    out["server"].pop("_exact", None)
    return out


TOKDIR = os.environ.get("CTX_TOKDIR", "")
EXACT = bool(TOKDIR) and os.path.exists(os.path.join(TOKDIR, "vocab.json"))


def disk_state(store, journal_path: str, tmpdir: str) -> str:
    """Every row left on disk and every journal line, canonicalising only what cannot repeat: the clock,
    the random conversation identifier and the temporary directory. Values of all other columns are kept,
    so an extra table row, a different identifier, a different count or a new journal event is a difference."""
    volatile = ("created", "ts", "ms", "mtime", "saved")
    names = [name for (name,) in store.db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()]
    raw_tables, events = {}, []
    for name in names:
        cursor = store.db.execute("SELECT * FROM \"%s\"" % name)        # names come from sqlite_master
        raw_tables[name] = ([description[0] for description in cursor.description], cursor.fetchall())
    if os.path.exists(journal_path):
        with open(journal_path, encoding="utf-8") as f:
            events = [json.loads(line) for line in f if line.strip()]

    conv_ids: dict[str, str] = {}
    for columns, rows in raw_tables.values():
        if "conv" in columns:
            for row in rows:
                value = row[columns.index("conv")]
                if isinstance(value, str) and value:
                    conv_ids.setdefault(value, "conv#%d" % len(conv_ids))
    for record in events:
        value = record.get("conv")
        if isinstance(value, str) and value:
            conv_ids.setdefault(value, "conv#%d" % len(conv_ids))

    def canon(column, value):
        if column in volatile or column.endswith(("_ms", "_s")):   # the clock and measured durations
            return "<clock>"
        if isinstance(value, (bytes, bytearray)):
            return "hex:" + bytes(value).hex()
        if isinstance(value, str):
            if tmpdir:
                value = value.replace(tmpdir, "<tmp>")
            for conv, label in conv_ids.items():                   # also inside keys like "receipts:<conv>"
                value = value.replace(conv, label)
        return value

    tables = {}
    for name, (columns, rows) in raw_tables.items():
        tables[name] = {"columns": columns, "rows": sorted(
            json.dumps([canon(column, value) for column, value in zip(columns, row)], ensure_ascii=False)
            for row in rows)}
    return json.dumps({"tables": tables,
                       "journal": [{key: canon(key, value) for key, value in record.items()}
                                   for record in events]},
                      ensure_ascii=False, sort_keys=True)


def server_round(text: str, over: dict | None = None, n_ctx: int = 12288, tokdir: str | None = None,
                 deep: bool = False) -> dict:
    """One full proxy turn with the default config: the model asks recall(id) of a big output in a small window
    (12K: the server's budget check cuts the result). Returns what the engine received in the round after.
    over: extra config (0.3.3: the golden is the 0.3.2 path, window_guard off; see test_guard_on_small_window)."""
    from ctxproxy.core import RECALL_NAME, Config, Journal, Store, TokenCounter
    from ctxproxy.server import Proxy
    from ctxproxy.upstream import Upstream
    from tests.fake_engine import FakeEngine
    from tests.test_proxy import TOOLS
    got, state = {}, {"k": None}

    def policy(body):
        msgs = body["messages"]
        last = msgs[-1]
        if last.get("role") == "user" and "port" in str(last.get("content")):
            state["k"] = 0
        if last.get("role") == "tool" and state["k"] == 1:
            got["tool"] = str(last.get("content"))
            got["keys"] = sorted(k for k in body if k not in ("messages", "tools"))
            got["max_tokens"] = body.get("max_tokens")
            state["k"] = 2
        if state["k"] == 0:
            import re
            ids = re.findall(r"r[0-9a-f]{12}", json.dumps(msgs))
            if not ids:                            # big window: nothing archived, the output is in the prompt
                state["k"] = 2
                return {"role": "assistant", "content": "ok"}
            rid = ids[0]
            state["k"] = 1
            return {"role": "assistant", "content": "", "tool_calls": [
                {"type": "function", "function": {"name": RECALL_NAME, "arguments": json.dumps({"id": rid})}}]}
        return {"role": "assistant", "content": "ok"}

    tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    eng = FakeEngine(policy, n_ctx=n_ctx)
    url = eng.start()
    try:
        cfg = Config.from_dict({"window": n_ctx, "allow_small_window": True, **(over or {})})
        got["_guard"] = None
        proxy = Proxy(cfg, Upstream(url), Store(os.path.join(tmp.name, "a.sqlite")),
                      Journal(os.path.join(tmp.name, "j.jsonl")), TokenCounter(3.5, tokdir))
        got["_exact"] = proxy.tc.exact
        got["_guard"] = proxy.wguard
        h = [{"role": "system", "content": "you are a coding agent"},
             {"role": "user", "content": "Run: cat services.yaml"},
             {"role": "assistant", "content": "", "tool_calls": [{"id": "call_cat", "type": "function", "function": {
                 "name": "bash", "arguments": json.dumps({"command": "cat services.yaml"})}}]},
             {"role": "tool", "tool_call_id": "call_cat", "content": text * 4},
             {"role": "assistant", "content": "Read."}]
        for k in range(6):
            h += [{"role": "user", "content": "step %d" % k},
                  {"role": "assistant", "content": "", "tool_calls": [{"id": "call_s%d" % k, "type": "function",
                                                                       "function": {"name": "bash", "arguments":
                                                                                    json.dumps({"command": "ls"})}}]},
                  {"role": "tool", "tool_call_id": "call_s%d" % k, "content": "auth 1\nbilling 1\n" * 40},
                  {"role": "assistant", "content": "Done %d." % k}]
            proxy.chat({"model": "m", "messages": h + [{"role": "user", "content": "ok"}], "tools": TOOLS,
                        "max_tokens": 1024})
        h.append({"role": "user", "content": "Without re-running: what is the port of the payments replica?"})
        st, r, hdr = proxy.chat({"model": "m", "messages": h, "tools": TOOLS, "max_tokens": 1024})
        got["status"] = st
        got["answer"] = r["choices"][0]["message"].get("content") if st == 200 else r
        if n_ctx != 12288:                         # 0.3.3 identity test: every request the engine received
            # No sort_keys: the order the proxy writes the body keys in is part of what must not change.
            got["_requests"] = json.dumps(eng.requests, ensure_ascii=False)
        if deep:                                   # 0.3.39: response headers and the whole disk state as well
            got["_headers"] = json.dumps(hdr, ensure_ascii=False, sort_keys=True)
            got["_disk"] = disk_state(proxy.store, os.path.join(tmp.name, "j.jsonl"), tmp.name)
        proxy.store.db.close()
    finally:
        eng.stop()
        tmp.cleanup()
    return got


def query_rounds(text: str, over: dict, n_ctx: int = 131072, tokdir: str | None = None) -> dict:
    """0.3.5: one turn at 128K where the model really searches the archive three times (query, id + query, id) and
    then answers: room to spare, so the guard must change nothing. Returns every request the engine received."""
    import re
    from ctxproxy.core import RECALL_NAME, Config, Journal, Store, TokenCounter
    from ctxproxy.server import Proxy
    from ctxproxy.upstream import Upstream
    from tests.fake_engine import FakeEngine
    from tests.test_proxy import TOOLS
    state = {"k": None}

    def policy(body):
        msgs = body["messages"]
        last = msgs[-1]
        if last.get("role") == "user" and "payments replica" in str(last.get("content")):
            state["k"] = 0
        if state["k"] is not None and state["k"] < 3:
            ids = re.findall(r"\br[0-9a-f]{12}\b", json.dumps(msgs))
            args = [{"query": "db-pagamenti-02"}, {"id": ids[-1] if ids else "x", "query": "porta"},
                    {"id": ids[-1] if ids else "x"}][state["k"]]
            state["k"] += 1
            return {"role": "assistant", "content": "", "reasoning_content": "looking", "tool_calls": [
                {"id": "q%d" % state["k"], "type": "function",
                 "function": {"name": RECALL_NAME, "arguments": json.dumps(args)}}]}
        return {"role": "assistant", "content": "47213"}

    tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    eng = FakeEngine(policy, n_ctx=n_ctx)
    url = eng.start()
    got = {}
    try:
        cfg = Config.from_dict({"window": n_ctx, **over})
        jp = os.path.join(tmp.name, "j.jsonl")
        proxy = Proxy(cfg, Upstream(url), Store(os.path.join(tmp.name, "a.sqlite")), Journal(jp),
                      TokenCounter(3.5, tokdir))
        got["_guard"], got["_exact"] = proxy.wguard, proxy.tc.exact
        h = [{"role": "system", "content": "you are a coding agent"},
             {"role": "user", "content": "Run: cat services.yaml"},
             {"role": "assistant", "content": "", "tool_calls": [{"id": "call_cat", "type": "function", "function": {
                 "name": "bash", "arguments": json.dumps({"command": "cat services.yaml"})}}]},
             {"role": "tool", "tool_call_id": "call_cat", "content": text},
             {"role": "assistant", "content": "Read."},
             {"role": "user", "content": "Without re-running: what is the port of the payments replica?"}]
        st, r, _ = proxy.chat({"model": "m", "messages": h, "tools": TOOLS, "max_tokens": 1024})
        got["status"] = st
        got["answer"] = r["choices"][0]["message"].get("content") if st == 200 else r
        got["requests"] = json.dumps(eng.requests, sort_keys=True)
        with open(jp) as f:
            ev = [json.loads(l) for l in f]
        rec = [e for e in ev if e["event"] == "recall"]
        got["recalls"], got["tokens"] = len(rec), [e["tokens"] for e in rec]
        proxy.store.db.close()
    finally:
        eng.stop()
        tmp.cleanup()
    return got


class TestDefaultIdentity(unittest.TestCase):
    def test_options_are_off(self):
        from ctxproxy import core
        c = core.Config()
        self.assertFalse(c.recall_leaf_select)
        self.assertFalse(c.answer_thinking_after_recall)
        self.assertFalse(c.truncation_guard)
        # 0.3.39 twin protocol v1: every new option off, so nothing of it can reach a prompt by default
        self.assertEqual(c.twin_protocol, "")
        self.assertFalse(c.twin_accept_header)
        self.assertFalse(c.twin_strip_marks)

    def test_twin_protocol_off_changes_nothing_the_engine_receives(self):
        """0.3.39: with the twin protocol off, two runs of the same traffic — defaults and explicit off — leave
        the engine requests (bodies and key order), the response headers and the whole disk state identical,
        and no marker of the protocol appears anywhere. This is an in-tree comparison: cross-tree byte identity
        against the released base is proven separately by tools/twin_differential.py and its comparator, which
        capture raw HTTP bytes on both sides."""
        from ctxproxy import twin
        with open(GOLDEN, encoding="utf-8") as f:
            g = json.load(f)
        text = g["inputs"]["formats"]["yaml"][0]
        base = server_round(text, n_ctx=131072, deep=True)
        explicit_off = server_round(text, {"twin_protocol": "", "twin_accept_header": False},
                                    n_ctx=131072, deep=True)
        base.pop("_guard"), base.pop("_exact")
        explicit_off.pop("_guard"), explicit_off.pop("_exact")
        disk = json.loads(base["_disk"])
        self.assertTrue(disk["tables"]["archive"]["rows"], "the comparison must not be vacuous")
        self.assertTrue(disk["journal"], "the journal lines take part in the comparison")
        # 0.3.39, third review: with the protocol off its tables are not created at all, so the schema an
        # archive shows is the released one. "Absent" is the assertion here, not "present and empty".
        for table in ("twin_facts", "twin_marks", "twin_keys"):
            self.assertNotIn(table, disk["tables"], table)
        self.assertEqual(base, explicit_off)
        reqs = base["_requests"]
        for marker in (twin.HANDSHAKE, "<|mem ", "<|index|>", "<|facts|>", "<|budget "):
            self.assertNotIn(marker, reqs, marker)
        self.assertNotIn("<\\\\|", reqs, "nothing is escaped when the protocol is off")

    def test_recall_and_server_byte_identical_to_0_3_2(self):
        with open(GOLDEN, encoding="utf-8") as f:
            g = json.load(f)
        # Keep the original golden, isolating the intentional #112 notes/budget change.
        with pre112_notes():
            got = compute(g["inputs"])
        self.assertEqual(set(got), set(g["expected"]))
        self.assertGreaterEqual(len({k.split("|")[0] for k in got if "|" in k}), 12)   # every format
        for k in sorted(g["expected"]):
            self.assertEqual(got[k], g["expected"][k], k)
        self.assertEqual(got["server"]["status"], 200)
        self.assertIn("tool", got["server"])
        self.assertRegex(got["server"]["tool"][-200:], "truncated")   # the server-side cut is exercised too

    def test_issue112_changes_only_server_page_budget(self):
        with open(GOLDEN, encoding="utf-8") as f:
            g = json.load(f)
        got = compute(g["inputs"])
        self.assertEqual(set(got), set(g["expected"]))
        for k in sorted(g["expected"]):
            if k != "server":
                self.assertEqual(got[k], g["expected"][k], k)
        with open(os.path.join(ROOT, "tests", "data", "recall_server_issue112.json"), encoding="utf-8") as f:
            self.assertEqual(got["server"], json.load(f))
        self.assertEqual({k: v for k, v in got["server"].items() if k != "tool"},
                         {k: v for k, v in g["expected"]["server"].items() if k != "tool"})
        self.assertIn("truncated", got["server"]["tool"][-200:])

    def test_guard_on_small_window(self):
        """0.3.3, window guard on (default): the recall result is no longer cut by the old double reserve (0.3.2 left
        it ~0 tokens in 12K); it gets what fits with the answer floor, and the next request respects INV-1."""
        with open(GOLDEN, encoding="utf-8") as f:
            g = json.load(f)
        got = server_round(g["inputs"]["formats"]["yaml"][0])
        wg = got.pop("_guard")
        got.pop("_exact")
        self.assertEqual(got["status"], 200)
        self.assertGreater(len(got["tool"]), len(g["expected"]["server"]["tool"]))
        self.assertEqual((wg.violations, wg.refused), (0, 0))

    def test_guard_identity_at_128k(self):
        """0.3.3, test 4: where the room abounds (128K) the guard changes nothing: same requests, byte for byte."""
        with open(GOLDEN, encoding="utf-8") as f:
            g = json.load(f)
        text = g["inputs"]["formats"]["yaml"][0]
        on = server_round(text, n_ctx=131072)
        off = server_round(text, {"window_guard": False}, n_ctx=131072)
        wg = on.pop("_guard")
        off.pop("_guard")
        self.assertEqual(on, off)
        self.assertEqual((wg.violations, wg.refused), (0, 0))

    def test_guard_identity_at_128k_exact_with_real_recalls(self):
        """0.3.5 (a review, correction 2): the 128K identity with the EXACT count (pack tokenizer passed to the
        TokenCounter) and a turn that really runs a recall (outputs masked early): guard on and off send the same
        requests, byte for byte."""
        if not EXACT:
            self.skipTest("needs CTX_TOKDIR (pack tokenizer) and the tokenizers module")
        with open(GOLDEN, encoding="utf-8") as f:
            g = json.load(f)
        text = g["inputs"]["formats"]["yaml"][0]
        on = query_rounds(text, {}, tokdir=TOKDIR)
        off = query_rounds(text, {"window_guard": False}, tokdir=TOKDIR)
        wg = on.pop("_guard")
        off.pop("_guard")
        self.assertTrue(on.pop("_exact") and off.pop("_exact"), "the count must really be exact")
        self.assertEqual(on["recalls"], 3, "the turn must run real recalls")
        self.assertTrue(all(n > 100 for n in on["tokens"]), on["tokens"])
        self.assertEqual(on["status"], 200)
        self.assertEqual(on, off)
        self.assertEqual((wg.violations, wg.refused, wg.count_errors), (0, 0, 0))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--compute"]:          # used to produce the golden file on the 0.3.2 tree
        inp = json.load(open(sys.argv[2], encoding="utf-8"))
        json.dump(compute(inp), sys.stdout, ensure_ascii=False)
    else:
        unittest.main()
