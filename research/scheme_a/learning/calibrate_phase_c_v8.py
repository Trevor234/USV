#!/usr/bin/env python3
"""Select a WP-C2 PPO checkpoint and authority using only Phase C calibration cases."""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict, dataclass, replace
import fcntl
import hashlib
from itertools import product
import json
import multiprocessing
import os
from pathlib import Path
from statistics import mean, stdev
from tempfile import gettempdir
from typing import BinaryIO

from calibrate_phase_b import E2_V2, NORM_ENERGY_KEY, _normalized_energy, hydro_params
import eval_robustness_ablation as robustness

SEEDS = (42, 101, 202, 303, 404)
SEED_OFFSETS = (0, 1, 2)
AUTHORITIES = (0.005, 0.01, 0.02)
CHECKPOINT_AUTHORITY = 0.01
CHECKPOINT_REGIMES = ("R0_clean", "R4_combined_nominal")
REGIMES = ("R0_clean", "R2_wrench_strong", "R4_combined_nominal", "R5_combined_harsh")
BASELINE = "gp_dob_nmpc"
BASE_ARM = robustness.ARMS[BASELINE]
POOLED = "Pooled"
CONTRACT_SHA256 = "bf413e6903cf59e8b9def3157d78c6edc223b474c3ee93974a492888016c2452"
CTE = "cross_track_rmse_m"
ENERGY = "energy_per_meter"
TV = "tv_per_step"
MAX_TV_RATIO = 1.02
MAX_SOLVER_MS = 1.5
MAX_CTE_P = 0.01
METRICS = (CTE, ENERGY, NORM_ENERGY_KEY, TV, "along_track_progress_m",
           "signed_surge_error_mps", "opposing_thrust_fraction", "solver_ms_mean")
PAIRED_METRICS = (CTE, ENERGY, NORM_ENERGY_KEY)


@dataclass(frozen=True)
class Checkpoint:
    seed: int
    name: str
    onnx: Path

    @property
    def manifest(self) -> Path:
        return self.onnx.with_suffix(".manifest.json")

    def arm(self, authority: float, smooth_gate: bool = True) -> robustness.Arm:
        gate = "smooth_gate" if smooth_gate else "no_gate"
        return replace(
            BASE_ARM, label=f"v8_s{self.seed}_{self.name}_l{authority:g}_{gate}",
            onnx=self.onnx, lambda_pi=authority, gate_mode="smooth_c1",
            ppo_predict_1tick=True, ppo_smooth_gate=smooth_gate,
        )


def discover_checkpoints(root: Path) -> dict[int, list[Checkpoint]]:
    checkpoints = {}
    for seed in SEEDS:
        run = root / "rl_models" / f"v8_fusion_dob_s{seed}"
        checkpoints[seed] = []
        for name in ("s4_dr", "best"):
            folder = run / name
            onnx = folder / "policy_physical_n.onnx"
            checkpoint = Checkpoint(seed, name, onnx)
            if name == "best" and not (
                onnx.exists() or checkpoint.manifest.exists()
                or ((folder / "vecnormalize.pkl").is_file() and (
                    (folder / "model.zip").is_file() or (folder / "best_model.zip").is_file()
                ))
            ):
                continue
            if not onnx.is_file() or not checkpoint.manifest.is_file():
                raise FileNotFoundError(f"Missing policy export or manifest in {folder}")
            checkpoints[seed].append(checkpoint)
    return checkpoints


def calibration_episodes() -> list[dict]:
    manifest = robustness._read_json(robustness.SPLIT_MANIFEST)
    rows = sorted(
        (ep for ep in manifest["episodes"] if ep["split"] == "calibration"),
        key=lambda ep: ep["episode_name"],
    )
    if len(rows) != 12 or len({ep["episode_name"] for ep in rows}) != 12:
        raise ValueError("WP-C2 requires 12 distinct calibration episodes")
    return [
        {**ep, "seed": int(ep["seed"]) + 10000 * offset, "seed_offset": offset}
        for offset, ep in product(SEED_OFFSETS, rows)
    ]


