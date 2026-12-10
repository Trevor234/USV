#!/usr/bin/env python3
"""Run WP-D3's 144-case cross-mismatch audit on the live Scheme A ROS 2 Jazzy stack."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from dataclasses import asdict, dataclass
import fcntl
from itertools import product
import json
import math
import os
from pathlib import Path
from statistics import mean
import subprocess
import sys
import tempfile
from typing import Any

import numpy as np

from calibrate_phase_b import E2_V2, NORM_ENERGY_KEY, hydro_params, speed_normalized_energy_per_meter
from calibrate_phase_c_v8 import _append_progress, _signature
from closed_loop_metrics import (
    DEFAULT_PLAN,
    _percentiles,
    evaluate_closed_loop_run,
    load_jsonl,
    sha256_file,
)
from eval_horizon_ppo_v9_benchmark import (
    EXPECTED_E2_V2_SHA256,
    EXPECTED_GP_SHA256,
    EXPECTED_S42_BEST_CTE_SHA256,
    OPTION_B_ARMS,
    WORKDIR_D,
    heldout_base_episodes,
    holm_adjust,
)
from eval_robustness_ablation import (
    BOOTSTRAP_SAMPLES,
    BOOTSTRAP_SEED,
    CALIBRATED_WF_ESO,
    DEFAULT_LIB_PATH,
    GP_POOLED,
    NEGATIVE_PLANT_SCALES,
    PLANT_PROFILES,
    SPLIT_MANIFEST,
    _artifact,
    paired_wilcoxon_and_bootstrap,
)
from horizon_ppo_v9 import C02_TRUST_CONFIG
from run_ros2_gate3_audit import read_json, read_progress

LEARNING = Path(__file__).resolve().parent
ROOT = LEARNING.parents[2]
INSTALL = ROOT / "install/scheme_a"
NODES = INSTALL / "usv_research_safety_cpp/lib/usv_research_safety_cpp"
RUNNER = ROOT / "research/scheme_a/src/usv_research_safety_cpp/scripts/run_scheme_a_closed_loop.py"
CHECKER = ROOT / "research/scheme_a/src/usv_research_safety_cpp/scripts/check_scheme_a_closed_loop.py"
CLONE = LEARNING / "verify_fusion_clone.py"
OUT_DEFAULT = WORKDIR_D / "d3_ros2"
V9_PRIMARY_POLICY = WORKDIR_D / "rl_models/v9r5_horizon_s42/best_cte/horizon_policy.json"
OPTION_B_ROS2_SUMMARY = (
    Path("/home/trevor/MPC/03_方案A_研发全周期产物库/08_后续研发与新批次产物")
    / "scheme_A_oe_paper_v8_adaptive_gp_nmpc_work/audit/ros2_108_summary.json"
)

DOMAINS = (210, 211, 212, 213)
SCENARIO = "model_switch"
DECISIONS = 150
MIN_CHECKED = 120
MIN_COVERAGE = 0.90
HORIZON_ACTION_GATE = 1e-12
HORIZON_ACTION_ZERO_GUARD = 1e-15
CLONE_GATES = ("reference_gate", "residual_gate", "solve_gate")

GP_DOB = "gp_dob_nmpc"
C02 = "adaptive_gp_dob_nmpc"
D12 = "d12_analytic"
V9 = "v9_s42_best_cte"
ARMS = (GP_DOB, C02, D12, V9)
CORE_108_ARMS = (GP_DOB, C02, V9)
HORIZON_ARMS = (D12, V9)

LATENCIES = (
    "solver_backend_ms",
    "horizon_policy_ms",
    "solver_plus_policy_ms",
    "prepare_to_submit_ms",
    "freeze_to_publish_e2e_ms",
)
DEADLINES = (
    "deadline_150ms_misses",
    "deadline_200ms_misses",
    "job_deadline_rejections",
    "worker_original_deadline_misses",
)
METRICS = (
    "cross_track_rmse_m",
    "active_cross_track_rmse_m",
    "energy_per_meter",
    NORM_ENERGY_KEY,
    "tv_per_step",
    "along_track_progress_m",
    "signed_surge_error_mps",
)
BETA_STATS = ("mean", "p10", "p90", "final", "last_25_mean")
COMPARISONS = (
    (V9, GP_DOB),
    (V9, C02),
    (V9, D12),
    (D12, C02),
    (C02, GP_DOB),
)
EVIDENCE = (
    "run.json",
    "check.json",
    "fusion_clone_verification.json",
    "metrics.json",
    "contract.json",
    "plan.json",
    "source_hashes.json",
    "scenario_path.txt",
    "scenario_profile.txt",
    "regulator.source.jsonl",
    "worker.source.jsonl",
    "plant.source.jsonl",
)


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        tmp_path = Path(tmp.name)
        try:
            json.dump(data, tmp, ensure_ascii=False, indent=2, allow_nan=False)
            tmp.write("\n")
            tmp.close()
            tmp_path.replace(path)
        finally:
            tmp_path.unlink(missing_ok=True)


def _c02_trust_dict() -> dict[str, Any]:
    return {k: v for k, v in asdict(C02_TRUST_CONFIG).items() if k != "enabled"}


def build_d12_analytic_zero_residual_snapshot(src_policy: Path, out_policy: Path) -> Path:
    """Create a SHA-256-pinned zero-weight HorizonPolicySnapshot executing exact D12 analytic base."""
    src_doc = read_json(src_policy)
    src_sha = sha256_file(src_policy)
    obs_dim = int(src_doc["obs_dim"])
    act_dim = int(src_doc["action_dim"])
    payload = {
        "schema_version": src_doc["schema_version"],
        "obs_contract_version": src_doc["obs_contract_version"],
        "obs_dim": obs_dim,
        "action_dim": act_dim,
        "clip_obs": src_doc["clip_obs"],
        "epsilon": src_doc["epsilon"],
        "obs_mean": src_doc["obs_mean"],
        "obs_var": src_doc["obs_var"],
        "se2_mask": src_doc["se2_mask"],
        "z2_perm_mat": src_doc["z2_perm_mat"],
        "action_parity": src_doc["action_parity"],
        "activation": src_doc["activation"],
        "action_mapping": src_doc["action_mapping"],
        "actor_layers": [
            {
                "weight": [[0.0] * obs_dim for _ in range(act_dim)],
                "bias": [0.0] * act_dim,
            }
        ],
        "extra_meta": {
            "variant": "d12_analytic_zero_residual",
            "derived_from": str(src_policy.resolve()),
            "derived_from_sha256": src_sha,
        },
    }
    if out_policy.is_file():
        try:
            if read_json(out_policy) == payload:
                return out_policy
        except (OSError, ValueError):
            pass
    write_json(out_policy, payload)
    return out_policy


@dataclass(frozen=True)
class Case:
    episode: dict
    profile: str
    arm: str
    plant: Path
    scenario_files: tuple[Path, Path] | None = None
    decisions: int = DECISIONS
    yaw_rate_mode: str | None = None

    @property
    def key(self) -> tuple[str, str, str]:
        return self.episode["episode_name"], self.profile, self.arm

    def directory(self, root: Path) -> Path:
        episode, profile, arm = self.key
        return root / profile / arm / episode


def build_cases(episodes: list[dict], plants: dict[str, Path], arms: tuple[str, ...] = ARMS) -> list[Case]:
    return [
        Case(ep, profile, arm, Path(ep["plant_model_file"]) if profile == "manifest" else plants[profile])
        for ep, profile, arm in product(episodes, PLANT_PROFILES, arms)
    ]


def prepare_plants(directory: Path, nominal: dict) -> dict[str, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    negative = {**nominal, **{key: nominal[key] * scale for key, scale in NEGATIVE_PLANT_SCALES.items()}}
    paths = {}
    for profile, hydro in (("nominal", nominal), ("negative_combination", negative)):
        path = directory / f"{profile}.json"
        payload = {"profile": profile, "plant_actual": hydro}
        if not path.exists():
            write_json(path, payload)
        if read_json(path) != payload:
            raise ValueError(f"Plant profile differs from Energy v2 and frozen scales: {path}")
        paths[profile] = path
    return paths


def arm_fusion_options(arm: str, trust: dict[str, Any]) -> dict[str, Any]:
    if arm not in ARMS:
        raise ValueError(f"Unknown WP-D3 arm: {arm}")
    opts: dict[str, Any] = {
        "dob_enabled": True,
        "dob_pole_force": float(CALIBRATED_WF_ESO["dob_pole_force"]),
        "dob_pole_moment": float(CALIBRATED_WF_ESO["dob_pole_moment"]),
        "gp_symmetrize_z2": True,
        "gp_smooth_ood": True,
    }
    if arm != GP_DOB:
        opts["gp_trust_enabled"] = True
        opts.update({f"gp_trust_{key}": value for key, value in trust.items()})
    return opts


def source_manifest(cases: list[Case], trust: dict[str, Any], policies: dict[str, Path]) -> dict[str, Any]:
    paths = {
        Path(__file__).resolve(),
        RUNNER,
        CHECKER,
        CLONE,
        DEFAULT_PLAN,
        E2_V2,
        SPLIT_MANIFEST,
        GP_POOLED,
        Path(DEFAULT_LIB_PATH),
        INSTALL / "setup.bash",
        *policies.values(),
        *(case.plant for case in cases),
        *(path for case in cases for path in (case.scenario_files or ())),
        *(NODES / f"p1_{name}" for name in ("x86_plant", "solver_worker", "regulator", "contract_validate")),
        *(LEARNING / name for name in (
            "calibrate_phase_b.py",
            "calibrate_phase_c_v8.py",
            "closed_loop_metrics.py",
            "dataset_builder.py",
            "diagnose_gp_regression.py",
            "eval_horizon_ppo_v9_benchmark.py",
            "eval_robustness_ablation.py",
            "eval_r2_calib.py",
            "fusion_controller.py",
            "fusion_solver.py",
            "gp_model.py",
            "horizon_ppo_v9.py",
            "maneuver_reference.py",
            "ppo_proposal_node.py",
            "probe_horizon_leverage_d0.py",
            "run_ros2_gate3_audit.py",
        )),
    }
    return {
        "schema": "scheme-a-wp-d3-ros2-source-hashes-v1",
        "source_root": str(ROOT),
        "gp_trust_gate_config": trust,
        "policies": {arm: str(path.resolve()) for arm, path in sorted(policies.items())},
        "artifacts": [_artifact(path) for path in sorted(paths)],
    }


def command_lines(
    case: Case,
    run: Path,
    domain: int,
    sources: Path,
    trust: dict[str, Any],
    policies: dict[str, Path],
    hashes: dict[str, str],
) -> dict[str, list[str]]:
    ep = case.episode
    plan_sha = hashes[str(DEFAULT_PLAN)]
    gp_sha = hashes[str(GP_POOLED)]
    runner = [
        "bash",
        "-c",
        'set +u && source "$1" && shift && test "$ROS_DISTRO" = jazzy && exec "$@"',
        "jazzy",
        str(INSTALL / "setup.bash"),
        "/usr/bin/python3",
        str(RUNNER),
        "--scenario",
        SCENARIO,
        "--out",
        str(run),
        "--install-root",
        str(NODES),
        "--contract",
        str(E2_V2),
        "--contract-hash",
        EXPECTED_E2_V2_SHA256,
        "--plan",
        str(DEFAULT_PLAN),
        "--plan-sha256",
        plan_sha,
        "--source-hashes",
        str(sources),
        "--stop-after-decisions",
        str(case.decisions),
        "--align-tick-phase",
        "--ros-domain-id",
        str(domain),
        "--plant-model-file",
        str(case.plant),
        "--dataset-source",
        ep["dataset_source"],
        "--gp-snapshot",
        str(GP_POOLED),
        "--gp-snapshot-sha256",
        gp_sha,
    ]
    if case.scenario_files:
        path, profile = case.scenario_files
        runner += ["--scenario-path-file", str(path), "--scenario-profile-file", str(profile)]
    else:
        runner += ["--maneuver", ep["maneuver"], "--maneuver-seed", str(ep["seed"])]
        if ep["cruise_speed"] is not None:
            runner += ["--cruise-speed", str(ep["cruise_speed"])]
    if case.yaw_rate_mode:
        runner += ["--horizon-yaw-rate-consistency-mode", case.yaw_rate_mode]
    for key, value in arm_fusion_options(case.arm, trust).items():
        flag = "--" + key.replace("_", "-")
        if value is True:
            runner.append(flag)
        elif value is not False:
            runner += [flag, str(value)]

    clone = [
        sys.executable,
        str(CLONE),
        "--run",
        str(run),
        "--lib",
        str(DEFAULT_LIB_PATH),
        "--gp-snapshot",
        str(GP_POOLED),
    ]
    if case.arm in HORIZON_ARMS:
        pol_path = policies[case.arm]
        pol_sha = hashes[str(pol_path)]
        runner += [
            "--horizon-ppo-enabled",
            "--horizon-policy-file",
            str(pol_path),
            "--horizon-policy-sha256",
            pol_sha,
        ]
        clone += ["--horizon-policy", str(pol_path)]

    return {
        "runner": runner,
        "checker": [
            "/usr/bin/python3",
            str(CHECKER),
            "--run",
            str(run),
            "--plan",
            str(DEFAULT_PLAN),
            "--contract",
            str(E2_V2),
            "--source-hashes",
            str(sources),
        ],
        "clone": clone,
    }


def check_passed(record: dict, check: dict) -> bool:
    return (
        record.get("failure") is None
        and check.get("run_id") == record.get("run_id")
        and check.get("verdict") == "PASS"
        and len(check.get("checks") or []) == 11
        and all(row.get("ok") is True for row in check["checks"])
    )


def clone_passed(clone: dict, run: Path, *, is_horizon: bool) -> bool:
    base_ok = (
        clone.get("run") == str(run)
        and clone.get("passed") is True
        and all(clone.get(gate, {}).get("passed") is True for gate in CLONE_GATES)
        and clone["reference_gate"]["samples"] == clone["candidates"] == clone["solve_gate"]["samples"]
        and clone["residual_gate"]["checked"] >= MIN_CHECKED
        and clone["residual_gate"]["coverage"] >= MIN_COVERAGE
    )
    if not base_ok:
        return False
    if is_horizon:
        ref_gate = clone["reference_gate"]
        return (
            ref_gate.get("horizon_action_samples") == clone["candidates"]
            and ref_gate.get("horizon_action_max_abs_diff", math.inf) <= HORIZON_ACTION_GATE
        )
    return True


def beta_summary(jobs: list[dict], adaptive: bool) -> dict[str, Any]:
    values = [job["gp_trust_beta"] for job in jobs if "gp_trust_beta" in job]
    if not adaptive:
        if values:
            raise ValueError("Unexpected gp_trust_beta telemetry on non-trust arm")
        return {"samples": 0, **dict.fromkeys(BETA_STATS)}
    if (
        len(values) != len(jobs)
        or len(values) < MIN_CHECKED
        or any(not 0.0 <= float(value) <= 1.0 for value in values)
    ):
        raise ValueError("GP trust telemetry differs from the requested arm")
    p10, p90 = np.percentile(values, (10, 90))
    return {
        "samples": len(values),
        "mean": mean(values),
        "p10": float(p10),
        "p90": float(p90),
        "final": float(values[-1]),
        "last_25_mean": mean(values[-25:]),
    }


def horizon_action_summary(jobs: list[dict], arm: str, policy_sha: str | None) -> dict[str, Any]:
    if arm not in HORIZON_ARMS:
        if any("horizon_ppo_enabled" in job for job in jobs):
            raise ValueError("Unexpected horizon telemetry on non-horizon arm")
        return {
            "samples": 0, "delta_psi_abs_mean": None, "delta_n_abs_mean": None,
            "delta_r_abs_mean": None, "delta_lead_mean": None,
            "prog_idx_max": None, "prog_idx_final": None,
        }
    if not jobs or any(job.get("horizon_ppo_enabled") is not True for job in jobs):
        raise ValueError(f"Expected horizon_ppo_enabled=True on every job of arm {arm}")
    if any(job.get("horizon_policy_sha256") != policy_sha for job in jobs):
        raise ValueError(f"horizon_policy_sha256 mismatch in arm {arm}")
    if any(job.get("horizon_policy_mode") != "d12_residual_4d" for job in jobs):
        raise ValueError(f"Unexpected horizon_policy_mode in arm {arm}")
    prog_idxs = [int(job["horizon_prog_idx"]) for job in jobs]
    if any(b < a for a, b in zip(prog_idxs, prog_idxs[1:])):
        raise ValueError(f"Non-monotonic horizon_prog_idx in arm {arm}")
    if prog_idxs[-1] <= 20:
        raise ValueError(f"Stalled horizon_prog_idx ({prog_idxs[-1]}) in arm {arm}")
    raws = [np.asarray(job["horizon_raw_action"], dtype=np.float64) for job in jobs]
    if any(arr.shape != (4,) or not np.all(np.isfinite(arr)) for arr in raws):
        raise ValueError(f"Invalid horizon_raw_action in arm {arm}")
    if arm == D12:
        max_raw = max(float(np.max(np.abs(arr))) for arr in raws)
        if max_raw > HORIZON_ACTION_ZERO_GUARD:
            raise ValueError(f"d12_analytic emitted nonzero raw action: {max_raw}")
    acts = [job["horizon_action"] for job in jobs]
    return {
        "samples": len(acts),
        "delta_psi_abs_mean": mean(abs(float(a["delta_psi_rad"])) for a in acts),
        "delta_n_abs_mean": mean(abs(float(a["delta_n_m"])) for a in acts),
        "delta_r_abs_mean": mean(abs(float(a["delta_r_radps"])) for a in acts),
        "delta_lead_mean": mean(float(a["delta_lead_s"]) for a in acts),
        "prog_idx_max": max(prog_idxs),
        "prog_idx_final": prog_idxs[-1],
    }


def verify_snapshot_jobs(jobs: list[dict], snapshot: dict) -> list[str]:
    identities = {(job["gp_snapshot_id"], job["gp_snapshot_sha256"]) for job in jobs}
    if identities != {(snapshot["snapshot_id"][:64], snapshot["snapshot_sha256"])}:
        raise ValueError(f"Unexpected pooled GP job identity: {identities}")
    return sorted({snap_id for snap_id, _ in identities})


def collect_metrics(
    run: Path,
    case: Case,
    sources: Path,
    trust: dict[str, Any],
    policies: dict[str, Path],
    artifact_hashes: dict[str, str],
) -> dict[str, Any]:
    record = read_json(run / "run.json")
    ep = case.episode
    expected_horizon = (
        {"enabled": True, "file": str(policies[case.arm].resolve()), "sha256": artifact_hashes[str(policies[case.arm])]}
        if case.arm in HORIZON_ARMS
        else None
    )
    fusion_options = arm_fusion_options(case.arm, trust)
    if case.yaw_rate_mode:
        fusion_options["horizon_yaw_rate_consistency_mode"] = case.yaw_rate_mode
    if case.scenario_files:
        custom_hashes = {kind: artifact_hashes[str(path)] for kind, path in
                         zip(("path", "profile"), case.scenario_files, strict=True)}
        scenario_matches = record["options"].get("scenario_file_sha256") == custom_hashes and all(
            sha256_file(run / f"scenario_{kind}.txt") == digest for kind, digest in custom_hashes.items()
        )
    else:
        scenario_matches = record["maneuver"] == {
            "name": ep["maneuver"], "seed": ep["seed"], "cruise_speed": ep["cruise_speed"],
        }
    if (
        record["scenario"] != SCENARIO
        or record["align_tick_phase"] is not True
        or record["options"]["stop_after_decisions"] != case.decisions
        or record["dataset_source"] != ep["dataset_source"]
        or record["plant_model_file"] != str(case.plant.resolve())
        or record["options"]["plant_model_file_sha256"] != artifact_hashes[str(case.plant)]
        or not scenario_matches
        or record["fusion_options"] != fusion_options
        or record.get("gp_snapshot") != str(GP_POOLED.resolve())
        or record.get("horizon_policy") != expected_horizon
        or "ppo_proposal" in record
    ):
        raise ValueError("Live runner options differ from the requested case")

    plant = next(row for row in load_jsonl(run / "plant.source.jsonl") if row["type"] == "plant_ready")
    contract = read_json(E2_V2)
    if (
        plant["plant_actual"] != read_json(case.plant)["plant_actual"]
        or plant["controller_nominal"] != contract["hydro"]
    ):
        raise ValueError("Plant startup hydrodynamics differ from the bound profile")

    reg = load_jsonl(run / "regulator.source.jsonl")
    worker = load_jsonl(run / "worker.source.jsonl")
    candidates = [row for row in worker if row["type"] == "candidate" and row["solver_invoked"]]
    decisions = sorted((row for row in reg if row["type"] == "decision"), key=lambda row: row["tick"])
    window = {row["tick"] for row in decisions[:case.decisions]}
    targets = {row["job"]["target_tick"] for row in candidates}
    coverage = len(window & targets) / case.decisions
    if len(window) != case.decisions or coverage < MIN_COVERAGE:
        raise ValueError(f"Insufficient live solver coverage: {len(window & targets)}/{case.decisions}")

    job_rows = [row for row in reg if row["type"] == "job"]
    job_rows_by_id = {int(row["job"]["job_id"]): row for row in job_rows}
    jobs = sorted((row["job"] for row in job_rows), key=lambda job: job["target_tick"])
    snapshot = read_json(GP_POOLED)
    snapshots = verify_snapshot_jobs(jobs + [row["job"] for row in candidates], snapshot)
    if any(job.get("ppo_proposal_used") for job in jobs):
        raise ValueError("A solver job unexpectedly used legacy PPO proposal")

    beta = beta_summary(jobs, adaptive=(case.arm != GP_DOB))
    pol_sha = artifact_hashes[str(policies[case.arm])] if case.arm in HORIZON_ARMS else None
    h_summary = horizon_action_summary(jobs, case.arm, pol_sha)

    solver_ms: list[float] = []
    horizon_ms: list[float] = []
    solver_plus_ms: list[float] = []
    prep_ms: list[float] = []
    e2e_ms: list[float] = []
    for cand in candidates:
        jid = int(cand["job"]["job_id"])
        jrow = job_rows_by_id[jid]
        prep = jrow["prep_timing_ms"]
        if case.arm in HORIZON_ARMS and "horizon_policy_ms" not in prep:
            raise ValueError(f"Missing prep_timing_ms.horizon_policy_ms for job {jid}")
        s_val = float(cand["backend_ms"])
        h_val = float(prep.get("horizon_policy_ms", 0.0))
        p_val = float(prep["prepare_to_submit_ms"])
        e_val = float((cand["publish_start_ns"] - cand["job"]["freeze_ns"]) / 1e6)
        solver_ms.append(s_val)
        horizon_ms.append(h_val)
        solver_plus_ms.append(s_val + h_val)
        prep_ms.append(p_val)
        e2e_ms.append(e_val)
    latency = {
        "solver_backend_ms": solver_ms,
        "horizon_policy_ms": horizon_ms,
        "solver_plus_policy_ms": solver_plus_ms,
        "prepare_to_submit_ms": prep_ms,
        "freeze_to_publish_e2e_ms": e2e_ms,
    }
    if any(not math.isfinite(x) or x < 0.0 for series in latency.values() for x in series):
        raise ValueError("Invalid worker/regulator timing evidence")

    deadlines = dict(zip(DEADLINES, (
        sum(x > 150.0 for x in e2e_ms),
        sum(x > 200.0 for x in e2e_ms),
        sum(
            row["type"] == "job_not_submitted" and row.get("reason") == "deadline_expired_before_submit"
            for row in reg
        ),
        sum(row["publish_start_ns"] > row["original_deadline_ns"] for row in candidates),
    )))

    metrics = evaluate_closed_loop_run(run, source_hashes=sources, reuse_verified_check_json=True)
    geom, active, effort = (
        metrics[key] for key in ("geometric_tracking", "active_geometric_tracking", "control_effort")
    )
    effort[NORM_ENERGY_KEY] = speed_normalized_energy_per_meter(
        effort["energy_per_meter"], geom["signed_surge_error_mps"], **hydro_params(contract),
    )
    closed_loop = {
        "cross_track_rmse_m": geom["cross_track_rmse_m"],
        "active_cross_track_rmse_m": active["cross_track_rmse_m"],
        **{key: effort[key] for key in ("energy_per_meter", NORM_ENERGY_KEY, "tv_per_step")},
        **{key: geom[key] for key in ("along_track_progress_m", "signed_surge_error_mps")},
    }
    if not active["samples"] or not all(map(math.isfinite, closed_loop.values())):
        raise ValueError("Invalid closed-loop tracking or effort evidence")

    telemetry = {
        "decisions_total": len(decisions),
        "candidate_count": len(candidates),
        "candidate_ticks_in_window": len(window & targets),
        "candidate_coverage": coverage,
        "accepted_decisions_in_window": sum(bool(row["candidate_accepted"]) for row in decisions[:case.decisions]),
        "submitted_jobs": len(jobs),
        "worker_record_types": dict(Counter(row["type"] for row in worker)),
        "gp_snapshot_ids": snapshots,
        "plant_actual_hash": plant["plant_actual_hash"],
        "gp_trust_beta": beta,
        "horizon_telemetry": h_summary,
        "latency_samples_ms": latency,
        **deadlines,
        **{key: _percentiles(values) for key, values in latency.items()},
    }
    metrics["latency_ms"].update(deadlines)
    metrics.update(telemetry)
    write_json(run / "metrics.json", metrics)
    return {"success": metrics["success"], **closed_loop, **telemetry}


def run_case(
    case: Case,
    root: Path,
    domain: int,
    sources: Path,
    trust: dict[str, Any],
    policies: dict[str, Path],
    hashes: dict[str, str],
    signature: str,
) -> dict[str, Any]:
    directory = case.directory(root)
    directory.mkdir(parents=True, exist_ok=True)
    attempt = Path(tempfile.mkdtemp(prefix="attempt-", dir=directory))
    run = attempt / "run"
    commands = command_lines(case, run, domain, sources, trust, policies, hashes)
    env = {
        **os.environ,
        "ROS_DOMAIN_ID": str(domain),
        "ROS_LOG_DIR": str(attempt / "ros_logs"),
        "ROS_LOCALHOST_ONLY": "1",
        "ROS_AUTOMATIC_DISCOVERY_RANGE": "LOCALHOST",
        "ROS_STATIC_PEERS": "",
    }
    row: dict[str, Any] = {
        "signature": signature,
        "case": list(case.key),
        "run_dir": str(run),
        "ros_domain_id": domain,
        "plant_model_file": str(case.plant),
        "commands": commands,
        "returncodes": {},
        "checker_passed": False,
        "clone_passed": False,
        "passed": False,
    }
    try:
        for step, command in commands.items():
            with (attempt / f"{step}.log").open("w", encoding="utf-8") as log:
                code = subprocess.run(
                    command, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, check=False,
                ).returncode
            row["returncodes"][step] = code
        record, check, clone = (read_json(run / name) for name in EVIDENCE[:3])
        row["run_id"] = record["run_id"]
        row["checker_passed"] = row["returncodes"]["checker"] == 0 and check_passed(record, check)
        row["clone_passed"] = (
            row["returncodes"]["clone"] == 0
            and clone_passed(clone, run, is_horizon=(case.arm in HORIZON_ARMS))
        )
        row["clone_gates"] = {key: clone[key] for key in CLONE_GATES}
        if row["checker_passed"] and row["clone_passed"] and row["returncodes"]["runner"] == 0:
            row.update(collect_metrics(run, case, sources, trust, policies, hashes))
            row["passed"] = True
    except (KeyError, OSError, StopIteration, ValueError) as exc:
        row["error"] = f"{type(exc).__name__}: {exc}"
    run.mkdir(exist_ok=True)
    row["evidence_sha256"] = {name: sha256_file(run / name) for name in EVIDENCE if (run / name).is_file()}
    write_json(run / "audit_result.json", row)
    return row


def verify_receipt(path: Path, case: Case, signature: str, source_sha: str) -> dict[str, Any]:
    row = read_json(path)
    run = path.parent
    if (
        row["signature"] != signature
        or row["case"] != list(case.key)
        or row["run_dir"] != str(run)
        or row["plant_model_file"] != str(case.plant)
    ):
        raise ValueError(f"Run receipt identity mismatch: {path}")
    evidence = row["evidence_sha256"]
    if set(evidence) - set(EVIDENCE) or any(sha256_file(run / name) != sha for name, sha in evidence.items()):
        raise ValueError(f"Run evidence hash mismatch: {path}")
    if row["passed"]:
        record, check, clone, metrics = (read_json(run / name) for name in EVIDENCE[:4])
        if (
            set(evidence) != set(EVIDENCE)
            or evidence["source_hashes.json"] != source_sha
            or record["binding"]["source_hashes_sha256"] != source_sha
            or row["run_id"] != record["run_id"]
            or any(row["returncodes"].values())
            or not row["checker_passed"]
            or not check_passed(record, check)
            or not row["clone_passed"]
            or not clone_passed(clone, run, is_horizon=(case.arm in HORIZON_ARMS))
            or metrics["candidate_coverage"] != row["candidate_coverage"]
            or row["candidate_coverage"] < MIN_COVERAGE
        ):
            raise ValueError(f"Evidence does not substantiate the pass receipt: {path}")
    return row


def aggregate(rows: list[dict[str, Any]], planned: int) -> dict[str, Any]:
    passed = [row for row in rows if row["passed"]]
    beta_rows = [row["gp_trust_beta"] for row in passed if row["gp_trust_beta"]["samples"]]
    h_rows = [row["horizon_telemetry"] for row in passed if row.get("horizon_telemetry", {}).get("samples")]
    return {
        "planned": planned,
        "recorded": len(rows),
        "all_passed": len(passed),
        "runner_passed": sum(row["returncodes"].get("runner") == 0 for row in rows),
        "checker_passed": sum(row["checker_passed"] for row in rows),
        "clone_passed": sum(row["clone_passed"] for row in rows),
        "closed_loop_success": sum(row["success"] for row in passed),
        "clone_gate_passes": {
            gate: sum(row.get("clone_gates", {}).get(gate, {}).get("passed") is True for row in rows)
            for gate in CLONE_GATES
        },
        "clone_max_abs_diff": {
            "reference_gate": max(
                (row["clone_gates"]["reference_gate"]["max_abs_diff"] for row in passed), default=None,
            ),
            "residual_gate": max(
                (row["clone_gates"]["residual_gate"]["max_abs_diff"] for row in passed), default=None,
            ),
            "solve_gate_n": max(
                (row["clone_gates"]["solve_gate"]["max_abs_diff_n"] for row in passed), default=None,
            ),
            "horizon_action": max(
                (row["clone_gates"]["reference_gate"]["horizon_action_max_abs_diff"]
                 for row in passed if "horizon_action_max_abs_diff" in row["clone_gates"]["reference_gate"]),
                default=None,
            ),
        },
        "min_clone_residual_checked": min(
            (row["clone_gates"]["residual_gate"]["checked"] for row in passed), default=None,
        ),
        "min_clone_residual_coverage": min(
            (row["clone_gates"]["residual_gate"]["coverage"] for row in passed), default=None,
        ),
        "min_candidate_ticks_in_window": min(
            (row["candidate_ticks_in_window"] for row in passed), default=None,
        ),
        "min_accepted_decisions_in_window": min(
            (row["accepted_decisions_in_window"] for row in passed), default=None,
        ),
        **{
            key: _percentiles([value for row in passed for value in row["latency_samples_ms"][key]])
            for key in LATENCIES
        },
        **{key: sum(row[key] for row in passed) for key in DEADLINES},
        **{key: mean(row[key] for row in passed) if passed else None for key in METRICS},
        "gp_trust_beta": {
            "episodes": len(beta_rows),
            "samples": sum(row["samples"] for row in beta_rows),
            **{key: mean(row[key] for row in beta_rows) if beta_rows else None for key in BETA_STATS},
        },
        "horizon_telemetry": {
            "episodes": len(h_rows),
            "samples": sum(row["samples"] for row in h_rows),
            **{
                key: mean(row[key] for row in h_rows) if h_rows else None
                for key in ("delta_psi_abs_mean", "delta_n_abs_mean", "delta_r_abs_mean", "delta_lead_mean")
            },
            "prog_idx_final_min": min(
                (row["prog_idx_final"] for row in h_rows if row.get("prog_idx_final") is not None),
                default=None,
            ),
        },
    }


def paired_comparisons(rows: list[dict[str, Any]], pooled: bool) -> dict[str, Any]:
    arms = {
        arm: {tuple(row["case"][:2]): row for row in rows if row["case"][2] == arm and row["passed"]}
        for arm in ARMS
    }
    result: dict[str, dict[str, Any]] = {}
    for target_arm, base_arm in COMPARISONS:
        target = arms[target_arm]
        baseline = arms[base_arm]
        keys = sorted(target.keys() & baseline.keys())
        by_episode = {
            episode: [key for key in keys if key[0] == episode]
            for episode in sorted({key[0] for key in keys})
        }
        clusters = [group for group in by_episode.values() if len(group) == len(PLANT_PROFILES)]
        stats: dict[str, Any] = {}
        for metric in METRICS:
            kwargs = {
                "n_boot": BOOTSTRAP_SAMPLES,
                "seed": BOOTSTRAP_SEED,
                "tie_eps": 0.0001 if metric.endswith("track_rmse_m") else 0.0,
            }
            comp: dict[str, Any] = {"n": 0}
            if keys:
                comp = paired_wilcoxon_and_bootstrap(
                    [target[key][metric] for key in keys],
                    [baseline[key][metric] for key in keys],
                    **kwargs,
                )
            if pooled:
                comp["episode_cluster"] = {"n": 0}
                if clusters:
                    comp["episode_cluster"] = paired_wilcoxon_and_bootstrap(
                        [mean(target[key][metric] for key in group) for group in clusters],
                        [mean(baseline[key][metric] for key in group) for group in clusters],
                        **kwargs,
                    )
            stats[metric] = comp
        result[f"{target_arm}_vs_{base_arm}"] = stats

    # Holm-Bonferroni correction across the planned comparisons per metric.
    for metric in METRICS:
        valid_names = [
            f"{t}_vs_{b}" for t, b in COMPARISONS
            if math.isfinite(float(result[f"{t}_vs_{b}"][metric].get("wilcoxon_p", math.nan)))
        ]
        if valid_names:
            raw_ps = [float(result[name][metric]["wilcoxon_p"]) for name in valid_names]
            for name, p_adj in zip(valid_names, holm_adjust(raw_ps)):
                result[name][metric]["wilcoxon_p_holm"] = p_adj
        if pooled:
            c_names = [
                f"{t}_vs_{b}" for t, b in COMPARISONS
                if math.isfinite(
                    float((result[f"{t}_vs_{b}"][metric].get("episode_cluster") or {}).get("wilcoxon_p", math.nan))
                )
            ]
            if c_names:
                c_raw = [float(result[name][metric]["episode_cluster"]["wilcoxon_p"]) for name in c_names]
                for name, p_adj in zip(c_names, holm_adjust(c_raw)):
                    result[name][metric]["episode_cluster"]["wilcoxon_p_holm"] = p_adj
    return result


def option_b_reproducibility_check(scopes: dict[str, Any]) -> dict[str, Any]:
    if not OPTION_B_ROS2_SUMMARY.is_file():
        return {"available": False}
    opt_b = read_json(OPTION_B_ROS2_SUMMARY)
    out: dict[str, Any] = {"available": True, "source": str(OPTION_B_ROS2_SUMMARY), "diffs": {}}
    for arm in (GP_DOB, C02):
        arm_diffs = {}
        for scope in (*PLANT_PROFILES, "pooled"):
            b_cte = opt_b["scopes"][scope]["arms"][arm]["cross_track_rmse_m"]
            d_cte = scopes[scope]["arms"][arm]["cross_track_rmse_m"]
            arm_diffs[scope] = {
                "option_b_cte_mm": b_cte * 1000.0 if b_cte is not None else None,
                "option_a_d3_cte_mm": d_cte * 1000.0 if d_cte is not None else None,
                "delta_mm": (d_cte - b_cte) * 1000.0 if (d_cte is not None and b_cte is not None) else None,
            }
        out["diffs"][arm] = arm_diffs
    return out


def summarize(cases: list[Case], rows: list[dict[str, Any]], attempts: list[dict[str, Any]],
              config: dict[str, Any]) -> dict[str, Any]:
    scopes: dict[str, Any] = {}
    active_arms = tuple(dict.fromkeys(case.arm for case in cases))
    active_profiles = tuple(dict.fromkeys(case.profile for case in cases))
    scope_list = (*active_profiles, "pooled") if len(active_profiles) > 1 else tuple(active_profiles)
    for scope in scope_list:
        selected = [row for row in rows if scope == "pooled" or row["case"][1] == scope]
        planned = Counter(case.arm for case in cases if scope == "pooled" or case.profile == scope)
        scopes[scope] = {
            "arms": {
                arm: aggregate([row for row in selected if row["case"][2] == arm], planned[arm])
                for arm in active_arms
            },
            "paired": paired_comparisons(selected, pooled=(scope == "pooled" and len(active_profiles) == len(PLANT_PROFILES))),
        }
    core_rows = [row for row in rows if row["case"][2] in CORE_108_ARMS]
    core_planned = sum(1 for case in cases if case.arm in CORE_108_ARMS)
    return {
        "schema": "scheme-a-wp-d3-ros2-audit-v1",
        "configuration": config,
        "scopes": scopes,
        "core_108_total": aggregate(core_rows, core_planned),
        "total": aggregate(rows, len(cases)),
        "option_b_live_comparison": (
            option_b_reproducibility_check(scopes)
            if set(scope_list) >= set(PLANT_PROFILES) | {"pooled"} and {GP_DOB, C02}.issubset(active_arms)
            else {"available": False}
        ),
        "runs": rows,
        "attempts": attempts,
    }


def render_markdown(summary: dict[str, Any]) -> str:
    def fmt(value: float | None) -> str:
        return "—" if value is None else f"{value:.5g}"

    total = summary["total"]
    core = summary["core_108_total"]
    cmax = total["clone_max_abs_diff"]
    lines = [
        "# WP-D3 live ROS 2 Jazzy audit (v9 horizon PPO vs D12 analytic vs c02 vs GP+DOB)",
        "",
        f"- **Full matrix (`144` planned)**: `{total['all_passed']}/{total['planned']}` PASS "
        f"(checker `{total['checker_passed']}/{total['planned']}`, clone `{total['clone_passed']}/{total['planned']}`)",
        f"- **Core 108 subset (`gp_dob_nmpc`, `c02`, `v9_s42_best_cte`)**: "
        f"`{core['all_passed']}/{core['planned']}` PASS",
        f"- **Clone worst discrepancies**: `reference = {fmt(cmax['reference_gate'])}`, "
        f"`residual = {fmt(cmax['residual_gate'])}`, `solve_n = {fmt(cmax['solve_gate_n'])} N`, "
        f"`horizon_action = {fmt(cmax['horizon_action'])}` "
        f"(min residual samples = {fmt(total['min_clone_residual_checked'])}, "
        f"min coverage = {fmt(total['min_clone_residual_coverage'])})",
        f"- **Deadline misses across all {total['solver_backend_ms']['count']} solved steps**: "
        f"`>150 ms = {total['deadline_150ms_misses']}`, `>200 ms = {total['deadline_200ms_misses']}`, "
        f"`submit_rej = {total['job_deadline_rejections']}`, "
        f"`worker_orig_misses = {total['worker_original_deadline_misses']}`",
        "",
        "## Tracking, effort, and telemetry",
        "",
        "| Profile | Arm | Passed | CTE (mm) | Active CTE (mm) | E/m norm | TV/step (N) | Progress (m) | Surge err (m/s) | Beta mean / final | |Δψ| mean (rad) |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | ---: |",
    ]
    table_rows = [
        (scope, arm, values)
        for scope, group in summary["scopes"].items()
        for arm, values in group["arms"].items()
    ]
    for scope, arm, values in table_rows:
        cte_mm = values["cross_track_rmse_m"] * 1000.0 if values["cross_track_rmse_m"] is not None else None
        act_mm = values["active_cross_track_rmse_m"] * 1000.0 if values["active_cross_track_rmse_m"] is not None else None
        beta_str = (
            f"{fmt(values['gp_trust_beta']['mean'])} / {fmt(values['gp_trust_beta']['final'])}"
            if values["gp_trust_beta"]["samples"]
            else "—"
        )
        dpsi_str = (
            fmt(values["horizon_telemetry"]["delta_psi_abs_mean"])
            if values["horizon_telemetry"]["samples"]
            else "—"
        )
        lines.append(
            f"| {scope} | `{arm}` | {values['all_passed']}/{values['planned']} | {fmt(cte_mm)} | {fmt(act_mm)} | "
            f"{fmt(values[NORM_ENERGY_KEY])} | {fmt(values['tv_per_step'])} | "
            f"{fmt(values['along_track_progress_m'])} | {fmt(values['signed_surge_error_mps'])} | "
            f"{beta_str} | {dpsi_str} |"
        )

    lines += [
        "",
        "## Live latency & deadline telemetry (ms)",
        "",
        "| Profile | Arm | Samples | Backend mean/P99/max | Horizon Policy mean/P99/max | Backend+Policy mean/P99/max | Freeze->Pub E2E mean/P99/max | Misses (150/200/rej) |",
        "| --- | --- | ---: | --- | --- | --- | --- | --- |",
    ]
    for scope, arm, values in [*table_rows, ("all", "all", total)]:
        times = [
            " / ".join(fmt(values[key][stat]) for stat in ("mean", "p99", "max"))
            for key in ("solver_backend_ms", "horizon_policy_ms", "solver_plus_policy_ms", "freeze_to_publish_e2e_ms")
        ]
        misses = f"{values['deadline_150ms_misses']}/{values['deadline_200ms_misses']}/{values['job_deadline_rejections']}"
        lines.append(f"| {scope} | `{arm}` | {values['solver_backend_ms']['count']} | " + " | ".join(times) + f" | {misses} |")

    lines += [
        "",
        "## Paired comparisons (target minus comparator, Holm-corrected)",
        "",
        "| Scope | Comparison | Metric | Pairs | Mean diff | 95% CI | Raw p | Holm p |",
        "| --- | --- | --- | ---: | ---: | --- | ---: | ---: |",
    ]
    for scope, group in summary["scopes"].items():
        for comp_name, metrics in group["paired"].items():
            for key in ("cross_track_rmse_m", "active_cross_track_rmse_m", NORM_ENERGY_KEY, "tv_per_step", "along_track_progress_m"):
                stat = metrics[key]
                if stat.get("n"):
                    scale = 1000.0 if key.endswith("track_rmse_m") else 1.0
                    unit = " mm" if key.endswith("track_rmse_m") else ""
                    lines.append(
                        f"| {scope} | `{comp_name}` | `{key}` | {stat['n']} | "
                        f"{fmt(stat['mean_diff'] * scale)}{unit} | "
                        f"[{fmt(stat['bootstrap_ci95_low'] * scale)}, {fmt(stat['bootstrap_ci95_high'] * scale)}] | "
                        f"{fmt(stat['wilcoxon_p'])} | {fmt(stat.get('wilcoxon_p_holm'))} |"
                    )

    comp_b = summary.get("option_b_live_comparison") or {}
    if comp_b.get("available"):
        lines += ["", "## Live reproducibility vs sealed Option B ROS 2 audit", ""]
        for arm, scopes_map in comp_b["diffs"].items():
            p = scopes_map["pooled"]
            lines.append(
                f"- `{arm}` pooled: Option A WP-D3 = `{fmt(p['option_a_d3_cte_mm'])} mm` vs "
                f"Option B = `{fmt(p['option_b_cte_mm'])} mm` (Δ = `{fmt(p['delta_mm'])} mm`)"
            )
    lines += ["", f"Recorded attempts including retries: {len(summary['attempts'])}.", ""]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=OUT_DEFAULT)
    parser.add_argument("--workers", type=int, choices=range(1, len(DOMAINS) + 1), default=4)
    parser.add_argument("--policy", type=Path, default=V9_PRIMARY_POLICY)
    parser.add_argument("--smoke", action="store_true", help="Run 4-case smoke matrix (1 episode x negative_combination x 4 arms)")
    args = parser.parse_args(argv)

    out = (args.out.resolve() / "smoke_4") if args.smoke else args.out.resolve()
    root = out / ("ros2_4" if args.smoke else "ros2_144")
    root.mkdir(parents=True, exist_ok=True)
    domains = DOMAINS[: args.workers]

    if sha256_file(E2_V2) != EXPECTED_E2_V2_SHA256:
        raise ValueError("Energy v2 contract hash mismatch")
    if sha256_file(GP_POOLED) != EXPECTED_GP_SHA256:
        raise ValueError("Pooled GP snapshot hash mismatch")
    v9_policy = args.policy.resolve()
    if v9_policy == V9_PRIMARY_POLICY.resolve() and sha256_file(v9_policy) != EXPECTED_S42_BEST_CTE_SHA256:
        raise ValueError("Locked v9_s42_best_cte policy hash mismatch")
    d12_policy = build_d12_analytic_zero_residual_snapshot(
        v9_policy, root / "d12_analytic_zero_residual_policy.json",
    )
    policies = {D12: d12_policy, V9: v9_policy}
    trust = _c02_trust_dict()

    all_episodes = heldout_base_episodes()
    if args.smoke:
        smoke_ep = next(ep for ep in all_episodes if ep["episode_name"] == "ep_52_test_heldout_combination_s_turn")
        episodes = [{**smoke_ep, "seed_offset": 0}]
    else:
        episodes = [{**ep, "seed_offset": 0} for ep in all_episodes]

    with ExitStack() as stack:
        for domain in domains:
            lock = stack.enter_context(Path(f"/tmp/wp-d3-ros2-domain-{domain}.lock").open("a"))
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        progress_name = "ros2_4_progress.jsonl" if args.smoke else "ros2_144_progress.jsonl"
        progress = stack.enter_context((out / progress_name).open("a+b"))
        fcntl.flock(progress.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        plants = prepare_plants(root / "plant_models", read_json(E2_V2)["hydro"])
        cases = (
            [Case(episodes[0], "negative_combination", arm, plants["negative_combination"]) for arm in ARMS]
            if args.smoke
            else build_cases(episodes, plants)
        )
        sources = root / "source_hashes.json"
        manifest = source_manifest(cases, trust, policies)
        if not sources.exists():
            write_json(sources, manifest)
        if read_json(sources) != manifest:
            raise ValueError(f"Audit source manifest does not match current inputs: {sources}")
        source_sha = sha256_file(sources)
        hashes = {artifact["path"]: artifact["sha256"] for artifact in manifest["artifacts"]}

        configuration = {
            "ros_distro": "jazzy",
            "ros_domain_ids": list(domains),
            "ros_localhost_only": True,
            "workers": len(domains),
            "scenario": SCENARIO,
            "stop_after_decisions": DECISIONS,
            "align_tick_phase": True,
            "smoke": bool(args.smoke),
            "split": "final_test",
            "seed_offset": 0,
            "episodes": episodes,
            "plant_profiles": {name: _artifact(path) for name, path in plants.items()},
            "negative_plant_scales": NEGATIVE_PLANT_SCALES,
            "arms": {arm: arm_fusion_options(arm, trust) for arm in ARMS},
            "policies": {arm: _artifact(path) for arm, path in policies.items()},
            "contract_sha256": EXPECTED_E2_V2_SHA256,
            "source_hashes": str(sources),
            "source_hashes_sha256": source_sha,
            "min_checked": MIN_CHECKED,
            "min_coverage": MIN_COVERAGE,
        }
        signature = _signature({
            k: v for k, v in configuration.items() if k not in ("workers", "ros_domain_ids")
        })
        entries = read_progress(progress, signature, root)
        known, selected, pending, attempts = set(), {}, [], []

        def remember(path: Path, row: dict[str, Any]) -> None:
            known.add(path)
            if path not in entries:
                _append_progress(
                    progress,
                    {"signature": signature, "receipt": str(path.relative_to(root)), "sha256": sha256_file(path)},
                )
            attempts.append({
                key: row[key]
                for key in ("case", "run_dir", "ros_domain_id", "returncodes", "passed", "error")
                if key in row
            })

        for case in cases:
            for attempt in sorted(case.directory(root).glob("attempt-*")):
                run = attempt / "run"
                path = run / "audit_result.json"
                if not path.is_file():
                    attempts.append({"case": list(case.key), "run_dir": str(run), "incomplete": True})
                    continue
                row = verify_receipt(path, case, signature, source_sha)
                remember(path, row)
                if not selected.get(case.key, {}).get("passed"):
                    selected[case.key] = row
            if not selected.get(case.key, {}).get("passed"):
                pending.append(case)
        if entries.keys() - known:
            raise ValueError("Progress contains receipts outside the requested matrix")
        print(f"{len(cases) - len(pending)} verified runs reused, {len(pending)} pending", flush=True)

        lanes = [stack.enter_context(ThreadPoolExecutor(max_workers=1)) for _ in domains]
        futures = {}
        for i, case in enumerate(pending):
            slot = i % len(lanes)
            future = lanes[slot].submit(
                run_case, case, root, domains[slot], sources, trust, policies, hashes, signature,
            )
            futures[future] = case
        for count, future in enumerate(as_completed(futures), 1):
            case = futures[future]
            path = Path(future.result()["run_dir"]) / "audit_result.json"
            row = selected[case.key] = verify_receipt(path, case, signature, source_sha)
            remember(path, row)
            cte_str = (
                f"{row['cross_track_rmse_m'] * 1000:.2f} mm"
                if "cross_track_rmse_m" in row else row.get("error", str(row["returncodes"]))
            )
            print(f"{count}/{len(futures)} {' / '.join(case.key)} "
                  f"{'PASS' if row['passed'] else 'FAIL'} ({cte_str})", flush=True)

        if sha256_file(sources) != source_sha or source_manifest(cases, trust, policies) != manifest:
            raise ValueError("Audit inputs changed during execution")
        summary = summarize(cases, [selected[case.key] for case in cases], attempts, configuration)
        summary_name = "ros2_smoke_summary" if args.smoke else "ros2_v9_summary"
        write_json(out / f"{summary_name}.json", summary)
        tmp_md = out / f"{summary_name}.md.tmp"
        tmp_md.write_text(render_markdown(summary), encoding="utf-8")
        tmp_md.replace(out / f"{summary_name}.md")
        return int(summary["total"]["all_passed"] != len(cases))


if __name__ == "__main__":
    raise SystemExit(main())
