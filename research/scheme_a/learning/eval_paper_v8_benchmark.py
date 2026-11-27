#!/usr/bin/env python3
"""Evaluate the locked WP-C2c PPO v8 policies on the WP-C3a simulation benchmark."""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
import csv
from dataclasses import asdict, replace
import fcntl
import inspect
from io import StringIO
from itertools import product
import json
import math
import multiprocessing
import os
from pathlib import Path
from statistics import mean, stdev
from typing import BinaryIO, NamedTuple

# Set these before loading NumPy and propagate them to spawned workers.
for _thread_var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
                    "BLIS_NUM_THREADS", "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS"):
    os.environ[_thread_var] = "1"

import numpy as np

from calibrate_phase_b import (
    E2_V2, NORM_ENERGY_KEY, PARETO_FIELDS, PARETO_SCHEMA, _normalized_energy,
    hydro_params, pareto_leads,
)
from calibrate_phase_c_v8 import (
    CONTRACT_SHA256, POOLED, SEED_OFFSETS, SEEDS, Checkpoint, _append_progress, _signature,
    _write, case_key, matched_cases,
)
import eval_robustness_ablation as robustness

WORKDIR_ROOT = Path("/home/trevor/MPC/03_方案A_研发全周期产物库/08_后续研发与新批次产物/"
                    "scheme_A_oe_paper_v8_work")
WORKDIR_PHASE_C = WORKDIR_ROOT / "phase_c_ppo_v8"
OUT_DIR = WORKDIR_PHASE_C / "gate3_final"
BASELINE = "gp_dob_nmpc"
NO_GATE = "gp_dob_ppo_v8_nogate"
SMOOTH = "gp_dob_ppo_v8_smooth"
ENSEMBLE = "five_seed_ensemble"
PRIMARY_SEED = 404
AUTHORITY = 0.01
GATE_MODE = "smooth_c1"
CHECKPOINT = "s4_dr"
BASE_ARMS = ("tuned_los_pid", "nominal_nmpc", "dob_nmpc", "gp_z2_only", BASELINE)
CORE_ARMS = (*BASE_ARMS, NO_GATE, SMOOTH)
B_ARMS = (*BASE_ARMS, SMOOTH)
B_REGIMES = ("R0_clean", "R4_combined_nominal", "R5_combined_harsh")
B_PROFILES = ("nominal", "negative_combination")
SUBGROUPS = {
    "single_plant": ("mass_plus_10pct", "surge_damping_plus_15pct", "yaw_damping_plus_15pct"),
    "heldout_combination": ("heldout_combination",),
}
CTE = "cross_track_rmse_m"
ENERGY = "energy_per_meter"
TV = "tv_per_step"
PAIRED_FIELDS = (
    (CTE, "CTE (mm)", 1000), (ENERGY, "E/m", 1),
    (NORM_ENERGY_KEY, "E/m norm", 1), (TV, "TV/step (N)", 1),
)


def seed_arm(seed: int) -> str:
    return SMOOTH if seed == PRIMARY_SEED else f"{SMOOTH}_s{seed}"


def _checked_artifact(expected: dict, path: Path) -> dict:
    actual = robustness._artifact(path)
    if path.resolve() != Path(expected["path"]).resolve() or actual["sha256"] != expected["sha256"]:
        raise ValueError(f"Artifact does not match the calibration lock: {path}")
    return actual


def load_locked_inputs(selection_path: Path) -> tuple[dict, dict]:
    contract = robustness._artifact(E2_V2)
    if contract["sha256"] != CONTRACT_SHA256:
        raise ValueError("WP-C3a requires the frozen Energy v2 contract")
    selection = robustness._read_json(selection_path)
    primary = selection["primary"]
    required = {"seed": PRIMARY_SEED, "checkpoint": CHECKPOINT,
                "lambda_pi": AUTHORITY, "gate_mode": GATE_MODE}
    if primary is None or any(primary.get(key) != value for key, value in required.items()):
        raise ValueError(f"WP-C3a requires the locked primary {required}")
    metadata = selection["metadata"]
    if metadata["split"] != "calibration" or metadata["contract"]["sha256"] != CONTRACT_SHA256:
        raise ValueError("The WP-C2c selection must come from Energy v2 calibration")
    artifacts = {
        "selection": robustness._artifact(selection_path), "contract": contract,
        "gp_snapshot": _checked_artifact(metadata["gp_snapshot"], robustness.GP_POOLED),
        "native_solver": _checked_artifact(metadata["native_solver"], Path(robustness.DEFAULT_LIB_PATH)),
        "policies": {},
    }
    for seed in SEEDS:
        if selection["selected_checkpoints"][str(seed)] != CHECKPOINT:
            raise ValueError(f"Seed {seed} must use the locked {CHECKPOINT} checkpoint")
        policy = metadata["policies"][str(seed)][CHECKPOINT]
        if seed == PRIMARY_SEED and any(primary[key] != policy[key] for key in ("onnx", "manifest")):
            raise ValueError("The primary export disagrees with the seed checkpoint lock")
        onnx = Path(policy["onnx"]["path"])
        artifacts["policies"][str(seed)] = {
            "onnx": _checked_artifact(policy["onnx"], onnx),
            "manifest": _checked_artifact(policy["manifest"], onnx.with_suffix(".manifest.json")),
        }
    return artifacts, hydro_params(robustness._read_json(E2_V2))


def build_arms(policy_paths: dict[int, Path]) -> tuple[dict[str, robustness.Arm], dict[str, robustness.Arm]]:
    if policy_paths.keys() != set(SEEDS):
        raise ValueError("WP-C3a requires the five locked policies")
    core = {name: robustness.ARMS[name] for name in BASE_ARMS}
    core["gp_z2_only"] = replace(core["gp_z2_only"], label="GP-NMPC")
    primary = Checkpoint(PRIMARY_SEED, CHECKPOINT, policy_paths[PRIMARY_SEED])
    core[NO_GATE] = replace(primary.arm(AUTHORITY, smooth_gate=False), label="GP + DOB + PPO v8 (no-gate)")
    core[SMOOTH] = replace(primary.arm(AUTHORITY), label="GP + DOB + PPO v8 (smooth-gate)")
    extra = {
        seed_arm(seed): Checkpoint(seed, CHECKPOINT, policy_paths[seed]).arm(AUTHORITY)
        for seed in SEEDS if seed != PRIMARY_SEED
    }
    return core, extra


