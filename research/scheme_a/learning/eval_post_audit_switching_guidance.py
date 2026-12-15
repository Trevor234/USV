#!/usr/bin/env python3
"""Run the frozen post-audit switching, guidance and Release parity suites."""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
import csv
from dataclasses import dataclass, replace
from functools import cache
import io
from itertools import product
import json
import math
import multiprocessing
import os
from pathlib import Path
import platform
from statistics import mean
import subprocess
from unittest.mock import patch

from eval_v9_post_audit_ab import CONTRACT, DEFAULT_LIB, LEARNING, WORKTREE, _load_benchmark

LIBRARY = Path(
    "/home/trevor/MPC/03_方案A_研发全周期产物库/08_后续研发与新批次产物"
)
OUT = LIBRARY / "scheme_A_oe_paper_20261211_post_audit/stage1_eval"
WO5 = LIBRARY / "scheme_A_v9_post_audit_work/wo_05_retrain_and_unseen_eval"
ARCHIVE = WO5.parent / "wo_03_trust_gate/suite_e1_summary.json"
CPP = WORKTREE / "install/scheme_a/usv_research_safety_cpp/lib/usv_research_safety_cpp/p1_horizon_policy_eval_cli"
CPP_CACHE = WORKTREE / "build/scheme_a/usv_research_safety_cpp/CMakeCache.txt"
C02, D12 = "adaptive_gp_dob_nmpc", "d12_2a"
SEEDS = (42, 101, 202)
PRIMARY = tuple(f"v9_h4800_s{seed}" for seed in SEEDS)
MEAN3 = "v9_h4800_mean3"
BASELINE_ARMS = ("dob_nmpc", "gp_dob_nmpc", C02)
HORIZON_ARMS = (D12, *PRIMARY)
ARMS = (*BASELINE_ARMS, *HORIZON_ARMS)
DISCRETE = (C02, D12, PRIMARY[0])
STACK = {
    "decouple_path_tangent": True,
    "yaw_rate_consistency_mode": "derived_from_psi",
    "low_exc_decay_rate": 0.0,
}
YAW_RATE_MODES = dict.fromkeys(BASELINE_ARMS, "legacy") | dict.fromkeys(
    HORIZON_ARMS, STACK["yaw_rate_consistency_mode"],
)
THREADS = dict.fromkeys((
    "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "BLIS_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS", "NUMEXPR_NUM_THREADS",
), "1")
POLICY_HASHES = (
    "49def553dc2ae5015be7d239c0ca1baa7f087c33d8d31c0ac5f4fe52e53759fb",
    "2648eaf42a86f2ce709cfce21e697124d6bea03f336739aff483fd06867da0b7",
    "3d6d9c5097871a2bfb3b98a8b487c4828e6d113d1f0cddb946d3b6936f822a1c",
)
LOCKED = {
    "contract": (CONTRACT, "bf413e6903cf59e8b9def3157d78c6edc223b474c3ee93974a492888016c2452"),
    "native_solver": (DEFAULT_LIB, "6cff0fa1d68070191db7bbc5121d4de5474c0c5fbef206b9f800c6541b2f6ecf"),
    "split_manifest": (LIBRARY / "scheme_A_gp_ppo_20261117_work/full/split_manifest.json",
                       "dd02b70a9990bf1b700940af893990fc4b442a9d91f6470a83ee7d83b017f5aa"),
    "gp_snapshot": (LIBRARY / "scheme_A_gp_ppo_20261118_work/gp_models/pooled/gp_snapshot.json",
                    "0458ff42752f45838b2c5c1f866533027d450a13ee7da087ea26378ea8f7578e"),
    **{arm: (WO5 / f"rl_models/v9_post_audit_2a_h4800_s{seed}/best/horizon_policy.json", sha)
       for arm, seed, sha in zip(PRIMARY, SEEDS, POLICY_HASHES, strict=True)},
}
ARCHIVE_SHA = "d2cd9e22422f66cb026f7baaf20c42aa4431f1fd84f06294b876d760a6b5ec7f"
ARCHIVE_TOL = 1e-12
TIME_FIELDS = ("entry_s", "sustained_entry_s", "recovery_20_s", "recovery_15_s")
SWITCH_MEANS = (
    "cross_track_rmse_m", "pre_cte_rmse_m", "post_cte_rmse_m", "cte_exceed_s_025",
    "cte_exceed_s_030", "cte_exceed_s_050", "gp_trust_beta_pre", "gp_trust_beta_post",
    "along_track_progress_m", "energy_per_meter_speed_norm",
)
CSV_FIELDS = ("t_s", "x", "y", "psi", "ref_x", "ref_y", "cte_m", "progress_m", "nearest_idx", "jump_flag")


def _artifact(path, expected=None):
    from hashlib import file_digest

    with path.open("rb") as fh:
        sha = file_digest(fh, "sha256").hexdigest()
    if expected is not None and sha != expected:
        raise ValueError(f"SHA-256 mismatch for {path}: expected {expected}, got {sha}")
    return {"path": str(path), "sha256": sha}


def verify_locked_inputs():
    return {name: _artifact(path, sha) for name, (path, sha) in LOCKED.items()}


