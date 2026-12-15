"""Evidence and numerical bindings for the English submission."""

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

from .build_paper_tables import LATENCIES, duration, gate_deltas, mean_rmse
from .style import (
    ADAPTIVE, DIRECTIONS, DURATION, FAMILIES, HARDWARE, LOCKED, MASKS,
    MEAN, PEAK, PRIOR, PROPOSED, REGIMES, RMSE, ROOTS, ROS, SEEDS, SOURCES,
    UNSEEN_DISTURBANCES, POST_AUDIT, PACKAGE_DIR, checked_bytes, cpp_timing,
    frozen_path, require, ros_contrasts, stage_dimension,
)

LEARNING = PACKAGE_DIR.parent
REPO = LEARNING.parents[2]
PARITY_TEST = LEARNING / "test_post_audit_switching_guidance.py"
PARITY_NODE = f"{PARITY_TEST}::test_cpp_release_parity_and_exact_z2[{LOCKED}]"
PARITY_EXE = REPO / "install/scheme_a/usv_research_safety_cpp/lib/usv_research_safety_cpp/p1_horizon_policy_eval_cli"
DEADLINES = ("deadline_150ms_misses", "deadline_200ms_misses", "job_deadline_rejections",
             "worker_original_deadline_misses")
REFLECTION_PAIRS = 512
DERIVED = "derived_from_psi"

METHOD_SOURCES = {
    LEARNING / "horizon_ppo_v9.py": "cd802586455ad9d6b461a5fe68e5f87f3237b0e3b4e68c3e03a44490e51e58e5",
    LEARNING / "ppo_proposal_node.py": "3fc52bdf087705a7a01d95c1742912f71bd19cb228a97c27591f9483ba717dc8",
    ROOTS["work"] / "LEDGER.md": "76090195cea382dd01b1980eaed1ee9eac2a530b561c0d19264ac221bf14b461",
}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def exact_schur_constants(sources: dict) -> tuple[Fraction, ...]:
    h = {key: Fraction(str(value)) for key, value in sources["contract"]["hydro"].items()}
    a, d = h["mass"] - h["Yv_dot"], h["Iz"] - h["Nr_dot"]
    b, c = (h["mass"] * h["xg"] - h[key] for key in ("Yr_dot", "Nv_dot"))
    det = a * d - b * c
    pf, pm = (Fraction(str(p)) for p in sources["d0"]["metadata"]["wf_eso_poles"])
    require(det != 0 and 0 < pf < 1 and 0 < pm < 1, "Invalid inertia or observer poles")
    df, dm = pf**2, pm**2
    lf, lm = (1 - pf)**2, (1 - pm)**2
    bv = (a*d*lf - b*c*lm)/det - 1 - df
    br = (a*d*lm - b*c*lf)/det - 1 - dm
    cross = a*b*c*d*(lf - lm)**2/det**2
    polynomial = [Fraction(1), bv + br, df + dm + bv*br + cross, bv*dm + br*df, df*dm]
    tails = []
    while len(polynomial) > 1:
        tail = polynomial[-1]
        require(abs(tail) < 1, "Coupled sway–yaw block fails the Schur test")
        tails.append(abs(tail))
        polynomial = [(a - tail*b)/(1 - tail**2)
                      for a, b in zip(polynomial[:-1], reversed(polynomial[1:]), strict=True)]
    return tuple(tails)


def parity_bindings() -> dict:
    return {"fixture_sha256": sha256(PARITY_TEST), "executable_sha256": sha256(PARITY_EXE)}


def _live_parity() -> dict:
    """Replay the locked policy parity fixture directly against Release p1_horizon_policy_eval_cli."""
    import eval_post_audit_switching_guidance as stage
    from fusion_controller import kinematic_yaw_rates

    contract = json.loads(checked_bytes(frozen_path("contract"), SOURCES["contract"][1]))
    orig_locked, orig_primary = dict(stage.LOCKED), stage.PRIMARY
    try:
        stage.PRIMARY = SEEDS
        stage.LOCKED = {**orig_locked, LOCKED: (frozen_path("policy_s101"), SOURCES["policy_s101"][1])}
        stage._snapshot.cache_clear()
        policy = stage._snapshot(LOCKED)
        payload, expected, eso = stage._cpp_fixture(LOCKED, contract)
    finally:
        stage.LOCKED, stage.PRIMARY = orig_locked, orig_primary
        stage._snapshot.cache_clear()
    initial = len(expected)
    vectors = np.random.default_rng(1027).normal(size=(REFLECTION_PAIRS, policy.obs_dim))
    reflected = vectors @ policy.z2_perm_mat
    payload["steps"].extend({"obs_56": row.tolist()} for row in np.vstack((vectors, reflected)))
    payload.update(snapshot_file=str(frozen_path("policy_s101")), expected_sha256=SOURCES["policy_s101"][1])
    result = json.loads(subprocess.check_output(
        [str(PARITY_EXE)], input=json.dumps(payload, allow_nan=False), text=True,
        env={**os.environ, **stage.THREADS}, timeout=120,
    ))
    require(result["sha256"] == SOURCES["policy_s101"][1] and result["obs_dim"] == policy.obs_dim
            and result["action_dim"] == policy.action_dim and result["mode"] == policy.mode
            and len(result["steps"]) == 2 * (initial + REFLECTION_PAIRS), "Live CLI metadata mismatch")
    difference = stage._max_abs(result["eso_decay_residuals"], eso)
    for row, ref in zip(result["steps"][:initial], expected, strict=True):
        require(row["prog_idx"] == ref["prog_idx"] and row["obs_56"] == ref["obs_56"].tolist(),
                "Live CLI observation or progress mismatch")
        for left, right in (("direct_raw_action", "direct_raw_action"), ("raw_action", "raw_action"), ("ref", "ref")):
            difference = max(difference, stage._max_abs(row[left], ref[right]))
        order = tuple(ref["horizon_action"])
        difference = max(difference, stage._max_abs(
            [row["horizon_action"][key] for key in order], [ref["horizon_action"][key] for key in order]))
        rate = kinematic_yaw_rates(np.asarray(row["ref"][2]), contract["dt"])
        difference = max(difference, stage._max_abs(row["ref"][5], np.r_[rate, rate[-1]]))
    actions = np.asarray([row["direct_raw_action"] for row in result["steps"][2*initial:]])
    cli_error = stage._max_abs(actions[:REFLECTION_PAIRS],
                               np.asarray([policy.predict_raw_action(row) for row in vectors]))
    symmetry = stage._max_abs(actions[REFLECTION_PAIRS:], actions[:REFLECTION_PAIRS] * policy.action_parity)
    dead_yaw_max = float(np.max(np.abs(actions[:, 2])))
    require(max(difference, cli_error) <= 1e-14 and symmetry == 0.0 and dead_yaw_max == 0.0,
            f"Live C++ parity, reflection, or zero-padded yaw-rate mismatch: {difference}, {cli_error}, {symmetry}, {dead_yaw_max}")
    return {"fixture_steps": initial, "mirrored_pairs": REFLECTION_PAIRS, "reflection_max_abs_diff": symmetry,
            "fixture_max_abs_diff": difference, "actor_max_abs_diff": cli_error, "dead_yaw_rate_max_abs": dead_yaw_max}


