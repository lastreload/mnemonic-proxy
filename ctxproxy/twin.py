# Author: Maurizio Verde — LastReload
"""Twin protocol v1: the compact marker dialect the proxy speaks to a *twin* model.

A twin model is one trained (or fine-tuned) to read and write these markers. The whole dialect is OPT-IN:
with ``Config.twin_protocol`` empty and no accepted handshake header, nothing in this module is ever called
and the physical prompt is byte-identical to the one the proxy built before v1 existed.

This module is PURE: no imports from :mod:`ctxproxy.core`, no I/O, no state. Everything is a function of its
arguments, so the same conversation always produces the same markers (stable prefix, usable prompt cache).
See ``docs/twin-protocol.md`` for the normative specification.

Two directions:

proxy -> model
    ``<|mnemo v1|>``                      handshake / dialect version, one constant line
    ``<|mem …|>``                         a hidden block, in place of the text that was removed
    ``<|index|> … <|/index|>``            one line per hidden block
    ``<|facts|> … <|/facts|>``            the facts in force, each with its citation
    ``<|budget …|>``                      window used, hidden blocks, archived tokens

model -> proxy
    ``<|pin id=…|>`` / ``<|pin text="…"|>``
    ``<|fact key=… value=… src=…|>``
    ``<|drop id=…|>`` / ``<|failed id=…|>``

Security: foreign content (user text, tool output, files, the web, blocks returned by recall) is neutralized
with :func:`neutralize` before it can reach the model, so nothing it did not write can be mistaken for a
message from the proxy. The escape is reversible (:func:`restore`).
"""
from __future__ import annotations

import re

VERSION = "v1"
HEADER = "X-Mnemonic-Twin"
KV_PREFIX = "twin:"              # kv key: twin:<conv> -> "v1" | "off"
OFF = "off"

OPEN = "<|"
CLOSE = "|>"

# Every keyword that opens a marker of the protocol, in either direction. The neutralizer escapes exactly
# these: no other "<|" is touched, so the engine's own special tokens (<|im_start|> and friends) are intact.
KEYWORDS = ("mnemo", "mem", "index", "facts", "fact", "budget", "pin", "drop", "failed")

# Recognition is deliberately wider than production: whitespace after "<|", an optional "/" (closing fence),
# and any letter case. A hostile payload must not slip through by writing "<| MEM" or "<|/Index".
_KW_ALT = "|".join(sorted(KEYWORDS, key=len, reverse=True))
_MARK_OPEN = re.compile(r"<\|[ \t]*/?[ \t]*(?:%s)\b" % _KW_ALT, re.I)
_ESCAPED_OPEN = re.compile(r"<\\\|([ \t]*/?[ \t]*(?:%s)\b)" % _KW_ALT, re.I)

# ---------------------------------------------------------------- escape of foreign content


def neutralize(text):
    """Escape every protocol marker opening in text the proxy did not write.

    ``<|mem`` -> ``<\\|mem``. Reversible with :func:`restore`; idempotent (an already escaped marker is not
    escaped twice). Anything that is not a protocol keyword is left exactly as it is, including other
    ``<|…|>`` sequences such as a chat template's special tokens.
    """
    if not isinstance(text, str) or OPEN not in text:
        return text
    return _MARK_OPEN.sub(lambda m: "<\\|" + m.group(0)[2:], text)


def restore(text):
    """Inverse of :func:`neutralize` (only on the escaped protocol keywords)."""
    if not isinstance(text, str) or "<\\|" not in text:
        return text
    return _ESCAPED_OPEN.sub(lambda m: OPEN + m.group(1), text)


def has_marker(text) -> bool:
    """True if the text contains an un-escaped protocol marker opening."""
    return isinstance(text, str) and bool(_MARK_OPEN.search(text))


# ---------------------------------------------------------------- field syntax
_UNQUOTED_BAD = re.compile(r'[\s"|]')