@cache
def _snapshot(arm):
    b = _load_benchmark()
    policy_arm = PRIMARY[0] if arm == D12 else arm
    path, sha = LOCKED[policy_arm]
    snapshot = b.HorizonPolicySnapshot.from_json(path)
    if (snapshot.sha256, snapshot.yaw_rate_consistency_mode, snapshot.mode) != (
        sha, STACK["yaw_rate_consistency_mode"], "d12_residual_4d",
    ):
        raise ValueError(f"Unexpected policy hash or configuration for {arm}")
    return snapshot


def _policy_options(arm, ref):
    if arm not in HORIZON_ARMS:
        return {}
    b = _load_benchmark()
    snapshot = _snapshot(arm)
    path = LOCKED[PRIMARY[0] if arm == D12 else arm][0]
    with patch.object(b.HorizonPolicySnapshot, "from_json", return_value=snapshot):
        _, policy, _ = b._make_horizon_policy_fn(str(path), *ref, zero_residual=arm == D12)
    return {"horizon_policy": policy, "horizon_config": snapshot.horizon_config()}


def _rollout(ep, arm, regime, ticks, profile, ref, *, target=None, mode=None):
    b = _load_benchmark()
    r = b.robustness

    use_gate = arm in (C02, *HORIZON_ARMS)
    if use_gate:
        config = replace(b.BASE_C02_ARM.gp_trust_config, low_exc_decay_rate=STACK["low_exc_decay_rate"])
        controller_arm = replace(b.BASE_C02_ARM, gp_trust_config=config)
    else:
        controller_arm = r.ARMS[arm]

    base = b.DiscreteReferenceController if mode == "discrete" else b.FusionController

    class EvaluationController(base):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs, decouple_path_tangent=STACK["decouple_path_tangent"])

    with patch.object(r, "FusionController", EvaluationController):
        return r.run_robustness_episode(
            ep, arm, regime, ticks=ticks, plant_profile=profile, contract_path=CONTRACT,
            arm_override=controller_arm, reference=ref, keep_trajectory=True,
            plant_switch=(b.E1_SWITCH_TICK, target) if target is not None else None,
            reference_window=(mode == "monotonic", *b.v8_bench.CASE_WINDOW) if mode else None,
            keep_projection=mode is not None, **_policy_options(arm, ref),
        )


@dataclass(frozen=True)
class SwitchingTask:
    episode: dict
    profile: str
    target: str
    threshold: float
    regime: str
    arm: str

    @property
    def key(self):
        return self.arm, self.profile, self.target, self.regime, self.episode["episode_name"], self.episode["seed_offset"]


def _switch_key(row):
    return tuple(row[key] for key in ("arm", "profile", "target", "regime", "episode_name", "seed_offset"))


def _switch_case(task, hydro):
    import numpy as np
    from eval_v9_post_audit_e1 import _entry, SUSTAIN_TICKS

    b = _load_benchmark()
    ep = task.episode
    switch, post, ticks, dt = b.E1_SWITCH_TICK, b.E1_POST_START, b.TICKS, b.DT
    ref = b.robustness._reference(ep, ticks)
    sim = _rollout(ep, task.arm, task.regime, ticks, task.profile, ref, target=task.target)
    row = {key: sim[key] for key in ("episode_name", "seed", "seed_offset", "maneuver",
                                    "all_finite", "solver_failures", "first_solver_error",
                                    "ticks_executed", "success", b.CTE, "cross_track_max_m", b.PROGRESS,
                                    "cte_exceed_s_025", "cte_exceed_s_030", "cte_exceed_s_050")}
    row.update(arm=task.arm, profile=task.profile, target=task.target, regime=task.regime,
               split=ep["split"], subgroup=ep["subgroup"], beta_threshold=task.threshold,
               **{b.NORM_ENERGY_KEY: b._normalized_energy(sim, **hydro)},
               **dict.fromkeys((*TIME_FIELDS, "pre_cte_rmse_m", "post_cte_rmse_m", "post_cte_max_m",
                                "gp_trust_beta_pre", "gp_trust_beta_post", "trace")))
    if not sim["all_finite"] or sim["ticks_executed"] != ticks:
        return row

    states = sim["states_end"]
    cte = np.asarray([b.path_polyline_metrics(s[None], ref[0])[b.CTE] for s in states])
    pre_geom = b.path_polyline_metrics(states[:switch], ref[0])
    post_geom = b.path_polyline_metrics(states[post:], ref[0])
    state_ticks = range(switch + 1, ticks + 1)
    row.update(
        pre_cte_rmse_m=pre_geom[b.CTE], post_cte_rmse_m=post_geom[b.CTE],
        post_cte_max_m=post_geom["cross_track_max_m"],
        recovery_20_s=_entry(cte[switch:] <= 0.20, state_ticks, dt, switch, SUSTAIN_TICKS),
        recovery_15_s=_entry(cte[switch:] <= 0.15, state_ticks, dt, switch, SUSTAIN_TICKS),
    )
    beta = sim.get("gp_trust_beta_trace")
    if beta is not None:
        beta = np.asarray(beta)
        if beta.shape != (ticks,) or not np.isfinite(beta).all():
            raise ValueError(f"Incomplete beta trace for {task.key}")
        window = beta[switch + 1:]
        reached = window >= task.threshold if task.target == "manifest" else window <= task.threshold
        beta_ticks = range(switch + 1, ticks)
        row.update(gp_trust_beta_pre=float(np.mean(beta[:switch])),
                   gp_trust_beta_post=float(np.mean(beta[post:])),
                   entry_s=_entry(reached, beta_ticks, dt, switch, 1),
                   sustained_entry_s=_entry(reached, beta_ticks, dt, switch, SUSTAIN_TICKS))
    row["trace"] = {"cte_m": cte.tolist(),
                    "beta_gp": beta.tolist() if beta is not None else [None] * ticks}
    return row


