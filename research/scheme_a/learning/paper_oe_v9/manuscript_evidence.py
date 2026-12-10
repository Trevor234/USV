"""Evidence bindings for manuscript quantities and the frozen observer certificate."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from fractions import Fraction
from pathlib import Path
from statistics import mean

import numpy as np

from .build_paper_tables import grouped_switches, number, sci, tex
from .style import (
    C02, CTE, D12, DEADLINES, ENERGY, FIVE, GP_DOB, LATENCIES, MAIN_ARMS, MEAN_CTE,
    PROGRESS, REPO_ROOT, V8, V9, WORKDIR_D, actor_widths, checked_bytes, require,
    scope_stats, seed_arms,
)

LEARNING = Path(__file__).resolve().parents[1]
PARITY_TEST = LEARNING / "test_horizon_ppo_v9.py"
PARITY_NODE = f"{PARITY_TEST}::test_cpp_horizon_policy_parity_and_z2_symmetry"
PARITY_EXE = (REPO_ROOT / "install/scheme_a/usv_research_safety_cpp/lib"
              / "usv_research_safety_cpp/p1_horizon_policy_eval_cli")
PLANT_SOURCE = REPO_ROOT / "research/scheme_a/src/usv_research_safety_cpp/plant/p1_x86_plant.cpp"


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def exact_schur_constants(sources: dict) -> tuple[Fraction, ...]:
    """Return absolute Schur recursion tails for the coupled sway–yaw block."""
    h = {name: Fraction(str(value)) for name, value in sources["contract"]["hydro"].items()}
    a, d = h["mass"] - h["Yv_dot"], h["Iz"] - h["Nr_dot"]
    b, c = (h["mass"] * h["xg"] - h[name] for name in ("Yr_dot", "Nv_dot"))
    det = a * d - b * c
    pf, pm = map(lambda v: Fraction(str(v)), sources["d0"]["metadata"]["wf_eso_poles"])
    require(det != 0 and 0 < pf < 1 and 0 < pm < 1, "Invalid observer inertia or pole tuning")
    df, dm = pf**2, pm**2
    lf, lm = (1 - pf)**2, (1 - pm)**2
    g_v, g_r = (a * d * lf - b * c * lm) / det, (a * d * lm - b * c * lf) / det
    # det((z-1)(zI-D)+zG), with -G_vr G_rv given by cross.
    cross = a * b * c * d * (lf - lm)**2 / det**2
    bv, br = g_v - 1 - df, g_r - 1 - dm
    poly = [Fraction(1), bv + br, df + dm + bv * br + cross, bv * dm + br * df, df * dm]
    tails = []
    while len(poly) > 1:
        tail = poly[-1]
        require(abs(tail) < 1, "Coupled sway–yaw block failed the exact Schur test")
        tails.append(abs(tail))
        poly = [(lead - tail * reverse) / (1 - tail**2)
                for lead, reverse in zip(poly[:-1], reversed(poly[1:]), strict=True)]
    return tuple(tails)


def parity_bindings() -> dict:
    return {"fixture_sha256": sha256(PARITY_TEST), "executable_sha256": sha256(PARITY_EXE)}


def run_parity_fixture() -> dict:
    command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", PARITY_NODE]
    run = subprocess.run(command, text=True, capture_output=True, timeout=120, check=False,
                         env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"})
    require(run.returncode == 0 and re.search(r"\b1 passed\b", run.stdout) is not None,
            f"Release Python–C++ fixture failed\n{run.stdout}\n{run.stderr}")
    return {**parity_bindings(), "tests_passed": 1, "failures": 0}


def verify_live_clones(ros: dict) -> dict:
    runs = ros["runs"]
    directories = set()
    samples = dict.fromkeys(LATENCIES, 0)
    root = (WORKDIR_D / "d3_ros2").resolve()
    for run in runs:
        directory = Path(run["run_dir"]).resolve()
        case = tuple(run["case"])
        require(directory.is_relative_to(root) and directory not in directories, f"Invalid ROS run path: {case}")
        directories.add(directory)
        name = "fusion_clone_verification.json"
        clone = json.loads(checked_bytes(directory / name, run["evidence_sha256"][name]))
        require(run["passed"] and run["clone_passed"] and all(run[key] == 0 for key in DEADLINES)
                and all(gate["passed"] for gate in run["clone_gates"].values())
                and all(clone[key] == expected for key, expected in run["clone_gates"].items()),
                f"Clone gates or deadlines failed: {case}")
        for key in LATENCIES:
            values = run["latency_samples_ms"][key]
            require(len(values) == run[key]["count"] and np.isfinite(values).all(), f"Timing sample drift: {case}/{key}")
            samples[key] += len(values)
    require(len({tuple(run["case"]) for run in runs}) == len(runs) == ros["total"]["planned"]
            and samples == {key: ros["total"][key]["count"] for key in LATENCIES}, "ROS matrix or timing totals disagree")
    return {"clone_sha256_verified": len(directories), "timing_samples": samples}


def _parity_table(policy: dict) -> str:
    matrix = np.asarray(policy["z2_perm_mat"])
    mask = np.asarray(policy["se2_mask"])
    permutation = np.argmax(abs(matrix), axis=1)
    groups = {
        "Odd": np.flatnonzero(np.diag(matrix) == -1).tolist(),
        "Even, retained": np.flatnonzero((np.diag(matrix) == 1) & (mask == 1)).tolist(),
        "Absolute heading, masked": np.flatnonzero(mask == 0).tolist(),
        "Left/right swap": np.flatnonzero(permutation != np.arange(len(mask))).tolist(),
    }
    require(sorted(sum(groups.values(), [])) == list(range(policy["obs_dim"])), "Observation parity is incomplete")
    rows = []
    for label, channels in groups.items():
        chunks = [channels[i:i + 13] for i in range(0, len(channels), 13)]
        for i, chunk in enumerate(chunks):
            cells = ", ".join(map(str, chunk))
            rows.append(rf"{label if i == 0 else ''} & {cells} \\")
    return "\n".join(rows)


def _figure8_values(sources: dict) -> dict:
    rows = [row for row in sources["e2"]["cases"] if row["course"] == "figure8"]
    keys = {(r["profile"], r["arm"]) for r in rows if r["mode"] == "discrete"}
    discrete = [r for r in rows if r["mode"] == "discrete"]
    monotonic = [r for r in rows if r["mode"] == "monotonic" and (r["profile"], r["arm"]) in keys]
    require(len(discrete) == len(monotonic) and bool(discrete), "Unpaired figure-eight evidence")
    values = {"figure8_jumps": str(max(r["jump_count"] for r in monotonic)),
              "figure8_completion": f"{min(r['path_completion_pct'] for r in monotonic):g}"}
    for name, field, fmt in (("jumps", "jump_count", "d"), ("resets", "backward_resets", "d"),
                             ("completion", "path_completion_pct", ".1f")):
        observed = [r[field] for r in discrete]
        values[f"discrete_{name}"] = f"{min(observed):{fmt}}--{max(observed):{fmt}}"
    return values


def manuscript_values(sources: dict) -> dict[str, str]:
    """Format quantities at their evidence scope immediately before substitution."""
    from types import SimpleNamespace

    from horizon_ppo_v9 import compose_observation_v3
    from ppo_proposal_node import DEFAULT_LOOKAHEAD, reference_arcs_and_curvature
    from probe_horizon_leverage_d0 import CURVATURE_LOOKAHEAD_M

    contract, d0, d1, cpp, policy, d2, ros = (
        sources[key] for key in ("contract", "d0", "d1", "d1b", "policy_s42", "d2", "ros"))
    mapping = policy["action_mapping"]
    best = d1["multiseed_summary"]["best_cte"]
    arms = d2["suite_ab"]["arms"]
    pooled = {arm: scopes["pooled"] for arm, scopes in arms.items()}
    d0_anchor = d0["candidates"]["c02"]["pooled"]
    d0_prior = d0["candidates"][d0["analytic_horizon_shaped_c02"]]["pooled"]
    total, core = ros["total"], ros["core_108_total"]
    live = ros["scopes"]["pooled"]["arms"]
    cpp_diff = cpp["parity_max_abs_diff"]
    tails = exact_schur_constants(sources)
    pf, pm = d0["metadata"]["wf_eso_poles"]
    seed_mean, seed_sd = scope_stats(arms, seed_arms(sources), "pooled", MEAN_CTE)
    switch = grouped_switches(sources)
    pos, neg = "manifest", "negative_combination"
    path_period = re.search(r"kReferencePeriodNs = ([\d']+);", PLANT_SOURCE.read_text())[1]
    hz = Fraction(10**9, int(path_period.replace("'", "")))
    ab_runs = sum(map(len, sources["ab_by_case"].values()))
    e1_runs = sum(map(len, sources["e1_by_group"].values()))
    e2_runs = len(sources["e2"]["cases"])
    coord = np.zeros(1)
    gate = SimpleNamespace(force_world=(1, 1), moment_r=1, last_eps0=(1, 1, 1),
                           last_r0=0, last_r1=0, last_d2=0, score=0, beta_gp=0)
    probe = compose_observation_v3(np.zeros(6), *(coord,) * 7, 0, np.zeros(2), gate, np.ones(3))
    _, curvature_at_zero_speed = reference_arcs_and_curvature(coord, coord, coord, np.ones(1))
    diag_scales = tuple(f"{1 / float(probe[i]):g}" for i in (48, 50, 51, 54))
    strength = ros["scopes"]["pooled"]["paired"]
    live_pairs = [strength[f"{V9}_vs_{arm}"][CTE] for arm in (D12, C02, GP_DOB)]
    gate_gamma = d0["metadata"]["c02"]["gamma_d"]
    replay = d2["replay_equivalence_check"]
    regimes = [scope.split(":")[1].split("_")[0] for scope in arms[V9] if scope.startswith("regime:")]
    steps = []
    for seed in best["seeds"]:
        log = WORKDIR_D / f"d1_multiseed/train_v9r5_s{seed}.log"
        if seed == best["median_seed"]:
            steps.append(sources["training_summary"]["total_steps"])
        else:
            steps.append(int(re.search(r"\btotal_steps=(\d+)", log.read_text())[1]))
    require(len(set(steps)) == 1 and steps[0] == policy["extra_meta"]["total_steps"],
            "Per-seed training budgets disagree")
    vals = {
        "model": tex("E2_V2"), "horizon_n": str(contract["N"]), "dt": f"{contract['dt']:g}",
        "lookahead": tex(", ".join(map(str, DEFAULT_LOOKAHEAD))),
        "lookahead_count": str(len(DEFAULT_LOOKAHEAD)), "curvature_preview": f"{CURVATURE_LOOKAHEAD_M:g}",
        "curvature_speed_floor": f"{1 / curvature_at_zero_speed[0]:g}",
        "obs_name": tex(policy["obs_contract_version"]), "obs_dim": str(policy["obs_dim"]),
        "mode": tex(mapping["mode"]), "action_parity": ",".join(f"{int(v):+d}" for v in policy["action_parity"]),
        "widths": r"\!\to\!".join(map(str, actor_widths(policy))),
        "parameters": f"{sum(len(row['bias']) + sum(map(len, row['weight'])) for row in policy['actor_layers']):,}",
        "k_crab": f"{mapping['d12_k_crab']:g}", "k_kappa": f"{mapping['d12_k_kappa']:g}",
        "prior_yaw": f"{mapping['d12_psi_max_rad']:g}", "prior_lead": f"{mapping['d12_lead_s']:.2f}",
        "rho_psi": f"{d0['candidates'][d0['analytic_horizon_shaped_c02']]['config']['psi_decay']:g}",
        "pole_force": f"{pf:g}", "pole_moment": f"{pm:g}",
        "schur_max": number(float(max(tails)), 7),
        "schur_rows": "\n".join(rf"{len(tails)-i} & \(\frac{{{f.numerator}}}{{{f.denominator}}}\) & "
                                 rf"{float(f):.7f} \\" for i, f in enumerate(tails)),
        "parity_rows": _parity_table(policy),
        "clip_obs": f"{policy['clip_obs']:g}", "obs_eps": sci(policy["epsilon"], 2),
        "d0_cases": str(d0["metadata"]["cases_per_candidate"]),
        "d0_d12_gain": number(d0_anchor[CTE] - d0_prior[CTE], 2, scale=1000),
        "steps": f"{steps[0]:,}", "seed_count": str(len(steps)),
        "seed_list": ", ".join(f"s{seed}" for seed in best["seeds"]),
        "seed_wins": str(best["seeds_beating_d12"]), "lock": tex(best["median_candidate"]),
        "seed_name": f"s{best['median_seed']}",
        "cpp_iters": f"{cpp['timing_ms']['mlp_only']['iters']:,}",
        "cpp_actor": number(cpp["timing_ms"]["mlp_only"]["mean_ms"], 4),
        "cpp_pipe": number(cpp["timing_ms"]["full_pipeline"]["mean_ms"], 4),
        "cpp_diff": sci(max(cpp_diff.values()), 3), "cpp_z2": f"{cpp_diff['cpp_z2_equivariance']:.1f}",
        "cpp_rows": "\n".join(rf"{label} & {sci(cpp_diff[field], 3)} \\" for label, field in (
            ("Progress-index mismatches", "prog_idx_mismatches"), ("Direct actor", "direct_raw_action"),
            ("Raw observation", "obs_56"), ("End-to-end actor", "e2e_raw_action"),
            ("Mapped horizon action", "horizon_action"), ("Shaped reference", "shaped_reference_6x21"),
            ("ESO decay residuals", "eso_decay_residuals"), ("C++ reflection", "cpp_z2_equivariance"))),
        "ab_n": str(pooled[V9]["N"]), "ab_arms": str(len(MAIN_ARMS)),
        "seeds_mean": number(seed_mean, 2, scale=1000), "seeds_sd": number(seed_sd, 2, scale=1000),
        "replay_n": str(replay["cases_checked"]), "replay_diff": f"{replay['max_cte_diff_m']:.3e}",
        "offline_runs": f"{ab_runs+e1_runs+e2_runs:,}", "ab_runs": f"{ab_runs:,}",
        "e1_runs": str(e1_runs), "e2_runs": str(e2_runs), "gate_gamma": f"{gate_gamma:g}",
        "obs_force_scale": diag_scales[0], "obs_moment_scale": diag_scales[1],
        "obs_gp_scale": diag_scales[2], "obs_innov_scale": diag_scales[3],
        "ros_case_pairs": str(live_pairs[0]["n"]), "ros_cluster_pairs": str(live_pairs[0]["episode_cluster"]["n"]),
        "ros_p_max": sci(max(pair["wilcoxon_p_holm"] for pair in live_pairs), 3),
        "ros_cluster_p_max": sci(max(pair["episode_cluster"]["wilcoxon_p_holm"] for pair in live_pairs), 3),
        "offline_fail": str(sum(d2["solver_feasibility"].values())),
        "regimes": f"{regimes[0]}--{regimes[-1]}",
        "effort_delta": number(pooled[V9][ENERGY] / pooled[C02][ENERGY] - 1, 2, scale=100),
        "prog_v9": number(pooled[V9][PROGRESS], 2), "prog_c02": number(pooled[C02][PROGRESS], 2),
        "switch_time": f"{sources['e1_switch_tick'] * contract['dt']:g}",
        "ros_distro": ros["configuration"]["ros_distro"].capitalize(),
        "ros_pass": str(total["all_passed"]), "ros_plan": str(total["planned"]),
        "ros_core_pass": str(core["all_passed"]), "ros_core_plan": str(core["planned"]),
        "ros_misses": str(total["deadline_150ms_misses"]),
        "ros_samples": f"{total['solver_plus_policy_ms']['count']:,}",
        "ros_policy_samples": f"{live[V9]['solver_plus_policy_ms']['count']:,}",
        "ros_clone": sci(max(v for v in total["clone_max_abs_diff"].values() if v is not None), 3),
        "path_hz": str(hz),
    }
    vals.update({key: f"{mapping[key]:g}" for key in (
        "max_delta_psi_rad", "max_delta_n_m", "max_delta_r_radps", "min_lead_s", "max_lead_s",
        "d12_rho_eso", "dn_decay", "delta_psi_rad_scale", "delta_n_m_scale", "delta_r_radps_scale",
        "delta_lead_s_scale", "frozen_lead_s", "stage_kappa_gain")})
    vals.update(_figure8_values(sources))
    for short, arm in (("v9", V9), ("d12", D12), ("c02", C02), ("gp", GP_DOB), ("v8", V8)):
        vals[f"ab_{short}"] = number(pooled[arm][MEAN_CTE], 2, scale=1000)
        if arm in live:
            vals[f"ros_{short}"] = number(live[arm][CTE], 2, scale=1000)
        if arm in (C02, D12):
            for tag, target in (("lock", V9), ("seed", FIVE)):
                vals[f"p_{tag}_{short}"] = sci(d2["paired_holm"][target][CTE]["pooled"][arm]["wilcoxon_p_holm"], 3)
    for tag, src, dst, arm in (("pn", pos, neg, V9), ("np", neg, pos, V9),
                               ("pn_d12", pos, neg, D12), ("np_d12", neg, pos, D12), ("np_c02", neg, pos, C02)):
        rows = switch[src, dst, arm]
        if arm == V9:
            vals[f"switch_{tag}"] = number(mean(r[CTE] for r in rows), 2, scale=1000)
        vals[f"post_{tag}"] = number(mean(r["post"][CTE] for r in rows), 2, scale=1000)
    for tag, key in (("policy", "horizon_policy_ms"), ("solve", "solver_plus_policy_ms"),
                     ("e2e", "freeze_to_publish_e2e_ms")):
        for stat in ("mean", "p99"):
            vals[f"{tag}_{stat}"] = number(live[V9][key][stat], 4)
            if tag == "solve":
                vals[f"{tag}_{stat}_short"] = number(live[V9][key][stat], 3)
    return vals
