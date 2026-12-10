"""Native parity and deterministic plant, sensor, panel and scorecard checks."""
from dataclasses import replace
import json

import numpy as np
import pytest

import eval_hardware_nonideal_sensitivity as hw
from calibrate_phase_b import hydro_params
from usv_rl.dynamics import USVDynamicModel


robustness = hw.robustness
wo5 = hw.wo5
score = hw.score
benchmark = hw.benchmark


@pytest.fixture(scope="module")
def locked_panel():
    snapshots, _ = hw.locked_inputs()
    return snapshots, hw.select_panel(benchmark.heldout_base_episodes())


def episode_options(episode, profile, snapshot, *, zero_residual):
    reference = robustness._reference(episode, benchmark.TICKS)
    policy_snapshot, policy, _ = benchmark._make_horizon_policy_fn(
        str(snapshot), *reference, zero_residual=zero_residual,
    )
    return dict(
        ticks=benchmark.TICKS, plant_profile=profile, contract_path=hw.ab.CONTRACT,
        arm_override=benchmark.BASE_C02_ARM, reference=reference, keep_trajectory=True,
        horizon_policy=policy, horizon_config=replace(policy_snapshot.horizon_config(), **wo5.YAW),
    )


@pytest.mark.parametrize("arm", [wo5.D12, "v9_h4800_s42"])
def test_ideal_native_matches_robustness(locked_panel, arm):
    snapshots, panel = locked_panel
    episode, profile, regime = next(
        case for case in panel if case[0]["episode_name"].startswith("ep_51_")
        and case[1:] == ("negative_combination", "R5_combined_harsh")
    )
    args = (episode, arm, regime)
    options = lambda: episode_options(episode, profile, snapshots[arm], zero_residual=arm == wo5.D12)
    expected = robustness.run_robustness_episode(*args, **options())
    actual = hw.run_hardware_episode(*args, condition=hw.IDEAL, **options())
    assert expected["success"] and actual["success"]
    assert expected.keys() == actual.keys()
    for field in expected.keys() - {"solver_ms_mean", "solver_ms_max"}:
        if isinstance(expected[field], (float, list, np.ndarray)):
            np.testing.assert_allclose(actual[field], expected[field], rtol=0, atol=1e-12, err_msg=field)
        else:
            assert actual[field] == expected[field], field
    task = wo5.make_task(benchmark, episode, profile, regime, arm, snapshots)
    hydro = hydro_params(robustness._read_json(hw.ab.CONTRACT))
    reference_row = wo5.run_heldout(task, hydro, {})
    ideal_row = hw.run_case(hw.HardwareTask("ideal", task), hydro)
    for field in reference_row.keys() - {"solver_ms_mean", "solver_ms_max"}:
        assert ideal_row[field] == reference_row[field]


def test_asymmetry_only_scales_plant_held_command(monkeypatch, locked_panel):
    _, panel = locked_panel
    ep, profile, regime = panel[0]
    recorded = []
    original = robustness.forward_with_wrench

    def plant_spy(dyn, state, command, wrench, t0_s):
        recorded.append(command.copy())
        return original(dyn, state, command, wrench, t0_s)

    monkeypatch.setattr(robustness, "forward_with_wrench", plant_spy)
    result = hw.run_hardware_episode(
        ep, wo5.C02, regime, condition=hw.CONDITIONS["asym_5pct"], ticks=8,
        plant_profile=profile, contract_path=hw.ab.CONTRACT, arm_override=benchmark.BASE_C02_ARM,
        keep_trajectory=True,
    )
    assert np.count_nonzero(result["u_exec"]) > 0
    np.testing.assert_array_equal(recorded, result["u_exec"] * [1.05, 0.95])
    np.testing.assert_array_equal(result["u_exec"][0], [0.0, 0.0])
    assert robustness.forward_with_wrench is plant_spy


@pytest.mark.parametrize("tau", [0.10, 0.20])
def test_joint_rk4_step_response_and_vessel_stage_thrust(tau):
    class Integrator(USVDynamicModel):
        def continuous_ode(self, state, control, params):
            # Exact coupled solution for x' = T, T' = (target - T) / tau.
            return np.r_[control, np.zeros(4)]

    model = Integrator()
    state, thrust, target = np.zeros(6), np.zeros(2), np.array([12.0, -7.0])
    for tick in range(5):
        state, thrust = hw.forward_with_actuator_lag(
            model, state, thrust, target, tau, None, tick * model.dt,
        )
        elapsed = (tick + 1) * model.dt
        response = 1.0 - np.exp(-elapsed / tau)
        np.testing.assert_allclose(thrust, target * response, rtol=0, atol=0.004)
        np.testing.assert_allclose(state[:2], target * (elapsed - tau * response), rtol=0, atol=0.0004)
        assert not np.any(state[2:])


