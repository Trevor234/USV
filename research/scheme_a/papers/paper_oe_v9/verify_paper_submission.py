"""Audit the WP-D4b submission against the frozen evidence and compiled artifacts."""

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
    DOCUMENTS, PREVIEW_DPI, TEMPLATE_FILES, TOKEN, abstract_words, highlight_lengths, pdf_pages,
    publication_inputs, render_manuscript, templates, write_json,
)
from .build_paper_tables import MAIN_FILES, render_tables
from .build_verify_bib import ENTRY, render_bibliography
from .generate_paper_figures import FIGURE_NAMES, generate_figures
from .manuscript_evidence import (
    exact_schur_constants, manuscript_values, parity_bindings, sha256, verify_live_clones,
)
from .style import DPI, PAPER_DIR, actor_widths, load_frozen_sources, require
from .verify_latex import MODES, diagnostics, passed

FIGURE_LABELS = ("architecture", "leverage", "heldout", "regimes", "switch", "guidance", "ros2")
TABLE_LABELS = {"parameters", "calibration", "heldout", "regime", "ros2"}
FLOAT_LIMITS = dict(zip(MAIN_FILES[:-1], (1, 1, 2, 2, 2), strict=True))
NUMBER = re.compile(r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][+-]?\d+)?")
TEX_IDS = re.compile(r"\\(?:cite[tp]?|ref|label|input|paperfigure)\{[^{}\n]*\}"
                     r"(?:\{fig:[^{}\n]*\})?")
LABELS_WITH_DIGITS = re.compile(
    r"(?<![\w-])(?:c02|D12|WP-D[01]|v8|Suite E[12]|ROS[ ~]2|P99)(?![\w-])"
)
MATH = re.compile(r"\\\([\s\S]*?\\\)|\\\[[\s\S]*?\\\]|"
                  r"\\begin\{(align\*?|equation\*?)\}[\s\S]*?\\end\{\1\}")
BIBITEM = re.compile(r"\\bibitem(?:\[[\s\S]*?\])?\s*\{([^{}]+)\}")
CAPTION = re.compile(r"\\caption\{([^}\n]*)")
BIB_TITLE = re.compile(r"^\s*title\s*=\s*\{(.+)\},?\s*$", re.M)


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def load(path: Path) -> dict:
    return json.loads(read(path))


def unexpanded_numbers(source: str) -> list[str]:
    """Find naked quantities in template literals, including numbers inside equations."""
    chunks = [*TOKEN.finditer(source), *TEX_IDS.finditer(source), *LABELS_WITH_DIGITS.finditer(source)]
    math = list(MATH.finditer(source))
    invalid = []
    for token in NUMBER.finditer(source):
        if any(chunk.start() <= token.start() and token.end() <= chunk.end() for chunk in chunks):
            continue
        context = next((span.group() for span in math if span.start() <= token.start() < span.end()), None)
        if token[0] in {"0", "1", "2"} and context:
            expression = re.sub(r"\\[a-zA-Z]+|[{}\s\\()[\].,+\-]", "", context)
            if re.search(r"[a-zA-Z=<>^_]", expression) or context == r"\([-1,1]\)":
                continue
        line = source.count("\n", 0, token.start()) + 1
        invalid.append(f"line {line}: {token[0]}")
    return invalid


def numeric_provenance(original: dict, rendered: dict, values: dict) -> dict:
    counts = {}
    for name, template in original.items():
        unsupported = unexpanded_numbers(template)
        require(not unsupported, f"Unsourced numeric tokens in {name}: {unsupported}")
        expected = TOKEN.sub(lambda m: values[m[1]], template)
        require(expected == rendered[name], f"Numeric provenance fails template replay for {name}")
        sourced = sum(len(NUMBER.findall(values[m[1]])) for m in TOKEN.finditer(template))
        structural = len(NUMBER.findall(TOKEN.sub("", template)))
        require(len(NUMBER.findall(rendered[name])) == sourced + structural,
                f"Numeric token crosses a template boundary in {name}")
        counts[name] = {"substituted": sourced, "structural_or_identifier": structural}
    return counts


