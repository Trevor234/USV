"""Regression checks for frozen evidence, tables, figures, and bibliography."""

from __future__ import annotations

from .build_paper_tables import BUILDERS, render_tables
from .build_verify_bib import render_bibliography
from .generate_paper_figures import FIGURE_NAMES
from .manuscript_evidence import exact_schur_constants, run_parity_fixture
from .style import PAPER_DIR, load_frozen_sources
from .terminology_guard import scan_pdf_for_codenames


def test_frozen_sources_and_schur_certificate():
    sources = load_frozen_sources()
    tails = exact_schur_constants(sources)
    assert len(tails) == 4
    assert all(0 < float(t) < 1 for t in tails)


def test_live_release_cpp_route_b_parity_and_exact_z2():
    receipt = run_parity_fixture()
    assert receipt["failures"] == 0
    assert receipt["live"]["reflection_max_abs_diff"] == 0.0
    assert receipt["live"]["raw_action_max_abs_diff"] <= 1e-14
    assert receipt["live"]["q_ct_max_abs_diff"] <= 1e-11


def test_bibliography_and_tables_replay_cleanly():
    bib, audit = render_bibliography()
    assert audit["summary"] == {
        "verified_entries": 50,
        "verified_dois": 46,
        "duplicate_dois": 0,
        "recent_marine_control_2023_to_2026": 23,
    }
    assert (PAPER_DIR / "manuscript/references.bib").read_text(encoding="utf-8") == bib

    tables = render_tables(load_frozen_sources())
    assert set(tables) == set(BUILDERS)
    for name, expected in tables.items():
        assert (PAPER_DIR / "tables" / name).read_text(encoding="utf-8") == expected


def test_all_nine_figures_exist_and_are_codename_free():
    fig_dir = PAPER_DIR / "figures"
    for stem in FIGURE_NAMES:
        pdf = fig_dir / f"{stem}.pdf"
        png = fig_dir / f"{stem}.png"
        assert pdf.is_file() and png.is_file()
        assert not scan_pdf_for_codenames(pdf)
