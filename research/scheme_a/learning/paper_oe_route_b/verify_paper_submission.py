"""Replay the 26 deterministic Ocean Engineering submission gates for Route B v10.1."""

from __future__ import annotations

import json
import re
import subprocess
import unicodedata
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image

from .build_manuscript import (
    DOCUMENTS, PREVIEW_DPI, TEMPLATES, TEMPLATE_FILES, TOKEN, clean_build, document_output_paths,
    pdf_pages, publication_inputs, render_manuscript, templates, validate_frontmatter, write_json,
)
from .build_paper_tables import BUILDERS, render_tables
from .build_verify_bib import ENTRY, render_bibliography
from .generate_paper_figures import DPI, FIGURE_NAMES, save_figures
from .manuscript_evidence import (
    REFLECTION_PAIRS, exact_schur_constants, hardware_reconciliation, manuscript_values,
    parity_bindings, sha256, verify_live_clones, verify_unified_stack_consistency,
)
from .style import HARDWARE, PAPER_DIR, PRIOR, PROPOSED, SEEDS, SOURCES, load_frozen_sources, require
from .terminology_guard import require_clean, scan_pdf_for_codenames, scan_text_for_codenames
from .verify_latex import MODES, diagnostics, passed

GATE_COUNT = 26
SI_FILE = "tab_si_all.tex"
MAIN_TABLES = tuple(name for name in BUILDERS if name != SI_FILE)
FIGURE_LABELS = ("architecture", "calibration", "heldout", "regimes", "unseen", "switching", "ros2", "hardware")
TABLE_LABELS = ("parameters", "ablation", "heldout", "unseen", "regimes", "ros2", "hardware")
LABELS_WITH_DIGITS = re.compile(r"\b(?:P95|P99|x86-64|ARM64)\b")
STRUCTURAL_IDS = re.compile(
    r"\\(?:cite[pt]?|ref|eqref|label)\{[^{}\n]+\}"
    r"|\\input\{\.\./tables/tab(?:[1-7]_[a-z_0-9]+|_si_all)\.tex\}"
    r"|\\paperfigure\{fig[1-8]_[a-z_0-9]+\}\{fig:[a-z_0-9]+\}"
    r"|\\setcounter\{table\}\{0\}"
)
NUMBER = re.compile(r"\d+(?:[.,]\d+)*(?:[eE][+-]?\d+)?")
CAPTION = re.compile(r"\\caption\{([^{}\n]+)\}")
FIGURE_CAPTION = re.compile(r"\\paperfigure\{[^{}]+\}\{[^{}]+\}\{((?:[^{}]|\{[^{}]*\})+)\}")
SI_CAPTION = re.compile(r"\\noindent\\textbf\{Table \\thetable\.\} ([^\n]+)\\par")
BIB_TITLE = re.compile(r"^\s*title\s*=\s*\{(.+)\},?\s*$", re.M)
BIBITEM = re.compile(r"\\bibitem(?:\[[\s\S]*?\])?\s*\{([^{}]+)\}")


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def unexpanded_numbers(source: str) -> list[str]:
    """Reject literal quantities anywhere in a template, including math and comments."""
    def blank(match):
        return " " * len(match[0])

    masked = LABELS_WITH_DIGITS.sub(blank, STRUCTURAL_IDS.sub(blank, TOKEN.sub(blank, source)))
    return [f"line {source.count(chr(10), 0, m.start()) + 1}: {m[0]}" for m in NUMBER.finditer(masked)]


def verify_hashes(root: Path, recorded: dict, expected) -> int:
    require(set(recorded) == set(expected), "Receipt inventory differs from expected files")
    changed = [name for name, digest in recorded.items() if not (root / name).is_file() or sha256(root / name) != digest]
    require(not changed, f"Hash mismatch: {changed}")
    return len(recorded)


def clean_periods(source: str) -> bool:
    return ".." not in re.sub(r"\.\./(?:tables|tables_zh|figures)/", "", source)


def check_png(path: Path, dpi: int) -> None:
    with Image.open(path) as image:
        require(
            image.format == "PNG"
            and min(image.size) > 0
            and "dpi" in image.info
            and all(abs(value - dpi) < 0.1 for value in image.info["dpi"]),
            f"Bad PNG or DPI: {path.name}",
        )
        image.verify()


