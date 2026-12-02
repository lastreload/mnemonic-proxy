"""Run the reused issue 112 harness as part of the canonical unittest suite."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT / 'tests' / 'issue112'


class TestInvestigationRegressions(unittest.TestCase):
    def run_harness(self, script, name):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(os.environ.get('ISSUE112_EVIDENCE', temporary)) / name
            out.mkdir(parents=True, exist_ok=True)
            logpath = out / 'harness.log'
            with logpath.open('wb') as log:
                result = subprocess.run([sys.executable, str(HARNESS / script), str(ROOT), str(out)],
                                        stdout=log, stderr=subprocess.STDOUT, timeout=90)
            self.assertEqual(result.returncode, 0, logpath.read_text()[-8000:])

    def test_notes_and_distinct_conversations(self):
        self.run_harness('repro.py', 'notes-tracker')

    @unittest.skipUnless(hasattr(signal, 'SIGUSR1') and os.name == 'posix', 'POSIX signal harness')
    def test_first_sigint_and_restart(self):
        self.run_harness('sigint_repro.py', 'sigint')
