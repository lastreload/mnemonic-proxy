# Author: Maurizio Verde — LastReload
"""The pure layer of the uncertainty alarm (ctxproxy/uncertain.py), on its own.

No proxy, no engine, no archive: only the reader of the engine's token probabilities, the thresholds, the
deterministic classification of a "factual" word, the grouping into spans and the span-to-text alignment.

    python3 -m unittest -v tests.test_uncertain_spans
"""
from __future__ import annotations

import math
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ctxproxy import uncertain as u                                        # noqa: E402


def lp(p: float) -> float:
    """A probability as the engine writes it: a natural log probability."""
    return math.log(p) if p > 0 else -9999.0


def oai(entries) -> dict:
    """One OpenAI-shaped reply: entries = [(token, [(token, p), …] top list)]."""
    content = []
    for tok, tops in entries:
        content.append({"token": tok, "logprob": lp(dict(tops).get(tok, tops[0][1])),
                        "bytes": list(tok.encode("utf-8")),
                        "top_logprobs": [{"token": t, "logprob": lp(p), "bytes": list(t.encode("utf-8"))}
                                         for t, p in tops]})
    return {"choices": [{"index": 0, "message": {"role": "assistant", "content": "".join(t for t, _ in entries)},
                         "logprobs": {"content": content, "refusal": None}, "finish_reason": "stop"}]}


def sure(text: str, p: float = 0.99):
    """Every token of `text` (split per character group) emitted with probability `p`."""
    return [(c, [(c, p), ("x", 1.0 - p)]) for c in text]


class TestReader(unittest.TestCase):
    def test_openai_chat_shape(self):
        r = oai([("47", [("47", 0.2), ("48", 0.18), ("49", 0.15)]), ("213", [("213", 0.9), ("214", 0.05)])])
        toks = u.read_probs(r)
        self.assertEqual([t.text for t in toks], ["47", "213"])
        self.assertAlmostEqual(toks[0].p1, 0.2, places=6)
        self.assertAlmostEqual(toks[0].p2, 0.18, places=6)
        self.assertAlmostEqual(toks[0].margin, 0.02, places=6)
        self.assertAlmostEqual(toks[1].p1, 0.9, places=6)

    def test_a_streaming_chunk_is_read_the_same_way(self):
        chunk = {"choices": [{"index": 0, "delta": {"content": "47"},
                              "logprobs": {"content": [{"token": "47", "logprob": lp(0.2), "top_logprobs": [
                                  {"token": "47", "logprob": lp(0.2)}, {"token": "48", "logprob": lp(0.18)}]}]}}]}
        toks = u.read_probs(chunk)
        self.assertEqual(len(toks), 1)
        self.assertAlmostEqual(toks[0].p1, 0.2, places=6)

    def test_llama_cpp_native_completion_probabilities(self):
        r = {"content": "47", "completion_probabilities": [
            {"id": 1, "token": "47", "logprob": lp(0.3),
             "top_logprobs": [{"id": 1, "token": "47", "logprob": lp(0.3)},
                              {"id": 2, "token": "48", "logprob": lp(0.25)}]}]}
        toks = u.read_probs(r)
        self.assertEqual([t.text for t in toks], ["47"])
        self.assertAlmostEqual(toks[0].p1, 0.3, places=6)
        self.assertAlmostEqual(toks[0].p2, 0.25, places=6)

    def test_llama_cpp_post_sampling_probs_uses_prob_and_top_probs(self):
        r = {"completion_probabilities": [
            {"token": " all", "prob": 0.28,
             "top_probs": [{"token": " all", "prob": 0.28}, {"token": ",", "prob": 0.21}]}]}
        toks = u.read_probs(r)
        self.assertAlmostEqual(toks[0].p1, 0.28, places=6)
        self.assertAlmostEqual(toks[0].p2, 0.21, places=6)

    def test_no_probabilities_at_all(self):
        self.assertEqual(u.read_probs({"choices": [{"message": {"content": "ok"}}]}), [])
        self.assertEqual(u.read_probs({}), [])
        self.assertEqual(u.read_probs(None), [])
        self.assertEqual(u.read_probs({"choices": [{"logprobs": None}]}), [])

    def test_a_missing_top_list_is_not_read_as_uncertainty(self):
        for p in (0.01, 0.9):
            r = {"choices": [{"logprobs": {"content": [{"token": "ok", "logprob": lp(p)}]}}]}
            t = u.read_probs(r)[0]
            self.assertAlmostEqual(t.p, p, places=6)
            self.assertLess(t.p1, 0.0)       # sampled probability is not top-1
            self.assertLess(t.margin, 0.0)   # missing runner-up is not zero
            self.assertFalse(u.is_low(t, 0.4, 0.15))

    def test_one_candidate_does_not_invent_a_margin(self):
        t = u.read_probs(oai([("42", [("42", 0.45)])]))[0]
        self.assertAlmostEqual(t.p1, 0.45)
        self.assertLess(t.margin, 0.0)
        self.assertFalse(u.is_low(t, 0.4, 0.15))
        self.assertTrue(u.is_low(t, 0.5, 0.15))  # the independently known top-1 still counts

    def test_minus_9999_is_read_as_impossible_not_as_a_probability(self):
        r = {"choices": [{"logprobs": {"content": [
            {"token": "z", "logprob": -9999.0,
             "top_logprobs": [{"token": "a", "logprob": lp(0.6)}, {"token": "z", "logprob": -9999.0}]}]}}]}
        t = u.read_probs(r)[0]
        self.assertAlmostEqual(t.p, 0.0, places=6)
        self.assertAlmostEqual(t.p1, 0.6, places=6)


