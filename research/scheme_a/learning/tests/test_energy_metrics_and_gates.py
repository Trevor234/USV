"""Energy metrics, contract wiring, and candidate gates."""
from __future__ import annotations

import importlib.util
import inspect
import csv
import json
import math
import queue
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import pytest

import calibrate_phase_b as phase_b
import closed_loop_metrics as metrics
import eval_fusion_arms as fusion
import eval_r2_calib as r2
import fusion_env
import ppo_proposal_node
import report_phase_b_gate2 as gate2_report
import select_ppo_candidate as selector
from fusion_controller import FusionController, build_frozen_reference
from verify_fusion_clone import _generation_contents, _reference_options, gate_reference


def test_speed_normalized_hydro_effort_uses_two_thrusters_and_clamps_speed():
    # At 0.6 m/s, total drag is 1.8 N. At 0.1 m/s, it is 0.15 N.
    steady = phase_b.hydro_steady_energy_per_meter
    normalize = phase_b.speed_normalized_energy_per_meter
    assert steady(0.6, -1, -10 / 3) == pytest.approx(2.7)
    assert steady(-5, -1, -5) == pytest.approx(0.1125)
    assert normalize(31, 0) == pytest.approx(31)
    assert normalize(10, -0.4, xu=-2, xuu=-5) == pytest.approx(250 / 3)
    assert normalize(10, -20, xu=-2, xuu=-5) == pytest.approx(240)


@pytest.fixture
def unbiased_cruise_rows():
    base = dict(
        success_pct=100, solver_failure_ticks=0, solver_ms_mean=0.8, along_track_progress_m=46,
        signed_surge_error_mps=0.05, energy_per_meter=80, cross_track_rmse_m=0.10,
        diff_mode_l2_dt=500, opposing_thrust_fraction=0.2, tv_per_step=0.7,
    )
    current = dict(
        base, along_track_progress_m=40, signed_surge_error_mps=-0.03, energy_per_meter=60,
        cross_track_rmse_m=0.08, diff_mode_l2_dt=400, opposing_thrust_fraction=0.3, tv_per_step=0.5,
    )
    candidate = dict(
        current, along_track_progress_m=42, signed_surge_error_mps=0.004, energy_per_meter=65,
        cross_track_rmse_m=0.073, diff_mode_l2_dt=399, opposing_thrust_fraction=0.29, tv_per_step=0.57,
    )
    regimes, e0, e2 = (
        {name: dict(row) for name in phase_b.CALIBRATION_REGIMES} for row in (candidate, base, current)
    )
    # R0 uses normalized DM or absolute DM and does not gate opposing fraction.
    regimes["R0_clean"].update(diff_mode_l2_dt=415, opposing_thrust_fraction=0.4)
    return regimes, e0, e2


def test_unbiased_cruise_gate_passes_with_lower_progress_than_overspeed_baseline(unbiased_cruise_rows):
    checks = phase_b.gate_checks(*unbiased_cruise_rows)
    assert phase_b._failed_checks(checks) == []


@pytest.mark.parametrize(
    ("name", "target", "overrides", "failure"),
    [
        ("R0_clean", 0, {"signed_surge_error_mps": 0.00501}, "clean_surge_within_limit"),
        ("R0_clean", 0, {"along_track_progress_m": 39.99}, "clean_progress_vs_e2"),
        ("R0_clean", 0, {"energy_per_meter": 68.01}, "clean_norm_energy_vs_e2"),
        # The candidate still passes the 15% raw saving criterion in this case.
        ("R0_clean", 2, {"signed_surge_error_mps": 0.0}, "clean_norm_energy_vs_e2"),
        ("R0_clean", 0, {"cross_track_rmse_m": 0.077}, "R0_clean.cte_vs_e2"),
        ("R2_wrench_strong", 0, {"diff_mode_l2_dt": 400}, "R2_wrench_strong.dm_and_opposing_vs_e2"),
        ("R5_combined_harsh", 0, {"opposing_thrust_fraction": 0.3}, "R5_combined_harsh.dm_and_opposing_vs_e2"),
        ("R4_combined_nominal", 0, {"tv_per_step": 0.5751}, "R4_combined_nominal.tv_within_limit"),
        ("R4_combined_nominal", 1, {"tv_per_step": 0.57}, "R4_combined_nominal.tv_within_limit"),
        ("R4_combined_nominal", 0, {"solver_ms_mean": 1.5}, "solver_ms_below_limit"),
        ("R4_combined_nominal", 0, {"solver_failure_ticks": 1}, "all_episodes_successful"),
    ],
)
def test_unbiased_cruise_gate_failures(unbiased_cruise_rows, name, target, overrides, failure):
    unbiased_cruise_rows[target][name].update(overrides)
    assert failure in phase_b._failed_checks(phase_b.gate_checks(*unbiased_cruise_rows))


def test_unbiased_cruise_grid_balances_lead_gain_and_penalty():
    grid = phase_b.coarse_grid()
    assert len(set(grid)) == len(grid) == 48
    assert phase_b.Weights(30, 85, 0.06, 0.20, 0.85, 0.70, 0.26) in grid
    assert {(w.q_lag, w.q_ct) for w in grid} == {(25, 75), (25, 80), (30, 80), (30, 85)}
    assert {(w.r_cm, w.r_dm) for w in grid} == {(0.06, 0.18), (0.06, 0.20), (0.08, 0.20)}
    for lead in (0.25, 0.26, 0.27, 0.28):
        for gain in (0.85, 1.0):
            for rd in (0.70, 0.75):
                assert sum((w.reference_lead_s, w.drag_ff_gain, w.rd) == (lead, gain, rd) for w in grid) == 3


