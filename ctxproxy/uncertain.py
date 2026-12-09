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

# ---------------------------------------------------------------- inbound limits (second review, security)
# What the proxy accepts from the engine BEFORE looking at it. The request asks for at most TOP_MAX
# candidates and the answer is bounded by the output clamp, so an engine that sends orders of magnitude more
# is not a bigger answer: it is an input the proxy must refuse to spend memory and CPU on. Over a limit the
# reader returns NOTHING, which turns the alarm off for that round and leaves the answer exactly as it is —
# the feature's own rule (an engine that reports no probabilities simply does not get the feature).
MAX_RECORDS = 65536        # probability records per answer (a 64K-token answer is already over any window)
MAX_TOKEN_CHARS = 512      # characters of one token's text (a real token is a handful of bytes)
MAX_CANDIDATES = 256       # top candidates examined per record (the request asks for at most TOP_MAX)
MAX_TOKEN_BYTES = 1024     # bytes of one token's `bytes` piece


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
    data: bytes | None = None   # the engine's own `bytes` piece, when it reported one (see `align`)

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


def _bytes_of(e) -> bytes | None:
    """The engine's own ``bytes`` piece for one record, or None when it did not report a usable one.

    A real engine reports the token's raw UTF-8 bytes beside its escaped display string, and that is the
    only thing that lets a character split across two tokens be placed in the answer (see :func:`align`).
    """
    raw = e.get("bytes")
    if not isinstance(raw, list) or len(raw) > MAX_TOKEN_BYTES:
        return None
    out = bytearray()
    for v in raw:
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 255:
            return None
        out.append(v)
    return bytes(out)


def _top_two(tops) -> tuple:
    """The two best reported candidate probabilities, in ONE pass. -> (p1, p2), -1 when absent.

    No list is materialized and nothing is sorted: an engine that answers one token with five million
    candidates would otherwise cost the proxy that much memory and ``O(K log K)`` CPU for two numbers.
    """
    p1 = p2 = -1.0
    for t in tops:
        p = _prob(t)
        if p < 0.0:
            continue
        if p > p1:
            p1, p2 = p, p1
        elif p > p2:
            p2 = p
    return p1, p2


def read_probs(obj) -> list:
    """Token probabilities out of one engine reply, one streaming chunk or one bare choice. -> [Tok].

    Empty when the engine reported none, in any shape: that is what "the engine does not support it" looks
    like from here, and the caller turns the feature off on an empty list. A token whose probability the
    engine did not report keeps ``p1 = -1`` ("not known"), which :func:`is_low` never reads as uncertainty:
    a missing number is not evidence of a guess.

    **Bounded on purpose** (second review, security): a reply over :data:`MAX_RECORDS` records, a token text
    over :data:`MAX_TOKEN_CHARS` characters or a record with more than :data:`MAX_CANDIDATES` candidates is
    not read at all — the empty list turns the alarm off for that round and leaves the answer untouched,
    which is exactly what an engine without probabilities already does. The clamp the proxy puts on its own
    ``top_logprobs`` request is a politeness to the engine, not a bound on what the engine sends back.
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
    if len(entries) > MAX_RECORDS:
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
        if len(tops) > MAX_CANDIDATES:
            return []
        p1, p2 = _top_two(tops)
        own = _prob(e)
        if p1 < 0.0:
            # No top list: the sampled token is not necessarily top-1.
            p1 = p2 = -1.0
        text = str(e.get("token") or "")
        if len(text) > MAX_TOKEN_CHARS:
            return []
        out.append(Tok(text, own, p1, p2, _bytes_of(e)))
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
    """A word without the punctuation prose wraps it in. ``(47213),`` -> ``47213``, ``...`` -> ``""``.

    A documented path prefix is part of the value and is never stripped (second review): ``../cfg`` must not
    become ``/cfg``, which is a different, absolute path, nor ``~/cfg`` become ``/cfg``.
    """
    w = (word or "").strip()
    if not w:
        return ""
    right = w.rstrip(_WRAP)
    if _PATH_PREFIX.match(right or w):
        return right
    return right.lstrip(_WRAP)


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


def _text_align(toks, text: str):
    """Offsets from the tokens' display strings. -> ``([(start, end)], exact)`` or None when they do not fit."""
    joined = "".join(t.text for t in toks)
    exact = joined == text
    base = 0
    if not exact:
        base = joined.rfind(text) if text else -1
        if base < 0:
            return None
    out, pos = [], 0
    for t in toks:
        a, b = pos - base, pos + len(t.text) - base
        pos += len(t.text)
        out.append((a, b) if 0 <= a and b <= len(text) and a < b else (-1, -1))
    return out, exact


