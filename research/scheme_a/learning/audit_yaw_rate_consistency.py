#!/usr/bin/env python3
"""WO-2a offline audit of the yaw-rate and commanded-heading references."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict
import json
import math
import multiprocessing
import os
from pathlib import Path
from unittest.mock import patch

# Match the WO-1a worker threading settings before importing NumPy/SciPy.
for thread_env in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
                   "BLIS_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ[thread_env] = "1"

import numpy as np
from scipy.stats import pearsonr, spearmanr

from closed_loop_metrics import load_jsonl, path_polyline_metrics, sha256_file
from eval_v9_post_audit_ab import CONTRACT, DEFAULT_LIB, DEFAULT_OUT as WO1A, LEARNING, _load_benchmark
from fusion_controller import FusionController

POST_AUDIT = WO1A.parent
OUTPUT = POST_AUDIT / "wo_02a_kinematic_audit"
PROGRESS = WO1A / "progress_ab.jsonl"
SEALED = POST_AUDIT.parent / (
    "scheme_A_oe_paper_v9_horizon_ppo_work/d3_ros2/ros2_144/nominal/v9_s42_best_cte/"
    "ep_50_test_heldout_combination_left_turn/attempt-x_mchv74/run/regulator.source.jsonl"
)
LIVE = POST_AUDIT / "wo_01b_ros2_sync/live/manifest"
V9 = "v9_s42_best_cte"
D12 = "d12_analytic"
DT = 0.2
N = 20
WORST_COUNT = 65
FOCUS_EPISODES = ("ep_50", "ep_51")
FOCUS_REGIMES = ("R0_clean", "R4_combined_nominal", "R5_combined_harsh")
WINDOWS = ("pre_peak_window", "other_ticks")


def residuals(ref: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Return signed residuals and wrapped forward heading rates for stages 0..19."""
    if ref.shape[-2:] != (6, N + 1) or not np.isfinite(ref).all():
        raise ValueError(f"Expected finite (..., 6, {N + 1}) reference, got {ref.shape}")
    increments = np.diff(ref[..., 2, :], axis=-1)
    heading_rate = ((increments + np.pi) % (2 * np.pi) - np.pi) / DT
    return ref[..., 5, :-1] - heading_rate, heading_rate


def distribution(values: np.ndarray) -> dict:
    return {
        "mean": float(np.mean(values)),
        "p95": float(np.percentile(values, 95, method="linear")),
        "max": float(np.max(values)),
    }


def correlations(x: np.ndarray, y: np.ndarray) -> dict:
    result = dict(n=int(x.size), r=None, p_pearson=None, rho=None, p_spearman=None)
    if x.size < 3 or np.ptp(x) == 0 or np.ptp(y) == 0:
        return result
    pearson, spearman = pearsonr(x, y), spearmanr(x, y)
    return dict(n=int(x.size), r=float(pearson.statistic), p_pearson=float(pearson.pvalue),
                rho=float(spearman.statistic), p_spearman=float(spearman.pvalue))


def summarize(delta: np.ndarray, action_r: np.ndarray) -> dict:
    absolute = np.abs(delta)
    stage0 = delta[:, 0]
    return {
        "ticks": len(delta),
        "abs_delta_all_stages": distribution(absolute),
        "max_stage_abs": distribution(absolute.max(axis=1)),
        "rms_stage_abs": distribution(np.sqrt(np.mean(delta**2, axis=1))),
        "stage0_abs": distribution(np.abs(stage0)),
        "action_delta_r_abs": distribution(np.abs(action_r)),
        "stage0_minus_action_abs": distribution(np.abs(stage0 - action_r)),
        "stage0_abs_vs_action_delta_r_abs": correlations(np.abs(stage0), np.abs(action_r)),
        "stage0_signed_vs_action_delta_r_signed": correlations(stage0, action_r),
    }


