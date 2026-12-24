#!/usr/bin/env python3
"""Build a paired scorecard from the sealed v9 and c02 Suite A/B rows."""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

import numpy as np

from acceptance_metrics import MissionAcceptanceSpec, classify_episode_acceptance, corridor_within_limits, threshold_tag


ARCHIVE_ROOT = Path(
    "/home/trevor/MPC/03_方案A_研发全周期产物库/08_后续研发与新批次产物"
)
V9_ARCHIVE = ARCHIVE_ROOT / "scheme_A_oe_paper_v9_horizon_ppo_work"
V8_ARCHIVE = ARCHIVE_ROOT / "scheme_A_oe_paper_v8_adaptive_gp_nmpc_work"
DEFAULT_AB_JSONL = V9_ARCHIVE / "d2_eval/progress_d2_suite_ab.jsonl"
DEFAULT_C02_JSONL = V8_ARCHIVE / "eval/progress_suite_ab.jsonl"
DEFAULT_OUT_DIR = ARCHIVE_ROOT / "scheme_A_v9_post_audit_work/wo_00_baseline"

C02 = "adaptive_gp_dob_nmpc"
D12 = "d12_analytic"
V9_S42 = "v9_s42_best_cte"
V9_SEED_ARMS = tuple(f"v9_s{seed}_best_cte" for seed in (42, 101, 202, 303, 404))
REQUIRED_ARMS = (C02, D12, V9_S42)
COMPARISONS = ((V9_S42, D12), (V9_S42, C02), (D12, C02))
EXPECTED_CASES = 648
EXPECTED_CLUSTERS = 12
SUITE_AB_TICKS = 301  # The original sealed Suite A/B rows omit the planned tick count.
N_BOOT = 10_000
BOOTSTRAP_SEED = 42
RMSE = "cross_track_rmse_m"
PEAK = "cross_track_max_m"
PROGRESS = "along_track_progress_m"
ENERGY = "energy_per_meter_speed_norm"
TV = "tv_per_step"
DURATION_FIELDS = ("cte_exceed_s_025", "cte_exceed_s_030", "cte_exceed_s_050")
MISSING_DURATION = "n/a_in_sealed_jsonl"
CaseKey = tuple[str, str, str, int, int]


def read_suite_rows(path: Path):
    """Yield Suite A/B rows after any leading progress-file signatures."""
    reading_rows = False
    with path.open(encoding="utf-8") as file:
        for line in file:
            if not line.strip():
                continue
            row = json.loads(line)
            if not reading_rows and row.keys() == {"signature"}:
                continue
            reading_rows = True
            yield row


def case_key(row: dict) -> CaseKey:
    return (
        row["profile"],
        row["regime"],
        row["episode_name"],
        int(row["seed_offset"]),
        int(row["seed"]),
    )


def prepare_output_dir(path: Path, *, protect_frozen_work_orders: bool = False) -> Path:
    out = path.resolve()
    protected = (V9_ARCHIVE, V8_ARCHIVE, Path("/home/trevor/scheme_a/worktrees/usv_scheme_a_wt"))
    if (any(out.is_relative_to(root.resolve()) for root in protected)
            or (protect_frozen_work_orders and any(re.fullmatch(r"wo_0[0-7](?:_.*)?", part) for part in out.parts))):
        raise ValueError(f"Output directory is inside a sealed archive: {out}")
    out.mkdir(parents=True, exist_ok=True)
    return out


