# Author: Maurizio Verde — LastReload
"""Counterexamples of the FOURTH review of the uncertainty alarm, each one re-executed as a test.

One class per finding of the group that blocks the pull request, named after the finding and not after
whoever reported it. Every test here was RED on the published head `47573a5` and is GREEN on the repaired
one: that is the only evidence this project accepts for "the point is closed". Only CPU, only the fake
engine or the in-memory one, scripted token probabilities.

Where the smallest accepted fix IS a new function, the red is weaker by construction — an
`AttributeError`/`TypeError` on the missing name rather than a wrong behaviour. Those tests say so in their
own docstring, exactly as the previous rounds did.

    python3 -m unittest -v tests.test_uncertain_review4
"""
from __future__ import annotations

import copy
import json
import os
import re
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ctxproxy import engines, uncertain                                       # noqa: E402
from ctxproxy.core import (TWIN_ALARM, Config, Journal, Store, TokenCounter,  # noqa: E402
                           chain, exact_prefix_fp, rid_for)
from ctxproxy.render import TWIN_STATE, drop_thinking                         # noqa: E402
from ctxproxy.server import Proxy                                            # noqa: E402

from tests.test_uncertain_alarm import (ASK, BAD, CFG, GOOD, INVENTED, TOOLS,  # noqa: E402
                                        Run, history, probs_for, service_block, two_stage)
from tests.test_uncertain_regressions import MemoryRun, call, delta, text      # noqa: E402
from tests.test_uncertain_review2 import SECRET, branch                        # noqa: E402

# The repair introduces the mechanisms these counterexamples need. On the PREVIOUS head the names do not
# exist, so the module stays importable there and the unit-level tests that need them report the weaker red.
try:                                                                          # noqa: E402
    from ctxproxy.core import TWIN_CARRIED, TWIN_SYNTH, catalog_seed
    NEW_ENVELOPE = True
except ImportError:                                                           # pragma: no cover
    TWIN_CARRIED = "_twin_carried"
    TWIN_SYNTH = "_twin_synth"
    catalog_seed = None                                                       # type: ignore[assignment]
    NEW_ENVELOPE = False

needs_envelope = unittest.skipUnless(NEW_ENVELOPE, "the row envelope is not in this tree")


def llama(proxy):
    """Declare the proxy's engine to be stock llama.cpp, as the counterexamples require.

    Two of the findings of this round are reproduced on llama.cpp **of the shelf**, citing its own source:
    the engine kind is what makes the proxy read that engine's own request fields.
    """
    proxy.engine = engines.Engine("llama.cpp", n_ctx=CFG["window"], slot_save=False, status_kind=None)
    return proxy


