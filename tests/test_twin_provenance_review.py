"""Regression contracts for provenance, immutable placeholders, and stable state."""
from __future__ import annotations

import unittest

from ctxproxy import twin
from ctxproxy.core import rid_for
from tests.test_twin_protocol import history, manager, texts


def tool_ids(messages):
    return [rid_for(i, message) for i, message in enumerate(messages)
            if message.get("role") == "tool"]


def index_fields(prepared):
    return {twin.fields_of(line)["id"]: twin.fields_of(line)
            for line in texts(prepared)[-1].splitlines() if line.startswith("id=")}


class ProvenanceContracts(unittest.TestCase):
    def test_explicit_failed_controls_all_headers_and_prevents_supersession(self):
        messages = history(n=2, path="src/same.py")
        old, failed = tool_ids(messages)
        messages.append({"role": "assistant", "content": "<|failed id=%s|>" % failed})
        mgr, store, _ = manager({"twin_protocol": "v1", "mask_enabled": False})
        self.addCleanup(store.db.close)
        prepared = mgr.prepare({"model": "m", "messages": messages, "max_tokens": 256})
        inline = next(twin.fields_of(text) for text in texts(prepared)
                      if text.startswith("<|mem ") and twin.fields_of(text)["id"] == failed)
        self.assertEqual(inline["prov"], "tool_error")
        self.assertEqual(index_fields(prepared)[failed]["prov"], "tool_error")
        recalled = mgr.recall(prepared.conv, {"id": failed}, max_idx=len(prepared.hs))
        self.assertEqual(twin.fields_of(recalled.splitlines()[0])["prov"], "tool_error")
        self.assertNotIn(old, mgr.twin_supersede(messages))

    def test_late_failure_is_detected_only_by_twin_provenance(self):
        from ctxproxy.core import outcome

        messages = history(n=2, path="src/same.py")
        messages[7]["content"] = "successful-looking output\n" * 50 + "Error: ENOENT\n"
        old, failed = tool_ids(messages)
        # Preserve the historical non-twin receipt heuristic.
        self.assertEqual(outcome("read", messages[7]["content"]), "riuscito")
        messages.append({"role": "assistant", "content": "<|drop id=%s|><|drop id=%s|>" % (old, failed)})
        mgr, store, _ = manager({"twin_protocol": "v1", "mask_enabled": False})
        self.addCleanup(store.db.close)
        prepared = mgr.prepare({"model": "m", "messages": messages, "max_tokens": 256})
        inline = next(twin.fields_of(text) for text in texts(prepared)
                      if text.startswith("<|mem ") and twin.fields_of(text)["id"] == failed)
        self.assertEqual(inline["prov"], "tool_error")
        self.assertEqual(index_fields(prepared)[failed]["prov"], "tool_error")
        recalled = mgr.recall(prepared.conv, {"id": failed}, max_idx=len(prepared.hs))
        self.assertEqual(twin.fields_of(recalled.splitlines()[0])["prov"], "tool_error")
        self.assertNotIn(old, mgr.twin_supersede(messages))


class FrozenPlaceholderContracts(unittest.TestCase):
    def test_repeated_resource_supersession_has_linear_work(self):
        import sys

        mgr, store, _ = manager({"twin_protocol": "v1"})
        self.addCleanup(store.db.close)

        def measured(size):
            messages = history(n=size, path="src/same.py", output="observed\n")
            steps = 0

            def trace(frame, event, arg):
                nonlocal steps
                if frame.f_code is mgr.twin_supersede.__func__.__code__ and event == "line":
                    steps += 1
                return trace

            previous = sys.gettrace()
            try:
                sys.settrace(trace)
                result = mgr.twin_supersede(messages)
            finally:
                sys.settrace(previous)
            return steps, result, tool_ids(messages)

        small, _, _ = measured(128)
        large, links, ids = measured(256)
        self.assertLessEqual(large, small * 2.5)
        self.assertEqual(links, dict(zip(ids, ids[1:])))

    def test_rereads_update_only_the_trailing_index(self):
        messages = history(n=1, path="src/same.py")
        old = tool_ids(messages)[0]
        messages.append({"role": "assistant", "content": "<|drop id=%s|>" % old})
        mgr, store, _ = manager({"twin_protocol": "v1", "mask_enabled": False})
        self.addCleanup(store.db.close)
        first = mgr.prepare({"model": "m", "messages": messages, "max_tokens": 256})
        frozen = next(text for text in texts(first) if text.startswith("<|mem "))
        messages += history(n=2, path="src/same.py")[6:]
        successor = tool_ids(messages)[-1]
        second = mgr.prepare({"model": "m", "messages": messages, "max_tokens": 256})
        current = next(text for text in texts(second) if text.startswith("<|mem "))
        self.assertEqual(current, frozen)
        self.assertNotIn("superseded", twin.fields_of(current))
        self.assertEqual(index_fields(second)[old]["superseded"], successor)
        self.assertEqual(second.messages[:len(first.messages) - 1], first.messages[:-1])


