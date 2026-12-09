# Author: Maurizio Verde — LastReload
"""Counterexamples of the SECOND review of the uncertainty alarm, each one re-executed as a test.

One class per finding, named after it. Every test here was RED on the published head `c455e9b` and is GREEN
on the repaired one: that is the only evidence this project accepts for "the point is closed". Only CPU,
only the fake engine, scripted token probabilities.

    python3 -m unittest -v tests.test_uncertain_review2
"""
from __future__ import annotations

import json
import os
import sys
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ctxproxy import uncertain                                              # noqa: E402
from ctxproxy.core import rid_for, tid_for                                  # noqa: E402
from tests.test_uncertain_alarm import (ASK, BAD, CFG, GOOD, INVENTED, TOOLS,  # noqa: E402
                                        Run, history, probs_for, service_block, two_stage)


# ---------------------------------------------------------------- functional BLOCKER: stream + tools
class TestLlamaStreamWithToolsIsNotProbed(unittest.TestCase):
    """llama.cpp refuses `logprobs` when `stream` is true and the tools array is not empty.

    The proxy always adds its own `recall` tool, so asking anyway cost one refused round per streaming
    request AND turned the alarm off for the whole process: the non-streaming requests the engine does
    support stopped asking too.
    """

    maxDiff = None

    def test_the_streaming_request_does_not_carry_the_fields_and_is_not_refused(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act"}, flavor="llama")
        try:
            self.assertEqual(run.proxy.engine.kind, "llama.cpp")
            chunks: list = []
            st, r, _ = run.ask(emit=lambda c: chunks.append(c))
            self.assertEqual(st, 200)
            # the engine was never sent the combination it documents as refused
            for req in run.eng.requests:
                if req.get("stream") and (req.get("tools") or []):
                    self.assertNotIn("logprobs", req)
                    self.assertNotIn("top_logprobs", req)
            self.assertEqual(run.eng.probs_asked_stream, 0)
            # and the restriction is said once, without turning the feature off
            skip = run.events("twin_uncertain_shape_skip")
            self.assertEqual(len(skip), 1, skip)
            self.assertEqual(skip[0]["engine"], "llama.cpp")
            self.assertEqual(run.events("twin_uncertain_off"), [])
            self.assertEqual(r["choices"][0]["message"]["content"], BAD)
        finally:
            run.close()

    def test_a_non_streaming_request_on_the_same_proxy_keeps_asking(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act"}, flavor="llama")
        try:
            run.ask(emit=lambda c: None)                       # the streaming request is not probed
            before = len(run.eng.requests)
            st, _, _ = run.ask(question="and again?")           # the same proxy, without streaming
            self.assertEqual(st, 200)
            asked = [r for r in run.eng.requests[before:] if r.get("logprobs") is True]
            self.assertTrue(asked, "the non-streaming request stopped asking for the probabilities")
            self.assertFalse(asked[0].get("stream"))
        finally:
            run.close()

    def test_a_streaming_request_without_tools_is_still_probed(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "observe",
                                                          "inject_recall": False}, flavor="llama")
        try:
            st, _, _ = run.ask(emit=lambda c: None, tools=[])
            self.assertEqual(st, 200)
            streamed = [r for r in run.eng.requests if r.get("stream")]
            self.assertTrue(streamed)
            if not (streamed[0].get("tools") or []):
                self.assertIs(streamed[0].get("logprobs"), True)
        finally:
            run.close()

    def test_the_pure_gate_is_about_the_combination_not_the_engine(self):
        self.assertFalse(uncertain.shape_ok("llama.cpp", True, True))
        self.assertTrue(uncertain.shape_ok("llama.cpp", True, False))
        self.assertTrue(uncertain.shape_ok("llama.cpp", False, True))
        self.assertTrue(uncertain.shape_ok("openai", True, True))


# ---------------------------------------------------------------- functional HIGH: rare terms, empty conv
def df_history(n: int = 8) -> list:
    """`alpha beta` in many archived blocks, `omega zebra` in exactly one.

    Document frequency is the only thing that can tell the two apart: alphabetically `alpha` and `beta`
    come FIRST, so a search that asks the archive for the frequencies of the empty conversation (every
    frequency zero) ranks exactly the wrong terms first.
    """
    h = [{"role": "system", "content": "you are a coding agent"},
         {"role": "user", "content": "inspect the services"}]
    for k in range(n):
        common = ("alpha=on beta=on service=payments row=%02d journal=wal\n" % k) * 40
        h += [{"role": "assistant", "content": "", "tool_calls": [
                  {"id": "c%d" % k, "type": "function",
                   "function": {"name": "read", "arguments": json.dumps({"path": "svc/%02d.yaml" % k})}}]},
              {"role": "tool", "tool_call_id": "c%d" % k, "content": common},
              {"role": "assistant", "content": "read %d" % k},
              {"role": "user", "content": "go on %d" % k}]
    rare = ("alpha=on beta=on omega=true zebra=nine port=47007 kestrel07\n") * 40
    h += [{"role": "assistant", "content": "", "tool_calls": [
              {"id": "cz", "type": "function",
               "function": {"name": "read", "arguments": json.dumps({"path": "svc/zz.yaml"})}}]},
          {"role": "tool", "tool_call_id": "cz", "content": rare},
          {"role": "assistant", "content": "read zz"},
          {"role": "user", "content": "go on zz"}]
    return h


class TestRareTermsUseThisConversation(unittest.TestCase):
    """`uncertain_df` asked `term_docs` with the DEFAULT empty conversation: `a.conv=''` matches nothing.

    Every frequency came back zero, the "rarest first" ranking degenerated into alphabetical order, and
    the query went out with the common terms instead of the discriminating ones.
    """

    maxDiff = None

    ANSWER = "alpha beta omega zebra " + INVENTED

    def test_the_selected_terms_are_the_rare_ones_of_this_conversation(self):
        run = Run(two_stage(self.ANSWER, GOOD, low=(INVENTED,)),
                  {"twin_uncertain": "observe", "twin_uncertain_terms": 3})
        try:
            st, _, _ = run.ask(over_history=df_history(), question="which port?")
            self.assertEqual(st, 200)
            ev = run.events("twin_uncertain_spans")
            self.assertTrue(ev, "no span was observed")
            terms = ev[0]["spans"][0]["terms"]
            self.assertEqual(terms[0], INVENTED)                    # the span's own value always first
            self.assertEqual(sorted(terms[1:]), ["omega", "zebra"],
                             "the query used the common terms: the frequencies came from the empty "
                             "conversation (%r)" % (terms,))
        finally:
            run.close()

    def test_the_frequencies_are_counted_in_the_conversation_that_is_asked(self):
        run = Run(two_stage(self.ANSWER, GOOD, low=(INVENTED,)), {"twin_uncertain": "observe"})
        try:
            self.assertEqual(run.ask(over_history=df_history(), question="which port?")[0], 200)
            conv = run.events("twin_uncertain_spans")[0]["conv"]
            df = run.proxy.mgr.uncertain_df(["alpha omega"], conv)
            self.assertGreater(df("alpha"), df("omega"), "alpha is in many blocks, omega in one")
            self.assertGreater(df("omega"), 0, "the conversation's own blocks were not counted")
            # and the empty conversation is still what it has always been: no documents at all
            self.assertEqual(run.proxy.mgr.uncertain_df(["alpha omega"], "")("alpha"), 0)
        finally:
            run.close()


# ---------------------------------------------------------------- functional HIGH: failed provenance
class TestFailedObservationKeepsItsProvenance(unittest.TestCase):
    """A block carrying an accepted v1 `failed` mark was given `prov=tool_verified` by the alarm.

    The explicit v1 recall calls the same block `tool_error`. Two different provenances for one block, and
    the one the alarm injects is the one that tells the model to trust it.
    """

    maxDiff = None

    def test_the_alarm_header_says_tool_error_like_the_v1_recall(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)),
                  {"twin_uncertain": "act", "twin_uncertain_min_score": 0.0})
        try:
            h = history(10)
            # the v1 `failed` mark of the block that holds the true port, exactly as the model's own
            # `<|failed id=…|>` would have recorded it
            idx = next(i for i, m in enumerate(h)
                       if m.get("role") == "tool" and "kestrel07" in (m.get("content") or ""))
            rid = rid_for(idx, h[idx])
            st0, _, _ = run.ask(over_history=h)                 # first turn: conversation and archive exist
            self.assertEqual(st0, 200)
            conv = run.proxy.mgr.store.find_conv(
                run.proxy.mgr.store.db.execute("SELECT h FROM chains LIMIT 1").fetchone())[0] \
                if False else run.events("twin_uncertain_spans")[0]["conv"]
            run.proxy.store.twin_add_mark(conv, rid, "failed", idx)
            run.eng.requests.clear()
            st, _, _ = run.ask(over_history=h, question="say the port again: " + ASK)
            self.assertEqual(st, 200)
            injected = [Run.flat(p) for p in run.prompts()
                        if uncertain.HEAD_EN in Run.flat(p)]
            self.assertTrue(injected, "the alarm did not intervene, the counterexample cannot be read")
            head = [line for line in injected[-1].splitlines() if rid in line]
            self.assertTrue(head, "the injected block does not carry the marked id")
            self.assertIn("prov=tool_error", "\n".join(head))
            self.assertNotIn("prov=tool_verified", "\n".join(head))
        finally:
            run.close()