@pytest.mark.parametrize(("eligible_count", "expected_ids"), [
    (16, [0, 1, 2, 3, 4, 5, 8, 9, 10, 11, 6, 7]),
    (8, list(range(8))),
    (0, []),
])
def test_stage2_shortlist_combines_both_rankings_and_backfills(eligible_count, expected_ids):
    energy_order = (4, 5, 8, 9, 10, 11, 6, 7, 0, 1, 2, 3, 12, 13, 14, 15)
    stage1 = [
        {"id": index, "eligible": index < eligible_count, "rank": (index,),
         "mean_norm_energy_plus_cte_ratio_vs_e2": energy_order.index(index)}
        for index in reversed(range(16))
    ]
    assert [row["id"] for row in phase_b.stage2_shortlist(stage1)] == expected_ids


@pytest.mark.parametrize(("v2", "e0", "e2", "passes"), [
    (-0.010, 0.011, -0.012, True),
    (0.01001, 0.020, 0.020, False),
    (0.006, -0.006, 0.010, False),
    (0.006, 0.010, -0.006, False),
    (-0.006, 0.005, -0.010, False),
    (0.006, 0.010, -0.005, False),
    (0.0, 0.0, 0.010, False),
    (None, 0.010, 0.010, False),
    (0.006, 0.010, None, False),
])
def test_heldout_surge_cap_requires_strict_reduction_against_each_baseline(v2, e0, e2, passes):
    assert phase_b.MAX_SURGE_ERROR == 0.005
    assert gate2_report.HELDOUT_MAX_SURGE_ERROR == 0.010
    assert gate2_report.heldout_surge_passes(v2, e0, e2) is passes


@pytest.mark.parametrize(("split", "seed_offsets", "count", "frozen_lead", "row_count"), [
    ("calibration", [0], 12, 0.25, 10),
    ("final_test", [0, 1, 2], 36, 0.26, 12),
])
def test_pareto_schema_round_trips_and_renders_reference_rows(
    tmp_path, unbiased_cruise_rows, split, seed_offsets, count, frozen_lead, row_count,
):
    _, e0, e2 = unbiased_cruise_rows
    hydro = {"u_nom": 0.6, "xu": -2.272063, "xuu": -11.571784}
    selected = {"weights": {"reference_lead_s": frozen_lead}, "contract": {"sha256": "frozen"}}
    leads = phase_b.pareto_leads(frozen_lead)
    assert leads == sorted({0.10, 0.15, 0.20, 0.25, 0.30, frozen_lead})
    metadata = {
        "split": split, "seed_offsets": seed_offsets, "episodes_per_arm_regime": count,
        "hydro_params": hydro, "arms": {phase_b.ARM: {}}, "artifacts": {"contract": selected["contract"]},
        "regimes": phase_b.COARSE_REGIMES, "reference_leads_s": leads,
        "smoke": False, "ticks": phase_b.robustness.DEFAULT_TICKS, "plant_profile_mode": "manifest",
    }
    references = {}
    rows = []
    for regime in phase_b.COARSE_REGIMES:
        references[regime] = {
            name: dict(row[regime], episodes=count,
                       energy_per_meter_speed_norm=phase_b._normalized_energy(row[regime], **hydro))
            for name, row in (("E0_base", e0), ("E2_current", e2))
        }
        for lead in leads:
            values = dict(
                references[regime]["E2_current"], reference_lead_s=lead, regime=regime,
                contract_sha256="frozen" if lead == frozen_lead else "sweep",
            )
            rows.append({key: values[key] for key in phase_b.PARETO_FIELDS})
    sweep = tmp_path / "pareto_sweep"
    phase_b._write_pareto(sweep, {"schema": phase_b.PARETO_SCHEMA, "metadata": metadata, "rows": rows})
    doc = json.loads(sweep.with_suffix(".json").read_text())
    with sweep.with_suffix(".csv").open(newline="") as file:
        csv_rows = list(csv.DictReader(file))
    assert list(csv_rows[0]) == list(phase_b.PARETO_FIELDS)
    assert len(csv_rows) == len(doc["rows"]) == row_count
    calibration = {"metadata": {"hydro_params": hydro}, "selected": selected}
    rendered = gate2_report._pareto_table(doc, split, calibration, references)
    assert all(label in rendered for label in ("E/m_norm", "E0_base", "E2_current", "E2_v2 frozen"))
    assert rendered.count("E2_v2 frozen") == 2
    doc["rows"][0][phase_b.NORM_ENERGY_KEY] += 1
    with pytest.raises(ValueError, match=f"invalid {split} Pareto"):
        gate2_report._pareto_table(doc, split, calibration, references)


def test_signed_surge_error_uses_nearest_projected_profile_sample():
    path = np.array([[0., 0., 0.], [2., 0., 0.], [4., 0., 0.]])
    profile = np.array([[0.5, 0., 0.], [0.8, 0., 0.], [1.2, 0., 0.]])
    states = np.array([[0.4, 0.1, 0., 0.7], [1.7, 0.3, 0., 0.5], [3.6, 0.2, 0., 1.6]])
    values = metrics.path_polyline_metrics(states, path, profile)
    errors = np.array([0.2, -0.3, 0.4])
    assert values["signed_surge_error_mps"] == pytest.approx(errors.mean())
    assert values["speed_rmse_mps"] == pytest.approx(np.sqrt(np.mean(errors ** 2)))
    assert values["along_track_progress_m"] == pytest.approx(3.6)
    assert math.isnan(metrics.path_polyline_metrics(states, path)["signed_surge_error_mps"])