def case_key(row: dict) -> tuple[str, str, int]:
    return row["regime"], row["episode_name"], row["seed_offset"]


def index_cases(rows: list[dict]) -> dict[tuple, dict]:
    cases = {case_key(row): row for row in rows}
    if len(cases) != len(rows):
        raise ValueError("duplicate calibration case")
    return cases


def matched_cases(arms: list[list[dict]]) -> list[tuple[dict, ...]]:
    indexes = [index_cases(rows) for rows in arms]
    keys = sorted(indexes[0])
    if not keys or any(index.keys() != indexes[0].keys() for index in indexes[1:]):
        raise ValueError("calibration case sets must match exactly")
    cases = [tuple(index[key] for index in indexes) for key in keys]
    if any(len({row["seed"] for row in pair}) != 1 for pair in cases):
        raise ValueError("calibration case RNG seeds must match")
    return cases


def ensemble_cases(seed_runs: dict[int, list[dict]]) -> list[dict]:
    """Average the five policies on each shared case before paired inference."""
    if set(seed_runs) != set(SEEDS):
        raise ValueError("the ensemble requires all five PPO seeds")
    rows = []
    for case in matched_cases([seed_runs[seed] for seed in SEEDS]):
        first = case[0]
        row = {key: first[key] for key in ("regime", "episode_name", "seed_offset", "seed")}
        row.update(
            arm="v8_ensemble",
            success=all(run["success"] for run in case),
            solver_failures=sum(run["solver_failures"] for run in case),
        )
        for metric in METRICS:
            values = [run[metric] for run in case]
            row[metric] = mean(values) if None not in values else None
        rows.append(row)
    return rows


def aggregate(rows: list[dict]) -> dict:
    """Aggregate episode metrics, keeping the total number of failed solver ticks."""
    result = {
        "episodes": len(rows),
        "success_pct": 100.0 * sum(row["success"] for row in rows) / len(rows),
        "solver_failure_ticks": sum(row["solver_failures"] for row in rows),
    }
    for metric in METRICS:
        values = [row[metric] for row in rows if row[metric] is not None]
        result[metric] = mean(values) if values else None
    return result


def summarize(rows: list[dict], baseline: list[dict]) -> dict:
    cases = matched_cases([rows, baseline])
    paired = {}
    for metric in PAIRED_METRICS:
        values = [(a[metric], b[metric]) for a, b in cases if a[metric] is not None and b[metric] is not None]
        paired[metric] = {"n": 0} if not values else robustness.paired_wilcoxon_and_bootstrap(
            *zip(*values), n_boot=robustness.BOOTSTRAP_SAMPLES, seed=robustness.BOOTSTRAP_SEED,
        )
    return {"metrics": aggregate(rows), "paired": paired}


def by_scope(rows: list[dict], baseline: list[dict], regimes: tuple[str, ...] = REGIMES) -> dict:
    summaries = {POOLED: summarize(rows, baseline)}
    for regime in regimes:
        summaries[regime] = summarize(
            [row for row in rows if row["regime"] == regime],
            [row for row in baseline if row["regime"] == regime],
        )
    return summaries


def spread(values: list[float | None]) -> dict:
    if None in values:
        return {"mean": None, "std": None}
    return {"mean": mean(values), "std": stdev(values)}


