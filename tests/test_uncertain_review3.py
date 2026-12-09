# Author: Maurizio Verde — LastReload
"""Counterexamples of the THIRD review of the uncertainty alarm, each one re-executed as a test.

One class per finding of the group that blocks the pull request, named after it. Every test here was RED
on the published head `759910e` and is GREEN on the repaired one: that is the only evidence this project
accepts for "the point is closed". Only CPU, only the fake engine, scripted token probabilities.

Two declared test instruments are used and named where they appear: the fake engine's `_alt` key (a
second choice, so an `n > 1` request can be exercised end to end) and its mirrored llama.cpp request
validation. Neither is read by the product.

    python3 -m unittest -v tests.test_uncertain_review3
"""
from __future__ import annotations

import json
import os
import sys
import time
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ctxproxy import engines, uncertain                                       # noqa: E402
from ctxproxy.core import TWIN_ALARM, Config, Journal, rid_for, tid_for       # noqa: E402
from ctxproxy.render import TWIN_STATE, drop_thinking                         # noqa: E402

# The repair introduced the mechanism these counterexamples need: full-strength exact identities, the
# incremental prefix index, the single-choice gate and the completeness check. On the PREVIOUS head they do
# not exist, so the module stays importable there and the unit-level tests that need them skip, while every
# end-to-end test below still runs on both heads. The red/green evidence is reported per test.
try:                                                                          # noqa: E402
    from ctxproxy.core import (exact_msg_digest, exact_prefix_digests, exact_prefix_fp,
                               exact_source_digests)
    NEW_IDENTITY = True
except ImportError:                                                           # pragma: no cover
    from ctxproxy.core import exact_prefix_fp                                 # noqa: F401
    exact_msg_digest = exact_prefix_digests = exact_source_digests = None     # type: ignore[assignment]
    NEW_IDENTITY = False

needs_identity = unittest.skipUnless(NEW_IDENTITY, "the exact-identity mechanism is not in this tree")

from tests.test_uncertain_alarm import (ASK, BAD, CFG, GOOD, INVENTED, TOOLS,  # noqa: E402
                                        Run, history, probs_for, service_block, two_stage)
from tests.test_uncertain_review2 import SECRET, branch, hidden_ids           # noqa: E402