# ---------------------------------------------------------------- functional HIGH: split UTF-8
def wire_split_emoji(low_token: str = " 42") -> list:
    """The two records a real engine emits for one emoji, plus a low-confidence number after them.

    The display strings are the escaped placeholders of OpenAI's own split-token example: they do NOT
    concatenate to the answer. The `bytes` do.
    """
    def rec(token, data, logprob, top=None):
        out = {"token": token, "logprob": logprob, "bytes": list(data),
               "top_logprobs": [{"token": token, "logprob": logprob, "bytes": list(data)}]}
        if top is not None:
            out["top_logprobs"].append({"token": "x", "logprob": top, "bytes": [120]})
        return {"raw": out}

    import math
    return [rec("\\xf0\\x9f\\x92", (240, 159, 146), math.log(0.99)),
            rec("\\x99", (153,), math.log(0.99)),
            rec(low_token, tuple(low_token.encode("utf-8")), math.log(0.22), math.log(0.20))]


class TestSplitUtf8KeepsTheAnswerAligned(unittest.TestCase):
    """`read_probs()` threw the `bytes` away, so one validly split character cost the WHOLE answer its
    positions: `align()` failed for every token and even a plain ASCII number got `(-1, -1)`."""

    maxDiff = None

    def test_the_number_after_an_emoji_is_still_located(self):
        from ctxproxy.fake_engine import probs_entries
        entries = probs_entries(wire_split_emoji())
        toks = uncertain.read_probs({"choices": [{"logprobs": {"content": entries}}]})
        self.assertEqual(len(toks), 3)
        offs, exact = uncertain.align(toks, "\U0001f499 42")
        self.assertEqual(offs[2], (1, 4), "the number lost its position because of the split emoji")
        sp = uncertain.spans(toks, "\U0001f499 42", 0.40, 0.15)
        self.assertEqual([(s.text, s.start, s.end, s.kind) for s in sp], [("42", 2, 4, "number")])
        self.assertEqual(uncertain.factual(sp, located_only=True), sp)

    def test_italian_text_and_an_emoji_in_the_middle_of_a_sentence(self):
        from ctxproxy.fake_engine import probs_entries
        # "però 💙 47213": accented text, a split emoji, then the invented number
        import math

        def rec(token, data, p, p2=None):
            out = {"token": token, "logprob": math.log(p), "bytes": list(data),
                   "top_logprobs": [{"token": token, "logprob": math.log(p), "bytes": list(data)}]}
            if p2 is not None:
                out["top_logprobs"].append({"token": "x", "logprob": math.log(p2), "bytes": [120]})
            return {"raw": out}

        text = "per\u00f2 \U0001f499 47213"
        spec = [rec("per", b"per", 0.99), rec("\\xc3\\xb2", (0xC3, 0xB2), 0.99), rec(" ", b" ", 0.99),
                rec("\\xf0\\x9f\\x92", (240, 159, 146), 0.99), rec("\\x99", (153,), 0.99),
                rec(" 47213", " 47213".encode("utf-8"), 0.22, 0.20)]
        toks = uncertain.read_probs({"choices": [{"logprobs": {"content": probs_entries(spec)}}]})
        sp = uncertain.spans(toks, text, 0.40, 0.15)
        self.assertEqual([(s.text, s.kind) for s in sp], [("47213", "number")])
        self.assertGreaterEqual(sp[0].start, 0)
        self.assertEqual(text[sp[0].start:sp[0].end], "47213")

    def test_an_answer_the_bytes_do_not_describe_is_still_not_guessed(self):
        toks = [uncertain.Tok("?", 0.2, 0.2, 0.1, b"\x00\x01")]
        offs, exact = uncertain.align(toks, "hello")
        self.assertEqual((offs, exact), ([(-1, -1)], False))


