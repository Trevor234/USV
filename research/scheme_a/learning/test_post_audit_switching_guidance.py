"""Verify Stage 1a artifacts against their locked inputs and acceptance criteria."""
from collections import Counter
import csv
import json
import math
from pathlib import Path
from statistics import mean

import pytest

import eval_post_audit_switching_guidance as stage


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _progress(path):
    with path.open(encoding="utf-8") as fh:
        assert len(json.loads(next(fh))["signature"]) == 64
        return [json.loads(line) for line in fh]


@pytest.fixture(scope="module")
def switching():
    return _read(stage.OUT / "switching_e1/switching_summary.json")


@pytest.fixture(scope="module")
def switch_cases():
    return _progress(stage.OUT / "switching_e1/switching_progress.jsonl")


@pytest.fixture(scope="module")
def guidance():
    return _read(stage.OUT / "guidance_e2/guidance_summary.json")


@pytest.fixture(scope="module")
def cpp():
    return _read(stage.OUT / "cpp_parity_post_audit.json")


def test_locked_sha256_provenance(switching, guidance, cpp):
    actual = stage.verify_locked_inputs()
    expected = {name: {"path": str(path), "sha256": sha} for name, (path, sha) in stage.LOCKED.items()}
    assert actual == expected
    for document in (switching, guidance, cpp):
        assert document["provenance"]["locked_inputs"] == expected
        assert document["provenance"]["stack"] == {
            "decouple_path_tangent": True,
            "yaw_rate_consistency_mode": "derived_from_psi",
            "low_exc_decay_rate": 0.0,
        }
        assert document["provenance"]["wo_03_archive"] == stage._artifact(stage.ARCHIVE, stage.ARCHIVE_SHA)
    for document in (switching, guidance):
        assert document["protocol"]["yaw_rate_consistency_mode_by_arm"] == {
            **dict.fromkeys(("dob_nmpc", "gp_dob_nmpc", stage.C02), "legacy"),
            **dict.fromkeys((stage.D12, *stage.PRIMARY), "derived_from_psi"),
        }
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        stage._artifact(stage.CONTRACT, "0" * 64)


def test_switching_rollouts_and_pooling(switching, switch_cases):
    assert len(switch_cases) == switching["rollouts"] == 504
    assert Counter(r["arm"] for r in switch_cases) == dict.fromkeys(stage.ARMS, 72)
    expected_pairs = None
    for arm in stage.ARMS:
        pairs = {stage._switch_key(row)[1:] for row in switch_cases if row["arm"] == arm}
        assert len(pairs) == 72
        if expected_pairs is None:
            expected_pairs = pairs
        assert pairs == expected_pairs
    assert all(r["split"] == "final_test" and r["seed_offset"] == 0 for r in switch_cases)
    assert all(r["all_finite"] and r["ticks_executed"] == 301 and r["solver_failures"] == 0
               for r in switch_cases)
    pooled = next(g for g in switching["groups"] if (g["arm"], g["direction"], g["regime"]) ==
                  (stage.MEAN3, "pooled", "pooled"))
    primary = [r["post_cte_rmse_m"] for r in switch_cases if r["arm"] in stage.PRIMARY]
    assert len(primary) == pooled["rollouts"] == 216
    assert pooled["post_cte_rmse_m"] == mean(primary)
    settings = switching["protocol"]
    assert (settings["ticks"], settings["dt_s"], settings["switch_tick"], settings["switch_t_s"]) == (301, 0.2, 150, 30)
    assert settings["post_window_ticks"] == [175, 300]


@pytest.mark.parametrize("arm", (stage.C02, stage.D12))
def test_switching_wo03_archive_parity(arm, switching, switch_cases):
    assert len(switching["archive_parity"]) == 16
    assert "archive_replay" not in switching
    archive_arm = "d12_analytic" if arm == stage.D12 else stage.C02
    archive_rows = [r for r in _read(stage.ARCHIVE) if r["gate"] == "baseline" and r["arm"] == archive_arm]
    assert len(archive_rows) == 8
    differences = {}
    report = {(r["direction"], r["regime"]): r for r in switching["archive_parity"] if r["arm"] == arm}
    assert len(report) == 8
    for archived in archive_rows:
        direction, regime = archived["direction"], archived["regime"]
        selected = [r for r in switch_cases if r["arm"] == arm and f'{r["profile"]} → {r["target"]}' == direction
                    and (regime == "pooled" or r["regime"] == regime)]
        assert len(selected) == archived["switches"]
        assert all(r["all_finite"] and r["solver_failures"] == 0 and r["ticks_executed"] == 301 for r in selected)
        observed = mean(r["post_cte_rmse_m"] for r in selected)
        delta = abs(observed - archived["post_cte_mm"] / 1000.0)
        assert report[direction, regime]["abs_diff_m"] == delta
        if delta > 1e-12:
            differences[f"{direction} / {regime}"] = delta
    assert not differences, f"{arm} WO-3 post-switch RMSE deltas in metres: {differences}"
    assert switching["unified_archive_parity_passed"]