def audit_ros_log(path: Path) -> dict:
    records = load_jsonl(path)
    jobs = [row["job"] for row in records if row["type"] == "job"]
    by_tick = {job["target_tick"]: job for job in jobs}
    if not jobs or len(jobs) != len(by_tick):
        raise ValueError(f"Expected unique solve-job target ticks in {path}")
    if any((job["N"], job["dt"]) != (N, DT) or len(job["reference"]) != 6 * (N + 1)
           for job in jobs):
        raise ValueError(f"Unexpected solve-job horizon in {path}")
    # The ROS job packs six state values per stage.
    refs = np.asarray([job["reference"] for job in jobs]).reshape(-1, N + 1, 6).transpose(0, 2, 1)
    delta, heading_rate = residuals(refs)
    action_r = np.asarray([job["horizon_action"]["delta_r_radps"] for job in jobs])
    i = jobs.index(by_tick[34])
    tick34 = {
        "target_tick": 34,
        "job_id": jobs[i]["job_id"],
        "psi_cmd_0_rad": float(refs[i, 2, 0]),
        "psi_cmd_1_rad": float(refs[i, 2, 1]),
        "r_ref_0_radps": float(refs[i, 5, 0]),
        "dpsi_dt_0_radps": float(heading_rate[i, 0]),
        "delta_r_0_radps": float(delta[i, 0]),
        "action_delta_r_radps": float(action_r[i]),
    }
    source = [row for row in records if row["type"] == "source_summary"]
    if len(source) != 1 or source[0]["dropped"] != 0 or not source[0]["normal_source_complete"]:
        raise ValueError(f"Incomplete regulator source capture in {path}")
    if path == SEALED:
        values = (tick34["r_ref_0_radps"], tick34["dpsi_dt_0_radps"], tick34["delta_r_0_radps"])
        if tuple(round(value, 3) for value in values) != (0.293, 0.161, 0.132):
            raise ValueError(f"Sealed target tick 34 verification failed: {tick34}")
        tick34["verified_against_expected_rounded_values"] = True

    return {
        "path": str(path), "sha256": sha256_file(path),
        "arm": path.parts[-5], "episode": path.parts[-4],
        "source_summary": source[0], "tick_34": tick34,
        "summary": summarize(delta, action_r),
        "jobs": [
            {"target_tick": job["target_tick"], "job_id": job["job_id"],
             "horizon_action": job["horizon_action"], "delta_r_by_stage_radps": row.tolist()}
            for job, row in zip(jobs, delta, strict=True)
        ],
    }


def case_key(row: dict) -> tuple:
    return row["episode_name"], row["profile"], row["regime"], int(row["seed_offset"])


def focus_case(row: dict) -> bool:
    return (row["episode_name"][:5] in FOCUS_EPISODES and row["profile"] == "manifest"
            and row["regime"] in FOCUS_REGIMES)


def select_cases(rows: list[dict]) -> tuple[dict, dict, dict]:
    by_arm = {arm: {} for arm in (V9, D12)}
    for row in rows:
        arm = row["arm"]
        if arm in by_arm:
            key = case_key(row)
            if key in by_arm[arm] or not math.isfinite(row["cross_track_max_m"]):
                raise ValueError(f"Duplicate case or non-finite peak for {arm} {key}")
            by_arm[arm][key] = row
    v9, d12 = by_arm[V9], by_arm[D12]
    if len(v9) != 648 or v9.keys() != d12.keys():
        raise ValueError("Expected 648 complete v9/D12 case pairs in WO-1a progress")

    ranked = sorted(v9, key=lambda key: (v9[key]["cross_track_max_m"], key))
    worst = list(reversed(ranked[-WORST_COUNT:]))
    focus = [key for key in ranked if focus_case(v9[key])]
    if len(focus) != 18:
        raise ValueError("Expected 18 ep_50/ep_51 manifest cases including seed offsets")
    excluded = set(worst) | set(focus)
    strata = {}
    for key in ranked:
        row = v9[key]
        if key not in excluded:
            strata.setdefault((row["maneuver"], row["profile"]), []).append(key)
    maneuvers = sorted({maneuver for maneuver, _ in strata})
    profiles = sorted({profile for _, profile in strata})
    if len(maneuvers) != 6 or len(profiles) != 3 or len(strata) != 18:
        raise ValueError("Expected six maneuvers and three profiles in comparison pool")

    comparison = {}
    for i, maneuver in enumerate(maneuvers):
        # Each maneuver contributes two of each band. The doubled profile rotates.
        for profile, band in (
            (profiles[i % 3], "best"), (profiles[i % 3], "median"),
            (profiles[(i + 1) % 3], "best"), (profiles[(i + 2) % 3], "median"),
        ):
            candidates = strata[maneuver, profile]
            index = 0 if band == "best" else (len(candidates) - 1) // 2
            key = candidates[index]
            if key in comparison:
                raise ValueError(f"Best/median selection overlaps in {maneuver}, {profile}")
            comparison[key] = band

    labels = {key: ["worst_10pct"] for key in worst}
    labels.update({key: [band] for key, band in comparison.items()})
    for key in focus:
        labels.setdefault(key, []).append("ep50_ep51_manifest")
    return by_arm, labels, {
        "population_pairs": len(v9), "worst_pairs": len(worst), "comparison_pairs": len(comparison),
        "focus_pairs": len(focus), "focus_overlap_with_worst": len(set(focus) & set(worst)),
        "primary_correlation_pairs": len(worst) + len(comparison), "unique_replayed_pairs": len(labels),
        "comparison_by_maneuver": dict(Counter(v9[key]["maneuver"] for key in comparison)),
        "comparison_by_profile": dict(Counter(v9[key]["profile"] for key in comparison)),
        "comparison_by_band": dict(Counter(comparison.values())),
        "worst_peak_range_m": [v9[worst[-1]]["cross_track_max_m"], v9[worst[0]]["cross_track_max_m"]],
    }


