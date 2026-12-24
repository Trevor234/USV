#!/usr/bin/env python3
"""Phase 5: Full frozen benchmark suite for Route B (v10) vs Static & Route A baselines.

Runs apples-to-apples evaluations using the exact frozen benchmark physics engine:
  1) 648 Held-out final_test (12 base eps x 3 offsets x 3 profiles x 6 regimes)
  2) 108 Unseen high-curvature acceptance (12 routes x 3 unseen disturbances x 3 unseen plants)
  3) WO-6 Hardware non-ideal stress (all 7 HW conditions x 12 eps x 2 profiles x 3 regimes = 504/arm)
  4) E1 Online plant switching (72 cases/arm) & E2 Self-intersecting crossing guidance (4 cases/arm)
  5) Weight-trajectory interpretability summary across regimes & hardware conditions
"""
from __future__ import annotations

import os

for _var in (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "BLIS_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    "NUMEXPR_NUM_THREADS",
):
    os.environ[_var] = "1"

import argparse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from functools import partial
from itertools import product
import json
import math
import multiprocessing
from pathlib import Path
import time
from typing import Any
from unittest.mock import patch

import numpy as np

from acceptance_metrics import (
    MissionAcceptanceSpec,
    classify_episode_acceptance,
    nominal_trackability_passed,
    path_completion_fraction,
)
import audit_v9_scorecard as score
from calibrate_phase_b import E2_V2, NORM_ENERGY_KEY, _normalized_energy, hydro_params
from closed_loop_metrics import path_polyline_metrics
from diagnose_gp_regression import paired_wilcoxon_and_bootstrap
import eval_hardware_nonideal_sensitivity as wo6
import eval_v9_post_audit_ab as ab
import eval_v9_unseen_acceptance as unseen
from fusion_controller import (
    DT,
    FusionController,
    HorizonShapingAction,
    HorizonShapingConfig,
    reference_window_options,
)
from horizon_ppo_v9 import (
    D12_LEAD_S,
    D12_RHO_ESO,
    DEFAULT_FROZEN_LEAD_S,
    DEFAULT_HORIZON_V9_CONFIG,
    HorizonPolicySnapshot,
    analytic_d12_base,
    compose_observation_v3,
)
from ppo_proposal_node import advance_progress, reference_arcs_and_curvature
from probe_horizon_leverage_d0 import curvature_preview
from route_b_weight_ppo import (
    HISTORY_WINDOW_TICKS,
    ObsV4HistoryBuffer,
    RouteBPolicySnapshot,
    WeightModulationState,
    compute_path_geometry_errors,
)

WORKTREE = Path(__file__).resolve().parents[3]
DEFAULT_OUT = Path(
    "/home/trevor/MPC/03_方案A_研发全周期产物库/08_后续研发与新批次产物/scheme_A_v10_route_b_work/phase5_full_benchmarks"
)
V9_FIX_S101_SNAPSHOT = Path(
    "/home/trevor/scheme_a/worktrees/usv_scheme_a_v9_fix_wt/build/rl_models_v9_fix/v9_fix_ws_s101/final/horizon_policy.json"
)
ROUTE_B_MODEL_ROOT = WORKTREE / "build/rl_models_v10_routeb"

STATIC_WEIGHT_ARMS: dict[str, tuple[float, float, float, float]] = {
    "d12_2a": (85.0, 60.0, 0.75, 0.98),
    "static_w_safe": (450.0, 15.0, 1.50, 0.98),
    "static_b_mean": (500.0, 15.0, 1.50, 0.965),
    "static_v10_1_anchor": (550.0, 12.5, 1.45, 0.945),
    "static_hw_stiff": (600.0, 12.0, 1.45, 0.94),
    "static_w_aggr": (600.0, 15.0, 0.75, 0.98),
}


