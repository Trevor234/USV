"""Regression checks for the fully built WP-D4b submission."""

from fractions import Fraction

import pytest

from .build_manuscript import DOCUMENTS, TEMPLATE_FILES, abstract_words, highlight_lengths, render_manuscript, templates
from .manuscript_evidence import exact_schur_constants, manuscript_values
from .style import PAPER_DIR, load_frozen_sources
from .verify_paper_submission import (
    audit_submission, clean_periods, load, numeric_provenance, read, unexpanded_numbers,
)
from .verify_latex import passed


@pytest.fixture(scope="module")
def evidence():
    return load_frozen_sources()


@pytest.mark.frozen_release_audit
def test_full_submission():
    report = audit_submission()
    assert report["status"] == "PASS", [row for row in report["checks"] if row["status"] == "FAIL"]
    assert report["checks_failed"] == 0
    assert report["checks_passed"] == report["checks_total"] == 22
    assert report == load(PAPER_DIR / "audit/wp_d4_submission_audit.json")
    assert "Mechanical audit **PASS**" in read(PAPER_DIR / "SUBMISSION_CHECKLIST.md")


def test_rendered_abstract_and_highlight_limits(evidence):
    rendered = render_manuscript(evidence)
    assert 0 < abstract_words(rendered["frontmatter.tex"]) <= 200
    lengths = highlight_lengths(rendered["highlights.txt"])
    assert len(lengths) == 5
    assert all(2 < size <= 85 for size in lengths)
    with pytest.raises(ValueError, match="five bullet lines"):
        highlight_lengths(rendered["highlights.txt"] + "Trailing prose.\n")


def test_exact_schur_certificate(evidence):
    tails = exact_schur_constants(evidence)
    assert len(tails) == 4
    assert all(isinstance(tail, Fraction) and 0 <= tail < 1 for tail in tails)
    assert tails[0] == Fraction(7396, 15625)
    unstable_tuning = {**evidence, "d0": {"metadata": {"wf_eso_poles": (1.01, 0.86)}}}
    with pytest.raises(ValueError, match="pole tuning"):
        exact_schur_constants(unstable_tuning)


def test_numeric_provenance_rejects_template_and_rendered_drift(evidence):
    values = manuscript_values(evidence)
    rendered = {key: value for key, value in render_manuscript(evidence, values=values).items()
                if key in TEMPLATE_FILES}
    report = numeric_provenance(templates(), rendered, values)
    assert all(count["substituted"] for count in report.values())
    assert unexpanded_numbers(r"Tracking reached \(115.08\) mm.")
    assert unexpanded_numbers(r"The inline value \(0\) was observed.")
    assert unexpanded_numbers(r"The final controller ran 144 times.")
    assert clean_periods(r"\input{../tables/si_tables.tex} and \ldots or ...")
    assert not clean_periods("Stray punctuation..")
    with pytest.raises(ValueError, match="template replay"):
        numeric_provenance(templates(), {**rendered, "sections.tex": rendered["sections.tex"] + "42"}, values)


def test_three_build_artifacts():
    report = load(PAPER_DIR / "audit/manuscript_build.json")
    assert report["status"] == "PASS"
    assert set(report["builds"]) == set(DOCUMENTS)
    assert len(report["preview_sha256"]) == report["builds"]["main_twocol"]["pages"]
    for stem, details in report["builds"].items():
        assert details["class_options"] == DOCUMENTS[stem]
        assert details["pages"] > 0 and passed(details)
        assert (PAPER_DIR / f"manuscript/{stem}.pdf").read_bytes().startswith(b"%PDF-")