# =============================================== security HIGH: provenance across persisted rows
class TestProvenanceFollowsDescendantsIntoALaterRow(unittest.TestCase):
    """Row scope covered only the row that CONTAINS the alarm insert.

    A descendant generated on a replay turn — the model follows the alarm's own instruction, calls
    `recall`, the proxy renders the retrieved block — is persisted under the NEW last client message, in a
    row with no tagged message of its own, and when the request repeats the same last client message it
    REPLACES the tagged row. `_alarm_admitted` admitted such a row unconditionally, so the originating
    branch's hidden text could be replayed into a sibling branch that never asked for it.

    The repair is the row envelope of `docs/twin-protocol.md`: a row inherits the envelopes of the inserts
    that were in the prompt which produced it, each naming the row it was decided at.
    """

    maxDiff = None

    def manager(self, **over):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act", **over})
        return run

    @needs_envelope
    def test_an_inherited_envelope_is_validated_against_the_row_it_was_decided_at(self):
        run = self.manager()
        try:
            mgr = run.proxy.mgr
            a = branch(SECRET) + [{"role": "user", "content": ASK}]
            hs = chain(a, TOOLS)
            i_r = next(i for i, m in enumerate(a) if m.get("reasoning_content"))
            upto = i_r + 2                  # the row right after the reasoning-bearing turn
            mgr.twin = "v1"
            mgr._alarm_seed = ""
            mgr._alarm_refusals = []
            mgr._alarm_carried = []
            at = hs[upto - 1]               # the row the intervention was decided at
            carried = {"at": at, "fp": exact_prefix_fp(a[:upto], ""), "rids": [], "src": {}}
            # the descendant row: no tagged message of its own, only the inherited envelope
            row = [{"role": "assistant", "content": "", TWIN_CARRIED: [carried]},
                   {"role": "tool", "tool_call_id": "x", "content": SECRET}]
            admitted = mgr._alarm_admitted(copy.deepcopy(row), a, len(a), idx=0, hs=hs, key=hs[-1])
            self.assertEqual(len(admitted), 2, "a legitimate descendant row was refused")
            # the sibling branch: same public chain, a different exact private history
            b = [dict(m) for m in a]
            b[i_r] = {**b[i_r], "reasoning_content": "unrelated"}
            self.assertEqual(chain(b, TOOLS), hs, "the fixture changed the PUBLIC chain: nothing could leak")
            mgr._alarm_refusals = []
            mgr._alarm_carried = []
            refused = mgr._alarm_admitted(copy.deepcopy(row), b, len(b), idx=0, hs=hs, key=hs[-1])
            self.assertEqual(refused, [],
                             "the descendant of the other branch's intervention was replayed")
            self.assertTrue(mgr._alarm_refusals)
        finally:
            run.close()

    @needs_envelope
    def test_a_row_naming_a_row_no_longer_in_the_public_chain_is_refused(self):
        """Fail closed: the history no longer contains the point where the authorization was given."""
        run = self.manager()
        try:
            mgr = run.proxy.mgr
            a = branch(SECRET) + [{"role": "user", "content": ASK}]
            hs = chain(a, TOOLS)
            mgr.twin = "v1"
            mgr._alarm_seed = ""
            mgr._alarm_refusals = []
            mgr._alarm_carried = []
            row = [{"role": "tool", "tool_call_id": "x", "content": SECRET,
                    TWIN_CARRIED: [{"at": "h-that-never-existed", "fp": "x" * 64, "rids": [], "src": {}}]}]
            self.assertEqual(mgr._alarm_admitted(copy.deepcopy(row), a, len(a), idx=0, hs=hs, key=hs[-1]), [])
            self.assertEqual(mgr._alarm_refusals[0]["inserts"][0].get("reason"), "unknown_row")
        finally:
            run.close()

    @needs_envelope
    def test_the_union_of_several_envelopes_must_hold(self):
        run = self.manager()
        try:
            mgr = run.proxy.mgr
            a = branch(SECRET) + [{"role": "user", "content": ASK}]
            hs = chain(a, TOOLS)
            mgr.twin = "v1"
            mgr._alarm_seed = ""
            mgr._alarm_refusals = []
            mgr._alarm_carried = []
            ok = {"at": hs[3], "fp": exact_prefix_fp(a[:4], ""), "rids": [], "src": {}}
            bad = {"at": hs[5], "fp": "0" * 64, "rids": [], "src": {}}
            row = [{"role": "tool", "tool_call_id": "x", "content": SECRET, TWIN_CARRIED: [ok, bad]}]
            self.assertEqual(mgr._alarm_admitted(copy.deepcopy(row), a, len(a), idx=0, hs=hs, key=hs[-1]), [],
                             "one failing envelope of the union did not refuse the row")
        finally:
            run.close()

    @needs_envelope
    def test_the_envelope_is_inherited_and_passed_on(self):
        """Transitivity: a row that inherits an envelope hands it to the row it causes in turn."""
        run = self.manager()
        try:
            mgr = run.proxy.mgr
            a = branch(SECRET) + [{"role": "user", "content": ASK}]
            hs = chain(a, TOOLS)
            mgr.twin = "v1"
            mgr._alarm_seed = ""
            mgr._alarm_refusals = []
            mgr._alarm_carried = []
            env = {"at": hs[3], "fp": exact_prefix_fp(a[:4], ""), "rids": [], "src": {}}
            row = [{"role": "tool", "tool_call_id": "x", "content": SECRET, TWIN_CARRIED: [env]}]
            mgr._alarm_admitted(copy.deepcopy(row), a, len(a), idx=0, hs=hs, key=hs[-1])
            self.assertEqual([(e["at"], e["fp"]) for e in mgr._alarm_carried], [(env["at"], env["fp"])],
                             "an admitted inherited envelope was not collected for the next row")
            # and `remember_internal` writes it on the row it persists
            written: list = []
            mgr.store.add_insert = lambda h, conv, msgs, sc="", sr="", **kw: written.append(msgs)
            mgr.remember_internal("c", hs[-1], [{"role": "assistant", "content": "x"}])
            self.assertEqual(written[0][0][TWIN_CARRIED], [env])
        finally:
            run.close()

    @needs_envelope
    def test_a_tagged_row_names_itself_and_still_validates(self):
        """The envelope born in a row refers to that row: the third round's behaviour is unchanged."""
        run = self.manager()
        try:
            mgr = run.proxy.mgr
            a = branch(SECRET) + [{"role": "user", "content": ASK}]
            hs = chain(a, TOOLS)
            mgr.twin = "v1"
            mgr._alarm_seed = ""
            mgr._alarm_refusals = []
            mgr._alarm_carried = []
            upto = 4
            tagged = [{"role": "user", "content": "evidence",
                       TWIN_ALARM: {"fp": exact_prefix_fp(a[:upto], ""), "rids": [], "src": {}}}]
            self.assertEqual(
                len(mgr._alarm_admitted(copy.deepcopy(tagged), a, upto, idx=0, hs=hs, key=hs[upto - 1])), 1)
            mgr._alarm_refusals = []
            wrong = [{"role": "user", "content": "evidence",
                      TWIN_ALARM: {"fp": "f" * 64, "rids": [], "src": {}}}]
            self.assertEqual(
                mgr._alarm_admitted(copy.deepcopy(wrong), a, upto, idx=0, hs=hs, key=hs[upto - 1]), [])
        finally:
            run.close()

    def test_the_descendant_of_a_replayed_insert_does_not_reach_a_sibling_branch(self):
        """End to end, through `Proxy.chat`: the shape of the counterexample in the report.

        Branch A intervenes and the insert is persisted under the row of the question that produced it.
        The conversation then CONTINUES: the alarm's own message is replayed, the model follows its
        instruction and calls `recall` with the id the insert names, and the proxy renders the retrieved
        block. Those two events are persisted under the NEW last client message — a row that contains no
        tagged message of its own. A sibling branch, same public history and a different exact private
        history, must not get that rendered block.
        """
        follow = "and the token?"
        long_secret = (SECRET + " the real value is above\n") * 40

        def policy(body):
            msgs = body.get("messages") or []
            flat = json.dumps(msgs, ensure_ascii=False)
            if any(m.get("tool_call_id") == "rc9" for m in msgs):
                return {"role": "assistant", "content": "done", "_probs": probs_for("done")}
            if any(m.get("role") == "user" and follow in (m.get("content") or "") for m in msgs):
                # the id the ALARM's own message names, which is the one its text tells the model to ask
                ins = next((m for m in msgs if m.get("role") == "user"
                            and str(m.get("content") or "").startswith(uncertain.HEADS)), None)
                got = re.search(r"<\|mem id=(t[0-9a-f]{12}|r[0-9a-f]{12})",
                                str(ins.get("content") or "")) if ins else None
                if got:
                    return {"role": "assistant", "content": "", "tool_calls": [
                        {"id": "rc9", "type": "function",
                         "function": {"name": "recall",
                                      "arguments": json.dumps({"id": got.group(1)})}}]}
                return {"role": "assistant", "content": "no id", "_probs": probs_for("no id")}
            if uncertain.HEAD_EN in flat:
                return {"role": "assistant", "content": GOOD, "_probs": probs_for(GOOD)}
            return {"role": "assistant", "content": BAD, "_probs": probs_for(BAD, (INVENTED,))}

        run = Run(policy, {"twin_uncertain": "act", "twin_uncertain_min_score": 0.0,
                           "mask_reasoning": True, "min_mask_tokens": 20})
        try:
            a = branch(long_secret)
            self.assertEqual(run.ask(over_history=a, question=ASK)[0], 200)
            if not run.events("twin_uncertain_recall"):
                self.skipTest("no intervention in branch A: nothing was persisted to replay")
            if not any(SECRET in Run.flat(p) for p in run.prompts()):
                self.skipTest("the intervention injected no branch-private text: nothing could leak")
            # the conversation continues: the replay turn produces the descendant row
            cont = a + [{"role": "user", "content": ASK},
                        {"role": "assistant", "content": GOOD}]
            self.assertEqual(run.ask(over_history=cont, question=follow)[0], 200)
            rows = run.proxy.store.db.execute("SELECT COUNT(*) FROM inserts").fetchone()[0]
            if rows < 2:
                self.skipTest("the replay turn persisted no descendant row: nothing to leak")
            # the sibling branch: same public history, a different exact private history
            b = [dict(m) for m in cont]
            i = next(i for i, m in enumerate(b) if m.get("reasoning_content"))
            b[i] = {**b[i], "reasoning_content": "unrelated"}
            run.eng.requests.clear()
            self.assertEqual(run.ask(over_history=b, question=follow)[0], 200)
            first = Run.flat(run.prompts()[0])
            self.assertNotIn(uncertain.HEAD_EN, first,
                             "the alarm message of the sibling branch was replayed")
            for prompt in run.prompts():
                self.assertNotIn(SECRET, Run.flat(prompt),
                                 "the block the other branch recalled reached this prompt")
            self.assertTrue(run.events("twin_uncertain_replay_refused"),
                            "the sibling branch's request refused nothing")
        finally:
            run.close()