def test_lag_wrench_uses_stage_time_and_heading():
    model = USVDynamicModel()
    wrench = robustness.ExternalWrenchProfile.from_preset("W2", 19)
    state = np.array([1.0, -1.0, 0.7, 0.3, 0.1, 0.4])
    fixed = np.array([3.0, -2.0])
    expected = robustness.forward_with_wrench(model, state, fixed, wrench, 2.0)
    actual, actuator = hw.forward_with_actuator_lag(model, state, fixed, fixed, 0.10, wrench, 2.0)
    np.testing.assert_allclose(actual, expected, rtol=0, atol=1e-12)
    np.testing.assert_array_equal(actuator, fixed)


def test_odom_delay_uses_past_truth_with_current_noise(monkeypatch, locked_panel):
    snapshots, panel = locked_panel
    ep, profile, regime = next(case for case in panel if case[1:] == ("manifest", "R4_combined_nominal"))
    ticks = 10
    options = episode_options(ep, profile, snapshots[wo5.D12], zero_residual=True)
    original = robustness.FusionController.predict_delayed_state
    observations = []

    def observe(self, state, *args, **kwargs):
        observations.append(state.copy())
        return original(self, state, *args, **kwargs)

    monkeypatch.setattr(robustness.FusionController, "predict_delayed_state", observe)
    result = hw.run_hardware_episode(
        ep, wo5.D12, regime, condition=hw.CONDITIONS["odom_delay_1tick"], **{**options, "ticks": ticks},
    )
    truth = np.vstack((np.zeros(6), result["states_end"]))
    assert truth.shape == (ticks + 1, 6)
    assert np.linalg.norm(truth[-1] - truth[-2]) > 0
    noise = robustness.NavigationNoiseModel.from_preset("N1", ep["seed"], ticks)
    expected = np.array([noise.corrupt(truth[max(0, tick - 1)], tick) for tick in range(ticks)])
    np.testing.assert_array_equal(observations, expected)
    assert not np.array_equal(observations[-1], truth[-1])

    dyn = USVDynamicModel(params=robustness._plant_hydro(
        ep, robustness.HydroParams(**robustness._read_json(hw.ab.CONTRACT)["hydro"]), profile,
    ))
    wrench = robustness.ExternalWrenchProfile.from_preset("W1", ep["seed"])
    for tick, command in enumerate(result["u_exec"]):
        advance = robustness.forward_with_wrench(dyn, truth[tick], command, wrench, tick * robustness.DT)
        np.testing.assert_array_equal(truth[tick + 1], advance)
    metrics = robustness.path_polyline_metrics(truth[1:], options["reference"][0], options["reference"][1][:, :3])
    assert result[score.RMSE] == metrics[score.RMSE]


def test_panel_is_balanced_and_deterministic(locked_panel):
    _, panel = locked_panel
    base = benchmark.heldout_base_episodes()
    expanded = benchmark.expand_seed_episodes(base)
    assert panel == hw.select_panel(reversed(expanded))
    assert len(panel) == 72
    assert len({case[0]["episode_name"] for case in panel}) == 12
    assert {case[0]["episode_name"] for case in panel} == {ep["episode_name"] for ep in base}
    for ep in base:
        assert {(p, r) for selected, p, r in panel if selected == ep} == {
            (p, r) for p in ("manifest", "negative_combination")
            for r in ("R0_clean", "R4_combined_nominal", "R5_combined_harsh")
        }
        assert ep["split"] == "final_test" and ep["seed_offset"] == 0
    with pytest.raises(ValueError, match="12 unique"):
        hw.select_panel(base[:-1])
    with pytest.raises(ValueError, match="12 unique"):
        hw.select_panel([*base[:-1], base[0]])


