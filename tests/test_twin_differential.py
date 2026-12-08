# Author: Maurizio Verde — LastReload
"""Guard on the differential harness (`tools/twin_differential.py`), so it cannot rot unnoticed.

The proof itself needs two worktrees (`main` and the branch) and is run by hand — see RESULT-A.md § 10. What
CI can check cheaply is that the harness is still reproducible and that it really looks at what it claims:
with the protocol off, content that already carries protocol markers reaches the engine untouched and nothing
is escaped.

The script is run as a SUBPROCESS on purpose: it freezes `time.time` and replaces `uuid.uuid4` process-wide,
which must not leak into the rest of the suite.

    python3 -m unittest -v tests.test_twin_differential
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "tools", "twin_differential.py")
SCENARIOS = "chat-marks-default,anthropic-sync-rich"


def run_dump(out: str, state: str) -> dict:
    cp = subprocess.run([sys.executable, SCRIPT, "--out", out, "--state", state, "--only", SCENARIOS,
                         "--turns", "4", "--lines", "12"], cwd=ROOT, capture_output=True, text=True,
                        timeout=600)
    assert cp.returncode == 0, cp.stdout + cp.stderr
    with open(out, encoding="utf-8") as f:
        return json.load(f)


class TestTwinDifferentialHarness(unittest.TestCase):
    def test_reproducible_and_markers_untouched(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            a = run_dump(os.path.join(tmp, "a.json"), os.path.join(tmp, "sa"))
            b = run_dump(os.path.join(tmp, "b.json"), os.path.join(tmp, "sb"))
        self.assertEqual(sorted(a["scenarios"]), sorted(SCENARIOS.split(",")))
        for name in a["scenarios"]:
            x, y = a["scenarios"][name], b["scenarios"][name]
            # two runs of the same tree must agree, otherwise a difference between two trees means nothing
            self.assertEqual(x["sha256"], y["sha256"], "%s is not reproducible" % name)
            self.assertEqual(x["prompts"], y["prompts"], name)
            self.assertEqual(x["client"], y["client"], name)
            self.assertTrue(x["prompts"] and x["client"], name)
            self.assertTrue(all(c["status"] == 200 for c in x["client"]), name)
        blob = "".join(a["scenarios"]["chat-marks-default"]["prompts"])
        # the rendered prompt is JSON-quoted by the fake engine's template stand-in, so the marker's own
        # double quotes appear escaped: match on the marker head, which is what the proxy would rewrite.
        for marker in ("<|mem id=r00000000dead", "<|mnemo v1|>", "<|fact key=payments_port", "<|budget ",
                       "<|drop id=", "<|failed id=", "<|index|>", "<|pin text="):
            self.assertIn(marker, blob, "with the protocol off %r must reach the engine untouched" % marker)
        # `<\|mem …` is the escape the protocol uses; json.dumps in the engine's template stand-in doubles
        # the backslash, so one regex has to cover both forms.
        self.assertIsNone(re.search(r"<\\+\|", blob), "nothing may be escaped with the protocol off")


if __name__ == "__main__":
    unittest.main()