def _mean_field(rows, key):
    values = [row[key] for row in rows if row[key] is not None]
    return mean(values) if values else None


def _switch_group(rows, dt, switch, ticks):
    from eval_v9_post_audit_e1 import _timing

    return {
        "rollouts": len(rows),
        **{key: _mean_field(rows, key) for key in SWITCH_MEANS},
        **{key: max((r[key] for r in rows if r[key] is not None), default=None)
           for key in ("cross_track_max_m", "post_cte_max_m")},
        **{key: _timing(rows, key, (ticks - switch - int(key.endswith("entry_s"))) * dt)
           if not key.endswith("entry_s") or rows[0]["gp_trust_beta_pre"] is not None else None
           for key in TIME_FIELDS},
        "solver_failures": sum(row["solver_failures"] for row in rows),
        "all_finite": all(row["all_finite"] for row in rows),
    }


def _archive_checks(groups, archive):
    expected = {(r["arm"], r["direction"], r["regime"]): r for r in archive if r["gate"] == "baseline"}
    labels = {C02: C02, D12: "d12_analytic"}
    checks = []
    for group in groups:
        arm, direction, regime = (group[k] for k in ("arm", "direction", "regime"))
        if arm not in labels or direction == "pooled":
            continue
        baseline = expected[labels[arm], direction, regime]
        if baseline["switches"] != group["rollouts"]:
            raise ValueError(f"Unexpected archive pairing for {arm}/{direction}/{regime}")
        observed = group["post_cte_rmse_m"]
        reference = baseline["post_cte_mm"] / 1000.0
        delta = None if observed is None else abs(observed - reference)
        checks.append({"arm": arm, "direction": direction, "regime": regime,
                       "observed_m": observed, "archived_m": reference, "abs_diff_m": delta,
                       "passed": delta is not None and delta <= ARCHIVE_TOL})
    if len(checks) != 16:
        raise ValueError("Expected eight archived cells each for C02 and D12")
    return checks


def _fmt(value, digits=6):
    return "—" if value is None else f"{value:.{digits}f}"


def _write_switching(rows, provenance):
    import numpy as np
    from eval_v9_post_audit_e1 import _table, _timing_cell

    b = _load_benchmark()
    out = OUT / "switching_e1"
    groups = []
    traces = []
    for arm in (*ARMS, MEAN3):
        selected = [r for r in rows if r["arm"] in (PRIMARY if arm == MEAN3 else (arm,))]
        for direction in (None, *[d[:2] for d in b.E1_DIRECTIONS]):
            for regime in ("pooled", *b.E1_REGIMES):
                cell = [r for r in selected if (direction is None or (r["profile"], r["target"]) == direction)
                        and (regime == "pooled" or r["regime"] == regime)]
                expected_count = 12 * (2 if direction is None else 1) * (3 if regime == "pooled" else 1)
                if len(cell) != expected_count * (3 if arm == MEAN3 else 1):
                    raise ValueError(f"Incomplete E1 cell for {arm}/{direction}/{regime}")
                label = " → ".join(direction) if direction else "pooled"
                groups.append({"arm": arm, "direction": label, "regime": regime,
                               **_switch_group(cell, b.DT, b.E1_SWITCH_TICK, b.TICKS)})
                if direction is None or regime == "pooled":
                    continue
                valid = [r for r in cell if r["trace"] is not None]
                t_s = [i * b.DT for i in range(b.TICKS)]
                traces.append({
                    "arm": arm, "direction": label, "regime": regime,
                    "rollouts": len(valid), "expected_rollouts": len(cell), "t_s": t_s,
                    **{key: np.mean([r["trace"][key] for r in valid], axis=0).tolist()
                       if valid and valid[0]["trace"][key][0] is not None else [None] * b.TICKS
                       for key in ("cte_m", "beta_gp")},
                    "representative_episodes": [
                        {key: r[key] for key in ("arm", "episode_name", "seed", "seed_offset")}
                        | {"t_s": t_s, **r["trace"]}
                        for r in valid if r["episode_name"] in b.E1_TRACE_EPISODES
                    ],
                })
    parity = _archive_checks(groups, b.robustness._read_json(ARCHIVE))
    meta = {
        "ticks": b.TICKS, "dt_s": b.DT, "switch_tick": b.E1_SWITCH_TICK,
        "switch_t_s": b.E1_SWITCH_TICK * b.DT, "post_window_ticks": [b.E1_POST_START, b.TICKS - 1],
        "split": "final_test", "seed_offset": 0,
        "yaw_rate_consistency_mode_by_arm": YAW_RATE_MODES,
        "pooling": "Equal weight per episode and locked training seed. The three seeds share the 72 cases.",
        "trace_time": "t_s indexes the control tick. CTE samples are states at the end of the hold.",
        "beta_time": "The first gate sample informed by the changed plant occurs at tick 151.",
        "absent_gp_gate": "Null beta and entry times indicate that the arm has no adaptive trust gate.",
    }
    doc = {
        "provenance": provenance, "protocol": meta, "rollouts": len(rows), "groups": groups,
        "archive_parity": parity, "archive_tolerance_m": ARCHIVE_TOL,
        "unified_archive_parity_passed": all(c["passed"] for c in parity),
    }
    b._write_json(out / "switching_summary.json", doc)
    b._write_json(out / "switching_traces.json", {"provenance": provenance, "protocol": meta, "traces": traces})
    headers = ("Direction", "Regime", "Arm", "Rollouts", "RMSE m", "Pre RMSE m", "Post RMSE m",
               "Max m", "Post max m", ">0.25 m s", ">0.30 m s", ">0.50 m s", "β pre", "β post",
               "β first", "β sustained", "Recovery 0.20 m", "Recovery 0.15 m", "Progress m",
               "Norm. energy/m", "Solver failures")
    table = []
    for g in groups:
        table.append((g["direction"], g["regime"], g["arm"], g["rollouts"],
                      *(_fmt(g[k]) for k in (*SWITCH_MEANS[:3], "cross_track_max_m", "post_cte_max_m",
                                             *SWITCH_MEANS[3:8])),
                      *(_timing_cell(g[k]) if g[k] is not None else "—" for k in TIME_FIELDS),
                      *(_fmt(g[k]) for k in SWITCH_MEANS[8:]), g["solver_failures"]))
    b._write_atomic(out / "switching_summary.md", (
        "# Online plant switching\n\n"
        "Post-switch RMSE uses ticks 175–300. The four time columns give unreached counts, "
        "capped medians and interquartile ranges in seconds.\n\n"
        + _table(headers, table) + "\n## WO-3 baseline check\n\n"
        "C02 keeps the unshaped reference yaw rate. D12 derives yaw rate from heading. "
        "The rows compare the unified rollouts directly with WO-3.\n\n"
        + _table(("Arm", "Direction", "Regime", "New RMSE m", "Archived RMSE m", "Absolute difference m", "≤ 1e-12 m"),
                 [(c["arm"], c["direction"], c["regime"], _fmt(c["observed_m"], 12),
                   _fmt(c["archived_m"], 12), c["abs_diff_m"], c["passed"]) for c in parity])
    ))
    return doc


