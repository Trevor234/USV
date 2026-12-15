#!/usr/bin/env python3
"""Execute the locked Stage 1b ROS 2 Jazzy SIL matrix and seal its evidence."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from dataclasses import replace
import fcntl
from io import StringIO
import json
import math
import os
from pathlib import Path
import subprocess
from time import monotonic

import eval_v9_unseen_acceptance as unseen
import fusion_controller as fusion
import numpy as np
import run_ros2_v9_audit as audit
from audit_rti_residual_diff import gp_options, residual_difference, ros_parameters
from eval_horizon_ppo_v9_benchmark import EXPECTED_SPLIT_SHA256
from usv_rl.dynamics import HydroParams

BASE = audit.WORKDIR_D.parent
OUT = BASE / "scheme_A_oe_paper_20261211_post_audit/stage1_eval/ros2_sil_148"
V9_POLICY = unseen.wo.OUT / "rl_models/v9_post_audit_2a_h4800_s42/best/horizon_policy.json"
LIBRARY = audit.INSTALL / "usv_acados/lib/libusv_acados_backend.so"
LOCKED = {
    "contract": (audit.E2_V2, audit.EXPECTED_E2_V2_SHA256),
    "native_solver": (LIBRARY, "6cff0fa1d68070191db7bbc5121d4de5474c0c5fbef206b9f800c6541b2f6ecf"),
    "gp_snapshot": (audit.GP_POOLED, audit.EXPECTED_GP_SHA256),
    "split_manifest": (audit.SPLIT_MANIFEST, EXPECTED_SPLIT_SHA256),
    "v9_h4800_s42": (V9_POLICY, "49def553dc2ae5015be7d239c0ca1baa7f087c33d8d31c0ac5f4fe52e53759fb"),
}
LABELS = {audit.GP_DOB: audit.GP_DOB, audit.C02: audit.C02,
          audit.D12: "d12_2a", audit.V9: "v9_h4800_s42"}
AUDIT_LABELS = {label: arm for arm, label in LABELS.items()}
YAW = unseen.wo.YAW
MODE = YAW["yaw_rate_consistency_mode"]
ROUTE = next(route for route in unseen.ROUTES if route.name == "hairpin_uturn_v2")
REPLAY_EPISODES = (
    "ep_50_test_heldout_combination_left_turn",
    "ep_52_test_heldout_combination_s_turn",
)
RESIDUALS = ("gp_local_approx_max_diff", "gp_local_approx_norm_diff")
DURATIONS = ("cte_exceed_s_025", "cte_exceed_s_030", "cte_exceed_s_050")
PEAK = "cross_track_max_m"
TOL = 1e-9
MAX_ATTEMPTS = 3
RECEIPT = "post_audit_result.json"
PROGRESS = ("ros2_144_progress.jsonl", "ros2_hairpin_progress.jsonl")
PERCENTILES = ("mean", "p50", "p95", "p99", "max")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def verify_locked_inputs():
    artifacts = {key: audit._artifact(path) for key, (path, _) in LOCKED.items()}
    for key, (path, expected) in LOCKED.items():
        require(artifacts[key]["sha256"] == expected, f"Locked input hash mismatch: {path}")
    return artifacts


def case_key(case):
    return (*case.key[:2], LABELS[case.arm])


def replay_required(case):
    return case.scenario_files is not None or case.episode["episode_name"] in REPLAY_EPISODES


def matrix(plants, scenario_files):
    episodes = audit.heldout_base_episodes()
    require(set(REPLAY_EPISODES) <= {ep["episode_name"] for ep in episodes}, "Replay episodes missing")
    heldout = [
        replace(case, yaw_rate_mode=MODE) if case.arm in audit.HORIZON_ARMS else case
        for case in audit.build_cases(episodes, plants)
    ]
    episode = {"episode_name": ROUTE.name, "dataset_source": "wo_05b_unseen_acceptance"}
    hairpin = [
        audit.Case(episode, "nominal", arm, plants["nominal"], scenario_files,
                   ROUTE.ticks, MODE if arm in audit.HORIZON_ARMS else None)
        for arm in audit.ARMS
    ]
    require(len({case_key(case) for case in heldout + hairpin}) == 148
            and len(heldout) == 144 and len(hairpin) == 4, "Unexpected matrix dimensions")
    return heldout, hairpin


def verify_setup(locks):
    require(os.environ.get("ROS_DISTRO") == "jazzy"
            and Path(audit.DEFAULT_LIB_PATH) == LIBRARY
            and os.environ.get("USV_ACADOS_LIB") == str(LIBRARY),
            "Source the local Jazzy overlay and set USV_ACADOS_LIB")
    contract = audit.read_json(audit.E2_V2)
    require(contract["qualification"] == "controlled_sim" and contract["execute_qualified"] is False,
            "Expected the controlled_sim contract")
    validator = subprocess.check_output(
        [str(audit.NODES / "p1_contract_validate"), str(audit.E2_V2),
         locks["contract"]["sha256"], "controlled_sim"], text=True,
    )
    safety = json.loads(validator)
    require(safety["schema_valid"] is True and safety["mode_valid"] is True
            and safety["physical_execute_release_enabled"] is False, "Contract validation failed")
    return contract, {**safety, "qualification": contract["qualification"],
                      "execute_qualified": contract["execute_qualified"]}


def prepare_inputs(contract):
    zero = audit.build_d12_analytic_zero_residual_snapshot(V9_POLICY, OUT / "d12_2a_horizon_policy.json")
    policy = audit.read_json(zero)
    require(all(audit.read_json(V9_POLICY)["action_mapping"].get(key) == value
                for key, value in YAW.items()), "Pinned policy has unexpected yaw settings")
    policy["action_mapping"].update(YAW)
    if audit.read_json(zero) != policy:
        audit.write_json(zero, policy)
    policies = {audit.D12: zero, audit.V9: V9_POLICY}
    plants = audit.prepare_plants(OUT / "plant_models", contract["hydro"])

    route = unseen.validate_reference(ROUTE)
    require(ROUTE.ticks == 260 and ROUTE.duration_s == 52 and ROUTE.scale == 2.95
            and round(route["minimum_radius_m"], 2) == 2.95, "Unexpected hairpin geometry")
    path, profile = (OUT / "custom_scenario" / f"scenario_{kind}.txt" for kind in ("path", "profile"))
    path.parent.mkdir(exist_ok=True)
    reference = unseen.build_reference(ROUTE)
    for file, values in ((path, reference.path_rows), (profile, reference.profile_rows)):
        buffer = StringIO()
        np.savetxt(buffer, values, fmt="%.17g")
        expected = buffer.getvalue().encode()
        if not file.exists():
            file.write_bytes(expected)
        require(file.read_bytes() == expected, f"Custom scenario differs on disk: {file}")
    return policies, plants, (path, profile), {**route, "design_radius_m": ROUTE.scale}


def source_manifest(cases, trust, policies):
    manifest = audit.source_manifest(cases, trust, policies)
    extra = (Path(__file__).resolve(), Path(unseen.__file__).resolve(),
             Path(unseen.wo.__file__).resolve(), audit.LEARNING / "audit_rti_residual_diff.py",
             audit.ROOT / "research/scheme_a/src/usv_research_safety_cpp/p1_full_contract.hpp")
    manifest["artifacts"].extend(audit._artifact(path) for path in extra)
    return manifest


def clone_values(clone):
    reference = clone["reference_gate"]
    return {
        "reference_gate": reference["max_abs_diff"],
        "path_tangent": reference["path_tangent_max_abs_diff"],
        "residual_gate": clone["residual_gate"]["max_abs_diff"],
        "solve_gate_n": clone["solve_gate"]["max_abs_diff_n"],
        "horizon_action": reference.get("horizon_action_max_abs_diff"),
    }


def verify_clone(clone, run, case, count):
    is_horizon = case.arm in audit.HORIZON_ARMS
    require(audit.clone_passed(clone, run, is_horizon=is_horizon), f"Clone rejected {run}")
    require(clone["reference_gate"]["path_tangent_samples"] == clone["candidates"] == count,
            f"Incomplete path-tangent reconstruction in {run}")
    values = clone_values(clone)
    for key in ("reference_gate", "path_tangent", "residual_gate"):
        require(0 <= values[key] <= TOL, f"Clone {key} exceeded tolerance in {run}: {values[key]}")
    require(values["solve_gate_n"] == 0.0, f"Nonzero clone solve difference in {run}")
    if is_horizon:
        require(0 <= values["horizon_action"] <= 1e-12, f"Clone horizon action mismatch in {run}")
    return values


def read_traces(run):
    regulator = audit.load_jsonl(run / "regulator.source.jsonl")
    submitted = [row["job"] for row in regulator if row["type"] == "job"]
    jobs = {job["job_id"]: job for job in submitted}
    worker = audit.load_jsonl(run / "worker.source.jsonl")
    candidates = [row for row in worker if row["type"] == "candidate" and row["solver_invoked"]]
    ids = [row["job"]["job_id"] for row in candidates]
    require(len(jobs) == len(submitted) and len(ids) == len(set(ids)) and set(ids) <= jobs.keys(),
            f"Unjoined or duplicate solved jobs in {run}")
    require(not any(row.get("native_solve_entries_this_job", 0) for row in worker
                    if row["type"] == "job_refused"), f"Native solve without candidate in {run}")
    return regulator, jobs, candidates


def verify_native_telemetry(run, case, raw):
    regulator, jobs, candidates = read_traces(run)
    require(len(candidates) == raw["candidate_count"] and candidates,
            f"Wrong number of solved ticks in {run}")
    horizon_modes = sorted({job.get("horizon_yaw_rate_consistency_mode", "") for job in jobs.values()})
    if case.arm in audit.HORIZON_ARMS:
        require(horizon_modes == [MODE], f"Unexpected horizon yaw modes in {run}: {horizon_modes}")
    else:
        require(horizon_modes == [""], f"Unexpected horizon policy telemetry in {run}: {horizon_modes}")
        horizon_modes = []
    for c in candidates:
        require(c["success"] is True and c["prediction_available"] is True
                and c["native_solve_entries_this_job"] == 1, f"Invalid single-pass prediction in {run}")
    latency = [(c["publish_start_ns"] - c["job"]["freeze_ns"]) / 1e6 for c in candidates]
    deadlines = dict(zip(audit.DEADLINES, (
        sum(x > 150 for x in latency), sum(x > 200 for x in latency),
        sum(row["type"] == "job_not_submitted" and row.get("reason") == "deadline_expired_before_submit"
            for row in regulator),
        sum(c["publish_start_ns"] > c["original_deadline_ns"] for c in candidates),
    ), strict=True))
    require(latency == raw["latency_samples_ms"]["freeze_to_publish_e2e_ms"]
            and all(raw[key] == value == 0 for key, value in deadlines.items()),
            f"Deadline gate failed in {run}: {deadlines}")

    samples = {key: [float(c[key]) for c in candidates] for key in RESIDUALS}
    require(all(math.isfinite(x) and x >= 0 for values in samples.values() for x in values),
            f"Invalid RTI residual telemetry in {run}")
    return jobs, candidates, {
        "horizon_yaw_rate_consistency_modes": horizon_modes,
        "clone_max_abs_diff": verify_clone(
            audit.read_json(run / "fusion_clone_verification.json"), run, case, len(candidates),
        ),
        "native_solve_entries_this_job": {"count": len(candidates), "min": 1, "max": 1},
        "rti_residual_samples": samples,
        **{key: audit._percentiles(values) for key, values in samples.items()},
    }


def replay_residuals(run, jobs, candidates):
    start = monotonic()
    gp = fusion.load_pooled_gp(audit.GP_POOLED)
    hydro = HydroParams(**audit.read_json(run / "contract.json")["hydro"])
    params = gp_options(ros_parameters(run, "worker"))
    proof = None
    raw_err, norm_err = [], []
    for candidate in candidates:
        worker_job = candidate["job"]
        job = jobs[worker_job["job_id"]]
        for key in ("stage_residuals", "gp_residual_scale", "eso_horizon_decay",
                    "dob_enabled", "dob_wrench_world", "stage_residuals_digest"):
            require(job[key] == worker_job[key], f"Worker/regulator {key} mismatch in {run}")
        require(job["dob_enabled"] and job["N"] == fusion.N_HORIZON and job["dt"] == fusion.DT,
                f"Unexpected frozen job options in {run}")
        scale, decay = job["gp_residual_scale"], job["eso_horizon_decay"]
        options = dict(
            **params, dt=job["dt"], gp_residual_scale=scale,
            dob=fusion.WorldFrameDOB.from_wrench_estimate(hydro, job["dob_wrench_world"]),
            horizon_action=fusion.HorizonShapingAction(rho_eso=decay),
            horizon_config=fusion.HorizonShapingConfig(min_rho_eso=decay),
        )
        n = job["N"]
        state = np.asarray(candidate["X"]).reshape(n + 1, 6).T
        control = np.asarray(candidate["U"]).reshape(n, 2).T
        pre = np.asarray(job["stage_residuals"]).reshape(n + 1, 3).T
        post = fusion.evaluate_gp_horizon(gp, state, control, **options)
        diff, normalized = residual_difference(pre, post)
        raw_err.append(abs(float(diff.max()) - candidate[RESIDUALS[0]]))
        norm_err.append(abs(normalized - candidate[RESIDUALS[1]]))
        if proof is None and any(job["dob_wrench_world"]) and 0 < scale <= 1:
            guess_x, guess_u = fusion.build_gp_rollout_guess(
                np.asarray(job["target_state"]), np.asarray(job["reference"]).reshape(n + 1, 6).T,
                np.asarray(job["anchor_n"]), hydro, gp, **options,
            )
            first = fusion.evaluate_gp_horizon(gp, guess_x, guess_u, **options)
            identical = fusion.evaluate_gp_horizon(gp, guess_x.copy(), guess_u.copy(), **options)
            proof = {"job_id": job["job_id"], "max_abs_diff": float(np.max(np.abs(first - identical))),
                     "gp_residual_scale": scale, "eso_horizon_decay": decay}
    require(proof is not None and proof["max_abs_diff"] == 0.0
            and max(raw_err + norm_err) <= TOL, f"Same-basis replay failed in {run}")
    return {
        "samples": len(candidates), "max_abs_replay_error": max(raw_err),
        "max_norm_replay_error": max(norm_err), "identical_trajectory": proof,
        "wall_seconds": monotonic() - start,
    }


def collect_evidence(run, case, raw):
    require(raw["passed"], raw.get("error", f"Runner/checker/clone status: {raw['returncodes']}"))
    record = audit.read_json(run / "run.json")
    check = audit.read_json(run / "check.json")
    require(audit.check_passed(record, check), f"Checker rejected {run}")
    metrics = audit.read_json(run / "metrics.json")
    geometry = metrics["geometric_tracking"]
    tracking = {key: geometry[key] for key in (PEAK, *DURATIONS)}
    require(all(math.isfinite(value) and value >= 0 for value in tracking.values()),
            f"Nonfinite tracking geometry in {run}")
    jobs, candidates, telemetry = verify_native_telemetry(run, case, raw)
    replay = replay_residuals(run, jobs, candidates) if replay_required(case) else None
    return {
        **tracking, **telemetry, "requested_decisions": case.decisions,
        "checker_verdict": check["verdict"], "same_basis_replay": replay,
        "identical_trajectory": replay["identical_trajectory"] if replay else None,
    }


def seal_attempt(case, run, raw, signature, source_sha):
    raw_path = run / "audit_result.json"
    audit.verify_receipt(raw_path, case, signature, source_sha)
    row = {**raw, "case": list(case_key(case)), "passed": False,
           "audit_receipt_sha256": audit.sha256_file(raw_path), "retryable_launch": False}
    try:
        row.update(collect_evidence(run, case, raw))
        row["passed"] = True
        if row["same_basis_replay"]:
            row["worker_params_sha256"] = audit.sha256_file(run / "worker.params.yaml")
    except (KeyError, OSError, ValueError) as exc:
        row["passed"] = False
        row["error"] = f"{type(exc).__name__}: {exc}"
        record = audit.read_json(run / "run.json") if (run / "run.json").is_file() else {}
        row["retryable_launch"] = (
            raw["returncodes"].get("runner") != 0
            and record.get("failure") in {"startup_gate:plant", "startup_gate:worker", "startup_gate:regulator"}
        )
    audit.write_json(run / RECEIPT, row)
    return row


def verify_sealed(path, case, signature, source_sha):
    row = audit.read_json(path)
    run = path.parent
    raw_path = run / "audit_result.json"
    require(audit.sha256_file(raw_path) == row["audit_receipt_sha256"], f"Unsealed audit receipt: {raw_path}")
    raw = audit.verify_receipt(raw_path, case, signature, source_sha)
    require(row["case"] == list(case_key(case))
            and all(row[key] == value for key, value in raw.items() if key not in {"case", "passed", "error"}),
            f"Audit receipt disagrees with the post-audit receipt: {path}")
    if row["passed"]:
        require(raw["passed"] and all(row[k] == 0 for k in audit.DEADLINES), f"Unsubstantiated pass: {path}")
        clone = audit.read_json(run / "fusion_clone_verification.json")
        require(verify_clone(clone, run, case, raw["candidate_count"]) == row["clone_max_abs_diff"],
                f"Clone receipt disagrees: {path}")
        replay = row["same_basis_replay"]
        require(bool(replay) == replay_required(case), f"Wrong replay coverage: {path}")
        if replay:
            require(replay["samples"] == raw["candidate_count"]
                    and replay["max_abs_replay_error"] <= TOL and replay["max_norm_replay_error"] <= TOL
                    and replay["identical_trajectory"] == row["identical_trajectory"]
                    and row["identical_trajectory"]["max_abs_diff"] == 0.0
                    and audit.sha256_file(run / "worker.params.yaml") == row["worker_params_sha256"],
                    f"Invalid replay proof: {path}")
    return row


def read_index(handle, signature):
    handle.seek(0)
    index = {}
    while line := handle.readline():
        if not line.endswith(b"\n"):
            handle.seek(-len(line), os.SEEK_CUR)
            handle.truncate()
            break
        item = json.loads(line)
        path = OUT / item["receipt"]
        require(path.resolve().is_relative_to(OUT / "live") and path.name == RECEIPT
                and item["signature"] == signature and path not in index
                and audit.sha256_file(path) == item["sha256"], f"Invalid progress entry: {path}")
        index[path] = item
    return index


def run_batch(cases, handle, progress_name, lanes, domains, sources, config):
    trust, policies, hashes, signature, source_sha = config
    root = OUT / "live"
    index = read_index(handle, signature)
    known, selected, attempts, pending = set(), {}, [], []

    def record(row):
        path = Path(row["run_dir"]) / RECEIPT
        known.add(path)
        if path not in index:
            audit._append_progress(handle, {
                "signature": signature, "receipt": str(path.relative_to(OUT)),
                "sha256": audit.sha256_file(path),
            })
        attempts.append({key: row[key] for key in (
            "case", "run_dir", "ros_domain_id", "returncodes", "passed", "retryable_launch", "error",
        ) if key in row})

    for case in cases:
        key = case_key(case)
        completed = []
        for attempt in sorted(case.directory(root).glob("attempt-*")):
            run = attempt / "run"
            path = run / RECEIPT
            if not path.is_file() and (run / "audit_result.json").is_file():
                seal_attempt(case, run, audit.read_json(run / "audit_result.json"), signature, source_sha)
            if path.is_file():
                row = verify_sealed(path, case, signature, source_sha)
                record(row)
                completed.append(row)
            else:
                attempts.append({"case": list(key), "run_dir": str(run), "incomplete": True})
        if completed:
            selected[key] = next((row for row in completed if row["passed"]),
                                 next((row for row in completed if not row["retryable_launch"]), completed[-1]))
        if not completed or (all(row["retryable_launch"] for row in completed) and len(completed) < MAX_ATTEMPTS):
            pending.append((case, len(completed)))
    require(index.keys() <= known, f"Unexpected receipts in {progress_name}")
    print(f"{progress_name}: {sum(row['passed'] for row in selected.values())} reused, "
          f"{len(pending)} pending", flush=True)

    def launch(case, domain, attempts_used):
        rows = []
        for _ in range(attempts_used, MAX_ATTEMPTS):
            raw = audit.run_case(case, root, domain, sources, trust, policies, hashes, signature)
            row = seal_attempt(case, Path(raw["run_dir"]), raw, signature, source_sha)
            rows.append(row)
            if not row["retryable_launch"]:
                break
            print(f"Transient startup gate on domain {domain} for {case_key(case)}", flush=True)
        return rows

    futures = {
        lanes[i % len(lanes)].submit(launch, case, domains[i % len(lanes)], used): case
        for i, (case, used) in enumerate(pending)
    }
    for count, future in enumerate(as_completed(futures), 1):
        case = futures[future]
        for row in future.result():
            record(row)
        selected[case_key(case)] = row
        outcome = f"PASS ({row['cross_track_rmse_m'] * 1000:.2f} mm)" if row["passed"] else row["error"]
        replay = row.get("same_basis_replay")
        replay_time = f", replay {replay['wall_seconds']:.2f} s" if replay else ""
        print(f"{count}/{len(futures)} {' / '.join(case_key(case))} {outcome}{replay_time}", flush=True)
    return [selected[case_key(case)] for case in cases], attempts


def aggregate(rows, planned):
    result = audit.aggregate(rows, planned)
    passed = [row for row in rows if row["passed"]]
    result["clone_max_abs_diff"]["path_tangent"] = max(
        (row["clone_max_abs_diff"]["path_tangent"] for row in passed), default=None,
    )
    result["timed_ticks"] = result["solver_backend_ms"]["count"]
    result["native_single_solve_ticks"] = sum(row["native_solve_entries_this_job"]["count"] for row in passed)
    result["peak_cte_m"] = audit._percentiles([row[PEAK] for row in passed])
    result["same_basis_rti"] = {
        key: audit._percentiles([value for row in passed for value in row["rti_residual_samples"][key]])
        for key in RESIDUALS
    }
    result["replay_runs"] = sum(row["same_basis_replay"] is not None for row in passed)
    result["replay_ticks"] = sum(row["same_basis_replay"]["samples"] for row in passed if row["same_basis_replay"])
    result["cte_exceedance"] = {
        key: {**audit._percentiles([row[key] for row in passed]),
              "total_s": sum(row[key] for row in passed),
              "runs_gt_zero": sum(row[key] > 0 for row in passed)}
        for key in DURATIONS
    }
    return result


def summarize(heldout, hairpin, attempts, provenance):
    scopes = {}
    for profile in (*audit.PLANT_PROFILES, "pooled"):
        rows = [row for row in heldout if profile == "pooled" or row["case"][1] == profile]
        audit_rows = [{**row, "case": [*row["case"][:2], AUDIT_LABELS[row["case"][2]]]} for row in rows]
        paired = audit.paired_comparisons(audit_rows, pooled=profile == "pooled")
        scopes[profile] = {
            "arms": {label: aggregate([row for row in rows if row["case"][2] == label],
                                      36 if profile == "pooled" else 12) for label in LABELS.values()},
            "paired": {"_vs_".join(LABELS[arm] for arm in name.split("_vs_")): result
                       for name, result in paired.items()},
        }
    return {
        "schema": "scheme-a-stage1b-ros2-jazzy-sil-v1",
        "passed": len(heldout) == 144 and len(hairpin) == 4 and all(row["passed"] for row in heldout + hairpin),
        "heldout_144": {
            "scopes": scopes, "total": aggregate(heldout, 144),
            "core_108_total": aggregate([r for r in heldout if r["case"][2] != LABELS[audit.D12]], 108),
            "runs": heldout,
        },
        "unseen_hairpin_4": {"total": aggregate(hairpin, 4), "runs": hairpin},
        "total": aggregate(heldout + hairpin, 148),
        "attempts": sorted(attempts, key=lambda row: (row["case"], row["run_dir"])),
        "provenance": provenance,
    }


def render_markdown(doc):
    def fmt(value, scale=1):
        return "—" if value is None else f"{value * scale:.6g}"

    def series(values, fields, scale=1):
        return " / ".join(fmt(values.get(field), scale) for field in fields)

    held = doc["heldout_144"]
    hairpin = doc["unseen_hairpin_4"]
    total = doc["total"]
    radius = doc["provenance"]["hairpin"]["minimum_radius_m"]
    lines = [
        "# Stage 1b live ROS 2 Jazzy SIL verification", "",
        f"**{'PASS' if doc['passed'] else 'FAIL'}** · {held['total']['all_passed']}/144 held-out, "
        f"{hairpin['total']['all_passed']}/4 unseen hairpin, {total['all_passed']}/148 total.", "",
        f"The core subset passed {held['core_108_total']['all_passed']}/108. The live matrix used "
        f"{total['timed_ticks']:,} timed native solves and {len(doc['attempts'])} recorded attempts.", "",
        f"The hairpin used 260 decisions over 52 s with a minimum reference radius of {radius:.8f} m. "
        "Each held-out run used 150 decisions over 30 s. Tracking RMSE by arm is the mean of run-level "
        "geometric CTE RMSE. Peak percentiles use each run’s maximum geometric CTE.", "",
        "## Held-out tracking", "",
        "| Profile | Arm | PASS | CTE RMSE (mm) | Peak P95 / P99 / max (mm) | Total >0.30 m (s) |",
        "|---|---|---:|---:|---:|---:|",
    ]
    for scope, group in held["scopes"].items():
        for arm, row in group["arms"].items():
            lines.append(f"| {scope} | {arm} | {row['all_passed']}/{row['planned']} | "
                         f"{fmt(row['cross_track_rmse_m'], 1000)} | "
                         f"{series(row['peak_cte_m'], ('p95', 'p99', 'max'), 1000)} | "
                         f"{fmt(row['cte_exceedance']['cte_exceed_s_030']['total_s'])} |")
    lines += [
        "", "## Held-out paired CTE RMSE", "",
        "Differences are target minus comparator. Bootstrap CIs use 10,000 paired draws. The episode "
        "analysis averages the three profile values within each episode before testing or resampling. "
        "Holm correction covers the five planned contrasts per analysis and metric.", "",
        "| Comparison | 36-pair Δ mm [95% CI] | Holm p | 12-cluster Δ mm [95% CI] | Holm p |",
        "|---|---:|---:|---:|---:|",
    ]
    for name, values in held["scopes"]["pooled"]["paired"].items():
        stats = values["cross_track_rmse_m"]
        cells = []
        for item in (stats, stats["episode_cluster"]):
            diff, low, high = [fmt(item.get(key), 1000) for key in
                               ("mean_diff", "bootstrap_ci95_low", "bootstrap_ci95_high")]
            cells += [f"{diff} [{low}, {high}]", fmt(item.get("wilcoxon_p_holm"))]
        lines.append(f"| {name.replace('_vs_', ' vs ')} | " + " | ".join(cells) + " |")

    lines += [
        "", "## Unseen hairpin", "",
        "| Arm | PASS | CTE RMSE / peak (mm) | >0.30 m (s) | Progress (m) | Speed-normalized energy/m | TV/step (N) | Replay error raw / normalized | Identical trajectory max Δ |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in hairpin["runs"]:
        replay = row.get("same_basis_replay") or {}
        link = Path(row["run_dir"]).relative_to(OUT).as_posix()
        lines.append(f"| [{row['case'][2]}]({link}) | {'PASS' if row['passed'] else 'FAIL'} | "
                     f"{series(row, ('cross_track_rmse_m', PEAK), 1000)} | {fmt(row.get('cte_exceed_s_030'))} | "
                     f"{fmt(row.get('along_track_progress_m'))} | {fmt(row.get(audit.NORM_ENERGY_KEY))} | "
                     f"{fmt(row.get('tv_per_step'))} | "
                     f"{series(replay, ('max_abs_replay_error', 'max_norm_replay_error'))} | "
                     f"{fmt((row.get('identical_trajectory') or {}).get('max_abs_diff'))} |")

    lines += [
        "", "## Latency and deadlines", "",
        "| Scope | Timed ticks | Timing channel | Mean / P50 / P95 / P99 / max (ms) |",
        "|---|---:|---|---:|",
    ]
    for label, row in (("Held-out", held["total"]), ("Hairpin", hairpin["total"]), ("All", total)):
        for channel in audit.LATENCIES:
            lines.append(f"| {label} | {row['timed_ticks']} | {channel} | {series(row[channel], PERCENTILES)} |")
    lines += [
        "", "Deadline counts for >150 ms, >200 ms, submit rejections and worker original deadlines "
        f"were {', '.join(str(total[key]) for key in audit.DEADLINES)}.", "",
        "## Clone and same-basis RTI telemetry", "",
        "| Scope | Reference / tangent / residual / solve (N) / action worst Δ | Raw residual P95 / max | Normalized residual P95 / max | Full replay runs / ticks |",
        "|---|---:|---:|---:|---:|",
    ]
    clone_fields = ("reference_gate", "path_tangent", "residual_gate", "solve_gate_n", "horizon_action")
    for label, row in (("Held-out", held["total"]), ("Hairpin", hairpin["total"]), ("All", total)):
        raw, norm = [series(row["same_basis_rti"][key], ("p95", "max")) for key in RESIDUALS]
        lines.append(f"| {label} | {series(row['clone_max_abs_diff'], clone_fields)} | {raw} | {norm} | "
                     f"{row['replay_runs']} / {row['replay_ticks']} |")
    lines += ["", "Replay covers all hairpin runs and both preselected held-out episodes across every arm and plant. "
              "The JSON includes exact case receipts, all latency and residual distributions, all paired metrics, "
              "and the SHA-256 provenance. This is a controlled simulation.", ""]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parallel", type=int, choices=range(1, 5), default=4)
    args = parser.parse_args()
    locked = verify_locked_inputs()
    contract, safety = verify_setup(locked)
    domains = audit.DOMAINS[:args.parallel]
    OUT.mkdir(exist_ok=True)
    with ExitStack() as stack:
        lock = stack.enter_context((OUT / "matrix.lock").open("a"))
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        for domain in domains:
            lock = stack.enter_context(Path(f"/tmp/wp-d3-ros2-domain-{domain}.lock").open("a"))
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        handles = [stack.enter_context((OUT / name).open("a+b")) for name in PROGRESS]

        policies, plants, scenario, geometry = prepare_inputs(contract)
        heldout, hairpin = matrix(plants, scenario)
        trust = audit._c02_trust_dict()
        manifest = source_manifest(heldout + hairpin, trust, policies)
        sources = OUT / "source_hashes.json"
        if not sources.exists():
            audit.write_json(sources, manifest)
        require(audit.read_json(sources) == manifest, f"Source manifest changed: {sources}")
        hashes = {item["path"]: item["sha256"] for item in manifest["artifacts"]}
        source_sha = audit.sha256_file(sources)
        provenance = {
            **locked, "safety": safety, "source_hashes": audit._artifact(sources),
            "policies": {LABELS[arm]: audit._artifact(path) for arm, path in policies.items()},
            "baseline_policy_options": {arm: audit.arm_fusion_options(arm, trust) for arm in (audit.GP_DOB, audit.C02)},
            "plant_profiles": {name: audit._artifact(path) for name, path in plants.items()},
            "hairpin": {**geometry, "files": {key: audit._artifact(path) for key, path in
                        zip(("path", "profile", "plant"), (*scenario, plants["nominal"]), strict=True)}},
            "replay_heldout_episodes": list(REPLAY_EPISODES), "yaw_rate_consistency": YAW,
            "bootstrap_draws": audit.BOOTSTRAP_SAMPLES, "bootstrap_seed": audit.BOOTSTRAP_SEED,
            "ros_distro": "jazzy", "ros_domains": list(domains),
        }
        signature = audit._signature({"schema": 1, "source_sha256": source_sha, "yaw": YAW,
                                      "replay_episodes": REPLAY_EPISODES,
                                      "cases": [(case_key(case), case.decisions) for case in heldout + hairpin]})
        provenance["signature"] = signature
        lanes = [stack.enter_context(ThreadPoolExecutor(max_workers=1)) for _ in domains]
        config = trust, policies, hashes, signature, source_sha
        hairpin_rows, hairpin_attempts = run_batch(hairpin, handles[1], PROGRESS[1], lanes, domains, sources, config)
        heldout_rows, heldout_attempts = run_batch(heldout, handles[0], PROGRESS[0], lanes, domains, sources, config)
        require(source_manifest(heldout + hairpin, trust, policies) == manifest
                and audit.sha256_file(sources) == source_sha
                and verify_locked_inputs() == locked, "Inputs changed during the matrix")
        doc = summarize(heldout_rows, hairpin_rows, heldout_attempts + hairpin_attempts, provenance)
        audit.write_json(OUT / "ros2_post_audit_summary.json", doc)
        markdown = OUT / "ros2_post_audit_summary.md"
        pending = markdown.with_suffix(".md.tmp")
        pending.write_text(render_markdown(doc), encoding="utf-8")
        pending.replace(markdown)
        print(f"{doc['total']['all_passed']}/148 PASS, {doc['total']['timed_ticks']} timed ticks", flush=True)
        return 0 if doc["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