def cte_trace(states: np.ndarray, path: np.ndarray) -> np.ndarray:
    """Distance to the nearest polyline segment, matching path_polyline_metrics."""
    points = path[:-1, :2]
    segments = np.diff(path[:, :2], axis=0)
    length_sq = np.sum(segments**2, axis=1)
    offsets = states[:, None, :2] - points
    along = np.sum(offsets * segments, axis=-1)
    tau = np.clip(np.divide(along, length_sq, out=np.zeros_like(along), where=length_sq > 1e-12), 0, 1)
    projection = points + tau[..., None] * segments
    distance_sq = np.sum((states[:, None, :2] - projection)**2, axis=-1)
    return np.sqrt(distance_sq.min(axis=1))


def replay_case(source: dict, ep: dict, snapshot_path: str) -> dict:
    benchmark = _load_benchmark()
    robustness = benchmark.robustness
    path, profile_rows = robustness._reference(ep, benchmark.TICKS)
    snapshot, policy, _ = benchmark._make_horizon_policy_fn(
        snapshot_path, path, profile_rows, zero_residual=source["arm"] == D12,
    )
    captured = []

    class RecordingController(FusionController):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs, decouple_path_tangent=True)
            if not self._solver_accepts_path_tangent:
                raise RuntimeError("Replay solver cannot receive the decoupled path tangent")

        def step(self, *args, horizon_action, **kwargs):
            control, diagnostics = super().step(*args, horizon_action=horizon_action, **kwargs)
            captured.append((diagnostics["reference"].copy(), asdict(horizon_action)))
            return control, diagnostics

    with patch.object(robustness, "FusionController", RecordingController):
        replay = robustness.run_robustness_episode(
            ep, source["arm"], source["regime"], ticks=benchmark.TICKS, plant_profile=source["profile"],
            contract_path=CONTRACT, arm_override=benchmark.BASE_C02_ARM, reference=(path, profile_rows),
            keep_trajectory=True, horizon_policy=policy, horizon_config=snapshot.horizon_config(),
        )
    if (len(captured) != benchmark.TICKS or replay["ticks_executed"] != benchmark.TICKS
            or replay["solver_failures"] != 0 or not replay["all_finite"]):
        raise RuntimeError(f"Incomplete replay for {source['arm']} {case_key(source)}")

    ref = np.stack([item[0] for item in captured])
    actions = [item[1] for item in captured]
    e_ct = cte_trace(replay["states_end"], path)
    t_peak = int(np.argmax(e_ct))
    start = max(0, t_peak - 15)
    pre_peak = (np.arange(len(e_ct)) >= start) & (np.arange(len(e_ct)) <= t_peak)
    delta, _ = residuals(ref)
    action_r = np.asarray([action["delta_r_radps"] for action in actions])
    duration = float(np.count_nonzero(e_ct > 0.30) * DT)
    geom = path_polyline_metrics(replay["states_end"], path, profile_rows[:, :3], dt_s=DT)
    if (not math.isclose(e_ct[t_peak], geom["cross_track_max_m"], rel_tol=0, abs_tol=1e-12)
            or duration != geom["cte_exceed_s_030"]):
        raise RuntimeError(f"Per-tick CTE differs from the WO-1a metric for {case_key(source)}")
    if not math.isclose(e_ct[t_peak], source["cross_track_max_m"], rel_tol=0, abs_tol=1e-9):
        raise RuntimeError(f"Replayed peak differs from the archived WO-1a peak for {case_key(source)}")
    if duration != source["cte_exceed_s_030"]:
        raise RuntimeError(f"Replayed exceedance differs from WO-1a for {case_key(source)}")
    return {
        **{key: source[key] for key in ("arm", "episode_name", "seed", "seed_offset", "maneuver", "profile", "regime")},
        "cross_track_max_m": float(e_ct[t_peak]),
        "cte_exceed_s_030": duration,
        "wo1a_cross_track_max_m": source["cross_track_max_m"],
        "wo1a_cte_exceed_s_030": source["cte_exceed_s_030"],
        "t_peak": t_peak, "pre_peak_bounds_inclusive": [start, t_peak],
        "all_ticks": summarize(delta, action_r),
        "pre_peak_window": summarize(delta[pre_peak], action_r[pre_peak]),
        "other_ticks": summarize(delta[~pre_peak], action_r[~pre_peak]),
        "trace": {"ref": ref, "e_ct_tick_m": e_ct, "horizon_action": actions},
        "_delta": delta, "_action_r": action_r,
    }


