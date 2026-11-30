#!/usr/bin/env python3
"""Unit tests for WP-D3 ROS 2 runner wiring, horizon clone verifier, and audit helpers."""
from __future__ import annotations

import importlib.util
import json
import math
from pathlib import Path
import subprocess

import numpy as np
import pytest

from calibrate_phase_b import E2_V2, NORM_ENERGY_KEY
from closed_loop_metrics import DEFAULT_PLAN, sha256_file
from eval_horizon_ppo_v9_benchmark import heldout_base_episodes
from fusion_controller import (
    DualHypothesisGpTrustGate,
    GpTrustGateConfig,
    HorizonShapingAction,
    WorldFrameDOB,
    WorldFrameDOBConfig,
    build_frozen_reference,
    build_gp_rollout_guess,
    load_pooled_gp,
)
from horizon_ppo_v9 import HorizonPolicySnapshot, analytic_d12_base
from maneuver_reference import generate_maneuver_path_and_profile
from probe_horizon_leverage_d0 import curvature_preview
import eval_robustness_ablation as robustness
from run_ros2_v9_audit import (
    ARMS,
    C02,
    D12,
    GP_DOB,
    ROOT,
    RUNNER,
    V9,
    V9_PRIMARY_POLICY,
    aggregate,
    arm_fusion_options,
    build_cases,
    build_d12_analytic_zero_residual_snapshot,
    command_lines,
    horizon_action_summary,
    prepare_plants,
    render_markdown,
    summarize,
)
import verify_fusion_clone as vfc


def _load_runner_module():
    spec = importlib.util.spec_from_file_location("run_scheme_a_closed_loop", RUNNER)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def test_d12_analytic_zero_residual_snapshot_parity(tmp_path: Path):
    out_snap = tmp_path / "d12_zero.json"
    build_d12_analytic_zero_residual_snapshot(V9_PRIMARY_POLICY, out_snap)
    snap = HorizonPolicySnapshot.from_json(out_snap)

    rng = np.random.default_rng(7)
    obs = rng.normal(0.0, 0.5, size=(56,))
    raw = snap.predict_raw_action(obs)
    assert np.max(np.abs(raw)) == 0.0

    # Verify C++ CLI loads the zero-residual snapshot and agrees to <= 1e-12.
    cli = ROOT / "install/scheme_a/usv_research_safety_cpp/lib/usv_research_safety_cpp/p1_horizon_policy_eval_cli"
    state6 = np.array([0.0, 0.0, 0.2, 0.6, -0.05, 0.1], dtype=np.float64)
    path_lines, prof_lines = generate_maneuver_path_and_profile("s_turn", 10.0, seed=3, cruise_speed=0.6)
    path_arr = np.loadtxt(path_lines, dtype=np.float64)
    prof_arr = np.loadtxt(prof_lines, dtype=np.float64)
    kap_arr = curvature_preview(path_arr)
    req = {
        "snapshot_file": str(out_snap),
        "expected_sha256": sha256_file(out_snap),
        "path": path_arr.tolist(),
        "profile": prof_arr.tolist(),
        "steps": [
            {
                "obs_56": [float(v) for v in obs],
                "state6": state6.tolist(),
                "prev_thrust": [2.0, 2.0],
                "trust_diag": {
                    "force_world": [0.4, -1.2],
                    "moment_r": 0.1,
                    "beta_gp": 0.5,
                    "score": 0.0,
                    "last_r0": 0.0,
                    "last_r1": 0.0,
                    "last_d2": 0.0,
                    "last_eps0": [0.0, 0.0, 0.0],
                },
                "gp_step_res": [0.0, 0.0, 0.0],
                "base_lead_s": 0.26,
                "offset": 2,
                "dt": 0.2,
                "cruise": 0.6,
                "projection_mode": "polyline_time",
            }
        ],
    }
    proc = subprocess.run([str(cli)], input=json.dumps(req), text=True, capture_output=True, check=True)
    cpp_step = json.loads(proc.stdout)["steps"][0]
    assert max(abs(x) for x in cpp_step["direct_raw_action"]) == 0.0

    hydro = vfc._hydro_from_contract(json.loads(E2_V2.read_text(encoding="utf-8")))
    trust = DualHypothesisGpTrustGate(
        hydro,
        dob_config=WorldFrameDOBConfig(enabled=True),
        config=GpTrustGateConfig(enabled=True),
    )
    trust.dob_no_gp = WorldFrameDOB.from_wrench_estimate(hydro, [0.4, -1.2, 0.1])
    trust.dob_with_gp = WorldFrameDOB.from_wrench_estimate(hydro, [0.4, -1.2, 0.1])
    expected_base, expected_rho, expected_dlead = analytic_d12_base(
        state6, trust, float(kap_arr[int(cpp_step["prog_idx"])]),
    )
    h_py = snap.raw_to_horizon_action(raw, base_delta_psi=expected_base)
    assert abs(h_py.delta_psi_rad - cpp_step["horizon_action"]["delta_psi_rad"]) <= 1e-12
    assert abs(h_py.rho_eso - expected_rho) <= 1e-12
    assert abs(h_py.delta_lead_s - expected_dlead) <= 1e-12
    assert abs(h_py.delta_n_m) == 0.0
    assert abs(h_py.delta_r_radps) == 0.0


