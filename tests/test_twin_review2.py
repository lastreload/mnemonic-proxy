# Author: Maurizio Verde — LastReload
"""Counterexamples of the second adversarial review of twin protocol v1, one test per defect.

Every test in this module is a counterexample that FAILED before the fix it guards: it is written from the
reviewer's own reproduction steps, not from a more convenient variant. The module is deliberately separate
from ``tests/test_twin_protocol.py`` so that the mapping defect -> test stays readable.

    python3 -m unittest -v tests.test_twin_review2
"""
from __future__ import annotations

import json
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ctxproxy import twin                                                      # noqa: E402
from ctxproxy.core import Config, Journal, Manager, Store, TokenCounter, rid_for  # noqa: E402

from tests.test_twin_protocol import Events, SMALL, history, texts, all_text   # noqa: E402


def manager(over=None, store=None, journal=None):
    cfg = Config.from_dict({**SMALL, **(over or {})})
    st = store or Store(":memory:")
    jr = journal or Events()
    return Manager(cfg, st, TokenCounter(cfg.chars_per_token, None), jr), st, jr


def tool_rid(msgs, k=0):
    """Archive id of the k-th tool output of a history, as the proxy computes it."""
    seen = 0
    for i, m in enumerate(msgs):
        if m.get("role") == "tool":
            if seen == k:
                return rid_for(i, m)
            seen += 1
    raise AssertionError("no tool output in this history")


class TestCrossConversationMask(unittest.TestCase):
    """Defect 1 (BLOCKER): a mark of one conversation must not hide the same block in another one."""

    def test_a_drop_in_one_conversation_does_not_hide_the_block_in_another(self):
        # the reviewer's configuration: the handshake comes from the header, ordinary masking is OFF, so the
        # only thing that can hide a block is the protocol's own mark
        cfg = {"twin_accept_header": True, "mask_enabled": False}
        h = history(n=1)
        rid = tool_rid(h)
        marked = h + [{"role": "assistant", "content": "<|drop id=%s|>" % rid}]

        # the reference prompt: the same history, the protocol never turned on anywhere, in its own archive
        mref, _, _ = manager(cfg)
        ref = texts(mref.prepare({"model": "m", "messages": marked, "max_tokens": 256}, hint="B"))

        # A turns the protocol on with the header and marks its own block
        st = Store(":memory:")
        ma, _, ja = manager(cfg, store=st)
        pa = ma.prepare({"model": "m", "messages": marked, "max_tokens": 256}, hint="A", twin="v1")
        self.assertEqual(pa.twin, "v1")
        self.assertEqual(len(ja.of("twin_mark")), 1, "A's own mark must be applied")
        self.assertTrue(any(t.startswith("<|mem ") for t in texts(pa)),
                        "A must see its own block hidden behind a <|mem …|> placeholder")

        # B: same history, same store, no header. It must still receive the raw tool output.
        mb, _, _ = manager(cfg, store=st)
        pb = mb.prepare({"model": "m", "messages": marked, "max_tokens": 256}, hint="B")
        self.assertEqual(pb.twin, "")
        self.assertEqual(texts(pb), ref,
                         "a mark accepted in another conversation changed B's physical prompt")
        self.assertNotIn("ctx-archive", all_text(pb))
        self.assertIn("PRAGMA journal=wal", all_text(pb))

    def test_identical_current_blocks_belong_to_both_conversations_without_sharing_marks(self):
        """An identical block can be cited by each conversation that actually supplied it."""
        cfg = {"twin_accept_header": True, "mask_enabled": False}
        h = history(n=1)
        rid = tool_rid(h)
        marked = h + [{"role": "assistant", "content": "<|drop id=%s|>" % rid}]
        st = Store(":memory:")
        ma, _, _ = manager(cfg, store=st)
        pa = ma.prepare({"model": "m", "messages": marked, "max_tokens": 256}, hint="A", twin="v1")
        mb, _, jb = manager(cfg, store=st)
        pb = mb.prepare({"model": "m", "messages": h, "max_tokens": 256}, hint="B", twin="v1")
        self.assertEqual(st.twin_marks(pa.conv), {rid: "drop"})
        self.assertEqual(st.twin_marks(pb.conv), {})
        self.assertIn("PRAGMA journal=wal", all_text(pb))
        self.assertIsNotNone(st.get(rid, pb.conv, twin=True))
        self.assertEqual(st.get(rid, pb.conv, twin=True)[5],
                         next(m["content"] for m in h if m["role"] == "tool"))
        cited = h + [{"role": "assistant", "content": f'<|fact key=journal value=wal src={rid}|>'}]
        mb.prepare({"model": "m", "messages": cited, "max_tokens": 256}, hint="B")
        self.assertEqual(len(jb.of("twin_fact")), 1)
        self.assertEqual(jb.of("twin_fact_refused"), [])
        self.assertEqual(st.twin_marks(pb.conv), {})
        pb2 = mb.prepare({"model": "m", "messages": marked, "max_tokens": 256}, hint="B")
        self.assertEqual(len(jb.of("twin_mark")), 1)
        self.assertTrue(any(t.startswith("<|mem ") for t in texts(pb2)))

    def test_a_drop_is_not_written_into_the_ordinary_masks_table(self):
        """The mark lives in the conversation-scoped table; the global, hash-keyed masks table is what leaked
        it into another conversation."""
        st = Store(":memory:")
        h = history(n=1)
        marked = h + [{"role": "assistant", "content": "<|drop id=%s|>" % tool_rid(h)}]
        m, _, _ = manager({"twin_protocol": "v1", "mask_enabled": False}, store=st)
        m.prepare({"model": "m", "messages": marked, "max_tokens": 256})
        self.assertEqual(st.db.execute("SELECT count(*) FROM masks").fetchone()[0], 0)
        self.assertEqual(st.db.execute("SELECT count(*) FROM twin_marks").fetchone()[0], 1)

    def test_the_block_stays_hidden_across_requests_of_the_same_conversation(self):
        st = Store(":memory:")
        h = history(n=1)
        marked = h + [{"role": "assistant", "content": "<|drop id=%s|>" % tool_rid(h)}]
        m, _, _ = manager({"twin_protocol": "v1", "mask_enabled": False}, store=st)
        p1 = m.prepare({"model": "m", "messages": marked, "max_tokens": 256})
        m2, _, _ = manager({"twin_protocol": "v1", "mask_enabled": False}, store=st)
        p2 = m2.prepare({"model": "m", "messages": marked, "max_tokens": 256})
        self.assertEqual(texts(p2), texts(p1))
        self.assertTrue(any(t.startswith("<|mem ") for t in texts(p2)))