def replay_inputs(benchmark) -> tuple[dict, str]:
    import fusion_solver

    for module in (benchmark, benchmark.robustness, fusion_solver):
        if Path(module.__file__).resolve().parent != LEARNING:
            raise RuntimeError(f"Expected worktree-local module, got {module.__file__}")
    if benchmark.DT != DT:
        raise RuntimeError(f"Unexpected benchmark dt: {benchmark.DT}")
    meta_path = WO1A / "run_meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    lib = Path(os.environ.get("USV_ACADOS_LIB", "")).resolve(strict=True)
    if lib != DEFAULT_LIB.resolve(strict=True) or lib != Path(fusion_solver.DEFAULT_LIB_PATH).resolve(strict=True):
        raise RuntimeError(f"Set USV_ACADOS_LIB to {DEFAULT_LIB}")
    snapshot = Path(meta["snapshot_path"])
    inputs = {
        "lib": lib, "snapshot": snapshot, "contract": CONTRACT,
        "split": benchmark.robustness.SPLIT_MANIFEST, "gp": benchmark.robustness.GP_POOLED,
    }
    provenance = {}
    for name, path in inputs.items():
        digest = sha256_file(path)
        if digest != meta[f"{name}_sha256"]:
            raise ValueError(f"{name} SHA-256 differs from WO-1a metadata: {path}")
        provenance[name] = {"path": str(path), "sha256": digest}
    if provenance["snapshot"]["sha256"] != benchmark.EXPECTED_S42_BEST_CTE_SHA256:
        raise ValueError(f"Unexpected locked v9 snapshot: {snapshot}")
    for name, path in (("wo1a_meta", meta_path), ("wo1a_progress", PROGRESS)):
        provenance[name] = {"path": str(path), "sha256": sha256_file(path)}
    return provenance, str(snapshot)


def summarize_group(rows: list[dict]) -> dict:
    result = {"episodes": len(rows)}
    for window in WINDOWS:
        deltas, actions = [], []
        for row in rows:
            delta, action_r = row["_delta"], row["_action_r"]
            start, peak = row["pre_peak_bounds_inclusive"]
            mask = (np.arange(len(delta)) >= start) & (np.arange(len(delta)) <= peak)
            if window == "other_ticks":
                mask = ~mask
            deltas.append(delta[mask])
            actions.append(action_r[mask])
        result[window] = summarize(np.concatenate(deltas), np.concatenate(actions))
    return result


