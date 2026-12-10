#!/usr/bin/env python3
"""Score Advisor Gate 1 from the saved, paired Phase A benchmark results."""
from __future__ import annotations

import argparse
from collections import defaultdict
from pathlib import Path

from calibrate_phase_a import (
    DISTURBANCE_REGIMES, DOB_MAX_REGIME_TV_PCT, DOB_MAX_TV_PCT, NOISE_REGIMES, RTI_MAX_SOLVER_MS,
    RTI_REGIMES, _pct_change,
)
from eval_robustness_ablation import (
    DEFAULT_TICKS, NEGATIVE_PLANT_SCALES, REGIMES, _aggregate, _fmt, _md_table, _paired_stats, _read_json,
)

GP, V7 = "gp_only", "gp_v7_v6_s4dr_l005_curv"
CANDIDATES = ("gp_dob_nmpc", "gp_dob_v7_curv")
BASELINES = ("nominal_nmpc", "tuned_los_pid")
FINAL_ARMS = (*BASELINES, GP, "dob_nmpc", *CANDIDATES)
MANIFEST_ARMS = (*FINAL_ARMS, "gp_z2_only", V7)
PROFILE_RUNS = {
    "heldout_combination": ("manifest", "final_heldout", tuple(REGIMES), MANIFEST_ARMS),
    "nominal": ("nominal", "final_nominal", RTI_REGIMES, FINAL_ARMS),
    "negative_combination": ("negative_combination", "final_negative", RTI_REGIMES, FINAL_ARMS),
}
CTE, TV, ENERGY = "cross_track_rmse_m", "tv_per_step", "energy_per_meter"
FINAL_SEEDS = (0, 1, 2)


def _load_final(root, profile, spec):
    mode, directory, regimes, arms = spec
    doc = _read_json(root / directory / "robustness_summary.json")
    meta = doc["metadata"]
    if (meta["split"], meta["plant_profile_mode"], meta["seed_offsets"], meta["ticks"], meta["workers_requested"]) != (
        "final_test", mode, list(FINAL_SEEDS), DEFAULT_TICKS, 12,
    ):
        raise ValueError(f"unexpected final-test configuration in {directory}")
    if set(meta["arms"]) != set(arms) or set(doc["summary"]) != set(regimes):
        raise ValueError(f"unexpected arms or regimes in {directory}")
    scales = NEGATIVE_PLANT_SCALES if mode == "negative_combination" else {}
    if meta["plant_parameter_scales"] != scales or meta["smoke"]:
        raise ValueError(f"unexpected plant scales or smoke mode in {directory}")
    manifest = _read_json(Path(meta["artifacts"]["split_manifest"]["path"]))
    expected = {
        (ep["episode_name"], int(ep["seed"]) + offset * meta["seed_stride"], offset): ep
        for ep in manifest["episodes"] if ep["split"] == "final_test"
        for offset in FINAL_SEEDS
    }
    if len(expected) != 36:
        raise ValueError(f"expected 36 final-test episode-seed pairs in {directory}")
    grouped = defaultdict(list)
    for run in doc["runs"]:
        key = (run["episode_name"], run["seed"], run["seed_offset"])
        ep = expected.get(key)
        if ep is None or run["manifest_plant_profile"] != ep["profile"]:
            raise ValueError(f"unexpected final-test episode {key} in {directory}")
        plant = (ep["profile"], ep["plant_model_file"]) if mode == "manifest" else (mode, None)
        if (run["plant_profile"], run["plant_model_file"]) != plant:
            raise ValueError(f"unexpected plant for episode {key} in {directory}")
        grouped[run["regime"], run["arm"]].append(run)
    for regime in regimes:
        for arm in arms:
            runs = grouped[regime, arm]
            pairs = {(run["episode_name"], run["seed"], run["seed_offset"]) for run in runs}
            if len(runs) != len(expected) or pairs != expected.keys():
                raise ValueError(f"incomplete or mismatched pairs in {profile}/{regime}/{arm}")
    if len(doc["runs"]) != len(expected) * len(regimes) * len(arms):
        raise ValueError(f"unexpected number of episodes in {directory}")
    return doc, grouped, expected


