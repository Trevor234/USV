"""Acceptance tests over all sealed Stage 1b live evidence on disk."""
from pathlib import Path
import json

import pytest

import run_ros2_post_audit_144 as stage
from run_ros2_post_audit_144 import audit

OUT = stage.OUT
SUMMARY = OUT / "ros2_post_audit_summary.json"


@pytest.fixture(scope="module")
def bundle():
    assert SUMMARY.is_file(), f"Stage 1b live summary is missing: {SUMMARY}"
    doc = audit.read_json(SUMMARY)
    source = doc["provenance"]["source_hashes"]
    assert source == audit._artifact(OUT / "source_hashes.json")
    provenance = doc["provenance"]
    plants = {name: Path(item["path"]) for name, item in provenance["plant_profiles"].items()}
    scenario = tuple(Path(provenance["hairpin"]["files"][kind]["path"]) for kind in ("path", "profile"))
    suites = stage.matrix(plants, scenario)
    return doc, suites


def test_locked_inputs_and_case_matrix(bundle):
    doc, (heldout, hairpin) = bundle
    provenance = doc["provenance"]
    assert {key: provenance[key] for key in stage.LOCKED} == stage.verify_locked_inputs()
    local_contract = audit.ROOT / "research/scheme_a/src/usv_research_safety_cpp/model/contract_controlled_sim_energy_v2.json"
    assert audit.sha256_file(local_contract) == provenance["contract"]["sha256"] == audit.EXPECTED_E2_V2_SHA256
    assert provenance["ros_distro"] == "jazzy"
    assert provenance["ros_domains"] == [210, 211, 212, 213]
    assert provenance["safety"]["physical_execute_release_enabled"] is False
    assert provenance["safety"]["execute_qualified"] is False
    assert provenance["safety"]["qualification"] == "controlled_sim"

    artifacts = audit.read_json(OUT / "source_hashes.json")["artifacts"]
    for item in artifacts:
        assert audit._artifact(Path(item["path"])) == item
    for item in (*provenance["policies"].values(), *provenance["hairpin"]["files"].values(),
                 *provenance["plant_profiles"].values()):
        assert item in artifacts
    d12 = audit.read_json(Path(provenance["policies"]["d12_2a"]["path"]))
    v9 = audit.read_json(stage.V9_POLICY)
    assert d12["extra_meta"]["derived_from_sha256"] == provenance["v9_h4800_s42"]["sha256"]
    assert d12["action_mapping"] == {**v9["action_mapping"], **stage.YAW}
    assert d12["actor_layers"] == [{"weight": [[0.0] * d12["obs_dim"] for _ in range(d12["action_dim"])],
                                    "bias": [0.0] * d12["action_dim"]}]
    assert len(heldout) == 144 and {case.decisions for case in heldout} == {150}
    assert len(hairpin) == 4 and {case.decisions for case in hairpin} == {260}
    assert {case.profile for case in hairpin} == {"nominal"}
    assert all(case.episode["episode_name"] == "hairpin_uturn_v2" for case in hairpin)
    assert round(provenance["hairpin"]["minimum_radius_m"], 2) == 2.95


@pytest.fixture(scope="module")
def verified_receipts(bundle):
    doc, suites = bundle
    provenance = doc["provenance"]
    all_rows, attempts, indexed_paths = [], [], set()
    for cases, progress, group in zip(suites, stage.PROGRESS, ("heldout_144", "unseen_hairpin_4"), strict=True):
        entry_paths = set()
        case_by_key = {stage.case_key(case): case for case in cases}
        passes = {}
        with (OUT / progress).open("rb") as handle:
            for line in handle:
                assert line.endswith(b"\n"), f"Incomplete progress record in {progress}"
                entry = json.loads(line)
                assert entry["signature"] == provenance["signature"]
                path = OUT / entry["receipt"]
                assert path.resolve().is_relative_to(OUT / "live") and path.name == stage.RECEIPT
                assert path not in indexed_paths
                indexed_paths.add(path)
                entry_paths.add(path)
                assert audit.sha256_file(path) == entry["sha256"]
                case = case_by_key[tuple(audit.read_json(path)["case"])]
                assert path.parent.parent.parent == case.directory(OUT / "live")
                row = stage.verify_sealed(path, case, entry["signature"], provenance["source_hashes"]["sha256"])
                attempts.append({key: row[key] for key in (
                    "case", "run_dir", "ros_domain_id", "returncodes", "passed", "retryable_launch", "error",
                ) if key in row})
                if row["passed"]:
                    assert tuple(row["case"]) not in passes
                    passes[tuple(row["case"])] = row
        assert entry_paths == {path for case in cases for path in
                               case.directory(OUT / "live").glob(f"attempt-*/run/{stage.RECEIPT}")}
        assert passes.keys() == case_by_key.keys(), (
            f"{group}: {len(passes)}/{len(cases)} passed, missing {sorted(case_by_key.keys() - passes.keys())}"
        )
        rows = [passes[stage.case_key(case)] for case in cases]
        assert rows == doc[group]["runs"]
        all_rows.append(rows)
        attempts.extend(
            {"case": list(stage.case_key(case)), "run_dir": str(attempt / "run"), "incomplete": True}
            for case in cases for attempt in case.directory(OUT / "live").glob("attempt-*")
            if not (attempt / "run" / stage.RECEIPT).exists()
        )
    assert indexed_paths == set((OUT / "live").glob(f"*/*/*/attempt-*/run/{stage.RECEIPT}"))
    return all_rows, attempts


