#!/usr/bin/env python3
"""Compare the frozen Phase B contract with both baselines on held-out data."""
from __future__ import annotations

import argparse
from collections import defaultdict
import math
from pathlib import Path

import eval_robustness_ablation as robustness
from calibrate_phase_b import (
    ARM, CALIBRATION_REGIMES, COARSE_REGIMES, MAX_SURGE_ERROR, MIN_PROGRESS_RATIO, NORM_ENERGY_KEY,
    PARETO_FIELDS, PARETO_SCHEMA, _normalized_energy, gate_checks, pareto_leads,
)
from diagnose_gp_regression import paired_wilcoxon_and_bootstrap

VERSION_NAMES = ("E0_base", "E2_current", "E2_v2")
EVALUATED_ARMS = {"gp_only", "dob_nmpc", "gp_dob_nmpc", "gp_dob_v7_curv"}
REPORT_ARMS = ("gp_dob_nmpc", "gp_dob_v7_curv")
REGIMES = tuple(robustness.REGIMES)
HELDOUT_MAX_SURGE_ERROR = 0.010
METRICS = {
    "signed_surge_error_mps": ("Signed surge (m/s)", 1, 6),
    "along_track_progress_m": ("Progress (m)", 1, 4),
    "cross_track_rmse_m": ("CTE RMSE (mm)", 1000, 2),
    "energy_per_meter": ("E/m (N² s/m)", 1, 4),
    NORM_ENERGY_KEY: ("E/m_norm (N² s/m)", 1, 4),
    "common_mode_l2_dt": ("CM (N² s)", 1, 3),
    "diff_mode_l2_dt": ("DM (N² s)", 1, 3),
    "opposing_thrust_fraction": ("Opposing fraction", 1, 5),
    "tv_per_step": ("TV/step (N)", 1, 4),
    "solver_ms_mean": ("Solve mean (ms)", 1, 4),
}


def _load_pairs(out: Path, calibration: dict, names: tuple[str, ...] = VERSION_NAMES) -> dict:
    docs = {
        name: robustness._read_json(out / f"final_{name}" / "robustness_summary.json")
        for name in names
    }
    expected = {name: row["contract"] for name, row in calibration["baselines"].items()}
    if "E2_v2" in docs:
        expected["E2_v2"] = calibration["selected"]["contract"]
    baseline_meta = docs["E0_base"]["metadata"]
    baseline_artifacts = baseline_meta["artifacts"]
    shared = [baseline_artifacts[key] for key in ("script", "split_manifest", "solver_library", "gp_snapshot")]
    shared.extend(baseline_artifacts["plants"].values())
    shared.extend(artifact for policy in baseline_artifacts["policies"].values() for artifact in policy.values())
    for artifact in [*shared, *(expected[name] for name in names)]:
        if robustness._artifact(Path(artifact["path"])) != artifact:
            raise ValueError(f"held-out input checksum mismatch for {artifact['path']}")
    manifest = robustness._read_json(Path(baseline_artifacts["split_manifest"]["path"]))
    identities = {
        (row["episode_name"], int(row["seed"]) + 10000 * offset)
        for row in manifest["episodes"] if row["split"] == "final_test" for offset in (0, 1, 2)
    }
    expected_pairs = {
        (arm, regime, episode, seed)
        for arm in EVALUATED_ARMS for regime in REGIMES for episode, seed in identities
    }
    indexed = {}
    for name, doc in docs.items():
        meta = doc["metadata"]
        if (
            meta["split"] != "final_test" or meta["seed_offsets"] != [0, 1, 2]
            or meta["episodes_per_arm_regime"] != 36 or meta["ticks"] != robustness.DEFAULT_TICKS
            or meta["workers_requested"] != 12 or meta["smoke"]
            or set(meta["arms"]) != EVALUATED_ARMS or set(doc["summary"]) != set(REGIMES)
            or meta["artifacts"]["contract"]["sha256"] != expected[name]["sha256"]
        ):
            raise ValueError(f"wrong held-out protocol or contract hash for {name}")
        for artifact in ("script", "split_manifest", "solver_library", "gp_snapshot", "plants", "policies"):
            if meta["artifacts"][artifact] != baseline_meta["artifacts"][artifact]:
                raise ValueError(f"mismatched {artifact} in {name}")
        if meta["arms"] != baseline_meta["arms"] or meta["plant_profile_mode"] != "manifest":
            raise ValueError(f"mismatched arm or plant settings in {name}")
        pairs = {
            (run["arm"], run["regime"], run["episode_name"], run["seed"]): run for run in doc["runs"]
        }
        if len(identities) != 36 or len(pairs) != len(doc["runs"]) or pairs.keys() != expected_pairs:
            raise ValueError(f"incomplete or duplicate held-out results for {name}")
        indexed[name] = pairs
    return indexed