# ---------------------------------------------------------------- functional HIGH: redo keeps the round
class TestRedoKeepsTheSameRound(unittest.TestCase):
    """A round made again after an incomplete generation advanced `rnd`, so `_plan_round` declared the
    retry FINAL and dropped the `recall` tool: the interrupted round lost its only search opportunity."""

    maxDiff = None

    def test_the_retry_of_an_interrupted_round_still_offers_recall(self):
        state = {"n": 0}

        def policy(body):
            state["n"] += 1
            if state["n"] == 1:
                # a clean EOF before the final chunk: nothing was published
                return {"role": "assistant", "content": "half an answer", "_cut": True,
                        "_probs": probs_for("half an answer")}
            return {"role": "assistant", "content": GOOD, "_probs": probs_for(GOOD)}

        run = Run(policy, {"twin_uncertain": "act", "max_recall_rounds": 1})
        try:
            chunks: list = []
            st, r, _ = run.ask(emit=lambda c: chunks.append(c))
            self.assertEqual(st, 200)
            redo = run.events("twin_uncertain_redo")
            self.assertTrue(redo and redo[0]["used"], redo)
            self.assertEqual(redo[0]["round"], 0)
            self.assertGreaterEqual(len(run.eng.requests), 2)
            names = [(t.get("function") or {}).get("name")
                     for t in run.eng.requests[1].get("tools") or []]
            self.assertIn("recall", names,
                          "the retry of the interrupted round was planned as a final round and lost "
                          "the recall tool (%r)" % (names,))
        finally:
            run.close()


