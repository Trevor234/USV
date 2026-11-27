"""World-frame disturbance observer and Release C++ parity tests."""
from __future__ import annotations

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
    Path(__file__).resolve().parents[3] / "install/scheme_a/usv_research_safety_cpp"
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
    max_error = 0.0
    for k in range(1, 101):
        next_x = dyn.forward(x, u)
        next_x[3:] += gp + velocity_increment(hydro, wrench, x[2], DT)
        assert dob.update(x, u, next_x, gp, DT)
        expected = (1.0 - 0.85**k) * wrench
        max_error = max(max_error, np.max(np.abs(np.r_[dob.force_world, dob.moment_r] - expected)))
        np.testing.assert_allclose(
            dob.stage_velocity_residual(next_x[2], DT),
            velocity_increment(hydro, expected, next_x[2], DT), atol=1e-14, rtol=0,
        )
        x = next_x
        x[2] = 0.17 * k
    assert dob.updates == 100
    print(f"Coupled-mass tracking maximum absolute error: {max_error:.17g}")
    assert max_error < 1e-14


def test_dob_isotropic_saturation_and_reflection():
    config = WorldFrameDOBConfig(enabled=True, alpha_force=0.5, alpha_moment=0.5)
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
        )
        assert np.linalg.norm(left.force_world) == pytest.approx(7.5 if k == 0 else 8.0, abs=1e-14)
        assert left.moment_r == 2.0
    np.testing.assert_allclose(left.force_world, [4.8, -6.4], atol=1e-14, rtol=0)
    print(f"Observer reflection maximum absolute error: {max_error:.17g}")
    assert max_error < 1e-14


def test_dob_preserves_state_on_invalid_inputs_and_resets():
    disabled = WorldFrameDOB()
    x = np.zeros(6)
    u, gp = np.zeros(2), np.zeros(3)
    curr = x.copy()
    curr[4] = 0.1
    assert not disabled.update(x, u, curr, gp, DT)
    dob = WorldFrameDOB(config=WorldFrameDOBConfig(enabled=True))
    assert dob.update(x, u, curr, gp, DT)
    expected = dob.force_world
    for dt in (0.049, 0.501, np.nan, np.inf):
        assert not dob.update(x, u, curr, gp, dt)
    assert not dob.update(x, u, curr, np.array([0.0, np.nan, 0.0]), DT)
    assert dob.updates == 1
    np.testing.assert_array_equal(dob.force_world, expected)
    np.testing.assert_array_equal(dob.stage_velocity_residual(np.nan, DT), 0.0)
    np.testing.assert_array_equal(dob.stage_velocity_residual(0.0, 0.0), 0.0)
    dob.reset()
    assert dob.updates == 0
    np.testing.assert_array_equal(dob.stage_velocity_residual(0.7, DT), 0.0)


def test_dob_only_rollout_and_gp_dob_delay_are_clipped():
    config = WorldFrameDOBConfig(
        enabled=True, alpha_force=1.0, alpha_moment=1.0, max_force_n=60.0, max_innov_force_n=60.0,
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
            return {"mean": np.array([[0.10, -0.12, 0.02]]), "ood": np.array([True])}

    gp = GP()
    controller = FusionController(None, gp=gp, hydro=hydro, dob=dob)
    for dt in (DT, 0.1, 0.3):
        nominal = USVDynamicModel(dt=dt, params=hydro).forward(x, u)
        combined = (dt / DT) * gp.predict(None)["mean"][0] + dob.stage_velocity_residual(x[2], dt)
        nominal[3:] += np.clip(combined, *gp.residual_clip_bounds.T)
        np.testing.assert_array_equal(controller.predict_delayed_state(x, u, dt), nominal)
    _, ood = evaluate_gp_horizon_with_ood(gp, traj_x, traj_u, dob=dob)
    assert ood == 20


def test_world_dob_cpp_python_step_parity():
    assert CLI.is_file(), f"Build the Release DOB evaluator first: {CLI}"
    rng = np.random.default_rng(2705)
    dob = WorldFrameDOB(config=WorldFrameDOBConfig(enabled=True))
    steps, expected_wrenches, expected_residuals, expected_updates, accepted = [], [], [], [], []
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
        x = curr
        x[2] = rng.uniform(-np.pi, np.pi)
        x[3:] = rng.uniform(-0.8, 0.8, 3)

    output = subprocess.run([str(CLI)], input=json.dumps(steps), text=True, check=True, capture_output=True)
    cpp = json.loads(output.stdout)
    assert [step["updated"] for step in cpp] == accepted
    assert [step["updates"] for step in cpp] == expected_updates
    assert np.max(np.linalg.norm(np.asarray(expected_wrenches)[:, :2], axis=1)) == pytest.approx(8.0)
    assert np.max(np.abs(np.asarray(expected_wrenches)[:, 2])) == 2.0
    wrench_error = np.max(np.abs(np.array([step["wrench"] for step in cpp]) - expected_wrenches))
    residual_error = np.max(np.abs(np.array([step["residual"] for step in cpp]) - expected_residuals))
    print(f"C++/Python parity across {len(steps)} steps: wrench {wrench_error:.17g}, residual {residual_error:.17g}")
    assert max(wrench_error, residual_error) <= 1e-13
