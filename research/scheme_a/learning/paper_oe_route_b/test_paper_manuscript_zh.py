"""Regression checks for the numerically locked Chinese two-column manuscript."""

from __future__ import annotations

import json

from .build_manuscript_zh import (
    STEM, TABLE_FILES, clean_build_zh, render_manuscript_zh, render_tables_zh,
    templates_zh, verify_template_parity,
)
from .style import PAPER_DIR, load_frozen_sources
from .terminology_guard import scan_pdf_for_codenames


def test_chinese_template_structural_and_token_parity():
    parity = verify_template_parity(templates_zh())
    assert parity["display_equations"] == 6
    assert parity["theorems"] == 1
    assert parity["propositions"] == 1
    assert parity["proofs"] == 2
    assert parity["unique_tokens"] >= 100


def test_chinese_tables_and_manuscript_replay_without_drift():
    sources = load_frozen_sources()
    tables = render_tables_zh(sources)
    assert tuple(tables) == TABLE_FILES
    for name, expected in tables.items():
        assert (PAPER_DIR / "tables_zh" / name).read_text(encoding="utf-8") == expected

    manuscript = render_manuscript_zh(sources)
    for name, expected in manuscript.items():
        assert (PAPER_DIR / "manuscript_zh" / name).read_text(encoding="utf-8") == expected


def test_chinese_build_receipt_and_pdf_clean():
    receipt = json.loads((PAPER_DIR / "audit/manuscript_zh_build.json").read_text(encoding="utf-8"))
    assert receipt["status"] == "PASS"
    assert clean_build_zh(receipt["build"])
    assert receipt["cited_keys"] == 50
    assert receipt["main_figures"] == 8
    assert receipt["main_tables"] == 7
    assert receipt["preview_count"] == receipt["pages"]
    pdf = PAPER_DIR / "manuscript_zh" / f"{STEM}.pdf"
    assert pdf.is_file()
    assert not scan_pdf_for_codenames(pdf)
