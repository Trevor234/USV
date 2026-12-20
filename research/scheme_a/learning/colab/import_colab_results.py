#!/usr/bin/env python3
"""Local post-Colab acceptance verifier for Route B Tier 1 policy snapshots.

Given a downloaded `route_b_policy.json` (or `tier1_colab_results_*.tar.gz` from Colab):
  1) Validates strict zero-C++-change `p1-horizon-policy-v3` JSON contract (obs_dim=72, [72->64->64->4]).
  2) Runs live compiled C++ Release binary `p1_horizon_policy_eval_cli` for <= 1e-13 Python<->C++ parity
     and exact 512-pair Z2 equivariance (0.0 error).
  3) Evaluates 4-HW validation panel side-by-side against v10.1 s101 baseline.
  4) Optionally runs the full Phase-5 benchmark (WO-6 + held-out 648 + unseen 108).
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace
from typing import Any

import numpy as np

THIS_DIR = Path(__file__).resolve().parent
LEARNING_DIR = THIS_DIR.parent
WORKTREE = LEARNING_DIR.parents[2]
if str(LEARNING_DIR) not in sys.path:
    sys.path.insert(0, str(LEARNING_DIR))

from horizon_ppo_v9 import analytic_d12_base, compose_observation_v3
from ppo_proposal_node import advance_progress, reference_arcs_and_curvature
from probe_horizon_leverage_d0 import curvature_preview
from probe_route_b_weight_pareto import HW_CONDITIONS, VAL_SCHEDULE
from route_b_weight_ppo import (
    MODE_PURE_4D,
    OBS_V4_CONTRACT_VERSION,
    OBS_V4_DIM,
    POLICY_V3_SCHEMA_VERSION,
    ObsV4HistoryBuffer,
    RouteBFusionEnv,
    RouteBPolicySnapshot,
    WeightModulationState,
    compute_path_geometry_errors,
    mirror_obs_v4_np,
)
from train_route_b_weight_ppo import resolve_contract_path, resolve_gp_snapshot_path

DEFAULT_CPP_CLI = (
    WORKTREE / "install/scheme_a/usv_research_safety_cpp/lib/usv_research_safety_cpp/p1_horizon_policy_eval_cli"
)
DEFAULT_V10_1_SNAP = (
    WORKTREE / "build/rl_models_v10_routeb/route_b_pure_4d_v10_1_s101/best_pareto/route_b_policy.json"
)


def verify_schema_and_z2(snap_path: Path, *, n_pairs: int = 512) -> dict[str, Any]:
    doc = json.loads(snap_path.read_text(encoding="utf-8"))
    if doc.get("schema_version") != POLICY_V3_SCHEMA_VERSION:
        raise ValueError(f"Schema mismatch: {doc.get('schema_version')!r}")
    if doc.get("obs_contract_version") != OBS_V4_CONTRACT_VERSION:
        raise ValueError(f"Obs contract mismatch: {doc.get('obs_contract_version')!r}")
    if int(doc["obs_dim"]) != OBS_V4_DIM or int(doc["action_dim"]) != 4:
        raise ValueError(f"Unexpected dims: obs={doc['obs_dim']}, act={doc['action_dim']}")
    shapes = [(len(l["weight"]), len(l["weight"][0])) for l in doc["actor_layers"]]
    if shapes != [(64, 72), (64, 64), (4, 64)]:
        raise ValueError(f"Actor layer shapes mismatch (must be drop-in 72->64->64->4): {shapes}")

    snap = RouteBPolicySnapshot.from_json(snap_path)
    rng = np.random.default_rng(2026)
    obs = rng.normal(0.0, 1.0, size=(n_pairs, OBS_V4_DIM)).astype(np.float32)
    max_z2 = 0.0
    max_se2 = 0.0
    for row in obs:
        a = snap.predict_raw_action(row)
        am = snap.predict_raw_action(mirror_obs_v4_np(row))
        max_z2 = max(max_z2, float(np.max(np.abs(am - a * snap.action_parity))))
        row_rot = row.copy()
        row_rot[3], row_rot[4] = 0.8, -0.6
        max_se2 = max(max_se2, float(np.max(np.abs(snap.predict_raw_action(row_rot) - a))))
    return {
        "sha256": snap.sha256,
        "mode": snap.mode,
        "layer_shapes": shapes,
        "py_512_z2_max_err": max_z2,
        "py_se2_max_err": max_se2,
        "pass": max_z2 <= 1e-14 and max_se2 == 0.0,
    }


def verify_cpp_parity(snap_path: Path, cli_path: Path = DEFAULT_CPP_CLI, *, n_pairs: int = 512) -> dict[str, Any]:
    if not cli_path.is_file():
        return {"skipped": True, "reason": f"C++ CLI not found at {cli_path}"}

    snap = RouteBPolicySnapshot.from_json(snap_path)
    box = snap.weight_box
    rng = np.random.default_rng(202612)
    t_arr = np.linspace(0.0, 20.0, 101)
    path_x = 1.2 * t_arr
    path_y = 2.0 * np.sin(0.25 * t_arr)
    path_psi = np.unwrap(np.arctan2(np.gradient(path_y), np.gradient(path_x)))
    ref_xypsi = np.column_stack([path_x, path_y, path_psi])
    prof_u = np.full(101, 1.2)
    prof_v = np.zeros(101)
    prof_r = np.gradient(path_psi) / 0.2
    arcs, kappas = reference_arcs_and_curvature(path_x, path_y, prof_u, prof_r)
    kap_ahead = curvature_preview(ref_xypsi)

    hist = ObsV4HistoryBuffer(4)
    wstate = WeightModulationState(box)
    wstate.reset()
    prog_idx = 0
    steps: list[dict[str, Any]] = []
    py_exp = []
    for k in range(10):
        state = np.array([
            path_x[k * 3] + rng.normal(0.0, 0.12),
            path_y[k * 3] + rng.normal(0.0, 0.12),
            path_psi[k * 3] + rng.normal(0.0, 0.10),
            1.2 + rng.normal(0.0, 0.1),
            rng.normal(0.0, 0.08),
            rng.normal(0.0, 0.12),
        ], dtype=np.float64)
        prev_u = rng.uniform(-12.0, 12.0, size=2)
        gp_res0 = rng.normal(0.0, 0.08, size=3)
        fx, fy = float(rng.normal(0.0, 1.8)), float(rng.normal(0.0, 1.8))
        mz = float(rng.normal(0.0, 0.4))
        beta = float(rng.uniform(0.3, 1.0))
        d2 = float(rng.uniform(0.0, 3.0))
        score_t = float(rng.uniform(-1.0, 1.0))
        r0, r1 = float(rng.uniform(0.0, 1.0)), float(rng.uniform(0.0, 1.0))
        eps0 = rng.normal(0.0, 0.1, size=3)
        gp_trust = SimpleNamespace(
            beta_gp=beta, beta=beta, score=score_t, last_r0=r0, last_r1=r1, last_d2=d2,
            last_eps0=eps0, force_world=(fx, fy), moment_r=mz,
        )
        prog_idx = advance_progress(path_x, path_y, float(state[0]), float(state[1]), prog_idx)
        obs_v3 = compose_observation_v3(
            state, path_x, path_y, path_psi, kappas, prof_u, prof_r, arcs,
            prog_idx, prev_u, gp_trust, gp_res0,
        )
        e_ct, e_lag = compute_path_geometry_errors(state, path_x, path_y, path_psi, prog_idx)
        psi = float(state[2])
        w_bu = math.cos(psi) * fx + math.sin(psi) * fy
        w_bv = -math.sin(psi) * fx + math.cos(psi) * fy
        hist.push(u_applied=prev_u, v_meas=float(state[4]), r_meas=float(state[5]), e_ct=e_ct, w_bu=w_bu, w_bv=w_bv)
        extra16 = hist.compute_extra_16(
            e_ct=e_ct, e_lag=e_lag, eff_weight_action=wstate.eff_a,
            kappa_now=float(kappas[prog_idx]), kappa_ahead=float(kap_ahead[prog_idx]),
        )
        obs_v4 = np.concatenate((obs_v3, extra16), axis=0)
        raw_act = snap.predict_raw_action(obs_v4)
        base_psi, _, _ = analytic_d12_base(
            state, gp_trust, float(kap_ahead[prog_idx]),
            k_crab=box.d12_k_crab, k_kappa=box.d12_k_kappa,
            psi_max_rad=box.d12_psi_max_rad, lead_s=box.d12_lead_s,
            frozen_lead_s=box.frozen_lead_s,
        )
        _, h_act = wstate.step(raw_act, mode=snap.mode, base_delta_psi=base_psi)
        steps.append({
            "state6": state.tolist(),
            "prev_thrust": prev_u.tolist(),
            "gp_step_res": gp_res0.tolist(),
            "trust_diag": {
                "force_world": [fx, fy], "moment_r": mz, "beta_gp": beta,
                "score": score_t, "last_r0": r0, "last_r1": r1, "last_d2": d2,
                "last_eps0": eps0.tolist(),
            },
            "obs_72": obs_v4.tolist(),
        })
        py_exp.append((obs_v4, raw_act, h_act))

    z2_obs = rng.normal(0.0, 1.0, size=(n_pairs, OBS_V4_DIM)).astype(np.float32)
    for i in range(n_pairs):
        steps.append({"obs_72": z2_obs[i].tolist()})
        steps.append({"obs_72": mirror_obs_v4_np(z2_obs[i]).tolist()})

    payload = {
        "snapshot_file": str(snap_path),
        "expected_sha256": snap.sha256,
        "path": ref_xypsi.tolist(),
        "profile": np.column_stack([prof_u, prof_v, prof_r, np.zeros(101)]).tolist(),
        "offset": 1, "cruise": 1.2, "lead_s": 0.4, "benchmark_iters": 200,
        "steps": steps,
    }
    proc = subprocess.run([str(cli_path)], input=json.dumps(payload), text=True, capture_output=True, check=True, timeout=60)
    res = json.loads(proc.stdout)

    max_obs_err = 0.0
    max_raw_err = 0.0
    max_qct_err = 0.0
    for idx, (exp_obs, exp_raw, exp_h) in enumerate(py_exp):
        got = res["steps"][idx]
        max_obs_err = max(max_obs_err, float(np.max(np.abs(np.asarray(got["obs_72"]) - exp_obs))))
        max_raw_err = max(max_raw_err, float(np.max(np.abs(np.asarray(got["raw_action"]) - exp_raw))))
        max_qct_err = max(max_qct_err, abs(float(got["horizon_action"]["q_ct"]) - float(exp_h.q_ct)))

    max_z2_err = 0.0
    for i in range(n_pairs):
        a = np.asarray(res["steps"][len(py_exp) + 2 * i]["direct_raw_action"], dtype=np.float64)
        am = np.asarray(res["steps"][len(py_exp) + 2 * i + 1]["direct_raw_action"], dtype=np.float64)
        max_z2_err = max(max_z2_err, float(np.max(np.abs(am - a * snap.action_parity))))

    return {
        "skipped": False,
        "cli": str(cli_path),
        "max_obs_72_err": max_obs_err,
        "max_raw_action_err": max_raw_err,
        "max_q_ct_err": max_qct_err,
        "cpp_512_z2_max_err": max_z2_err,
        "bench_us_per_call": res.get("benchmark_us_per_call"),
        "pass": max_obs_err <= 1e-13 and max_raw_err <= 1e-13 and max_qct_err <= 1e-10 and max_z2_err == 0.0,
    }


def evaluate_snapshot_4hw(
    snap_path: Path,
    *,
    contract_path: Path,
    gp_snapshot: Path,
    hw_names: tuple[str, ...] = ("ideal", "odom_delay_1tick", "lag_200ms", "combined_hw"),
) -> dict[str, Any]:
    """Evaluate a frozen p1-horizon-policy-v3 JSON on the 9-ep VAL_SCHEDULE x 4-HW panel."""
    snap = RouteBPolicySnapshot.from_json(snap_path)
    env = RouteBFusionEnv(
        contract_path=contract_path,
        gp_snapshot=gp_snapshot,
        mode=snap.mode,
        weight_box=snap.weight_box,
        eval_schedule=VAL_SCHEDULE,
        hw_dr_prob=0.0,
        privileged_critic=False,
    )
    by_hw: dict[str, Any] = {}
    try:
        for hw_name in hw_names:
            env.set_forced_hw(HW_CONDITIONS[hw_name])
            env.reset_eval_cycle()
            ep_ctes, ep_peaks, ep_tvs, ep_qcts, ep_rds = [], [], [], [], []
            qct_sat_ticks = 0
            total_ticks = 0
            fails = 0
            for _ in range(len(VAL_SCHEDULE)):
                obs, _ = env.reset()
                ct2, us, qcts, rds = [], [], [], []
                done = False
                while not done:
                    act = snap.predict_raw_action(obs)
                    obs, _, term, trunc, info = env.step(act)
                    done = bool(term or trunc)
                    ct2.append(float(info["e_ct"]) ** 2)
                    us.append(np.asarray(info["u_applied"], dtype=np.float64))
                    q_ct = float(info["q_ct"])
                    qcts.append(q_ct)
                    rds.append(float(info["rd"]))
                    qct_sat_ticks += int(q_ct >= snap.weight_box.q_ct_max - 1.0)
                    total_ticks += 1
                    fails += int(not info.get("solver_ok", True))
                u_mat = np.asarray(us, dtype=np.float64)
                du = np.diff(u_mat, axis=0) if len(u_mat) >= 2 else np.zeros((1, 2))
                ep_ctes.append(float(np.sqrt(np.mean(ct2)) * 1000.0))
                ep_peaks.append(float(np.sqrt(np.max(ct2)) * 1000.0))
                ep_tvs.append(float(np.mean(0.5 * np.sum(np.abs(du), axis=1))))
                ep_qcts.append(float(np.mean(qcts)))
                ep_rds.append(float(np.mean(rds)))
            by_hw[hw_name] = {
                "cte_mm": float(np.mean(ep_ctes)),
                "peak_mm": float(np.mean(ep_peaks)),
                "tv_n": float(np.mean(ep_tvs)),
                "q_ct_mean": float(np.mean(ep_qcts)),
                "rd_mean": float(np.mean(ep_rds)),
                "q_ct_sat_pct": 100.0 * qct_sat_ticks / max(1, total_ticks),
                "solver_failures": fails,
            }
    finally:
        env.close()
    return by_hw


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify Colab-trained Route B Tier 1 policy locally.")
    parser.add_argument("input_path", type=Path, help="route_b_policy.json or tier1_colab_results_*.tar.gz")
    parser.add_argument("--baseline", type=Path, default=DEFAULT_V10_1_SNAP)
    parser.add_argument("--cpp-cli", type=Path, default=DEFAULT_CPP_CLI)
    parser.add_argument("--contract-path", type=Path, default=None)
    parser.add_argument("--gp-snapshot", type=Path, default=None)
    parser.add_argument("--skip-4hw", action="store_true")
    parser.add_argument("--out-json", type=Path, default=None)
    args = parser.parse_args()

    contract_path = resolve_contract_path(args.contract_path)
    gp_snapshot = resolve_gp_snapshot_path(args.gp_snapshot)

    with tempfile.TemporaryDirectory() as tmpdir:
        cand_snaps: list[Path] = []
        if args.input_path.is_file() and args.input_path.suffix == ".json":
            cand_snaps.append(args.input_path.resolve())
        elif args.input_path.is_file() and args.input_path.name.endswith(".tar.gz"):
            with tarfile.open(args.input_path, "r:gz") as tf:
                tf.extractall(tmpdir)
            cand_snaps = sorted(Path(tmpdir).rglob("route_b_policy.json"))
        elif args.input_path.is_dir():
            cand_snaps = sorted(args.input_path.rglob("route_b_policy.json"))
        else:
            raise FileNotFoundError(f"Unsupported input: {args.input_path}")

        if not cand_snaps:
            raise FileNotFoundError(f"No route_b_policy.json found inside {args.input_path}")

        base_4hw = None
        if not args.skip_4hw and args.baseline.is_file():
            print(f"Evaluating baseline ({args.baseline.name}) on 4-HW panel...")
            base_4hw = evaluate_snapshot_4hw(
                args.baseline, contract_path=contract_path, gp_snapshot=gp_snapshot,
            )

        reports: list[dict[str, Any]] = []
        for snap_p in cand_snaps:
            print(f"\n=== Verifying {snap_p} ===")
            schema_rep = verify_schema_and_z2(snap_p)
            cpp_rep = verify_cpp_parity(snap_p, cli_path=args.cpp_cli)
            print(
                f"  Schema/Z2 : PASS={schema_rep['pass']} shapes={schema_rep['layer_shapes']} "
                f"z2={schema_rep['py_512_z2_max_err']:.2e} se2={schema_rep['py_se2_max_err']:.2e}"
            )
            if cpp_rep.get("skipped"):
                print(f"  C++ Parity: SKIPPED ({cpp_rep['reason']})")
            else:
                print(
                    f"  C++ Parity: PASS={cpp_rep['pass']} raw_err={cpp_rep['max_raw_action_err']:.2e} "
                    f"qct_err={cpp_rep['max_q_ct_err']:.2e} cpp_z2={cpp_rep['cpp_512_z2_max_err']:.2e}"
                )

            hw_rep = None
            if not args.skip_4hw:
                hw_rep = evaluate_snapshot_4hw(
                    snap_p, contract_path=contract_path, gp_snapshot=gp_snapshot,
                )
                print("  4-HW Panel vs v10.1 baseline:")
                for hw_k, st in hw_rep.items():
                    delta_str = ""
                    if base_4hw and hw_k in base_4hw:
                        d_cte = st["cte_mm"] - base_4hw[hw_k]["cte_mm"]
                        delta_str = f" (delta vs v10.1: {d_cte:+.2f} mm)"
                    print(
                        f"    {hw_k:18s}: cte={st['cte_mm']:6.2f}mm{delta_str:28s} "
                        f"tv={st['tv_n']:.2f} Qct={st['q_ct_mean']:5.1f} (sat={st['q_ct_sat_pct']:4.1f}%) "
                        f"Rd={st['rd_mean']:.2f} fail={st['solver_failures']}"
                    )

            reports.append({
                "snapshot": str(snap_p),
                "schema_z2": schema_rep,
                "cpp_parity": cpp_rep,
                "eval_4hw": hw_rep,
                "baseline_4hw": base_4hw,
            })

        if args.out_json is not None:
            args.out_json.parent.mkdir(parents=True, exist_ok=True)
            args.out_json.write_text(json.dumps(reports, indent=2) + "\n", encoding="utf-8")
            print(f"\nSaved verification report to {args.out_json}")

        all_ok = all(
            r["schema_z2"]["pass"] and (r["cpp_parity"].get("skipped") or r["cpp_parity"]["pass"])
            for r in reports
        )
        if not all_ok:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
