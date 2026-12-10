#!/usr/bin/env python3
"""Calibrate the Phase A robustness arms on the calibration split."""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from itertools import product
import json
from math import fsum
import multiprocessing
import os
from pathlib import Path

import eval_robustness_ablation as robustness

DISTURBANCE_REGIMES = ("R1_wrench_mod", "R2_wrench_strong", "R4_combined_nominal", "R5_combined_harsh")
NOISE_REGIMES = ("R3_noise_rtk", "R4_combined_nominal", "R5_combined_harsh")
DOB_REGIMES = tuple(name for name in robustness.REGIMES if name != "R0_clean")
RTI_REGIMES = ("R0_clean", "R2_wrench_strong", "R4_combined_nominal", "R5_combined_harsh")
DOB_GRID = (0.80, 0.84, 0.86, 0.88, 0.90)
LOS_GRID = {
    "lookahead_m": (0.45, 0.85),
    "k_psi": (1.2, 2.1),
    "r_d_max": (0.50, 0.85),
    "k_u": (16.0, 28.0),
    "k_iu": (6.0, 14.0),
    "k_r": (3.0, 6.0),
    "k_ilos": (0.15, 0.65),
}
LOS_REFINEMENT_GRID = {
    "lookahead_m": (0.95, 1.45),
    "k_psi": (1.0, 1.8),
    "r_d_max": (0.85, 1.20),
    "k_u": (16.0, 24.0),
    "k_iu": (6.0, 12.0),
    "k_r": (8.0, 14.0),
    "k_ilos": (0.0, 0.25),
}
FIXED_LOS_GAINS = {"k_ir": 2.0, "k_dr": 0.15}
DOB_MAX_TV_PCT = 3.0
DOB_MAX_REGIME_TV_PCT = 5.0
LOS_MIN_PROGRESS_RATIO = 0.95
# Cap mean noisy-regime variation relative to the existing GP controller.
LOS_MAX_TV_RATIO = 1.50
RTI_MAX_SOLVER_MS = 1.5


def _mean(row: dict, key: str, regimes: tuple[str, ...]) -> float | None:
    values = [row["regimes"][regime][key] for regime in regimes]
    return fsum(values) / len(values) if all(value is not None for value in values) else None


def _pct_change(value: float, baseline: float) -> float:
    return 100.0 * (value / baseline - 1.0)


def _sweep(pool, episodes, arm_name, candidates, regimes):
    tasks = (
        (ep, arm_name, regime, robustness.DEFAULT_TICKS, "manifest", arm)
        for _, arm in candidates for regime in regimes for ep in episodes
    )
    results = iter(pool.map(robustness._run_task, tasks))
    rows = []
    for params, _ in candidates:
        by_regime = {name: [next(results) for _ in episodes] for name in regimes}
        regimes_summary = {}
        for name, runs in by_regime.items():
            values = robustness._aggregate(runs)
            values["solver_ms_max"] = max(
                (run["solver_ms_max"] for run in runs if run["solver_ms_max"] is not None), default=None,
            )
            values["gp_rti_second_pass_ticks"] = sum(run["gp_rti_second_pass_ticks"] for run in runs)
            regimes_summary[name] = values
        rows.append({
            "params": params,
            "successful_episodes": sum(run["success"] for runs in by_regime.values() for run in runs),
            "episodes": len(regimes) * len(episodes),
            "solver_failure_ticks": sum(run["solver_failures"] for runs in by_regime.values() for run in runs),
            "regimes": regimes_summary,
            "runs": by_regime,
        })
        if len(rows) == len(candidates) or len(rows) % 4 == 0:
            print(f"{arm_name}: {len(rows)}/{len(candidates)} configurations complete", flush=True)
    return rows


def _success(row: dict) -> bool:
    return row["successful_episodes"] == row["episodes"] and row["solver_failure_ticks"] == 0


def _los_candidates(levels_by_gain):
    # Resolution IV fractional factorial for seven factors. Every main effect
    # is orthogonal to all two-factor interactions. Include the center point.
    levels = [
        (a, b, c, d, a ^ b ^ c, a ^ b ^ d, a ^ c ^ d)
        for a, b, c, d in product((0, 1), repeat=4)
    ]
    grid = [
        {name: values[index] for (name, values), index in zip(levels_by_gain.items(), indices)}
        for indices in levels
    ]
    grid.append({name: fsum(values) / len(values) for name, values in levels_by_gain.items()})
    return [
        (params, replace(robustness.ARMS["tuned_los_pid"], los_pid_params=tuple(params.items())))
        for gains in grid for params in ({**gains, **FIXED_LOS_GAINS},)
    ]