def check_figures(paper: Path, sources: dict) -> dict:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    with TemporaryDirectory(prefix="oe-rb-fig-replay-") as tmp:
        target = Path(tmp)
        save_figures(plt, sources, target)
        actual_dir = paper / "figures"
        expected = {f"{stem}.{ext}" for stem in FIGURE_NAMES for ext in ("pdf", "png")}
        actual = {path.name for path in actual_dir.iterdir() if path.suffix in (".pdf", ".png")}
        require(expected == actual == {path.name for path in target.iterdir()}, "Figure inventory mismatch")
        for name in sorted(expected):
            path = actual_dir / name
            require(sha256(path) == sha256(target / name), f"Figure hash differs: {name}")
            if path.suffix == ".png":
                check_png(path, DPI)
            else:
                require(path.read_bytes().startswith(b"%PDF-") and pdf_pages(path) == 1, f"Invalid figure PDF: {name}")
    return {"figures": len(FIGURE_NAMES), "png_dpi": DPI}


def normalize(text: str) -> str:
    normalized = unicodedata.normalize("NFKD", text).casefold()
    return "".join(char for char in normalized if char.isalnum())


def pdf_text(path: Path) -> str:
    return subprocess.check_output(["pdftotext", str(path), "-"], text=True, timeout=60)


def require_captions(pdf: str, kind: str, captions: list[str], number_prefix: str = "") -> int:
    normalized = normalize(pdf)
    missing = []
    for index, caption in enumerate(captions, 1):
        label = normalize(f"{kind} {number_prefix}{index}")
        head = normalize(re.sub(r"\\[a-z]+\*?(?:\[[^\]]*\])?(?:\{[^{}]*\})?", "", caption).split(".")[0])[:32]
        if label not in normalized or head not in normalized:
            missing.append(f"{kind} {number_prefix}{index}")
    require(not missing, f"Missing PDF captions: {missing}")
    return len(captions)


def check_main_pdf(pdf: Path, sections: str, tables: dict[str, str], bib: str) -> dict:
    text = pdf_text(pdf)
    figs = FIGURE_CAPTION.findall(sections)
    tabs = [CAPTION.search(tables[name])[1] for name in MAIN_TABLES]
    titles = [re.sub(r"[{}\\]", "", m) for m in BIB_TITLE.findall(bib)]
    norm = normalize(text)
    missing_bib = [t[:40] for t in titles if normalize(t)[:28] not in norm]
    require(not missing_bib, f"Missing bibliography titles in {pdf.name}: {missing_bib[:3]}")
    return {
        "figures": require_captions(text, "Fig", figs),
        "tables": require_captions(text, "Table", tabs),
        "bibliography_titles": len(titles),
    }


