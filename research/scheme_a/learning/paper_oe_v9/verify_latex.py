"""Verify the emitted elsarticle tables and citations with cached Tectonic inputs."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from .style import PAPER_DIR, TECTONIC, checked_bytes, require

MODES = {"review": "review,12pt,authoryear", "5p": "final,5p,times,twocolumn,authoryear"}
PACKAGES = r"\usepackage{booktabs,amsmath,amssymb,graphicx}"
V8_BUNDLE = (
    TECTONIC.parents[1] / "paper_oe_v8/audit/tectonic-cache/bundles/data"
    / "6ffe055852f8faf66c0acbe1a7fb27f87b869a90bad1204f3bf4d9683f597c7c"
)
URL_STYLE_HASHES = {
    "url.sty": "2373f56849ac606473e77053e5c1d14c92aba312b3f684e02a130eaf36f2de47",
    "xurl.sty": "5cf09de8dd52b5e77a12145d4987ab4df75a304174d224aa9562eed3dd141ef3",
}
TIMES_ASSET_HASHES = {
    "cmtt10.tfm": "11f3331c958b696fd484fe45c28285622617a2593d7a34511a1d6b279e1578a2",
    "cmtt10.pfb": "d6bdecc0378f3cd16683d1ac348bdbc4ccde9a552e87b53fe9e2de5cfc7aa61d",
    "cmtt8.tfm": "62f6142387fe8d4be3ba2d46034e76fd6c3fc1d22ab44663a4eaa3f42b97039e",
    "cmtt8.pfb": "b0230533515d47ce911c053be37ffb37aa29b114105c5fbb985ea95e8c221143",
    "txi.tfm": "456f4d828a7e434a418b322607f9da2ae907a09b3fe8193fdbe709792c0129a3",
    "txi.vf": "c9a478cc3ce07d1850d8c6a5105550daf6bd1a486435ee9d0df2f8d1966d3305",
    "rtxi.tfm": "80836fdcf6e89a59f0ff7073e7de5a7db5849a5f10ff48aad50b6922ae9da952",
    "rtxi.pfb": "145b7e89719d44d854af9ebc596d4f53af153ca07910425513ed7b349c40e7ff",
    "rtxptmri.tfm": "93b02c170d5fc89f44c6b798bc0dfb983b8148ba6e3367f21f992c9d5e272ba6",
    "utmri8a.pfb": "f9a0c528b42d2ded2884e31cf1d225b81739ca9b17a0e7cb362fad404ce0aedf",
    "txb.tfm": "ddf7afe8a8460a5a87d6f1173ba38046e0cbebf71afddd755e6e5fc3027d4021",
    "txb.vf": "14a80e1dbc1c9b7d7ad52ab88df34e168a3c1a06050c0698d2cfd73f59d198d2",
}


def stage_cached_assets(directory: Path, hashes: dict[str, str]) -> None:
    # The v8 bundle includes files absent from the default cache used by Tectonic.
    for name, digest in hashes.items():
        cached = V8_BUNDLE / name
        if cached.is_file():
            (directory / name).write_bytes(checked_bytes(cached, digest))


def run_tex(directory: Path, stem: str, *, tectonic: Path = TECTONIC) -> tuple[dict, str]:
    result = subprocess.run(
        [str(tectonic), "--keep-logs", "--keep-intermediates", "--untrusted", "--only-cached", f"{stem}.tex"],
        cwd=directory, env={**os.environ,
                            "TECTONIC_CACHE_DIR": os.environ.get("TECTONIC_CACHE_DIR", str(Path.home() / ".cache/tectonic"))},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
        timeout=180, check=False,
    )
    read = lambda extension: ((directory / f"{stem}.{extension}").read_text(encoding="utf-8", errors="replace")
                              if (directory / f"{stem}.{extension}").is_file() else "")
    raw = read("log")
    messages = "\n".join((raw, read("blg"), result.stdout))
    return {
        "returncode": result.returncode, "pdf_written": (directory / f"{stem}.pdf").is_file(),
        **diagnostics(raw, messages),
    }, messages


def diagnostics(raw: str, messages: str) -> dict:
    widths = [float(value) for value in re.findall(r"Overfull \\hbox \(([\d.]+)pt too wide", raw)]
    errors = sorted(set(re.findall(r"^(?:!|error:|(?:LaTeX|Package \S+) Error:).*$", messages, re.M | re.I)))
    undefined = sorted(set(re.findall(
        r"^.*(?:\b(?:references?|citations?)\b.*\bundefined\b|\bundefined\b.*\b(?:references?|citations?)\b"
        r"|didn't find a database entry).*$", messages, re.M | re.I)))
    multiply_defined = sorted(set(re.findall(r"^.*multiply defined.*$", messages, re.M | re.I)))
    missing = sorted(set(re.findall(r"^.*(?:Warning--empty|missing (?:a )?field|empty \w+ in ).*$",
                                   messages, re.M | re.I)))
    return {
        "errors": errors, "undefined": undefined, "multiply_defined": multiply_defined,
        "missing_field_warnings": missing, "max_overfull_hbox_pt": max(widths, default=0.0),
        "oversize_floats": len(re.findall(r"Float too large|Too many unprocessed floats", raw, re.I)),
    }


def compile_tex(directory: Path, mode: str, body: str, preamble: str = "") -> tuple[dict, str]:
    # The class's legacy Times family is declared in OT1 for the XeTeX engine.
    encoding = ""
    if mode == "5p":
        stage_cached_assets(directory, TIMES_ASSET_HASHES)
        encoding = r"\renewcommand{\encodingdefault}{OT1}\fontencoding{OT1}\fontfamily{txr}\selectfont"
    script = "\n".join((rf"\documentclass[{MODES[mode]}]{{elsarticle}}",
                        PACKAGES, encoding, preamble, r"\begin{document}", body, r"\end{document}", ""))
    (directory / "smoke.tex").write_text(script, encoding="utf-8")
    report, log = run_tex(directory, "smoke")
    return {"class_options": MODES[mode], **report}, log


def passed(report: dict) -> bool:
    return (report["returncode"] == 0 and report["pdf_written"]
            and report["errors"] == report["undefined"] == report["multiply_defined"] == report["missing_field_warnings"] == []
            and report["max_overfull_hbox_pt"] < 5.0 and report["oversize_floats"] == 0)


def compile_citations(directory: Path, mode: str, bibliography: str, keys: tuple[str, ...]) -> tuple[dict, str]:
    stage_cached_assets(directory, URL_STYLE_HASHES)
    (directory / "references.bib").write_text(bibliography, encoding="utf-8")
    body = "\n".join((*(rf"\noindent\citep{{{key}}}\par" for key in keys),
                    r"\raggedright", r"\bibliographystyle{elsarticle-harv}", r"\bibliography{references}"))
    report, log = compile_tex(directory, mode, body, r"\usepackage{xurl}")
    bbl = directory / "smoke.bbl"
    found = re.findall(r"\\bibitem(?:\[[\s\S]*?\])?\s*\{([^{}]+)\}",
                       bbl.read_text(encoding="utf-8")) if bbl.is_file() else []
    report["cited_keys"] = len(found)
    absent = sorted(set(keys) - set(found))
    unexpected = sorted(set(found) - set(keys))
    if absent or unexpected or len(found) != len(keys):
        report["undefined"].append(f"Citation key count {len(found)}/{len(keys)}; absent={absent}; unexpected={unexpected}")
    return report, log


def verify_latex(paper_dir: Path = PAPER_DIR) -> dict:
    from .build_paper_tables import render_tables
    from .build_verify_bib import render_bibliography
    from .style import load_frozen_sources

    sources = load_frozen_sources()
    expected = render_tables(sources)
    tables = {name: (paper_dir / "tables" / name).read_text(encoding="utf-8") for name in expected}
    require(tables == expected, "Published tables differ from the frozen evidence. Regenerate tables.")
    bibliography, bibliography_audit = render_bibliography()
    actual = (paper_dir / "manuscript/references.bib").read_text(encoding="utf-8")
    require(bibliography == actual, "Published bibliography differs from the offline receipts.")
    keys = tuple(entry["key"] for entry in bibliography_audit["entries"])

    audit = paper_dir / "audit"
    audit.mkdir(parents=True, exist_ok=True)
    version = subprocess.check_output([str(TECTONIC), "--version"], text=True).strip()
    reports = {"tectonic_version": version, "modes": {}}
    logs = [version]
    with TemporaryDirectory(prefix="latex-", dir=audit) as temporary:
        root = Path(temporary)
        for mode in MODES:
            table_reports = {}
            for filename, fragment in tables.items():
                directory = root / mode / Path(filename).stem
                directory.mkdir(parents=True)
                (directory / filename).write_text(fragment, encoding="utf-8")
                run, log = compile_tex(directory, mode, rf"\input{{{filename}}}" + "\n" + r"\clearpage")
                table_reports[filename] = run
                logs.extend((f"\n=== {mode} / {filename} ===", log))
            directory = root / mode / "citations"
            directory.mkdir()
            cite_report, log = compile_citations(directory, mode, bibliography, keys)
            logs.extend((f"\n=== {mode} / elsarticle-harv citations ===", log))
            runs = [*table_reports.values(), cite_report]
            reports["modes"][mode] = {
                "class_options": MODES[mode], "tables": table_reports, "citations": cite_report,
                "max_overfull_hbox_pt": max(run["max_overfull_hbox_pt"] for run in runs),
                "oversize_floats": sum(run["oversize_floats"] for run in runs),
                "passed": all(map(passed, runs)),
            }
    (audit / "latex_tables_compile.json").write_text(json.dumps(reports, indent=2) + "\n", encoding="utf-8")
    (audit / "latex_tables_compile.log").write_text("\n".join(logs), encoding="utf-8")
    require(all(report["passed"] for report in reports["modes"].values()),
            f"Layout or citation verification failed. See {audit / 'latex_tables_compile.json'}")
    return reports


if __name__ == "__main__":
    result = verify_latex()
    for layout, details in result["modes"].items():
        print(f"{layout}: {len(details['tables'])} tables, {details['citations']['cited_keys']} citations, "
              f"max overfull {details['max_overfull_hbox_pt']:.3f} pt, "
              f"{details['oversize_floats']} oversized floats")