def clean_periods(text: str) -> bool:
    text = text.replace("../tables/", "tables/").replace("../figures/", "figures/")
    return re.search(r"(?<!\.)\.\.(?!\.)", text) is None


def cited_keys(sections: str) -> set[str]:
    commands = re.findall(r"\\cite[tp]?(?:\[[^\]]*\])*\{([^{}]+)\}", sections)
    return {key.strip() for group in commands for key in group.split(",")}


def verify_hashes(root: Path, recorded: dict, expected_paths) -> int:
    require(set(recorded) == set(expected_paths), "Receipt inventories disagree")
    mismatches = [name for name, digest in recorded.items() if not (root / name).is_file()
                  or sha256(root / name) != digest]
    require(not mismatches, f"Receipt hash mismatches: {mismatches}")
    return len(recorded)


def check_png(path: Path, dpi: int) -> None:
    with Image.open(path) as image:
        require(image.format == "PNG" and min(image.size) > 0 and "dpi" in image.info
                and all(abs(value - dpi) < 0.1 for value in image.info["dpi"]), f"Bad PNG or DPI: {path.name}")
        image.verify()


def check_figures(paper: Path) -> dict:
    with TemporaryDirectory(prefix="figure-replay-", dir=paper / "audit") as temp:
        reproduced = generate_figures(Path(temp))
        for path in reproduced:
            actual = paper / "figures" / path.name
            require(sha256(path) == sha256(actual), f"Figure does not reproduce from frozen evidence: {path.name}")
            if path.suffix == ".png":
                check_png(actual, DPI)
            else:
                require(actual.read_bytes().startswith(b"%PDF-"), f"Malformed vector figure: {path.name}")
    return {"figures": len(FIGURE_NAMES), "png_dpi": DPI}


def normalize(text: str) -> str:
    normal = unicodedata.normalize("NFKD", text).casefold()
    return "".join(char for char in normal if char.isalnum())


def pdf_text(path: Path) -> str:
    return subprocess.check_output(["pdftotext", str(path), "-"], text=True, timeout=30)


def assert_captions(text: str, captions) -> int:
    normalized = normalize(text)
    markers = Counter(normalize(re.split(r"\\|\$", caption, maxsplit=1)[0]) for caption in captions)
    missing = [marker for marker, count in markers.items() if normalized.count(marker) < count]
    require(not missing, f"Compiled caption text is missing: {missing}")
    return sum(markers.values())


def verify_main_pdf(directory: Path, stem: str, sections: str, tables: dict, bib: str) -> dict:
    text = pdf_text(directory / f"{stem}.pdf")
    captions = re.findall(r"\\paperfigure\{[^{}]+\}\{[^{}]+\}\{([^{}]+)\}", sections)
    require(len(captions) == len(FIGURE_LABELS), "Numbered figure inventory disagrees")
    captions += ["Graphical abstract", *(caption for name in MAIN_FILES[:-1] for caption in CAPTION.findall(tables[name]))]
    n_captions = assert_captions(text, captions)
    normalized = normalize(text)
    titles = {match[2]: BIB_TITLE.search(match[0])[1] for match in ENTRY.finditer(bib)}
    absent = [key for key, title in titles.items() if normalize(title.replace(r"\&", "&")) not in normalized]
    require(not absent, f"Bibliography titles missing from {stem}.pdf: {absent}")
    return {"captions": n_captions, "bibliography_titles": len(titles)}


