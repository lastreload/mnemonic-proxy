# Author: Maurizio Verde — LastReload
"""Uncertainty alarm: the pure layer that reads the engine's token probabilities.

The twin protocol (:mod:`ctxproxy.twin`) tells a twin model what the proxy hid. This module is about the
opposite direction: noticing, from the probabilities the engine reports for the tokens it just produced, that
the model is **guessing** a piece of information — a number, an identifier, a path — that the proxy has in its
archive, so the proxy can hand it the real text and let it start again.

Like :mod:`ctxproxy.twin` this module is PURE: no imports from :mod:`ctxproxy.core`, no I/O, no state.
Everything is a function of its arguments, so the same answer always produces the same spans.

What a real engine returns (names read off the engines' own documentation, never guessed):

OpenAI ``/v1/chat/completions``
    request ``logprobs: true`` + ``top_logprobs: N`` (0..20); reply
    ``choices[i].logprobs.content[] = {token, logprob, bytes, top_logprobs: [{token, logprob, bytes}]}``.
    ``logprob`` is a natural log probability; ``-9999.0`` means "outside the top 20".

llama.cpp
    ``/v1/chat/completions`` is OAI-compatible for ``logprobs``/``top_logprobs`` since
    ggml-org/llama.cpp#10783 (pre-sampling probabilities). Its own ``/completion`` endpoint instead takes
    ``n_probs`` (alias ``logprobs``) and answers with
    ``completion_probabilities[] = {id, token, logprob, bytes, top_logprobs: [...]}``; with
    ``post_sampling_probs: true`` the names become ``prob`` and ``top_probs`` and the values are plain
    probabilities. The proxy only ever calls ``/v1/chat/completions``, but :func:`read_probs` accepts both
    shapes and both naming variants.

Nothing here decides *policy*: the thresholds, the per-turn budget and the archive search live in
``ctxproxy/core.py`` and ``ctxproxy/server.py``. See ``docs/twin-protocol.md``.
"""
from __future__ import annotations

import dataclasses
import math
import re

from . import twin

# The two modes of the alarm. "observe" never changes an answer; "act" may interrupt and regenerate it.
MODES = ("observe", "act")

# Engine kinds whose documentation defines logprobs on /v1/chat/completions. On any other engine the proxy
# does NOT ask (an unknown field could be rejected, and a working turn must not be risked on a guess):
# `twin_uncertain_logprobs: "on"` is the explicit way to ask anyway.
ASK_KINDS = ("llama.cpp", "openai")

# OpenAI's documented range for top_logprobs; the margin rule needs at least two entries.
TOP_MIN, TOP_MAX = 2, 20

# A log probability at or below this is the engine's "outside the reported top" marker, not a probability.
IMPOSSIBLE = -9000.0


# ---------------------------------------------------------------- one token, with its probabilities
@dataclasses.dataclass
class Tok:
    """One generated token: its text, its own probability, and the top two of its distribution.

    ``p1`` is the probability of the MOST LIKELY token at that position (not necessarily the one that was
    emitted) and ``p2`` the second. Missing top candidates stay ``-1.0``; the sampled
    token's own probability cannot substitute for a missing top list.
    """

    text: str
    p: float = -1.0
    p1: float = -1.0
    p2: float = -1.0

    @property
    def margin(self) -> float:
        """``p1 - p2``, or -1 when either candidate is missing."""
        return max(0.0, self.p1 - self.p2) if self.p1 >= 0.0 and self.p2 >= 0.0 else -1.0


