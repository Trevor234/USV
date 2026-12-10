"""World-frame extended state observer and Release C++ parity tests."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import subprocess

import numpy as np
import pytest

from fusion_controller import (
    DT, FusionController, WorldFrameDOB, WorldFrameDOBConfig, build_gp_rollout_guess,
    evaluate_gp_horizon, evaluate_gp_horizon_with_ood,
)
from usv_rl.dynamics import HydroParams, USVDynamicModel

CLI = (
    Path(__file__).resolve().parents[4] / "install/scheme_a/usv_research_safety_cpp"
    / "lib/usv_research_safety_cpp/p1_dob_eval_cli"
)
REFLECT_STATE = np.array([1, -1, -1, 1, -1, -1])
REFLECT_WRENCH = np.array([1, -1, -1])


def velocity_increment(p, wrench, psi, dt):
    mass = np.array([
        [p.mass - p.Xu_dot, 0, 0],
        [0, p.mass - p.Yv_dot, p.mass * p.xg - p.Yr_dot],
        [0, p.mass * p.xg - p.Nv_dot, p.Iz - p.Nr_dot],
    ])
    c, s = np.cos(psi), np.sin(psi)
    world_to_body = np.array([[c, s, 0], [-s, c, 0], [0, 0, 1]])
    return np.linalg.solve(mass, world_to_body @ wrench) * dt


def test_coupled_mass_tracks_world_wrench_while_heading_rotates():
    hydro = HydroParams(Yr_dot=0.8, Nv_dot=-1.0)
    dob = WorldFrameDOB(hydro, WorldFrameDOBConfig(enabled=True))
    dyn = USVDynamicModel(dt=DT, params=hydro)
    x = np.array([1.0, 2.0, -2.0, 0.7, -0.1, 0.3])
    u = np.array([4.0, 6.0])
    gp = np.array([0.018, -0.012, 0.02])
    wrench = np.array([4.0, -3.0, 0.7])
    for k in range(1, 601):
        next_x = dyn.forward(x, u)
        next_x[3:] += gp + velocity_increment(hydro, wrench, x[2], DT)
        assert dob.update(x, u, next_x, gp, DT)
        if k == 1:
            np.testing.assert_allclose(
                np.r_[dob.force_world, dob.moment_r], (1.0 - 0.85)**2 * wrench, atol=1e-14, rtol=0,
            )
        x = next_x
        x[2] = 0.17 * k
    assert dob.updates == 600
    np.testing.assert_allclose(np.r_[dob.force_world, dob.moment_r], wrench, atol=1e-8, rtol=0)
    np.testing.assert_allclose(dob.filtered_velocity(), x[3:], atol=1e-9, rtol=0)
    np.testing.assert_allclose(
        dob.stage_velocity_residual(x[2], DT), velocity_increment(hydro, wrench, x[2], DT),
        atol=1e-9, rtol=0,
    )


def test_dob_isotropic_saturation_and_reflection():
    config = WorldFrameDOBConfig(enabled=True, pole_force=0.5, pole_moment=0.5)
    hydro = HydroParams()
    left, right = WorldFrameDOB(hydro, config), WorldFrameDOB(hydro, config)
    dyn = USVDynamicModel(dt=DT, params=hydro)
    x = np.array([-1., 2., 0., 0.5, 0.1, 0.4])
    u, gp, wrench = np.array([2., 8.]), np.array([0.02, -0.01, -0.03]), np.array([30., -40., 10.])
    max_error = 0.0
    for k in range(30):
        x[2] = k * 0.21
        next_x = dyn.forward(x, u)
        next_x[3:] += gp + velocity_increment(hydro, wrench, x[2], DT)
        assert left.update(x, u, next_x, gp, DT)
        assert right.update(
            x * REFLECT_STATE, u[::-1], next_x * REFLECT_STATE, gp * REFLECT_WRENCH, DT,
        )
        max_error = max(
            max_error,
            np.max(np.abs(np.r_[left.force_world, left.moment_r] -
                          np.r_[right.force_world, right.moment_r] * REFLECT_WRENCH)),
            np.max(np.abs(left.stage_velocity_residual(x[2] + 0.2, DT) -
                          right.stage_velocity_residual(-x[2] - 0.2, DT) * REFLECT_WRENCH)),
            np.max(np.abs(left.filtered_velocity() - right.filtered_velocity() * REFLECT_WRENCH)),
        )
        assert np.linalg.norm(left.force_world) <= 8.0 + 1e-14
        assert abs(left.moment_r) <= 2.0
        if k == 0:
            np.testing.assert_allclose(left.force_world, [2.25, -3.0], atol=1e-14, rtol=0)
            assert left.moment_r == 1.0
    print(f"Observer reflection maximum absolute error: {max_error:.17g}")
    assert max_error < 1e-14


def test_dob_preserves_state_on_invalid_inputs_and_resets():
    disabled = WorldFrameDOB()
    x = np.zeros(6)
    u, gp = np.zeros(2), np.zeros(3)
    curr = x.copy()
    curr[4] = 0.1
    assert not disabled.update(x, u, curr, gp, DT)
    assert not disabled.has_velocity_estimate()
    dob = WorldFrameDOB(config=WorldFrameDOBConfig(enabled=True))
    assert not dob.update(x, u, curr, gp, 0.049)
    assert not dob.has_velocity_estimate()
    assert dob.update(x, u, curr, gp, DT)
    assert dob.has_velocity_estimate()
    expected = dob.force_world
    expected_velocity = dob.filtered_velocity()
    expected_moment = dob.moment_r
    for dt in (0.049, 0.501, np.nan, np.inf):
        assert not dob.update(x, u, curr, gp, dt)
    assert not dob.update(x, u, curr, np.array([0.0, np.nan, 0.0]), DT)
    assert dob.updates == 1
    np.testing.assert_array_equal(dob.force_world, expected)
    np.testing.assert_array_equal(dob.filtered_velocity(), expected_velocity)
    assert dob.moment_r == expected_moment
    np.testing.assert_array_equal(dob.stage_velocity_residual(np.nan, DT), 0.0)
    np.testing.assert_array_equal(dob.stage_velocity_residual(0.0, 0.0), 0.0)
    dob.reset()
    assert dob.updates == 0
    assert not dob.has_velocity_estimate()
    np.testing.assert_array_equal(dob.filtered_velocity(), 0.0)
    np.testing.assert_array_equal(dob.stage_velocity_residual(0.7, DT), 0.0)


@pytest.mark.parametrize("field", ["pole_force", "pole_moment"])
def test_enabled_dob_requires_finite_poles_strictly_inside_unit_interval(field):
    for pole in (-0.1, 0.0, 1.0, 1.1, np.inf, np.nan):
        with pytest.raises(ValueError, match="ESO configuration"):
            WorldFrameDOB(config=WorldFrameDOBConfig(enabled=True, **{field: pole}))


def test_white_velocity_noise_is_attenuated_against_finite_difference_dob():
    dob = WorldFrameDOB(config=WorldFrameDOBConfig(enabled=True))
    dyn = USVDynamicModel(dt=DT, params=dob.hydro)
    x, u, gp = np.zeros(6), np.zeros(2), np.zeros(3)
    raw_velocity = np.random.default_rng(3010).normal(0.0, 0.015, 3001)
    velocity, forces, legacy_forces = [], [], []
    legacy_force = 0.0
    for previous, current in zip(raw_velocity[:-1], raw_velocity[1:]):
        x[3] = previous
        curr = x.copy()
        curr[3] = current
        assert dob.update(x, u, curr, gp, DT)
        raw_force = (dob.hydro.mass - dob.hydro.Xu_dot) * (current - dyn.forward(x, u)[3]) / DT
        legacy_force = np.clip(0.92 * legacy_force + 0.08 * np.clip(raw_force, -15, 15), -8, 8)
        velocity.append(dob.filtered_velocity()[0])
        forces.append(dob.force_world[0])
        legacy_forces.append(legacy_force)
    velocity_ratio = np.var(velocity[100:]) / np.var(raw_velocity[101:])
    force_ratio = np.var(forces[100:]) / np.var(legacy_forces[100:])
    print(f"White noise variance ratios: velocity {velocity_ratio:.4f}, force {force_ratio:.4f}")
    assert velocity_ratio < 0.3
    assert force_ratio < 0.25


def test_dob_only_rollout_and_gp_dob_delay_are_clipped():
    config = WorldFrameDOBConfig(
        enabled=True, pole_force=0.1, pole_moment=0.1, max_force_n=60.0, max_innov_force_n=60.0,
    )
    hydro = HydroParams()
    dob = WorldFrameDOB(hydro, config)
    dyn = USVDynamicModel(dt=DT, params=hydro)
    x = np.array([0.0, 0.0, 0.3, 0.4, 0.0, 0.2])
    u = np.array([5.0, 8.0])
    disturb = dyn.forward(x, u)
    disturb[3] += 0.6
    assert dob.update(x, u, disturb, np.zeros(3), DT)
    ref = np.zeros((6, 21))
    ref[2] = np.linspace(0.3, 2.7, 21)
    ref[3], ref[5] = 0.6, 0.6
    traj_x, traj_u, residuals, ood = build_gp_rollout_guess(x, ref, u, hydro, None, dob=dob, return_eval=True)
    assert residuals[0, 0] == 0.35
    assert abs(residuals[1, 19]) > 1e-3
    assert ood == 0
    np.testing.assert_array_equal(residuals, evaluate_gp_horizon(None, traj_x, traj_u, dob=dob))
    np.testing.assert_array_equal(residuals[:, -1], 0.0)
    for k in range(20):
        expected = dyn.forward(traj_x[:, k], traj_u[:, k])
        expected[3:] += np.clip(dob.stage_velocity_residual(traj_x[2, k], DT), -0.35, 0.35)
        np.testing.assert_array_equal(traj_x[:, k + 1], expected)

    class GP:
        residual_clip_bounds = np.array([[-0.25, 0.25], [-0.08, 0.08], [-0.05, 0.05]])

        def predict(self, features):
            self.features = features.copy()
            return {"mean": np.array([[0.10, -0.12, 0.02]]), "ood": np.array([True])}

    gp = GP()
    controller = FusionController(None, gp=gp, hydro=hydro, dob=dob)
    x_in = x.copy()
    x_in[3:6] = dob.filtered_velocity()
    for dt in (DT, 0.1, 0.3):
        nominal = USVDynamicModel(dt=dt, params=hydro).forward(x_in, u)
        combined = (dt / DT) * np.array([0.10, -0.12, 0.02]) + dob.stage_velocity_residual(x_in[2], dt)
        nominal[3:] += np.clip(combined, *gp.residual_clip_bounds.T)
        np.testing.assert_array_equal(controller.predict_delayed_state(x, u, dt), nominal)
        np.testing.assert_array_equal(gp.features, [np.r_[x_in[3:6], u]])
    np.testing.assert_array_equal(x, [0.0, 0.0, 0.3, 0.4, 0.0, 0.2])
    _, ood = evaluate_gp_horizon_with_ood(gp, traj_x, traj_u, dob=dob)
    assert ood == 20


@pytest.mark.parametrize("enabled,filter_velocity,compensate", [
    (False, True, True), (True, False, True), (True, True, False),
])
def test_delay_velocity_filter_and_disturbance_compensation_are_independent(
    enabled, filter_velocity, compensate,
):
    config = WorldFrameDOBConfig(
        enabled=enabled, filter_velocity_for_mpc=filter_velocity, compensate_delay_prediction=compensate,
    )
    dob = WorldFrameDOB(config=config)
    controller = FusionController(None, hydro=dob.hydro, dob=dob)
    dyn = USVDynamicModel(dt=DT, params=dob.hydro)
    prev, u = np.zeros(6), np.zeros(2)
    curr = prev.copy()
    curr[3] = 0.1
    uninitialized = controller.observer_state(curr)
    np.testing.assert_array_equal(uninitialized, curr)
    assert not np.shares_memory(uninitialized, curr)
    assert dob.update(prev, u, curr, np.zeros(3), DT) is enabled
    x_in = curr.copy()
    if enabled and filter_velocity:
        x_in[3:] = dob.filtered_velocity()
    expected = dyn.forward(x_in, u)
    if enabled and compensate:
        expected[3:] += dob.stage_velocity_residual(x_in[2], DT)
    np.testing.assert_array_equal(controller.predict_delayed_state(curr, u), expected)


def test_world_dob_cpp_python_step_parity():
    assert CLI.is_file(), f"Build the Release DOB evaluator first: {CLI}"
    rng = np.random.default_rng(2705)
    config = replace(WorldFrameDOBConfig(), enabled=True, pole_force=0.7, pole_moment=0.65,
                     filter_velocity_for_mpc=False)
    dob = WorldFrameDOB(config=config)
    steps, expected_wrenches, expected_residuals, expected_updates, accepted = [], [], [], [], []
    expected_velocities, initialized = [], []
    x = np.array([0.0, 0.0, -2.0, 0.7, -0.04, 0.3])
    for k in range(240):
        dt = float(rng.uniform(0.05, 0.5)) if k % 11 else 0.04
        command = rng.uniform(-9.0, 12.0, 2)
        gp = rng.uniform(-0.06, 0.06, 3)
        query_psi = float(rng.uniform(-np.pi, np.pi))
        wrench = np.array([25.0, -22.0, 10.0]) if k < 40 else rng.uniform(-38.0, 38.0, 3)
        curr = USVDynamicModel(dt=dt, params=dob.hydro).forward(x, command)
        curr[3:] += gp + velocity_increment(dob.hydro, wrench, x[2], dt)
        steps.append({
            "prev": x.tolist(), "command": command.tolist(), "curr": curr.tolist(),
            "gp": gp.tolist(), "dt": dt, "query_psi": query_psi,
        })
        accepted.append(dob.update(x, command, curr, gp, dt))
        expected_updates.append(dob.updates)
        expected_wrenches.append([*dob.force_world, dob.moment_r])
        expected_residuals.append(dob.stage_velocity_residual(query_psi, dt))
        expected_velocities.append(dob.filtered_velocity())
        initialized.append(dob.has_velocity_estimate())
        x = curr
        x[2] = rng.uniform(-np.pi, np.pi)
        x[3:] = rng.uniform(-0.8, 0.8, 3)

    request = {"steps": steps, "config": {
        "enabled": config.enabled,
        "pole_force": config.pole_force, "pole_moment": config.pole_moment,
        "filter_velocity_for_mpc": config.filter_velocity_for_mpc,
    }}
    output = subprocess.run([str(CLI)], input=json.dumps(request), text=True, check=True, capture_output=True)
    cpp = json.loads(output.stdout)
    assert [step["updated"] for step in cpp] == accepted
    assert [step["updates"] for step in cpp] == expected_updates
    assert [step["has_velocity_estimate"] for step in cpp] == initialized
    assert np.max(np.linalg.norm(np.asarray(expected_wrenches)[:, :2], axis=1)) == pytest.approx(8.0)
    assert np.max(np.abs(np.asarray(expected_wrenches)[:, 2])) == 2.0
    wrench_error = np.max(np.abs(np.array([step["wrench"] for step in cpp]) - expected_wrenches))
    residual_error = np.max(np.abs(np.array([step["residual"] for step in cpp]) - expected_residuals))
    velocity_error = np.max(np.abs(np.array([step["nu_hat"] for step in cpp]) - expected_velocities))
    print(f"C++/Python parity across {len(steps)} steps: wrench {wrench_error:.17g}, "
          f"velocity {velocity_error:.17g}, residual {residual_error:.17g}")
    assert max(wrench_error, velocity_error, residual_error) <= 1e-13