def test_runner_cli_horizon_validation_and_backwards_compatibility(tmp_path: Path):
    runner = _load_runner_module()
    base_argv = [
        "--scenario", "pre_switch",
        "--out", str(tmp_path / "run"),
        "--install-root", str(ROOT / "install/scheme_a/usv_research_safety_cpp/lib/usv_research_safety_cpp"),
        "--contract", str(E2_V2),
        "--contract-hash", sha256_file(E2_V2),
        "--plan", str(DEFAULT_PLAN),
        "--plan-sha256", sha256_file(DEFAULT_PLAN),
        "--source-hashes", str(DEFAULT_PLAN),
    ]
    args = runner.build_parser().parse_args(base_argv)
    assert args.horizon_ppo_enabled is False
    assert args.horizon_policy_file is None
    assert args.horizon_policy_sha256 == ""

    res_missing_trust = subprocess.run(
        ["/usr/bin/python3", str(RUNNER), *base_argv, "--horizon-ppo-enabled",
         "--horizon-policy-file", str(V9_PRIMARY_POLICY)],
        capture_output=True, text=True, check=False,
    )
    assert res_missing_trust.returncode != 0
    assert "requires --gp-trust-enabled" in res_missing_trust.stderr

    res_conflict = subprocess.run(
        ["/usr/bin/python3", str(RUNNER), *base_argv, "--dob-enabled", "--gp-trust-enabled",
         "--ppo-proposal", "--horizon-ppo-enabled", "--horizon-policy-file", str(V9_PRIMARY_POLICY)],
        capture_output=True, text=True, check=False,
    )
    assert res_conflict.returncode != 0
    assert "cannot be combined" in res_conflict.stderr

    res_bad_sha = subprocess.run(
        ["/usr/bin/python3", str(RUNNER), *base_argv, "--dob-enabled", "--gp-trust-enabled",
         "--horizon-ppo-enabled", "--horizon-policy-file", str(V9_PRIMARY_POLICY),
         "--horizon-policy-sha256", "0" * 64],
        capture_output=True, text=True, check=False,
    )
    assert res_bad_sha.returncode != 0
    assert "sha256 mismatch" in res_bad_sha.stderr


