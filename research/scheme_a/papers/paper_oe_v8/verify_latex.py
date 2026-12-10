"""Compile smoke and table documents with the persisted Tectonic binary."""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from .build_paper_tables import render_tables
from .style import GATE3_DIR, PAPER_DIR, TECTONIC, load_frozen_sources

MODES = {
    "review": "review,12pt,authoryear",
    "5p": "final,5p,times,twocolumn,authoryear",
}
PACKAGES = r"\usepackage{booktabs,amsmath,amssymb,siunitx,graphicx}"
SMOKE_BODY = r"""
\begin{frontmatter}
\title{Ocean Engineering class smoke test}
\author{WP-P1}
\begin{abstract}
Compilation check for the manuscript layout and package set.
\end{abstract}
\end{frontmatter}
\begin{equation}
\Delta u \in \mathbb{R},\quad T = \SI{1}{\second}.
\end{equation}
\begin{tabular}{@{}ll@{}}
\toprule
Package & Check \\
\midrule
graphicx & \resizebox{1em}{!}{OK} \\
\bottomrule
\end{tabular}
"""
FULL_WIDTH_LEGACY = r"""
\makeatletter
\expandafter\let\expandafter\table\csname table*\endcsname
\expandafter\let\expandafter\endtable\csname endtable*\endcsname
\makeatother
\let\LegacyTabular\tabular
\let\endLegacyTabular\endtabular
\newsavebox{\LegacyTableBox}
\RenewDocumentEnvironment{tabular}{O{c} m +b}{%
  \sbox{\LegacyTableBox}{\begin{LegacyTabular}[#1]{#2}#3\end{LegacyTabular}}%
  \ifdim\wd\LegacyTableBox>\linewidth
    \resizebox{\linewidth}{!}{\usebox{\LegacyTableBox}}%
  \else
    \usebox{\LegacyTableBox}%
  \fi
}{}
"""


@dataclass(frozen=True)
class Compilation:
    report: str
    returncode: int
    pdf_written: bool
    overfull_hboxes_pt: tuple[float, ...]
    oversized_floats: tuple[float, ...]
    errors: tuple[str, ...]

    def verify(self) -> None:
        assert self.returncode == 0 and self.pdf_written and not self.errors, self.report
        assert not any(width > 5.0 for width in self.overfull_hboxes_pt), self.report
        assert not self.oversized_floats, self.report


def compile_document(
    directory: Path, mode: str, name: str, body: str, tables: dict[str, str] | None = None,
    *, cached: bool = True,
) -> Compilation:
    directory.mkdir(parents=True, exist_ok=True)
    inputs = []
    for filename, tex in (tables or {}).items():
        (directory / filename).write_text(tex, encoding="utf-8")
        inputs.append(rf"\input{{{filename}}}")
    document = "\n".join([
        rf"\documentclass[{MODES[mode]}]{{elsarticle}}", PACKAGES, r"\begin{document}",
        body, *inputs, r"\clearpage", r"\end{document}", "",
    ])
    filename = f"{name}.tex"
    (directory / filename).write_text(document, encoding="utf-8")
    command = [str(TECTONIC), "--keep-logs", "--keep-intermediates", "--untrusted"]
    if cached:
        command.append("--only-cached")
    result = subprocess.run(
        [*command, filename], cwd=directory, text=True, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, timeout=180, check=False,
        env={**os.environ, "TECTONIC_CACHE_DIR": str(PAPER_DIR / "audit/tectonic-cache")},
    )
    log = directory / f"{name}.log"
    raw = log.read_text(encoding="utf-8", errors="replace") if log.is_file() else ""
    widths = tuple(map(float, re.findall(r"Overfull \\hbox \(([0-9.]+)pt too wide", raw)))
    oversized = tuple(map(float, re.findall(r"Float too large for page by ([0-9.]+)pt", raw)))
    errors = tuple(re.findall(r"^(?:!|error:).*$", raw if result.returncode == 0 else result.stdout, re.M))
    pdf_written = (directory / f"{name}.pdf").is_file()
    report = (
        f"\n=== {name} / {MODES[mode]} ===\n"
        f"Exit code: {result.returncode}, PDF: {pdf_written}, errors: {len(errors)}, "
        f"Overfull hboxes > 5 pt: {sum(width > 5 for width in widths)}, "
        f"oversized floats: {len(oversized)}\n"
        f"Inputs: {', '.join(tables or ()) or 'smoke document'}\n"
        f"--- Tectonic output ---\n{result.stdout}--- TeX log ---\n{raw}\n"
    )
    return Compilation(report, result.returncode, pdf_written, widths, oversized, errors)


def verify_publication_layouts() -> None:
    audit = PAPER_DIR / "audit"
    audit.mkdir(parents=True, exist_ok=True)
    version = subprocess.check_output([str(TECTONIC), "--version"], text=True)
    expected = render_tables(load_frozen_sources())
    current = {name: (PAPER_DIR / "tables" / name).read_text(encoding="utf-8") for name in expected}
    if current != expected:
        raise ValueError("Published tables disagree with the frozen inputs. Regenerate the tables first.")
    legacy = {path.name: path.read_bytes().decode("utf-8")
              for path in sorted((GATE3_DIR / "paper_tables").glob("*.tex"))}
    if not legacy:
        raise FileNotFoundError("No frozen Gate 3 LaTeX fragments to verify")

    with TemporaryDirectory(prefix="wp_p1_latex_", dir=audit) as temp:
        root = Path(temp)
        smoke = [
            compile_document(root / mode / "smoke", mode, "smoke", SMOKE_BODY, cached=False)
            for mode in MODES
        ]
        (audit / "wp_p1_elsarticle_smoke.log").write_text(
            version + "".join(run.report for run in smoke), encoding="utf-8"
        )
        for run in smoke:
            run.verify()

        intro = r"\section{Table inclusion}" + "\n" + r"Publication layout verification."
        direct = []
        recovered = []
        required = []
        for mode in MODES:
            required.append(compile_document(root / mode / "main", mode, "main", intro, current, cached=False))
            run = compile_document(root / mode / "direct", mode, "legacy-direct", intro, legacy, cached=False)
            direct.append(run)
            if any(width > 5 for width in run.overfull_hboxes_pt):
                recovered.append(compile_document(
                    root / mode / "full-width", mode, "legacy-full-width", intro + FULL_WIDTH_LEGACY, legacy,
                    cached=False,
                ))
        (audit / "wp_p1_tables_compile.log").write_text(
            version
            + "".join(run.report for run in [*required, *direct, *recovered])
            + "\nLegacy fragments are included byte-for-byte. The full-width check remaps the "
              "table float in the parent document and fits tabulars that exceed the full page width.\n",
            encoding="utf-8",
        )
        for run in direct:
            assert run.returncode == 0 and run.pdf_written and not run.errors, run.report
        for run in [*required, *recovered]:
            run.verify()


if __name__ == "__main__":
    verify_publication_layouts()