def write_artifact(path: Path, content: str) -> None:
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(content)
            file.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def load_paired_arms(ab_jsonl: Path, c02_jsonl: Path) -> tuple[dict[str, dict[CaseKey, dict]], Path]:
    by_arm: dict[str, dict[CaseKey, dict]] = defaultdict(dict)
    for row in read_suite_rows(ab_jsonl):
        arm = row["arm"]
        if arm in REQUIRED_ARMS or re.fullmatch(r"v9_s\d+_best_cte", arm):
            key = case_key(row)
            if key in by_arm[arm]:
                raise ValueError(f"Duplicate {arm} case in {ab_jsonl}: {key}")
            by_arm[arm][key] = row

    c02_source = ab_jsonl
    if C02 not in by_arm:
        c02_source = c02_jsonl
        for row in read_suite_rows(c02_jsonl):
            if row["arm"] == C02:
                key = case_key(row)
                if key in by_arm[C02]:
                    raise ValueError(f"Duplicate {C02} case in {c02_jsonl}: {key}")
                by_arm[C02][key] = row

    reference_keys = set(by_arm[D12])
    for arm in REQUIRED_ARMS:
        if arm not in by_arm:
            raise ValueError(f"Missing required arm: {arm}")
    for arm, rows in by_arm.items():
        if len(rows) != EXPECTED_CASES:
            raise ValueError(f"{arm} has {len(rows)} unique cases, expected {EXPECTED_CASES}")
        keys = set(rows)
        if keys != reference_keys:
            raise ValueError(
                f"{arm} has {len(reference_keys - keys)} missing and "
                f"{len(keys - reference_keys)} extra cases relative to {D12}"
            )
    order = (*REQUIRED_ARMS, *sorted(set(by_arm) - set(REQUIRED_ARMS)))
    return {arm: by_arm[arm] for arm in order}, c02_source


def metric_values(rows: list[dict], field: str) -> np.ndarray:
    values = np.asarray([row[field] for row in rows], dtype=np.float64)
    if not np.all(np.isfinite(values)):
        raise ValueError(f"Nonfinite or missing values for {field}")
    return values


def _acceptance_summary(rows: list[dict], spec: MissionAcceptanceSpec) -> dict:
    decisions = [classify_episode_acceptance({"expected_ticks": row.get("ticks", SUITE_AB_TICKS), **row}, spec)
                 for row in rows]
    run_count = sum(result["run_completed"] for result in decisions)
    summary = {"run_completion_count": run_count, "run_completion_rate": run_count / len(rows)}

    completion = [(row.get("path_completion_fraction"), result["task_completed"])
                  for row, result in zip(rows, decisions, strict=True)]
    observed = [(fraction, passed) for fraction, passed in completion
                if fraction is not None and math.isfinite(fraction)]
    if observed:
        fractions, passes = zip(*observed)
        summary.update(
            path_completion_observed_count=len(observed),
            task_completion_count=sum(passes), task_completion_rate=sum(passes) / len(observed),
            mean_path_completion_fraction=math.fsum(fractions) / len(fractions),
            min_path_completion_fraction=min(fractions),
        )

    # A failed run cannot pass. For completed runs, a legacy row with missing corridor
    # telemetry is excluded from the observed denominator.
    corridor = [result["corridor_compliant"] for row, result in zip(rows, decisions, strict=True)
                if not result["run_completed"] or corridor_within_limits(row, spec) is not None]
    summary.update(
        corridor_compliance_observed_count=len(corridor),
        corridor_compliance_count=sum(corridor) if corridor else None,
        corridor_compliance_rate=sum(corridor) / len(corridor) if corridor else None,
    )
    return summary


def _excursion_summary(rows: list[dict], threshold_m: float) -> dict | None:
    tag = threshold_tag(threshold_m)
    continuous = [row.get(f"cte_max_cont_exceed_s_{tag}") for row in rows]
    continuous = [value for value in continuous if value is not None and math.isfinite(value)]
    if not continuous:
        return None
    recovery = [row.get(f"cte_recovery_max_s_{tag}") for row in rows]
    recovery = [value for value in recovery if value is not None and math.isfinite(value)]
    return {
        "observed_episodes": len(continuous),
        "mean_max_continuous_exceed_s": math.fsum(continuous) / len(continuous),
        "max_continuous_exceed_s": max(continuous),
        "episodes_with_recovery": len(recovery),
        "mean_recovery_max_s": math.fsum(recovery) / len(recovery) if recovery else None,
        "max_recovery_s": max(recovery, default=None),
        "unrecovered_episodes": sum(row.get(f"cte_unrecovered_{tag}") is True for row in rows),
    }


