#!/usr/bin/env python3
"""Run WO-5b Suite A/B with the calibration-locked snapshots."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from functools import partial
from itertools import product
import json
import multiprocessing
import os
from pathlib import Path
import subprocess

for variable in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "BLIS_NUM_THREADS"):
    os.environ[variable] = "1"

import numpy as np

from acceptance_metrics import MissionAcceptanceSpec, nominal_trackability_passed
import audit_v9_scorecard as score
import eval_v9_post_audit_ab as ab
from closed_loop_metrics import sha256_file


OUT = ab.DEFAULT_OUT.parent / "wo_05_retrain_and_unseen_eval"
ARCHIVE = ab.DEFAULT_OUT / "variant_2a_derived/progress_ab.jsonl"
YAW = {"yaw_rate_consistency_mode": "derived_from_psi", "max_yaw_rate_inconsistency_radps": 0.05}
C02, D12, FROZEN = "c02", "d12_2a", "frozen_v9_2a"
PRIMARY = tuple(f"v9_h4800_s{seed}" for seed in (42, 101, 202))
ABLATION = "v9_h2400_s42"
MEAN3 = "v9_h4800_mean3"
BASELINES = {C02: score.C02, D12: score.D12, FROZEN: score.V9_S42}
ARMS = (*BASELINES, *PRIMARY, ABLATION)
SPOT_REGIMES = ("R0_clean", "R4_combined_nominal", "R5_combined_harsh")
SPOT_PREFIXES = ("ep_50_", "ep_51_")
PARITY_TOLERANCE = 1e-12
MAX_WORKERS = 12


def artifact(path: Path) -> dict:
    return {"path": str(path), "sha256": sha256_file(path)}


def locked_inputs(out: Path, benchmark) -> tuple[dict, dict]:
    robustness = benchmark.robustness
    lib = Path(robustness.DEFAULT_LIB_PATH)
    if lib.resolve() != ab.DEFAULT_LIB.resolve():
        raise ValueError(f"Expected local solver library, got {lib}")
    snapshots = {
        FROZEN: benchmark.WORKDIR_D / "rl_models/v9r5_horizon_s42/best_cte/horizon_policy.json",
        **{arm: out / "rl_models" / f"v9_post_audit_2a_h4800_s{seed}/best/horizon_policy.json"
           for arm, seed in zip(PRIMARY, (42, 101, 202), strict=True)},
        ABLATION: out / "rl_models/v9_post_audit_2a_s42/best/horizon_policy.json",
    }
    snapshots[D12] = snapshots[FROZEN]
    provenance = {
        "git_head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ab.WORKTREE, text=True).strip(),
        "contract": artifact(ab.CONTRACT),
        "native_solver": artifact(lib),
        "split_manifest": artifact(robustness.SPLIT_MANIFEST),
        "gp_snapshot": artifact(robustness.GP_POOLED),
        "snapshots": {arm: artifact(path) for arm, path in snapshots.items()},
        "stack": {"decouple_path_tangent": True, **YAW},
    }
    for info, expected in (
        (provenance["contract"], benchmark.EXPECTED_E2_V2_SHA256),
        (provenance["split_manifest"], benchmark.EXPECTED_SPLIT_SHA256),
        (provenance["gp_snapshot"], benchmark.EXPECTED_GP_SHA256),
        (provenance["snapshots"][FROZEN], benchmark.EXPECTED_S42_BEST_CTE_SHA256),
    ):
        if info["sha256"] != expected:
            raise ValueError(f"Locked input hash mismatch for {info['path']}")
    return snapshots, provenance


def make_task(benchmark, episode, profile, regime, arm, snapshots):
    return benchmark.SuiteABTask(
        episode, profile, regime, arm,
        snapshot_path=str(snapshots[arm]) if arm in snapshots else None,
        zero_residual=arm == D12,
    )


def run_heldout(task, hydro, cached):
    if task.key in cached:
        return cached[task.key]
    row = ab._run_case(replace(task, arm=BASELINES.get(task.arm, task.arm)), hydro, yaw_rate_config=YAW)
    return {**row, "arm": task.arm, "worker_pid": os.getpid(), "source": "fresh"}


def parity_check(pool, benchmark, episodes, snapshots, hydro):
    archived = {}
    counts = Counter()
    labels = {old: new for new, old in BASELINES.items()}
    for row in score.read_suite_rows(ARCHIVE):
        if row["arm"] in labels:
            row = {**row, "arm": labels[row["arm"]], "source": "variant_2a_archive"}
            key = ab._record_key(row)
            if key in archived:
                raise ValueError(f"Duplicate archived case {key}")
            archived[key] = row
            counts[row["arm"]] += 1
    cases = [
        make_task(benchmark, ep, "manifest", regime, arm, snapshots)
        for ep, regime, arm in product(episodes, SPOT_REGIMES, BASELINES)
        if ep["seed_offset"] == 0 and ep["episode_name"].startswith(SPOT_PREFIXES)
    ]
    if len(cases) != 18:
        raise ValueError(f"Expected 18 base-seed spot checks, found {len(cases)}")
    spot = []
    timing = {"solver_ms_mean", "solver_ms_max"}
    for case, future in zip(cases, [pool.submit(run_heldout, task, hydro, {}) for task in cases], strict=True):
        fresh = future.result()
        old = archived.get(case.key)
        per_field = {}
        unequal = []
        if old:
            for name in sorted(old.keys() - timing - {"source"}):
                previous, current = old[name], fresh[name]
                if type(previous) is float and type(current) is float:
                    per_field[name] = abs(previous - current)
                elif previous != current:
                    unequal.append(name)
        max_abs = max(per_field.values(), default=None)
        spot.append({
            "case": list(case.key), "max_abs_diff": max_abs, "field_diffs": per_field,
            "unequal_fields": unequal,
            "passed": old is not None and not unequal and max_abs is not None and max_abs <= PARITY_TOLERANCE,
        })
    reuse = all(row["passed"] for row in spot) and all(counts[arm] == score.EXPECTED_CASES for arm in BASELINES)
    return (archived if reuse else {}), {
        "archive": artifact(ARCHIVE), "archive_counts": {arm: counts[arm] for arm in BASELINES},
        "tolerance": PARITY_TOLERANCE, "excluded_nondeterministic_fields": sorted(timing),
        "reused": reuse, "spot_checks": spot,
    }


def summarize(rows, arms, expected_cases, *, families=(), spec: MissionAcceptanceSpec = MissionAcceptanceSpec()):
    grouped = {arm: {} for arm in arms}
    for row in rows:
        key = score.case_key(row)
        group = grouped[row["arm"]]
        if key in group:
            raise ValueError(f"Duplicate case for {row['arm']}: {key}")
        group[key] = row
    ref_keys = set(grouped[D12])
    if len(ref_keys) != expected_cases or any(set(group) != ref_keys for group in grouped.values()):
        raise ValueError("Incomplete paired case coverage")

    def scope(keys, *, bootstrap):
        reference = [grouped[D12][key] for key in keys]
        energy = float(score.metric_values(reference, score.ENERGY).mean())
        result = {}
        for arm in (*arms, MEAN3):
            pool_arms = PRIMARY if arm == MEAN3 else (arm,)
            data = [grouped[name][key] for name in pool_arms for key in keys]
            entry = score.summarize_arm(data, energy, spec)
            entry["success_count"] = sum(bool(row["success"]) for row in data)
            entry["success_rate"] = entry["success_count"] / len(data)
            if bootstrap:
                primary, *additional = pool_arms
                entry["paired_vs_d12"] = score.paired_comparison(
                    grouped[primary], grouped[D12], additional_arms=tuple(grouped[name] for name in additional),
                )
            result[arm] = entry
        return result

    keys = sorted(ref_keys)
    return {
        "paired_cases_per_arm": expected_cases,
        "acceptance_spec": spec.to_dict(),
        "bootstrap": {"cluster_field": "episode_name", "clusters": score.EXPECTED_CLUSTERS,
                      "n_boot": score.N_BOOT, "seed": score.BOOTSTRAP_SEED},
        "energy_note": "Normalized energy per meter uses commanded thrust as a proxy. Shipboard electrical consumption requires voltage and current sensors.",
        "pooling": "Descriptive metrics and bootstrapped peak percentiles pool all three policy-seed runs per case. "
                   "Paired RMSE averages the three seed results within each case, then resamples route clusters.",
        "arms": scope(keys, bootstrap=True),
        "route_families": {family: scope([key for key in keys if grouped[D12][key]["maneuver"] == family],
                                        bootstrap=False) for family in families},
    }


def render(title, doc):
    spec = MissionAcceptanceSpec(**doc.get("acceptance_spec", {}))
    lines = [f"# {title}", "", doc["energy_note"], "", doc["pooling"], "",
             "Paired differences use arm minus D12 in mm. Negative cluster differences indicate improvement. "
             "The 95% percentile intervals use 10,000 paired draws over 12 route clusters, with seed 42.", "",
             f"Task completion requires at least {spec.min_task_completion_fraction:.2%} path completion. "
             "Task and corridor rates use episodes with classifiable results. n/a indicates unavailable telemetry.", ""]
    if "parity" in doc:
        p = doc["parity"]
        lines.extend([f"Baseline archive reuse: **{'yes' if p['reused'] else 'no'}**. "
                      f"Archive counts: {p['archive_counts']}. "
                      f"{sum(row['passed'] for row in p['spot_checks'])}/18 parity rows passed.", ""])
    if "nominal_trackability" in doc:
        runs = doc["nominal_trackability"]
        passed = sum(nominal_trackability_passed(row, spec) for row in runs)
        lines.extend([f"Nominal D12 trackability **{passed}/{len(runs)}** met the run, monotonic-window, and "
                      f"{spec.min_nominal_completion_fraction:.2%} path-completion requirements. "
                      f"Solver failures totaled {sum(row['solver_failures'] for row in runs)}.", ""])

    def table(entries):
        lines.extend([
            "| Arm | Episodes | RMSE mm | RMSE Δ vs D12 [95% CI] | Clusters − / + / 0 | Peak P95 / P99 / max mm |"
            " Peak P95 Δ [95% CI] | Peak P99 Δ [95% CI] | >0.25 m (s / %) | >0.30 m (s / %) | >0.50 m (s / %) |"
            " Progress m | Norm. energy/m | Solver failures | Run completed % (<3m, 0 fail) | Task completed % |"
            f" {score.corridor_label(spec)} | Path completion mean / min |",
            "| --- |" + " ---: |" * 17,
        ])
        for arm, row in entries.items():
            if arm == ABLATION and len(entries) > 1:
                continue
            delta = row.get("paired_vs_d12")
            ci, p95_ci, p99_ci = (
                "—" if delta is None else score.format_delta(delta, field, interval)
                for field, interval in (("mean_difference_mm", "ci95_mm"), ("peak_p95_diff_mm", "peak_p95_ci95_mm"),
                                        ("peak_p99_diff_mm", "peak_p99_ci95_mm"))
            )
            counts = "—" if delta is None else (
                f"{delta['improved_clusters']} / {delta['worsened_clusters']} / {delta['tied_clusters']}")
            peak = row["episode_cross_track_max_mm"]
            durations = " | ".join(
                f"{x['mean_s']:.3f} / {x['episode_fraction_gt_zero']:.2%}" if isinstance(x, dict) else "n/a"
                for x in row["corridor_exceedance"].values()
            )
            lines.append(
                f"| `{arm}` | {row['cases']} | {row['mean_episode_cross_track_rmse_mm']:.3f} | {ci} | {counts} | "
                f"{peak['p95']:.3f} / {peak['p99']:.3f} / {peak['max']:.3f} | {p95_ci} | {p99_ci} | {durations} | "
                f"{row['mean_along_track_progress_m']:.3f} | {row['mean_energy_per_meter_speed_norm']:.4f} | "
                f"{row['total_solver_failures']} | {score.format_rate(row['run_completion_rate'])} | "
                f"{score.format_rate(row.get('task_completion_rate'))} | "
                f"{score.format_rate(row['corridor_compliance_rate'])} | "
                f"{score.format_rate(row.get('mean_path_completion_fraction'))} / "
                f"{score.format_rate(row.get('min_path_completion_fraction'))} |"
            )
        lines.extend(score.render_excursion_table({arm: row for arm, row in entries.items()
                                                  if arm != ABLATION or len(entries) == 1}))
        lines.append("")

    table(doc["arms"])
    if ABLATION in doc["arms"]:
        lines.extend(["## Secondary ablation", ""])
        table({ABLATION: doc["arms"][ABLATION]})
    for family, entries in doc["route_families"].items():
        lines.extend([f"## {family}", ""])
        table(entries)
    if paired := doc.get("ep50_ep51"):
        lines.extend(["## Manifest-plant paired cases, seed offset 0", "",
                      "Each cell gives RMSE / peak CTE in mm, followed by RMSE difference from D12 in mm.", "",
                      "| Episode | Regime | " + " | ".join(paired[0]["arms"]) + " |",
                      "|---|---|" + "---:|" * len(paired[0]["arms"])])
        for case in paired:
            cells = " | ".join(f"{r['rmse_mm']:.3f} / {r['peak_mm']:.3f} ({r['rmse_delta_vs_d12_mm']:+.3f})"
                               for r in case["arms"].values())
            lines.append(f"| {case['episode_name'].split('_', 2)[1]} | {case['regime']} | {cells} |")
        lines.append("")
    return "\n".join(lines)


def publish(out, stem, title, doc):
    score.write_artifact(out / f"{stem}.json", json.dumps(doc, indent=2, allow_nan=False) + "\n")
    score.write_artifact(out / f"{stem}.md", render(title, doc))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args()
    benchmark = ab._load_benchmark()
    from calibrate_phase_b import hydro_params

    out = score.prepare_output_dir(args.out)
    snapshots, provenance = locked_inputs(out, benchmark)
    hydro = hydro_params(benchmark.robustness._read_json(ab.CONTRACT))
    episodes = benchmark.expand_seed_episodes(benchmark.heldout_base_episodes())
    tasks = [make_task(benchmark, ep, profile, regime, arm, snapshots)
             for ep, profile, regime, arm in product(episodes, benchmark.PROFILES, benchmark.REGIMES, ARMS)]
    if len(tasks) != score.EXPECTED_CASES * len(ARMS):
        raise ValueError("Invalid heldout schedule")
    progress = out / "heldout_648_progress.jsonl"
    provenance.update(
        source_files=[artifact(ab.LEARNING / name) for name in (
            Path(__file__).name, "eval_v9_post_audit_ab.py", "eval_horizon_ppo_v9_benchmark.py",
            "eval_robustness_ablation.py", "fusion_controller.py", "fusion_solver.py",
            "maneuver_reference.py", "closed_loop_metrics.py", "audit_v9_scorecard.py", "acceptance_metrics.py",
        )],
        manifest_plants=[artifact(Path(path)) for path in sorted({ep["plant_model_file"] for ep in episodes})],
        worker_count={"max_workers": MAX_WORKERS, "host_cpu_count": os.cpu_count(),
                      "affinity_cpu_count": len(os.sched_getaffinity(0))},
    )
    with ProcessPoolExecutor(max_workers=MAX_WORKERS, mp_context=multiprocessing.get_context("spawn"),
                             initializer=ab._load_benchmark) as pool:
        cache, parity = parity_check(pool, benchmark, episodes, snapshots, hydro)
        print(f"Baseline parity: {sum(x['passed'] for x in parity['spot_checks'])}/18, reuse={parity['reused']}",
              flush=True)
        signature = {**provenance, "baseline_reuse": parity["archive"] if cache else None}
        rows = benchmark._run_resumable(
            pool, progress, tasks, partial(run_heldout, cached=cache), ab._record_key, signature, hydro,
        )
        provenance["worker_count"]["pool_processes"] = len(pool._processes)
    provenance["worker_count"]["observed_worker_pids"] = sorted({r["worker_pid"] for r in rows if "worker_pid" in r})
    doc = summarize(rows, ARMS, score.EXPECTED_CASES)
    selected = defaultdict(dict)
    for row in rows:
        if (row["seed_offset"] == 0 and row["profile"] == "manifest" and row["regime"] in SPOT_REGIMES
                and row["episode_name"].startswith(SPOT_PREFIXES)):
            selected[row["episode_name"], row["regime"]][row["arm"]] = row
    paired = []
    for (episode_name, regime), entries in selected.items():
        arm_rows = {arm: {**entries[arm]} for arm in ARMS}
        arm_rows[MEAN3] = {field: float(np.mean([entries[arm][field] for arm in PRIMARY]))
                           for field in (score.RMSE, score.PEAK)}
        paired.append({"episode_name": episode_name, "regime": regime, "arms": {
            arm: {"rmse_mm": 1000 * r[score.RMSE], "peak_mm": 1000 * r[score.PEAK],
                  "rmse_delta_vs_d12_mm": 1000 * (r[score.RMSE] - entries[D12][score.RMSE])}
            for arm, r in arm_rows.items()
        }})
    doc.update(provenance=provenance, parity=parity, progress=artifact(progress), ep50_ep51=paired)
    publish(out, "heldout_648_scorecard", "WO-5b 648-case heldout scorecard", doc)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
