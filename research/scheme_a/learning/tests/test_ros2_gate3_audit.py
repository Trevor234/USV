"""Tests for the Gate 3 ROS 2 audit protocol and evidence handling."""
import json

import pytest

import run_ros2_gate3_audit as audit


EPISODE = {
    "episode_name": "ep_50_test_heldout_combination_left_turn", "split": "final_test",
    "seed": 13010, "seed_offset": 1, "maneuver": "left_turn", "cruise_speed": 0.7,
    "plant_model_file": "/locked/plant models/heldout.json", "dataset_source": "controlled_sim_actual",
}
PRIMARY = {
    "lambda_pi": 0.01, "gate_mode": "smooth_c1",
    "onnx": {"path": "/locked/artifacts/policy.onnx"},
    "manifest": {"path": "/locked/artifacts/policy.manifest.json"},
}


@pytest.mark.parametrize("arm", audit.ARMS)
def test_commands_preserve_manifest_settings_and_distinguish_only_mpc_gate(tmp_path, arm):
    run = tmp_path / "run with spaces"
    sources = tmp_path / "source_hashes.json"
    commands = audit.command_lines(EPISODE, arm, run, 212, sources, PRIMARY, "plan-sha")
    runner = commands["runner"]
    for flag, value in {
        "--out": str(run), "--scenario": "model_switch", "--stop-after-decisions": "110",
        "--ros-domain-id": "212", "--maneuver": "left_turn", "--maneuver-seed": "13010",
        "--cruise-speed": "0.7", "--plant-model-file": EPISODE["plant_model_file"],
        "--contract-hash": audit.CONTRACT_SHA256, "--source-hashes": str(sources),
        "--install-root": str(audit.NODES), "--plan-sha256": "plan-sha",
        "--dob-pole-force": "0.80", "--dob-pole-moment": "0.86",
        "--gp-snapshot": str(audit.robustness.GP_POOLED),
    }.items():
        assert runner[runner.index(flag) + 1] == value
    assert {"--align-tick-phase", "--gp-symmetrize-z2", "--gp-smooth-ood", "--dob-enabled"} <= set(runner)
    assert ("--ppo-proposal" in runner) == (arm != audit.BASELINE)
    assert ("--ppo-predict-1tick" in runner) == (arm != audit.BASELINE)
    assert ("--ppo-smooth-gate" in runner) == (arm == audit.SMOOTH)
    if arm != audit.BASELINE:
        for flag, value in {
            "--ppo-gate-mode": "smooth_c1", "--lambda-pi": "0.01",
            "--ppo-model": PRIMARY["onnx"]["path"], "--ppo-manifest": PRIMARY["manifest"]["path"],
        }.items():
            assert runner[runner.index(flag) + 1] == value
    else:
        assert all(not flag.startswith(("--ppo-", "--lambda-pi")) for flag in runner)
    assert commands["checker"][-2:] == ["--source-hashes", str(sources)]
    assert commands["clone"][-2:] == ["--lambda-pi", "0.01"]
    default_cruise = audit.command_lines(
        {**EPISODE, "cruise_speed": None}, arm, run, 212, sources, PRIMARY, "plan-sha",
    )
    assert "--cruise-speed" not in default_cruise["runner"]


def measured_row(samples, lambdas, *, cte=0.1):
    return {
        "success": True, "runner": 0, "checker_passed": True, "clone_passed": True,
        **{gate: True for gate in audit.CLONE_FIELDS},
        **{name: 1e-10 for _, name in audit.CLONE_FIELDS.values()},
        **dict.fromkeys(audit.CLOSED_LOOP, 2.0), audit.CTE: cte,
        "worker_original_deadline_misses": 0,
        "deadline_150ms_misses": sum(x > 150 for x in samples),
        "deadline_200ms_misses": sum(x > 200 for x in samples),
        "job_deadline_rejections": 0,
        "latency_samples_ms": {k: samples for k in audit.LATENCIES},
        "ppo_telemetry": {
            "ppo_used_jobs": len(lambdas), "submitted_jobs": len(samples),
            "lambda_pi_samples": lambdas, "smooth_gate_attenuated_jobs": sum(x < 0.01 for x in lambdas),
        },
    }


def test_summary_pools_latency_samples_and_keeps_episode_weight_for_cte():
    a = measured_row([0], [0.001], cte=0.1)
    b = measured_row([100, 150, 200, 210], [0.005, 0.01], cte=0.3)
    s = audit.aggregate([a, b], 2)
    assert s["all_passed"] == 2
    assert s[audit.CTE] == pytest.approx(0.2)
    assert s["solver_backend_ms"] == pytest.approx({
        "count": 5, "mean": 132, "p50": 150, "p95": 208, "p99": 209.6, "max": 210,
    })
    assert s["freeze_to_publish_e2e_ms"] == s["solver_backend_ms"]
    assert (s["deadline_150ms_misses"], s["deadline_200ms_misses"]) == (2, 1)
    assert s["clone_gates"] == dict.fromkeys(audit.CLONE_FIELDS, 2)
    assert s["ppo_telemetry"]["lambda_pi"] == pytest.approx({"min": 0.001, "max": 0.01, "mean": 0.016 / 3})
    assert s["ppo_telemetry"]["smooth_gate_attenuated_jobs"] == 2


