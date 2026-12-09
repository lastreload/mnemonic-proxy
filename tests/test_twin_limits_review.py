"""Bounded twin v1 marker effects and complete state-block token ceilings."""
from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
from unittest.mock import patch

from ctxproxy import twin
from ctxproxy.core import chain, rid_for
from tests.test_twin_protocol import manager


def seeded(test, over=None):
    m, st, jr = manager({"twin_protocol": "v1", "mask_enabled": False, **(over or {})})
    test.addCleanup(st.db.close)
    msgs = [{"role": "user", "content": "Inspect this result."},
            {"role": "tool", "tool_call_id": "c", "content": "verified result"}]
    p = m.prepare({"model": "m", "messages": msgs, "max_tokens": 256}, hint="limits-review")
    return m, st, jr, p.conv, msgs, rid_for(1, msgs[1])


class TestMarkerLimits(unittest.TestCase):
    def test_ten_thousand_facts_have_bounded_parser_sql_and_journal_work(self):
        m, st, jr, conv, msgs, src = seeded(self)
        forged = "".join(f"<|fact key=k{n} value=v src={src}|>" for n in range(10000))
        history = msgs + [{"role": "assistant", "content": forged}]
        queries = []
        st.db.set_trace_callback(queries.append)
        original = twin.parse_marks

        def bounded_parse(text, limit=None):
            self.assertIsNotNone(limit, "mark parsing must stop before materializing 10,000 facts")
            self.assertLessEqual(limit, 64)
            self.assertLessEqual(len(text), 8192)
            return original(text, limit=limit)

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        jr.path = os.path.join(directory.name, "markers.jsonl")
        with patch.object(twin, "parse_marks", side_effect=bounded_parse), \
                patch("ctxproxy.core.os.fsync", wraps=os.fsync) as sync:
            m._scan_twin_marks(conv, history, chain(history, None))
        self.assertEqual(sync.call_count, 64)
        with open(jr.path, encoding="utf-8") as file:
            records = [json.loads(line) for line in file]
        self.assertEqual(len(records), 64)
        self.assertTrue(all(record["event"] == "twin_fact" for record in records))
        self.assertLess(os.path.getsize(jr.path), 20000)
        self.assertEqual(len(st.twin_facts(conv)), 64)
        self.assertEqual(len(jr.of("twin_fact")), 64)
        self.assertLessEqual(len(queries), 400)
        before = len(jr.events)
        queries.clear()
        file_size = os.path.getsize(jr.path)
        with patch("ctxproxy.core.os.fsync", wraps=os.fsync) as sync:
            m._scan_twin_marks(conv, history, chain(history, None))
        self.assertEqual(sync.call_count, 0)
        self.assertEqual(os.path.getsize(jr.path), file_size)
        self.assertEqual(len(jr.events), before, "identical history must not write new journal records")
        self.assertFalse(any(q.startswith(("INSERT", "UPDATE")) for q in queries))
        self.assertLessEqual(len(queries), 200)

    def test_history_scan_has_one_total_budget_across_assistant_messages(self):
        m, st, jr, conv, msgs, src = seeded(self)
        history = msgs + [{"role": "assistant", "content": "".join(
            f"<|fact key=k{a}_{n} value=v src={src}|>" for n in range(64))} for a in range(160)]
        queries = []
        st.db.set_trace_callback(queries.append)
        m._scan_twin_marks(conv, history, chain(history, None))
        self.assertEqual(len(st.twin_facts(conv)), 512)
        self.assertEqual(len(jr.of("twin_fact")), 512)
        # Bounded SQL per accepted mark, never a rescan: the idempotency probe plus the four statements of
        # the one transaction that supersedes the previous value and inserts the new one.
        self.assertLessEqual(len(queries), 6 * 512 + 200)
        before = len(jr.events)
        queries.clear()
        m._scan_twin_marks(conv, history, chain(history, None))
        self.assertEqual(len(jr.events), before)
        self.assertFalse(any(q.startswith(("INSERT", "UPDATE")) for q in queries))
        self.assertLessEqual(len(queries), 1200)

    def test_oversized_fields_are_rejected_without_aliasing_or_lookup(self):
        cases = [("fact", {"key": "k" * 129, "value": "v"}, "key"),
                 ("fact", {"key": "k", "value": "v" * 2049}, "value"),
                 ("fact", {"key": "k", "value": "v", "src": "r" * 129}, "src"),
                 ("pin", {"text": "p" * 2049}, "text"),
                 ("pin", {"id": "r" * 129}, "id"),
                 ("drop", {"id": "r" * 129}, "id"),
                 ("failed", {"id": "r" * 129}, "id")]
        for kind, fields, field in cases:
            with self.subTest(kind=kind, field=field):
                m, st, jr, conv, msgs, src = seeded(self)
                if kind == "fact":
                    fields.setdefault("src", src)
                marker = twin.marker(kind, fields.items())
                with patch.object(st, "get", wraps=st.get) as lookup:
                    events = m.twin_response_marks(conv, msgs, chain(msgs, None), marker)
                lookup.assert_not_called()
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0].get("reason"), "field exceeds v1 limit")
                self.assertEqual(events[0]["field"], field)
                self.assertEqual(st.twin_facts(conv), [])
                self.assertEqual(st.pins(conv), [])
                self.assertEqual(st.twin_marks(conv), {})
                self.assertEqual(m.twin_response_marks(conv, msgs, chain(msgs, None), marker), [])

    def test_refused_facts_and_pins_are_persistently_idempotent(self):
        m, st, jr, conv, msgs, src = seeded(self)
        markers = ('<|fact key=missing_value src=' + src + '|>'
                   '<|fact key=missing_source value=v|>'
                   '<|fact key=foreign value=v src=rffffffffffff|>'
                   '<|pin id=rffffffffffff|>')
        first = m.twin_response_marks(conv, msgs, chain(msgs, None), markers)
        self.assertEqual(len(first), 4)
        before = len(jr.events)
        self.assertEqual(m.twin_response_marks(conv, msgs, chain(msgs, None), markers), [])
        self.assertEqual(len(jr.events), before)
        # A fresh manager must consult persisted refusal state, not an in-memory cache.
        fresh, _, _ = manager({"twin_protocol": "v1"}, store=st)
        fresh.twin = "v1"
        self.assertEqual(fresh.twin_response_marks(conv, msgs, chain(msgs, None), markers), [])

    def test_raw_marker_ceiling_is_checked_before_field_decoding(self):
        m, st, jr, conv, msgs, src = seeded(self)
        base = f"<|fact key=boundary value=v src={src} padding="
        exact = base + "x" * (8192 - len(base) - 2) + "|>"
        self.assertEqual(len(exact), 8192)
        self.assertEqual(len(m.twin_response_marks(conv, msgs, chain(msgs, None), exact)), 1)
        before = len(st.twin_facts(conv))
        over = exact[:-2] + "x|>"
        enormous = '<|pin text="' + "x" * 2000000 + '"|>'
        original = twin.parse_marks

        def bounded_parse(text, limit=None):
            self.assertLessEqual(len(text), 8192)
            return original(text, limit=limit)

        for marker in (over, enormous):
            with self.subTest(length=len(marker)), patch.object(twin, "parse_marks", side_effect=bounded_parse):
                events = m.twin_response_marks(conv, msgs, chain(msgs, None), marker)
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0].get("reason"), "marker exceeds v1 limit")
                self.assertEqual(m.twin_response_marks(conv, msgs, chain(msgs, None), marker), [])
        self.assertEqual(len(st.twin_facts(conv)), before)
        self.assertEqual(st.pins(conv), [])
        # Reject the oversized candidate, not the next independently contiguous valid mark.
        events = m.twin_response_marks(conv, msgs, chain(msgs, None), enormous + '<|pin text=keep|>')
        self.assertEqual([e["event"] for e in events], ["pin"])


    def test_exact_field_limits_preserve_full_values(self):
        m, st, jr, conv, msgs, src = seeded(self)
        key, value, text = "k" * 128, "v" * 2048, "p" * 2048
        markers = twin.marker("fact", [("key", key), ("value", value), ("src", src)]) + \
                  twin.marker("pin", [("text", text)])
        events = m.twin_response_marks(conv, msgs, chain(msgs, None), markers)
        self.assertEqual([e["event"] for e in events], ["twin_fact", "pin"])
        self.assertEqual(st.twin_facts(conv)[0][1:4], (key, value, src))
        self.assertEqual(st.pins(conv)[0][2], text)
        # Length checks precede stripping: whitespace must not alias an existing shorter key/value.
        oversized = f'<|fact key="{key} " value=changed src={src}|>'
        self.assertEqual(m.twin_response_marks(conv, msgs, chain(msgs, None), oversized)[0]["event"],
                         "twin_fact_refused")
        self.assertEqual(st.twin_facts(conv)[0][2], value)

    def test_off_scans_do_not_parse_write_or_journal(self):
        m, st, jr, conv, msgs, src = seeded(self)
        m.twin = ""
        history = msgs + [{"role": "assistant", "content": "<|pin text=keep|>" * 10000}]
        queries, before = [], len(jr.events)
        st.db.set_trace_callback(queries.append)
        with patch.object(twin, "parse_marks", side_effect=AssertionError("OFF must not parse markers")):
            self.assertEqual(m._scan_twin_marks(conv, history, chain(history, None)), [])
            self.assertEqual(m.twin_response_marks(conv, msgs, chain(msgs, None), history[-1]["content"]), [])
            self.assertEqual(m.twin_state(conv, history, chain(history, None), 0, 100), "")
        self.assertEqual(queries, [])
        self.assertEqual(len(jr.events), before)