def group_summary(runs: dict[int, list[dict]], baseline: list[dict]) -> dict:
    seed_summaries = {seed: by_scope(rows, baseline) for seed, rows in runs.items()}
    cases = ensemble_cases(runs)
    ensemble = by_scope(cases, baseline)
    between_seed = {}
    for scope in (POOLED, *REGIMES):
        summaries = [seed_summaries[seed][scope] for seed in SEEDS]
        between_seed[scope] = {
            "metrics": {
                metric: spread([doc["metrics"][metric] for doc in summaries])
                for metric in (*METRICS, "success_pct", "solver_failure_ticks")
            },
            "paired_mean_diffs": {
                metric: spread([doc["paired"][metric].get("mean_diff") for doc in summaries])
                for metric in PAIRED_METRICS
            },
        }
    # The four regimes reuse the 36 episode/offset identifiers. Also report
    # inference after collapsing those regimes to one delta per identifier.
    by_episode = {}
    for arm, ref in matched_cases([cases, baseline]):
        key = arm["episode_name"], arm["seed_offset"]
        by_episode.setdefault(key, []).append((arm[CTE], ref[CTE]))
    complete = [pairs for pairs in by_episode.values() if len(pairs) == len(REGIMES)
                and all(None not in pair for pair in pairs)]
    case_pooled_cte = {"n": 0}
    if complete:
        values, expectations = zip(*[tuple(map(mean, zip(*pairs))) for pairs in complete])
        case_pooled_cte = robustness.paired_wilcoxon_and_bootstrap(
            values, expectations, n_boot=robustness.BOOTSTRAP_SAMPLES, seed=robustness.BOOTSTRAP_SEED,
        )
    return {"seeds": seed_summaries, "v8_ensemble": ensemble, "five_seed_mean_std": between_seed,
            "ensemble_cte_pooled_by_episode_offset": case_pooled_cte}


def safety_checks(metrics: dict) -> dict[str, bool]:
    solver_ms = metrics["solver_ms_mean"]
    return {
        "all_successful": metrics["success_pct"] == 100.0,
        "zero_solver_failures": metrics["solver_failure_ticks"] == 0,
        "solve_mean_below_1p5_ms": solver_ms is not None and solver_ms < MAX_SOLVER_MS,
    }


def deployment_checks(summary: dict, baseline: dict) -> dict[str, bool]:
    metrics, paired = summary["metrics"], summary["paired"]
    cte = paired[CTE]
    return {
        **safety_checks(metrics),
        "pooled_cte_significant": cte["n"] == metrics["episodes"] and (
            cte["mean_diff"] < 0 and cte["bootstrap_ci95_high"] < 0 and cte["wilcoxon_p"] < MAX_CTE_P
        ),
        "raw_energy_non_degrading": paired[ENERGY]["n"] == metrics["episodes"]
        and paired[ENERGY]["mean_diff"] <= 0,
        "normalized_energy_non_degrading": paired[NORM_ENERGY_KEY]["n"] == metrics["episodes"]
        and paired[NORM_ENERGY_KEY]["mean_diff"] <= 0,
        "tv_within_2_pct": None not in (metrics[TV], baseline[TV])
        and metrics[TV] <= MAX_TV_RATIO * baseline[TV],
    }


def joint_gain(metrics: dict, baseline: dict) -> float | None:
    """Mean fractional improvement in pooled CTE and raw E/m."""
    if any(None in (metrics[key], baseline[key]) or baseline[key] <= 0 for key in (CTE, ENERGY)):
        return None
    return mean(1.0 - metrics[key] / baseline[key] for key in (CTE, ENERGY))


def checkpoint_rank(name: str, summary: dict, baseline: dict) -> tuple:
    metrics = summary["metrics"]
    gain = joint_gain(metrics, baseline)
    return (
        not all(safety_checks(metrics).values()), -metrics["success_pct"], metrics["solver_failure_ticks"],
        gain is None, -(gain or 0.0), metrics[TV] is None, metrics[TV] or 0.0, name != "s4_dr", name,
    )