# ---------------------------------------------------------------- functional HIGH: upstream reset
class TestUpstreamResetIsNotAClientDisconnect(unittest.TestCase):
    """A reset of the connection TO THE ENGINE raised `ClientGone` before the integrity gate: no retry,
    and an SSE response closed without an error event. The client went away; the engine did."""

    maxDiff = None

    def test_a_reset_mid_generation_is_retried_and_the_answer_is_delivered(self):
        state = {"n": 0}

        def policy(body):
            state["n"] += 1
            if state["n"] == 1:
                return {"role": "assistant", "content": "half an answer", "_reset_after": 1,
                        "_probs": probs_for("half an answer")}
            return {"role": "assistant", "content": GOOD, "_probs": probs_for(GOOD)}

        run = Run(policy, {"twin_uncertain": "act", "max_recall_rounds": 1})
        try:
            chunks: list = []
            try:
                st, r, _ = run.ask(emit=lambda c: chunks.append(c))
            except Exception as e:  # noqa: BLE001 — the TYPE is what this test asserts
                # A TCP reset may discard data the engine had already written: on Windows the whole
                # response, headers included, is lost and the failure surfaces while the response status
                # is being read — before any streaming round exists to be retried. That is a connection
                # failure to the engine and the proxy must report it as one; what must never happen is
                # calling it a client disconnect.
                from ctxproxy.server import ClientGone
                self.assertNotIsInstance(e, ClientGone,
                                         "the engine's reset was reported as a client disconnect")
                self.assertIsInstance(e, ConnectionError,
                                      "the engine's reset surfaced as something other than a "
                                      "connection failure: %r" % (e,))
                self.assertEqual(run.eng.resets, 1)
                self.assertEqual(chunks, [], "a partial answer was published and then abandoned")
                return
            self.assertEqual(st, 200, "the engine's reset was reported as a client disconnect")
            self.assertEqual(r["choices"][0]["message"]["content"], GOOD)
            self.assertEqual(run.eng.resets, 1)
            cut = run.events("twin_uncertain_upstream_cut")
            self.assertTrue(cut, "the broken upstream stream was not recognized as one")
            text = "".join(((c.get("choices") or [{}])[0].get("delta") or {}).get("content") or ""
                           for c in chunks if isinstance(c, dict))
            self.assertEqual(text, GOOD)
            self.assertNotIn("half an answer", text)
        finally:
            run.close()


