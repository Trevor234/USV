"""Regression and end-to-end checks for the WP-D4a publication assets."""

from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
from pathlib import Path
from statistics import mean, stdev
from tempfile import TemporaryDirectory

import pytest
from PIL import Image

from .build_paper_tables import MAIN_FILES, added_paired_cte, render_tables
from .build_verify_bib import ENTRY, build_bibliography, render_bibliography
from .generate_paper_figures import FIGURE_NAMES
from .style import (
    C02, CTE, D12, DPI, FIVE, FROZEN_INPUTS, GP_DOB, MEAN_CTE, PAPER_DIR, ROS_ARMS,
    V9, actor_widths, checked_bytes, load_frozen_sources, load_trajectory, reconcile_ab,
    reconcile_ros, seed_arms,
)
from .verify_latex import MODES, passed, verify_latex

BIB_SHA256 = "6cea891db820581118ba80e0b34091e0c42e02055091d0f20bebeb4811d30362"


@pytest.fixture(scope="module")
def sources():
    return load_frozen_sources()


def test_frozen_inputs_and_reconciliation(sources):
    assert len(FROZEN_INPUTS) == 11
    for path, digest in FROZEN_INPUTS.values():
        assert hashlib.sha256(path.read_bytes()).hexdigest() == digest

    by_arm = sources["ab_by_case"]
    assert len(sources["ab_rollouts"]) == 4536
    assert len({row["arm"] for row in sources["ab_rollouts"]}) == 7
    assert len(sources["option_b_ab_rollouts"]) == 3888
    assert len(by_arm) == 14
    assert {len(rows) for rows in by_arm.values()} == {648}
    assert {len(scopes) for scopes in sources["d2"]["suite_ab"]["arms"].values()} == {12}
    assert sum(map(len, sources["e1_by_group"].values())) == sources["d2"]["suite_e1"]["rollouts"] == 648
    assert len(sources["e1_by_group"]) == 54
    assert len(sources["e1_traces"]["traces"]) == 24

    d2 = sources["d2"]["suite_ab"]["arms"]
    ctes = [row[CTE] for row in by_arm[V9].values()]
    assert d2[V9]["pooled"][MEAN_CTE] == pytest.approx(mean(ctes), abs=1e-12, rel=0)
    assert d2[V9]["pooled"][CTE] == pytest.approx(math.sqrt(mean(cte**2 for cte in ctes)), abs=1e-12, rel=0)
    assert d2[V9]["pooled"][MEAN_CTE] < d2[V9]["pooled"][CTE]
    assert all(set(rows) == set(by_arm[V9]) for rows in by_arm.values())

    ros = sources["ros"]
    assert len(ros["runs"]) == ros["total"]["all_passed"] == 144
    assert ros["core_108_total"]["all_passed"] == 108
    per_arm = ros["scopes"]["pooled"]["arms"]
    assert all(per_arm[arm]["all_passed"] == 36 for arm in ROS_ARMS)
    assert all(ros["total"][deadline] == 0 for deadline in ("deadline_150ms_misses", "deadline_200ms_misses"))


def test_reconciliation_rejects_drift(sources):
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        checked_bytes(FROZEN_INPUTS["contract"][0], "0" * 64)
    rollouts = sources["ab_rollouts"]
    changed_row = {**rollouts[0], CTE: rollouts[0][CTE] + 1e-6}
    with pytest.raises(ValueError, match="AB .*pooled"):
        reconcile_ab({**sources, "ab_rollouts": [changed_row, *rollouts[1:]]})
    ros = sources["ros"]
    changed_total = {**ros["total"], CTE: ros["total"][CTE] + 1e-6}
    with pytest.raises(ValueError, match="ROS 2 total"):
        reconcile_ros({**ros, "total": changed_total})


def test_suite_e2_trajectory_receipts(sources):
    cases = sources["e2"]["cases"]
    assert len(cases) == 44
    paths = {case["trace_csv"]: case for case in cases}
    assert len(paths) == len(cases)
    hashes = sources["trajectory_hashes"]
    assert len(hashes) == 28
    for path in hashes:
        trace = load_trajectory(paths[path], hashes)
        assert len(trace["x"]) == len(trace["y"]) == paths[path]["ticks_executed"]


def test_offline_bibliography_and_cite_all():
    expected, model = render_bibliography()
    assert len(list(ENTRY.finditer(expected))) == model["summary"]["verified_entries"] == 50
    assert len({e["doi"] for e in model["entries"] if e["doi"]}) == 46
    assert sum(e["recent_marine"] for e in model["entries"]) == 23
    assert model["summary"]["duplicate_dois"] == 0
    assert all(e["status"] == "verified" and e["receipts"] for e in model["entries"])
    duplicates = {entry["key"]: entry["duplicate_of"]
                  for entry in model["skipped_option_b"] if "duplicate_of" in entry}
    assert duplicates == {"ocean2025robustnmpc": "wang2025efnmpc"}
    output = PAPER_DIR / "manuscript/references.bib"
    assert output.read_bytes() == expected.encode("utf-8")
    assert hashlib.sha256(output.read_bytes()).hexdigest() == BIB_SHA256 == model["bibliography_sha256"]

    with TemporaryDirectory(prefix="pytest-bib-", dir=PAPER_DIR / "audit") as temporary:
        scratch = Path(temporary)
        rebuilt = build_bibliography(scratch, compile_check=True)
        check = rebuilt["tectonic_smoke"]
        assert passed(check)
        assert check["cited_keys"] == 50
        assert (scratch / "manuscript/references.bib").read_bytes() == output.read_bytes()
        original = json.loads((PAPER_DIR / "audit/bibliography_audit.json").read_bytes())
        assert original == rebuilt