def test_active_energy_policy_matches_runner_defaults_and_artifacts() -> None:
    model_dir = fusion.RUNNER.parent.parent / "model"
    profile = json.loads((model_dir / "scheme_a_active_energy_policy.json").read_text(encoding="utf-8"))
    assert profile["schema"] == "scheme-a-active-energy-policy-v1"
    assert profile["selected_arm"] == "gp_v7_v6_s4dr_l005_curv"
    assert profile["contract_file"] == "contract_controlled_sim_energy.json"
    contract_path = model_dir / profile["contract_file"]
    assert metrics.sha256_file(contract_path) == profile["contract_sha256"]
    for key in ("gp_snapshot", "ppo_model", "ppo_manifest"):
        assert metrics.sha256_file(Path(profile[key])) == profile[f"{key}_sha256"]

    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    for key in ("reference_projection_mode", "reference_lead_s", "Q", "Qf_scale", "R", "Rd"):
        assert profile[key] == contract[key]
    assert profile["obs_contract_version"] == ppo_proposal_node.OBS_CONTRACT_VERSION
    assert tuple(profile["lookahead_m"]) == ppo_proposal_node.DEFAULT_LOOKAHEAD
    assert profile["lambda_pi"] == 0.005
    assert profile["equivariant_z2_se2"] is True
    assert profile["gate"] == {
        "gate_mode": "curv_err",
        "gate_min_kappa": 0.05,
        "gate_min_cte": 0.02,
        "gate_min_psi": 0.04,
        "gate_near_points": 4,
    }
    for factory in (fusion_env.FusionTrackingEnv, fusion_env.make_fusion_env):
        assert inspect.signature(factory).parameters["lambda_pi"].default == profile["lambda_pi"]

    spec = importlib.util.spec_from_file_location("run_scheme_a_closed_loop", fusion.RUNNER)
    runner = importlib.util.module_from_spec(spec)
    # The archived runner prepends its learning directory during import.
    with patch.object(sys, "path", sys.path.copy()):
        spec.loader.exec_module(runner)
    args = runner.build_parser().parse_args([
        "--scenario", "pre_switch",
        "--out", "run",
        "--install-root", str(fusion.INSTALL_ROOT),
        "--contract", str(contract_path),
        "--contract-hash", profile["contract_sha256"],
        "--plan", str(fusion.PLAN),
        "--plan-sha256", metrics.sha256_file(fusion.PLAN),
        "--source-hashes", "source_hashes.json",
    ])
    assert Path(args.ppo_model).resolve() == Path(profile["ppo_model"]).resolve() == ppo_proposal_node.DEFAULT_MODEL_PATH.resolve()
    assert Path(args.ppo_manifest).resolve() == Path(profile["ppo_manifest"]).resolve() == ppo_proposal_node.DEFAULT_MANIFEST_PATH.resolve()
    assert args.lambda_pi == 0.0
    assert args.ppo_gate_mode == "none"
    assert args.ppo_lookahead == ""
    assert not args.ppo_proposal


@pytest.mark.parametrize("lead, effective", [(0.0, 0.0), (0.1, 0.1), (None, 0.4), (-1.0, 0.4)])
def test_polyline_time_interpolates_nearest_segment_and_time_lead(lead, effective):
    state = np.array([2.25, 0.5, 0, 0, 0, 0])
    path = np.array([[0, 0, 0], [2, 0, 0], [2, 2, 0]])
    profile = np.array([[1, 0, 0, 0], [2, 0, 0, 2], [4, 0, 2, 3]])
    ref = build_frozen_reference(
        state, path, profile, N=1, projection_mode="polyline_time", lead_s=lead,
    )
    y = np.array([0.5, 0.9]) + 2.0 * effective
    np.testing.assert_allclose(ref, [[2, 2], y, [0, 0], 2 + y, [0, 0], y],
                               rtol=0, atol=1e-14)
    discrete = build_frozen_reference(state, path, profile, N=1)
    np.testing.assert_array_equal(discrete, [[2, 2], [2, 2], [0, 0], [4, 4], [0, 0], [2, 2]])


def test_polyline_time_clamps_endpoints_and_keeps_earlier_ties():
    path = np.array([[0, 0, 0], [0, 0, 0], [2, 0, 0]])
    profile = np.array([[1, 0, 0, 0], [2, 0, 0, 1], [4, 0, 0, 3]])
    state = np.array([-1.0, 0, 0, 0, 0, 0])
    start = build_frozen_reference(state, path, profile, N=0,
                                   projection_mode="polyline_time", lead_s=0.1)
    np.testing.assert_array_equal(start[:, 0], [0, 0, 0, 1.1, 0, 0])
    state[0] = 4.0
    end = build_frozen_reference(state, path, profile, N=1,
                                 projection_mode="polyline_time", lead_s=0.1)
    np.testing.assert_array_equal(end[[0, 3], :], [[2, 2], [4, 4]])

    # Both segments project exactly onto x=1.5, with different profile times.
    path = np.array([[0, 0, 0], [2, 0, 0], [0, 0, 0]])
    state[0] = 1.5
    tied = build_frozen_reference(state, path, profile, N=0,
                                  projection_mode="polyline_time", lead_s=0.0)
    np.testing.assert_array_equal(tied[[0, 3], 0], [1.5, 1.75])