def _byte_align(toks, text: str):
    """Offsets from the engine's own ``bytes`` pieces. -> ``([(start, end)], exact)`` or None.

    One UTF-8 character may be generated as two tokens (``💙`` is ``[240,159,146]`` + ``[153]``), and the
    display string of such a token is an escaped placeholder that cannot be found in the answer. The bytes
    can: they concatenate to exactly the answer's UTF-8. Both halves of a split character get the offsets of
    the character that contains them, so the two low tokens become the single span of that one word, and
    every other token of the answer keeps its exact position instead of losing it with them.
    """
    if not toks or any(t.data is None for t in toks):
        return None
    joined = b"".join(t.data for t in toks)
    tb = text.encode("utf-8")
    exact = joined == tb
    base = 0
    if not exact:
        base = joined.rfind(tb) if tb else -1
        if base < 0:
            return None
    # byte offset in `text` -> index of the character that byte belongs to, built in one pass
    char_of = [0] * (len(tb) + 1)
    bi = 0
    for ci, chx in enumerate(text):
        o = ord(chx)
        n = 1 if o < 0x80 else 2 if o < 0x800 else 4 if o > 0xFFFF else 3
        for k in range(n):
            char_of[bi + k] = ci
        bi += n
    char_of[len(tb)] = len(text)
    out, pos = [], 0
    for t in toks:
        a, b = pos - base, pos + len(t.data) - base
        pos += len(t.data)
        if not (0 <= a < b <= len(tb)):
            out.append((-1, -1))
            continue
        # the characters CONTAINING the first and the last byte of this token
        out.append((char_of[a], char_of[b - 1] + 1))
    return out, exact


def align(toks, text: str):
    """Character offsets of every token inside ``text``. -> ``([(start, end)], exact)``.

    Three cases, in order:

    1. the tokens concatenate to exactly ``text``: the offsets are exact (``exact=True``);
    2. ``text`` is a substring of the concatenation — what happens when the engine also reports the
       probabilities of the reasoning tokens: the tokens outside ``text`` get ``(-1, -1)``. The **last**
       occurrence is taken, because the answer is generated after the reasoning: with reasoning that quotes
       the answer, the first occurrence would attach the offsets to the thought instead of the answer;
    3. neither: every token gets ``(-1, -1)``. The position is never guessed.

    Each case is tried on the tokens' display strings first and then on the engine's own ``bytes`` pieces
    (second review, functional HIGH): one validly split UTF-8 character must not cost the whole answer its
    positions, and the bytes are information the engine actually sent.
    """
    if not toks:
        return [], False
    by_text = _text_align(toks, text)
    if by_text is not None and by_text[1]:
        return by_text
    by_bytes = _byte_align(toks, text)
    if by_bytes is not None and by_bytes[1]:
        return by_bytes
    if by_text is not None:
        return by_text
    if by_bytes is not None:
        return by_bytes
    return [(-1, -1)] * len(toks), False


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
    """True when the word starting at ``i`` opens the text or follows a sentence terminator.

    A line terminator IS a sentence terminator here, and the backward scan over whitespace must recognize it
    instead of walking past it (second review): in ``done\\nPlease continue``, ``Please`` opens a line.
    """
    k = i - 1
    while k >= 0 and text[k].isspace():
        if text[k] in "\n\r":
            return True
        k -= 1
    return k < 0 or text[k] in _SENT_END


def _word_table(text: str):
    """Maximal non-space runs of ``text`` -> ``([(start, end)], char -> word index)``, in ONE pass.

    Computed once per answer and shared by every token: expanding a word from each low token in turn costs a
    scan of the whole word per token, which on a long single-word answer (a 60,000-token hexadecimal string,
    every token low) is quadratic work for a result that does not change (second review, security).
    """
    words: list = []
    idx = [-1] * (len(text) + 1)
    i, n = 0, len(text)
    while i < n:
        if text[i].isspace():
            i += 1
            continue
        j = i
        while j < n and not text[j].isspace():
            j += 1
        w = len(words)
        words.append((i, j))
        for k in range(i, j):
            idx[k] = w
        i = j
    return words, idx


