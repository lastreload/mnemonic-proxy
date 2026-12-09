"""CPU-only regression probes through the public Proxy.chat entry point."""
import copy
import unittest

from ctxproxy import engines, uncertain
from ctxproxy.core import Config, Journal, Store, TokenCounter
from ctxproxy.fake_engine import probs_entries
from ctxproxy.server import Proxy
from tests import test_uncertain_alarm as alarm
from tests.test_uncertain_alarm import CFG, TOOLS, history, ASK, BAD, GOOD, probs_for


def delta(content=None, *, prob=None, end=None, **fields):
    d = dict(fields)
    if content is not None:
        d["content"] = content
    choice = {"index": 0, "delta": d, "finish_reason": end}
    if prob:
        choice["logprobs"] = {"content": probs_entries([prob])}
    return {"choices": [choice]}


def text(value, low=()):
    return [delta(t, prob=(t, p, q)) for t, p, q in probs_for(value, low)]


def call(name):
    args = '{"path":"synthetic.txt","content":"sample"}' if name == "write" else '{"query":"kestrel07 port"}'
    return delta(tool_calls=[{"index": 0, "id": "c", "type": "function",
                              "function": {"name": name, "arguments": args}}])


class MemoryRun:
    def __init__(self, scenario, **over):
        self.bodies = []
        owner = self
        class Engine:
            def chat_stream(self, body):
                owner.bodies.append(copy.deepcopy(body))
                yield from scenario(len(owner.bodies), body)
        self.proxy = Proxy(Config.from_dict({**CFG, "twin_uncertain": "act",
            "twin_uncertain_logprobs": "on", **over}), Engine(), Store(":memory:"),
            Journal(None), TokenCounter())

    def ask(self, messages=None, **extra):
        chunks = []
        status, response, _ = self.proxy.chat({"model": "m", "tools": TOOLS,
            "max_tokens": 300, "messages": messages if messages is not None else history() +
            [{"role": "user", "content": ASK}], **extra}, hint="synthetic", emit=chunks.append)
        return status, response, alarm.TestRegressions.sent(chunks), alarm.TestRegressions.client_calls(chunks)

    def events(self, name):
        return [e for e in self.proxy.journal.mem if e["event"] == name]

    def close(self):
        self.proxy.store.db.close()


