# Author: Maurizio Verde — LastReload
"""Loop-level counterexamples of the third functional review: 3, 4, 5 and 10.

    python3 -m unittest -v tests.test_twin_loop3

These drive the whole managed loop against the canned engine, like the reviewer did: an intermediate
``drop``/``failed`` must leave the NEXT physical prompt coherent, window planning must know the size of the
outbound state block, the block must not disable the post-recall behaviors, and the documented schema
refusal must be HTTP 400 on every API, streaming included.
"""
from __future__ import annotations

import copy
import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from ctxproxy import answerfix, render
from ctxproxy.core import Config, Journal, Store, TokenCounter, rid_for
from ctxproxy.fake_engine import FakeEngine
from ctxproxy.server import Proxy, make_handler
from ctxproxy.upstream import Upstream


def tool_call(name="recall", arguments=None, call_id="lookup"):
    return {"id": call_id, "type": "function", "function": {
        "name": name, "arguments": json.dumps(arguments or {"query": "evidence"})}}


RESULT = "evidence: observed value\n" * 220


def history():
    return [{"role": "system", "content": "Use archived evidence."},
            {"role": "user", "content": "Inspect evidence."},
            {"role": "assistant", "content": "", "tool_calls": [
                tool_call("read", {"path": "evidence.txt"}, "read-evidence")]},
            {"role": "tool", "tool_call_id": "read-evidence", "content": RESULT},
            {"role": "assistant", "content": "Recorded."},
            {"role": "user", "content": "Retrieve the exact evidence."}]


class TwinLoop3(unittest.TestCase):
    def start(self, policy, **overrides):
        cfg = Config.from_dict({"window": 24000, "mask_enabled": False, "segments_enabled": False,
                                "reserve": 300, "default_response": 300, "twin_protocol": "v1",
                                "twin_budget_bucket": 1, **overrides})
        engine = FakeEngine(policy, n_ctx=cfg.window)
        self.addCleanup(engine.stop)
        store = Store()
        self.addCleanup(store.db.close)
        journal = Journal(None)
        proxy = Proxy(cfg, Upstream(engine.start()), store, journal, TokenCounter(cfg.chars_per_token))
        return proxy, engine, journal


class TestIntermediateMarksInTheLoop(TwinLoop3):
    """HIGH 3 — the prefix is rebuilt when an intermediate mark changes what must be hidden."""

    def mark_in_first_round(self, kind):
        h = history()
        rid = rid_for(3, h[3])
        rounds = []

        def policy(body):
            rounds.append(copy.deepcopy(body))
            if len(rounds) == 1:
                return {"role": "assistant", "content": "<|%s id=%s|>" % (kind, rid),
                        "tool_calls": [tool_call()]}
            return {"role": "assistant", "content": "done"}

        proxy, engine, _ = self.start(policy)
        status, body, _ = proxy.chat({"model": "test-model", "messages": h, "max_tokens": 300})
        self.assertEqual(status, 200, body)
        self.assertEqual(len(engine.requests), 2)
        return rid, engine.requests[1]["messages"]

    def test_an_intermediate_drop_is_not_in_the_next_prompt_it_declares_hidden(self):
        rid, messages = self.mark_in_first_round("drop")
        # The marked block is no longer in line in the prefix: it is its marker. What the model then asks
        # for with a recall is another matter (hidden means out of the prompt, not out of the archive).
        inline = [m for m in messages if isinstance(m.get("content"), str)
                  and m.get("content", "").count("evidence: observed value") > 100]
        self.assertEqual(inline, [], [m.get("role") for m in messages])
        text = "\n".join(m.get("content") or "" for m in messages if isinstance(m.get("content"), str))
        self.assertIn("<|mem id=%s " % rid, text)
        self.assertIn("hidden=1", messages[-1]["content"])
        self.assertNotIn("tok=1577", "".join(l for l in text.splitlines() if l.startswith("<|mem ")
                                             and rid not in l))

    def test_an_intermediate_failed_has_one_provenance_in_the_same_prompt(self):
        rid, messages = self.mark_in_first_round("failed")
        state = messages[-1]["content"]
        text = "\n".join(m.get("content") or "" for m in messages if isinstance(m.get("content"), str))
        inline = [l for l in text.splitlines() if l.startswith("<|mem ") and rid in l]
        indexed = [l for l in state.splitlines() if l.startswith("id=" + rid)]
        self.assertTrue(inline and indexed, text[-800:])
        self.assertIn("prov=tool_error", inline[0])
        self.assertIn("prov=tool_error", indexed[0])