def make_arm_policy_options(
    arm_name: str,
    arm_spec: dict[str, Any],
    ref_xypsi: np.ndarray,
    ref_prof: np.ndarray,
) -> tuple[dict[str, Any], list[dict[str, float]]]:
    """Build (horizon_policy, horizon_config) options for any Route B, static-weight, or v9 arm."""
    arcs, kappas = reference_arcs_and_curvature(
        ref_xypsi[:, 0], ref_xypsi[:, 1], ref_prof[:, 0], ref_prof[:, 2],
    )
    kappa_ahead_arr = curvature_preview(ref_xypsi)
    prog_state = {"idx": 0}
    weight_trace: list[dict[str, float]] = []

    kind = arm_spec["kind"]
    if kind == "static_weight":
        q_ct, q_psi, rd, rho_eso = (float(v) for v in arm_spec["weights"])
        cfg = replace(
            DEFAULT_HORIZON_V9_CONFIG,
            yaw_rate_consistency_mode="derived_from_psi",
            min_rho_eso=min(0.85, rho_eso),
        )

        def policy(controller: FusionController, state6: np.ndarray) -> HorizonShapingAction:
            prog_state["idx"] = advance_progress(
                ref_xypsi[:, 0], ref_xypsi[:, 1], float(state6[0]), float(state6[1]), prog_state["idx"],
            )
            base_psi, _, _ = analytic_d12_base(
                state6, controller.gp_trust, float(kappa_ahead_arr[prog_state["idx"]]),
            )
            weight_trace.append({"q_ct": q_ct, "q_psi": q_psi, "rd": rd, "rho_eso": rho_eso})
            return HorizonShapingAction(
                delta_psi_rad=base_psi,
                delta_beta_gp=0.0,
                rho_eso=rho_eso,
                delta_lead_s=float(D12_LEAD_S - DEFAULT_FROZEN_LEAD_S),
                delta_n_m=0.0,
                delta_r_radps=0.0,
                stage_kappa_gain=0.0,
                q_ct=q_ct,
                q_psi=q_psi,
                rd=rd,
            )

        return {"horizon_policy": policy, "horizon_config": cfg}, weight_trace

    if kind == "v9_snapshot":
        snap = HorizonPolicySnapshot.from_json(Path(arm_spec["path"]))
        cfg = replace(snap.horizon_config(), yaw_rate_consistency_mode="derived_from_psi")

        def policy(controller: FusionController, state6: np.ndarray) -> HorizonShapingAction:
            prog_state["idx"] = advance_progress(
                ref_xypsi[:, 0], ref_xypsi[:, 1], float(state6[0]), float(state6[1]), prog_state["idx"],
            )
            prev_u = controller.last_committed_anchor
            gp_res0 = controller.observer_gp_residual(state6, prev_u)
            obs = compose_observation_v3(
                state6,
                ref_xypsi[:, 0], ref_xypsi[:, 1], ref_xypsi[:, 2],
                kappas, ref_prof[:, 0], ref_prof[:, 2], arcs,
                prog_state["idx"], prev_u, controller.gp_trust, gp_res0,
            )
            raw_act = snap.predict_raw_action(obs)
            return snap.raw_to_horizon_action(
                raw_act, state6=state6, gp_trust=controller.gp_trust,
                kappa_ahead=float(kappa_ahead_arr[prog_state["idx"]]),
            )

        return {"horizon_policy": policy, "horizon_config": cfg}, weight_trace

    if kind == "route_b_snapshot":
        snap = RouteBPolicySnapshot.from_json(Path(arm_spec["path"]))
        box = snap.weight_box
        wstate = WeightModulationState(box)
        wstate.reset()
        hist = ObsV4HistoryBuffer(HISTORY_WINDOW_TICKS, window_v5=snap.history_window_v5_ticks)
        cfg = replace(
            DEFAULT_HORIZON_V9_CONFIG,
            yaw_rate_consistency_mode=snap.yaw_rate_consistency_mode,
            min_rho_eso=box.rho_eso_min,
        )

        def policy(controller: FusionController, state6: np.ndarray) -> HorizonShapingAction:
            prog_state["idx"] = advance_progress(
                ref_xypsi[:, 0], ref_xypsi[:, 1], float(state6[0]), float(state6[1]), prog_state["idx"],
            )
            idx = prog_state["idx"]
            prev_u = controller.last_committed_anchor
            gp_res0 = controller.observer_gp_residual(state6, prev_u)
            obs_v3 = compose_observation_v3(
                state6,
                ref_xypsi[:, 0], ref_xypsi[:, 1], ref_xypsi[:, 2],
                kappas, ref_prof[:, 0], ref_prof[:, 2], arcs,
                idx, prev_u, controller.gp_trust, gp_res0,
            )
            e_ct, e_lag = compute_path_geometry_errors(
                state6, ref_xypsi[:, 0], ref_xypsi[:, 1], ref_xypsi[:, 2], idx,
            )
            psi = float(state6[2])
            fx, fy = (float(v) for v in controller.gp_trust.force_world)
            w_bu = math.cos(psi) * fx + math.sin(psi) * fy
            w_bv = -math.sin(psi) * fx + math.cos(psi) * fy
            hist.push(
                u_applied=prev_u,
                v_meas=float(state6[4]),
                r_meas=float(state6[5]),
                e_ct=e_ct,
                w_bu=w_bu,
                w_bv=w_bv,
                eps0=controller.gp_trust.last_eps0,
                w_br=float(controller.gp_trust.moment_r),
            )
            if snap.is_obs_v5:
                extra = hist.compute_extra_24(
                    e_ct=e_ct,
                    e_lag=e_lag,
                    eff_weight_action=wstate.eff_a,
                    kappa_now=float(kappas[idx]),
                    kappa_ahead=float(kappa_ahead_arr[idx]),
                )
            else:
                extra = hist.compute_extra_16(
                    e_ct=e_ct,
                    e_lag=e_lag,
                    eff_weight_action=wstate.eff_a,
                    kappa_now=float(kappas[idx]),
                    kappa_ahead=float(kappa_ahead_arr[idx]),
                )
            obs_rb = np.concatenate((obs_v3, extra), axis=0)
            raw_act = snap.predict_raw_action(obs_rb)
            base_psi, _, _ = analytic_d12_base(
                state6, controller.gp_trust, float(kappa_ahead_arr[idx]),
                k_crab=box.d12_k_crab, k_kappa=box.d12_k_kappa,
                psi_max_rad=box.d12_psi_max_rad, lead_s=box.d12_lead_s,
                frozen_lead_s=box.frozen_lead_s,
            )
            _, h_act = wstate.step(raw_act, mode=snap.mode, base_delta_psi=base_psi)
            weight_trace.append({
                "q_ct": float(h_act.q_ct),
                "q_psi": float(h_act.q_psi),
                "rd": float(h_act.rd),
                "rho_eso": float(h_act.rho_eso),
            })
            return h_act

        return {"horizon_policy": policy, "horizon_config": cfg}, weight_trace

    raise ValueError(f"Unknown arm kind: {kind!r}")