def test_polyline_time_unwraps_heading_and_falls_back_without_profile():
    path = np.array([[0, 0, math.pi - 0.2], [2, 0, -math.pi + 0.2]])
    profile = np.array([[1, 0, 0, 0], [2, 0, 0, 1]])
    state = np.array([0.8, 0, math.pi - 0.3, 0, 0, 0])
    ref = build_frozen_reference(state, path, profile, N=2, dt=0.25,
                                 projection_mode="polyline_time", lead_s=0.1)
    np.testing.assert_allclose(ref[2], [math.pi, math.pi + 0.1, math.pi + 0.2],
                               rtol=0, atol=1e-14)
    fallback = build_frozen_reference(state, path, profile[:1], N=1,
                                      projection_mode="polyline_time", lead_s=0.1)
    np.testing.assert_array_equal(fallback[[0, 3], :], [[2, 2], [0.6, 0.6]])
    np.testing.assert_allclose(fallback[2], [math.pi + 0.2] * 2, rtol=0, atol=1e-14)
    single = build_frozen_reference(state, path[:1], profile[:1], N=0,
                                    projection_mode="polyline_time", lead_s=0.1)
    assert single[3, 0] == 0.6


@pytest.mark.parametrize("mode, lead", [("unknown", 0.0), ("polyline_time", -0.1),
                                       ("polyline_time", math.nan), ("discrete_offset", math.inf)])
def test_polyline_time_rejects_invalid_options(mode, lead):
    with pytest.raises(ValueError):
        build_frozen_reference(np.zeros(6), np.empty((0, 3)), None,
                               projection_mode=mode, lead_s=lead)


@pytest.fixture
def figure_eight():
    path = np.array([[-2, -2, 0], [-1, -1, 0], [0, 0, 0], [1, 1, 0], [2, 1, 0],
                     [2, -1, 0], [1, -1, 0], [0, 0, 0], [-1, 1, 0], [-2, 1, 0], [-2, -2, 0]])
    profile = np.zeros((len(path), 4))
    profile[:, 0] = 0.6
    profile[:, 3] = np.arange(len(path))
    return path, profile


@pytest.mark.parametrize("mode", ["discrete_offset", "polyline_time"])
def test_reference_window_keeps_the_local_figure_eight_branch(figure_eight, mode):
    path, profile = figure_eight
    state = np.zeros(6)
    opts = dict(N=1, dt=0.25, offset=1, projection_mode=mode, lead_s=0.0)
    legacy = build_frozen_reference(state, path, profile, **opts)
    global_ref, global_index = build_frozen_reference(
        state, path, profile, **opts, search_start_index=-1, return_nearest=True,
    )
    local, nearest = build_frozen_reference(
        state, path, profile, **opts, search_start_index=6,
        search_window_back=0, search_window_ahead=2, return_nearest=True,
    )
    assert global_index == 2 and nearest == 7
    assert global_ref.tobytes() == legacy.tobytes()
    assert legacy[0, 1] == (0.25 if mode == "polyline_time" else 1.25)
    assert local[0, 1] == -legacy[0, 1]


def test_controller_retains_reference_progress_until_reset(figure_eight):
    path, profile = figure_eight
    solver = Mock()
    solver.solve.return_value = np.zeros(2), 0.0
    solver.get_prediction.return_value = np.zeros((6, 21)), np.zeros((2, 20))
    controller = FusionController(
        solver, projection_mode="polyline_time", lead_s=0.0, monotonic_window=True,
        search_window_back=0, search_window_ahead=2,
    )
    state = np.zeros(6)
    state[:2] = (1, -1)
    controller.step(state, path, profile, np.zeros(2), np.zeros(2), 0.0)
    state[:2] = 0
    _, local = controller.step(state, path.copy(), profile, np.zeros(2), np.zeros(2), 0.0)
    controller.reset_warmstart()
    _, reset = controller.step(state, path, profile, np.zeros(2), np.zeros(2), 0.0)
    assert local["reference"][0, 1] < 0
    assert reset["reference"][0, 1] > 0


def test_clone_rebuilds_the_logged_reference_window(figure_eight):
    path, profile = figure_eight
    state = np.zeros(6)
    ref, nearest = build_frozen_reference(
        state, path, profile, projection_mode="polyline_time", lead_s=0.0,
        search_start_index=6, search_window_back=0, search_window_ahead=2, return_nearest=True,
    )
    job = {"job_id": 7, "target_tick": 12, "reference": ref.T.flatten(), "target_state": state}
    evidence = {"nearest_index": nearest, "job": {"reference_search_start_index": 6}}
    options = dict(monotonic_window=True, window_back=0, window_ahead=2)
    assert gate_reference([{"job": job}], path, profile, 2, 0.6, "polyline_time", 0.0,
                          {7: evidence}, **options)["passed"]
    assert not gate_reference([{"job": job}], path, profile, 2, 0.6, "polyline_time", 0.0,
                              **options)["passed"]


