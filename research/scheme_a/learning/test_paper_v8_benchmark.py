"""Regression tests for the WP-C3a matrix, inference, resume, and projection telemetry."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import math
from pathlib import Path

import numpy as np
import pytest

import eval_paper_v8_benchmark as benchmark
import eval_robustness_ablation as robustness
from fusion_controller import build_frozen_reference


def _policy_paths():
    return {seed: Path(f"s{seed}/s4_dr/policy_physical_n.onnx") for seed in benchmark.SEEDS}


def test_arm_builder_and_full_task_matrix():
    paths = _policy_paths()
    core, extra = benchmark.build_arms(paths)
    assert tuple(core) == benchmark.CORE_ARMS
    for name in benchmark.BASE_ARMS:
        assert replace(core[name], label=robustness.ARMS[name].label) == robustness.ARMS[name]
    assert core["gp_z2_only"].label == "GP-NMPC"
    assert core[benchmark.NO_GATE].label == "GP + DOB + PPO v8 (no-gate)"
    assert core[benchmark.SMOOTH].label == "GP + DOB + PPO v8 (smooth-gate)"
    assert set(extra) == {benchmark.seed_arm(seed) for seed in benchmark.SEEDS if seed != 404}
    for seed in benchmark.SEEDS:
        arm = (core | extra)[benchmark.seed_arm(seed)]
        assert arm.onnx == paths[seed]
        assert arm.lambda_pi == 0.01 and arm.gate_mode == "smooth_c1"
        assert arm.ppo_predict_1tick and arm.ppo_smooth_gate
        assert arm.symmetrize_z2 and arm.smooth_ood and arm.dob_enabled
        assert (arm.dob_pole_force, arm.dob_pole_moment) == (0.80, 0.86)
    no_gate, smooth = core[benchmark.NO_GATE], core[benchmark.SMOOTH]
    assert replace(no_gate, ppo_smooth_gate=True, label=smooth.label) == smooth

    episodes = [
        {"episode_name": f"ep{i}", "seed_offset": offset, "seed": i + 10000 * offset}
        for i in range(12) for offset in (0, 1, 2)
    ]
    matrix = benchmark.build_tasks(episodes, core, extra)
    assert len(matrix["a"]) == len({benchmark._task_key(task) for task in matrix["a"]}) == 2376
    assert len(matrix["b"]) == len({benchmark._task_key(task) for task in matrix["b"]}) == 1296
    assert {task.profile for task in matrix["a"]} == {"manifest"}
    assert {task.profile for task in matrix["b"]} == {"nominal", "negative_combination"}
    assert {task.regime for task in matrix["b"]} == set(benchmark.B_REGIMES)
    assert {task.arm for task in matrix["b"]} == set(benchmark.B_ARMS)


def _row(i, cte=0.1, success=True):
    return {"episode_name": f"ep{i}", "seed_offset": 0, "seed": 100 + i, "regime": "R0_clean",
            benchmark.CTE: cte, benchmark.ENERGY: 2.0, benchmark.NORM_ENERGY_KEY: 3.0,
            benchmark.TV: 1.0, "success": success, "solver_failures": int(not success)}


def test_paired_parity_nonfinite_and_failed_filtering():
    target = [_row(0, 0.099), _row(1, 0.10005), _row(2, 0.102), _row(3), _row(4), _row(5)]
    baseline = [_row(i) for i in range(6)]
    baseline[3][benchmark.CTE] = math.nan
    baseline[4][benchmark.CTE] = math.inf
    baseline[5]["success"] = False
    stats = benchmark.paired_stats(target, baseline[::-1])
    cte = stats[benchmark.CTE]
    assert (cte["n"], cte["N"], cte["wins"], cte["ties"], cte["losses"]) == (3, 6, 1, 1, 1)
    assert cte["mean_diff"] == pytest.approx((-.001 + .00005 + .002) / 3)
    assert 0 <= cte["wilcoxon_p"] <= 1
    assert stats[benchmark.ENERGY]["n"] == 5
    assert stats[benchmark.ENERGY]["wilcoxon_p"] == 1.0
    assert benchmark.paired_stats([_row(0)], [_row(0, cte=math.nan)])[benchmark.CTE] == {"n": 0, "N": 1}
    with pytest.raises(ValueError, match="case sets"):
        benchmark.paired_stats(target, baseline[:-1])
    with pytest.raises(ValueError, match="duplicate"):
        benchmark.paired_stats(target, [*baseline, baseline[0]])
    with pytest.raises(ValueError, match="RNG seeds"):
        benchmark.paired_stats(target, [{**baseline[0], "seed": -1}, *baseline[1:]])


def test_ensemble_averages_each_matched_case_and_requires_all_seeds():
    rows = {seed: [_row(0, 0.1 + i / 1000), _row(1, 0.08)] for i, seed in enumerate(benchmark.SEEDS)}
    rows[404].reverse()
    result = benchmark.ensemble_cases(rows)
    assert len(result) == 2
    assert result[0][benchmark.CTE] == pytest.approx(0.102)
    rows[404][0][benchmark.CTE] = math.inf
    assert benchmark.ensemble_cases(rows)[1][benchmark.CTE] is None
    with pytest.raises(ValueError, match="five seeds"):
        benchmark.ensemble_cases({seed: members for seed, members in rows.items() if seed != 404})


def test_progress_reuses_completed_rows_and_rejects_changed_signature(tmp_path, monkeypatch):
    calls = []

    def fake_episode(task, hydro):
        calls.append(task)
        return {**task.episode, "arm": task.arm, "regime": task.regime,
                "plant_profile_mode": task.profile, benchmark.NORM_ENERGY_KEY: 3.0}

    monkeypatch.setattr(benchmark, "episode_record", fake_episode)
    key = benchmark.BASELINE
    task = benchmark.Task(_row(0), key, "R0_clean", 10, "manifest", robustness.ARMS[key])
    path = tmp_path / "progress_suite_a.jsonl"
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = benchmark.run_suite(pool, path, [task], {}, {"identity": 1})
        with path.open("ab") as progress:
            progress.write(b'{"interrupted":')
        assert benchmark.run_suite(pool, path, [task], {}, {"identity": 1}) == first
        assert len(path.read_text().splitlines()) == 2
        assert len(calls) == 1
        with pytest.raises(ValueError, match="inputs changed"):
            benchmark.run_suite(pool, path, [task], {}, {"identity": 2})


def test_booktabs_escapes_labels_and_handles_missing_pairs():
    assert benchmark._paired_values({"n": 0, "N": 36}, 1000) == ["0/36", "--", "--", "--", "--"]
    latex = benchmark._booktabs("95% CI", "example", ["Arm", "Metric"],
                                [["A_B & C", "3.2 ± 0.1"]], "lr")
    assert r"\caption{95\% CI}" in latex
    assert r"\toprule" in latex and r"\midrule" in latex and r"\bottomrule" in latex
    assert r"A\_B \& C & 3.2 \(\pm\) 0.1 \\" in latex
    assert latex.rstrip().endswith(r"\end{table}")


def test_report_formats_numeric_subgroup_and_mismatch_counts():
    counts = {benchmark.POOLED: {benchmark.SMOOTH: {"episodes": 108}}}
    report = benchmark.render_report({
        "solver_verification": {"nmpc_runs": 0, "infeasible_runs": [], "solver_failure_ticks": 0},
        "metadata": {"task_counts": {"a": 2376, "b": 1296}},
        "suite_a": {}, "five_seed_mean_std": {}, "paired": {},
        "suite_a_subgroups": {"single_plant": counts}, "mismatch_common_regimes": {"nominal": counts},
    })
    assert "| single plant | GP + DOB + PPO v8 (smooth-gate) | 108 |" in report
    assert "| Pooled | GP + DOB + PPO v8 (smooth-gate) | 108 |" in report


@pytest.mark.parametrize(("name", "old_idx", "remote_idx"), [("figure8", 2, 250), ("survey_line", 75, 248)])
def test_projection_window_and_jump_flags(name, old_idx, remote_idx):
    path, profile, length = benchmark.case_reference(name)
    assert length > 50
    np.testing.assert_allclose(path[0], [0, 0, 0], atol=1e-12)
    np.testing.assert_allclose(np.diff(profile[:, 3]) * benchmark.CASE_SPEED, 0.12, atol=1e-12)
    assert np.all(profile[:, 0] == 0.6)

    state = np.r_[path[remote_idx], 0.6, 0, 0]
    kwargs = dict(N=0, return_nearest=True, projection_mode="polyline_time",
                  search_window_back=2, search_window_ahead=30)
    _, global_idx = build_frozen_reference(state, path, profile, **kwargs)
    _, local_idx = build_frozen_reference(state, path, profile, search_start_index=old_idx, **kwargs)
    assert global_idx == remote_idx
    assert old_idx - 2 <= local_idx <= old_idx + 30
    assert benchmark.projection_jumps([old_idx, global_idx])[1].tolist() == [False, True]
    delta, jumped = benchmark.projection_jumps([10, 20, 18, 15, 26])
    assert delta.tolist() == [0, 10, -2, -3, 11]
    assert jumped.tolist() == [False, False, False, True, True]


@pytest.fixture(scope="module")
def locked_arm():
    selection = benchmark.WORKDIR_PHASE_C / "v8_calibration_selection.json"
    if not selection.is_file():
        pytest.skip("WP-C2c selection is unavailable")
    pytest.importorskip("onnxruntime")
    from fusion_solver import FusionSolver, FusionSolverError

    try:
        with FusionSolver.from_contract(benchmark.E2_V2):
            pass
    except (OSError, FusionSolverError) as exc:
        pytest.skip(f"Native acados backend unavailable: {exc}")
    inputs, _ = benchmark.load_locked_inputs(selection)
    core, _ = benchmark.build_arms({int(seed): Path(policy["onnx"]["path"])
                                   for seed, policy in inputs["policies"].items()})
    return core[benchmark.SMOOTH]


@pytest.mark.parametrize("name", benchmark.CASE_PATHS)
@pytest.mark.parametrize("mode", benchmark.CASE_MODES)
@pytest.mark.frozen_release_audit
def test_native_case_smoke_records_projection_on_each_tick(name, mode, locked_arm):
    summary, trace = benchmark.run_case(name, mode, locked_arm, ticks=12)
    assert len(trace) == summary["ticks_executed"] == 12
    assert summary["solver_failures"] == 0
    assert trace[0]["nearest_idx"] == 0
    assert (trace[0]["x"], trace[0]["y"], trace[0]["psi"]) == (0, 0, 0)
    assert 0 < trace[0]["proj_s"] < benchmark.CASE_DS  # R4 navigation noise shifts projected s.
    assert summary["jump_count"] == sum(row["jump"] for row in trace)
    assert all(math.isfinite(value) for row in trace for value in row.values())
    json.dumps(summary, allow_nan=False)
