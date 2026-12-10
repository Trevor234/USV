"""Read and reconcile the frozen inputs shared by the publication assets."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
from collections import defaultdict
from dataclasses import dataclass
from itertools import product
from pathlib import Path
from statistics import mean, stdev

import numpy as np

PACKAGE_DIR = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_DIR.parents[3]
WORKDIR_D = Path(
    "/home/trevor/MPC/03_方案A_研发全周期产物库/08_后续研发与新批次产物/"
    "scheme_A_oe_paper_v9_horizon_ppo_work"
)
PAPER_DIR = WORKDIR_D / "paper_oe_v9"
TECTONIC = WORKDIR_D.with_name("scheme_A_oe_paper_v8_work") / "tools/tectonic"

FROZEN_INPUTS = {
    "contract": (
        REPO_ROOT / "research/scheme_a/src/usv_research_safety_cpp/model/contract_controlled_sim_energy_v2.json",
        "bf413e6903cf59e8b9def3157d78c6edc223b474c3ee93974a492888016c2452",
    ),
    "d0": (WORKDIR_D / "d0_probe/d0_leverage_summary.json",
           "deccf5fe70c57ad36a3867be4d2030b38cb966c01141da4e0c76d66c1d941b77"),
    "d1": (WORKDIR_D / "d1_multiseed/multiseed_r5_calibration_summary.json",
           "7f9085b86f3cfb8802efd3daf808d1a4df23c3ac9a018271cba930612da4afc7"),
    "d1b": (WORKDIR_D / "d1b_cpp/cpp_parity_and_timing_report.json",
            "066a3d8583aa0e789694eb3d5febcf8cf11f81538069b4123c0490eb18e90a9b"),
    "d2": (WORKDIR_D / "d2_eval/wp_d2_final_test_summary.json",
           "ded63690998cbe1a23908c1860f0987e7ff15495ad78413e8dcc6fe9986c7464"),
    "ab_rollouts": (WORKDIR_D / "d2_eval/progress_d2_suite_ab.jsonl",
                    "d48b4a425d0e735a807b2ac52416883a958d81c4e2fd38fc987ed56ea534ccaf"),
    "e1_rollouts": (WORKDIR_D / "d2_eval/progress_d2_suite_e1.jsonl",
                    "320d18d33eb6793db6b1057e14c2e591ff5773cc4106cd807311fde0de5bb946"),
    "e1_traces": (WORKDIR_D / "d2_eval/suite_e1_v9_switch_traces.json",
                  "7b0d69c80ce1618ecbd39341ee7c530e6f686996bb3e1e3a6770185441ea2c3f"),
    "e2": (WORKDIR_D / "d2_eval/suite_e2_v9_case_study.json",
           "dc09335e50bf1d6f8698927b054a7cdd2d255d634002c1c7f067c24a19e00949"),
    "ros": (WORKDIR_D / "d3_ros2/ros2_v9_summary.json",
            "5d9b05809d4ea68dbf930d17e23a6df238a264d262b76c66d8d7f447b35108e5"),
    "policy_s42": (WORKDIR_D / "rl_models/v9r5_horizon_s42/best_cte/horizon_policy.json",
                   "1e0dfa032060003953cc5ba0829d95f6baf0313895a0ee97709147f2ab4f5b3f"),
}
OPTION_B_LOG_HASHES = {
    "progress_suite_ab.jsonl": "568834bf254c42ab291acc08f607a6d73a55cb07b1691883ef7ff749c65b2fda",
    "progress_suite_e1.jsonl": "8d959e31cedb7bece1ce3189144497e7d8d35717647f8f6e06bbca1eed332ef3",
}
TRAINING_INPUTS = {
    "training_summary": (WORKDIR_D / "rl_models/v9r5_horizon_s42/train_summary.json",
                         "2b62cc08d946512a51c42fae33d8e92130b4aa076e111a2187dcb70bcc10dd99"),
    "training_log": (WORKDIR_D / "d1_pilot/train_r5_s42.log",
                     "5d9dcaec1a6b94487bb365517e1e5b6d6148f2e50d0747704adb158d6c0a7b36"),
}

CTE = "cross_track_rmse_m"
MEAN_CTE = "cross_track_mean_ep_rmse_m"
PROGRESS = "along_track_progress_m"
ENERGY = "energy_per_meter_speed_norm"
TV = "tv_per_step"
GP_DOB = "gp_dob_nmpc"
V8 = "gp_dob_ppo_v8_smooth"
C02 = "adaptive_gp_dob_nmpc"
D12 = "d12_analytic"
V9 = "v9_s42_best_cte"
FIVE = "v9_5seed_cell_mean"
PROFILES = ("manifest", "nominal", "negative_combination")
PROFILE_LABELS = dict(zip(PROFILES, ("Manifest", "Nominal", "Neg. combination")))
AB_PROFILES = ("pooled", *(f"profile:{profile}" for profile in PROFILES))
ROS_ARMS = (GP_DOB, C02, D12, V9)
CORE_ARMS = (GP_DOB, C02, V9)
BASELINES = ("tuned_los_pid", "nominal_nmpc", "gp_z2_only", "dob_nmpc", GP_DOB, V8, C02, D12)
MAIN_ARMS = (*BASELINES, V9, FIVE)
REGIME_ARMS = (GP_DOB, V8, C02, D12, V9, FIVE)
LATENCIES = ("solver_backend_ms", "horizon_policy_ms", "solver_plus_policy_ms",
             "prepare_to_submit_ms", "freeze_to_publish_e2e_ms")
DEADLINES = ("deadline_150ms_misses", "deadline_200ms_misses",
             "job_deadline_rejections", "worker_original_deadline_misses")
SINGLE_COL_W = 3.54
DOUBLE_COL_W = 7.28
DPI = 300

OKABE_ITO = {
    "black": "#000000", "orange": "#E69F00", "sky": "#56B4E9", "green": "#009E73",
    "yellow": "#F0E442", "blue": "#0072B2", "vermilion": "#D55E00", "purple": "#CC79A7",
}


@dataclass(frozen=True)
class Series:
    label: str
    color: str
    marker: str
    linestyle: str


_SERIES = {
    "tuned_los_pid": ("Tuned LOS+PID", "black", "x", ":"),
    "nominal_nmpc": ("Nominal NMPC", "orange", "s", "--"),
    "gp_z2_only": ("GP-NMPC", "sky", "D", ":"),
    "dob_nmpc": ("DOB-NMPC", "purple", "v", "-."),
    GP_DOB: ("GP+DOB", "blue", "o", "--"),
    V8: ("v8 smooth", "purple", "h", ":"),
    C02: ("c02", "vermilion", "s", "-."),
    D12: ("D12", "orange", "^", "--"),
    V9: ("v9 s42", "green", "o", "-"),
    FIVE: ("v9 (5 seeds)", "black", "D", "-"),
    "v9_s101_best_cte": ("v9 s101", "blue", "v", "--"),
    "v9_s202_best_cte": ("v9 s202", "sky", ">", "-."),
    "v9_s303_best_cte": ("v9 s303", "purple", "P", ":"),
    "v9_s404_best_cte": ("v9 s404", "vermilion", "X", "--"),
}
SERIES = {arm: Series(label, OKABE_ITO[color], marker, line)
          for arm, (label, color, marker, line) in _SERIES.items()}


def apply_oe_style() -> None:
    from matplotlib import rcParams

    rcParams.update({
        "figure.dpi": 150, "savefig.dpi": DPI, "pdf.fonttype": 42, "ps.fonttype": 42,
        "font.family": "DejaVu Sans", "font.size": 8.5, "axes.titlesize": 9,
        "axes.labelsize": 8.5, "xtick.labelsize": 8, "ytick.labelsize": 8,
        "legend.fontsize": 8, "legend.frameon": False, "axes.spines.top": False,
        "axes.spines.right": False, "axes.axisbelow": True, "axes.grid": True,
        "grid.color": "#d5dde4", "grid.linewidth": 0.55, "lines.linewidth": 1.35,
        "lines.markersize": 4, "axes.labelcolor": "#17232c", "text.color": "#17232c",
    })


def checked_bytes(path: Path, expected_sha256: str) -> bytes:
    raw = path.read_bytes()
    actual = hashlib.sha256(raw).hexdigest()
    if actual != expected_sha256:
        raise ValueError(f"SHA-256 mismatch for {path}: expected {expected_sha256}, got {actual}")
    return raw


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _jsonl(raw: bytes) -> list[dict]:
    header, *rows = (json.loads(line) for line in raw.splitlines() if line.strip())
    require(set(header) == {"signature"} and len(bytes.fromhex(header["signature"])) == 32,
            "Invalid rollout signature header")
    return rows


def _match(actual, expected, context: str) -> None:
    if isinstance(expected, dict):
        require(actual.keys() == expected.keys(), f"Unexpected fields in {context}")
        for key in expected:
            _match(actual[key], expected[key], f"{context}.{key}")
    elif isinstance(expected, float):
        require(actual is not None and math.isclose(actual, expected, abs_tol=1e-12, rel_tol=0),
                f"{context}: {actual} != {expected}")
    else:
        require(actual == expected, f"{context}: {actual} != {expected}")


def _finite_mean(values):
    valid = [value for value in values if value is not None and math.isfinite(value)]
    return float(np.mean(valid)) if valid else None


def case_key(row: dict) -> tuple:
    return tuple(row[key] for key in ("profile", "regime", "episode_name", "seed_offset", "seed"))


def scoped_rows(rows: list[dict], scope: str) -> list[dict]:
    if scope == "pooled":
        return rows
    field, value = scope.split(":", 1)
    return [row for row in rows if row[field] == value]


def seed_arms(sources: dict) -> tuple[str, ...]:
    return tuple(f"v9_s{seed}_best_cte" for seed in sources["d1"]["multiseed_summary"]["best_cte"]["seeds"])


def scope_stats(arms: dict, seeds: tuple[str, ...], scope: str, metric: str) -> tuple[float, float]:
    values = [arms[arm][scope][metric] for arm in seeds]
    return mean(values), stdev(values)


def ab_aggregate(rows: list[dict]) -> dict:
    ctes = [row[CTE] for row in rows if row["success"] and row[CTE] is not None]
    return {
        "N": len(rows),
        "successful_episodes": sum(row["success"] for row in rows),
        "success_pct": 100.0 * sum(row["success"] for row in rows) / len(rows),
        "solver_failures": sum(row["solver_failures"] for row in rows),
        CTE: float(np.sqrt(np.mean(np.square(ctes)))) if ctes else None,
        MEAN_CTE: _finite_mean(row[CTE] for row in rows),
        **{key: _finite_mean(row.get(key) for row in rows)
           for key in (PROGRESS, "energy_per_meter", ENERGY, TV, "solver_ms_mean")},
        **{key: max((row[key] for row in rows if row.get(key) is not None), default=None)
           for key in ("cross_track_max_m", "solver_ms_max")},
    }


def reconcile_ab(sources: dict) -> dict[str, dict[tuple, dict]]:
    rows_by_arm = defaultdict(dict)
    for row in (*sources["option_b_ab_rollouts"], *sources["ab_rollouts"]):
        key = case_key(row)
        arm = rows_by_arm[row["arm"]]
        require(key not in arm, f"Duplicate Suite A/B key {row['arm']}: {key}")
        require(row["split"] == sources["d2"]["split"], f"Unexpected Suite A/B split: {key}")
        arm[key] = row

    suite = sources["d2"]["suite_ab"]
    arms = suite["arms"]
    seeds = seed_arms(sources)
    expected_keys = rows_by_arm[V9].keys()
    require(set(rows_by_arm) == set(arms) - {FIVE}, "Suite A/B arm coverage mismatch")
    require(all(rows.keys() == expected_keys for rows in rows_by_arm.values()),
            "Suite A/B arm case coverage mismatch")
    for key in sorted(expected_keys):
        members = [rows_by_arm[seed][key] for seed in seeds]
        rows_by_arm[FIVE][key] = {
            **members[0], "arm": FIVE,
            "success": all(r["success"] for r in members),
            "solver_failures": sum(r["solver_failures"] for r in members),
            "solver_ms_max": max(r["solver_ms_max"] for r in members),
            **{field: _finite_mean(r[field] for r in members)
               for field in (CTE, PROGRESS, "energy_per_meter", ENERGY, TV,
                             "cross_track_max_m", "solver_ms_mean")},
        }

    for arm, scopes in arms.items():
        rows = list(rows_by_arm[arm].values())
        for scope, reported in scopes.items():
            _match(ab_aggregate(scoped_rows(rows, scope)), reported, f"AB {arm}/{scope}")

    for scope, stats in suite["v9_5seed_summary"].items():
        values = [1000 * arms[arm][scope][CTE] for arm in seeds]
        pooled_mean, pooled_sd = mean(values), stdev(values)
        c02_mm, d12_mm = (1000 * arms[arm][scope][CTE] for arm in (C02, D12))
        prog_mean, prog_sd = scope_stats(arms, seeds, scope, PROGRESS)
        energy_mean, energy_sd = scope_stats(arms, seeds, scope, ENERGY)
        tv_mean, tv_sd = scope_stats(arms, seeds, scope, TV)
        _match({
            "n_seeds": len(seeds), "cte_mean_mm": pooled_mean, "cte_std_mm": pooled_sd,
            "cte_min_mm": min(values), "cte_max_mm": max(values),
            "cte_median_mm": float(np.median(values)),
            "delta_vs_c02_mean_mm": pooled_mean - c02_mm,
            "delta_vs_d12_mean_mm": pooled_mean - d12_mm,
            "prog_mean_m": prog_mean, "prog_std_m": prog_sd,
            "energy_norm_mean": energy_mean, "energy_norm_std": energy_sd,
            "tv_mean": tv_mean, "tv_std": tv_sd,
            "total_solver_failures": sum(arms[arm][scope]["solver_failures"] for arm in seeds),
            "seeds_beating_c02": sum(value < c02_mm for value in values),
            "seeds_beating_d12": sum(value < d12_mm for value in values),
        }, stats, f"AB pooled quadratic seed statistics/{scope}")
    for target, metrics in sources["d2"]["paired_holm"].items():
        for scope, comparisons in metrics[CTE].items():
            rows = scoped_rows(list(rows_by_arm[target].values()), scope)
            for comparator, stats in comparisons.items():
                deltas = [row[CTE] - rows_by_arm[comparator][case_key(row)][CTE]
                          for row in rows if row["success"]
                          and rows_by_arm[comparator][case_key(row)]["success"]]
                _match(len(deltas), stats["n"], f"AB paired count/{target}/{scope}/{comparator}")
                _match(mean(deltas), stats["mean_diff"], f"AB paired mean/{target}/{scope}/{comparator}")
    return dict(rows_by_arm)


def e1_key(row: dict) -> tuple:
    return tuple(row[key] for key in ("profile", "to_profile", "regime", "arm"))


def reconcile_e1(sources: dict) -> tuple[dict, int]:
    groups = defaultdict(list)
    switch_ticks = set()
    seen = set()
    dt = sources["contract"]["dt"]
    for row in (*sources["option_b_e1_rollouts"], *sources["e1_rollouts"]):
        group = e1_key(row)
        key = (*group, row["episode_name"], row["seed"], row["seed_offset"])
        require(key not in seen, f"Duplicate Suite E1 rollout: {key}")
        seen.add(key)
        groups[group].append(row)
        settled = row["settling"]
        if settled["tick"] is not None:
            switch_ticks.add(settled["tick"] - round(settled["seconds"] / dt))

    report = sources["d2"]["suite_e1"]
    require(len(switch_ticks) == 1, f"Inconsistent Suite E1 switch ticks: {switch_ticks}")
    switch_tick = switch_ticks.pop()
    require(len(seen) == report["rollouts"] and len(groups) == len(report["groups"]),
            "Suite E1 coverage mismatch")
    for record in report["groups"]:
        key = tuple(record[field] for field in ("from_profile", "to_profile", "regime", "arm"))
        rows = groups[key]
        recovered = [r["settling"]["seconds"] for r in rows if r["settling"]["seconds"] is not None]
        _match({
            "N": len(rows), "solver_failures": sum(r["solver_failures"] for r in rows),
            "cte_mm": 1000 * mean(r[CTE] for r in rows),
            "pre_cte_mm": 1000 * mean(r["pre"][CTE] for r in rows),
            "post_cte_mm": 1000 * mean(r["post"][CTE] for r in rows),
            "pre_beta_mean": mean(r["pre"]["gp_trust_beta_mean"] for r in rows),
            "post_beta_mean": mean(r["post"]["gp_trust_beta_mean"] for r in rows),
            "settling_reached": len(recovered),
            "settling_mean_s": mean(recovered) if recovered else None,
        }, {k: v for k, v in record.items() if k not in ("from_profile", "to_profile", "regime", "arm")},
            f"E1 {key}")

    trace_keys = set()
    for trace in sources["e1_traces"]["traces"]:
        key = e1_key(trace)
        episode = trace["episode_name"]
        matches = [row for row in groups[key] if row["episode_name"] == episode]
        require(len(matches) == 1 and (key, episode) not in trace_keys, f"Unpaired E1 trace: {key}/{episode}")
        trace_keys.add((key, episode))
        ticks, cte, beta = (trace[name] for name in ("tick", "cte_m", "gp_trust_beta_trace"))
        row = matches[0]
        require(ticks == list(range(row["ticks_executed"])) and len(cte) == len(beta) == len(ticks)
                and all(math.isfinite(value) for value in (*cte, *beta)), f"Invalid E1 trace: {key}/{episode}")
        threshold = row["threshold"]
        reached = next((tick for tick in ticks[switch_tick:]
                        if (beta[tick] >= threshold if key[1] == "manifest" else beta[tick] <= threshold)), None)
        _match(reached, row["settling"]["tick"], f"E1 trace recovery/{key}/{episode}")
    return dict(groups), switch_tick


def _ros_aggregate(rows: list[dict], planned: int) -> dict:
    passed = [r for r in rows if r["passed"]]
    gates = ("reference_gate", "residual_gate", "solve_gate")
    latencies = {}
    for key in LATENCIES:
        samples = [value for row in passed for value in row["latency_samples_ms"][key]]
        latencies[key] = {
            "count": len(samples), "mean": _finite_mean(samples),
            **{f"p{q}": float(np.percentile(samples, q)) if samples else None for q in (50, 95, 99)},
            "max": max(samples, default=None),
        }
    beta = [r["gp_trust_beta"] for r in passed if r["gp_trust_beta"]["samples"]]
    horizon = [r["horizon_telemetry"] for r in passed if r["horizon_telemetry"]["samples"]]
    return {
        "planned": planned, "recorded": len(rows), "all_passed": len(passed),
        "runner_passed": sum(r["returncodes"].get("runner") == 0 for r in rows),
        "checker_passed": sum(r["checker_passed"] for r in rows),
        "clone_passed": sum(r["clone_passed"] for r in rows),
        "closed_loop_success": sum(r["success"] for r in passed),
        "clone_gate_passes": {gate: sum(r["clone_gates"][gate]["passed"] for r in rows) for gate in gates},
        "clone_max_abs_diff": {
            label: max((r["clone_gates"][gate][key] for r in passed if key in r["clone_gates"][gate]),
                       default=None)
            for label, gate, key in (
                ("reference_gate", "reference_gate", "max_abs_diff"),
                ("residual_gate", "residual_gate", "max_abs_diff"),
                ("solve_gate_n", "solve_gate", "max_abs_diff_n"),
                ("horizon_action", "reference_gate", "horizon_action_max_abs_diff"),
            )
        },
        "min_clone_residual_checked": min(r["clone_gates"]["residual_gate"]["checked"] for r in passed),
        "min_clone_residual_coverage": min(r["clone_gates"]["residual_gate"]["coverage"] for r in passed),
        "min_candidate_ticks_in_window": min(r["candidate_ticks_in_window"] for r in passed),
        "min_accepted_decisions_in_window": min(r["accepted_decisions_in_window"] for r in passed),
        **latencies, **{key: sum(r[key] for r in passed) for key in DEADLINES},
        **{key: mean(r[key] for r in passed) for key in
           (CTE, "active_cross_track_rmse_m", "energy_per_meter", ENERGY, TV, PROGRESS, "signed_surge_error_mps")},
        "gp_trust_beta": {
            "episodes": len(beta), "samples": sum(r["samples"] for r in beta),
            **{key: mean(r[key] for r in beta) if beta else None
               for key in ("mean", "p10", "p90", "final", "last_25_mean")},
        },
        "horizon_telemetry": {
            "episodes": len(horizon), "samples": sum(r["samples"] for r in horizon),
            **{key: mean(r[key] for r in horizon) if horizon else None
               for key in ("delta_psi_abs_mean", "delta_n_abs_mean", "delta_r_abs_mean", "delta_lead_mean")},
            "prog_idx_final_min": min((r["prog_idx_final"] for r in horizon if r["prog_idx_final"] is not None),
                                      default=None),
        },
    }


def reconcile_ros(ros: dict) -> None:
    runs = ros["runs"]
    config = ros["configuration"]
    episodes = [ep["episode_name"] for ep in config["episodes"]]
    require(set(config["arms"]) == set(ROS_ARMS) and set(ros["scopes"]) == {*PROFILES, "pooled"},
            "Unexpected ROS 2 subsets")
    expected = set(product(episodes, PROFILES, ROS_ARMS))
    require(len(runs) == len(expected) and {tuple(r["case"]) for r in runs} == expected,
            "ROS 2 runs do not cover the planned episode/profile/arm matrix")
    _match(_ros_aggregate(runs, len(expected)), ros["total"], "ROS 2 total")
    core = [r for r in runs if r["case"][2] in CORE_ARMS]
    _match(_ros_aggregate(core, len(episodes) * len(PROFILES) * len(CORE_ARMS)),
           ros["core_108_total"], "ROS 2 core")
    for scope, scope_doc in ros["scopes"].items():
        profiles = PROFILES if scope == "pooled" else (scope,)
        require(set(scope_doc["arms"]) == set(ROS_ARMS), f"Incomplete ROS 2 scope {scope}")
        scoped = [r for r in runs if r["case"][1] in profiles]
        for arm, report in scope_doc["arms"].items():
            selected = [r for r in scoped if r["case"][2] == arm]
            _match(_ros_aggregate(selected, len(episodes) * len(profiles)), report, f"ROS 2 {scope}/{arm}")
        by_case = {tuple(r["case"]): r for r in scoped if r["passed"]}
        for comparison, metrics in scope_doc["paired"].items():
            target, baseline = comparison.split("_vs_")
            pairs = {(ep, profile): by_case[ep, profile, target][CTE] - by_case[ep, profile, baseline][CTE]
                     for ep, profile in product(episodes, profiles)
                     if (ep, profile, target) in by_case and (ep, profile, baseline) in by_case}
            _match(len(pairs), metrics[CTE]["n"], f"ROS 2 paired count/{scope}/{comparison}")
            _match(mean(pairs.values()), metrics[CTE]["mean_diff"], f"ROS 2 paired mean/{scope}/{comparison}")
            if scope == "pooled":
                clusters = [mean(pairs[ep, profile] for profile in profiles) for ep in episodes
                            if all((ep, profile) in pairs for profile in profiles)]
                cluster = metrics[CTE]["episode_cluster"]
                _match(len(clusters), cluster["n"], f"ROS 2 cluster count/{comparison}")
                _match(mean(clusters), cluster["mean_diff"], f"ROS 2 cluster mean/{comparison}")
    comparison = ros["option_b_live_comparison"]
    require(comparison["available"], "Option B ROS 2 reproducibility evidence missing")
    for arm, scopes in comparison["diffs"].items():
        for scope, row in scopes.items():
            option_a = 1000 * ros["scopes"][scope]["arms"][arm][CTE]
            _match(option_a, row["option_a_d3_cte_mm"], f"ROS 2 reproducibility/{arm}/{scope}")
            _match(option_a - row["option_b_cte_mm"], row["delta_mm"], f"ROS 2 reproducibility delta/{arm}/{scope}")


def representative_probes(d0: dict) -> list[str]:
    candidates = d0["candidates"]
    winners = [min((key for key, row in candidates.items() if row["config"]["phase"] == axis),
                   key=lambda key: (candidates[key]["pooled"]["solver_failures"],
                                    candidates[key]["pooled"][CTE], key))
               for axis in ("A", "A-curvature", "B", "C", "D")]
    return list(dict.fromkeys(("c02", "oracle_beta_c02", *winners, d0["analytic_horizon_shaped_c02"])))


def actor_widths(policy: dict) -> tuple[int, ...]:
    return (policy["obs_dim"], *(len(layer["bias"]) for layer in policy["actor_layers"]))


def load_trajectory(case: dict, trajectory_hashes: dict[str, str]) -> dict[str, np.ndarray]:
    name = case["trace_csv"]
    require(Path(name).name == name, f"Invalid trajectory name: {name}")
    raw = checked_bytes(WORKDIR_D / "d2_eval" / name, trajectory_hashes[name])
    rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8"))))
    require(len(rows) == case["ticks_executed"], f"Trajectory tick count mismatch: {name}")
    data = {key: np.asarray([float(row[key]) for row in rows])
            for key in ("t_s", "x", "y", "cte_m", "nearest_idx", "jump", "ordered_s")}
    require(all(np.isfinite(values).all() for values in data.values()), f"Invalid trajectory data: {name}")
    _match(int(data["jump"].sum()), case["jump_count"], f"trajectory jumps/{name}")
    return data


def load_frozen_sources() -> dict:
    """Load the 11 pinned inputs, read supplemental evidence, and reject aggregate drift."""
    sources = {}
    for key, (path, sha) in FROZEN_INPUTS.items():
        raw = checked_bytes(path, sha)
        sources[key] = _jsonl(raw) if path.suffix == ".jsonl" else json.loads(raw)

    option_b = sources["d2"]["inputs"]["option_b_summary"]
    option_b_path = Path(option_b["path"])
    checked_bytes(option_b_path, option_b["sha256"])
    for key in ("ab", "e1"):
        name = f"progress_suite_{key}.jsonl"
        sources[f"option_b_{key}_rollouts"] = _jsonl(
            checked_bytes(option_b_path.with_name(name), OPTION_B_LOG_HASHES[name]))

    for key, (path, sha) in TRAINING_INPUTS.items():
        raw = checked_bytes(path, sha)
        sources[key] = json.loads(raw) if path.suffix == ".json" else raw.decode("utf-8")
    sources["trajectory_hashes"] = json.loads((PACKAGE_DIR / "e2_trajectory_sha256.json").read_bytes())
    require(sources["e2"]["cases"] == sources["d2"]["suite_e2"]["cases"], "Suite E2 summaries disagree")
    _match(sources["d1b"]["snapshot_sha256"], FROZEN_INPUTS["policy_s42"][1], "C++ policy hash")
    _match(sources["d1"]["multiseed_summary"]["best_cte"]["median_snapshot_sha256"],
           FROZEN_INPUTS["policy_s42"][1], "WP-D1 median policy hash")
    _match(sources["training_summary"]["best_cte_snapshot"]["sha256"],
           FROZEN_INPUTS["policy_s42"][1], "WP-D1 training policy hash")
    sources["ab_by_case"] = reconcile_ab(sources)
    sources["e1_by_group"], sources["e1_switch_tick"] = reconcile_e1(sources)
    reconcile_ros(sources["ros"])
    return sources
