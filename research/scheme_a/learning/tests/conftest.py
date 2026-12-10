"""Ensure `research/scheme_a/learning` is importable when running pytest from `tests/`."""
from __future__ import annotations

from pathlib import Path
import sys

_LEARNING_DIR = str(Path(__file__).resolve().parents[1])
if _LEARNING_DIR not in sys.path:
    sys.path.insert(0, _LEARNING_DIR)
