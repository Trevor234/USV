#!/usr/bin/env python3
"""Evaluate exported Phase D (v9) HorizonPolicySnapshot candidates on the frozen 108-case calibration split."""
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
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import replace
import json
import math
import multiprocessing
from pathlib import Path
import tempfile
from time import monotonic

import numpy as np

import eval_robustness_ablation as robustness
from calibrate_phase_b import E2_V2, NORM_ENERGY_KEY, _normalized_energy, hydro_params
from fusion_controller import FusionController, GpTrustGateConfig
from horizon_ppo_v9 import (
    C02_TRUST_CONFIG,
    DEFAULT_HORIZON_V9_CONFIG,
    HorizonPolicySnapshot,
    compose_observation_v3,
)
from ppo_proposal_node import advance_progress, reference_arcs_and_curvature
from probe_horizon_leverage_d0 import (
    CASE_COUNT,
    METRICS,
    PROFILES,
    REGIMES,
    TICKS,
    aggregate,
    calibration_cases,
    curvature_preview,
    energy_contract,
    reference,
    require_calibration_case,
    write_atomic,
    write_json,
)

WORKDIR_D = Path(
    "/home/trevor/MPC/03_方案A_研发全周期产物库/08_后续研发与新批次产物/"
    "scheme_A_oe_paper_v9_horizon_ppo_work"
)
BASE_ARM = replace(
    robustness.ARMS["gp_dob_nmpc"],
    gp_trust_enabled=True,
    gp_trust_config=C02_TRUST_CONFIG,
    dob_pole_force=0.80,
    dob_pole_moment=0.86,
    gp_rti_max_passes=1,
)
CTE = "cross_track_rmse_m"
PROGRESS = "along_track_progress_m"


def _run_snapshot_case(snapshot_path_str: str, ep: dict, profile: str, regime: str) -> dict:
    snapshot = HorizonPolicySnapshot.from_json(Path(snapshot_path_str))
    ref_xypsi, ref_prof = reference(ep["maneuver"], ep["seed"], ep["cruise_speed"])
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

    row = robustness.run_robustness_episode(
        ep,
        "gp_dob_nmpc",
        regime,
        ticks=TICKS,
        plant_profile=profile,
        contract_path=E2_V2,
        arm_override=BASE_ARM,
        reference=(ref_xypsi, ref_prof),
        horizon_policy=policy,
        horizon_config=snapshot.horizon_config(),
    )
    row[NORM_ENERGY_KEY] = _normalized_energy(row, **hydro_params(energy_contract()))
    acts = np.asarray(action_log, dtype=np.float64) if action_log else np.zeros((1, snapshot.action_dim))
    return {
        "key": [ep["episode_name"], ep["seed"], profile, regime],
        "ticks": row["ticks_executed"],
        "success": bool(row["success"] and row["ticks_executed"] == TICKS),
        "solver_failures": row["solver_failures"],
        "first_solver_error": row["first_solver_error"],
        "metrics": {
            key: value if value is not None and math.isfinite(value) else None
            for key in METRICS
            for value in (row[key],)
        },
        "action_stats": {
            "mean": [float(v) for v in np.mean(acts, axis=0)],
            "std": [float(v) for v in np.std(acts, axis=0)],
            "abs_mean": [float(v) for v in np.mean(np.abs(acts), axis=0)],
        },
    }