# ---------------------------------------------------------------- security HIGH: sibling branches
SECRET = "kestrel07 amber0007 port=47007"


def branch(reasoning: str) -> list:
    """Two histories whose PUBLIC content is identical; only one old turn's reasoning differs.

    The reasoning-bearing turn is OLD (several exchanges follow it) and long: that is what makes the
    ordinary masking archive it and hand its id to the model, which is the precondition of the leak.
    """
    h = [{"role": "system", "content": "you are a coding agent"},
         {"role": "user", "content": "inspect the services"}]
    for k in range(6):
        h += [{"role": "assistant", "content": "", "tool_calls": [
                  {"id": "c%d" % k, "type": "function",
                   "function": {"name": "read", "arguments": json.dumps({"path": "svc/%02d.yaml" % k})}}]},
              {"role": "tool", "tool_call_id": "c%d" % k, "content": service_block(k)},
              {"role": "assistant", "content": "read %d" % k},
              {"role": "user", "content": "go on %d" % k}]
        if k == 1:
            h += [{"role": "assistant", "content": "done", "reasoning_content": reasoning},
                  {"role": "user", "content": "and now?"}]
    return h


def hidden_ids(mgr, msgs, tools=None, exact_only: bool = True):
    """The archive ids the proxy considers hidden for THIS exact message list.

    `exact_only` is the alarm's own call shape. The legacy automatic recall calls without it, on purpose:
    narrowing the released selection would be a change of the released product (third review, off-path).
    """
    from ctxproxy.core import chain
    hs = chain(msgs, tools if tools is not None else TOOLS)
    conv = mgr._twin_conv or mgr._conv
    start = mgr._segment_for(conv, hs)[1]
    return mgr._hidden_rids(msgs, hs, start, exact_only=exact_only)