def summarize_arm(rows: list[dict], d12_energy: float, spec: MissionAcceptanceSpec = MissionAcceptanceSpec()) -> dict:
    peak_mm = 1000.0 * metric_values(rows, PEAK)
    p95, p99 = np.percentile(peak_mm, (95, 99), method="linear")
    durations = {}
    for field in DURATION_FIELDS:
        if any(row.get(field) is None for row in rows):
            durations[field] = MISSING_DURATION
        else:
            values = metric_values(rows, field)
            durations[field] = {
                "mean_s": float(np.mean(values)),
                "episode_fraction_gt_zero": float(np.mean(values > 0)),
            }
    energy = float(np.mean(metric_values(rows, ENERGY)))
    finite_count = sum(row["all_finite"] is True for row in rows)
    excursions = {}
    for threshold in {0.30, spec.corridor_threshold_m}:
        if entry := _excursion_summary(rows, threshold):
            excursions[threshold_tag(threshold)] = entry
    return {
        "cases": len(rows),
        "mean_episode_cross_track_rmse_mm": 1000.0 * float(np.mean(metric_values(rows, RMSE))),
        "episode_cross_track_max_mm": {"p95": float(p95), "p99": float(p99), "max": float(peak_mm.max())},
        "corridor_exceedance": durations,
        "mean_along_track_progress_m": float(np.mean(metric_values(rows, PROGRESS))),
        "mean_energy_per_meter_speed_norm": energy,
        "energy_change_vs_d12_pct": 100.0 * (energy / d12_energy - 1.0),
        "mean_tv_per_step_n": float(np.mean(metric_values(rows, TV))),
        "total_solver_failures": sum(int(row["solver_failures"]) for row in rows),
        "all_finite_count": finite_count,
        "all_finite_rate": finite_count / len(rows),
        **_acceptance_summary(rows, spec),
        "corridor_excursions": excursions,
    }


def _bootstrap_peak_percentiles(peaks: list[np.ndarray], draws: np.ndarray) -> np.ndarray:
    quantiles = (95, 99)
    if len({len(cluster) for cluster in peaks}) != 1:
        return np.array([np.percentile(np.concatenate([peaks[i] for i in draw]), quantiles, method="linear")
                         for draw in draws]).T

    # Batch the balanced panel to bound memory when each cluster contains several policy seeds.
    clusters = np.stack(peaks)
    boot = np.empty((len(quantiles), len(draws)))
    for start in range(0, len(draws), 256):
        batch = draws[start:start + 256]
        pooled = clusters[batch].reshape(len(batch), -1)
        boot[:, start:start + len(batch)] = np.percentile(pooled, quantiles, axis=1, method="linear")
    return boot


def paired_comparison(
    a: dict[CaseKey, dict], b: dict[CaseKey, dict], *, additional_arms: tuple[dict[CaseKey, dict], ...] = (),
) -> dict:
    """Bootstrap paired cluster draws, pooling the raw peaks from every policy seed."""
    arms = (a, *additional_arms)
    clusters: dict[str, list[float]] = defaultdict(list)
    arm_peaks: dict[str, list[dict]] = defaultdict(list)
    reference_peaks: dict[str, list[dict]] = defaultdict(list)
    for key in sorted(a):
        name = key[2]
        arm_rows = [arm[key] for arm in arms]
        case_rmse = math.fsum(row[RMSE] for row in arm_rows) / len(arms)
        clusters[name].append(1000.0 * (case_rmse - float(b[key][RMSE])))
        arm_peaks[name].extend(arm_rows)
        reference_peaks[name].append(b[key])
    names = sorted(clusters)
    if len(names) != EXPECTED_CLUSTERS:
        raise ValueError(f"Expected {EXPECTED_CLUSTERS} episode clusters, found {len(names)}")
    sums = np.array([sum(clusters[name]) for name in names])
    counts = np.array([len(clusters[name]) for name in names])
    draws = np.random.default_rng(BOOTSTRAP_SEED).integers(0, len(names), (N_BOOT, len(names)))
    boot_means = sums[draws].sum(axis=1) / counts[draws].sum(axis=1)
    arm_values, reference_values = (
        [1000.0 * metric_values(peaks[name], PEAK) for name in names]
        for peaks in (arm_peaks, reference_peaks)
    )
    quantiles = (95, 99)
    peak_diff = (np.percentile(np.concatenate(arm_values), quantiles, method="linear")
                 - np.percentile(np.concatenate(reference_values), quantiles, method="linear"))
    boot_peak_diff = (_bootstrap_peak_percentiles(arm_values, draws)
                      - _bootstrap_peak_percentiles(reference_values, draws))
    peak_ci = np.percentile(boot_peak_diff, (2.5, 97.5), axis=1, method="linear").T
    return {
        "mean_difference_mm": float(sums.sum() / counts.sum()),
        "ci95_mm": np.percentile(boot_means, (2.5, 97.5), method="linear").tolist(),
        "improved_clusters": int(np.count_nonzero(sums < 0)),
        "worsened_clusters": int(np.count_nonzero(sums > 0)),
        "tied_clusters": int(np.count_nonzero(sums == 0)),
        "cluster_difference_mm": dict(zip(names, (sums / counts).tolist(), strict=True)),
        "clusters": len(names),
        "peak_p95_diff_mm": float(peak_diff[0]),
        "peak_p95_ci95_mm": peak_ci[0].tolist(),
        "peak_p99_diff_mm": float(peak_diff[1]),
        "peak_p99_ci95_mm": peak_ci[1].tolist(),
    }