def episode_correlations(rows: list[dict], labels: dict) -> tuple[list[dict], list[dict]]:
    primary_keys = [key for key, groups in labels.items() if set(groups) & {"worst_10pct", "best", "median"}]
    all_rows = {(row["arm"], case_key(row)): row for row in rows}
    pairs = [(all_rows[V9, key], all_rows[D12, key]) for key in primary_keys]
    paired = [
        {"case_key": list(case_key(v9)), "v9_peak_m": v9["cross_track_max_m"],
         "d12_peak_m": d12["cross_track_max_m"],
         "v9_minus_d12_peak_m": v9["cross_track_max_m"] - d12["cross_track_max_m"]}
        for v9, d12 in pairs
    ]
    outcomes = {
        "cross_track_max_m": np.asarray([item["v9_peak_m"] for item in paired]),
        "cte_exceed_s_030": np.asarray([v9["cte_exceed_s_030"] for v9, _ in pairs]),
        "v9_minus_d12_peak_m": np.asarray([item["v9_minus_d12_peak_m"] for item in paired]),
    }
    results = []
    for window in ("all_ticks", "pre_peak_window"):
        for metric in ("abs_delta_all_stages", "max_stage_abs", "rms_stage_abs", "stage0_abs"):
            for statistic in ("mean", "p95"):
                v9_values = np.asarray([v9[window][metric][statistic] for v9, _ in pairs])
                d12_values = np.asarray([d12[window][metric][statistic] for _, d12 in pairs])
                for name, outcome in outcomes.items():
                    results.append({
                        "outcome": name, "predictor": "v9", "window": window, "metric": metric,
                        "statistic": statistic, **correlations(v9_values, outcome),
                    })
                results.append({
                    "outcome": "v9_minus_d12_peak_m", "predictor": "v9_minus_d12",
                    "window": window, "metric": metric, "statistic": statistic,
                    **correlations(v9_values - d12_values, outcomes["v9_minus_d12_peak_m"]),
                })
    return results, paired


def table(headers: tuple, rows) -> str:
    return "\n".join(["| " + " | ".join(header.replace("|", "\\|") for header in headers) + " |",
                      "|" + "|".join("---" for _ in headers) + "|",
                      *("| " + " | ".join(map(str, row)) + " |" for row in rows)])


def fmt(value: float | None) -> str:
    return "—" if value is None else f"{value:.6g}"


def triple(summary: dict, key: str) -> str:
    values = summary[key]
    return " / ".join(fmt(values[field]) for field in ("mean", "p95", "max"))