def test_paired_summary_matches_seeds_and_excludes_missing_cases():
    second = {**EPISODE, "seed_offset": 2, "seed": 23010}
    base = {**measured_row([1], [], cte=0.1), "episode": EPISODE, "arm": audit.BASELINE}
    unmatched = {**base, "episode": second}
    target = {**measured_row([1], [0.01], cte=0.09), "episode": EPISODE, "arm": audit.SMOOTH}
    summary = audit.summarize([EPISODE, second], [unmatched, target, base], [], {})
    comparison = f"{audit.ARMS[audit.SMOOTH]} vs {audit.ARMS[audit.BASELINE]}"
    assert summary["paired"][comparison][audit.CTE]["n"] == 1
    assert summary["paired"][comparison][audit.CTE]["mean_diff"] == pytest.approx(-0.01)
    assert summary["total"]["planned"] == 6


def test_latex_table_is_standalone_input_with_consistent_columns():
    summary = {"arms": {arm: audit.aggregate([measured_row([1], [])], 36) for arm in audit.ARMS}}
    table = audit.render_table(summary)
    for command in (r"\begin{table}", r"\toprule", r"\midrule", r"\bottomrule",
                    r"\label{tab:ros2_realtime_audit}", r"\end{table}"):
        assert command in table
    rows = [line for line in table.splitlines() if line.endswith(r"\\")]
    assert len(rows) == len(audit.HEADERS)
    assert all(line.count("&") == 3 for line in rows)
    assert "Native ms (mean/P95/P99/max)" in table and "E/m norm" in table
    assert "1.00e-10/1.00e-10/1.00e-10" in table


def test_resume_recovers_receipt_after_interrupted_append_and_revalidates_evidence(tmp_path, monkeypatch):
    monkeypatch.setenv("ROS_DISTRO", "jazzy")
    monkeypatch.setenv("SCHEME", "A")
    monkeypatch.setattr(audit, "DOMAINS", (246,))
    monkeypatch.setattr(audit, "heldout_episodes", lambda: [EPISODE])
    monkeypatch.setattr(audit, "load_inputs", lambda *_: {
        "source_root": str(audit.ROOT), "primary": PRIMARY,
        "artifacts": [{"path": str(audit.DEFAULT_PLAN), "sha256": audit.sha256_file(audit.DEFAULT_PLAN)}],
    })
    calls = []

    def fake_case(directory, ep, arm, domain, sources, primary, plan, signature):
        calls.append(arm)
        run = directory / "attempt-fake/run"
        run.mkdir(parents=True)
        source_sha = audit.sha256_file(sources)
        files = {
            "run.json": {"failure": None, "run_id": "live", "binding": {"source_hashes_sha256": source_sha}},
            "check.json": {"run_id": "live", "verdict": "PASS", "checks": [{"ok": True}] * 11},
            "fusion_clone_verification.json": {
                "run": str(run), "passed": True, **{gate: {"passed": True} for gate in audit.CLONE_FIELDS},
            },
        }
        for name in (*audit.EVIDENCE, *(("ppo_proposal.jsonl",) if arm != audit.BASELINE else ())):
            if name == sources.name:
                (run / name).write_bytes(sources.read_bytes())
            else:
                audit.write_json(run / name, files.get(name, {}))
        row = {
            **measured_row([1], []), "signature": signature, "episode": ep, "arm": arm,
            "run_dir": str(run), "run_id": "live", "checker": 0, "clone": 0, "ros_domain_id": domain,
            "evidence_sha256": {path.name: audit.sha256_file(path) for path in run.iterdir()},
        }
        audit.write_json(run / "audit_result.json", row)
        return row

    monkeypatch.setattr(audit, "run_case", fake_case)
    args = ["--out", str(tmp_path), "--workers", "1"]
    assert audit.main(args) == 0
    progress = tmp_path / "ros2_108_progress.jsonl"
    lines = progress.read_bytes().splitlines(keepends=True)
    assert len(lines) == 3
    progress.write_bytes(b"".join(lines[:2]) + lines[2][:20])
    assert audit.main(args) == 0
    assert calls == list(audit.ARMS)
    assert len(progress.read_bytes().splitlines()) == 3

    receipt = tmp_path / "ros2_108" / json.loads(lines[0])["receipt"]
    (receipt.parent / "check.json").write_text("changed")
    with pytest.raises(ValueError, match="evidence hash mismatch"):
        audit.main(args)

    entry = json.loads(lines[0])
    entry["signature"] = "different protocol"
    progress.write_text(json.dumps(entry) + "\n")
    with pytest.raises(ValueError, match="Progress signature"):
        audit.main(args)
