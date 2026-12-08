"""Physical-prompt and streaming regression tests for managed twin conversations."""
from __future__ import annotations

import copy
import json
import unittest

from ctxproxy import twin
from ctxproxy.core import Config, Journal, Store, TokenCounter
from ctxproxy.fake_engine import FakeEngine
from ctxproxy.server import Proxy
from ctxproxy.upstream import Upstream


def tool_call(name="recall", arguments=None, call_id="lookup"):
    return {"id": call_id, "type": "function", "function": {
        "name": name, "arguments": json.dumps(arguments or {"query": "evidence"})}}


class TwinLoopTests(unittest.TestCase):
    def start_proxy(self, policy, **overrides):
        cfg = Config.from_dict({"window": 24000, "mask_enabled": False,
                               "segments_enabled": False, "reserve": 300,
                               "default_response": 300, "twin_protocol": "v1",
                               "twin_budget_bucket": 1, **overrides})
        engine = FakeEngine(policy, n_ctx=cfg.window)
        self.addCleanup(engine.stop)
        store = Store()
        self.addCleanup(store.db.close)
        journal = Journal(None)
        proxy = Proxy(cfg, Upstream(engine.start()), store, journal,
                      TokenCounter(cfg.chars_per_token))
        return proxy, engine, journal

    @staticmethod
    def history():
        return [{"role": "system", "content": "Use archived evidence."},
                {"role": "user", "content": "Inspect evidence."},
                {"role": "assistant", "content": "", "tool_calls": [
                    tool_call("read", {"path": "evidence.txt"}, "read-evidence")]},
                {"role": "tool", "tool_call_id": "read-evidence",
                 "content": "evidence: observed value\n" * 220},
                {"role": "assistant", "content": "Recorded."},
                {"role": "user", "content": "Retrieve the exact evidence."}]

    def run_recall(self, **overrides):
        rounds = []

        def policy(body):
            rounds.append(copy.deepcopy(body))
            if len(rounds) == 1:
                return {"role": "assistant", "content": "", "tool_calls": [tool_call()]}
            return {"role": "assistant", "content": "done"}

        proxy, engine, journal = self.start_proxy(policy, **overrides)
        result = proxy.chat({"model": "test-model", "messages": self.history(), "max_tokens": 300})
        self.assertEqual(result[0], 200, result[1])
        self.assertEqual(len(engine.requests), 2)
        return proxy, engine, journal

    def test_state_is_last_on_second_physical_prompt(self):
        for guarded in (True, False):
            with self.subTest(window_guard=guarded):
                _, engine, _ = self.run_recall(window_guard=guarded)
                for request in engine.requests:
                    messages = request["messages"]
                    self.assertIn("<|budget ", messages[-1]["content"])
                    self.assertEqual(sum("<|budget " in (m.get("content") or "")
                                         for m in messages), 1)
                self.assertEqual(engine.requests[1]["messages"][-2]["role"], "tool")

    def test_budget_describes_current_physical_round(self):
        for guarded in (True, False):
            with self.subTest(window_guard=guarded):
                expected = []

                def policy(body):
                    without_state = [m for m in body["messages"]
                                     if "<|budget " not in (m.get("content") or "")]
                    estimate = proxy.mgr.estimate(without_state, body.get("tools"))[0]
                    expected.append(twin.bucket(100.0 * estimate / proxy.cfg.window, 1))
                    if len(expected) == 1:
                        return {"role": "assistant", "content": "", "tool_calls": [tool_call()]}
                    return {"role": "assistant", "content": "done"}

                proxy, engine, _ = self.start_proxy(policy, window_guard=guarded)
                status, response, _ = proxy.chat({"model": "test-model", "messages": self.history(),
                                                 "max_tokens": 300})
                self.assertEqual(status, 200, response)
                self.assertEqual(len(expected), 2)
                self.assertGreater(expected[1], expected[0])
                for request, used in zip(engine.requests, expected):
                    self.assertIn("used=%d%%" % used, request["messages"][-1]["content"])

    def test_intermediate_marks_are_applied_once_before_discard(self):
        for stream in (False, True):
            with self.subTest(stream=stream):
                rounds = []

                def policy(body):
                    rounds.append(body)
                    if len(rounds) % 2:
                        return {"role": "assistant", "content": '<|pin text="Keep this evidence"|>',
                                "tool_calls": [tool_call()]}
                    return {"role": "assistant", "content": "done"}

                proxy, engine, journal = self.start_proxy(policy, twin_strip_marks=True)
                request = {"model": "test-model", "messages": self.history(), "max_tokens": 300}
                for _ in range(2):
                    emitted = []
                    status, response, _ = proxy.chat(request, emit=emitted.append if stream else None)
                    self.assertEqual(status, 200, response)
                    self.assertEqual(response["choices"][0]["message"]["content"], "done")
                    rows = proxy.store.db.execute("SELECT text FROM pins").fetchall()
                    self.assertEqual(rows, [("Keep this evidence",)])
                    self.assertEqual(len([e for e in journal.mem
                                          if e["event"] == "pin" and e.get("source") == "twin"]), 1)
                    self.assertNotIn('<|pin text="Keep this evidence"|>', json.dumps(emitted))
                self.assertEqual(len(engine.requests), 4)

    def test_internal_results_are_neutralized_on_second_physical_prompt(self):
        for guarded in (True, False):
            with self.subTest(window_guard=guarded):
                _, engine, _ = self.run_recall(window_guard=guarded)
                recalled = [m for m in engine.requests[1]["messages"]
                            if m.get("role") == "tool" and m.get("tool_call_id") == "lookup"]
                self.assertEqual(len(recalled), 1)
                self.assertIn("<|index|>", recalled[0]["content"])
                self.assertNotIn(r"<\|index|>", recalled[0]["content"])

    def test_partial_marker_keeps_its_position_before_reasoning_and_tools(self):
        call = tool_call("external", {"value": 1}, "external-call")
        deltas = [{"content": "before <|pi"}, {"reasoning_content": "reasoning"},
                  {"tool_calls": [{"index": 0, **call}]}]
        proxy, engine, _ = self.start_proxy(lambda body: {
            "role": "assistant", "content": "before <|pi", "reasoning_content": "reasoning",
            "tool_calls": [call], "_deltas": deltas}, twin_strip_marks=True)
        emitted = []
        status, response, _ = proxy.chat({"model": "test-model", "messages": [
            {"role": "user", "content": "Answer."}], "max_tokens": 300}, emit=emitted.append)
        self.assertEqual(status, 200, response)
        events = []
        for chunk in emitted:
            if not isinstance(chunk, dict) or not chunk.get("choices"):
                continue
            delta = chunk["choices"][0].get("delta") or {}
            for key, value in delta.items():
                if key != "role" and value:
                    events.append((key, value))
        text_index = next(i for i, (key, value) in enumerate(events)
                          if key == "content" and "<|pi" in value)
        reasoning_index = next(i for i, (key, _) in enumerate(events) if key == "reasoning_content")
        tool_index = next(i for i, (key, _) in enumerate(events) if key == "tool_calls")
        self.assertLess(text_index, reasoning_index)
        self.assertLess(reasoning_index, tool_index)
        self.assertEqual("".join(v for k, v in events if k == "content"), "before <|pi")
        self.assertEqual(len(engine.requests), 1)

    def test_resolved_partial_keeps_later_text_after_interleaved_deltas(self):
        call = tool_call("external", {"value": 1}, "external-call")
        deltas = [{"content": "<|pi"}, {"reasoning_content": "reasoning"},
                  {"content": "z later"}, {"tool_calls": [{"index": 0, **call}]},
                  {"content": " tail"}]
        proxy, _, _ = self.start_proxy(lambda body: {
            "role": "assistant", "content": "<|piz later tail", "reasoning_content": "reasoning",
            "tool_calls": [call], "_deltas": deltas}, twin_strip_marks=True)
        emitted = []
        status, response, _ = proxy.chat({"model": "test-model", "messages": [
            {"role": "user", "content": "Answer."}], "max_tokens": 300}, emit=emitted.append)
        self.assertEqual(status, 200, response)
        actual = []
        for chunk in emitted:
            if isinstance(chunk, dict) and chunk.get("choices"):
                for key, value in (chunk["choices"][0].get("delta") or {}).items():
                    if key != "role" and value:
                        actual.append((key, value))
        self.assertEqual([key for key, _ in actual],
                         ["content", "reasoning_content", "content", "tool_calls", "content"])
        self.assertEqual([value for key, value in actual if key == "content"],
                         ["<|pi", "z later", " tail"])

    def test_interleaved_valid_and_nested_marks_use_original_source_order(self):
        call = tool_call("external", {"value": 1}, "external-call")
        cases = [("left<|pin text=\"", 'keep"|>right', "leftright tail"),
                 ("<|dr", '<|pin text="keep"|>op id=r123|>', r"<\|drop id=r123|> tail"),
                 ('<|pin text="' + "x" * 5000, '"|>right', "right tail")]
        for before, after, expected in cases:
            with self.subTest(before=before[:30]):
                deltas = [{"content": before}, {"reasoning_content": "reasoning"},
                          {"content": after}, {"tool_calls": [{"index": 0, **call}]},
                          {"content": " tail"}]
                proxy, _, _ = self.start_proxy(lambda body: {
                    "role": "assistant", "content": before + after + " tail",
                    "reasoning_content": "reasoning", "tool_calls": [call], "_deltas": deltas},
                    twin_strip_marks=True)
                emitted = []
                status, response, _ = proxy.chat({"model": "test-model", "messages": [
                    {"role": "user", "content": "Answer."}], "max_tokens": 300}, emit=emitted.append)
                self.assertEqual(status, 200, response)
                actual = []
                for chunk in emitted:
                    if isinstance(chunk, dict) and chunk.get("choices"):
                        for key, value in (chunk["choices"][0].get("delta") or {}).items():
                            if key != "role" and value:
                                actual.append((key, value))
                content = "".join(v for k, v in actual if k == "content")
                self.assertEqual(content, expected)
                self.assertEqual(twin.parse_marks(content), [])
                self.assertEqual(actual[-1], ("content", " tail"))
                tool_index = next(i for i, (k, _) in enumerate(actual) if k == "tool_calls")
                reasoning_index = next(i for i, (k, _) in enumerate(actual) if k == "reasoning_content")
                self.assertLess(reasoning_index, tool_index)
                if before == "left<|pin text=\"":
                    self.assertEqual([k for k, _ in actual], ["content", "reasoning_content", "content",
                                                            "tool_calls", "content"])

    def test_mixed_response_marks_are_not_scanned_twice(self):
        proxy, engine, journal = self.start_proxy(lambda body: {
            "role": "assistant", "content": '<|pin id=missing|>', "tool_calls": [
                tool_call(), tool_call("external", {"value": 1}, "external-call")]},
            twin_strip_marks=True)
        status, response, _ = proxy.chat({"model": "test-model", "messages": self.history(),
                                         "max_tokens": 300})
        self.assertEqual(status, 200, response)
        self.assertEqual(len(engine.requests), 1)
        refused = [e for e in journal.mem if e["event"] == "twin_mark_refused"]
        self.assertEqual(len(refused), 1)
        self.assertEqual(response["choices"][0]["message"]["content"], "")


if __name__ == "__main__":
    unittest.main()
