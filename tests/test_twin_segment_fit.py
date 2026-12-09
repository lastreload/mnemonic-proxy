# Author: Maurizio Verde — LastReload
"""Complete HTTP pin/handoff regression; isolate the differential clock in a child."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROBE = r'''
import importlib.util, json, os, sys
root, state, streamarg, linesarg = sys.argv[1:]
sys.argv = ["pin-fit", "--tree", root]
spec = importlib.util.spec_from_file_location("pin_driver", os.path.join(root, "tools", "twin_differential.py"))
d = importlib.util.module_from_spec(spec)
spec.loader.exec_module(d)
name = "chat-sync-small-default"
_, conf, _, _, _, _ = next(x for x in d.SCENARIOS if x[0] == name)
run = d.Run({**conf, "twin_protocol": "v1"}, state, name, 20)
stream, lines = streamarg == "1", int(linesarg)
requirements = "[[importante]]\n" + "\n".join(
    "Componente replica-%02d: conserva la porta %d e il volume dati durante il cambio di versione." % (i, 4200+i)
    for i in range(24)) + "\n[[/importante]]"
messages = [{"role": "system", "content": d.SYS},
            {"role": "user", "content": "Conserva i requisiti di aggiornamento.\n" + requirements}]
try:
    d.post_history(run, messages, stream, "chat", 0, "answer")
    messages += [d.answer_message(0), {"role": "user", "content":
        "Confronta il report con i requisiti fissati.\n" + d.blob("services-00", lines)}]
    body = {"model": "m", "messages": messages, "tools": d.TOOLS, "max_tokens": 512, "stream": stream}
    if lines == 565:
        run.post("/v1/chat/completions", body, 1, "answer")
        body["max_tokens"] = 128
        run.post("/v1/chat/completions", body, 1, "answer")
    else:
        try:
            run.post("/v1/chat/completions", body, 1, "answer")
        except AssertionError as exc:
            assert "client HTTP 400" in str(exc), str(exc)
        else:
            raise AssertionError("oversized current report unexpectedly fit")
    segments = run.proxy.store.db.execute("SELECT count(*) FROM segments").fetchone()[0]
finally:
    got = run.close()
if lines == 565:
    assert [c["status"] for c in got["client"]] == [200, 200, 200]
    assert not any(e["event"] == "response_no_fit" for e in got["journal"])
    switches = [e for e in got["journal"] if e["event"] == "switch"]
    assert len(switches) == 1 and switches[0]["cut_index"] == 1, switches
    assert len([e for e in got["script"] if e["lane"] == "notes"]) == 1
    assert segments == 1, segments
else:
    assert segments == 0, segments
if stream:
    for c in got["client"]:
        if c["status"] == 200:
            frames = [line[6:] for line in bytes.fromhex(c["body_hex"]).splitlines() if line.startswith(b"data: ")]
            assert frames[-1] == b"[DONE]", frames[-1:]
            assert not any("error" in json.loads(frame) for frame in frames[:-1]), frames
print(json.dumps({"statuses": [c["status"] for c in got["client"]], "segments": segments,
                  "clamps": [e for e in got["journal"] if e["event"] == "response_clamped"]}))
'''


class TestPinnedSegmentFit(unittest.TestCase):
    def probe(self, stream, lines):
        with tempfile.TemporaryDirectory() as state:
            cp = subprocess.run([sys.executable, "-c", PROBE, ROOT, state, str(int(stream)), str(lines)],
                                cwd=ROOT, capture_output=True, text=True, timeout=90)
        self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)

    def test_long_pin_keeps_the_best_fitting_cut_and_retry_remains_usable(self):
        for stream in (False, True):
            with self.subTest(stream=stream):
                self.probe(stream, 565)

    def test_no_candidate_with_output_room_is_not_persisted(self):
        self.probe(False, 600)
