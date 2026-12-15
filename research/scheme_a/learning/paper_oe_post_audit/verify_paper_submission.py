"""Replay the 26 deterministic Ocean Engineering submission gates."""

from __future__ import annotations

import json
import re
import subprocess
import unicodedata
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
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
from .style import (
    HARDWARE, LOCKED, PAPER_DIR, PRIOR, PROPOSED, SEEDS, SOURCES, close, load_frozen_sources,
    require, rmse_interval, rows_for,
)
from .terminology_guard import require_clean, scan_pdf_for_codenames, scan_text_for_codenames
from .verify_latex import MODES, diagnostics, passed

GATE_COUNT = 26
SI_FILE = "tab_si_all.tex"
MAIN_TABLES = tuple(name for name in BUILDERS if name != SI_FILE)
FIGURE_LABELS = ("architecture", "calibration", "heldout", "regimes", "unseen", "switching", "ros2", "hardware")
TABLE_LABELS = ("parameters", "ablation", "heldout", "unseen", "regimes", "ros2", "hardware")
LABELS_WITH_DIGITS = re.compile(r"\b(?:P95|P99)\b")
STRUCTURAL_IDS = re.compile(
    r"\\(?:cite[pt]?|ref|eqref|label)\{[^{}\n]+\}"
    r"|\\input\{\.\./tables/tab(?:[1-7]_[a-z_0-9]+|_si_all)\.tex\}"
    r"|\\paperfigure\{fig[1-8]_[a-z_0-9]+\}\{fig:[a-z_0-9]+\}"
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
    changed = [name for name, digest in recorded.items() if not (root / name).is_file()
               or sha256(root / name) != digest]
    require(not changed, f"Hash mismatch: {changed}")
    return len(recorded)


def clean_periods(source: str) -> bool:
    return ".." not in re.sub(r"\.\./(?:tables|tables_zh|figures)/", "", source)


def check_png(path: Path, dpi: int) -> None:
    with Image.open(path) as image:
        require(image.format == "PNG" and min(image.size) > 0 and "dpi" in image.info
                and all(abs(value - dpi) < .1 for value in image.info["dpi"]), f"Bad PNG or DPI: {path.name}")
        image.verify()


def check_figures(paper: Path, sources: dict) -> dict:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    with TemporaryDirectory(prefix="oe-figure-replay-") as tmp:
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
        caption = re.sub(r"\\ref\{tab:regimes\}", str(TABLE_LABELS.index("regimes") + 1), caption)
        marker = normalize(caption.replace(r"\%", "%").replace(r"\&", "&"))
        if label + marker not in normalized:
            missing.append((label, caption))
    require(not missing, f"Compiled captions missing: {missing}")
    return len(captions)


def check_main_pdf(path: Path, sections: str, tables: dict, bib: str) -> dict:
    text = pdf_text(path)
    figures = FIGURE_CAPTION.findall(sections)
    captions = [caption for name in MAIN_TABLES for caption in CAPTION.findall(tables[name])]
    require(len(figures) == len(FIGURE_LABELS) and len(captions) == len(TABLE_LABELS), "Caption inventory disagrees")
    figure_count = require_captions(text, "Figure", figures)
    table_count = require_captions(text, "Table", captions)
    normalized = normalize(text)
    titles = {m[2]: BIB_TITLE.search(m[0])[1] for m in ENTRY.finditer(bib)}
    absent = [key for key, title in titles.items() if normalize(title) not in normalized]
    require(len(titles) == 50 and not absent, f"Bibliography titles missing from PDF: {absent}")
    details = {"figure_captions": figure_count, "table_captions": table_count, "bibliography_titles": len(titles)}
    if path.stem == "main_twocol":
        pages = text.split("\f")
        hardware_pages = [index for index, page in enumerate(pages, 1) if re.search(r"(?m)^\s*Table 7:", page)]
        reference_pages = [index for index, page in enumerate(pages, 1) if re.search(r"(?m)^\s*References\s*$", page)]
        require(len(hardware_pages) == len(reference_pages) == 1 and hardware_pages[0] < reference_pages[0],
                f"Table 7 must precede the References page: table {hardware_pages}, references {reference_pages}")
        details.update(hardware_table_page=hardware_pages[0], references_start_page=reference_pages[0])
    return details


def check_codenames(paper: Path, checklist: str) -> dict:
    sources = sorted(path for path in paper.rglob("*") if path.is_file() and path.suffix in (".tex", ".bib", ".txt"))
    for path in sources:
        require_clean(read(path), path.name)
    for name, source in templates().items():
        require_clean(source, name)
    require_clean(checklist, "Submission checklist")
    previous = paper / "SUBMISSION_CHECKLIST.md"
    if previous.exists():
        require_clean(read(previous), previous.name)
    pdfs = [*(paper / "manuscript" / f"{name}.pdf" for name in DOCUMENTS),
            *(paper / "figures" / f"{name}.pdf" for name in FIGURE_NAMES)]
    for path in pdfs:
        hits = scan_pdf_for_codenames(path)
        require(not hits, f"Forbidden PDF terminology in {path.name}: {hits}")
    return {"publication_sources": len(sources), "templates": len(TEMPLATE_FILES), "checklist": True,
            "pdfs": len(pdfs), "codename_hits": 0}


def checklist_text(report: dict) -> str:
    lines = ["# Ocean Engineering submission checklist", "",
             f"Mechanical audit **{report['status']}** with {report['checks_passed']}/{GATE_COUNT} gates passed.", ""]
    lines.extend(f"- [{'x' if row['status'] == 'PASS' else ' '}] {row['gate']}. {row['check']}"
                 for row in report["checks"])
    lines.extend(("", "## Author confirmation", "",
                  "- [ ] Confirm author names, order, affiliations, corresponding-author details and CRediT roles.",
                  "- [ ] Confirm funding, competing interests and the AI-assistance disclosure.",
                  "- [ ] Confirm public archive access and release terms for the data and code statement.", ""))
    return "\n".join(lines)


def check_submission(paper: Path, record, render_checklist) -> None:
    directory, audit = paper / "manuscript", paper / "audit"
    data = load_frozen_sources()
    build = json.loads(read(audit / "manuscript_build.json"))
    values = manuscript_values(data)
    rendered = render_manuscript(data, values=values)
    tables = render_tables(data)
    bib, bibliography = render_bibliography()
    keys = {entry["key"] for entry in bibliography["entries"]}

    def ensure(condition, detail):
        require(condition, str(detail))
        return detail

    def schur():
        tails = exact_schur_constants(data)
        exact = list(map(str, tails))
        return ensure(len(tails) == 4 and all(0 <= tail < 1 for tail in tails)
                      and exact == build["schur_constants"], exact)

    def actor():
        snapshots = [data[f"policy_s{arm.rsplit('s', 1)[1]}"] for arm in SEEDS]
        for policy in snapshots:
            layers = policy["actor_layers"]
            widths = [policy["obs_dim"], *(len(layer["bias"]) for layer in layers)]
            require(widths == [56, 128, 128, 4] and policy["action_dim"] == 4, "Actor dimensions differ")
            require(all(np.asarray(layer["weight"]).shape == (width, previous)
                        for previous, width, layer in zip(widths[:-1], widths[1:], layers, strict=True)),
                    "Actor layer shapes differ")
            perm = np.asarray(policy["z2_perm_mat"])
            mask = np.diag(policy["se2_mask"])
            identity = np.eye(policy["obs_dim"])
            require(np.array_equal(perm @ perm, identity) and np.array_equal(perm.T @ perm, identity)
                    and np.array_equal(perm @ mask, mask @ perm)
                    and np.array_equal(perm @ policy["obs_mean"], policy["obs_mean"])
                    and np.array_equal(np.abs(perm) @ policy["obs_var"], policy["obs_var"])
                    and policy["action_parity"] == [-1, -1, -1, 1], "Actor symmetry invariants differ")
        live = build["release_parity_fixture"]["live"]
        require(live["mirrored_pairs"] == REFLECTION_PAIRS and live["reflection_max_abs_diff"] == 0,
                "Executed mirror check disagrees")
        return {"widths": widths, "snapshots": len(snapshots), "mirrored_pairs": live["mirrored_pairs"]}

    def parity():
        cpp = data["stage1a_cpp"]
        recorded = build["release_parity_fixture"]
        binding = parity_bindings()
        require(cpp["build_type"] == "Release" and cpp["test_seams"] == "OFF"
                and cpp["cpp_binary"]["sha256"] == binding["executable_sha256"]
                and all(recorded[key] == value for key, value in binding.items())
                and (recorded["tests_passed"], recorded["failures"]) == (1, 0), "Release fixture or hash mismatch")
        for arm in cpp["arms"].values():
            differences = arm["parity_max_abs_diff"]
            require(differences.keys() == cpp["parity_limits"].keys() and arm["passed"]
                    and all(0 <= diff <= cpp["parity_limits"][key] for key, diff in differences.items()),
                    "Frozen Release parity limits failed")
            require(all(t["iters"] == cpp["timing_iterations"] == 10000 for t in arm["timing_ms"].values()),
                    "Release benchmark count differs")
        live = recorded["live"]
        require(live["fixture_steps"] == cpp["arms"][LOCKED]["fixture_steps"]
                and 0 <= max(live["actor_max_abs_diff"], live["fixture_max_abs_diff"]) <= 1e-14,
                "Live fixture output disagrees")
        return recorded

    def numeric_provenance():
        require(not scan_text_for_codenames("P95 P99"), "Digit allowances contain forbidden names")
        counts = {}
        for name, original in templates().items():
            literal = unexpanded_numbers(original)
            require(not literal, f"Unsourced numeric quantities in {name}: {literal}")
            seen = TOKEN.findall(original)
            expected = TOKEN.sub(lambda match: values[match[1]], original)
            require(expected == read(directory / name), f"Numeric replay differs for {name}")
            counts[name] = len(seen)
        return counts

    def float_layout():
        receipt = json.loads(read(audit / "latex_tables_compile.json"))
        modes = receipt["modes"]
        require(all(tables[name].count(r"\begin{table*}") == 1 for name in MAIN_TABLES)
                and set(modes) == set(MODES), "Main float budgets or layout modes disagree")
        widths = {}
        for name, mode in modes.items():
            require(mode["class_options"] == MODES[name] and mode["passed"] and mode["oversize_floats"] == 0
                    and mode["max_overfull_hbox_pt"] < 5 and mode["float_count"] == 7
                    and mode["supplementary_table_count"] == 16 and set(mode["tables"]) == set(BUILDERS)
                    and all(passed(result) for result in (*mode["tables"].values(), mode["citations"])),
                    f"Table compile receipt failed for {name}")
            widths[name] = mode["max_overfull_hbox_pt"]
        return {"main_floats": len(MAIN_TABLES), "max_overfull_hbox_pt": widths}

    def bibliography_check():
        receipt = json.loads(read(audit / "bibliography_audit.json"))
        smoke = receipt.pop("tectonic_smoke")
        summary = bibliography["summary"]
        require(read(directory / "references.bib") == bib and receipt == bibliography
                and summary == {"verified_entries": 50, "verified_dois": 46, "duplicate_dois": 0,
                                "recent_marine_control_2023_to_2026": 23}
                and passed(smoke) and not smoke["warnings"] and smoke["cited_keys"] == 50,
                "Bibliography or citation smoke receipt differs")
        return summary

    def citations():
        sections = read(directory / "sections.tex")
        groups = re.findall(r"\\cite[pt]?(?:\[[^\]]*\])*\{([^{}]+)\}", sections)
        actual = {key.strip() for group in groups for key in group.split(",")}
        require(actual == keys, f"Uncited keys: {sorted(keys-actual)}. Undefined keys: {sorted(actual-keys)}")
        for stem in ("main_review", "main_twocol"):
            entries = BIBITEM.findall(read(directory / f"{stem}.bbl"))
            require(len(entries) == len(keys) and set(entries) == keys, f"Bibliography keys differ for {stem}")
        return {"cited": len(actual), "uncited": 0, "undefined": 0}

    def cross_references():
        sections = read(directory / "sections.tex")
        labels = set(re.findall(r"\\ref\{([^{}]+)\}", sections))
        figure_calls = re.findall(r"\\paperfigure\{([^{}]+)\}\{fig:([^{}]+)\}", sections)
        table_calls = re.findall(r"\\input\{\.\./tables/([^{}]+)\}", sections)
        require(figure_calls == list(zip(FIGURE_NAMES[1:], FIGURE_LABELS, strict=True))
                and Counter(table_calls) == Counter(MAIN_TABLES)
                and {f"fig:{label}" for label in FIGURE_LABELS} | {f"tab:{label}" for label in TABLE_LABELS} <= labels,
                "Main figure or table references differ")
        require(all(r"\label{tab:" + label + "}" in tables[name]
                    for name, label in zip(MAIN_TABLES, TABLE_LABELS, strict=True)), "Main table labels differ")
        return {"figures": len(figure_calls), "tables": len(table_calls)}

    def inputs():
        require(build["frozen_source_sha256"] == {key: digest for key, (_, digest) in SOURCES.items()},
                "Frozen source hashes differ")
        return {"templates": verify_hashes(TEMPLATES, build["template_sha256"], TEMPLATE_FILES),
                "publication_inputs": verify_hashes(paper, build["input_sha256"], publication_inputs(rendered))}

    def documents():
        compiled = build["builds"]
        require(build["status"] == "PASS" and set(compiled) == set(DOCUMENTS), "Build receipt incomplete")
        verify_hashes(paper, build["output_sha256"], [name for stem in DOCUMENTS for name in document_output_paths(stem)])
        results = {}
        for stem, options in DOCUMENTS.items():
            result = compiled[stem]
            current = diagnostics(read(directory / f"{stem}.log"), read(audit / f"{stem}_compile.log"))
            require(clean_build(result) and result["class_options"] == options
                    and all(result[key] == value for key, value in current.items())
                    and result["pages"] == pdf_pages(directory / f"{stem}.pdf"), f"Compile diagnostics differ for {stem}")
            results[stem] = {key: result[key] for key in ("pages", "max_overfull_hbox_pt", "oversize_floats")}
        return results

    def supplement():
        content = read(directory / "supplement_body.tex")
        captions = CAPTION.findall(content)
        generated = [caption for caption in SI_CAPTION.findall(tables[SI_FILE]) if not caption.endswith("(continued)")]
        require(len(captions) == 3 and len(generated) == 16 and rf"\input{{../tables/{SI_FILE}}}" in content,
                "Supplementary source inventory differs")
        text = pdf_text(directory / "supplementary.pdf")
        aux = read(directory / "supplementary.aux")
        labels = re.findall(r"\\newlabel\{tab:(?:s|si)-[^{}]+\}\{\{([AS]\d+)\}", aux)
        require(labels == [*(f"A{i}" for i in range(1, 4)), *(f"S{i}" for i in range(1, 17))],
                "Supplementary table numbering is not contiguous")
        return {"method_captions": require_captions(text, "Table", captions, "A"),
                "benchmark_captions": require_captions(text, "Table", generated, "S")}

    def previews():
        pages = pdf_pages(directory / "main_twocol.pdf")
        expected = [f"previews/page-{page:02d}.png" for page in range(1, pages + 1)]
        verify_hashes(paper, build["preview_sha256"], expected)
        require(build["preview_dpi"] == PREVIEW_DPI
                and set((paper / "previews").glob("*.png")) == {paper / name for name in expected},
                "Preview inventory differs")
        for name in expected:
            check_png(paper / name, PREVIEW_DPI)
        return {"pages": pages, "dpi": PREVIEW_DPI}

    def reporting():
        sections = read(directory / "sections.tex")
        held, unseen = (data[key] for key in ("wo05b_heldout_v2", "wo05b_unseen_v2"))
        hardware = data["wo06_hw"]
        panels = (held, unseen, *hardware["conditions"].values())
        for panel in panels:
            pair = panel["arms"][PROPOSED]["paired_vs_d12"]
            bounds = pair["ci95_mm"]
            require(panel["bootstrap"]["cluster_field"] == "episode_name"
                    and pair["clusters"] == len(pair["cluster_difference_mm"]) == 12
                    and bounds[0] <= pair["mean_difference_mm"] <= bounds[1], "Invalid paired cluster interval")
        for condition, panel in hardware["conditions"].items():
            progress = data["hardware_progress"]
            replay = rmse_interval(rows_for(progress, PROPOSED, condition=condition),
                                   rows_for(progress, PRIOR, condition=condition), panel["bootstrap"])
            pair = panel["arms"][PROPOSED]["paired_vs_d12"]
            for field in ("mean_difference_mm", "ci95_mm", "improved_clusters"):
                close(replay[field], pair[field], f"Hardware paired bootstrap, {condition}, {field}")
        keys = ("held_ci", "unseen_ci", "hw_asym_ci", "hw_short_ci", "hw_long_ci", "hw_delay_ci", "hw_combined_ci",
                "held_clusters", "hw_clusters", "unseen_run_ok", "unseen_task_p", "unseen_corridor_ok")
        require(all(values[key] in sections and f"@{key}@" in templates()["sections.tex"] for key in keys)
                and all(marker in sections for marker in (
                    "paired route clusters", "speed-normalized commanded thrust-effort proxy",
                    r"\mathrm{N^{2}\,s\,m^{-1}}", r"\int V I\,\mathrm{d}t", "Measured electrical energy",
                    "Run completion", "Task completion", "Corridor completion", r"\ge 95\%", r"\le 0.30\,\mathrm m",
                )), "Statistical, physical or completion reporting is incomplete")
        return {"cluster_count": 12, "hardware_intervals": len(HARDWARE), "completion_tiers": 3,
                "commanded_effort_and_measured_electrical_energy": True}

    def metadata():
        sections = read(directory / "sections.tex")
        statements = sections.split(r"\section*{Author statements}", maxsplit=1)[1]
        require(all(phrase in statements for phrase in (
            "Authorship and author order, affiliations, corresponding-author details and CRediT contributions are pending",
            "Funding and competing-interest declarations are pending author confirmation",
            "Declaration of generative AI and AI-assisted technologies",
            "Generative AI tools assisted with English drafting, technical editing and manuscript assembly. "
            "After using these tools, the authors reviewed and edited the content as needed and take full "
            "responsibility for the publication.",
        )) and not any(re.search(r"\\(?:author|address|affiliation|ead|cortext|fntext)\b", read(path))
                       for path in directory.glob("*.tex")), "Author declarations or metadata are invalid")
        return {"author_metadata": "pending confirmation", "ai_assistance": "disclosed"}

    record("Exact rational Schur certificate", schur)
    record("Actor architecture, reflection symmetry and action parity", actor)
    record("Frozen Release receipt and executed Python–C++ parity fixture", parity)
    record("Rendered prose and wrappers replay without unresolved tokens", lambda: ensure(
        all(read(directory / name) == expected and not TOKEN.search(expected) for name, expected in rendered.items()),
        list(rendered)))
    record("Every numerical quantity in the templates traces to its binding", numeric_provenance)
    record("All eight table fragments replay from frozen evidence", lambda: ensure(
        {path.name for path in (paper / "tables").glob("*.tex")} == set(BUILDERS)
        and all(read(paper / "tables" / name) == body for name, body in tables.items()), list(BUILDERS)))
    record("Main float budgets and both table layout receipts", float_layout)
    record("Nine vector PDFs and 300-DPI PNGs reproduce by SHA-256", lambda: check_figures(paper, data))
    record("Abstract word limit", lambda: ensure(
        validate_frontmatter(read(directory / "frontmatter.tex"), rendered["highlights.txt"])[0]
        == build["abstract_words"], build["abstract_words"]))
    record("Five highlights within 85 characters each", lambda: ensure(
        validate_frontmatter(rendered["frontmatter.tex"], read(directory / "highlights.txt"))[1]
        == build["highlight_lengths"], build["highlight_lengths"]))
    record("Publication TeX and BibTeX have clean punctuation", lambda: ensure(
        all(clean_periods(read(path)) for path in (*paper.rglob("*.tex"), *paper.rglob("*.bib"))), "No repeated periods"))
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
    record("Every live run passes on-disk clone and timing reconciliation", lambda: ensure(
        verify_live_clones(data["stage1b_ros2"]) == build["live_clones"], build["live_clones"]))
    record("Hardware stress runs and causal attribution reconcile", lambda: ensure(
        hardware_reconciliation(data) == build["hardware"], build["hardware"]))
    record("Publication sources, checklist and all extracted PDF text are codename-free", lambda:
           check_codenames(paper, render_checklist()))
    record("Unified stack contract and policy hashes agree across experiments", lambda: ensure(
        verify_unified_stack_consistency(data) == build["unified_stack"], build["unified_stack"]))
    record("Statistical intervals, physical units and all completion tiers are reported", reporting)
    record("Author metadata remains pending and AI assistance is disclosed", metadata)


def verify_paper_submission(paper: Path = PAPER_DIR) -> dict:
    checks = []

    def current_report():
        passed_count = sum(row["status"] == "PASS" for row in checks)
        return {"schema": "ocean-engineering-submission-audit", "status": "PASS" if passed_count == GATE_COUNT else "FAIL",
                "checks_total": GATE_COUNT, "checks_passed": passed_count,
                "checks_failed": sum(row["status"] == "FAIL" for row in checks), "checks": checks}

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
            print(f"{check['gate']}. {check['check']} — {check['detail']}")
    raise SystemExit(result["status"] != "PASS")