# ================================================== third review, security BLOCKER: protocol-off summary
class TestConfiguredAlarmDoesNotChangeTheEngineSummary(unittest.TestCase):
    """`engines.apply()` decided the capability from `twin_uncertain` alone.

    With `{"twin_protocol": "", "twin_uncertain": "act"}` — ordinary configuration, no twin conversation
    anywhere — the startup journal and `/v1/strata/engine` gained `"logprobs"`, and on an undocumented
    engine startup also wrote `twin_uncertain_off` and mutated `cfg.twin_uncertain`. The capability is now
    decided lazily, at the first request that really speaks the protocol.
    """

    maxDiff = None

    @staticmethod
    def started(kind, **over):
        cfg = Config.from_dict({"window": 32768, "allow_small_window": True, **over})
        journal = Journal(None)
        eng = engines.Engine(kind, n_ctx=32768, status_kind=None)
        engines.apply(cfg, eng, journal, log=None)
        ev = [e for e in journal.mem if e["event"] == "engine"]
        return cfg, eng, ev[0], journal

    def test_the_counterexample_configuration_leaves_startup_identical(self):
        for kind in ("llama.cpp", "openai", "strata"):
            with self.subTest(kind=kind):
                cfg, eng, ev, journal = self.started(kind, twin_protocol="", twin_uncertain="act")
                self.assertNotIn("logprobs", ev)
                self.assertEqual(eng.logprobs, "")
                self.assertEqual(cfg.twin_uncertain, "act")      # not mutated behind the owner's back
                self.assertEqual([e for e in journal.mem if e["event"] == "twin_uncertain_off"], [])
                self.assertEqual([e for e in journal.mem
                                  if e["event"] == "engine_warning" and "twin_uncertain" in e["message"]], [])

    def test_the_summary_is_identical_with_the_protocol_configured_too(self):
        """A configured protocol is still no twin conversation: the engine summary is the release's."""
        _, eng, ev, _ = self.started("llama.cpp", twin_protocol="v1", twin_uncertain="observe")
        self.assertNotIn("logprobs", ev)
        self.assertEqual(eng.logprobs, "")

    def test_the_capability_is_published_at_the_first_twin_request(self):
        """And it IS decided — lazily. The alarm still works; it just stops announcing itself early."""
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "observe"})
        try:
            self.assertEqual(run.proxy.engine.logprobs, "")
            self.assertEqual(run.ask()[0], 200)
            self.assertEqual(run.proxy.engine.logprobs, "oai")
            self.assertIn("logprobs", run.proxy.engine.summary())
        finally:
            run.close()

    def test_an_undocumented_engine_still_says_why_once_asked(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act"}, flavor="strata")
        try:
            self.assertEqual(run.ask()[0], 200)
            off = run.events("twin_uncertain_off")
            self.assertEqual([e["reason"] for e in off], ["engine_logprobs_undocumented"])
            self.assertEqual(run.proxy.engine.logprobs, "none")
        finally:
            run.close()


# ===================================================== third review, security HIGH 2: the exact identity
def alias_branch(reasoning: str, key: str = "reasoning") -> list:
    """`branch()` with the reasoning carried by the ALIAS the proxy also preserves and sends.

    `reasoning_content` is left absent on purpose: that is the ordinary OpenRouter-style shape, the
    templates of this tree read it, and `canon` ignores both — so the public chain is identical.
    """
    h = branch("")
    i = next(i for i, m in enumerate(h) if "reasoning_content" in m)
    m = {k: v for k, v in h[i].items() if k != "reasoning_content"}
    m[key] = reasoning
    h[i] = m
    return h


class TestTheExactIdentityCoversEveryReasoningAlias(unittest.TestCase):
    """`exact_prefix_fp` hashed `reasoning_content` only, and truncated the result to 64 bits.

    Two branches differing in the `reasoning` alias alone therefore had the same `hs`, the same
    `exact_prefix_fp` and the same `exact_ids`, so A's alarm insert entered B's prompt. The fingerprint
    now covers every alias the engine will see and is the whole 256-bit digest; the 48-bit archive ids
    are labels and no longer authorize on their own.
    """

    maxDiff = None

    def test_the_alias_alone_separates_two_branches(self):
        a = alias_branch(SECRET + " the real value is above")
        b = alias_branch("nothing to do with the services")
        self.assertEqual([m.get("content") for m in a], [m.get("content") for m in b])   # public: identical
        self.assertNotEqual(exact_prefix_fp(a), exact_prefix_fp(b))

    def test_the_fingerprint_is_the_whole_digest_not_a_truncation(self):
        fp = exact_prefix_fp(alias_branch("x"))
        self.assertEqual(len(fp), 64)                       # 256 bit: not an identifier to collide with
        self.assertEqual(fp, exact_prefix_fp([dict(m) for m in alias_branch("x")]))

    @needs_identity
    def test_every_prefix_digest_matches_the_single_prefix_fingerprint(self):
        msgs = alias_branch(SECRET)
        fps = exact_prefix_digests(msgs)
        self.assertEqual(len(fps), len(msgs) + 1)
        for k in (0, 1, 7, len(msgs)):
            self.assertEqual(fps[k], exact_prefix_fp(msgs[:k]), k)

    @needs_identity
    def test_the_source_digests_tell_two_messages_with_one_id_apart(self):
        a, b = alias_branch("one"), alias_branch("two")
        i = next(i for i, m in enumerate(a) if m.get("reasoning"))
        self.assertEqual(rid_for(i, a[i]), rid_for(i, b[i]))              # the 48-bit label collides
        self.assertNotEqual(exact_msg_digest(i, a[i]), exact_msg_digest(i, b[i]))   # the digest does not
        da, db = exact_source_digests(a), exact_source_digests(b)
        self.assertNotEqual(da[rid_for(i, a[i])], db[rid_for(i, b[i])])

    @needs_identity
    def test_the_thinking_alias_separates_two_branches_too(self):
        """Fourth review, security HIGH: the supported templates read `thinking` as well."""
        a = alias_branch(SECRET, key="thinking")
        b = alias_branch("unrelated", key="thinking")
        self.assertEqual([m.get("content") for m in a], [m.get("content") for m in b])
        self.assertNotEqual(exact_prefix_fp(a), exact_prefix_fp(b))
        i = next(i for i, m in enumerate(a) if m.get("thinking"))
        self.assertEqual(rid_for(i, a[i]), rid_for(i, b[i]))
        self.assertNotEqual(exact_msg_digest(i, a[i]), exact_msg_digest(i, b[i]))

    @needs_identity
    def test_a_flattened_tool_call_is_part_of_the_identity(self):
        """Fourth review, security HIGH: the renderer accepts `tc.get("function", tc)`, `canon` does not."""
        base = {"role": "assistant", "content": ""}
        nested = {**base, "tool_calls": [{"id": "c1", "type": "function",
                                          "function": {"name": "read", "arguments": '{"path":"a"}'}}]}
        flat_a = {**base, "tool_calls": [{"id": "c1", "type": "function",
                                          "name": "read", "arguments": '{"path":"a"}'}]}
        flat_b = {**base, "tool_calls": [{"id": "c1", "type": "function",
                                          "name": "write", "arguments": '{"path":"b"}'}]}
        self.assertEqual(rid_for(0, flat_a), rid_for(0, flat_b),
                         "the fixture is wrong: canon already tells them apart")
        self.assertNotEqual(exact_msg_digest(0, flat_a), exact_msg_digest(0, flat_b))
        self.assertNotEqual(exact_prefix_fp([flat_a]), exact_prefix_fp([flat_b]))
        # the nested shape keeps its own identity, unchanged
        self.assertEqual(exact_msg_digest(0, nested), exact_msg_digest(0, dict(nested)))

    @needs_identity
    def test_the_replay_index_cache_cannot_authorize_another_history(self):
        """Fourth review, security HIGH: keyed on `id(msgs)`, CPython reuses a freed list's address."""
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act"})
        try:
            mgr = run.proxy.mgr
            a = alias_branch(SECRET)
            fps_a, src_a = mgr._alarm_index(a)
            # a DIFFERENT list of the same length must never be served A's digests
            b = alias_branch("unrelated")
            self.assertEqual(len(a), len(b))
            fps_b, src_b = mgr._alarm_index(b)
            self.assertNotEqual(fps_a[-1], fps_b[-1])
            # and the cache still works for the same list object (that is what it is for)
            self.assertIs(mgr._alarm_index(b)[0], fps_b)
            # the cache holds a STRONG reference, so the address of a cached list cannot be reused
            self.assertIs(mgr._alarm_idx_cache[0], b)
        finally:
            run.close()

    def test_an_alarm_insert_of_the_alias_branch_is_not_replayed_into_the_other(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)),
                  {"twin_uncertain": "act", "twin_uncertain_min_score": 0.0})
        try:
            a = alias_branch(SECRET)
            self.assertEqual(run.ask(over_history=a, question=ASK)[0], 200)
            if not run.events("twin_uncertain_recall"):
                self.skipTest("no intervention in branch A: nothing was persisted to replay")
            b = alias_branch("unrelated")
            run.eng.requests.clear()
            self.assertEqual(run.ask(over_history=b, question=ASK)[0], 200)
            first = Run.flat(run.prompts()[0])
            self.assertNotIn(uncertain.HEAD_EN, first,
                             "the alarm insert of the sibling alias branch was replayed")
            self.assertTrue(run.events("twin_uncertain_replay_refused"))
            for prompt in run.prompts():
                self.assertNotIn(SECRET, Run.flat(prompt))
        finally:
            run.close()