def check_submission(paper: Path, record) -> None:
    manuscript = paper / "manuscript"
    audit = paper / "audit"
    sources = load_frozen_sources()
    build = load(audit / "manuscript_build.json")
    values = manuscript_values(sources)
    rendered = render_manuscript(sources, values=values)
    expected_tables = render_tables(sources)
    bib, expected_bib = render_bibliography()
    source_keys = {entry["key"] for entry in expected_bib["entries"]}

    def ensure(condition, detail):
        require(condition, str(detail))
        return detail

    def schur():
        tails = exact_schur_constants(sources)
        return ensure(len(tails) == 4 and all(0 <= tail < 1 for tail in tails)
                      and build["schur_constants"] == list(map(str, tails)), list(map(str, tails)))

    record("Exact rational Schur certificate", schur)

    def verify_policy():
        policy, cpp = sources["policy_s42"], sources["d1b"]
        widths = actor_widths(policy)
        shapes_ok = all(len(layer["weight"]) == width and all(len(row) == previous for row in layer["weight"])
                        for previous, width, layer in zip(widths[:-1], widths[1:], policy["actor_layers"], strict=True))
        reflection = np.asarray(policy["z2_perm_mat"])
        identity = np.eye(policy["obs_dim"])
        mask = np.diag(policy["se2_mask"])
        symmetric = (np.array_equal(reflection @ reflection, identity)
                     and np.array_equal(reflection.T @ reflection, identity)
                     and np.array_equal(reflection @ mask, mask @ reflection)
                     and np.array_equal(reflection @ policy["obs_mean"], policy["obs_mean"])
                     and np.array_equal(np.abs(reflection) @ policy["obs_var"], policy["obs_var"]))
        return ensure(symmetric and widths == (56, 128, 128, 4) and widths[-1] == policy["action_dim"] and shapes_ok
                      and policy["action_parity"] == [-1, -1, -1, 1]
                      and cpp["mode"] == policy["action_mapping"]["mode"], list(widths))

    record("Locked actor architecture and action signature", verify_policy)

    def verify_parity():
        parity = sources["d1b"]
        differences = parity["parity_max_abs_diff"]
        require(parity["build_type"] == "Release" and parity["test_seams"] == "OFF"
                and differences["prog_idx_mismatches"] == differences["cpp_z2_equivariance"] == 0
                and all(0 <= diff <= 1e-12 for diff in differences.values()), "Frozen C++ parity receipt failed")
        require(build["release_parity_fixture"] == {**parity_bindings(), "tests_passed": 1, "failures": 0},
                "Executed C++ parity fixture does not match the build receipt")
        return differences

    record("Frozen Release receipt and executed Python–C++ fixture", verify_parity)
    record("Rendered prose and TeX wrappers recreate exactly without template tokens", lambda: ensure(
        all(read(manuscript / name) == expected and TOKEN.search(expected) is None for name, expected in rendered.items()),
        list(rendered)))
    record("Prose numeric tokens trace to frozen values or structural notation", lambda: numeric_provenance(
        templates(), {name: read(manuscript / name) for name in TEMPLATE_FILES}, values))
    record("All six table fragments recreate exactly from evidence", lambda: ensure(
        set(path.name for path in (paper / "tables").glob("*.tex")) == set(MAIN_FILES)
        and all(read(paper / "tables" / name) == expected for name, expected in expected_tables.items()),
        list(MAIN_FILES)))

    def verify_float_budgets():
        layouts = load(audit / "latex_tables_compile.json")["modes"]
        return ensure(
            all(expected_tables[name].count(r"\begin{table*}") == budget for name, budget in FLOAT_LIMITS.items())
            and set(layouts) == set(MODES)
            and all(mode["class_options"] == MODES[name] and mode["passed"] and mode["oversize_floats"] == 0
                    and mode["max_overfull_hbox_pt"] < 5 and set(mode["tables"]) == set(MAIN_FILES)
                    and all(passed(run) for run in (*mode["tables"].values(), mode["citations"]))
                    for name, mode in layouts.items()), FLOAT_LIMITS)

    record("Main float budgets and both table layout receipts", verify_float_budgets)
    record("All eight vector and 300-dpi raster figures reproduce", lambda: check_figures(paper))
    record("Abstract word limit", lambda: ensure(
        0 < abstract_words(read(manuscript / "frontmatter.tex")) == build["abstract_words"] <= 200,
        build["abstract_words"]))
    record("Five highlights within 85 characters each", lambda: ensure(
        highlight_lengths(read(manuscript / "highlights.txt")) == build["highlight_lengths"]
        and max(build["highlight_lengths"]) <= 85, build["highlight_lengths"]))
    record("No repeated periods in publication TeX or BibTeX", lambda: ensure(
        all(clean_periods(read(path)) for path in (*manuscript.glob("*.tex"), *manuscript.glob("*.bib"),
                                                  *(paper / "tables").glob("*.tex"))), "TeX and BibTeX scanned"))

    def verify_bib():
        bibliography = load(audit / "bibliography_audit.json")
        smoke = bibliography.pop("tectonic_smoke")
        summary = expected_bib["summary"]
        return ensure(read(manuscript / "references.bib") == bib and bibliography == expected_bib
                      and summary == {"verified_entries": 50, "verified_dois": 46, "duplicate_dois": 0,
                                      "recent_marine_control_2023_to_2026": 23}
                      and passed(smoke) and smoke["cited_keys"] == len(source_keys), summary)

    record("Verified bibliography and cached citation smoke", verify_bib)

    def verify_citations():
        keys = cited_keys(read(manuscript / "sections.tex"))
        for stem in ("main_review", "main_twocol"):
            rendered_keys = BIBITEM.findall(read(manuscript / f"{stem}.bbl"))
            require(len(rendered_keys) == len(source_keys) and set(rendered_keys) == source_keys,
                    f"Citation inventory disagrees in {stem}.bbl")
        return ensure(keys == source_keys, {"uncited": sorted(source_keys - keys), "undefined": sorted(keys - source_keys),
                                            "keys": len(keys)})

    record("Every bibliography key cited and present in both BBL files", verify_citations)

    def verify_references():
        sections = read(manuscript / "sections.tex")
        refs = re.findall(r"\\ref\{([^{}]+)\}", sections)
        figure_calls = re.findall(r"\\paperfigure\{([^{}]+)\}\{fig:([^{}]+)\}", sections)
        table_inputs = re.findall(r"\\input\{\.\./tables/([^{}]+)\}", sections)
        return ensure({f"fig:{label}" for label in FIGURE_LABELS} <= set(refs)
                      and {f"tab:v9-{label}" for label in TABLE_LABELS} <= set(refs)
                      and figure_calls == list(zip(FIGURE_NAMES[1:], FIGURE_LABELS, strict=True))
                      and Counter(table_inputs) == Counter(MAIN_FILES[:-1]), {"figures": 7, "main_tables": 5})

    record("Every numbered figure and main table included and referenced", verify_references)
    record("Build receipt binds templates, tables, bibliography and figures", lambda: verify_hashes(
        paper, build["input_sha256"], publication_inputs(rendered)))

    def verify_documents():
        reports = build["builds"]
        require(build["status"] == "PASS" and set(reports) == set(DOCUMENTS), "Missing or failed compiled document")
        files = [*(f"manuscript/{stem}.{suffix}" for stem in DOCUMENTS for suffix in ("pdf", "aux", "log")),
                 *(f"audit/{stem}_compile.log" for stem in DOCUMENTS),
                 *(f"manuscript/{stem}.{suffix}" for stem in ("main_review", "main_twocol") for suffix in ("bbl", "blg"))]
        verify_hashes(paper, build["output_sha256"], files)
        for stem, options in DOCUMENTS.items():
            detail = reports[stem]
            current = diagnostics(read(manuscript / f"{stem}.log"), read(audit / f"{stem}_compile.log"))
            require(passed(detail) and all(detail[key] == value for key, value in current.items())
                    and detail["class_options"] == options
                    and 0 < detail["pages"] == pdf_pages(manuscript / f"{stem}.pdf"),
                    f"Compile diagnostics or page count mismatch in {stem}: {detail}")
        return {stem: {key: result[key] for key in ("pages", "max_overfull_hbox_pt", "oversize_floats")}
                for stem, result in reports.items()}

    record("Three cached TeX builds, clean logs and PDF page counts", verify_documents)
    for stem in ("main_review", "main_twocol"):
        record(f"Compiled {stem} has all numbered captions and bibliography titles", lambda stem=stem:
               verify_main_pdf(manuscript, stem, rendered["sections.tex"], expected_tables, bib))

    def verify_supplement():
        text = pdf_text(manuscript / "supplementary.pdf")
        markers = CAPTION.findall(rendered["supplement_body.tex"]) + CAPTION.findall(expected_tables["si_tables.tex"])
        return {"supplementary_captions": assert_captions(text, markers)}

    record("Compiled supplement includes the certificate, observation, parity and generated tables", verify_supplement)

    def previews():
        pages = pdf_pages(manuscript / "main_twocol.pdf")
        expected = [f"previews/page-{i:02d}.png" for i in range(1, pages + 1)]
        verify_hashes(paper, build["preview_sha256"], expected)
        return ensure(set((paper / "previews").glob("*.png")) == {paper / name for name in expected}
                      and build["preview_dpi"] == PREVIEW_DPI, {"pages": pages, "dpi": PREVIEW_DPI})

    def verified_previews():
        summary = previews()
        for name in build["preview_sha256"]:
            check_png(paper / name, PREVIEW_DPI)
        return summary

    record("One verified 150-dpi preview per two-column PDF page", verified_previews)
    record("Every live run rechecks its clone SHA-256 and timing samples", lambda: ensure(
        verify_live_clones(sources["ros"]) == build["live_clones"]
        and build["live_clones"]["clone_sha256_verified"] == 144, build["live_clones"]))
    record("Archived replay, offline feasibility and core live pass counts", lambda: ensure(
        sources["d2"]["replay_equivalence_check"]["passed"]
        and all(value == 0 for value in sources["d2"]["solver_feasibility"].values())
        and sources["ros"]["core_108_total"]["all_passed"] == sources["ros"]["core_108_total"]["planned"] == 108,
        {"offline_rollouts": values["offline_runs"], "offline_solver_failures": values["offline_fail"],
         "replay_cases": values["replay_n"], "core_passed": values["ros_core_pass"]}))