def test_clone_gate_checks_logged_projection_and_uses_controlled_sim_weights(tmp_path):
    contract = {
        "schema": "p1-execution-contract-v2-sim", "qualification": "controlled_sim",
        "reference_projection_mode": "polyline_time", "reference_lead_s": 0.1,
        "Q": [35, 35, 60, 25, 1, 8], "R": [0.07, 0.08], "Rd": [0.6, 0.6], "Qf_scale": 9,
        "drag_ff_gain": 1.0,
    }
    _write_json(tmp_path / "plan.json", {"activation_plan": [
        {"generation": 1, "content": "M0"}, {"generation": 2, "content": "M1"},
        {"generation": 3, "content": "M0"},
    ]})
    contents = _generation_contents(contract, tmp_path)
    assert contents[1] == contents[3]
    assert contents[2][19:] == contents[1][19:] == [35, 35, 60, 25, 1, 8, 0.07, 0.08, 0.6, 0.6, 9, 1]
    assert [i for i, (a, b) in enumerate(zip(contents[1], contents[2])) if a != b] == [0, 9, 13]
    assert [contents[2][i] for i in (0, 9, 13)] == [15.0, -2.4, -4.4]
    diagnostic = {**contract, "schema": "p1-execution-contract-v2"}
    assert _generation_contents(diagnostic, tmp_path)[1][19:] == [
        20, 20, 50, 8, 1, 8, 0.05, 0.05, 0.2, 0.2, 8, 0.0,
    ]
    assert _reference_options(diagnostic) == ("discrete_offset", None)

    state = np.array([0.8, 0, 0, 0, 0, 0])
    path = np.array([[0, 0, 0], [2, 0, 0]])
    profile = np.array([[1, 0, 0, 0], [2, 0, 0, 1]])
    mode, lead = _reference_options(contract)
    ref = build_frozen_reference(state, path, profile, projection_mode=mode, lead_s=lead)
    job = {"job_id": 7, "target_tick": 12, "reference": ref.T.flatten(), "target_state": state}
    logged = {"reference_mode": "profile_time", "job": {
        "reference_projection_mode": mode, "reference_lead_s": lead,
    }}
    assert gate_reference([{"job": job}], path, profile, 2, 0.6, mode, lead, {7: logged})["passed"]
    logged["job"]["reference_projection_mode"] = "discrete_offset"
    result = gate_reference([{"job": job}], path, profile, 2, 0.6, mode, lead, {7: logged})
    assert not result["passed"]
    assert result["first_metadata_mismatch_tick"] == 12


def _write_json(path: Path, document: dict) -> None:
    path.write_text(json.dumps(document), encoding="utf-8")


@pytest.mark.parametrize(("options", "mode", "lead"), [
    ({}, "discrete_offset", None),
    ({"reference_projection_mode": "polyline_time", "reference_lead_s": 0.1}, "polyline_time", 0.1),
    ({"reference_monotonic_window": True, "reference_window_back": 0, "reference_window_ahead": 3},
     "discrete_offset", None),
])
def test_fusion_env_uses_contract_reference_and_nominal_hydro(tmp_path, monkeypatch, options, mode, lead):
    contract = tmp_path / "contract.json"
    _write_json(contract, {"hydro": {"Xu": -3.0, "Xuu": -13.0}, **options})
    solver = Mock()
    gp_snapshot = tmp_path / "gp.json"
    gp_loader = Mock()
    monkeypatch.setattr(fusion_env, "_FUSION_IMPORTS", {
        "FusionController": FusionController, "FusionSolver": solver, "load_pooled_gp": gp_loader,
    })

    env = fusion_env.FusionTrackingEnv(
        contract_path=contract, gp_snapshot=gp_snapshot, use_mode_energy=True,
        drag_ff_gain=1.0, hydro_dr_frac=0.2,
    )
    solver.from_contract.assert_called_once_with(contract, lib_path=None)
    gp_loader.assert_called_once_with(gp_snapshot)
    assert env.lambda_pi == 0.005
    assert env.controller.projection_mode == mode
    assert env.controller.lead_s == lead
    assert env.controller.monotonic_window == options.get("reference_monotonic_window", False)
    assert env.controller.search_window_back == options.get("reference_window_back", 5)
    assert env.controller.search_window_ahead == options.get("reference_window_ahead", 60)
    assert env.controller.hydro is env._base.base_hydro is env.model.params is env.base_hydro
    assert (env.cost_params.ff_xu, env.cost_params.ff_xuu) == (-3.0, -13.0)

    env.reset(seed=42)
    assert (env.model.params.Xu, env.model.params.Xuu) != (-3.0, -13.0)
    assert (env.cost_params.ff_xu, env.cost_params.ff_xuu) == (-3.0, -13.0)


@pytest.mark.parametrize(("field", "value"), [
    ("reference_projection_mode", "unknown"),
    ("reference_lead_s", -0.1),
    ("reference_lead_s", 2.1),
    ("reference_lead_s", math.nan),
    ("reference_lead_s", None),
    ("reference_monotonic_window", 1),
    ("reference_window_back", -1),
    ("reference_window_ahead", 0),
])
def test_fusion_env_rejects_invalid_contract_reference(tmp_path, monkeypatch, field, value):
    contract = tmp_path / "contract.json"
    _write_json(contract, {"hydro": {}, field: value})
    fusion_modules = Mock()
    monkeypatch.setattr(fusion_env, "_fusion_modules", fusion_modules)
    with pytest.raises(ValueError, match=field):
        fusion_env.FusionTrackingEnv(contract_path=contract, gp_snapshot=tmp_path / "gp.json")
    fusion_modules.assert_not_called()


@pytest.fixture
def synthetic_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, list[dict]]:
    _write_json(tmp_path / "run.json", {"run_id": "synthetic"})
    _write_json(tmp_path / "check.json", {"run_id": "synthetic", "verdict": "PASS"})
    (tmp_path / "scenario_path.txt").write_text("0 0 0 0\n4 0 0 1\n", encoding="utf-8")
    (tmp_path / "scenario_profile.txt").write_text("0 0 0 0\n0 0 0 1\n", encoding="utf-8")
    admitted: list[dict] = []
    monkeypatch.setattr(metrics, "extract_run", lambda *args, **kwargs: SimpleNamespace(admitted=admitted))
    return tmp_path, admitted