# ==================================================== third review, security HIGH 3: the row is the scope
@needs_identity
class TestTheWholeInternalRowIsAdmittedOrRefused(unittest.TestCase):
    """Rejection used to be per message, so the alarm's own DESCENDANTS crossed branches.

    The persisted row holds the tagged alarm insert, the `recall` call the alarm's message asks the model
    to make, and the rendered result carrying the FULL text of the originating branch. Dropping only the
    tagged message removed the provenance and kept the most sensitive part.
    """

    maxDiff = None

    @staticmethod
    def row(msgs, rid: str, leak: str) -> list:
        """One persisted internal row, exactly as `server` stores a successful alarm loop."""
        return [{"role": "user", "content": uncertain.HEAD_EN + " evidence", "_twin_rendered": True,
                 "_twin_composed": True,
                 TWIN_ALARM: {"fp": exact_prefix_fp(msgs), "rids": [rid],
                              "src": {rid: exact_source_digests(msgs).get(rid)}}},
                {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "rc1", "type": "function",
                     "function": {"name": "recall", "arguments": json.dumps({"id": rid})}}]},
                {"role": "tool", "tool_call_id": "rc1", "content": leak, "_twin_rendered": True}]

    def admitted(self, mgr, stored, msgs, upto):
        mgr._alarm_refusals = []
        return mgr._alarm_admitted(stored, msgs, upto, idx=upto - 1)

    def test_the_descendants_of_a_refused_insert_do_not_survive(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act"})
        try:
            a = alias_branch(SECRET)
            full_a = a + [{"role": "user", "content": ASK}]
            mgr = run.proxy.mgr
            rid = rid_for(3, full_a[3])
            stored = self.row(full_a, rid, "FULL TEXT OF BRANCH A: " + SECRET)
            # same branch: the whole row comes back
            kept = self.admitted(mgr, stored, full_a, len(full_a))
            self.assertEqual(len(kept), 3)
            # the sibling branch: NOTHING comes back, not even the untagged descendants
            b = alias_branch("unrelated") + [{"role": "user", "content": ASK}]
            kept_b = self.admitted(mgr, stored, b, len(b))
            self.assertEqual(kept_b, [])
            self.assertNotIn(SECRET, json.dumps(kept_b))
            self.assertEqual(len(mgr._alarm_refusals), 1)
        finally:
            run.close()

    def test_a_row_without_any_alarm_insert_is_untouched(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act"})
        try:
            plain = [{"role": "assistant", "content": "x"}, {"role": "tool", "tool_call_id": "t", "content": "y"}]
            msgs = alias_branch("z") + [{"role": "user", "content": ASK}]
            self.assertEqual(self.admitted(run.proxy.mgr, plain, msgs, len(msgs)), plain)
        finally:
            run.close()

    def test_a_single_refused_row_writes_one_journal_event_per_build(self):
        """Security HIGH 4, algorithmic part: one synchronous journal write per build, not one per insert."""
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)),
                  {"twin_uncertain": "act", "twin_uncertain_min_score": 0.0})
        try:
            a = alias_branch(SECRET)
            self.assertEqual(run.ask(over_history=a, question=ASK)[0], 200)
            if not run.events("twin_uncertain_recall"):
                self.skipTest("no intervention: nothing was persisted to replay")
            b = alias_branch("unrelated")
            self.assertEqual(run.ask(over_history=b, question=ASK)[0], 200)
            refused = run.events("twin_uncertain_replay_refused")
            self.assertTrue(refused)
            for e in refused:
                self.assertIn("rows", e)
                self.assertLessEqual(len(e["rows"]), 8)
        finally:
            run.close()