def _episode_means(pairs: list[dict], key: str) -> list[float]:
    by_episode = defaultdict(list)
    for run in pairs:
        by_episode[(run["episode_name"], run["seed"])].append(run[key])
    return [math.fsum(values) / len(values) if None not in values else None
            for _, values in sorted(by_episode.items())]


def _trial_stats(trial: list[dict], base: list[dict], key: str) -> dict:
    matched = [(a, b) for a, b in zip(_episode_means(trial, key), _episode_means(base, key), strict=True)
               if a is not None and b is not None]
    if not matched:
        return {"n": 0}
    a, b = zip(*matched)
    stats = paired_wilcoxon_and_bootstrap(a, b)
    if key == "signed_surge_error_mps":
        improvement = [abs(x) - abs(y) for x, y in zip(a, b)]
        stats["wins"] = sum(delta < -1e-4 for delta in improvement)
        stats["losses"] = sum(delta > 1e-4 for delta in improvement)
        stats["ties"] = stats["n"] - stats["wins"] - stats["losses"]
    if key == "along_track_progress_m":
        stats["wins"], stats["losses"] = stats["losses"], stats["wins"]
    return stats


def _pass(value: bool) -> str:
    return "PASS" if value else "FAIL"


def _metric(value: float | None, scale: int = 1, digits: int = 4) -> str:
    return "—" if value is None else f"{value * scale:.{digits}f}"


def heldout_surge_passes(v2: float | None, e0: float | None, e2: float | None) -> bool:
    return (
        v2 is not None and e0 is not None and e2 is not None
        and abs(v2) <= HELDOUT_MAX_SURGE_ERROR and abs(v2) < abs(e0) and abs(v2) < abs(e2)
    )


def _pareto_table(sweep: dict, split: str, calibration: dict, references: dict) -> str:
    meta, rows = sweep["metadata"], sweep["rows"]
    selected = calibration["selected"]
    frozen_lead = selected["weights"]["reference_lead_s"]
    leads = pareto_leads(frozen_lead)
    seeds, count = ([0], 12) if split == "calibration" else ([0, 1, 2], 36)
    expected = {(lead, regime) for lead in leads for regime in COARSE_REGIMES}
    if (
        sweep["schema"] != PARETO_SCHEMA or meta["split"] != split or meta["seed_offsets"] != seeds
        or meta["episodes_per_arm_regime"] != count or set(meta["arms"]) != {ARM}
        or meta["smoke"] or meta["ticks"] != robustness.DEFAULT_TICKS or meta["plant_profile_mode"] != "manifest"
        or meta["artifacts"]["contract"]["sha256"] != selected["contract"]["sha256"]
        or meta["hydro_params"] != calibration["metadata"]["hydro_params"]
        or meta["reference_leads_s"] != leads or tuple(meta["regimes"]) != COARSE_REGIMES
        or len(rows) != len(expected) or {(row["reference_lead_s"], row["regime"]) for row in rows} != expected
        or any(
            set(row) != set(PARETO_FIELDS) or row["episodes"] != count
            or (row["reference_lead_s"] == frozen_lead and row["contract_sha256"] != selected["contract"]["sha256"])
            or row[NORM_ENERGY_KEY] != _normalized_energy(row, **meta["hydro_params"])
            for row in rows
        )
    ):
        raise ValueError(f"invalid {split} Pareto sweep protocol or rows")

    table = []
    for regime in COARSE_REGIMES:
        variants = [
            (name, values.get("reference_lead_s"), values)
            for name, values in references[regime].items()
        ] + [
            ("E2_v2 frozen" if row["reference_lead_s"] == frozen_lead else "E2_v2 sweep",
             row["reference_lead_s"], row)
            for row in sorted(rows, key=lambda row: row["reference_lead_s"]) if row["regime"] == regime
        ]
        for name, lead, values in variants:
            table.append([
                regime, name, _metric(lead, digits=2), str(values["episodes"]),
                _metric(values["signed_surge_error_mps"], digits=6), _metric(values["along_track_progress_m"]),
                _metric(values["energy_per_meter"]), _metric(values[NORM_ENERGY_KEY]),
                _metric(values["cross_track_rmse_m"], 1000, 2), _metric(values["tv_per_step"]),
                _metric(values["success_pct"], digits=1), str(values["solver_failure_ticks"]),
            ])
    return robustness._md_table(
        ["Regime", "Contract", "Lead (s)", "Runs", "Signed surge (m/s)", "Progress (m)", "E/m", "E/m_norm",
         "CTE RMSE (mm)", "TV/step (N)", "Success (%)", "Failed solves"], table,
    )