def heldout_episodes() -> list[dict]:
    rows = sorted((row for row in robustness._read_json(robustness.SPLIT_MANIFEST)["episodes"]
                   if row["split"] == "final_test"), key=lambda row: row["episode_name"])
    if len(rows) != 12 or len({row["episode_name"] for row in rows}) != 12:
        raise ValueError("WP-C3a requires 12 distinct final_test episodes")
    counts = [sum(row["profile"] in profiles for row in rows) for profiles in SUBGROUPS.values()]
    if counts != [6, 6]:
        raise ValueError("WP-C3a requires six episodes in each plant-complexity subgroup")
    return [{**row, "seed": int(row["seed"]) + 10000 * offset, "seed_offset": offset}
            for offset, row in product(SEED_OFFSETS, rows)]


class Task(NamedTuple):
    episode: dict
    arm: str
    regime: str
    ticks: int
    profile: str
    config: robustness.Arm


def build_tasks(episodes: list[dict], core: dict, extra: dict) -> dict[str, list[Task]]:
    arms_a = core | extra
    return {
        "a": [Task(ep, arm, regime, robustness.DEFAULT_TICKS, "manifest", arms_a[arm])
              for regime, arm, ep in product(robustness.REGIMES, arms_a, episodes)],
        "b": [Task(ep, arm, regime, robustness.DEFAULT_TICKS, profile, core[arm])
              for profile, regime, arm, ep in product(B_PROFILES, B_REGIMES, B_ARMS, episodes)],
    }


def _task_key(task: Task) -> tuple:
    return (task.profile, task.arm, task.regime, task.episode["episode_name"], task.episode["seed_offset"])


def _record_key(row: dict) -> tuple:
    return row["plant_profile_mode"], row["arm"], *case_key(row)


def _finite(value) -> bool:
    return value is not None and math.isfinite(value)


def episode_record(task: Task, hydro: dict) -> dict:
    row = robustness._run_task(task, contract_path=E2_V2)
    for key in robustness.METRICS:
        if not _finite(row[key]):
            row[key] = None
    row[NORM_ENERGY_KEY] = _normalized_energy(row, **hydro)
    if not _finite(row[NORM_ENERGY_KEY]):
        row[NORM_ENERGY_KEY] = None
    row["plant_profile_mode"] = task.profile
    return row


_EPISODE_RECORD_SOURCE = inspect.getsource(episode_record)


def _load_progress(progress: BinaryIO, signature: str, tasks: dict[tuple, Task]) -> dict[tuple, dict]:
    progress.seek(0)
    header = progress.readline()
    if not header.endswith(b"\n"):
        progress.truncate(0)
        _append_progress(progress, {"signature": signature})
        return {}
    if json.loads(header) != {"signature": signature}:
        raise ValueError("Benchmark inputs changed since this progress log was created")
    saved = {}
    end = len(header)
    for line in progress:
        if not line.endswith(b"\n"):
            progress.truncate(end)
            progress.flush()
            os.fsync(progress.fileno())
            break
        row = json.loads(line)
        key = _record_key(row)
        if key in saved or key not in tasks or row["seed"] != tasks[key].episode["seed"]:
            raise ValueError(f"Unexpected or duplicate progress record {key}")
        if NORM_ENERGY_KEY not in row:
            raise ValueError(f"Progress record lacks normalized energy {key}")
        json.dumps(row, allow_nan=False)
        saved[key] = row
        end += len(line)
    return saved


def _progress_signature(tasks: list[Task], hydro: dict, inputs: dict) -> str:
    task_docs = [(*task[:-1], {**asdict(task.config), "onnx": str(task.config.onnx)
                               if task.config.onnx is not None else None}) for task in tasks]
    return _signature({"inputs": inputs, "tasks": task_docs, "normalization": hydro,
                       "episode_record": _EPISODE_RECORD_SOURCE})


def run_suite(pool: ProcessPoolExecutor, path: Path, tasks: list[Task], hydro: dict, inputs: dict) -> list[dict]:
    by_key = {_task_key(task): task for task in tasks}
    if len(by_key) != len(tasks):
        raise ValueError("Duplicate benchmark tasks")
    signature = _progress_signature(tasks, hydro, inputs)
    with path.open("a+b") as progress:
        fcntl.flock(progress.fileno(), fcntl.LOCK_EX)
        saved = _load_progress(progress, signature, by_key)
        pending = {pool.submit(episode_record, task, hydro): key
                   for key, task in by_key.items() if key not in saved}
        print(f"{path.stem}: {len(saved)} reused, {len(pending)} pending", flush=True)
        for count, future in enumerate(as_completed(pending), 1):
            key, row = pending[future], future.result()
            if _record_key(row) != key or row["seed"] != by_key[key].episode["seed"]:
                raise ValueError(f"Worker result does not match task {key}")
            _append_progress(progress, row)
            saved[key] = row
            if count % 36 == 0 or count == len(pending):
                print(f"{path.stem}: saved {len(saved)}/{len(tasks)}", flush=True)
    return [saved[key] for key in by_key]


def simulation_inputs(artifacts: dict, episodes: list[dict]) -> dict:
    directory = Path(__file__).parent
    helpers = ("eval_robustness_ablation.py", "fusion_controller.py", "fusion_solver.py",
               "gp_model.py", "los_pid_controller.py", "maneuver_reference.py",
               "ppo_proposal_node.py", "closed_loop_metrics.py", "calibrate_phase_b.py")
    from usv_rl import dynamics, observation

    return {
        **artifacts,
        "split_manifest": robustness._artifact(robustness.SPLIT_MANIFEST),
        "plants": [robustness._artifact(Path(path)) for path in
                   sorted({episode["plant_model_file"] for episode in episodes})],
        "code": [robustness._artifact(path) for path in
                 [*(directory / name for name in helpers), Path(dynamics.__file__), Path(observation.__file__)]],
        "regimes": robustness.REGIMES,
        "wrench": robustness.WRENCH_PRESETS,
        "noise": robustness.NOISE_PRESETS,
        "negative_plant_scales": robustness.NEGATIVE_PLANT_SCALES,
    }