class TestThresholds(unittest.TestCase):
    def test_top1_below_the_threshold_is_low(self):
        t = u.Tok("47", 0.22, 0.22, 0.20)
        self.assertTrue(u.is_low(t, 0.4, 0.15))

    def test_a_thin_margin_is_low_even_above_the_threshold(self):
        t = u.Tok("47", 0.45, 0.45, 0.42)
        self.assertGreater(t.p1, 0.4)
        self.assertTrue(u.is_low(t, 0.4, 0.15))

    def test_a_confident_token_is_not_low(self):
        t = u.Tok("47", 0.98, 0.98, 0.01)
        self.assertFalse(u.is_low(t, 0.4, 0.15))

    def test_the_two_rules_are_an_or_not_an_and(self):
        only_p = u.Tok("a", 0.30, 0.30, 0.02)       # fails both, trivially low
        only_margin = u.Tok("b", 0.50, 0.50, 0.45)  # p1 fine, margin thin
        high = u.Tok("c", 0.80, 0.80, 0.05)
        self.assertEqual([u.is_low(t, 0.4, 0.15) for t in (only_p, only_margin, high)], [True, True, False])


class TestFactualWord(unittest.TestCase):
    def test_the_five_categories(self):
        self.assertEqual(u.word_kind("r4b814a23482d"), "hash")
        self.assertEqual(u.word_kind("a18edd0b2559defb"), "hash")
        self.assertEqual(u.word_kind("svc/01.yaml"), "path")
        self.assertEqual(u.word_kind("/etc/hosts"), "path")
        self.assertEqual(u.word_kind("./tools/x.py"), "path")
        self.assertEqual(u.word_kind("47213"), "number")
        self.assertEqual(u.word_kind("3.14"), "number")
        self.assertEqual(u.word_kind("80%"), "number")
        self.assertEqual(u.word_kind("512MB"), "number")
        self.assertEqual(u.word_kind("db-pay-09"), "ident")
        self.assertEqual(u.word_kind("AMBER_7731"), "ident")
        self.assertEqual(u.word_kind("journal_mode"), "ident")
        self.assertEqual(u.word_kind("camelCase"), "ident")
        self.assertEqual(u.word_kind("Beatrice", at_start=False), "name")

    def test_ordinary_prose_is_not_factual(self):
        for w in ("probably", "the", "forse", "answer", "is", "", "   ", "--", "...", "?!"):
            self.assertEqual(u.word_kind(w), "", w)

    def test_a_capitalized_word_in_sentence_opening_is_not_a_name(self):
        self.assertEqual(u.word_kind("Beatrice", at_start=True), "")
        self.assertEqual(u.word_kind("The", at_start=True), "")

    def test_punctuation_around_a_word_does_not_hide_it(self):
        self.assertEqual(u.word_kind("(47213)"), "number")
        self.assertEqual(u.word_kind("47213,"), "number")
        self.assertEqual(u.word_kind("`svc/01.yaml`"), "path")

    def test_every_category_is_declared(self):
        self.assertEqual(u.FACT_KINDS, ("hash", "path", "number", "ident", "name"))