def select_primary(groups: dict, baseline: dict) -> dict:
    """Rank eligible smooth-gate authorities and seeds, with a descriptive ablation fallback."""
    ranking = {}
    for authority, group in groups.items():
        ensemble = group["v8_ensemble"][POOLED]
        ranking[authority] = {
            "ensemble_checks": deployment_checks(ensemble, baseline),
            "joint_fractional_gain": joint_gain(ensemble["metrics"], baseline),
            "seed_checks": {
                seed: deployment_checks(scopes[POOLED], baseline) for seed, scopes in group["seeds"].items()
            },
        }
    def authority_rank(authority):
        gain = ranking[authority]["joint_fractional_gain"]
        return gain is None, -(gain or 0.0), authority

    order = sorted(groups, key=authority_rank)
    qualified = [authority for authority in order if all(ranking[authority]["ensemble_checks"].values())]
    for authority in qualified:
        eligible = [seed for seed, checks in ranking[authority]["seed_checks"].items() if all(checks.values())]
        if eligible:
            def seed_rank(seed):
                metrics = groups[authority]["seeds"][seed][POOLED]["metrics"]
                gain = joint_gain(metrics, baseline)
                return metrics[TV], gain is None, -(gain or 0.0), seed

            return {
                "lambda_pi": authority, "seed": min(eligible, key=seed_rank),
                "ablation_lambda_pi": authority, "ranking": ranking,
            }
    return {"lambda_pi": None, "seed": None, "ablation_lambda_pi": (qualified or order)[0], "ranking": ranking}


def _evaluate(
    progress: BinaryIO, saved_runs: dict[tuple, dict], pool: ProcessPoolExecutor, arms: dict[str, robustness.Arm],
    episodes: list[dict], regimes: tuple[str, ...], hydro: dict, label: str,
) -> dict[str, list[dict]]:
    results = {name: [] for name in arms}
    missing = []
    for name, regime, ep in product(arms, regimes, episodes):
        key = name, regime, ep["episode_name"], ep["seed_offset"]
        saved = saved_runs.get(key)
        if saved is None:
            missing.append((key, (ep, name, regime, robustness.DEFAULT_TICKS, "manifest", arms[name])))
        else:
            results[name].append(saved)
    total = len(arms) * len(regimes) * len(episodes)
    print(f"{label}: {total} episodes, {total - len(missing)} reused, {len(missing)} pending", flush=True)
    futures = {pool.submit(robustness._run_task, task, contract_path=E2_V2): key for key, task in missing}
    for done, future in enumerate(as_completed(futures), 1):
        key = futures[future]
        row = future.result()
        if (row["arm"], *case_key(row)) != key:
            raise ValueError("Saved result does not match its calibration task")
        row[NORM_ENERGY_KEY] = _normalized_energy(row, **hydro)
        _append_progress(progress, row)
        saved_runs[key] = row
        results[key[0]].append(row)
        if done % 36 == 0 or done == len(missing):
            print(f"{label}: {done}/{len(missing)} new episodes saved", flush=True)
    return {name: sorted(rows, key=case_key) for name, rows in results.items()}


def _metadata(episodes: list[dict], checkpoints: dict[int, list[Checkpoint]], workers: int) -> dict:
    if robustness.sha256_file(E2_V2) != CONTRACT_SHA256:
        raise ValueError("WP-C2 requires the frozen Energy v2 contract")
    return {
        "split": "calibration",
        "seed_offsets": SEED_OFFSETS, "seed_stride": 10000, "training_seeds": SEEDS,
        "checkpoint_regimes": CHECKPOINT_REGIMES, "regimes": REGIMES, "authorities": AUTHORITIES,
        "ticks": robustness.DEFAULT_TICKS, "dt_s": robustness.DT, "workers": workers,
        "bootstrap_samples": robustness.BOOTSTRAP_SAMPLES, "bootstrap_seed": robustness.BOOTSTRAP_SEED,
        "wrench_and_noise": {regime: robustness.REGIMES[regime] for regime in REGIMES},
        "baseline_arm": asdict(BASE_ARM), "policy_gate_mode": "smooth_c1",
        "policy_predict_1tick": True, "plant_profile_mode": "manifest",
        "eligibility": {"solver_ms_lt": MAX_SOLVER_MS, "pooled_cte_p_lt": MAX_CTE_P,
                        "pooled_tv_ratio_lte": MAX_TV_RATIO, "success_pct": 100, "solver_failures": 0,
                        "cte_ci95_upper_lt": 0, "raw_and_normalized_energy_deltas_lte": 0},
        "calibration_cases": episodes,
        "contract": robustness._artifact(E2_V2), "gp_snapshot": robustness._artifact(robustness.GP_POOLED),
        "native_solver": robustness._artifact(Path(robustness.DEFAULT_LIB_PATH)),
        "plants": {path: robustness._artifact(Path(path)) for path in
                   sorted({ep["plant_model_file"] for ep in episodes})},
        "policies": {
            seed: {ckpt.name: {"onnx": robustness._artifact(ckpt.onnx),
                               "manifest": robustness._artifact(ckpt.manifest)} for ckpt in entries}
            for seed, entries in checkpoints.items()
        },
        "evaluator": robustness._artifact(Path(robustness.__file__)),
        "selection_script": robustness._artifact(Path(__file__).resolve()),
    }