def _run_heldout_or_hw_worker(task: dict, arm_specs: dict, hydro: dict) -> dict:
    b = ab._load_benchmark()
    r = b.robustness
    arm_name = task["arm"]
    ep = task["episode"]
    profile = task["profile"]
    regime = task["regime"]
    hw_name = task.get("hw_condition", "ideal")
    cond = wo6.CONDITIONS[hw_name]
    ref = r._reference(ep, b.TICKS)
    opts, wtrace = make_arm_policy_options(arm_name, arm_specs[arm_name], *ref)

    class EvalController(FusionController):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs, decouple_path_tangent=True)

    with patch.object(r, "FusionController", EvalController):
        row = wo6.run_hardware_episode(
            ep, arm_name, regime, condition=cond, ticks=b.TICKS,
            plant_profile=profile, contract_path=ab.CONTRACT,
            arm_override=b.BASE_C02_ARM, reference=ref, keep_trajectory=True, **opts,
        )
    geom = path_polyline_metrics(row["states_end"], ref[0], ref[1][:, :3], dt_s=b.DT)
    u_exec = np.asarray(row.pop("u_exec"), dtype=np.float64)
    row.pop("states_end")
    row.pop("gp_trust_beta_trace", None)
    du = np.diff(u_exec, axis=0) if len(u_exec) >= 2 else np.zeros((1, 2))
    ddu = np.diff(du, axis=0) if len(du) >= 2 else np.zeros((1, 2))
    jerk_n = float(np.mean(0.5 * np.sum(np.abs(ddu), axis=1)))
    w_stats = {}
    if wtrace:
        for k in ("q_ct", "q_psi", "rd", "rho_eso"):
            w_stats[f"{k}_mean"] = float(np.mean([w[k] for w in wtrace]))
    return {
        **{k: b._finite_or_none(v) if isinstance(v, float) else v for k, v in row.items()},
        "arm": arm_name,
        "hw_condition": hw_name,
        "split": ep["split"],
        "subgroup": ep["subgroup"],
        "profile": profile,
        "regime": regime,
        "episode_name": ep["episode_name"],
        "seed_offset": int(ep["seed_offset"]),
        "success": bool(row["success"] and row["ticks_executed"] == b.TICKS),
        "jerk_per_step": jerk_n,
        NORM_ENERGY_KEY: _normalized_energy(row, **hydro),
        **{field: b._finite_or_none(geom[field]) for field in score.DURATION_FIELDS},
        **w_stats,
    }


def _run_unseen_worker(task: dict, arm_specs: dict, hydro: dict) -> dict:
    from usv_rl.dynamics import HydroParams

    b = ab._load_benchmark()
    r = b.robustness
    arm_name = task["arm"]
    route = unseen.ROUTES[task["route_idx"]]
    seed = int(task["seed"])
    profile = task["profile"]
    regime = task["regime"]
    ref_obj = unseen.build_reference(route)
    ref = ref_obj.arrays
    wrench, noise = unseen.build_disturbance(regime, seed, route)
    contract_dict = json.loads(ab.CONTRACT.read_text(encoding="utf-8"))
    plant = unseen.build_plant(HydroParams(**contract_dict["hydro"]), profile)
    opts, wtrace = make_arm_policy_options(arm_name, arm_specs[arm_name], *ref)
    ep = {
        "episode_name": route.name, "seed": seed, "seed_offset": 0,
        "split": "unseen_acceptance", "subgroup": route.family,
        "maneuver": route.family, "cruise_speed": route.speed, "profile": profile,
    }

    class EvalController(FusionController):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs, decouple_path_tangent=True)

    with patch.object(r, "FusionController", EvalController):
        row = r.run_robustness_episode(
            ep, arm_name, "R4_combined_nominal", ticks=route.ticks, plant_profile="nominal",
            actual_plant=plant, contract_path=ab.CONTRACT, arm_override=b.BASE_C02_ARM,
            reference=ref, keep_trajectory=True, wrench=wrench, noise_model=noise, **opts,
        )
    geom = path_polyline_metrics(row["states_end"], ref[0], ref[1][:, :3], dt_s=b.DT)
    completion = float(path_completion_fraction(
        row[b.PROGRESS], unseen.validate_reference(route)["arc_length_m"],
    ))
    row.pop("states_end")
    row.pop("u_exec")
    row.pop("gp_trust_beta_trace", None)
    w_stats = {f"{k}_mean": float(np.mean([w[k] for w in wtrace])) for k in ("q_ct", "q_psi", "rd", "rho_eso")} if wtrace else {}
    out = {
        **{k: b._finite_or_none(v) if isinstance(v, float) else v for k, v in row.items()},
        "arm": arm_name,
        "route_family": route.family,
        "episode_name": route.name,
        "seed": seed,
        "seed_offset": 0,
        "profile": profile,
        "regime": regime,
        "success": bool(row["success"] and row["ticks_executed"] == route.ticks),
        "path_completion_fraction": completion,
        NORM_ENERGY_KEY: _normalized_energy(row, **hydro),
        **{field: b._finite_or_none(geom[field]) for field in score.DURATION_FIELDS},
        **w_stats,
    }
    out.update(classify_episode_acceptance(out, MissionAcceptanceSpec()))
    return out


