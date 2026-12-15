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
    require(len(lines) == 5 and all(line.startswith("- ") and len(line) > 2 and line == line.rstrip() for line in lines),
            "Highlights must have exactly five bullet lines")
    return list(map(len, lines))


def validate_frontmatter(frontmatter: str, highlights: str) -> tuple[int, list[int]]:
    words, lengths = abstract_words(frontmatter), highlight_lengths(highlights)
    require(0 < words <= 200, f"Abstract has {words} words")
    require(max(lengths) <= 85, f"Highlight lengths exceed the limit: {lengths}")
    return words, lengths


def pdf_pages(path: Path) -> int:
    info = subprocess.check_output(["pdfinfo", str(path)], text=True, timeout=30)
    return int(re.search(r"^Pages:\s+(\d+)$", info, re.M)[1])


def render_previews(pdf: Path, directory: Path, pages: int) -> list[Path]:
    directory.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="oe-preview-") as tmp:
        prefix = Path(tmp) / "page"
        subprocess.run(["pdftoppm", "-png", "-r", str(PREVIEW_DPI), str(pdf), str(prefix)], check=True, timeout=120)
        produced = {int(path.stem.rsplit("-", 1)[1]): path for path in prefix.parent.glob("page-*.png")}
        require(set(produced) == set(range(1, pages + 1)), "Two-column preview inventory mismatch")
        targets = []
        for index, source in sorted(produced.items()):
            with Image.open(source) as image:
                image.verify()
            target = directory / f"page-{index:02d}.png"
            shutil.copyfile(source, target)
            require(sha256(source) == sha256(target), f"Preview copy verification failed for {target.name}")
            targets.append(target)
        for stale in set(directory.glob("page-*.png")) - set(targets):
            stale.unlink()
    return targets


def publication_inputs(rendered: dict) -> list[str]:
    return [
        *(f"manuscript/{name}" for name in (*rendered, "references.bib")),
        *(f"tables/{name}" for name in BUILDERS),
        *(f"figures/{name}.{ext}" for name in FIGURE_NAMES for ext in ("pdf", "png")),
    ]


def clean_build(report: dict) -> bool:
    return passed(report) and not report["warnings"] and report["pages"] > 0


def document_output_paths(stem: str) -> tuple[str, ...]:
    suffixes = ("pdf", "aux", "log") if stem == "supplementary" else ("pdf", "aux", "log", "bbl", "blg")
    return (f"audit/{stem}_compile.log", *(f"manuscript/{stem}.{suffix}" for suffix in suffixes))


def build_manuscript(paper: Path = PAPER_DIR) -> dict:
    data = load_frozen_sources()
    rendered = render_manuscript(data)
    words, lengths = validate_frontmatter(rendered["frontmatter.tex"], rendered["highlights.txt"])
    consistency = verify_unified_stack_consistency(data)
    clones = verify_live_clones(data["stage1b_ros2"])
    parity = run_parity_fixture()
    hardware = hardware_reconciliation(data)
    publication = paper / "manuscript"
    audit = paper / "audit"
    publication.mkdir(parents=True, exist_ok=True)
    audit.mkdir(parents=True, exist_ok=True)
    for name, content in rendered.items():
        (publication / name).write_text(content, encoding="utf-8")
    inputs = {name: sha256(paper / name) for name in publication_inputs(rendered)}
    template_hashes = {name: sha256(TEMPLATES / name) for name in TEMPLATE_FILES}
    builds, outputs = {}, {}
    with TemporaryDirectory(prefix="oe-submission-") as tmp:
        root = Path(tmp)
        scratch = root / "manuscript"
        scratch.mkdir()
        shutil.copytree(Path.home() / ".cache/tectonic", root / "tectonic-cache")
        for name in inputs:
            if not name.endswith(".png"):
                target = root / name
                target.parent.mkdir(exist_ok=True)
                shutil.copyfile(paper / name, target)
                require(sha256(target) == inputs[name], f"Staged input changed: {name}")
        stage_cached_assets(scratch, URL_STYLE_HASHES | TIMES_ASSET_HASHES)
        for stem, options in DOCUMENTS.items():
            result, messages = run_tex(scratch, stem)
            pdf = scratch / f"{stem}.pdf"
            builds[stem] = {"class_options": options, **result, "pages": pdf_pages(pdf) if pdf.is_file() else 0}
            transcript, *artifacts = document_output_paths(stem)
            (paper / transcript).write_text(messages, encoding="utf-8")
            outputs[transcript] = sha256(paper / transcript)
            for name in artifacts:
                if (root / name).is_file():
                    shutil.copyfile(root / name, paper / name)
                    outputs[name] = sha256(paper / name)
            print(f"{stem}: {builds[stem]['pages']} pages, {result['max_overfull_hbox_pt']:.3f} pt maximum overfull",
                  flush=True)
    previews = []
    if all(map(clean_build, builds.values())):
        previews = render_previews(publication / "main_twocol.pdf", paper / "previews", builds["main_twocol"]["pages"])
    report = {
        "schema": "ocean-engineering-manuscript-build",
        "status": "PASS" if previews else "FAIL", "tectonic_version": subprocess.check_output(
            [str(TECTONIC), "--version"], text=True).strip(),
        "builds": builds, "abstract_words": words, "highlight_lengths": lengths,
        "release_parity_fixture": parity, "live_clones": clones, "unified_stack": consistency, "hardware": hardware,
        "schur_constants": list(map(str, exact_schur_constants(data))),
        "template_sha256": template_hashes, "input_sha256": inputs, "output_sha256": outputs,
        "frozen_source_sha256": {key: digest for key, (_, digest) in SOURCES.items()},
        "preview_dpi": PREVIEW_DPI,
        "preview_sha256": {str(path.relative_to(paper)): sha256(path) for path in previews},
    }
    write_json(audit / "manuscript_build.json", report)
    require(report["status"] == "PASS", f"Manuscript build failed. See {audit / 'manuscript_build.json'}")
    return report


if __name__ == "__main__":
    build_manuscript()
