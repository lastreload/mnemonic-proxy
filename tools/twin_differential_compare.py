# Author: Maurizio Verde — LastReload
"""Compare complete wire-proof-v2 dumps, never trusting a stored digest.

All metadata must match. --counter-proof permits ONLY a twin-mode difference for
an explicit baseline-off/branch-on sensitivity check; it never blesses contents.
The baseline lacks three extension tables. Absence equals an EMPTY twin table,
not a populated table. No other persistence or wire difference is normalized.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys

MARKERS = ("<|mem", "<|mnemo", "<|fact", "<|budget", "<|pin", "<|drop", "<|failed", "<|index")
EMPTY_EXTENSIONS = {"twin_facts", "twin_marks", "twin_keys"}
ESCAPED = re.compile(r"<\\+\||&lt;\|")


def digest(scenario):
    payload = {k: v for k, v in scenario.items() if k != "sha256"}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def differences(left, right, path, errors):
    if type(left) is not type(right):
        errors.append("%s: type differs (%s vs %s)" % (path, type(left).__name__, type(right).__name__))
    elif isinstance(left, dict):
        for key in sorted(left.keys() | right.keys()):
            child = path + "/" + key
            if key not in left or key not in right:
                value = left.get(key, right.get(key))
                if path.endswith("/sqlite") and key in EMPTY_EXTENSIONS and value.get("rows") == []:
                    continue
                errors.append("%s: missing on %s" % (child, "left" if key not in left else "right"))
            else:
                differences(left[key], right[key], child, errors)
    elif isinstance(left, list):
        if len(left) != len(right):
            errors.append("%s: %d items vs %d" % (path, len(left), len(right)))
        for index, (x, y) in enumerate(zip(left, right)):
            differences(x, y, "%s[%d]" % (path, index), errors)
    elif left != right:
        if isinstance(left, str):
            offset = next((i for i, (x, y) in enumerate(zip(left, right)) if x != y), min(len(left), len(right)))
            start = max(0, offset - 30)
            errors.append("%s: differ at offset %d\n    left : %r\n    right: %r" %
                          (path, offset, left[start:offset + 90], right[start:offset + 90]))
        else:
            errors.append("%s: %r vs %r" % (path, left, right))


def marker_invariant(name, scenario, side, enabled, errors):
    if enabled:
        return
    text = "".join(scenario["prompts"])
    for marker in MARKERS:
        actual = text.count(marker)
        expected = scenario["marker_counts"].get(marker)
        if actual != expected or (scenario["marks"] and not actual):
            errors.append("%s/%s: marker count %r: captured %d, expected %r" %
                          (name, side, marker, actual, expected))
    escaped = ESCAPED.search(text)
    if escaped:
        errors.append("%s/%s: content was escaped with protocol off: %r" % (name, side, escaped.group()))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("left")
    ap.add_argument("right")
    ap.add_argument("--max-errors", type=int, default=12)
    ap.add_argument("--counter-proof", action="store_true", help="permit twin-mode metadata difference only")
    a = ap.parse_args()
    with open(a.left, encoding="utf-8") as f:
        left = json.load(f)
    with open(a.right, encoding="utf-8") as f:
        right = json.load(f)
    lm, rm = dict(left["meta"]), dict(right["meta"])
    if a.counter_proof:
        lm.pop("twin", None)
        rm.pop("twin", None)
    errors = []
    differences(lm, rm, "metadata", errors)
    if errors:
        print("refusing comparison: different metadata\n" + "\n".join(errors))
        return 2
    if set(left["scenarios"]) != set(right["scenarios"]):
        print("refusing comparison: different scenario sets")
        return 2
    errors = []
    for name in sorted(left["scenarios"]):
        x, y = left["scenarios"][name], right["scenarios"][name]
        start = len(errors)
        for side, s in (("left", x), ("right", y)):
            actual = digest(s)
            if s.get("sha256") != actual:
                errors.append("%s/%s: stored sha256 %r does not match recomputed %s" %
                              (name, side, s.get("sha256"), actual))
        # Digests are integrity checks, NEVER a shortcut around content comparison.
        differences({k: v for k, v in x.items() if k != "sha256"},
                    {k: v for k, v in y.items() if k != "sha256"}, name, errors)
        for side, s, metadata in (("left", x, left["meta"]), ("right", y, right["meta"])):
            marker_invariant(name, s, side, metadata["twin"], errors)
        print("%s %s prompts=%d client=%d" %
              (name, "identical" if len(errors) == start else "DIFFERENT", len(x["prompts"]), len(x["client"])))
    if errors:
        print("%d problems:" % len(errors))
        for error in errors[:a.max_errors]:
            print(" - " + error)
        if len(errors) > a.max_errors:
            print(" ... and %d more" % (len(errors) - a.max_errors))
        return 1
    print("byte-for-byte identical on both trees (including persistence; empty twin extensions permitted).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
