"""Build the English manuscript and supplement with cached Tectonic assets."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image

from .build_paper_tables import BUILDERS
from .generate_paper_figures import FIGURE_NAMES
from .manuscript_evidence import (
    exact_schur_constants, hardware_reconciliation, manuscript_values, run_parity_fixture, sha256,
    verify_live_clones, verify_unified_stack_consistency,
)
from .style import PACKAGE_DIR, PAPER_DIR, SOURCES, TECTONIC, load_frozen_sources, require
from .terminology_guard import require_clean
from .verify_latex import MODES, TIMES_ASSET_HASHES, URL_STYLE_HASHES, passed, run_tex, stage_cached_assets

TEMPLATES = PACKAGE_DIR / "manuscript"
TEMPLATE_FILES = ("frontmatter.tex", "highlights.txt", "sections.tex", "supplement_body.tex")
TOKEN = re.compile(r"@([a-z][a-z0-9_]*)@")
PREVIEW_DPI = 150
DOCUMENTS = {"main_review": MODES["review"], "main_twocol": MODES["5p"], "supplementary": MODES["review"]}
PREAMBLE = r"""
\usepackage{amsmath,amssymb,amsthm,booktabs,graphicx,xurl}
\raggedbottom
\setlength{\emergencystretch}{1.5em}
\renewcommand{\topfraction}{.95}
\renewcommand{\dbltopfraction}{.96}
\setcounter{dbltopnumber}{3}
\renewcommand{\textfraction}{.04}
\renewcommand{\floatpagefraction}{.60}
\renewcommand{\dblfloatpagefraction}{.88}
\setlength{\dbltextfloatsep}{12pt plus 2pt minus 2pt}
\newtheorem{theorem}{Theorem}
\newtheorem{proposition}{Proposition}
\newcommand{\paperfigure}[3]{%
  \begin{figure*}[tp]
  \centering\includegraphics[width=\linewidth,height=.44\textheight,keepaspectratio]{../figures/#1.pdf}
  \caption{#3}\label{#2}\end{figure*}}
\newcommand{\supptable}[1]{%
  {\def\baselinestretch{1}\fontsize{10}{11}\selectfont\renewcommand{\arraystretch}{0.86}\setlength{\tabcolsep}{2pt}%
  \sbox0{#1}\ifdim\wd0>\linewidth\resizebox{\linewidth}{!}{\usebox0}\else\usebox0\fi}}
"""
TIMES_ENCODING = r"\renewcommand{\encodingdefault}{OT1}\fontencoding{OT1}\fontfamily{txr}\selectfont"
MAIN = r"""
\journal{Ocean Engineering}
\begin{document}
\begin{frontmatter}
\input{frontmatter}
\end{frontmatter}
\begin{figure*}[tp]
\centering
\includegraphics[width=\linewidth,height=.27\textheight,keepaspectratio]{../figures/graphical_abstract.pdf}
\par\smallskip Graphical abstract
\end{figure*}
\input{sections}
\makeatletter
\if@twocolumn\newpage\fi
\makeatother
\raggedright
\interlinepenalty=10000
\bibliographystyle{elsarticle-harv}
\bibliography{references}
\end{document}
"""
SUPPLEMENT = r"""
\renewcommand{\thesection}{S\arabic{section}}
\renewcommand{\thetable}{A\arabic{table}}
\begin{document}
\begin{frontmatter}
\title{Supplementary material for Safe-box dynamic cost-weight modulation via equivariant reinforcement learning for predictive path following of underactuated surface vessels}
\end{frontmatter}
\input{supplement_body}
\end{document}
"""


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")


def templates() -> dict[str, str]:
    return {name: (TEMPLATES / name).read_text(encoding="utf-8") for name in TEMPLATE_FILES}


def render_manuscript(sources: dict, *, values: dict | None = None) -> dict[str, str]:
    values = manuscript_values(sources) if values is None else values
    result = {name: TOKEN.sub(lambda match: values[match[1]], template) for name, template in templates().items()}
    for stem, options in DOCUMENTS.items():
        encoding = TIMES_ENCODING if stem == "main_twocol" else ""
        body = SUPPLEMENT if stem == "supplementary" else MAIN
        result[f"{stem}.tex"] = rf"\documentclass[{options}]{{elsarticle}}" + "\n" + PREAMBLE + encoding + "\n" + body
    for name, content in result.items():
        require(not TOKEN.search(content), f"Unexpanded token in {name}")
        require_clean(content, name)
    return result


def abstract_words(frontmatter: str) -> int:
    match = re.search(r"\\begin\{abstract\}(.*?)\\end\{abstract\}", frontmatter, re.S)
    require(match is not None, "Abstract environment is missing")
    body = re.sub(r"\\\(.*?\\\)", " formula ", match[1], flags=re.S)
    body = body.replace("--", "-").replace("~", " ").replace(r"\%", "%")
    return len(re.findall(r"\b\w+(?:[.,/-]\w+)*\b", body))


def highlight_lengths(highlights: str) -> list[int]:
    lines = highlights.splitlines()
    require(
        len(lines) == 5 and all(line.startswith("- ") and len(line) > 2 and line == line.rstrip() for line in lines),
        "Highlights must have exactly five bullet lines",
    )
    return list(map(len, lines))


def validate_frontmatter(frontmatter: str, highlights: str) -> tuple[int, list[int]]:
    words, lengths = abstract_words(frontmatter), highlight_lengths(highlights)
    require(0 < words <= 200, f"Abstract has {words} words")
    require(max(lengths) <= 85, f"Highlight lengths exceed the limit: {lengths}")
    return words, lengths


def pdf_pages(pdf: Path) -> int:
    info = subprocess.check_output(["pdfinfo", str(pdf)], text=True, timeout=30)
    match = re.search(r"^Pages:\s*(\d+)$", info, re.M)
    require(match is not None, f"Cannot determine PDF page count for {pdf}")
    return int(match[1])


def clean_build(report: dict) -> bool:
    return passed(report) and not report["warnings"]


def document_output_paths(stem: str) -> list[str]:
    exts = ("pdf", "log", "aux") if stem == "supplementary" else ("pdf", "log", "aux", "bbl", "blg")
    return [f"manuscript/{stem}.{ext}" for ext in exts] + [f"audit/{stem}_compile.log"]


def publication_inputs(rendered: dict[str, str]) -> list[str]:
    return [
        *(f"manuscript/{name}" for name in (*rendered, "references.bib")),
        *(f"tables/{name}" for name in BUILDERS),
        *(f"figures/{stem}.pdf" for stem in FIGURE_NAMES),
    ]


def render_previews(pdf: Path, target: Path, pages: int) -> list[Path]:
    target.mkdir(parents=True, exist_ok=True)
    for stale in target.glob("page-*.png"):
        stale.unlink()
    prefix = target / "page"
    subprocess.check_call(["pdftoppm", "-png", "-r", str(PREVIEW_DPI), str(pdf), str(prefix)], timeout=120)
    raw_files = sorted(target.glob("page-*.png"), key=lambda p: int(p.stem.split("-")[-1]))
    require(len(raw_files) == pages, f"Preview count mismatch: {len(raw_files)} != {pages}")
    out = []
    for idx, src in enumerate(raw_files, 1):
        dst = target / f"page-{idx:02d}.png"
        if src != dst:
            src.rename(dst)
        with Image.open(dst) as img:
            img.save(dst, format="PNG", dpi=(PREVIEW_DPI, PREVIEW_DPI))
        out.append(dst)
    return out


def build_manuscript(paper: Path = PAPER_DIR) -> dict:
    sources = load_frozen_sources()
    values = manuscript_values(sources)
    rendered = render_manuscript(sources, values=values)
    words, h_lengths = validate_frontmatter(rendered["frontmatter.tex"], rendered["highlights.txt"])

    manuscript_dir = paper / "manuscript"
    audit_dir = paper / "audit"
    manuscript_dir.mkdir(parents=True, exist_ok=True)
    audit_dir.mkdir(parents=True, exist_ok=True)
    for name, body in rendered.items():
        (manuscript_dir / name).write_text(body, encoding="utf-8")

    builds = {}
    with TemporaryDirectory(prefix="oe-rb-build-") as tmp:
        root = Path(tmp)
        shutil.copytree(Path.home() / ".cache/tectonic", root / "tectonic-cache")
        shutil.copytree(paper / "tables", root / "tables")
        shutil.copytree(paper / "figures", root / "figures")
        m_dir = root / "manuscript"
        shutil.copytree(manuscript_dir, m_dir)
        stage_cached_assets(m_dir, URL_STYLE_HASHES)
        stage_cached_assets(m_dir, TIMES_ASSET_HASHES)

        for stem, options in DOCUMENTS.items():
            report, log = run_tex(m_dir, stem)
            (audit_dir / f"{stem}_compile.log").write_text(log, encoding="utf-8")
            pages = pdf_pages(m_dir / f"{stem}.pdf") if report["pdf_written"] else 0
            builds[stem] = {"class_options": options, "pages": pages, **report}
            for ext in ("pdf", "log", "aux", "bbl", "blg"):
                src = m_dir / f"{stem}.{ext}"
                if src.is_file():
                    shutil.copyfile(src, manuscript_dir / f"{stem}.{ext}")

    all_ok = all(clean_build(rep) for rep in builds.values())
    previews = render_previews(manuscript_dir / "main_twocol.pdf", paper / "previews", builds["main_twocol"]["pages"]) if builds["main_twocol"]["pdf_written"] else []

    receipt = {
        "schema": "ocean-engineering-route-b-manuscript-build-v1",
        "status": "PASS" if all_ok else "FAIL",
        "tectonic_version": subprocess.check_output([str(TECTONIC), "--version"], text=True).strip(),
        "abstract_words": words,
        "highlight_lengths": h_lengths,
        "preview_dpi": PREVIEW_DPI,
        "builds": builds,
        "schur_max": float(max(exact_schur_constants(sources))),
        "parity": run_parity_fixture(),
        "live_clones": verify_live_clones(sources),
        "hardware": hardware_reconciliation(sources),
        "unified_stack": verify_unified_stack_consistency(sources),
        "frozen_source_sha256": {k: digest for k, (_, digest) in SOURCES.items()},
        "template_sha256": {name: sha256(TEMPLATES / name) for name in TEMPLATE_FILES},
        "input_sha256": {rel: sha256(paper / rel) for rel in publication_inputs(rendered)},
        "output_sha256": {rel: sha256(paper / rel) for stem in DOCUMENTS for rel in document_output_paths(stem) if (paper / rel).is_file()},
        "preview_sha256": {f"previews/{p.name}": sha256(p) for p in previews},
    }
    write_json(audit_dir / "manuscript_build.json", receipt)
    require(all_ok, f"English manuscript build failed. See {audit_dir / 'manuscript_build.json'}")
    return receipt


if __name__ == "__main__":
    rep = build_manuscript()
    for stem, b in rep["builds"].items():
        print(f"{stem}: {b['pages']} pages, max_overfull={b['max_overfull_hbox_pt']:.2f} pt, oversize={b['oversize_floats']}, warnings={len(b['warnings'])}, codenames={len(b['codename_hits'])}")
    print(f"Abstract: {rep['abstract_words']} words; Highlights: {rep['highlight_lengths']}")