@pytest.mark.parametrize("progress_m", [4.0, 0.0])
def test_energy_metrics(synthetic_run: tuple[Path, list[dict]], progress_m: float) -> None:
    run_dir, admitted = synthetic_run
    for tick, thrust in enumerate(([4.0, 4.0], [2.0, -2.0], [0.0, 2.0]), start=1):
        x = [progress_m * tick / 3, 0.0, 0.0, 0.0, 0.0, 0.0]
        admitted.append({"tick": tick, "q_exec": thrust, "x_start": x, "x_end": x,
                         "y_k": [0.0] * 3, "z_k": [0.0] * 5})

    run = metrics.evaluate_closed_loop_run(run_dir, reuse_verified_check_json=True)
    effort = run["control_effort"]
    assert run["geometric_tracking"]["along_track_progress_m"] == progress_m
    assert effort["tv_per_step"] == 7.0
    assert effort["tv_total"] == 14.0
    assert effort["thrust_l2_dt"] == pytest.approx(44 * metrics.DT_S)
    assert effort["common_mode_l2_dt"] == pytest.approx(34 * metrics.DT_S)
    assert effort["diff_mode_l2_dt"] == pytest.approx(10 * metrics.DT_S)
    assert effort["common_mode_l2_dt"] + effort["diff_mode_l2_dt"] == pytest.approx(effort["thrust_l2_dt"])
    assert effort["energy_per_meter"] == pytest.approx(44 * metrics.DT_S / max(progress_m, 1e-6))
    assert effort["diff_mode_fraction"] == pytest.approx(10 / 44)
    assert effort["opposing_thrust_fraction"] == pytest.approx(1 / 3)

    legacy = {**run, "control_effort": {key: effort[key] for key in ("tv_per_step", "tv_total", "thrust_l2_dt")}}
    mixed_summary = fusion._aggregate_arm([run, legacy])
    legacy_summary = fusion._aggregate_arm([legacy])
    for key in ("energy_per_meter", "common_mode_l2_dt", "diff_mode_l2_dt", "diff_mode_fraction"):
        assert mixed_summary[key] == {"mean": effort[key]}
        assert legacy_summary[key] == {"mean": None}


def test_empty_run_has_zero_control_effort(synthetic_run: tuple[Path, list[dict]]) -> None:
    run_dir, _ = synthetic_run
    result = metrics.evaluate_closed_loop_run(run_dir, reuse_verified_check_json=True)
    assert result["control_effort"] == dict.fromkeys([
        "tv_per_step", "tv_total", "thrust_l2_dt", "energy_per_meter", "common_mode_l2_dt",
        "diff_mode_l2_dt", "diff_mode_fraction", "opposing_thrust_fraction",
    ], 0.0)


@pytest.fixture
def cached_episode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    contract = tmp_path / "first_contract.json"
    source_hashes = tmp_path / "source_hashes.json"
    plan = tmp_path / "plan.json"
    _write_json(contract, {"revision": 1})
    _write_json(source_hashes, {})
    _write_json(plan, {})
    monkeypatch.setattr(fusion, "PLAN", plan)
    run_dir = tmp_path / "episode"
    run_dir.mkdir()
    (run_dir / "contract.json").write_bytes(contract.read_bytes())
    _write_json(run_dir / "run.json", {"run_id": "cached"})
    _write_json(run_dir / "check.json", {"run_id": "cached", "verdict": "PASS"})
    cache = {
        "source_hashes_sha256": metrics.sha256_file(source_hashes),
        "run_json_sha256": metrics.sha256_file(run_dir / "run.json"),
        "contract_sha256": metrics.sha256_file(contract),
        "gp_keys": [],
        "metrics": {"checker_passed": True, "decisions_total": 3, "control_effort": {"energy_per_meter": 1.0}},
    }
    cache_path = run_dir / "eval_cache_v2.json"
    _write_json(cache_path, cache)
    domains: queue.Queue[int] = queue.Queue()
    domains.put(91)
    kwargs = dict(run_dir=run_dir, ep={"episode_name": "test", "maneuver": "straight", "seed": 0,
                                      "plant_model_file": tmp_path / "plant.json"},
                  stop_decisions=3, domain_queue=domains, gp_models={}, source_hashes=source_hashes,
                  max_attempts=1)
    return SimpleNamespace(contract=contract, cache=cache, cache_path=cache_path, kwargs=kwargs)