class TestStateLimits(unittest.TestCase):
    def test_facts_register_reads_only_128_active_rows_with_separate_count(self):
        m, st, jr, conv, msgs, src = seeded(self, {"twin_facts_max_tokens": 20000})
        st.db.executemany("INSERT INTO twin_facts(conv,key,value,src,idx,created,active) VALUES(?,?,?,?,?,?,1)",
                          [(conv, f"k{n:05d}", "v", src, n, 0) for n in range(10000)])
        queries = []
        st.db.set_trace_callback(queries.append)
        with patch.object(twin, "fact_line", wraps=twin.fact_line) as render:
            block = m.twin_facts_block(conv)
        self.assertLessEqual(render.call_count, 128)
        row_queries = [q for q in queries if "SELECT id, key, value" in q]
        self.assertEqual(len(row_queries), 1)
        self.assertIn("ORDER BY id DESC LIMIT 128", row_queries[0])
        self.assertTrue(any("count(*)" in q.lower() and "twin_facts" in q for q in queries))
        self.assertIn("+9872 older", block)
        self.assertIn("key=k09999", block)
        self.assertNotIn("key=k00000", block)
        self.assertEqual(block, m.twin_facts_block(conv))

    def test_complete_blocks_include_fences_and_omission_in_the_token_cap(self):
        m, st, jr, conv, msgs, src = seeded(self)
        st.twin_add_mark(conv, src, "drop", 2)
        for n in range(12):
            st.twin_add_fact(conv, f"k{n:02d}", "value", src, n)
        for cap in (20, 30, 40, 60, 120):
            with self.subTest(cap=cap):
                m.cfg.twin_index_max_tokens = cap
                m.cfg.twin_facts_max_tokens = cap
                state = m.twin_state(conv, msgs, chain(msgs, None), 0, 100)
                for kind in ("index", "facts"):
                    match = re.search(r"<\|" + kind + r"\|>.*?<\|/" + kind + r"\|>", state, re.S)
                    block = match.group(0) if match else ""
                    self.assertLessEqual(m.tc.raw(block), cap, block)
                    if kind == "index":
                        self.assertEqual(jr.of("twin_state")[-1]["index_tokens"], m.tc.raw(block))
                m.tc.scale = 1.8
                self.assertEqual(m.twin_state(conv, msgs, chain(msgs, None), 0, 100), state)

    def test_disabled_or_too_small_blocks_expose_omission_counts_in_budget(self):
        m, st, jr, conv, msgs, src = seeded(self)
        st.twin_add_mark(conv, src, "drop", 2)
        for n in range(12):
            st.twin_add_fact(conv, f"k{n:02d}", "value", src, n)
        for cap in (0, 1, 5):
            with self.subTest(cap=cap):
                m.cfg.twin_index_max_tokens = cap
                m.cfg.twin_facts_max_tokens = cap
                state = m.twin_state(conv, msgs, chain(msgs, None), 0, 100)
                self.assertNotIn("<|index|>", state)
                self.assertNotIn("<|facts|>", state)
                budget = twin.fields_of(state)
                self.assertEqual(budget.get("index_omitted"), "1")
                self.assertEqual(budget.get("facts_omitted"), "12")
                self.assertEqual(jr.of("twin_state")[-1].get("facts_omitted"), 12)
                self.assertEqual(m.twin_facts_block(conv), "")
        self.assertEqual(len(st.twin_facts(conv)), 12, "render ceilings must not discard persisted facts")


if __name__ == "__main__":
    unittest.main()