def run_parity_fixture() -> dict:
    bindings = parity_bindings()
    frozen = json.loads(checked_bytes(frozen_path("stage1a_cpp"), SOURCES["stage1a_cpp"][1]))
    require(bindings["executable_sha256"] == frozen["cpp_binary"]["sha256"], "Release executable SHA-256 mismatch")
    live = _live_parity()
    require(parity_bindings() == bindings, "Release inputs changed during parity verification")
    return {**bindings, "tests_passed": 1, "failures": 0, "live": live}


def verify_live_clones(ros: dict) -> dict:
    allowed_roots = (
        (ROOTS["work"].parent / "scheme_A_oe_paper_20261211_post_audit/stage1_eval/ros2_sil_148/live").resolve(),
        (REPO / "build/rl_models_v9_fix/ros2_sil_v9_fix_ws/arms/v9_fix_ws_s101/live").resolve(),
    )
    directories = set()
    channels = dict.fromkeys(LATENCIES, 0)
    deadlines = dict.fromkeys(DEADLINES, 0)
    counts = {}
    name = "fusion_clone_verification.json"
    for scope, expected in (("heldout_144", 144), ("unseen_hairpin_4", 4)):
        group = ros[scope]
        runs = group["runs"]
        require(len(runs) == len({tuple(row["case"]) for row in runs}) == expected, "Clone case matrix mismatch")
        counts[scope] = len(runs)
        ticks = 0
        for row in runs:
            directory = Path(row["run_dir"]).resolve()
            require(any(directory.is_relative_to(r) for r in allowed_roots) and directory not in directories,
                    f"Invalid clone evidence directory: {directory}")
            directories.add(directory)
            clone = json.loads(checked_bytes(directory / name, row["evidence_sha256"][name]))
            gates = {key: value for key, value in clone.items() if key in ("reference_gate", "residual_gate", "solve_gate")}
            require(row["passed"] and row["clone_passed"] and len(gates) == 3 and gates == row["clone_gates"]
                    and all(gate["passed"] for gate in gates.values()), "Clone verification failed")
            e2e = np.asarray(row["latency_samples_ms"]["freeze_to_publish_e2e_ms"])
            count = len(e2e)
            require(count > 0 and row["native_solve_entries_this_job"] == {"count": count, "min": 1, "max": 1},
                    f"Native solve count mismatch in {directory}")
            for threshold, key in zip((150, 200), DEADLINES[:2], strict=True):
                require(row[key] == int(np.count_nonzero(e2e > threshold)), "Deadline count mismatch")
            for key in DEADLINES:
                deadlines[key] += row[key]
            for key in channels:
                samples = np.asarray(row["latency_samples_ms"][key])
                require(len(samples) == row[key]["count"] == count and np.isfinite(samples).all()
                        and (samples >= 0).all(), f"Invalid latency samples for {key}")
                channels[key] += count
            ticks += count
        require(ticks == group["total"]["timed_ticks"] == group["total"]["native_single_solve_ticks"],
                "Timing count differs by scope")
    total = ros["total"]
    require(len(directories) == total["all_passed"] == 148 and total["timed_ticks"] == 22417
            and all(count == total[key]["count"] == total["timed_ticks"] for key, count in channels.items())
            and all(count == total[key] == 0 for key, count in deadlines.items()), "Live audit totals disagree")
    return {"clone_sha256_verified": len(directories), "run_counts": counts, "timing_samples": channels,
            "timed_ticks": total["timed_ticks"], "deadlines": deadlines}


