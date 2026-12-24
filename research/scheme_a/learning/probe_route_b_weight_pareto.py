#!/usr/bin/env python3
"""Gate-0: Static NMPC cost-weight Pareto sweep & safety-box calibration for Route B.

Evaluates a 3-D static weight grid (Q_ct x Q_psi x Rd) + d12_2a baseline + v9_fix_ws_s101
on a strictly non-test validation panel (disjoint from the 648 final_test benchmark)
across ideal, 1-tick odom delay, 200 ms actuator lag, and combined hardware stress.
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
from collections import deque
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
import time

import numpy as np

from calibrate_phase_b import E2_V2
from eval_robustness_ablation import GP_POOLED
from horizon_ppo_v9 import (
    DEFAULT_HORIZON_V9_CONFIG,
    HorizonFusionEnv,
    HorizonPolicySnapshot,
)

DEFAULT_OUT_DIR = Path(
    "/home/trevor/MPC/03_方案A_研发全周期产物库/08_后续研发与新批次产物/scheme_A_v10_route_b_work/gate0_pareto"
)
V9_FIX_S101_SNAPSHOT = Path(
    "/home/trevor/scheme_a/worktrees/usv_scheme_a_v9_fix_wt/build/rl_models_v9_fix/v9_fix_ws_s101/final/horizon_policy.json"
)

# 9 deterministic non-test validation episodes: 3 mismatch buckets x 3 distinct regimes
# (R0 clean, R3 high-noise, R5 harsh wave+noise).
VAL_SCHEDULE = [
    ("nominal", "W0", "N0", 9000),
    ("nominal", "W0", "N2", 9001),
    ("nominal", "W2", "N2", 9002),
    ("negative", "W0", "N0", 9003),
    ("negative", "W0", "N2", 9004),
    ("negative", "W2", "N2", 9005),
    ("positive", "W0", "N0", 9006),
    ("positive", "W0", "N2", 9007),
    ("positive", "W2", "N2", 9008),
]

HW_CONDITIONS = {
    "ideal": {"left_scale": 1.0, "right_scale": 1.0, "tau_t_s": 0.0, "odom_delay_ticks": 0},
    "odom_delay_1tick": {"left_scale": 1.0, "right_scale": 1.0, "tau_t_s": 0.0, "odom_delay_ticks": 1},
    "lag_200ms": {"left_scale": 1.0, "right_scale": 1.0, "tau_t_s": 0.20, "odom_delay_ticks": 0},
    "combined_hw": {"left_scale": 1.05, "right_scale": 0.95, "tau_t_s": 0.10, "odom_delay_ticks": 1},
}

Q_CT_GRID = (85.0, 160.0, 250.0, 350.0, 450.0, 600.0)
Q_PSI_GRID = (15.0, 25.0, 40.0, 60.0)
RD_GRID = (0.35, 0.55, 0.75, 1.10, 1.50)

_WORKER_ENV: HorizonFusionEnv | None = None
_WORKER_V9_SNAP: HorizonPolicySnapshot | None = None


def _init_worker(snapshot_path: str | None) -> None:
    global _WORKER_ENV, _WORKER_V9_SNAP
    cfg = replace(DEFAULT_HORIZON_V9_CONFIG, yaw_rate_consistency_mode="derived_from_psi")
    _WORKER_ENV = HorizonFusionEnv(
        contract_path=E2_V2,
        gp_snapshot=GP_POOLED,
        horizon_config=cfg,
        eval_schedule=VAL_SCHEDULE,
        causal_reward_align=True,
        drop_unused_yaw_rate=True,
    )
    if snapshot_path and Path(snapshot_path).is_file():
        _WORKER_V9_SNAP = HorizonPolicySnapshot.from_json(Path(snapshot_path))


def _set_deterministic_hw(env: HorizonFusionEnv, hw: dict) -> None:
    delay = int(hw["odom_delay_ticks"])
    tau = float(hw["tau_t_s"])
    scale = np.array([float(hw["left_scale"]), float(hw["right_scale"])], dtype=np.float64)
    active = delay > 0 or tau > 0.0 or not np.allclose(scale, 1.0)
    env._hw_active = active
    env._hw_odom_delay_ticks = delay
    env._hw_tau_t_s = tau
    env._hw_thrust_scale = scale
    env._hw_actuator_thrust = np.zeros(2, dtype=np.float64)
    env._odom_history = deque(maxlen=delay + 1)
    if delay > 0:
        env._odom_history.append(env._base.state.copy())


def _eval_config(spec: dict) -> dict:
    env = _WORKER_ENV
    assert env is not None
    solver = env.controller.solver
    mode = spec["mode"]
    if mode == "static_weight":
        q_arr = solver.base_Q.copy()
        q_arr[1] = float(spec["q_ct"])
        q_arr[2] = float(spec["q_psi"])
        rd = float(spec["rd"])
        solver.update_cost_weights(Q=q_arr, Rd=[rd, rd])
    else:
        solver.reset_cost_weights()

    rows = []
    for hw_name, hw_cfg in HW_CONDITIONS.items():
        env.reset_eval_cycle()
        for ep_idx, (bucket, w_lvl, n_lvl, seed) in enumerate(VAL_SCHEDULE):
            obs, _ = env.reset()
            _set_deterministic_hw(env, hw_cfg)
            ct2_list: list[float] = []
            u_hist: list[np.ndarray] = []
            solve_ms_list: list[float] = []
            traveled = 0.0
            done = False
            while not done:
                if mode == "v9_fix_s101":
                    assert _WORKER_V9_SNAP is not None
                    a4 = _WORKER_V9_SNAP.predict_raw_action(obs)
                    act = np.array([a4[0], a4[1], a4[3]], dtype=np.float32)
                else:
                    act = np.zeros(3, dtype=np.float32)
                obs, _, terminated, truncated, info = env.step(act)
                done = bool(terminated or truncated)
                ct2_list.append(float(info["e_ct"]) ** 2)
                u_hist.append(env._prev_executed.copy())
                if "solver_ms" in info:
                    solve_ms_list.append(float(info["solver_ms"]))
                traveled = float(info.get("traveled_s", traveled))

            u_mat = np.asarray(u_hist, dtype=np.float64)
            du = np.diff(u_mat, axis=0) if len(u_mat) >= 2 else np.zeros((1, 2))
            ddu = np.diff(du, axis=0) if len(du) >= 2 else np.zeros((1, 2))
            tv_n = float(np.mean(0.5 * np.sum(np.abs(du), axis=1)))
            jerk_n = float(np.mean(0.5 * np.sum(np.abs(ddu), axis=1)))
            energy_proxy = float(np.sum(np.square(u_mat)) * env.dt)
            e_per_m = energy_proxy / max(traveled, 1.0)
            cte_rmse_mm = float(np.sqrt(np.mean(ct2_list)) * 1000.0)
            peak_mm = float(np.sqrt(np.max(ct2_list)) * 1000.0)
            rows.append(
                {
                    "hw": hw_name,
                    "ep_idx": ep_idx,
                    "bucket": bucket,
                    "regime": f"{w_lvl}_{n_lvl}",
                    "cte_rmse_mm": cte_rmse_mm,
                    "peak_mm": peak_mm,
                    "tv_n": tv_n,
                    "jerk_n": jerk_n,
                    "e_per_m": e_per_m,
                    "progress_m": traveled,
                    "solver_failures": int(env._episode_solver_failures),
                    "solve_ms_p99": float(np.percentile(solve_ms_list, 99)) if solve_ms_list else 0.0,
                }
            )

    def agg(pred):
        sub = [r for r in rows if pred(r)]
        return {
            "n": len(sub),
            "cte_mm": float(np.mean([r["cte_rmse_mm"] for r in sub])),
            "peak_mm": float(np.mean([r["peak_mm"] for r in sub])),
            "peak_p95_mm": float(np.percentile([r["peak_mm"] for r in sub], 95)),
            "tv_n": float(np.mean([r["tv_n"] for r in sub])),
            "jerk_n": float(np.mean([r["jerk_n"] for r in sub])),
            "e_per_m": float(np.mean([r["e_per_m"] for r in sub])),
            "progress_m": float(np.mean([r["progress_m"] for r in sub])),
            "solver_failures": int(sum(r["solver_failures"] for r in sub)),
            "solve_ms_p99": float(max(r["solve_ms_p99"] for r in sub)),
        }

    return {
        "spec": spec,
        "by_hw": {hw: agg(lambda r, h=hw: r["hw"] == h) for hw in HW_CONDITIONS},
        "ideal_by_regime": {
            reg: agg(lambda r, g=reg: r["hw"] == "ideal" and r["regime"] == g)
            for reg in ("W0_N0", "W0_N2", "W2_N2")
        },
        "combined_by_regime": {
            reg: agg(lambda r, g=reg: r["hw"] == "combined_hw" and r["regime"] == g)
            for reg in ("W0_N0", "W0_N2", "W2_N2")
        },
        "rows": rows,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workers", type=int, default=14)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    args = parser.parse_args()
    args.out_dir.mkdir(parents=True, exist_ok=True)

    specs: list[dict] = [
        {"name": f"Qct{int(qct)}_Qpsi{int(qpsi)}_Rd{int(round(rd*100)):03d}", "mode": "static_weight", "q_ct": qct, "q_psi": qpsi, "rd": rd}
        for qct, qpsi, rd in product(Q_CT_GRID, Q_PSI_GRID, RD_GRID)
    ]
    if V9_FIX_S101_SNAPSHOT.is_file():
        specs.append({"name": "v9_fix_ws_s101", "mode": "v9_fix_s101"})

    t0 = time.perf_counter()
    print(f"Running Gate-0 sweep: {len(specs)} configs x {len(VAL_SCHEDULE)} val eps x {len(HW_CONDITIONS)} HW conds = {len(specs)*len(VAL_SCHEDULE)*len(HW_CONDITIONS)} episodes on {args.workers} workers...")
    with ProcessPoolExecutor(
        max_workers=args.workers,
        initializer=_init_worker,
        initargs=(str(V9_FIX_S101_SNAPSHOT),),
    ) as pool:
        results = list(pool.map(_eval_config, specs))
    elapsed = time.perf_counter() - t0
    print(f"Sweep finished in {elapsed:.1f}s")

    by_name = {r["spec"]["name"]: r for r in results}
    base = by_name["Qct85_Qpsi60_Rd075"]
    static_results = [r for r in results if r["spec"]["mode"] == "static_weight"]

    # Identify W_static_safe: zero solver failures, combined_hw TV <= 1.15 * base, E/m <= 1.10 * base,
    # progress >= 0.96 * base, ideal R3_N2 TV <= 1.25 * base, minimizing mean(ideal_cte, combined_cte).
    base_hw = base["by_hw"]["combined_hw"]
    base_r3 = base["ideal_by_regime"]["W0_N2"]

    safe_candidates = [
        r for r in static_results
        if sum(v["solver_failures"] for v in r["by_hw"].values()) == 0
        and r["by_hw"]["combined_hw"]["tv_n"] <= 1.15 * base_hw["tv_n"]
        and r["by_hw"]["combined_hw"]["e_per_m"] <= 1.10 * base_hw["e_per_m"]
        and r["by_hw"]["combined_hw"]["progress_m"] >= 0.96 * base_hw["progress_m"]
        and r["ideal_by_regime"]["W0_N2"]["tv_n"] <= 1.25 * base_r3["tv_n"]
    ]
    safe_candidates.sort(key=lambda r: 0.5 * (r["by_hw"]["ideal"]["cte_mm"] + r["by_hw"]["combined_hw"]["cte_mm"]))
    w_static_safe = safe_candidates[0] if safe_candidates else base

    # W_static_aggr: lowest ideal CTE among zero-failure static weights.
    zero_fail_static = [r for r in static_results if sum(v["solver_failures"] for v in r["by_hw"].values()) == 0]
    w_static_aggr = min(zero_fail_static, key=lambda r: r["by_hw"]["ideal"]["cte_mm"])

    # Compute Oracle per-(hw, regime) best static weight with hard TV/E/m guard per slice.
    oracle_ideal_cte = {}
    oracle_hw_cte = {}
    oracle_hw_tv = {}
    oracle_best_weights = {}
    for hw in ("ideal", "combined_hw"):
        for reg in ("W0_N0", "W0_N2", "W2_N2"):
            key_attr = "ideal_by_regime" if hw == "ideal" else "combined_by_regime"
            b_slice = base[key_attr][reg]
            elig = [
                r for r in zero_fail_static
                if r[key_attr][reg]["tv_n"] <= 1.20 * b_slice["tv_n"]
                and r[key_attr][reg]["e_per_m"] <= 1.12 * b_slice["e_per_m"]
                and r[key_attr][reg]["progress_m"] >= 0.95 * b_slice["progress_m"]
            ] or [base]
            best = min(elig, key=lambda r: r[key_attr][reg]["cte_mm"])
            oracle_best_weights[f"{hw}:{reg}"] = {
                "name": best["spec"]["name"],
                "q_ct": best["spec"]["q_ct"],
                "q_psi": best["spec"]["q_psi"],
                "rd": best["spec"]["rd"],
                "cte_mm": best[key_attr][reg]["cte_mm"],
                "tv_n": best[key_attr][reg]["tv_n"],
                "e_per_m": best[key_attr][reg]["e_per_m"],
            }
            if hw == "ideal":
                oracle_ideal_cte[reg] = best[key_attr][reg]["cte_mm"]
            else:
                oracle_hw_cte[reg] = best[key_attr][reg]["cte_mm"]
                oracle_hw_tv[reg] = best[key_attr][reg]["tv_n"]

    summary = {
        "elapsed_s": elapsed,
        "grid": {"Q_ct": Q_CT_GRID, "Q_psi": Q_PSI_GRID, "Rd": RD_GRID},
        "total_configs": len(specs),
        "safe_candidate_count": len(safe_candidates),
        "d12_base": {k: v for k, v in base.items() if k != "rows"},
        "v9_fix_ws_s101": {k: v for k, v in by_name["v9_fix_ws_s101"].items() if k != "rows"} if "v9_fix_ws_s101" in by_name else None,
        "w_static_safe": {k: v for k, v in w_static_safe.items() if k != "rows"},
        "w_static_aggr": {k: v for k, v in w_static_aggr.items() if k != "rows"},
        "top10_safe": [
            {
                "name": r["spec"]["name"],
                "ideal_cte_mm": r["by_hw"]["ideal"]["cte_mm"],
                "ideal_R5_mm": r["ideal_by_regime"]["W2_N2"]["cte_mm"],
                "ideal_R3_tv": r["ideal_by_regime"]["W0_N2"]["tv_n"],
                "hw_cte_mm": r["by_hw"]["combined_hw"]["cte_mm"],
                "hw_tv_n": r["by_hw"]["combined_hw"]["tv_n"],
                "hw_e_per_m": r["by_hw"]["combined_hw"]["e_per_m"],
                "hw_prog_m": r["by_hw"]["combined_hw"]["progress_m"],
            }
            for r in safe_candidates[:10]
        ],
        "oracle_per_slice_guarded": oracle_best_weights,
        "oracle_summary": {
            "ideal_mean_cte_mm": float(np.mean(list(oracle_ideal_cte.values()))),
            "combined_hw_mean_cte_mm": float(np.mean(list(oracle_hw_cte.values()))),
            "combined_hw_mean_tv_n": float(np.mean(list(oracle_hw_tv.values()))),
        },
        "all_configs": [{k: v for k, v in r.items() if k != "rows"} for r in results],
    }

    out_json = args.out_dir / "gate0_pareto_summary.json"
    out_json.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    # Print crisp terminal table
    def fmt_row(label: str, r: dict) -> str:
        hi = r["by_hw"]["ideal"]
        hw = r["by_hw"]["combined_hw"]
        r0 = r["ideal_by_regime"]["W0_N0"]["cte_mm"]
        r3 = r["ideal_by_regime"]["W0_N2"]["cte_mm"]
        r5 = r["ideal_by_regime"]["W2_N2"]["cte_mm"]
        r3_tv = r["ideal_by_regime"]["W0_N2"]["tv_n"]
        return (
            f"{label:24s} | ideal={hi['cte_mm']:6.2f} (R0={r0:5.1f} R3={r3:5.1f} R5={r5:5.1f}) "
            f"R3_TV={r3_tv:4.2f} | HW={hw['cte_mm']:6.2f} Peak={hw['peak_mm']:5.1f} "
            f"TV={hw['tv_n']:4.2f} Jerk={hw['jerk_n']:4.2f} E/m={hw['e_per_m']:5.1f} Prog={hw['progress_m']:4.1f} "
            f"Fail={sum(v['solver_failures'] for v in r['by_hw'].values())}"
        )

    print("\n=== GATE-0 STATIC PARETO KEY ARMS ===")
    print(fmt_row("d12_base (85/60/0.75)", base))
    if "v9_fix_ws_s101" in by_name:
        print(fmt_row("v9_fix_ws_s101 (Rt A)", by_name["v9_fix_ws_s101"]))
    print(fmt_row(f"W_safe ({w_static_safe['spec']['name']})", w_static_safe))
    print(fmt_row(f"W_aggr ({w_static_aggr['spec']['name']})", w_static_aggr))

    print("\n=== ORACLE PER-SLICE GUARDED BEST WEIGHTS ===")
    for k, v in oracle_best_weights.items():
        print(f"  {k:20s} -> {v['name']:22s} cte={v['cte_mm']:6.2f} mm, TV={v['tv_n']:4.2f} N, E/m={v['e_per_m']:5.1f}")
    print(f"Oracle mean ideal CTE={summary['oracle_summary']['ideal_mean_cte_mm']:.2f} mm, "
          f"combined_hw CTE={summary['oracle_summary']['combined_hw_mean_cte_mm']:.2f} mm, "
          f"combined_hw TV={summary['oracle_summary']['combined_hw_mean_tv_n']:.2f} N")
    print("\n=== TOP 10 SAFE STATIC CANDIDATES ===")
    for row in summary["top10_safe"]:
        print(f"  {row['name']:22s} ideal={row['ideal_cte_mm']:6.2f} (R5={row['ideal_R5_mm']:5.1f}, R3_TV={row['ideal_R3_tv']:4.2f}) | "
              f"HW={row['hw_cte_mm']:6.2f} TV={row['hw_tv_n']:4.2f} E/m={row['hw_e_per_m']:5.1f} Prog={row['hw_prog_m']:4.1f}")
    print(f"\nSaved: {out_json}")


if __name__ == "__main__":
    main()