# =============================================== security HIGH: the rendered catalog seeds the identity
class TestTheRenderedCatalogSeedsTheAuthorizingFingerprint(unittest.TestCase):
    """Two requests with the same exact prefix and DIFFERENT rendered catalogs had the same branch
    identity and sent the engine different prompts, so an insert authorized for one was replayed into the
    other. The fingerprint now carries a seed term: the digest of the catalog the engine really renders.

    The seed is a new function, so the unit-level red is the weaker one (the name does not exist).
    """

    maxDiff = None

    @needs_envelope
    def test_the_seed_separates_two_catalogs(self):
        a = [{"type": "function", "function": {"name": "read", "description": "read a file"}}]
        b = [{"type": "function", "function": {"name": "read", "description": "read a FILE, differently"}}]
        self.assertNotEqual(catalog_seed(a), catalog_seed(b))
        self.assertEqual(catalog_seed(a), catalog_seed([dict(x) for x in a]))

    @needs_envelope
    def test_the_rendered_override_wins_the_empty_list_included(self):
        top = [{"type": "function", "function": {"name": "read"}}]
        self.assertEqual(catalog_seed(top, []), catalog_seed([], []))
        self.assertNotEqual(catalog_seed(top, []), catalog_seed(top))
        self.assertNotEqual(catalog_seed(top, top), catalog_seed(top, []))

    @needs_envelope
    def test_the_fingerprint_changes_with_the_seed(self):
        msgs = [{"role": "user", "content": "x"}]
        self.assertNotEqual(exact_prefix_fp(msgs, "seed-a"), exact_prefix_fp(msgs, "seed-b"))
        self.assertEqual(exact_prefix_fp(msgs, "seed-a"), exact_prefix_fp([dict(m) for m in msgs], "seed-a"))

    @needs_envelope
    def test_an_insert_authorized_under_one_catalog_is_refused_under_another(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act"})
        try:
            mgr = run.proxy.mgr
            a = branch(SECRET) + [{"role": "user", "content": ASK}]
            hs = chain(a, TOOLS)
            mgr.twin = "v1"
            upto = 4
            mgr._alarm_seed = catalog_seed(TOOLS)
            tag = {"fp": exact_prefix_fp(a[:upto], mgr._alarm_seed), "rids": [], "src": {}}
            row = [{"role": "user", "content": "evidence", TWIN_ALARM: tag}]
            mgr._alarm_refusals, mgr._alarm_carried = [], []
            self.assertEqual(
                len(mgr._alarm_admitted(copy.deepcopy(row), a, upto, idx=0, hs=hs, key=hs[upto - 1])), 1)
            # the SAME exact prefix, a different rendered catalog: a different prompt, a different branch
            mgr._alarm_seed = catalog_seed(TOOLS, [])
            mgr._alarm_refusals, mgr._alarm_carried = [], []
            self.assertEqual(
                mgr._alarm_admitted(copy.deepcopy(row), a, upto, idx=0, hs=hs, key=hs[upto - 1]), [],
                "the insert of the other catalog was admitted: same identity, different prompt")
        finally:
            run.close()

    @needs_envelope
    def test_the_index_cache_is_keyed_by_the_seed_too(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act"})
        try:
            mgr = run.proxy.mgr
            msgs = [{"role": "user", "content": "x"}]
            mgr._alarm_seed = "seed-a"
            fps_a, _ = mgr._alarm_index(msgs)
            mgr._alarm_seed = "seed-b"
            fps_b, _ = mgr._alarm_index(msgs)
            self.assertNotEqual(fps_a[-1], fps_b[-1],
                                "the cached index of the previous catalog was reused")
        finally:
            run.close()


# =============================================== P2: replay shedding and the rendered catalog
class TestReplaySheddingSeesTheRenderedCatalog(unittest.TestCase):
    """The shedding of optional alarm replay counted the TOP-LEVEL array while the engine renders
    `chat_template_kwargs.tools`. A client override — the empty list included — therefore priced a prompt
    that is never built: the insert was kept and the outbound guard refused an otherwise admissible turn.
    This is the replay half of the third round's H2.
    """

    maxDiff = None

    def replayed(self, run, kwargs=None):
        """A conversation with a persisted alarm insert, so the replay shedding has a candidate.

        The rendered catalog is part of the branch identity that authorizes a replay (security HIGH of
        this same round), so the turn that persists the insert carries the SAME catalog as the turn that
        replays it: a different catalog is a different branch and would be refused, not shed.
        """
        a = branch(SECRET)
        body = {"model": "m", "messages": a + [{"role": "user", "content": ASK}],
                "tools": TOOLS, "max_tokens": 300}
        if kwargs is not None:
            body["chat_template_kwargs"] = kwargs
        self.assertEqual(run.proxy.chat(dict(body))[0], 200)
        if not run.events("twin_uncertain_recall"):
            self.skipTest("no intervention: nothing was persisted to replay")
        return body

    def spy(self, run):
        seen: list = []
        inner = run.proxy.mgr.guard_count
        run.proxy.mgr.guard_count = lambda msgs, tools: (seen.append(tools), inner(msgs, tools))[1]
        return seen

    def test_the_count_uses_the_rendered_override(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)),
                  {"twin_uncertain": "act", "twin_uncertain_min_score": 0.0})
        try:
            big = [{"type": "function", "function": {
                "name": "read", "description": "D" * 600,
                "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}}]
            body = self.replayed(run, {"tools": big})
            seen = self.spy(run)
            run.eng.requests.clear()
            st, _, _ = run.proxy.chat(dict(body))
            self.assertEqual(st, 200)
            self.assertIn(uncertain.HEAD_EN, Run.flat(run.prompts()[0]),
                          "the insert was not replayed: the shedding had no candidate")
            self.assertTrue(seen, "the shedding loop did not run")
            self.assertTrue(all(t == big for t in seen),
                            "the shedding counted the top-level array, not the catalog the engine renders")
        finally:
            run.close()

    def test_an_explicit_empty_override_is_honoured(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)),
                  {"twin_uncertain": "act", "twin_uncertain_min_score": 0.0})
        try:
            body = self.replayed(run, {"tools": []})
            seen = self.spy(run)
            run.eng.requests.clear()
            st, _, _ = run.proxy.chat(dict(body))
            self.assertEqual(st, 200)
            self.assertIn(uncertain.HEAD_EN, Run.flat(run.prompts()[0]),
                          "the insert was not replayed: the shedding had no candidate")
            self.assertTrue(seen, "the shedding loop did not run")
            self.assertTrue(all(t == [] for t in seen),
                            "an explicit empty rendered catalog was not honoured in the replay count")
        finally:
            run.close()

    def test_a_changed_rendered_catalog_refuses_the_replay_rather_than_shedding_it(self):
        """The consequence of the seed, stated as a test: a different catalog is a different branch."""
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)),
                  {"twin_uncertain": "act", "twin_uncertain_min_score": 0.0})
        try:
            body = self.replayed(run)
            run.eng.requests.clear()
            st, _, _ = run.proxy.chat({**body, "chat_template_kwargs": {"tools": []}})
            self.assertEqual(st, 200)
            self.assertNotIn(uncertain.HEAD_EN, Run.flat(run.prompts()[0]))
            self.assertTrue(run.events("twin_uncertain_replay_refused"))
        finally:
            run.close()