def verify_unified_stack_consistency(sources: dict) -> dict:
    seeds = {arm: SOURCES[f"policy_s{arm.rsplit('s', 1)[1]}"][1] for arm in SEEDS}
    np_stage = stage_dimension(sources)
    require(np_stage == 13, "Unexpected decoupled stage dimension")
    for arm in seeds:
        require(sources[f"policy_s{arm.rsplit('s', 1)[1]}"]["action_mapping"]["yaw_rate_consistency_mode"] == DERIVED,
                "Policy snapshot kinematic contract mismatch")
    require(sources["training"]["decouple_path_tangent"] and sources["training"]["yaw_rate_consistency_mode"] == DERIVED,
            "Training kinematic contract mismatch")
    cpp, ros = (sources[key] for key in ("stage1a_cpp", "stage1b_ros2"))
    panels = (
        ("heldout", sources["wo05b_heldout_v2"], "paired_cases_per_arm", 648),
        ("unseen", sources["wo05b_unseen_v2"], "paired_cases_per_arm", 108),
        ("switching", sources["stage1a_switching"], "rollouts", 504),
        ("crossing", sources["stage1a_guidance"], "rollouts", 40),
        ("hardware", sources["wo06_hw"], "closed_loop_episodes", 3024),
    )
    contract_digest = SOURCES["contract"][1]
    solver_digest = cpp["provenance"]["locked_inputs"]["native_solver"]["sha256"]
    require(sha256(Path(cpp["provenance"]["locked_inputs"]["native_solver"]["path"])) == solver_digest,
            "Installed native solver hash drift")
    experiments = {}
    for name, panel, count_key, count in panels:
        provenance = panel["provenance"]
        inputs = provenance["locked_inputs"] if "locked_inputs" in provenance else provenance
        policies = inputs if "locked_inputs" in provenance else provenance["snapshots"]
        require(panel[count_key] == count and provenance["stack"]["decouple_path_tangent"] is True
                and provenance["stack"]["yaw_rate_consistency_mode"] == DERIVED
                and inputs["native_solver"]["sha256"] == solver_digest and inputs["contract"]["sha256"] == contract_digest
                and all(policies[arm]["sha256"] == digest for arm, digest in seeds.items()),
                f"Inconsistent unified stack in {name}")
        if "protocol" in panel:
            require(all(panel["protocol"]["yaw_rate_consistency_mode_by_arm"][arm] == DERIVED
                        for arm in (PRIOR, *seeds)), f"Kinematic modes disagree in {name}")
        experiments[name] = count
    inputs = ros["provenance"]
    require(inputs[LOCKED]["sha256"] == inputs["policies"][LOCKED]["sha256"] == seeds[LOCKED]
            and inputs["native_solver"]["sha256"] == solver_digest and inputs["contract"]["sha256"] == contract_digest
            and inputs["yaw_rate_consistency"]["yaw_rate_consistency_mode"] == DERIVED
            and ros["total"]["all_passed"] == 148, "Live provenance disagrees with locked stack")
    for scope in ("heldout_144", "unseen_hairpin_4"):
        require(all(r["horizon_yaw_rate_consistency_modes"] == [DERIVED]
                    and "path_tangent_max_abs_diff" in r["clone_gates"]["reference_gate"]
                    for r in ros[scope]["runs"] if r["case"][-1] in (PRIOR, LOCKED)),
                f"Live horizon or tangent contract mismatch in {scope}")
    cpp_stack = cpp["provenance"]["stack"]
    require(cpp_stack["decouple_path_tangent"] is True and cpp_stack["yaw_rate_consistency_mode"] == DERIVED
            and all(cpp["arms"][arm]["snapshot"]["sha256"] == cpp["arms"][arm]["python_snapshot"]["sha256"]
                    == cpp["arms"][arm]["cpp_snapshot_sha256"] == cpp["provenance"]["locked_inputs"][arm]["sha256"]
                    == digest and cpp["arms"][arm]["yaw_rate_consistency_mode"] == DERIVED
                    and cpp["arms"][arm]["cpp_derived_yaw_rate_max_abs_diff"] <= 1e-14
                    for arm, digest in seeds.items()), "Release provenance disagrees with locked stack")
    return {"experiments": {**experiments, "live_sil": 148, "release_policies": len(cpp["arms"])},
            "policy_sha256": list(seeds.values()), "native_solver_sha256": solver_digest,
            "stage_parameter_dimension": np_stage, "derived_yaw_rate": True}


def hardware_reconciliation(sources: dict) -> dict:
    hardware, attr = (sources[key] for key in ("wo06_hw", "wo09a_attr"))
    rows = sources["hardware_progress"]
    require(len(rows) == hardware["closed_loop_episodes"] == 3024
            and len(hardware["conditions"]) == 7 and all(row["solver_failures"] == 0 for row in rows),
            "Hardware coverage or solver failures disagree")
    matrix = attr["matrix"]
    for orientation, combined in (("ep_53", "combined_hw"), ("ep_53_mirror", "combined_hw_swapped")):
        prior = matrix[orientation][combined][PRIOR]["metrics"]
        masked = attr["shaping_interventions"]["mask_all_residuals"][orientation]["metrics"]
        require(masked == prior, "Masking all learned actions failed to recover Analytic Prior")
    mirror_diff = max(max(abs(left["cte_true_abs_m"] - right["cte_true_abs_m"])
                          for left, right in zip(
                              sources["attribution:" + Path(matrix["ep_53"]["ideal"][arm]["trace"]).name],
                              sources["attribution:" + Path(matrix["ep_53_mirror"]["ideal"][arm]["trace"]).name],
                              strict=True))
                      for arm in matrix["ep_53"]["ideal"])
    combined_mirror = max(r["max_tick_cte_diff_m"] for r in attr["mirror_combined_swapped"].values())
    require(mirror_diff == attr["mirror_ideal"]["max_diff_m"] < 1e-9
            and combined_mirror <= 1e-8
            and all(v["passed"] for v in attr["wo6_parity"].values()),
            "Attribution reflection or frozen replay mismatch")
    return {"runs": len(rows), "solver_failures": 0, "ideal_mirror_max_diff_m": mirror_diff,
            "combined_mirror_passed": True, "all_residuals_masked_equals_prior": True}