def _table(rows, param_names, metrics):
    return robustness._md_table(
        [*param_names, *metrics, "Success", "Failed solve ticks", "Eligible"],
        [
            [
                *(str(row["params"][key]) for key in param_names),
                *(robustness._fmt(row[key], 6) for key in metrics),
                f'{row["successful_episodes"]}/{row["episodes"]}',
                str(row["solver_failure_ticks"]), "yes" if row["eligible"] else "no",
            ]
            for row in rows
        ],
    )


def _render_report(doc):
    selected = doc["selected"]
    baseline = doc["gp_only"]
    lines = [
        "# Phase A calibration",
        "The calibration split supplied 12 episodes per regime at seed offset 0. "
        "All runs used the manifest plants, 301 ticks and a 0.2 s hold.",
        "## GP-only reference",
        robustness._md_table(
            ["Regime", "CTE RMSE (mm)", "Progress (m)", "TV/step (N)", "Success"],
            [[name, f'{1000 * stats["cross_track_rmse_m"]:.6f}', f'{stats["along_track_progress_m"]:.6f}',
              f'{stats["tv_per_step"]:.6f}', f'{stats["successful_episodes"]}/{stats["episodes"]}']
             for name, stats in baseline["regimes"].items()],
        ),
        "## WF-ESO poles",
        f'Selection minimized mean CTE across R1, R2, R4 and R5. Eligibility required 60/60 successes, '
        f'zero failed solve ticks and at most +{DOB_MAX_TV_PCT:g}% mean TV/step over R3, R4 and R5 '
        f'vs GP only ({baseline["noise_tv_n"]:.6f} N), with at most +{DOB_MAX_REGIME_TV_PCT:g}% in each regime.',
        _table(doc["dob_grid"], ("dob_pole_force", "dob_pole_moment"),
               ("disturbance_cte_mm", "noise_tv_n", "noise_tv_change_pct",
                *(f"{regime[:2]}_tv_change_pct" for regime in NOISE_REGIMES))),
        f'Selected poles are `{selected["dob"]}`.' if selected["dob"] else
        "The pole grid contained zero eligible candidates.",
    ]
    if doc["los_grid"]:
        lines.extend([
            "## LOS + PID",
            "The initial grid and the higher yaw-authority refinement each used a two-level resolution IV "
            "fractional factorial and a center point over seven gains. "
            f"Eligibility required 72/72 successes, mean progress in each regime at least "
            f"{LOS_MIN_PROGRESS_RATIO:.0%} of GP only, and mean R3/R4/R5 TV at most "
            f"{LOS_MAX_TV_RATIO:.0%} of GP only.",
            _table(doc["los_grid"], tuple(LOS_GRID), ("cte_mm", "min_regime_progress_ratio", "noise_tv_n")),
            f'Selected gains are `{selected["los_pid_params"]}`.',
        ])
    if doc["rti"]:
        settings = doc["heldout_configuration"]
        if settings["diagnostic_only"]:
            lines.append(
                "No pole pair satisfied the calibration limits. Held-out diagnostics use the successful "
                "configuration with the smallest mean noise TV increase, breaking ties by disturbance CTE. "
                f'The diagnostic poles are `{settings["dob"]}`.'
            )
        lines.extend([
            "## GP-RTI pass budget",
            "R0, R2, R4 and R5 contributed 48 episodes per pass budget. Native solve time includes both "
            "solves on ticks that triggered relinearization. Maximum is the largest tick value in the cohort.",
            _table(doc["rti"], ("gp_rti_max_passes",),
                   ("cte_mm", "tv_n", "solver_mean_ms", "solver_max_ms", "gp_rti_second_pass_ticks")),
            f'The pass budget for held-out evaluation was {settings["gp_rti_max_passes"]}. '
            f'{doc["rti_decision"]}',
        ])
    lines.append("The JSON records each configuration, every regime aggregate and every episode result.")
    return "\n\n".join(lines) + "\n"