def _append_progress(progress: BinaryIO, record: dict) -> None:
    progress.write((json.dumps(record, allow_nan=False) + "\n").encode())
    progress.flush()
    os.fsync(progress.fileno())


def _load_progress(progress: BinaryIO, metadata: dict) -> dict[tuple, dict]:
    signature = hashlib.sha256(json.dumps(metadata, sort_keys=True, allow_nan=False).encode()).hexdigest()
    progress.seek(0)
    header = progress.readline()
    if not header.endswith(b"\n"):
        progress.truncate(0)
        _append_progress(progress, {"signature": signature})
        return {}
    if json.loads(header) != {"signature": signature}:
        raise ValueError("Calibration inputs changed since this progress log was created")
    saved_runs = {}
    end_of_record = len(header)
    for line in progress:
        if not line.endswith(b"\n"):
            progress.truncate(end_of_record)
            break
        row = json.loads(line)
        key = row["arm"], *case_key(row)
        if key in saved_runs:
            raise ValueError(f"Duplicate calibration result in progress log: {key}")
        saved_runs[key] = row
        end_of_record += len(line)
    return saved_runs


def _write(path: Path, text: str) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def _report(doc: dict) -> str:
    def fmt(value, scale=1.0, digits=4):
        return "—" if value is None else f"{value * scale:.{digits}f}"

    def pm(summary, scale=1.0):
        return f"{fmt(summary['mean'], scale)} ± {fmt(summary['std'], scale)}"

    def table(headers, rows):
        return robustness._md_table(headers, [list(map(str, row)) for row in rows])

    primary = doc["primary"]
    selection = (
        f"Selected **seed {primary['seed']}**, **{primary['checkpoint']}**, "
        f"**λπ = {primary['lambda_pi']:g}**, with the C¹ smooth gate."
        if primary else "No deployment candidate met all pooled eligibility criteria."
    )
    lines = [
        "# WP-C2 v8 calibration selection", "", selection, "",
        "All evaluations use the calibration split, the frozen Energy v2 contract, WF-ESO poles "
        "(0.80, 0.86), Z₂-symmetrized GP and smooth OOD weighting. The full sweep contains 36 cases "
        "per regime and 144 pooled regime-case pairs. Each case matches the baseline's reference, RNG seed, "
        "plant, wrench and navigation-noise settings.", "",
        "CTE is the mean episode CTE RMSE. E/m uses the squared-thrust integral per metre of progress. "
        "E/m norm applies the Phase B surge-speed normalization to each episode. "
        "A successful episode completes with finite states, zero failed solver ticks and maximum CTE below 3 m. "
        "Between-seed standard deviations use the sample formula across five seed summaries. "
        "The ensemble paired test averages the five policies for each matched regime-case before comparing "
        "with GP + DOB-NMPC. Bootstrap intervals use 10,000 resamples. "
        "Wilcoxon p-values are two-sided and unadjusted for calibration selection. "
        "Pooled pairs share references across offsets and regimes. "
        "W/T/L uses a CTE tie tolerance of 0.1 mm.", "",
        "## Checkpoint selection", "",
        "For each seed, the checkpoint comparison uses R0 and R4 at offset 0 and λπ = 0.01. "
        "Successful, solver-safe checkpoints rank first. Ties on safety rank by mean fractional CTE and "
        "E/m gain, then TV/step, then s4_dr.", "",
    ]
    checkpoint_rows = []
    for seed in SEEDS:
        for name, summary in doc["checkpoint_validation"][seed].items():
            values, paired = summary[POOLED]["metrics"], summary[POOLED]["paired"]
            checkpoint_rows.append([
                seed, name, name == doc["selected_checkpoints"][seed], values["episodes"],
                fmt(values[CTE], 1000), fmt(paired[CTE]["mean_diff"], 1000), fmt(values[ENERGY]),
                fmt(values[TV]), fmt(values["success_pct"]), values["solver_failure_ticks"], fmt(values["solver_ms_mean"]),
            ])
    lines.extend([table(["Seed", "Checkpoint", "Selected", "Cases", "CTE (mm)", "ΔCTE (mm)", "E/m",
                         "TV/step", "Success %", "Failures", "Solve (ms)"], checkpoint_rows), "",
                  "## Authority ranking", "",
                  "Authority ranks by the mean fractional reductions in pooled CTE and E/m among eligible "
                  "ensembles with an eligible individual seed. The primary seed ranks by TV/step, "
                  "then by joint gain. The no-gate ablation uses the leading eligible authority, or the "
                  "highest joint gain when no ensemble is eligible.", ""])
    ranking_rows = [
        [f"{authority:g}", fmt(record["joint_fractional_gain"], 100) + "%",
         ", ".join(key for key, passed in record["ensemble_checks"].items() if not passed) or "None",
         ", ".join(str(seed) for seed, checks in record["seed_checks"].items() if all(checks.values())) or "None"]
        for authority, record in doc["selection"]["ranking"].items()
    ]
    lines.extend([table(["λπ", "Joint gain", "Failed ensemble criteria", "Eligible seeds"], ranking_rows), ""])
    case_pooled_rows = []
    for label, group in doc["sweeps"].items():
        cte = group["ensemble_cte_pooled_by_episode_offset"]
        case_pooled_rows.append([
            label, cte["n"], fmt(cte.get("mean_diff"), 1000),
            f"[{fmt(cte.get('bootstrap_ci95_low'), 1000)}, {fmt(cte.get('bootstrap_ci95_high'), 1000)}]",
            f"{cte['wilcoxon_p']:.4g}" if cte["n"] else "—",
        ])
    lines.extend([
        "The pooled sensitivity analysis averages the four regimes for each episode and seed offset.",
        "", table(["Policy", "Paired n", "ΔCTE (mm)", "95% CI (mm)", "Wilcoxon p"], case_pooled_rows), "",
    ])
    for scope in (POOLED, *REGIMES):
        lines.extend([f"## {scope}", ""])
        metric_rows, paired_rows = [], []
        displays = [("GP + DOB-NMPC", doc["baseline"][scope], None, None)]
        for label, group in doc["sweeps"].items():
            spread_by_seed = group["five_seed_mean_std"][scope]
            displays.append((f"{label}, ensemble", group["v8_ensemble"][scope],
                             spread_by_seed["metrics"], spread_by_seed["paired_mean_diffs"]))
            displays.extend((f"{label}, seed {seed}", summary[scope], None, None)
                            for seed, summary in group["seeds"].items())
        fields = [(CTE, 1000), (ENERGY, 1), (NORM_ENERGY_KEY, 1), (TV, 1), ("along_track_progress_m", 1),
                  ("signed_surge_error_mps", 1), ("opposing_thrust_fraction", 1),
                  ("success_pct", 1), ("solver_failure_ticks", 1), ("solver_ms_mean", 1)]
        for label, summary, deviation, delta_deviation in displays:
            values = summary["metrics"]
            metric_rows.append([label, values["episodes"], *[
                pm(deviation[key], scale) if deviation else fmt(values[key], scale) for key, scale in fields
            ]])
            if "paired" in summary:
                paired = summary["paired"]
                cte = paired[CTE]
                deltas = [
                    pm(delta_deviation[key], scale) if delta_deviation else fmt(paired[key].get("mean_diff"), scale)
                    for key, scale in ((CTE, 1000), (ENERGY, 1), (NORM_ENERGY_KEY, 1))
                ]
                paired_rows.append([
                    label, cte["n"], deltas[0],
                    f"[{fmt(cte.get('bootstrap_ci95_low'), 1000)}, {fmt(cte.get('bootstrap_ci95_high'), 1000)}]",
                    f"{cte['wilcoxon_p']:.4g}" if cte["n"] else "—",
                    "/".join(str(cte[key]) for key in ("wins", "ties", "losses")) if cte["n"] else "—",
                    *deltas[1:],
                ])
        lines.extend([
            table(["Policy", "Cases", "CTE (mm)", "E/m", "E/m norm", "TV/step (N)", "Progress (m)",
                   "Signed surge (m/s)", "Opposing thrust fraction", "Success %", "Failures", "Solve (ms)"],
                  metric_rows), "",
            table(["Policy", "Paired n", "ΔCTE (mm)", "95% CI (mm)", "Wilcoxon p", "W/T/L", "ΔE/m", "ΔE/m norm"],
                  paired_rows), "",
        ])
    lines.extend(["## Smooth gate versus no gate", ""])
    comparison = []
    for scope, summary in doc["no_gate_vs_smooth_ensemble"].items():
        cte = summary["paired"][CTE]
        comparison.append([scope, cte["n"], fmt(cte.get("mean_diff"), 1000),
                           f"[{fmt(cte.get('bootstrap_ci95_low'), 1000)}, {fmt(cte.get('bootstrap_ci95_high'), 1000)}]",
                           f"{cte['wilcoxon_p']:.4g}" if cte["n"] else "—",
                           fmt(summary["paired"][ENERGY].get("mean_diff"))])
    lines.extend([f"Matched ensemble differences are no gate minus smooth gate at "
                  f"λπ = {doc['selection']['ablation_lambda_pi']:g}.", "",
                  table(["Scope", "Paired n", "ΔCTE (mm)", "95% CI (mm)", "Wilcoxon p", "ΔE/m"], comparison), ""])
    if primary:
        lines.extend(["## Deployment artifacts", "", f"- ONNX `{primary['onnx']['path']}`",
                      f"- Manifest `{primary['manifest']['path']}`", ""])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=("calibration",), required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--artifacts-dir", type=Path)
    parser.add_argument("--workers", type=int, default=12)
    args = parser.parse_args(argv)
    if args.workers < 1:
        parser.error("--workers must be positive")
    out = args.out.resolve()
    checkpoints = discover_checkpoints((args.artifacts_dir or out / "rl_artifacts").resolve())
    episodes = calibration_episodes()
    metadata = _metadata(episodes, checkpoints, args.workers)
    hydro = hydro_params(robustness._read_json(E2_V2))
    for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ[name] = "1"
    out.mkdir(parents=True, exist_ok=True)
    # Keep the writer lock on a local filesystem. The shared workdir can be SMB.
    lock_id = hashlib.sha256(os.fsencode(out)).hexdigest()
    lock_path = Path(gettempdir()) / f"wp-c2-calibration-{lock_id}.lock"
    with lock_path.open("ab") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with (out / "v8_calibration_progress.jsonl").open("a+b") as progress:
            saved_runs = _load_progress(progress, metadata)
            pool = ProcessPoolExecutor(max_workers=args.workers, mp_context=multiprocessing.get_context("spawn"))
            try:
                result = _run_calibration(progress, saved_runs, pool, checkpoints, episodes, metadata, hydro)
            finally:
                pool.shutdown(cancel_futures=True)
        _write(out / "v8_calibration_selection.json",
               json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False) + "\n")
        _write(out / "v8_calibration_selection.md", _report(result))
    print(f"Completed WP-C2 calibration in {out}", flush=True)
    return 0