def _run_e1_switch_worker(task: dict, arm_specs: dict, hydro: dict) -> dict:
    from eval_v9_post_audit_e1 import SUSTAIN_TICKS, _entry

    b = ab._load_benchmark()
    r = b.robustness
    arm_name = task["arm"]
    ep = task["episode"]
    profile = task["profile"]
    target = task["target"]
    threshold = float(task["threshold"])
    regime = task["regime"]
    switch, post, ticks, dt = b.E1_SWITCH_TICK, b.E1_POST_START, b.TICKS, b.DT
    ref = r._reference(ep, ticks)
    opts, wtrace = make_arm_policy_options(arm_name, arm_specs[arm_name], *ref)
    config = replace(b.BASE_C02_ARM.gp_trust_config, low_exc_decay_rate=0.0)
    ctrl_arm = replace(b.BASE_C02_ARM, gp_trust_config=config)

    class EvalController(FusionController):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs, decouple_path_tangent=True)

    with patch.object(r, "FusionController", EvalController):
        sim = r.run_robustness_episode(
            ep, arm_name, regime, ticks=ticks, plant_profile=profile,
            contract_path=ab.CONTRACT, arm_override=ctrl_arm, reference=ref,
            keep_trajectory=True, plant_switch=(switch, target), **opts,
        )
    states = sim["states_end"]
    full_geom = path_polyline_metrics(states, ref[0], ref[1][:, :3], dt_s=dt)
    cte_ts = np.asarray([path_polyline_metrics(s[None], ref[0])[b.CTE] for s in states], dtype=np.float64)
    pre_geom = path_polyline_metrics(states[:switch], ref[0])
    post_geom = path_polyline_metrics(states[post:], ref[0])
    state_ticks = range(switch + 1, ticks + 1)
    beta = np.asarray(sim["gp_trust_beta_trace"], dtype=np.float64)
    window = beta[switch + 1:]
    reached = window >= threshold if target == "manifest" else window <= threshold
    beta_ticks = range(switch + 1, ticks)
    w_stats = {f"{k}_mean": float(np.mean([w[k] for w in wtrace])) for k in ("q_ct", "q_psi", "rd", "rho_eso")} if wtrace else {}
    return {
        "arm": arm_name,
        "profile": profile,
        "target": target,
        "direction": f"{profile} -> {target}",
        "regime": regime,
        "episode_name": ep["episode_name"],
        "seed_offset": int(ep.get("seed_offset", 0)),
        "all_finite": bool(sim["all_finite"]),
        "solver_failures": int(sim["solver_failures"]),
        "ticks_executed": int(sim["ticks_executed"]),
        "success": bool(sim["success"] and sim["ticks_executed"] == ticks),
        "cross_track_rmse_m": float(sim[b.CTE]),
        "cross_track_max_m": float(sim["cross_track_max_m"]),
        "pre_cte_rmse_m": float(pre_geom[b.CTE]),
        "post_cte_rmse_m": float(post_geom[b.CTE]),
        "post_cte_max_m": float(post_geom["cross_track_max_m"]),
        "cte_exceed_s_030": float(full_geom.get("cte_exceed_s_030", 0.0)),
        "tv_per_step": float(sim["tv_per_step"]),
        NORM_ENERGY_KEY: float(_normalized_energy(sim, **hydro)),
        "along_track_progress_m": float(sim[b.PROGRESS]),
        "gp_trust_beta_pre": float(np.mean(beta[:switch])),
        "gp_trust_beta_post": float(np.mean(beta[post:])),
        "entry_s": _entry(reached, beta_ticks, dt, switch, 1),
        "sustained_entry_s": _entry(reached, beta_ticks, dt, switch, SUSTAIN_TICKS),
        "recovery_20_s": _entry(cte_ts[switch:] <= 0.20, state_ticks, dt, switch, SUSTAIN_TICKS),
        "recovery_15_s": _entry(cte_ts[switch:] <= 0.15, state_ticks, dt, switch, SUSTAIN_TICKS),
        **w_stats,
    }


def _run_e2_crossing_worker(task: dict, arm_specs: dict, hydro: dict) -> dict:
    b = ab._load_benchmark()
    r = b.robustness
    v8 = b.v8_bench
    arm_name = task["arm"]
    course = task["course"]
    profile = task["profile"]
    mode = task["mode"]
    path, speed, length = v8.case_reference(course)
    ticks = math.ceil((length + 4.8) / (v8.CASE_SPEED * b.DT))
    ep = {"episode_name": course, "maneuver": course, "seed": v8.CASE_SEED, "cruise_speed": v8.CASE_SPEED}
    opts, wtrace = make_arm_policy_options(arm_name, arm_specs[arm_name], path, speed)
    config = replace(b.BASE_C02_ARM.gp_trust_config, low_exc_decay_rate=0.0)
    ctrl_arm = replace(b.BASE_C02_ARM, gp_trust_config=config)
    base_cls = b.DiscreteReferenceController if mode == "discrete" else FusionController

    class EvalController(base_cls):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs, decouple_path_tangent=True)

    with patch.object(r, "FusionController", EvalController):
        sim = r.run_robustness_episode(
            ep, arm_name, v8.CASE_REGIME, ticks=ticks, plant_profile=profile,
            contract_path=ab.CONTRACT, arm_override=ctrl_arm, reference=(path, speed),
            keep_trajectory=True, reference_window=(mode == "monotonic", *v8.CASE_WINDOW),
            keep_projection=True, **opts,
        )
    states = sim["states_end"]
    projections = sim["projections"]
    cte, progress, _ = v8._case_geometry(states, path, speed, length)
    delta, jumps = v8.projection_jumps([i for i, _, _ in projections])
    effort = r._control_effort(sim["u_exec"], progress[-1])[b.ENERGY] if progress[-1] > 0 else None
    w_stats = {f"{k}_mean": float(np.mean([w[k] for w in wtrace])) for k in ("q_ct", "q_psi", "rd", "rho_eso")} if wtrace else {}
    return {
        "arm": arm_name,
        "course": course,
        "profile": profile,
        "mode": mode,
        "ticks": ticks,
        "ticks_executed": int(sim["ticks_executed"]),
        "all_finite": bool(sim["all_finite"]),
        "solver_failures": int(sim["solver_failures"]),
        "success": bool(sim["success"] and sim["ticks_executed"] == ticks),
        "course_length_m": float(length),
        "ordered_progress_m": float(progress[-1]),
        "path_completion_pct": float(100.0 * min(1.0, progress[-1] / length)),
        "jump_count": int(jumps.sum()),
        "backward_resets": int((delta < -2).sum()),
        "max_abs_delta_idx": int(np.abs(delta).max()),
        "cross_track_rmse_m": float(math.sqrt(float(np.mean(np.square(cte))))),
        "cross_track_max_m": float(max(cte)),
        "tv_per_step": float(sim["tv_per_step"]),
        NORM_ENERGY_KEY: float(_normalized_energy({**sim, b.ENERGY: effort}, **hydro)) if effort is not None else None,
        **w_stats,
    }