def _check_frozen_inputs(calibration, profiles):
    selected = calibration["heldout_configuration"]
    calibration_artifacts = calibration["metadata"]["artifacts"]
    manifest_artifacts = profiles["heldout_combination"][0]["metadata"]["artifacts"]
    for profile, (doc, _, _) in profiles.items():
        meta = doc["metadata"]
        for name in ("contract", "split_manifest", "solver_library", "gp_snapshot", "los_pid_controller"):
            if meta["artifacts"][name]["sha256"] != calibration_artifacts[name]["sha256"]:
                raise ValueError(f"{name} changed between calibration and {profile}")
        if meta["artifacts"]["script"]["sha256"] != manifest_artifacts["script"]["sha256"]:
            raise ValueError(f"evaluator changed between held-out profiles in {profile}")
        if meta["artifacts"]["policies"]["gp_dob_v7_curv"] != manifest_artifacts["policies"]["gp_dob_v7_curv"]:
            raise ValueError(f"PPO inputs changed between held-out profiles in {profile}")
        arms = meta["arms"]
        if dict(arms["tuned_los_pid"]["los_pid_params"]) != selected["los_pid_params"]:
            raise ValueError(f"unexpected LOS gains in {profile}")
        for arm in ("dob_nmpc", *CANDIDATES):
            if any(arms[arm][name] != value for name, value in selected["dob"].items()):
                raise ValueError(f"unexpected WF-ESO poles for {arm} in {profile}")
            if not arms[arm]["dob_enabled"] or not arms[arm]["dob_filter_velocity"]:
                raise ValueError(f"expected filtered WF-ESO for {arm} in {profile}")
            if arms[arm]["gp_rti_max_passes"] != selected["gp_rti_max_passes"]:
                raise ValueError(f"unexpected GP-RTI budget for {arm} in {profile}")


def _select(grouped, arm, regimes):
    return [run for regime in regimes for run in grouped[regime, arm]]


def _positive_source_runs(grouped):
    return {
        key: [run for run in runs if run["manifest_plant_profile"] == "heldout_combination"]
        for key, runs in grouped.items()
    }


def _metric_table(grouped, regimes, metric, threshold, lower_is_better):
    rows = []
    checks = {arm: True for arm in CANDIDATES}
    for label, regime_set in [*((regime, (regime,)) for regime in regimes), ("Pooled", regimes)]:
        metrics = {arm: _aggregate(_select(grouped, arm, regime_set))[metric] for arm in (*CANDIDATES, GP, V7)}
        for arm in CANDIDATES:
            sign = -1 if lower_is_better else 1
            vs_gp = sign * _pct_change(metrics[arm], metrics[GP])
            vs_v7 = sign * _pct_change(metrics[arm], metrics[V7])
            passed = (min(vs_gp, vs_v7) >= threshold if lower_is_better else max(vs_gp, vs_v7) <= threshold)
            checks[arm] &= passed
            scale = 1000 if metric == CTE else 1
            rows.append([label, arm, *(f"{metrics[name] * scale:.6f}" for name in (arm, GP, V7)),
                         f"{vs_gp:+.6f}%", f"{vs_v7:+.6f}%", "PASS" if passed else "FAIL"])
    unit = "mm" if metric == CTE else "N"
    return _md_table(
        ["Regime", "Candidate", f"Candidate ({unit})", f"GP only ({unit})", f"GP + v7 ({unit})",
         "vs GP only", "vs GP + v7", "Both thresholds"], rows,
    ), checks


def _runtime_row(label, arm, runs):
    values = _aggregate(runs)
    max_ms = max((run["solver_ms_max"] for run in runs if run["solver_ms_max"] is not None), default=None)
    feasible = values["success_pct"] == 100.0 and values["solver_failure_ticks"] == 0
    has_solver = arm != "tuned_los_pid"
    fast = values["solver_ms_mean"] is not None and values["solver_ms_mean"] < RTI_MAX_SOLVER_MS
    return [
        label, arm, f'{values["successful_episodes"]}/{values["episodes"]} ({values["success_pct"]:.2f}%)',
        str(values["solver_failure_ticks"]),
        _fmt(values["solver_ms_mean"], 6), _fmt(max_ms, 6),
        _verdict(feasible), _verdict(fast) if has_solver else "N/A",
    ], feasible, fast