def evaluate_suites(out: Path, selection_path: Path, workers: int) -> tuple[dict, dict, dict]:
    artifacts, hydro = load_locked_inputs(selection_path)
    core, extra = build_arms({int(seed): Path(policy["onnx"]["path"])
                              for seed, policy in artifacts["policies"].items()})
    episodes = heldout_episodes()
    inputs = simulation_inputs(artifacts, episodes)
    matrix = build_tasks(episodes, core, extra)
    if [len(tasks) for tasks in matrix.values()] != [2376, 1296]:
        raise ValueError("Unexpected WP-C3a matrix size")
    with ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context("spawn")) as pool:
        try:
            runs = {name: run_suite(pool, out / f"progress_suite_{name}.jsonl", tasks, hydro, inputs)
                    for name, tasks in matrix.items()}
        finally:
            pool.shutdown(cancel_futures=True)
    arm_docs = json.loads(json.dumps({name: asdict(arm) for name, arm in (core | extra).items()}, default=str))
    metadata = {
        "split": "final_test", "seed_offsets": SEED_OFFSETS, "seed_stride": 10000,
        "training_seeds": SEEDS, "primary_seed": PRIMARY_SEED, "checkpoint": CHECKPOINT,
        "lambda_pi": AUTHORITY, "gate_mode": GATE_MODE, "workers_requested": workers,
        "ticks": robustness.DEFAULT_TICKS, "dt_s": robustness.DT, "hydro_normalization": hydro,
        "bootstrap_samples": robustness.BOOTSTRAP_SAMPLES, "bootstrap_seed": robustness.BOOTSTRAP_SEED,
        "cte_tie_tolerance_m": 0.0001, "inputs": inputs, "arms": arm_docs,
        "task_counts": {name: len(tasks) for name, tasks in matrix.items()},
    }
    return runs, metadata, core


DESCRIPTIVE_FIELDS = (
    ("along_track_progress_m", "Progress (m)", 1, 2),
    ("signed_surge_error_mps", "Signed surge error (m/s)", 1, 4),
    ("opposing_thrust_fraction", "Opposing thrust fraction", 1, 4),
    ("common_mode_l2_dt", "CM (N² s)", 1, 2),
    ("diff_mode_l2_dt", "DM (N² s)", 1, 2),
    ("success_pct", "Success %", 1, 1),
    ("failed_episodes", "Failed episodes", 1, 0),
    ("solver_failure_ticks", "Failed solves", 1, 0),
    ("solver_ms_mean", "Solve mean (ms)", 1, 3),
    ("solver_ms_max", "Solve max (ms)", 1, 3),
)


def paired_stats(target: list[dict], baseline: list[dict]) -> dict:
    pairs = matched_cases([target, baseline])
    comparisons = {}
    for key, _, _ in PAIRED_FIELDS:
        values = [(a.get(key), b.get(key)) for a, b in pairs
                  if a["success"] and b["success"] and _finite(a.get(key)) and _finite(b.get(key))]
        result = {"n": 0}
        if values:
            a_values, b_values = zip(*values)
            result = robustness.paired_wilcoxon_and_bootstrap(
                a_values, b_values, n_boot=robustness.BOOTSTRAP_SAMPLES,
                seed=robustness.BOOTSTRAP_SEED, tie_eps=0.0001 if key == CTE else 0.0,
            )
        comparisons[key] = {"N": len(pairs), **result}
    return comparisons


def ensemble_cases(seed_runs: dict[int, list[dict]]) -> list[dict]:
    if seed_runs.keys() != set(SEEDS):
        raise ValueError("Matched-case averaging requires all five seeds")
    rows = []
    for members in matched_cases([seed_runs[seed] for seed in SEEDS]):
        first = members[0]
        row = {key: first[key] for key in ("regime", "episode_name", "seed_offset", "seed")}
        row.update(arm=ENSEMBLE, success=all(member["success"] for member in members),
                   solver_failures=sum(member["solver_failures"] for member in members))
        for key, _, _ in PAIRED_FIELDS:
            values = [member.get(key) for member in members]
            row[key] = mean(values) if all(map(_finite, values)) else None
        rows.append(row)
    return rows


def aggregate(rows: list[dict]) -> dict:
    if not rows:
        raise ValueError("Cannot summarize an empty benchmark group")
    result = {
        "episodes": len(rows),
        "success_pct": 100.0 * sum(row["success"] for row in rows) / len(rows),
        "failed_episodes": sum(not row["success"] for row in rows),
        "solver_failure_ticks": sum(row["solver_failures"] for row in rows),
    }
    for key in (*robustness.METRICS, NORM_ENERGY_KEY):
        values = [row[key] for row in rows if _finite(row[key])]
        reducer = max if key == "solver_ms_max" else mean
        result[key] = reducer(values) if values else None
    return result


def _group(rows: list[dict], arms: tuple[str, ...], regimes: tuple[str, ...]) -> dict:
    return {
        scope: {arm: aggregate([row for row in rows if row["arm"] == arm and
                               (scope == POOLED or row["regime"] == scope)]) for arm in arms}
        for scope in (POOLED, *regimes)
    }