def _prob(d) -> float:
    """One probability out of an engine entry: ``prob`` (plain) or ``logprob`` (natural log). -1 = absent.

    Never raises, whatever the engine sent: a missing field, a wrong type, a NaN, or a ``logprob`` of ``1000``
    (which would overflow ``exp``) all come back as "not known" rather than as a number. A reply the proxy
    cannot read must never cost the user a working turn.
    """
    if not isinstance(d, dict):
        return -1.0
    for key, log in ((("prob"), False), (("logprob"), True)):
        v = d.get(key)
        if v is None or isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        try:
            v = float(v)
        except (TypeError, ValueError, OverflowError):
            return -1.0
        if v != v:                       # NaN: not a probability
            return -1.0
        if not log:
            return max(0.0, min(1.0, v))
        if v <= IMPOSSIBLE:
            return 0.0
        try:
            return min(1.0, math.exp(v))
        except OverflowError:            # logprob > 0 is not a log probability
            return 1.0
    return -1.0


def read_probs(obj) -> list:
    """Token probabilities out of one engine reply, one streaming chunk or one bare choice. -> [Tok].

    Empty when the engine reported none, in any shape: that is what "the engine does not support it" looks
    like from here, and the caller turns the feature off on an empty list. A token whose probability the
    engine did not report keeps ``p1 = -1`` ("not known"), which :func:`is_low` never reads as uncertainty:
    a missing number is not evidence of a guess.
    """
    if not isinstance(obj, dict):
        return []
    holder = obj
    ch = obj.get("choices")
    if isinstance(ch, list) and ch:
        holder = ch[0] if isinstance(ch[0], dict) else {}
    entries = None
    lp = holder.get("logprobs")
    if isinstance(lp, dict) and isinstance(lp.get("content"), list):
        entries = lp["content"]
    if entries is None:
        for src in (holder, obj):
            cp = src.get("completion_probabilities")
            if isinstance(cp, list):
                entries = cp
                break
    if not entries:
        return []
    out = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        tops = e.get("top_logprobs")
        if not isinstance(tops, list):
            tops = e.get("top_probs")
        if not isinstance(tops, list):
            tops = []
        probs = sorted((p for p in (_prob(t) for t in tops) if p >= 0.0), reverse=True)
        own = _prob(e)
        if probs:
            p1, p2 = probs[0], probs[1] if len(probs) > 1 else -1.0
        else:
            # No top list: the sampled token is not necessarily top-1.
            p1, p2 = -1.0, -1.0
        out.append(Tok(str(e.get("token") or ""), own, p1, p2))
    return out


def is_low(tok: Tok, p_thr: float, margin_thr: float) -> bool:
    """Low confidence: top-1 under ``p_thr`` **or** a top1-top2 margin under ``margin_thr`` (an OR, not an AND).

    The first rule catches a flat distribution (every candidate unlikely), the second a two-way split that the
    first would let through (``p1=0.45``, ``p2=0.42``).
    """
    if tok.p1 < 0.0:
        return False
    return tok.p1 < float(p_thr) or (tok.margin >= 0.0 and tok.margin < float(margin_thr))


# ---------------------------------------------------------------- is this word a FACT?
# Deterministic, documented, first match wins. The test runs on the WORD that contains the token, never on the
# token itself: a BPE tokenizer splits 47213 into "47" + "213", and neither half is a number anybody wrote.
FACT_KINDS = ("hash", "path", "number", "ident", "name")

# characters that merely wrap a word in prose and never belong to the value itself
_WRAP = "`'\"()[]{}<>«»„“”‘’*_~|,;:!?."

_HASH = re.compile(r"[rta]?[0-9a-f]{8,}$")
_PATH_PREFIX = re.compile(r"(?:\.{1,2}/|~/|/|\\\\|[A-Za-z]:[\\/])")
_PATH_LEAF = re.compile(r"[\w+-]+\.[A-Za-z0-9]{1,8}$")
_NUMBER = re.compile(r"[-+]?\d[\d.,:_%/+-]*(?:[A-Za-z]{1,3})?$")
_IDENT = re.compile(r"[A-Za-z][\w.+-]*$")
_NAME = re.compile(r"[A-Z][a-z]{3,}$")


def strip_wrap(word: str) -> str:
    """A word without the punctuation prose wraps it in. ``(47213),`` -> ``47213``, ``...`` -> ``""``."""
    return (word or "").strip().strip(_WRAP)