RUNTIME_HEADERS = ["Group", "Arm", "Successful / total", "Failed solve ticks", "Mean solve (ms)",
                   "Peak solve (ms)", "Success and zero failed ticks", "Mean solve <1.5 ms"]


def _verdict(passed):
    return "PASS" if passed else "FAIL"


def _pair_on_regime(runs):
    # Pooled comparisons pair on regime as well as episode and seed.
    return [{**run, "episode_name": f'{run["regime"]}/{run["episode_name"]}'} for run in runs]


def _comparison_table(grouped, regimes, arms, baselines):
    rows = []
    for label, regime_set in [*((regime, (regime,)) for regime in regimes), ("Pooled", regimes)]:
        for arm in arms:
            runs = _pair_on_regime(_select(grouped, arm, regime_set))
            a = _aggregate(runs)
            for baseline in baselines:
                refs = _pair_on_regime(_select(grouped, baseline, regime_set))
                b = _aggregate(refs)
                stats = _paired_stats(runs, refs)
                cte, energy = stats[CTE], stats[ENERGY]
                rows.append([
                    label, arm, baseline, str(cte["matched_episodes"]),
                    f'{1000 * a[CTE]:.6f} / {1000 * b[CTE]:.6f}',
                    f'{cte["wilcoxon_p"]:.8g}',
                    f'{cte.get("wins", 0)}/{cte.get("ties", 0)}/{cte.get("losses", 0)}',
                    f'{a[ENERGY]:.6f} / {b[ENERGY]:.6f}',
                    f'{energy["wilcoxon_p"]:.8g}',
                    f'{energy.get("wins", 0)}/{energy.get("ties", 0)}/{energy.get("losses", 0)}',
                ])
    return _md_table(
        ["Regime", "Arm", "Reference", "Pairs", "CTE arm / ref (mm)", "CTE p", "CTE W/T/L",
         "E/m arm / ref (N² s/m)", "E/m p", "E/m W/T/L"], rows,
    )


def _plant_table(manifest_doc):
    meta = manifest_doc["metadata"]
    nominal = _read_json(Path(meta["artifacts"]["contract"]["path"]))["hydro"]
    first = next(run for run in manifest_doc["runs"] if run["manifest_plant_profile"] == "heldout_combination")
    positive = _read_json(Path(first["plant_model_file"]))["plant_actual"]
    changed = [name for name in nominal if name in NEGATIVE_PLANT_SCALES or nominal[name] != positive[name]]
    return _md_table(
        ["Parameter", "Nominal contract", "Negative override", "Archived combined plant"],
        [[name, f"{nominal[name]:.9g}", f"{nominal[name] * NEGATIVE_PLANT_SCALES.get(name, 1):.9g}",
          f"{positive[name]:.9g}"] for name in changed],
    )


def _a2_table(grouped):
    rows = []
    for label, regimes in [*((regime, (regime,)) for regime in REGIMES), ("Pooled", tuple(REGIMES))]:
        a = _aggregate(_select(grouped, "gp_z2_only", regimes))
        b = _aggregate(_select(grouped, GP, regimes))
        rows.append([label, f'{a[CTE] * 1000:.6f}', f'{b[CTE] * 1000:.6f}',
                     f'{_pct_change(a[CTE], b[CTE]):+.6f}%',
                     f'{a[TV]:.6f}', f'{b[TV]:.6f}', f'{_pct_change(a[TV], b[TV]):+.6f}%'])
    return _md_table(
        ["Regime", "Z2 + smooth CTE (mm)", "GP only CTE (mm)", "CTE change",
         "Z2 + smooth TV (N)", "GP only TV (N)", "TV change"], rows,
    )


