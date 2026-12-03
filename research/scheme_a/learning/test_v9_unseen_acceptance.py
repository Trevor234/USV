"""Geometry, partitioning, environmental builders and native D12 smoke coverage."""
from dataclasses import asdict
import math

import numpy as np
import pytest

import eval_v9_unseen_acceptance as unseen
import eval_v9_wo5_heldout as wo


@pytest.fixture(scope="module")
def benchmark():
    return wo.ab._load_benchmark()


def test_routes_are_midpoint_consistent_and_nonintersecting():
    assert len(unseen.ROUTES) == len({route.name for route in unseen.ROUTES}) == 12
    for route in unseen.ROUTES:
        geometry = unseen.validate_reference(route)
        path, profile, _ = unseen.build_reference(route)
        assert geometry["midpoint_max_abs_error"] <= 1e-12
        assert geometry["arc_length_m"] > 25.0
        assert geometry["self_intersections"] == 0
        assert np.min(profile[:, 0]) > 0.0
        assert np.allclose(np.diff(path[:, 3]), unseen.DT, rtol=0.0, atol=1e-12)
        if route.family in ("hairpin_uturn", "survey_lawnmower"):
            assert abs(geometry["integrated_yaw_rad"]) == pytest.approx(math.pi, abs=1e-12)
            assert geometry["minimum_radius_m"] == pytest.approx(route.scale, rel=1e-3)
            assert np.cos(path[-1, 2]) == pytest.approx(-1.0, abs=1e-12)
        if route.family == "hairpin_uturn":
            assert 2.5 <= geometry["minimum_radius_m"] <= 3.5
        if route.family == "survey_lawnmower":
            assert np.all(profile[:90, 2] == 0.0)
            assert np.all(profile[-30:, 2] == 0.0)


def test_schedule_is_disjoint_from_manifest_and_expanded_heldout(benchmark):
    rows = benchmark.robustness._read_json(benchmark.robustness.SPLIT_MANIFEST)["episodes"]
    heldout = benchmark.expand_seed_episodes(benchmark.heldout_base_episodes())
    tasks = unseen.task_schedule({})
    unseen.verify_nonoverlap(tasks, rows, heldout)
    grouped = {}
    for task in tasks:
        grouped.setdefault(task.seed, set()).add(task.arm)
    assert len(grouped) == 108
    assert all(arms == set(unseen.ARMS) for arms in grouped.values())
    with pytest.raises(ValueError, match="disjointness"):
        unseen.verify_nonoverlap(tasks, [*rows, {**rows[0], "seed": unseen.SEED_BASE}], heldout)


def test_disturbance_builders_preserve_pairing_and_hold_rtk_position():
    route = unseen.ROUTES[0]
    seed = unseen.SEED_BASE
    w1, n1 = unseen.build_disturbance("U1_rotating_current", seed, route)
    a, b = np.array(w1.world_force(1)), np.array(w1.world_force(2))
    assert np.linalg.norm(a) == pytest.approx(3.5)
    assert np.dot(a, b) == pytest.approx(3.5**2 * math.cos(0.08))
    w2, _ = unseen.build_disturbance("U2_midturn_gust", seed, route)
    assert w2.step_s == unseen.build_reference(route).primary_turn_s
    assert np.array_equal(w2.body_wrench(w2.step_s - 1e-5, 0), [0, 0, 0])
    assert np.array_equal(w2.body_wrench(w2.step_s, 0), [0, 4.2, 0.35])
    w3, n3 = unseen.build_disturbance("U3_gust_rtk", seed, route)
    w3_clone, n3_clone = unseen.build_disturbance("U3_gust_rtk", seed, route)
    assert w3 == w3_clone and w3.world_force(0) != w3.world_force(1)
    assert np.array_equal(n3.base.eta_sequence, n3_clone.base.eta_sequence)
    assert np.array_equal(n3.dropout, n3_clone.dropout)
    assert 6 <= n3.dropout.sum() <= 9
    assert np.std(n3.base.eta_sequence[:, 0]) > np.std(n1.eta_sequence[:, 0])
    previous = None
    for tick, dropout in enumerate(n3.dropout):
        observed = n3.corrupt(np.full(6, tick, dtype=float), tick)
        if dropout:
            assert np.array_equal(observed[:2], previous[:2])
        previous = observed


def test_plant_builders_scale_only_declared_coefficients():
    from usv_rl.dynamics import HydroParams

    nominal = HydroParams()
    for profile, scales in unseen.PLANT_SCALES.items():
        plant = unseen.build_plant(nominal, profile)
        assert asdict(plant) == {key: val * scales.get(key, 1.0) for key, val in asdict(nominal).items()}
        assert plant.mass > 0 and plant.Iz > 0


def test_native_d12_hairpin_smoke(benchmark):
    from calibrate_phase_b import hydro_params

    snapshots, _ = wo.locked_inputs(wo.OUT, benchmark)
    hydro = hydro_params(benchmark.robustness._read_json(wo.ab.CONTRACT))
    nominal = unseen.Task(unseen.ROUTES[1], unseen.SEED_BASE, "nominal", "R0_clean",
                          wo.D12, str(snapshots[wo.D12]))
    row = unseen.run_case(nominal, hydro)
    assert row["success"] and row["solver_failures"] == 0
    assert row["monotonic_projection_window_passed"]
    assert row["nominal_path_completion_fraction"] == row["path_completion_fraction"]
    assert unseen.nominal_trackability_passed(row, unseen.MissionAcceptanceSpec())
    disturbed = unseen.Task(unseen.ROUTES[1], unseen.SEED_BASE + 15, "M3_cross_coupled",
                            "U3_gust_rtk", wo.D12, str(snapshots[wo.D12]))
    row = unseen.run_case(disturbed, hydro)
    assert row["ticks_executed"] == disturbed.route.ticks
    assert row["all_finite"] and row[wo.score.ENERGY] > 0.0
    assert row["run_completed"]
    assert row["path_completion_fraction"] == pytest.approx(min(
        1.0, row[wo.score.PROGRESS] / unseen.validate_reference(disturbed.route)["arc_length_m"],
    ))
    assert "nominal_path_completion_fraction" not in row
    assert "cte_unrecovered_030" in row


@pytest.mark.parametrize("success, monotonic, completion, passed", [
    (True, True, 0.97999, False), (True, True, 0.98, True),
    (False, True, 1.0, False), (True, False, 1.0, False),
])
def test_nominal_trackability_requires_completion_and_valid_trace(success, monotonic, completion, passed):
    row = {"success": success, "monotonic_projection_window_passed": monotonic,
           "nominal_path_completion_fraction": completion}
    assert unseen.nominal_trackability_passed(row, unseen.MissionAcceptanceSpec()) is passed
