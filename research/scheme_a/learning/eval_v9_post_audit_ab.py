#!/usr/bin/env python3
"""Evaluate paired final_test arms with the local acados backend and Energy v2 contract."""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from functools import partial
from importlib import import_module
from itertools import product
import json
import math
import multiprocessing
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch


LEARNING = Path(__file__).resolve().parent
WORKTREE = LEARNING.parents[2]
CONTRACT = WORKTREE / (
    "research/scheme_a/src/usv_research_safety_cpp/model/contract_controlled_sim_energy_v2.json"
)
DEFAULT_LIB = WORKTREE / "install/scheme_a/usv_acados/lib/libusv_acados_backend.so"
DEFAULT_OUT = Path(
    "/home/trevor/MPC/03_方案A_研发全周期产物库/08_后续研发与新批次产物/"
    "scheme_A_v9_post_audit_work/wo_02b_yaw_rate_consistency"
)
DEFAULT_ARMS = "adaptive_gp_dob_nmpc,d12_analytic,v9_s42_best_cte"


def _load_benchmark():
    # The benchmark's legacy diagnosis helper adds the original runner's scripts directory.
    # Load the local runner first so it resolves the controller from this worktree.
    scripts = str(CONTRACT.parent.parent / "scripts")
    sys.path.insert(0, scripts)
    try:
        import_module("run_scheme_a_closed_loop")
    finally:
        sys.path.remove(scripts)
    return import_module("eval_horizon_ppo_v9_benchmark")


def _add_yaw_rate_arguments(parser: argparse.ArgumentParser) -> None:
    from fusion_controller import YAW_RATE_CONSISTENCY_MODES

    parser.add_argument("--yaw-rate-mode", choices=YAW_RATE_CONSISTENCY_MODES, default="legacy")
    parser.add_argument("--max-yaw-rate-inconsistency", type=float, default=0.05)


def _yaw_rate_config(args: argparse.Namespace, parser: argparse.ArgumentParser) -> dict:
    from fusion_controller import HorizonShapingConfig

    overrides = {
        "yaw_rate_consistency_mode": args.yaw_rate_mode,
        "max_yaw_rate_inconsistency_radps": args.max_yaw_rate_inconsistency,
    }
    try:
        HorizonShapingConfig(**overrides)
    except ValueError as exc:
        parser.error(str(exc))
    return overrides


def _run_case(task, hydro: dict, *, yaw_rate_config: dict | None = None) -> dict:
    benchmark = _load_benchmark()
    import audit_v9_scorecard as scorecard
    import eval_robustness_ablation as robustness
    from calibrate_phase_b import NORM_ENERGY_KEY, _normalized_energy
    from closed_loop_metrics import path_polyline_metrics

    ep = task.episode
    reference = robustness._reference(ep, benchmark.TICKS)
    options = {}
    if task.snapshot_path:
        snapshot, policy, _ = benchmark._make_horizon_policy_fn(
            task.snapshot_path, *reference, zero_residual=task.zero_residual,
        )
        options.update(
            horizon_policy=policy,
            horizon_config=replace(snapshot.horizon_config(), **(yaw_rate_config or {})),
        )
        arm = benchmark.BASE_C02_ARM
    elif task.arm == scorecard.C02:
        arm = benchmark.BASE_C02_ARM
    elif task.onnx_path:
        arm = benchmark.v8_bench.Checkpoint(404, "s4_dr", Path(task.onnx_path)).arm(0.01)
    else:
        arm = robustness.ARMS[task.arm]
    row = robustness.run_robustness_episode(
        ep, task.arm, task.regime, ticks=benchmark.TICKS, plant_profile=task.profile,
        contract_path=CONTRACT, arm_override=arm, reference=reference, keep_trajectory=True,
        **options,
    )
    geom = path_polyline_metrics(row["states_end"], reference[0], reference[1][:, :3], dt_s=benchmark.DT)
    row.pop("states_end")
    row.pop("u_exec")
    row.pop("gp_trust_beta_trace", None)
    return {
        **{key: benchmark._finite_or_none(value) if isinstance(value, float) else value
           for key, value in row.items()},
        "split": ep["split"],
        "subgroup": ep["subgroup"],
        "profile": task.profile,
        "success": row["success"] and row["ticks_executed"] == benchmark.TICKS,
        NORM_ENERGY_KEY: _normalized_energy(row, **hydro),
        **{field: benchmark._finite_or_none(geom[field]) for field in scorecard.DURATION_FIELDS},
    }


def _run_local_c02_replay(ep: dict, profile: str, regime: str, hydro: dict) -> dict:
    benchmark = _load_benchmark()
    import audit_v9_scorecard as scorecard

    row = _run_case(benchmark.SuiteABTask(ep, profile, regime, scorecard.C02), hydro)
    fields = (scorecard.RMSE, scorecard.PROGRESS, scorecard.ENERGY)
    metrics = {field: row[field] for field in fields}
    if any(value is None or not math.isfinite(value) for value in metrics.values()):
        raise ValueError(f"Non-finite c02 replay metrics for {ep['episode_name']} / {profile} / {regime}")
    return {"key": (profile, regime, ep["episode_name"], ep["seed_offset"]), **metrics}