def word_kind(word: str, at_start: bool = False) -> str:
    """The factual category of one word, or ``""`` when it carries no fact. One of :data:`FACT_KINDS`.

    * ``hash``   — 8 or more hex characters with at least one digit, with the proxy's own ``r``/``t``/``a``
      prefix allowed (``r4b814a23482d``). A word of hex *letters* only is not read as a hash.
    * ``path``   — starts with ``/``, ``./``, ``../``, ``~/``, ``\\\\`` or ``C:\\``, or contains ``/`` and its
      last segment has an extension (``svc/01.yaml``). ``src/app`` without an extension is NOT matched:
      the rule misses a case rather than inventing one.
    * ``number`` — a digit, then only digits, separators ``.,:_%/+-`` and up to three trailing unit letters
      (``47213``, ``3.14``, ``80%``, ``512MB``, ``2026-12-08``).
    * ``ident``  — a letter, then word characters, ``.``, ``+`` or ``-``, and containing a digit, an
      underscore, or MIXED case with an uppercase that is not the first character (``db-pay-09``,
      ``journal_mode``, ``camelCase``). ``HTTP`` and ``OK`` are not identifiers: no lowercase.
    * ``name``   — a capitalized word of at least four letters that is **not** opening a sentence
      (``at_start``). A proper noun in sentence-opening position is indistinguishable from any other word
      there, so it is let go: the error is on the safe side.
    """
    w = strip_wrap(word)
    if not w:
        return ""
    low = w.lower()
    if _HASH.match(low) and any(c.isdigit() for c in low):
        return "hash"
    if ("/" in w or "\\" in w) and (_PATH_PREFIX.match(w) or _PATH_LEAF.search(w.rsplit("/", 1)[-1])):
        return "path"
    if any(c.isdigit() for c in w) and _NUMBER.match(w):
        return "number"
    if _IDENT.match(w):
        mixed = any(c.isupper() for c in w[1:]) and any(c.islower() for c in w)
        if any(c.isdigit() for c in w) or "_" in w or mixed:
            return "ident"
    if not at_start and _NAME.match(w):
        return "name"
    return ""


# ---------------------------------------------------------------- span of low-confidence tokens
@dataclasses.dataclass
class Span:
    """One low-confidence piece of the answer, as a word of the published text.

    ``start``/``end`` are character offsets in the answer, or ``(-1, -1)`` when the engine's token list could
    not be aligned with it (see :func:`align`): ``observe`` still records such a span, ``act`` never uses one.
    """

    text: str
    start: int
    end: int
    i0: int
    i1: int
    p1: float
    margin: float
    kind: str

    def summary(self) -> dict:
        """What goes in the journal (the text is the model's own, cut short)."""
        return {"text": self.text[:120], "start": self.start, "end": self.end, "token": self.i0,
                "tokens": self.i1 - self.i0 + 1, "p1": round(self.p1, 4),
                "margin": round(self.margin, 4), "kind": self.kind}


def align(toks, text: str):
    """Character offsets of every token inside ``text``. -> ``([(start, end)], exact)``.

    Three cases, in order:

    1. the tokens concatenate to exactly ``text``: the offsets are exact (``exact=True``);
    2. ``text`` is a substring of the concatenation — what happens when the engine also reports the
       probabilities of the reasoning tokens: the tokens outside ``text`` get ``(-1, -1)``. The **last**
       occurrence is taken, because the answer is generated after the reasoning: with reasoning that quotes
       the answer, the first occurrence would attach the offsets to the thought instead of the answer;
    3. neither: every token gets ``(-1, -1)``. The position is never guessed.
    """
    joined = "".join(t.text for t in toks)
    if not toks:
        return [], False
    exact = joined == text
    base = 0
    if not exact:
        base = joined.rfind(text) if text else -1
        if base < 0:
            return [(-1, -1)] * len(toks), False
    out, pos = [], 0
    for t in toks:
        a, b = pos - base, pos + len(t.text) - base
        pos += len(t.text)
        out.append((a, b) if 0 <= a and b <= len(text) and a < b else (-1, -1))
    return out, exact