def _summarize_suite(rows: list[dict], arms: list[str], primary_seeds: list[str], ref_arm: str = "d12_2a") -> dict:
    by_arm: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        by_arm[row["arm"]].append(row)

    def _agg(sub: list[dict]) -> dict[str, Any]:
        cte = np.array([r["cross_track_rmse_m"] * 1000.0 for r in sub], dtype=np.float64)
        peak = np.array([r["cross_track_max_m"] * 1000.0 for r in sub], dtype=np.float64)
        tv = np.array([r["tv_per_step"] for r in sub], dtype=np.float64)
        en = np.array([r[NORM_ENERGY_KEY] for r in sub], dtype=np.float64)
        prog = np.array([r["along_track_progress_m"] for r in sub], dtype=np.float64)
        e030 = np.array([r.get("cte_exceed_s_030", 0.0) for r in sub], dtype=np.float64)
        comp = np.mean([r["cross_track_max_m"] <= 0.30 for r in sub]) * 100.0
        fails = int(sum(int(r.get("solver_failures", 0)) for r in sub))
        out = {
            "n": len(sub),
            "cte_mean_mm": float(np.mean(cte)),
            "cte_median_mm": float(np.median(cte)),
            "peak_mean_mm": float(np.mean(peak)),
            "peak_p95_mm": float(np.percentile(peak, 95)),
            "peak_max_mm": float(np.max(peak)),
            "corridor_030_pct": float(comp),
            "exceed_030_s": float(np.mean(e030)),
            "tv_mean_n": float(np.mean(tv)),
            "e_norm_mean": float(np.mean(en)),
            "progress_mean_m": float(np.mean(prog)),
            "solver_failures": fails,
        }
        if "jerk_per_step" in sub[0]:
            out["jerk_mean_n"] = float(np.mean([r["jerk_per_step"] for r in sub]))
        for wk in ("q_ct_mean", "q_psi_mean", "rd_mean", "rho_eso_mean"):
            if wk in sub[0]:
                out[wk] = float(np.mean([r[wk] for r in sub]))
        return out

    summary: dict[str, Any] = {"arms": {}, "paired_vs_d12": {}, "paired_vs_static_safe": {}, "paired_vs_static_bmean": {}}
    for arm in arms:
        summary["arms"][arm] = _agg(by_arm[arm])
    if all(s in by_arm for s in primary_seeds):
        pooled = [r for s in primary_seeds for r in by_arm[s]]
        summary["arms"]["routeb_mean3"] = _agg(pooled)

    # Cluster bootstrap paired differences on episode_name (exact WO-5 / WO-6 method!)
    def _case_key(r: dict) -> tuple:
        return (r.get("hw_condition", ""), r["profile"], r["regime"], r["episode_name"], int(r.get("seed_offset", 0)))

    def _paired(arm_a: str, arm_b: str) -> dict[str, Any]:
        if arm_a == "routeb_mean3":
            map_b = {_case_key(r): r for r in by_arm[arm_b]}
            keys = sorted(map_b)
            # Cell-mean across 3 seeds per case
            maps_a = [{_case_key(r): r for r in by_arm[s]} for s in primary_seeds]
            vals_a = np.array([np.mean([m[k]["cross_track_rmse_m"] * 1000.0 for m in maps_a]) for k in keys])
            vals_b = np.array([map_b[k]["cross_track_rmse_m"] * 1000.0 for k in keys])
            clusters = [k[3] for k in keys]
        else:
            map_a = {_case_key(r): r for r in by_arm[arm_a]}
            map_b = {_case_key(r): r for r in by_arm[arm_b]}
            keys = sorted(set(map_a) & set(map_b))
            vals_a = np.array([map_a[k]["cross_track_rmse_m"] * 1000.0 for k in keys])
            vals_b = np.array([map_b[k]["cross_track_rmse_m"] * 1000.0 for k in keys])
            clusters = [k[3] for k in keys]
        diff = vals_a - vals_b
        uniq_c = sorted(set(clusters))
        c_means = np.array([float(np.mean(diff[[i for i, c in enumerate(clusters) if c == cl]])) for cl in uniq_c])
        rng = np.random.default_rng(20261215)
        boot = np.mean(rng.choice(c_means, size=(10000, len(c_means)), replace=True), axis=1)
        ci_lo, ci_hi = float(np.percentile(boot, 2.5)), float(np.percentile(boot, 97.5))
        return {
            "mean_diff_mm": float(np.mean(diff)),
            "ci95_lo_mm": ci_lo,
            "ci95_hi_mm": ci_hi,
            "significant_gain": bool(ci_hi < 0.0),
            "cluster_wins": f"{int(np.sum(c_means < 0.0))}/{len(c_means)}",
        }

    eval_arms = [*arms, *(["routeb_mean3"] if all(s in by_arm for s in primary_seeds) else [])]
    for target_key, target_arm in (
        ("paired_vs_d12", ref_arm),
        ("paired_vs_static_safe", "static_w_safe"),
        ("paired_vs_static_bmean", "static_b_mean"),
        ("paired_vs_static_v10_1_anchor", "static_v10_1_anchor"),
        ("paired_vs_static_hw_stiff", "static_hw_stiff"),
    ):
        summary[target_key] = {}
        if target_arm not in by_arm:
            continue
        for arm in eval_arms:
            if arm != target_arm:
                summary[target_key][arm] = _paired(arm, target_arm)
    return summary