@pytest.fixture(scope="module")
def tables(sources):
    return render_tables(sources)


@pytest.mark.parametrize("filename", MAIN_FILES)
def test_table_is_clean_and_reproducible(filename, tables):
    path = PAPER_DIR / "tables" / filename
    tex = path.read_text(encoding="utf-8")
    assert tex == tables[filename]
    assert len(tex) > 300
    assert r"\toprule" in tex and r"\bottomrule" in tex
    assert not re.search(r"\b(?:nan|inf|none|todo|tbd|placeholder)\b", tex, re.I)
    assert tex.count(r"\begin{table*}") == tex.count(r"\end{table*}")


def test_table_metrics_match_source_fields(tables, sources):
    tab1, tab2, tab3, tab4, tab5, supplementary = (tables[filename] for filename in MAIN_FILES)
    policy = sources["policy_s42"]
    assert r"\to".join(map(str, actor_widths(policy))) in tab1
    assert str(sources["training_summary"]["total_steps"]) not in tab1
    assert f"{sources['training_summary']['total_steps']:,}" in tab1
    d0 = sources["d0"]
    d1 = sources["d1"]
    assert f"{1000 * d0['candidates']['D12']['pooled'][CTE]:.3f}" in tab2
    for case in d1["candidates"].values():
        assert f"{1000 * case['pooled'][CTE]:.3f}" in tab2
    assert "0/1080 solver failures" in tab2

    d2 = sources["d2"]["suite_ab"]["arms"]
    for arm in (V9, D12, C02, GP_DOB, "gp_dob_ppo_v8_smooth"):
        assert f"{1000 * d2[arm]['pooled'][MEAN_CTE]:.3f}" in tab3
        assert f"{1000 * d2[arm]['pooled'][CTE]:.3f}" in supplementary
    for scope in d2[V9]:
        values = [1000 * d2[arm][scope][MEAN_CTE] for arm in seed_arms(sources)]
        assert rf"{mean(values):.3f} \(\pm\) {stdev(values):.3f}" in supplementary
    values = [1000 * d2[arm]["pooled"][MEAN_CTE] for arm in seed_arms(sources)]
    assert rf"{mean(values):.3f} \(\pm\) {stdev(values):.3f}" in tab3
    assert d2[FIVE]["pooled"][MEAN_CTE] == pytest.approx(mean(values) / 1000, abs=1e-12, rel=0)
    for result in added_paired_cte(sources).values():
        assert result["n"] == 648
        assert result["bootstrap_ci95_low"] < result["mean_diff"] < result["bootstrap_ci95_high"]
        assert result["wilcoxon_p"] <= result["wilcoxon_p_holm"] <= 1

    assert all(f"{r['threshold']:.2f}" in tab4 for r in sources["e1_rollouts"])
    assert f"All {len(sources['e2']['cases'])} Suite E2 guidance cases" in supplementary
    for arm, row in sources["ros"]["scopes"]["pooled"]["arms"].items():
        assert f"{1000 * row[CTE]:.3f}" in tab5, arm
    timing = sources["d1b"]["timing_ms"]
    assert f"{timing['mlp_only']['mean_ms']:.4f}" in tab5
    assert f"{timing['full_pipeline']['mean_ms']:.4f}" in tab5


@pytest.mark.parametrize("name", FIGURE_NAMES)
def test_publication_figure_files(name):
    fig_dir = PAPER_DIR / "figures"
    pdf = (fig_dir / f"{name}.pdf").read_bytes()
    assert pdf.startswith(b"%PDF-") and len(pdf) > 1000
    assert b"/Subtype /Image" not in pdf
    mediabox = re.search(rb"/MediaBox\s*\[\s*0\s+0\s+([\d.]+)\s+([\d.]+)\s*\]", pdf)
    assert mediabox is not None
    assert float(mediabox[1]) / 72 == pytest.approx(7.28)
    if name == "graphical_abstract":
        assert float(mediabox[2]) / 72 == pytest.approx(2.75)
    with Image.open(fig_dir / f"{name}.png") as image:
        assert image.format == "PNG"
        assert image.width == round(7.28 * DPI)
        assert image.height > 500
        assert image.info["dpi"] == pytest.approx((DPI, DPI), abs=.1)
        image.verify()


def test_latex_modes_compile_from_publication_assets():
    with TemporaryDirectory(prefix="pytest-latex-", dir=PAPER_DIR / "audit") as temporary:
        scratch = Path(temporary)
        shutil.copytree(PAPER_DIR / "tables", scratch / "tables")
        shutil.copytree(PAPER_DIR / "manuscript", scratch / "manuscript")
        report = verify_latex(scratch)
        assert set(report["modes"]) == set(MODES)
        for mode, run in report["modes"].items():
            assert run["class_options"] == MODES[mode]
            assert run["passed"]
            assert run["max_overfull_hbox_pt"] < 5.0
            assert run["oversize_floats"] == 0
            assert set(run["tables"]) == set(MAIN_FILES)
            assert all(passed(status) for status in run["tables"].values())
            assert passed(run["citations"]) and run["citations"]["cited_keys"] == 50
        assert json.loads((PAPER_DIR / "audit/latex_tables_compile.json").read_bytes()) == report
        assert (scratch / "audit/latex_tables_compile.log").stat().st_size > 0