class TestSiblingBranchesAreIsolated(unittest.TestCase):
    """The history hash deliberately excludes `reasoning_content`, so two branches of one conversation
    that differ ONLY in the reasoning share it. The masks of one branch, and the alarm message persisted
    by one branch, could therefore enter the other branch's prompt."""

    maxDiff = None

    def test_the_hidden_reasoning_of_a_sibling_branch_is_not_recallable(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)),
                  {"twin_uncertain": "act", "mask_reasoning": True, "min_mask_tokens": 20})
        try:
            long_secret = (SECRET + " the real value is above\n") * 40
            a = branch(long_secret)
            self.assertEqual(run.ask(over_history=a, question=ASK)[0], 200)
            mgr = run.proxy.mgr
            i_a = next(i for i, m in enumerate(a) if m.get("reasoning_content"))
            tid_a = tid_for(i_a, a[i_a])
            full_a = a + [{"role": "user", "content": ASK}]
            self.assertIn(tid_a, hidden_ids(mgr, full_a),
                          "the fixture did not hide branch A's reasoning: nothing could leak")
            # branch B: byte-identical except for the reasoning of that one message
            b = [dict(m) for m in a]
            b[i_a] = {**b[i_a], "reasoning_content": "nothing to do with the services"}
            full_b = b + [{"role": "user", "content": ASK}]
            run.eng.requests.clear()
            st, _, _ = run.ask(over_history=b, question=ASK)
            self.assertEqual(st, 200)
            self.assertNotIn(tid_a, hidden_ids(mgr, full_b),
                             "branch A's archived reasoning is recallable from branch B")
            # ...and the LEGACY selection is untouched: the released automatic recall keeps finding a
            # masked block whose reasoning the client did not send back (third review, off-path BLOCKER)
            self.assertIn(tid_a, hidden_ids(mgr, full_a, exact_only=False))
            self.assertIn(tid_a, hidden_ids(mgr, full_b, exact_only=False))
            for prompt in run.prompts():
                self.assertNotIn(SECRET, Run.flat(prompt),
                                 "branch A's reasoning reached branch B's prompt")
        finally:
            run.close()

    def test_the_exact_prefix_fingerprint_separates_the_two_branches(self):
        from ctxproxy.core import exact_prefix_fp
        a, b = branch(SECRET), branch("something else entirely")
        self.assertNotEqual(exact_prefix_fp(a), exact_prefix_fp(b))
        self.assertEqual(exact_prefix_fp(a), exact_prefix_fp([dict(m) for m in a]))

    def test_an_alarm_insert_of_one_branch_is_not_replayed_into_the_other(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)),
                  {"twin_uncertain": "act", "twin_uncertain_min_score": 0.0})
        try:
            a = branch(SECRET)
            st, _, _ = run.ask(over_history=a, question=ASK)
            self.assertEqual(st, 200)
            if not run.events("twin_uncertain_recall"):
                self.skipTest("no intervention in branch A: nothing was persisted to replay")
            # the same conversation, same public history, a different reasoning: the remembered insert
            # belongs to the other branch and must not come back
            b = [dict(m) for m in a]
            i_a = next(i for i, m in enumerate(b) if m.get("reasoning_content"))
            b[i_a] = {**b[i_a], "reasoning_content": "unrelated"}
            run.eng.requests.clear()
            st, _, _ = run.ask(over_history=b, question=ASK)
            self.assertEqual(st, 200)
            first = Run.flat(run.prompts()[0])
            self.assertNotIn(uncertain.HEAD_EN, first,
                             "the alarm message of the sibling branch was replayed")
            self.assertTrue(run.events("twin_uncertain_replay_refused"))
        finally:
            run.close()


# ---------------------------------------------------------------- security HIGH: bounded reading
class TestProbabilityReadingIsBounded(unittest.TestCase):
    """Reading the probabilities materialized and SORTED every candidate the engine reported, and the span
    construction re-expanded the same word for every token of it: superlinear work on an ordinary long
    answer, unbounded memory on a hostile one."""

    maxDiff = None

    def test_a_long_single_word_answer_is_linear(self):
        # 60,000 characters of one hexadecimal word, every token low: the quadratic path re-scanned the
        # whole word for each of the 15,000 tokens
        word = "a1b2c3d4" * 7500
        toks = [uncertain.Tok(word[i:i + 4], 0.22, 0.22, 0.20, word[i:i + 4].encode())
                for i in range(0, len(word), 4)]
        t0 = time.monotonic()
        sp = uncertain.spans(toks, word, 0.40, 0.15)
        dt = time.monotonic() - t0
        self.assertEqual(len(sp), 1)                      # one word, one span
        self.assertEqual((sp[0].start, sp[0].end), (0, len(word)))
        self.assertLess(dt, 5.0, "span construction took %.1fs on one long word" % dt)

    def test_a_record_with_a_million_candidates_is_not_materialized(self):
        rec = {"token": "x", "logprob": -0.1,
               "top_logprobs": [{"token": "t%d" % i, "logprob": -1.0} for i in range(uncertain.MAX_CANDIDATES + 1)]}
        self.assertEqual(uncertain.read_probs({"choices": [{"logprobs": {"content": [rec]}}]}), [])

    def test_the_top_two_are_found_without_sorting(self):
        tops = [{"prob": 0.1}, {"prob": 0.7}, {"prob": 0.2}, {"prob": 0.05}]
        rec = {"token": "x", "prob": 0.7, "top_probs": tops}
        tok = uncertain.read_probs({"completion_probabilities": [rec]})[0]
        self.assertEqual((round(tok.p1, 3), round(tok.p2, 3)), (0.7, 0.2))

    def test_too_many_records_or_too_long_a_token_disable_the_reading(self):
        many = [{"token": "x", "logprob": -0.1} for _ in range(uncertain.MAX_RECORDS + 1)]
        self.assertEqual(uncertain.read_probs({"choices": [{"logprobs": {"content": many}}]}), [])
        long_tok = [{"token": "x" * (uncertain.MAX_TOKEN_CHARS + 1), "logprob": -0.1}]
        self.assertEqual(uncertain.read_probs({"choices": [{"logprobs": {"content": long_tok}}]}), [])