def quote(value) -> str:
    """Render one field value: bare when it is safe, double-quoted otherwise.

    Newlines never survive: a marker is always exactly one line. ``"`` and ``\\`` are backslash-escaped,
    and any ``|`` inside a quoted value becomes ``\\x7c`` so the value can never close the marker.
    """
    s = "" if value is None else str(value)
    s = " ".join(s.split())
    if s and not _UNQUOTED_BAD.search(s):
        return s
    s = s.replace("\\", "\\\\").replace('"', '\\"').replace("|", "\\x7c")
    return '"%s"' % s


def unquote(value: str) -> str:
    """Inverse of :func:`quote` for a single field value."""
    s = value.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        s = s[1:-1]
        out, i = [], 0
        while i < len(s):
            if s[i] == "\\" and i + 1 < len(s):
                nxt = s[i + 1]
                if nxt == "x" and s[i + 2:i + 4] == "7c":
                    out.append("|")
                    i += 4
                    continue
                out.append(nxt if nxt in ('"', "\\") else "\\" + nxt)
                i += 2
                continue
            out.append(s[i])
            i += 1
        return "".join(out)
    return s


def marker(kind: str, fields, flag: str = "") -> str:
    """``<|<kind>[ <flag>][ k=v]*|>`` with the fields in the given order; empty values are dropped."""
    parts = [kind] + ([flag] if flag else [])
    for k, v in fields:
        if v is None or v == "":
            continue
        parts.append("%s=%s" % (k, quote(v)))
    return OPEN + " ".join(parts) + CLOSE


_FIELD = re.compile(r'([a-z_]+)=("(?:[^"\\]|\\.)*"|[^\s|]+)', re.I)


def fields_of(text: str) -> dict:
    """Fields of one marker body (``k=v`` pairs), values unquoted. Later repetitions win."""
    return {m.group(1).lower(): unquote(m.group(2)) for m in _FIELD.finditer(text)}


# ---------------------------------------------------------------- proxy -> model
KINDS = ("tool", "msg", "think", "args")
PROVS = ("tool_verified", "tool_error", "note", "user", "assistant", "pin")

HANDSHAKE = OPEN + "mnemo " + VERSION + CLOSE


def mem(block_id: str, kind: str, tok: int, prov: str, src: str = "", keys=(), superseded: str = "") -> str:
    """The placeholder of one hidden block.

    ``<|mem id=r1a2b3c4d5e6 kind=tool tok=3200 prov=tool_verified src="read src/app.py" key=PRAGMA,vault|>``
    """
    return marker("mem", [("id", block_id), ("kind", kind), ("tok", int(tok)), ("prov", prov),
                          ("superseded", superseded), ("key", ",".join(keys)), ("src", src)])


def index_line(block_id: str, kind: str, tok: int, prov: str, keys=(), superseded: str = "") -> str:
    """One line of the hidden-block index: the same fields as :func:`mem` without ``src``."""
    parts = ["id=%s" % block_id, "kind=%s" % kind, "tok=%d" % int(tok), "prov=%s" % prov]
    if superseded:
        parts.append("superseded=%s" % superseded)
    if keys:
        parts.append("key=%s" % quote(",".join(keys)))
    return " ".join(parts)


def index_block(lines, omitted: int = 0) -> str:
    """``<|index|>`` … ``<|/index|>``. Empty when there is nothing hidden (the block is then not emitted)."""
    if not lines:
        return ""
    body = list(lines)
    if omitted > 0:
        body.append("+%d older (recall query)" % omitted)
    return "\n".join([OPEN + "index" + CLOSE] + body + [OPEN + "/index" + CLOSE])


def fact_line(key: str, value: str, src: str) -> str:
    return "key=%s value=%s src=%s" % (quote(key), quote(value), src)


def facts_block(lines, omitted: int = 0) -> str:
    if not lines:
        return ""
    body = list(lines)
    if omitted > 0:
        body.append("+%d older (recall query)" % omitted)
    return "\n".join([OPEN + "facts" + CLOSE] + body + [OPEN + "/facts" + CLOSE])