class StableKeywordContracts(unittest.TestCase):
    def test_empty_keyword_choices_are_persisted(self):
        for count, text in ((0, "alpha beta gamma delta"), (4, ""), (4, "!!!")):
            with self.subTest(count=count, text=text):
                mgr, store, _ = manager({"twin_protocol": "v1", "twin_keywords": count})
                self.addCleanup(store.db.close)
                mgr._twin_conv = "keyword-conversation"
                self.assertEqual(mgr.twin_keywords("r000000000001", text), [])
                self.assertEqual(store.twin_keys(mgr._twin_conv, ["r000000000001"]),
                                 {"r000000000001": []})
                restarted, _, _ = manager({"twin_protocol": "v1", "twin_keywords": 5}, store=store)
                restarted._twin_conv = mgr._twin_conv
                self.assertEqual(restarted.twin_keywords("r000000000001", "alpha beta gamma delta"), [])

    def test_existing_keywords_survive_smaller_and_zero_configuration(self):
        messages = history(n=1)
        rid = tool_ids(messages)[0]
        messages.append({"role": "assistant", "content": "<|drop id=%s|>" % rid})
        mgr, store, _ = manager({"twin_protocol": "v1", "mask_enabled": False})
        self.addCleanup(store.db.close)
        first = mgr.prepare({"model": "m", "messages": messages, "max_tokens": 256})
        original = next(text for text in texts(first) if text.startswith("<|mem "))
        self.assertEqual(len(twin.fields_of(original)["key"].split(",")), 4)
        for count in (2, 0, 5):
            with self.subTest(keywords=count):
                restarted, _, _ = manager({"twin_protocol": "v1", "mask_enabled": False,
                                           "twin_keywords": count}, store=store)
                current = restarted.prepare({"model": "m", "messages": messages, "max_tokens": 256})
                self.assertIn(original, texts(current))
                self.assertEqual(index_fields(current)[rid]["key"], twin.fields_of(original)["key"])


class StableStateContracts(unittest.TestCase):
    def test_estimates_keep_numeric_and_copy_behavior(self):
        import copy
        import json

        mgr, store, _ = manager({"twin_protocol": "v1"})
        self.addCleanup(store.db.close)
        mgr.twin = "v1"
        estimate, per = mgr.estimate(history(n=1), None)
        self.assertIsInstance(estimate, int)
        self.assertEqual(json.loads(json.dumps(estimate)), estimate)
        self.assertEqual(estimate, sum(per) + 3)
        copied = copy.deepcopy(estimate)
        self.assertEqual(copied, estimate)
        self.assertEqual(getattr(copied, "stable"), getattr(estimate, "stable"))

    def test_real_budget_inputs_remain_dynamic_after_calibration(self):
        import json

        messages = history(n=1)
        mgr, store, _ = manager({"twin_protocol": "v1", "mask_enabled": False,
                                "twin_budget_bucket": 1})
        self.addCleanup(store.db.close)
        prepared = mgr.prepare({"model": "m", "messages": messages, "max_tokens": 256})
        mgr.tc.calibrate(2000, 6000)

        def state(physical, tools=None):
            estimate = mgr.estimate(physical, tools)[0]
            # The planner and wire continue to see the calibrated integer value.
            self.assertEqual(json.loads(json.dumps({"estimate": estimate}))["estimate"], int(estimate))
            return mgr.twin_state(prepared.conv, messages, prepared.hs, 0, estimate)

        physical = prepared.messages[:-1]
        baseline = state(physical, prepared.tools)
        self.assertNotEqual(state(physical + [{"role": "tool", "tool_call_id": "recall",
                                               "content": "more evidence\n" * 80}], prepared.tools), baseline)
        extra_tools = list(prepared.tools or []) + [{"type": "function", "function": {
            "name": "inspect", "description": "additional schema detail " * 100,
            "parameters": {"type": "object"}}}]
        self.assertNotEqual(state(physical, extra_tools), baseline)
        mgr.cfg.window *= 2
        self.assertNotEqual(state(physical, prepared.tools), baseline)
        explicit_low = mgr.twin_state(prepared.conv, messages, prepared.hs, 0, 1000)
        explicit_high = mgr.twin_state(prepared.conv, messages, prepared.hs, 0, 5000)
        self.assertNotEqual(explicit_low, explicit_high)

    def test_index_and_facts_caps_remain_dynamic_after_calibration(self):
        messages = history(n=2)
        ids = tool_ids(messages)
        messages.append({"role": "assistant", "content": "".join("<|drop id=%s|>" % rid for rid in ids)
                         + "<|fact key=observation value=recorded src=%s|>" % ids[0]})
        mgr, store, _ = manager({"twin_protocol": "v1", "mask_enabled": False})
        self.addCleanup(store.db.close)
        request = {"model": "m", "messages": messages, "max_tokens": 256}
        full = mgr.prepare(request)
        mgr.tc.calibrate(2000, 6000)
        mgr.cfg.twin_index_max_tokens = 0
        mgr.cfg.twin_facts_max_tokens = 0
        limited = mgr.prepare(request)
        self.assertNotEqual(texts(full)[-1], texts(limited)[-1])
        self.assertFalse(index_fields(limited))
        self.assertNotIn("key=observation", texts(limited)[-1])

    def test_calibration_does_not_change_identical_physical_state(self):
        messages = history(n=2)
        ids = tool_ids(messages)
        messages.append({"role": "assistant", "content": "".join("<|drop id=%s|>" % rid for rid in ids)
                         + "<|fact key=observation value=recorded src=%s|>" % ids[0]})
        mgr, store, _ = manager({"twin_protocol": "v1", "mask_enabled": False,
                                "twin_budget_bucket": 1, "twin_index_max_tokens": 50,
                                "twin_facts_max_tokens": 35})
        self.addCleanup(store.db.close)
        request = {"model": "m", "messages": messages, "max_tokens": 256}
        first = mgr.prepare(request)
        first_estimate = mgr.estimate(first.messages[:-1], first.tools)[0]
        mgr.tc.calibrate(2000, 6000)
        self.assertGreater(mgr.tc.scale, 1)
        second = mgr.prepare(request)
        self.assertGreater(mgr.estimate(second.messages[:-1], second.tools)[0], first_estimate)
        self.assertEqual(texts(second)[-1], texts(first)[-1])
        self.assertEqual(second.messages, first.messages)


if __name__ == "__main__":
    unittest.main()
