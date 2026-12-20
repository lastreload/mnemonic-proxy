# Author: Maurizio Verde — LastReload
"""Counterexamples of the third functional review, each one executable.

    python3 -m unittest -v tests.test_twin_functional3

The numbers asserted for the two off-mode BLOCKERs are the ones MEASURED on the release the branch promises
to be inert against (0.3.38, 178da0d): two recall hits and 101 recall tokens for the tied-`idx` request, and
an archive whose schema shows nothing of the protocol before any request.
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest

from ctxproxy import twin
from ctxproxy.core import Config, Journal, Manager, Store, TokenCounter, TwinRefused, rid_for
from tests.test_twin_protocol import all_text, history, manager

NEEDLE = "needle"


def plain(over=None):
    """A manager with the protocol OFF and no masking: the released behavior, nothing else."""
    cfg = Config.from_dict({"window": 8000, "allow_small_window": True, "mask_enabled": False,
                            "segments_enabled": False, "reserve": 200, "default_response": 256,
                            **(over or {})})
    st = Store(":memory:")
    return Manager(cfg, st, TokenCounter(cfg.chars_per_token, None), Journal(None)), st


class TestOffModeRecallTie(unittest.TestCase):
    """BLOCKER 1 — the released query, access plan and tie order must be untouched with the protocol off."""

    def tied_history(self):
        answer = ("the %s is in the answer. " % NEEDLE) + "filler text to make this answer long. " * 14
        return [{"role": "user", "content": "find the configuration"},
                {"role": "assistant", "content": answer,
                 "reasoning_content": "thinking about the %s in the reasoning" % NEEDLE,
                 "tool_calls": [{"id": "c0", "type": "function", "function": {
                     "name": "read", "arguments": json.dumps({"path": "src/%s.py" % NEEDLE})}}]},
                {"role": "tool", "tool_call_id": "c0", "content": "unrelated tool output\n" * 3},
                {"role": "user", "content": "where is it?"}]

    def test_off_mode_recall_delivers_the_released_results_for_tied_blocks(self):
        m, _ = plain({"recall_max_tokens": 90})
        msgs = self.tied_history()
        p = m.prepare({"messages": msgs, "max_tokens": 256})
        self.assertEqual(p.twin, "")
        meta: list = []
        out = m.recall(p.conv, {"query": NEEDLE}, max_idx=len(msgs) - 1, meta=meta)
        # Measured on 0.3.38 (178da0d): two hits, the answer's sub-blocks first, 101 recall tokens.
        self.assertEqual(len(meta), 2)
        self.assertEqual([x["rid"][0] for x in meta], ["a", "t"])
        self.assertEqual(m.tc.count(out), 101)
        self.assertIn(NEEDLE, out)

    def test_the_off_mode_archive_queries_carry_no_protocol_clause(self):
        """The clause itself changes the SQLite access plan, so it must not exist when the protocol is off."""
        m, st = plain()
        seen: list[str] = []
        st.db.set_trace_callback(seen.append)
        msgs = self.tied_history()
        p = m.prepare({"messages": msgs, "max_tokens": 256})
        m.recall(p.conv, {"query": NEEDLE}, max_idx=len(msgs) - 1)
        st.db.set_trace_callback(None)
        self.assertTrue(seen)
        # The recall SELECTs must not carry the clause; a maintenance DELETE that drops a stale twin
        # key for a newly archived rid is a write, not a recall query, and is allowed even in OFF mode.
        self.assertFalse([q for q in seen
                          if "twin-member" in q and q.lstrip().upper().startswith("SELECT")])

    def test_the_protocol_clause_is_there_when_the_protocol_is_on(self):
        m, st = plain({"twin_protocol": "v1"})
        seen: list[str] = []
        msgs = self.tied_history()
        p = m.prepare({"messages": msgs, "max_tokens": 256})
        st.db.set_trace_callback(seen.append)
        m.recall(p.conv, {"query": NEEDLE}, max_idx=len(msgs) - 1)
        st.db.set_trace_callback(None)
        self.assertTrue([q for q in seen if "twin-member" in q])


class TestOffModeSchema(unittest.TestCase):
    """BLOCKER 2 — the extension tables exist only once the protocol is in force."""

    def opened(self) -> tuple[int, list, list]:
        d = tempfile.mkdtemp(prefix="twin-open-")
        path = os.path.join(d, "archive.db")
        st = Store(path)
        st.db.close()
        db = sqlite3.connect(path)
        rows = db.execute("SELECT type, name FROM sqlite_master ORDER BY type, name").fetchall()
        db.close()
        return os.path.getsize(path), ["%s:%s" % (t, n) for t, n in rows], path

    def test_opening_an_archive_creates_nothing_of_the_protocol(self):
        size, objects, _ = self.opened()
        self.assertEqual([o for o in objects if "twin" in o], [])
        # Measured on 0.3.38 (178da0d): 114,688 bytes, 29 schema objects, none of them of the protocol.
        self.assertEqual(size, 114688)
        self.assertEqual(len(objects), 29)

    def test_the_tables_appear_on_activation_and_only_then(self):
        st = Store(":memory:")
        names = lambda: {r[0] for r in st.db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'twin%'")}
        self.assertEqual(names(), set())
        cfg = Config.from_dict({"window": 8000, "allow_small_window": True, "mask_enabled": False,
                                "twin_protocol": "v1", "reserve": 200, "default_response": 256})
        m = Manager(cfg, st, TokenCounter(cfg.chars_per_token, None), Journal(None))
        m.prepare({"messages": [{"role": "user", "content": "go"}], "max_tokens": 256})
        self.assertEqual(names(), {"twin_facts", "twin_facts_conv", "twin_marks", "twin_keys"})

    def test_an_off_conversation_reads_an_archive_without_the_tables(self):
        m, st = plain()
        p = m.prepare({"messages": history(n=2), "max_tokens": 256})
        self.assertEqual(st.twin_marks(p.conv), {})
        self.assertEqual(st.twin_facts(p.conv), [])
        self.assertEqual(st.twin_facts_count(p.conv), 0)
        self.assertEqual(st.twin_keys(p.conv, ["r0"]), {})


class TestIntermediateMarkConsistency(unittest.TestCase):
    """HIGH 3 — an intermediate drop/failed must leave the NEXT physical prompt coherent."""

    def test_an_intermediate_drop_hides_the_block_it_declares_hidden(self):
        h = history(n=1, output="SECRET_RESULT_LINE payload\n")
        m, _, _ = manager({"twin_protocol": "v1", "mask_enabled": False})
        p = m.prepare({"messages": h, "max_tokens": 256})
        idx = next(i for i, x in enumerate(h) if x["role"] == "tool")
        rid = rid_for(idx, h[idx])
        m.twin_response_marks(p.conv, h, p.hs, "<|drop id=%s|>" % rid, ordinal=1)
        rebuilt, _ = m.build(h, p.hs, 0, None, twin_state=m.twin_state(p.conv, h, p.hs, 0, 0))
        text = "\n".join(x["content"] for x in rebuilt if isinstance(x.get("content"), str))
        self.assertNotIn("SECRET_RESULT_LINE", text)
        self.assertIn("hidden=1", text)

    def test_an_intermediate_failed_is_the_same_provenance_inline_and_in_the_index(self):
        h = history(n=1, output="tool output that reads fine\n")
        m, _, _ = manager({"twin_protocol": "v1", "mask_enabled": False})
        p = m.prepare({"messages": h, "max_tokens": 256})
        idx = next(i for i, x in enumerate(h) if x["role"] == "tool")
        rid = rid_for(idx, h[idx])
        m.twin_response_marks(p.conv, h, p.hs, "<|failed id=%s|>" % rid, ordinal=1)
        state = m.twin_state(p.conv, h, p.hs, 0, 0)
        rebuilt, _ = m.build(h, p.hs, 0, None, twin_state=state)
        text = "\n".join(x["content"] for x in rebuilt if isinstance(x.get("content"), str))
        inline = [l for l in text.splitlines() if l.startswith("<|mem ") and rid in l]
        indexed = [l for l in state.splitlines() if l.startswith("id=" + rid)]
        self.assertTrue(inline and indexed)
        self.assertIn("prov=tool_error", inline[0])
        self.assertIn("prov=tool_error", indexed[0])


class TestMarkIdentity(unittest.TestCase):
    """HIGH 7 — identity of a mark is where it was written, not the value the archive holds now."""

    def seeded(self):
        h = history(n=1, output="port=A line\n")
        m, st, jr = manager({"twin_protocol": "v1", "mask_enabled": False})
        p = m.prepare({"messages": h, "max_tokens": 256})
        idx = next(i for i, x in enumerate(h) if x["role"] == "tool")
        return m, st, jr, p, h, rid_for(idx, h[idx])

    def active(self, st, conv, key):
        rows = [r for r in st.twin_facts(conv) if r[1] == key]
        return rows[0][2] if rows else None

    def test_the_same_cited_fact_set_to_a_then_b_then_a_leaves_a_in_force(self):
        m, st, _, p, h, rid = self.seeded()
        for k, value in enumerate(("A", "B", "A"), start=1):
            m.twin_response_marks(p.conv, h, p.hs,
                                  "<|fact key=port value=%s src=%s|>" % (value, rid), ordinal=k)
        self.assertEqual(self.active(st, p.conv, "port"), "A")

    def test_the_same_sequence_inside_one_text_also_leaves_a_in_force(self):
        m, st, _, p, h, rid = self.seeded()
        text = " ".join("<|fact key=port value=%s src=%s|>" % (v, rid) for v in ("A", "B", "A"))
        m.twin_response_marks(p.conv, h, p.hs, text, ordinal=1)
        self.assertEqual(self.active(st, p.conv, "port"), "A")

    def test_replaying_the_same_answer_changes_nothing(self):
        m, st, jr, p, h, rid = self.seeded()
        text = "<|fact key=port value=A src=%s|>" % rid
        m.twin_response_marks(p.conv, h, p.hs, text)
        before = len(jr.of("twin_fact"))
        m.twin_response_marks(p.conv, h, p.hs, text)
        self.assertEqual(len(jr.of("twin_fact")), before)
        replay = h + [{"role": "assistant", "content": text}]
        m.prepare({"messages": replay, "max_tokens": 256})
        self.assertEqual(len(jr.of("twin_fact")), before)
        self.assertEqual(self.active(st, p.conv, "port"), "A")

    def test_an_edited_pin_is_not_resurrected_by_a_rescan_of_its_original_text(self):
        m, st, jr, p, h, rid = self.seeded()
        marked = h + [{"role": "assistant", "content": "<|pin id=%s|>" % rid}]
        m.prepare({"messages": marked, "max_tokens": 256})
        pins = st.pins(p.conv)
        self.assertEqual(len(pins), 1)
        self.assertTrue(st.update_pin(pins[0][0], text="edited", conv=p.conv))
        events = len(jr.of("pin"))
        m.prepare({"messages": marked, "max_tokens": 256})
        self.assertEqual(len(st.pins(p.conv)), 1)
        self.assertEqual(st.pins(p.conv)[0][2], "edited")
        self.assertEqual(len(jr.of("pin")), events)


class TestStickyChoice(unittest.TestCase):
    """HIGH 8 — a conversation born with the protocol off never accepts a later activating header."""

    def test_a_conversation_born_off_stays_off_even_sharing_its_first_message(self):
        st = Store(":memory:")
        cfg = {"twin_accept_header": True, "mask_enabled": False}
        req = {"messages": [{"role": "user", "content": "hello"}], "max_tokens": 256}
        a, _, _ = manager(cfg, store=st)
        pa = a.prepare(dict(req), hint="A")
        b, _, _ = manager(cfg, store=st)
        pb = b.prepare(dict(req), hint="B")
        self.assertEqual((pa.twin, pb.twin), ("", ""))
        again = b.prepare(dict(req), hint="B", twin="v1")
        self.assertEqual(again.twin, "")
        self.assertNotIn(twin.HANDSHAKE, all_text(again))

    def test_a_brand_new_conversation_still_accepts_the_header(self):
        st = Store(":memory:")
        b, _, _ = manager({"twin_accept_header": True, "mask_enabled": False}, store=st)
        p = b.prepare({"messages": [{"role": "user", "content": "hello"}], "max_tokens": 256},
                      hint="C", twin="v1")
        self.assertEqual(p.twin, "v1")


class TestAnthropicFailureSignal(unittest.TestCase):
    """HIGH 9 — an explicitly failed read must not supersede a successful one."""

    def history_with_failed_second_read(self):
        from ctxproxy import api_anthropic
        blocks = [{"role": "user", "content": "read alpha"},
                  {"role": "assistant", "content": [
                      {"type": "tool_use", "id": "t1", "name": "read", "input": {"path": "alpha"}}]},
                  {"role": "user", "content": [
                      {"type": "tool_result", "tool_use_id": "t1", "content": "alpha=1 good content\n" * 20}]},
                  {"role": "assistant", "content": [
                      {"type": "tool_use", "id": "t2", "name": "read", "input": {"path": "alpha"}}]},
                  {"role": "user", "content": [
                      {"type": "tool_result", "tool_use_id": "t2", "is_error": True,
                       "content": "error: timed out"}]},
                  {"role": "user", "content": "what is alpha?"}]
        return api_anthropic.to_chat_request({"messages": blocks, "max_tokens": 256, "model": "m"})

    def test_a_lowercase_error_body_is_still_a_failure_for_twin_provenance(self):
        req = self.history_with_failed_second_read()
        m, _, _ = manager({"twin_protocol": "v1", "mask_enabled": False})
        p = m.prepare(req)
        msgs = req["messages"]
        first = rid_for(2, msgs[2])
        second = rid_for(4, msgs[4])
        state = m.twin_state(p.conv, msgs, p.hs, 0, 0)
        self.assertEqual(m.twin_prov("tool", "error: timed out"), "tool_error")
        self.assertNotIn("superseded=" + second, state)
        self.assertNotIn("%s " % second, state.replace("id=" + second, ""))
        self.assertTrue(first)


class TestSchemaRefusalStatus(unittest.TestCase):
    """HIGH 10 — the documented refusal is HTTP 400, on every API, streaming included."""

    SCHEMA = {"type": "function", "function": {
        "name": "read", "parameters": {"type": "object", "properties": {
            "mode": {"type": "string", "enum": ["<|facts|>"]}}}}}

    def test_the_precheck_refuses_before_anything_is_prepared(self):
        m, _, _ = manager({"twin_protocol": "v1", "mask_enabled": False})
        req = {"messages": [{"role": "user", "content": "go"}], "tools": [self.SCHEMA]}
        with self.assertRaises(TwinRefused) as caught:
            m.twin_precheck(req)
        self.assertEqual(caught.exception.status, 400)

    def test_the_precheck_is_silent_with_the_protocol_off(self):
        m, _, _ = manager({"mask_enabled": False})
        m.twin_precheck({"messages": [{"role": "user", "content": "go"}], "tools": [self.SCHEMA]})

    def test_the_precheck_writes_nothing(self):
        m, st, jr = manager({"twin_protocol": "v1", "mask_enabled": False})
        writes: list[str] = []
        st.db.set_trace_callback(writes.append)
        with self.assertRaises(TwinRefused):
            m.twin_precheck({"messages": [{"role": "user", "content": "go"}], "tools": [self.SCHEMA]})
        st.db.set_trace_callback(None)
        self.assertFalse([q for q in writes if q.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE",
                                                                             "CREATE", "DROP"))])
        self.assertEqual(jr.events, [])


if __name__ == "__main__":
    unittest.main()
