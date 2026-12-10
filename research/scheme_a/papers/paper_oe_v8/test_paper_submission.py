"""Regression checks for the frozen paper and the submission auditor."""

from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from .style import PAPER_DIR, load_frozen_sources
from .verify_paper_submission import Audit, audit_compile, audit_results, audit_submission, prose_words, table_coverage

MS_DIR = PAPER_DIR / "manuscript"
SECTIONS = MS_DIR / "sections"


def test_frozen_submission_passes():
    report = audit_submission()
    failures = [check for check in report["checks"] if check["status"] == "FAIL"]
    assert report["status"] == "PASS", failures
    assert report["checks_failed"] == 0
    assert len(report["frozen_sources"]) == 6
    assert len(report["inventory"]) == 28
    assert report["editorial"]["verified_cited_keys"] == 42


def test_results_detect_sign_and_precision_changes():
    original = (SECTIONS / "05_results.tex").read_text(encoding="utf-8")
    altered = original.replace(r"\(-0.8587\)", r"\(+0.8587\)", 1).replace(
        r"\(112.879\pm0.171\)", r"\(112.879\pm0.17\)", 1
    )
    with TemporaryDirectory(dir=PAPER_DIR / "audit") as directory:
        path = Path(directory) / "05_results.tex"
        path.write_text(altered, encoding="utf-8")
        audit = Audit()
        audit_results(audit, load_frozen_sources(), path, SECTIONS / "00_frontmatter.tex",
                      SECTIONS / "07_conclusion.tex")
    assert {row["check"] for row in audit.checks if row["status"] == "FAIL"} == {
        "Suite A smooth paired effects against GP+DOB",
        "Suite A ensemble pooled mean and sample SD",
    }


@pytest.mark.parametrize(("diagnostic", "expected_failure"), [
    ("LaTeX Warning: Reference 'tab:missing' undefined.", "Raw compile unresolved_references"),
    ("LaTeX Warning: Label 'fig:dup' multiply defined.", "Raw compile duplicate_labels"),
    ("LaTeX Warning: File 'fig8.pdf' not found.", "Raw compile missing_figures"),
    ("! LaTeX Error: Missing $ inserted.", "Raw compile errors"),
    (r"Overfull \hbox (10.01pt too wide)", "Overfull hbox maximum within 10 pt"),
])
def test_raw_log_can_fail_despite_clean_summary(diagnostic, expected_failure):
    original = (PAPER_DIR / "audit/wp_p4_main_compile.log").read_text(encoding="utf-8")
    with TemporaryDirectory(dir=PAPER_DIR / "audit") as directory:
        log = Path(directory) / "compile.log"
        log.write_text(f"{original}\n{diagnostic}\n", encoding="utf-8")
        audit = Audit()
        audit_compile(audit, log, 64)
    assert expected_failure in {row["check"] for row in audit.checks if row["status"] == "FAIL"}


def test_prose_words_ignores_tex_markup():
    text = r"\subsection{Rate comparison} A one-tick delay \citep{some-key} took \(0.279\,\mathrm{ms}\)."
    assert prose_words(text) == 6
    assert prose_words(text, count_numeric_math=True) == 7


def test_supplement_table_ranges_cover_interior_labels():
    labels = ["tab:first", "tab:middle", "tab:last", "tab:uncited"]
    assert table_coverage(r"Tables~\ref{tab:first}--\ref{tab:last}", labels) == set(labels[:3])