def _guidance_case(course, profile, arm, mode, hydro):
    import numpy as np

    b = _load_benchmark()
    v8 = b.v8_bench
    path, speed, length = v8.case_reference(course)
    ticks = math.ceil((length + 4.8) / (v8.CASE_SPEED * b.DT))
    ep = {"episode_name": course, "maneuver": course, "seed": v8.CASE_SEED, "cruise_speed": v8.CASE_SPEED}
    sim = _rollout(ep, arm, v8.CASE_REGIME, ticks, profile, (path, speed), mode=mode)
    states = sim["states_end"]
    projections = sim["projections"]
    if not sim["all_finite"] or len(projections) != len(states) or not len(states):
        raise ValueError(f"Incomplete projection telemetry for {course}/{profile}/{arm}/{mode}")
    cte, progress, _ = v8._case_geometry(states, path, speed, length)
    delta, jumps = v8.projection_jumps([i for i, _, _ in projections])
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(CSV_FIELDS)
    for tick, ((nearest, seg, frac), state) in enumerate(zip(projections, states, strict=True)):
        next_seg = min(seg + 1, len(path) - 1)
        ref_x, ref_y = path[seg, :2] + frac * (path[next_seg, :2] - path[seg, :2])
        writer.writerow((tick * b.DT, *state[:3], ref_x, ref_y, cte[tick], progress[tick],
                         nearest, int(jumps[tick])))
    effort = (b.robustness._control_effort(sim["u_exec"], progress[-1])[b.ENERGY]
              if progress[-1] > 0 else None)
    return {
        **{k: sim[k] for k in ("solver_failures", "first_solver_error", "ticks_executed", "all_finite", "success")},
        "course": course, "profile": profile, "arm": arm, "mode": mode, "ticks": ticks,
        "course_length_m": length, "ordered_progress_m": progress[-1],
        "path_completion_pct": 100 * min(1.0, progress[-1] / length),
        "jump_count": int(jumps.sum()), "backward_resets": int((delta < -2).sum()),
        "max_abs_delta_idx": int(np.abs(delta).max()),
        b.CTE: math.sqrt(mean(x * x for x in cte)), "cross_track_max_m": max(cte), b.ENERGY: effort,
        b.NORM_ENERGY_KEY: b._normalized_energy({**sim, b.ENERGY: effort}, **hydro),
    }, buf.getvalue()


def _guidance_specs():
    b = _load_benchmark()
    return [(c, p, a, m) for c, p in product(b.CASE_FIELDS, b.CASE_PROFILES)
            for m, arms in (("monotonic", ARMS), ("discrete", DISCRETE)) for a in arms]