def _live_rows(out: Path, contract_sha: str) -> list[list[str]]:
    evidence = robustness._read_json(out / "ros2_smoke" / "smoke_summary.json")
    rows = []
    for smoke in evidence["episodes"]:
        passed = (
            evidence["ros_distro"] == "jazzy" and smoke["split"] == "final_test"
            and smoke["contract_sha256"] == contract_sha and smoke["runner_returncode"] == 0
            and smoke["fusion_options"] == {
                "dob_enabled": True, "dob_pole_force": 0.80, "dob_pole_moment": 0.86,
                "gp_symmetrize_z2": True, "gp_smooth_ood": True,
            }
            and smoke["checker_passed"] and smoke["latency_samples"] > 0
            and smoke["deadline_150ms_misses"] == smoke["deadline_200ms_misses"] == 0
            and smoke["job_deadline_rejections"] == 0
            and smoke["clone_passed"] and smoke["model_content_dim"] == 31
            and all(smoke[gate] for gate in ("reference_gate", "residual_gate", "solve_gate"))
        )
        rows.append([
            smoke["episode"], smoke["maneuver"], smoke["directory"], _pass(smoke["checker_passed"]),
            str(smoke["latency_samples"]), str(smoke["deadline_150ms_misses"]),
            str(smoke["deadline_200ms_misses"]), str(smoke["job_deadline_rejections"]),
            _pass(smoke["reference_gate"]), _pass(smoke["residual_gate"]), _pass(smoke["solve_gate"]),
            _pass(passed),
        ])
    names = {row[1] for row in rows}
    if len(rows) != 3 or names != {"left_turn", "right_turn", "s_turn"}:
        raise ValueError("missing required held-out ROS maneuvers")
    return rows