def _record_key(row: dict) -> tuple:
    return (row["arm"], row["profile"], row["regime"], row["episode_name"], int(row["seed_offset"]))


def _write_scorecard(out: Path, progress: Path, rows: list[dict], arms: list[str]) -> None:
    import audit_v9_scorecard as scorecard

    complete = all(arm in arms for arm in scorecard.REQUIRED_ARMS)
    if complete:
        subprocess.run([
            sys.executable, str(LEARNING / "audit_v9_scorecard.py"), "--ab-jsonl", str(progress),
            "--c02-jsonl", str(progress), "--out-dir", str(out),
        ], check=True)
        doc = json.loads((out / "sealed_scorecard.json").read_text(encoding="utf-8"))
    else:
        doc = {
            "ab_jsonl": str(progress),
            "c02_source_jsonl": str(progress) if scorecard.C02 in arms else "n/a",
            "bootstrap": {
                "cluster_field": "episode_name", "n_boot": scorecard.N_BOOT, "seed": scorecard.BOOTSTRAP_SEED,
            },
            "peak_percentile_method": "linear",
            "arms": {},
            "paired_comparisons": {},
        }

    by_arm = {arm: {} for arm in arms}
    for row in rows:
        by_arm[row["arm"]][scorecard.case_key(row)] = row
    d12 = by_arm.get(scorecard.D12)
    d12_energy = (float(scorecard.metric_values(list(d12.values()), scorecard.ENERGY).mean())
                  if d12 else math.nan)
    for arm in arms:
        if arm not in doc["arms"]:
            doc["arms"][arm] = scorecard.summarize_arm(list(by_arm[arm].values()), d12_energy)
    for first, second in scorecard.COMPARISONS:
        comparison = f"{first} - {second}"
        if first in by_arm and second in by_arm and comparison not in doc["paired_comparisons"]:
            doc["paired_comparisons"][comparison] = scorecard.paired_comparison(by_arm[first], by_arm[second])

    markdown = scorecard.render_markdown(doc).replace(
        "# WO-0 sealed Suite A/B scorecard", "# Post-audit Suite A/B scorecard", 1,
    )
    if not d12:
        markdown = markdown.replace(" +nan%", " n/a")
        for summary in doc["arms"].values():
            summary["energy_change_vs_d12_pct"] = None
    scorecard.write_artifact(out / "scorecard.json", json.dumps(doc, indent=2, allow_nan=False) + "\n")
    scorecard.write_artifact(out / "scorecard.md", markdown)
    if complete:
        (out / "sealed_scorecard.json").unlink()
        (out / "sealed_scorecard.md").unlink()
    print(out / "scorecard.md", flush=True)


