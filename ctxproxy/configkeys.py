"""Top-level `--config` keys that the proxy does not know, and how they are shown.

Used by the server at startup, by `mnemonic-proxy check` and by the profile loader, so all of them report the same
keys in the same words. Key names come from a user-edited file and end up in logs and terminals: a name is shown
only when it looks like one of our field names (lowercase snake_case, short parts), never otherwise. Anything else
(control characters, escapes, very long strings, mixed-case or long runs that look like a token pasted in the
wrong place) is replaced by its length and a short hash. The number of names shown is capped.
"""
from __future__ import annotations

import dataclasses
import difflib
import hashlib
import json
import re

from .core import Config

FIELD_SHAPE = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*\Z")
MAX_NAME, MAX_PART = 48, 16      # every real field: <= 41 characters, parts <= 12
SHOWN = 10
WHERE = "https://github.com/lastreload/mnemonic-proxy/blob/main/docs/configuration.md#every-configuration-field"


def field_names() -> set[str]:
    return {f.name for f in dataclasses.fields(Config)}


def unknown_fields(raw_cfg: dict) -> list[str]:
    """`profiles` and `default_profile` are Config fields too, so they are never reported here."""
    names = field_names()
    return sorted(k for k in raw_cfg if k not in names)


def looks_like_a_field(key: str) -> bool:
    return (len(key) <= MAX_NAME and FIELD_SHAPE.match(key) is not None
            and all(len(p) <= MAX_PART for p in key.split("_")))


def safe_key(key: str) -> str:
    if looks_like_a_field(key):
        close = difflib.get_close_matches(key, sorted(field_names()), n=1, cutoff=0.8)
        return "%s (did you mean %s?)" % (key, close[0]) if close else key
    digest = hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()[:8]
    return "<key not shown: %d chars, sha256 %s>" % (len(key), digest)


def safe_text(text, limit: int = 200) -> str:
    """A file name or other free text as one printable ASCII token of bounded length."""
    text = str(text)
    if not (text.isascii() and text.isprintable()):
        text = json.dumps(text, ensure_ascii=True)
    return text if len(text) <= limit else text[:limit] + "...(%d chars)" % len(text)


def describe(keys) -> str:
    keys = list(keys)
    shown = ", ".join(safe_key(k) for k in keys[:SHOWN])
    if len(keys) > SHOWN:
        shown += " and %d more" % (len(keys) - SHOWN)
    return shown
