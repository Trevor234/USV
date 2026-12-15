"""Verify the Chinese proof's parity, publication assets, and offline rebuild."""

from __future__ import annotations

import json
import shutil
import subprocess
from collections import Counter
from pathlib import Path

import pytest
from fontTools.ttLib import TTFont

from .build_manuscript import PREVIEW_DPI, TOKEN, highlight_lengths, pdf_pages, templates
from .build_manuscript_zh import (
    CITATION, CJK_FONTS, CLASS_OPTIONS, DISPLAY_MATH, FIGURES, STEM, STRUCTURE, TABLE_FILES, citation_keys,
    clean_build_zh, compile_zh, document_checks, localized_unexpanded_numbers, render_manuscript_zh,
    render_tables_zh, templates_zh, verify_table_parity, verify_template_parity,
)
from .build_paper_tables import BUILDERS
from .manuscript_evidence import manuscript_values, sha256
from .style import PAPER_DIR, load_frozen_sources
from .terminology_guard import scan_pdf_for_codenames, scan_text_for_codenames
from .verify_latex import URL_STYLE_HASHES, diagnostics
from .verify_paper_submission import MAIN_TABLES, check_png, verify_hashes

MANUSCRIPT = PAPER_DIR / "manuscript_zh"
PDF = MANUSCRIPT / f"{STEM}.pdf"
RECEIPT = PAPER_DIR / "audit/manuscript_zh_build.json"
LOG = PAPER_DIR / "audit" / f"{STEM}_compile.log"


@pytest.fixture(scope="module")
def evidence():
    return load_frozen_sources()


@pytest.fixture(scope="module")
def localized_tables(evidence):
    return render_tables_zh(evidence)


@pytest.fixture(scope="module")
def receipt():
    return json.loads(RECEIPT.read_text(encoding="utf-8"))


def test_templates_preserve_numbers_structure_math_and_citations(evidence):
    zh = templates_zh()
    en = templates()
    rendered = render_manuscript_zh(evidence)
    assert rendered == render_manuscript_zh(evidence)
    values = manuscript_values(evidence)
    for name, source in zh.items():
        english = en[name.replace("_zh", "")]
        assert Counter(TOKEN.findall(source)) == Counter(TOKEN.findall(english))
        assert not scan_text_for_codenames(source)
        assert localized_unexpanded_numbers(source) == []
        assert rendered[name] == TOKEN.sub(lambda match: values[match[1]], source)
    for name, content in rendered.items():
        assert content == (MANUSCRIPT / name).read_text(encoding="utf-8")
        assert not TOKEN.search(content)
        assert not scan_text_for_codenames(content)

    assert zh["frontmatter_zh.tex"].count(r"\sep") == 5
    assert max(highlight_lengths(rendered["highlights_zh.txt"])) <= 85
    english, chinese = en["sections.tex"], zh["sections_zh.tex"]
    assert [m[0] for m in DISPLAY_MATH.finditer(chinese)] == [m[0] for m in DISPLAY_MATH.finditer(english)]
    assert [m[0] for m in CITATION.finditer(chinese)] == [m[0] for m in CITATION.finditer(english)]
    assert len(citation_keys(chinese)) == 50
    assert STRUCTURE.findall(chinese) == STRUCTURE.findall(english)
    for command, expected in (
        (r"\begin{theorem}", 1), (r"\begin{proposition}", 1), (r"\begin{proof}", 2),
        (r"\section{", 6), (r"\section*{", 3),
    ):
        assert chinese.count(command) == expected


def test_localized_tables_are_deterministic_and_preserve_numeric_cells(evidence, localized_tables):
    assert localized_tables == render_tables_zh(evidence)
    assert tuple(localized_tables) == TABLE_FILES
    target = PAPER_DIR / "tables_zh"
    assert {path.name for path in target.glob("*.tex")} == set(TABLE_FILES)
    for name, english in zip(TABLE_FILES, MAIN_TABLES, strict=True):
        table = localized_tables[name]
        assert table == (target / name).read_text(encoding="utf-8")
        assert not scan_text_for_codenames(table)
        verify_table_parity(BUILDERS[english](evidence), table, name)
        assert table.count(r"\toprule") == table.count(r"\midrule") == table.count(r"\bottomrule") > 0


