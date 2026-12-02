#!/usr/bin/env python3
"""Verify the WO-1b tangent wiring on the four manifest-plant Jazzy SIL cases."""
from __future__ import annotations

import argparse
import fcntl
import math
import os
from pathlib import Path

import numpy as np

import run_ros2_v9_audit as audit


EPISODES = (
    "ep_50_test_heldout_combination_left_turn",
    "ep_51_test_heldout_combination_right_turn",
)
DOMAIN = audit.DOMAINS[0]


def verify_case(result: dict) -> dict:
    run = Path(result["run_dir"])
    episode, profile, arm = result["case"]
    row = {
        "episode": episode, "profile": profile, "arm": arm,
        "run_dir": str(run), "plant_model_file": result["plant_model_file"],
        "returncodes": result["returncodes"],
        "deadline_150ms_misses": result.get("deadline_150ms_misses"),
        "solver_backend_ms": result.get("solver_backend_ms"),
        "passed": False,
    }
    try:
        row["checker_verdict"] = audit.read_json(run / "check.json")["verdict"]
        row.update(result["clone_gates"])
        if not result["passed"]:
            raise ValueError(result.get("error", "Live audit, checker, or clone failed"))
        geometry = audit.read_json(run / "metrics.json")["geometric_tracking"]
        row["cross_track_rmse_m"] = geometry["cross_track_rmse_m"]
        row["cross_track_max_m"] = geometry["cross_track_max_m"]

        jobs = {
            entry["job"]["job_id"]: entry["job"]
            for entry in audit.load_jsonl(run / "regulator.source.jsonl")
            if entry["type"] == "job"
        }
        gaps = []
        for entry in audit.load_jsonl(run / "worker.source.jsonl"):
            if entry["type"] != "candidate" or not entry["solver_invoked"]:
                continue
            job = entry["job"]
            submitted = jobs[job["job_id"]]
            tangent = np.asarray(job["reference_path_tangent"], dtype=np.float64)
            if tangent.shape != (21,) or not np.all(np.isfinite(tangent)):
                raise ValueError(f"Invalid path tangent on job {job['job_id']}")
            if not np.array_equal(tangent, submitted["reference_path_tangent"]):
                raise ValueError(f"Worker tangent differs from the submission on job {job['job_id']}")
            if submitted.get("horizon_ppo_enabled") is True:
                heading = np.asarray(job["reference"], dtype=np.float64).reshape(21, 6)[:, 2]
                gaps.append(float(np.max(np.abs(heading - tangent))))
        row["active_shaping_samples"] = len(gaps)
        row["max_abs_psi_cmd_minus_chi_path"] = max(gaps, default=0.0)
        reference = row["reference_gate"]
        residual = row["residual_gate"]
        row["passed"] = (
            row["checker_verdict"] == "PASS"
            and row["deadline_150ms_misses"] == 0
            and all(row[gate]["passed"] for gate in audit.CLONE_GATES)
            and reference["path_tangent_samples"] == reference["samples"] == len(gaps)
            and reference["max_abs_diff"] <= 1e-9
            and residual["max_abs_diff"] <= 1e-9
            and all(map(math.isfinite, gaps))
            and row["max_abs_psi_cmd_minus_chi_path"] > 0.0
        )
    except (KeyError, OSError, ValueError) as exc:
        row["error"] = result.get("error", f"{type(exc).__name__}: {exc}")
    return row


def render_markdown(rows: list[dict], out: Path) -> str:
    def fmt(value):
        return "—" if value is None else f"{value:.9g}"

    lines = [
        "# WO-1b ROS 2 Jazzy SIL verification",
        "",
        f"**{'PASS' if all(row['passed'] for row in rows) else 'FAIL'}**",
        "",
        "Each case used the episode’s manifest plant and the WP-D3 150-decision window. "
        "The 150 ms count measures freeze-to-candidate-publish latency. "
        "The reference maximum includes the unshaped tangent and the shaped reference.",
        "",
        "| Episode | Arm | Checker | Reference max Δ | Residual max Δ | Solve max Δ (N) | "
        "Max heading–tangent gap (rad) | 150 ms misses | Backend P95 / max (ms) | "
        "Cross-track RMSE (m) | Cross-track max (m) |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in rows:
        latency = row["solver_backend_ms"] or {}
        cells = [
            f"[{row['episode']}]({Path(row['run_dir']).relative_to(out)})",
            row["arm"],
            row.get("checker_verdict", "—"),
            fmt(row.get("reference_gate", {}).get("max_abs_diff")),
            fmt(row.get("residual_gate", {}).get("max_abs_diff")),
            fmt(row.get("solve_gate", {}).get("max_abs_diff_n")),
            fmt(row.get("max_abs_psi_cmd_minus_chi_path")),
            fmt(row["deadline_150ms_misses"]),
            f"{fmt(latency.get('p95'))} / {fmt(latency.get('max'))}",
            fmt(row.get("cross_track_rmse_m")),
            fmt(row.get("cross_track_max_m")),
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)

    library = audit.INSTALL / "usv_acados/lib/libusv_acados_backend.so"
    if os.environ.get("ROS_DISTRO") != "jazzy" or Path(audit.DEFAULT_LIB_PATH) != library:
        raise ValueError("Source Jazzy and this worktree’s overlay and set USV_ACADOS_LIB to its backend")
    for path, expected in (
        (audit.E2_V2, audit.EXPECTED_E2_V2_SHA256),
        (audit.GP_POOLED, audit.EXPECTED_GP_SHA256),
        (audit.V9_PRIMARY_POLICY, audit.EXPECTED_S42_BEST_CTE_SHA256),
    ):
        if audit.sha256_file(path) != expected:
            raise ValueError(f"Locked input hash mismatch for {path}")

    episodes = {ep["episode_name"]: ep for ep in audit.heldout_base_episodes()}
    cases = [
        audit.Case(episodes[name], "manifest", arm, Path(episodes[name]["plant_model_file"]))
        for name in EPISODES for arm in audit.HORIZON_ARMS
    ]
    with Path(f"/tmp/wp-d3-ros2-domain-{DOMAIN}.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        policies = {
            audit.D12: audit.build_d12_analytic_zero_residual_snapshot(
                audit.V9_PRIMARY_POLICY, out / "d12_analytic_zero_residual_policy.json",
            ),
            audit.V9: audit.V9_PRIMARY_POLICY,
        }
        trust = audit._c02_trust_dict()
        manifest = audit.source_manifest(cases, trust, policies)
        manifest["artifacts"].append(audit._artifact(Path(__file__).resolve()))
        sources = out / "source_hashes.json"
        audit.write_json(sources, manifest)
        hashes = {item["path"]: item["sha256"] for item in manifest["artifacts"]}
        source_sha = audit.sha256_file(sources)
        rows = []
        for case in cases:
            print(f"Running {' / '.join(case.key)}", flush=True)
            result = audit.run_case(case, out / "live", DOMAIN, sources, trust, policies, hashes, source_sha)
            row = verify_case(result)
            rows.append(row)
            print(f"{'PASS' if row['passed'] else 'FAIL'} {row['run_dir']}", flush=True)

    passed = len(rows) == 4 and all(row["passed"] for row in rows)
    audit.write_json(out / "ros2_sil_verification.json", {
        "passed": passed, "source_hashes_sha256": source_sha, "cases": rows,
    })
    (out / "ros2_sil_verification.md").write_text(render_markdown(rows, out), encoding="utf-8")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