# ======================================== third review, security HIGH 4 (measured): replay cost
@needs_identity
class TestReplayValidationIsNotQuadratic(unittest.TestCase):
    """The digests of every exact prefix are computed ONCE per request, incrementally.

    `exact_prefix_digests` gives all N+1 prefix fingerprints in one linear pass; the old code hashed
    `msgs[:i+1]` again for every remembered insert. Measured on a realistic conversation, not asserted
    on a constant.
    """

    maxDiff = None

    @staticmethod
    def conversation(n: int) -> list:
        msgs = [{"role": "system", "content": "you are a coding agent"}]
        for k in range(n // 2):
            msgs.append({"role": "user", "content": "step %d: %s" % (k, "please look at svc/%02d.yaml " % k * 4)})
            msgs.append({"role": "assistant", "content": "read %d" % k,
                         "reasoning_content": "thinking about %d " % k * 8})
        return msgs

    def test_the_whole_index_of_a_500_message_conversation_is_cheap(self):
        msgs = self.conversation(500)
        self.assertGreaterEqual(len(msgs), 500)
        t0 = time.perf_counter()
        fps = exact_prefix_digests(msgs)
        src = exact_source_digests(msgs)
        ms = (time.perf_counter() - t0) * 1000
        self.assertEqual(len(fps), len(msgs) + 1)
        self.assertTrue(src)
        self.assertLess(ms, 50.0, "the per-request replay index costs %.1f ms on 500 messages" % ms)

    def test_doubling_the_history_does_not_quadruple_the_work(self):
        def cost(n):
            msgs = self.conversation(n)
            best = min(self._once(msgs) for _ in range(3))
            return best

        c1, c2 = cost(400), cost(800)
        # linear would be 2x; quadratic 4x. Allow generous slack for a loaded CPU and still exclude N^2.
        self.assertLess(c2, c1 * 3.2, "400 -> 800 messages cost %.2fx: that is not linear" % (c2 / max(c1, 1e-9)))

    @staticmethod
    def _once(msgs) -> float:
        t0 = time.perf_counter()
        exact_prefix_digests(msgs)
        exact_source_digests(msgs)
        return time.perf_counter() - t0


# ============================================ third review, functional HIGH 1: collection after planning
class TestCollectionIsDerivedAfterPlanning(unittest.TestCase):
    """Collection and `asked` were decided BEFORE the round was planned.

    With `{"twin_uncertain": "observe", "max_recall_rounds": 0}` on llama.cpp the prepared catalog carries
    `recall`, so collection was skipped; the planner then declared the round final and removed the only
    tool, `_send_body` legitimately asked for the probabilities on the now-empty-tool stream, the engine
    sent them, the round was not looking, and `_uncertain_confirm` concluded `engine_no_probs` — turning
    the alarm off for the whole process, non-streaming requests included.
    """

    maxDiff = None

    def run_observe(self, **over):
        return Run(two_stage(BAD, GOOD, low=(INVENTED,)),
                   {"twin_uncertain": "observe", "max_recall_rounds": 0, **over}, flavor="llama")

    def test_the_final_round_without_tools_is_probed_and_the_probes_are_read(self):
        run = self.run_observe()
        try:
            chunks: list = []
            st, _, _ = run.ask(emit=chunks.append, tools=[])
            self.assertEqual(st, 200)
            streamed = [r for r in run.eng.requests if r.get("stream")]
            self.assertTrue(streamed)
            self.assertEqual(streamed[0].get("tools") or [], [])
            self.assertIs(streamed[0].get("logprobs"), True)
            # the round LOOKED at what it asked for: the spans were observed and nothing was turned off
            self.assertTrue(run.events("twin_uncertain_spans"),
                            "the probabilities were asked for and then ignored")
            self.assertEqual([e for e in run.events("twin_uncertain_off")
                              if e.get("reason") == "engine_no_probs"], [])
        finally:
            run.close()

    def test_a_later_non_streaming_request_still_probes(self):
        run = self.run_observe()
        try:
            self.assertEqual(run.ask(emit=lambda c: None, tools=[])[0], 200)
            before = len(run.eng.requests)
            self.assertEqual(run.ask(question="and again?", tools=[])[0], 200)
            asked = [r for r in run.eng.requests[before:] if r.get("logprobs") is True]
            self.assertTrue(asked, "the alarm stopped probing after a final round it had asked about")
        finally:
            run.close()

    def test_the_forbidden_shape_is_never_sent_even_once(self):
        """Counted on EVERY request that carried the fields, recorded before the fake validates them."""
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act"}, flavor="llama")
        try:
            self.assertEqual(run.ask(emit=lambda c: None)[0], 200)
            forbidden = [r for r in run.eng.probs_requests
                         if r.get("logprobs") and r.get("stream") and r.get("tools")]
            self.assertEqual(forbidden, [])
            standalone = [r for r in run.eng.probs_requests
                          if r.get("top_logprobs") is not None and not r.get("logprobs")]
            self.assertEqual(standalone, [])
        finally:
            run.close()


# ============================================== third review, functional HIGH 2: the admission dry count
class TestTheAdmissionCountSeesTheRenderedCatalog(unittest.TestCase):
    """`_wcount` dropped `chat_template_kwargs.tools`, which is the list the engine RENDERS.

    `WindowGuard.count_body()` honours that override on the way out, so the admission check priced a
    prompt that would never be built and could accept an injection the next physical request cannot
    carry. The dry count also assembled the candidate after the OLD protocol tail, and answered "it
    fits" when the count itself raised.
    """

    maxDiff = None

    def test_the_count_follows_the_engine_precedence(self):
        """The alarm resolves the rendered catalog itself; `_wcount` stays on the released path."""
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "observe"})
        try:
            srv, msgs = run.proxy, [{"role": "user", "content": "hello"}]
            fat = [{"type": "function", "function": {"name": "big", "description": "D" * 4000,
                                                     "parameters": {"type": "object", "properties": {}}}}]
            small = [{"type": "function", "function": {"name": "s", "description": "d",
                                                       "parameters": {"type": "object", "properties": {}}}}]
            body = {"chat_template_kwargs": {"tools": fat}}
            resolved = srv._uncertain_catalog(body, small)
            self.assertIs(resolved, fat, "the rendered override does not win: the count is of a prompt "
                                         "that would never be built")
            self.assertIs(srv._uncertain_catalog({}, small), small)
            self.assertIsNone(srv._uncertain_catalog({"chat_template_kwargs": {"tools": []}}, small))
            with_override = srv._wcount(msgs, resolved, body)
            without = srv._wcount(msgs, small, {})
            self.assertGreater(with_override, without + 200)
            self.assertEqual(with_override, srv.wguard.count_body(
                {"messages": msgs, "tools": small, "chat_template_kwargs": {"tools": fat}}))
            # and the RELEASED counting path is untouched by the override
            self.assertEqual(srv._wcount(msgs, small, body), srv._wcount(msgs, small, {}))
        finally:
            run.close()

    def test_a_count_that_cannot_be_made_refuses_the_intervention(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act"})
        try:
            srv = run.proxy

            class Boom(dict):
                def get(self, *a, **k):            # a body whose reading raises inside the count
                    raise RuntimeError("count unavailable")

            inj = {"role": "user", "content": "x"}
            self.assertFalse(srv._uncertain_fits(srv_p(srv), [{"role": "user", "content": "h"}],
                                                 Boom(), inj, None, 64, 64),
                             "an uncertified count was treated as 'it fits'")
            skipped = [e for e in run.events("twin_uncertain_skipped") if e.get("reason") == "count_failed"]
            self.assertTrue(skipped)
        finally:
            run.close()

    def test_the_candidate_puts_the_protocol_tail_last(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act"})
        try:
            srv = run.proxy
            seen: list = []
            tail = {"role": "user", TWIN_STATE: True, "content": "state"}
            srv._twin_tail = tail
            srv._wcount = lambda phys, tools, body: (seen.append(list(phys)), 0)[1]
            srv._uncertain_count = lambda p, msgs, tools, body, synth=(): (seen.append(list(msgs)), 0)[1]
            inj = {"role": "user", "content": "evidence"}
            phys = [{"role": "user", "content": "h"}, tail]
            srv._uncertain_fits(srv_p(srv), phys, {}, inj, None, 0, 0)
            self.assertTrue(seen)
            cand = seen[0]
            self.assertIs(cand[-1], tail, "the tail is not last: that is not the next round's wire order")
            self.assertEqual(cand[-2]["content"], "evidence")
            self.assertEqual(sum(1 for m in cand if m is tail), 1)
        finally:
            run.close()


def srv_p(proxy):
    """The smallest `p` the counting helpers read: a conversation name and the twin flag."""
    class P:
        conv = "c"
        twin = ""
        tools = None
    return P()


# ================================================== third review, functional HIGH 4: the pending refusal
class TestThePendingRefusalIsLocalToTheAttempt(unittest.TestCase):
    """`_probs` stayed on `"retry"` forever when the fieldless retry failed in any way but `UpstreamError`,
    and `"off"` was committed before the integrity gate had judged an incomplete answer."""

    maxDiff = None

    def proxy(self, **over):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act", **over})
        return run

    def test_a_retry_that_dies_otherwise_restores_the_probing(self):
        run = self.proxy()
        try:
            srv = run.proxy
            srv._probs = "retry"
            srv._uncertain_retry_failed(srv_p(srv), 0, RuntimeError("reset"), reason="retry_error")
            self.assertEqual(srv._probs, "ask")
            ev = [e for e in run.events("twin_uncertain_retry_failed") if e.get("reason") == "retry_error"]
            self.assertTrue(ev)
        finally:
            run.close()

    def test_an_incomplete_fieldless_answer_does_not_commit_the_refusal(self):
        run = self.proxy()
        try:
            srv = run.proxy
            srv._probs = "retry"
            incomplete = {"choices": [{"index": 0, "message": {"role": "assistant", "content": "half"},
                                       "finish_reason": None}]}
            srv._uncertain_refused(srv_p(srv), 0, _Err(422), incomplete)
            self.assertEqual(srv._probs, "ask", "the alarm was turned off on the strength of a broken round")
            self.assertEqual([e for e in run.events("twin_uncertain_off")
                              if e.get("reason") == "engine_refused"], [])
        finally:
            run.close()

    def test_a_complete_fieldless_answer_does_commit_it(self):
        run = self.proxy()
        try:
            srv = run.proxy
            srv._probs = "retry"
            done = {"choices": [{"index": 0, "message": {"role": "assistant", "content": "whole"},
                                 "finish_reason": "stop"}]}
            srv._uncertain_refused(srv_p(srv), 0, _Err(422), done)
            self.assertEqual(srv._probs, "off")
            self.assertTrue([e for e in run.events("twin_uncertain_off")
                             if e.get("reason") == "engine_refused"])
        finally:
            run.close()

    def test_an_aborted_or_truncated_retry_is_not_a_complete_answer(self):
        full = {"choices": [{"index": 0, "message": {"role": "assistant", "content": "x"},
                             "finish_reason": "stop"}]}
        from ctxproxy.server import Proxy
        self.assertTrue(Proxy._uncertain_complete(full))
        self.assertFalse(Proxy._uncertain_complete({**full, "_twin_truncated": True}))
        self.assertFalse(Proxy._uncertain_complete({**full, "_twin_aborted": True}))
        self.assertFalse(Proxy._uncertain_complete({"choices": []}))
        self.assertFalse(Proxy._uncertain_complete(None))


class _Err(Exception):
    def __init__(self, status):
        super().__init__("refused")
        self.status = status


# =================================================== third review, functional HIGH 5: the same-round redo
class TestAnIncompleteFinalStreamKeepsItsRedo(unittest.TestCase):
    """Two independent ways a recoverable round was lost.

    The final-round wrapper detector published the space it was still holding, so the integrity gate saw
    "content already delivered" and answered 502; and `_last_round(rnd)` vetoed a redo that keeps the
    SAME round number, for which the loop already has a spare physical iteration.
    """

    maxDiff = None

    def test_a_truncated_round_does_not_publish_the_held_wrapper_text(self):
        """The review's own reproduction: the first attempt returns `delta(" ")` and then EOF.

        The final-round wrapper detector was holding that space; releasing it made the integrity gate see
        content already delivered to the client and answer 502, losing the intact redo allowance.
        """
        from tests.test_uncertain_regressions import MemoryRun, delta
        run = MemoryRun(lambda n, b: [delta(" ")] if n == 1
                        else [delta("complete"), delta(end="stop")],
                        max_recall_rounds=0)
        try:
            status, response, sent, _ = run.ask()
            self.assertEqual(status, 200, "a recoverable truncated round answered 502")
            self.assertEqual(response["choices"][0]["message"]["content"], "complete")
            self.assertEqual(sent, "complete")      # the held space never reached the client
            used = [e for e in run.events("twin_uncertain_redo") if e.get("used")]
            self.assertEqual(len(used), 1)
            self.assertTrue(run.events("twin_uncertain_held_dropped"))
        finally:
            run.close()

    def test_the_redo_is_allowed_on_the_last_round_number(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act"})
        try:
            srv = run.proxy
            st_u = {"done": 0, "rids": set(), "max_idx": None, "redos": 0}
            resp = {"choices": [{"index": 0, "message": {"role": "assistant", "content": ""},
                                 "finish_reason": None}], "_twin_aborted": True}
            state: dict = {"twin_integrity": True, "twin_watch": (0.3, 0.1)}
            last = int(srv.cfg.max_recall_rounds) + 2
            self.assertTrue(srv._last_round(last))
            again, _ = srv._uncertain_gate(srv_p(srv), resp, {}, [], last, st_u, None, state,
                                           [], False, True, True, None)
            self.assertEqual(again, "redo", "the last round number vetoed a redo with its allowance intact")
            self.assertEqual(st_u["redos"], 1)
            self.assertTrue(state.get("twin_no_watch"))
            self.assertNotIn("twin_watch", state)
        finally:
            run.close()

    def test_a_second_redo_is_still_refused(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act"})
        try:
            srv = run.proxy
            st_u = {"done": 0, "rids": set(), "max_idx": None, "redos": 1}
            resp = {"choices": [{"index": 0, "message": {"role": "assistant", "content": ""},
                                 "finish_reason": None}], "_twin_aborted": True}
            again, _ = srv._uncertain_gate(srv_p(srv), resp, {}, [], 0, st_u,
                                           None, {"twin_integrity": True}, [], False, False, True, None)
            self.assertEqual(again, "failed")
        finally:
            run.close()


def _sent(chunks) -> str:
    return "".join((c.get("choices") or [{}])[0].get("delta", {}).get("content") or ""
                   for c in chunks if isinstance(c, dict))


# ================================================= third review, functional HIGH 8: the qualifying terms
class TestTheExcerptCarriesTheQualifyingTerms(unittest.TestCase):
    """The candidate tuple mixed the terms that QUALIFIED a block back in with the common ones.

    The median hit then centred the excerpt on the common pair and the post-cut check counted that pair
    as evidence, so the answer was discarded and regenerated with an excerpt containing neither
    qualifying term. The qualifying set is now kept apart and checked against the surviving ARCHIVE text,
    the proxy's own truncation notice excluded.
    """

    maxDiff = None

    @staticmethod
    def archive(mgr_run, conv="c"):
        return None

    @staticmethod
    def eight_documents() -> list:
        """The review's own case: seven blocks with the COMMON pair, one with the qualifying terms far apart.

        The eighth is the only one that qualifies, on the distinct terms `alpha` and `beta`; the common
        pair `port token` sits far from each of them, in the middle. Every block is as big as the
        ordinary fixture's, which is what makes the masking archive it and hand its id to the model.
        """
        filler = ("service=payments replica=dbpay journal=wal port token shared=field\n") * 40
        docs = ["unrelated %d\n" % k + filler for k in range(8)]
        docs.append("alpha begins here\n" + filler + "port token middle\n" + filler + "beta ends here\n")
        docs += ["trailing %d\n" % k + filler for k in range(2)]   # keep the eighth block in HISTORY
        h = [{"role": "system", "content": "you are a coding agent"},
             {"role": "user", "content": "inspect the documents"}]
        for k, doc in enumerate(docs):
            h += [{"role": "assistant", "content": "", "tool_calls": [
                      {"id": "d%d" % k, "type": "function",
                       "function": {"name": "read", "arguments": json.dumps({"path": "d%d.txt" % k})}}]},
                  {"role": "tool", "tool_call_id": "d%d" % k, "content": doc},
                  {"role": "assistant", "content": "read %d" % k},
                  {"role": "user", "content": "go on %d" % k}]
        return h

    def test_the_qualifying_set_is_carried_separately(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)),
                  {"twin_uncertain": "act", "mask_trigger": 400, "mask_target": 200,
                   "min_mask_tokens": 10})
        try:
            mgr = run.proxy.mgr
            h = self.eight_documents()
            self.assertEqual(run.ask(over_history=h, question="which port?")[0], 200)
            msgs = h + [{"role": "user", "content": "which port?"}]
            hidden = hidden_ids(mgr, msgs)
            conv = mgr._twin_conv or mgr._conv
            cands = mgr.auto_candidates(conv, ["alpha", "beta", "port", "token"], hidden, set(), None,
                                        min_score=0.0, min_terms=2)
            self.assertTrue(cands, "the fixture hid nothing: the candidate shape cannot be checked")
            for c in cands:
                self.assertEqual(len(c), 9, "the candidate no longer carries its qualifying set")
                self.assertTrue(set(c[8]) <= set(c[7]))
            # the eighth document is the one that qualifies, and it qualifies on alpha/beta
            eighth = [c for c in cands if "alpha" in c[4]]
            if eighth:
                self.assertTrue({"alpha", "beta"} & set(eighth[0][8]),
                                "the qualifying terms are not the ones that paid for the threshold")
        finally:
            run.close()

    def test_an_excerpt_centred_on_the_common_pair_is_refused(self):
        """The whole counterexample, end to end: the excerpt must not stand in for the evidence.

        The old code centred the cut on the median of ALL matches — the common pair in the middle — and
        then counted that same pair as proof, so it discarded the answer and regenerated with an excerpt
        containing neither qualifying term. Either the excerpt carries `alpha`/`beta`, or no intervention.
        """
        run = Run(two_stage("the port is " + INVENTED, GOOD, low=(INVENTED,)),
                  {"twin_uncertain": "act", "twin_uncertain_min_score": 0.0,
                   "twin_uncertain_min_terms": 2, "twin_uncertain_k": 1,
                   "twin_uncertain_piece_tokens": 120,
                   "mask_trigger": 400, "mask_target": 200, "min_mask_tokens": 10})
        try:
            h = self.eight_documents()
            st, _, _ = run.ask(over_history=h, question="which port does alpha beta use?")
            self.assertEqual(st, 200)
            rec = run.events("twin_uncertain_recall")
            if not rec:
                return                       # no intervention at all: nothing was bought without evidence
            injected = "\n".join(Run.flat(p) for p in run.prompts()[1:])
            self.assertTrue("alpha" in injected or "beta" in injected,
                            "an excerpt was injected with none of the terms that qualified its block")
        finally:
            run.close()

    def test_a_cut_that_loses_the_qualifying_terms_refuses_the_block(self):
        """`piece_tokens` small enough that the excerpt cannot carry the evidence: no intervention."""
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)),
                  {"twin_uncertain": "act", "twin_uncertain_piece_tokens": 12})
        try:
            st, r, _ = run.ask()
            self.assertEqual(st, 200)
            self.assertEqual(run.events("twin_uncertain_recall"), [])
            self.assertEqual(r["choices"][0]["message"]["content"], BAD)
        finally:
            run.close()

    def test_a_zero_ceiling_injects_nothing_instead_of_six_hundred_tokens(self):
        """`0 or 600` selected the default against an explicit configuration."""
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)),
                  {"twin_uncertain": "act", "twin_uncertain_piece_tokens": 0})
        try:
            st, r, _ = run.ask()
            self.assertEqual(st, 200)
            self.assertEqual(run.events("twin_uncertain_recall"), [])
            self.assertEqual(r["choices"][0]["message"]["content"], BAD)
            skipped = [e for e in run.events("twin_uncertain_skipped")
                       if e.get("reason") == "piece_ceiling_zero"]
            self.assertTrue(skipped)
        finally:
            run.close()

    def test_an_intervention_that_does_happen_still_carries_its_evidence(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act"})
        try:
            st, r, _ = run.ask()
            self.assertEqual(st, 200)
            rec = run.events("twin_uncertain_recall")
            self.assertEqual(len(rec), 1)
            second = Run.flat(run.prompts()[1])
            self.assertIn(uncertain.HEAD_EN, second)
            for piece in rec[0].get("pieces") or ():
                self.assertTrue(piece.get("matched"))
            self.assertEqual(r["choices"][0]["message"]["content"], GOOD)
        finally:
            run.close()


# ======================================================= third review, functional HIGH 9: the n>1 bypass
class TestTheAlarmDoesNotArmOnMultipleChoices(unittest.TestCase):
    """The declared `n > 1` bypass was not in the code: the proxy added the fields, examined choice zero
    and replaced the WHOLE response, so the client lost its second choice and that choice's tool call."""

    maxDiff = None

    def policy(self):
        def p(body):
            return {"role": "assistant", "content": BAD, "_probs": probs_for(BAD, (INVENTED,)),
                    # declared test instrument: the second choice a real engine returns for n=2
                    "_alt": [{"role": "assistant", "content": "", "tool_calls": [
                        {"id": "x1", "type": "function",
                         "function": {"name": "read", "arguments": json.dumps({"path": "a.txt"})}}]}]}
        return p

    def ask_n2(self, run):
        h = history(10) + [{"role": "user", "content": ASK}]
        return run.proxy.chat({"model": "m", "messages": h, "tools": TOOLS, "max_tokens": 300, "n": 2},
                              emit=None)

    def test_the_fields_are_not_added_and_the_response_is_untouched(self):
        run = Run(self.policy(), {"twin_uncertain": "act"})
        try:
            st, r, _ = self.ask_n2(run)
            self.assertEqual(st, 200)
            for req in run.eng.requests:
                self.assertNotIn("logprobs", req)
                self.assertNotIn("top_logprobs", req)
            self.assertEqual(len(r["choices"]), 2, "the client's second choice was thrown away")
            self.assertEqual(r["choices"][0]["message"]["content"], BAD)
            self.assertTrue(r["choices"][1]["message"].get("tool_calls"))
            self.assertEqual(run.events("twin_uncertain_recall"), [])
            skip = [e for e in run.events("twin_uncertain_shape_skip")
                    if e.get("reason") == "multiple_choices"]
            self.assertEqual(len(skip), 1, skip)
            self.assertEqual(skip[0]["n"], 2)
        finally:
            run.close()

    def test_a_single_choice_request_on_the_same_proxy_still_acts(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act"})
        try:
            self.assertEqual(self.ask_n2(run)[0], 200)
            st, r, _ = run.ask(question="and now?")
            self.assertEqual(st, 200)
            self.assertTrue([req for req in run.eng.requests if req.get("logprobs") is True])
        finally:
            run.close()

    def test_the_gate_reads_the_parameter_defensively(self):
        # the gate resolves the engine's own spelling of the count (fourth review, P5), so it reads the
        # proxy instance; the defensive parsing of `n` it was written for is unchanged.
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act"})
        try:
            srv = run.proxy
            self.assertEqual(srv._uncertain_choices({}), 1)
            self.assertEqual(srv._uncertain_choices({"n": None}), 1)
            self.assertEqual(srv._uncertain_choices({"n": 0}), 1)
            self.assertEqual(srv._uncertain_choices({"n": "3"}), 3)
            self.assertEqual(srv._uncertain_choices({"n": "x"}), 1)
            self.assertEqual(srv._uncertain_choices({"n": 2}), 2)
        finally:
            run.close()

    def test_with_the_protocol_off_the_gate_writes_nothing(self):
        """Fourth review, protocol-off BLOCKER introduced by the previous repair.

        The gate used to be consulted before the mode and the capability were established, so an ordinary
        streaming request with `n: 2` and the protocol OFF wrote a `twin_uncertain_shape_skip` row that
        the release does not write. With the protocol off the journal must be the release's, byte for byte.
        """
        for over in ({"twin_uncertain": ""}, {"twin_uncertain": "act"}):
            with self.subTest(**over):
                run = Run(self.policy(), {**over, "twin_protocol": ""})
                try:
                    h = history(10) + [{"role": "user", "content": ASK}]
                    st, r, _ = run.proxy.chat({"model": "m", "messages": h, "tools": TOOLS,
                                               "max_tokens": 300, "n": 2, "stream": True},
                                              emit=lambda c: None)
                    self.assertEqual(st, 200)
                    self.assertEqual(run.events("twin_uncertain_shape_skip"), [],
                                     "the alarm wrote a journal row with the protocol off")
                    self.assertEqual([e for e in run.events() if "uncertain" in e["event"]], [])
                finally:
                    run.close()


# ========================================== third review, functional HIGH 10: the current turn's thought
class TestRegenerationKeepsTheReasoningOfTheTurnInProgress(unittest.TestCase):
    """With `chat_template_kwargs.preserve_thinking=false`, the alarm's own synthetic `user` insert became
    the last question `drop_thinking()` recognises, so the regeneration deleted the `reasoning_content`
    of the tool turn in progress — the very workflow the last-user handling exists to protect."""

    maxDiff = None

    def test_the_synthetic_insert_is_not_the_clients_last_question(self):
        keep = {"role": "assistant", "content": "", "reasoning_content": "current-plan",
                "tool_calls": [{"id": "c9", "type": "function",
                                "function": {"name": "read", "arguments": "{}"}}]}
        msgs = [{"role": "user", "content": "the real question"}, keep,
                {"role": "tool", "tool_call_id": "c9", "content": "result"}]
        insert = {"role": "user", "content": uncertain.HEAD_EN + " evidence"}
        whole = msgs + [insert]
        # without the identity: the insert passes for the last question and the plan is deleted
        naive = drop_thinking(whole)
        self.assertNotIn("reasoning_content", naive[1])
        # with it: exactly what the client asked to remove is removed, and nothing else
        kept = drop_thinking(whole, synthetic={id(insert)})
        self.assertEqual(kept[1].get("reasoning_content"), "current-plan")

    def test_the_tail_and_the_insert_are_both_excluded(self):
        keep = {"role": "assistant", "content": "", "reasoning_content": "plan"}
        insert = {"role": "user", "content": "evidence"}
        tail = {"role": "user", TWIN_STATE: True, "content": "state"}
        whole = [{"role": "user", "content": "q"}, keep, insert, tail]
        kept = drop_thinking(whole, synthetic={id(insert)})
        self.assertEqual(kept[1].get("reasoning_content"), "plan")

    def test_an_older_turns_reasoning_is_still_removed(self):
        old = {"role": "assistant", "content": "a", "reasoning_content": "old"}
        cur = {"role": "assistant", "content": "b", "reasoning_content": "new"}
        insert = {"role": "user", "content": "evidence"}
        whole = [old, {"role": "user", "content": "q"}, cur, insert]
        kept = drop_thinking(whole, synthetic={id(insert)})
        self.assertNotIn("reasoning_content", kept[0])
        self.assertEqual(kept[2].get("reasoning_content"), "new")

    def test_end_to_end_the_regenerated_prompt_keeps_the_current_plan(self):
        """The tool turn in progress comes AFTER the last real user question, as the review's case does."""
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act"})
        try:
            msgs = history(10) + [
                {"role": "user", "content": ASK},
                {"role": "assistant", "content": "", "reasoning_content": "current-plan",
                 "tool_calls": [{"id": "c9", "type": "function",
                                 "function": {"name": "read", "arguments": json.dumps({"path": "p"})}}]},
                {"role": "tool", "tool_call_id": "c9", "content": "the file says 47007"}]
            st, _, _ = run.proxy.chat({"model": "m", "messages": msgs, "tools": TOOLS, "max_tokens": 300,
                                       "chat_template_kwargs": {"preserve_thinking": False}}, emit=None)
            self.assertEqual(st, 200)
            # the first physical request preserves it, as intended
            first = run.eng.requests[0].get("messages") or []
            self.assertTrue([m for m in first if m.get("reasoning_content") == "current-plan"],
                            "the fixture lost the plan before the alarm even acted")
            if len(run.eng.requests) < 2:
                self.skipTest("no regeneration in this fixture: nothing to check")
            second = run.eng.requests[1].get("messages") or []
            self.assertTrue([m for m in second if m.get("reasoning_content") == "current-plan"],
                            "the regeneration deleted the reasoning of the tool turn in progress")
        finally:
            run.close()


# ============================================================ reopened limit: abort vs a finished answer
class TestAbortDoesNotThrowAwayAFinishedAnswer(unittest.TestCase):
    """A suspect token arriving in the SAME delta as `finish_reason` belongs to an answer the engine has
    already completed (a one-token `length` limit does exactly that on local vLLM): cutting there cost a
    whole generation for nothing. The early abort now requires that the engine be still generating."""

    maxDiff = None

    def test_a_low_token_with_the_finish_reason_is_not_cut(self):
        """The suspect token and `finish_reason="length"` arrive in the SAME delta.

        `tools=[]`: the abort watch is only armed on a text-only round (a round that can still produce a
        client tool call is drained), so without this the test would prove nothing about the watch.
        """
        from tests.test_uncertain_regressions import MemoryRun, delta
        run = MemoryRun(lambda n, b: [delta("42", prob=("42", 0.22, 0.20), end="length")],
                        twin_uncertain_abort=True)
        try:
            status, response, sent, _ = run.ask(tools=[])
            self.assertEqual(status, 200)
            # one generation, not two: the completed answer was not thrown away
            self.assertEqual(len(run.bodies), 1, "a completed answer was aborted and regenerated")
            self.assertEqual(run.events("twin_uncertain_redo"), [])
            self.assertEqual(response["choices"][0]["message"]["content"], "42")
            self.assertEqual(response["choices"][0]["finish_reason"], "length")
            self.assertEqual(sent, "42")
        finally:
            run.close()

    def test_a_low_token_while_the_engine_is_still_generating_is_still_cut(self):
        """The watch is not disabled: only a finished answer is protected."""
        from tests.test_uncertain_regressions import MemoryRun, delta
        run = MemoryRun(lambda n, b: ([delta("42", prob=("42", 0.22, 0.20)), delta(" more"),
                                       delta(end="stop")] if n == 1
                                      else [delta("whole"), delta(end="stop")]),
                        twin_uncertain_abort=True)
        try:
            status, response, _, _ = run.ask(tools=[])
            self.assertEqual(status, 200)
            self.assertEqual(len(run.bodies), 2, "the suspect token mid-generation was not acted on")
            self.assertEqual([e["reason"] for e in run.events("twin_uncertain_redo")],
                             ["abort_without_recall"])
            self.assertEqual(response["choices"][0]["message"]["content"], "whole")
        finally:
            run.close()


class TestTurnDecisionsSurviveThePerRoundRecomputation(unittest.TestCase):
    """Fourth review, regressions R1 and R2 of the third repair.

    Deriving the streaming flags again for every physical round (the third round's own repair of
    functional HIGH 1) undid two decisions that belong to the TURN, not to the round:

    * R1 — the hold and the abort were re-armed from the configured maximum after the turn's last
      intervention had already been spent, so a healthy second generation was cut and the single redo
      allowance was spent on it;
    * R2 — ``twin_integrity`` was cleared and the function returned early once the capability was lost
      mid-turn, so an incomplete round was reported to the client as a success with a null finish reason.

    These are unit tests on the state the streaming loop reads, which is exactly where the regression
    lives: the end-to-end behaviour of both flags is already covered by the alarm suite.
    """

    def _proxy(self, **over):
        from tests.test_uncertain_regressions import MemoryRun, delta
        run = MemoryRun(lambda n, b: [delta("x"), delta(end="stop")], **over)
        self.addCleanup(run.close)
        p = types.SimpleNamespace(conv="c", twin=True, tools=[])
        run.proxy._probs = "ask"
        return run.proxy, p

    def test_the_hold_is_not_rearmed_once_the_budget_is_spent(self):
        px, p = self._proxy(twin_uncertain="act", twin_uncertain_max_recalls=1,
                            twin_uncertain_abort=True)
        st, body, body_r = {}, {"model": "m", "messages": []}, {"logprobs": True}
        px._uncertain_stream_state(p, st, body, body_r, left=1)
        self.assertTrue(st.get("twin_hold"), "the first round must be able to hold")
        self.assertTrue(st.get("twin_watch"))
        px._uncertain_stream_state(p, st, body, body_r, left=0)
        self.assertIsNone(st.get("twin_hold"), "the hold was re-armed with no intervention left")
        self.assertIsNone(st.get("twin_watch"), "the abort was re-armed with no intervention left")
        self.assertTrue(st.get("twin_probs"), "the round must still collect the probabilities")

    def test_the_integrity_decision_is_latched_for_the_turn(self):
        px, p = self._proxy(twin_uncertain="act", twin_uncertain_max_recalls=1)
        st, body = {}, {"model": "m", "messages": []}
        px._uncertain_stream_state(p, st, body, {"logprobs": True}, left=1)
        self.assertTrue(st.get("twin_integrity"))
        # the capability is lost mid-turn: the next round goes out with no fields at all
        px._uncertain_stream_state(p, st, body, {"model": "m"}, left=1)
        self.assertIsNone(st.get("twin_probs"), "a fieldless round must not collect")
        self.assertTrue(st.get("twin_integrity"),
                        "a partial round would be reported as a success after the downgrade")
        # and with the alarm never armed at all, integrity is not invented
        st2 = {}
        px._uncertain_stream_state(p, st2, body, {"model": "m"}, left=1)
        self.assertIsNone(st2.get("twin_integrity"))

    def test_the_watch_stays_off_after_a_cut_round(self):
        px, p = self._proxy(twin_uncertain="act", twin_uncertain_max_recalls=1,
                            twin_uncertain_abort=True)
        st, body, body_r = {"twin_no_watch": True}, {"model": "m", "messages": []}, {"logprobs": True}
        px._uncertain_stream_state(p, st, body, body_r, left=1)
        self.assertIsNone(st.get("twin_watch"))
        self.assertTrue(st.get("twin_hold"), "only the watch is disabled by a previous cut")

    def test_the_second_generation_is_live_after_the_last_intervention(self):
        """Fourth review R1, the functional reviewer's own reproduction, end to end.

        One intervention configured and spent on the first generation. The second generation opens with a
        locally suspect token and then goes on to a complete, correct answer. Nothing can replace it any
        more, so it must stream LIVE and in full. The published head cut it, journalled a budget skip,
        spent the single redo on it and published a third generation instead.
        """
        from tests.test_uncertain_regressions import MemoryRun, delta, text
        from tests.test_uncertain_alarm import BAD, INVENTED
        seen = []

        def scenario(n, body):
            seen.append(n)
            if n == 1:
                return text(BAD, low=(INVENTED,)) + [delta(end="stop")]
            if n == 2:
                return ([delta("42", prob=("42", 0.22, 0.20)), delta(" is correct"),
                         delta(end="stop")])
            return [delta("third generation"), delta(end="stop")]

        run = MemoryRun(scenario, twin_uncertain_max_recalls=1, twin_uncertain_abort=True,
                        max_recall_rounds=4)
        try:
            status, response, sent, _ = run.ask(tools=[])
            self.assertEqual(status, 200)
            self.assertEqual(len(run.bodies), 2,
                             "a third generation was requested: the spent budget re-armed the abort")
            self.assertEqual(response["choices"][0]["message"]["content"], "42 is correct")
            self.assertEqual(sent, "42 is correct", "the healthy second generation was not streamed live")
            self.assertEqual(run.events("twin_uncertain_redo"), [],
                             "the single redo allowance was spent on a healthy answer")
        finally:
            run.close()