def test_verify_fusion_clone_horizon_reference_and_residuals():
    snap = HorizonPolicySnapshot.from_json(V9_PRIMARY_POLICY)
    hcfg = snap.horizon_config()
    contract_doc = json.loads(E2_V2.read_text(encoding="utf-8"))
    hydro = vfc._hydro_from_contract(contract_doc)
    gp = load_pooled_gp(robustness.GP_POOLED)

    path_lines, prof_lines = generate_maneuver_path_and_profile("s_turn", 30.0, seed=5, cruise_speed=0.6)
    path_rows = np.loadtxt(path_lines, dtype=np.float64)
    prof_rows = np.loadtxt(prof_lines, dtype=np.float64)
    kap_arr = curvature_preview(path_rows)

    state6 = np.array([float(path_rows[4, 0]), float(path_rows[4, 1]) - 0.08, float(path_rows[4, 2]) + 0.05, 0.58, -0.04, 0.03])
    anchor = np.array([3.5, 4.2])
    dob_wrench = [0.25, -0.95, 0.12]
    prog_idx = 4
    w_bv = -math.sin(float(state6[2])) * dob_wrench[0] + math.cos(float(state6[2])) * dob_wrench[1]
    base_psi = max(
        -snap.d12_psi_max_rad,
        min(snap.d12_psi_max_rad, snap.d12_k_crab * w_bv + snap.d12_k_kappa * float(kap_arr[prog_idx])),
    )
    raw_act = np.array([0.25, -0.40, 0.15, -0.30], dtype=np.float64)
    h_act = snap.raw_to_horizon_action(raw_act, base_delta_psi=base_psi)
    eff_lead = max(hcfg.min_lead_s, min(hcfg.max_lead_s, 0.26 + h_act.delta_lead_s))

    ref, nearest = build_frozen_reference(
        state6, path_rows, prof_rows, N=20, dt=0.2, offset=2, cruise=0.6,
        projection_mode="polyline_time", lead_s=0.26, return_nearest=True,
        horizon_action=h_act, horizon_config=hcfg,
    )
    dob = WorldFrameDOB.from_wrench_estimate(hydro, dob_wrench)
    _, _, res, _ = build_gp_rollout_guess(
        state6, ref, anchor, hydro, gp, tick_shift=0, return_eval=True, dob=dob,
        gp_residual_scale=0.65, symmetrize_z2=True, smooth_ood=True,
        horizon_action=h_act, horizon_config=hcfg,
    )

    cand = {
        "job": {
            "job_id": 11,
            "target_tick": 12,
            "target_state": state6.tolist(),
            "anchor_n": anchor.tolist(),
            "reference": ref.T.reshape(-1).tolist(),
            "stage_residuals": res.T.reshape(-1).tolist(),
        },
        "X": np.zeros(6 * 21).tolist(),
        "U": np.zeros(2 * 20).tolist(),
    }
    logged_jobs = {
        11: {
            "reference_mode": "profile_time",
            "nearest_index": nearest,
            "job": {
                "job_id": 11,
                "reference_projection_mode": "polyline_time",
                "reference_lead_s": eff_lead,
                "dob_wrench_world": dob_wrench,
                "gp_trust_beta": 0.65,
                "gp_rollout_tick_shift": 0,
                "horizon_ppo_enabled": True,
                "horizon_policy_sha256": snap.sha256,
                "horizon_policy_mode": snap.mode,
                "horizon_prog_idx": prog_idx,
                "horizon_raw_action": raw_act.tolist(),
                "horizon_action": {
                    "delta_psi_rad": h_act.delta_psi_rad,
                    "delta_beta_gp": h_act.delta_beta_gp,
                    "rho_eso": h_act.rho_eso,
                    "delta_lead_s": h_act.delta_lead_s,
                    "delta_n_m": h_act.delta_n_m,
                    "delta_r_radps": h_act.delta_r_radps,
                    "stage_kappa_gain": h_act.stage_kappa_gain,
                },
            },
        }
    }
    ref_out = vfc.gate_reference(
        [cand], path_rows, prof_rows, 2, 0.6, "polyline_time", 0.26, logged_jobs,
        horizon_snapshot=snap, horizon_config=hcfg,
    )
    assert ref_out["passed"] is True
    assert ref_out["max_abs_diff"] <= 1e-12
    assert ref_out["horizon_action_max_abs_diff"] <= 1e-12

    res_out = vfc.gate_residuals(
        [cand], gp, hydro, activated={12: 12},
        fusion_options={"dob_enabled": True, "gp_trust_enabled": True, "gp_symmetrize_z2": True, "gp_smooth_ood": True},
        logged_jobs=logged_jobs, horizon_config=hcfg,
    )
    assert res_out["passed"] is True
    assert res_out["max_abs_diff"] <= 1e-12

    # Perturbing logged horizon_action must fail ref_gate via horizon_action_max_abs_diff.
    logged_jobs[11]["job"]["horizon_action"]["delta_psi_rad"] += 1e-3
    bad_ref = vfc.gate_reference(
        [cand], path_rows, prof_rows, 2, 0.6, "polyline_time", 0.26, logged_jobs,
        horizon_snapshot=snap, horizon_config=hcfg,
    )
    assert bad_ref["passed"] is False
    assert bad_ref["horizon_action_max_abs_diff"] > 1e-4


