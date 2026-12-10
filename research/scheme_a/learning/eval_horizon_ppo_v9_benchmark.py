#!/usr/bin/env python3
"""Evaluate Phase D v9 horizon PPO on held-out final_test (Suite A/B, E1, E2) with Holm-Wilcoxon tests."""
from __future__ import annotations

import os

for _thread_var in (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "BLIS_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    "NUMEXPR_NUM_THREADS",
):
    os.environ[_thread_var] = "1"

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
import csv
from dataclasses import asdict, dataclass, replace
import fcntl
import hashlib
from io import StringIO
from itertools import product
import json
import math
import multiprocessing
from pathlib import Path
from statistics import mean
from time import monotonic
from typing import Any, BinaryIO
from unittest.mock import patch

import numpy as np

from calibrate_phase_b import E2_V2, NORM_ENERGY_KEY, _normalized_energy, hydro_params
from closed_loop_metrics import path_polyline_metrics
from diagnose_gp_regression import paired_wilcoxon_and_bootstrap
import eval_paper_v8_benchmark as v8_bench
import eval_robustness_ablation as robustness
from fusion_controller import FusionController, GpTrustGateConfig
from horizon_ppo_v9 import (
    C02_TRUST_CONFIG,
    HorizonPolicySnapshot,
    compose_observation_v3,
)
from ppo_proposal_node import advance_progress, reference_arcs_and_curvature
from probe_horizon_leverage_d0 import curvature_preview

WORKDIR_D = Path(
    "/home/trevor/MPC/03_方案A_研发全周期产物库/08_后续研发与新批次产物/"
    "scheme_A_oe_paper_v9_horizon_ppo_work"
)
WORKDIR_B_EVAL = Path(
    "/home/trevor/MPC/03_方案A_研发全周期产物库/08_后续研发与新批次产物/"
    "scheme_A_oe_paper_v8_adaptive_gp_nmpc_work/eval"
)
V8_SELECTION = Path(
    "/home/trevor/MPC/03_方案A_研发全周期产物库/08_后续研发与新批次产物/"
    "scheme_A_oe_paper_v8_work/phase_c_ppo_v8/v8_calibration_selection.json"
)

EXPECTED_E2_V2_SHA256 = "bf413e6903cf59e8b9def3157d78c6edc223b474c3ee93974a492888016c2452"
EXPECTED_SPLIT_SHA256 = "dd02b70a9990bf1b700940af893990fc4b442a9d91f6470a83ee7d83b017f5aa"
EXPECTED_GP_SHA256 = "0458ff42752f45838b2c5c1f866533027d450a13ee7da087ea26378ea8f7578e"
EXPECTED_OPTION_B_SUMMARY_SHA256 = "bc7c0250771eda647262f0a2d0c2516f81d1c0c5e13ca41600472a81c2a97519"
EXPECTED_S42_BEST_CTE_SHA256 = "1e0dfa032060003953cc5ba0829d95f6baf0313895a0ee97709147f2ab4f5b3f"

SEEDS = (42, 101, 202, 303, 404)
SEED_OFFSETS = (0, 1, 2)
PROFILES = robustness.PLANT_PROFILES
REGIMES = tuple(robustness.REGIMES)
E1_REGIMES = ("R0_clean", "R4_combined_nominal", "R5_combined_harsh")
E1_SWITCH_TICK = 150
E1_POST_START = 175
E1_DIRECTIONS = (
    ("manifest", "negative_combination", 0.20),
    ("negative_combination", "manifest", 0.80),
)
E1_TRACE_EPISODES = (
    "ep_50_test_heldout_combination_left_turn",
    "ep_52_test_heldout_combination_s_turn",
)
SUBGROUPS = v8_bench.SUBGROUPS
TICKS, DT = robustness.DEFAULT_TICKS, robustness.DT
CTE = "cross_track_rmse_m"
PROGRESS = "along_track_progress_m"
ENERGY = "energy_per_meter"
TV = "tv_per_step"
OPTION_B_ARMS = (
    "tuned_los_pid",
    "nominal_nmpc",
    "gp_z2_only",
    "dob_nmpc",
    "gp_dob_nmpc",
    "adaptive_gp_dob_nmpc",
)
FRESH_AB_ARMS = (
    "gp_dob_ppo_v8_smooth",
    "d12_analytic",
    *(f"v9_s{s}_best_cte" for s in SEEDS),
)
ALL_ARMS = (*OPTION_B_ARMS, *FRESH_AB_ARMS)
V9_SEED_ARMS = tuple(f"v9_s{s}_best_cte" for s in SEEDS)
PRIMARY_ARM = "v9_s42_best_cte"
ENSEMBLE_ARM = "v9_5seed_cell_mean"
COMPARATORS = (
    "gp_dob_nmpc",
    "dob_nmpc",
    "gp_dob_ppo_v8_smooth",
    "adaptive_gp_dob_nmpc",
    "d12_analytic",
)
PAIRED_METRICS = (CTE, ENERGY, NORM_ENERGY_KEY, TV, PROGRESS)
CASE_FIELDS = ("figure8", "survey_line")
CASE_PROFILES = ("nominal", "negative_combination")