def render(out: Path) -> str:
    calibration = robustness._read_json(out / "calibration" / "calibration_summary.json")
    if calibration["metadata"]["split"] != "calibration" or calibration["metadata"]["seed_offsets"] != [0]:
        raise ValueError("unexpected calibration protocol")
    selected = calibration["selected"]
    if not selected or not selected["eligible"]:
        raise ValueError("held-out Gate 2 requires a passing calibration")
    hydro = calibration["metadata"]["hydro_params"]
    indexed = _load_pairs(out, calibration)
    live = _live_rows(out, selected["contract"]["sha256"])
    verdict_rows = [["Calibration eligibility", "GP + DOB-NMPC", _pass(selected["eligible"])]]
    metric_sections, evidence_sections = [], []
    sweep_specs = (
        ("calibration", out / "calibration" / "pareto_sweep_calibration.json", "Calibration"),
        ("final_test", out / "pareto_sweep_heldout.json", "Held-out"),
    )
    for arm in REPORT_ARMS:
        groups = {
            name: {
                version: [
                    indexed[version][key] for key in sorted(indexed[version])
                    if key[0] == arm and (name == "Pooled" or key[1] == name)
                ]
                for version in VERSION_NAMES
            }
            for name in (*REGIMES, "Pooled")
        }
        summaries = {
            group: {version: robustness._aggregate(runs) for version, runs in versions.items()}
            for group, versions in groups.items()
        }
        for group, versions in summaries.items():
            for version, values in versions.items():
                values[NORM_ENERGY_KEY] = _normalized_energy(values, **hydro)
                groups[group][version] = [
                    {**run, NORM_ENERGY_KEY: _normalized_energy(run, **hydro)} for run in groups[group][version]
                ]
        if arm == ARM:
            pareto_sections = ["## Speed–Energy–CTE Pareto sweep"]
            for split, path, label in sweep_specs:
                references = {
                    regime: {
                        name: {
                            **(row["regimes"][regime] if split == "calibration" else summaries[regime][name]),
                            "reference_lead_s": robustness._read_json(Path(row["contract"]["path"])).get(
                                "reference_lead_s"
                            ),
                        }
                        for name, row in calibration["baselines"].items()
                    }
                    for regime in COARSE_REGIMES
                }
                pareto_sections.extend([f"### {label}", _pareto_table(
                    robustness._read_json(path), split, calibration, references,
                )])
        checks = gate_checks(
            {regime: summaries[regime]["E2_v2"] for regime in REGIMES},
            {regime: summaries[regime]["E0_base"] for regime in REGIMES},
            {regime: summaries[regime]["E2_current"] for regime in REGIMES},
            **hydro,
        )
        clean = summaries["R0_clean"]
        criteria = {
            "100% episode success and zero failed solver ticks": checks["all_episodes_successful"],
            "Mean solve < 1.5 ms in every regime": checks["solver_ms_below_limit"],
            f"R0 absolute signed surge ≤ {HELDOUT_MAX_SURGE_ERROR:.3f} m/s and below both baselines":
                heldout_surge_passes(*(clean[version]["signed_surge_error_mps"]
                                        for version in ("E2_v2", "E0_base", "E2_current"))),
            "R0 progress ≥ E2_current": checks["clean_progress_vs_e2"],
            "R0 E/m_norm ≤ E2_current and raw E/m ≤ 0.85 × E0_base": checks["clean_norm_energy_vs_e2"],
        }
        metric_rows, regime_rows, paired_sections = [], [], []
        for group, versions in summaries.items():
            v2 = versions["E2_v2"]
            ratios = [
                v2["along_track_progress_m"] / versions[base]["along_track_progress_m"]
                if v2["along_track_progress_m"] is not None else None
                for base in VERSION_NAMES[:2]
            ]
            if group == "Pooled":
                criteria["Pooled progress ≥ E2_current"] = ratios[1] is not None and ratios[1] >= MIN_PROGRESS_RATIO
            paired_rows = []
            for version, values in versions.items():
                metric_rows.append([
                    group, version, str(values["episodes"]),
                    *[_metric(values[key], scale, digits) for key, (_, scale, digits) in METRICS.items()],
                    str(values["successful_episodes"]), str(values["solver_failure_ticks"]),
                    *([_metric(ratio, digits=6) for ratio in ratios] if version == "E2_v2" else ["—", "—"]),
                ])
                if version == "E2_v2":
                    continue
                for key, (label, scale, digits) in METRICS.items():
                    stat = _trial_stats(groups[group]["E2_v2"], groups[group][version], key)
                    if not stat["n"]:
                        paired_rows.append([version, label, "0", "—", "—", "—", "—"])
                        continue
                    paired_rows.append([
                        version, label, str(stat["n"]), f"{stat['mean_diff'] * scale:+.{digits}f}",
                        f"[{stat['bootstrap_ci95_low'] * scale:+.{digits}f}, "
                        f"{stat['bootstrap_ci95_high'] * scale:+.{digits}f}]",
                        f"{stat['wilcoxon_p']:.5g}", f"{stat['wins']}/{stat['ties']}/{stat['losses']}",
                    ])
                if group in ("R0_clean", "Pooled"):
                    trial_progress = _episode_means(groups[group]["E2_v2"], "along_track_progress_m")
                    base_progress = _episode_means(groups[group][version], "along_track_progress_m")
                    paired_ratios = [trial / base for trial, base in zip(trial_progress, base_progress, strict=True)
                                     if trial is not None and base is not None and base > 0]
                    if paired_ratios:
                        stat = paired_wilcoxon_and_bootstrap(paired_ratios, [1.0] * len(paired_ratios))
                        paired_rows.append([
                            version, "Progress ratio", str(stat["n"]), f"{stat['mean_diff']:+.6f}",
                            f"[{stat['bootstrap_ci95_low']:+.6f}, {stat['bootstrap_ci95_high']:+.6f}]",
                            f"{stat['wilcoxon_p']:.5g}", f"{stat['losses']}/{stat['ties']}/{stat['wins']}",
                        ])
            paired_sections.extend([f"### {group}", robustness._md_table(
                ["Baseline", "Metric", "Pairs", "Mean Δ", "95% CI", "Wilcoxon p", "W/T/L"], paired_rows,
            )])
            if group in CALIBRATION_REGIMES:
                detail = checks["regimes"][group]
                regime_rows.append([
                    group, _pass(detail["beats_e0_tracking_and_energy"]), _pass(detail["cte_vs_e2"]),
                    _pass(detail["dm_and_opposing_vs_e2"]),
                    _metric(v2["tv_per_step"] / versions["E2_current"]["tv_per_step"], digits=6)
                    if v2["tv_per_step"] is not None else "—",
                    _pass(detail["tv_within_limit"]),
                ])
        for key, label in (
            ("beats_e0_tracking_and_energy", "CTE and raw E/m below E0_base"),
            ("cte_vs_e2", "CTE ceilings relative to E2_current"),
            ("dm_and_opposing_vs_e2", "DM and opposing-thrust criteria relative to E2_current"),
            ("tv_within_limit", "TV/step below E0_base and ≤ 1.15 × E2_current"),
        ):
            criteria[f"{label} in R0/R2/R4/R5"] = all(detail[key] for detail in checks["regimes"].values())
        verdict_rows.extend([criterion, arm, _pass(passed)] for criterion, passed in criteria.items())
        metric_sections.extend([
            f"## {arm}",
            robustness._md_table(
                ["Group", "Contract", "Runs", *[metric[0] for metric in METRICS.values()], "Successful",
                 "Failed solves", "Progress ÷ E0", "Progress ÷ E2"], metric_rows,
            ),
            robustness._md_table(
                ["Regime", "CTE and E/m vs E0", "CTE vs E2", "DM and opposing vs E2", "TV ÷ E2", "TV ceiling"],
                regime_rows,
            ),
        ])
        evidence_sections.extend([f"## Paired comparisons for {arm}", *paired_sections])

    verdict_rows.append(["ROS Jazzy checker, deadlines and three replay gates", "Three held-out maneuvers",
                         _pass(all(row[-1] == "PASS" for row in live))])
    coarse = [row["regimes"]["R0_clean"] for row in calibration["stage1"]]
    refined = [row["regimes"]["R0_clean"] for row in calibration["stage2"]]
    e2_clean_progress = calibration["baselines"]["E2_current"]["regimes"]["R0_clean"]["along_track_progress_m"]
    fastest = max(row["along_track_progress_m"] for row in coarse + refined if row["along_track_progress_m"] is not None)
    lowest_bias = min(abs(row["signed_surge_error_mps"])
                      for row in coarse + refined if row["signed_surge_error_mps"] is not None)
    calibration_note = (
        f"Across {len(coarse)} coarse and {len(refined)} refined evaluations, the smallest clean "
        f"absolute signed surge error was {lowest_bias:.6f} m/s. The highest clean progress "
        f"was {fastest:.4f} m versus the E2_current threshold of {MIN_PROGRESS_RATIO * e2_clean_progress:.4f} m."
    )
    weights = selected["weights"]
    return "\n\n".join([
        "# Advisor Gate 2",
        f"**Overall {_pass(all(row[-1] == 'PASS' for row in verdict_rows))}.** "
        f"Calibration froze `{selected['id']}` with SHA-256 `{selected['contract']['sha256']}`.",
        robustness._md_table(["Criterion", "Scope", "Verdict"], verdict_rows),
        calibration_note,
        f"The frozen contract uses Q = [{weights['q_lag']}, {weights['q_ct']}, 60, {weights['q_u']}, 1, 8], "
        f"R = [{weights['r_cm']}, {weights['r_dm']}], Rd = [{weights['rd']}, {weights['rd']}], "
        f"drag feedforward gain {weights['drag_ff_gain']}, and {weights['reference_lead_s']} s lead. "
        "The contract enables the WP-B1 monotonic reference window. Comparisons measure the combined "
        "contract change.",
        "The held-out batch used seed offsets 0, 1 and 2, with 36 episodes per regime and arm "
        "and 216 episode/regime observations per pooled arm. Progress is the maximum projected "
        "arc length. The progress gate divides group mean distances. Paired inference on the ratio "
        "uses the episode-level distance ratio minus 1. Signed surge averages true "
        "end-of-hold surge minus the reference at the nearest projected profile sample. "
        "The full-episode mean includes startup. E/m uses the integral of squared thrusts.",
        f"The R0 surge gate on calibration maneuvers caps absolute mean signed error at {MAX_SURGE_ERROR:.3f} m/s. "
        f"Across the 36 held-out R0 episodes per arm, the cap is {HELDOUT_MAX_SURGE_ERROR:.3f} m/s "
        f"({HELDOUT_MAX_SURGE_ERROR / hydro['u_nom']:.2%} of cruise speed) and the absolute mean signed error "
        "must be strictly smaller than both E0_base and E2_current.",
        "Normalized E/m rescales raw effort by the ratio of steady surge effort per meter at nominal "
        f"cruise ({hydro['u_nom']} m/s) to that at cruise plus signed surge error, with a 0.1 m/s floor. "
        "Tables and gates normalize the group means. Paired comparisons normalize each episode/regime "
        "observation before pooling. The proxy uses nominal surge drag coefficients "
        f"Xu = {hydro['xu']} and Xuu = {hydro['xuu']}.",
        "R0 requires CTE ≤ 0.95 × E2_current and DM at most E2_current in total or lower per meter. "
        "R2, R4 and R5 require CTE ≤ 1.01 × E2_current and strictly lower DM and opposing fraction. "
        "The episode-success and solve-time checks cover all six regimes.",
        *metric_sections,
        *pareto_sections,
        "## Live ROS 2 Jazzy",
        robustness._md_table(
            ["Episode", "Maneuver", "Evidence directory", "Checker", "Timed candidates",
             ">150 ms", ">200 ms", "Deadline rejections", "Reference", "Residual", "Solve", "Verdict"], live,
        ),
        "Each live run used the frozen 31-value contract, pooled GP snapshot, WF-ESO poles "
        "(0.80, 0.86), Z2 GP and smooth OOD. Residual replay takes the recorded frozen world-frame "
        "wrench as input and rebuilds the whole horizon. The deadline counters use candidate "
        "freeze-to-publication time and count deadline rejections separately.",
        "Paired effects below are v2 minus the named baseline. P values are two-sided Wilcoxon "
        "signed-rank tests, and 95% intervals use 10,000 paired bootstrap samples. Both are pointwise. "
        "Pooled inference first averages the six regimes within each episode and seed. "
        "Wins favor larger progress, absolute surge closer to zero, or smaller values for the other "
        "metrics. Ties use 0.0001 in native metric units. Native timings reflect host load.",
        *evidence_sections,
    ]) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    (args.out / "gate2_summary.md").write_text(render(args.out), encoding="utf-8")


if __name__ == "__main__":
    main()
