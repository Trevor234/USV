"""Check translation fidelity and the published Chinese two-column proof."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from fontTools.ttLib import TTFont
from PIL import Image

from .build_manuscript import PREVIEW_DPI, TOKEN, highlight_lengths, pdf_pages, templates
from .build_manuscript_zh import (
    CJK_FONTS, CLASS_OPTIONS, FIGURES, STEM, TABLE_FILES, TABLE_RENDERERS, compile_zh, document_checks,
    render_manuscript_zh, render_tables_zh, templates_zh,
)
from .manuscript_evidence import manuscript_values, sha256
from .style import PAPER_DIR, load_frozen_sources
from .verify_latex import URL_STYLE_HASHES, diagnostics, passed
from .verify_paper_submission import FLOAT_LIMITS, NUMBER, unexpanded_numbers

MANUSCRIPT = PAPER_DIR / "manuscript_zh"
PDF = MANUSCRIPT / f"{STEM}.pdf"
RECEIPT = PAPER_DIR / "audit/manuscript_zh_build.json"
DISPLAY_MATH = re.compile(r"\\\[[\s\S]*?\\\]|\\begin\{(align\*?|equation)\}[\s\S]*?\\end\{\1\}")
NUMERIC_CELL = re.compile(r"[\d .,+\-\[\]/\\(){}^]+")


@pytest.fixture(scope="module")
def evidence():
    return load_frozen_sources()


@pytest.fixture(scope="module")
def receipt():
    return json.loads(RECEIPT.read_text(encoding="utf-8"))


def test_templates_are_deterministic_and_use_frozen_metrics(evidence):
    originals = templates()
    values = manuscript_values(evidence)
    rendered = render_manuscript_zh(evidence)
    assert rendered == render_manuscript_zh(evidence)
    for name, content in rendered.items():
        assert not TOKEN.search(content)
        assert content == (MANUSCRIPT / name).read_text(encoding="utf-8")
    for name, content in templates_zh().items():
        english = originals[name.replace("_zh", "")]
        assert not Counter(TOKEN.findall(english)) - Counter(TOKEN.findall(content))
        # Suite IDs are labels in both versions, with different word order.
        numeric_source = re.sub(r"\bE([12])(?= 组)", r"Suite E\1", content)
        assert not unexpanded_numbers(numeric_source)
        assert rendered[name] == TOKEN.sub(lambda match: values[match[1]], content)
    assert max(highlight_lengths(rendered["highlights_zh.txt"])) <= 85

    sections = rendered["sections_zh.tex"]
    english = originals["sections.tex"]
    chinese_template = templates_zh()["sections_zh.tex"]
    assert [match[0] for match in DISPLAY_MATH.finditer(chinese_template)] == [
        match[0] for match in DISPLAY_MATH.finditer(english)
    ]
    assert sections.count(r"\begin{theorem}") == 1
    assert sections.count(r"\begin{proposition}") == 2
    assert sections.count(r"\begin{proof}") == 3
    assert sections.count(r"\section{") == 6
    assert sections.count(r"\section*{") == 2
    assert re.findall(r"\\citep\{([^{}]+)\}", sections) == re.findall(r"\\citep\{([^{}]+)\}", english)


def test_tables_preserve_the_frozen_rows_and_panel_split(evidence):
    tables = render_tables_zh(evidence)
    assert tables == render_tables_zh(evidence)
    assert tuple(tables) == TABLE_FILES
    assert {path.name for path in (PAPER_DIR / "tables_zh").glob("*.tex")} == set(TABLE_FILES)
    for (name, table), make_english, panel_count in zip(
        tables.items(), TABLE_RENDERERS, FLOAT_LIMITS.values(), strict=True
    ):
        english = make_english(evidence)
        assert table == (PAPER_DIR / "tables_zh" / name).read_text(encoding="utf-8")
        assert NUMBER.findall(table) == NUMBER.findall(english)
        assert table.count(r"\begin{table*}") == panel_count
        assert table.count(r"\toprule") == table.count(r"\midrule") == table.count(r"\bottomrule")
        # The metric cells after the first text column must survive verbatim,
        # including negative signs, math qualifiers and units.
        for zh_line, en_line in zip(table.splitlines()[1:], english.splitlines(), strict=True):
            zh_cells, en_cells = zh_line.split(" & "), en_line.split(" & ")
            assert len(zh_cells) == len(en_cells)
            for zh_cell, en_cell in zip(zh_cells[1:], en_cells[1:], strict=True):
                if NUMBER.search(en_cell) and NUMERIC_CELL.fullmatch(en_cell.replace(r"\times", "").replace(r"\pm", "")):
                    assert zh_cell == en_cell


def test_published_pdf_and_previews(receipt, evidence):
    assert receipt["status"] == "PASS"
    assert receipt["class_options"] == CLASS_OPTIONS
    report = receipt["build"]
    assert passed(report) and report["missing_characters"] == []
    raw_log = (MANUSCRIPT / f"{STEM}.log").read_text(encoding="utf-8")
    transcript = (PAPER_DIR / "audit" / f"{STEM}_compile.log").read_text(encoding="utf-8")
    assert "Missing character" not in raw_log
    assert "using only cached resource files" in transcript
    assert all(report[key] == value for key, value in diagnostics(raw_log, transcript).items())
    assert PDF.read_bytes().startswith(b"%PDF-")
    layout = subprocess.check_output(["pdftotext", "-layout", str(PDF), "-"], text=True, timeout=30)
    assert set(re.findall(r"\(([1-6])\)[ \t]*$", layout, flags=re.M)) == set("123456")

    sections = (MANUSCRIPT / "sections_zh.tex").read_text(encoding="utf-8")
    counts = document_checks(MANUSCRIPT, sections, render_tables_zh(evidence))
    assert counts == {"cited_keys": 50, "main_figures": 7, "main_tables": 5, "table_floats": sum(FLOAT_LIMITS.values())}
    assert all(receipt[key] == count for key, count in counts.items())
    assert sha256(MANUSCRIPT / "references.bib") == sha256(PAPER_DIR / "manuscript/references.bib")
    assert sha256(MANUSCRIPT / "references.bib") == receipt["bibliography_sha256"]
    for name, digest in URL_STYLE_HASHES.items():
        assert sha256(MANUSCRIPT / name) == digest
    for name in CJK_FONTS:
        with TTFont(MANUSCRIPT / name) as font:
            assert font["name"].getDebugName(6) == Path(name).stem

    assert receipt["preview_dpi"] == PREVIEW_DPI == 150
    assert receipt["pages"] == pdf_pages(PDF) == receipt["preview_count"]
    previews = sorted((PAPER_DIR / "previews_zh").glob("page-*.png"))
    assert [path.name for path in previews] == [f"page-{i:02d}.png" for i in range(1, receipt["pages"] + 1)]
    assert {str(path.relative_to(PAPER_DIR)) for path in previews} == set(receipt["preview_sha256"])
    for path in previews:
        with Image.open(path) as image:
            assert image.format == "PNG"
            assert image.info["dpi"] == pytest.approx((150, 150), abs=.1)
            image.verify()
    for inventory in ("input_sha256", "output_sha256", "preview_sha256"):
        for filename, digest in receipt[inventory].items():
            assert sha256(PAPER_DIR / filename) == digest


def test_recompile_from_cache_in_a_fresh_directory(receipt):
    with TemporaryDirectory(prefix=".pytest-zh-", dir=MANUSCRIPT) as temporary:
        root = Path(temporary)
        directory = root / "manuscript_zh"
        directory.mkdir()
        for name in (f"{STEM}.tex", "frontmatter_zh.tex", "sections_zh.tex", "references.bib",
                     *URL_STYLE_HASHES, *CJK_FONTS):
            shutil.copyfile(MANUSCRIPT / name, directory / name)
        shutil.copytree(PAPER_DIR / "tables_zh", root / "tables_zh")
        figures = root / "figures"
        figures.mkdir()
        for name in (*FIGURES, "graphical_abstract"):
            shutil.copyfile(PAPER_DIR / "figures" / f"{name}.pdf", figures / f"{name}.pdf")
        report, transcript = compile_zh(directory)
        assert report["only_cached"] and "using only cached resource files" in transcript
        assert passed(report) and report["missing_characters"] == [], report
        assert pdf_pages(directory / PDF.name) == receipt["pages"]
