"""Regression coverage for excursion telemetry and mission scorecards."""
import math

import numpy as np
import pytest

from acceptance_metrics import MissionAcceptanceSpec, classify_episode_acceptance
import audit_v9_scorecard as score
from closed_loop_metrics import path_polyline_metrics
import eval_v9_wo5_heldout as heldout


def test_continuous_excursions_and_recoveries():
    path = np.array([[0.0, 0.0, 0.0], [20.0, 0.0, 0.0]])
    cte = [0.4, 0.3, 0.6, 0.6, 0.6, 0.2, 0.4, 0.4, 0.4, 0.4]
    states = np.column_stack((np.arange(len(cte)), cte, np.zeros((len(cte), 2))))
    metrics = path_polyline_metrics(states, path, dt_s=0.25, cte_thresholds_m=(0.3, 0.5, 0.75))
    assert metrics["cte_exceed_s_030"] == 2.0
    assert metrics["cte_max_cont_exceed_s_030"] == 1.0
    assert metrics["cte_excursion_count_030"] == 3
    assert metrics["cte_recovery_max_s_030"] == 0.75
    assert metrics["cte_recovery_median_s_030"] == 0.5
    assert metrics["cte_unrecovered_030"] is True
    assert metrics["cte_excursion_count_050"] == 1
    assert metrics["cte_unrecovered_050"] is False
    assert metrics["cte_max_cont_exceed_s_075"] == 0.0
    assert metrics["cte_excursion_count_075"] == 0
    assert metrics["cte_recovery_max_s_075"] is metrics["cte_recovery_median_s_075"] is None
    assert metrics["cte_unrecovered_075"] is False

    never_recovers = path_polyline_metrics(states[-4:], path, dt_s=0.25)
    assert never_recovers["cte_unrecovered_030"] is True
    assert never_recovers["cte_recovery_max_s_030"] is never_recovers["cte_recovery_median_s_030"] is None
    for empty in (path_polyline_metrics(states[:0], path), path_polyline_metrics(states, path[:1])):
        assert empty["samples"] == 0
        assert math.isnan(empty["cte_exceed_s_030"])
        assert math.isnan(empty["cte_max_cont_exceed_s_030"])
        assert empty["cte_excursion_count_030"] == 0
        assert empty["cte_recovery_max_s_030"] is empty["cte_recovery_median_s_030"] is None
        assert empty["cte_unrecovered_030"] is False


def test_acceptance_separates_run_task_and_corridor(tmp_path):
    row = {"all_finite": True, "solver_failures": 0, "cross_track_max_m": 0.45,
           "ticks_executed": 101, "expected_ticks": 100, "path_completion_fraction": 0.95,
           "cte_exceed_s_030": 2.0, "cte_max_cont_exceed_s_030": 1.25,
           "cte_recovery_max_s_030": 0.75, "cte_unrecovered_030": True}
    default = MissionAcceptanceSpec()
    assert classify_episode_acceptance(row, default) == {
        "run_completed": True, "task_completed": True, "corridor_compliant": False,
    }
    assert classify_episode_acceptance({**row, "ticks_executed": 99}, default) == dict.fromkeys(
        ("run_completed", "task_completed", "corridor_compliant"), False,
    )
    short = classify_episode_acceptance({**row, "path_completion_fraction": 0.9499, "cte_exceed_s_030": 0.0}, default)
    assert short == {"run_completed": True, "task_completed": False, "corridor_compliant": True}
    path = tmp_path / "spec.json"
    path.write_text('{"max_corridor_exceed_s": 2.0, "max_continuous_exceed_s": 1.25, "max_recovery_s": 0.75}')
    tolerant = MissionAcceptanceSpec.from_json(path)
    assert classify_episode_acceptance(row, tolerant)["corridor_compliant"]
    for override in ({"max_corridor_exceed_s": 1.99}, {"max_continuous_exceed_s": 1.24},
                     {"max_recovery_s": 0.74}, {"allow_unrecovered": False}):
        spec = MissionAcceptanceSpec(**(tolerant.to_dict() | override))
        assert not classify_episode_acceptance(row, spec)["corridor_compliant"]
    assert not classify_episode_acceptance(row, MissionAcceptanceSpec(corridor_threshold_m=0.4))["corridor_compliant"]
    assert classify_episode_acceptance({**row, "cte_exceed_s_040": 0.0},
                                       MissionAcceptanceSpec(corridor_threshold_m=0.4))["corridor_compliant"]


def test_peak_bootstrap_resamples_clusters_and_pools_policy_seeds():
    names = (heldout.D12, *heldout.PRIMARY)
    rows = []
    peaks = np.empty((4, 12, 2))
    for arm_index, arm in enumerate(names):
        for cluster in range(12):
            for case in range(2):
                peak = 100 + 10 * cluster + 2 * case + (cluster % 3 + 1) * arm_index**2
                peaks[arm_index, cluster, case] = peak
                rows.append({
                    "arm": arm, "episode_name": f"ep_{cluster:02}", "profile": "manifest",
                    "regime": "R0", "seed_offset": case, "seed": case, score.PEAK: peak / 1000,
                    score.RMSE: 0.04 - 0.001 * arm_index, score.ENERGY: 100, score.TV: 0.5,
                    score.PROGRESS: 50, "all_finite": True, "ticks": 301, "ticks_executed": 301,
                    "solver_failures": 0, "success": True,
                })
    doc = heldout.summarize(rows, names, 24)
    draws = np.random.default_rng(42).integers(12, size=(10_000, 12))
    for label, indices in ((heldout.PRIMARY[0], [1]), (heldout.MEAN3, [1, 2, 3])):
        row = doc["arms"][label]
        result = row["paired_vs_d12"]
        arm = peaks[indices].transpose(1, 0, 2).reshape(12, -1)
        for percentile in (95, 99):
            point = np.percentile(arm, percentile) - np.percentile(peaks[0], percentile)
            resampled = (np.percentile(arm[draws].reshape(10_000, -1), percentile, axis=1)
                         - np.percentile(peaks[0, draws].reshape(10_000, -1), percentile, axis=1))
            assert result[f"peak_p{percentile}_diff_mm"] == pytest.approx(point)
            assert result[f"peak_p{percentile}_ci95_mm"] == pytest.approx(np.percentile(resampled, [2.5, 97.5]))
        assert row["run_completion_rate"] == 1.0
        assert "task_completion_rate" not in row
        assert row["corridor_compliance_rate"] is None
        assert row["corridor_excursions"] == {}
    averaged = np.percentile(peaks[1:].mean(axis=0), 95) - np.percentile(peaks[0], 95)
    assert doc["arms"][heldout.MEAN3]["paired_vs_d12"]["peak_p95_diff_mm"] != pytest.approx(averaged)