BASE_C02_ARM = replace(
    robustness.ARMS["gp_dob_nmpc"],
    label="Adaptive GP+DOB-NMPC",
    gp_trust_enabled=True,
    gp_trust_config=C02_TRUST_CONFIG,
    dob_pole_force=0.80,
    dob_pole_moment=0.86,
    gp_rti_max_passes=1,
)


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _write_json(path: Path, doc: Any) -> None:
    _write_atomic(path, json.dumps(doc, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def _append_progress(fh: BinaryIO, row: dict) -> None:
    line = (json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    fh.write(line)
    fh.flush()
    os.fsync(fh.fileno())


def _finite_or_none(val: Any) -> float | None:
    if val is None:
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def _mean_finite(values) -> float | None:
    vals = [float(v) for v in values if v is not None and math.isfinite(float(v))]
    return (sum(vals) / len(vals)) if vals else None


def heldout_base_episodes() -> list[dict]:
    manifest = robustness._read_json(robustness.SPLIT_MANIFEST)["episodes"]
    heldout = sorted(
        (row for row in manifest if row["split"] == "final_test"),
        key=lambda row: row["episode_name"],
    )
    names = {row["episode_name"] for row in heldout}
    cal_names = {row["episode_name"] for row in manifest if row["split"] == "calibration"}
    if len(heldout) != 12 or len(names) != 12 or (names & cal_names):
        raise ValueError("Expected 12 unique final_test episodes disjoint from calibration")
    prof_to_sub = {p: sub for sub, profs in SUBGROUPS.items() for p in profs}
    counts = Counter(prof_to_sub.get(row["profile"]) for row in heldout)
    if counts != {"single_plant": 6, "heldout_combination": 6}:
        raise ValueError(f"Unexpected held-out subgroup counts: {counts}")
    return [{**row, "seed_offset": 0, "subgroup": prof_to_sub[row["profile"]]} for row in heldout]


def expand_seed_episodes(base_episodes: list[dict]) -> list[dict]:
    return [
        {**ep, "seed": int(ep["seed"]) + 10000 * offset, "seed_offset": offset}
        for offset, ep in product(SEED_OFFSETS, base_episodes)
    ]


def verify_locked_inputs() -> dict[str, Any]:
    e2_art = robustness._artifact(E2_V2)
    split_art = robustness._artifact(robustness.SPLIT_MANIFEST)
    gp_art = robustness._artifact(robustness.GP_POOLED)
    opt_b_sum = robustness._artifact(WORKDIR_B_EVAL / "suite_abe_summary.json")
    if e2_art["sha256"] != EXPECTED_E2_V2_SHA256:
        raise ValueError(f"E2_V2 SHA mismatch: {e2_art['sha256']}")
    if split_art["sha256"] != EXPECTED_SPLIT_SHA256:
        raise ValueError(f"SPLIT_MANIFEST SHA mismatch: {split_art['sha256']}")
    if gp_art["sha256"] != EXPECTED_GP_SHA256:
        raise ValueError(f"GP_POOLED SHA mismatch: {gp_art['sha256']}")
    if opt_b_sum["sha256"] != EXPECTED_OPTION_B_SUMMARY_SHA256:
        raise ValueError(f"Option B suite_abe_summary SHA mismatch: {opt_b_sum['sha256']}")

    v8_artifacts, hydro = v8_bench.load_locked_inputs(V8_SELECTION)
    v9_snapshots = {}
    for seed in SEEDS:
        snap_path = WORKDIR_D / "rl_models" / f"v9r5_horizon_s{seed}" / "best_cte" / "horizon_policy.json"
        if not snap_path.is_file():
            raise FileNotFoundError(f"Missing locked v9 snapshot: {snap_path}")
        art = robustness._artifact(snap_path)
        if seed == 42 and art["sha256"] != EXPECTED_S42_BEST_CTE_SHA256:
            raise ValueError(f"s42_best_cte SHA mismatch: {art['sha256']}")
        v9_snapshots[seed] = art

    return {
        "contract": e2_art,
        "split_manifest": split_art,
        "gp_snapshot": gp_art,
        "native_solver": robustness._artifact(Path(robustness.DEFAULT_LIB_PATH)),
        "option_b_summary": opt_b_sum,
        "v8_selection": v8_artifacts,
        "v9_snapshots": v9_snapshots,
        "hydro": hydro,
    }


def load_sealed_option_b_ab() -> list[dict]:
    rows = []
    with (WORKDIR_B_EVAL / "progress_suite_ab.jsonl").open(encoding="utf-8") as fh:
        fh.readline()
        for line in fh:
            if line.strip():
                rows.append(json.loads(line))
    if len(rows) != len(OPTION_B_ARMS) * 648:
        raise ValueError(f"Expected 3,888 Option B Suite A/B rows, got {len(rows)}")
    return rows


def load_sealed_option_b_e1() -> list[dict]:
    rows = []
    with (WORKDIR_B_EVAL / "progress_suite_e1.jsonl").open(encoding="utf-8") as fh:
        fh.readline()
        for line in fh:
            if line.strip():
                rows.append(json.loads(line))
    if len(rows) != 3 * 72:
        raise ValueError(f"Expected 216 Option B Suite E1 rows, got {len(rows)}")
    return rows


def load_sealed_option_b_e2() -> list[dict]:
    doc = robustness._read_json(WORKDIR_B_EVAL / "suite_e2_case_study.json")
    return list(doc["cases"])


@dataclass(frozen=True)
class SuiteABTask:
    episode: dict
    profile: str
    regime: str
    arm: str
    snapshot_path: str | None = None
    onnx_path: str | None = None
    zero_residual: bool = False

    @property
    def key(self) -> tuple:
        return (self.arm, self.profile, self.regime, self.episode["episode_name"], self.episode["seed_offset"])


class DiscreteReferenceController(FusionController):
    """E2 legacy discrete-offset reference with the E2_V2 solver contract."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **{**kwargs, "projection_mode": "discrete_offset"})

    def step(self, state6, path_xypsi, *args, projection_observer=None, **kwargs):
        if projection_observer is not None:
            offset = path_xypsi[:, :2] - state6[:2]
            nearest = int(np.argmin(np.hypot(offset[:, 0], offset[:, 1])))
            projection_observer(nearest, nearest, 0.0)
        return super().step(state6, path_xypsi, *args, **kwargs)


def _make_horizon_policy_fn(snapshot_path: str, ref_xypsi: np.ndarray, ref_prof: np.ndarray, *, zero_residual: bool):
    snapshot = HorizonPolicySnapshot.from_json(Path(snapshot_path))
    arcs, kappas = reference_arcs_and_curvature(
        ref_xypsi[:, 0], ref_xypsi[:, 1], ref_prof[:, 0], ref_prof[:, 2],
    )
    kappa_ahead_arr = curvature_preview(ref_xypsi)
    prog_state = {"idx": 0}
    action_log: list[list[float]] = []

    def policy(controller: FusionController, state6: np.ndarray):
        prog_state["idx"] = advance_progress(
            ref_xypsi[:, 0], ref_xypsi[:, 1], float(state6[0]), float(state6[1]), prog_state["idx"],
        )
        if zero_residual:
            raw_act = np.zeros(snapshot.action_dim, dtype=np.float64)
        else:
            prev_u = controller.last_committed_anchor
            gp_res0 = controller.observer_gp_residual(state6, prev_u)
            obs = compose_observation_v3(
                state6,
                ref_xypsi[:, 0],
                ref_xypsi[:, 1],
                ref_xypsi[:, 2],
                kappas,
                ref_prof[:, 0],
                ref_prof[:, 2],
                arcs,
                prog_state["idx"],
                prev_u,
                controller.gp_trust,
                gp_res0,
            )
            raw_act = snapshot.predict_raw_action(obs)
        action_log.append([float(v) for v in raw_act])
        return snapshot.raw_to_horizon_action(
            raw_act,
            state6=state6,
            gp_trust=controller.gp_trust,
            kappa_ahead=float(kappa_ahead_arr[prog_state["idx"]]),
        )

    return snapshot, policy, action_log


def _run_c02_replay_case(ep: dict, profile: str, regime: str, hydro: dict) -> dict:
    ref = robustness._reference(ep, TICKS)
    row = robustness.run_robustness_episode(
        ep, "gp_dob_nmpc", regime, ticks=TICKS, plant_profile=profile, contract_path=E2_V2,
        arm_override=BASE_C02_ARM, reference=ref, keep_trajectory=True,
    )
    row[NORM_ENERGY_KEY] = _normalized_energy(row, **hydro)
    return {
        "key": (profile, regime, ep["episode_name"], ep["seed_offset"]),
        CTE: float(row[CTE]),
        PROGRESS: float(row[PROGRESS]),
        NORM_ENERGY_KEY: float(row[NORM_ENERGY_KEY]),
        TV: float(row[TV]),
    }


def check_c02_replay_equivalence(
    sealed_ab_rows: list[dict],
    hydro: dict,
    episodes: list[dict],
    *,
    workers: int = 16,
) -> dict[str, Any]:
    target_ep = sorted((ep for ep in episodes if ep["seed_offset"] == 0), key=lambda e: e["episode_name"])[0]
    sealed_map = {
        (r["profile"], r["regime"], r["episode_name"], r["seed_offset"]): r
        for r in sealed_ab_rows
        if r["arm"] == "adaptive_gp_dob_nmpc" and r["episode_name"] == target_ep["episode_name"] and r["seed_offset"] == 0
    }
    cases = [(target_ep, p, reg) for p, reg in product(PROFILES, REGIMES)]
    if len(sealed_map) != len(cases):
        raise ValueError(f"Expected 18 sealed c02 rows for {target_ep['episode_name']}, found {len(sealed_map)}")
    with ProcessPoolExecutor(max_workers=min(workers, len(cases)), mp_context=multiprocessing.get_context("spawn")) as pool:
        replayed = list(pool.map(
            _run_c02_replay_case,
            [c[0] for c in cases], [c[1] for c in cases], [c[2] for c in cases], [hydro] * len(cases),
        ))
    max_cte_diff = 0.0
    max_prog_diff = 0.0
    max_enorm_diff = 0.0
    for rec in replayed:
        ref = sealed_map[rec["key"]]
        max_cte_diff = max(max_cte_diff, abs(rec[CTE] - float(ref[CTE])))
        max_prog_diff = max(max_prog_diff, abs(rec[PROGRESS] - float(ref[PROGRESS])))
        max_enorm_diff = max(max_enorm_diff, abs(rec[NORM_ENERGY_KEY] - float(ref[NORM_ENERGY_KEY])))
    if max_cte_diff > 1e-9 or max_prog_diff > 1e-9:
        raise RuntimeError(
            f"c02 replay equivalence failed: cte_diff={max_cte_diff:.3e}, prog_diff={max_prog_diff:.3e}"
        )
    return {
        "episode": target_ep["episode_name"],
        "cases_checked": len(cases),
        "max_cte_diff_m": max_cte_diff,
        "max_prog_diff_m": max_prog_diff,
        "max_energy_norm_diff": max_enorm_diff,
        "passed": True,
    }


def _run_suite_ab_task(task: SuiteABTask, hydro: dict) -> dict:
    ep = task.episode
    ref_xypsi, ref_prof = robustness._reference(ep, TICKS)
    action_log: list[list[float]] = []
    if task.arm == "gp_dob_ppo_v8_smooth":
        arm_cfg = v8_bench.Checkpoint(404, "s4_dr", Path(task.onnx_path)).arm(0.01)
        row = robustness.run_robustness_episode(
            ep, task.arm, task.regime, ticks=TICKS, plant_profile=task.profile,
            contract_path=E2_V2, arm_override=arm_cfg, reference=(ref_xypsi, ref_prof),
        )
    else:
        snap, policy, action_log = _make_horizon_policy_fn(
            task.snapshot_path, ref_xypsi, ref_prof, zero_residual=task.zero_residual,
        )
        row = robustness.run_robustness_episode(
            ep, "gp_dob_nmpc", task.regime, ticks=TICKS, plant_profile=task.profile,
            contract_path=E2_V2, arm_override=BASE_C02_ARM, reference=(ref_xypsi, ref_prof),
            horizon_policy=policy, horizon_config=snap.horizon_config(), keep_trajectory=True,
        )
    n = int(row["ticks_executed"])
    row[NORM_ENERGY_KEY] = _normalized_energy(row, **hydro)
    beta = row.get("gp_trust_beta_trace", [])
    acts = np.asarray(action_log, dtype=np.float64) if action_log else None
    return {
        "episode_name": ep["episode_name"],
        "seed": int(ep["seed"]),
        "seed_offset": int(ep["seed_offset"]),
        "split": ep["split"],
        "subgroup": ep["subgroup"],
        "maneuver": ep["maneuver"],
        "profile": task.profile,
        "regime": task.regime,
        "arm": task.arm,
        "success": bool(row["success"] and n == TICKS),
        "all_finite": bool(row["all_finite"]),
        "solver_failures": int(row["solver_failures"]),
        "first_solver_error": row["first_solver_error"],
        "ticks_executed": n,
        CTE: _finite_or_none(row[CTE]),
        "cross_track_max_m": _finite_or_none(row["cross_track_max_m"]),
        "heading_rmse_rad": _finite_or_none(row["heading_rmse_rad"]),
        PROGRESS: _finite_or_none(row[PROGRESS]),
        "signed_surge_error_mps": _finite_or_none(row["signed_surge_error_mps"]),
        ENERGY: _finite_or_none(row[ENERGY]),
        NORM_ENERGY_KEY: _finite_or_none(row[NORM_ENERGY_KEY]),
        TV: _finite_or_none(row[TV]),
        "solver_ms_mean": _finite_or_none(row["solver_ms_mean"]),
        "solver_ms_max": _finite_or_none(row["solver_ms_max"]),
        "gp_trust_beta_mean": float(np.mean(beta)) if beta else None,
        "gp_trust_beta_final": float(beta[-1]) if beta else None,
        "action_abs_mean": [float(v) for v in np.mean(np.abs(acts), axis=0)] if acts is not None else None,
    }


def _settling_time(beta: list[float], threshold: float, *, rising: bool) -> dict:
    for tick in range(E1_SWITCH_TICK, len(beta)):
        if (beta[tick] >= threshold) if rising else (beta[tick] <= threshold):
            return {
                "status": "already_met" if tick == E1_SWITCH_TICK else "crossed",
                "tick": tick,
                "seconds": (tick - E1_SWITCH_TICK) * DT,
            }
    return {"status": "not_reached", "tick": None, "seconds": None}


@dataclass(frozen=True)
class SuiteE1Task:
    episode: dict
    profile: str
    target: str
    threshold: float
    regime: str
    arm: str
    snapshot_path: str
    zero_residual: bool
    keep_trace: bool

    @property
    def key(self) -> tuple:
        return (self.arm, self.profile, self.target, self.regime, self.episode["episode_name"])


def _run_suite_e1_task(task: SuiteE1Task, hydro: dict) -> dict:
    ep = task.episode
    ref_xypsi, ref_prof = robustness._reference(ep, TICKS)
    snap, policy, _ = _make_horizon_policy_fn(
        task.snapshot_path, ref_xypsi, ref_prof, zero_residual=task.zero_residual,
    )
    row = robustness.run_robustness_episode(
        ep, "gp_dob_nmpc", task.regime, ticks=TICKS, plant_profile=task.profile,
        contract_path=E2_V2, arm_override=BASE_C02_ARM, reference=(ref_xypsi, ref_prof),
        plant_switch=(E1_SWITCH_TICK, task.target),
        horizon_policy=policy, horizon_config=snap.horizon_config(), keep_trajectory=True,
    )
    n = int(row["ticks_executed"])
    row[NORM_ENERGY_KEY] = _normalized_energy(row, **hydro)
    beta = [float(v) for v in row.get("gp_trust_beta_trace", [0.5] * n)]
    states = row["states_end"]
    cte_tick = [_finite_or_none(path_polyline_metrics(s[None], ref_xypsi)[CTE]) for s in states]
    pre_mse = _mean_finite(v * v for v in cte_tick[:E1_SWITCH_TICK] if v is not None)
    post_mse = _mean_finite(v * v for v in cte_tick[E1_POST_START:TICKS] if v is not None)
    rec = {
        "episode_name": ep["episode_name"],
        "seed": int(ep["seed"]),
        "seed_offset": int(ep.get("seed_offset", 0)),
        "split": ep["split"],
        "subgroup": ep["subgroup"],
        "maneuver": ep["maneuver"],
        "profile": task.profile,
        "to_profile": task.target,
        "regime": task.regime,
        "arm": task.arm,
        "success": bool(row["success"] and n == TICKS),
        "all_finite": bool(row["all_finite"]),
        "solver_failures": int(row["solver_failures"]),
        "first_solver_error": row["first_solver_error"],
        "ticks_executed": n,
        CTE: _finite_or_none(row[CTE]),
        PROGRESS: _finite_or_none(row[PROGRESS]),
        ENERGY: _finite_or_none(row[ENERGY]),
        NORM_ENERGY_KEY: _finite_or_none(row[NORM_ENERGY_KEY]),
        TV: _finite_or_none(row[TV]),
        "solver_ms_mean": _finite_or_none(row["solver_ms_mean"]),
        "solver_ms_max": _finite_or_none(row["solver_ms_max"]),
        "threshold": task.threshold,
        "settling": _settling_time(beta, task.threshold, rising=(task.target == "manifest")),
        "pre": {CTE: math.sqrt(pre_mse) if pre_mse is not None else None, "gp_trust_beta_mean": _mean_finite(beta[:E1_SWITCH_TICK])},
        "post": {CTE: math.sqrt(post_mse) if post_mse is not None else None, "gp_trust_beta_mean": _mean_finite(beta[E1_POST_START:TICKS])},
    }
    if task.keep_trace:
        rec["trace"] = {
            "tick": list(range(n)),
            "cte_m": cte_tick,
            "gp_trust_beta_trace": beta,
        }
    return rec


def _run_e2_case_worker(
    course: str, profile: str, arm_name: str, mode: str, snapshot_path: str, zero_residual: bool, hydro: dict,
) -> tuple[dict, list[dict]]:
    path, speed_prof, length = v8_bench.case_reference(course)
    ticks = math.ceil((length + 4.8) / (v8_bench.CASE_SPEED * DT))
    ep = {"episode_name": course, "maneuver": course, "seed": v8_bench.CASE_SEED, "cruise_speed": v8_bench.CASE_SPEED}
    snap, policy, _ = _make_horizon_policy_fn(snapshot_path, path, speed_prof, zero_residual=zero_residual)

    def _roll():
        return robustness.run_robustness_episode(
            ep, "gp_dob_nmpc", v8_bench.CASE_REGIME, ticks=ticks, plant_profile=profile,
            contract_path=E2_V2, arm_override=BASE_C02_ARM, reference=(path, speed_prof),
            reference_window=(mode == "monotonic", *v8_bench.CASE_WINDOW),
            horizon_policy=policy, horizon_config=snap.horizon_config(),
            keep_trajectory=True, keep_projection=True,
        )

    if mode == "discrete":
        with patch.object(robustness, "FusionController", DiscreteReferenceController):
            row = _roll()
    else:
        row = _roll()
    states = row["states_end"]
    projs = row["projections"]
    if not row["all_finite"] or len(projs) != len(states):
        raise ValueError(f"Incomplete E2 telemetry for {course}/{profile}/{arm_name}/{mode}")
    cte, ordered_s, path_s = v8_bench._case_geometry(states, path, speed_prof, length)
    delta, jumps = v8_bench.projection_jumps([n_idx for n_idx, _, _ in projs])
    beta = row.get("gp_trust_beta_trace", [0.5] * len(states))
    trace = []
    for tick, ((nearest, seg, frac), st) in enumerate(zip(projs, states)):
        end = min(seg + 1, len(path_s) - 1)
        trace.append({
            "tick": tick, "t_s": tick * DT,
            **dict(zip(("x", "y", "psi", "u", "v", "r"), map(float, st))),
            "cte_m": cte[tick], "nearest_idx": nearest,
            "proj_s": float(path_s[seg] + frac * (path_s[end] - path_s[seg])),
            "delta_idx": int(delta[tick]), "jump": int(jumps[tick]),
            "ordered_s": ordered_s[tick], "gp_trust_beta": float(beta[tick]),
        })
    effort = robustness._control_effort(row["u_exec"], ordered_s[-1]) if ordered_s[-1] > 0 else {ENERGY: None}
    summary = {
        "course": course, "profile": profile, "arm": arm_name, "mode": mode,
        "course_length_m": length, "ordered_progress_m": float(ordered_s[-1]),
        "path_completion_pct": 100.0 * min(1.0, ordered_s[-1] / length),
        "jump_count": int(jumps.sum()), "backward_resets": int((delta < -2).sum()),
        "max_abs_delta_idx": int(np.abs(delta).max()),
        CTE: math.sqrt(mean(v * v for v in cte)),
        "cross_track_max_m": float(max(cte)),
        ENERGY: effort[ENERGY],
        NORM_ENERGY_KEY: _normalized_energy({**row, ENERGY: effort[ENERGY]}, **hydro),
        "solver_failures": int(row["solver_failures"]),
        "solver_ms_mean": float(row["solver_ms_mean"]),
        "solver_ms_max": float(row["solver_ms_max"]),
        "first_solver_error": row["first_solver_error"],
        "ticks_executed": int(row["ticks_executed"]), "ticks": ticks,
        "success": bool(row["success"] and len(states) == ticks),
    }
    return summary, trace


def _run_resumable(
    pool: ProcessPoolExecutor,
    path: Path,
    tasks: list,
    worker_fn,
    record_key_fn,
    signature_obj: dict,
    hydro: dict,
) -> list[dict]:
    by_key = {t.key: t for t in tasks}
    if len(by_key) != len(tasks):
        raise ValueError(f"Duplicate task keys for {path.name}")
    sig = hashlib.sha256(json.dumps(signature_obj, sort_keys=True, default=str).encode()).hexdigest()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        fh.seek(0)
        header = fh.readline()
        saved: dict[tuple, dict] = {}
        if not header.endswith(b"\n"):
            fh.truncate(0)
            _append_progress(fh, {"signature": sig})
        else:
            if json.loads(header) != {"signature": sig}:
                raise ValueError(f"Resumable log signature mismatch: {path}")
            end = len(header)
            for line in fh:
                if not line.endswith(b"\n"):
                    fh.truncate(end)
                    fh.flush()
                    os.fsync(fh.fileno())
                    break
                row = json.loads(line)
                k = record_key_fn(row)
                if k in saved or k not in by_key:
                    raise ValueError(f"Unexpected or duplicate row {k} in {path}")
                saved[k] = row
                end += len(line)
        pending = {pool.submit(worker_fn, t, hydro): k for k, t in by_key.items() if k not in saved}
        print(f"{path.stem}: {len(saved)} reused, {len(pending)} pending", flush=True)
        for idx, fut in enumerate(as_completed(pending), 1):
            k = pending[fut]
            row = fut.result()
            if record_key_fn(row) != k:
                raise ValueError(f"Worker key mismatch: expected {k}, got {record_key_fn(row)}")
            _append_progress(fh, row)
            saved[k] = row
            if idx % 72 == 0 or idx == len(pending):
                print(f"{path.stem}: {len(saved)}/{len(tasks)}", flush=True)
    return [saved[k] for k in by_key]


def holm_adjust(p_values: list[float]) -> list[float]:
    """Return Holm-Bonferroni step-down adjusted p-values in the input order."""
    m = len(p_values)
    if m == 0:
        return []
    order = sorted(range(m), key=lambda i: p_values[i])
    adjusted = [1.0] * m
    running_max = 0.0
    for rank, orig_idx in enumerate(order):
        val = min(1.0, (m - rank) * float(p_values[orig_idx]))
        running_max = max(running_max, val)
        adjusted[orig_idx] = running_max
    return adjusted


def _aggregate_ab_rows(rows: list[dict]) -> dict[str, Any]:
    n = len(rows)
    succ = sum(1 for r in rows if r["success"])
    ctes = [float(r[CTE]) for r in rows if r["success"] and r.get(CTE) is not None]
    return {
        "N": n,
        "successful_episodes": succ,
        "success_pct": 100.0 * succ / n if n else 0.0,
        "solver_failures": int(sum(int(r["solver_failures"]) for r in rows)),
        CTE: float(np.sqrt(np.mean(np.square(ctes)))) if ctes else None,
        "cross_track_mean_ep_rmse_m": _mean_finite(r.get(CTE) for r in rows),
        "cross_track_max_m": max((float(r["cross_track_max_m"]) for r in rows if r.get("cross_track_max_m") is not None), default=None),
        PROGRESS: _mean_finite(r.get(PROGRESS) for r in rows),
        ENERGY: _mean_finite(r.get(ENERGY) for r in rows),
        NORM_ENERGY_KEY: _mean_finite(r.get(NORM_ENERGY_KEY) for r in rows),
        TV: _mean_finite(r.get(TV) for r in rows),
        "solver_ms_mean": _mean_finite(r.get("solver_ms_mean") for r in rows),
        "solver_ms_max": max((float(r["solver_ms_max"]) for r in rows if r.get("solver_ms_max") is not None), default=None),
    }


def summarize_v9_five_seeds(
    seed_scope_docs: dict[str, dict[str, Any]],
    c02_scope_doc: dict[str, Any],
    d12_scope_doc: dict[str, Any],
) -> dict[str, Any]:
    """Compute cross-seed mean/std/min/max and win counts over the 5 locked v9 seeds."""
    ordered = [seed_scope_docs[name] for name in V9_SEED_ARMS if name in seed_scope_docs]
    ctes_mm = np.asarray([float(d[CTE]) * 1000.0 for d in ordered], dtype=np.float64)
    progs_m = np.asarray([float(d[PROGRESS]) for d in ordered], dtype=np.float64)
    enorms = np.asarray([float(d[NORM_ENERGY_KEY]) for d in ordered], dtype=np.float64)
    tvs = np.asarray([float(d[TV]) for d in ordered], dtype=np.float64)
    c02_cte_mm = float(c02_scope_doc[CTE]) * 1000.0
    d12_cte_mm = float(d12_scope_doc[CTE]) * 1000.0
    ddof = 1 if len(ordered) > 1 else 0
    return {
        "n_seeds": len(ordered),
        "cte_mean_mm": float(np.mean(ctes_mm)),
        "cte_std_mm": float(np.std(ctes_mm, ddof=ddof)),
        "cte_median_mm": float(np.median(ctes_mm)),
        "cte_min_mm": float(np.min(ctes_mm)),
        "cte_max_mm": float(np.max(ctes_mm)),
        "delta_vs_c02_mean_mm": float(np.mean(ctes_mm) - c02_cte_mm),
        "delta_vs_d12_mean_mm": float(np.mean(ctes_mm) - d12_cte_mm),
        "prog_mean_m": float(np.mean(progs_m)),
        "prog_std_m": float(np.std(progs_m, ddof=ddof)),
        "energy_norm_mean": float(np.mean(enorms)),
        "energy_norm_std": float(np.std(enorms, ddof=ddof)),
        "tv_mean": float(np.mean(tvs)),
        "tv_std": float(np.std(tvs, ddof=ddof)),
        "total_solver_failures": int(sum(int(d["solver_failures"]) for d in ordered)),
        "seeds_beating_c02": int(np.sum(ctes_mm < c02_cte_mm)),
        "seeds_beating_d12": int(np.sum(ctes_mm < d12_cte_mm)),
    }


def _scope_predicates() -> list[tuple[str, Any]]:
    scopes: list[tuple[str, Any]] = [("pooled", lambda r: True)]
    for prof in PROFILES:
        scopes.append((f"profile:{prof}", lambda r, p=prof: r["profile"] == p))
    for sub in SUBGROUPS:
        scopes.append((f"subgroup:{sub}", lambda r, s=sub: r["subgroup"] == s))
    for reg in REGIMES:
        scopes.append((f"regime:{reg}", lambda r, rg=reg: r["regime"] == rg))
    return scopes


def _row_case_key(r: dict) -> tuple:
    return (r["profile"], r["regime"], r["episode_name"], int(r["seed_offset"]), int(r["seed"]))


def build_ensemble_rows(rows_by_arm: dict[str, list[dict]]) -> list[dict]:
    maps = [{_row_case_key(r): r for r in rows_by_arm[arm]} for arm in V9_SEED_ARMS]
    keys = sorted(maps[0].keys())
    out = []
    for k in keys:
        members = [m[k] for m in maps]
        first = members[0]
        rec = {
            **{f: first[f] for f in ("episode_name", "seed", "seed_offset", "split", "subgroup", "maneuver", "profile", "regime")},
            "arm": ENSEMBLE_ARM,
            "success": all(m["success"] for m in members),
            "all_finite": all(m["all_finite"] for m in members),
            "solver_failures": sum(int(m["solver_failures"]) for m in members),
            "ticks_executed": min(int(m["ticks_executed"]) for m in members),
        }
        for metric in (*PAIRED_METRICS, "cross_track_max_m", "heading_rmse_rad", "solver_ms_mean"):
            rec[metric] = _mean_finite(m.get(metric) for m in members)
        rec["solver_ms_max"] = max(float(m["solver_ms_max"]) for m in members if m.get("solver_ms_max") is not None)
        out.append(rec)
    return out


def compute_paired_holm_tests(rows_by_arm: dict[str, list[dict]]) -> dict[str, Any]:
    scopes = _scope_predicates()
    out: dict[str, Any] = {}
    for target in (PRIMARY_ARM, ENSEMBLE_ARM):
        t_map = {_row_case_key(r): r for r in rows_by_arm[target]}
        target_res: dict[str, Any] = {}
        for metric in PAIRED_METRICS:
            entries = []
            raw_p = []
            for scope_name, pred in scopes:
                for comp in COMPARATORS:
                    c_map = {_row_case_key(r): r for r in rows_by_arm[comp]}
                    pairs = [
                        (t_map[k][metric], c_map[k][metric])
                        for k in sorted(t_map.keys())
                        if pred(t_map[k]) and t_map[k]["success"] and c_map[k]["success"]
                        and t_map[k].get(metric) is not None and c_map[k].get(metric) is not None
                    ]
                    stats = paired_wilcoxon_and_bootstrap(
                        [p[0] for p in pairs], [p[1] for p in pairs],
                        n_boot=10000, seed=42, tie_eps=(1e-4 if metric == CTE else 0.0),
                    )
                    entries.append((scope_name, comp, stats))
                    raw_p.append(float(stats["wilcoxon_p"]))
            adj_p = holm_adjust(raw_p)
            metric_doc: dict[str, Any] = {s: {} for s, _ in scopes}
            for (scope_name, comp, stats), ph in zip(entries, adj_p):
                metric_doc[scope_name][comp] = {**stats, "wilcoxon_p_holm": float(ph)}
            target_res[metric] = metric_doc
        out[target] = target_res
    return out


def render_markdown(doc: dict[str, Any]) -> str:
    rep = doc["replay_equivalence_check"]
    lines = [
        "# WP-D2 Held-Out `final_test` Full Matrix Benchmark (`N = 648` cases/arm)",
        "",
        f"- **c02 Replay Equivalence**: `max_cte_diff = {rep['max_cte_diff_m']:.3e} m`, `max_prog_diff = {rep['max_prog_diff_m']:.3e} m` (`{rep['cases_checked']}` cases, PASS)",
        f"- **Solver Feasibility**: `A/B = {doc['solver_feasibility']['suite_ab_failures']} fails`, `E1 = {doc['solver_feasibility']['suite_e1_failures']} fails`, `E2 = {doc['solver_feasibility']['suite_e2_failures']} fails`",
        "",
        "## Suite A/B Pooled (`N = 648` cases/arm)",
        "",
        "| Arm | CTE (mm) | Progress (m) | `E/m norm` | `TV/step` (N) | Fails | Mean Solve (ms) |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    c02_p = doc["suite_ab"]["arms"]["adaptive_gp_dob_nmpc"]["pooled"]
    d12_p = doc["suite_ab"]["arms"]["d12_analytic"]["pooled"]
    for arm in ALL_ARMS:
        m = doc["suite_ab"]["arms"][arm]["pooled"]
        solve_str = f"{m['solver_ms_mean']:.3f}" if m.get("solver_ms_mean") is not None else "n/a"
        lines.append(
            f"| `{arm}` | {m[CTE]*1000:.3f} | {m[PROGRESS]:.2f} | {m[NORM_ENERGY_KEY]:.2f} | "
            f"{m[TV]:.3f} | {m['solver_failures']} | {solve_str} |"
        )
    v5p = doc["suite_ab"]["v9_5seed_summary"]["pooled"]
    lines += [
        "",
        f"**`v9` 5-Seed Pooled**: `{v5p['cte_mean_mm']:.3f} ± {v5p['cte_std_mm']:.3f} mm` "
        f"(median `{v5p['cte_median_mm']:.3f}`, range `{v5p['cte_min_mm']:.3f}..{v5p['cte_max_mm']:.3f}` mm, "
        f"Δ vs `c02` `{v5p['delta_vs_c02_mean_mm']:+.3f} mm`, Δ vs `d12_analytic` `{v5p['delta_vs_d12_mean_mm']:+.3f} mm`, "
        f"beat `c02` `{v5p['seeds_beating_c02']}/5`, beat `d12` `{v5p['seeds_beating_d12']}/5`, fails `{v5p['total_solver_failures']}`).",
        "",
        "## Paired Holm-Wilcoxon (`v9_s42_best_cte` Pooled CTE)",
        "",
        "| Comparator | Mean Δ CTE (mm) | 95% Bootstrap CI (mm) | `p_holm` | W / T / L |",
        "|---|---:|---|---:|---:|",
    ]
    for comp, st in doc["paired_holm"][PRIMARY_ARM][CTE]["pooled"].items():
        lines.append(
            f"| vs `{comp}` | {st['mean_diff']*1000:+.3f} | "
            f"[{st['bootstrap_ci95_low']*1000:+.3f}, {st['bootstrap_ci95_high']*1000:+.3f}] | "
            f"{st['wilcoxon_p_holm']:.2e} | {st['wins']}/{st['ties']}/{st['losses']} |"
        )
    lines += [
        "",
        "## Suite A/B By Profile & Regime (`CTE mm`)",
        "",
        "| Scope | `gp_dob_nmpc` | `v8_smooth` | `c02` | `d12_analytic` | `v9_s42` | `v9` 5-Seed Mean ± Std |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for scope_name, _ in _scope_predicates():
        row_cells = []
        for arm in ("gp_dob_nmpc", "gp_dob_ppo_v8_smooth", "adaptive_gp_dob_nmpc", "d12_analytic", PRIMARY_ARM):
            row_cells.append(f"{doc['suite_ab']['arms'][arm][scope_name][CTE]*1000:.3f}")
        v5s = doc["suite_ab"]["v9_5seed_summary"][scope_name]
        lines.append(
            f"| `{scope_name}` | " + " | ".join(row_cells) +
            f" | {v5s['cte_mean_mm']:.3f} ± {v5s['cte_std_mm']:.3f} |"
        )
    lines += [
        "",
        "## Suite E1 Online Plant Switching (`tick = 150`, `N = 12` per cell)",
        "",
        "| Direction | Regime | Arm | CTE (mm) | Pre CTE (mm) | Post CTE (mm) | Pre `beta` | Post `beta` | Settling (s) | Reached | Fails |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for g in doc["suite_e1"]["groups"]:
        s_str = f"{g['settling_mean_s']:.2f}" if g.get("settling_mean_s") is not None else "n/a"
        pre_b = f"{g['pre_beta_mean']:.3f}" if g.get("pre_beta_mean") is not None else "n/a"
        post_b = f"{g['post_beta_mean']:.3f}" if g.get("post_beta_mean") is not None else "n/a"
        lines.append(
            f"| `{g['from_profile']}->{g['to_profile']}` | `{g['regime']}` | `{g['arm']}` | "
            f"{g['cte_mm']:.3f} | {g['pre_cte_mm']:.3f} | {g['post_cte_mm']:.3f} | "
            f"{pre_b} | {post_b} | {s_str} | "
            f"{g['settling_reached']}/{g['N']} | {g['solver_failures']} |"
        )
    lines += [
        "",
        "## Suite E2 Monotonic Progress Window Case Study",
        "",
        "| Course | Profile | Arm | Mode | CTE (mm) | Max CTE (mm) | Progress (m) | Completion (%) | Jumps | Fails |",
        "|---|---|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for c in doc["suite_e2"]["cases"]:
        lines.append(
            f"| `{c['course']}` | `{c['profile']}` | `{c['arm']}` | `{c['mode']}` | "
            f"{c[CTE]*1000:.3f} | {c['cross_track_max_m']*1000:.3f} | "
            f"{c['ordered_progress_m']:.2f} | {c['path_completion_pct']:.1f} | "
            f"{c['jump_count']} | {c['solver_failures']} |"
        )
    return "\n".join(lines) + "\n"


def run_benchmark(workers: int = 16, out_dir: Path = WORKDIR_D / "d2_eval") -> dict[str, Any]:
    t0 = monotonic()
    out_dir.mkdir(parents=True, exist_ok=True)
    inputs = verify_locked_inputs()
    hydro = inputs["hydro"]
    base_eps = heldout_base_episodes()
    seed_eps = expand_seed_episodes(base_eps)

    sealed_ab = load_sealed_option_b_ab()
    sealed_e1 = load_sealed_option_b_e1()
    sealed_e2 = load_sealed_option_b_e2()

    replay_check = check_c02_replay_equivalence(sealed_ab, hydro, seed_eps, workers=workers)
    print(f"Replay equivalence check PASSED: max_cte_diff={replay_check['max_cte_diff_m']:.3e} m", flush=True)

    v8_onnx = inputs["v8_selection"]["policies"]["404"]["onnx"]["path"]
    s42_snap = inputs["v9_snapshots"][42]["path"]

    ab_tasks: list[SuiteABTask] = []
    for ep, prof, reg in product(seed_eps, PROFILES, REGIMES):
        ab_tasks.append(SuiteABTask(ep, prof, reg, "gp_dob_ppo_v8_smooth", onnx_path=v8_onnx))
        ab_tasks.append(SuiteABTask(ep, prof, reg, "d12_analytic", snapshot_path=s42_snap, zero_residual=True))
        for s in SEEDS:
            ab_tasks.append(SuiteABTask(
                ep, prof, reg, f"v9_s{s}_best_cte",
                snapshot_path=inputs["v9_snapshots"][s]["path"], zero_residual=False,
            ))

    e1_tasks: list[SuiteE1Task] = []
    for ep in base_eps:
        for src_prof, dst_prof, thr in E1_DIRECTIONS:
            for reg in E1_REGIMES:
                for arm_name, snap_p, is_zero in (
                    ("d12_analytic", s42_snap, True),
                    *((f"v9_s{s}_best_cte", inputs["v9_snapshots"][s]["path"], False) for s in SEEDS),
                ):
                    e1_tasks.append(SuiteE1Task(
                        ep, src_prof, dst_prof, thr, reg, arm_name, snap_p, is_zero,
                        keep_trace=(arm_name in ("d12_analytic", PRIMARY_ARM) and ep["episode_name"] in E1_TRACE_EPISODES),
                    ))

    with ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context("spawn")) as pool:
        try:
            ab_fresh = _run_resumable(
                pool,
                out_dir / "progress_d2_suite_ab.jsonl",
                ab_tasks,
                _run_suite_ab_task,
                lambda r: (r["arm"], r["profile"], r["regime"], r["episode_name"], int(r["seed_offset"])),
                {"v8_onnx": inputs["v8_selection"]["policies"]["404"]["onnx"], "v9_snapshots": inputs["v9_snapshots"], "n": len(ab_tasks)},
                hydro,
            )
            e1_fresh = _run_resumable(
                pool,
                out_dir / "progress_d2_suite_e1.jsonl",
                e1_tasks,
                _run_suite_e1_task,
                lambda r: (r["arm"], r["profile"], r["to_profile"], r["regime"], r["episode_name"]),
                {"v9_snapshots": inputs["v9_snapshots"], "n": len(e1_tasks)},
                hydro,
            )

            e2_specs = [
                (course, prof, "d12_analytic", "monotonic", s42_snap, True)
                for course, prof in product(CASE_FIELDS, CASE_PROFILES)
            ] + [
                (course, prof, PRIMARY_ARM, mode, s42_snap, False)
                for course, prof, mode in product(CASE_FIELDS, CASE_PROFILES, ("monotonic", "discrete"))
            ] + [
                (course, prof, f"v9_s{s}_best_cte", "monotonic", inputs["v9_snapshots"][s]["path"], False)
                for s in SEEDS if s != 42
                for course, prof in product(CASE_FIELDS, CASE_PROFILES)
            ]
            e2_futs = {
                pool.submit(_run_e2_case_worker, c, p, a, m, sp, zr, hydro): (c, p, a, m)
                for c, p, a, m, sp, zr in e2_specs
            }
            e2_fresh = []
            for fut, (c, p, a, m) in e2_futs.items():
                summ, trace = fut.result()
                csv_name = f"e2_{c}_{p}_{a}_{m}.csv"
                buf = StringIO()
                writer = csv.DictWriter(buf, fieldnames=list(trace[0]), lineterminator="\n")
                writer.writeheader()
                writer.writerows(trace)
                _write_atomic(out_dir / csv_name, buf.getvalue())
                summ["trace_csv"] = csv_name
                e2_fresh.append(summ)
        finally:
            pool.shutdown(cancel_futures=True)

    # Save Suite E1 traces separately and strip inline trace from summary.
    e1_traces = [r.pop("trace") | {k: r[k] for k in ("arm", "profile", "to_profile", "regime", "episode_name")} for r in e1_fresh if "trace" in r]
    _write_json(out_dir / "suite_e1_v9_switch_traces.json", {"traces": e1_traces})

    rows_by_arm: dict[str, list[dict]] = {a: [] for a in ALL_ARMS}
    for r in sealed_ab:
        if r["arm"] in rows_by_arm:
            rows_by_arm[r["arm"]].append(r)
    for r in ab_fresh:
        rows_by_arm[r["arm"]].append(r)
    rows_by_arm[ENSEMBLE_ARM] = build_ensemble_rows(rows_by_arm)

    scopes = _scope_predicates()
    arms_summary: dict[str, dict[str, Any]] = {}
    for arm in (*ALL_ARMS, ENSEMBLE_ARM):
        arms_summary[arm] = {s_name: _aggregate_ab_rows([r for r in rows_by_arm[arm] if pred(r)]) for s_name, pred in scopes}

    v9_5seed_summary = {
        s_name: summarize_v9_five_seeds(
            {a: arms_summary[a][s_name] for a in V9_SEED_ARMS},
            arms_summary["adaptive_gp_dob_nmpc"][s_name],
            arms_summary["d12_analytic"][s_name],
        )
        for s_name, _ in scopes
    }

    paired_holm = compute_paired_holm_tests(rows_by_arm)

    all_e1 = sealed_e1 + e1_fresh
    e1_groups = []
    for (src, dst, _), reg, arm_name in product(
        E1_DIRECTIONS, E1_REGIMES, ("dob_nmpc", "gp_dob_nmpc", "adaptive_gp_dob_nmpc", "d12_analytic", *V9_SEED_ARMS)
    ):
        sub = [r for r in all_e1 if r["profile"] == src and r["to_profile"] == dst and r["regime"] == reg and r["arm"] == arm_name]
        settled = [r["settling"]["seconds"] for r in sub if r["settling"]["seconds"] is not None]
        e1_groups.append({
            "from_profile": src, "to_profile": dst, "regime": reg, "arm": arm_name, "N": len(sub),
            "solver_failures": sum(int(r["solver_failures"]) for r in sub),
            "cte_mm": (_mean_finite(r[CTE] for r in sub) or 0.0) * 1000.0,
            "pre_cte_mm": (_mean_finite(r["pre"][CTE] for r in sub) or 0.0) * 1000.0,
            "post_cte_mm": (_mean_finite(r["post"][CTE] for r in sub) or 0.0) * 1000.0,
            "pre_beta_mean": _mean_finite(r["pre"]["gp_trust_beta_mean"] for r in sub),
            "post_beta_mean": _mean_finite(r["post"]["gp_trust_beta_mean"] for r in sub),
            "settling_reached": len(settled),
            "settling_mean_s": _mean_finite(settled),
        })

    all_e2 = sealed_e2 + e2_fresh
    _write_json(out_dir / "suite_e2_v9_case_study.json", {"cases": all_e2})

    doc = {
        "schema": "wp-d2-final-test-v1",
        "split": "final_test",
        "wall_time_s": round(monotonic() - t0, 2),
        "inputs": {k: v for k, v in inputs.items() if k != "hydro"},
        "replay_equivalence_check": replay_check,
        "solver_feasibility": {
            "suite_ab_failures": sum(int(r["solver_failures"]) for a in ALL_ARMS for r in rows_by_arm[a]),
            "suite_e1_failures": sum(int(r["solver_failures"]) for r in all_e1),
            "suite_e2_failures": sum(int(r["solver_failures"]) for r in all_e2),
        },
        "suite_ab": {
            "arms": arms_summary,
            "v9_5seed_summary": v9_5seed_summary,
        },
        "paired_holm": paired_holm,
        "suite_e1": {"rollouts": len(all_e1), "groups": e1_groups},
        "suite_e2": {"cases": all_e2},
    }
    _write_json(out_dir / "wp_d2_final_test_summary.json", doc)
    _write_atomic(out_dir / "wp_d2_final_test_summary.md", render_markdown(doc))
    return doc


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=16)
    parser.add_argument("--out-dir", type=Path, default=WORKDIR_D / "d2_eval")
    args = parser.parse_args()
    doc = run_benchmark(workers=args.workers, out_dir=args.out_dir)
    v5p = doc["suite_ab"]["v9_5seed_summary"]["pooled"]
    s42p = doc["suite_ab"]["arms"][PRIMARY_ARM]["pooled"]
    print(f"WP-D2 DONE: s42={s42p[CTE]*1000:.3f}mm, v9_5seed={v5p['cte_mean_mm']:.3f}+/-{v5p['cte_std_mm']:.3f}mm, fails={doc['solver_feasibility']}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