def _word_at(text: str, a: int, b: int):
    """The maximal run of non-space characters of ``text`` covering ``[a, b)`` -> (word, start, end).

    The token's own leading and trailing whitespace is dropped first: an engine emits ``" 47213"`` as one
    token, and expanding from the space would glue the previous word to the number and give a "word" that
    contains a space, which is no word at all.
    """
    i, j = max(0, a), min(len(text), max(b, a + 1))
    while i < j and text[i].isspace():
        i += 1
    while j > i and text[j - 1].isspace():
        j -= 1
    if i >= j:                      # a token made only of whitespace: no word
        return "", -1, -1
    while i > 0 and not text[i - 1].isspace():
        i -= 1
    while j < len(text) and not text[j].isspace():
        j += 1
    return text[i:j], i, j


_SENT_END = ".!?:\n\r"


def _opens_sentence(text: str, i: int) -> bool:
    """True when the word starting at ``i`` opens the text or follows a sentence terminator."""
    k = i - 1
    while k >= 0 and text[k].isspace():
        k -= 1
    return k < 0 or text[k] in _SENT_END


def spans(toks, text: str, p_thr: float, margin_thr: float) -> list:
    """Low-confidence spans of one answer, in order, one per word. -> [Span].

    Consecutive low tokens inside the same word are ONE span (a BPE tokenizer splits a number into pieces and
    each piece would otherwise be reported on its own).
    """
    offs, _ = align(toks, text)
    out: list = []
    for i, t in enumerate(toks):
        if not is_low(t, p_thr, margin_thr):
            continue
        a, b = offs[i]
        if a < 0:
            w, ws, we = strip_wrap(t.text), -1, -1
            kind = word_kind(t.text)
        else:
            w, ws, we = _word_at(text, a, b)
            if ws < 0:                       # the token is only whitespace: nothing to report
                continue
            kind = word_kind(w, at_start=_opens_sentence(text, ws))
            w = strip_wrap(w) or w
        if out and out[-1].start == ws and out[-1].end == we and ws >= 0:
            prev = out[-1]
            prev.i1 = i
            prev.p1 = min(prev.p1, t.p1)
            prev.margin = min(prev.margin, t.margin)
            continue
        out.append(Span(w, ws, we, i, i, t.p1, t.margin, kind))
    return out


def factual(span_list, located_only: bool = False) -> list:
    """Only the spans that carry a fact (a category): what ``act`` is allowed to look at.

    ``located_only`` additionally drops the spans without character offsets. ``act`` uses it: a span the
    alignment could not place may belong to a reasoning block rather than to the answer, and replacing a
    confident answer because of an uncertain thought would be acting on the wrong text.
    """
    return [s for s in span_list or () if s.kind and (not located_only or s.start >= 0)]


def suspect(toks, p_thr: float, margin_thr: float) -> bool:
    """A cheap, purely LOCAL test used to cut a generation early (``twin_uncertain_abort``).

    A low-confidence token whose own text already looks like a fact. No archive, no alignment, no word
    reconstruction: it only decides whether to stop a generation that is probably going to be thrown away.
    A BPE tokenizer splits ``db-pay-09`` into pieces, so the test fires on the piece that carries the digits
    rather than at the start of the word; that is still long before the end of the answer.
    """
    return any(is_low(t, p_thr, margin_thr) and word_kind(t.text) for t in toks or ())


def context_of(text: str, span: Span, n: int) -> str:
    """``n`` characters of the answer on each side of a span (the span's own text when it has no offsets)."""
    if span.start < 0:
        return span.text
    return text[max(0, span.start - int(n)):span.end + int(n)]


