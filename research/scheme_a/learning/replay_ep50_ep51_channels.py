#!/usr/bin/env python3
"""Replay held-out left and right turns with paired v9 channel ablations."""
from __future__ import annotations

import argparse
from contextlib import nullcontext
import csv
from dataclasses import replace
from io import StringIO
from itertools import product
import json
import math
import os
from pathlib import Path
from unittest.mock import patch


WORKTREE = Path(__file__).resolve().parents[3]
DEFAULT_LIB = WORKTREE / "install/scheme_a/usv_acados/lib/libusv_acados_backend.so"
EPISODES = {
    "ep_50_test_heldout_combination_left_turn": 3010,
    "ep_51_test_heldout_combination_right_turn": 3020,
}
PROFILE = "manifest"
REGIMES = ("R0_clean", "R4_combined_nominal", "R5_combined_harsh")
VARIANTS = {
    "D12": (0, 0, 0, 0),
    "v9_full": (1, 1, 1, 1),
    "without_learned_heading": (0, 1, 1, 1),
    "without_normal_offset": (1, 0, 1, 1),
    "without_yaw_rate_offset": (1, 1, 0, 1),
    "without_learned_lead": (1, 1, 1, 0),
}
SEALED_ATOL = 1e-8


def summarize_turns(rows: list[dict], rmse_field: str) -> dict:
    left, right = EPISODES
    rmse = {(row["episode_name"], row["regime"], row["variant"]): row[rmse_field] for row in rows}
    comparisons = []
    for regime, variant in product(REGIMES, VARIANTS):
        if variant == "D12":
            continue
        baseline = "D12" if variant == "v9_full" else "v9_full"
        differences = []
        for episode in (left, right):
            trial = rmse[episode, regime, variant]
            reference = rmse[episode, regime, baseline]
            differences.append(None if trial is None or reference is None else 1000.0 * (trial - reference))
        left_delta, right_delta = differences
        same_direction = None
        if left_delta is not None and right_delta is not None:
            same_direction = (left_delta < 0, left_delta > 0) == (right_delta < 0, right_delta > 0)
        comparisons.append({
            "regime": regime,
            "variant": variant,
            "baseline": baseline,
            "left_rmse_delta_mm": left_delta,
            "right_rmse_delta_mm": right_delta,
            "same_direction": same_direction,
        })
    return {
        "left_episode": left,
        "right_episode": right,
        "same_direction_count": sum(row["same_direction"] is True for row in comparisons),
        "comparable_count": sum(row["same_direction"] is not None for row in comparisons),
        "description": "RMSE effects are compared using each turn's recorded seed and manifest plant.",
        "comparisons": comparisons,
    }