def render_markdown(doc: dict) -> str:
    cases, groups = doc["replay"], doc["group_summaries"]
    count = doc["selection"]
    ros = doc["ros"]
    tick = ros["sealed"]["tick_34"]
    lines = [
        "# WO-2a yaw-rate consistency audit",
        "",
        "For each frozen 6×21 reference, the signed residual is "
        "Δrⱼ = r_ref,ⱼ − wrap(ψ_cmd,ⱼ₊₁ − ψ_cmd,ⱼ) / 0.2 s, for j = 0…19.",
        "",
        "## ROS 2 solve-job references",
        "",
        f"Sealed ep_50 target tick 34 (job {tick['job_id']}) gives "
        f"r_ref,₀ = {tick['r_ref_0_radps']:.9f} rad/s, "
        f"dψ_cmd/dt = {tick['dpsi_dt_0_radps']:.9f} rad/s and "
        f"Δr₀ = {tick['delta_r_0_radps']:.9f} rad/s. "
        f"The logged action adds {tick['action_delta_r_radps']:.9f} rad/s. "
        "The three requested rounded values reproduce.",
        "",
        "Each row covers every logged solve job. Statistics are mean / P95 / max in rad/s.",
        "",
        table(("Run", "Episode", "Arm", "Jobs", "Per-tick max", "Per-tick RMS", "Stage 0",
               "|Action Δr|", "|Signed stage 0 − action Δr|"), (
            ("Sealed" if audit is ros["sealed"] else "WO-1b", audit["episode"][:5], audit["arm"],
             audit["summary"]["ticks"], *(triple(audit["summary"], key) for key in
             ("max_stage_abs", "rms_stage_abs", "stage0_abs", "action_delta_r_abs", "stage0_minus_action_abs")))
            for audit in [ros["sealed"], *ros["live"]]
        )),
        "",
        "## WO-1a decoupled replays",
        "",
        f"Replayed {count['unique_replayed_pairs']} matched v9/D12 pairs. The primary sample contains "
        f"the {count['worst_pairs']} highest WO-1a v9 peaks and {count['comparison_pairs']} "
        f"comparison cases. The {count['focus_pairs']} ep_50/ep_51 manifest pairs cover all "
        f"three seed offsets in R0, R4 and R5, with {count['focus_overlap_with_worst']} also in the worst group.",
        "",
        "The comparison sample takes 12 best and 12 lower-median ranks from the remaining "
        "maneuver × profile strata. It includes four cases per maneuver, eight per profile, "
        "and equal best/median counts within each maneuver and profile. Peak CTE ranks use "
        "the archived v9 metric with deterministic case-key tie breaking.",
        "",
        "Each tick pairs the solver reference and action with the end-of-tick distance to "
        "the original path polyline. The pre-peak window is inclusive "
        "[max(0, t_peak − 15), t_peak], with the first peak used for ties. "
        "All other indices form the other-ticks window.",
        "",
        f"All {len(cases)} replay peaks match WO-1a within 1e-9 m "
        f"(maximum difference {doc['max_wo1a_peak_replay_diff_m']:.3g} m). "
        "Time above 0.30 m matches for every replay.",
    ]
    headers = ("Cohort", "Arm", "Episodes", "Window", "Ticks", "Per-tick max", "Per-tick RMS",
               "Stage 0", "|Action Δr|", "|Signed stage 0 − action Δr|")
    lines += [
        "",
        "### Window comparisons",
        "",
        "The table pools ticks within each cohort, arm and window. "
        "Statistics are mean / P95 / max in rad/s. Each arm uses its own peak tick.",
        "",
        table(headers, (
            (group["label"], group["arm"], group["episodes"], window, group[window]["ticks"],
             *(triple(group[window], key) for key in ("max_stage_abs", "rms_stage_abs", "stage0_abs",
                                                      "action_delta_r_abs", "stage0_minus_action_abs")))
            for group in groups for window in WINDOWS
        )),
        "",
        "### Stage 0 and the yaw-rate action",
        "",
        "The table compares |Δr₀| with |action Δr| at each tick. The JSON also contains signed correlations. "
        "A constant action leaves the correlation undefined (—).",
        "",
        table(("Cohort", "Arm", "Window", "N", "Pearson r", "Spearman ρ"), (
            (group["label"], group["arm"], window, corr["n"], fmt(corr["r"]), fmt(corr["rho"]))
            for group in groups for window in WINDOWS
            for corr in (group[window]["stage0_abs_vs_action_delta_r_abs"],)
        )),
        "",
        "### Episode-level correlations",
        "",
        f"Primary sample n = {count['primary_correlation_pairs']}. "
        "The stage distribution pools all 20 stages across ticks within each episode window. "
        "The other distributions operate on per-tick stage max, RMS or stage-0 magnitude. "
        "The paired predictor subtracts the matching D12 episode statistic from v9. "
        "For pre-peak paired predictors, each arm contributes its own pre-peak window.",
        "",
        "P-values are two-sided and unadjusted. Cases repeat episode templates across "
        "profiles, regimes and seed offsets. Selection on v9 peak CTE and the resulting "
        "dependence limit population inference from the coefficients and nominal p-values.",
        "",
        table(("Outcome", "Predictor arm", "Window", "Residual metric", "Statistic",
               "N", "Pearson r", "Pearson p", "Spearman ρ", "Spearman p"), (
            (row["outcome"], row["predictor"], row["window"], row["metric"], row["statistic"],
             row["n"], *(fmt(row[field]) for field in ("r", "p_pearson", "rho", "p_spearman")))
            for row in doc["episode_correlations"]
        )),
        "",
        "The JSON includes each replay's zero-based peak index, window bounds, per-episode "
        "statistics and tick-aligned 6×21 reference matrices, path CTE and actions.",
        "",
    ]
    return "\n".join(lines)