def summarize(runs: dict, metadata: dict) -> dict:
    a, b = runs["a"], runs["b"]
    regimes = tuple(robustness.REGIMES)
    seed_runs = {seed: [row for row in a if row["arm"] == seed_arm(seed)] for seed in SEEDS}
    ensemble = ensemble_cases(seed_runs)
    seed_summary = _group(a, tuple(map(seed_arm, SEEDS)), regimes)
    subgroups = {name: [row for row in a if row["manifest_plant_profile"] in profiles]
                 for name, profiles in SUBGROUPS.items()}
    mismatch_rows = {name: [row for row in b if row["plant_profile_mode"] == name] for name in B_PROFILES}
    mismatch_rows.update(subgroups)
    paired, spread = {}, {}
    for scope in (POOLED, *regimes):
        by_arm = {arm: [row for row in a if row["arm"] == arm and
                        (scope == POOLED or row["regime"] == scope)] for arm in CORE_ARMS}
        targets = {SMOOTH: by_arm[SMOOTH],
                   ENSEMBLE: [row for row in ensemble if scope == POOLED or row["regime"] == scope]}
        paired[scope] = {name: {base: paired_stats(rows, by_arm[base]) for base in (*BASE_ARMS, NO_GATE)}
                         for name, rows in targets.items()}
        per_seed = seed_summary[scope]
        spread[scope] = {}
        for key in per_seed[SMOOTH]:
            values = [per_seed[seed_arm(seed)][key] for seed in SEEDS]
            finite = all(map(_finite, values))
            spread[scope][key] = {"mean": mean(values) if finite else None,
                                  "sample_std": stdev(values) if finite else None}
    infeasible = [
        {key: row[key] for key in ("plant_profile_mode", "arm", "regime", "episode_name",
                                  "seed_offset", "solver_failures", "first_solver_error")}
        for row in a + b if row["arm"] != "tuned_los_pid" and
        (not row["all_finite"] or row["ticks_executed"] != row["ticks"] or row["solver_failures"])
    ]
    return {
        "metadata": metadata,
        "suite_a": _group(a, CORE_ARMS, regimes),
        "suite_a_subgroups": {name: _group(rows, CORE_ARMS, regimes) for name, rows in subgroups.items()},
        "five_seed_by_seed": {
            str(seed): {scope: values[seed_arm(seed)] for scope, values in seed_summary.items()}
            for seed in SEEDS
        },
        "five_seed_mean_std": spread,
        "five_seed_matched_cases": ensemble,
        "suite_b": {name: _group(mismatch_rows[name], B_ARMS, B_REGIMES) for name in B_PROFILES},
        "mismatch_common_regimes": {
            name: _group([row for row in rows if row["regime"] in B_REGIMES], B_ARMS, B_REGIMES)
            for name, rows in mismatch_rows.items()
        },
        "paired": paired,
        "solver_verification": {
            "nmpc_runs": sum(row["arm"] != "tuned_los_pid" for row in a + b),
            "infeasible_runs": infeasible,
            "all_nmpc_feasible": not infeasible,
            "solver_failure_ticks": sum(row["solver_failures"] for row in a + b),
        },
    }


def _number(value, scale=1, digits=3) -> str:
    return f"{value * scale:.{digits}f}" if _finite(value) else "--"


def _values(row, fields):
    return [_number(row.get(key), scale, digits) for key, _, scale, digits in fields]


PRIMARY_FIELDS = tuple((*field, 3) for field in PAIRED_FIELDS)
LABELS = {
    **{name: robustness.ARMS[name].label for name in BASE_ARMS},
    "gp_z2_only": "GP-NMPC", NO_GATE: "GP + DOB + PPO v8 (no-gate)",
    SMOOTH: "GP + DOB + PPO v8 (smooth-gate)", ENSEMBLE: "Five-seed mean ± SD",
}


def _scope(scope: str) -> str:
    return scope.split("_", 1)[0]


def _paired_values(stats: dict, scale: int) -> list[str]:
    delta = _number(stats.get("mean_diff"), scale, 4)
    ci = "[{}, {}]".format(*(_number(stats.get(f"bootstrap_ci95_{end}"), scale, 4)
                            for end in ("low", "high"))) if stats["n"] else "--"
    p = f"{stats['wilcoxon_p']:.4g}" if stats["n"] else "--"
    wtl = "/".join(str(stats[key]) for key in ("wins", "ties", "losses")) if stats["n"] else "--"
    return [f"{stats['n']}/{stats['N']}", delta, ci, p, wtl]


def _primary_rows(doc: dict, scope: str):
    for arm, row in doc["suite_a"][scope].items():
        yield [LABELS[arm], *_values(row, PRIMARY_FIELDS)]
    spread = doc["five_seed_mean_std"][scope]
    yield [LABELS[ENSEMBLE], *(f"{_number(spread[key]['mean'], scale, digits)} ± "
                               f"{_number(spread[key]['sample_std'], scale, digits)}"
                               for key, _, scale, digits in PRIMARY_FIELDS)]


def _scoped_rows(scopes: dict, fields: tuple):
    for scope, group in scopes.items():
        for arm, row in group.items():
            yield [_scope(scope), LABELS[arm], row["episodes"], *_values(row, fields)]


def render_report(doc: dict) -> str:
    def md(headers, rows):
        return robustness._md_table(headers, [list(map(str, row)) for row in rows])

    verify = doc["solver_verification"]
    lines = [
        "# WP-C3a held-out benchmark", "",
        "The fixed final_test protocol uses 12 manifest episodes, three seed offsets per episode, "
        "and the frozen Energy v2 contract. The locked PPO is s404/s4_dr with λπ = 0.01 and one-tick "
        "prediction. Both PPO arms use the configured smooth_c1 proposal mode. The ablation toggles "
        "the MPC smooth authority gate.", "",
        f"Suite A completed {doc['metadata']['task_counts']['a']:,} rollouts, including 864 additional "
        f"seed rollouts. Suite B completed {doc['metadata']['task_counts']['b']:,}. "
        f"{verify['nmpc_runs'] - len(verify['infeasible_runs']):,}/{verify['nmpc_runs']:,} NMPC "
        f"rollouts were solver-feasible, with {verify['solver_failure_ticks']} failed solve ticks. "
        "Success also requires maximum CTE below 3 m. The solve maximum is the highest recorded "
        "per-tick native solve time in the group.", "",
        "CTE is the mean of per-episode RMSE values. E/m is squared-thrust effort per metre of "
        "progress (N² s/m). Normalized E/m is computed for "
        "each WP-C3a episode using the Energy v2 nominal drag curve, then averaged. The signed surge "
        "column reports actual minus reference surge.", "",
        "## Suite A primary metrics and five-seed spread", "",
        "The five-seed row gives the mean and sample standard deviation of the five seed summaries.", "",
        md(["Scope", "Arm", *(label for _, label, _ in PAIRED_FIELDS)],
           [[_scope(scope), *row] for scope in doc["suite_a"] for row in _primary_rows(doc, scope)]), "",
        "## Suite A descriptive metrics", "",
    ]
    for scope, arm_rows in doc["suite_a"].items():
        fields = DESCRIPTIVE_FIELDS
        seed = doc["five_seed_mean_std"][scope]
        values = [f"{_number(seed[key]['mean'], scale, digits)} ± "
                  f"{_number(seed[key]['sample_std'], scale, digits)}"
                  for key, _, scale, digits in fields]
        lines.extend([f"### {_scope(scope)}", "",
                      md(["Arm", *(label for _, label, _, _ in fields)],
                         [[LABELS[arm], *_values(row, fields)] for arm, row in arm_rows.items()]
                         + [[LABELS[ENSEMBLE], *values]]), ""])
    lines.extend([
        "## Matched-case comparisons", "",
        "Differences are smooth PPO minus comparator. The five-seed result averages the five locked "
        "policy outcomes within each case before inference. Pair filtering requires successful rollout "
        "partners and finite metric values. W/T/L marks lower values as wins, with a 0.1 mm CTE tie "
        "tolerance and exact ties for the other metrics. The 95% intervals use 10,000 paired bootstrap "
        "samples and the Wilcoxon tests are two-sided. Reported p-values are unadjusted. The same "
        "manifest episodes recur across offsets and regimes, so case-wise inference describes this "
        "benchmark and can understate uncertainty across independent paths.", "",
    ])
    for scope, targets in doc["paired"].items():
        lines.extend([f"### {_scope(scope)}", "",
                      md(["Policy", "Comparator", "Metric", "n/N", "Mean difference", "95% CI", "p", "W/T/L"],
                         [["s404" if target == SMOOTH else "Five-seed ensemble", LABELS[base], label,
                           *_paired_values(by_metric[key], scale)]
                          for target, baselines in targets.items() for base, by_metric in baselines.items()
                          for key, label, scale in PAIRED_FIELDS]), ""])
    lines.extend(["## Suite A plant-complexity subgroups", "",
                  "Each subgroup includes 18 cases per regime and 108 cases pooled across six regimes.", "",
                  md(["Plant group", "Arm", "N", *(label for _, label, _, _ in PRIMARY_FIELDS)],
                     [[profile.replace("_", " "), LABELS[arm], row["episodes"], *_values(row, PRIMARY_FIELDS)]
                      for profile, scopes in doc["suite_a_subgroups"].items()
                      for arm, row in scopes[POOLED].items()]), "",
                  "## Bidirectional mismatch", "",
                  "Pooled here uses R0, R4 and R5 for every plant group. The single-plant and held-out "
                  "combination samples come from Suite A. The negative combination scales mass by 0.95 "
                  "and surge and yaw damping coefficients by 0.90 relative to nominal.", ""])
    fields = (*PRIMARY_FIELDS, *DESCRIPTIVE_FIELDS[5:8])
    for profile, scopes in doc["mismatch_common_regimes"].items():
        lines.extend([f"### {profile.replace('_', ' ')}", "",
                      md(["Scope", "Arm", "N", *(label for _, label, _, _ in fields)],
                         list(_scoped_rows(scopes, fields))), ""])
    return "\n".join(lines)