def test_exact_summary_reconciliation(bundle, verified_receipts):
    doc, _ = bundle
    (heldout, hairpin), attempts = verified_receipts
    assert len(heldout) == 144 and all(row["passed"] for row in heldout)
    assert len(hairpin) == 4 and all(row["passed"] for row in hairpin)
    assert doc["passed"] is True
    assert doc["heldout_144"]["total"]["all_passed"] == 144
    assert doc["heldout_144"]["core_108_total"]["all_passed"] == 108
    assert doc["unseen_hairpin_4"]["total"]["all_passed"] == 4
    assert doc["total"]["all_passed"] == 148
    assert doc == stage.summarize(heldout, hairpin, attempts, doc["provenance"])
    assert (OUT / "ros2_post_audit_summary.md").read_text(encoding="utf-8") == stage.render_markdown(doc)
    paired = doc["heldout_144"]["scopes"]["pooled"]["paired"]
    assert len(paired) == 5 and doc["provenance"]["bootstrap_draws"] == 10_000
    for metrics in paired.values():
        for pair in metrics.values():
            assert pair["n"] == 36 and pair["episode_cluster"]["n"] == 12
            for result in (pair, pair["episode_cluster"]):
                assert 0 <= result["wilcoxon_p"] <= result["wilcoxon_p_holm"] <= 1
                assert result["bootstrap_ci95_low"] <= result["bootstrap_ci95_high"]


def test_every_live_run_clone_deadline_and_rti_evidence(bundle, verified_receipts):
    doc, suites = bundle
    groups, _ = verified_receipts
    timed_ticks = horizon_runs = replay_count = 0
    for cases, rows in zip(suites, groups, strict=True):
        for case, row in zip(cases, rows, strict=True):
            run = Path(row["run_dir"])
            assert audit.sha256_file(run / "fusion_clone_verification.json") == (
                row["evidence_sha256"]["fusion_clone_verification.json"]
            )
            check = audit.read_json(run / "check.json")
            assert check["verdict"] == row["checker_verdict"] == "PASS", run
            assert row["evidence_sha256"]["contract.json"] == doc["provenance"]["contract"]["sha256"]
            assert row["requested_decisions"] == case.decisions
            assert row["ros_domain_id"] in (210, 211, 212, 213)
            clone = audit.read_json(run / "fusion_clone_verification.json")
            assert clone["passed"] is True
            assert stage.verify_clone(clone, run, case, row["candidate_count"]) == row["clone_max_abs_diff"]
            metrics = audit.read_json(run / "metrics.json")
            geometry = metrics["geometric_tracking"]
            for key in (stage.PEAK, *stage.DURATIONS, "cross_track_rmse_m",
                        "along_track_progress_m", "signed_surge_error_mps"):
                assert row[key] == geometry[key], (run, key)
            for key in ("energy_per_meter", audit.NORM_ENERGY_KEY, "tv_per_step"):
                assert row[key] == metrics["control_effort"][key], (run, key)
            assert row["active_cross_track_rmse_m"] == metrics["active_geometric_tracking"]["cross_track_rmse_m"]

            jobs, candidates, telemetry = stage.verify_native_telemetry(run, case, row)
            for key, value in telemetry.items():
                assert row[key] == value, (run, key)
            for key in audit.DEADLINES:
                assert row[key] == metrics[key] == 0, (run, key)
            for key in audit.LATENCIES:
                assert metrics["latency_samples_ms"][key] == row["latency_samples_ms"][key]
                assert row[key] == audit._percentiles(row["latency_samples_ms"][key])
                assert row[key]["count"] == len(candidates)
            if case.arm in audit.HORIZON_ARMS:
                assert {job["horizon_yaw_rate_consistency_mode"] for job in jobs.values()} == {"derived_from_psi"}
                assert "--horizon-yaw-rate-consistency-mode" in row["commands"]["runner"]
                horizon_runs += 1

            if stage.replay_required(case):
                replay = stage.replay_residuals(run, jobs, candidates)
                original = row["same_basis_replay"]
                assert {k: v for k, v in replay.items() if k != "wall_seconds"} == {
                    k: v for k, v in original.items() if k != "wall_seconds"
                }
                assert replay["identical_trajectory"]["max_abs_diff"] == 0.0
                assert replay["max_abs_replay_error"] <= 1e-9 and replay["max_norm_replay_error"] <= 1e-9
                replay_count += 1
            timed_ticks += len(candidates)
    assert horizon_runs == 74
    assert replay_count == 28
    assert timed_ticks == doc["total"]["timed_ticks"] == doc["total"]["native_single_solve_ticks"]
    assert all(doc["total"][key] == 0 for key in audit.DEADLINES)
