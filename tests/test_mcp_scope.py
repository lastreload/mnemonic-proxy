"""mnemonic-mcp: the conversation must be explicit when the archive holds more than one.

A read-only archive has no request in flight, so there is no chain to scope the lookup with. Before,
omitting `conversation` silently opened the newest conversation and dropped the branch filter; the
lookup could then answer about a conversation the caller never named.
"""
import json
import os
import tempfile
import unittest

from ctxproxy.core import Store, aid_for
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

    def test_id_requires_conversation_when_archive_has_several(self):
        self.build({"cA": ["alpha unique token ALPHA"], "cB": ["beta unique token BETA"]})
        out = Archive(self.path).recall({"id": "rcA00"})
        self.assertIn("conversation is required", out)
        self.assertNotIn("ALPHA", out)
        self.assertNotIn("BETA", out)

    def test_unknown_id_with_explicit_conversation_is_not_swapped_for_the_latest(self):
        self.build({"cA": ["alpha unique token ALPHA"], "cB": ["beta unique token BETA"]})
        out = Archive(self.path).recall({"conversation": "cA", "id": "missing"})
        self.assertIn("not found", out)
        self.assertNotIn("ALPHA", out)
        self.assertNotIn("BETA", out)

    def test_explicit_conversation_does_not_return_another_conversation_row(self):
        st = Store(self.path)
        try:
            st.archive_many([
                ("rCanon", "cA", 0, "assistant-tool-args", None, "A-ONLY-ARG-SECRET", 20, 1000),
                ("rPriv", "cB", 0, "assistant-tool-args", None, "B-ONLY-ARG", 20, 2000),
            ])
            st.add_chain("cA", ["rCanon"])
            st.add_chain("cB", ["rPriv"])
        finally:
            st.db.close()
        out = Archive(self.path).recall({"conversation": "cB", "id": "rCanon"})
        self.assertIn("not found", out)
        self.assertNotIn("A-ONLY-ARG-SECRET", out)

    def test_deduped_second_conversation_still_requires_an_explicit_one(self):
        st = Store(self.path)
        try:
            st.archive_many([
                ("rShared", "cA", 0, "user", None, "shared prefix ALPHA", 20, 1000),
                ("rASecret", "cA", 1, "user", None, "A-ONLY-SECRET", 20, 1001),
                ("rShared", "cB", 0, "user", None, "shared prefix ALPHA", 20, 2000),
            ])
            st.add_chain("cA", ["hA0", "hA1"])
            st.add_chain("cB", ["hB0"])
        finally:
            st.db.close()
        out = Archive(self.path).recall({"id": "rShared", "mode": "neighbors"})
        self.assertIn("conversation is required", out)
        self.assertNotIn("A-ONLY-SECRET", out)
        self.assertNotIn("ALPHA", out)

    def test_upgraded_archive_with_hidden_second_conversation_is_guarded(self):
        # old chains PK (h): the second conversation's chain was never recorded, but its
        # internal insert still names it, so the guard must not fall back to the first owner.
        st = Store(self.path)
        try:
            st.archive_many([
                ("rShared", "cA", 0, "user", None, "shared prefix ALPHA", 20, 1000),
                ("rASecret", "cA", 1, "user", None, "A-ONLY-SECRET", 20, 1001),
                ("rShared", "cB", 0, "user", None, "shared prefix ALPHA", 20, 2000),
            ])
            st.db.execute("DROP TABLE chains")
            st.db.execute("CREATE TABLE chains(h TEXT PRIMARY KEY, conv TEXT, idx INT)")
            st.add_chain("cA", ["hShared"])
            st.db.execute("INSERT INTO inserts VALUES(?,?,?,?,?,?,?)",
                          ("hShared", "cB", "[]", "", "", None, 0))
        finally:
            st.db.close()
        out = Archive(self.path).recall({"id": "rShared", "mode": "neighbors"})
        self.assertIn("conversation is required", out)
        self.assertNotIn("A-ONLY-SECRET", out)
        listed = Archive(self.path).conversations({})
        self.assertIn("cB", listed)
        self.assertNotIn("A-ONLY-SECRET", listed)

    def test_kv_only_second_conversation_requires_explicit(self):
        # upgraded archive: the second conversation has a twin membership key but no chain, insert or
        # archive row of its own (its row was deduplicated under the first owner). Counting only the
        # first three tables would hide it and let an id-only lookup return the first owner's rows.
        st = Store(self.path)
        try:
            st.archive_many([
                ("rShared", "cA", 0, "user", None, "shared prefix ALPHA", 20, 1000),
                ("rASecret", "cA", 1, "user", None, "A-ONLY-SECRET", 20, 1001),
            ])
            st.db.execute("DROP TABLE chains")
            st.db.execute("CREATE TABLE chains(h TEXT PRIMARY KEY, conv TEXT, idx INT)")
            st.db.execute("INSERT INTO kv(k,v) VALUES(?,?)", ("twin-member:cB:rShared", "1"))
        finally:
            st.db.close()
        out = Archive(self.path).recall({"id": "rShared", "mode": "neighbors"})
        self.assertIn("conversation is required", out)
        self.assertNotIn("A-ONLY-SECRET", out)
        listed = json.loads(Archive(self.path).conversations({}))
        self.assertIn("cB", [c["conversation"] for c in listed["conversations"]])

    def test_second_conversation_only_in_settings_key_is_guarded(self):
        # An upgraded archive can record a second conversation only in kv settings (no chain, insert
        # or archive row); the guard must still see it and refuse an id-only lookup.
        st = Store(self.path)
        try:
            rid = aid_for(2, {"x": 0})
            st.archive_many([(rid, "cA", 2, "user", None, "A-ONLY-SECRET", 10, 1.0)], twin=False)
            st.db.execute("INSERT INTO kv(k,v) VALUES('prompt-language:cB','en')")
        finally:
            st.db.close()
        out = Archive(self.path).recall({"id": rid, "mode": "neighbors"})
        self.assertIn("conversation is required", out)
        self.assertNotIn("A-ONLY-SECRET", out)
        listed = json.loads(Archive(self.path).conversations({}))
        self.assertIn("cB", [c["conversation"] for c in listed["conversations"]])

    def test_second_conversation_only_in_json_state_is_guarded(self):
        # strata_state can hold the conversation while the archive row belongs to the first owner;
        # the guard must read JSON kv values, not only key suffixes and membership keys.
        st = Store(self.path)
        try:
            rid = aid_for(2, {"x": 0})
            st.archive_many([(rid, "cA", 2, "user", None, "A-ONLY-SECRET", 10, 1.0)], twin=False)
            st.db.execute("INSERT INTO kv(k,v) VALUES('strata_state', ?)",
                          (json.dumps({"conv": "cB", "seg": 1}),))
        finally:
            st.db.close()
        out = Archive(self.path).recall({"id": rid, "mode": "neighbors"})
        self.assertIn("conversation is required", out)
        self.assertNotIn("A-ONLY-SECRET", out)
        listed = json.loads(Archive(self.path).conversations({}))
        self.assertIn("cB", [c["conversation"] for c in listed["conversations"]])

    def test_twin_pin_key_is_not_a_conversation(self):
        # A maintenance key twin-pin:<hash> is not a conversation; a hash starting with 'c' must not
        # create a phantom second conversation and overblock an id-only lookup.
        st = Store(self.path)
        try:
            rid = aid_for(2, {"x": 0})
            st.archive_many([(rid, "cA", 2, "user", None, "A-ONLY-SECRET", 10, 1.0)], twin=False)
            st.db.execute("INSERT INTO kv(k,v) VALUES('twin-pin:cdeadbeef','x')")
        finally:
            st.db.close()
        out = Archive(self.path).recall({"id": rid})
        self.assertIn("conversation cA", out)
        self.assertNotIn("conversation is required", out)
        listed = json.loads(Archive(self.path).conversations({}))
        self.assertNotIn("cdeadbeef", [c["conversation"] for c in listed["conversations"]])

    def test_twin_refused_key_is_not_a_conversation(self):
        # A rejected twin mark twin-refused:<hash> is not a conversation; a hash starting with 'c'
        # must not create a phantom second conversation.
        st = Store(self.path)
        try:
            rid = aid_for(2, {"x": 0})
            st.archive_many([(rid, "cA", 2, "user", None, "A-ONLY-SECRET", 10, 1.0)], twin=False)
            st.db.execute("INSERT INTO kv(k,v) VALUES('twin-refused:cdeadbeef','x')")
        finally:
            st.db.close()
        out = Archive(self.path).recall({"id": rid})
        self.assertIn("conversation cA", out)
        self.assertNotIn("conversation is required", out)
        listed = json.loads(Archive(self.path).conversations({}))
        self.assertNotIn("cdeadbeef", [c["conversation"] for c in listed["conversations"]])

    def test_identical_prefix_second_conversation_requires_explicit(self):
        st = Store(self.path)
        try:
            st.archive_many([
                ("rShared", "cA", 0, "user", None, "shared prefix ALPHA", 20, 1000),
                ("rASecret", "cA", 1, "user", None, "A-ONLY-SECRET", 20, 1001),
                ("rShared", "cB", 0, "user", None, "shared prefix ALPHA", 20, 2000),
            ])
            st.add_chain("cA", ["hShared"])
            st.add_chain("cB", ["hShared"])   # the same chain hash: the second conversation must still be recorded
        finally:
            st.db.close()
        out = Archive(self.path).recall({"id": "rShared", "mode": "neighbors"})
        self.assertIn("conversation is required", out)
        self.assertNotIn("A-ONLY-SECRET", out)

    def test_shared_id_does_not_infer_the_first_owner(self):
        st = Store(self.path)
        try:
            st.archive_many([
                ("rX00", "cA", 0, "user", None, "shared tool output SHARED", 20, 1000),
                ("rA1", "cA", 1, "user", None, "A-ONLY-PRIVATE-PATH /srv/alpha", 20, 1001),
                ("rX00", "cB", 0, "user", None, "shared tool output SHARED", 20, 1000),
                ("rB1", "cB", 1, "user", None, "B-ONLY-TOKEN", 20, 1002),
            ])
            st.add_chain("cA", ["rX00", "rA1"])
            st.add_chain("cB", ["rX00", "rB1"])
        finally:
            st.db.close()
        a = Archive(self.path)
        out = a.recall({"id": "rX00"})
        self.assertIn("conversation is required", out)
        self.assertNotIn("A-ONLY-PRIVATE-PATH", out)
        out_b = a.recall({"conversation": "cB", "id": "rX00"})
        self.assertNotIn("A-ONLY-PRIVATE-PATH", out_b)
        out_a = a.recall({"conversation": "cA", "id": "rX00"})
        self.assertIn("SHARED", out_a)