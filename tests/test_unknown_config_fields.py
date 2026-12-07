"""Unknown top-level --config fields are reported at startup instead of being dropped without a word, `check`
reports them once and in the same words, and hostile key names never reach a log or terminal verbatim."""
import contextlib
import glob
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ctxproxy import configkeys, server
from tests.test_check_new_user import CheckRun

ROOT = Path(__file__).resolve().parents[1]


class StartupWarningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def start(self, raw, name="config.json"):
        """Run main() up to serve() and return (stderr, Config handed to serve)."""
        p = self.root / name
        p.write_text(json.dumps(raw), encoding="utf-8")
        err = io.StringIO()
        seen = {}

        def fake_serve(a, raw_cfg, c, origin=None):
            seen["cfg"] = c
            return 0

        with patch.object(server, "serve", side_effect=fake_serve), contextlib.redirect_stderr(err):
            server.main(["--data", str(self.root / "data"), "--config", str(p)])
        return err.getvalue(), seen.get("cfg")

    def test_misspelled_field_is_named_and_startup_continues(self):
        out, cfg = self.start({"window": 32768, "mask_trigerr": 9000, "journal_recall_text": True})
        self.assertIn("unknown fields ignored: journal_recall_text, mask_trigerr (did you mean mask_trigger?)", out)
        self.assertIn("config.json", out)
        self.assertIn("github.com/lastreload/mnemonic-proxy/blob/main/docs/configuration.md#every-configuration-field",
                      out)
        self.assertEqual(cfg.window, 32768)
        self.assertFalse(hasattr(cfg, "mask_trigerr"))

    def test_known_fields_are_silent(self):
        out, _ = self.start({"window": 32768, "engine": "llama-server"})
        self.assertNotIn("unknown fields", out)

    def test_no_config_is_silent(self):
        err = io.StringIO()
        with patch.object(server, "serve", return_value=0), contextlib.redirect_stderr(err):
            server.main(["--data", str(self.root / "data")])
        self.assertNotIn("unknown fields", err.getvalue())

    def test_hostile_keys_are_one_line_of_printable_ascii(self):
        secret = "sk-" + "A1b2C3d4" * 6
        raw = {"line\n[ OK ] forged": 1, "\u001b[2Jclear": 1, "x" * 5000: 1, secret: 1, "\ud800lone": 1}
        out, cfg = self.start(raw)
        self.assertIsNotNone(cfg)
        warning = [line for line in out.splitlines() if "unknown fields" in line]
        self.assertEqual(len(warning), 1, out)
        line = warning[0]
        self.assertTrue(line.isascii() and line.isprintable(), repr(line))
        self.assertNotIn("forged", line)
        self.assertNotIn(secret, line)
        self.assertNotIn("x" * 100, line)
        self.assertEqual(line.count("<key not shown"), 5)
        self.assertLess(len(line), 1000)

    def test_identifier_shaped_secrets_are_not_shown(self):
        github = "ghp_" + "A1b2C3d4E5f6" * 3
        hexkey = "0123456789abcdef" * 2 + "01234567"
        underscored = "tok_" + "a1b2c3d4e5f6a7b8c9d0"
        out, _ = self.start({github: 1, "k" + hexkey: 1, underscored: 1})
        line = [line for line in out.splitlines() if "unknown fields" in line][0]
        for s in (github, hexkey, underscored):
            self.assertNotIn(s, line)
        self.assertEqual(line.count("<key not shown"), 3)

    def test_many_keys_are_capped(self):
        out, _ = self.start({"k%03d" % i: i for i in range(500)})
        line = [line for line in out.splitlines() if "unknown fields" in line][0]
        self.assertIn("and %d more" % (500 - configkeys.SHOWN), line)
        self.assertLess(len(line), 1000)


class HelperTests(unittest.TestCase):
    def test_hostile_file_name_is_one_bounded_printable_token(self):
        for name in ("cfg\u001b[31m.json", "a\nb.json", "\ud800.json", "x" * 5000):
            with self.subTest(name=name[:20]):
                t = configkeys.safe_text(name)
                self.assertTrue(t.isascii() and t.isprintable(), repr(t))
                self.assertLess(len(t), 260)
        self.assertEqual(configkeys.safe_text("/etc/cfg.json"), "/etc/cfg.json")

    def test_profile_keys_are_not_unknown(self):
        self.assertEqual(configkeys.unknown_fields({"profiles": {}, "default_profile": "x", "window": 1}), [])
        self.assertEqual(configkeys.unknown_fields({"default_profile": "x"}), [])

    def test_field_shaped_names_are_shown(self):
        self.assertEqual(configkeys.safe_key("mask_trigerr"), "mask_trigerr (did you mean mask_trigger?)")
        self.assertEqual(configkeys.safe_key("zzz_qqq"), "zzz_qqq")
        self.assertTrue(configkeys.safe_key("a-b").startswith("<key not shown: 3 chars, sha256 "))
        self.assertTrue(configkeys.safe_key("a" * 17).startswith("<key not shown: 17 chars"))
        self.assertTrue(configkeys.safe_key("Window").startswith("<key not shown"))

    def test_every_real_field_would_be_shown(self):
        for name in configkeys.field_names():
            self.assertTrue(configkeys.looks_like_a_field(name), name)

    def test_shipped_examples_have_no_unknown_fields(self):
        files = sorted(glob.glob(os.path.join(ROOT, "examples", "*.json")))
        self.assertTrue(files)
        for f in files:
            with self.subTest(example=os.path.basename(f)):
                with open(f, encoding="utf-8") as fh:
                    self.assertEqual(configkeys.unknown_fields(json.load(fh)), [])


class CheckReportsOnceTests(CheckRun):
    def config_items(self, raw):
        p = os.path.join(self.tmp.name, "cfg.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(raw, f)
        res = self.run_check(cfg=p)
        return [c for c in res["checks"] if c["check"] == "config"]

    def test_pattern_profile_only_still_reports_top_level_typo(self):
        items = self.config_items({"profiles": {"*": {}}, "typo_field": 1})
        self.assertEqual(len(items), 1, items)
        self.assertEqual(items[0]["status"], "warn")
        self.assertIn("unknown fields ignored: typo_field", items[0]["evidence"])
        self.assertNotIn("model ", items[0]["evidence"])

    def test_exact_profiles_report_top_level_typo_once(self):
        items = self.config_items({"profiles": {"model-a": {}, "model-b": {}}, "typo_field": 1})
        warns = [c for c in items if "unknown fields" in c["evidence"]]
        self.assertEqual(len(warns), 1, items)
        self.assertNotIn("model ", warns[0]["evidence"])

    def test_hostile_key_in_check_is_not_verbatim(self):
        items = self.config_items({"line\n[ OK ] forged": 1})
        self.assertEqual(len(items), 1)
        self.assertNotIn("forged", items[0]["evidence"])
        self.assertIn("<key not shown", items[0]["evidence"])

    def test_unknown_field_inside_a_profile_is_not_verbatim(self):
        p = os.path.join(self.tmp.name, "cfg.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"profiles": {"m": {"line\n[ OK ] forged": 1}}}, f)
        res = self.run_check(cfg=p)
        fail = [c for c in res["checks"] if c["check"] == "model profiles" and c["status"] == "fail"]
        self.assertEqual(len(fail), 1, res["checks"])
        self.assertIn("has unknown fields: <key not shown", fail[0]["evidence"])
        self.assertNotIn("forged", fail[0]["evidence"])


if __name__ == "__main__":
    unittest.main()