def main(argv: list[str] | None = None) -> int:
    # The pool provides case-level parallelism.
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
    os.environ.setdefault("OMP_NUM_THREADS", "1")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path, default=os.environ.get("OUT_DIR") or DEFAULT_OUT)
    parser.add_argument("--arms", default=DEFAULT_ARMS)
    parser.add_argument("--workers", type=int, default=16)
    parser.add_argument("--lib-path", default=os.environ.get("USV_ACADOS_LIB") or str(DEFAULT_LIB))
    parser.add_argument("--skip-c02-equivalence", action="store_true")
    _add_yaw_rate_arguments(parser)
    args = parser.parse_args(argv)
    if args.workers < 1:
        parser.error("--workers must be positive")
    yaw_rate_config = _yaw_rate_config(args, parser)

    lib_path = os.path.realpath(args.lib_path)
    os.environ["USV_ACADOS_LIB"] = lib_path

    benchmark = _load_benchmark()
    import audit_v9_scorecard as scorecard
    from calibrate_phase_b import hydro_params
    from closed_loop_metrics import sha256_file
    import eval_robustness_ablation as robustness
    import fusion_controller
    import fusion_solver

    if fusion_solver.DEFAULT_LIB_PATH != lib_path:
        raise RuntimeError(f"Solver default {fusion_solver.DEFAULT_LIB_PATH} differs from {lib_path}")
    for module in (benchmark, robustness, fusion_controller, fusion_solver):
        if Path(module.__file__).resolve().parent != LEARNING:
            raise RuntimeError(f"Expected the local {module.__name__}, got {module.__file__}")
    arms = [arm.strip() for arm in args.arms.split(",")]
    if len(set(arms)) != len(arms) or set(arms) - set(benchmark.ALL_ARMS):
        parser.error(f"--arms must contain unique names from {', '.join(benchmark.ALL_ARMS)}")
    if args.out_dir.resolve().is_relative_to(robustness.WORKTREE.resolve()):
        raise ValueError(f"Output directory is inside the original worktree: {args.out_dir}")
    out = scorecard.prepare_output_dir(args.out_dir)

    snapshots = {}
    for seed in benchmark.SEEDS:
        arm = f"v9_s{seed}_best_cte"
        if seed == 42 or arm in arms:
            path = benchmark.WORKDIR_D / "rl_models" / f"v9r5_horizon_s{seed}/best_cte/horizon_policy.json"
            path = path.resolve(strict=True)
            snapshots[arm] = {"path": str(path), "sha256": sha256_file(path)}
    locked = snapshots[benchmark.PRIMARY_ARM]
    if locked["sha256"] != benchmark.EXPECTED_S42_BEST_CTE_SHA256:
        raise ValueError(f"Unexpected locked s42 snapshot SHA-256: {locked['sha256']}")
    v8_arm = "gp_dob_ppo_v8_smooth"
    onnx = {}
    if v8_arm in arms:
        v8, _ = benchmark.v8_bench.load_locked_inputs(benchmark.V8_SELECTION)
        onnx = v8["policies"]["404"]["onnx"]

    provenance = {
        "lib_path_input": args.lib_path,
        "lib_path_realpath": lib_path,
        "lib_sha256": sha256_file(Path(lib_path)),
        "snapshot_path": locked["path"],
        "snapshot_sha256": locked["sha256"],
        "contract_path": str(CONTRACT),
        "contract_sha256": sha256_file(CONTRACT),
        "split_sha256": sha256_file(robustness.SPLIT_MANIFEST),
        "gp_sha256": sha256_file(robustness.GP_POOLED),
        "snapshots": snapshots,
        "v8_onnx": onnx or None,
        "arms": arms,
        **yaw_rate_config,
    }
    if (provenance["split_sha256"] != benchmark.EXPECTED_SPLIT_SHA256 or
            provenance["gp_sha256"] != benchmark.EXPECTED_GP_SHA256):
        raise ValueError("The locked split manifest or GP snapshot differs from the benchmark")
    check = {"skipped": args.skip_c02_equivalence}
    meta = {**provenance, "workers": args.workers, "c02_equivalence_check": check}
    meta_path = out / "run_meta.json"
    scorecard.write_artifact(meta_path, json.dumps(meta, indent=2, allow_nan=False) + "\n")
    hydro = hydro_params(robustness._read_json(CONTRACT))
    episodes = benchmark.expand_seed_episodes(benchmark.heldout_base_episodes())
    if not args.skip_c02_equivalence:
        try:
            # Use the existing gate with a worker that reads the local contract under spawn.
            with patch.object(benchmark, "_run_c02_replay_case", _run_local_c02_replay):
                result = benchmark.check_c02_replay_equivalence(
                    benchmark.load_sealed_option_b_ab(), hydro, episodes, workers=args.workers,
                )
            if not (result["max_cte_diff_m"] <= 1e-9 and result["max_prog_diff_m"] <= 1e-9):
                raise RuntimeError(f"c02 equivalence outside the tolerance: {result}")
            check.update(result)
            print(f"c02 replay equivalence passed: {json.dumps(result)}", flush=True)
        except Exception as exc:
            check.update(passed=False, error=str(exc))
            raise
        finally:
            scorecard.write_artifact(meta_path, json.dumps(meta, indent=2, allow_nan=False) + "\n")

    tasks = [
        benchmark.SuiteABTask(
            ep, profile, regime, arm,
            snapshot_path=(locked if arm == scorecard.D12 else snapshots.get(arm, {})).get("path"),
            onnx_path=onnx.get("path") if arm == v8_arm else None,
            zero_residual=arm == scorecard.D12,
        )
        for ep, profile, regime, arm in product(episodes, benchmark.PROFILES, benchmark.REGIMES, arms)
    ]
    if len(tasks) != scorecard.EXPECTED_CASES * len(arms):
        raise ValueError(f"Unexpected number of paired tasks: {len(tasks)}")
    signature = {**provenance, "sources": {
        name: sha256_file(LEARNING / name)
        for name in (
            Path(__file__).name, "fusion_controller.py", "fusion_solver.py",
            "eval_horizon_ppo_v9_benchmark.py", "eval_robustness_ablation.py", "closed_loop_metrics.py",
        )
    }}
    with ProcessPoolExecutor(
        max_workers=min(args.workers, len(tasks)), mp_context=multiprocessing.get_context("spawn"),
        initializer=_load_benchmark,
    ) as pool:
        rows = benchmark._run_resumable(
            pool, out / "progress_ab_checkpoint.jsonl", tasks,
            partial(_run_case, yaw_rate_config=yaw_rate_config), _record_key, signature, hydro,
        )
    progress = out / "progress_ab.jsonl"
    scorecard.write_artifact(progress, "".join(json.dumps(row, allow_nan=False) + "\n" for row in rows))
    if any(row[field] is None for row in rows for field in scorecard.DURATION_FIELDS):
        raise ValueError(f"Non-finite corridor exceedance in {progress}")
    _write_scorecard(out, progress, rows, arms)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
