"""Regression checks for immutable synthetic end-to-end goldens."""
import ast
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tests import test_twin_e2e as e2e


class TestGoldenChecker(unittest.TestCase):
    def setUp(self):
        # Ambient capture settings must not change the behavior of checker tests.
        environment = mock.patch.dict(os.environ, {"CTX_TWIN_EVIDENCE": ""})
        environment.start()
        self.addCleanup(environment.stop)
        before = e2e.golden_hashes()
        self.addCleanup(lambda: self.assertEqual(e2e.golden_hashes(), before))

    def test_changed_output_is_rejected_without_rewriting_the_baseline(self):
        with tempfile.TemporaryDirectory() as directory:
            baseline = Path(directory) / "sample.txt"
            baseline.write_text("expected synthetic output", encoding="utf-8")
            with mock.patch.object(e2e, "GOLDENS", Path(directory)):
                with self.assertRaisesRegex(AssertionError, "sample.txt"):
                    e2e.assert_golden("sample.txt", "different synthetic output")
            self.assertEqual(baseline.read_text(encoding="utf-8"), "expected synthetic output")

    def test_each_committed_golden_rejects_a_mutated_output(self):
        for path in sorted(e2e.GOLDENS.iterdir()):
            if path.suffix not in {".txt", ".json"}:
                continue
            with self.subTest(golden=path.name):
                actual = path.read_text(encoding="utf-8") + "\nsynthetic mutation"
                with self.assertRaisesRegex(AssertionError, path.name):
                    e2e.assert_golden(path.name, actual)

    def test_changed_baseline_is_rejected_instead_of_being_repaired(self):
        with tempfile.TemporaryDirectory() as directory:
            baseline = Path(directory) / "sample.txt"
            baseline.write_text("altered synthetic baseline", encoding="utf-8")
            with mock.patch.object(e2e, "GOLDENS", Path(directory)):
                with self.assertRaisesRegex(AssertionError, "sample.txt"):
                    e2e.assert_golden("sample.txt", "original synthetic output")
            self.assertEqual(baseline.read_text(encoding="utf-8"), "altered synthetic baseline")

    def test_matching_text_and_json_preserve_source_hashes(self):
        for path in sorted(e2e.GOLDENS.iterdir()):
            if path.suffix not in {".txt", ".json"}:
                continue
            with self.subTest(golden=path.name):
                payload = path.read_text(encoding="utf-8")
                if path.suffix == ".json":
                    payload = json.loads(payload)
                e2e.assert_golden(path.name, payload)

    def test_missing_baseline_is_not_authored(self):
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(e2e, "GOLDENS", Path(directory)):
                with self.assertRaises(FileNotFoundError):
                    e2e.assert_golden("missing.txt", "synthetic output")
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_explicit_external_evidence_does_not_replace_the_golden(self):
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.dict(os.environ, {"CTX_TWIN_EVIDENCE": directory}):
                with self.assertRaisesRegex(AssertionError, "recall-result.txt"):
                    e2e.assert_golden("recall-result.txt", "different synthetic output")
            self.assertEqual((Path(directory) / "recall-result.txt").read_bytes(),
                             b"different synthetic output")

    def test_evidence_inside_the_repository_is_refused(self):
        # Use an existing source filename so an unsafe writer would be detected.
        with mock.patch.dict(os.environ, {"CTX_TWIN_EVIDENCE": str(e2e.GOLDENS)}):
            with self.assertRaisesRegex(ValueError, "outside the repository"):
                e2e.assert_golden("recall-result.txt", "different synthetic output")

    def test_external_symlink_into_the_repository_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            link = Path(directory) / "captures"
            link.symlink_to(e2e.GOLDENS, target_is_directory=True)
            with mock.patch.dict(os.environ, {"CTX_TWIN_EVIDENCE": str(link)}):
                with self.assertRaisesRegex(ValueError, "outside the repository"):
                    e2e.assert_golden("recall-result.txt", "different synthetic output")

    def test_source_invariance_guard_detects_fixture_changes(self):
        class Guard(e2e.TestEndToEnd):
            pass

        with tempfile.TemporaryDirectory() as directory:
            baseline = Path(directory) / "sample.txt"
            baseline.write_text("original synthetic baseline", encoding="utf-8")
            with mock.patch.object(e2e, "GOLDENS", Path(directory)):
                Guard.setUpClass()
                baseline.write_text("altered synthetic baseline", encoding="utf-8")
                with self.assertRaisesRegex(AssertionError, "modified the golden source"):
                    Guard.tearDownClass()

    def test_every_static_fixture_has_a_regression_comparison(self):
        source = ast.parse(Path(e2e.__file__).read_text(encoding="utf-8"))
        compared = {node.args[0].value for node in ast.walk(source)
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "assert_golden" and node.args
                    and isinstance(node.args[0], ast.Constant)}
        fixtures = {path.name for path in e2e.GOLDENS.iterdir()
                    if path.suffix in {".txt", ".json"}}
        self.assertTrue(fixtures)
        self.assertEqual(compared, fixtures)


if __name__ == "__main__":
    unittest.main()
