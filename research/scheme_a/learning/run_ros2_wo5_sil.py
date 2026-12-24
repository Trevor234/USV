#!/usr/bin/env python3
"""Run and verify the six paired WO-5b ROS 2 Jazzy SIL episodes."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import fcntl
import os
from pathlib import Path

import eval_v9_wo5_heldout as wo

wo.ab._load_benchmark()

import eval_v9_unseen_acceptance as unseen
import fusion_controller as fusion
import numpy as np
import run_ros2_v9_audit as audit
from audit_rti_residual_diff import gp_options, residual_difference, ros_parameters
from usv_rl.dynamics import HydroParams


LABELS = {audit.D12: wo.D12, audit.V9: wo.PRIMARY[0]}
MODE = wo.YAW["yaw_rate_consistency_mode"]
TOLERANCE = 1e-9


def verify_residuals(run, jobs, candidates):
    params = ros_parameters(run, "worker")
    gp = fusion.load_pooled_gp(audit.GP_POOLED)
    hydro = HydroParams(**audit.read_json(run / "contract.json")["hydro"])
    raw, norm, raw_err, norm_err = [], [], [], []
    proof = None
    for candidate in candidates:
        if not candidate["success"] or not candidate["prediction_available"] or candidate["native_solve_entries_this_job"] != 1:
            raise ValueError(f"Expected a usable single-pass prediction in {run}")
        job = jobs[candidate["job"]["job_id"]]
        worker_job = candidate["job"]
        for key in ("stage_residuals", "gp_residual_scale", "eso_horizon_decay",
                    "dob_enabled", "dob_wrench_world", "stage_residuals_digest"):
            if job[key] != worker_job[key]:
                raise ValueError(f"Regulator and worker differ for {key} on job {job['job_id']}")
        if not job["dob_enabled"]:
            raise ValueError("Missing frozen DOB estimate")
        options = dict(
            **gp_options(params), dt=job["dt"], gp_residual_scale=job["gp_residual_scale"],
            dob=fusion.WorldFrameDOB.from_wrench_estimate(hydro, job["dob_wrench_world"]),
            horizon_action=fusion.HorizonShapingAction(rho_eso=job["eso_horizon_decay"]),
            horizon_config=fusion.HorizonShapingConfig(min_rho_eso=job["eso_horizon_decay"]),
        )
        n = job["N"]
        state = np.asarray(candidate["X"]).reshape(n + 1, 6).T
        control = np.asarray(candidate["U"]).reshape(n, 2).T
        pre = np.asarray(job["stage_residuals"]).reshape(n + 1, 3).T
        post = fusion.evaluate_gp_horizon(gp, state, control, **options)
        diff, normalized = residual_difference(pre, post)
        raw.append(float(candidate["gp_local_approx_max_diff"]))
        norm.append(float(candidate["gp_local_approx_norm_diff"]))
        raw_err.append(float(abs(raw[-1] - diff.max())))
        norm_err.append(abs(norm[-1] - normalized))
        if proof is None and any(job["dob_wrench_world"]) and 0 < job["gp_residual_scale"] < 1:
            guess_x, guess_u = fusion.build_gp_rollout_guess(
                np.asarray(job["target_state"]), np.asarray(job["reference"]).reshape(n + 1, 6).T,
                np.asarray(job["anchor_n"]), hydro, gp, **options,
            )
            first = fusion.evaluate_gp_horizon(gp, guess_x, guess_u, **options)
            identical = fusion.evaluate_gp_horizon(gp, guess_x.copy(), guess_u.copy(), **options)
            proof = {"job_id": job["job_id"], "max_abs_diff": float(np.max(np.abs(first - identical))),
                     "gp_residual_scale": job["gp_residual_scale"], "eso_horizon_decay": job["eso_horizon_decay"]}
    max_error = max(raw_err + norm_err)
    if proof is None or proof["max_abs_diff"] != 0.0 or max_error > TOLERANCE:
        raise ValueError(f"Same-basis residual reconstruction failed in {run}: {proof}, {max_error}")
    return {
        "samples": len(raw), "gp_local_approx_max_diff": audit._percentiles(raw),
        "gp_local_approx_norm_diff": audit._percentiles(norm),
        "max_abs_replay_error": max(raw_err), "max_norm_replay_error": max(norm_err),
        "identical_trajectory": proof,
    }


def verify(result, case):
    row = dict(result)
    row["arm"] = LABELS[case.arm]
    row["requested_decisions"] = case.decisions
    row["audit_checks_passed"] = result["passed"]
    row["passed"] = False
    run = Path(result["run_dir"])
    try:
        row["checker_verdict"] = audit.read_json(run / "check.json")["verdict"]
        clone = audit.read_json(run / "fusion_clone_verification.json")
        row["clone_verdict"] = "PASS" if result["clone_passed"] else "FAIL"
        row["clone_verifier_passed"] = clone["passed"]
        if not result["passed"]:
            raise ValueError(result.get("error", "Live runner, checker, or clone failed"))
        jobs = {r["job"]["job_id"]: r["job"] for r in audit.load_jsonl(run / "regulator.source.jsonl")
                if r["type"] == "job"}
        candidates = [r for r in audit.load_jsonl(run / "worker.source.jsonl")
                      if r["type"] == "candidate" and r["solver_invoked"]]
        modes = {job.get("horizon_yaw_rate_consistency_mode", "") for job in jobs.values()}
        row["horizon_yaw_rate_consistency_modes"] = sorted(modes)
        row["same_basis"] = verify_residuals(run, jobs, candidates)
        row["passed"] = (
            modes == {MODE} and row["checker_verdict"] == "PASS" and row["clone_verdict"] == "PASS"
            and clone["reference_gate"]["max_abs_diff"] <= TOLERANCE
            and clone["reference_gate"]["path_tangent_samples"] == len(candidates)
            and clone["reference_gate"]["path_tangent_max_abs_diff"] <= TOLERANCE
            and clone["residual_gate"]["max_abs_diff"] <= TOLERANCE
            and clone["solve_gate"]["max_abs_diff_n"] <= TOLERANCE
            and row["deadline_150ms_misses"] == 0
        )
    except (KeyError, OSError, ValueError) as exc:
        row["error"] = f"{type(exc).__name__}: {exc}"
    audit.write_json(run / "wo_05_case_verification.json", row)
    return row


def render(out, doc):
    lines = ["# WO-5b ROS 2 Jazzy SIL", "", f"**{'PASS' if doc['passed'] else 'FAIL'}**", "",
             "Each pair uses the same route and plant. The custom hairpin runs through its full 52 s schedule. "
             "All runs use the controlled_sim Energy v2 contract. GP values represent same-basis freeze-to-prediction changes over the 20 control stages.", "",
             "| Episode | Arm | Decisions | Checker / clone | 150 ms misses | Backend P95 / P99 / max (ms) | Freeze-to-publish P95 / max (ms) | Reference / action / tangent / residual / solve max Δ | Yaw-rate mode |",
             "|---|---|---:|---|---:|---|---|---|---|"]

    def fmt(x):
        return "—" if x is None else f"{x:.7g}"

    for row in doc["cases"]:
        ref = row.get("clone_gates", {}).get("reference_gate", {})
        differences = (
            ref.get("max_abs_diff"), ref.get("horizon_action_max_abs_diff"), ref.get("path_tangent_max_abs_diff"),
            row.get("clone_gates", {}).get("residual_gate", {}).get("max_abs_diff"),
            row.get("clone_gates", {}).get("solve_gate", {}).get("max_abs_diff_n"),
        )

        def latency(key, fields):
            return " / ".join(fmt(row.get(key, {}).get(field)) for field in fields)

        link = Path(row["run_dir"]).relative_to(out)
        lines.append(f"| [{row['case'][0]}]({link}) | {row['arm']} | {row['requested_decisions']} | "
                     f"{row.get('checker_verdict', '—')} / {row.get('clone_verdict', '—')} | "
                     f"{fmt(row.get('deadline_150ms_misses'))} | "
                     f"{latency('solver_backend_ms', ('p95', 'p99', 'max'))} | "
                     f"{latency('freeze_to_publish_e2e_ms', ('p95', 'max'))} | "
                     f"{' / '.join(map(fmt, differences))} | "
                     f"{', '.join(row.get('horizon_yaw_rate_consistency_modes', [])) or '—'} |")
    lines.extend(["", "| Episode | Arm | Same-basis raw Δ P95 / max | Normalized Δ P95 / max | Identical trajectory max Δ | Replay error raw / normalized |",
                  "|---|---|---|---|---:|---|"])
    for row in doc["cases"]:
        basis = row.get("same_basis", {})
        raw, norm = [basis.get(key, {}) for key in ("gp_local_approx_max_diff", "gp_local_approx_norm_diff")]
        lines.append(f"| {row['case'][0]} | {row['arm']} | {fmt(raw.get('p95'))} / {fmt(raw.get('max'))} | "
                     f"{fmt(norm.get('p95'))} / {fmt(norm.get('max'))} | "
                     f"{fmt(basis.get('identical_trajectory', {}).get('max_abs_diff'))} | "
                     f"{fmt(basis.get('max_abs_replay_error'))} / {fmt(basis.get('max_norm_replay_error'))} |")
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=wo.OUT / "ros2_sil")
    parser.add_argument("--parallel", type=int, choices=(1, 2), default=1)
    args = parser.parse_args()
    out = wo.score.prepare_output_dir(args.out)
    if out.is_relative_to(Path("/home/trevor/scheme_a/worktrees/usv_scheme_a_wt")):
        raise ValueError(f"Output is inside the protected worktree: {out}")
    if os.environ.get("ROS_DISTRO") != "jazzy" or Path(audit.DEFAULT_LIB_PATH) != wo.ab.DEFAULT_LIB:
        raise ValueError("Source the worktree's Jazzy overlay and set USV_ACADOS_LIB")
    contract = audit.read_json(audit.E2_V2)
    if contract["qualification"] != "controlled_sim" or contract["execute_qualified"]:
        raise ValueError("Expected the locked simulation contract")
    snapshots, _ = wo.locked_inputs(out.parent, wo.ab._load_benchmark())
    source_policy = snapshots[wo.PRIMARY[0]]
    zero = audit.build_d12_analytic_zero_residual_snapshot(source_policy, out / "d12_2a_horizon_policy.json")
    content = audit.read_json(zero)
    content["action_mapping"].update(wo.YAW)
    audit.write_json(zero, content)
    policies = {audit.D12: zero, audit.V9: source_policy}
    cases = [
        audit.Case(ep, "manifest", arm, Path(ep["plant_model_file"]), yaw_rate_mode=MODE)
        for ep in audit.heldout_base_episodes() if ep["episode_name"].startswith(wo.SPOT_PREFIXES)
        for arm in audit.HORIZON_ARMS
    ]
    route = unseen.ROUTES[1]
    unseen.validate_reference(route)
    custom = out / "custom_scenario"
    custom.mkdir(exist_ok=True)
    path, profile = (custom / f"scenario_{kind}.txt" for kind in ("path", "profile"))
    reference = unseen.build_reference(route)
    for file, values in ((path, reference.path_rows), (profile, reference.profile_rows)):
        np.savetxt(file, values, fmt="%.17g")
    plant = custom / "nominal_plant.json"
    audit.write_json(plant, {"profile": "nominal", "plant_actual": contract["hydro"]})
    ep = {"episode_name": route.name, "dataset_source": "wo_05b_unseen_acceptance"}
    cases.extend(audit.Case(ep, "nominal", arm, plant, (path, profile), route.ticks, MODE)
                 for arm in audit.HORIZON_ARMS)
    trust = audit._c02_trust_dict()
    manifest = audit.source_manifest(cases, trust, policies)
    manifest["artifacts"].extend(wo.artifact(file) for file in (
        Path(__file__).resolve(), Path(unseen.__file__).resolve(), Path(wo.__file__).resolve(),
    ))
    sources = out / "source_hashes.json"
    audit.write_json(sources, manifest)
    hashes = {item["path"]: item["sha256"] for item in manifest["artifacts"]}
    source_sha = audit.sha256_file(sources)

    def run_case(case, domain):
        print(f"Running {case.key} on domain {domain}", flush=True)
        result = audit.run_case(case, out / "live", domain, sources, trust, policies, hashes, source_sha)
        row = verify(result, case)
        print(f"{'PASS' if row['passed'] else 'FAIL'} {row['run_dir']} {row.get('error', '')}", flush=True)
        return row

    domains = audit.DOMAINS[:args.parallel]
    rows = []
    with ExitStack() as stack:
        for domain in domains:
            lock = stack.enter_context(Path(f"/tmp/wp-d3-ros2-domain-{domain}.lock").open("a"))
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with ThreadPoolExecutor(max_workers=args.parallel) as pool:
            for i in range(0, len(cases), args.parallel):
                futures = [pool.submit(run_case, case, domain) for case, domain in zip(cases[i:], domains)]
                rows.extend(future.result() for future in futures)
    doc = {"passed": len(rows) == 6 and all(row["passed"] for row in rows), "cases": rows,
           "qualification": contract["qualification"], "execute_qualified": contract["execute_qualified"],
           "source_hashes": wo.artifact(sources), "snapshots": {LABELS[k]: wo.artifact(v) for k, v in policies.items()},
           "custom_scenario": {"route": unseen.validate_reference(route),
                               "files": [wo.artifact(file) for file in (path, profile, plant)]}}
    audit.write_json(out / "wo_05_ros2_sil.json", doc)
    wo.score.write_artifact(out / "wo_05_ros2_sil.md", render(out, doc))
    return 0 if doc["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