class TestOffPathIsUntouched(unittest.TestCase):
    """With the alarm off the proxy must look exactly like the release it is built on.

    Neither of these is a protocol question: they are the released behaviour of a proxy whose owner never
    turned the feature on, and the differential wire proof does not reach them (it captures the chat traffic
    and the persisted state, not the startup summary of the engine nor a vendor extension of the response).
    """

    def engine(self, kind="llama.cpp", **over):
        cfg = Config.from_dict({"window": 32768, "allow_small_window": True, **over})
        journal = Journal(None)
        engines.apply(cfg, engines.Engine(kind, n_ctx=32768, status_kind=None), journal, log=None)
        started = [e for e in journal.mem if e["event"] == "engine"]
        self.assertEqual(len(started), 1)
        return cfg, started[0]

    def test_the_startup_summary_gains_no_field_while_the_alarm_is_off(self):
        for kind in ("llama.cpp", "openai", "strata"):
            with self.subTest(kind=kind):
                cfg, started = self.engine(kind)
                self.assertEqual(cfg.twin_uncertain, "")
                self.assertNotIn("logprobs", started)
                self.assertNotIn("logprobs", engines.Engine(kind).summary())

    def test_a_configured_alarm_changes_nothing_at_startup(self):
        """Third review, security BLOCKER: the capability is decided at the first twin request, not here.

        `{"twin_protocol": "", "twin_uncertain": "act"}` is ordinary configuration with the protocol off:
        the startup summary, `/v1/strata/engine` and `cfg.twin_uncertain` must all look exactly like the
        release the branch is built on. A static gate on `twin_protocol` would not do, because a
        conversation activated earlier stays twin-enabled with an empty `twin_protocol`.
        """
        for kind, mode in (("llama.cpp", "act"), ("openai", "observe"), ("strata", "act")):
            for protocol in ("", "v1"):
                with self.subTest(kind=kind, mode=mode, protocol=protocol):
                    cfg, started = self.engine(kind, twin_protocol=protocol, twin_uncertain=mode,
                                               twin_uncertain_logprobs="on" if kind == "strata" else "auto")
                    self.assertNotIn("logprobs", started)
                    self.assertEqual(cfg.twin_uncertain, mode)   # never mutated behind the owner's back
                    journal = Journal(None)
                    eng = engines.Engine(kind, n_ctx=32768, status_kind=None)
                    engines.apply(cfg, eng, journal, log=None)
                    self.assertEqual(eng.logprobs, "")
                    self.assertEqual([e for e in journal.mem if e["event"] == "twin_uncertain_off"], [])

    def test_a_vendor_extension_of_the_response_is_forwarded_as_before(self):
        extension = {"_twin_probs": {"vendor": "x"}, "_twin_aborted": False, "_twin_held": [1],
                     "_twin_prob_metadata": "y"}
        answer = {"id": "x", "object": "chat.completion", "created": 1, "model": "m",
                  "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                               "finish_reason": "stop"}],
                  "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}}

        class Engine:                      # non-streaming: the shape a vendor extension survives in
            def chat(self, body):
                return {**answer, **extension}

        proxy = Proxy(Config.from_dict({**CFG, "twin_uncertain": ""}), Engine(), Store(":memory:"),
                      Journal(None), TokenCounter())
        try:
            status, response, _ = proxy.chat({"model": "m", "tools": TOOLS, "max_tokens": 300,
                "messages": history() + [{"role": "user", "content": ASK}]}, hint="synthetic")
            self.assertEqual(status, 200)
            self.assertEqual(response["choices"][0]["message"]["content"], "ok")
            for key, value in extension.items():
                self.assertEqual(response.get(key), value, key)
        finally:
            proxy.store.db.close()


class TestWindowAdmission(unittest.TestCase):
    def test_optional_replay_cannot_refuse_a_request_that_fits_without_it(self):
        run = MemoryRun(lambda n, b: text(BAD, ("47213",)) + [delta(end="stop")]
                        if n == 1 else text(GOOD) + [delta(end="stop")], window=32768)
        try:
            status, response, _, _ = run.ask()
            self.assertEqual(status, 200)
            self.assertEqual(len(run.events("twin_uncertain_recall")), 1)
            messages = history() + [{"role": "user", "content": ASK},
                response["choices"][0]["message"], {"role": "user", "content": "x"*108000}]
            status, response, _, _ = run.ask(messages)
            self.assertEqual(status, 200)
            self.assertEqual(response["choices"][0]["finish_reason"], "stop")
        finally:
            run.close()

    def test_an_admitted_recall_survives_the_next_round_guard(self):
        groups = ["quartz19 saffron29 violet15", "aurora52 zephyr49 cobalt28", "autumn23 copper27 summer26"]
        messages = history()
        for k in range(8):
            messages[3 + 4*k]["content"] = "X"*35 + " " + (groups[k//3] + f" row{k} " + "alfa "*5 + "\n")*60
        run = MemoryRun(lambda n, b: text(" ".join(groups) + " 42", ("42",)) + [delta(end="stop")]
                        if n == 1 else text("OK") + [delta(end="stop")],
                        window=6200, reserve=64, window_margin=700, twin_uncertain_k=8,
                        twin_uncertain_terms=12, twin_uncertain_max_tokens=6000)
        try:
            status, _, _, _ = run.ask(messages + [{"role": "user", "content": "tell me"}])
            self.assertEqual(status, 200)
            self.assertEqual(len(run.events("twin_uncertain_recall")), 1)
            self.assertEqual(len(run.bodies), 2)
            self.assertTrue(any(str(m.get("content", "")).startswith(uncertain.HEADS)
                                for m in run.bodies[1]["messages"]))
        finally:
            run.close()


class TestHeldFinalPublication(unittest.TestCase):
    def test_a_dropped_internal_call_does_not_discard_the_final_text(self):
        run = MemoryRun(lambda n, b: text("Port 42." if n == 1 else "Port 80.") +
                        [call("recall"), delta(end="tool_calls")],
                        window_guard=False, max_recall_rounds=0)
        try:
            status, response, sent, _ = run.ask()
            self.assertEqual(status, 200)
            self.assertEqual(sent, response["choices"][0]["message"]["content"])
            self.assertEqual(sent, "Port 80.")
        finally:
            run.close()

    def test_a_guarded_call_flushes_the_literal_unterminated_marker_tail(self):
        run = MemoryRun(lambda n, b: [delta("A<|pi"), call("write"), delta(end="tool_calls")],
                        twin_strip_marks=True)
        try:
            status, response, sent, _ = run.ask(tools=TOOLS + [{"type": "function", "function":
                {"name": "write", "parameters": {"type": "object"}}}])
            self.assertEqual(status, 200)
            self.assertEqual(sent, response["choices"][0]["message"]["content"])
            self.assertEqual(sent, "A<|pi")
        finally:
            run.close()


class TestStreamIntegrity(unittest.TestCase):
    def test_abort_is_disabled_before_entering_the_last_available_round(self):
        def scenario(n, body):
            value = str(42000 + n)
            return text(f"kestrel{n:02} amber{n:04} {value}", (value,)) + [delta(end="stop")]
        run = MemoryRun(scenario, window_guard=False, max_recall_rounds=0,
                        twin_uncertain_max_recalls=3, twin_uncertain_abort=True)
        try:
            status, response, sent, _ = run.ask(tools=[])
            self.assertEqual(status, 200)
            self.assertEqual(response["choices"][0]["finish_reason"], "stop")
            self.assertEqual(len(run.bodies), 3)
            self.assertEqual(len(run.events("twin_uncertain_recall")), 2)
            self.assertTrue(sent)
        finally:
            run.close()

    def test_abort_cannot_erase_a_later_client_call(self):
        def scenario(n, body):
            injected = any(str(m.get("content", "")).startswith(uncertain.HEADS)
                           for m in body["messages"])
            if injected:
                return text(GOOD) + [delta(end="stop")]
            return text(BAD, ("47213",)) + [call("write"), delta(end="tool_calls")]
        run = MemoryRun(scenario, twin_uncertain_abort=True)
        try:
            status, response, _, calls = run.ask(tools=TOOLS + [{"type": "function", "function":
                {"name": "write", "parameters": {"type": "object"}}}])
            self.assertEqual(status, 200)
            self.assertEqual([c["function"]["name"] for c in calls], ["write"])
            self.assertEqual(len(run.bodies), 1)
            self.assertEqual(run.events("twin_uncertain_recall"), [])
        finally:
            run.close()

    def test_missing_probabilities_do_not_turn_truncated_retries_into_success(self):
        run = MemoryRun(lambda n, b: [delta("halfway"), {"error": {"message": "EOF"}}])
        try:
            status, _, sent, _ = run.ask()
            self.assertEqual(status, 502)
            self.assertEqual(sent, "")
            self.assertLessEqual(len(run.bodies), 2)
        finally:
            run.close()

    def test_truncated_guarded_call_is_never_delivered_or_retried_as_complete(self):
        run = MemoryRun(lambda n, b: [delta("halfway"), call("write")])
        try:
            status, _, sent, calls = run.ask(tools=TOOLS + [{"type": "function", "function":
                {"name": "write", "parameters": {"type": "object"}}}])
            self.assertEqual(status, 502)
            self.assertEqual(sent, "")
            self.assertEqual(calls, [])
        finally:
            run.close()
