"""Provenance is an instruction/label mitigation, not a semantic verifier."""
import unittest

from ctxproxy.core import NOTES_INSTRUCTION, NOTES_INSTRUCTION_EN, chain
from tests.test_proxy import Base, SYSTEM


class TestInstructions(unittest.TestCase):
    def test_both_languages_preserve_uncertainty_and_prior_note_attribution(self):
        for instruction, words in (
            (NOTES_INSTRUCTION_EN, ("previous summary", "new observations", "unverified claims",
                                    "assistant assumptions", "even if", "user constraints")),
            (NOTES_INSTRUCTION, ("sintesi precedente", "osservazioni nuove", "affermazioni non verificate",
                                 "supposizioni dell'assistente", "anche se", "vincoli dell'utente")),
        ):
            with self.subTest(instruction=instruction[:40]):
                for word in words:
                    self.assertIn(word, instruction)


class TestWrapper(Base):
    def test_generated_note_label_keeps_user_constraints_and_stays_stable(self):
        h = [SYSTEM, {"role": "user", "content": "do not delete files"}]
        for lang, words in (("en", ("generated summary", "not new user instructions",
                                    "not a verified record", "user constraints remain binding")),
                            ("it", ("sintesi generata", "non nuove istruzioni dell'utente",
                                    "non un registro verificato", "vincoli dell'utente restano validi"))):
            self.proxy.mgr.lang = lang
            note = "## Handoff notes\nDo not delete files. Assistant claimed the task passed."
            physical, origins = self.proxy.mgr.build(h, chain(h, None), 1, note)
            text = physical[1]["content"]
            for word in words:
                self.assertIn(word, text)
            self.assertTrue(text.startswith("## Handoff notes\n"))
            self.assertTrue(text.endswith(note.split("\n", 1)[1]))
            self.assertEqual(physical[1]["role"], "user")
            self.assertIsNone(origins[1])
            self.assertEqual(self.proxy.mgr.build(h, chain(h, None), 1, note), (physical, origins))