def audit_submission(paper: Path = PAPER_DIR) -> dict:
    checks = []

    def record(name, operation):
        try:
            detail = operation()
        except (ValueError, OSError, TypeError, KeyError, IndexError, subprocess.SubprocessError) as exc:
            checks.append({"check": name, "status": "FAIL", "detail": str(exc)})
        else:
            checks.append({"check": name, "status": "PASS", "detail": detail})

    try:
        check_submission(paper, record)
    except (ValueError, OSError, TypeError, KeyError, IndexError, subprocess.SubprocessError) as exc:
        checks.append({"check": "Load frozen evidence and build prerequisites", "status": "FAIL", "detail": str(exc)})
    failed = sum(check["status"] == "FAIL" for check in checks)
    return {"schema": "paper-oe-v9-submission-audit-v1", "status": "FAIL" if failed else "PASS",
            "checks_total": len(checks), "checks_passed": len(checks) - failed,
            "checks_failed": failed, "checks": checks}


def write_reports(paper: Path, report: dict) -> None:
    write_json(paper / "audit/wp_d4_submission_audit.json", report)
    lines = ["# Ocean Engineering submission checklist", "",
             f"Mechanical audit **{report['status']}** with {report['checks_passed']}/{report['checks_total']} checks passed.",
             "", *(f"- [{'x' if row['status'] == 'PASS' else ' '}] {row['check']}" for row in report["checks"]), "",
             "## Author confirmation", "",
             "- [ ] Confirm the author list, affiliations, corresponding-author details and CRediT roles.",
             "- [ ] Confirm funding, competing interests and the manuscript preparation disclosure.",
             "- [ ] Supply the public archive or access terms for the data and code statement.", ""]
    (paper / "SUBMISSION_CHECKLIST.md").write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    result = audit_submission()
    write_reports(PAPER_DIR, result)
    print(f"{result['status']}: {result['checks_passed']}/{result['checks_total']} checks passed")
    for check in result["checks"]:
        if check["status"] == "FAIL":
            print(f"{check['check']}: {check['detail']}")
    raise SystemExit(bool(result["checks_failed"]))
