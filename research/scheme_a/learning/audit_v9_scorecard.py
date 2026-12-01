#!/usr/bin/env python3
"""Build a paired scorecard from the sealed v9 and c02 Suite A/B rows."""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

import numpy as np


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


def prepare_output_dir(path: Path) -> Path:
    out = path.resolve()
    if any(out.is_relative_to(archive.resolve()) for archive in (V9_ARCHIVE, V8_ARCHIVE)):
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


def summarize_arm(rows: list[dict], d12_energy: float) -> dict:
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
    }


def paired_comparison(a: dict[CaseKey, dict], b: dict[CaseKey, dict]) -> dict:
    clusters: dict[str, list[float]] = defaultdict(list)
    for key in sorted(a):
        clusters[key[2]].append(1000.0 * (float(a[key][RMSE]) - float(b[key][RMSE])))
    names = sorted(clusters)
    if len(names) != EXPECTED_CLUSTERS:
        raise ValueError(f"Expected {EXPECTED_CLUSTERS} episode clusters, found {len(names)}")
    sums = np.array([sum(clusters[name]) for name in names])
    counts = np.array([len(clusters[name]) for name in names])
    draws = np.random.default_rng(BOOTSTRAP_SEED).integers(0, len(names), (N_BOOT, len(names)))
    boot_means = sums[draws].sum(axis=1) / counts[draws].sum(axis=1)
    return {
        "mean_difference_mm": float(sums.sum() / counts.sum()),
        "ci95_mm": np.percentile(boot_means, (2.5, 97.5), method="linear").tolist(),
        "improved_clusters": int(np.count_nonzero(sums < 0)),
        "clusters": len(names),
    }


def render_markdown(doc: dict) -> str:
    arms = doc["arms"].copy()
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
        " Solver failures | All finite |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for arm, row in arms.items():
        peak = row["episode_cross_track_max_mm"]
        lines.append(
            f"| `{arm}` | {row['cases']} | {row['mean_episode_cross_track_rmse_mm']:.3f} |"
            f" {peak['p95']:.3f} | {peak['p99']:.3f} | {peak['max']:.3f} |"
            f" {row['mean_along_track_progress_m']:.3f} | {row['mean_energy_per_meter_speed_norm']:.3f} |"
            f" {row['energy_change_vs_d12_pct']:+.2f}% | {row['mean_tv_per_step_n']:.4f} |"
            f" {row['total_solver_failures']} | {row['all_finite_count']}/{row['cases']}"
            f" ({row['all_finite_rate']:.2%}) |"
        )
    lines.extend([
        "",
        "## Paired differences in mean episode RMSE",
        "",
        f"The 95% CIs use {N_BOOT:,} bootstrap draws of whole episode-name clusters with seed"
        f" {BOOTSTRAP_SEED}. An improved cluster has lower mean RMSE for the first arm.",
        "",
        "| First arm − second arm | Mean Δ (mm) | 95% CI (mm) | Improved clusters |",
        "| --- | ---: | ---: | ---: |",
    ])
    for comparison, row in doc["paired_comparisons"].items():
        lo, hi = row["ci95_mm"]
        lines.append(
            f"| `{comparison}` | {row['mean_difference_mm']:+.3f} |"
            f" [{lo:+.3f}, {hi:+.3f}] | {row['improved_clusters']}/{row['clusters']} |"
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