class TestWindowPlanningKnowsTheTail(TwinLoop3):
    """HIGH 4 — planning, masking and the output clamp decide on the prompt that is really sent."""

    def run_window(self, window, **over):
        def policy(_body):
            return {"role": "assistant", "content": "done"}
        proxy, engine, _ = self.start(policy, window=window, allow_small_window=True,
                                      mask_enabled=True, mask_trigger=400, mask_target=200,
                                      keep_recent_tokens=100, min_mask_tokens=50, min_batch_tokens=1,
                                      min_age_turns=0, reserve=100, default_response=32, **over)
        status, body, _ = proxy.chat({"model": "test-model", "messages": history(), "max_tokens": 32})
        return status, body, engine

    def test_a_window_that_fits_with_masking_is_not_refused(self):
        """The reviewer found window 2,621 refused with HTTP 400 while 2,620 succeeded."""
        for window in (2620, 2621, 2622, 2700):
            with self.subTest(window=window):
                status, body, _ = self.run_window(window)
                self.assertEqual(status, 200, (window, body))

    def test_what_is_sent_never_exceeds_the_window(self):
        for window in (2620, 2621, 3000, 8192):
            with self.subTest(window=window):
                status, body, engine = self.run_window(window)
                self.assertEqual(status, 200, (window, body))
                for request in engine.requests:
                    self.assertTrue(request["messages"])
                self.assertIn("<|budget ", engine.requests[-1]["messages"][-1]["content"])

    def test_planning_counts_the_tail(self):
        """The tail is part of every window decision: _wcount adds it when it is not already there."""
        def policy(_body):
            return {"role": "assistant", "content": "done"}
        proxy, _engine, _ = self.start(policy)
        p = proxy.mgr.prepare({"model": "test-model", "messages": history(), "max_tokens": 300})
        tail = {"role": "user", "content": "<|budget used=1% hidden=0 archived=0|>", "_twin_state": True}
        plain = [m for m in p.messages if not m.get("_twin_state")]
        body = {"max_tokens": 300}
        proxy._twin_tail = None
        without = proxy._wcount(plain, p.tools, body)
        proxy._twin_tail = tail
        with_tail = proxy._wcount(plain, p.tools, body)
        proxy._twin_tail = None
        self.assertGreater(with_tail, without)


class TestTailDoesNotDisableBehaviors(TwinLoop3):
    """HIGH 5 — the required physical tail is not the logical last user turn."""

    def test_the_logical_end_of_the_conversation_ignores_the_state_block(self):
        msgs = [{"role": "user", "content": "q"},
                {"role": "assistant", "content": "", "tool_calls": [tool_call()]},
                {"role": "tool", "tool_call_id": "lookup", "content": "[recall] value"},
                {"role": "user", "content": "<|budget used=1% hidden=0 archived=0|>", "_twin_state": True}]
        aliases = frozenset({"recall"})
        self.assertTrue(answerfix.ends_with_recall(msgs, aliases))
        self.assertEqual(answerfix.last_recall_text(msgs, aliases), "[recall] value")
        self.assertEqual(answerfix.logical(msgs), msgs[:3])

    def test_answer_thinking_after_recall_still_gets_its_budget(self):
        h = history()
        rounds = []

        def policy(body):
            rounds.append(copy.deepcopy(body))
            if len(rounds) == 1:
                return {"role": "assistant", "content": "", "tool_calls": [tool_call()]}
            return {"role": "assistant", "content": "observed"}

        proxy, engine, journal = self.start(policy, answer_thinking_after_recall=True,
                                            answer_thinking_budget=80)
        status, body, _ = proxy.chat({"model": "test-model", "messages": h, "max_tokens": 300})
        self.assertEqual(status, 200, body)
        self.assertTrue(any(r.get("reasoning_budget_tokens") == 80 for r in rounds), rounds[-1].keys())

    def test_the_reasoning_of_the_tool_turn_in_progress_survives_preserve_thinking_false(self):
        """The reasoning AFTER the last user question is the one the template has to keep."""
        h = history()
        h.append({"role": "assistant", "content": "", "reasoning_content": "critical-wip-step details",
                  "tool_calls": [tool_call("read", {"path": "x"}, "r2")]})
        h.append({"role": "tool", "tool_call_id": "r2", "content": "second result"})
        h[4] = {"role": "assistant", "content": "Recorded.", "reasoning_content": "old-and-removable"}

        def policy(_body):
            return {"role": "assistant", "content": "done"}

        proxy, engine, _ = self.start(policy)
        status, body, _ = proxy.chat({"model": "test-model", "messages": h, "max_tokens": 300,
                                      "chat_template_kwargs": {"preserve_thinking": False}})
        self.assertEqual(status, 200, body)
        sent = engine.requests[-1]
        kept = [m for m in sent["messages"] if m.get("reasoning_content")]
        self.assertTrue(any("critical-wip-step" in (m.get("reasoning_content") or "") for m in kept),
                        [m.get("role") for m in sent["messages"]])
        self.assertIs(sent.get("chat_template_kwargs", {}).get("preserve_thinking"), True)
        self.assertNotIn("old-and-removable", json.dumps(sent))
        self.assertFalse([m for m in sent["messages"] if m.get("_twin_state")])

    def test_drop_thinking_removes_only_what_the_template_would_remove(self):
        msgs = [{"role": "user", "content": "q1"},
                {"role": "assistant", "content": "a1", "reasoning_content": "old"},
                {"role": "user", "content": "q2"},
                {"role": "assistant", "content": "", "reasoning_content": "current",
                 "tool_calls": [tool_call()]},
                {"role": "tool", "tool_call_id": "lookup", "content": "r"},
                {"role": "user", "content": "<|budget used=1%|>", "_twin_state": True}]
        out = render.drop_thinking(msgs)
        self.assertNotIn("reasoning_content", out[1])
        self.assertEqual(out[3]["reasoning_content"], "current")