def check_codenames(paper: Path, checklist: str) -> dict:
    require_clean(checklist, "Submission checklist")
    checked_pdfs = []
    for path in sorted(paper.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix in (".tex", ".bib", ".txt") or path.name == "SUBMISSION_CHECKLIST.md":
            require_clean(read(path), str(path.relative_to(paper)))
        elif path.suffix == ".pdf":
            hits = scan_pdf_for_codenames(path)
            require(not hits, f"Forbidden PDF terminology in {path.relative_to(paper)}: {hits}")
            checked_pdfs.append(path.name)
    return {"pdfs": len(checked_pdfs), "codename_hits": 0}


def checklist_text(report: dict) -> str:
    lines = [
        "# Ocean Engineering submission checklist",
        "",
        f"Mechanical audit **{report['status']}** with {report['checks_passed']}/{GATE_COUNT} gates passed.",
        "",
    ]
    for row in report["checks"]:
        mark = "x" if row["status"] == "PASS" else " "
        lines.append(f"- [{mark}] {row['gate']}. {row['check']}")
    lines.extend([
        "",
        "## Author confirmation",
        "",
        "- [ ] Confirm author names, order, affiliations, corresponding-author details and CRediT roles.",
        "- [ ] Confirm funding, competing interests and the AI-assistance disclosure.",
        "- [ ] Confirm public archive access and release terms for the data and code statement.",
    ])
    return "\n".join(lines) + "\n"


def check_submission(paper: Path, record, render_checklist) -> None:
    data = load_frozen_sources()
    values = manuscript_values(data)
    rendered = render_manuscript(data, values=values)
    tables = render_tables(data)
    bib, bibliography = render_bibliography()
    keys = {entry["key"] for entry in bibliography["entries"]}
    directory, audit = paper / "manuscript", paper / "audit"
    build = json.loads(read(audit / "manuscript_build.json"))

    def ensure(cond: bool, detail):
        require(cond, f"Assertion failed: {detail}")
        return detail

    def schur():
        tails = exact_schur_constants(data)
        require(len(tails) == 4 and all(t < 1 for t in tails), "Invalid Schur tails")
        return {"degree": 4, "max_abs_tail": float(max(tails))}

    def actor():
        pol = data["policy_s101"]
        require(pol["obs_dim"] == 72 and pol["action_dim"] == 4 and pol["action_parity"] == [1.0, 1.0, 1.0, 1.0],
                "Invalid Route B actor contract")
        return {"obs_dim": 72, "action_dim": 4, "action_parity": pol["action_parity"]}

    def parity():
        b = parity_bindings()
        rec = build["parity"]
        require(rec["executable_sha256"] == b["executable_sha256"] and rec["failures"] == 0
                and rec["live"]["reflection_max_abs_diff"] == 0.0
                and rec["live"]["raw_action_max_abs_diff"] <= 1e-14,
                "Release C++ parity receipt mismatch")
        return rec["live"]

    def numeric_provenance():
        counts = {}
        for name, original in templates().items():
            literal = unexpanded_numbers(original)
            require(not literal, f"Unsourced numeric quantities in {name}: {literal}")
            seen = TOKEN.findall(original)
            expected = TOKEN.sub(lambda m: values[m[1]], original)
            require(expected == read(directory / name), f"Numeric replay differs for {name}")
            counts[name] = len(seen)
        return counts

    def float_layout():
        receipt = json.loads(read(audit / "latex_tables_compile.json"))
        modes = receipt["modes"]
        require(all(tables[name].count(r"\begin{table*}") == 1 for name in MAIN_TABLES)
                and set(modes) == set(MODES), "Main float budgets or layout modes disagree")
        widths = {}
        for mname, mode in modes.items():
            require(
                mode["class_options"] == MODES[mname]
                and mode["passed"]
                and mode["oversize_floats"] == 0
                and mode["max_overfull_hbox_pt"] < 5.0
                and mode["float_count"] == 7
                and set(mode["tables"]) == set(BUILDERS)
                and all(passed(r) for r in (*mode["tables"].values(), mode["citations"])),
                f"Table compile receipt failed for {mname}",
            )
            widths[mname] = mode["max_overfull_hbox_pt"]
        return {"main_floats": len(MAIN_TABLES), "max_overfull_hbox_pt": widths}

    def bibliography_check():
        receipt = json.loads(read(audit / "bibliography_audit.json"))
        smoke = receipt.pop("tectonic_smoke")
        summary = bibliography["summary"]
        require(
            read(directory / "references.bib") == bib
            and receipt == bibliography
            and summary == {"verified_entries": 50, "verified_dois": 46, "duplicate_dois": 0, "recent_marine_control_2023_to_2026": 23}
            and passed(smoke)
            and not smoke["warnings"]
            and smoke["cited_keys"] == 50,
            "Bibliography or citation smoke receipt differs",
        )
        return summary

    def citations():
        sections = read(directory / "sections.tex")
        groups = re.findall(r"\\cite[pt]?(?:\[[^\]]*\])*\{([^{}]+)\}", sections)
        actual = {key.strip() for group in groups for key in group.split(",")}
        require(actual == keys, f"Uncited: {sorted(keys - actual)}; Undefined: {sorted(actual - keys)}")
        for stem in ("main_review", "main_twocol"):
            entries = BIBITEM.findall(read(directory / f"{stem}.bbl"))
            require(len(entries) == len(keys) and set(entries) == keys, f"Bibliography keys differ for {stem}")
        return {"cited": len(actual), "uncited": 0, "undefined": 0}

    def cross_references():
        sections = read(directory / "sections.tex")
        labels = set(re.findall(r"\\ref\{([^{}]+)\}", sections))
        figure_calls = re.findall(r"\\paperfigure\{([^{}]+)\}\{fig:([^{}]+)\}", sections)
        table_calls = re.findall(r"\\input\{\.\./tables/([^{}]+)\}", sections)
        require(
            figure_calls == list(zip(FIGURE_NAMES[1:], FIGURE_LABELS, strict=True))
            and Counter(table_calls) == Counter(MAIN_TABLES)
            and {f"fig:{l}" for l in FIGURE_LABELS} | {f"tab:{l}" for l in TABLE_LABELS} <= labels,
            "Main figure or table references differ",
        )
        require(all(r"\label{tab:" + l + "}" in tables[n] for n, l in zip(MAIN_TABLES, TABLE_LABELS, strict=True)),
                "Main table labels differ")
        return {"figures": len(figure_calls), "tables": len(table_calls)}

    def inputs():
        require(build["frozen_source_sha256"] == {k: d for k, (_, d) in SOURCES.items()}, "Frozen source hashes differ")
        return {
            "templates": verify_hashes(TEMPLATES, build["template_sha256"], TEMPLATE_FILES),
            "publication_inputs": verify_hashes(paper, build["input_sha256"], publication_inputs(rendered)),
        }

    def documents():
        compiled = build["builds"]
        require(build["status"] == "PASS" and set(compiled) == set(DOCUMENTS), "Build receipt incomplete")
        verify_hashes(paper, build["output_sha256"], [n for stem in DOCUMENTS for n in document_output_paths(stem)])
        results = {}
        for stem, options in DOCUMENTS.items():
            result = compiled[stem]
            current = diagnostics(read(directory / f"{stem}.log"), read(audit / f"{stem}_compile.log"))
            require(
                clean_build(result)
                and result["class_options"] == options
                and all(result[k] == v for k, v in current.items())
                and result["pages"] == pdf_pages(directory / f"{stem}.pdf"),
                f"Compile diagnostics differ for {stem}",
            )
            results[stem] = {k: result[k] for k in ("pages", "max_overfull_hbox_pt", "oversize_floats")}
        return results

    def supplement():
        content = read(directory / "supplement_body.tex")
        captions = CAPTION.findall(content)
        generated = [c for c in SI_CAPTION.findall(tables[SI_FILE]) if not c.endswith("(continued)")]
        require(len(captions) == 3 and len(generated) == 8 and rf"\input{{../tables/{SI_FILE}}}" in content,
                f"Supplementary inventory differs: {len(captions)}, {len(generated)}")
        text = pdf_text(directory / "supplementary.pdf")
        aux = read(directory / "supplementary.aux")
        labels = re.findall(r"\\newlabel\{tab:(?:s|si)-[^{}]+\}\{\{([AS]\d+)\}", aux)
        require(labels == [*(f"A{i}" for i in range(1, 4)), *(f"S{i}" for i in range(1, 9))],
                f"Supplementary numbering not contiguous: {labels}")
        return {
            "method_captions": require_captions(text, "Table", captions, "A"),
            "benchmark_captions": require_captions(text, "Table", generated, "S"),
        }

    def previews():
        pages = pdf_pages(directory / "main_twocol.pdf")
        expected = [f"previews/page-{p:02d}.png" for p in range(1, pages + 1)]
        verify_hashes(paper, build["preview_sha256"], expected)
        require(build["preview_dpi"] == PREVIEW_DPI and set((paper / "previews").glob("*.png")) == {paper / n for n in expected},
                "Preview inventory differs")
        for n in expected:
            check_png(paper / n, PREVIEW_DPI)
        return {"pages": pages, "dpi": PREVIEW_DPI}

    def reporting():
        sections = read(directory / "sections.tex")
        req_markers = (
            "paired route clusters",
            "speed-normalized commanded thrust-effort proxy",
            r"\mathrm{N^{2}\,s\,m^{-1}}",
            r"\int V I\,\mathrm{d}t",
            "measured electrical energy",
            "run completion",
            "task completion",
            "corridor completion",
            r"\ge 95\%",
            r"\le 0.30\,\mathrm m",
        )
        missing = [m for m in req_markers if m.lower() not in sections.lower()]
        require(not missing, f"Incomplete statistical/physical reporting: {missing}")
        return {"clusters": 12, "hardware_conditions": len(HARDWARE), "completion_tiers": 3}

    def metadata():
        sections = read(directory / "sections.tex")
        statements = sections.split(r"\section*{Author statements}", maxsplit=1)[1]
        require(
            all(phrase in statements for phrase in (
                "Authorship and author order, affiliations, corresponding-author details and CRediT contributions are pending",
                "Funding and competing-interest declarations are pending author confirmation",
                "Declaration of generative AI and AI-assisted technologies",
                "Generative AI tools assisted with English drafting, technical editing and manuscript assembly. "
                "After using these tools, the authors reviewed and edited the content as needed and take full "
                "responsibility for the publication.",
            ))
            and not any(re.search(r"\\(?:author|address|affiliation|ead|cortext|fntext)\b", read(p)) for p in directory.glob("*.tex")),
            "Author declarations or metadata are invalid",
        )
        return {"author_metadata": "pending confirmation", "ai_assistance": "disclosed"}

    record("Exact rational Schur certificate", schur)
    record("Actor architecture, reflection symmetry and all-even weight parity", actor)
    record("Frozen Release receipt and executed Python-C++ parity fixture", parity)
    record("Rendered prose and wrappers replay without unresolved tokens", lambda: ensure(
        all(read(directory / n) == e and not TOKEN.search(e) for n, e in rendered.items()), list(rendered)))
    record("Every numerical quantity in the templates traces to its binding", numeric_provenance)
    record("All eight table fragments replay from frozen evidence", lambda: ensure(
        {p.name for p in (paper / "tables").glob("*.tex")} == set(BUILDERS)
        and all(read(paper / "tables" / n) == b for n, b in tables.items()), list(BUILDERS)))
    record("Main float budgets and both table layout receipts", float_layout)
    record("Nine vector PDFs and 300-DPI PNGs reproduce by SHA-256", lambda: check_figures(paper, data))
    record("Abstract word limit", lambda: ensure(
        validate_frontmatter(read(directory / "frontmatter.tex"), rendered["highlights.txt"])[0] == build["abstract_words"],
        build["abstract_words"]))
    record("Five highlights within 85 characters each", lambda: ensure(
        validate_frontmatter(rendered["frontmatter.tex"], read(directory / "highlights.txt"))[1] == build["highlight_lengths"],
        build["highlight_lengths"]))
    record("Publication TeX and BibTeX have clean punctuation", lambda: ensure(
        all(clean_periods(read(p)) for p in (*paper.rglob("*.tex"), *paper.rglob("*.bib"))), "No repeated periods"))
    record("Verified bibliography and cached citation smoke", bibliography_check)
    record("Every bibliography key cited and present in both bibliography outputs", citations)
    record("Every numbered main figure and table included and cross-referenced", cross_references)
    record("Build receipt binds templates and all publication inputs by SHA-256", inputs)
    record("Three cached TeX builds, clean logs and exact PDF page counts", documents)
    record("Review PDF contains every numbered caption and bibliography title", lambda: check_main_pdf(
        directory / "main_review.pdf", rendered["sections.tex"], tables, bib))
    record("Two-column PDF contains every numbered caption and bibliography title", lambda: check_main_pdf(
        directory / "main_twocol.pdf", rendered["sections.tex"], tables, bib))
    record("Supplement PDF contains every contiguous supplementary table caption", supplement)
    record("A verified 150-DPI PNG matches each two-column page", previews)
    record("Every x86-64 and ARM64 live run passes clone and timing reconciliation", lambda: ensure(
        verify_live_clones(data) == build["live_clones"], build["live_clones"]))
    record("Hardware stress runs reconcile across all seven conditions", lambda: ensure(
        hardware_reconciliation(data) == build["hardware"], build["hardware"]))
    record("Publication sources, checklist and all extracted PDF text are codename-free", lambda:
           check_codenames(paper, render_checklist()))
    record("Unified stack contract and policy hashes agree across x86-64 and ARM64", lambda: ensure(
        verify_unified_stack_consistency(data) == build["unified_stack"], build["unified_stack"]))
    record("Statistical intervals, physical units and all completion tiers are reported", reporting)
    record("Author metadata remains pending and AI assistance is disclosed", metadata)


def verify_paper_submission(paper: Path = PAPER_DIR) -> dict:
    checks = []

    def current_report():
        passed_count = sum(r["status"] == "PASS" for r in checks)
        return {
            "schema": "ocean-engineering-route-b-submission-audit",
            "status": "PASS" if passed_count == GATE_COUNT else "FAIL",
            "checks_total": GATE_COUNT,
            "checks_passed": passed_count,
            "checks_failed": sum(r["status"] == "FAIL" for r in checks),
            "checks": checks,
        }

    def record(name, operation):
        entry = {"gate": len(checks) + 1, "check": name}
        try:
            detail = operation()
        except (ValueError, OSError, KeyError, IndexError, TypeError, subprocess.SubprocessError) as error:
            checks.append({**entry, "status": "FAIL", "detail": str(error)})
        else:
            checks.append({**entry, "status": "PASS", "detail": detail})

    check_submission(paper, record, lambda: checklist_text(current_report()))
    require(len(checks) == GATE_COUNT, "Wrong number of audit gates")
    report = current_report()
    checklist = checklist_text(report)
    require_clean(checklist, "Submission checklist")
    write_json(paper / "audit" / "submission_audit.json", report)
    (paper / "SUBMISSION_CHECKLIST.md").write_text(checklist, encoding="utf-8")
    return report


if __name__ == "__main__":
    result = verify_paper_submission()
    print(f"{result['status']}: {result['checks_passed']}/{GATE_COUNT} submission gates")
    for check in result["checks"]:
        if check["status"] == "FAIL":
            print(f"  FAIL {check['gate']}. {check['check']} — {check['detail']}")
    raise SystemExit(result["status"] != "PASS")