def _run_guidance(pool, hydro, specs):
    b = _load_benchmark()
    out = OUT / "guidance_e2"
    cases = []
    for future in [pool.submit(_guidance_case, *spec, hydro) for spec in specs]:
        row, trace = future.result()
        path = "csv/e2_{course}_{profile}_{arm}_{mode}.csv".format(**row)
        b._write_atomic(out / path, trace)
        cases.append({**row, "csv": path})
    return cases


def _write_guidance(cases, provenance):
    from eval_v9_post_audit_e1 import _table

    b = _load_benchmark()
    out = OUT / "guidance_e2"
    aggregates = []
    for course, profile in product(b.CASE_FIELDS, b.CASE_PROFILES):
        cell = [r for r in cases if (r["course"], r["profile"], r["mode"]) == (course, profile, "monotonic")
                and r["arm"] in PRIMARY]
        aggregates.append({
            "course": course, "profile": profile, "mode": "monotonic", "arm": MEAN3, "rollouts": len(cell),
            **{k: _mean_field(cell, k) for k in (b.CTE, "cross_track_max_m", "ordered_progress_m",
                                                 "path_completion_pct", b.ENERGY, b.NORM_ENERGY_KEY)},
            **{k: sum(r[k] for r in cell) for k in ("jump_count", "backward_resets", "solver_failures")},
            "max_abs_delta_idx": max(r["max_abs_delta_idx"] for r in cell),
            "all_finite": all(r["all_finite"] for r in cell),
        })
    doc = {
        "provenance": provenance, "rollouts": len(cases), "cases": cases, "aggregates": aggregates,
        "protocol": {
            "dt_s": b.DT, "regime": b.v8_bench.CASE_REGIME, "seed": b.v8_bench.CASE_SEED,
            "yaw_rate_consistency_mode_by_arm": YAW_RATE_MODES,
            "window_back_ahead": list(b.v8_bench.CASE_WINDOW), "course_ds_m": b.v8_bench.CASE_DS,
            "cruise_mps": b.v8_bench.CASE_SPEED,
            "jump_rule": "Absolute nearest-index change > 10 or backward change < -2.",
            "progress": "Distance reached through sequential ground-truth gates.",
            "csv_time": "t_s labels the control tick. Ground-truth pose is at the end of that hold.",
            "csv_reference": "Projection coordinates from the controller observation for that tick.",
            "pooling": "Mean of seed metrics, sums for event counts, maximum across seed index jumps.",
        },
    }
    b._write_json(out / "guidance_summary.json", doc)
    b._write_atomic(out / "guidance_summary.md", "# Self-intersecting crossing guidance\n\n"
                    + _table(("Course", "Plant", "Arm", "Mode", "RMSE m", "Peak m", "Completion %",
                              "Jumps", "Backward resets", "Max absolute index change", "Solver failures"),
                             [(r["course"], r["profile"], r["arm"], r["mode"], _fmt(r[b.CTE]),
                               _fmt(r["cross_track_max_m"]), _fmt(r["path_completion_pct"], 3),
                               r["jump_count"], r["backward_resets"], r["max_abs_delta_idx"], r["solver_failures"])
                              for r in cases + aggregates]))
    return doc


CPP_LIMITS = {
    "direct_raw_action": 1e-14,
    "obs_56": 0.0,
    "e2e_raw_action": 1e-14,
    "horizon_action": 1e-14,
    "shaped_reference_6x21": 1e-14,
    "eso_decay_residuals": 0.0,
    "cpp_z2_equivariance": 0.0,
    "prog_idx_mismatches": 0,
}
BENCHMARK_ITERS = 10_000


def _max_abs(actual, expected):
    import numpy as np

    actual, expected = np.asarray(actual), np.asarray(expected)
    if actual.shape != expected.shape or not np.isfinite(actual).all() or not np.isfinite(expected).all():
        raise ValueError(f"Invalid parity arrays with shapes {actual.shape} and {expected.shape}")
    return float(np.max(np.abs(actual - expected)))


class _ReferenceCaptureSolver:
    """Provide the solver protocol while exercising the real FusionController reference path."""

    supports_solve_v2 = True

    def solve(self, _state, _reference, _residuals, _proposal, _weight, *, chi_path):
        if chi_path is None:
            raise ValueError("The controller omitted its decoupled path tangent")
        return (0.0, 0.0), 0.0

    def get_prediction(self):
        return None, None