def evaluate_snapshots(
    snapshots: dict[str, Path],
    *,
    workers: int = 16,
    out_dir: Path | None = None,
    out_name: str = "pilot_r2_s42_calibration_summary",
    title: str = "WP-D1a-r2 Pilot Calibration Evaluation (`N = 108` cases)",
    multiseed_spec: tuple[list[int], list[str]] | None = None,
) -> dict:
    t0 = monotonic()
    cases = calibration_cases()
    for c in cases:
        require_calibration_case(c)
    d0_doc = json.loads((WORKDIR_D / "d0_probe/d0_leverage_summary.json").read_text(encoding="utf-8"))
    c02_anchor = d0_doc["candidates"]["c02"]
    d12_anchor = d0_doc["candidates"]["D12"]

    results: dict[str, list[dict | None]] = {name: [None] * len(cases) for name in snapshots}
    with ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context("spawn")) as pool:
        futures = {}
        for name, snap_path in snapshots.items():
            for idx, case in enumerate(cases):
                fut = pool.submit(_run_snapshot_case, str(snap_path), case.episode, case.profile, case.regime)
                futures[fut] = (name, idx)
        for fut in as_completed(futures):
            name, idx = futures[fut]
            results[name][idx] = fut.result()

    candidates_summary = {}
    for name, rows in results.items():
        act_abs = np.mean([r["action_stats"]["abs_mean"] for r in rows], axis=0)
        act_std = np.mean([r["action_stats"]["std"] for r in rows], axis=0)
        act_mean = np.mean([r["action_stats"]["mean"] for r in rows], axis=0)
        candidates_summary[name] = {
            "snapshot_path": str(snapshots[name]),
            "snapshot_sha256": HorizonPolicySnapshot.from_json(snapshots[name]).sha256,
            "mode": HorizonPolicySnapshot.from_json(snapshots[name]).mode,
            "pooled": aggregate(rows),
            "profiles": {p: aggregate([r for r in rows if r["key"][2] == p]) for p in PROFILES},
            "regimes": {reg: aggregate([r for r in rows if r["key"][3] == reg]) for reg in REGIMES},
            "action_stats": {
                "mean": [float(v) for v in act_mean],
                "std_within_ep": [float(v) for v in act_std],
                "abs_mean": [float(v) for v in act_abs],
            },
        }

    doc = {
        "split": "calibration",
        "cases": CASE_COUNT,
        "wall_time_s": round(monotonic() - t0, 2),
        "anchors": {
            "c02": {k: c02_anchor[k] for k in ("pooled", "profiles", "regimes")},
            "D12": {k: d12_anchor[k] for k in ("pooled", "profiles", "regimes")},
        },
        "candidates": candidates_summary,
        "case_results": results,
    }
    if multiseed_spec is not None:
        doc["multiseed_summary"] = summarize_multiseed(doc, multiseed_spec[0], multiseed_spec[1])
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
        write_json(out_dir / f"{out_name}.json", doc)
        write_atomic(out_dir / f"{out_name}.md", render_markdown(doc, title=title))
    return doc


def _mean_std(values: list[float]) -> tuple[float, float]:
    """Return sample (mean, std) using ddof=1 when len(values) > 1, else 0.0."""
    arr = np.asarray(values, dtype=np.float64)
    return float(np.mean(arr)), (float(np.std(arr, ddof=1)) if len(arr) > 1 else 0.0)


def _summarize_scope_metrics(
    metrics_list: list[dict],
    c02_scope: dict,
    d12_scope: dict,
) -> dict:
    """Aggregate CTE, deltas vs anchors, progress, energy, and TV across seeds for one scope."""
    c02_cte_mm = float(c02_scope[CTE]) * 1000.0
    d12_cte_mm = float(d12_scope[CTE]) * 1000.0
    ctes_mm = [float(m[CTE]) * 1000.0 for m in metrics_list]
    dc02_mm = [v - c02_cte_mm for v in ctes_mm]
    dd12_mm = [v - d12_cte_mm for v in ctes_mm]
    progs_m = [float(m[PROGRESS]) for m in metrics_list]
    energies = [float(m[NORM_ENERGY_KEY]) for m in metrics_list]
    tvs = [float(m["tv_per_step"]) for m in metrics_list]

    cte_mean_mm, cte_std_mm = _mean_std(ctes_mm)
    dc02_mean_mm, dc02_std_mm = _mean_std(dc02_mm)
    dd12_mean_mm, dd12_std_mm = _mean_std(dd12_mm)
    prog_mean_m, prog_std_m = _mean_std(progs_m)
    energy_mean, energy_std = _mean_std(energies)
    tv_mean, tv_std = _mean_std(tvs)
    return {
        "cte_mean_mm": cte_mean_mm,
        "cte_std_mm": cte_std_mm,
        "cte_min_mm": float(min(ctes_mm)),
        "cte_max_mm": float(max(ctes_mm)),
        "cte_median_mm": float(np.median(ctes_mm)),
        "delta_vs_c02_mean_mm": dc02_mean_mm,
        "delta_vs_c02_std_mm": dc02_std_mm,
        "delta_vs_d12_mean_mm": dd12_mean_mm,
        "delta_vs_d12_std_mm": dd12_std_mm,
        "prog_mean_m": prog_mean_m,
        "prog_std_m": prog_std_m,
        "energy_norm_mean": energy_mean,
        "energy_norm_std": energy_std,
        "tv_mean": tv_mean,
        "tv_std": tv_std,
    }


