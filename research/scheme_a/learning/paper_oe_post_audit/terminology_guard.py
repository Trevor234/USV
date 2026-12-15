"""Reject internal experimental names in publication text and extracted PDF text."""

from __future__ import annotations

import re
import subprocess
import unicodedata
from pathlib import Path

# Alphanumeric boundaries also catch identifiers embedded in underscore-delimited keys.
PATTERNS = (
    r"WO[-_ ]\d+[a-z]?", r"WP[-_ ][a-z]\d+[a-z]?", r"v[0-9]+(?:r\d+)?",
    r"h(?:4800|2400)", r"c(?:02|4)", r"d(?:12|01|0|2)", r"a33", r"a[-_ ]kappa\d?",
    r"b06", r"lead[-_ ]01", r"oracle[-_ ]beta", r"e2[_ -]?v2", r"d12_residual",
    r"ppo[-_ ]obs", r"derived_from_psi", r"bounded_soft", r"keep_disabled",
    r"path_1_telemetry", r"Variant\s*2[AB]", r"Option\s*[AB]", r"Scheme[\s_-]*A",
    r"方案\s*A", r"Suite\s*(?:A(?:/B)?|B|E[12]?)", r"A/B\s*组", r"E[12]\s*组",
    r"s(?:42|101|202|303|404)", r"best_cte", r"best_balanced", r"R[0-5]",
    r"U[1-3]", r"M[1-3]", r"manifest", r"ep_5\d", r"hairpin_uturn_v\d",
    r"variable_scurve_v\d", r"horizon_ref_cache", r"/path/reference", r"SolveJob",
    r"p1_fusion", r"asym_(?:5|10)pct", r"lag_(?:100|200)ms", r"odom_delay_1tick",
    r"combined_hw", r"(?:adaptive_)?gp_dob_nmpc", r"d12_2a", r"frozen_v9",
    r"trevor[-_ ]Vostro", r"gp_z2_only", r"gp_dob_ppo_v8_smooth",
    r"(?:dob|nominal)_nmpc", r"tuned_los_pid", r"negative_combination",
    r"(?:heavy_damped|light_underdamped|cross_coupled)",
)
FORBIDDEN = re.compile(
    r"(?<![a-z0-9])(?:" + "|".join(PATTERNS) + r")(?![a-z0-9])", re.I
)
BIB_IDENTIFIERS = re.compile(r"(?im)^[ \t]*(?:url|doi)\s*=\s*\{[^{}\n]*\},?\s*$")
LATEX_REFS = re.compile(r"\\(?:ref|cite[pt]?|autoref|pageref)\*?(?:\[[^\]]*\]){0,2}\{[^{}]*\}")
LINE_DASHES = str.maketrans({c: "-" for c in "‐‑‒–—−"})
# Poppler can flatten the superscript in yaw inertia to plain "kg m2".
PDF_INERTIA_UNIT = re.compile(r"\bkg[ \t]+m[2²]\b")


def scan_text_for_codenames(text: str, *, allow_latex_commands: bool = True) -> list[str]:
    text = unicodedata.normalize("NFKC", text).translate(LINE_DASHES)
    if allow_latex_commands:
        text = BIB_IDENTIFIERS.sub("", text)
        text = LATEX_REFS.sub("", text)
        text = text.replace(r"\_", "_").replace("~", " ")
    return [match.group() for match in FORBIDDEN.finditer(text)]


def scan_pdf_for_codenames(pdf_path: str | Path) -> list[str]:
    text = subprocess.check_output(["pdftotext", "-layout", str(pdf_path), "-"], text=True)
    if not text.strip():
        raise ValueError(f"No extractable text in {pdf_path}")
    return scan_text_for_codenames(PDF_INERTIA_UNIT.sub(" ", text), allow_latex_commands=False)


def require_clean(text: str, artifact: str) -> None:
    hits = scan_text_for_codenames(text)
    if hits:
        raise ValueError(f"{artifact}: forbidden terminology {hits}")