def _cpp_fixture(arm, contract):
    import numpy as np
    from dataclasses import asdict
    from types import SimpleNamespace

    from fusion_controller import FusionController, WorldFrameDOB, _add_dob_residual, _horizon_eso_decay
    from usv_rl.dynamics import HydroParams

    b = _load_benchmark()
    snapshot = _snapshot(arm)
    config = snapshot.horizon_config()
    dt, offset = contract["dt"], contract["reference_start_offset"]
    lead, cruise = contract["reference_lead_s"], contract["cruise_speed"]
    hydro = HydroParams(**contract["hydro"])
    sample = np.arange(111, dtype=float)
    x = 0.12 * sample
    psi = np.arctan(0.07 * x)
    path = np.column_stack((x, 0.035 * x**2, psi))
    surge = cruise + 0.035 * np.cos(0.08 * sample)
    r = 0.07 * surge / (1 + (0.07 * x)**2)**1.5
    profile = np.column_stack((surge, np.zeros_like(x), r, 0.2 * sample))
    arcs, kappas = b.reference_arcs_and_curvature(path[:, 0], path[:, 1], surge, r)
    kappa_preview = b.curvature_preview(path)
    controller = FusionController(
        _ReferenceCaptureSolver(), hydro=hydro, cruise=cruise, reference_offset=offset,
        projection_mode="polyline_time", lead_s=lead, decouple_path_tangent=True, horizon_config=config,
    )

    rng = np.random.default_rng(20261211)
    steps, expected = [], []
    previous = 0
    for index in [*range(0, len(path), 5), len(path) - 1]:
        state = np.r_[path[index] + rng.uniform(-0.04, 0.04, 3), rng.uniform(-0.1, 0.1, 3)]
        state[3] += cruise
        prev = rng.uniform(1.0, 6.0, 2)
        gpr = rng.uniform(-0.04, 0.04, 3)
        trust = SimpleNamespace(
            force_world=rng.uniform(-2.0, 2.0, 2).tolist(),
            moment_r=float(rng.uniform(-0.4, 0.4)), beta_gp=float(rng.uniform(0.0, 1.0)),
            score=float(rng.uniform(-2.0, 2.0)), last_r0=float(rng.uniform(0.0, 4.0)),
            last_r1=float(rng.uniform(0.0, 4.0)), last_d2=float(rng.uniform(0.0, 4.0)),
            last_eps0=rng.uniform(-0.04, 0.04, 3).tolist(),
        )
        previous = b.advance_progress(path[:, 0], path[:, 1], *state[:2], previous)
        obs = b.compose_observation_v3(state, *path.T, kappas, surge, r, arcs, previous, prev, trust, gpr)
        raw = np.zeros(snapshot.action_dim) if arm == D12 else snapshot.predict_raw_action(obs)
        action = snapshot.raw_to_horizon_action(raw, state6=state, gp_trust=trust,
                                                kappa_ahead=float(kappa_preview[previous]))
        _, info = controller.step(state, path, profile, prev, (0.0, 0.0), 0.0, horizon_action=action)
        direct = rng.normal(0.0, 1.0, snapshot.obs_dim)
        effective_lead = (float(np.clip(lead + action.delta_lead_s, config.min_lead_s, config.max_lead_s))
                          if action.delta_lead_s else lead)
        steps.append({"obs_56": direct.tolist(), "state6": state.tolist(), "prev_thrust": prev.tolist(),
                      "gp_step_res": gpr.tolist(), "trust_diag": vars(trust), "dt": dt,
                      "offset": offset, "base_lead_s": lead, "cruise": cruise})
        expected.append({
            "direct_raw_action": np.zeros(snapshot.action_dim) if arm == D12 else snapshot.predict_raw_action(direct),
            "prog_idx": previous, "obs_56": obs, "raw_action": raw, "ref": info["reference"],
            "horizon_action": {**asdict(action), "effective_lead_s": effective_lead,
                               "effective_rho_eso": _horizon_eso_decay(action, config)},
        })

    wrench = (1.5, -0.8, 0.25)
    # The CLI uses its build-time HydroParams{} defaults for this specific check.
    cpp_eso_hydro = HydroParams(Nr_dot=-1.621220, Nr=-4.286144, Nrr=-0.001)
    eso_dob = WorldFrameDOB.from_wrench_estimate(cpp_eso_hydro, wrench)
    eso_in = rng.uniform(-0.08, 0.08, size=(21, 3))
    rho = expected[0]["horizon_action"]["effective_rho_eso"]
    eso_check = {"force_world": wrench[:2], "moment_r": wrench[2], "rho_eso": rho,
                 "state_psi": 0.3, "dt": dt, "residuals_in": eso_in.tolist()}
    eso_expected = [_add_dob_residual(None, row, eso_dob, eso_check["state_psi"], dt, math.pow(rho, k))
                    for k, row in enumerate(eso_in)]
    reflections = [{"obs_56": (np.asarray(s["obs_56"]) @ snapshot.z2_perm_mat).tolist()} for s in steps]
    return {"path": path.tolist(), "profile": profile.tolist(), "steps": steps + reflections,
            "eso_decay_check": eso_check}, expected, eso_expected