def _write_results(out: Path, doc: dict):
    (out / "calibration_summary.json").write_text(
        json.dumps(doc, indent=2, allow_nan=False) + "\n", encoding="utf-8",
    )
    (out / "calibration_report.md").write_text(_render_report(doc), encoding="utf-8")


def _complete_rti(pool, episodes, doc) -> bool:
    selected = doc["selected"]
    if selected["los_pid_params"] is None:
        return False
    poles = selected["dob"]
    if poles is None:
        fallback = min(
            (row for row in doc["dob_grid"] if _success(row)),
            key=lambda row: (row["noise_tv_change_pct"], row["disturbance_cte_mm"]), default=None,
        )
        if fallback is None:
            return False
        poles = fallback["params"]

    gp_dob = robustness.ARMS["gp_dob_nmpc"]
    candidates = [
        ({"gp_rti_max_passes": passes}, replace(gp_dob, **poles, gp_rti_max_passes=passes))
        for passes in (1, 2)
    ]
    first, second = rows = _sweep(pool, episodes, "gp_dob_nmpc", candidates, RTI_REGIMES)
    for row in rows:
        cte = _mean(row, "cross_track_rmse_m", RTI_REGIMES)
        row["cte_mm"] = None if cte is None else cte * 1000
        row["tv_n"] = _mean(row, "tv_per_step", RTI_REGIMES)
        row["solver_mean_ms"] = _mean(row, "solver_ms_mean", RTI_REGIMES)
        row["solver_max_ms"] = max(
            (stats["solver_ms_max"] for stats in row["regimes"].values() if stats["solver_ms_max"] is not None),
            default=None,
        )
        row["gp_rti_second_pass_ticks"] = sum(stats["gp_rti_second_pass_ticks"] for stats in row["regimes"].values())
    checks = {
        "100% success and zero failed solve ticks": _success(second),
        "mean native solve below 1.5 ms": second["solver_mean_ms"] is not None
        and second["solver_mean_ms"] < RTI_MAX_SOLVER_MS,
        "TV/step at most equal to one pass": second["tv_n"] <= first["tv_n"],
        "CTE at most equal to one pass": second["cte_mm"] is not None and first["cte_mm"] is not None
        and second["cte_mm"] <= first["cte_mm"],
    }
    first["eligible"] = _success(first)
    second["eligible"] = all(checks.values())
    budget = 2 if second["eligible"] else 1
    if selected["dob"] is not None:
        selected["gp_rti_max_passes"] = budget
    doc["metadata"]["rti_calibration_script"] = robustness._artifact(Path(__file__).resolve())
    doc["rti"] = rows
    doc["heldout_configuration"] = {
        "diagnostic_only": selected["dob"] is None,
        "dob": poles,
        "los_pid_params": selected["los_pid_params"],
        "gp_rti_max_passes": budget,
    }
    doc["rti_decision"] = "Two-pass conditions were " + ", ".join(
        f"{name} ({'met' if met else 'missed'})" for name, met in checks.items()
    ) + "."
    return True


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--split", choices=("calibration",), default="calibration")
    parser.add_argument("--workers", type=int, default=12)
    args = parser.parse_args(argv)
    if args.workers < 1:
        parser.error("workers must be positive")
    episodes = sorted(
        (ep for ep in robustness._read_json(robustness.SPLIT_MANIFEST)["episodes"] if ep["split"] == args.split),
        key=lambda ep: ep["episode_name"],
    )
    if len(episodes) != 12:
        parser.error(f"expected 12 calibration episodes, found {len(episodes)}")
    regimes = tuple(robustness.REGIMES)
    args.out.mkdir(parents=True, exist_ok=True)
    for variable in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ[variable] = "1"
    gp_dob = replace(robustness.ARMS["gp_dob_nmpc"], gp_rti_max_passes=1)
    dob_candidates = [
        (params, replace(gp_dob, **params))
        for force, moment in product(DOB_GRID, repeat=2)
        for params in (dict(dob_pole_force=force, dob_pole_moment=moment),)
    ]
    with ProcessPoolExecutor(max_workers=args.workers, mp_context=multiprocessing.get_context("spawn")) as pool:
        baseline, = _sweep(pool, episodes, "gp_only", [({}, robustness.ARMS["gp_only"])], regimes)
        baseline["noise_tv_n"] = _mean(baseline, "tv_per_step", NOISE_REGIMES)
        dob_rows = _sweep(pool, episodes, "gp_dob_nmpc", dob_candidates, DOB_REGIMES)
        for row in dob_rows:
            cte = _mean(row, "cross_track_rmse_m", DISTURBANCE_REGIMES)
            row["disturbance_cte_mm"] = None if cte is None else cte * 1000
            row["noise_tv_n"] = _mean(row, "tv_per_step", NOISE_REGIMES)
            row["noise_tv_change_pct"] = _pct_change(row["noise_tv_n"], baseline["noise_tv_n"])
            regime_tv_changes = {
                f"{regime[:2]}_tv_change_pct":
                    _pct_change(row["regimes"][regime]["tv_per_step"], baseline["regimes"][regime]["tv_per_step"])
                for regime in NOISE_REGIMES
            }
            row.update(regime_tv_changes)
            row["eligible"] = (
                _success(row) and cte is not None and row["noise_tv_change_pct"] <= DOB_MAX_TV_PCT
                and all(pct <= DOB_MAX_REGIME_TV_PCT for pct in regime_tv_changes.values())
            )
        dob = min((row for row in dob_rows if row["eligible"]),
                  key=lambda row: row["disturbance_cte_mm"], default=None)

        doc = {
            "metadata": {
                **robustness._metadata(
                    argparse.Namespace(split=args.split, ticks=robustness.DEFAULT_TICKS, workers=args.workers,
                                       smoke=False, plant_profile="manifest"),
                    [0], episodes, ["gp_only", "gp_dob_nmpc", "tuned_los_pid"],
                ),
                "calibration_script": robustness._artifact(Path(__file__).resolve()),
                "disturbance_regimes": DISTURBANCE_REGIMES, "noise_regimes": NOISE_REGIMES,
                "dob_pole_grid": DOB_GRID,
                "dob_max_noise_tv_increase_pct": DOB_MAX_TV_PCT,
                "dob_max_regime_tv_increase_pct": DOB_MAX_REGIME_TV_PCT,
                "los_min_regime_progress_ratio": LOS_MIN_PROGRESS_RATIO, "los_max_noise_tv_ratio": LOS_MAX_TV_RATIO,
                "los_grid_levels": LOS_GRID, "los_refinement_grid_levels": LOS_REFINEMENT_GRID,
                "rti_max_solver_mean_ms": RTI_MAX_SOLVER_MS,
            },
            "gp_only": baseline, "dob_grid": dob_rows, "los_grid": [], "rti": [],
            "selected": {"dob": dob["params"] if dob else None, "los_pid_params": None, "gp_rti_max_passes": None},
        }
        _write_results(args.out, doc)
        los_candidates = _los_candidates(LOS_GRID) + _los_candidates(LOS_REFINEMENT_GRID)
        los_rows = _sweep(pool, episodes, "tuned_los_pid", los_candidates, regimes)
        for row in los_rows:
            cte = _mean(row, "cross_track_rmse_m", regimes)
            row["cte_mm"] = None if cte is None else cte * 1000
            row["noise_tv_n"] = _mean(row, "tv_per_step", NOISE_REGIMES)
            row["min_regime_progress_ratio"] = min(
                row["regimes"][regime]["along_track_progress_m"] /
                baseline["regimes"][regime]["along_track_progress_m"] for regime in regimes
            )
            row["eligible"] = (
                _success(row) and row["min_regime_progress_ratio"] >= LOS_MIN_PROGRESS_RATIO
                and row["noise_tv_n"] <= LOS_MAX_TV_RATIO * baseline["noise_tv_n"]
            )
        los = min((row for row in los_rows if row["eligible"]), key=lambda row: row["cte_mm"], default=None)
        doc["los_grid"] = los_rows
        doc["selected"]["los_pid_params"] = los["params"] if los else None
        _complete_rti(pool, episodes, doc)
        _write_results(args.out, doc)
    print(f"Selected Phase A parameters: {doc['selected']}", flush=True)
    if doc.get("heldout_configuration", {}).get("diagnostic_only"):
        print(f"Held-out diagnostic configuration: {doc['heldout_configuration']}", flush=True)
    return 0 if doc["selected"]["dob"] and doc["selected"]["los_pid_params"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