def write_json(path: Path, doc: dict) -> None:
    # Encode one episode at a time so full-precision trace serialization stays bounded.
    def encode(value):
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
                          default=np.ndarray.tolist)

    with path.open("w", encoding="utf-8") as handle:
        handle.write("{\n")
        for key, value in doc.items():
            if key != "replay":
                handle.write(f"{encode(key)}:{encode(value)},\n")
        handle.write('"replay":[\n')
        for index, row in enumerate(doc["replay"]):
            handle.write(",\n" if index else "")
            handle.write(encode({key: value for key, value in row.items() if not key.startswith("_")}))
        handle.write("\n]\n}\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=min(16, os.cpu_count() or 1))
    args = parser.parse_args()
    if args.out_dir.resolve() != OUTPUT.resolve():
        parser.error(f"--out-dir must be {OUTPUT}")
    if args.workers < 1:
        parser.error("--workers must be positive")

    benchmark = _load_benchmark()
    provenance, snapshot = replay_inputs(benchmark)
    live_paths = sorted(LIVE.glob("*/*/attempt-*/run/regulator.source.jsonl"))
    expected_runs = {(arm, episode) for arm in (V9, D12) for episode in FOCUS_EPISODES}
    if len(live_paths) != 4 or {(p.parts[-5], p.parts[-4][:5]) for p in live_paths} != expected_runs:
        raise ValueError(f"Expected the four WO-1b manifest regulator logs under {LIVE}")
    ros = {"sealed": audit_ros_log(SEALED), "live": [audit_ros_log(path) for path in live_paths]}
    print(f"Sealed tick 34 verified; audited {len(ros['live'])} live logs.", flush=True)

    by_arm, labels, selection = select_cases(load_jsonl(PROGRESS))
    episodes = {(ep["episode_name"], ep["seed_offset"]): ep
                for ep in benchmark.expand_seed_episodes(benchmark.heldout_base_episodes())}
    tasks = [(by_arm[arm][key], episodes[key[0], key[3]], snapshot) for key in labels for arm in (V9, D12)]
    rows = []
    print(f"Replaying {len(tasks)} WO-1a episodes with {args.workers} workers.", flush=True)
    with ProcessPoolExecutor(max_workers=args.workers, mp_context=multiprocessing.get_context("spawn"),
                             initializer=_load_benchmark) as pool:
        futures = [pool.submit(replay_case, *task) for task in tasks]
        for future in futures:
            row = future.result()
            row["cohorts"] = labels[case_key(row)]
            rows.append(row)
            if len(rows) % 20 == 0 or len(rows) == len(tasks):
                print(f"Verified replays {len(rows)}/{len(tasks)}", flush=True)

    group_summaries = []
    for arm in (V9, D12):
        arm_rows = [row for row in rows if row["arm"] == arm]
        for group in ("worst_10pct", "best", "median"):
            selected = [row for row in arm_rows if group in row["cohorts"]]
            group_summaries.append({"label": group, "arm": arm, **summarize_group(selected)})
        for episode in FOCUS_EPISODES:
            for regime in FOCUS_REGIMES:
                selected = [row for row in arm_rows if "ep50_ep51_manifest" in row["cohorts"]
                            and row["episode_name"].startswith(episode + "_") and row["regime"] == regime]
                group_summaries.append({"label": f"{episode} / {regime}", "arm": arm,
                                        **summarize_group(selected)})

    correlation_rows, paired = episode_correlations(rows, labels)
    doc = {
        "dt_s": DT, "horizon_steps": N, "decouple_path_tangent": True, "inputs": provenance, "ros": ros,
        "selection": selection, "group_summaries": group_summaries, "episode_correlations": correlation_rows,
        "primary_sample_pairs": paired, "replay": rows,
        "max_wo1a_peak_replay_diff_m": max(abs(row["cross_track_max_m"] - row["wo1a_cross_track_max_m"])
                                            for row in rows),
    }
    args.out_dir.mkdir(parents=True, exist_ok=True)
    json_path = args.out_dir / "yaw_rate_consistency_audit.json"
    md_path = args.out_dir / "yaw_rate_consistency_audit.md"
    write_json(json_path, doc)
    md_path.write_text(render_markdown(doc), encoding="utf-8")
    print(json_path, md_path, sep="\n", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