def test_switching_publication_traces(switch_cases):
    traces = _read(stage.OUT / "switching_e1/switching_traces.json")["traces"]
    assert len(traces) == 8 * 6
    assert len({(r["arm"], r["direction"], r["regime"]) for r in traces}) == len(traces)
    for trace in traces:
        arms = stage.PRIMARY if trace["arm"] == stage.MEAN3 else (trace["arm"],)
        paired = [r for r in switch_cases if r["arm"] in arms and
                  f'{r["profile"]} → {r["target"]}' == trace["direction"] and r["regime"] == trace["regime"]]
        assert trace["rollouts"] == trace["expected_rollouts"] == len(paired) == 12 * len(arms)
        assert trace["t_s"] == [i * 0.2 for i in range(301)]
        assert len(trace["cte_m"]) == len(trace["beta_gp"]) == 301
        assert trace["cte_m"] == pytest.approx([mean(values) for values in zip(*(r["trace"]["cte_m"] for r in paired))],
                                              abs=1e-14, rel=0)
        if trace["arm"] in stage.ARMS[:2]:
            assert trace["beta_gp"] == [None] * 301
        else:
            assert trace["beta_gp"] == pytest.approx(
                [mean(values) for values in zip(*(r["trace"]["beta_gp"] for r in paired))], abs=1e-14, rel=0,
            )
        assert len(trace["representative_episodes"]) == 2 * len(arms)
        for rep in trace["representative_episodes"]:
            original = next(r for r in paired if (r["arm"], r["episode_name"]) == (rep["arm"], rep["episode_name"]))
            assert all(rep[field] == original["trace"][field] for field in ("cte_m", "beta_gp"))


def test_guidance_rollouts_and_csvs(guidance):
    root = stage.OUT / "guidance_e2"
    assert len(guidance["cases"]) == guidance["rollouts"] == 40
    assert len(guidance["aggregates"]) == 4
    assert all(r["rollouts"] == 3 and r["arm"] == stage.MEAN3 for r in guidance["aggregates"])
    assert Counter(r["mode"] for r in guidance["cases"]) == {"monotonic": 28, "discrete": 12}
    assert len({r["csv"] for r in guidance["cases"]}) == guidance["rollouts"]
    for row in guidance["cases"]:
        assert row["all_finite"] and row["ticks_executed"] == row["ticks"] and row["solver_failures"] == 0, row
        with (root / row["csv"]).open(newline="", encoding="utf-8") as fh:
            reader = csv.DictReader(fh)
            assert reader.fieldnames == list(stage.CSV_FIELDS)
            records = list(reader)
        assert len(records) == row["ticks"]
        assert all(math.isfinite(float(value)) for record in records for value in record.values())
        indices = [int(r["nearest_idx"]) for r in records]
        delta = [0, *(b - a for a, b in zip(indices, indices[1:]))]
        assert [int(r["jump_flag"]) for r in records] == [int(abs(d) > 10 or d < -2) for d in delta]
        assert sum(int(r["jump_flag"]) for r in records) == row["jump_count"]
        assert sum(d < -2 for d in delta) == row["backward_resets"]
        assert float(records[-1]["progress_m"]) == row["ordered_progress_m"]


def test_monotonic_figure8_completion_and_discrete_jumps(guidance):
    figure8 = [r for r in guidance["cases"] if r["course"] == "figure8"]
    assert Counter(r["mode"] for r in figure8) == {"monotonic": 14, "discrete": 6}
    for row in figure8:
        if row["mode"] == "monotonic":
            assert (row["jump_count"], row["path_completion_pct"]) == (0, 100.0), row
        else:
            assert row["jump_count"] > 0, row


@pytest.mark.parametrize("arm", (*stage.PRIMARY, stage.D12))
def test_cpp_release_parity_and_exact_z2(cpp, arm):
    assert cpp["build_type"] == "Release" and cpp["test_seams"] == "OFF"
    assert set(cpp["threads"].values()) == {"1"}
    assert cpp["cpp_binary"] == stage._artifact(stage.CPP)
    row = cpp["arms"][arm]
    assert row["yaw_rate_consistency_mode"] == "derived_from_psi"
    source = stage.PRIMARY[0] if arm == stage.D12 else arm
    assert row["python_snapshot"]["sha256"] == stage.LOCKED[source][1]
    assert stage._artifact(Path(row["snapshot"]["path"])) == row["snapshot"]
    assert row["snapshot"]["sha256"] == row["cpp_snapshot_sha256"]
    if arm == stage.D12:
        d12_actor = _read(Path(row["snapshot"]["path"]))["actor_layers"][-1]
        assert all(value == 0.0 for weights in d12_actor["weight"] for value in weights)
        assert all(value == 0.0 for value in d12_actor["bias"])
        assert row["parity_max_abs_diff"]["direct_raw_action"] == row["parity_max_abs_diff"]["e2e_raw_action"] == 0.0
    assert row["cpp_derived_yaw_rate_max_abs_diff"] <= 1e-14
    assert row["parity_max_abs_diff"]["cpp_z2_equivariance"] == 0.0
    assert set(row["parity_max_abs_diff"]) == set(stage.CPP_LIMITS)
    assert all(row["parity_max_abs_diff"][k] <= limit for k, limit in stage.CPP_LIMITS.items()), row
    assert row["passed"]
    for timing in row["timing_ms"].values():
        assert timing["iters"] == 10_000
        assert 0 < timing["mean_ms"] <= timing["max_ms"]
        assert 0 < timing["p99_ms"] <= timing["max_ms"]
