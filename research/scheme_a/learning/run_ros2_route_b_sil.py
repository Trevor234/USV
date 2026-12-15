#!/usr/bin/env python3
"""Run and verify Route B (v10) live ROS 2 Jazzy SIL (smoke or full 111/148-episode matrix).

Matrix matches the exact v9_fix / post-audit Stage-1b ROS 2 Jazzy SIL protocol:
  - 12 held-out final_test episodes x 3 plant profiles (nominal, manifest, negative_combination) = 36
  - + 1 unseen high-curvature hairpin_uturn_v2 (260 ticks, 52s, nominal plant) = 37 scenarios / arm
  - 3 independent Route B seeds (routeb_s101, routeb_s202, routeb_s42) = 111 episodes
  - Optional --include-static-safe adds static_w_safe (zero-weight W_safe anchor) = 148 episodes
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from dataclasses import dataclass
import fcntl
from io import StringIO
import json
import math
import os
from pathlib import Path
from statistics import mean
import subprocess
import sys
import tempfile
import time
from typing import Any

import numpy as np

from calibrate_phase_b import E2_V2, NORM_ENERGY_KEY, hydro_params, speed_normalized_energy_per_meter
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
    heldout_base_episodes,
)
import eval_v9_unseen_acceptance as unseen
import run_ros2_v9_audit as audit

LEARNING = Path(__file__).resolve().parent
ROOT = LEARNING.parents[2]
INSTALL = ROOT / "install/scheme_a"
NODES = INSTALL / "usv_research_safety_cpp/lib/usv_research_safety_cpp"
LIBRARY = INSTALL / "usv_acados/lib/libusv_acados_backend.so"
RUNNER = ROOT / "research/scheme_a/src/usv_research_safety_cpp/scripts/run_scheme_a_closed_loop.py"
CHECKER = ROOT / "research/scheme_a/src/usv_research_safety_cpp/scripts/check_scheme_a_closed_loop.py"
CLONE = LEARNING / "verify_fusion_clone.py"
MODEL_ROOT = ROOT / "build/rl_models_v10_routeb"
WORK_ROOT = Path(
    "/home/trevor/MPC/03_方案A_研发全周期产物库/08_后续研发与新批次产物/scheme_A_v10_route_b_work"
)

DOMAINS = (210, 211, 212, 213)
SCENARIO = "model_switch"
DECISIONS = 150
MIN_CHECKED = 120
MIN_COVERAGE = 0.90
TOL = 1e-9
HORIZON_ACTION_GATE = 1e-12
YAW_MODE = "derived_from_psi"
HAIRPIN_ROUTE = next(r for r in unseen.ROUTES if r.name == "hairpin_uturn_v2")
DURATIONS = ("cte_exceed_s_025", "cte_exceed_s_030", "cte_exceed_s_050")
PRIMARY_SEEDS = (101, 202, 42)
MAX_ATTEMPTS = 3


@dataclass(frozen=True)
class RouteBCase:
    episode: dict[str, Any]
    profile: str
    arm: str
    plant: Path
    scenario_files: tuple[Path, Path] | None = None
    decisions: int = DECISIONS

    @property
    def key(self) -> tuple[str, str, str]:
        return self.episode["episode_name"], self.profile, self.arm

    def directory(self, root: Path) -> Path:
        ep, prof, arm = self.key
        return root / prof / arm / ep


def build_static_w_safe_snapshot(src_policy: Path, out_policy: Path) -> Path:
    """Create a constant-action Route B v3 snapshot executing exact static W_safe (450/15/1.50/0.98) + D12 base."""
    from route_b_weight_ppo import RouteBPolicySnapshot

    snap = RouteBPolicySnapshot.from_json(src_policy)
    doc = audit.read_json(src_policy)
    obs_dim = int(doc["obs_dim"])
    act_dim = int(doc["action_dim"])
    init_a = snap.weight_box.init_weight_action().tolist()
    bias = [0.0] * act_dim
    bias[:4] = init_a
    payload = dict(doc)
    payload["actor_layers"] = [
        {
            "weight": [[0.0] * obs_dim for _ in range(act_dim)],
            "bias": bias,
        }
    ]
    meta = dict(doc.get("extra_meta") or {})
    meta.update({
        "variant": "static_w_safe_anchor_450_15_1p50_0p98",
        "derived_from": str(src_policy.resolve()),
        "derived_from_sha256": sha256_file(src_policy),
    })
    payload["extra_meta"] = meta
    if not out_policy.is_file() or audit.read_json(out_policy) != payload:
        audit.write_json(out_policy, payload)
    return out_policy


def prepare_hairpin_files(out_dir: Path) -> tuple[Path, Path]:
    custom = out_dir / "custom_scenario"
    custom.mkdir(parents=True, exist_ok=True)
    path_file = custom / "scenario_path.txt"
    prof_file = custom / "scenario_profile.txt"
    ref = unseen.build_reference(HAIRPIN_ROUTE)
    for f, vals in ((path_file, ref.path_rows), (prof_file, ref.profile_rows)):
        buf = StringIO()
        np.savetxt(buf, vals, fmt="%.17g")
        raw = buf.getvalue().encode("utf-8")
        if not f.exists() or f.read_bytes() != raw:
            f.write_bytes(raw)
    return path_file, prof_file


def build_source_manifest(
    cases: list[RouteBCase],
    trust: dict[str, Any],
    policies: dict[str, Path],
) -> dict[str, Any]:
    paths = {
        Path(__file__).resolve(),
        RUNNER,
        CHECKER,
        CLONE,
        DEFAULT_PLAN,
        E2_V2,
        audit.SPLIT_MANIFEST,
        audit.GP_POOLED,
        LIBRARY,
        INSTALL / "setup.bash",
        *policies.values(),
        *(c.plant for c in cases),
        *(p for c in cases for p in (c.scenario_files or ())),
        *(NODES / f"p1_{name}" for name in ("x86_plant", "solver_worker", "regulator", "contract_validate")),
        *(LEARNING / name for name in (
            "calibrate_phase_b.py",
            "closed_loop_metrics.py",
            "fusion_controller.py",
            "fusion_solver.py",
            "gp_model.py",
            "horizon_ppo_v9.py",
            "route_b_weight_ppo.py",
            "run_ros2_v9_audit.py",
        )),
    }
    return {
        "schema": "scheme-a-v10-route-b-ros2-source-hashes-v1",
        "source_root": str(ROOT),
        "gp_trust_gate_config": trust,
        "policies": {arm: str(p.resolve()) for arm, p in sorted(policies.items())},
        "artifacts": [audit._artifact(p) for p in sorted(paths)],
    }


def command_lines(
    case: RouteBCase,
    run: Path,
    domain: int,
    sources: Path,
    trust: dict[str, Any],
    policies: dict[str, Path],
    hashes: dict[str, str],
) -> dict[str, list[str]]:
    ep = case.episode
    pol_path = policies[case.arm]
    pol_sha = hashes[str(pol_path)]
    runner = [
        "bash",
        "-c",
        'set +u && source /opt/ros/jazzy/setup.bash && source "$1" && shift && test "$ROS_DISTRO" = jazzy && exec "$@"',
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
        hashes[str(DEFAULT_PLAN)],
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
        str(audit.GP_POOLED),
        "--gp-snapshot-sha256",
        hashes[str(audit.GP_POOLED)],
        "--horizon-yaw-rate-consistency-mode",
        YAW_MODE,
        "--horizon-ppo-enabled",
        "--horizon-policy-file",
        str(pol_path),
        "--horizon-policy-sha256",
        pol_sha,
    ]
    if case.scenario_files:
        p_file, pr_file = case.scenario_files
        runner += ["--scenario-path-file", str(p_file), "--scenario-profile-file", str(pr_file)]
    else:
        runner += ["--maneuver", ep["maneuver"], "--maneuver-seed", str(ep["seed"])]
        if ep.get("cruise_speed") is not None:
            runner += ["--cruise-speed", str(ep["cruise_speed"])]
    for key, value in audit.arm_fusion_options(audit.V9, trust).items():
        flag = "--" + key.replace("_", "-")
        if value is True:
            runner.append(flag)
        elif value is not False:
            runner += [flag, str(value)]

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
        "clone": [
            sys.executable,
            str(CLONE),
            "--run",
            str(run),
            "--lib",
            str(LIBRARY),
            "--gp-snapshot",
            str(audit.GP_POOLED),
            "--horizon-policy",
            str(pol_path),
        ],
    }


def verify_and_collect(
    run: Path,
    case: RouteBCase,
    sources: Path,
    policies: dict[str, Path],
    hashes: dict[str, str],
) -> dict[str, Any]:
    record = audit.read_json(run / "run.json")
    check = audit.read_json(run / "check.json")
    clone = audit.read_json(run / "fusion_clone_verification.json")
    if not audit.check_passed(record, check):
        raise ValueError(f"Checker failed in {run}: verdict={check.get('verdict')}")
    if not audit.clone_passed(clone, run, is_horizon=True):
        raise ValueError(f"Clone gate failed in {run}: {clone}")

    ref_g = clone["reference_gate"]
    res_g = clone["residual_gate"]
    sol_g = clone["solve_gate"]
    clone_diffs = {
        "reference_gate": float(ref_g["max_abs_diff"]),
        "path_tangent": float(ref_g["path_tangent_max_abs_diff"]),
        "residual_gate": float(res_g["max_abs_diff"]),
        "solve_gate_n": float(sol_g["max_abs_diff_n"]),
        "horizon_action": float(ref_g["horizon_action_max_abs_diff"]),
    }
    if any(clone_diffs[k] > TOL for k in ("reference_gate", "path_tangent", "residual_gate")):
        raise ValueError(f"Clone diff exceeded TOL in {run}: {clone_diffs}")
    if clone_diffs["solve_gate_n"] != 0.0:
        raise ValueError(f"Nonzero solve_gate diff in {run}: {clone_diffs['solve_gate_n']}")
    if clone_diffs["horizon_action"] > HORIZON_ACTION_GATE:
        raise ValueError(f"Horizon action diff exceeded gate in {run}: {clone_diffs['horizon_action']}")

    reg = load_jsonl(run / "regulator.source.jsonl")
    worker = load_jsonl(run / "worker.source.jsonl")
    candidates = [r for r in worker if r["type"] == "candidate" and r["solver_invoked"]]
    decisions = sorted((r for r in reg if r["type"] == "decision"), key=lambda r: r["tick"])
    window = {r["tick"] for r in decisions[: case.decisions]}
    targets = {r["job"]["target_tick"] for r in candidates}
    coverage = len(window & targets) / case.decisions
    if len(window) != case.decisions or coverage < MIN_COVERAGE:
        raise ValueError(f"Insufficient solver coverage: {len(window & targets)}/{case.decisions}")

    job_rows = [r for r in reg if r["type"] == "job"]
    job_rows_by_id = {int(r["job"]["job_id"]): r for r in job_rows}
    jobs = sorted((r["job"] for r in job_rows), key=lambda j: j["target_tick"])
    pol_sha = hashes[str(policies[case.arm])]
    if not jobs:
        raise ValueError(f"No submitted jobs in {run}")

    from route_b_weight_ppo import RouteBPolicySnapshot

    snap = RouteBPolicySnapshot.from_json(policies[case.arm])
    wb = snap.weight_box
    q_cts, q_psis, rds, rhos = [], [], [], []
    for j in jobs:
        if j.get("horizon_ppo_enabled") is not True:
            raise ValueError(f"horizon_ppo_enabled != True in {run}")
        if j.get("horizon_policy_sha256") != pol_sha:
            raise ValueError(f"horizon_policy_sha256 mismatch in {run}")
        if j.get("horizon_policy_mode") != "route_b_pure_4d":
            raise ValueError(f"Unexpected horizon_policy_mode={j.get('horizon_policy_mode')} in {run}")
        if j.get("horizon_yaw_rate_consistency_mode") != YAW_MODE:
            raise ValueError(f"Unexpected yaw_rate mode={j.get('horizon_yaw_rate_consistency_mode')}")
        if j.get("cost_weights_override") is not True:
            raise ValueError(f"cost_weights_override != True on job {j.get('job_id')} in {run}")
        q_ct = float(j["cost_q_ct"])
        q_psi = float(j["cost_q_psi"])
        rd = float(j["cost_rd"])
        rho = float(j["eso_horizon_decay"])
        # Verify both snapshot box bounds and C++ protocol hard bounds [50,800]x[5,100]x[0.20,3.00]x[0.85,1.00].
        if not (max(50.0, wb.q_ct_min) - 1e-6 <= q_ct <= min(800.0, wb.q_ct_max) + 1e-6
                and max(5.0, wb.q_psi_min) - 1e-6 <= q_psi <= min(100.0, wb.q_psi_max) + 1e-6
                and max(0.20, wb.rd_min) - 1e-6 <= rd <= min(3.00, wb.rd_max) + 1e-6
                and max(0.85, wb.rho_eso_min) - 1e-6 <= rho <= min(1.00, wb.rho_eso_max) + 1e-6):
            raise ValueError(f"Cost weights out of certified Route B box: {(q_ct, q_psi, rd, rho)}")
        q_cts.append(q_ct)
        q_psis.append(q_psi)
        rds.append(rd)
        rhos.append(rho)

    # Verify worker also saw identical cost_weights_override on every candidate
    for c in candidates:
        wj = c["job"]
        rj = job_rows_by_id[int(wj["job_id"])]["job"]
        for k in ("cost_weights_override", "cost_q_ct", "cost_q_psi", "cost_rd", "eso_horizon_decay"):
            if wj.get(k) != rj.get(k):
                raise ValueError(f"Worker/regulator mismatch for {k} on job {wj['job_id']}")
        if not (c["success"] is True and c["prediction_available"] is True and c["native_solve_entries_this_job"] == 1):
            raise ValueError(f"Invalid single-pass solve in {run}")

    solver_ms, horizon_ms, solver_plus_ms, prep_ms, e2e_ms = [], [], [], [], []
    for cand in candidates:
        jrow = job_rows_by_id[int(cand["job"]["job_id"])]
        prep = jrow["prep_timing_ms"]
        s_val = float(cand["backend_ms"])
        h_val = float(prep["horizon_policy_ms"])
        p_val = float(prep["prepare_to_submit_ms"])
        e_val = float((cand["publish_start_ns"] - cand["job"]["freeze_ns"]) / 1e6)
        solver_ms.append(s_val)
        horizon_ms.append(h_val)
        solver_plus_ms.append(s_val + h_val)
        prep_ms.append(p_val)
        e2e_ms.append(e_val)

    deadlines = {
        "deadline_150ms_misses": sum(x > 150.0 for x in e2e_ms),
        "deadline_200ms_misses": sum(x > 200.0 for x in e2e_ms),
        "job_deadline_rejections": sum(
            r["type"] == "job_not_submitted" and r.get("reason") == "deadline_expired_before_submit"
            for r in reg
        ),
        "worker_original_deadline_misses": sum(
            c["publish_start_ns"] > c["original_deadline_ns"] for c in candidates
        ),
    }
    if any(v != 0 for v in deadlines.values()):
        raise ValueError(f"Deadline gate failed in {run}: {deadlines}")

    contract = audit.read_json(E2_V2)
    metrics = evaluate_closed_loop_run(run, source_hashes=sources, reuse_verified_check_json=True)
    geom, active, effort = (
        metrics[k] for k in ("geometric_tracking", "active_geometric_tracking", "control_effort")
    )
    effort[NORM_ENERGY_KEY] = speed_normalized_energy_per_meter(
        effort["energy_per_meter"], geom["signed_surge_error_mps"], **hydro_params(contract),
    )
    latency_samples = {
        "solver_backend_ms": solver_ms,
        "horizon_policy_ms": horizon_ms,
        "solver_plus_policy_ms": solver_plus_ms,
        "prepare_to_submit_ms": prep_ms,
        "freeze_to_publish_e2e_ms": e2e_ms,
    }
    out = {
        "success": bool(metrics["success"]),
        "cross_track_rmse_m": float(geom["cross_track_rmse_m"]),
        "active_cross_track_rmse_m": float(active["cross_track_rmse_m"]),
        "cross_track_max_m": float(geom["cross_track_max_m"]),
        **{k: float(geom[k]) for k in DURATIONS},
        "energy_per_meter": float(effort["energy_per_meter"]),
        NORM_ENERGY_KEY: float(effort[NORM_ENERGY_KEY]),
        "tv_per_step": float(effort["tv_per_step"]),
        "along_track_progress_m": float(geom["along_track_progress_m"]),
        "signed_surge_error_mps": float(geom["signed_surge_error_mps"]),
        "candidate_count": len(candidates),
        "candidate_coverage": float(coverage),
        "submitted_jobs": len(jobs),
        "clone_max_abs_diff": clone_diffs,
        "weight_telemetry": {
            "q_ct_mean": float(np.mean(q_cts)), "q_ct_std": float(np.std(q_cts)),
            "q_ct_min": float(np.min(q_cts)), "q_ct_max": float(np.max(q_cts)),
            "q_psi_mean": float(np.mean(q_psis)), "q_psi_std": float(np.std(q_psis)),
            "rd_mean": float(np.mean(rds)), "rd_std": float(np.std(rds)),
            "rho_eso_mean": float(np.mean(rhos)), "rho_eso_std": float(np.std(rhos)),
        },
        **deadlines,
        **{k: _percentiles(v) for k, v in latency_samples.items()},
        "latency_samples_ms": latency_samples,
    }
    audit.write_json(run / "metrics.json", {**metrics, **out})
    return out


def run_one_case(
    case: RouteBCase,
    live_root: Path,
    domain: int,
    sources: Path,
    trust: dict[str, Any],
    policies: dict[str, Path],
    hashes: dict[str, str],
    source_sha: str,
) -> dict[str, Any]:
    case_dir = case.directory(live_root)
    case_dir.mkdir(parents=True, exist_ok=True)
    receipt_path = case_dir / "route_b_sil_receipt.json"
    if receipt_path.is_file():
        try:
            prev = audit.read_json(receipt_path)
            if prev.get("passed") is True and prev.get("source_sha") == source_sha:
                return prev
        except (OSError, ValueError):
            pass

    last_row: dict[str, Any] = {}
    for attempt_idx in range(1, MAX_ATTEMPTS + 1):
        attempt = Path(tempfile.mkdtemp(prefix=f"attempt{attempt_idx}-", dir=case_dir))
        run = attempt / "run"
        cmds = command_lines(case, run, domain, sources, trust, policies, hashes)
        env = {
            **os.environ,
            "ROS_DOMAIN_ID": str(domain),
            "ROS_LOG_DIR": str(attempt / "ros_logs"),
            "ROS_LOCALHOST_ONLY": "1",
            "ROS_AUTOMATIC_DISCOVERY_RANGE": "LOCALHOST",
            "ROS_STATIC_PEERS": "",
            "USV_ACADOS_LIB": str(LIBRARY),
        }
        row: dict[str, Any] = {
            "source_sha": source_sha,
            "case": list(case.key),
            "arm": case.arm,
            "profile": case.profile,
            "episode_name": case.episode["episode_name"],
            "is_unseen": case.scenario_files is not None,
            "requested_decisions": case.decisions,
            "run_dir": str(run),
            "ros_domain_id": domain,
            "attempt": attempt_idx,
            "returncodes": {},
            "passed": False,
        }
        try:
            for step, cmd in cmds.items():
                with (attempt / f"{step}.log").open("w", encoding="utf-8") as log:
                    rc = subprocess.run(
                        cmd, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, check=False,
                    ).returncode
                row["returncodes"][step] = rc
            if any(rc != 0 for rc in row["returncodes"].values()):
                raise ValueError(f"Nonzero returncodes: {row['returncodes']}")
            row.update(verify_and_collect(run, case, sources, policies, hashes))
            row["passed"] = True
            audit.write_json(receipt_path, row)
            return row
        except Exception as exc:
            row["error"] = f"{type(exc).__name__}: {exc}"
            last_row = row
    audit.write_json(receipt_path, last_row)
    return last_row


def summarize_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    by_arm: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_arm.setdefault(r["arm"], []).append(r)

    def _agg(sub: list[dict[str, Any]]) -> dict[str, Any]:
        passed = [r for r in sub if r.get("passed")]
        if not passed:
            return {"n": len(sub), "passed": 0}
        e2e = [x for r in passed for x in r["latency_samples_ms"]["freeze_to_publish_e2e_ms"]]
        sol = [x for r in passed for x in r["latency_samples_ms"]["solver_backend_ms"]]
        pol = [x for r in passed for x in r["latency_samples_ms"]["horizon_policy_ms"]]
        return {
            "n": len(sub),
            "passed": len(passed),
            "cte_mean_mm": float(np.mean([r["cross_track_rmse_m"] * 1000.0 for r in passed])),
            "peak_mean_mm": float(np.mean([r["cross_track_max_m"] * 1000.0 for r in passed])),
            "peak_max_mm": float(np.max([r["cross_track_max_m"] * 1000.0 for r in passed])),
            "corridor_030_pct": float(np.mean([r["cross_track_max_m"] <= 0.30 for r in passed]) * 100.0),
            "exceed_030_s": float(np.mean([r["cte_exceed_s_030"] for r in passed])),
            "tv_mean_n": float(np.mean([r["tv_per_step"] for r in passed])),
            "e_norm_mean": float(np.mean([r[NORM_ENERGY_KEY] for r in passed])),
            "progress_mean_m": float(np.mean([r["along_track_progress_m"] for r in passed])),
            "deadline_150ms_misses": int(sum(r["deadline_150ms_misses"] for r in passed)),
            "deadline_200ms_misses": int(sum(r["deadline_200ms_misses"] for r in passed)),
            "job_deadline_rejections": int(sum(r["job_deadline_rejections"] for r in passed)),
            "worker_original_deadline_misses": int(sum(r["worker_original_deadline_misses"] for r in passed)),
            "clone_ref_max": float(max(r["clone_max_abs_diff"]["reference_gate"] for r in passed)),
            "clone_action_max": float(max(r["clone_max_abs_diff"]["horizon_action"] for r in passed)),
            "clone_res_max": float(max(r["clone_max_abs_diff"]["residual_gate"] for r in passed)),
            "clone_solve_max": float(max(r["clone_max_abs_diff"]["solve_gate_n"] for r in passed)),
            "solver_backend_ms": _percentiles(sol),
            "horizon_policy_ms": _percentiles(pol),
            "freeze_to_publish_e2e_ms": _percentiles(e2e),
            "q_ct_mean": float(np.mean([r["weight_telemetry"]["q_ct_mean"] for r in passed])),
            "q_ct_std_mean": float(np.mean([r["weight_telemetry"]["q_ct_std"] for r in passed])),
            "q_psi_mean": float(np.mean([r["weight_telemetry"]["q_psi_mean"] for r in passed])),
            "rd_mean": float(np.mean([r["weight_telemetry"]["rd_mean"] for r in passed])),
            "rho_eso_mean": float(np.mean([r["weight_telemetry"]["rho_eso_mean"] for r in passed])),
        }

    held = [r for r in rows if not r["is_unseen"]]
    uns = [r for r in rows if r["is_unseen"]]
    summary: dict[str, Any] = {
        "total_planned": len(rows),
        "total_passed": sum(bool(r.get("passed")) for r in rows),
        "heldout_36_by_arm": {},
        "hairpin_by_arm": {},
        "all_37_by_arm": {},
    }
    for arm in sorted(by_arm):
        summary["all_37_by_arm"][arm] = _agg(by_arm[arm])
        h_sub = [r for r in held if r["arm"] == arm]
        u_sub = [r for r in uns if r["arm"] == arm]
        if h_sub:
            summary["heldout_36_by_arm"][arm] = _agg(h_sub)
        if u_sub:
            summary["hairpin_by_arm"][arm] = _agg(u_sub)
    seed_arms = [f"routeb_s{s}" for s in PRIMARY_SEEDS]
    if all(a in by_arm for a in seed_arms):
        summary["all_37_by_arm"]["routeb_mean3"] = _agg([r for r in rows if r["arm"] in seed_arms])
        summary["heldout_36_by_arm"]["routeb_mean3"] = _agg([r for r in held if r["arm"] in seed_arms])
        summary["hairpin_by_arm"]["routeb_mean3"] = _agg([r for r in uns if r["arm"] in seed_arms])
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("smoke", "full"), default="smoke")
    parser.add_argument("--ckpt", choices=("best_pareto", "final"), default="best_pareto")
    parser.add_argument("--model-prefix", type=str, default="route_b_pure_4d")
    parser.add_argument("--include-static-safe", action="store_true")
    parser.add_argument("--anchor-arm-name", type=str, default="static_w_safe")
    parser.add_argument("--parallel", type=int, choices=(1, 2, 3, 4), default=4)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()

    out = args.out or (
        WORK_ROOT / ("ros2_sil_smoke" if args.mode == "smoke" else "ros2_sil_111")
    )
    out.mkdir(parents=True, exist_ok=True)

    contract = audit.read_json(E2_V2)
    plants = audit.prepare_plants(out / "plant_models", contract["hydro"])
    policies: dict[str, Path] = {}
    if args.mode == "smoke":
        s101 = MODEL_ROOT / f"{args.model_prefix}_s101" / args.ckpt / "route_b_policy.json"
        policies["routeb_s101"] = s101
        ep0 = next(ep for ep in heldout_base_episodes() if ep["episode_name"] == "ep_50_test_heldout_combination_left_turn")
        cases = [RouteBCase(ep0, "manifest", "routeb_s101", Path(ep0["plant_model_file"]), None, DECISIONS)]
    else:
        for seed in PRIMARY_SEEDS:
            p = MODEL_ROOT / f"{args.model_prefix}_s{seed}" / args.ckpt / "route_b_policy.json"
            if not p.is_file():
                raise FileNotFoundError(f"Missing policy: {p}")
            policies[f"routeb_s{seed}"] = p
        if args.include_static_safe:
            policies[args.anchor_arm_name] = build_static_w_safe_snapshot(
                policies["routeb_s101"], out / f"{args.anchor_arm_name}_policy.json",
            )
        hairpin_files = prepare_hairpin_files(out)
        hairpin_ep = {"episode_name": HAIRPIN_ROUTE.name, "dataset_source": "wo_05b_unseen_acceptance"}
        episodes = heldout_base_episodes()
        cases = []
        for arm in policies:
            for ep in episodes:
                for prof in audit.PLANT_PROFILES:
                    plant = Path(ep["plant_model_file"]) if prof == "manifest" else plants[prof]
                    cases.append(RouteBCase(ep, prof, arm, plant, None, DECISIONS))
            cases.append(RouteBCase(hairpin_ep, "nominal", arm, plants["nominal"], hairpin_files, HAIRPIN_ROUTE.ticks))

    trust = audit._c02_trust_dict()
    manifest = build_source_manifest(cases, trust, policies)
    sources = out / "source_hashes.json"
    audit.write_json(sources, manifest)
    hashes = {item["path"]: item["sha256"] for item in manifest["artifacts"]}
    source_sha = sha256_file(sources)

    t0 = time.perf_counter()
    domains = DOMAINS[: min(args.parallel, len(cases))]
    print(f"[ROS 2 Jazzy SIL ({args.mode})] Running {len(cases)} cases across {len(domains)} ROS domains...", flush=True)

    rows: list[dict[str, Any]] = []
    # Dispatch cases round-robin to dedicated domain worker threads (1 case per domain at a time)
    buckets: list[list[RouteBCase]] = [[] for _ in domains]
    for idx, c in enumerate(cases):
        buckets[idx % len(domains)].append(c)

    def _domain_worker(domain: int, bucket: list[RouteBCase]) -> list[dict[str, Any]]:
        out_rows = []
        for c in bucket:
            r = run_one_case(c, out / "live", domain, sources, trust, policies, hashes, source_sha)
            status = "PASS" if r["passed"] else f"FAIL ({r.get('error', '')})"
            cte_str = f"CTE={r['cross_track_rmse_m']*1000:.2f}mm e2e_max={r['freeze_to_publish_e2e_ms']['max']:.1f}ms q_ct={r['weight_telemetry']['q_ct_mean']:.0f}±{r['weight_telemetry']['q_ct_std']:.0f}" if r["passed"] else ""
            print(f"  [dom={domain}] {c.arm:14s} {c.profile:20s} {c.episode['episode_name'][:32]:32s} -> {status} {cte_str}", flush=True)
            out_rows.append(r)
        return out_rows

    with ExitStack() as stack:
        for domain in domains:
            lock = stack.enter_context(Path(f"/tmp/route-b-ros2-domain-{domain}.lock").open("a"))
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with ThreadPoolExecutor(max_workers=len(domains)) as pool:
            futs = [pool.submit(_domain_worker, dom, bkt) for dom, bkt in zip(domains, buckets, strict=True)]
            for f in as_completed(futs):
                rows.extend(f.result())

    summary = summarize_rows(rows)
    summary["elapsed_s"] = time.perf_counter() - t0
    summary["source_hashes_sha256"] = source_sha
    # Strip bulky per-tick latency samples before writing summary json
    compact_cases = [{k: v for k, v in r.items() if k != "latency_samples_ms"} for r in rows]
    audit.write_json(out / "ros2_route_b_summary.json", {"summary": summary, "cases": compact_cases})

    print(
        f"\n=== ROS 2 JAZZY SIL ({args.mode}) COMPLETE: {summary['total_passed']}/{summary['total_planned']} PASS ({summary['elapsed_s']:.1f}s) ===",
        flush=True,
    )
    for section in ("heldout_36_by_arm", "hairpin_by_arm"):
        if summary[section]:
            print(f"\n[{section}]", flush=True)
            for arm, st in summary[section].items():
                if st.get("passed", 0) == 0:
                    print(f"  {arm:14s}: 0/{st['n']} PASS", flush=True)
                    continue
                print(
                    f"  {arm:14s}: {st['passed']}/{st['n']} CTE={st['cte_mean_mm']:6.2f}mm PeakMax={st['peak_max_mm']:5.1f}mm "
                    f"TV={st['tv_mean_n']:.2f} E={st['e_norm_mean']:5.1f} "
                    f"e2e(p95/max)={st['freeze_to_publish_e2e_ms']['p95']:.1f}/{st['freeze_to_publish_e2e_ms']['max']:.1f}ms "
                    f"pol_p99={st['horizon_policy_ms']['p99']:.3f}ms miss={st['deadline_150ms_misses']} "
                    f"act_d={st['clone_action_max']:.1e} sol_d={st['clone_solve_max']:.1e} "
                    f"Qct={st['q_ct_mean']:.0f}±{st['q_ct_std_mean']:.0f}",
                    flush=True,
                )
    return 0 if summary["total_passed"] == summary["total_planned"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