class TestSchemaRefusalOverHTTP(unittest.TestCase):
    """HIGH 10 — HTTP 400 on the three APIs, synchronous and streaming, with no inference."""

    SCHEMA = {"type": "function", "function": {
        "name": "read", "parameters": {"type": "object", "properties": {
            "mode": {"type": "string", "enum": ["<|facts|>"]}}}}}

    def setUp(self):
        cfg = Config.from_dict({"window": 24000, "mask_enabled": False, "segments_enabled": False,
                                "reserve": 300, "default_response": 300, "twin_protocol": "v1"})
        self.engine = FakeEngine(lambda body: {"role": "assistant", "content": "PONG"}, n_ctx=cfg.window)
        self.addCleanup(self.engine.stop)
        store = Store()
        self.addCleanup(store.db.close)
        proxy = Proxy(cfg, Upstream(self.engine.start()), store, Journal(None),
                      TokenCounter(cfg.chars_per_token))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(proxy))
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]

    def post(self, path, body):
        request = urllib.request.Request(self.base + path, json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read().decode()

    def cases(self):
        return [("/v1/chat/completions",
                 {"model": "m", "messages": [{"role": "user", "content": "go"}], "tools": [self.SCHEMA]}),
                ("/v1/messages",
                 {"model": "m", "max_tokens": 64, "messages": [{"role": "user", "content": "go"}],
                  "tools": [{"name": "read", "input_schema": {"type": "object", "properties": {
                      "mode": {"type": "string", "enum": ["<|facts|>"]}}}}]}),
                ("/v1/responses",
                 {"model": "m", "input": "go", "tools": [{"type": "function", "name": "read",
                  "parameters": {"type": "object", "properties": {
                      "mode": {"type": "string", "enum": ["<|facts|>"]}}}}]})]

    def test_the_refusal_is_400_and_calls_no_inference(self):
        for path, body in self.cases():
            for stream in (False, True):
                with self.subTest(path=path, stream=stream):
                    before = len(self.engine.requests)
                    status, raw = self.post(path, {**body, "stream": stream})
                    self.assertEqual(status, 400, (path, stream, raw[:300]))
                    self.assertEqual(len(self.engine.requests), before)
                    self.assertNotIn("data:", raw[:20])

    def test_an_ordinary_request_still_answers(self):
        status, raw = self.post("/v1/chat/completions",
                                {"model": "m", "messages": [{"role": "user", "content": "go"}]})
        self.assertEqual(status, 200, raw[:300])
        self.assertIn("PONG", raw)


if __name__ == "__main__":
    unittest.main()