def test_reports_reuse_heldout_scorecard_and_compute_stress_deltas(locked_panel, tmp_path):
    _, panel = locked_panel
    rows = []
    for stress_index, condition in enumerate(hw.CONDITIONS):
        for case_index, (ep, profile, regime) in enumerate(panel):
            for arm in hw.ARMS:
                improvement = {wo5.PRIMARY[0]: 0.003, wo5.PRIMARY[1]: 0.006, wo5.PRIMARY[2]: 0.009}
                rows.append({
                    **ep, "condition": condition, "profile": profile, "regime": regime, "arm": arm,
                    score.RMSE: 0.1 + 0.002 * stress_index - improvement.get(arm, 0.0),
                    score.PEAK: 0.2 + 0.001 * case_index + 0.004 * stress_index,
                    "cte_exceed_s_025": 0.2, "cte_exceed_s_030": 0.2 * stress_index,
                    "cte_exceed_s_050": 0.0, score.PROGRESS: 5.0, score.ENERGY: 21.0, score.TV: 0.4,
                    "all_finite": True, "solver_failures": int(case_index == 0),
                    "ticks": 301, "ticks_executed": 301, "path_completion_fraction": 0.97,
                    "success": case_index != 0,
                })

    report = hw.summarize(rows)
    json_path, md_path = tmp_path / "report.json", tmp_path / "report.md"
    benchmark._write_json(json_path, report)
    benchmark._write_atomic(md_path, hw.render(report))
    doc = json.loads(json_path.read_text())
    assert doc["closed_loop_episodes"] == 3024
    summary = doc["conditions"]["asym_5pct"]
    assert len(summary["arms"]) == 7
    direct = wo5.summarize([r for r in rows if r["condition"] == "asym_5pct"], hw.ARMS, 72)
    assert summary["arms"] == direct["arms"]

    pooled = summary["arms"][wo5.MEAN3]
    assert pooled["cases"] == 216
    assert pooled["mean_episode_cross_track_rmse_mm"] == pytest.approx(96)
    assert pooled["episode_cross_track_max_mm"] == pytest.approx({"p95": 272, "p99": 274.85, "max": 275})
    assert pooled["mean_along_track_progress_m"] == 5
    assert pooled["mean_energy_per_meter_speed_norm"] == 21
    assert pooled["total_solver_failures"] == 3
    assert pooled["success_rate"] == pytest.approx(71 / 72)
    assert pooled["run_completion_rate"] == pooled["task_completion_rate"] == pytest.approx(71 / 72)
    assert pooled["corridor_compliance_rate"] == 0.0
    assert set(pooled["corridor_exceedance"]) == set(score.DURATION_FIELDS)
    assert pooled["corridor_exceedance"]["cte_exceed_s_030"]["episode_fraction_gt_zero"] == 1
    delta = pooled["paired_vs_d12"]
    assert delta["mean_difference_mm"] == pytest.approx(-6)
    assert delta["ci95_mm"] == pytest.approx([-6, -6])
    assert (delta["improved_clusters"], delta["worsened_clusters"], delta["tied_clusters"]) == (12, 0, 0)
    for arm in (wo5.D12, wo5.MEAN3):
        assert summary["stress_vs_ideal"][arm] == pytest.approx({
            "delta_rmse_vs_ideal_mm": 2, "delta_p95_vs_ideal_mm": 4, "delta_p99_vs_ideal_mm": 4,
            "delta_exceed030_vs_ideal_s": 0.2, "delta_exceed030_vs_ideal_pp": 100,
        })

    markdown = md_path.read_text()
    assert markdown.count("| `v9_h4800_mean3` | 216 |") == 7
    for field in ("Δ vs D12", "Peak P95 / P99 / max", "Peak P95 Δ [95% CI]", ">0.25 m", ">0.30 m (s / %)", ">0.50 m",
                  "Progress m", "commanded-thrust proxy", "Solver failures", "Run completed % (<3m, 0 fail)",
                  "Task completed %", "Corridor <=0.30m %",
                  "ΔExceed030 vs ideal", "-6.000 [-6.000, -6.000]"):
        assert field in markdown

    with pytest.raises(ValueError, match="Incomplete paired case coverage"):
        hw.summarize(rows[1:])


def test_local_output_and_sealed_directory_guard(tmp_path, monkeypatch):
    assert hw.LOCAL_OUT == hw.ab.WORKTREE / "build/wo6_hw_local"
    sealed = tmp_path / "wo_06_hardware_sensitivity"
    sealed.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(sealed, target_is_directory=True)
    monkeypatch.setattr("sys.argv", ["hardware", "--out", str(alias / "subdir")])
    with pytest.raises(ValueError, match="sealed archive"):
        hw.main()
    assert list(sealed.iterdir()) == []
