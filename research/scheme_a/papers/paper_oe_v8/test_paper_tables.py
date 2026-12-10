import json
import re
from pathlib import Path

import pytest

from . import style
from .build_blueprint import render_blueprint, validate_front_matter
from .build_paper_tables import BASELINE, ENSEMBLE, METRICS, NO_GATE, SMOOTH, write_tables
from .verify_latex import MODES, compile_document


@pytest.fixture(scope="module")
def sources():
    return style.load_frozen_sources()


@pytest.fixture(scope="module")
def tables(tmp_path_factory, sources):
    return write_tables(tmp_path_factory.mktemp("oe_tables"), sources)


def test_frozen_loader(sources, tmp_path, monkeypatch):
    from closed_loop_metrics import sha256_file
    from eval_robustness_ablation import CALIBRATED_WF_ESO, NOISE_PRESETS, WRENCH_PRESETS

    assert sha256_file(style.CONTRACT_PATH) == style.CONTRACT_SHA256
    for key, path in {"contract": style.CONTRACT_PATH, **style.SOURCE_PATHS}.items():
        assert sources[key] == json.loads(path.read_text(encoding="utf-8"))
    assert sources["wf_eso"] == CALIBRATED_WF_ESO
    assert sources["wrench_presets"] == WRENCH_PRESETS
    assert sources["noise_presets"] == NOISE_PRESETS
    gate_text = style.SMOOTH_GATE_PATH.read_text(encoding="utf-8").split("};", 1)[0]
    for key, value in sources["smooth_gate"].items():
        assert float(re.search(rf"\b{key} = ([.0-9]+)", gate_text)[1]) == value

    tampered = tmp_path / style.CONTRACT_PATH.name
    tampered.write_bytes(style.CONTRACT_PATH.read_bytes() + b"\n")
    monkeypatch.setattr(style, "CONTRACT_PATH", tampered)
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        style.load_frozen_sources()


def test_style_is_readable_at_print_size():
    import matplotlib as mpl

    with mpl.rc_context():
        style.apply_oe_style()
        assert mpl.rcParams["pdf.fonttype"] == mpl.rcParams["ps.fonttype"] == 42
        assert not mpl.rcParams["axes.spines.top"]
        assert not mpl.rcParams["axes.spines.right"]
        for setting in ("font.size", "axes.labelsize", "legend.fontsize", "xtick.labelsize", "ytick.labelsize"):
            assert mpl.rcParams[setting] >= 8
    assert len(style.SERIES_STYLES) == 11
    assert len({series.marker for series in style.SERIES_STYLES.values()}) == 11


def test_labels_and_finite_table_cells(tables):
    names = (
        "system_params", "heldout_7arm", "paired_stats",
        "bidirectional_mismatch", "energy_v2_pareto", "ros2_audit",
    )
    assert set(tables) == {f"tab{i}_{name}.tex" for i, name in enumerate(names, 1)}
    for index, name in enumerate(names, 1):
        tex = tables[f"tab{index}_{name}.tex"]
        assert re.findall(r"\\label\{([^}]+)\}", tex) == [f"tab:{name}"]
        assert r"\toprule" in tex and r"\midrule" in tex and r"\bottomrule" in tex
        assert not re.search(r"\b(?:nan|inf(?:inity)?)\b", tex, re.IGNORECASE)


def test_blueprint_front_matter_and_input_binding(sources):
    blueprint = render_blueprint(sources)
    highlights, abstract_words = validate_front_matter(blueprint)
    assert len(highlights) == 5
    assert max(highlights) <= 85 and abstract_words <= 250
    assert sources["calibration"]["primary"]["onnx"]["sha256"] in blueprint
    assert style.CONTRACT_SHA256 in blueprint
    assert all(f"| Fig. {number} |" in blueprint for number in range(1, 9))
    assert all(f"| S{number} |" in blueprint for number in range(1, 6))


def test_system_table_matches_frozen_parameters(tables, sources):
    tex = tables["tab1_system_params.tex"]
    contract = sources["contract"]
    for key in ("Q", "R", "Rd"):
        assert str(contract[key]) in tex
    for value in contract["hydro"].values():
        assert str(value) in tex
    for kind in ("force", "moment"):
        assert str(sources["wf_eso"][f"dob_pole_{kind}"]) in tex
    primary = sources["calibration"]["primary"]
    assert str(primary["lambda_pi"]) in tex
    assert primary["checkpoint"].replace("_", r"\_") in tex
    for preset, values in sources["wrench_presets"].items():
        assert f"{preset} & " + ", ".join(str(v) for k, v in values.items() if k != "name") in tex


