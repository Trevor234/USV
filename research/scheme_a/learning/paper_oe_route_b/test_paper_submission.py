"""Integration and failure-mode checks for the 26 Ocean Engineering submission gates."""

from __future__ import annotations

import pytest

from .build_manuscript import abstract_words, validate_frontmatter
from .style import PAPER_DIR
from .terminology_guard import require_clean, scan_text_for_codenames
from .verify_paper_submission import (
    GATE_COUNT, check_codenames, checklist_text, clean_periods, unexpanded_numbers, verify_paper_submission,
)

HIGHLIGHTS = "- " + "x" * 83 + "\n- b\n- c\n- d\n- e\n"


def make_abstract(words: int) -> str:
    return r"\begin{abstract}" + " ".join(["vessel"] * words) + r"\end{abstract}"


def test_submission_all_26_gates():
    report = verify_paper_submission()
    assert report["status"] == "PASS", [row for row in report["checks"] if row["status"] == "FAIL"]
    assert report["checks_passed"] == report["checks_total"] == GATE_COUNT == 26
    assert report["checks_failed"] == 0
    assert [row["gate"] for row in report["checks"]] == list(range(1, 27))
    checksum = report["checks"][22]["detail"]
    assert checksum["pdfs"] >= 12 and checksum["codename_hits"] == 0
    assert (PAPER_DIR / "SUBMISSION_CHECKLIST.md").read_text(encoding="utf-8") == checklist_text(report)


def test_clean_periods_allows_localized_table_paths_and_rejects_repeated_periods():
    assert clean_periods(r"\input{../tables_zh/tab1_architecture_params_zh.tex}")
    assert not clean_periods("Two periods.. here")


def test_bare_numbers_in_prose_math_and_comments_are_rejected():
    source = "Tracking took 100 ms. " + r"\(x=0,\ y=0.18\)" + "\n% 2 runs"
    assert unexpanded_numbers(source) == ["line 1: 100", "line 1: 0", "line 1: 0.18", "line 2: 2"]
    assert not unexpanded_numbers(r"\(x=@zero@\) \citep{liniger2015racing} P95, P99, x86-64, ARM64")


def test_codename_guard_rejects_route_b_and_legacy_jargon():
    assert scan_text_for_codenames("Route B v10.1 Gate-0 WO-6 static_b_mean") == [
        "Route B", "v10.1", "Gate-0", "WO-6", "static_b_mean"
    ]
    with pytest.raises(ValueError, match="forbidden terminology"):
        require_clean("Deploy to 10.0.0.185 via oe_shadow", "Test template")
    assert not scan_text_for_codenames("Calibration-Locked Policy, NVIDIA Jetson Orin, ARM64, x86-64, ROS 2, P99")


@pytest.mark.parametrize("words", [0, 201])
def test_abstract_out_of_bounds(words):
    assert abstract_words(make_abstract(words)) == words
    with pytest.raises(ValueError, match="Abstract has"):
        validate_frontmatter(make_abstract(words), HIGHLIGHTS)


def test_highlight_bounds_include_bullet_prefix():
    assert validate_frontmatter(make_abstract(200), HIGHLIGHTS) == (200, [85, 3, 3, 3, 3])
    with pytest.raises(ValueError, match="exceed the limit"):
        validate_frontmatter(make_abstract(200), HIGHLIGHTS.replace("- b", "- " + "b" * 84))
    with pytest.raises(ValueError, match="exactly five"):
        validate_frontmatter(make_abstract(200), HIGHLIGHTS + "- f\n")


def test_checklist_codename_scan_rejects_both_new_and_existing_text(tmp_path):
    report = {"status": "PASS", "checks_passed": 26, "checks": []}
    clean = checklist_text(report)
    assert not scan_text_for_codenames(clean)
    with pytest.raises(ValueError, match="Submission checklist"):
        check_codenames(tmp_path, clean + "\n- Route B")
    (tmp_path / "SUBMISSION_CHECKLIST.md").write_text(clean + "\n- Scheme A", encoding="utf-8")
    with pytest.raises(ValueError, match="SUBMISSION_CHECKLIST"):
        check_codenames(tmp_path, clean)