def query_terms(span_text: str, context: str, doc_freq, n: int = 4) -> list:
    """Search terms for one span: its own rarest terms first, then the rarest of the context around it.

    Tokenized and ranked exactly like the archive's FTS5 index (``twin.terms_of`` / ``twin.keywords``), which
    is what makes a term usable as a ``recall query``: ``journal_mode`` is two terms, accents are folded, and
    a term the index does not know is ranked last rather than first.

    The span's own value is kept even when the index does not know it (the model may have invented it): the
    threshold on the number of distinct matched terms, applied by the caller, is what decides.
    """
    n = max(0, int(n))
    if not n:
        return []
    own = twin.keywords(span_text or "", doc_freq, min(2, n))
    rest = [t for t in twin.keywords(context or "", doc_freq, n + 2) if t not in own]
    return own + rest[:max(0, n - len(own))]


# ---------------------------------------------------------------- capability and configuration
def normalize_mode(value) -> str:
    """A configured mode -> ``"observe"`` | ``"act"`` | ``""`` (off; anything unknown, including None)."""
    v = str(value or "").strip().lower()
    return v if v in MODES else ""


def can_ask(kind: str, override: str = "auto") -> bool:
    """May the proxy ask THIS engine for the token probabilities?

    ``override``: ``"on"`` asks any engine, ``"off"`` asks none, anything else (``"auto"``) asks only the
    engines whose documentation defines the fields (:data:`ASK_KINDS`).
    """
    o = str(override or "auto").strip().lower()
    if o == "on":
        return True
    if o == "off":
        return False
    return str(kind or "") in ASK_KINDS


def ask_fields(top: int) -> dict:
    """The two fields the proxy adds to the request body, clamped to what the engines accept."""
    return {"logprobs": True, "top_logprobs": max(TOP_MIN, min(TOP_MAX, int(top or 0)))}


# ---------------------------------------------------------------- the injected message
# Opening of the message the proxy injects when it intervenes, in the conversation's language. It says what
# it is and who wrote it, exactly as the automatic recall's own head does: the model must never mistake it
# for something the user said.
HEAD_IT = "[gestore del contesto: allarme incertezza]"
HEAD_EN = "[context manager: uncertainty alarm]"
HEADS = (HEAD_IT, HEAD_EN)

BODY_IT = (" Un dato della risposta che stavi scrivendo era incerto (%s «%s»). Questo testo viene "
           "dall'archivio NASCOSTO di questa conversazione, non dall'utente: è il testo vero, eventualmente "
           "estratto, con la sua provenienza. Riscrivi la risposta usandolo; se non basta, chiedi il testo "
           "intero con %s id=<id>, e non ricostruirlo a memoria.")
BODY_EN = (" One value of the answer you were writing was uncertain (%s \"%s\"). This text comes from the "
           "HIDDEN archive of this conversation, not from the user: it is the real text, possibly an excerpt, "
           "with its provenance. Write the answer again using it; if it is not enough ask for the full text "
           "with %s id=<id>, and do not rebuild it from memory.")


def head(lang: str, kind: str, span_text: str, recall_name: str) -> str:
    """The opening of the injected message, in the conversation's language.

    The span is the MODEL's own text and the message the proxy builds has role ``user``, so it is made safe
    before it goes in:

    * every protocol marker opening is neutralized (:func:`ctxproxy.twin.neutralize`) — no text the proxy did
      not write may carry a live marker, whoever wrote it;
    * the quotation marks that surround it in the prose are removed from the value itself, so a span cannot
      close its own quotation and make the rest of the sentence look like something else.

    A span is one run of non-space characters, so it cannot forge a control frame.
    """
    safe = twin.neutralize(span_text[:80].replace('"', "'").replace("\u00ab", "<").replace("\u00bb", ">"))
    if lang == "it":
        return HEAD_IT + BODY_IT % (kind, safe, recall_name)
    return HEAD_EN + BODY_EN % (kind, safe, recall_name)