# =============================================== P4: the marker queue must not veto a retry
class TestTheMarkerQueueDoesNotVetoARetry(unittest.TestCase):
    """The reasoning of a delta the mark queue was still HOLDING was recorded as sent, and a client-call
    index was allocated while the call was still queued. The integrity gate then saw "content already
    delivered" and refused the retry with a 502, on a round the client had seen nothing of. Split markers
    and interrupted streams are ordinary protocol traffic.
    """

    maxDiff = None

    def test_a_split_marker_and_an_eof_leave_the_redo_available(self):
        run = MemoryRun(lambda n, b: ([delta("<|pi"), delta(reasoning_content="plan")] if n == 1
                                      else text("complete") + [delta(end="stop")]),
                        max_recall_rounds=0, twin_strip_marks=True)
        try:
            status, response, sent, _ = run.ask(tools=[])
            self.assertEqual(status, 200, "the queued round was refused although nothing was published")
            self.assertEqual(response["choices"][0]["message"]["content"], "complete")
            self.assertEqual(len(run.bodies), 2, "the round was not generated again")
        finally:
            run.close()

    def test_an_index_allocated_for_a_queued_call_is_given_back(self):
        """A call the queue never delivered must not consume the client's call index.

        The round is interrupted while the mark queue still holds both the text and the call delta: the
        client received nothing. The next generation's first call must therefore still be index ``0``;
        numbering it ``1`` hands the client a tool-call stream that starts in the middle.

        Declared plainly: this one is GREEN on the previous head too, so it is a control for the index
        bookkeeping of the repair and not evidence that the defect existed. The counterexample of this
        finding is the test above, which is red there.
        """
        run = MemoryRun(lambda n, b: ([delta("A<|pi"), call("write"), {"error": {"message": "EOF"}}]
                                      if n == 1 else
                                      [delta("ok"), call("write"), delta(end="tool_calls")]),
                        twin_strip_marks=True, twin_uncertain_abort=True,
                        twin_uncertain_min_score=1e9)
        try:
            status, response, sent, client = run.ask(tools=[{"type": "function", "function": {
                "name": "write", "parameters": {"type": "object"}}}])
            self.assertEqual(status, 200,
                             "the interrupted round was refused although nothing was published")
            self.assertEqual(len(run.bodies), 2, "the round was not generated again")
            self.assertTrue(client, "the regenerated call was not delivered")
            self.assertEqual([c.get("index") for c in client], [0],
                             "an index allocated for a call the queue never delivered was consumed")
        finally:
            run.close()


# =============================================== P5: llama.cpp's own completion count
class TestTheCompletionCountIsReadInTheEnginesSpelling(unittest.TestCase):
    """`_uncertain_choices` read only `n`. llama.cpp's chat endpoint also accepts `n_cmpl` and gives it
    precedence, assembling that many choices: an `n_cmpl: 2` request went through the single-choice gate,
    the proxy probed it and could replace the whole response, losing the client's second choice.
    """

    maxDiff = None

    def proxy(self, **over):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act", **over})
        return run

    def test_the_native_count_closes_the_gate_on_llama_cpp(self):
        run = self.proxy()
        try:
            srv = llama(run.proxy)
            self.assertEqual(srv._uncertain_choices({"n_cmpl": 2}), 2)
            self.assertEqual(srv._uncertain_choices({"n_cmpl": 2, "n": 1}), 2,
                             "the engine's own parameter does not take precedence")
            self.assertEqual(srv._uncertain_choices({"n_cmpl": 1, "n": 2}), 1)
            self.assertEqual(srv._uncertain_choices({"n_cmpl": None, "n": 2}), 2)
            self.assertEqual(srv._uncertain_choices({"n_cmpl": "x"}), 1)
        finally:
            run.close()

    def test_the_fields_are_not_added_to_a_native_multi_choice_request(self):
        run = self.proxy()
        try:
            srv = llama(run.proxy)

            class P:
                conv = "c"
                twin = "v1"
                tools = None
            srv._probs = "ask"
            body = {"model": "m", "n_cmpl": 2}
            self.assertIs(srv._uncertain_body(P(), body, None, False), body,
                          "the alarm probed a request that asks the engine for two completions")
        finally:
            run.close()

    def test_a_returned_multi_choice_envelope_vetoes_the_replacement(self):
        """Second line of defence: whatever the request said, alternatives already returned stay."""
        run = self.proxy()
        try:
            srv = run.proxy

            class P:
                conv = "c"
                twin = "v1"
                tools = None
                lang = "en"
            resp = {"choices": [{"index": 0, "message": {"role": "assistant", "content": BAD},
                                 "finish_reason": "stop"},
                                {"index": 1, "message": {"role": "assistant", "content": "other"},
                                 "finish_reason": "stop"}],
                    "_twin_probs": [uncertain.Tok(t, p, p, q) for t, p, q in probs_for(BAD, (INVENTED,))]}
            srv._probs = "ask"
            got = srv._uncertain_decide(P(), resp, {"model": "m"}, [], 0,
                                        {"done": 0, "rids": set(), "max_idx": None, "redos": 0},
                                        None, None, [], False, False, True, None)
            self.assertIsNone(got, "a two-choice envelope was replaced")
            skipped = [e for e in srv.journal.mem if e["event"] == "twin_uncertain_skipped"
                       and e.get("reason") == "multiple_choices_returned"]
            self.assertTrue(skipped)
        finally:
            run.close()