def _run_calibration(
    progress: BinaryIO, saved_runs: dict[tuple, dict], pool: ProcessPoolExecutor,
    checkpoints: dict[int, list[Checkpoint]], episodes: list[dict], metadata: dict, hydro: dict,
) -> dict:
    baseline = _evaluate(progress, saved_runs, pool, {BASELINE: BASE_ARM},
                         episodes, REGIMES, hydro, "Baseline")[BASELINE]
    initial_episodes = [ep for ep in episodes if ep["seed_offset"] == 0]
    initial_baseline = [row for row in baseline
                        if row["seed_offset"] == 0 and row["regime"] in CHECKPOINT_REGIMES]
    initial_arms = [ckpt.arm(CHECKPOINT_AUTHORITY) for entries in checkpoints.values() for ckpt in entries]
    initial_runs = _evaluate(
        progress, saved_runs, pool, {arm.label: arm for arm in initial_arms},
        initial_episodes, CHECKPOINT_REGIMES, hydro, "Checkpoint validation",
    )
    checkpoint_validation = {
        seed: {
            ckpt.name: by_scope(initial_runs[ckpt.arm(CHECKPOINT_AUTHORITY).label],
                                initial_baseline, CHECKPOINT_REGIMES)
            for ckpt in entries
        } for seed, entries in checkpoints.items()
    }
    initial_metrics = aggregate(initial_baseline)
    selected = {
        seed: min(entries, key=lambda ckpt: checkpoint_rank(
            ckpt.name, checkpoint_validation[seed][ckpt.name][POOLED], initial_metrics,
        ))
        for seed, entries in checkpoints.items()
    }
    print(f"Calibration checkpoints: { {seed: ckpt.name for seed, ckpt in selected.items()} }", flush=True)

    smooth_runs, smooth = {}, {}
    for authority in AUTHORITIES:
        arms = {seed: ckpt.arm(authority) for seed, ckpt in selected.items()}
        runs = _evaluate(progress, saved_runs, pool, {arm.label: arm for arm in arms.values()},
                         episodes, REGIMES, hydro, f"Smooth gate λπ={authority:g}")
        smooth_runs[authority] = {seed: runs[arm.label] for seed, arm in arms.items()}
        smooth[authority] = group_summary(smooth_runs[authority], baseline)

    selection = select_primary(smooth, aggregate(baseline))
    leading = selection["ablation_lambda_pi"]
    if selection["seed"] is None:
        primary = None
    else:
        seed = selection["seed"]
        ckpt = selected[seed]
        primary = {"seed": seed, "checkpoint": ckpt.name, "lambda_pi": selection["lambda_pi"],
                   "gate_mode": "smooth_c1", **metadata["policies"][seed][ckpt.name]}
    arms = {seed: ckpt.arm(leading, smooth_gate=False) for seed, ckpt in selected.items()}
    runs = _evaluate(progress, saved_runs, pool, {arm.label: arm for arm in arms.values()},
                     episodes, REGIMES, hydro, f"No gate λπ={leading:g}")
    no_gate_runs = {seed: runs[arm.label] for seed, arm in arms.items()}

    baseline_summary = {
        scope: {"metrics": aggregate([row for row in baseline if scope == POOLED or row["regime"] == scope])}
        for scope in (POOLED, *REGIMES)
    }
    return {
        "metadata": metadata, "baseline": baseline_summary,
        "checkpoint_baseline": {"metrics": initial_metrics},
        "checkpoint_validation": checkpoint_validation,
        "selected_checkpoints": {seed: ckpt.name for seed, ckpt in selected.items()},
        "sweeps": {
            **{f"smooth_gate λπ={authority:g}": group for authority, group in smooth.items()},
            f"no_gate λπ={leading:g}": group_summary(no_gate_runs, baseline),
        },
        "no_gate_vs_smooth_ensemble": by_scope(ensemble_cases(no_gate_runs), ensemble_cases(smooth_runs[leading])),
        "selection": selection, "primary": primary,
    }


if __name__ == "__main__":
    raise SystemExit(main())
