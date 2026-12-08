# Author: Maurizio Verde — LastReload
"""Counterexamples retained from the restricted fourth review."""
import unittest

from ctxproxy import render
from ctxproxy.core import rid_for
from tests.test_twin_loop3 import TwinLoop3, history, tool_call
from tests.test_twin_protocol import manager, history as long_history


class TestExplicitFailure(unittest.TestCase):
    def test_whitespace_error_read_cannot_supersede_a_success(self):
        from ctxproxy.api_anthropic import to_chat_request
        def tool(i, body, failed):
            return [{"role": "assistant", "content": [{"type": "tool_use", "id": str(i),
                     "name": "read", "input": {"path": "service.txt"}}]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": str(i),
                     "is_error": failed, "content": body}]}]
        h = [{"role": "user", "content": "Read again"}] + tool(1, "port 4201", False) + tool(
            2, "  error reading service.txt", True)
        req = to_chat_request({"model": "m", "messages": h, "max_tokens": 256})
        first, second = [rid_for(i, req["messages"][i]) for i in (2, 4)]
        h += [{"role": "assistant", "content": [{"type": "text", "text":
               '<|drop id=%s|><|drop id=%s|>' % (first, second)}]},
              {"role": "user", "content": "Compare the reads"}]
        m, st, _ = manager({"twin_protocol": "v1", "mask_enabled": False})
        self.addCleanup(st.db.close)
        p = m.prepare(to_chat_request({"model": "m", "messages": h, "max_tokens": 256}))
        state = p.messages[-1]["content"]
        self.assertIn("id=%s kind=tool" % second, state)
        line = next(l for l in state.splitlines() if l.startswith("id=" + second))
        self.assertIn("prov=tool_error", line)
        self.assertNotIn("superseded=" + second, state)


class TestRepairReasoning(TwinLoop3):
    def test_repair_keeps_active_and_recall_reasoning_under_false_preserve(self):
        h = history()
        h += [{"role": "assistant", "content": "", "reasoning_content": "live-workbook-clue",
               "tool_calls": [tool_call("read", {"path": "x"}, "active")]},
              {"role": "tool", "tool_call_id": "active", "content": "ok"}]
        h[4] = {**h[4], "reasoning_content": "stale-workbook-clue"}
        replies = iter([
            {"role": "assistant", "content": "", "reasoning_content": "round-recall-clue",
             "tool_calls": [tool_call()]},
            {"role": "assistant", "content": "obser"},
            {"role": "assistant", "content": "observed"}])
        proxy, engine, _ = self.start(lambda b: next(replies), truncation_guard=True)
        status, response, _ = proxy.chat({"model": "m", "messages": h, "max_tokens": 300,
                                         "chat_template_kwargs": {"preserve_thinking": False}})
        self.assertEqual(status, 200, response)
        self.assertEqual(response["choices"][0]["message"]["content"], "observed")
        self.assertEqual(len(engine.requests), 3)
        request = engine.requests[-1]
        prompt = render.render(request["messages"], request.get("tools"), request["chat_template_kwargs"])
        self.assertIn("live-workbook-clue", prompt)
        self.assertIn("round-recall-clue", prompt)
        self.assertNotIn("stale-workbook-clue", prompt)
        self.assertFalse(any(m.get("_twin_state") for m in request["messages"]))


class TestOrdinaryMaskScope(unittest.TestCase):
    def test_on_mode_masks_do_not_cross_conversations_with_identical_histories(self):
        h = long_history(n=6)
        opts = {"twin_protocol": "v1", "mask_enabled": True, "mask_trigger": 1000,
                "mask_target": 500, "min_batch_tokens": 1, "keep_recent_tokens": 100,
                "min_age_turns": 0, "min_mask_tokens": 50}
        a, st, _ = manager(opts)
        self.addCleanup(st.db.close)
        pa = a.prepare({"messages": h, "max_tokens": 256}, hint="mask-A")
        self.assertGreater(pa.masked, 0)
        b, _, _ = manager({**opts, "mask_enabled": False}, store=st)
        pb = b.prepare({"messages": h, "max_tokens": 256}, hint="mask-B")
        self.assertTrue(pb.twin)
        self.assertEqual(pb.masked, 0)
        self.assertFalse(any("<|mem " in (m.get("content") or "") for m in pb.messages))
        # B can also create its own masks, without reusing or overwriting A's keys.
        b.cfg.mask_enabled = True
        pb = b.prepare({"messages": h, "max_tokens": 256}, hint="mask-B")
        self.assertGreater(pb.masked, 0)
        owners = dict(st.db.execute("SELECT conv, count(*) FROM masks GROUP BY conv"))
        self.assertGreater(owners[pa.conv], 0)
        self.assertGreater(owners[pb.conv], 0)


class TestEmergencyMaskPlanning(TwinLoop3):
    def test_tail_triggers_current_tool_masking_at_2621(self):
        h = long_history(n=1)
        rid = rid_for(3, h[3])
        h += [{"role": "assistant", "content": '<|fact key=k value=' + 'x' * 1800 + ' src=' + rid + '|>',
               "tool_calls": [{"id": "next", "type": "function", "function": {"name": "read", "arguments": "{}"}}]},
              {"role": "tool", "tool_call_id": "next", "content": "other " * 600}]
        for window in (2620, 2621):
            with self.subTest(window=window):
                proxy, engine, _ = self.start(lambda b: {"role": "assistant", "content": "done"},
                    window=window, allow_small_window=True, mask_enabled=True, mask_trigger=99999,
                    segments_enabled=False, reserve=100, default_response=32, response_floor=32,
                    mask_target=600, keep_recent_tokens=400, min_mask_tokens=50,
                    min_batch_tokens=100, min_age_turns=1)
                status, response, _ = proxy.chat({"model": "m", "messages": h, "max_tokens": 32})
                self.assertEqual(status, 200, response)
                self.assertTrue(engine.requests)
                request = engine.requests[-1]
                estimate, _ = proxy.mgr.estimate(request["messages"], request.get("tools"))
                self.assertLessEqual(estimate + request["max_tokens"] + 108, window)


class TestDeliveredPinIdentity(TwinLoop3):
    def test_mixed_recall_reply_does_not_resurrect_an_edited_pin(self):
        h = history()
        replies = iter([
            {"role": "assistant", "content": '<|pin text="original note"|>', "tool_calls": [
                tool_call("recall", {"id": rid_for(3, h[3])}),
                tool_call("read", {"path": "local-file"}, "ext")]},
            {"role": "assistant", "content": "done"}])
        proxy, _, _ = self.start(lambda b: next(replies))
        status, response, _ = proxy.chat({"messages": h, "max_tokens": 200}, hint="mixed-pin")
        self.assertEqual(status, 200, response)
        conv = response["strata_context"]["conversation_id"]
        pins = proxy.store.pins(conv)
        self.assertEqual(len(pins), 1)
        proxy.store.update_pin(pins[0][0], text="edited note", conv=conv)
        replay = h + [response["choices"][0]["message"],
                      {"role": "tool", "tool_call_id": "ext", "content": "ok"}]
        status, response, _ = proxy.chat({"messages": replay, "max_tokens": 200}, hint="mixed-pin")
        self.assertEqual(status, 200, response)
        self.assertEqual([p[2] for p in proxy.store.pins(conv)], ["edited note"])