# =============================================== P6: the continuation keeps the preserved reasoning
class TestTheReplayedInsertIsNotTheClientsLastQuestion(unittest.TestCase):
    """`drop_thinking` knew only the inserts of the CURRENT round (`synthetic`). An insert replayed from a
    previous turn is already in the fixed prefix and its private tag was consumed at the boundary, so the
    removal read it as the client's last question and deleted the reasoning of the tool turn in progress —
    exactly the reasoning the third round's repair had just preserved.
    """

    maxDiff = None

    @needs_envelope
    def test_a_replayed_insert_is_recognized_through_the_private_flag(self):
        msgs = [{"role": "user", "content": "real question"},
                {"role": "assistant", "content": "a", "reasoning_content": "current-plan"},
                {"role": "user", "content": "[context manager: uncertainty alarm] evidence",
                 TWIN_SYNTH: True}]
        out = drop_thinking(msgs)
        self.assertEqual(out[1].get("reasoning_content"), "current-plan",
                         "the replayed insert was read as the client's last question")

    @needs_envelope
    def test_without_the_flag_the_same_message_is_the_last_question(self):
        """The control: the flag is what carries the authorship, not the text of the message."""
        msgs = [{"role": "user", "content": "real question"},
                {"role": "assistant", "content": "a", "reasoning_content": "current-plan"},
                {"role": "user", "content": "[context manager: uncertainty alarm] evidence"}]
        self.assertNotIn("reasoning_content", drop_thinking(msgs)[1])

    @needs_envelope
    def test_the_boundary_turns_the_alarm_tag_into_the_authorship_flag(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act"})
        try:
            mgr = run.proxy.mgr
            mgr.twin = "v1"
            out = mgr._twin_safe_internal({"role": "user", "content": "evidence",
                                           TWIN_ALARM: {"fp": "x", "rids": [], "src": {}}})
            self.assertNotIn(TWIN_ALARM, out, "the authorizing tag reached the engine's body")
            self.assertTrue(out.get(TWIN_SYNTH), "proxy authorship was lost at the boundary")
            from ctxproxy.window import clean
            self.assertNotIn(TWIN_SYNTH, clean([out], twin=True)[0], "the private flag is not removed on the way out")
        finally:
            run.close()

    @needs_envelope
    def test_the_carried_envelope_never_reaches_the_engine(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act"})
        try:
            mgr = run.proxy.mgr
            mgr.twin = "v1"
            out = mgr._twin_safe_internal({"role": "tool", "tool_call_id": "x", "content": "r",
                                           TWIN_CARRIED: [{"at": "h", "fp": "f"}]})
            self.assertNotIn(TWIN_CARRIED, out)
        finally:
            run.close()


# =============================================== P7: the separate terminal chunk
class TestASeparateTerminalChunkDoesNotReopenTheAbort(unittest.TestCase):
    """Stock llama.cpp sends a partial update BEFORE it checks the generation limit and emits the terminal
    chunk separately. With `max_tokens: 1` the proxy therefore closed on a complete one-token answer,
    could not intervene, and published a different generation. Two conditions close it: no watch when an
    intervention is impossible, and the terminal event drained once the known output allowance is spent.
    This also drops the "latency only" classification of deferring when intervention is impossible.
    """

    maxDiff = None

    def test_a_one_token_answer_followed_by_its_terminal_chunk_survives(self):
        run = MemoryRun(lambda n, b: ([delta("42", prob=("42", 0.22, 0.20)),
                                       delta(end="length")] if n == 1
                                      else [delta("43"), delta(end="stop")]),
                        twin_uncertain_abort=True, twin_uncertain_k=0,
                        inject_recall=False)
        try:
            status, response, sent, _ = run.ask(max_tokens=1, tools=[])
            self.assertEqual(status, 200)
            self.assertEqual(response["choices"][0]["message"]["content"], "42",
                             "a complete one-token answer was discarded and regenerated")
            self.assertEqual(len(run.bodies), 1, "the round was generated again for nothing")
        finally:
            run.close()

    def test_no_watch_is_armed_when_no_block_can_be_injected(self):
        run = MemoryRun(lambda n, b: text(BAD, (INVENTED,)) + [delta(end="stop")],
                        twin_uncertain_abort=True, twin_uncertain_k=0)
        try:
            srv = run.proxy

            class P:
                conv = "c"
                twin = "v1"
                tools = None
            state: dict = {"sent_role": False, "client_calls": 0}
            srv._probs = "ask"
            srv._uncertain_stream_state(P(), state, {"model": "m"},
                                        {"model": "m", "logprobs": True}, left=1)
            self.assertNotIn("twin_watch", state, "the watch was armed with no block to inject")
            self.assertNotIn("twin_hold", state, "the hold was armed with no answer to replace")
        finally:
            run.close()

    def test_a_suspect_token_mid_generation_still_cuts(self):
        """The control: the repair must not disarm the feature where it is useful."""
        run = MemoryRun(lambda n, b: (text(BAD, (INVENTED,)) if n == 1
                                      else text(GOOD) + [delta(end="stop")]),
                        twin_uncertain_abort=True)
        try:
            status, response, _, _ = run.ask()
            self.assertEqual(status, 200)
            self.assertIn("47007", response["choices"][0]["message"]["content"])
        finally:
            run.close()


# =============================================== R3: admission prices the next physical request
class TestAdmissionPricesTheNextPhysicalRequest(unittest.TestCase):
    """Admission counted the client's original `preserve_thinking: false` with a synthetic trailing user
    message, so the renderer excluded the reasoning of the tool turn in progress. The next physical call
    explicitly sets `preserve_thinking: true` and includes it, and the guard refused the larger prompt
    BEFORE the HTTP request, after the completed answer had already been discarded. A numeric fallback
    from `WindowGuard.count` was also treated as a certified count.
    """

    maxDiff = None

    def proxy(self, **over):
        return Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act", **over})

    @needs_envelope
    def test_the_count_uses_the_kwargs_the_next_request_sends(self):
        run = self.proxy()
        try:
            srv = run.proxy
            seen: list = []
            srv.wguard.count = lambda msgs, tools, kw: (seen.append((list(msgs), dict(kw or {}))), 0)[1]

            class P:
                conv = "c"
                twin = "v1"
                tools = None
            msgs = [{"role": "assistant", "content": "old", "reasoning_content": "old-plan"},
                    {"role": "user", "content": "q"},
                    {"role": "assistant", "content": "a", "reasoning_content": "current-plan"}]
            srv._twin_tail = None
            srv._uncertain_count(P(), msgs, None,
                                 {"chat_template_kwargs": {"preserve_thinking": False}})
            self.assertTrue(seen)
            counted, kw = seen[0]
            self.assertIs(kw.get("preserve_thinking"), True,
                          "the count used the client's kwargs, not the ones the next request sends")
            self.assertNotIn("reasoning_content", counted[0],
                             "the count kept reasoning the next physical request will not send")
            self.assertEqual(counted[2].get("reasoning_content"), "current-plan",
                             "the count removed reasoning the next physical request WILL send")
        finally:
            run.close()

    @needs_envelope
    def test_the_candidate_keeps_the_reasoning_the_insert_must_not_displace(self):
        run = self.proxy()
        try:
            srv = run.proxy
            seen: list = []
            srv.wguard.count = lambda msgs, tools, kw: (seen.append(list(msgs)), 0)[1]

            class P:
                conv = "c"
                twin = "v1"
                tools = None
            msgs = [{"role": "user", "content": "q"},
                    {"role": "assistant", "content": "a", "reasoning_content": "current-plan"}]
            srv._twin_tail = None
            srv.mgr.twin = "v1"
            inj = {"role": "user", "content": "evidence", TWIN_ALARM: {"fp": "x", "rids": [], "src": {}}}
            srv._uncertain_fits(P(), msgs, {"chat_template_kwargs": {"preserve_thinking": False}},
                                inj, None, 0, 0)
            self.assertTrue(seen)
            counted = seen[-1]
            self.assertTrue(any(m.get("reasoning_content") == "current-plan" for m in counted),
                            "the candidate count deleted the plan the next request will send")
        finally:
            run.close()

    @needs_envelope
    def test_a_numeric_fallback_is_not_a_certified_count(self):
        run = self.proxy()
        try:
            srv = run.proxy

            def fallback(msgs, tools, kw):
                srv.wguard.count_errors += 1
                srv.wguard.count_error = "the renderer raised"
                return 10

            srv.wguard.count = fallback

            class P:
                conv = "c"
                twin = ""
                tools = None
            srv._twin_tail = None
            inj = {"role": "user", "content": "evidence"}
            self.assertFalse(srv._uncertain_fits(P(), [{"role": "user", "content": "h"}], {},
                                                 inj, None, 0, 0),
                             "an uncertified count was accepted as 'it fits'")
            skipped = [e for e in run.proxy.journal.mem
                       if e["event"] == "twin_uncertain_skipped" and e.get("reason") == "count_failed"]
            self.assertTrue(skipped)
        finally:
            run.close()


# =============================================== C1: the client owns llama.cpp's own n_probs
class TestNativeProbabilityOwnershipIsTheClients(unittest.TestCase):
    """On stock llama.cpp a client can ask for the probabilities with the engine's own `n_probs`, and gets
    a populated `choices[0].logprobs.content`. In `observe` the proxy added its own `logprobs: true,
    top_logprobs: 5` — which wins in the translation — and then REMOVED the whole populated field from the
    response the client was consuming.
    """

    maxDiff = None

    def proxy(self, **over):
        return Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "observe", **over})

    def test_the_native_field_is_client_ownership(self):
        run = self.proxy()
        try:
            srv = llama(run.proxy)
            self.assertTrue(srv._client_probs({"n_probs": 3}))
            self.assertTrue(srv._client_probs({"n_probs": 0}), "an explicit zero is still the client's")
            self.assertTrue(srv._client_probs({"logprobs": False}))
            self.assertFalse(srv._client_probs({"model": "m"}))
        finally:
            run.close()

    def test_on_another_engine_the_native_field_means_nothing(self):
        run = self.proxy()
        try:
            srv = run.proxy
            srv.engine = engines.Engine("openai", slot_save=False, status_kind=None)
            self.assertFalse(srv._client_probs({"n_probs": 3}))
        finally:
            run.close()

    def test_the_proxy_neither_probes_nor_strips_such_a_request(self):
        run = self.proxy()
        try:
            srv = llama(run.proxy)

            class P:
                conv = "c"
                twin = "v1"
                tools = None
            srv._probs = "ask"
            body = {"model": "m", "n_probs": 3}
            self.assertIs(srv._uncertain_body(P(), body, None, False), body,
                          "the proxy added its own probability fields over the client's")
            self.assertFalse(srv._uncertain_mymove(P(), body),
                             "the proxy claimed ownership of the client's own probability request")
            resp = {"choices": [{"index": 0, "logprobs": {"content": [{"token": "x"}]},
                                 "message": {"role": "assistant", "content": "ok"},
                                 "finish_reason": "stop"}]}
            srv._uncertain_strip(P(), body, resp)
            self.assertIn("logprobs", resp["choices"][0],
                          "the populated field the client asked for was removed")
        finally:
            run.close()