def _rti_section(calibration):
    if not calibration["rti"]:
        return ["The calibration grid could not establish a GP-RTI pass budget."]
    rows = []
    for candidate in calibration["rti"]:
        passes = str(candidate["params"]["gp_rti_max_passes"])
        for regime, stats in candidate["regimes"].items():
            rows.append([passes, regime, _fmt(1000.0 * stats[CTE], 6), _fmt(stats[TV], 6),
                         _fmt(stats["solver_ms_mean"], 6), _fmt(stats["solver_ms_max"], 6),
                         str(stats["gp_rti_second_pass_ticks"])])
        rows.append([passes, "Pooled", _fmt(candidate["cte_mm"], 6), _fmt(candidate["tv_n"], 6),
                     _fmt(candidate["solver_mean_ms"], 6), _fmt(candidate["solver_max_ms"], 6),
                     str(candidate["gp_rti_second_pass_ticks"])])
    settings = calibration["heldout_configuration"]
    cohort = "diagnostic" if settings["diagnostic_only"] else "calibrated"
    return [
        f'The {cohort} configuration used a maximum of {settings["gp_rti_max_passes"]} GP-RTI passes. '
        + calibration["rti_decision"],
        _md_table(["Pass budget", "Regime", "CTE (mm)", "TV/step (N)", "Mean solve (ms)", "Peak solve (ms)",
                   "Second-pass ticks"], rows),
    ]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    args = parser.parse_args(argv)
    calibration = _read_json(args.root / "calibration/calibration_summary.json")
    if calibration["metadata"]["split"] != "calibration" or calibration["metadata"]["seed_offsets"] != [0]:
        raise ValueError("expected exclusively calibration episodes at offset 0 in calibration results")
    profiles = {
        profile: _load_final(args.root, profile, spec) for profile, spec in PROFILE_RUNS.items()
    }
    _check_frozen_inputs(calibration, profiles)
    settings = calibration["heldout_configuration"]
    poles = next(row for row in calibration["dob_grid"] if row["params"] == settings["dob"])
    calibration_pass = poles["eligible"] and not settings["diagnostic_only"]
    manifest_doc, manifest, episode_keys = profiles["heldout_combination"]
    if any(keys != episode_keys for _, _, keys in profiles.values()):
        raise ValueError("the three plant modes must share final-test episode keys")
    positive = _positive_source_runs(manifest)
    if any(len(runs) != 18 for runs in positive.values()):
        raise ValueError("expected 18 archived combined-plant runs per arm and regime")
    cte_table, cte_checks = _metric_table(manifest, DISTURBANCE_REGIMES, CTE, 35.0, True)
    tv_table, tv_checks = _metric_table(manifest, NOISE_REGIMES, TV, 5.0, False)
    runtime_rows = []
    feasible_checks = dict.fromkeys(CANDIDATES, True)
    latency_checks = dict.fromkeys(CANDIDATES, True)
    for profile, (_, grouped, _) in profiles.items():
        _, _, regimes, arms = PROFILE_RUNS[profile]
        label = "manifest" if profile == "heldout_combination" else profile
        for arm in arms:
            row, feasible, fast = _runtime_row(label, arm, _select(grouped, arm, regimes))
            runtime_rows.append(row)
            if arm in CANDIDATES:
                feasible_checks[arm] &= feasible
                latency_checks[arm] &= fast
        for arm in CANDIDATES:
            for regime in regimes:
                row, feasible, fast = _runtime_row(f"{label} / {regime}", arm, grouped[regime, arm])
                runtime_rows.append(row)
                feasible_checks[arm] &= feasible
                latency_checks[arm] &= fast

    sections = [
        "# Advisor Gate 1 · Phase A held-out evaluation",
        "All held-out data use final_test seed offsets 0, 1 and 2 with 301 ticks per episode and 12 workers. "
        "The full manifest includes six archived combined-plant and six single-mismatch source episodes. "
        "The primary Gate calculations use all 36 manifest runs per arm and regime. "
        "The bidirectional table follows the 18 combined-plant episode-seed pairs across all three plant modes.",
        "Each candidate must reduce CTE by at least 35% in every disturbance regime and limit TV/step increases "
        f"to at most +5% in every noise regime against both `{GP}` and `{V7}`. The pooled rows also show the "
        "equal-regime aggregate for each threshold. Feasibility requires every episode to succeed and zero failed "
        "solver ticks. The mean native solve time must be strictly below 1.5 ms in each profile and regime.",
        f'The WF-ESO grid produced {sum(row["eligible"] for row in calibration["dob_grid"])} eligible settings '
        f'out of {len(calibration["dob_grid"])}. The evaluated poles were '
        f'`{settings["dob"]}`, with calibration noise TV/step of {poles["noise_tv_n"]:.6f} N '
        f'vs {calibration["gp_only"]["noise_tv_n"]:.6f} N for GP only '
        f'({poles["noise_tv_change_pct"]:+.6f}%, cap +{DOB_MAX_TV_PCT:g}%). Per-regime changes were '
        + ", ".join(f'{regime[:2]} {poles[f"{regime[:2]}_tv_change_pct"]:+.6f}%' for regime in NOISE_REGIMES)
        + f' (cap +{DOB_MAX_REGIME_TV_PCT:g}% each). Calibration success was '
        f'{poles["successful_episodes"]}/{poles["episodes"]} with {poles["solver_failure_ticks"]} failed solve ticks.',
        f'The LOS + PID gains were `{settings["los_pid_params"]}`.',
        _md_table(["Candidate", "WF-ESO calibration", "Disturbance CTE", "Noise TV/step", "Feasibility",
                   "Native solve latency", "Gate 1"], [
            [arm, *map(_verdict, checks), _verdict(all(checks))]
            for arm in CANDIDATES
            for checks in [(calibration_pass, cte_checks[arm], tv_checks[arm], feasible_checks[arm],
                            latency_checks[arm])]
        ]),
        "## Full-manifest disturbance rejection",
        "Percentages are CTE reductions. Positive values indicate lower CTE.",
        cte_table,
        "## Full-manifest noise response",
        "Percentages are TV/step changes. Positive values indicate increased variation.",
        tv_table,
        "## Feasibility and native solver latency",
        "Mean is the mean of episode-level successful-tick solve times. Peak is the largest single-tick "
        "native solve time. LOS + PID has no native solves. Python preparation and policy inference are outside "
        "the native solver timer.",
        _md_table(RUNTIME_HEADERS, runtime_rows),
        "## Matched bidirectional plant evaluation",
        "The archived positive-combination plant and the negative override use different nominal references. "
        "These measured coefficients show the asymmetry relative to the current energy contract.",
        _plant_table(manifest_doc),
        "E/m is the thrust-squared integral per meter of progress. Two-sided Wilcoxon p-values are unadjusted. "
        "W/T/L favors smaller values using the evaluator's 1e-4 tie tolerance in native metric units. "
        "Pooled rows reuse each episode-seed across regimes, so their p-values are descriptive.",
    ]
    if settings["diagnostic_only"]:
        sections.insert(4, "The WF-ESO calibration constraint failed. The frozen fallback results are diagnostic.")
    for profile, (_, grouped, _) in profiles.items():
        sections.extend([
            f"### {profile}",
            _comparison_table(_positive_source_runs(grouped), RTI_REGIMES,
                              (GP, "dob_nmpc", *CANDIDATES), BASELINES),
        ])
    sections.extend([
        "## Combined-plant sensitivity",
        "These results use the 18 episode-seed pairs on the archived combined plant.",
        _metric_table(positive, DISTURBANCE_REGIMES, CTE, 35.0, True)[0],
        _metric_table(positive, NOISE_REGIMES, TV, 5.0, False)[0],
        "## WP-A2 · GP symmetry and smooth OOD",
        "This ablation changes GP symmetry and OOD handling together on the full manifest.",
        _a2_table(manifest),
        "## WP-A3 · Conditional GP-RTI second pass",
        *_rti_section(calibration),
        "## Saved run data",
        "- [Calibration tables](calibration/calibration_summary.json)\n"
        "- [Manifest runs](final_heldout/robustness_summary.json)\n"
        "- [Nominal runs](final_nominal/robustness_summary.json)\n"
        "- [Negative mismatch runs](final_negative/robustness_summary.json)",
    ])
    (args.root / "gate1_summary.md").write_text("\n\n".join(sections) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