def format_rate(rate: float | None) -> str:
    return "n/a" if rate is None else f"{rate:.2%}"


def corridor_label(spec: MissionAcceptanceSpec) -> str:
    if spec.max_corridor_exceed_s is None:
        return f"Corridor <={spec.corridor_threshold_m:.2f}m %"
    return f"Corridor spec ({spec.corridor_threshold_m:.2f}m) %"


def format_delta(delta: dict, field: str, ci_field: str) -> str:
    lo, hi = delta[ci_field]
    return f"{delta[field]:+.3f} [{lo:+.3f}, {hi:+.3f}]"


def render_excursion_table(arms: dict) -> list[str]:
    rows = []
    for arm, summary in arms.items():
        for tag, entry in summary["corridor_excursions"].items():
            mean = entry["mean_recovery_max_s"]
            longest = entry["max_recovery_s"]
            recovery = "n/a" if mean is None else f"{mean:.3f} / {longest:.3f}"
            rows.append(
                f"| `{arm}` | {int(tag) / 100:.2f} | {entry['observed_episodes']}/{summary['cases']} | "
                f"{entry['mean_max_continuous_exceed_s']:.3f} / {entry['max_continuous_exceed_s']:.3f} | "
                f"{recovery} | {entry['episodes_with_recovery']} | {entry['unrecovered_episodes']} |"
            )
    if not rows:
        return []
    return [
        "", "Excursion and recovery durations aggregate each episode’s longest run and longest recovery.", "",
        "| Arm | CTE threshold (m) | Episodes observed | Continuous exceedance mean / max (s) | "
        "Recovery mean / max (s) | Episodes with a recovery | Unrecovered at end |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |", *rows,
    ]