def human_k(n: int) -> str:
    """48000 -> ``48k``; under 1000 the plain number (compact and stable)."""
    n = int(n)
    return "%dk" % (n // 1000) if n >= 1000 else str(n)


def budget(used_pct: int, hidden: int, archived_tokens: int) -> str:
    """``<|budget used=71% hidden=14 archived=48k|>`` — every field already quantized by the caller."""
    return OPEN + "budget used=%d%% hidden=%d archived=%s" % (int(used_pct), int(hidden),
                                                              human_k(archived_tokens)) + CLOSE


def bucket(value: float, step: int) -> int:
    """Quantize a percentage DOWN to a multiple of ``step`` (0 < step <= 100), clamped to 0..100.

    The budget line is the only part of the state block that would otherwise change at every turn: with the
    bucket it only changes when a real threshold is crossed, so the prefix cache survives.
    """
    step = max(1, min(100, int(step or 1)))
    v = max(0.0, min(100.0, float(value)))
    return min(100, int(v // step) * step)


def round_k(n: int) -> int:
    """Archived tokens rounded DOWN to the thousand (same reason as :func:`bucket`)."""
    n = int(n)
    return n - n % 1000 if n >= 1000 else n


# ---------------------------------------------------------------- keywords (rare terms of a block)
# The candidate terms must be the terms the FTS index really holds, otherwise a keyword would not find its
# own block with `recall query=…`. archive_fts uses `unicode61 remove_diacritics 2`, which splits on every
# character that is not a letter or a digit (so "journal_mode" is TWO terms, "journal" and "mode") and folds
# combining marks away ("città" is indexed as "citta").
_TERM = re.compile(r"[0-9A-Za-z\u00c0-\u024f\u0370-\u1fff]{3,24}")


def fold(term: str) -> str:
    """Case-fold and drop combining marks, like the index's ``remove_diacritics 2``."""
    import unicodedata
    out = unicodedata.normalize("NFD", term.lower())
    return "".join(c for c in out if not unicodedata.combining(c))


def terms_of(text: str) -> dict:
    """Candidate terms of a block -> number of occurrences, tokenized like ``archive_fts``."""
    out: dict = {}
    for m in _TERM.finditer(text or ""):
        t = fold(m.group(0))
        if len(t) < 3:
            continue
        out[t] = out.get(t, 0) + 1
    return out


def keywords(text: str, doc_freq, n: int = 4) -> list:
    """The ``n`` rarest terms of a block, by document frequency over the archive already indexed by FTS5.

    ``doc_freq`` maps a term to the number of archived blocks that contain it (a view over the existing FTS
    index, not a new model). Order: ascending document frequency, then descending number of occurrences in
    THIS block, then alphabetical. Fully deterministic; no semantics, no training.

    A term the index does not know (frequency 0) is sorted LAST, not first: not being in the index is not
    evidence of rarity, and such a term would not find its own block with ``recall query=…``.
    """
    if n <= 0:
        return []
    cand = terms_of(text)
    if not cand:
        return []
    unknown = 1 << 30
    scored = [(doc_freq(t) or unknown, -c, t) for t, c in cand.items()]
    scored.sort()
    return [t for _, _, t in scored[:n]]


# ---------------------------------------------------------------- superseded (deterministic)
def supersede_key(name: str, path: str, cmd: str):
    """Identity of the RESOURCE an operation observed, or None when it cannot be decided.

    Two deterministic criteria only, as documented:
      * ``path`` — the normalized path of the file argument (``a/./b`` and ``a/b`` are the same file);
      * ``cmd``  — the exact command, modulo runs of whitespace, run by the same tool.
    Anything else (no path, no command, a tool whose arguments we do not interpret) returns None: an
    uncertain case is NEVER marked.
    """
    p = (path or "").strip()
    if p:
        import posixpath
        q = p.replace("\\", "/")
        q = posixpath.normpath(q)
        return ("path", q)
    c = " ".join((cmd or "").split())
    if c:
        return ("cmd", (name or "").strip(), c)
    return None


# ---------------------------------------------------------------- model -> proxy
MARK_KINDS = ("pin", "fact", "drop", "failed")
_MARK = re.compile(r"<\|[ \t]*(pin|fact|drop|failed)\b([^|]*(?:\|(?!>)[^|]*)*)\|>", re.I)


def parse_marks(text: str) -> list:
    """Every model -> proxy mark in one assistant message, in order of appearance.

    -> ``[{"mark": "pin"|"fact"|"drop"|"failed", "fields": {...}, "span": (a, b), "text": "<|…|>"}]``.
    No validation beyond the syntax: the caller decides whether an id belongs to this conversation and
    whether a fact carries a usable citation (both are refused in the journal, not here).
    """
    out = []
    for m in _MARK.finditer(text or ""):
        out.append({"mark": m.group(1).lower(), "fields": fields_of(m.group(2)),
                    "span": (m.start(), m.end()), "text": m.group(0)})
    return out


def strip_marks(text: str) -> str:
    """Remove the model -> proxy marks from a text (``twin_strip_marks``).

    Only the markers go: not one character of the surrounding text is touched, so the streaming filter and
    the non-streaming path produce exactly the same result and no trailing space is ever eaten.
    """
    if not isinstance(text, str) or OPEN not in text:
        return text
    return _MARK.sub("", text)


class MarkFilter:
    """Streaming filter for ``twin_strip_marks``: removes marks from an SSE text stream.

    A marker can arrive split across any number of chunks, so the filter holds back the longest suffix that
    could still be the beginning of one and releases it as soon as that becomes impossible. ``flush()``
    returns whatever was held when the stream ends (an unterminated marker is NOT swallowed: an incomplete
    ``<|pin`` is text, not a mark).
    """

    # The longest prefix we may ever need to hold: "<|" + the longest keyword + its fields. Fields are
    # bounded by the first "|>" so only the opening needs a bound; 4096 chars is far beyond any real mark
    # and keeps a hostile stream from growing the buffer without limit.
    MAX_HOLD = 4096
    _PARTIAL = re.compile(r"<\|?[ \t]*/?[ \t]*[a-z]*$", re.I)

    def __init__(self):
        self.buf = ""

    def feed(self, chunk: str) -> str:
        """-> the text that can be published now (possibly empty)."""
        self.buf += chunk or ""
        out = strip_marks(self.buf) if _MARK.search(self.buf) else self.buf
        if _MARK.search(self.buf):
            # Marks already complete are gone; keep only the tail after the last one for the partial check.
            self.buf = out
        hold = self._hold_len(self.buf)
        if hold > self.MAX_HOLD:
            hold = 0
        pub = self.buf[:len(self.buf) - hold] if hold else self.buf
        self.buf = self.buf[len(self.buf) - hold:] if hold else ""
        return pub

    def _hold_len(self, s: str) -> int:
        """Length of the suffix of ``s`` that could still become a mark."""
        m = self._PARTIAL.search(s)
        if m and self._may_open(s[m.start():]):
            return len(s) - m.start()
        # An opening already complete but without its "|>" yet: hold from the last unclosed opening.
        last = None
        for mm in _MARK_OPEN.finditer(s):
            if CLOSE not in s[mm.start():]:
                last = mm.start()
        if last is not None and _MARK.search(s[last:]) is None:
            if re.match(r"<\|[ \t]*/?[ \t]*(?:%s)\b" % "|".join(MARK_KINDS), s[last:], re.I):
                return len(s) - last
        return 0

    @staticmethod
    def _may_open(tail: str) -> bool:
        t = tail.lower().lstrip("<").lstrip("|").strip().lstrip("/").strip()
        return any(k.startswith(t) for k in MARK_KINDS) if t else True

    def flush(self) -> str:
        out, self.buf = self.buf, ""
        return out


# ---------------------------------------------------------------- handshake
def normalize(value) -> str:
    """A handshake value -> ``"v1"`` (accepted) or ``""`` (anything else, including None and "off")."""
    v = str(value or "").strip().lower()
    return VERSION if v == VERSION else ""