@pytest.mark.parametrize("same_path", [False, True])
def test_run_episode_invalidates_changed_contract(
    cached_episode: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, same_path: bool,
) -> None:
    episode = cached_episode
    runner = Mock()
    evaluate = Mock(return_value={**episode.cache["metrics"], "control_effort": {"energy_per_meter": 2.0}})
    monkeypatch.setattr(fusion.subprocess, "run", runner)
    monkeypatch.setattr(fusion, "evaluate_closed_loop_run", evaluate)
    assert fusion._run_episode(**episode.kwargs, contract_path=episode.contract)["reused"]
    runner.assert_not_called()
    evaluate.assert_not_called()

    changed_contract = episode.contract if same_path else episode.contract.with_name("second_contract.json")
    _write_json(changed_contract, {"revision": 2})
    expected_sha = metrics.sha256_file(changed_contract)

    def fake_runner(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        assert cmd[cmd.index("--contract") + 1] == str(changed_contract)
        assert cmd[cmd.index("--contract-hash") + 1] == expected_sha
        run_dir = Path(cmd[cmd.index("--out") + 1])
        run_dir.mkdir()
        (run_dir / "contract.json").write_bytes(changed_contract.read_bytes())
        _write_json(run_dir / "run.json", {"run_id": "fresh"})
        _write_json(run_dir / "check.json", {"run_id": "fresh", "verdict": "PASS"})
        return SimpleNamespace(returncode=0)

    runner.side_effect = fake_runner
    fresh = fusion._run_episode(**episode.kwargs, contract_path=changed_contract)
    assert fresh["reused"] is False
    assert fresh["control_effort"]["energy_per_meter"] == 2.0
    assert json.loads(episode.cache_path.read_text())["contract_sha256"] == expected_sha
    assert evaluate.call_args.kwargs["contract_path"] == changed_contract
    assert fusion._run_episode(**episode.kwargs, contract_path=changed_contract)["reused"]
    runner.assert_called_once()
    evaluate.assert_called_once()


@pytest.mark.parametrize(("old_options", "new_options"), [
    ({}, {"gate_mode": "curv_err"}),
    ({"gate_mode": "curv_err"}, {}),
    ({"gate_mode": "curv_err"}, {"gate_mode": "curv_err_cmcap"}),
    *[({"gate_mode": "curv_err_cmcap"}, {"gate_mode": "curv_err_cmcap", field: value})
      for field, value in {
          "gate_min_kappa": 0.08, "gate_min_cte": 0.03, "gate_min_psi": 0.05,
          "gate_near_points": 3, "gate_cm_cap_margin": 0.6, "gate_u_lag_allow": 0.04,
      }.items()],
])
def test_run_episode_invalidates_changed_gate(cached_episode, monkeypatch, old_options, new_options):
    episode = cached_episode
    run_dir = episode.kwargs["run_dir"]

    def write_run(options: dict) -> None:
        ppo = {"enabled": True, "lambda_pi": 0.001}
        if options:
            ppo["gate"] = {**ppo_proposal_node.GATE_DEFAULTS, **options}
        _write_json(run_dir / "run.json", {"run_id": "gate-test", "ppo_proposal": ppo})
        _write_json(run_dir / "check.json", {"run_id": "gate-test", "verdict": "PASS"})

    write_run(old_options)
    episode.cache["run_json_sha256"] = metrics.sha256_file(run_dir / "run.json")
    _write_json(episode.cache_path, episode.cache)

    def fake_runner(cmd, **kwargs):
        expected_gate = {**ppo_proposal_node.GATE_DEFAULTS, **new_options} if new_options else {}
        for field in ppo_proposal_node.GATE_DEFAULTS:
            flag = "--ppo-" + field.replace("_", "-")
            if field in expected_gate:
                assert cmd[cmd.index(flag) + 1] == str(expected_gate[field])
            else:
                assert flag not in cmd
        run_dir.mkdir()
        (run_dir / "contract.json").write_bytes(episode.contract.read_bytes())
        write_run(new_options)
        return SimpleNamespace(returncode=0)

    runner = Mock(side_effect=fake_runner)
    evaluate = Mock(return_value={**episode.cache["metrics"]})
    monkeypatch.setattr(fusion.subprocess, "run", runner)
    monkeypatch.setattr(fusion, "evaluate_closed_loop_run", evaluate)
    kwargs = dict(episode.kwargs, contract_path=episode.contract, ppo_proposal=True, lambda_pi=0.001)
    assert fusion._run_episode(**kwargs, **old_options)["reused"] is True
    runner.assert_not_called()
    evaluate.assert_not_called()
    assert fusion._run_episode(**kwargs, **new_options)["reused"] is False
    assert fusion._run_episode(**kwargs, **new_options)["reused"] is True
    runner.assert_called_once()
    evaluate.assert_called_once()


@pytest.mark.parametrize("missing_field", ["contract_sha256", "energy_per_meter"])
def test_run_episode_refreshes_legacy_cache_without_runner(
    cached_episode: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, missing_field: str,
) -> None:
    episode = cached_episode
    current_metrics = {**episode.cache["metrics"], "control_effort": {"energy_per_meter": 3.0}}
    if missing_field == "contract_sha256":
        del episode.cache[missing_field]
    else:
        del episode.cache["metrics"]["control_effort"][missing_field]
    _write_json(episode.cache_path, episode.cache)
    runner = Mock(side_effect=AssertionError("should reuse the checked run"))
    evaluate = Mock(return_value=current_metrics)
    monkeypatch.setattr(fusion.subprocess, "run", runner)
    monkeypatch.setattr(fusion, "evaluate_closed_loop_run", evaluate)

    refreshed = fusion._run_episode(**episode.kwargs, contract_path=episode.contract)
    assert refreshed["reused"] is True
    evaluate.assert_called_once_with(
        episode.kwargs["run_dir"], source_hashes=episode.kwargs["source_hashes"],
        gp_models_by_sha={}, reuse_verified_check_json=True, contract_path=episode.contract,
    )
    cache = json.loads(episode.cache_path.read_text())
    assert cache["contract_sha256"] == metrics.sha256_file(episode.contract)
    assert cache["metrics"]["control_effort"]["energy_per_meter"] == 3.0
    runner.assert_not_called()


def test_run_batch_accepts_contract_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    default_contract = tmp_path / "default.json"
    override_contract = tmp_path / "override.json"
    run_episode = Mock(return_value={"geometric_tracking": {"cross_track_rmse_m": 0.25},
                                     "latency_ms": {"freeze_to_publish_e2e": {"p95": 1.0}}})
    monkeypatch.setattr(r2, "_run_episode", run_episode)
    monkeypatch.setattr(r2, "_extract_run_telemetry", lambda path: {})
    ep = {"episode_name": "straight"}
    r2._run_batch(
        out_dir=tmp_path, tasks=[("default", ep, {"gp": None}),
                                ("override", ep, {"gp": None, "contract": str(override_contract)})],
        arm_names=["default", "override"], gp_models={}, source_hashes=tmp_path / "source_hashes.json",
        workers=1, base_domain_id=91, stop_decisions=3, resume=True, contract_path=default_contract,
    )
    assert [call.kwargs["contract_path"] for call in run_episode.call_args_list] == [
        default_contract, override_contract,
    ]


@pytest.mark.parametrize("override", [False, True])
def test_select_ppo_candidate_forwards_and_records_contract(tmp_path, monkeypatch, override):
    candidates = tmp_path / "candidates.json"
    manifest = tmp_path / "split_manifest.json"
    _write_json(candidates, {"candidates": [{"name": "candidate"}]})
    _write_json(manifest, {"episodes": [{"episode_name": "a", "split": "calibration", "seed": 0}]})
    monkeypatch.setattr(selector, "SPLIT_MANIFEST", manifest)
    monkeypatch.setattr(selector, "_load_r2_gps", lambda: (tmp_path / "pooled.json", {}))
    monkeypatch.setattr(selector.MultiChannelSparseGP, "load", Mock(return_value=SimpleNamespace(snapshot_sha256="gp")))
    ref = {"ep_tag": "s0_a", "checker_passed": True, "control_effort": {"tv_per_step": 1.0}}
    batch = Mock(return_value=({
        selector.REF_ARM: [{**ref, "geometric_tracking": {"cross_track_rmse_m": 0.5}}],
        "gp_candidate": [{**ref, "geometric_tracking": {"cross_track_rmse_m": 0.49}}],
    }, {}))
    monkeypatch.setattr(selector, "_run_batch", batch)

    out = tmp_path / "selection"
    args = ["--candidates", str(candidates), "--out", str(out), "--seeds", "0"]
    expected_contract = fusion.CONTRACT.resolve()
    if override:
        expected_contract = tmp_path / "override.json"
        _write_json(expected_contract, {"test": "override"})
        monkeypatch.chdir(tmp_path)
        args += ["--contract", expected_contract.name]

    assert selector.main(args) == 0
    batch.assert_called_once()
    assert batch.call_args.kwargs["contract_path"] == expected_contract
    doc = json.loads((out / "selection.json").read_text(encoding="utf-8"))
    assert doc["contract"] == str(expected_contract)
    assert doc["contract_sha256"] == metrics.sha256_file(expected_contract)
    assert f"`{expected_contract.name}`" in (out / "selection.md").read_text(encoding="utf-8")


@pytest.mark.parametrize(("flags", "selected"), [
    ([], "expensive"),
    (["--max-delta-e-per-m", "0"], "short"),
    (["--min-progress-ratio", "0.9"], "expensive"),
    (["--max-delta-e-per-m", "0", "--min-progress-ratio", "0.9"], "balanced"),
    (["--max-delta-e-per-m", "-2", "--min-progress-ratio", "0.9"], None),
])
def test_select_ppo_candidate_energy_and_progress_gates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: list[str], selected: str | None,
) -> None:
    candidates_path = tmp_path / "candidates.json"
    manifest_path = tmp_path / "split_manifest.json"
    _write_json(candidates_path, {"candidates": [{"name": name} for name in ("expensive", "short", "balanced")]})
    _write_json(manifest_path, {"episodes": [
        {"episode_name": tag, "split": "calibration", "seed": i} for i, tag in enumerate(("a", "b"))
    ]})

    def runs(cte: float, tv: float, progress: tuple[float, float], energy: tuple[float, float]) -> list[dict]:
        return [
            {"ep_tag": tag, "checker_passed": True,
             "geometric_tracking": {"cross_track_rmse_m": cte, "along_track_progress_m": p},
             "control_effort": {"tv_per_step": tv, "thrust_l2_dt": p * e, "energy_per_meter": e}}
            for tag, p, e in zip(("s0_a", "s0_b"), progress, energy)
        ]

    by_arm = {
        selector.REF_ARM: runs(0.50, 4.0, (8.0, 12.0), (2.0, 4.0)),
        "gp_expensive": runs(0.49, 1.0, (7.5, 12.5), (4.0, 6.0)),
        "gp_short": runs(0.49, 2.0, (5.0, 10.0), (1.0, 3.0)),
        "gp_balanced": runs(0.49, 3.0, (8.0, 10.0), (2.0, 4.0)),
    }
    monkeypatch.setattr(selector, "SPLIT_MANIFEST", manifest_path)
    monkeypatch.setattr(selector, "_load_r2_gps", lambda: (tmp_path / "pooled.json", {}))
    monkeypatch.setattr(selector, "MultiChannelSparseGP",
                        SimpleNamespace(load=lambda path: SimpleNamespace(snapshot_sha256="gp")))
    monkeypatch.setattr(selector, "_run_batch", lambda **kwargs: (by_arm, {}))

    out = tmp_path / "selection"
    assert selector.main(["--candidates", str(candidates_path), "--out", str(out), "--seeds", "0", *flags]) == 0
    doc = json.loads((out / "selection.json").read_text())
    assert doc["selected"] == selected
    optional_gates = {flag[2:].replace("-", "_"): float(value) for flag, value in zip(flags[::2], flags[1::2])}
    assert doc["gates"] == {"delta_cte_mean_max": selector.DELTA_GATE, "ci95_upper_max": selector.CI_UPPER_GATE,
                            **optional_gates}
    balanced = next(record for record in doc["ranking"] if record["name"] == "balanced")
    assert balanced["energy_mean"] == 28.0
    assert balanced["energy_per_meter_mean"] == 3.0
    assert balanced["delta_e_per_m_mean"] == 0.0
    assert balanced["progress_m_mean"] == 9.0
    assert balanced["progress_ratio"] == 0.9
    report = (out / "selection.md").read_text(encoding="utf-8")
    assert "| 28 | 3 | 0 | 9 | 0.9 |" in report
    if selected is None:
        assert "进度门槛" in doc["reason"]
    else:
        assert json.loads((out / "selected" / "selection.json").read_text()) == doc
