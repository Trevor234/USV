"""Integration checks for the shipped publication assets."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess

from PIL import Image
import pytest

from .build_paper_tables import BUILDERS, render_tables
from .build_verify_bib import render_bibliography
from .generate_paper_figures import DPI, FIGURE_NAMES, WIDTH
from .style import PAPER_DIR, SOURCES, load_frozen_sources
from .terminology_guard import scan_pdf_for_codenames, scan_text_for_codenames
from .verify_latex import MODES, verify_latex


@pytest.fixture(scope="module")
def evidence():
    return load_frozen_sources()


def test_frozen_sources_and_reconciliation(evidence):
    assert SOURCES.keys() <= evidence.keys()
    assert evidence["wo05b_heldout_v2"]["paired_cases_per_arm"] == 648
    assert evidence["wo05b_unseen_v2"]["paired_cases_per_arm"] == 108
    assert evidence["stage1a_switching"]["rollouts"] == 504
    assert evidence["stage1a_guidance"]["rollouts"] == 40
    assert evidence["stage1b_ros2"]["total"]["all_passed"] == 148


def test_bibliography_and_offline_smoke():
    references, expected = render_bibliography()
    payload = (PAPER_DIR / "manuscript/references.bib").read_bytes()
    report = json.loads((PAPER_DIR / "audit/bibliography_audit.json").read_text())
    assert references.encode() == payload
    assert report["source_sha256"] == expected["source_sha256"]
    assert report["bibliography_sha256"] == hashlib.sha256(payload).hexdigest()
    assert report["summary"] == {
        "verified_entries": 50, "verified_dois": 46, "duplicate_dois": 0,
        "recent_marine_control_2023_to_2026": 23,
    }
    assert report["tectonic_smoke"]["cited_keys"] == 50
    assert report["tectonic_smoke"]["returncode"] == 0
    assert report["tectonic_smoke"]["errors"] == report["tectonic_smoke"]["warnings"] == []
    assert not scan_text_for_codenames(references)


def test_terminology_guard_detects_embedded_names_and_comments():
    examples = [
        "WO-05a", "WP-D2", "v9r2", "v9_h4800_s42", "s303", "h2400", "gp_dob_nmpc",
        "R5_combined_harsh", "U1_rotating_current", "M3_cross_coupled", "ep_53",
        "A33.txt", "A-kappa2", "B06", "lead-01", "oracle_beta_c02", "D01", "D12",
        "frozen_v9_2a", "Scheme A", "方案 A", "Option B", "Suite A/B", "Variant 2A",
        "E2_V2", "Manifest", "ppo-obs", "bounded_soft", "derived_from_psi", "keep_disabled",
        "path_1_telemetry", "horizon_ref_cache", "/path/reference", "SolveJob", "p1_fusion",
        "asym_5pct", "lag_200ms", "odom_delay_1tick", "combined_hw", "trevor-Vostro",
    ]
    for example in examples:
        assert scan_text_for_codenames(r"\label{tab:" + example + "}"), example
        assert scan_text_for_codenames("% " + example), example
    assert not scan_text_for_codenames(r"See \citep{internal_v9} and \ref{internal_v8}.")
    assert not scan_text_for_codenames("Gp-NMPC, Analytic Prior, Seed 1, Sign-Reversed, Harsh Combined")


def test_eight_table_fragments_match_frozen_evidence(evidence):
    directory = PAPER_DIR / "tables"
    expected = render_tables(evidence)
    assert {path.name for path in directory.glob("*.tex")} == BUILDERS.keys()
    seen_labels = set()
    for filename, generated in expected.items():
        text = (directory / filename).read_text(encoding="utf-8")
        assert text == generated and text.strip()
        assert r"\toprule" in text and r"\bottomrule" in text
        assert not re.search(r"\b(?:NaN|Inf|None)\b", text)
        assert not scan_text_for_codenames(text)
        labels = re.findall(r"\\label\{([^{}]+)\}", text)
        assert labels and not seen_labels.intersection(labels)
        assert all(not scan_text_for_codenames(label, allow_latex_commands=False) for label in labels)
        seen_labels.update(labels)


@pytest.mark.parametrize("stem", FIGURE_NAMES)
def test_publication_figure(stem):
    target = PAPER_DIR / "figures"
    pdf, png = target / f"{stem}.pdf", target / f"{stem}.png"
    assert pdf.stat().st_size > 1024 and png.stat().st_size > 1024
    assert not scan_pdf_for_codenames(pdf)
    info = subprocess.check_output(["pdfinfo", str(pdf)], text=True)
    assert re.search(r"^Pages:\s+1$", info, re.M)
    match = re.search(r"^Page size:\s+([\d.]+) x ([\d.]+) pts", info, re.M)
    assert match
    assert float(match[1]) / 72 == pytest.approx(WIDTH, abs=0.005)
    if stem == "graphical_abstract":
        assert float(match[2]) / 72 == pytest.approx(2.75, abs=0.005)
    with Image.open(png) as image:
        assert image.format == "PNG"
        assert image.info["dpi"] == pytest.approx((DPI, DPI), abs=0.01)
        assert image.width == pytest.approx(WIDTH * DPI, abs=1)
        image.verify()


def test_both_elsarticle_layouts():
    report = verify_latex()
    assert report["modes"].keys() == MODES.keys()
    for mode in report["modes"].values():
        assert mode["passed"] and len(mode["tables"]) == 8
        assert mode["max_overfull_hbox_pt"] < 5.0 and mode["oversize_floats"] == 0
        assert mode["codename_hits"] == 0 and mode["citations"]["cited_keys"] == 50
        for fragment in mode["tables"].values():
            assert fragment["returncode"] == 0
            assert fragment["errors"] == fragment["undefined"] == []
