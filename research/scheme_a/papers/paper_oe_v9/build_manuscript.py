"""Render the frozen WP-D4b manuscripts, compile three PDFs, and rasterize the 5p proof."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image

from .build_paper_tables import MAIN_FILES
from .generate_paper_figures import FIGURE_NAMES
from .manuscript_evidence import (
    exact_schur_constants, manuscript_values, run_parity_fixture, sha256, verify_live_clones,
)
from .style import PACKAGE_DIR, PAPER_DIR, TECTONIC, load_frozen_sources, require
from .verify_latex import MODES, TIMES_ASSET_HASHES, URL_STYLE_HASHES, passed, run_tex, stage_cached_assets

TEMPLATES = PACKAGE_DIR / "manuscript"
TEMPLATE_FILES = ("frontmatter.tex", "sections.tex", "supplement_body.tex", "highlights.txt")
TOKEN = re.compile(r"@([a-z][a-z0-9_]*)@")
PREVIEW_DPI = 150
DOCUMENTS = {"main_review": MODES["review"], "main_twocol": MODES["5p"], "supplementary": MODES["review"]}
PREAMBLE = r"""
\usepackage{amsmath,amssymb,amsthm,booktabs,graphicx,xurl}
\raggedbottom
\setlength{\emergencystretch}{1.5em}
\renewcommand{\topfraction}{.94}
\renewcommand{\dbltopfraction}{.96}
\setcounter{dbltopnumber}{3}
\renewcommand{\textfraction}{.04}
\renewcommand{\floatpagefraction}{.58}
\renewcommand{\dblfloatpagefraction}{.66}
\newtheorem{theorem}{Theorem}
\newtheorem{proposition}{Proposition}
\newcommand{\paperfigure}[3]{%
  \begin{figure*}[tp]
  \centering\includegraphics[width=\linewidth,height=.46\textheight,keepaspectratio]{../figures/#1.pdf}
  \caption{#3}\label{#2}\end{figure*}}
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
\includegraphics[width=\linewidth,height=.29\textheight,keepaspectratio]{../figures/graphical_abstract.pdf}
\par\smallskip Graphical abstract
\end{figure*}
\input{sections}

\raggedright
\interlinepenalty=10000
\bibliographystyle{elsarticle-harv}
\bibliography{references}
\end{document}
"""
SUPPLEMENT = r"""
\renewcommand{\thetable}{S\arabic{table}}
\begin{document}
\begin{frontmatter}
\title{Supplementary material for Horizon-level residual learning for predictive path following of underactuated surface vessels}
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
    result = {}
    for name, template in templates().items():
        result[name] = TOKEN.sub(lambda m: values[m[1]], template)
        require(TOKEN.search(result[name]) is None, f"Unexpanded template token in {name}")
    for stem, options in DOCUMENTS.items():
        encoding = TIMES_ENCODING if stem == "main_twocol" else ""
        body = SUPPLEMENT if stem == "supplementary" else MAIN
        result[f"{stem}.tex"] = rf"\documentclass[{options}]{{elsarticle}}" + "\n" + PREAMBLE + encoding + "\n" + body
    return result


def abstract_words(frontmatter: str) -> int:
    body = re.search(r"\\begin\{abstract\}(.*?)\\end\{abstract\}", frontmatter, re.S)[1]
    body = re.sub(r"\\\((.*?)\\\)", " formula ", body, flags=re.S)
    body = re.sub(r"\\texttt\{([^{}]+)\}", r"\1", body).replace(r"\_", "_")
    return len(re.findall(r"\b[\w,.]+(?:[-/][\w,.]+)*\b", body.replace("~", " ")))


def highlight_lengths(highlights: str) -> list[int]:
    lines = highlights.splitlines()
    require(len(lines) == 5 and all(line.startswith("- ") and len(line) > 2 and line == line.rstrip() for line in lines),
            "Highlights must consist of exactly five bullet lines")
    return list(map(len, lines))


def pdf_pages(path: Path) -> int:
    info = subprocess.check_output(["pdfinfo", str(path)], text=True, timeout=30)
    return int(re.search(r"^Pages:\s+(\d+)$", info, re.M)[1])


def render_previews(pdf: Path, directory: Path, pages: int) -> list[Path]:
    # Poppler uses several writes per PNG. Stage on the code workspace before
    # copying complete images to the publication filesystem.
    with TemporaryDirectory(prefix=".preview-", dir=PACKAGE_DIR) as temp:
        prefix = Path(temp) / "page"
        subprocess.run(["pdftoppm", "-png", "-r", str(PREVIEW_DPI), str(pdf), str(prefix)],
                       check=True, timeout=90)
        produced = {int(path.stem.rsplit("-", 1)[1]): path for path in Path(temp).glob("page-*.png")}
        require(set(produced) == set(range(1, pages + 1)), "Preview count disagrees with the 5p PDF")
        directory.mkdir(exist_ok=True)
        for stale in directory.glob("page-*.png"):
            stale.unlink()
        paths = [directory / f"page-{i:02d}.png" for i in range(1, pages + 1)]
        for i, path in enumerate(paths, start=1):
            source = produced[i]
            with Image.open(source) as image:
                image.verify()
            path.write_bytes(source.read_bytes())
            require(sha256(path) == sha256(source), f"Preview copy failed: {path.name}")
    return paths


def publication_inputs(rendered: dict) -> list[str]:
    return [
        *(f"manuscript/{name}" for name in (*rendered, "references.bib")),
        *(f"tables/{name}" for name in MAIN_FILES),
        *(f"figures/{name}.{ext}" for name in FIGURE_NAMES for ext in ("pdf", "png")),
    ]


def build_manuscript(paper: Path = PAPER_DIR) -> dict:
    sources = load_frozen_sources()
    values = manuscript_values(sources)
    rendered = render_manuscript(sources, values=values)
    words = abstract_words(rendered["frontmatter.tex"])
    lengths = highlight_lengths(rendered["highlights.txt"])
    require(0 < words <= 200 and max(lengths) <= 85, f"Frontmatter limits failed: {words} words, {lengths}")
    parity = run_parity_fixture()
    clones = verify_live_clones(sources["ros"])
    directory = paper / "manuscript"
    audit = paper / "audit"
    directory.mkdir(parents=True, exist_ok=True)
    audit.mkdir(parents=True, exist_ok=True)
    for name, content in rendered.items():
        (directory / name).write_text(content, encoding="utf-8")
    inputs = {path: sha256(paper / path) for path in publication_inputs(rendered)}
    stage_cached_assets(directory, URL_STYLE_HASHES | TIMES_ASSET_HASHES)
    builds = {}
    outputs = {}
    for stem, options in DOCUMENTS.items():
        for suffix in ("pdf", "log", "aux", "bbl", "blg"):
            (directory / f"{stem}.{suffix}").unlink(missing_ok=True)
        result, messages = run_tex(directory, stem)
        transcript = audit / f"{stem}_compile.log"
        transcript.write_text(messages, encoding="utf-8")
        pdf = directory / f"{stem}.pdf"
        builds[stem] = {"class_options": options, **result, "pages": pdf_pages(pdf) if result["pdf_written"] else 0}
        build_files = [transcript, pdf, directory / f"{stem}.aux", directory / f"{stem}.log"]
        if stem != "supplementary":
            build_files.extend(directory / f"{stem}.{suffix}" for suffix in ("bbl", "blg"))
        outputs.update({str(path.relative_to(paper)): sha256(path) for path in build_files if path.is_file()})
    previews = []
    if all(map(passed, builds.values())):
        previews = render_previews(directory / "main_twocol.pdf", paper / "previews", builds["main_twocol"]["pages"])
    report = {
        "schema": "paper-oe-v9-manuscript-build-v1",
        "tectonic_version": subprocess.check_output([str(TECTONIC), "--version"], text=True).strip(),
        "status": "PASS" if previews else "FAIL",
        "builds": builds, "abstract_words": words, "highlight_lengths": lengths,
        "release_parity_fixture": parity, "live_clones": clones,
        "schur_constants": list(map(str, exact_schur_constants(sources))),
        "input_sha256": inputs, "output_sha256": outputs,
        "preview_dpi": PREVIEW_DPI,
        "preview_sha256": {str(path.relative_to(paper)): sha256(path) for path in previews},
    }
    write_json(audit / "manuscript_build.json", report)
    require(report["status"] == "PASS", f"Manuscript compile failed. See {audit / 'manuscript_build.json'}")
    return report


if __name__ == "__main__":
    receipt = build_manuscript()
    for document, result in receipt["builds"].items():
        print(f"{document}: {result['pages']} pages, max overfull {result['max_overfull_hbox_pt']:.3f} pt, "
              f"{result['oversize_floats']} oversized floats")