class TestAlignment(unittest.TestCase):
    def test_exact_alignment(self):
        toks = [u.Tok("the port is ", 1, 1, 0), u.Tok("47", 0.2, 0.2, 0.18), u.Tok("213", 0.9, 0.9, 0.05)]
        text = "the port is 47213"
        off, exact = u.align(toks, text)
        self.assertTrue(exact)
        self.assertEqual(off[1], (12, 14))
        self.assertEqual(off[2], (14, 17))

    def test_reasoning_tokens_before_the_content_are_skipped(self):
        toks = [u.Tok("let me think ", 1, 1, 0), u.Tok("port ", 1, 1, 0), u.Tok("47", 0.2, 0.2, 0.18)]
        text = "port 47"
        off, exact = u.align(toks, text)
        self.assertFalse(exact)
        self.assertEqual(off[0], (-1, -1))
        self.assertEqual(off[1], (0, 5))
        self.assertEqual(off[2], (5, 7))

    def test_a_concatenation_that_does_not_contain_the_text_gives_no_offsets(self):
        toks = [u.Tok("zzz", 0.2, 0.2, 0.1)]
        off, exact = u.align(toks, "the port is 47213")
        self.assertFalse(exact)
        self.assertEqual(off, [(-1, -1)])


class TestSpans(unittest.TestCase):
    P, M = 0.4, 0.15

    def toks(self, pieces):
        return [u.Tok(t, p1, p1, p2) for t, p1, p2 in pieces]

    def test_a_guessed_number_becomes_one_factual_span(self):
        toks = self.toks([("the port is ", 0.99, 0.01), ("47", 0.22, 0.20), ("213", 0.30, 0.28)])
        text = "the port is 47213"
        sp = u.spans(toks, text, self.P, self.M)
        self.assertEqual(len(sp), 1, sp)
        s = sp[0]
        self.assertEqual(s.text, "47213")
        self.assertEqual((s.start, s.end), (12, 17))
        self.assertEqual(s.kind, "number")
        self.assertAlmostEqual(s.p1, 0.22, places=6)

    def test_two_low_tokens_in_two_different_words_are_two_spans(self):
        toks = self.toks([("port ", 0.99, 0.01), ("47213", 0.2, 0.1), (" on ", 0.99, 0.01),
                          ("db-pay-09", 0.25, 0.2)])
        text = "port 47213 on db-pay-09"
        sp = u.spans(toks, text, self.P, self.M)
        self.assertEqual([(s.text, s.kind) for s in sp], [("47213", "number"), ("db-pay-09", "ident")])

    def test_a_low_token_in_ordinary_prose_has_no_category(self):
        toks = self.toks([("it is ", 0.99, 0.01), ("probably", 0.2, 0.1), (" right", 0.99, 0.01)])
        sp = u.spans(toks, "it is probably right", self.P, self.M)
        self.assertEqual(len(sp), 1)
        self.assertEqual(sp[0].text, "probably")
        self.assertEqual(sp[0].kind, "")
        self.assertEqual(u.factual(sp), [])

    def test_a_confident_answer_has_no_span_at_all(self):
        toks = self.toks([("the port is ", 0.99, 0.01), ("47213", 0.98, 0.01)])
        self.assertEqual(u.spans(toks, "the port is 47213", self.P, self.M), [])

    def test_without_alignment_the_span_falls_back_to_the_token_text(self):
        toks = self.toks([("zzz", 0.2, 0.1)])
        sp = u.spans(toks, "a completely different text", self.P, self.M)
        self.assertEqual(len(sp), 1)
        self.assertEqual(sp[0].text, "zzz")
        self.assertEqual((sp[0].start, sp[0].end), (-1, -1))

    def test_the_first_word_of_the_answer_is_an_opening(self):
        toks = self.toks([("Beatrice", 0.2, 0.1), (" wrote it", 0.99, 0.01)])
        sp = u.spans(toks, "Beatrice wrote it", self.P, self.M)
        self.assertEqual(sp[0].kind, "")        # sentence opening: not read as a proper noun

    def test_a_name_in_the_middle_of_a_sentence_is_a_name(self):
        toks = self.toks([("it was ", 0.99, 0.01), ("Beatrice", 0.2, 0.1)])
        sp = u.spans(toks, "it was Beatrice", self.P, self.M)
        self.assertEqual(sp[0].kind, "name")

    def test_context_around_a_span(self):
        text = "service=payments replica=db-pay-09 port=47213 journal=wal"
        toks = self.toks([(text[:40], 0.99, 0.01), (text[40:45], 0.2, 0.1), (text[45:], 0.99, 0.01)])
        sp = u.spans(toks, text, self.P, self.M)
        self.assertEqual(len(sp), 1)
        ctx = u.context_of(text, sp[0], 20)
        self.assertIn("port", ctx)
        self.assertIn("db-pay-09", ctx)