def summarize_multiseed(doc: dict, seeds: list[int], checkpoints: list[str]) -> dict:
    """Aggregate multi-seed calibration metrics and select median-CTE seed per checkpoint."""
    c02 = doc["anchors"]["c02"]
    d12 = doc["anchors"]["D12"]
    candidates = doc["candidates"]
    summary: dict[str, dict] = {}
    c02_pooled_cte_mm = float(c02["pooled"][CTE]) * 1000.0
    d12_pooled_cte_mm = float(d12["pooled"][CTE]) * 1000.0

    for ckpt in checkpoints:
        present: list[tuple[int, str, dict]] = []
        for seed in seeds:
            key = f"s{seed}_{ckpt}"
            if key in candidates:
                present.append((int(seed), key, candidates[key]))
        if not present:
            raise KeyError(f"No candidates found in doc for checkpoint '{ckpt}' and seeds {seeds}")

        pooled_list = [item["pooled"] for _, _, item in present]
        ckpt_doc = _summarize_scope_metrics(pooled_list, c02["pooled"], d12["pooled"])
        ordered = sorted(present, key=lambda rec: (float(rec[2]["pooled"][CTE]), rec[0]))
        med_seed, med_cand, med_item = ordered[len(ordered) // 2]

        per_seed = []
        for seed, key, item in present:
            m = item["pooled"]
            cte_mm = float(m[CTE]) * 1000.0
            per_seed.append({
                "seed": seed,
                "candidate": key,
                "cte_mm": cte_mm,
                "delta_vs_c02_mm": cte_mm - c02_pooled_cte_mm,
                "delta_vs_d12_mm": cte_mm - d12_pooled_cte_mm,
                "prog_m": float(m[PROGRESS]),
                "energy_norm": float(m[NORM_ENERGY_KEY]),
                "tv_per_step": float(m["tv_per_step"]),
                "solver_failures": int(m["solver_failures"]),
            })

        ckpt_doc.update({
            "seeds": [seed for seed, _, _ in present],
            "n_seeds": len(present),
            "total_solver_failures": int(sum(int(m["solver_failures"]) for m in pooled_list)),
            "seeds_beating_c02": int(sum(1 for row in per_seed if row["delta_vs_c02_mm"] < 0.0)),
            "seeds_beating_d12": int(sum(1 for row in per_seed if row["delta_vs_d12_mm"] < 0.0)),
            "median_seed": med_seed,
            "median_candidate": med_cand,
            "median_snapshot_path": med_item.get("snapshot_path", ""),
            "median_snapshot_sha256": med_item.get("snapshot_sha256", ""),
            "per_seed": per_seed,
            "profiles": {
                p: _summarize_scope_metrics(
                    [item["profiles"][p] for _, _, item in present],
                    c02["profiles"][p],
                    d12["profiles"][p],
                )
                for p in PROFILES
            },
            "regimes": {
                reg: _summarize_scope_metrics(
                    [item["regimes"][reg] for _, _, item in present],
                    c02["regimes"][reg],
                    d12["regimes"][reg],
                )
                for reg in REGIMES
            },
        })
        summary[ckpt] = ckpt_doc
    return summary


def render_markdown(doc: dict, title: str = "WP-D1a-r4 Pilot Calibration Evaluation (`N = 108` cases)") -> str:
    c02 = doc["anchors"]["c02"]
    d12 = doc["anchors"]["D12"]
    lines = [
        f"# {title}",
        "",
    ]
    ms = doc.get("multiseed_summary")
    if ms:
        lines += [
            "## Multi-Seed Pooled Summary",
            "",
            "| Checkpoint | Seeds | Mean ± Std CTE (mm) | Median (seed) | Min / Max (mm) | $\\Delta$ vs `c02` (mm) | $\\Delta$ vs `D12` (mm) | Progress (m) | `E/m norm` | `TV/step` (N) | Total Fails | Beat `D12` |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for ckpt, stats in ms.items():
            seeds_str = ",".join(str(s) for s in stats["seeds"])
            lines.append(
                f"| {ckpt} | {seeds_str} | {stats['cte_mean_mm']:.3f} ± {stats['cte_std_mm']:.3f} | "
                f"{stats['cte_median_mm']:.3f} (`s{stats['median_seed']}`) | "
                f"{stats['cte_min_mm']:.3f} / {stats['cte_max_mm']:.3f} | "
                f"{stats['delta_vs_c02_mean_mm']:+.3f} ± {stats['delta_vs_c02_std_mm']:.3f} | "
                f"{stats['delta_vs_d12_mean_mm']:+.3f} ± {stats['delta_vs_d12_std_mm']:.3f} | "
                f"{stats['prog_mean_m']:.2f} ± {stats['prog_std_m']:.2f} | "
                f"{stats['energy_norm_mean']:.2f} | {stats['tv_mean']:.3f} | "
                f"{stats['total_solver_failures']} | {stats['seeds_beating_d12']}/{stats['n_seeds']} |"
            )
        for sec, keys in (("profiles", PROFILES), ("regimes", REGIMES)):
            lines += [
                "",
                f"## Multi-Seed By {sec}",
                "",
                "| Checkpoint | Scope | Mean ± Std CTE (mm) | $\\Delta$ vs `c02` (mm) | $\\Delta$ vs `D12` (mm) | Progress (m) | `E/m norm` | `TV/step` |",
                "|---|---|---:|---:|---:|---:|---:|---:|",
            ]
            for ckpt, stats in ms.items():
                for k in keys:
                    sm = stats[sec][k]
                    lines.append(
                        f"| {ckpt} | {k} | {sm['cte_mean_mm']:.3f} ± {sm['cte_std_mm']:.3f} | "
                        f"{sm['delta_vs_c02_mean_mm']:+.3f} ± {sm['delta_vs_c02_std_mm']:.3f} | "
                        f"{sm['delta_vs_d12_mean_mm']:+.3f} ± {sm['delta_vs_d12_std_mm']:.3f} | "
                        f"{sm['prog_mean_m']:.2f} | {sm['energy_norm_mean']:.2f} | {sm['tv_mean']:.3f} |"
                    )
        lines += ["", "## Individual Candidates", ""]

    lines += [
        "| Arm / Snapshot | CTE (mm) | $\\Delta$ vs `c02` (mm) | $\\Delta$ vs `D12` (mm) | Progress (m) | `E/m norm` | `TV/step` (N) | Fails | Mean `|a|` |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    rows = [("c02", c02["pooled"], "zero"), ("D12", d12["pooled"], "analytic")]
    for name, item in doc["candidates"].items():
        abs_m = item["action_stats"]["abs_mean"]
        rows.append((name, item["pooled"], ", ".join(f"{v:.3f}" for v in abs_m)))
    for label, m, act_str in rows:
        cte = m[CTE] * 1000.0
        dc02 = (m[CTE] - c02["pooled"][CTE]) * 1000.0
        dd12 = (m[CTE] - d12["pooled"][CTE]) * 1000.0
        lines.append(
            f"| {label} | {cte:.3f} | {dc02:+.3f} | {dd12:+.3f} | {m[PROGRESS]:.2f} | "
            f"{m[NORM_ENERGY_KEY]:.2f} | {m['tv_per_step']:.3f} | {m['solver_failures']} | {act_str} |"
        )
    for sec, keys in (("profiles", PROFILES), ("regimes", REGIMES)):
        lines += ["", f"## By {sec}", "",
                  "| Candidate | Scope | CTE (mm) | $\\Delta$ vs `c02` (mm) | $\\Delta$ vs `D12` (mm) | Progress (m) | `E/m norm` | `TV/step` |",
                  "|---|---|---:|---:|---:|---:|---:|---:|"]
        for name, item in doc["candidates"].items():
            for k in keys:
                m = item[sec][k]
                cte = m[CTE] * 1000.0
                dc02 = (m[CTE] - c02[sec][k][CTE]) * 1000.0
                dd12 = (m[CTE] - d12[sec][k][CTE]) * 1000.0
                lines.append(
                    f"| {name} | {k} | {cte:.3f} | {dc02:+.3f} | {dd12:+.3f} | "
                    f"{m[PROGRESS]:.2f} | {m[NORM_ENERGY_KEY]:.2f} | {m['tv_per_step']:.3f} |"
                )
    return "\n".join(lines) + "\n"


def _write_zero_prior_snapshot(out_path: Path, template_json: Path) -> Path:
    """Create a zero-weight snapshot sharing `template_json`'s mode for exact a=0 prior evaluation."""
    doc = json.loads(Path(template_json).read_text(encoding="utf-8"))
    obs_dim = int(doc["obs_dim"])
    act_dim = int(doc["action_dim"])
    doc["obs_mean"] = [0.0] * obs_dim
    doc["obs_var"] = [1.0] * obs_dim
    doc["actor_layers"] = [{"weight": [[0.0] * obs_dim] * act_dim, "bias": [0.0] * act_dim}]
    doc["extra_meta"] = {"checkpoint": "zero_prior"}
    out_path.write_text(json.dumps(doc), encoding="utf-8")
    return out_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--seeds", default=None, help="Comma-separated seed list for multi-seed evaluation.")
    parser.add_argument(
        "--checkpoints",
        default=None,
        help="Comma-separated checkpoint names (default: best_cte,final with --seeds; best,best_cte,final otherwise).",
    )
    parser.add_argument("--run-prefix", default="v9r5_horizon")
    parser.add_argument("--out-name", default=None)
    parser.add_argument("--workers", type=int, default=16)
    parser.add_argument("--include-prior", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--out-dir", type=Path, default=WORKDIR_D / "d1_pilot")
    args = parser.parse_args()

    snapshots: dict[str, Path] = {}
    multiseed_spec: tuple[list[int], list[str]] | None = None
    if args.seeds:
        seeds = [int(x.strip()) for x in args.seeds.split(",") if x.strip()]
        checkpoints = [x.strip() for x in (args.checkpoints or "best_cte,final").split(",") if x.strip()]
        if not seeds or not checkpoints:
            raise ValueError("--seeds and --checkpoints must both be non-empty")
        for seed in seeds:
            model_dir = WORKDIR_D / "rl_models" / f"{args.run_prefix}_s{seed}"
            for ckpt in checkpoints:
                p = model_dir / ckpt / "horizon_policy.json"
                if not p.is_file():
                    raise FileNotFoundError(f"Missing required multi-seed snapshot: {p}")
                snapshots[f"s{seed}_{ckpt}"] = p
        multiseed_spec = (seeds, checkpoints)
        out_name = args.out_name or f"multiseed_{args.run_prefix}_calibration_summary"
        title = f"{args.run_prefix} Multi-Seed Calibration Evaluation (`seeds={seeds}`, `N = 108` cases)"
    else:
        model_dir = WORKDIR_D / "rl_models" / f"{args.run_prefix}_s{args.seed}"
        ckpts = [x.strip() for x in args.checkpoints.split(",") if x.strip()] if args.checkpoints else ["best", "best_cte", "final"]
        for ckpt in ckpts:
            p = model_dir / ckpt / "horizon_policy.json"
            if p.is_file():
                snapshots[f"s{args.seed}_{ckpt}"] = p
        if not snapshots:
            raise FileNotFoundError(f"No horizon_policy.json found under {model_dir}")
        out_name = args.out_name or f"pilot_{args.run_prefix}_s{args.seed}_calibration_summary"
        title = f"{args.run_prefix} Calibration Evaluation (`seed={args.seed}`, `N = 108` cases)"

    first_snap = next(iter(snapshots.values()))
    first_mode = HorizonPolicySnapshot.from_json(first_snap).mode
    include_prior = (first_mode == "d12sk_residual_4d") if args.include_prior is None else bool(args.include_prior)
    prior_label = "D12_sk" if first_mode == "d12sk_residual_4d" else "D12_zero"
    with tempfile.TemporaryDirectory() as td:
        eval_snaps = dict(snapshots)
        if include_prior:
            prior_path = _write_zero_prior_snapshot(Path(td) / "zero_prior.json", first_snap)
            eval_snaps = {prior_label: prior_path, **eval_snaps}
        doc = evaluate_snapshots(
            eval_snaps,
            workers=args.workers,
            out_dir=args.out_dir,
            out_name=out_name,
            title=title,
            multiseed_spec=multiseed_spec,
        )
    for name, item in doc["candidates"].items():
        print(f"{name}: cte={item['pooled'][CTE]*1000:.3f}mm prog={item['pooled'][PROGRESS]:.2f}m fails={item['pooled']['solver_failures']}")
    if "multiseed_summary" in doc:
        for ckpt, stats in doc["multiseed_summary"].items():
            print(
                f"MULTISEED[{ckpt}]: mean={stats['cte_mean_mm']:.3f}+/-{stats['cte_std_mm']:.3f}mm "
                f"median=s{stats['median_seed']}({stats['cte_median_mm']:.3f}mm) "
                f"dD12={stats['delta_vs_d12_mean_mm']:+.3f}mm fails={stats['total_solver_failures']} "
                f"beat_D12={stats['seeds_beating_d12']}/{stats['n_seeds']}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