class TestSearchWorkIsBoundedPerRound(unittest.TestCase):
    """`twin_uncertain_max_recalls` counts SUCCESSFUL injections, so an answer repeating thousands of
    low-confidence words repeated the document-frequency SQL and the BM25 search for every one of them."""

    maxDiff = None

    def test_a_repetition_loop_does_not_search_once_per_span(self):
        answer = " ".join("id%03d" % i for i in range(200))
        run = Run(two_stage(answer, GOOD, low=tuple("id%03d" % i for i in range(200))),
                  {"twin_uncertain": "act"})
        try:
            st, _, _ = run.ask(over_history=history(2), question="list them")
            self.assertEqual(st, 200)
            searched = [e for e in run.events("twin_uncertain_skipped") if e.get("span")]
            self.assertLessEqual(len(searched), 8,
                                 "%d archive searches for one round" % len(searched))
        finally:
            run.close()

    def test_the_journal_event_of_one_round_is_bounded(self):
        answer = " ".join("id%03d" % i for i in range(200))
        run = Run(two_stage(answer, GOOD, low=tuple("id%03d" % i for i in range(200))),
                  {"twin_uncertain": "observe"})
        try:
            self.assertEqual(run.ask(over_history=history(2), question="list them")[0], 200)
            ev = run.events("twin_uncertain_spans")
            self.assertTrue(ev)
            self.assertLessEqual(len(ev[0]["spans"]), 32)
            self.assertEqual(ev[0]["reported"], 200)
        finally:
            run.close()


# ---------------------------------------------------------------- the declared ceilings
class TestDeclaredCeilingsAreHonoured(unittest.TestCase):
    """`twin_uncertain_k=0` still injected one block, `piece_tokens=16` allowed 64 and `terms=1` allowed
    two: three documented ceilings silently raised."""

    maxDiff = None

    def test_k_zero_means_no_block(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)),
                  {"twin_uncertain": "act", "twin_uncertain_k": 0, "twin_uncertain_min_score": 0.0})
        try:
            st, r, _ = run.ask()
            self.assertEqual(st, 200)
            self.assertEqual(run.events("twin_uncertain_recall"), [])
            self.assertEqual(r["choices"][0]["message"]["content"], BAD)
            self.assertIn("k_zero", [e.get("reason") for e in run.events("twin_uncertain_skipped")])
        finally:
            run.close()

    def test_one_term_means_one_term(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)),
                  {"twin_uncertain": "observe", "twin_uncertain_terms": 1})
        try:
            self.assertEqual(run.ask()[0], 200)
            ev = run.events("twin_uncertain_spans")
            self.assertTrue(ev)
            self.assertEqual(len(ev[0]["spans"][0]["terms"]), 1, ev[0]["spans"][0]["terms"])
        finally:
            run.close()

    def test_the_excerpt_ceiling_is_the_configured_one(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)),
                  {"twin_uncertain": "act", "twin_uncertain_piece_tokens": 16,
                   "twin_uncertain_min_score": 0.0})
        try:
            self.assertEqual(run.ask()[0], 200)
            for ev in run.events("twin_uncertain_recall"):
                for piece in ev["pieces"]:
                    self.assertLessEqual(piece["tokens"], 16 + 8, piece)
        finally:
            run.close()