def _value_bounds(text: str, ws: int, we: int):
    """Offsets of the factual VALUE inside the word ``text[ws:we]`` (the word without its prose wrapping).

    Slicing the word is proportional to the word's LENGTH, so :func:`spans` must call this once per word
    and not once per low token: an inline ``data:`` URI in an ordinary Markdown answer is a single
    52,000-character word with thousands of low records, which copied over 680 million characters for a
    result that never changes (fourth review, C8). The caller caches it alongside the classification.
    """
    word = text[ws:we]
    val = strip_wrap(word)
    if not val:
        return ws, we
    off = word.find(val)
    if off < 0:
        return ws, we
    return ws + off, ws + off + len(val)


def spans(toks, text: str, p_thr: float, margin_thr: float) -> list:
    """Low-confidence spans of one answer, in order, one per word. -> [Span].

    Consecutive low tokens inside the same word are ONE span (a BPE tokenizer splits a number into pieces and
    each piece would otherwise be reported on its own).

    A low token that falls entirely on the punctuation AROUND the value is not the value being guessed
    (second review): in ``use 42,`` a confident ``42`` followed by a low comma says nothing about the number,
    so it does not flag it.
    """
    offs, _ = align(toks, text)
    words, widx = _word_table(text)
    kinds: dict = {}
    bounds: dict = {}        # word index -> value offsets, computed ONCE per word (fourth review, C8)
    out: list = []
    cur = -1                 # index of the word the open span belongs to
    for i, t in enumerate(toks):
        if not is_low(t, p_thr, margin_thr):
            continue
        a, b = offs[i]
        if a < 0:
            w, ws, we = strip_wrap(t.text), -1, -1
            kind = word_kind(t.text)
            wi = -1
        else:
            # the token's own leading and trailing whitespace is not part of any word
            i0, j0 = a, min(len(text), max(b, a + 1))
            while i0 < j0 and text[i0].isspace():
                i0 += 1
            while j0 > i0 and text[j0 - 1].isspace():
                j0 -= 1
            if i0 >= j0 or widx[i0] < 0:      # a token made only of whitespace: no word
                continue
            wi = widx[i0]
            ws, we = words[wi]
            vs, ve = bounds[wi] if wi in bounds else bounds.setdefault(wi, _value_bounds(text, ws, we))
            if not (i0 < ve and j0 > vs):     # only the prose wrapping, not the value itself
                continue
            if wi in kinds:
                kind, w = kinds[wi]
            else:
                w = text[ws:we]
                kind = word_kind(w, at_start=_opens_sentence(text, ws))
                w = strip_wrap(w) or w
                kinds[wi] = (kind, w)
        if out and wi >= 0 and cur == wi:
            prev = out[-1]
            prev.i1 = i
            prev.p1 = min(prev.p1, t.p1)
            prev.margin = min(prev.margin, t.margin)
            continue
        out.append(Span(w, ws, we, i, i, t.p1, t.margin, kind))
        cur = wi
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


# llama.cpp validates `logprobs` on /v1/chat/completions and REFUSES it when `stream` is true and the tools
# array is not empty (tools/server/server-common.cpp, "logprobs is not supported with stream and tools").
# The proxy adds its own `recall` tool to nearly every managed request, so on that engine the streaming path
# would ask for a field the engine always rejects: one wasted round per request, and the alarm never acts.
# The combination is a property of the REQUEST, not of the engine, so a non-streaming request on the same
# proxy keeps asking (second review, functional BLOCKER).
NO_STREAM_TOOLS_KINDS = ("llama.cpp",)


def shape_ok(kind: str, stream: bool, tools: bool) -> bool:
    """May a request of THIS shape (streaming? tools?) carry the probability fields on THIS engine?

    False only for a combination the engine's own request validation documents as refused: the refusal is
    read off the engine's source, not guessed, so the proxy skips the probe instead of paying for it. It is
    deliberately NOT overridable by ``twin_uncertain_logprobs="on"``: "ask anyway" is about engines whose
    support is unknown, and this one is a known, documented, unconditional refusal.
    """
    return not (bool(stream) and bool(tools) and str(kind or "") in NO_STREAM_TOOLS_KINDS)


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
