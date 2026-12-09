# Author: Maurizio Verde — LastReload
"""Exercise the proof as subprocesses; its clock and UUID patches must not leak into tests."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "tools", "twin_differential.py")
COMPARE = os.path.join(ROOT, "tools", "twin_differential_compare.py")
MARKERS = ("<|mem", "<|mnemo", "<|fact", "<|budget", "<|pin", "<|drop", "<|failed", "<|index")


def digest(scenario):
    return hashlib.sha256(json.dumps({k: v for k, v in scenario.items() if k != "sha256"},
                                    ensure_ascii=False, sort_keys=True).encode()).hexdigest()


class TestTwinDifferentialHarness(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.a_path, cls.a = cls.run_dump("a")
        cls.b_path, cls.b = cls.run_dump("b")

    @classmethod
    def run_dump(cls, name, *extra, scenario="chat-smoke-marks", turns=4, lines=12):
        out = os.path.join(cls.tmp.name, name + ".json")
        cp = subprocess.run([sys.executable, SCRIPT, "--tree", ROOT, "--out", out,
                             "--state", os.path.join(cls.tmp.name, "state"), "--only", scenario,
                             "--turns", str(turns), "--lines", str(lines), *extra],
                            cwd=ROOT, capture_output=True, text=True, timeout=180)
        if cp.returncode:
            raise AssertionError(cp.stdout + cp.stderr)
        with open(out, encoding="utf-8") as f:
            return out, json.load(f)

    def compare(self, right, left=None, *extra):
        return subprocess.run([sys.executable, COMPARE, left or self.a_path, right, *extra], cwd=ROOT,
                              capture_output=True, text=True, timeout=30)

    def test_extension_scenarios_send_unknown_message_and_request_fields(self):
        names = ("chat-extensions-sync", "chat-extensions-stream")
        _, dump = self.run_dump("extensions", scenario=",".join(names), turns=20, lines=230)
        self.assertEqual(set(dump["scenarios"]), set(names))
        expected = {"_twin_synth": "client-extension", "_twin_carried": {"client": True},
                    "_twin_client_extension": ["opaque", 7, None],
                    "vendor_extension": {"nested": [False, "value"]}}
        for name in names:
            with self.subTest(scenario=name):
                scenario = dump["scenarios"][name]
                self.assertEqual(dump["meta"]["manifest"][name]["client_extensions"], expected)
                for request in scenario["driver_requests"]:
                    body = json.loads(bytes.fromhex(request["body_hex"]))
                    self.assertEqual({key: body[key] for key in expected}, expected)
                    for message in body["messages"]:
                        self.assertEqual({key: message[key] for key in expected}, expected)
                self.assertTrue(scenario["engine_http"])

    def test_twin_small_window_switch_reserves_the_complete_rebuilt_prompt(self):
        _, dump = self.run_dump("on-small-window", "--twin", "v1",
                                scenario="chat-sync-small-default", turns=20, lines=230)
        scenario = dump["scenarios"]["chat-sync-small-default"]
        self.assertTrue(all(c["status"] == 200 for c in scenario["client"]))
        self.assertTrue(any(e.get("event") == "switch" for e in scenario["journal"]))
        self.assertFalse(any(e.get("event") == "response_no_fit" for e in scenario["journal"]))

    def test_reproducibility_and_wire_capture(self):
        self.assertEqual(self.a, self.b)
        cp = self.compare(self.b_path)
        self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
        s = self.a["scenarios"]["chat-smoke-marks"]
        self.assertTrue(s["engine_http"])
        self.assertTrue(s["journal_raw_hex"])
        self.assertTrue(s["sqlite"]["archive"]["rows"])
        self.assertTrue(s["sqlite"]["pins"]["rows"])
        self.assertTrue(all(c["status"] == 200 and c["wire_hex"] for c in s["client"]))
        text = "".join(s["prompts"])
        for marker in MARKERS:
            self.assertGreater(text.count(marker), 0, marker)
            self.assertEqual(text.count(marker), s["marker_counts"][marker])
        self.assertNotRegex(text, r"<\\+\||&lt;\|")

    def test_comparator_rejects_mutations(self):
        def prompt(s):
            s["prompts"][0] += "changed prompt"

        def header(s):
            s["client"][0]["headers"].append(["X-Strata-Context", "changed"])
            wire = bytes.fromhex(s["client"][0]["wire_hex"])
            s["client"][0]["wire_hex"] = wire.replace(
                b"\r\n\r\n", b"\r\nX-Strata-Context: changed\r\n\r\n", 1).hex()

        def journal(s):
            s["journal"][0]["cause"] = "changed; event name unchanged"
            s["journal_raw_hex"][0] = (json.dumps(s["journal"][0]) + "\n").encode().hex()

        def state(s):
            s["sqlite"]["kv"]["rows"].append(["twin:unexpected", "fact while off"])

        def fact(s):
            # With the protocol off the extension tables do NOT exist (they are created at activation):
            # the mutation the comparator must accuse is their APPEARANCE, schema included.
            s["sqlite"]["twin_facts"] = {
                "columns": [[0, "idx", "INT", 0, None, 0]],
                "rows": [[1, "conv", "port", "47213", "r00000000dead", 0, 1.0, 1]]}

        def mark(s):
            s["sqlite"]["twin_marks"] = {
                "columns": [[0, "conv", "TEXT", 0, None, 0]],
                "rows": [["conv", "r00000000dead", "drop", 0, 1.0]]}

        def schema(s):
            s["sqlite_schema"].append(["index", "twin_facts_conv", "twin_facts",
                                       "CREATE INDEX twin_facts_conv ON twin_facts(conv)"])

        def wire(s):
            s["client"][0]["wire_hex"] += "ff"

        def order(s):
            req = next(r for r in s["engine_http"] if r["body_hex"])
            body = json.loads(bytes.fromhex(req["body_hex"]))
            raw = json.dumps(dict(reversed(list(body.items()))), ensure_ascii=False).encode()
            self.assertEqual(body, json.loads(raw))
            self.assertNotEqual(req["body_hex"], raw.hex())
            req["body_hex"] = raw.hex()
            head = bytes.fromhex(req["wire_hex"]).split(b"\r\n\r\n", 1)[0]
            req["wire_hex"] = (head + b"\r\n\r\n" + raw).hex()

        for name, mutate, message in (("prompt", prompt, "prompts"), ("header", header, "headers"),
                                      ("journal", journal, "journal"), ("sqlite", state, "sqlite"),
                                      ("twin-fact-off", fact, "twin_facts"), ("twin-mark-off", mark, "twin_marks"),
                                      ("twin-schema-off", schema, "sqlite_schema"),
                                      ("raw-wire", wire, "wire_hex"), ("raw-json-order", order, "body_hex"),
                                      ("stale-digest", prompt, "stored sha256")):
            with self.subTest(name=name):
                d = copy.deepcopy(self.a)
                s = d["scenarios"]["chat-smoke-marks"]
                mutate(s)
                if name != "stale-digest":
                    s["sha256"] = digest(s)
                path = os.path.join(self.tmp.name, name + ".json")
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(d, f)
                cp = self.compare(path)
                self.assertNotEqual(cp.returncode, 0, cp.stdout)
                self.assertIn(message, cp.stdout + cp.stderr)
                if name == "stale-digest":
                    self.assertIn("prompts", cp.stdout, "a copied digest must not skip content comparison")
                print("mutation %s: rejected (%s)" % (name, message), flush=True)

    def test_metadata_and_all_marker_counts(self):
        for marker in MARKERS:
            d = copy.deepcopy(self.a)
            s = d["scenarios"]["chat-smoke-marks"]
            s["prompts"] = [p.replace(marker, "REMOVED", 1) if marker in p else p for p in s["prompts"]]
            s["sha256"] = digest(s)
            path = os.path.join(self.tmp.name, "marker.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(d, f)
            cp = self.compare(path, path)
            self.assertNotEqual(cp.returncode, 0, cp.stdout)
            self.assertIn("marker count", cp.stdout)
        for field in self.a["meta"]:
            with self.subTest(metadata=field):
                d = copy.deepcopy(self.a)
                value = d["meta"][field]
                d["meta"][field] = ({**value, "unexpected_manifest_entry": {}} if isinstance(value, dict)
                                    else value + 1 if isinstance(value, (int, float)) else value + "-changed")
                path = os.path.join(self.tmp.name, "metadata.json")
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(d, f)
                cp = self.compare(path)
                self.assertEqual(cp.returncode, 2, cp.stdout)
                self.assertIn("metadata", cp.stdout)
                self.assertIn(field, cp.stdout)
        print("metadata: every parameter mismatch refused; marker counts: all eight checked", flush=True)

    def test_metadata_type_mismatch_is_rejected(self):
        d = copy.deepcopy(self.a)
        d["meta"]["turns"] = float(d["meta"]["turns"])
        path = os.path.join(self.tmp.name, "metadata-type-mismatch.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(d, f)
        cp = self.compare(path)
        self.assertEqual(cp.returncode, 2, cp.stdout)
        self.assertIn("metadata/turns: type differs", cp.stdout)

    def test_workload_manifest_is_bound_to_metadata(self):
        meta = self.a["meta"]
        self.assertIn("manifest", meta, "scenario settings must be comparison prerequisites")
        self.assertIn("harness_sha256", meta, "version labels alone do not identify the harness")
        with open(SCRIPT, "rb") as f:
            self.assertEqual(meta["harness_sha256"], hashlib.sha256(f.read()).hexdigest())
        manifest = meta["manifest"]["chat-smoke-marks"]
        self.assertEqual(manifest["config"], {"window": 131072})
        self.assertEqual(manifest["api"], "chat")
        self.assertFalse(manifest["stream"])
        self.assertTrue(manifest["marks"])
        self.assertEqual(manifest["coverage_claims"], ["recall", "pin"])
        d = copy.deepcopy(self.a)
        d["meta"]["manifest"]["chat-smoke-marks"]["config"]["window"] += 1
        path = os.path.join(self.tmp.name, "manifest-mismatch.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(d, f)
        cp = self.compare(path)
        self.assertEqual(cp.returncode, 2, cp.stdout)
        self.assertIn("metadata/manifest/chat-smoke-marks/config/window", cp.stdout)

    def test_twin_sensitivity_and_fixed_traffic(self):
        path, on = self.run_dump("on", "--twin", "v1")
        cp = self.compare(path, None, "--counter-proof")
        self.assertEqual(cp.returncode, 1, cp.stdout)
        self.assertIn("DIFFERENT", cp.stdout)
        off_s = self.a["scenarios"]["chat-smoke-marks"]
        on_s = on["scenarios"]["chat-smoke-marks"]
        self.assertNotEqual(off_s["prompts"], on_s["prompts"])
        self.assertEqual(off_s["driver_requests"], on_s["driver_requests"])
        self.assertEqual(off_s["script"], on_s["script"])
        print("twin v1: different prompts, identical scripted traffic", flush=True)

    def test_coverage_assertions(self):
        coverage_path, dump = self.run_dump("coverage", scenario="chat-coverage-rich", turns=8, lines=60)
        repeat_path, repeat = self.run_dump("coverage-repeat", scenario="chat-coverage-rich", turns=8, lines=60)
        self.assertEqual(dump, repeat)
        cp = self.compare(repeat_path, coverage_path)
        self.assertEqual(cp.returncode, 0, cp.stdout)
        s = dump["scenarios"]["chat-coverage-rich"]
        self.assertTrue(s["slots"])
        self.assertTrue(s["slot_files"])
        on_path, on = self.run_dump("coverage-on", "--twin", "v1", scenario="chat-coverage-rich", turns=8, lines=60)
        on_s = on["scenarios"]["chat-coverage-rich"]
        self.assertEqual(s["driver_requests"], on_s["driver_requests"])
        # Counting the ON tail can legitimately schedule a handoff earlier. Auxiliary calls are captured
        # and compared OFF/OFF, but OFF/ON must preserve task replies, not the placement of that handoff.
        def task_replies(scenario):
            return [{k: e[k] for k in ("scenario", "turn", "phase", "round", "reply")}
                    for e in scenario["script"] if e["lane"] not in ("notes", "seal", "anchor")]
        self.assertEqual(task_replies(s), task_replies(on_s))
        cp = self.compare(on_path, coverage_path, "--counter-proof")
        self.assertEqual(cp.returncode, 1, cp.stdout)
        coverage = s["coverage"]
        for path in ("mask", "switch", "auto_recall", "recall", "pin"):
            self.assertGreater(coverage[path], 0, path)
        cp = subprocess.run([sys.executable, SCRIPT, "--out", os.path.join(self.tmp.name, "bad.json"),
                             "--state", os.path.join(self.tmp.name, "bad-state"), "--only",
                             "chat-coverage-rich", "--turns", "2", "--lines", "1"], cwd=ROOT,
                            capture_output=True, text=True, timeout=90)
        self.assertNotEqual(cp.returncode, 0)
        self.assertIn("coverage assertion failed", cp.stdout + cp.stderr)
        print("coverage: %s; impossible workload rejected" % coverage, flush=True)

    def test_status_and_tokenize_requests_are_captured(self):
        code = ("import runpy; d=runpy.run_path(%r); "
                "e=d['FakeEngine'](flavor='llama'); url=e.start(); records=[]; "
                "e.srv.RequestHandlerClass=d['record_handler'](e.srv.RequestHandlerClass,records); "
                "up=d['ScriptedUpstream'](url); up.raw('GET','/props'); "
                "up.raw('POST','/tokenize',b'{ \\\"content\\\": \\\"abcd\\\" }'); e.stop(); "
                "assert [r['path'] for r in records] == ['/props','/tokenize']; "
                "assert records[1]['body_hex'] == b'{ \\\"content\\\": \\\"abcd\\\" }'.hex(); "
                "assert all(r['headers'] and r['response_wire_hex'] for r in records)") % SCRIPT
        cp = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
        self.assertIn("/v1/status", [r["path"] for r in self.a["scenarios"]["chat-smoke-marks"]["engine_http"]])

    def test_invalid_utf8_reason_and_transfer_framing(self):
        raw = (b"HTTP/1.1 299 Distinct reason\r\nTransfer-Encoding: chunked\r\n"
               b"X-Duplicate: a\r\nX-Duplicate: b\r\n\r\n2\r\n\xff\xfe\r\n0\r\n\r\n")
        code = ("import runpy; d=runpy.run_path(%r); raw=%r; "
                "r,body=d['http_response'](raw); "
                "assert body == bytes.fromhex('fffe'); "
                "assert r['body_hex'] == 'fffe'; assert r['wire_hex'] == raw.hex(); "
                "assert r['reason'] == 'Distinct reason'; "
                "assert ['X-Duplicate','a'] in r['headers']; "
                "assert ['X-Duplicate','b'] in r['headers']") % (SCRIPT, raw)
        cp = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)

    def test_tie_scenarios_replay_and_recall_the_tied_blocks(self):
        for name in ("chat-tie-recall-off", "chat-tie-recall-rich"):
            with self.subTest(scenario=name):
                _, dump = self.run_dump(name, scenario=name)
                s = dump["scenarios"][name]
                archive = s["sqlite"]["archive"]
                cols = [c[1] for c in archive["columns"]]
                rows = [dict(zip(cols, r)) for r in archive["rows"]]
                tied = [r for r in rows if "needle-tie" in r["content"]]
                self.assertEqual(len(tied), 3)
                self.assertEqual(len({r["idx"] for r in tied}), 1)
                recalls = [e for e in s["journal"] if e.get("event") == "recall"
                           and "needle-tie" in e.get("args", "")]
                self.assertEqual(len(recalls), 1)
                ids = [r["rid"] for r in recalls[0]["results"]]
                self.assertEqual([rid[0] for rid in ids], ["a", "t"])
                # The actual prompt must carry the same ordered hits, not just a journal count.
                self.assertTrue(any(p.find("id=" + ids[0]) >= 0 and
                                    p.find("id=" + ids[0]) < p.find("id=" + ids[1]) for p in s["prompts"]))
                self.assertEqual(s["tie_coverage"]["ordered_hits"], ids)

    def test_clock_is_monotonic_and_call_order_observable(self):
        code = ("import runpy,time; "
                "d=runpy.run_path(%r); d['freeze_clock_and_ids'](); "
                "a=time.time(); b=time.time(); c=time.time(); "
                "assert a < b < c; print('clock:',a,b,c)") % SCRIPT
        cp = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
        print(cp.stdout.strip(), flush=True)


if __name__ == "__main__":
    unittest.main()