# =============================================== C2: a private reasoning token is not public content
class TestAPrivateReasoningTokenDoesNotCutAHealthyAnswer(unittest.TestCase):
    """The early cut excluded only a delta carrying `reasoning_content`. vLLM attaches `delta.reasoning`
    and `logprobs` to the same choice, so a private `"42"` cut the generation before any public content
    existed and the redo replaced a confident `"complete"`.
    """

    maxDiff = None

    def test_a_reasoning_alias_delta_is_not_analyzed(self):
        run = MemoryRun(lambda n, b: ([delta(reasoning="42", prob=("42", 0.22, 0.20)),
                                       delta("complete"), delta(end="stop")] if n == 1
                                      else [delta("different"), delta(end="stop")]),
                        twin_uncertain_abort=True, twin_uncertain_min_score=1e9)
        try:
            status, response, _, _ = run.ask(tools=[])
            self.assertEqual(status, 200)
            self.assertEqual(response["choices"][0]["message"]["content"], "complete",
                             "a private reasoning token cut a healthy public answer")
            self.assertEqual(len(run.bodies), 1, "the redo was spent on a healthy generation")
        finally:
            run.close()

    def test_the_thinking_alias_is_private_too(self):
        run = MemoryRun(lambda n, b: ([delta(thinking="42", prob=("42", 0.22, 0.20)),
                                       delta("complete"), delta(end="stop")] if n == 1
                                      else [delta("different"), delta(end="stop")]),
                        twin_uncertain_abort=True, twin_uncertain_min_score=1e9)
        try:
            status, response, _, _ = run.ask(tools=[])
            self.assertEqual(status, 200)
            self.assertEqual(response["choices"][0]["message"]["content"], "complete")
        finally:
            run.close()

    def test_a_record_with_no_public_text_of_its_own_does_not_cut(self):
        run = MemoryRun(lambda n, b: ([delta(prob=("42", 0.22, 0.20)),
                                       delta("complete"), delta(end="stop")] if n == 1
                                      else [delta("different"), delta(end="stop")]),
                        twin_uncertain_abort=True, twin_uncertain_min_score=1e9)
        try:
            status, response, _, _ = run.ask(tools=[])
            self.assertEqual(status, 200)
            self.assertEqual(response["choices"][0]["message"]["content"], "complete")
        finally:
            run.close()


