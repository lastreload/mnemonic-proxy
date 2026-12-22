"""OpenClaw-shaped agent replay against the real proxy and a localhost fake llama engine.

No OpenClaw binary, model, tokenizer data, external network, or executed client tools.
Run: python3 -m unittest -v tests.test_openclaw_integration
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ctxproxy.core import (  # noqa: E402
    RECEIPT_OPEN, RECALL_NAME, Config, Journal, Store, TokenCounter, is_notes_request,
)
from ctxproxy.fake_engine import FakeEngine  # noqa: E402
from ctxproxy.server import Proxy  # noqa: E402
from ctxproxy.upstream import Upstream  # noqa: E402


def tool(name, **properties):
    return {"type": "function", "function": {
        "name": name, "description": "%s a workspace file or command" % name,
        "parameters": {"type": "object", "properties": {
            key: {"type": "string"} for key in properties}, "required": list(properties)},
    }}


# OpenClaw's names and argument spelling, not the bash-only test_proxy catalog.
TOOLS = [tool("read", path=True), tool("write", path=True, content=True),
         tool("edit", path=True, oldText=True, newText=True), tool("exec", command=True)]
SEED = "VX-5904: catalog entry is ready for inspection."
ANSWER = "Catalog inspected and the requested changes verified."


def assistant_call(cid, name, **args):
    return {"role": "assistant", "content": "", "reasoning_content": "Check the catalog evidence first.",
            "tool_calls": [{"id": cid, "type": "function", "function": {
                "name": name, "arguments": json.dumps(args)}}]}


class TestOpenClawIntegration(unittest.TestCase):
    WINDOW = 20000

    def setUp(self):
        # Scope the small-window opt-in; do not change discovery's environment for other tests.
        env = patch.dict(os.environ, {"MNEMONIC_PROXY_ALLOW_SMALL_WINDOW": "1"})
        env.start()
        self.addCleanup(env.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.jpath = os.path.join(tmp.name, "journal.jsonl")
        self.eng = FakeEngine(self.policy, flavor="llama", n_ctx=self.WINDOW)
        self.eng.strict_window = True
        self.addCleanup(self.eng.stop)
        url = self.eng.start()
        cfg = Config.from_dict({
            "window": self.WINDOW, "mask_trigger": self.WINDOW // 2, "mask_target": 5000,
            "keep_recent_tokens": 128, "min_mask_tokens": 200, "min_batch_tokens": 1000,
            "min_age_turns": 2, "reserve": 1250, "default_response": 2048,
            "response_floor": 2048, "tail_max": 3000, "notes_max_tokens": 512,
            "recall_max_tokens": 14000, "recall_max_chars": 60000,
            "max_recall_rounds": 4, "prompt_language": "en",
        })
        store = Store(os.path.join(tmp.name, "archive.sqlite"))
        self.addCleanup(store.db.close)
        self.proxy = Proxy(cfg, Upstream(url), store, Journal(self.jpath), TokenCounter(3.5))
        # The fake engine enforces the same deterministic, tokenizer-free physical count
        # as the guard, including the tool definitions (as in the Session harness).
        self.eng.counter = self.proxy.wguard.count_body
        self.emitted = []
        self.scripted_calls = []

    def policy(self, body):
        last = body["messages"][-1]
        text = str(last.get("content") or "")
        if is_notes_request(text):
            return {"role": "assistant", "content": "Catalog changes verified; finish the audit."}
        cid = last.get("tool_call_id")
        if last.get("role") == "user" and text == "Inspect the archived catalog, then update it.":
            reply = assistant_call("recall_query", RECALL_NAME, query="VX-5904")
        elif cid == "recall_query":
            reply = assistant_call("recall_path", RECALL_NAME, path="catalog.json")
        elif cid == "recall_path":
            reply = assistant_call("call_2", "read", path="catalog.json")
        elif cid == "call_2":
            reply = assistant_call("call_3", "write", path="rec-41.json", content='{"checked": false}')
        elif cid == "call_3":
            reply = assistant_call("call_4", "edit", path="rec-41.json", oldText="false", newText="true")
        elif cid == "call_4":
            reply = assistant_call("call_5", "exec", command="validate rec-41.json")
        elif last.get("role") == "user" and text == "Recover the original catalog output.":
            receipt = next((str(m.get("content") or "") for m in body["messages"]
                            if m.get("role") == "tool" and m.get("tool_call_id") == "call_2"), "")
            match = re.search(r"\bid=(r[0-9a-f]{12})\b", receipt)
            # Missing masking must fail as an assertion on the calling thread, not
            # an exception hidden in an HTTP handler thread.
            reply = assistant_call("recall_original", RECALL_NAME,
                                   id=match.group(1) if match else "missing-receipt")
        else:
            reply = {"role": "assistant", "content": ANSWER}
        self.scripted_calls.extend(reply.get("tool_calls") or [])
        return reply

    def send(self, history, stream=False):
        start = len(self.eng.requests)
        emitted = []
        status, response, _headers = self.proxy.chat({
            "model": "fake-agent", "messages": list(history), "tools": TOOLS,
            "max_tokens": 2048, "stream": stream,
        }, emit=emitted.append if stream else None)
        self.assertEqual(status, 200, response)
        self.emitted.extend(chunk for chunk in emitted if chunk is not None)
        return response, self.eng.requests[start:]

    def events(self, name):
        with open(self.jpath, encoding="utf-8") as journal:
            events = [json.loads(line) for line in journal if line.strip()]
        return [event for event in events if event["event"] == name]

    def assert_answer(self, response):
        choice = response["choices"][0]
        self.assertEqual(choice["finish_reason"], "stop")
        message = choice["message"]
        self.assertEqual(message["role"], "assistant")
        self.assertTrue(str(message.get("content") or "").strip(), "empty final answer")
        self.assertFalse(message.get("tool_calls"), "internal recall leaked into the final answer")

    def assert_recall_followed_by_result(self, requests, cid, expected, next_index):
        positions = [i for i, body in enumerate(requests) if any(
            call.get("id") == cid for message in body["messages"]
            for call in message.get("tool_calls") or [])]
        self.assertTrue(positions, "recall call %s absent from the continuation request" % cid)
        # FakeEngine records incoming requests, not outgoing replies: the FIRST
        # request containing the call is the immediately following engine round.
        self.assertEqual(positions[0], next_index, "recall result must arrive in the NEXT engine request")
        following = requests[next_index]
        result = [message for message in following["messages"]
                  if message.get("role") == "tool" and message.get("tool_call_id") == cid]
        self.assertEqual(len(result), 1, "recall must retain its tool_call_id")
        self.assertIn(expected, result[0]["content"])
        return result[0]["content"]

    def test_max_completion_tokens_passes_through(self):
        """OpenAI's newer field: some clients send max_completion_tokens instead of max_tokens."""
        status, response, _ = self.proxy.chat({
            "model": "fake-agent",
            "messages": [{"role": "system", "content": "You are OpenClaw, a coding assistant."},
                         {"role": "user", "content": "Say ok."}],
            "tools": TOOLS,
            "max_completion_tokens": 2048,
        })
        self.assertEqual(status, 200, response)
        self.assertTrue(str(response["choices"][0]["message"].get("content") or "").strip())
        body = self.eng.requests[-1]
        self.assertEqual(body.get("max_completion_tokens"), 2048,
                         "the engine must receive the field the client sent")
        # The proxy normalizes the newer field to the engine's max_tokens, with the same budget.
        self.assertEqual(body.get("max_tokens"), 2048,
                         "the proxy must keep the same budget in max_tokens")

    def test_agent_recall_masking_and_segment_switch(self):
        history = [
            {"role": "system", "content": "You are OpenClaw, a coding assistant. Use the supplied tools."},
            {"role": "user", "content": "Inspect catalog.json."},
            assistant_call("call_1", "read", path="catalog.json"),
            {"role": "tool", "tool_call_id": "call_1", "content": SEED},
            {"role": "assistant", "content": "The catalog is available."},
            {"role": "user", "content": "Inspect the archived catalog, then update it."},
        ]
        response, first_rounds = self.send(history, stream=True)
        self.assertEqual({t["function"]["name"] for t in first_rounds[0]["tools"]},
                         {"read", "write", "edit", "exec", RECALL_NAME})
        self.assertNotIn(RECALL_NAME, {t["function"]["name"] for t in TOOLS})
        self.assertTrue(first_rounds[0].get("stream"), "exercise the real streaming upstream path")
        self.assertEqual(len(first_rounds), 3, "query, path, then a client-owned read call")
        self.assert_recall_followed_by_result(first_rounds, "recall_query", SEED, 1)
        self.assert_recall_followed_by_result(first_rounds, "recall_path", "catalog.json", 2)
        recalls = self.events("recall")
        self.assertEqual([json.loads(event["args"]) for event in recalls],
                         [{"query": "VX-5904"}, {"path": "catalog.json"}])
        self.assertTrue(all(event["results"] for event in recalls), "recall events must contain actual hits")

        original = "".join("catalog row %04d: item verified; value unchanged.\n" % i for i in range(950))
        self.assertGreater(self.proxy.tc.count(original), self.proxy.cfg.mask_trigger,
                           "fixture must individually exceed the masking threshold")
        results = [("read", original), ("write", "Successfully wrote rec-41.json"),
                   ("edit", "Successfully edited rec-41.json"), ("exec", "Validation passed; exit code 0")]
        for name, result in results:
            choice = response["choices"][0]
            self.assertEqual(choice["finish_reason"], "tool_calls")
            message = choice["message"]
            self.assertEqual([call["function"]["name"] for call in message["tool_calls"]], [name])
            cid = message["tool_calls"][0]["id"]
            history.extend([message, {"role": "tool", "tool_call_id": cid, "content": result}])
            response, _ = self.send(history)
        self.assert_answer(response)
        history.append(response["choices"][0]["message"])

        seen = [(i, message["content"]) for i, body in enumerate(self.eng.requests)
                for message in body["messages"]
                if message.get("role") == "tool" and message.get("tool_call_id") == "call_2"]
        originals = [i for i, text in seen if text == original]
        receipts = [(i, text) for i, text in seen if RECEIPT_OPEN in text]
        self.assertTrue(originals, "the engine must first see the unmasked tool output")
        self.assertTrue(receipts, "large read output never became an archive receipt")
        self.assertGreater(receipts[0][0], originals[0], "masking must replace an earlier visible output")
        self.assertNotIn(original, receipts[0][1])
        rid = re.search(r"\bid=(r[0-9a-f]{12})\b", receipts[0][1])
        self.assertIsNotNone(rid, "receipt must carry a usable archive id")
        rid = rid.group(1)
        masks = self.events("mask")
        self.assertTrue(any(rid in event.get("ids", []) and event.get("tokens_saved", 0) > 0
                            for event in masks), "journal mask event must identify the replaced output")

        history.append({"role": "user", "content": "Recover the original catalog output."})
        response, recovery_rounds = self.send(history, stream=True)
        self.assert_answer(response)
        self.assertEqual(len(recovery_rounds), 2, "one internal id recall followed by the answer")
        self.assert_recall_followed_by_result(recovery_rounds, "recall_original", original, 1)
        recall = self.events("recall")[-1]
        self.assertEqual(json.loads(recall["args"]), {"id": rid})
        self.assertEqual(recall["outcome"], "content")
        self.assertTrue(any(hit.get("rid") == rid and hit.get("chars") == len(original)
                            for hit in recall["results"]), "journal must certify the complete recovered page")
        history.append(response["choices"][0]["message"])

        # Completed, non-tool audit exchanges cannot be solved merely by masking
        # tool results. The bounded replay forces a genuine segment handoff.
        for i in range(10):
            history.extend([
                {"role": "user", "content": "Review catalog audit batch %d." % i},
                {"role": "assistant", "content": ("Catalog audit: entries checked and consistent.\n" * 220)},
            ])
        history.append({"role": "user", "content": "Finish the catalog audit."})
        self.assertGreater(self.proxy.wguard.count_body({"messages": history, "tools": TOOLS}), self.WINDOW,
                           "the replay must really exceed the physical window")
        event_start = len(self.events("switch"))
        response, segment_rounds = self.send(history)
        self.assert_answer(response)
        switches = self.events("switch")[event_start:]
        self.assertTrue(switches, "expected the actual 'switch' journal event after overflowing history")
        switch = switches[-1]
        freeze = self.events("freeze")[-1]
        self.assertGreater(switch["seg"], freeze["seg"], "handoff must advance the segment id")
        self.assertGreater(switch["cut_index"], 0)
        self.assertEqual(switch["cut_index"], freeze["cut_index"])
        self.assertIn(switch["cut_kind"], ("user", "group", "group-min"))
        self.assertTrue(self.events("notes"), "segment switch must generate handoff notes")
        self.assertIn("[strata-context: segment %d]" % switch["seg"],
                      json.dumps(segment_rounds[-1]["messages"]))
        self.assertEqual({event["conv"] for event in self.events("request")}, {switch["conv"]},
                         "all phases must remain in the same conversation")

        self.assertTrue(self.emitted, "streaming must publish client chunks")
        streamed_calls = [call for chunk in self.emitted for choice in chunk.get("choices", [])
                          for call in (choice.get("delta") or {}).get("tool_calls") or []]
        self.assertNotIn(RECALL_NAME, [call.get("function", {}).get("name") for call in streamed_calls],
                         "internal recall calls must not escape through streaming deltas")
        self.assertEqual([call["function"]["name"] for call in self.scripted_calls],
                         [RECALL_NAME, RECALL_NAME, "read", "write", "edit", "exec", RECALL_NAME])
        self.assertEqual(self.eng.violations, [], "fake engine rejected an over-window request")
        self.assertEqual(self.eng.checked, len(self.eng.requests), "every engine request must enforce the window")
        self.assertEqual(self.proxy.wguard.violations, 0)
        for i, body in enumerate(self.eng.requests):
            with self.subTest(engine_request=i):
                self.assertGreater(body["max_tokens"], 0)
                self.assertLessEqual(self.eng.counter(body) + body["max_tokens"], self.eng.n_ctx)
                calls = [call["id"] for message in body["messages"]
                         for call in message.get("tool_calls") or []]
                results = [message["tool_call_id"] for message in body["messages"] if message.get("role") == "tool"]
                self.assertCountEqual(calls, results, "masking/segmentation must preserve tool/result pairs")


if __name__ == "__main__":
    unittest.main()