class TestQueryTerms(unittest.TestCase):
    def test_the_span_value_and_the_rare_context_terms_make_the_query(self):
        df = {"payments": 50, "port": 40, "journal": 45, "replica": 8, "47213": 1, "wal": 60}
        terms = u.query_terms("47213", "service=payments replica=db-pay-09 port=47213 journal=wal",
                              lambda t: df.get(t, 0), 4)
        self.assertIn("47213", terms)
        self.assertIn("replica", terms)       # rarest of the context
        self.assertEqual(len(terms), len(set(terms)))
        self.assertLessEqual(len(terms), 4)

    def test_terms_are_tokenized_like_the_fts_index(self):
        # journal_mode is TWO terms for fts5 unicode61, and accents are folded
        terms = u.query_terms("journal_mode", "città journal_mode", lambda t: 1, 5)
        self.assertIn("journal", terms)
        self.assertNotIn("journal_mode", terms)
        self.assertIn("citta", terms)

    def test_a_value_the_index_does_not_know_still_leaves_the_context_terms(self):
        df = {"port": 40, "replica": 8}
        terms = u.query_terms("99999", "replica=db-pay-09 port=99999", lambda t: df.get(t, 0), 4)
        self.assertIn("replica", terms)

    def test_determinism(self):
        df = {"a1b2": 3, "port": 40, "replica": 8}
        args = ("47213", "replica port a1b2 47213", lambda t: df.get(t, 0), 3)
        self.assertEqual(u.query_terms(*args), u.query_terms(*args))


class TestCapability(unittest.TestCase):
    def test_only_the_documented_engines_are_asked_by_default(self):
        self.assertTrue(u.can_ask("llama.cpp", "auto"))
        self.assertTrue(u.can_ask("openai", "auto"))
        self.assertFalse(u.can_ask("strata", "auto"))
        self.assertFalse(u.can_ask("ds4", "auto"))

    def test_the_override_wins_both_ways(self):
        self.assertTrue(u.can_ask("strata", "on"))
        self.assertFalse(u.can_ask("llama.cpp", "off"))

    def test_the_fields_the_proxy_adds(self):
        self.assertEqual(u.ask_fields(5), {"logprobs": True, "top_logprobs": 5})
        self.assertEqual(u.ask_fields(0), {"logprobs": True, "top_logprobs": 2})   # the margin needs two
        self.assertEqual(u.ask_fields(99), {"logprobs": True, "top_logprobs": 20})  # OpenAI's ceiling

    def test_mode_normalization(self):
        self.assertEqual(u.normalize_mode("observe"), "observe")
        self.assertEqual(u.normalize_mode(" ACT "), "act")
        for bad in ("", None, "on", "true", "v1", "x"):
            self.assertEqual(u.normalize_mode(bad), "")


