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

# Ingestion ceiling of ONE mark, in characters. A candidate longer than this is not a mark: the history
# scanner refuses it (core._twin_limited_marks) and the streaming filter releases it as literal text instead
# of holding it, and every delta behind it, until the end of the stream.
MARK_MAX_CHARS = 8192


class Refused(ValueError):
    """A twin-protocol request the proxy refuses at the boundary: the documented HTTP 400.

    The protocol rejects, never rewrites, a marker in a STRUCTURAL position -- a tool schema outside its
    descriptions, a tool-call name or identifier -- because rewriting it would answer a different request.
    Every API maps this to 400 before it commits any response headers, streaming included.
    """

    status = 400

# Every keyword that opens a marker of the protocol, in either direction. The neutralizer escapes exactly
# these: no other "<|" is touched, so the engine's own special tokens (<|im_start|> and friends) are intact.
KEYWORDS = ("mnemo", "mem", "index", "facts", "fact", "budget", "pin", "drop", "failed")

# Recognition is deliberately wider than production: whitespace after "<|", an optional "/" (closing fence),
# and any letter case. A hostile payload must not slip through by writing "<| MEM" or "<|/Index".
_KW_ALT = "|".join(sorted(KEYWORDS, key=len, reverse=True))
_MARK_OPEN = re.compile(r"<\|[ \t]*/?[ \t]*(?:%s)\b" % _KW_ALT, re.I)
_ESCAPE_OPEN = re.compile(r"<(\\*)\|([ \t]*/?[ \t]*(?:%s)\b)" % _KW_ALT, re.I)
_ESCAPED_OPEN = re.compile(r"<(\\+)\|([ \t]*/?[ \t]*(?:%s)\b)" % _KW_ALT, re.I)

# ---------------------------------------------------------------- escape of foreign content


def neutralize(text):
    """Escape every protocol marker opening in text the proxy did not write.

    ``<|mem`` -> ``<\\|mem``; an existing run of backslashes before the opening pipe gains one
    backslash too. Thus ``restore(neutralize(text)) == text`` even for preescaped input and after
    serialization. Other special tokens, such as a chat template's ``<|im_start|>``, are untouched.

    This is a one-layer encoding, not an idempotent sanitizer: callers must encode original text once
    at the rendering boundary, not encode previously rendered prompts again. To refresh text KNOWN to
    have one encoding layer, use ``neutralize(restore(text))``; never restore untrusted raw input first.
    """
    if not isinstance(text, str) or "<" not in text:
        return text
    return _ESCAPE_OPEN.sub(lambda m: "<\\" + m.group(1) + "|" + m.group(2), text)


def restore(text):
    """Remove exactly one :func:`neutralize` layer from known encoded text."""
    if not isinstance(text, str) or "<\\" not in text:
        return text
    return _ESCAPED_OPEN.sub(lambda m: "<" + m.group(1)[1:] + "|" + m.group(2), text)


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
# Field alternatives are disjoint, and neither permits a raw pipe or a line break. In particular a
# malformed outer opening cannot consume a nested, genuinely contiguous mark.
_INLINE_FORBIDDEN = "\t\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029"
_MARK_VALUE = (r'(?-i:"(?:[^"\\|' + re.escape(_INLINE_FORBIDDEN) +
               r']|\\(?:["\\]|x7c))*"|[^\s"|]+)')
_MARK_FIELDS = r'((?:[ \t]+(?a:[a-z_]+)=' + _MARK_VALUE + r')*)'
_MARK = re.compile(r'<\|[ \t]*((?a:pin|fact|drop|failed))' + _MARK_FIELDS + r'\|>', re.I)


def parse_marks(text: str, limit=None) -> list:
    """Every model -> proxy mark in one assistant message, in order of appearance.

    -> ``[{"mark": "pin"|"fact"|"drop"|"failed", "fields": {...}, "span": (a, b), "text": "<|…|>"}]``.
    No validation beyond the syntax: the caller decides whether an id belongs to this conversation and
    whether a fact carries a usable citation (both are refused in the journal, not here). ``limit=None``
    reads all matches; a non-positive limit reads none. A positive limit stops the iterator immediately
    after that many marks, without scanning or materializing the remaining matches.
    """
    out = []
    if limit is not None and limit <= 0:
        return out
    for m in _MARK.finditer(text or ""):
        out.append({"mark": m.group(1).lower(), "fields": fields_of(m.group(2)),
                    "span": (m.start(), m.end()), "text": m.group(0)})
        if limit is not None and len(out) >= limit:
            break
    return out


def strip_marks(text: str) -> str:
    """Remove contiguous model -> proxy marks, identically to the streaming path.

    Surrounding text is preserved. If deleting a nested mark would join fragments into another live
    marker, that opening is escaped rather than executed, removed recursively, or published live.
    """
    if not isinstance(text, str) or OPEN not in text:
        return text
    scanner = MarkFilter()
    return scanner.feed(text) + scanner.flush()