# ---------------------------------------------------------------- spans: value, sentence, journal
class TestSpanAccuracy(unittest.TestCase):
    """Three ways a span described something other than the uncertain value."""

    maxDiff = None

    def test_a_relative_path_is_not_turned_into_an_absolute_one(self):
        for word, want in (("../cfg", "../cfg"), ("~/cfg", "~/cfg"), ("(47213),", "47213")):
            self.assertEqual(uncertain.strip_wrap(word), want)
        toks = [uncertain.Tok("use ", 0.99, 0.99, 0.0), uncertain.Tok("../cfg", 0.22, 0.22, 0.20)]
        sp = uncertain.spans(toks, "use ../cfg", 0.40, 0.15)
        self.assertEqual([(s.text, s.kind) for s in sp], [("../cfg", "path")])

    def test_a_word_opening_a_line_is_not_a_proper_noun(self):
        toks = [uncertain.Tok("done\n", 0.99, 0.99, 0.0), uncertain.Tok("Please", 0.22, 0.22, 0.20),
                uncertain.Tok(" continue", 0.99, 0.99, 0.0)]
        sp = uncertain.spans(toks, "done\nPlease continue", 0.40, 0.15)
        self.assertEqual([s.kind for s in sp], [""])

    def test_low_punctuation_after_a_confident_value_does_not_flag_it(self):
        toks = [uncertain.Tok("use ", 0.99, 0.99, 0.0), uncertain.Tok("42", 0.99, 0.99, 0.0),
                uncertain.Tok(",", 0.22, 0.22, 0.20)]
        self.assertEqual(uncertain.spans(toks, "use 42,", 0.40, 0.15), [])

    def test_an_unaligned_span_is_journalled_without_its_text(self):
        from ctxproxy.server import Proxy
        span = uncertain.Span("SECRET_000001", -1, -1, 0, 0, 0.2, 0.01, "ident")
        s = Proxy._span_summary(span)
        self.assertNotIn("text", s)
        self.assertEqual(s["chars"], len("SECRET_000001"))
        self.assertEqual(len(s["digest"]), 12)
        located = uncertain.Span("47213", 3, 8, 0, 0, 0.2, 0.01, "number")
        self.assertEqual(Proxy._span_summary(located)["text"], "47213")


# ---------------------------------------------------------------- window admission
class TestAdmissionPricesTheRoundsOwnCatalog(unittest.TestCase):
    """The room for an injection was priced with the CLIENT's tool list and an estimate, while the next
    physical request carries the ROUND's rendered catalog and is counted by the guard: an injection
    accepted here could make the next request the one that does not fit."""

    maxDiff = None

    def test_an_injection_that_would_not_fit_is_declined_and_the_answer_survives(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)),
                  {"twin_uncertain": "act", "twin_uncertain_min_score": 0.0})
        try:
            self.assertEqual(run.ask()[0], 200)
            p = run.proxy
            # the same message, priced against a catalog that fills the window: it must not be admitted
            fat = [{"type": "function", "function": {
                "name": "big", "description": "x" * 200000,
                "parameters": {"type": "object", "properties": {}}}}]
            inj = {"role": "user", "content": uncertain.HEAD_EN + " something"}
            phys = [{"role": "user", "content": "hello"}]
            self.assertFalse(p._uncertain_fits(p.mgr, phys, {"max_tokens": 300}, inj, fat, 300, 300))
            self.assertTrue(p._uncertain_fits(p.mgr, phys, {"max_tokens": 300}, inj, [], 300, 300))
        finally:
            run.close()

    def test_the_optional_replay_is_shed_with_the_guards_own_count(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act"})
        try:
            self.assertIsNotNone(run.proxy.mgr.guard_count,
                                 "the shedding decision cannot see the guard's counter")
            n = run.proxy.mgr.guard_count([{"role": "user", "content": "hello"}], None)
            self.assertGreater(n, 0)
        finally:
            run.close()


if __name__ == "__main__":
    unittest.main()