def test_published_pdf_and_previews(receipt, localized_tables):
    assert receipt["status"] == "PASS"
    assert receipt["class_options"] == CLASS_OPTIONS
    report = receipt["build"]
    assert clean_build_zh(report), report
    raw = (MANUSCRIPT / f"{STEM}.log").read_text(encoding="utf-8")
    transcript = LOG.read_text(encoding="utf-8")
    assert "using only cached resource files" in transcript
    assert "Missing character" not in raw
    assert all(report[key] == value for key, value in diagnostics(raw, transcript).items())
    assert PDF.read_bytes().startswith(b"%PDF-")
    assert scan_pdf_for_codenames(PDF) == report["codename_hits"] == []
    assert receipt["codename_hits"] == {"templates": 0, "rendered_manuscript": 0, "localized_tables": 0, "pdf": 0}

    sections = (MANUSCRIPT / "sections_zh.tex").read_text(encoding="utf-8")
    checks = document_checks(MANUSCRIPT, sections, localized_tables)
    assert checks["cited_keys"] == 50
    assert checks["main_figures"] == 8
    assert checks["main_tables"] == 7
    assert 0 < checks["table_7_page"] < checks["references_page"] <= receipt["pages"]
    assert all(receipt[key] == value for key, value in checks.items())
    assert receipt["parity"] == verify_template_parity(templates_zh())
    assert sha256(MANUSCRIPT / "references.bib") == receipt["bibliography_sha256"]
    assert sha256(PAPER_DIR / "manuscript/references.bib") == receipt["bibliography_sha256"]
    for name, digest in URL_STYLE_HASHES.items():
        assert sha256(MANUSCRIPT / name) == digest
    prose = (MANUSCRIPT / "frontmatter_zh.tex").read_text(encoding="utf-8") + sections
    han = {ord(character) for character in prose if "\u3400" <= character <= "\u9fff"}
    for filename in CJK_FONTS:
        with TTFont(MANUSCRIPT / filename) as font:
            assert font["name"].getDebugName(6) == Path(filename).stem
            assert font["CFF "].cff.fontNames == [Path(filename).stem]
            assert 0 < font["maxp"].numGlyphs < 10_000
            assert han <= font.getBestCmap().keys()

    embedded_fonts = subprocess.check_output(["pdffonts", str(PDF)], text=True, timeout=30)
    assert "NotoSerifCJKsc-Regular" in embedded_fonts and "NotoSerifCJKsc-Bold" in embedded_fonts

    assert receipt["preview_dpi"] == PREVIEW_DPI == 150
    assert receipt["pages"] == pdf_pages(PDF) == receipt["preview_count"]
    previews = sorted((PAPER_DIR / "previews_zh").glob("page-*.png"))
    expected_previews = [f"previews_zh/page-{i:02d}.png" for i in range(1, receipt["pages"] + 1)]
    assert [str(path.relative_to(PAPER_DIR)) for path in previews] == expected_previews
    for path in previews:
        check_png(path, PREVIEW_DPI)

    verify_hashes(PAPER_DIR, receipt["preview_sha256"], expected_previews)
    verify_hashes(PAPER_DIR, receipt["input_sha256"], [
        *(f"manuscript_zh/{name}" for name in (*templates_zh(), f"{STEM}.tex", "references.bib",
                                               *URL_STYLE_HASHES, *CJK_FONTS)),
        *(f"tables_zh/{name}" for name in TABLE_FILES),
        *(f"figures/{name}.pdf" for name in ("graphical_abstract", *FIGURES)),
    ])
    verify_hashes(PAPER_DIR, receipt["output_sha256"], [
        str(LOG.relative_to(PAPER_DIR)),
        *(f"manuscript_zh/{STEM}.{suffix}" for suffix in ("pdf", "log", "aux", "bbl", "blg")),
    ])


def test_recompile_from_cache_in_a_fresh_directory(tmp_path, receipt):
    directory = tmp_path / "manuscript_zh"
    directory.mkdir()
    for relative in receipt["input_sha256"]:
        source = PAPER_DIR / relative
        destination = tmp_path / relative
        destination.parent.mkdir(exist_ok=True)
        shutil.copyfile(source, destination)
    assert not list(directory.glob("*.pdf"))
    assert not list(directory.glob("*.bbl"))

    report, transcript = compile_zh(directory)
    assert clean_build_zh(report), report
    assert "using only cached resource files" in transcript
    assert pdf_pages(directory / PDF.name) == receipt["pages"]
    assert document_checks(
        directory, (directory / "sections_zh.tex").read_text(encoding="utf-8"),
        {name: (tmp_path / "tables_zh" / name).read_text(encoding="utf-8") for name in TABLE_FILES},
    )["cited_keys"] == 50