class _MarkScanner:
    """Incremental recognizer for the same field grammar as ``_MARK``.

    Events are ``(text, is_mark)``. Failed candidates are emitted unchanged, with a possible nested
    opening retained. Lists and a finite state avoid rescanning long fields for each arriving chunk.
    """

    def __init__(self, guard_openings=False):
        self.parts = []
        self.state = "text"
        self.word = ""
        self.guard_openings = guard_openings
        self.kinds = KEYWORDS + tuple("/" + k for k in KEYWORDS) if guard_openings else MARK_KINDS

    def flush(self):
        text = "".join(self.parts)
        self.parts.clear()
        self.state, self.word = "text", ""
        return text

    def push(self, c):
        event = self._push(c)
        if event is None and len(self.parts) > MARK_MAX_CHARS:
            # Bounded decision. A candidate longer than the protocol's own ingestion ceiling is NOT a mark
            # (the history scan refuses it too), so it is released as literal text. Retaining it until the
            # end of the stream would buffer without end, block every unrelated delta behind it and make the
            # work quadratic in the length of a single hostile field (third review, security HIGH 10).
            # The output guard still escapes what it releases: the client never receives a live opening.
            return self.flush(), self.guard_openings
        return event

    def _push(self, c):
        if self.state == "text":
            if c != "<":
                return c, False
            self.parts.append(c)
            self.state = "pipe"
            return None
        self.parts.append(c)
        state = self.state
        lower = c.lower()
        name_char = "a" <= c <= "z" or "A" <= c <= "Z" or c == "_"
        if state == "pipe" and c == "|":
            self.state = "leading"
        elif state in ("leading", "slash") and c in " \t":
            pass
        elif state == "leading" and self.guard_openings and c == "/":
            self.word, self.state = "/", "slash"
        elif state in ("leading", "slash", "kind") and any(k.startswith(self.word + lower) for k in self.kinds):
            self.word += lower
            self.state = "kind"
        elif state == "kind" and self.word in MARK_KINDS and c in " \t|":
            self.state = "close" if c == "|" else "field"
        elif state == "field" and c in " \t":
            pass
        elif state == "field" and name_char:
            self.state = "name"
        elif state == "name" and name_char:
            pass
        elif state == "name" and c == "=":
            self.state = "value"
        elif state == "value" and c == '"':
            self.state = "quoted"
        elif state == "value" and not c.isspace() and c not in '"|':
            self.state = "bare"
        elif state in ("bare", "after") and c in " \t|":
            self.state = "close" if c == "|" else "field"
        elif state == "bare" and not c.isspace() and c not in '"|':
            pass
        elif state == "quoted" and c == '"':
            self.state = "after"
        elif state == "quoted" and c == "\\":
            self.state = "escape"
        elif state == "quoted" and c != "|" and c not in _INLINE_FORBIDDEN:
            pass
        elif state == "escape" and c in '\\"':
            self.state = "quoted"
        elif state == "escape" and c == "x":
            self.state = "hex7"
        elif state == "hex7" and c == "7":
            self.state = "hexc"
        elif state == "hexc" and c == "c":
            self.state = "quoted"
        elif state == "close" and c == ">":
            return self.flush(), True
        else:
            # A raw pipe cannot occur in a value. If it invalidated an outer candidate, the final
            # '<|' may instead open an inner mark; never discard that original source text.
            text = self.flush()
            if len(text) > 3 and text[-3:-1] == OPEN:
                # In a bare value, '<' can be the last value character and '|' its closing pipe.
                # Only the following non-'>' character proves this was a nested opening instead.
                self.parts.extend(OPEN)
                self.state = "leading"
                nested = self.push(text[-1])
                return text[:-3] + (nested[0] if nested is not None else ""), False
            keep = 2 if text.endswith(OPEN) else 1 if text.endswith("<") else 0
            if keep:
                self.parts.extend(text[-keep:])
                self.state = "leading" if keep == 2 else "pipe"
                text = text[:-keep]
            return text, False
        return None


class MarkFilter:
    """Chunk-invariant mark removal with a separate guard for deletion seams.

    Only ORIGINAL contiguous marks are removed. A second recognizer holds possible output markers;
    if a deletion joins their fragments, the resulting opening is escaped instead of reparsed as a
    model instruction. Incomplete and malformed input is never truncated, regardless of field size.
    It must be retained until ruled out or returned verbatim by ``flush()`` at the end of the stream.
    """

    def __init__(self):
        self._raw = _MarkScanner()
        self._safe = _MarkScanner(guard_openings=True)
        self._tainted = False

    @property
    def buf(self):
        """The pending text, exposed for stream ordering without changing filter state."""
        return "".join(self._safe.parts) + "".join(self._raw.parts)

    @property
    def pending_len(self) -> int:
        """How many characters are held back, in constant time.

        The ordering queue asks this once per delta: joining the buffer instead made the work quadratic in
        the length of the pending candidate (third review, security HIGH 10)."""
        return len(self._safe.parts) + len(self._raw.parts)

    def _publish(self, text, out):
        for c in text:
            event = self._safe.push(c)
            if event is not None:
                plain, is_mark = event
                out.append(neutralize(plain) if is_mark or self._tainted else plain)
                self._tainted = False

    def feed(self, chunk: str) -> str:
        """Return the text that can be published now (possibly empty)."""
        out = []
        for c in chunk or "":
            event = self._raw.push(c)
            if event is None:
                continue
            text, is_mark = event
            if not is_mark:
                self._publish(text, out)
            elif self._safe.parts:
                self._tainted = True
                pending = "".join(self._safe.parts)
                if has_marker(pending):
                    out.append(neutralize(self._safe.flush()))
                    self._tainted = False
        return "".join(out)

    def flush(self) -> str:
        out = []
        self._publish(self._raw.flush(), out)
        pending = self._safe.flush()
        out.append(neutralize(pending) if self._tainted else pending)
        self._tainted = False
        return "".join(out)


# ---------------------------------------------------------------- handshake
def normalize(value) -> str:
    """A handshake value -> ``"v1"`` (accepted) or ``""`` (anything else, including None and "off")."""
    v = str(value or "").strip().lower()
    return VERSION if v == VERSION else ""