def test_heldout_and_mismatch_match_json(tables, sources):
    suite = sources["suite_ab"]
    heldout = tables["tab2_heldout_7arm.tex"].replace(r"\textbf{", "").replace("}", "")
    arms = set(suite["suite_a"]["Pooled"])
    for scope, means in suite["suite_a"].items():
        assert f"{scope.split('_')[0]} ($N={means[BASELINE]['episodes']}$)" in heldout
        for arm in arms:
            start = style.SERIES_STYLES[arm].name
            row = " & ".join([start, *(f"{means[arm][key] * scale:.3f}" for key, _, scale in METRICS)])
            assert row in heldout
        spread = suite["five_seed_mean_std"][scope]
        mean_sd = " & ".join(
            rf"{spread[key]['mean'] * scale:.3f} \(\pm\) {spread[key]['sample_std'] * scale:.3f}"
            for key, _, scale in METRICS
        )
        assert mean_sd in heldout
    assert r"\textbf{" in tables["tab2_heldout_7arm.tex"]

    mismatch = tables["tab4_bidirectional_mismatch.tex"]
    for profile, data in suite["mismatch_common_regimes"].items():
        assert profile.replace("_", " ").capitalize() in mismatch
        assert set(data["Pooled"]) == arms - {NO_GATE}
        for arm, means in data["Pooled"].items():
            row = " & ".join([style.SERIES_STYLES[arm].name,
                              *(f"{means[key] * scale:.3f}" for key, _, scale in METRICS)])
            assert row in mismatch


def _paired_fragment(stats, scale):
    delta = stats["mean_diff"] * scale
    low, high = (stats[f"bootstrap_ci95_{k}"] * scale for k in ("low", "high"))
    return f" & {delta:.4f} & [{low:.4f}, {high:.4f}] & "


def test_all_paired_rows_match_json(tables, sources):
    pooled = sources["suite_ab"]["paired"]["Pooled"]
    tex = tables["tab3_paired_stats.tex"]
    assert tex.count(r"\begin{table*}") == 2
    for target in (SMOOTH, ENSEMBLE):
        for comparator in pooled[target].values():
            for key, _, scale in METRICS:
                assert _paired_fragment(comparator[key], scale) in tex


def test_pareto_and_ros_audit_match_json(tables, sources):
    pareto = tables["tab5_energy_v2_pareto.tex"]
    for row in sources["pareto"]["rows"]:
        assert (f"Sweep & {row['reference_lead_s']:.2f} & {row['along_track_progress_m']:.2f} "
                f"& {row['signed_surge_error_mps']:.4f} & {1000 * row['cross_track_rmse_m']:.3f}") in pareto
    for contract, data in sources["suite_ab"]["phase_b_pareto"]["variants"].items():
        for row in data.values():
            assert f"& {row['along_track_progress_m']:.2f} & {row['signed_surge_error_mps']:.4f} &" in pareto
        assert pareto.count(contract.replace("_", r"\_")) == len(data)

    tex = tables["tab6_ros2_audit.tex"]
    ros = sources["ros2"]
    arms = [*(ros["arms"][arm] for arm in (BASELINE, NO_GATE, SMOOTH)), ros["total"]]
    counts = " & ".join(f"{a['clone_passed']}/{a['planned']}" for a in arms)
    assert f"Clone (all gates) & {counts}" in tex
    assert "E2E P99 (ms) & " + " & ".join(f"{a['freeze_to_publish_e2e_ms']['p99']:.3f}" for a in arms) in tex
    for comparison, rows in ros["paired"].items():
        if comparison.startswith("PPO v8 (smooth MPC gate)"):
            for key, _, scale in METRICS:
                assert _paired_fragment(rows[key], scale) in tex


@pytest.mark.parametrize("mode", MODES)
def test_all_tables_compile_under_elsarticle(tmp_path: Path, mode, tables):
    result = compile_document(tmp_path, mode, "tables", r"\section{Publication tables}", tables)
    result.verify()
    labels = (tmp_path / "tables.aux").read_text(encoding="utf-8")
    for index, table in enumerate(tables.values(), 1):
        label, = re.findall(r"\\label\{([^}]+)\}", table)
        assert rf"\newlabel{{{label}}}{{{{{index}}}" in labels