CASE_DS = 0.12
CASE_SPEED = 0.6
CASE_SEED = 404
CASE_REGIME = "R4_combined_nominal"
CASE_WINDOW = (2, 30)
CASE_PATHS = ("figure8", "survey_line")
CASE_MODES = {"global": False, "monotonic": True}
GATE_SPACING_M = 0.6
GATE_RADIUS_M = 0.65


def _dense_course(name: str) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return points, tangent headings, and signed curvatures before arc resampling."""
    if name == "figure8":
        t = np.linspace(0.0, 2.0 * np.pi, 8193)
        a = 10.0
        x, y = a * np.sin(t), a * np.sin(t) * np.cos(t)
        dx, dy = a * np.cos(t), a * np.cos(2 * t)
        ddx, ddy = -a * np.sin(t), -2 * a * np.sin(2 * t)
        xy = np.column_stack((x + y, y - x)) / np.sqrt(2)
        heading = np.arctan2(dy, dx) - np.pi / 4
        curvature = (dx * ddy - dy * ddx) / np.hypot(dx, dy) ** 3
        xy[-1] = (0, 0)
        return xy, heading, curvature
    if name != "survey_line":
        raise ValueError(f"Unknown case-study course {name!r}")
    xy, headings, curvatures = [], [], []
    length, radius, legs = 18.0, 0.9, 4
    for leg in range(legs):
        direction = (-1) ** leg
        x0, y0 = (0.0 if direction > 0 else length), 2 * radius * leg
        leg_s = np.linspace(0, length, 901)
        xy.append(np.column_stack((x0 + direction * leg_s, np.full_like(leg_s, y0))))
        headings.append(np.full_like(leg_s, 0.0 if direction > 0 else np.pi))
        curvatures.append(np.zeros_like(leg_s))
        if leg == legs - 1:
            break
        theta = np.linspace(0, np.pi, 301)[1:-1]
        x_end = x0 + direction * length
        xy.append(np.column_stack((x_end + direction * radius * np.sin(theta),
                                   y0 + radius * (1 - np.cos(theta)))))
        headings.append(theta if direction > 0 else np.pi - theta)
        curvatures.append(np.full_like(theta, direction / radius))
    return np.concatenate(xy), np.concatenate(headings), np.concatenate(curvatures)


def case_reference(name: str) -> tuple[np.ndarray, np.ndarray, float]:
    xy, heading, curvature = _dense_course(name)
    arc = np.r_[0.0, np.cumsum(np.linalg.norm(np.diff(xy, axis=0), axis=1))]
    course_length = float(arc[-1])
    # The straight runout supplies a full lookahead after the scored course ends.
    runout = 9.6
    tangent = np.array([np.cos(heading[-1]), np.sin(heading[-1])])
    xy = np.vstack((xy, xy[-1] + runout * tangent))
    arc = np.r_[arc, course_length + runout]
    s = np.arange(0.0, arc[-1], CASE_DS)
    yaw = np.interp(s, arc, np.unwrap(np.r_[heading, heading[-1]]))
    path = np.column_stack((np.interp(s, arc, xy[:, 0]), np.interp(s, arc, xy[:, 1]),
                            np.arctan2(np.sin(yaw), np.cos(yaw))))
    r = CASE_SPEED * np.interp(s, arc, np.r_[curvature, 0.0])
    profile = np.column_stack((np.full_like(s, CASE_SPEED), np.zeros_like(s), r, s / CASE_SPEED))
    return path, profile, course_length


def projection_jumps(indices) -> tuple[np.ndarray, np.ndarray]:
    delta = np.diff(np.asarray(indices, dtype=int), prepend=indices[0])
    return delta, (np.abs(delta) > 10) | (delta < -2)


def _case_geometry(states: np.ndarray, path: np.ndarray, profile: np.ndarray, course_length: float):
    """Measure geometric CTE and sequential progress using ground truth."""
    points = path[:, :2]
    segments = np.diff(points, axis=0)
    length_sq = np.sum(segments ** 2, axis=1)
    cte = []
    for state in states:
        offsets = state[:2] - points[:-1]
        fraction = np.clip(np.sum(offsets * segments, axis=1) / length_sq, 0, 1)
        cte.append(float(np.min(np.linalg.norm(offsets - fraction[:, None] * segments, axis=1))))

    path_s = profile[:, 3] * CASE_SPEED
    gates_s = np.sort(np.r_[np.arange(0, path_s[-1], GATE_SPACING_M), course_length])
    gates_xy = np.column_stack([np.interp(gates_s, path_s, points[:, axis]) for axis in (0, 1)])
    gate = 0
    ordered_s = []
    for state in states:
        while gate + 1 < len(gates_s) and np.linalg.norm(state[:2] - gates_xy[gate + 1]) <= GATE_RADIUS_M:
            gate += 1
        ordered_s.append(float(gates_s[gate]))
    return cte, ordered_s, np.r_[0.0, np.cumsum(np.sqrt(length_sq))]


def run_case(name: str, mode: str, arm: robustness.Arm, *, ticks: int | None = None) -> tuple[dict, list[dict]]:
    path, profile, course_length = case_reference(name)
    if ticks is None:
        ticks = math.ceil((course_length + 4.8) / (CASE_SPEED * robustness.DT))
    ep = {"episode_name": name, "maneuver": name, "seed": CASE_SEED, "cruise_speed": CASE_SPEED}
    result = robustness.run_robustness_episode(
        ep, SMOOTH, CASE_REGIME, ticks=ticks, plant_profile="nominal", arm_override=arm,
        contract_path=E2_V2, reference=(path, profile),
        reference_window=(CASE_MODES[mode], *CASE_WINDOW), keep_trajectory=True, keep_projection=True,
    )
    states = np.vstack((np.zeros(6), result["states_end"]))
    projections = result["projections"]
    if not np.isfinite(states).all() or len(projections) != len(states) - 1:
        raise ValueError(f"Missing or non-finite case-study telemetry for {name}/{mode}")
    cte, ordered_s, path_s = _case_geometry(states, path, profile, course_length)
    delta, jumps = projection_jumps([nearest for nearest, _, _ in projections])
    telemetry = []
    for tick, (nearest, segment, fraction) in enumerate(projections):
        x, y, psi = map(float, states[tick, :3])
        end = min(segment + 1, len(path_s) - 1)
        s = float(path_s[segment] + fraction * (path_s[end] - path_s[segment]))
        telemetry.append({
            "t_s": tick * robustness.DT, "x": x, "y": y, "psi": psi, "cte_m": cte[tick],
            "nearest_idx": nearest, "proj_s": s, "delta_idx": int(delta[tick]),
            "jump": int(jumps[tick]), "ordered_s": ordered_s[tick],
        })
    if any(not _finite(value) for row in telemetry for value in row.values()):
        raise ValueError(f"Non-finite case-study projection for {name}/{mode}")
    effort = robustness._control_effort(result["u_exec"], ordered_s[-1])
    summary = {
        "jump_count": int(sum(jumps)), "backward_resets": int(sum(delta < -2)),
        "max_abs_delta_idx": int(max(abs(delta))),
        "path_completion_pct": 100.0 * min(1.0, ordered_s[-1] / course_length),
        "course_length_m": course_length, "ordered_progress_m": ordered_s[-1],
        "cross_track_rmse_m": math.sqrt(mean(x * x for x in cte[:-1])),
        "cross_track_max_m": max(cte[:-1]),
        "energy_per_meter": effort["energy_per_meter"] if ordered_s[-1] > 0 else None,
        NORM_ENERGY_KEY: _normalized_energy(
            {**result, "energy_per_meter": effort["energy_per_meter"] if ordered_s[-1] > 0 else None},
            **hydro_params(robustness._read_json(E2_V2)),
        ),
        "solver_failures": result["solver_failures"], "first_solver_error": result["first_solver_error"],
        "ticks": ticks, "ticks_executed": result["ticks_executed"],
    }
    return summary, telemetry


def run_case_study(out: Path, arm: robustness.Arm, workers: int) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    doc = {
        "metadata": {"regime": CASE_REGIME, "seed": CASE_SEED, "plant_profile": "nominal",
                     "ds_m": CASE_DS, "u_ref_mps": CASE_SPEED, "search_window_back": CASE_WINDOW[0],
                     "search_window_ahead": CASE_WINDOW[1], "ordered_gate_spacing_m": GATE_SPACING_M,
                     "ordered_gate_radius_m": GATE_RADIUS_M, "policy": robustness._artifact(arm.onnx),
                     "window_enabled": CASE_MODES,
                     "contract": robustness._artifact(E2_V2)},
        "cases": {name: {} for name in CASE_PATHS},
    }
    with ProcessPoolExecutor(max_workers=min(4, workers), mp_context=multiprocessing.get_context("spawn")) as pool:
        jobs = {(name, mode): pool.submit(run_case, name, mode, arm)
                for name, mode in product(CASE_PATHS, CASE_MODES)}
        for (name, mode), job in jobs.items():
            summary, telemetry = job.result()
            doc["cases"][name][mode] = summary
            buffer = StringIO()
            writer = csv.DictWriter(buffer, fieldnames=list(telemetry[0]), lineterminator="\n")
            writer.writeheader()
            writer.writerows(telemetry)
            _write(out / f"{name}_{mode}.csv", buffer.getvalue())
    _write_json(out / "case_study_summary.json", doc)
    fields = (
        ("jump_count", "Jumps", 1, 0), ("backward_resets", "Backward resets", 1, 0),
        ("max_abs_delta_idx", "Max index change", 1, 0), ("path_completion_pct", "Completion %", 1, 1),
        ("cross_track_rmse_m", "CTE RMSE (mm)", 1000, 1), ("cross_track_max_m", "Max CTE (mm)", 1000, 1),
        ("energy_per_meter", "E/m", 1, 2), ("solver_failures", "Failed solves", 1, 0),
    )
    table = robustness._md_table(["Path", "Search", *(label for _, label, _, _ in fields)],
                                 [[name, mode, *_values(row, fields)]
                                  for name, modes in doc["cases"].items() for mode, row in modes.items()])
    _write(out / "case_study_summary.md", "\n".join([
        "# Monotonic progress window case study", "",
        f"Both modes used the locked smooth-gate s404 policy, nominal Energy v2 plant, and {CASE_REGIME} "
        f"with fixed seed {CASE_SEED}. Reference spacing was {CASE_DS} m and target surge was {CASE_SPEED} m/s. "
        "The Gerono course starts heading +x, crosses at 90 degrees, and contains one full loop before "
        "the straight runout. The survey course has four 18 m legs with 1.8 m spacing and 0.9 m "
        "radius semicircles. The monotonic search extends two indices back and 30 ahead from its "
        "high-water mark.", "",
        "Each CSV records the true pose at the start of the tick, the controller's nearest index "
        "and pre-lead projected arc from its delay-predicted state, and geometric CTE from truth to "
        "the nearest segment on the route. A jump is an index change above 10 in magnitude or a "
        "backward move of more than two indices.", "",
        f"Completion uses ordered ground-truth gates spaced by {GATE_SPACING_M} m with a "
        f"{GATE_RADIUS_M} m acceptance radius and an explicit gate at the end of the course. "
        "The runout supplies reference lookahead beyond that gate. E/m divides executed "
        "squared-thrust effort by ordered progress over the fixed simulation horizon, including "
        "the traversed portion of the runout.", "", table, "",
    ]))
    return doc


def _write_json(path: Path, doc: dict) -> None:
    _write(path, json.dumps(doc, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def load_phase_b(directory: Path) -> dict:
    """Check the held-out sweep and recover the Phase B published comparison rows."""
    sweep_path = directory / "pareto_sweep_heldout.json"
    sweep = robustness._read_json(sweep_path)
    meta, rows = sweep["metadata"], sweep["rows"]
    frozen_lead = robustness._read_json(E2_V2)["reference_lead_s"]
    leads = pareto_leads(frozen_lead)
    regimes = B_REGIMES[:2]
    expected = set(product(leads, regimes))
    if (sweep["schema"] != PARETO_SCHEMA or meta["split"] != "final_test"
            or meta["seed_offsets"] != list(SEED_OFFSETS) or meta["plant_profile_mode"] != "manifest"
            or meta["ticks"] != robustness.DEFAULT_TICKS or meta["smoke"]
            or set(meta["arms"]) != {BASELINE} or meta["regimes"] != list(regimes)
            or meta["artifacts"]["contract"]["sha256"] != CONTRACT_SHA256
            or meta["reference_leads_s"] != leads or len(rows) != len(expected)
            or {(row["reference_lead_s"], row["regime"]) for row in rows} != expected):
        raise ValueError("Unexpected Phase B held-out Pareto protocol")
    _checked_artifact(meta["artifacts"]["split_manifest"], robustness.SPLIT_MANIFEST)
    for row in rows:
        lead = row["reference_lead_s"]
        contract = E2_V2 if lead == frozen_lead else directory / "pareto_contracts/final_test" / f"lead_{lead:.2f}.json"
        if (set(row) != set(PARETO_FIELDS) or row["episodes"] != 36
                or row["contract_sha256"] != robustness.sha256_file(contract)
                or row[NORM_ENERGY_KEY] != _normalized_energy(row, **meta["hydro_params"])):
            raise ValueError(f"Invalid Phase B Pareto row for lead {lead}/{row['regime']}")
    sources = [robustness._artifact(sweep_path)]
    csv_path = sweep_path.with_suffix(".csv")
    if csv_path.is_file():
        with csv_path.open(encoding="utf-8", newline="") as file:
            if list(csv.DictReader(file)) != [{key: str(value) for key, value in row.items()} for row in rows]:
                raise ValueError("Phase B held-out Pareto JSON and CSV disagree")
        sources.append(robustness._artifact(csv_path))

    variants = {}
    episodes = heldout_episodes()
    for variant in ("E0_base", "E2_current", "E2_v2"):
        path = directory / f"final_{variant}" / "robustness_summary.json"
        if not path.is_file():
            continue
        doc = robustness._read_json(path)
        metadata = doc["metadata"]
        if (metadata["split"] != "final_test" or metadata["seed_offsets"] != list(SEED_OFFSETS)
                or metadata["ticks"] != robustness.DEFAULT_TICKS or metadata["smoke"]
                or metadata["plant_profile_mode"] != "manifest"
                or metadata["artifacts"]["split_manifest"] != meta["artifacts"]["split_manifest"]):
            raise ValueError(f"Unexpected Phase B holdout definition for {variant}")
        binding = metadata["artifacts"]["contract"]
        contract_path = Path(binding["path"])
        _checked_artifact(binding, contract_path)
        contract = robustness._read_json(contract_path)
        variants[variant] = {}
        for regime in regimes:
            values = doc["summary"][regime][BASELINE]
            matching = [row for row in doc["runs"] if row["arm"] == BASELINE and row["regime"] == regime]
            matched_cases([matching, [{**ep, "regime": regime} for ep in episodes]])
            actual = robustness._aggregate(matching)
            metrics = set(PARETO_FIELDS) - {"reference_lead_s", "regime", "contract_sha256", NORM_ENERGY_KEY}
            if any(not math.isclose(values[key], actual[key], rel_tol=1e-12) for key in metrics):
                raise ValueError(f"Phase B summary and episode records disagree for {variant}/{regime}")
            values = {**values, NORM_ENERGY_KEY: _normalized_energy(values, **meta["hydro_params"]),
                      "reference_lead_s": contract.get("reference_lead_s"),
                      "contract_sha256": binding["sha256"]}
            if variant == "E2_v2":
                frozen = next(row for row in rows if row["regime"] == regime and row["reference_lead_s"] == frozen_lead)
                if any(values[key] != frozen[key] for key in set(PARETO_FIELDS) - {"regime"}):
                    raise ValueError(f"Phase B frozen summary and Pareto point disagree for {regime}")
            variants[variant][regime] = values
        sources.append(robustness._artifact(path))
    return {"sources": sources, "sweep_rows": rows, "variants": variants}


def _tex_escape(value) -> str:
    return str(value).translate(str.maketrans({
        "\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$", "#": r"\#",
        "_": r"\_", "{": r"\{", "}": r"\}", "~": r"\textasciitilde{}",
        "^": r"\textasciicircum{}", "±": r"\(\pm\)", "²": r"\(^{2}\)", "Δ": r"\(\Delta\)",
    }))


def _booktabs(caption: str, label: str, headers, rows, columns: str | tuple[str, ...]) -> str:
    def line(cells):
        if len(cells) != len(columns):
            raise ValueError(f"LaTeX row width mismatch in {label}")
        return " & ".join(map(_tex_escape, cells)) + r" \\"
    return "\n".join([
        r"\begin{table}[p]", r"\centering", r"\scriptsize", r"\setlength{\tabcolsep}{1.5pt}",
        rf"\caption{{{_tex_escape(caption)}}}", rf"\label{{tab:{label}}}",
        rf"\begin{{tabular}}{{@{{}}{''.join(columns)}@{{}}}}", r"\toprule", line(headers),
        r"\midrule", *(line(row) for row in rows), r"\bottomrule",
        r"\end{tabular}", r"\end{table}", "",
    ])


def render_tables(doc: dict) -> dict[str, str]:
    main_headers = ["Controller", *(label for _, label, _, _ in PRIMARY_FIELDS)]
    main = [
        _booktabs(f"Held-out benchmark, {_scope(scope)} ({arms[SMOOTH]['episodes']} cases per arm). "
                  "The two PPO arms use seed 404. The five-seed row reports sample standard deviation.",
                  f"wp-c3a-heldout-{_scope(scope).lower()}", main_headers, _primary_rows(doc, scope),
                  (r"p{0.32\linewidth}", "r", "r", "r", "r"))
        for scope, arms in doc["suite_a"].items()
    ]
    compact = {**LABELS, NO_GATE: "PPO v8 no-gate", SMOOTH: "PPO v8 smooth"}
    paired = []
    for scope, targets in doc["paired"].items():
        for target, baselines in targets.items():
            policy = "s404" if target == SMOOTH else "five-seed ensemble"
            rows = [[compact[base], label, *_paired_values(stats[key], scale)]
                    for base, stats in baselines.items() for key, label, scale in PAIRED_FIELDS]
            paired.append(_booktabs(
                f"{_scope(scope)} paired differences for smooth PPO ({policy}) minus comparator. "
                "Intervals are 95% paired bootstrap CIs. Wilcoxon p is two-sided and unadjusted. "
                "CTE ties use 0.1 mm. The denominator includes every planned pair.",
                f"wp-c3a-paired-{_scope(scope).lower()}-{'s404' if target == SMOOTH else 'ensemble'}",
                ["Comparator", "Metric", "n/N", "Mean Δ", "95% CI", "p", "W/T/L"], rows, "llrrrrr",
            ))
    mismatch = []
    for profile in ("nominal", "single_plant", "heldout_combination", "negative_combination"):
        scopes = doc["mismatch_common_regimes"][profile]
        fields = (*PRIMARY_FIELDS, DESCRIPTIVE_FIELDS[5], DESCRIPTIVE_FIELDS[7])
        rows = [[_scope(group), compact[arm], values["episodes"], *_values(values, fields)]
                for group, summaries in scopes.items()
                for arm, values in summaries.items()]
        mismatch.append(_booktabs(
            f"Bidirectional mismatch for {profile.replace('_', ' ')}. Pooled covers R0, R4 and R5.",
            f"wp-c3a-mismatch-{profile.replace('_', '-')}",
            ["Scope", "Controller", "N", "CTE (mm)", "E/m", "E/m norm", "TV (N)", "Succ. %", "Fails"],
            rows, "llrrrrrrr",
        ))
    b_data = doc["phase_b_pareto"]
    pareto_fields = (
        ("reference_lead_s", "Lead (s)", 1, 2), ("episodes", "N", 1, 0),
        *DESCRIPTIVE_FIELDS[:2], *PRIMARY_FIELDS, DESCRIPTIVE_FIELDS[5], DESCRIPTIVE_FIELDS[7],
    )
    pareto = []
    for regime in B_REGIMES[:2]:
        rows = [[name, *_values(values[regime], pareto_fields)] for name, values in b_data["variants"].items()]
        rows.extend(["Sweep", *_values(row, pareto_fields)] for row in b_data["sweep_rows"]
                    if row["regime"] == regime)
        pareto.append(_booktabs(
            f"Verified Phase B held-out GP + DOB-NMPC sweep, {_scope(regime)}. "
            "Sweep rows use Energy v2 weights. Phase B normalizes aggregate energy and signed surge error. "
            "Lead is in seconds, progress is in metres, and surge error is in m/s.",
            f"wp-c3a-pareto-{_scope(regime).lower()}",
            ["Contract", "Lead", "N", "Prog.", "Surge", "CTE (mm)", "E/m",
             "E/m norm", "TV (N)", "Succ. %", "Fails"], rows, "lrrrrrrrrrr",
        ))
    return {name: "% Requires the booktabs package.\n" + "\n".join(tables) for name, tables in (
        ("tab_main_heldout.tex", main), ("tab_paired_stats.tex", paired),
        ("tab_bidirectional_mismatch.tex", mismatch), ("tab_pareto_energy_v2.tex", pareto),
    )}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=("final_test",), default="final_test")
    parser.add_argument("--selection-json", type=Path, default=WORKDIR_PHASE_C / "v8_calibration_selection.json")
    parser.add_argument("--out", type=Path, default=OUT_DIR)
    parser.add_argument("--workers", type=int, default=12)
    args = parser.parse_args(argv)
    if args.workers < 1:
        parser.error("--workers must be positive")
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    with (out / ".benchmark.lock").open("ab") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        phase_b = load_phase_b(WORKDIR_ROOT / "phase_b_gate2")
        runs, metadata, core = evaluate_suites(out, args.selection_json.resolve(), args.workers)
        report = summarize(runs, metadata)
        report["phase_b_pareto"] = phase_b
        _write_json(out / "suite_ab_summary.json", report)
        _write(out / "suite_ab_summary.md", render_report(report))
        (out / "paper_tables").mkdir(exist_ok=True)
        for name, table in render_tables(report).items():
            _write(out / "paper_tables" / name, table)
        cases = run_case_study(out / "case_study", core[SMOOTH], args.workers)

    print(f"Wrote WP-C3a artifacts to {out}", flush=True)
    if not report["solver_verification"]["all_nmpc_feasible"]:
        print("Suite A/B solver feasibility verification failed. See suite_ab_summary.json.", flush=True)
        return 1
    if any(row["solver_failures"] or row["ticks"] != row["ticks_executed"]
           for modes in cases["cases"].values() for row in modes.values()):
        print("Suite E solver feasibility verification failed. See case_study_summary.json.", flush=True)
        return 1
    if cases["cases"]["figure8"]["monotonic"]["path_completion_pct"] < 100.0:
        print("The monotonic Figure-8 rollout did not complete a full loop.", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