def scientific(value: float, digits: int = 3) -> str:
    if value == 0:
        return "0"
    base, exponent = format(value, f".{digits - 1}e").split("e")
    return rf"{base}\times 10^{{{int(exponent)}}}"


def _observation_rows(policy: dict, lookahead: tuple[float, ...]) -> str:
    fields = [
        "$u$", "$v$", "$r$", r"$\sin\psi$", r"$\cos\psi$", r"$\sin e_\psi$",
        r"$\cos e_\psi$", r"$u_{\rm ref}$", r"$r_{\rm ref}$",
    ]
    for offset in lookahead:
        fields.extend(rf"${feature}$ at {offset:g} m" for feature in
                      (r"\Delta x_b", r"\Delta y_b", r"\kappa", r"u_{\rm ref}"))
    fields.extend((
        r"$F_{L,\rm prev}$", r"$F_{R,\rm prev}$",
        "Log GP-off innovation energy", "Log GP-on innovation energy", "Log innovation separation",
        "Filtered innovation score", r"$\beta_{\rm GP}$", "Scaled body surge force", "Scaled body sway force",
        "Scaled yaw moment", "Scaled GP surge increment", "Scaled GP sway increment", "Scaled GP yaw increment",
        "Scaled GP-off sway innovation", "Scaled GP-off yaw innovation",
    ))
    perm, mask = np.asarray(policy["z2_perm_mat"]), policy["se2_mask"]
    require(len(fields) == len(perm) == len(mask) == policy["obs_dim"], "Observation binding incomplete")
    rows = []
    for index, label in enumerate(fields):
        (source,) = np.flatnonzero(perm[index])
        if source != index:
            parity = f"Swap with {source}"
        else:
            parity = "Odd" if perm[index, index] < 0 or index == 3 else "Even"
            if not mask[index]:
                parity = "Masked (" + parity.lower() + ")"
        rows.append(f"{index} & {label} & {parity}")
    middle = len(rows) // 2
    return "\n".join(rf"{left} & {right} \\" for left, right in zip(rows[:middle], rows[middle:], strict=True))