def main() -> None:
    from eval_v9_post_audit_ab import DEFAULT_OUT, _add_yaw_rate_arguments, _load_benchmark, _yaw_rate_config

    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
    os.environ.setdefault("OMP_NUM_THREADS", "1")
    archive_root = Path(
        "/home/trevor/MPC/03_方案A_研发全周期产物库/08_后续研发与新批次产物"
    )
    v9_archive = archive_root / "scheme_A_oe_paper_v9_horizon_ppo_work"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out-dir", type=Path, default=os.environ.get("OUT_DIR") or DEFAULT_OUT,
    )
    parser.add_argument(
        "--snapshot", type=Path,
        default=v9_archive / "rl_models/v9r5_horizon_s42/best_cte/horizon_policy.json",
    )
    parser.add_argument(
        "--archive-jsonl", type=Path, default=v9_archive / "d2_eval/progress_d2_suite_ab.jsonl",
    )
    parser.add_argument("--lib-path", default=os.environ.get("USV_ACADOS_LIB") or str(DEFAULT_LIB))
    parser.add_argument("--skip-sealed-assert", action="store_true")
    _add_yaw_rate_arguments(parser)
    args = parser.parse_args()
    yaw_rate_config = _yaw_rate_config(args, parser)
    if args.yaw_rate_mode != "legacy" and not args.skip_sealed_assert:
        parser.error("non-legacy yaw-rate modes require --skip-sealed-assert")

    lib_path_realpath = os.path.realpath(args.lib_path)
    lib_path = Path(lib_path_realpath)
    if not lib_path.is_file():
        raise FileNotFoundError(lib_path)
    if lib_path.parent != DEFAULT_LIB.parent or not (
        lib_path.name == DEFAULT_LIB.name or lib_path.name.startswith(DEFAULT_LIB.name + ".")
    ):
        raise ValueError(f"Expected the worktree's installed acados backend, got {lib_path}")
    os.environ["USV_ACADOS_LIB"] = lib_path_realpath

    benchmark = _load_benchmark()
    import eval_robustness_ablation as robustness
    import fusion_controller
    import fusion_solver
    from audit_v9_scorecard import (
        D12, DURATION_FIELDS, ENERGY, PEAK, PROGRESS, RMSE, TV, V9_S42,
        case_key, prepare_output_dir, read_suite_rows, write_artifact,
    )
    from calibrate_phase_b import _normalized_energy, hydro_params
    from closed_loop_metrics import path_polyline_metrics, sha256_file

    if fusion_solver.DEFAULT_LIB_PATH != lib_path_realpath:
        raise AssertionError(f"Solver default {fusion_solver.DEFAULT_LIB_PATH} differs from {lib_path_realpath}")
    for module in (benchmark, robustness, fusion_controller, fusion_solver):
        if Path(module.__file__).resolve().parent != Path(__file__).resolve().parent:
            raise RuntimeError(f"Expected the local {module.__name__}, got {module.__file__}")
    if args.out_dir.resolve().is_relative_to(robustness.WORKTREE.resolve()):
        raise ValueError(f"Output directory is inside the original worktree: {args.out_dir}")
    out = prepare_output_dir(args.out_dir)
    lib_sha256 = sha256_file(lib_path)
    snapshot_path = args.snapshot.resolve(strict=True)
    snapshot_sha256 = sha256_file(snapshot_path)
    if snapshot_sha256 != benchmark.EXPECTED_S42_BEST_CTE_SHA256:
        raise AssertionError(f"Unexpected sealed snapshot SHA-256: {snapshot_sha256}")

    # Pass the local Energy v2 contract explicitly to avoid the legacy WORKTREE default.
    contract = WORKTREE / "research/scheme_a/src/usv_research_safety_cpp/model" / benchmark.E2_V2.name
    hydro = hydro_params(robustness._read_json(contract))
    episodes = {ep["episode_name"]: ep for ep in benchmark.heldout_base_episodes()}
    for name, seed in EPISODES.items():
        if int(episodes[name]["seed"]) != seed or int(episodes[name]["seed_offset"]) != 0:
            raise AssertionError(f"Unexpected manifest seed for {name}: {episodes[name]['seed']}")

    sealed_arms = {"D12": D12, "v9_full": V9_S42}
    sealed_rows = {}
    if not args.skip_sealed_assert:
        requested_keys = {
            (arm, (PROFILE, regime, name, 0, seed))
            for arm, regime, (name, seed) in product(sealed_arms.values(), REGIMES, EPISODES.items())
        }
        for row in read_suite_rows(args.archive_jsonl):
            key = row["arm"], case_key(row)
            if key in requested_keys:
                if key in sealed_rows:
                    raise ValueError(f"Duplicate sealed replay case: {key}")
                sealed_rows[key] = row
        if missing := requested_keys - sealed_rows.keys():
            raise ValueError(f"Missing sealed replay cases: {sorted(missing)}")

    compared_metrics = (RMSE, PEAK, PROGRESS)
    max_abs_differences = dict.fromkeys(compared_metrics, 0.0)
    compared_runs = 0
    rows = []
    predict_raw_action = benchmark.HorizonPolicySnapshot.predict_raw_action
    for name in EPISODES:
        episode = episodes[name]
        reference = robustness._reference(episode, benchmark.TICKS)
        for regime, (variant, mask) in product(REGIMES, VARIANTS.items()):
            snapshot, policy, _ = benchmark._make_horizon_policy_fn(
                str(snapshot_path), *reference, zero_residual=variant == "D12",
            )
            if snapshot.action_dim != len(mask):
                raise ValueError(f"Expected {len(mask)} action channels, found {snapshot.action_dim}")

            def predict_masked_action(snapshot, observation):
                return predict_raw_action(snapshot, observation) * mask

            # Mask the learned action before the existing analytic/residual mapping.
            override = (
                nullcontext() if variant in sealed_arms
                else patch.object(type(snapshot), "predict_raw_action", predict_masked_action)
            )
            with override:
                row = robustness.run_robustness_episode(
                    episode, "gp_dob_nmpc", regime, ticks=benchmark.TICKS, plant_profile=PROFILE,
                    contract_path=contract, arm_override=benchmark.BASE_C02_ARM, reference=reference,
                    horizon_policy=policy,
                    horizon_config=replace(snapshot.horizon_config(), **yaw_rate_config),
                    keep_trajectory=True,
                )
            ticks = int(row["ticks_executed"])
            failures = int(row["solver_failures"])
            all_finite = bool(row["all_finite"])
            if not args.skip_sealed_assert and (failures or not all_finite or ticks != benchmark.TICKS):
                raise AssertionError(
                    f"{name} / {regime} / {variant}: ticks={ticks}, failures={failures}, "
                    f"all_finite={all_finite}, first error={row['first_solver_error']}"
                )
            if not args.skip_sealed_assert and variant in sealed_arms:
                key = PROFILE, regime, name, int(episode["seed_offset"]), int(episode["seed"])
                sealed = sealed_rows[sealed_arms[variant], key]
                for field in compared_metrics:
                    actual, expected = float(row[field]), float(sealed[field])
                    if not math.isclose(actual, expected, rel_tol=0.0, abs_tol=SEALED_ATOL):
                        raise AssertionError(
                            f"{variant} {key} {field}: replay={actual:.17g}, sealed={expected:.17g}"
                        )
                    max_abs_differences[field] = max(max_abs_differences[field], abs(actual - expected))
                compared_runs += 1

            geometry = path_polyline_metrics(row["states_end"], reference[0], reference[1][:, :3])
            rows.append({
                "episode_name": name, "seed": int(episode["seed"]), "profile": PROFILE,
                "regime": regime, "variant": variant, "ticks": ticks, "solver_failures": failures,
                "all_finite": all_finite, RMSE: row[RMSE], PEAK: row[PEAK],
                **{field: geometry[field] for field in DURATION_FIELDS},
                PROGRESS: row[PROGRESS], ENERGY: _normalized_energy(row, **hydro), TV: row[TV],
            })
        print(f"{name}: completed {len(REGIMES) * len(VARIANTS)} replays", flush=True)

    total_failures = sum(row["solver_failures"] for row in rows)
    finite_count = sum(row["all_finite"] for row in rows)
    meta = {
        "lib_path_input": args.lib_path,
        "lib_path_realpath": lib_path_realpath,
        "lib_sha256": lib_sha256,
        "snapshot_path": str(snapshot_path),
        "snapshot_sha256": snapshot_sha256,
        "archive_jsonl": str(args.archive_jsonl.resolve()),
        "sealed_assert_passed": not args.skip_sealed_assert,
        "sealed_comparisons": compared_runs,
        "sealed_atol": SEALED_ATOL,
        "sealed_max_abs_differences_m": max_abs_differences if compared_runs else None,
        "total_runs": len(rows),
        "total_solver_failures": total_failures,
        "all_finite_count": finite_count,
        "profile": PROFILE,
        **yaw_rate_config,
        "variant_masks": VARIANTS,
        "left_right_symmetry": summarize_turns(rows, RMSE),
    }
    csv_data = StringIO(newline="")
    writer = csv.DictWriter(csv_data, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    csv_path = out / "ep50_ep51_ablation.csv"
    write_artifact(csv_path, csv_data.getvalue())
    write_artifact(out / "ep50_ep51_meta.json", json.dumps(meta, indent=2, allow_nan=False) + "\n")
    print(f"{len(rows)} runs, {finite_count} all finite, {total_failures} solver failures")
    print(f"{compared_runs} runs matched sealed metrics at atol={SEALED_ATOL:g}")
    print(csv_path)


if __name__ == "__main__":
    main()