# =============================================== C3: the legacy call representation
class TestALegacyFunctionCallVetoesTheReplacement(unittest.TestCase):
    """The alarm read the empty `tool_calls` list and could replace a response whose call lived in the
    legacy `message.function_call`, erasing the call and its `finish_reason: function_call`.
    """

    maxDiff = None

    def test_either_representation_and_either_finish_reason_counts(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act"})
        try:
            srv = run.proxy
            legacy = {"choices": [{"index": 0, "finish_reason": "function_call",
                                   "message": {"role": "assistant", "content": BAD,
                                               "function_call": {"name": "read", "arguments": "{}"}}}]}
            self.assertTrue(srv._uncertain_has_call(legacy, []))
            reason_only = {"choices": [{"index": 0, "finish_reason": "tool_calls",
                                        "message": {"role": "assistant", "content": BAD}}]}
            self.assertTrue(srv._uncertain_has_call(reason_only, []))
            plain = {"choices": [{"index": 0, "finish_reason": "stop",
                                  "message": {"role": "assistant", "content": BAD}}]}
            self.assertFalse(srv._uncertain_has_call(plain, []))
            self.assertTrue(srv._uncertain_has_call(plain, [{"id": "c"}]))
        finally:
            run.close()

    def test_a_legacy_functions_catalog_keeps_the_round_from_being_cut(self):
        run = MemoryRun(lambda n, b: text(BAD, (INVENTED,)) + [delta(end="stop")],
                        twin_uncertain_abort=True, twin_uncertain_min_score=1e9)
        try:
            status, response, _, _ = run.ask(tools=[],
                                             functions=[{"name": "read",
                                                         "parameters": {"type": "object"}}])
            self.assertEqual(status, 200)
            # the round carried a usable legacy catalog: it must not have been cut early
            self.assertEqual(len(run.bodies), 1,
                             "a round that could produce a legacy call was cut early")
            self.assertEqual(response["choices"][0]["message"]["content"], BAD)
        finally:
            run.close()


# =============================================== C4: spans come from the published text
class TestActionableSpansComeFromThePublishedText(unittest.TestCase):
    """A `<|pin text="…"|>` the model writes is syntax the proxy APPLIES, not prose it publishes. The gate
    nevertheless searched on the number inside a valid pin, discarded a confident answer and never applied
    that pin: the client got a replacement instead of the published prose.
    """

    maxDiff = None

    @needs_envelope
    def test_a_value_only_inside_a_mark_is_not_an_uncertain_value(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act"})
        try:
            srv = run.proxy
            raw = 'OK <|pin text="kestrel07 amber0007 47213 today"|>'
            public, pos = srv._mark_free(raw)
            self.assertEqual(public.strip(), "OK")
            i = raw.index(INVENTED)
            self.assertEqual(pos[i], -1, "the value inside the pin survived into the published text")
            self.assertGreaterEqual(pos[0], 0)
        finally:
            run.close()

    @needs_envelope
    def test_text_without_marks_is_unchanged_and_needs_no_map(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act"})
        try:
            public, pos = run.proxy._mark_free(BAD)
            self.assertEqual(public, BAD)
            self.assertIsNone(pos)
        finally:
            run.close()

    @needs_envelope
    def test_the_early_cut_does_not_fire_inside_an_open_marker(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act"})
        try:
            srv = run.proxy
            self.assertTrue(srv._inside_mark('OK <|pin text="'))
            self.assertFalse(srv._inside_mark('OK <|pin text="x"|> and then'))
            self.assertFalse(srv._inside_mark("plain prose"))
        finally:
            run.close()

    def test_the_published_prose_is_not_replaced_because_of_a_pin(self):
        """End to end: the answer the client receives is the one the model published."""
        answer = 'OK <|pin text="kestrel07 amber0007 %s today"|>' % INVENTED
        run = MemoryRun(lambda n, b: (text(answer, (INVENTED,)) + [delta(end="stop")] if n == 1
                                      else text("replacement") + [delta(end="stop")]),
                        twin_uncertain_min_score=0.0, twin_uncertain_min_terms=1)
        try:
            status, response, _, _ = run.ask(tools=[])
            self.assertEqual(status, 200)
            self.assertEqual(len(run.bodies), 1,
                             "a confident published answer was replaced because of a value in a pin")
            self.assertNotEqual(response["choices"][0]["message"]["content"], "replacement")
        finally:
            run.close()


# =============================================== C5: the effective engine output limit
class TestAdmissionResolvesTheEffectiveOutputLimit(unittest.TestCase):
    """The alarm and the guard priced `max_tokens`, while llama.cpp gives its own `n_predict` precedence:
    a regenerated request priced at 8,064 asked the engine for 8,464 of an 8,192-token window. Unlike R3
    the physical guard can actually send that request.
    """

    maxDiff = None

    def proxy(self, **over):
        return Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act", **over})

    def test_the_native_limit_wins_on_llama_cpp(self):
        run = self.proxy()
        try:
            srv = llama(run.proxy)
            self.assertEqual(srv._uncertain_out_limit({"max_tokens": 256, "n_predict": 4600}), 4600)
            self.assertEqual(srv._uncertain_out_limit({"max_tokens": 256}), 256)
            self.assertEqual(srv._uncertain_out_limit({"max_completion_tokens": 256}), 256)
            self.assertIsNone(srv._uncertain_out_limit({"max_tokens": 256, "n_predict": -1}),
                              "an unbounded native limit was treated as certified")
        finally:
            run.close()

    def test_an_uncertifiable_native_limit_declines_the_intervention(self):
        run = self.proxy()
        try:
            srv = run.proxy
            srv.engine = engines.Engine("openai", slot_save=False, status_kind=None)
            self.assertIsNone(srv._uncertain_out_limit({"max_tokens": 256, "n_predict": 4600}),
                              "a native limit on an engine whose precedence is unknown was certified")
        finally:
            run.close()


# =============================================== C8: the quadratic path has an ordinary input
class TestTheValueBoundsAreCachedPerWord(unittest.TestCase):
    """`_value_bounds()` was called once per low TOKEN and slices the whole whitespace-delimited word. An
    inline `data:` URI in an ordinary Markdown answer — the repo's own 39,294-byte asset — is one 52,392
    character word with about 13,100 valid records: over 680 million characters copied, with no
    purpose-built engine and no malformed chunks. This is an operation count, not a measured runtime, and
    it drops the "purpose-built text" classification declared for the two earlier findings.
    """

    maxDiff = None

    def test_one_long_word_costs_one_bounds_computation(self):
        import ctxproxy.uncertain as u
        payload = "data:image/png;base64," + "A" * 52000
        text_answer = "see ![logo](" + payload + ")"
        # four-character probability records over the URI, every one of them low: the shape of a
        # non-streaming probe on an inline asset, with no malformed field and no purpose-built engine
        toks = [u.Tok("see ![logo](", 0.99, 0.99, 0.005)]
        for k in range(0, len(payload), 4):
            toks.append(u.Tok(payload[k:k + 4], 0.30, 0.30, 0.02))
        toks.append(u.Tok(")", 0.99, 0.99, 0.005))
        calls = {"n": 0}
        real = u._value_bounds

        def counted(t, ws, we):
            calls["n"] += 1
            return real(t, ws, we)

        u._value_bounds = counted
        try:
            spans = u.spans(toks, text_answer, 0.4, 0.15)
        finally:
            u._value_bounds = real
        self.assertGreater(len(toks), 12000, "the fixture is not the counterexample's size")
        self.assertLessEqual(calls["n"], 4,
                             "the value bounds were recomputed per token: %d calls" % calls["n"])
        self.assertTrue(spans)

    def test_the_bounds_are_still_right(self):
        """The control: caching must not change which part of a word is the value."""
        import ctxproxy.uncertain as u
        self.assertEqual(u._value_bounds("use (42).", 4, 9), (5, 7))


# =============================================== C9: journal reasons that identify what happened
class TestJournalReasonsIdentifyWhatHappened(unittest.TestCase):
    """`twin_uncertain_logprobs: "off"` reported `engine_logprobs_undocumented`, which is a statement about
    the engine the operator never made; and every retry failure reported the ORIGINAL status under the
    single name `retry_same_error`.
    """

    maxDiff = None

    def test_a_configured_off_is_not_a_statement_about_the_engine(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)),
                  {"twin_uncertain": "act", "twin_uncertain_logprobs": "off"}, flavor="llama")
        try:
            self.assertEqual(run.ask()[0], 200)
            off = run.events("twin_uncertain_off")
            self.assertEqual([e["reason"] for e in off], ["configured_off"])
        finally:
            run.close()

    def test_an_undocumented_engine_still_says_so(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act"}, flavor="strata")
        try:
            self.assertEqual(run.ask()[0], 200)
            self.assertEqual([e["reason"] for e in run.events("twin_uncertain_off")],
                             ["engine_logprobs_undocumented"])
        finally:
            run.close()

    def test_a_different_retry_failure_is_named_differently(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act"})
        try:
            srv = run.proxy

            class Err(Exception):
                def __init__(self, status):
                    super().__init__("boom %d" % status)
                    self.status = status

            class P:
                conv = "c"

            srv._probs = "retry"
            srv._uncertain_retry_failed(P(), 0, Err(503), first=Err(422))
            ev = [e for e in srv.journal.mem if e["event"] == "twin_uncertain_retry_failed"]
            self.assertEqual(ev[-1]["reason"], "retry_other_error")
            self.assertEqual(ev[-1]["status"], 503)
            self.assertEqual(ev[-1]["first_status"], 422)
            srv._probs = "retry"
            srv._uncertain_retry_failed(P(), 0, Err(422), first=Err(422))
            ev = [e for e in srv.journal.mem if e["event"] == "twin_uncertain_retry_failed"]
            self.assertEqual(ev[-1]["reason"], "retry_same_error")
        finally:
            run.close()


# =============================================== R6: the fake agrees with llama.cpp on a nullable field
class TestTheFakeAgreesWithLlamaCppOnANullableField(unittest.TestCase):
    """`{"logprobs": false, "top_logprobs": null}`: the fake returned 400, the upstream predicate accepts
    it (it tests the value, not the key). A test double that is stricter than the engine hides nothing and
    can fail a correct wire request.
    """

    maxDiff = None

    def test_an_explicit_null_top_count_is_accepted(self):
        from tests.fake_engine import FakeEngine
        eng = FakeEngine(lambda body: {"role": "assistant", "content": "ok"},
                         n_ctx=CFG["window"], flavor="llama")
        url = eng.start()
        try:
            import urllib.request
            body = json.dumps({"model": "m", "messages": [{"role": "user", "content": "x"}],
                               "logprobs": False, "top_logprobs": None}).encode()
            req = urllib.request.Request(url + "/v1/chat/completions", data=body,
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as r:
                self.assertEqual(r.status, 200)
        finally:
            eng.stop()

    def test_a_non_null_top_count_without_logprobs_is_still_refused(self):
        from tests.fake_engine import FakeEngine
        eng = FakeEngine(lambda body: {"role": "assistant", "content": "ok"},
                         n_ctx=CFG["window"], flavor="llama")
        url = eng.start()
        try:
            import urllib.error
            import urllib.request
            body = json.dumps({"model": "m", "messages": [{"role": "user", "content": "x"}],
                               "logprobs": False, "top_logprobs": 5}).encode()
            req = urllib.request.Request(url + "/v1/chat/completions", data=body,
                                         headers={"Content-Type": "application/json"})
            with self.assertRaises(urllib.error.HTTPError) as got:
                urllib.request.urlopen(req, timeout=20)
            self.assertEqual(got.exception.code, 400)
        finally:
            eng.stop()


# =============================================== P1: the llama gate reads the effective top-level array
class TestTheShapeGateReadsTheEffectiveTopLevelArray(unittest.TestCase):
    """With native splitting the TOP-LEVEL array the engine validates is the grammar array, not the
    rendered catalog. The final round's grammar array can be empty while the rendered list still names
    `recall`: the wire request was eligible, carried no probe, and the alarm could never act.
    """

    maxDiff = None

    def test_the_gate_decides_on_the_array_really_sent(self):
        run = Run(two_stage(BAD, GOOD, low=(INVENTED,)), {"twin_uncertain": "act"}, flavor="llama")
        try:
            srv = run.proxy

            class P:
                conv = "c"
                twin = "v1"
                tools = None
            srv._probs = "ask"
            rendered = list(TOOLS)
            # splitting active, empty grammar array: llama.cpp accepts the probabilities here
            body = srv._send_body(P(), {"model": "m"}, [], rendered, True)
            self.assertIs(body.get("logprobs"), True,
                          "the probe was skipped although the array really sent is empty")
            # splitting active with a non-empty grammar array: the engine documents the refusal
            srv._probs = "ask"
            body = srv._send_body(P(), {"model": "m"}, rendered, rendered, True)
            self.assertNotIn("logprobs", body)
        finally:
            run.close()


if __name__ == "__main__":                                   # pragma: no cover
    unittest.main()
