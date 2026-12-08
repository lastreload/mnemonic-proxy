# Author: Maurizio Verde — LastReload
"""Compare two dumps produced by `tools/twin_differential.py` on two trees.

    python3 tools/twin_differential_compare.py main.json branch.json

Exit code 0 only if, scenario by scenario, the physical prompts, the request bodies the engine received, the
replies the client got (status, content type and body) and the ordered journal events are identical. On a
difference it prints WHERE it is (scenario, index, first differing offset, a window of both sides), because a
difference has to be fixed with a red->green test, not explained away.

It also checks the invariant the card asks for in so many words: content that already carries protocol
markers (`<|mem`, `<|fact`, `<|mnemo`, `<|budget`, `<|pin`, `<|drop`, `<|failed`, `<|index`) reaches the
engine untouched, and nothing is escaped, when the protocol is off.
"""
from __future__ import annotations

import argparse
import json
import re
import sys

MARKERS = ("<|mem", "<|mnemo", "<|fact", "<|budget", "<|pin", "<|drop", "<|failed", "<|index")
# The protocol escapes a marker as `<\|mem …`; the fake engine renders content through json.dumps, so the
# backslash itself is doubled there. One regex covers both forms, plus an HTML-escaped variant.
ESCAPED = re.compile(r"<\\+\||&lt;\|")


def first_diff(a: str, b: str) -> int:
    n = min(len(a), len(b))
    for i in range(n):
        if a[i] != b[i]:
            return i
    return n if len(a) != len(b) else -1


def window(s: str, i: int, w: int = 110) -> str:
    return repr(s[max(0, i - w // 2): i + w])


def compare_list(name: str, kind: str, xs: list, ys: list, errors: list) -> None:
    if len(xs) != len(ys):
        errors.append("%s/%s: %d items on the left, %d on the right" % (name, kind, len(xs), len(ys)))
    for i, (x, y) in enumerate(zip(xs, ys)):
        sx = x if isinstance(x, str) else json.dumps(x, sort_keys=True, ensure_ascii=False)
        sy = y if isinstance(y, str) else json.dumps(y, sort_keys=True, ensure_ascii=False)
        if sx == sy:
            continue
        k = first_diff(sx, sy)
        errors.append("%s/%s[%d]: differ at offset %d (%d vs %d chars)\n    left : %s\n    right: %s"
                      % (name, kind, i, k, len(sx), len(sy), window(sx, k), window(sy, k)))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("left", help="dump produced on main")
    ap.add_argument("right", help="dump produced on the branch")
    ap.add_argument("--max-errors", type=int, default=12)
    a = ap.parse_args()
    with open(a.left, encoding="utf-8") as f:
        L = json.load(f)
    with open(a.right, encoding="utf-8") as f:
        R = json.load(f)
    errors: list = []
    if set(L["scenarios"]) != set(R["scenarios"]):
        print("different scenario sets: %s" % (set(L["scenarios"]) ^ set(R["scenarios"])))
        return 2
    n_prompts = n_client = n_bytes = 0
    for name in sorted(L["scenarios"]):
        x, y = L["scenarios"][name], R["scenarios"][name]
        same = x["sha256"] == y["sha256"]
        n_prompts += len(x["prompts"])
        n_client += len(x["client"])
        n_bytes += sum(len(p) for p in x["prompts"]) + sum(len(c["body"]) for c in x["client"])
        if not same:
            compare_list(name, "prompt", x["prompts"], y["prompts"], errors)
            compare_list(name, "request", x["requests"], y["requests"], errors)
            compare_list(name, "client", x["client"], y["client"], errors)
            compare_list(name, "journal", x["journal_events"], y["journal_events"], errors)
            if not errors or not errors[-1].startswith(name):
                errors.append("%s: same parts but different digest (%s vs %s)"
                              % (name, x["sha256"][:16], y["sha256"][:16]))
        # the markers invariant, checked on the right-hand (branch) dump
        blob = "".join(y["prompts"])
        if y.get("marks"):
            for m in MARKERS[:3]:
                if m not in blob:
                    errors.append("%s: the hostile marker %r never reached the engine: the scenario is not "
                                  "exercising what it claims" % (name, m))
        m = ESCAPED.search(blob)
        if m:
            errors.append("%s: content was escaped (%r at offset %d) with the protocol off"
                          % (name, m.group(0), m.start()))
        print("%-32s %s  prompts=%-4d client=%-4d" % (name, "identical" if same else "DIFFERENT",
                                                      len(x["prompts"]), len(x["client"])))
    print("\n%d scenarios, %d physical prompts, %d client replies, %.1f MB of compared text"
          % (len(L["scenarios"]), n_prompts, n_client, n_bytes / 1e6))
    if errors:
        print("\n%d problems:" % len(errors))
        for e in errors[:a.max_errors]:
            print(" -", e)
        if len(errors) > a.max_errors:
            print(" ... and %d more" % (len(errors) - a.max_errors))
        return 1
    print("byte-for-byte identical on both trees.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