def _load_reusable_rows(reuse_dir: Path | None, filename: str, reuse_arms: set[str]) -> list[dict]:
    if reuse_dir is None:
        return []
    path = reuse_dir / filename
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("arm") in reuse_arms:
            out.append(row)
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workers", type=int, default=14)
    parser.add_argument("--ckpt", choices=("best_pareto", "final"), default="best_pareto")
    parser.add_argument("--model-prefix", type=str, default="route_b_pure_4d")
    parser.add_argument("--reuse-baselines-dir", type=Path, default=None)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--suites", nargs="+", default=["heldout648", "unseen108", "wo6_hw", "e1_switch", "e2_crossing"])
    args = parser.parse_args()
    args.out_dir.mkdir(parents=True, exist_ok=True)

    b = ab._load_benchmark()
    hydro = hydro_params(json.loads(ab.CONTRACT.read_text(encoding="utf-8")))

    arm_specs: dict[str, dict[str, Any]] = {}
    for name, w in STATIC_WEIGHT_ARMS.items():
        arm_specs[name] = {"kind": "static_weight", "weights": w}
    if V9_FIX_S101_SNAPSHOT.is_file():
        arm_specs["v9_fix_ws_s101"] = {"kind": "v9_snapshot", "path": str(V9_FIX_S101_SNAPSHOT)}
    primary_seeds: list[str] = []
    for seed in (101, 202, 42):
        p = ROUTE_B_MODEL_ROOT / f"{args.model_prefix}_s{seed}" / args.ckpt / "route_b_policy.json"
        if not p.is_file():
            raise FileNotFoundError(f"Missing Route B snapshot: {p}")
        arm_name = f"routeb_s{seed}"
        arm_specs[arm_name] = {"kind": "route_b_snapshot", "path": str(p)}
        primary_seeds.append(arm_name)
    arms = list(arm_specs.keys())
    reusable_baseline_arms = {"d12_2a", "static_w_safe", "static_b_mean", "static_w_aggr", "v9_fix_ws_s101"}

    ctx = multiprocessing.get_context("spawn")
    t_all = time.perf_counter()
    out_json = args.out_dir / f"route_b_phase5_summary_{args.ckpt}.json"
    if out_json.is_file():
        try:
            report: dict[str, Any] = json.loads(out_json.read_text(encoding="utf-8"))
        except ValueError:
            report = {}
    else:
        report = {}
    report["ckpt"] = args.ckpt
    report["model_prefix"] = args.model_prefix
    report["arms"] = arm_specs

    def _checkpoint() -> None:
        report["total_elapsed_s"] = time.perf_counter() - t_all
        out_json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    # --- 1) 648 Held-out final_test ---
    if "heldout648" in args.suites:
        t0 = time.perf_counter()
        cached = _load_reusable_rows(args.reuse_baselines_dir, "heldout648_rows.jsonl", reusable_baseline_arms)
        cached_arms = {r["arm"] for r in cached}
        run_arms = [a for a in arms if a not in cached_arms]
        base_eps = b.heldout_base_episodes()
        eps = b.expand_seed_episodes(base_eps)
        tasks = [
            {"arm": arm, "episode": ep, "profile": prof, "regime": reg, "hw_condition": "ideal"}
            for arm, ep, prof, reg in product(run_arms, eps, b.PROFILES, b.REGIMES)
        ]
        print(f"[648 Held-out] Running {len(tasks)} eps ({len(run_arms)} new arms; reusing {len(cached_arms)} baseline arms) on {args.workers} workers...", flush=True)
        with ProcessPoolExecutor(max_workers=args.workers, mp_context=ctx) as pool:
            new_rows = list(pool.map(partial(_run_heldout_or_hw_worker, arm_specs=arm_specs, hydro=hydro), tasks))
        rows = cached + new_rows
        (args.out_dir / "heldout648_rows.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8",
        )
        s648 = _summarize_suite(rows, arms, primary_seeds)
        # Also break down by regime and profile
        s648["by_regime"] = {
            reg: _summarize_suite([r for r in rows if r["regime"] == reg], arms, primary_seeds)["arms"]
            for reg in b.REGIMES
        }
        s648["by_profile"] = {
            prof: _summarize_suite([r for r in rows if r["profile"] == prof], arms, primary_seeds)["arms"]
            for prof in b.PROFILES
        }
        report["heldout648"] = s648
        _checkpoint()
        print(f"\n=== 648 HELD-OUT SUMMARY ({time.perf_counter()-t0:.1f}s) ===", flush=True)
        for arm, st in s648["arms"].items():
            d12_d = s648["paired_vs_d12"].get(arm, {})
            ws_d = s648["paired_vs_static_safe"].get(arm, {})
            d_str = f"vs_d12={d12_d['mean_diff_mm']:+6.2f}[{d12_d['ci95_lo_mm']:+5.1f},{d12_d['ci95_hi_mm']:+5.1f}]" if d12_d else ""
            w_str = f"vs_Wsafe={ws_d['mean_diff_mm']:+6.2f}[{ws_d['ci95_lo_mm']:+5.1f},{ws_d['ci95_hi_mm']:+5.1f}]" if ws_d else ""
            print(
                f"  {arm:16s}: CTE={st['cte_mean_mm']:6.2f}mm P95={st['peak_p95_mm']:5.1f} C030={st['corridor_030_pct']:5.1f}% "
                f"TV={st['tv_mean_n']:.2f} E={st['e_norm_mean']:5.1f} Fail={st['solver_failures']} | {d_str} {w_str}",
                flush=True,
            )

    # --- 2) 108 Unseen high-curvature acceptance ---
    if "unseen108" in args.suites:
        t0 = time.perf_counter()
        cached = _load_reusable_rows(args.reuse_baselines_dir, "unseen108_rows.jsonl", reusable_baseline_arms)
        cached_arms = {r["arm"] for r in cached}
        run_arms = [a for a in arms if a not in cached_arms]
        scenarios = list(product(range(len(unseen.ROUTES)), unseen.DISTURBANCES, unseen.PLANT_SCALES))
        tasks = [
            {"arm": arm, "route_idx": ridx, "regime": reg, "profile": prof, "seed": seed}
            for seed, (ridx, reg, prof) in enumerate(scenarios, unseen.SEED_BASE)
            for arm in run_arms
        ]
        print(f"\n[108 Unseen] Running {len(tasks)} eps ({len(run_arms)} new arms; reusing {len(cached_arms)} baseline arms) on {args.workers} workers...", flush=True)
        with ProcessPoolExecutor(max_workers=args.workers, mp_context=ctx) as pool:
            new_rows = list(pool.map(partial(_run_unseen_worker, arm_specs=arm_specs, hydro=hydro), tasks))
        rows = cached + new_rows
        (args.out_dir / "unseen108_rows.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8",
        )
        s108 = _summarize_suite(rows, arms, primary_seeds)
        s108["by_family"] = {
            fam: _summarize_suite([r for r in rows if r["route_family"] == fam], arms, primary_seeds)["arms"]
            for fam in unseen.FAMILIES
        }
        report["unseen108"] = s108
        _checkpoint()
        print(f"\n=== 108 UNSEEN SUMMARY ({time.perf_counter()-t0:.1f}s) ===", flush=True)
        for arm, st in s108["arms"].items():
            d12_d = s108["paired_vs_d12"].get(arm, {})
            ws_d = s108["paired_vs_static_safe"].get(arm, {})
            d_str = f"vs_d12={d12_d['mean_diff_mm']:+6.2f}" if d12_d else ""
            w_str = f"vs_Wsafe={ws_d['mean_diff_mm']:+6.2f}[{ws_d['ci95_lo_mm']:+5.1f},{ws_d['ci95_hi_mm']:+5.1f}]" if ws_d else ""
            print(
                f"  {arm:16s}: CTE={st['cte_mean_mm']:6.2f}mm P95={st['peak_p95_mm']:5.1f} C030={st['corridor_030_pct']:5.1f}% "
                f"TV={st['tv_mean_n']:.2f} E={st['e_norm_mean']:5.1f} Fail={st['solver_failures']} | {d_str} {w_str}",
                flush=True,
            )

    # --- 3) WO-6 Hardware non-ideal stress (all 7 conditions) ---
    if "wo6_hw" in args.suites:
        t0 = time.perf_counter()
        cached = _load_reusable_rows(args.reuse_baselines_dir, "wo6_hw_rows.jsonl", reusable_baseline_arms)
        cached_arms = {r["arm"] for r in cached}
        run_arms = [a for a in arms if a not in cached_arms]
        base_eps = b.heldout_base_episodes()
        hw_conds = list(wo6.CONDITIONS.keys())
        tasks = [
            {"arm": arm, "episode": ep, "profile": prof, "regime": reg, "hw_condition": hw_name}
            for hw_name, arm, ep, prof, reg in product(hw_conds, run_arms, base_eps, wo6.PROFILES, wo6.REGIMES)
        ]
        print(f"\n[WO-6 HW Stress] Running {len(tasks)} eps (7 HW x {len(run_arms)} new arms; reusing {len(cached_arms)} baseline arms) on {args.workers} workers...", flush=True)
        with ProcessPoolExecutor(max_workers=args.workers, mp_context=ctx) as pool:
            new_rows = list(pool.map(partial(_run_heldout_or_hw_worker, arm_specs=arm_specs, hydro=hydro), tasks))
        rows = cached + new_rows
        (args.out_dir / "wo6_hw_rows.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8",
        )
        swo6 = {}
        print(f"\n=== WO-6 7-CONDITION HARDWARE STRESS ({time.perf_counter()-t0:.1f}s) ===", flush=True)
        for hw_name in hw_conds:
            sub_rows = [r for r in rows if r["hw_condition"] == hw_name]
            swo6[hw_name] = _summarize_suite(sub_rows, arms, primary_seeds)
            print(f"\n  [{hw_name}]", flush=True)
            for arm in ("d12_2a", "v9_fix_ws_s101", "static_w_safe", "static_b_mean", "static_v10_1_anchor", "static_hw_stiff", "static_w_aggr", "routeb_mean3", *primary_seeds):
                if arm not in swo6[hw_name]["arms"]:
                    continue
                st = swo6[hw_name]["arms"][arm]
                ws_d = swo6[hw_name]["paired_vs_static_safe"].get(arm, {})
                w_str = f"vs_Wsafe={ws_d['mean_diff_mm']:+6.2f}[{ws_d['ci95_lo_mm']:+5.1f},{ws_d['ci95_hi_mm']:+5.1f}]" if ws_d else ""
                print(
                    f"    {arm:16s}: CTE={st['cte_mean_mm']:6.2f} P95={st['peak_p95_mm']:6.1f} Max={st['peak_max_mm']:6.1f} "
                    f"TV={st['tv_mean_n']:.2f} Jerk={st.get('jerk_mean_n',0):.2f} E={st['e_norm_mean']:5.1f} "
                    f"Prog={st['progress_mean_m']:4.1f} Fail={st['solver_failures']} | {w_str}",
                    flush=True,
                )
        report["wo6_hw"] = swo6
        _checkpoint()

    # --- 4) E1 Online plant switching (72 cases / arm) ---
    if "e1_switch" in args.suites:
        t0 = time.perf_counter()
        cached = _load_reusable_rows(args.reuse_baselines_dir, "e1_switch_rows.jsonl", reusable_baseline_arms)
        cached_arms = {r["arm"] for r in cached}
        run_arms = [a for a in arms if a not in cached_arms]
        base_eps = b.heldout_base_episodes()
        tasks = [
            {
                "arm": arm, "episode": ep, "profile": src, "target": tgt,
                "threshold": thr, "regime": reg,
            }
            for arm, (src, tgt, thr), reg, ep in product(run_arms, b.E1_DIRECTIONS, b.E1_REGIMES, base_eps)
        ]
        print(f"\n[E1 Online Switching] Running {len(tasks)} eps ({len(run_arms)} new arms; reusing {len(cached_arms)} baseline arms) on {args.workers} workers...", flush=True)
        with ProcessPoolExecutor(max_workers=args.workers, mp_context=ctx) as pool:
            new_rows = list(pool.map(partial(_run_e1_switch_worker, arm_specs=arm_specs, hydro=hydro), tasks))
        rows = cached + new_rows
        (args.out_dir / "e1_switch_rows.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8",
        )
        se1: dict[str, Any] = {"arms": {}, "by_direction": {}}

        def _e1_agg(sub: list[dict]) -> dict[str, Any]:
            rec20 = [r["recovery_20_s"] for r in sub if r["recovery_20_s"] is not None]
            rec15 = [r["recovery_15_s"] for r in sub if r["recovery_15_s"] is not None]
            ent = [r["sustained_entry_s"] for r in sub if r["sustained_entry_s"] is not None]
            return {
                "n": len(sub),
                "cte_mean_mm": float(np.mean([r["cross_track_rmse_m"] * 1000.0 for r in sub])),
                "pre_cte_mm": float(np.mean([r["pre_cte_rmse_m"] * 1000.0 for r in sub])),
                "post_cte_mm": float(np.mean([r["post_cte_rmse_m"] * 1000.0 for r in sub])),
                "post_max_mm": float(np.max([r["post_cte_max_m"] * 1000.0 for r in sub])),
                "exceed_030_s": float(np.mean([r["cte_exceed_s_030"] for r in sub])),
                "tv_mean_n": float(np.mean([r["tv_per_step"] for r in sub])),
                "e_norm_mean": float(np.mean([r[NORM_ENERGY_KEY] for r in sub])),
                "beta_pre": float(np.mean([r["gp_trust_beta_pre"] for r in sub])),
                "beta_post": float(np.mean([r["gp_trust_beta_post"] for r in sub])),
                "sustained_entry_reached": f"{len(ent)}/{len(sub)}",
                "sustained_entry_med_s": float(np.median(ent)) if ent else None,
                "recovery_20_reached": f"{len(rec20)}/{len(sub)}",
                "recovery_20_med_s": float(np.median(rec20)) if rec20 else None,
                "recovery_15_reached": f"{len(rec15)}/{len(sub)}",
                "recovery_15_med_s": float(np.median(rec15)) if rec15 else None,
                "solver_failures": int(sum(r["solver_failures"] for r in sub)),
                "all_finite": all(r["all_finite"] for r in sub),
            }

        for arm in (*arms, "routeb_mean3"):
            sel = [r for r in rows if r["arm"] in (primary_seeds if arm == "routeb_mean3" else (arm,))]
            se1["arms"][arm] = _e1_agg(sel)
            for src, tgt, _ in b.E1_DIRECTIONS:
                d_key = f"{src} -> {tgt}"
                se1["by_direction"].setdefault(d_key, {})[arm] = _e1_agg(
                    [r for r in sel if r["direction"] == d_key]
                )
        report["e1_switch"] = se1
        _checkpoint()
        print(f"\n=== E1 ONLINE PLANT SWITCHING ({time.perf_counter()-t0:.1f}s) ===", flush=True)
        for arm, st in se1["arms"].items():
            print(
                f"  {arm:16s}: CTE={st['cte_mean_mm']:6.2f}mm Pre={st['pre_cte_mm']:5.1f} Post={st['post_cte_mm']:5.1f} "
                f"PostMax={st['post_max_mm']:5.1f} Rec20={st['recovery_20_reached']} TV={st['tv_mean_n']:.2f} "
                f"E={st['e_norm_mean']:5.1f} Fail={st['solver_failures']}",
                flush=True,
            )

    # --- 5) E2 Self-intersecting crossing guidance ---
    if "e2_crossing" in args.suites:
        t0 = time.perf_counter()
        tasks = [
            {"arm": arm, "course": course, "profile": prof, "mode": mode}
            for course, prof in product(b.CASE_FIELDS, b.CASE_PROFILES)
            for mode, mode_arms in (("monotonic", arms), ("discrete", ["d12_2a", "static_w_safe", "routeb_s101"]))
            for arm in mode_arms
            if arm in arm_specs
        ]
        print(f"\n[E2 Crossing Guidance] Running {len(tasks)} episodes on {args.workers} workers...", flush=True)
        with ProcessPoolExecutor(max_workers=args.workers, mp_context=ctx) as pool:
            rows = list(pool.map(partial(_run_e2_crossing_worker, arm_specs=arm_specs, hydro=hydro), tasks))
        (args.out_dir / "e2_crossing_rows.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8",
        )
        se2: dict[str, Any] = {"cases": rows, "monotonic_summary": {}}
        for arm in (*arms, "routeb_mean3"):
            sel = [
                r for r in rows
                if r["mode"] == "monotonic" and r["arm"] in (primary_seeds if arm == "routeb_mean3" else (arm,))
            ]
            se2["monotonic_summary"][arm] = {
                "n": len(sel),
                "cte_mean_mm": float(np.mean([r["cross_track_rmse_m"] * 1000.0 for r in sel])),
                "peak_max_mm": float(np.max([r["cross_track_max_m"] * 1000.0 for r in sel])),
                "completion_min_pct": float(np.min([r["path_completion_pct"] for r in sel])),
                "jump_total": int(sum(r["jump_count"] for r in sel)),
                "backward_total": int(sum(r["backward_resets"] for r in sel)),
                "solver_failures": int(sum(r["solver_failures"] for r in sel)),
                "all_finite": all(r["all_finite"] for r in sel),
            }
        report["e2_crossing"] = se2
        _checkpoint()
        print(f"\n=== E2 SELF-INTERSECTING CROSSING GUIDANCE ({time.perf_counter()-t0:.1f}s) ===", flush=True)
        for arm, st in se2["monotonic_summary"].items():
            print(
                f"  {arm:16s} (monotonic): CTE={st['cte_mean_mm']:6.2f}mm PeakMax={st['peak_max_mm']:5.1f}mm "
                f"CompMin={st['completion_min_pct']:5.1f}% Jumps={st['jump_total']} Bwd={st['backward_total']} Fail={st['solver_failures']}",
                flush=True,
            )

    _checkpoint()
    print(f"\nSaved full Phase 5 benchmark report: {out_json} (total {report['total_elapsed_s']:.1f}s)", flush=True)


if __name__ == "__main__":
    main()