class TestUnreadableEngineReplies(unittest.TestCase):
    """What the proxy must survive when the engine's numbers are missing, absurd or of the wrong type.

    The rule: a reply the proxy cannot read is never evidence. It must not raise (that would cost a working
    turn for a field the proxy added on its own initiative) and must not manufacture uncertainty either.
    """

    def test_an_entry_with_no_probability_at_all_is_not_read_as_uncertainty(self):
        toks = u.read_probs({"choices": [{"logprobs": {"content": [{"token": "47213"}]}}]})
        self.assertEqual(len(toks), 1)
        self.assertLess(toks[0].p1, 0.0)                       # "not known", not "zero"
        self.assertFalse(u.is_low(toks[0], 0.4, 0.15))
        self.assertEqual(u.spans(toks, "47213", 0.4, 0.15), [])

    def test_a_logprob_that_cannot_be_an_exponent_does_not_raise(self):
        # exp(1000) overflows a float; a logprob > 0 is not a log probability at all
        toks = u.read_probs({"choices": [{"logprobs": {"content": [
            {"token": "a", "logprob": 1000.0, "top_logprobs": [{"token": "a", "logprob": 1e308}]},
            {"token": "b", "logprob": float("nan"), "top_logprobs": [{"token": "b", "logprob": -0.1}]}]}}]})
        self.assertEqual([t.text for t in toks], ["a", "b"])
        self.assertEqual(toks[0].p1, 1.0)
        self.assertFalse(u.is_low(toks[0], 0.4, 0.15))
        self.assertLess(toks[1].p, 0.0)                        # NaN is not a probability

    def test_fields_of_the_wrong_type_do_not_raise(self):
        for entries in ([{"token": "a", "top_probs": 1}],
                        [{"token": "a", "top_logprobs": "x"}],
                        [{"token": "a", "logprob": "-0.2"}],
                        [{"token": "a", "prob": True}],
                        ["not a dict"],
                        [{"token": "a", "top_logprobs": [None, 7, {"logprob": None}]}]):
            toks = u.read_probs({"choices": [{"logprobs": {"content": entries}}]})
            for t in toks:
                self.assertFalse(u.is_low(t, 0.4, 0.15), entries)

    def test_a_prob_outside_zero_one_is_clamped(self):
        toks = u.read_probs({"completion_probabilities": [{"token": "a", "prob": 7.5}]})
        self.assertEqual(toks[0].p, 1.0)
        self.assertLess(toks[0].p1, 0.0)


class TestReasoningThatQuotesTheAnswer(unittest.TestCase):
    def test_the_last_occurrence_is_taken(self):
        """The reasoning comes FIRST in the generation, so the answer is the last occurrence.

        Taking the first would attach the answer's offsets to the thought: a confident answer could then be
        replaced because of an uncertain thought about it.
        """
        toks = [u.Tok("port 42. ", 0.99, 0.99, 0.0), u.Tok("port 42.", 0.2, 0.2, 0.19)]
        offs, exact = u.align(toks, "port 42.")
        self.assertFalse(exact)
        self.assertEqual(offs, [(-1, -1), (0, 8)])

    def test_act_only_looks_at_the_spans_it_could_place(self):
        spans = [u.Span("47213", -1, -1, 3, 4, 0.2, 0.19, "number"),
                 u.Span("47007", 10, 15, 3, 4, 0.2, 0.19, "number")]
        self.assertEqual(len(u.factual(spans)), 2)
        placed = u.factual(spans, located_only=True)
        self.assertEqual([s.text for s in placed], ["47007"])


class TestTokenEdges(unittest.TestCase):
    def test_a_token_that_starts_with_a_space_does_not_glue_the_previous_word(self):
        """An engine emits ``" 47213"`` as ONE token: the word is the number, not ``"port 47213"``."""
        text = "port 47213"
        toks = [u.Tok("port", 0.99, 0.99, 0.0), u.Tok(" 47213", 0.2, 0.22, 0.20)]
        spans = u.spans(toks, text, 0.4, 0.15)
        self.assertEqual([(s.text, s.kind) for s in spans], [("47213", "number")])
        self.assertEqual(text[spans[0].start:spans[0].end], "47213")

    def test_a_token_of_pure_whitespace_is_not_a_span(self):
        toks = [u.Tok("a ", 0.99, 0.99, 0.0), u.Tok("  ", 0.2, 0.22, 0.20), u.Tok("b", 0.99, 0.99, 0.0)]
        self.assertEqual(u.spans(toks, "a   b", 0.4, 0.15), [])


class TestTheInjectedOpening(unittest.TestCase):
    def test_quote_replacement_cannot_create_a_marker_after_escape(self):
        value = "/tmp/«|mem.log"
        self.assertFalse(u.twin.has_marker(value))
        for lang in ("en", "it"):
            with self.subTest(lang=lang):
                out = u.head(lang, "path", value, "recall")
                self.assertFalse(u.twin.has_marker(out))
    def test_the_span_cannot_close_its_own_quotation(self):
        out = u.head("en", "path", '/tmp/a"b', "recall")
        self.assertNotIn('"b', out)
        self.assertIn("/tmp/a'b", out)

    def test_a_marker_in_the_span_is_neutralized(self):
        out = u.head("en", "ident", "<|mem id=r1|>", "recall")
        self.assertNotIn("<|mem", out)


if __name__ == "__main__":
    unittest.main()
