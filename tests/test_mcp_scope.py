"""mnemonic-mcp: the conversation must be explicit when the archive holds more than one.

A read-only archive has no request in flight, so there is no chain to scope the lookup with. Before,
omitting `conversation` silently opened the newest conversation and dropped the branch filter; the
lookup could then answer about a conversation the caller never named.
"""
import os
import tempfile
import unittest

from ctxproxy.core import Store
from ctxproxy.mcp_server import Archive


class TestMcpConversationScope(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "archive.sqlite")

    def build(self, conversations):
        st = Store(self.path)
        try:
            for conv, texts in conversations.items():
                rows = [("r%s%02d" % (conv, i), conv, i, "user", None, text, 20, 1000 + i)
                        for i, text in enumerate(texts)]
                st.archive_many(rows)
                st.add_chain(conv, [r[0] for r in rows])
        finally:
            st.db.close()

    def test_requires_an_explicit_conversation_when_there_are_several(self):
        self.build({"cA": ["alpha unique token ALPHA"], "cB": ["beta unique token BETA"]})
        out = Archive(self.path).recall({"query": "ALPHA"})
        self.assertIn("conversation is required", out)
        self.assertNotIn("ALPHA", out)
        self.assertNotIn("BETA", out)

    def test_explicit_conversation_scopes_the_lookup(self):
        self.build({"cA": ["alpha unique token ALPHA"], "cB": ["beta unique token BETA"]})
        out = Archive(self.path).recall({"conversation": "cA", "query": "ALPHA"})
        self.assertIn("conversation cA", out)
        self.assertIn("ALPHA", out)
        self.assertNotIn("BETA", out)

    def test_single_conversation_is_used_when_none_is_given(self):
        self.build({"only": ["solo token SOLO"]})
        out = Archive(self.path).recall({"query": "SOLO"})
        self.assertIn("conversation only", out)
        self.assertIn("SOLO", out)

    def test_id_infers_its_own_conversation(self):
        self.build({"cA": ["alpha unique token ALPHA"], "cB": ["beta unique token BETA"]})
        out = Archive(self.path).recall({"id": "rcA00"})
        self.assertIn("conversation cA", out)
        self.assertIn("ALPHA", out)
        self.assertNotIn("BETA", out)

    def test_unknown_id_is_reported_not_swapped_for_the_latest(self):
        self.build({"cA": ["alpha unique token ALPHA"], "cB": ["beta unique token BETA"]})
        out = Archive(self.path).recall({"id": "missing"})
        self.assertIn("not found", out)
        self.assertNotIn("ALPHA", out)
        self.assertNotIn("BETA", out)