def test_ros2_v9_audit_matrix_commands_and_summary(tmp_path: Path):
    episodes = [{**ep, "seed_offset": 0} for ep in heldout_base_episodes()]
    assert len(episodes) == 12
    plants = prepare_plants(tmp_path / "plants", json.loads(E2_V2.read_text(encoding="utf-8"))["hydro"])
    cases = build_cases(episodes, plants)
    assert len(cases) == 144

    d12_path = build_d12_analytic_zero_residual_snapshot(V9_PRIMARY_POLICY, tmp_path / "d12.json")
    policies = {D12: d12_path, V9: V9_PRIMARY_POLICY}
    trust = {"alpha_max": 0.08, "d0": 0.2}
    hashes = {str(DEFAULT_PLAN): "a" * 64, str(robustness.GP_POOLED): "b" * 64, str(d12_path): "c" * 64, str(V9_PRIMARY_POLICY): "d" * 64}

    v9_case = next(c for c in cases if c.arm == V9 and c.profile == "negative_combination")
    cmds = command_lines(v9_case, tmp_path / "run", 210, tmp_path / "sources.json", trust, policies, hashes)
    assert "&& shift &&" in cmds["runner"][2]
    assert "--horizon-ppo-enabled" in cmds["runner"]
    assert "--ppo-proposal" not in cmds["runner"]
    assert "--horizon-policy" in cmds["clone"]
    assert "gp_trust_enabled" in arm_fusion_options(C02, trust)
    assert "gp_trust_enabled" not in arm_fusion_options(GP_DOB, trust)

    # Synthetic 144-row aggregation & markdown check.
    rows = []
    for idx, case in enumerate(cases):
        cte_base = {GP_DOB: 0.080, C02: 0.052, D12: 0.048, V9: 0.042}[case.arm]
        rows.append({
            "case": list(case.key),
            "passed": True,
            "success": True,
            "returncodes": {"runner": 0, "checker": 0, "clone": 0},
            "checker_passed": True,
            "clone_passed": True,
            "clone_gates": {
                "reference_gate": {
                    "passed": True, "max_abs_diff": 1e-13,
                    **({"horizon_action_max_abs_diff": 0.0} if case.arm in (D12, V9) else {}),
                },
                "residual_gate": {"passed": True, "max_abs_diff": 1e-13, "checked": 144, "coverage": 1.0},
                "solve_gate": {"passed": True, "max_abs_diff_n": 1e-5},
            },
            "candidate_ticks_in_window": 145,
            "accepted_decisions_in_window": 145,
            "cross_track_rmse_m": cte_base + 0.001 * (idx % 3),
            "active_cross_track_rmse_m": cte_base,
            "energy_per_meter": 60.0,
            NORM_ENERGY_KEY: 66.0,
            "tv_per_step": 0.55,
            "along_track_progress_m": 22.1,
            "signed_surge_error_mps": -0.015,
            "deadline_150ms_misses": 0,
            "deadline_200ms_misses": 0,
            "job_deadline_rejections": 0,
            "worker_original_deadline_misses": 0,
            "gp_trust_beta": {"samples": 0 if case.arm == GP_DOB else 145, "mean": 0.5, "p10": 0.1, "p90": 0.9, "final": 0.5, "last_25_mean": 0.5},
            "horizon_telemetry": {"samples": 145 if case.arm in (D12, V9) else 0, "delta_psi_abs_mean": 0.05, "delta_n_abs_mean": 0.01, "delta_r_abs_mean": 0.01, "delta_lead_mean": -0.02},
            "latency_samples_ms": {
                "solver_backend_ms": [0.28, 0.29],
                "horizon_policy_ms": [0.02 if case.arm in (D12, V9) else 0.0] * 2,
                "solver_plus_policy_ms": [0.30 if case.arm in (D12, V9) else 0.28, 0.31],
                "prepare_to_submit_ms": [0.60, 0.61],
                "freeze_to_publish_e2e_ms": [1.40, 1.41],
            },
        })
    summary = summarize(cases, rows, [], {"source_hashes": str(tmp_path / "ros2_144/source_hashes.json")})
    assert summary["total"]["all_passed"] == 144
    assert summary["core_108_total"]["all_passed"] == 108
    md = render_markdown(summary)
    assert "144/144" in md
    assert "v9_s42_best_cte_vs_adaptive_gp_dob_nmpc" in md


def test_horizon_action_summary_enforces_monotonic_prog_idx():
    def _make_job(prog_idx: int) -> dict:
        return {
            "horizon_ppo_enabled": True,
            "horizon_policy_sha256": "abc",
            "horizon_policy_mode": "d12_residual_4d",
            "horizon_prog_idx": prog_idx,
            "horizon_raw_action": [0.1, -0.1, 0.0, 0.05],
            "horizon_action": {
                "delta_psi_rad": 0.02, "delta_n_m": -0.02, "delta_r_radps": 0.0, "delta_lead_s": 0.0,
            },
        }

    ok_jobs = [_make_job(i) for i in range(0, 60, 2)]
    res = horizon_action_summary(ok_jobs, V9, "abc")
    assert res["prog_idx_max"] == 58
    assert res["prog_idx_final"] == 58

    reset_jobs = [_make_job(i) for i in range(12)] + [_make_job(0)] * 20
    with pytest.raises(ValueError, match="Non-monotonic"):
        horizon_action_summary(reset_jobs, V9, "abc")

    stalled_jobs = [_make_job(min(i, 10)) for i in range(30)]
    with pytest.raises(ValueError, match="Stalled"):
        horizon_action_summary(stalled_jobs, V9, "abc")