def _write_cpp_parity(provenance, contract):
    import numpy as np
    from fusion_controller import kinematic_yaw_rates
    from eval_v9_post_audit_e1 import _table

    b = _load_benchmark()
    cache_text = CPP_CACHE.read_text(encoding="utf-8").splitlines()
    if not {"CMAKE_BUILD_TYPE:STRING=Release", "USV_RESEARCH_TEST_SEAMS:BOOL=OFF"} <= set(cache_text):
        raise ValueError("The C++ build must be Release with test seams disabled")
    cpp_artifact = _artifact(CPP)
    build_cli = CPP_CACHE.parent / CPP.name

    def build_id(path):
        notes = subprocess.check_output(["readelf", "-n", str(path)], text=True,
                                        env={**os.environ, "LC_ALL": "C"})
        return next(line.split("Build ID:", 1)[1].strip() for line in notes.splitlines() if "Build ID:" in line)

    # CMake removes the build RUNPATH at installation and preserves the ELF build ID.
    release_id = build_id(build_cli)
    if build_id(CPP) != release_id:
        raise ValueError("Installed C++ CLI has a different ELF build ID from the Release build output")

    # The CLI always executes the actor. Preserve its architecture and evaluate
    # the analytic prior by materializing an exactly zero final layer.
    s42 = LOCKED[PRIMARY[0]][0]
    d12_data = b.robustness._read_json(s42)
    last = d12_data["actor_layers"][-1]
    last["weight"] = [[0.0] * len(row) for row in last["weight"]]
    last["bias"] = [0.0] * len(last["bias"])
    d12_path = OUT / "cpp_parity_d12_zero_residual.json"
    b._write_json(d12_path, d12_data)
    artifacts = {**{arm: provenance["locked_inputs"][arm] for arm in PRIMARY}, D12: _artifact(d12_path)}

    cases = {}
    for arm, artifact in artifacts.items():
        snapshot = _snapshot(arm)
        payload, expected, eso_expected = _cpp_fixture(arm, contract)
        payload.update(snapshot_file=artifact["path"], expected_sha256=artifact["sha256"],
                       benchmark_iters=BENCHMARK_ITERS)
        proc = subprocess.run([str(CPP)], input=json.dumps(payload, allow_nan=False), text=True,
                              capture_output=True, env={**os.environ, **THREADS}, timeout=120)
        if proc.returncode:
            raise RuntimeError(f"C++ parity failed for {arm}: {proc.stderr.strip()}")
        result = json.loads(proc.stdout)
        if (result["sha256"], result["mode"], result["obs_dim"], result["action_dim"]) != (
            artifact["sha256"], snapshot.mode, snapshot.obs_dim, snapshot.action_dim,
        ):
            raise ValueError(f"C++ loaded unexpected snapshot metadata for {arm}")
        n = len(expected)
        if len(result["steps"]) != 2 * n:
            raise ValueError(f"Unexpected C++ result length for {arm}")
        diffs = dict.fromkeys(CPP_LIMITS, 0)
        diffs["eso_decay_residuals"] = _max_abs(result["eso_decay_residuals"], eso_expected)
        derived_yaw_diff = 0.0
        for actual, ref, mirrored in zip(result["steps"][:n], expected, result["steps"][n:], strict=True):
            diffs["prog_idx_mismatches"] += int(actual["prog_idx"] != ref["prog_idx"])
            for label, key in (("direct_raw_action", "direct_raw_action"), ("obs_56", "obs_56"),
                               ("e2e_raw_action", "raw_action"), ("shaped_reference_6x21", "ref")):
                diffs[label] = max(diffs[label], _max_abs(actual[key], ref[key]))
            order = tuple(ref["horizon_action"])
            diffs["horizon_action"] = max(diffs["horizon_action"], _max_abs(
                [actual["horizon_action"][k] for k in order], [ref["horizon_action"][k] for k in order],
            ))
            diffs["cpp_z2_equivariance"] = max(diffs["cpp_z2_equivariance"], _max_abs(
                mirrored["direct_raw_action"], np.asarray(actual["direct_raw_action"]) * snapshot.action_parity,
            ))
            rates = kinematic_yaw_rates(np.asarray(actual["ref"][2]), contract["dt"])
            derived_yaw_diff = max(derived_yaw_diff, _max_abs(actual["ref"][5], np.r_[rates, rates[-1]]))
        times = {}
        for key, source in (("actor_ms", "mlp_only"), ("horizon_pipeline_ms", "full_pipeline")):
            timing = result["benchmark"][source]
            if timing["iters"] != BENCHMARK_ITERS or not all(math.isfinite(v) and v > 0 for v in timing.values()):
                raise ValueError(f"Invalid C++ latency samples for {arm}/{key}")
            times[key] = {"iters": timing["iters"], **{k.replace("_us", "_ms"): v / 1000.0
                                                       for k, v in timing.items() if k.endswith("_us")}}
        cases[arm] = {
            "snapshot": artifact, "python_snapshot": provenance["locked_inputs"][PRIMARY[0] if arm == D12 else arm],
            "cpp_snapshot_sha256": result["sha256"], "yaw_rate_consistency_mode": snapshot.yaw_rate_consistency_mode,
            "mode": result["mode"], "fixture_steps": n, "parity_max_abs_diff": diffs,
            "cpp_derived_yaw_rate_max_abs_diff": derived_yaw_diff,
            "timing_ms": times, "timing_checksum": result["benchmark"]["checksum"],
            "passed": all(diffs[key] <= limit for key, limit in CPP_LIMITS.items()) and derived_yaw_diff <= 1e-14,
        }
    doc = {
        "provenance": provenance, "cpp_binary": cpp_artifact, "cpp_build_binary": _artifact(build_cli),
        "elf_build_id": release_id, "build_type": "Release", "test_seams": "OFF",
        "threads": THREADS, "host": platform.node(), "machine": platform.machine(),
        "timing_iterations": BENCHMARK_ITERS, "parity_limits": CPP_LIMITS, "arms": cases,
        "d12_actor": "Zeroed final layer of locked s42. The measured actor retains the full MLP architecture.",
        "cpp_scope": "The CLI measures the horizon policy and shaped reference pipeline through the 6x21 reference.",
        "eso_fixture_hydro": "The Python ESO check uses the CLI's HydroParams{} defaults.",
    }
    b._write_json(OUT / "cpp_parity_post_audit.json", doc)
    metrics = tuple(CPP_LIMITS)
    def timing_cell(record, key):
        values = record["timing_ms"][key]
        return f'{values["mean_ms"]:.6f} / {values["p99_ms"]:.6f}'
    b._write_atomic(OUT / "cpp_parity_post_audit.md", (
        "# C++ Release parity and timing\n\n"
        f'{BENCHMARK_ITERS:,} iterations per arm and pipeline on {doc["host"]}. '
        "The actor and horizon pipeline columns report mean / P99 in milliseconds. "
        "D12 uses the s42 actor with an exactly zero output layer.\n\n"
        + _table(("Arm", *metrics, "C++ yaw-rate check", "Actor ms", "Horizon pipeline ms", "Pass"),
                 [(arm, *(f'{r["parity_max_abs_diff"][k]:.6g}' for k in metrics),
                   f'{r["cpp_derived_yaw_rate_max_abs_diff"]:.6g}', timing_cell(r, "actor_ms"),
                   timing_cell(r, "horizon_pipeline_ms"), r["passed"]) for arm, r in cases.items()])
    ))
    return doc