def manuscript_values(sources: dict) -> dict[str, str]:
    """Bind publication numbers directly to verified receipts and implementation constants."""
    d = sources
    contract = d["contract"]
    hydro = contract["hydro"]
    policy, training = d["policy_s101"], d["training"]
    mapping = policy["action_mapping"]
    meta = d["d0"]["metadata"]
    gate = meta["c02"]
    actor_source, observation_source, ledger = (checked_bytes(path, digest).decode()
                                               for path, digest in METHOD_SOURCES.items())
    number = r"([0-9]+(?:\.[0-9]+)?)"
    def literal(pattern, source):
        return float(re.search(pattern + number, source)[1])

    lookahead = tuple(map(float, re.search(r"^SCHEME_A_LOOKAHEAD = \((.*)\)", observation_source, re.M)[1].split(",")))
    values = {
        "zero": 0, "one": 1, "two": 2, "dof": len(contract["Q"]) // 2, "ros_generation": 2,
        "seeds": len(SEEDS), "horizon": contract["N"], "dt": contract["dt"], "stage_parameters": stage_dimension(d),
        "mass": hydro["mass"], "inertia": hydro["Iz"], "lever": hydro["d_thruster"], "cg_offset": hydro["xg"],
        "thrust_min": contract["command_min_n"], "thrust_max": contract["command_max_n"],
        "slew": contract["rho_n_s"], "q_lag": contract["Q"][0], "q_ct": contract["Q"][1], "q_heading": contract["Q"][2],
        "pole_force": meta["wf_eso_poles"][0], "pole_moment": meta["wf_eso_poles"][1],
        "gate_rate": gate["alpha_max"], "gate_floor": gate["d0"], "gate_sigmoid": gate["s_score"],
        "gate_center": gate["tau0"], "gate_blend": gate["alpha_beta"], "gate_clip": gate["score_clip"],
        "gate_init": gate["beta_init"], "sigma_u": gate["sigma_u"], "sigma_v": gate["sigma_v"], "sigma_r": gate["sigma_r"],
        "schur_max": f"{float(max(exact_schur_constants(d))):.8f}",
        "cal_cases": meta["cases_per_candidate"],
        "cal_gain": f'{1000 * (d["d0"]["candidates"][ADAPTIVE]["pooled"][RMSE] - d["d0"]["candidates"][d["d0"]["analytic_horizon_shaped_c02"]]["pooled"][RMSE]):.2f}',
        "heading_decay": f'{literal(r"psi_decay=", actor_source):g}',
        "reward_scale": literal(r'"reward_scale": ', actor_source),
        "hinge": f'{training["corridor_hinge_weight"]:g}', "hinge_threshold": training["corridor_hinge_thresh_m"],
        "inactive_weight": training["unused_yaw_rate_action_weight"],
        "medium_hinge": re.search(r"h(\d+)", next(key for key in d["wo05b_heldout_v2"]["provenance"]["snapshots"]
                                                    if "h2400" in key))[1],
        "widths": r"\to".join(map(str, (policy["obs_dim"], *(len(layer["bias"]) for layer in policy["actor_layers"])))),
        "obs_dim": policy["obs_dim"], "clip_obs": f'{policy["clip_obs"]:g}', "obs_eps": scientific(policy["epsilon"], 1),
        "lookahead": ", ".join(f"{v:g}" for v in lookahead), "curvature_preview": meta["curvature_lookahead_m"],
        "curvature_floor": literal(r"np\.maximum\(np\.abs\(vs\), ", observation_source),
        "obs_force_scale": f'{literal(r"w_bu / ", actor_source):g}',
        "obs_moment_scale": f'{literal(r"w_br / ", actor_source):g}',
        "obs_increment_scale": literal(r"float\(g_res\[0\]\) / ", actor_source),
        "obs_innov_scale": literal(r"float\(eps0\[1\]\) / ", actor_source),
        "observation_rows": _observation_rows(policy, lookahead),
        "train_steps": f'{training["total_steps"]:,}', "mirrored_pairs": REFLECTION_PAIRS,
        "action_parity": ",".join(f"{sign:g}" for sign in policy["action_parity"]),
        "active_channels": 3, "export_channels": policy["action_dim"],
        "train_updates": training["total_steps"] // (training["n_envs"] * training["n_steps"]),
        "gamma": f'{training["gamma"]:g}', "gae_lambda": f'{training["gae_lambda"]:g}',
        "log_std_start": f'{training["log_std_init"]:g}', "log_std_end": f'{training["log_std_max_end"]:g}',
        "ws_k_dn": f'{training["warmstart_k_dn"]:g}', "ws_k_dpsi": f'{training["warmstart_k_dpsi"]:g}',
        "ws_steps": training["warmstart_steps"], "strong_hinge": 4800,
    }
    for target, key in {
        "heading_cap": "max_delta_psi_rad", "heading_scale": "delta_psi_rad_scale",
        "prior_heading_cap": "d12_psi_max_rad", "crab_gain": "d12_k_crab", "curvature_gain": "d12_k_kappa",
        "lateral_cap": "max_delta_n_m", "lateral_scale": "delta_n_m_scale", "lateral_decay": "dn_decay",
        "prior_lead": "d12_lead_s", "lead_scale": "delta_lead_s_scale", "lead_min": "min_lead_s",
        "lead_max": "max_lead_s", "observer_decay": "d12_rho_eso",
    }.items():
        values[target] = f"{mapping[key]:g}"

    held, unseen, hw = (d[key] for key in ("wo05b_heldout_v2", "wo05b_unseen_v2", "wo06_hw"))
    for prefix, panel in (("held", held), ("unseen", unseen)):
        proposed, prior, adaptive = (panel["arms"][arm] for arm in (PROPOSED, PRIOR, ADAPTIVE))
        paired = proposed["paired_vs_d12"]
        values.update({
            f"{prefix}_cases": panel["paired_cases_per_arm"], f"{prefix}_clusters": paired["clusters"],
            f"{prefix}_improved_clusters": paired["improved_clusters"],
            f"{prefix}_p": f"{mean_rmse(proposed):.2f}", f"{prefix}_a": f"{mean_rmse(prior):.2f}",
            f"{prefix}_g": f"{mean_rmse(adaptive):.2f}",
            f"{prefix}_delta": f'{paired["mean_difference_mm"]:.{3 if prefix == "unseen" else 2}f}',
            f"{prefix}_ci": f'[{paired["ci95_mm"][0]:.2f}, {paired["ci95_mm"][1]:.2f}]',
            f"{prefix}_p95": f'{proposed["episode_cross_track_max_mm"]["p95"]:.2f}',
            f"{prefix}_p99": f'{proposed["episode_cross_track_max_mm"]["p99"]:.2f}',
            f"{prefix}_max": f'{proposed["episode_cross_track_max_mm"]["max"]:.2f}',
            f"{prefix}_run_ok": f'{100 * proposed["run_completion_rate"]:.1f}',
            f"{prefix}_corridor_ok": f'{100 * proposed["corridor_compliance_rate"]:.2f}',
            f"{prefix}_solver_fails": proposed["total_solver_failures"],
        })
    h, a, g = (held["arms"][arm] for arm in (PROPOSED, PRIOR, ADAPTIVE))
    u, ua, ug, um = (unseen["arms"][arm] for arm in (PROPOSED, PRIOR, ADAPTIVE, MEAN))
    spec = unseen["acceptance_spec"]
    seed_rmses = [mean_rmse(held["arms"][arm]) for arm in SEEDS]
    seed_cluster_wins = [held["arms"][arm]["paired_vs_d12"]["improved_clusters"] for arm in SEEDS]
    values.update(
        hold_cases=h["cases"], held_seed_wins=sum(w == held["bootstrap"]["clusters"] for w in seed_cluster_wins),
        held_seed_min_clusters=min(seed_cluster_wins),
        held_seed_std=f'{float(np.std(seed_rmses, ddof=1)):.2f}',
        held_seed_range=f'{max(seed_rmses) - min(seed_rmses):.2f}',
        bootstrap_draws=f'{held["bootstrap"]["n_boot"]:,}', confidence=95,
        held_dur_reduction=f'{100 * (1-duration(h)/duration(a)):.1f}', held_dur=f'{duration(h):.3f}',
        held_dur_wide=f'{duration(h, "cte_exceed_s_050"):.3f}', corridor=f'{spec["corridor_threshold_m"]:.2f}',
        corridor_wide=f'{int("050")/100:.2f}',
        held_effort_a=f'{h["energy_change_vs_d12_pct"]:.2f}',
        held_effort_g=f'{100*(h["mean_energy_per_meter_speed_norm"]/g["mean_energy_per_meter_speed_norm"]-1):.2f}',
        unseen_families=len(FAMILIES), unseen_disturbances=len(UNSEEN_DISTURBANCES),
        unseen_hulls=len(unseen["plant_mismatch_scales"]), profiles=len(meta["profiles"]), regimes=len(REGIMES),
        task_threshold=f'{100*spec["min_task_completion_fraction"]:g}',
        unseen_task_p=f'{100*u["task_completion_rate"]:.2f}', unseen_task_a=f'{100*ua["task_completion_rate"]:.2f}',
        unseen_task_g=f'{100*ug["task_completion_rate"]:.2f}',
        unseen_prev_max=f'{ua["episode_cross_track_max_mm"]["max"]:.2f}',
        unseen_prev_p95=f'{ua["episode_cross_track_max_mm"]["p95"]:.2f}',
        unseen_p95_reduction=f'{ua["episode_cross_track_max_mm"]["p95"]-u["episode_cross_track_max_mm"]["p95"]:.1f}',
        unseen_prev_p99=f'{ua["episode_cross_track_max_mm"]["p99"]:.2f}',
        unseen_max_reduction=f'{ua["episode_cross_track_max_mm"]["max"]-u["episode_cross_track_max_mm"]["max"]:.1f}',
        unseen_p99_delta=f'{u["paired_vs_d12"]["peak_p99_diff_mm"]:+.2f}',
        unseen_mean_ci=f'[{um["paired_vs_d12"]["ci95_mm"][0]:.2f}, {um["paired_vs_d12"]["ci95_mm"][1]:.2f}]',
        unseen_hairpin_proposed=f'{duration(unseen["route_families"]["hairpin_uturn"][PROPOSED]):.2f}',
        unseen_hairpin_prior=f'{duration(unseen["route_families"]["hairpin_uturn"][PRIOR]):.2f}',
    )
    decoupling_peaks = [d[key]["arms"]["d12_analytic"]["episode_cross_track_max_mm"]["p95"]
                        for key in ("wo00_sealed", "wo01a_decouple")]
    invariance = float(re.search(r"equivalence .*?([\d.]+e-\d+) m", ledger)[1])
    kinematic = next(r for r in d["wo02a_kinematic"]["episode_correlations"]
                     if (r["outcome"], r["predictor"], r["window"], r["metric"], r["statistic"])
                     == ("v9_minus_d12_peak_m", "v9", "pre_peak_window", "abs_delta_all_stages", "p95"))
    rti = d["wo04a_rti"]
    episode_statistics = rti["episode_statistics"]
    stats = episode_statistics["v9_s42_best_cte"]
    position = stats["max"]["correlations"]["pos_err_5step"]
    lift = [episode_statistics[arm]["pre_peak_max"]["decile_lift"]["peak_mean_lift"]
            for arm in ("d12_analytic", "v9_s42_best_cte")]
    second_pass = [1000*v["mean_delta"][PEAK] for v in rti["counterfactual"]["worst_peak"].values()]
    gate_delta = list(gate_deltas(d))[1]
    values.update(
        decouple_peak_gain=f"{decoupling_peaks[0]-decoupling_peaks[1]:.2f}", decouple_invariance=scientific(invariance),
        yaw_assoc_r=f'{kinematic["r"]:.3f}', yaw_assoc_p=scientific(kinematic["p_pearson"]), yaw_assoc_n=kinematic["n"],
        rti_pearson=f'{position["r"]:.3f}', rti_spearman=f'{position["rho"]:.3f}', rti_position_steps=5,
        rti_lift_low=f"{min(lift):.2f}", rti_lift_high=f"{max(lift):.2f}",
        rti_worse_low=f"{min(second_pass):+.0f}", rti_worse_high=f"{max(second_pass):+.0f}",
        decay_post=f"{gate_delta[1]:+.2f}", decay_peak=f"{gate_delta[2]:+.2f}",
    )
    switching, crossing = (d[key] for key in ("stage1a_switching", "stage1a_guidance"))
    values.update(switch_runs=switching["rollouts"], switch_time=f'{switching["protocol"]["switch_t_s"]:g}',
                  crossing_runs=crossing["rollouts"])
    for prefix, direction in zip(("forward", "reverse", "full"), DIRECTIONS, strict=True):
        for suffix, arm in (("proposed", PROPOSED), ("prior", PRIOR)):
            match = next(r for r in switching["groups"] if (r["direction"], r["regime"], r["arm"]) ==
                         (direction, "pooled", arm))
            field = RMSE if prefix == "full" else "post_cte_rmse_m"
            values[f"switch_{prefix}_{suffix}"] = f"{1000*match[field]:.2f}"
    discrete = [r for r in crossing["cases"] if (r["course"], r["mode"]) == ("figure8", "discrete")]
    discrete_comp = [r for r in discrete if r["arm"] in ("adaptive_gp_dob_nmpc", PRIOR)]
    discrete_locked_nom = next(r for r in discrete if r["arm"] == LOCKED and r["profile"] == "nominal")
    discrete_locked_rev = next(r for r in discrete if r["arm"] == LOCKED and r["profile"] == "negative_combination")
    monotonic = [r for r in crossing["cases"] if r["mode"] == "monotonic"]
    values.update(cross_jumps_min=min(r["jump_count"] for r in discrete),
                  cross_jumps_max=max(r["jump_count"] for r in discrete),
                  cross_discrete_completion=f'{min(r["path_completion_pct"] for r in discrete_comp):.2f}',
                  cross_discrete_locked_nom=f'{discrete_locked_nom["path_completion_pct"]:.2f}',
                  cross_jumps_locked_nom=discrete_locked_nom["jump_count"],
                  cross_jumps_locked_rev=discrete_locked_rev["jump_count"],
                  cross_mono_completion=f'{min(r["path_completion_pct"] for r in monotonic):.0f}',
                  cross_mono_jumps=max(r["jump_count"] for r in monotonic))
    ros = d["stage1b_ros2"]
    total = ros["total"]
    live_runs = [r for key in ("heldout_144", "unseen_hairpin_4") for r in ros[key]["runs"]]
    replays = [r["same_basis_replay"] for r in live_runs if r.get("same_basis_replay")]
    contrasts_by_label = dict(ros_contrasts(d))
    contrasts = [row for label, row in contrasts_by_label.items() if label.startswith("Proposed (locked) vs ")]
    c_prior = contrasts_by_label["Proposed (locked) vs Analytic Prior"]
    c_adapt = contrasts_by_label["Proposed (locked) vs Adaptive GP-ESO"]
    c_stat = contrasts_by_label["Proposed (locked) vs Static GP-ESO"]
    hair = {r["case"][-1]: r for r in ros["unseen_hairpin_4"]["runs"]}
    ros_held = ros["heldout_144"]["scopes"]["pooled"]["arms"]
    ros_neg = ros["heldout_144"]["scopes"]["negative_combination"]["arms"]
    for prefix, arm in zip(("static", "adaptive", "prior", "locked"), ROS, strict=True):
        values[f"ros_{prefix}"] = f"{1000*ros_held[arm][RMSE]:.2f}"
        values[f"hair_{prefix}"] = f"{1000*hair[arm][RMSE]:.2f}"
    three = ros["three_seed_ensemble"]
    values.update(
        ros_runs=total["planned"], ros_pass=total["all_passed"], ros_ticks=f'{total["timed_ticks"]:,}',
        ros_held=ros["heldout_144"]["total"]["all_passed"], ros_hair=ros["unseen_hairpin_4"]["total"]["all_passed"],
        ros_miss=total["deadline_150ms_misses"], ros_deadline=150, period_ms=round(1000*contract["dt"]),
        ros_pairs=contrasts[0]["n"], ros_clusters=contrasts[0]["episode_cluster"]["n"],
        ros_case_p=scientific(max(r["wilcoxon_p_holm"] for r in contrasts)),
        ros_cluster_p=f'{max(r["episode_cluster"]["wilcoxon_p_holm"] for r in contrasts):.4f}',
        ros_prior_delta=f'{1000*c_prior["mean_diff"]:+.2f}',
        ros_prior_ci=f'[{1000*c_prior["episode_cluster"]["bootstrap_ci95_low"]:.2f}, {1000*c_prior["episode_cluster"]["bootstrap_ci95_high"]:.2f}]',
        ros_prior_case_p=f'{c_prior["wilcoxon_p_holm"]:.3f}',
        ros_prior_cluster_p=f'{c_prior["episode_cluster"]["wilcoxon_p_holm"]:.3f}',
        ros_base_case_p=scientific(max(c_adapt["wilcoxon_p_holm"], c_stat["wilcoxon_p_holm"])),
        ros_base_cluster_p=f'{max(c_adapt["episode_cluster"]["wilcoxon_p_holm"], c_stat["episode_cluster"]["wilcoxon_p_holm"]):.4f}',
        ros_neg_locked=f'{1000*ros_neg[LOCKED][RMSE]:.2f}',
        ros_neg_prior=f'{1000*ros_neg[PRIOR][RMSE]:.2f}',
        ros_neg_delta=f'{1000*(ros_neg[LOCKED][RMSE]-ros_neg[PRIOR][RMSE]):+.2f}',
        hair_peak_locked=f'{1000*hair[LOCKED][PEAK]:.1f}',
        hair_peak_prior=f'{1000*hair[PRIOR][PEAK]:.1f}',
        ros_three_runs=three["total"]["all_passed"],
        ros_three_mean=f'{three["seed_spread"]["mean_mm"]:.2f}',
        ros_three_std=f'{three["seed_spread"]["std_mm"]:.2f}',
        ros_three_neg=f'{1000*three["negative_combination_arms"][PROPOSED][RMSE]:.2f}',
        ros_three_e2e_max=f'{three["total"]["freeze_to_publish_e2e_ms"]["max"]:.2f}',
        hair_duration=f'{max(r[DURATION] for r in hair.values()):.1f}',
        hair_tv_p=f'{hair[LOCKED]["tv_per_step"]:.3f}', hair_tv_a=f'{hair[PRIOR]["tv_per_step"]:.3f}',
        ros_replay_runs=total["replay_runs"], ros_replay_ticks=f'{total["replay_ticks"]:,}',
        ros_replay_diff=f'{max(r["max_abs_replay_error"] for r in replays):.1f}',
        ros_clone=scientific(max(total["clone_max_abs_diff"].values()), 4),
    )
    for key, label in (("solver_plus_policy_ms", "solve"), ("freeze_to_publish_e2e_ms", "e2e")):
        for stat in ("mean", "p95", "p99", "max"):
            values[f"ros_{label}_{stat}"] = f'{total[key][stat]:.3f}'

    cpp = d["stage1a_cpp"]
    receipts = cpp["arms"][LOCKED]["parity_max_abs_diff"]
    cpp_measurements = (
        ("Direct actor output", "direct_raw_action"), ("Assembled observation", "obs_56"),
        ("End-to-end raw action", "e2e_raw_action"), ("Mapped horizon action", "horizon_action"),
        ("Shaped state reference", "shaped_reference_6x21"), ("Decayed ESO residual", "eso_decay_residuals"),
        ("Actor reflection", "cpp_z2_equivariance"), ("Progress index mismatches", "prog_idx_mismatches"),
    )
    values.update(
        cpp_iters=f'{cpp["timing_iterations"]:,}', cpp_steps=cpp["arms"][LOCKED]["fixture_steps"],
        cpp_rows="\n".join(rf"{label} & ${scientific(receipts[key])}$ \\" for label, key in cpp_measurements),
        cpp_yaw=scientific(cpp["arms"][LOCKED]["cpp_derived_yaw_rate_max_abs_diff"]),
        cpp_actor=f'{cpp_timing(d)["actor_ms"]["mean_ms"]:.4f}',
        cpp_pipeline=f'{cpp_timing(d)["horizon_pipeline_ms"]["mean_ms"]:.4f}',
        schur_rows="\n".join(rf"{degree} & \(\frac{{{fraction.numerator}}}{{{fraction.denominator}}}\) & {float(fraction):.8f} \\[.6em]"
                             for degree, fraction in zip(range(4, 0, -1), exact_schur_constants(d), strict=True)),
    )
    attr = d["wo09a_attr"]
    panel = attr["matrix"]["ep_53"]
    hardware_cases = hw["panel"]["cases_per_arm_condition"]
    values.update(hw_runs=f'{hw["closed_loop_episodes"]:,}', hw_conditions=len(hw["conditions"]),
                  hw_cases=hardware_cases, hw_clusters=len(hw["panel"]["clusters"]),
                  hw_fail=sum(r["solver_failures"] for r in d["hardware_progress"]),
                  asym_large=round(100 * (hw["conditions"]["asym_10pct"]["hardware"]["left_scale"]-1)),
                  asym_small=round(100 * (attr["profiles"]["asym_5pct"]["left_fwd_scale"]-1)),
                  lag_short=round(1000 * attr["profiles"]["lag_100ms"]["left_tau_rise_s"]),
                  lag_long=round(1000 * hw["conditions"]["lag_200ms"]["hardware"]["tau_t_s"]),
                  attr_conditions=len(panel),
                  attr_mirror=scientific(attr["mirror_ideal"]["max_diff_m"]),
                  attr_mirror_stress=scientific(max(r["max_tick_cte_diff_m"]
                                                   for r in attr["mirror_combined_swapped"].values())),
                  attr_interaction=f'{attr["factors"]["ep_53"][SEEDS[2]][PEAK]["lag_odom_interaction"]:.3f}',
                  attr_masks=len(MASKS))
    for token, key in (("ideal", "ideal"), ("delay", "odom_delay_1tick"), ("lag", "lag_100ms"),
                       ("both", "lag100_odom1"), ("combined", "combined_hw")):
        values[f"attr_{token}"] = f'{panel[key][SEEDS[2]]["metrics"][PEAK]:.3f}'
    for key in MASKS:
        values[key] = f'{attr["shaping_interventions"][key]["ep_53"]["metrics"][PEAK]:.3f}'
    for token, key in (("asym5", "asym_5pct"), ("asym", "asym_10pct"), ("short", "lag_100ms"), ("long", "lag_200ms"),
                       ("delay", "odom_delay_1tick"), ("combined", "combined_hw")):
        row = hw["conditions"][key]["arms"][PROPOSED]["paired_vs_d12"]
        values[f"hw_{token}_delta"] = f'{row["mean_difference_mm"]:+.2f}'
        values[f"hw_{token}_ci"] = f'[{row["ci95_mm"][0]:.2f}, {row["ci95_mm"][1]:.2f}]'
    comb_p = hw["conditions"]["combined_hw"]["arms"][PROPOSED]
    comb_a = hw["conditions"]["combined_hw"]["arms"][PRIOR]
    values.update(
        hw_sig_conditions=sum(
            hw["conditions"][k]["arms"][PROPOSED]["paired_vs_d12"]["ci95_mm"][1] < 0 for k in HARDWARE
        ),
        hw_combined_p95_reduction=f'{comb_a["episode_cross_track_max_mm"]["p95"] - comb_p["episode_cross_track_max_mm"]["p95"]:.1f}',
        hw_combined_max_p=f'{comb_p["episode_cross_track_max_mm"]["max"]:.1f}',
        hw_combined_max_a=f'{comb_a["episode_cross_track_max_mm"]["max"]:.1f}',
        hw_delay_clusters=hw["conditions"]["odom_delay_1tick"]["arms"][PROPOSED]["paired_vs_d12"]["improved_clusters"],
    )
    return {key: str(value) for key, value in values.items()}