class TestMarkIdempotence(unittest.TestCase):
    def test_drop_failed_and_refusals_are_journalled_once(self):
        m, st, jr = manager({"twin_protocol": "v1", "mask_enabled": False})
        h = history(n=1)
        rid = tool_rid(h)
        h += [{"role": "assistant", "content":
               f'<|drop id={rid}|><|failed id={rid}|><|drop id=rmissing|>'}]
        req = {"model": "m", "messages": h, "max_tokens": 256}
        p = m.prepare(req)
        self.assertEqual(len(jr.of("twin_mark")), 2)
        self.assertEqual(len(jr.of("twin_mark_refused")), 1)
        m.prepare(req)
        self.assertEqual(len(jr.of("twin_mark")), 2)
        self.assertEqual(len(jr.of("twin_mark_refused")), 1)
        self.assertEqual(st.twin_marks(p.conv)[rid], "failed")
        st.db.execute("PRAGMA reverse_unordered_selects=ON")
        self.assertEqual(st.twin_marks(p.conv)[rid], "failed")


class TestVersionPrecedence(unittest.TestCase):
    def test_invalid_config_cannot_be_overridden_by_header(self):
        m, st, jr = manager({"twin_protocol": "v2", "twin_accept_header": True})
        p = m.prepare({"model": "m", "messages": history(n=1), "max_tokens": 256}, twin="v1")
        self.assertEqual(p.twin, "")
        self.assertEqual(len(jr.of("twin_unknown_version")), 1)

    def test_unknown_persisted_version_is_journalled_once(self):
        m, st, jr = manager()
        st.kv_set("twin:session", "v9")
        self.assertEqual(m.twin_mode("session", True, "v1"), "")
        self.assertEqual(m.twin_mode("session", True, "v1"), "")
        self.assertEqual(len(jr.of("twin_unknown_version")), 1)


class TestOffPersistence(unittest.TestCase):
    def test_default_does_not_create_protocol_kv_or_vocabulary(self):
        m, st, _ = manager()
        p = m.prepare({"model": "m", "messages": history(n=1), "max_tokens": 256})
        self.assertEqual(p.twin, "")
        self.assertEqual(st.db.execute("SELECT k FROM kv WHERE k LIKE 'twin:%'").fetchall(), [])
        self.assertEqual(st.db.execute("SELECT name FROM sqlite_master WHERE name='archive_vocab'").fetchall(), [])


if __name__ == "__main__":
    unittest.main()