def _startup():
    inputs = verify_locked_inputs()
    archive = _artifact(ARCHIVE, ARCHIVE_SHA)
    os.environ.update(THREADS)
    os.environ["USV_ACADOS_LIB"] = str(DEFAULT_LIB)
    b = _load_benchmark()
    r = b.robustness
    for name, actual in (("native_solver", r.DEFAULT_LIB_PATH), ("split_manifest", r.SPLIT_MANIFEST),
                         ("gp_snapshot", r.GP_POOLED)):
        if Path(actual).resolve() != LOCKED[name][0].resolve():
            raise ValueError(f"Runner {name} resolves to {actual}")
    if (b.TICKS, b.DT, b.E1_SWITCH_TICK, b.E1_POST_START) != (301, 0.2, 150, 175):
        raise ValueError("Switching protocol drifted from the frozen tick settings")
    for arm in PRIMARY:
        _snapshot(arm)
    contract = r._read_json(CONTRACT)
    provenance = {
        "locked_inputs": inputs, "wo_03_archive": archive, "stack": STACK,
        "d12_mapping_source": PRIMARY[0], "threads_per_worker": THREADS,
        "git_head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=WORKTREE, text=True).strip(),
        "sources": {name: _artifact(LEARNING / name)["sha256"] for name in (
            "eval_horizon_ppo_v9_benchmark.py", "eval_v9_post_audit_e1.py", "eval_v9_post_audit_ab.py",
            "eval_paper_v8_benchmark.py", "eval_robustness_ablation.py", "fusion_controller.py",
            "fusion_solver.py", "horizon_ppo_v9.py", "closed_loop_metrics.py", "calibrate_phase_b.py",
            "ppo_proposal_node.py", "probe_horizon_leverage_d0.py",
        )},
    }
    return provenance, contract


def _switching_plan(provenance):
    b = _load_benchmark()
    episodes = b.heldout_base_episodes()
    tasks = [SwitchingTask(ep, source, target, threshold, regime, arm)
             for arm, (source, target, threshold), regime, ep in
             product(ARMS, b.E1_DIRECTIONS, b.E1_REGIMES, episodes)]
    signature = {**provenance, "e1_schema": 2, "ticks": b.TICKS, "dt_s": b.DT,
                 "episodes": [ep["episode_name"] for ep in episodes], "directions": b.E1_DIRECTIONS,
                 "regimes": b.E1_REGIMES, "arms": ARMS, "yaw_rate_consistency_mode_by_arm": YAW_RATE_MODES}
    return tasks, signature


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=16)
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be positive")
    provenance, contract = _startup()
    b = _load_benchmark()
    hydro = b.hydro_params(contract)
    tasks, progress_signature = _switching_plan(provenance)
    with ProcessPoolExecutor(max_workers=args.workers, mp_context=multiprocessing.get_context("spawn")) as pool:
        rows = b._run_resumable(pool, OUT / "switching_e1/switching_progress.jsonl", tasks,
                                _switch_case, _switch_key, progress_signature, hydro)
        switching = _write_switching(rows, provenance)
        cases = _run_guidance(pool, hydro, _guidance_specs())
        guidance = _write_guidance(cases, provenance)
    parity = _write_cpp_parity(provenance, contract)

    switch_ok = all(r["all_finite"] and not r["solver_failures"] and r["ticks_executed"] == b.TICKS
                    for r in rows)
    guidance_ok = all(
        r["all_finite"] and not r["solver_failures"] and r["ticks_executed"] == r["ticks"]
        and (r["course"] != "figure8" or
             (r["jump_count"] == 0 and r["path_completion_pct"] == 100 if r["mode"] == "monotonic"
              else r["jump_count"] > 0))
        for r in guidance["cases"]
    )
    checks = {"switching_rollouts": switch_ok, "unified_archive_parity": switching["unified_archive_parity_passed"],
              "guidance": guidance_ok, "cpp_parity": all(r["passed"] for r in parity["arms"].values())}
    print(json.dumps(checks), flush=True)
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
