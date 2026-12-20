"""Public tree hygiene.

The repository is public: no machine names, local paths, private IPs, task IDs or
internal reviewer labels may land in it. This test scans the tracked files and fails
if any of the patterns below appears. The patterns are built at runtime so this
file (the scanner) is not matched by its own rules.
"""
from __future__ import annotations

import pathlib
import re
import subprocess
import unittest

# Built from pieces so the scanner source does not contain the literals it looks for.
_PATTERNS = (
    re.compile(r"pc" + r"4070ti", re.IGNORECASE),
    re.compile(r"ai" + r"395", re.IGNORECASE),
    re.compile(r"mv" + r"linna", re.IGNORECASE),
    re.compile(r"/mnt/" + r"mneme", re.IGNORECASE),
    re.compile(r"/home/" + r"mverde", re.IGNORECASE),
    re.compile(r"10" + r"\.77\.77\."),
    re.compile(r"\bt_" + r"[0-9a-f]{8}\b"),
)

ROOT = pathlib.Path(__file__).resolve().parents[1]


def tracked_files() -> list[str]:
    try:
        out = subprocess.check_output(["git", "ls-files"], cwd=ROOT, text=True)
    except (OSError, subprocess.CalledProcessError):
        return [str(p.relative_to(ROOT)) for p in ROOT.rglob("*") if p.is_file() and ".git" not in p.parts]
    return [line for line in out.splitlines() if line]


def scan() -> list[str]:
    hits: list[str] = []
    for rel in tracked_files():
        path = ROOT / rel
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if b"\x00" in data[:4096]:  # binary: not a text document
            continue
        text = data.decode("utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), 1):
            for pattern in _PATTERNS:
                match = pattern.search(line)
                if match:
                    hits.append(f"{rel}:{lineno}: {match.group(0)!r}")
    return hits


class PublicTreeHygiene(unittest.TestCase):
    def test_no_internal_machine_paths_or_ids(self):
        hits = scan()
        self.assertEqual(hits, [], "public tree contains internal identifiers:\n" + "\n".join(hits))