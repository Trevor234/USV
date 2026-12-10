#!/usr/bin/env python3
"""Rebuild WO-5b scorecards from the sealed progress logs and companion metadata."""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

from acceptance_metrics import MissionAcceptanceSpec, nominal_trackability_passed, path_completion_fraction
import eval_v9_wo5_heldout as heldout
import eval_v9_unseen_acceptance as unseen
import numpy as np


score = heldout.score
OUT = heldout.OUT.parent / "wo_08_reporting_and_pytest"


def read_archive(stem: str) -> tuple[list[dict], dict]:
    progress = heldout.OUT / f"{stem}_progress.jsonl"
    report = heldout.OUT / f"{stem}_scorecard.json"
    original = json.loads(report.read_text(encoding="utf-8"))
    provenance = heldout.artifact(progress)
    if provenance["sha256"] != original["progress"]["sha256"]:
        raise ValueError(f"Archived progress hash differs from the original scorecard: {progress}")
    original.update(progress=provenance, original_scorecard=heldout.artifact(report))
    return list(score.read_suite_rows(progress)), original


def restore_unseen_completion(rows: list[dict], original: dict, spec: MissionAcceptanceSpec) -> dict:
    lengths = {geometry["route"]: geometry["arc_length_m"] for geometry in original["reference_geometry"]}
    for row in rows:
        row["path_completion_fraction"] = path_completion_fraction(row[score.PROGRESS], lengths[row["episode_name"]])
    for row in original["nominal_trackability"]:
        fraction = path_completion_fraction(row[score.PROGRESS], lengths[row["episode_name"]])
        if fraction is None or not math.isclose(fraction, row["nominal_path_completion_fraction"], abs_tol=1e-12):
            raise ValueError(f"Archived nominal completion mismatch for {row['episode_name']}")
        row["path_completion_fraction"] = fraction
        row["nominal_trackability_passed"] = nominal_trackability_passed(row, spec)
    return next(row for row in original["nominal_trackability"] if row["episode_name"] == "variable_scurve_v3")


def verify_peak_intervals(rows: list[dict], doc: dict) -> None:
    """Cross-check the pooled headline intervals by assembling each draw explicitly."""
    clusters = sorted({row["episode_name"] for row in rows})
    policy_peaks = {name: [] for name in clusters}
    d12_peaks = {name: [] for name in clusters}
    for row in rows:
        if row["arm"] in heldout.PRIMARY:
            policy_peaks[row["episode_name"]].append(1000.0 * row[score.PEAK])
        elif row["arm"] == heldout.D12:
            d12_peaks[row["episode_name"]].append(1000.0 * row[score.PEAK])
    draws = np.random.default_rng(42).integers(len(clusters), size=(10_000, len(clusters)))
    boot = []
    for draw in draws:
        sample = [clusters[index] for index in draw]
        arm = np.concatenate([policy_peaks[name] for name in sample])
        ref = np.concatenate([d12_peaks[name] for name in sample])
        boot.append(np.percentile(arm, (95, 99)) - np.percentile(ref, (95, 99)))
    expected = np.percentile(boot, (2.5, 97.5), axis=0).T
    pooled = doc["arms"][heldout.MEAN3]["paired_vs_d12"]
    np.testing.assert_allclose([pooled["peak_p95_ci95_mm"], pooled["peak_p99_ci95_mm"]], expected,
                               rtol=0.0, atol=1e-9)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    spec = MissionAcceptanceSpec()
    reports = []
    for stem, title, arms, cases, families in (
        ("heldout_648", "WO-5b 648-case heldout scorecard", heldout.ARMS, score.EXPECTED_CASES, ()),
        ("unseen_acceptance", "WO-5b unseen acceptance scorecard", unseen.ARMS, 108, unseen.FAMILIES),
    ):
        rows, original = read_archive(stem)
        if families:
            scurve = restore_unseen_completion(rows, original, spec)
        refreshed = heldout.summarize(rows, arms, cases, families=families, spec=spec)
        if any(refreshed["arms"][arm]["episode_cross_track_max_mm"] != data["episode_cross_track_max_mm"]
               for arm, data in original["arms"].items()):
            raise ValueError(f"Descriptive peak percentiles differ from the original scorecard: {stem}")
        verify_peak_intervals(rows, refreshed)
        reports.append((stem, title, {**original, **refreshed}))

    out = score.prepare_output_dir(OUT, protect_frozen_work_orders=True)
    for stem, title, doc in reports:
        heldout.publish(out, f"{stem}_v2_scorecard", f"{title} (v2 metrics)", doc)
        delta = doc["arms"][heldout.MEAN3]["paired_vs_d12"]
        print(f"{stem} ({doc['paired_cases_per_arm']} cases/arm): {heldout.MEAN3} minus {heldout.D12}")
        print(f"  Peak P95 Δ [95% CI] (mm): {score.format_delta(delta, 'peak_p95_diff_mm', 'peak_p95_ci95_mm')}")
        print(f"  Peak P99 Δ [95% CI] (mm): {score.format_delta(delta, 'peak_p99_diff_mm', 'peak_p99_ci95_mm')}")
    fraction = scurve["path_completion_fraction"]
    gate = "PASS" if scurve["nominal_trackability_passed"] else "FAIL"
    print(f"variable_scurve_v3 nominal D12 completion fraction: {fraction:.16f} ({fraction:.6%}); "
          f"threshold {spec.min_nominal_completion_fraction:.2%}; {gate}")
    print(f"Wrote four scorecard artifacts to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
