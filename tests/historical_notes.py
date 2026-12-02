"""Historical notes control ONLY for byte-identity tests.

The immutable constants are extracted from main 7c31ff5 (pre issue #112).
Production scenarios and candidate goldens never use this control. Original
0.3.0/0.3.2 golden files stay unchanged; the control isolates intentional prompt
and physical-budget changes from unintended recall or language regressions.
"""
import json
from pathlib import Path
from unittest.mock import patch

from ctxproxy import core


def pre112_notes():
    constants = json.loads((Path(__file__).parent / "data" / "notes_pre112.json").read_text(encoding="utf-8"))
    return patch.multiple(core, **constants)