def render_markdown(doc: dict) -> str:
    arms = doc["arms"].copy()
    spec = MissionAcceptanceSpec(**doc.get("acceptance_spec", {}))
    lines = [
        "# WO-0 sealed Suite A/B scorecard",
        "",
        f"- V9 input `{doc['ab_jsonl']}`",
        f"- c02 input `{doc['c02_source_jsonl']}`",
        f"- {EXPECTED_CASES} paired cases per arm and {EXPECTED_CLUSTERS} episode clusters."
        " Peak percentiles use NumPy's linear method.",
        "",
    ]
    if pool := doc.get("v9_5seed_pooled"):
        arms["v9_5seed_pooled"] = pool["summary"]
        lines.extend([
            "The five-seed row pools all 3,240 seed-by-case results."
            " Its tail metrics use the individual episode peaks.",
            "",
        ])
    lines.extend([
        "| Arm | Cases | Mean episode RMSE (mm) | Peak P95 (mm) | Peak P99 (mm) | Peak max (mm) |"
        " Mean progress (m) | Mean normalized energy/m | Energy Δ vs D12 | Mean TV/step (N) |"
        " Solver failures | All finite | Run completed % (<3m, 0 fail) | Task completed % |"
        f" {corridor_label(spec)} | Path completion mean / min |",
        "| --- |" + " ---: |" * 15,
    ])
    for arm, row in arms.items():
        peak = row["episode_cross_track_max_mm"]
        lines.append(
            f"| `{arm}` | {row['cases']} | {row['mean_episode_cross_track_rmse_mm']:.3f} |"
            f" {peak['p95']:.3f} | {peak['p99']:.3f} | {peak['max']:.3f} |"
            f" {row['mean_along_track_progress_m']:.3f} | {row['mean_energy_per_meter_speed_norm']:.3f} |"
            f" {row['energy_change_vs_d12_pct']:+.2f}% | {row['mean_tv_per_step_n']:.4f} |"
            f" {row['total_solver_failures']} | {row['all_finite_count']}/{row['cases']}"
            f" ({row['all_finite_rate']:.2%}) | {format_rate(row['run_completion_rate'])} |"
            f" {format_rate(row.get('task_completion_rate'))} | {format_rate(row['corridor_compliance_rate'])} |"
            f" {format_rate(row.get('mean_path_completion_fraction'))} /"
            f" {format_rate(row.get('min_path_completion_fraction'))} |"
        )
    lines.extend([
        "",
        "## Paired differences in mean episode RMSE and peak CTE (mm)",
        "",
        f"The 95% CIs use {N_BOOT:,} bootstrap draws of whole episode-name clusters with seed"
        f" {BOOTSTRAP_SEED}. An improved cluster has lower mean RMSE for the first arm.",
        "",
        "| First arm − second arm | Mean RMSE Δ [95% CI] | Improved clusters |"
        " Peak P95 Δ [95% CI] | Peak P99 Δ [95% CI] |",
        "| --- | ---: | ---: | ---: | ---: |",
    ])
    for comparison, row in doc["paired_comparisons"].items():
        lines.append(
            f"| `{comparison}` | {format_delta(row, 'mean_difference_mm', 'ci95_mm')} |"
            f" {row['improved_clusters']}/{row['clusters']} |"
            f" {format_delta(row, 'peak_p95_diff_mm', 'peak_p95_ci95_mm')} |"
            f" {format_delta(row, 'peak_p99_diff_mm', 'peak_p99_ci95_mm')} |"
        )
    lines.extend([
        "",
        "## Corridor exceedance",
        "",
        "Each cell gives mean duration in seconds and the percentage of episodes with a positive duration.",
        "",
        "| Arm | CTE > 0.25 m | CTE > 0.30 m | CTE > 0.50 m |",
        "| --- | ---: | ---: | ---: |",
    ])
    for arm, row in arms.items():
        cells = [
            f"{entry['mean_s']:.3f} s / {entry['episode_fraction_gt_zero']:.2%}"
            if isinstance(entry, dict) else f"`{entry}`"
            for entry in row["corridor_exceedance"].values()
        ]
        lines.append(f"| `{arm}` | " + " | ".join(cells) + " |")
    lines.extend(render_excursion_table(arms))
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ab-jsonl", type=Path, default=DEFAULT_AB_JSONL)
    parser.add_argument("--c02-jsonl", type=Path, default=DEFAULT_C02_JSONL)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    args = parser.parse_args()

    by_arm, c02_source = load_paired_arms(args.ab_jsonl, args.c02_jsonl)
    d12_energy = float(np.mean(metric_values(list(by_arm[D12].values()), ENERGY)))
    doc = {
        "ab_jsonl": str(args.ab_jsonl.resolve()),
        "c02_source_jsonl": str(c02_source.resolve()),
        "bootstrap": {"cluster_field": "episode_name", "n_boot": N_BOOT, "seed": BOOTSTRAP_SEED},
        "peak_percentile_method": "linear",
        "acceptance_spec": MissionAcceptanceSpec().to_dict(),
        "arms": {
            arm: summarize_arm(list(rows.values()), d12_energy) for arm, rows in by_arm.items()
        },
        "paired_comparisons": {
            f"{first} - {second}": paired_comparison(by_arm[first], by_arm[second])
            for first, second in COMPARISONS
        },
    }
    if all(arm in by_arm for arm in V9_SEED_ARMS):
        pooled_rows = [row for arm in V9_SEED_ARMS for row in by_arm[arm].values()]
        doc["v9_5seed_pooled"] = {
            "seed_arms": V9_SEED_ARMS,
            "summary": summarize_arm(pooled_rows, d12_energy),
        }

    out = prepare_output_dir(args.out_dir)
    write_artifact(out / "sealed_scorecard.json", json.dumps(doc, indent=2, allow_nan=False) + "\n")
    write_artifact(out / "sealed_scorecard.md", render_markdown(doc))
    print(f"Verified {EXPECTED_CASES} paired cases per arm across {len(by_arm)} arms")
    print(out / "sealed_scorecard.md")


if __name__ == "__main__":
    main()
