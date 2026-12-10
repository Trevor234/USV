#!/usr/bin/env python3
"""Run the Gate 3 held-out matrix against the live Scheme A ROS 2 Jazzy stack."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
import fcntl
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from eval_paper_v8_benchmark import (
    AUTHORITY, BASELINE, CHECKPOINT, CONTRACT_SHA256, CTE, ENERGY, GATE_MODE,
    NO_GATE, OUT_DIR, PRIMARY_SEED, SMOOTH, TV, WORKDIR_PHASE_C, _booktabs,
    _checked_artifact, heldout_episodes, paired_stats, robustness,
)
from calibrate_phase_b import E2_V2, NORM_ENERGY_KEY, hydro_params, speed_normalized_energy_per_meter
from calibrate_phase_c_v8 import _append_progress, _signature
from closed_loop_metrics import (
    DEFAULT_PLAN, _percentiles, evaluate_closed_loop_run, load_jsonl, sha256_file,
)

LEARNING = Path(__file__).resolve().parent
ROOT = LEARNING.parents[2]
CPP = DEFAULT_PLAN.parent.parent
NODES = ROOT / "install/scheme_a/usv_research_safety_cpp/lib/usv_research_safety_cpp"
RUNNER = CPP / "scripts/run_scheme_a_closed_loop.py"
CHECKER = CPP / "scripts/check_scheme_a_closed_loop.py"
CLONE = LEARNING / "verify_fusion_clone.py"
DOMAINS = (210, 211, 212, 213)
SCENARIO = "model_switch"
DECISIONS = 110
ARMS = {BASELINE: "GP + DOB-NMPC", NO_GATE: "PPO v8 (no MPC gate)", SMOOTH: "PPO v8 (smooth MPC gate)"}
CLONE_FIELDS = {
    "reference_gate": ("max_abs_diff", "clone_reference_max_abs_diff"),
    "residual_gate": ("max_abs_diff", "clone_residual_max_abs_diff"),
    "solve_gate": ("max_abs_diff_n", "clone_solve_max_abs_diff_n"),
}
LATENCIES = ("solver_backend_ms", "freeze_to_publish_e2e_ms")
DEADLINES = ("deadline_150ms_misses", "deadline_200ms_misses", "job_deadline_rejections")
TRACKING = ("along_track_progress_m", "signed_surge_error_mps")
CLOSED_LOOP = (CTE, "active_cross_track_rmse_m", ENERGY, NORM_ENERGY_KEY, TV, *TRACKING)
EVIDENCE = (
    "run.json", "check.json", "fusion_clone_verification.json", "metrics.json",
    "contract.json", "plan.json", "source_hashes.json", "scenario_path.txt",
    "scenario_profile.txt", "regulator.source.jsonl", "worker.source.jsonl", "plant.source.jsonl",
)
TABLE = "tab_ros2_realtime_audit.tex"


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: dict) -> None:
    # A killed writer can leave a temporary file, but never a partial receipt.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        tmp_path = Path(tmp.name)
        try:
            json.dump(data, tmp, ensure_ascii=False, indent=2, allow_nan=False)
            tmp.write("\n")
            tmp.close()
            tmp_path.replace(path)
        finally:
            tmp_path.unlink(missing_ok=True)


def load_inputs(selection_path: Path, episodes: list[dict]) -> dict:
    selection = read_json(selection_path)
    primary = selection["primary"]
    if any(primary[key] != value for key, value in {
        "seed": PRIMARY_SEED, "checkpoint": CHECKPOINT, "lambda_pi": AUTHORITY, "gate_mode": GATE_MODE,
    }.items()):
        raise ValueError("WP-C3b requires the locked WP-C2c primary")
    metadata = selection["metadata"]
    if metadata["split"] != "calibration" or metadata["contract"]["sha256"] != CONTRACT_SHA256:
        raise ValueError("Expected the Energy v2 calibration selection")
    if sha256_file(E2_V2) != CONTRACT_SHA256:
        raise ValueError("Energy v2 contract hash mismatch")
    policy = metadata["policies"][str(PRIMARY_SEED)][CHECKPOINT]
    onnx = Path(primary["onnx"]["path"])
    for key, path in (("onnx", onnx), ("manifest", onnx.with_suffix(".manifest.json"))):
        if primary[key] != policy[key]:
            raise ValueError(f"Primary {key} disagrees with the calibration policy inventory")
        _checked_artifact(primary[key], path)
    manifest = read_json(Path(primary["manifest"]["path"]))
    if manifest["onnx_sha256"] != primary["onnx"]["sha256"]:
        raise ValueError("PPO manifest does not bind the locked ONNX")
    _checked_artifact(metadata["gp_snapshot"], robustness.GP_POOLED)
    native = Path(robustness.DEFAULT_LIB_PATH)
    _checked_artifact(metadata["native_solver"], native)
    paths = {
        Path(__file__), RUNNER, CHECKER, CLONE, DEFAULT_PLAN, E2_V2, native,
        *(LEARNING / name for name in (
            "ppo_proposal_node.py", "fusion_controller.py", "fusion_solver.py", "gp_model.py",
            "maneuver_reference.py", "closed_loop_metrics.py", "dataset_builder.py",
            "calibrate_phase_b.py", "calibrate_phase_c_v8.py", "eval_paper_v8_benchmark.py",
            "eval_robustness_ablation.py", "diagnose_gp_regression.py",
        )),
        *(NODES / f"p1_{name}" for name in ("x86_plant", "solver_worker", "regulator", "contract_validate")),
        selection_path, robustness.SPLIT_MANIFEST, robustness.GP_POOLED, onnx,
        Path(primary["manifest"]["path"]), *(Path(ep["plant_model_file"]) for ep in episodes),
    }
    return {
        "schema": "scheme-a-wp-c3b-source-hashes-v1", "source_root": str(ROOT),
        "artifacts": [robustness._artifact(path) for path in sorted(paths)], "primary": primary,
    }


def verify_manifest(path: Path, expected: dict) -> None:
    if read_json(path) != expected or expected["source_root"] != str(ROOT):
        raise ValueError(f"Source manifest differs from this worktree or its locked inputs: {path}")
    for artifact in expected["artifacts"]:
        _checked_artifact(artifact, Path(artifact["path"]))


def command_lines(ep: dict, arm: str, run: Path, domain: int, sources: Path, primary: dict,
                  plan_sha256: str) -> dict[str, list[str]]:
    runner = [
        "/usr/bin/python3", str(RUNNER), "--scenario", SCENARIO, "--out", str(run),
        "--install-root", str(NODES), "--contract", str(E2_V2), "--contract-hash", CONTRACT_SHA256,
        "--plan", str(DEFAULT_PLAN), "--plan-sha256", plan_sha256, "--source-hashes", str(sources),
        "--stop-after-decisions", str(DECISIONS), "--align-tick-phase", "--ros-domain-id", str(domain),
        "--maneuver", ep["maneuver"], "--maneuver-seed", str(ep["seed"]),
        "--plant-model-file", ep["plant_model_file"], "--dataset-source", ep["dataset_source"],
        "--gp-snapshot", str(robustness.GP_POOLED), "--gp-symmetrize-z2", "--gp-smooth-ood",
        "--dob-enabled", "--dob-pole-force", "0.80", "--dob-pole-moment", "0.86",
    ]
    if ep["cruise_speed"] is not None:
        runner += ["--cruise-speed", str(ep["cruise_speed"])]
    if arm != BASELINE:
        runner += [
            "--ppo-proposal", "--ppo-predict-1tick", "--lambda-pi", str(primary["lambda_pi"]),
            "--ppo-gate-mode", primary["gate_mode"], "--ppo-model", primary["onnx"]["path"],
            "--ppo-manifest", primary["manifest"]["path"],
        ]
    if arm == SMOOTH:
        runner += ["--ppo-smooth-gate"]
    return {
        "runner": runner,
        "checker": [
            "/usr/bin/python3", str(CHECKER), "--run", str(run), "--plan", str(DEFAULT_PLAN),
            "--contract", str(E2_V2), "--source-hashes", str(sources),
        ],
        "clone": [
            sys.executable, str(CLONE), "--run", str(run), "--contract", str(run / "contract.json"),
            "--gp-snapshot", str(robustness.GP_POOLED), "--lib", str(robustness.DEFAULT_LIB_PATH),
            "--lambda-pi", str(primary["lambda_pi"]),
        ],
    }


def collect_metrics(run: Path, sources: Path, ep: dict, arm: str, primary: dict) -> dict:
    metrics = evaluate_closed_loop_run(run, source_hashes=sources, reuse_verified_check_json=True)
    reg = load_jsonl(run / "regulator.source.jsonl")
    candidates = [row for row in load_jsonl(run / "worker.source.jsonl") if row["type"] == "candidate"]
    latencies = {
        "solver_backend_ms": [row["backend_ms"] for row in candidates],
        "freeze_to_publish_e2e_ms": [
            (row["publish_start_ns"] - row["job"]["freeze_ns"]) / 1e6 for row in candidates
        ],
    }
    if not candidates or any(not math.isfinite(x) or x < 0 for values in latencies.values() for x in values):
        raise ValueError("Missing or invalid worker latency evidence")
    jobs = [row["job"] for row in reg if row["type"] == "job"]
    ppo_jobs = [job for job in jobs if job["ppo_proposal_used"]]
    lambdas = [job["ppo_lambda_pi"] for job in ppo_jobs]
    record = read_json(run / "run.json")
    if (record["scenario"] != SCENARIO or record["align_tick_phase"] is not True
            or record["options"]["stop_after_decisions"] != DECISIONS
            or record["plant_model_file"] != str(Path(ep["plant_model_file"]).resolve())
            or record["maneuver"] != {"name": ep["maneuver"], "seed": ep["seed"],
                                      "cruise_speed": ep["cruise_speed"]}):
        raise ValueError("Live runner options differ from the requested case")
    if (record["gp_snapshot"] != str(robustness.GP_POOLED.resolve())
            or record["fusion_options"] != {
                "dob_enabled": True, "dob_pole_force": 0.80, "dob_pole_moment": 0.86,
                "gp_smooth_ood": True, "gp_symmetrize_z2": True,
            }):
        raise ValueError("Live fusion options differ from the requested GP and DOB configuration")
    ppo = record.get("ppo_proposal", {})
    if arm != BASELINE:
        if (not ppo_jobs or ppo["gate"]["gate_mode"] != primary["gate_mode"]
                or not ppo["predict_1tick"] or ppo["lambda_pi"] != primary["lambda_pi"]
                or bool(ppo.get("smooth_gate", {}).get("enabled")) != (arm == SMOOTH)
                or ppo["model"] != str(Path(primary["onnx"]["path"]).resolve())
                or any(job["ppo_policy_sha256"] != primary["onnx"]["sha256"] for job in ppo_jobs)
                or any(not math.isclose(job["ppo_lambda_pi"],
                                       primary["lambda_pi"] * (job["ppo_gate_weight"] if arm == SMOOTH else 1.0),
                                       rel_tol=1e-12) for job in ppo_jobs)):
            raise ValueError("Live PPO evidence differs from the locked arm")
    elif ppo or ppo_jobs:
        raise ValueError("PPO appeared in the NMPC-only arm")
    original_deadline_misses = sum(row["publish_start_ns"] > row["original_deadline_ns"]
                                   for row in candidates)
    deadlines = {
        **{key: metrics["latency_ms"][key] for key in DEADLINES[:2]},
        "job_deadline_rejections": sum(
            row["type"] == "job_not_submitted" and row.get("reason") == "deadline_expired_before_submit"
            for row in reg
        ),
        "worker_original_deadline_misses": original_deadline_misses,
    }
    geom = metrics["geometric_tracking"]
    effort = metrics["control_effort"]
    effort[NORM_ENERGY_KEY] = speed_normalized_energy_per_meter(
        effort[ENERGY], geom["signed_surge_error_mps"], **hydro_params(read_json(E2_V2)),
    )
    telemetry = {
        "ppo_used_jobs": len(ppo_jobs), "submitted_jobs": len(jobs), "lambda_pi_samples": lambdas,
        "lambda_pi": {key: op(lambdas) if lambdas else None
                      for key, op in (("min", min), ("max", max), ("mean", lambda xs: sum(xs) / len(xs)))},
        "smooth_gate_attenuated_jobs": sum(job.get("ppo_gate_weight", 1.0) < 1.0 for job in ppo_jobs),
    }
    metrics["ppo_telemetry"].update(telemetry)
    metrics["latency_ms"].update(deadlines)
    metrics["latency_samples_ms"] = latencies
    active = metrics["active_geometric_tracking"]
    closed_loop = {CTE: geom[CTE], "active_cross_track_rmse_m": active[CTE],
                   **{key: effort[key] for key in (ENERGY, NORM_ENERGY_KEY, TV)},
                   **{key: geom[key] for key in TRACKING}}
    if (metrics["decisions_total"] < DECISIONS or not active["samples"]
            or not all(math.isfinite(x) for x in closed_loop.values())):
        raise ValueError(f"Invalid closed-loop measurements for {ep['episode_name']}")
    write_json(run / "metrics.json", metrics)
    return {
        "success": metrics["success"], "geometric_tracking": geom, "active_geometric_tracking": active,
        "control_effort": effort, "ppo_telemetry": telemetry, "decisions_total": metrics["decisions_total"],
        "latency_samples_ms": latencies, **{key: _percentiles(values) for key, values in latencies.items()},
        **closed_loop, **deadlines,
    }


def case_dir(out: Path, ep: dict, arm: str) -> Path:
    return out / "ros2_108" / arm / f"{ep['episode_name']}_offset_{ep['seed_offset']}"


def all_passed(row: dict) -> bool:
    return (row["runner"] == 0 and row["checker_passed"] is True and row["clone_passed"] is True
            and row.get("metrics_error") is None and "success" in row)


def verify_receipt(path: Path, signature: str, ep: dict, arm: str, source_sha: str) -> dict:
    row = read_json(path)
    run = path.parent
    if (row["signature"] != signature or row["episode"] != ep or row["arm"] != arm
            or row["run_dir"] != str(run)):
        raise ValueError(f"Run receipt identity mismatch: {path}")
    if all_passed(row):
        evidence = row["evidence_sha256"]
        expected = set(EVIDENCE) | ({"ppo_proposal.jsonl"} if arm != BASELINE else set())
        if evidence.keys() != expected or any(sha256_file(run / name) != digest
                                               for name, digest in evidence.items()):
            raise ValueError(f"Run evidence hash mismatch: {path}")
        record, check, clone = (read_json(run / name) for name in EVIDENCE[:3])
        if (record["failure"] is not None or record["run_id"] != row["run_id"]
                or record["binding"]["source_hashes_sha256"] != source_sha
                or evidence["source_hashes.json"] != source_sha
                or check["run_id"] != row["run_id"] or check["verdict"] != "PASS"
                or len(check["checks"]) != 11 or not all(c["ok"] for c in check["checks"])
                or clone["run"] != str(run) or clone["passed"] is not True
                or not all(clone[gate]["passed"] is True for gate in CLONE_FIELDS)):
            raise ValueError(f"Run evidence does not substantiate the pass receipt: {path}")
    return row


def read_progress(progress, signature: str, ros_dir: Path) -> dict:
    progress.seek(0)
    entries = {}
    while line := progress.readline():
        if not line.endswith(b"\n"):
            progress.seek(-len(line), os.SEEK_CUR)
            progress.truncate()
            break
        entry = json.loads(line)
        receipt = ros_dir / entry["receipt"]
        if (entry["signature"] != signature or not receipt.resolve().is_relative_to(ros_dir)
                or receipt.name != "audit_result.json" or sha256_file(receipt) != entry["sha256"]):
            raise ValueError(f"Progress signature or receipt hash mismatch: {receipt}")
        if receipt in entries:
            raise ValueError(f"Duplicate progress entry: {receipt}")
        entries[receipt] = entry
    return entries


def run_case(directory: Path, ep: dict, arm: str, domain: int, sources: Path, primary: dict,
             plan_sha: str, signature: str) -> dict:
    directory.mkdir(parents=True, exist_ok=True)
    attempt = Path(tempfile.mkdtemp(prefix="attempt-", dir=directory))
    run = attempt / "run"
    log_dir = Path(tempfile.mkdtemp(prefix=f"wp-c3b-ros2-{domain}-"))
    env = {**os.environ, "ROS_DOMAIN_ID": str(domain), "ROS_LOG_DIR": str(log_dir),
           "ROS_LOCALHOST_ONLY": "1", "ROS_AUTOMATIC_DISCOVERY_RANGE": "LOCALHOST",
           "ROS_STATIC_PEERS": ""}
    commands = command_lines(ep, arm, run, domain, sources, primary, plan_sha)
    status = {}
    for step, command in commands.items():
        with (attempt / f"{step}.log").open("w", encoding="utf-8") as logfile:
            status[step] = subprocess.run(command, cwd=ROOT, env=env, stdout=logfile,
                                          stderr=subprocess.STDOUT, check=False).returncode
    row = {
        **status, "signature": signature, "arm": arm, "episode": ep, "run_dir": str(run),
        "ros_domain_id": domain, "ros_log_dir": str(log_dir), "commands": commands,
        "checker_passed": status["checker"] == 0, "clone_passed": status["clone"] == 0,
        "evidence_sha256": {},
    }
    if (run / "run.json").exists():
        row["run_id"] = read_json(run / "run.json")["run_id"]
    if (run / "fusion_clone_verification.json").exists():
        clone = read_json(run / "fusion_clone_verification.json")
        for gate, (field, name) in CLONE_FIELDS.items():
            row[gate] = clone[gate]["passed"]
            row[name] = clone[gate][field]
    if row["checker_passed"]:
        try:
            row.update(collect_metrics(run, sources, ep, arm, primary))
        except (ValueError, OSError, KeyError) as exc:
            row["metrics_error"] = str(exc)
    run.mkdir(exist_ok=True)
    files = EVIDENCE + (("ppo_proposal.jsonl",) if arm != BASELINE else ())
    row["evidence_sha256"] = {name: sha256_file(run / name) for name in files if (run / name).is_file()}
    write_json(run / "audit_result.json", row)
    return row


def aggregate(rows: list[dict], planned: int) -> dict:
    measured = [row for row in rows if "latency_samples_ms" in row]
    passed = [row for row in rows if all_passed(row)]
    ppo = [row["ppo_telemetry"] for row in measured]
    lambdas = [x for row in ppo for x in row["lambda_pi_samples"]]
    metrics = {key: [row[key] for row in measured] for key in CLOSED_LOOP}
    return {
        "planned": planned, "recorded": len(rows), "measured": len(measured),
        "runner_passed": sum(row["runner"] == 0 for row in rows),
        "checker_passed": sum(row["checker_passed"] for row in rows),
        "clone_passed": sum(row["clone_passed"] for row in rows), "all_passed": len(passed),
        "closed_loop_success": sum(row.get("success") is True for row in rows),
        "clone_gates": {gate: sum(row.get(gate) is True for row in rows) for gate in CLONE_FIELDS},
        **{name: max((row[name] for row in rows if row.get(name) is not None), default=None)
           for _, name in CLONE_FIELDS.values()},
        **{key: _percentiles([value for row in measured for value in row["latency_samples_ms"][key]])
           for key in LATENCIES},
        **{key: sum(row[key] for row in measured) for key in (*DEADLINES, "worker_original_deadline_misses")},
        **{key: sum(values) / len(values) if values else None for key, values in metrics.items()},
        "ppo_telemetry": {
            **{key: sum(row[key] for row in ppo)
               for key in ("ppo_used_jobs", "submitted_jobs", "smooth_gate_attenuated_jobs")},
            "lambda_pi": {"min": min(lambdas, default=None), "max": max(lambdas, default=None),
                          "mean": sum(lambdas) / len(lambdas) if lambdas else None},
        },
    }


def summary_rows(summary: dict) -> list[list[str]]:
    def fmt(value, pattern=".3f"):
        return "--" if value is None else format(value, pattern)

    rows = []
    for arm, label in ARMS.items():
        a = summary["arms"][arm]
        sol, e2e = (a[key] for key in LATENCIES)
        rows.append([
            label, str(a["planned"]), *(str(a[key]) for key in ("runner_passed", "checker_passed", "clone_passed")),
            "/".join(str(i) for i in a["clone_gates"].values()),
            "/".join(fmt(a[name], ".2e") for _, name in CLONE_FIELDS.values()),
            "/".join(fmt(sol[key]) for key in ("mean", "p95", "p99", "max")),
            "/".join(fmt(e2e[key]) for key in ("mean", "p99", "max")),
            "/".join(str(a[key]) for key in DEADLINES),
            *(fmt(a[key], ".4f") for key in (CTE, ENERGY, NORM_ENERGY_KEY, TV)),
        ])
    return rows


HEADERS = [
    "Controller", "Runs", "Runner", "Check", "Clone", "Ref/res/solve pass", "Clone max (ref/res/N)",
    "Native ms (mean/P95/P99/max)", "E2E ms (mean/P99/max)", "Misses (150/200 ms/rej.)",
    "CTE (m)", "E/m", "E/m norm", "TV/step (N)",
]


def render_table(summary: dict) -> str:
    records = [row[1:] for row in summary_rows(summary)]
    return _booktabs(
        "Live ROS 2 Jazzy held-out audit (36 cases per arm). CTE and effort are episode means. "
        "Latency statistics pool candidate samples within each arm. Clone columns give individual gate "
        "counts and maximum discrepancies. Rej. counts regulator job deadline rejections.",
        "ros2_realtime_audit", ["Metric", *ARMS.values()],
        zip(HEADERS[1:], *records), "lrrr",
    )


def render_markdown(summary: dict) -> str:
    total = summary["total"]
    lines = [
        "# Live ROS 2 Jazzy held-out audit", "",
        f"{total['all_passed']}/{total['planned']} cases passed the runner, all 11 checker invariants, "
        "and the reference, residual, and solve clone gates.", "",
        f"The model-switch runner requested {DECISIONS} decisions with tick-phase alignment. "
        "Every case uses its manifest maneuver, plant model and cruise-speed setting. "
        "A null cruise speed leaves the maneuver's default in effect. Both PPO arms use one-tick "
        "prediction and the smooth_c1 proposal mode.", "",
        "The timing distributions pool candidate samples. The CTE column averages per-episode RMSE. "
        "Effort uses the admitted executed thrust and geometric progress. E/m norm applies the "
        "Energy v2 nominal drag correction to each episode.", "",
        "| " + " | ".join(HEADERS) + " |",
        "| " + " | ".join("---" for _ in HEADERS) + " |",
        *("| " + " | ".join(row) + " |" for row in summary_rows(summary)), "",
        "## Paired closed-loop comparisons", "",
        "Differences are target minus comparator for identical manifest episode and seed offset. "
        "Intervals use a case-pair bootstrap. The three offsets share the same source episode.", "",
        "| Target vs comparator | Metric | Pairs | Mean difference | 95% CI | Wilcoxon p |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for comparison, values in summary["paired"].items():
        for metric, stat in values.items():
            if stat["n"]:
                lines.append(f"| {comparison} | {metric} | {stat['n']} | {stat['mean_diff']:.5g} | "
                             f"[{stat['bootstrap_ci95_low']:.5g}, {stat['bootstrap_ci95_high']:.5g}] | "
                             f"{stat['wilcoxon_p']:.4g} |")
    lines.extend(["", f"Recorded attempts including retries and incomplete runs: {summary['attempt_count']}.",
                  "See the JSON summary for per-case settings, evidence paths and attempt outcomes.", ""])
    return "\n".join(lines)


def summarize(episodes: list[dict], selected: list[dict], attempts: list[dict], config: dict) -> dict:
    by_arm = {arm: [row for row in selected if row["arm"] == arm] for arm in ARMS}
    paired = {}
    for target, comparator in ((NO_GATE, BASELINE), (SMOOTH, BASELINE), (SMOOTH, NO_GATE)):
        a, b = ({
            (ep["episode_name"], ep["seed_offset"]): {**row, **ep, "regime": "live_model_switch"}
            for row in by_arm[arm] if all_passed(row) for ep in (row["episode"],)
        } for arm in (target, comparator))
        keys = sorted(a.keys() & b.keys())
        paired[f"{ARMS[target]} vs {ARMS[comparator]}"] = (
            paired_stats([a[key] for key in keys], [b[key] for key in keys]) if keys else {}
        )
    return {
        "schema": "scheme-a-wp-c3b-ros2-audit-v1", "configuration": config,
        "case_settings": episodes, "arms": {arm: aggregate(rows, len(episodes)) for arm, rows in by_arm.items()},
        "total": aggregate(selected, len(episodes) * len(ARMS)), "paired": paired, "runs": selected,
        "attempt_count": len(attempts), "attempts": attempts,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=OUT_DIR)
    parser.add_argument("--selection", type=Path, default=WORKDIR_PHASE_C / "v8_calibration_selection.json")
    parser.add_argument("--workers", type=int, choices=range(1, len(DOMAINS) + 1), default=4)
    args = parser.parse_args(argv)
    if os.environ.get("ROS_DISTRO") != "jazzy" or os.environ.get("SCHEME") == "B":
        parser.error("Source the ROS 2 Jazzy and Scheme A environments before running the audit")
    out = args.out.resolve()
    ros_dir = out / "ros2_108"
    ros_dir.mkdir(parents=True, exist_ok=True)
    domains = DOMAINS[:args.workers]
    episodes = heldout_episodes()
    manifest = load_inputs(args.selection.resolve(), episodes)
    sources = ros_dir / "source_hashes.json"
    with ExitStack() as stack:
        for domain in domains:
            lock = stack.enter_context(Path(f"/tmp/wp-c3b-ros2-domain-{domain}.lock").open("a"))
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        progress = stack.enter_context((out / "ros2_108_progress.jsonl").open("a+b"))
        fcntl.flock(progress.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not sources.exists():
            write_json(sources, manifest)
        verify_manifest(sources, manifest)
        source_sha = sha256_file(sources)
        plan_sha = next(item["sha256"] for item in manifest["artifacts"] if item["path"] == str(DEFAULT_PLAN))
        primary = manifest["primary"]
        config = {
            "ros_distro": "jazzy", "scenario": SCENARIO, "stop_after_decisions": DECISIONS,
            "align_tick_phase": True, "workers": args.workers, "ros_domain_ids": list(domains),
            "seed_offsets": [0, 1, 2], "maneuver_seed_stride": 10000,
            "contract_sha256": CONTRACT_SHA256, "primary": primary, "source_hashes": str(sources),
            "source_hashes_sha256": source_sha,
        }
        signature = _signature({"config": config, "cases": episodes, "arms": list(ARMS)})
        entries = read_progress(progress, signature, ros_dir)
        selected, attempts, pending, known = {}, [], [], set()

        def remember(path: Path, row: dict) -> None:
            known.add(path)
            if path not in entries:
                _append_progress(progress, {"signature": signature, "receipt": str(path.relative_to(ros_dir)),
                                            "sha256": sha256_file(path)})
            attempts.append({k: row.get(k) for k in (
                "arm", "episode", "run_dir", "ros_domain_id", "runner", "checker", "clone", "metrics_error",
            )})

        for ep in episodes:
            for arm in ARMS:
                directory = case_dir(out, ep, arm)
                key = (ep["episode_name"], ep["seed_offset"], arm)
                for attempt in sorted(directory.glob("attempt-*"), key=lambda path: path.stat().st_mtime_ns):
                    path = attempt / "run/audit_result.json"
                    if path.exists():
                        row = verify_receipt(path, signature, ep, arm, source_sha)
                        remember(path, row)
                        if key not in selected or not all_passed(selected[key]):
                            selected[key] = row
                    else:
                        attempts.append({"arm": arm, "episode": ep, "run_dir": str(attempt / "run"),
                                         "incomplete": True})
                if key not in selected or not all_passed(selected[key]):
                    pending.append((key, ep, arm, directory))
        if entries.keys() - known:
            raise ValueError("Progress contains receipts outside the requested matrix")
        print(f"{len(episodes) * len(ARMS) - len(pending)} verified runs reused; {len(pending)} pending", flush=True)

        # Each lane has exactly one thread and keeps its DDS domain until its child processes finish.
        lanes = [stack.enter_context(ThreadPoolExecutor(max_workers=1)) for _ in domains]
        futures = {}
        for index, (key, ep, arm, directory) in enumerate(pending):
            slot = index % len(domains)
            future = lanes[slot].submit(
                run_case, directory, ep, arm, domains[slot], sources, primary, plan_sha, signature,
            )
            futures[future] = key, ep, arm
        for count, future in enumerate(as_completed(futures), 1):
            key, ep, arm = futures[future]
            row = future.result()
            path = Path(row["run_dir"]) / "audit_result.json"
            selected[key] = verify_receipt(path, signature, ep, arm, source_sha)
            remember(path, row)
            print(f"{count}/{len(futures)} {ep['episode_name']} +{ep['seed_offset']} {arm}: "
                  f"{row['runner']}/{row['checker']}/{row['clone']} {row.get('metrics_error', '')}",
                  flush=True)
        verify_manifest(sources, manifest)
        summary = summarize(episodes, list(selected.values()), attempts, config)
        write_json(out / "ros2_108_summary.json", summary)
        (out / "ros2_108_summary.md").write_text(render_markdown(summary), encoding="utf-8")
        tables = out / "paper_tables"
        tables.mkdir(exist_ok=True)
        (tables / TABLE).write_text(render_table(summary), encoding="utf-8")
        return int(summary["total"]["all_passed"] != len(episodes) * len(ARMS))


if __name__ == "__main__":
    raise SystemExit(main())
