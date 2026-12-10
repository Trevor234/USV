"""Unit and native integration tests for the paired robustness evaluator."""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import asdict, replace
import json
import math
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

import eval_robustness_ablation as robustness
from calibrate_phase_b import E2_V2
from fusion_controller import (
    FusionController, WorldFrameDOB, WorldFrameDOBConfig, build_frozen_reference, build_gp_rollout_guess,
)
from eval_robustness_ablation import (
    ARMS, CONTRACT, DEFAULT_LIB_PATH, DT, GP_POOLED, REGIMES, SPLIT_MANIFEST, TICK_NS,
    ExternalWrenchProfile, FusionSolver, FusionSolverError, HydroParams, NavigationNoiseModel,
    USVDynamicModel, forward_with_wrench,
)
from los_pid_controller import LosPidController

V7_ARM = "gp_v7_v6_s4dr_l005_none"
STATE_REFLECTION = np.array([1, -1, -1, 1, -1, -1])


def test_forward_with_wrench_zero_matches_usv_dynamic_model():
    rng = np.random.default_rng(705)
    zero = ExternalWrenchProfile.from_preset("W0", 705)
    for _ in range(100):
        dyn = USVDynamicModel(params=HydroParams().perturbed(rng, 0.25))
        state = rng.uniform(-2.0, 2.0, size=6)
        state[2] = rng.uniform(-math.tau, math.tau)
        thrust = rng.uniform(-25.0, 25.0, size=2)
        expected = dyn.forward(state, thrust)
        np.testing.assert_array_equal(forward_with_wrench(dyn, state, thrust, None, 1.3), expected)
        actual = forward_with_wrench(dyn, state, thrust, zero, 1.3)
        assert np.max(np.abs(actual - expected)) < 1e-14


def test_forward_with_wrench_samples_every_rk4_stage():
    dyn = USVDynamicModel()
    calls = []

    class StageWrench:
        def body_wrench(self, t_s, psi):
            calls.append((t_s, psi))
            return np.array([t_s, 0.0, 0.0])

    state = np.array([0.0, 0.0, 0.2, 0.0, 0.0, 0.5])
    forward_with_wrench(dyn, state, np.zeros(2), StageWrench(), 1.5)
    h = dyn.dt / dyn.rk4_substeps
    expected_times = [
        1.5 + (step + stage) * h for step in range(dyn.rk4_substeps) for stage in (0, 0.5, 0.5, 1)
    ]
    times, headings = np.asarray(calls).T
    np.testing.assert_allclose(times, expected_times, atol=1e-15, rtol=0)
    assert headings[0] == state[2]
    assert headings[1] == pytest.approx(state[2] + h * 0.5 * state[5])
    assert headings[-1] > headings[0]


@pytest.mark.parametrize(
    ("psi", "expected"),
    [(0, (3, 4)), (math.pi / 2, (4, -3)), (math.pi, (-3, -4)), (-math.pi / 2, (-4, 3))],
)
def test_external_wrench_world_to_body_rotation(psi, expected):
    zero = ExternalWrenchProfile.from_preset("W0", 7)
    wrench = replace(zero, theta0=math.atan2(4, 3), F0=5, b_r=0.125)
    fx, fy = wrench.world_force(3.1)
    np.testing.assert_allclose([fx, fy], [3, 4], atol=1e-15, rtol=0)
    actual = wrench.body_wrench(3.1, psi)
    np.testing.assert_allclose(actual, [*expected, 0.125], atol=1e-15, rtol=0)
    assert actual.dtype == np.float64
    assert np.dot(actual[:2], actual[:2]) == pytest.approx(fx * fx + fy * fy, abs=1e-14)


def test_deterministic_pairing_and_orthogonality():
    seed, ticks = 3010, 37
    times = np.arange(ticks) * DT
    headings = np.linspace(-math.pi, math.pi, ticks)

    def realizations(regime, episode_seed):
        wrench_level, noise_level = REGIMES[regime]
        wrench = ExternalWrenchProfile.from_preset(wrench_level, episode_seed)
        noise = NavigationNoiseModel.from_preset(noise_level, episode_seed, ticks)
        wrench_rows = np.stack([wrench.body_wrench(t, psi) for t, psi in zip(times, headings)])
        return wrench_rows, noise.eta_sequence

    combined_wrench, combined_noise = realizations("R4_combined_nominal", seed)
    assert combined_noise.shape == (ticks, 6)
    for _ in ARMS:
        repeated_wrench, repeated_noise = realizations("R4_combined_nominal", seed)
        np.testing.assert_array_equal(combined_wrench, repeated_wrench)
        np.testing.assert_array_equal(combined_noise, repeated_noise)
    wrench_only, no_noise = realizations("R1_wrench_mod", seed)
    no_wrench, noise_only = realizations("R3_noise_rtk", seed)
    np.testing.assert_array_equal(combined_wrench, wrench_only)
    np.testing.assert_array_equal(combined_noise, noise_only)
    np.testing.assert_array_equal(no_noise, np.zeros((ticks, 6)))
    np.testing.assert_array_equal(no_wrench, np.zeros((ticks, 3)))
    different_wrench, different_noise = realizations("R4_combined_nominal", seed + 1)
    assert not np.array_equal(combined_wrench, different_wrench)
    assert not np.array_equal(combined_noise, different_noise)
    harsh_wrench, harsh_noise = realizations("R5_combined_harsh", seed)
    assert not np.array_equal(harsh_wrench, combined_wrench)
    assert not np.array_equal(harsh_noise, combined_noise)

    wrench = ExternalWrenchProfile.from_preset("W1", seed)
    mirrored = wrench.mirrored()
    for time, heading in zip(times, headings):
        np.testing.assert_array_equal(mirrored.body_wrench(time, -heading),
                                      wrench.body_wrench(time, heading) * [1, -1, -1])

    noise = NavigationNoiseModel.from_preset("N1", seed, ticks)
    state = np.array([0.3, 0.5, math.pi + 0.2, 0.3, -0.2, 0.1])
    original = state.copy()
    actual = noise.corrupt(state, 3)
    np.testing.assert_array_equal(state, original)
    assert not np.shares_memory(actual, state)
    expected = original + combined_noise[3]
    expected[2] -= math.tau
    assert -math.pi < actual[2] <= math.pi
    np.testing.assert_allclose(actual, expected, atol=1e-15, rtol=0)
    state[2] = -math.pi
    assert NavigationNoiseModel.from_preset("N0", seed).corrupt(state, 0)[2] == math.pi


def test_controller_cannot_see_ground_truth_state(monkeypatch):
    ep = {
        "episode_name": "spy", "seed": 3010, "maneuver": "straight",
        "cruise_speed": 0.7, "plant_model_file": "spy-actual-plant.json",
    }
    nominal = HydroParams()
    plant = replace(nominal, mass=nominal.mass * 1.2)
    read_json = robustness._read_json

    def read_trial_input(path):
        if path == Path(ep["plant_model_file"]):
            return {"plant_actual": asdict(plant)}
        return {**read_json(path), "hydro": asdict(nominal)}

    monkeypatch.setattr(robustness, "_read_json", read_trial_input)
    monkeypatch.setattr(robustness, "_pooled_gp", lambda _: object())
    odometry, targets, receipts, metric_inputs, solver_updates = [], [], [], [], []
    metric_function = robustness.path_polyline_metrics
    raw = np.array([[40, -40], [40, -40], [0, 0], [0, 0]])
    command_sequence = np.array([[0, 0], [16, -16], [25, -25], [9, -9], [0, 0]])

    class SpyEngine:
        def __init__(self, **_):
            self.sim_ns = None

        def on_reference(self, path, profile):
            assert path.shape[0] == profile.shape[0]

        def on_clock(self, sim_ns):
            self.sim_ns = sim_ns

        def on_odom(self, sim_ns, state):
            assert sim_ns == self.sim_ns
            odometry.append(state.copy())

        def on_plant_receipt(self, **receipt):
            receipts.append({**receipt, "thrust_n": receipt["thrust_n"].copy()})

        def evaluate(self, steady_now_ns):
            assert steady_now_ns == self.sim_ns
            return SimpleNamespace(valid=self.sim_ns != TICK_NS, q_pi=(3.0, 5.0))

    class SpySolver:
        @classmethod
        def from_contract(cls, path):
            assert path == CONTRACT
            return cls()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def set_anchor(self, anchor):
            solver_updates.append(("set_anchor", tuple(anchor)))

    rollout_x, rollout_u = np.zeros((6, 21)), np.zeros((2, 20))
    pred_x, pred_u = np.ones((6, 21)), np.ones((2, 20))

    class SpyController:
        def __init__(self, solver, *, hydro, **_):
            assert hydro == nominal

        def predict_delayed_state(self, x_obs, u_held, dt):
            return USVDynamicModel(dt=dt, params=nominal).forward(x_obs, u_held)

        def step(self, state, path, profile, *, anchors, q_pi, lambda_pi, prev_x, prev_u, tick_shift):
            tick = len(targets)
            targets.append(state.copy())
            np.testing.assert_array_equal(anchors, command_sequence[tick])
            if tick in (0, 3):
                assert prev_x is None and prev_u is None and tick_shift == 0
            elif tick == 1:
                assert prev_x is pred_x and prev_u is pred_u and tick_shift == 1
            else:
                assert prev_x is rollout_x and prev_u is rollout_u and tick_shift == 1
            if tick == 1:
                assert q_pi == (0.0, 0.0) and lambda_pi == 0.0
            else:
                assert q_pi == (3.0, 5.0) and lambda_pi == ARMS[V7_ARM].lambda_pi
            if tick == 2:
                # The fallback can only bring the held thrusts 16 N closer to zero.
                raise FusionSolverError("injected solve failure")
            diag = {"solver_ms": 1.0}
            if tick < 2:
                diag.update(rollout_x=rollout_x, rollout_u=rollout_u)
            if tick == 0:
                diag.update(pred_x=pred_x, pred_u=pred_u)
            return raw[tick], diag

        def commit(self, applied):
            solver_updates.append(("commit", tuple(applied)))

        def reset_warmstart(self):
            solver_updates.append(("reset_warmstart",))

    def spy_metrics(states, path, profile_uvr):
        metric_inputs.append(states.copy())
        return metric_function(states, path, profile_uvr)

    monkeypatch.setattr(robustness, "ProposalEngine", SpyEngine)
    monkeypatch.setattr(robustness, "FusionSolver", SpySolver)
    monkeypatch.setattr(robustness, "FusionController", SpyController)
    monkeypatch.setattr(robustness, "path_polyline_metrics", spy_metrics)

    outputs, first_inputs = [], []
    for regime in ("R0_clean", "R3_noise_rtk"):
        for records in (odometry, targets, receipts, metric_inputs, solver_updates):
            records.clear()
        run = robustness.run_robustness_episode(ep, V7_ARM, regime, ticks=4, keep_trajectory=True)
        outputs.append(run)
        first_inputs.append((odometry[0].copy(), targets[0].copy()))
        assert run["solver_failures"] == 1
        assert run["first_solver_error"] == "injected solve failure"
        assert run["ppo_active_pct"] == 75.0
        assert not run["success"]
        np.testing.assert_array_equal(run["u_exec"], command_sequence[:-1])
        assert solver_updates == [
            ("commit", tuple(command_sequence[1])),
            ("commit", tuple(command_sequence[2])),
            ("reset_warmstart",),
            ("set_anchor", tuple(command_sequence[3])),
            ("commit", tuple(command_sequence[4])),
        ]

        starts = np.vstack([np.zeros(6), run["states_end"][:-1]])
        noise_model = NavigationNoiseModel.from_preset(REGIMES[regime][1], ep["seed"], 4)
        for tick, (start, held) in enumerate(zip(starts, run["u_exec"])):
            obs = noise_model.corrupt(start, tick)
            np.testing.assert_array_equal(odometry[tick], obs)
            nominal_dyn = USVDynamicModel(dt=DT, params=nominal)
            np.testing.assert_array_equal(targets[tick], nominal_dyn.forward(obs, held))
            actual_dyn = USVDynamicModel(dt=DT, params=plant)
            np.testing.assert_array_equal(run["states_end"][tick], actual_dyn.forward(start, held))
        for tick, receipt in enumerate(receipts, 1):
            assert {k: v for k, v in receipt.items() if k != "thrust_n"} == {
                "schema_version": "p1-plant-receipt-v3", "disposition": "ok", "execution_index": tick,
                "state_sample_sim_ns": (tick - 1) * TICK_NS, "planned_window_end_sim_ns": tick * TICK_NS,
                "clock_epoch": 0,
            }
            np.testing.assert_array_equal(receipt["thrust_n"], run["u_exec"][tick - 1])
        assert len(receipts) == 3 and len(metric_inputs) == 1
        np.testing.assert_array_equal(metric_inputs[0], run["states_end"])

    for clean_input, noisy_input in zip(*first_inputs):
        np.testing.assert_array_equal(clean_input, np.zeros(6))
        assert not np.array_equal(clean_input, noisy_input)
    np.testing.assert_array_equal(outputs[0]["states_end"], outputs[1]["states_end"])
    assert outputs[0]["cross_track_rmse_m"] == outputs[1]["cross_track_rmse_m"]


class _ProjectedGP:
    def __init__(self, gp):
        self.gp = gp

    def predict(self, features):
        reflected = features[:, [0, 1, 2, 4, 3]] * [1, -1, -1, 1, 1]
        prediction = self.gp.predict(np.concatenate((features, reflected), axis=0))
        mean, mirror_mean = np.split(prediction["mean"], 2)
        ood, mirror_ood = np.split(prediction["ood"], 2)
        return {"mean": 0.5 * (mean + mirror_mean * [1, -1, -1]), "ood": ood | mirror_ood}


class _MirrorToleranceError(AssertionError):
    """Only a measured reflection mismatch qualifies as the expected failure."""


@pytest.fixture
def native_v7():
    pytest.importorskip("onnxruntime")
    arm = ARMS[V7_ARM]
    for path in (Path(DEFAULT_LIB_PATH), arm.onnx, arm.manifest, GP_POOLED, CONTRACT, SPLIT_MANIFEST):
        if not path.is_file():
            pytest.skip(f"Native v7 replay needs {path}")
    try:
        with FusionSolver.from_contract(CONTRACT):
            pass
    except FusionSolverError as exc:
        if isinstance(exc.__cause__, OSError):
            pytest.skip(f"Native solver unavailable. Add /home/trevor/acados/lib to LD_LIBRARY_PATH: {exc}")
        raise


@pytest.mark.parametrize("project_gp", [
    pytest.param(False, id="frozen-pooled-gp", marks=pytest.mark.xfail(
        strict=True, raises=_MirrorToleranceError,
        reason="The frozen pooled GP is measurably asymmetric under port/starboard reflection",
    )),
    pytest.param(True, id="reflection-projected-gp"),
    pytest.param("native", id="native-symmetrized-smooth-gp"),
    pytest.param("native-dob", id="native-symmetrized-smooth-gp-and-dob"),
])
def test_z2_mirror_symmetry_under_wrench(project_gp, native_v7, monkeypatch):
    if project_gp in ("native", "native-dob"):
        monkeypatch.setitem(
            ARMS, V7_ARM, replace(ARMS[V7_ARM], symmetrize_z2=True, smooth_ood=True),
        )
    elif project_gp:
        # Isolate the wrench, v7 proposal and native solver while retaining GP residuals.
        projected = _ProjectedGP(robustness._pooled_gp(GP_POOLED))
        monkeypatch.setattr(robustness, "_pooled_gp", lambda _: projected)

    calibration_case = next(ep for ep in robustness._read_json(SPLIT_MANIFEST)["episodes"]
                            if ep["split"] == "calibration" and ep["maneuver"] == "right_turn")
    episode = {**calibration_case, "maneuver": "left_turn"}
    wrench = ExternalWrenchProfile.from_preset("W1", episode["seed"])
    dob_config = WorldFrameDOBConfig(enabled=True) if project_gp == "native-dob" else None
    left = robustness.run_robustness_episode(
        episode, V7_ARM, "R1_wrench_mod", ticks=25, wrench=wrench, keep_trajectory=True, dob_config=dob_config,
    )
    right = robustness.run_robustness_episode(
        {**episode, "maneuver": "right_turn"}, V7_ARM, "R1_wrench_mod", ticks=25,
        wrench=wrench.mirrored(), keep_trajectory=True, dob_config=dob_config,
    )
    for run in (left, right):
        assert run["solver_failures"] == 0
        assert run["ticks_executed"] == 25
        assert run["ppo_active_pct"] == 100.0
        assert run["success"]

    thrust_error = float(np.max(np.abs(left["u_exec"] - right["u_exec"][:, ::-1])))
    state_errors = np.max(np.abs(left["states_end"] - right["states_end"] * STATE_REFLECTION), axis=0)
    if dob_config is not None:
        print(f"Native GP+DOB closed-loop reflection: thrust {thrust_error:.17g}, "
              f"state {np.max(state_errors):.17g}")
        assert max(thrust_error, np.max(state_errors)) < 1e-10
    if thrust_error >= 1e-4 or np.max(state_errors) >= 1e-6:
        raise _MirrorToleranceError(
            f"max swapped thrust error = {thrust_error:.9g} N; "
            f"max reflected state errors [x,y,psi,u,v,r] = {state_errors}"
        )


def test_z2_gp_dob_rollout_feedback_is_exact_under_mirrored_turn_and_wrench():
    gp = robustness._pooled_gp(GP_POOLED)
    contract = robustness._read_json(CONTRACT)
    hydro = HydroParams(**contract["hydro"])
    episode = {"maneuver": "left_turn", "seed": 3010, "cruise_speed": 0.6}
    path, profile = robustness._reference(episode, ticks=25)
    wrench = ExternalWrenchProfile.from_preset("W2", episode["seed"])
    gp_options = {"symmetrize_z2": True, "smooth_ood": True}
    nominal = USVDynamicModel(dt=DT, params=hydro)

    def run(path, profile, wrench):
        dob = WorldFrameDOB(hydro, WorldFrameDOBConfig(enabled=True))
        controller = FusionController(None, gp=gp, hydro=hydro, dob=dob, **gp_options)
        state, held = np.zeros(6), np.zeros(2)
        states, controls, corrections = [], [], []
        for tick in range(25):
            x_gp = controller.observer_state(state)
            target = controller.predict_delayed_state(state, held)
            ref = build_frozen_reference(target, path, profile, projection_mode="polyline_time")
            _, commands, combined, _ = build_gp_rollout_guess(
                target, ref, held, hydro, gp, dob=dob, return_eval=True, **gp_options,
            )
            next_state = forward_with_wrench(nominal, state, held, wrench, t0_s=tick * DT)
            assert dob.update(state, held, next_state, controller.gp_step_residual(x_gp, held), DT)
            states.append(next_state)
            controls.append(held)
            corrections.append(combined)
            state, held = next_state, commands[:, 0]
        assert dob.updates == 25
        assert np.linalg.norm(dob.force_world) > 0.1
        return np.asarray(states), np.asarray(controls), np.asarray(corrections)

    left = run(path, profile, wrench)
    right = run(path * [1, -1, -1], profile * [1, 1, -1, 1], wrench.mirrored())
    state_error = np.max(np.abs(left[0] - right[0] * STATE_REFLECTION))
    thrust_error = np.max(np.abs(left[1] - right[1][:, ::-1]))
    correction_error = np.max(np.abs(left[2] - right[2] * np.array([1, -1, -1])[None, :, None]))
    print(f"GP+DOB rollout feedback reflection: state {state_error:.17g}, "
          f"thrust {thrust_error:.17g}, residual {correction_error:.17g}")
    assert max(state_error, thrust_error, correction_error) < 1e-14


@pytest.mark.parametrize("cruise_speed", [0.62, None])
def test_los_pid_is_exactly_equivariant(cruise_speed):
    path = np.array([[0, 0, 0], [1, 0, 0], [1, 0, 0], [2, 1, 0.8], [2, 2, 1.6]], dtype=float)
    profile = np.array([[0.4, 0, 0], [0.6, 0, 0], [0.6, 0, 0], [0.8, 0, 0.7], [0.5, 0, 0.3]])
    options = dict(d_thruster=0.25, dt=DT, thrust_limit=25.0, thrust_rate=80.0)
    left = LosPidController(path, profile, cruise_speed, **options)
    right = LosPidController(path * [1, -1, -1], profile * [1, -1, -1], cruise_speed, **options)
    observations = [
        [0, 0, 0, 0, 0, 0], [0.55, 0.2, 0.1, 0.3, 0.1, -0.15],
        [1.7, 0.9, 0.75, 0.5, -0.2, 0.2], [1.1, 1.9, -0.5, 0.55, 0.1, -0.1],
        [2, 2, 1.6, 0.55, 0.0, 0.1], [2.0, 2.5, math.pi / 2, 0.6, -0.1, 0.0],
    ]
    held = np.zeros(2)
    for obs in map(np.array, observations):
        before = left.s_proj
        raw = left.step(obs, held)
        np.testing.assert_array_equal(right.step(obs * STATE_REFLECTION, held[::-1]), raw[::-1])
        assert left.s_proj == right.s_proj >= before
        assert left.int_e_u == right.int_e_u
        assert left.int_e_r == -right.int_e_r
        held, _ = robustness.apply_thrust_limits(held, raw, 25.0, 80.0, DT)


def test_los_pid_surge_yaw_allocation_and_anti_windup():
    path = np.array([[0, 0, 0], [2, 0, 0]], dtype=float)
    controller = LosPidController(
        path, np.zeros((2, 4)), 0.5, d_thruster=0.25, dt=DT, thrust_limit=25.0, thrust_rate=80.0,
        k_u=10.0, k_iu=5.0, k_r=4.0, k_ir=2.0, k_dr=0.0,
    )
    np.testing.assert_array_equal(controller.step(np.zeros(6), np.zeros(2)), [2.75, 2.75])
    offset = np.array([0, 0.4, 0, 0.5, 0, 0.0])
    raw = controller.step(offset, np.zeros(2))
    assert raw[0] > raw[1]  # Port-positive cross-track error requests negative yaw.
    assert sum(raw) == pytest.approx(0.5)
    for _ in range(100):
        controller.step(np.array([0, 0, 0, -10, 0, 10]), np.zeros(2))
    assert controller.int_e_u == 0.5
    assert abs(controller.int_e_r) < 1.0


def test_los_pid_delayed_loop_only_reads_observations(monkeypatch):
    ep = {"episode_name": "spy", "seed": 2110, "maneuver": "straight", "cruise_speed": 0.7}
    wrench = ExternalWrenchProfile.from_preset("W2", ep["seed"])
    plant_inputs, controller_inputs = [], []
    noise = NavigationNoiseModel.from_preset("N2", ep["seed"], 4)

    class SpyLos:
        def __init__(self, path, profile, cruise, **kwargs):
            assert len(path) == len(profile)
            assert cruise == 0.7
            assert kwargs["d_thruster"] == 0.25

        def step(self, x_obs, u_held):
            controller_inputs.append((x_obs.copy(), u_held.copy()))
            return np.array([40.0, -40.0])

    def plant_step(plant, truth, held, profile, t0_s):
        assert profile is wrench
        plant_inputs.append((truth.copy(), held.copy()))
        return truth + np.array([0.1, 0.01, 0.0, 0.005, 0.0, 0.0])

    def unexpected_solver(_):
        pytest.fail("LOS control must not instantiate the NMPC solver")

    monkeypatch.setattr(robustness, "LosPidController", SpyLos)
    monkeypatch.setattr(robustness, "forward_with_wrench", plant_step)
    monkeypatch.setattr(robustness.FusionSolver, "from_contract", unexpected_solver)
    run = robustness.run_robustness_episode(
        ep, "tuned_los_pid", "R5_combined_harsh", ticks=4, wrench=wrench, plant_profile="nominal",
        keep_trajectory=True,
    )
    expected_thrust = np.array([[0, 0], [16, -16], [25, -25], [25, -25]])
    np.testing.assert_array_equal(run["u_exec"], expected_thrust)
    assert run["solver_ms_mean"] is None and run["solver_failures"] == 0
    for tick, ((truth, executed), (obs, held)) in enumerate(zip(plant_inputs, controller_inputs, strict=True)):
        assert not np.array_equal(obs, truth)
        np.testing.assert_array_equal(obs, noise.corrupt(truth, tick))
        np.testing.assert_array_equal(held, executed)


@pytest.mark.parametrize("arm_name", ["dob_nmpc", "gp_dob_nmpc"])
@pytest.mark.parametrize("mode", ["nominal", "negative_combination"])
@pytest.mark.parametrize("filter_velocity", [True, False])
def test_dob_uses_consecutive_observations_and_applied_commands(arm_name, mode, filter_velocity, monkeypatch):
    ep = {"episode_name": "dob-loop", "seed": 2110, "maneuver": "right_turn", "cruise_speed": 0.7}
    nominal = HydroParams(**robustness._read_json(CONTRACT)["hydro"])
    gp = object()
    arm = replace(ARMS[arm_name], dob_filter_velocity=filter_velocity)
    plant_inputs, updates, predictions, observers = [], [], [], []
    mock_residual = np.array([0.002, -0.001, 0.003]) if arm.gp else np.zeros(3)

    class SpyDOB(WorldFrameDOB):
        def __init__(self, hydro, config):
            super().__init__(hydro, config)
            assert hydro == nominal
            assert (config.pole_force, config.pole_moment) == (arm.dob_pole_force, arm.dob_pole_moment)
            assert config.filter_velocity_for_mpc is arm.dob_filter_velocity
            observers.append(self)

        def update(self, prev, control, curr, residual, dt):
            updates.append((prev.copy(), control.copy(), curr.copy(), residual.copy()))
            updated = super().update(prev, control, curr, residual, dt)
            assert updated
            return updated

    class SpyController(FusionController):
        def __init__(self, solver, **kwargs):
            super().__init__(solver, **kwargs)
            assert self.gp is (gp if arm.gp else None)
            assert self.dob is observers[-1] and self.dob.updates == 0
            assert self.symmetrize_z2 is arm.gp and self.smooth_ood is arm.gp
            assert self.gp_rti_max_passes == arm.gp_rti_max_passes

        def gp_step_residual(self, x, u):
            return mock_residual + (0.01 * x[3:6] if arm.gp else 0.0)

        def predict_delayed_state(self, obs, held, dt):
            assert dt == DT and self.dob.updates == len(predictions)
            eso_in = obs.copy()
            if self.dob.has_velocity_estimate():
                eso_in[3:6] = self.dob.filtered_velocity()
            mpc_in = eso_in if filter_velocity else obs
            predictions.append((mpc_in.copy(), eso_in, held.copy()))
            return super().predict_delayed_state(obs, held, dt)

        def step(self, state, *args, **kwargs):
            obs, _, held = predictions[-1]
            predicted = USVDynamicModel(dt=DT, params=nominal).forward(obs, held)
            predicted[3:] += self.gp_step_residual(obs, held) + self.dob.stage_velocity_residual(obs[2], DT)
            np.testing.assert_array_equal(state, predicted)
            return np.array([40.0, 40.0]), {"solver_ms": 0.1}

        def commit(self, executed_anchor):
            pass

    def plant_step(plant, truth, held, wrench, t0_s):
        values = asdict(nominal)
        if mode == "negative_combination":
            values.update(mass=nominal.mass * 0.95, Xu=nominal.Xu * 0.90, Xuu=nominal.Xuu * 0.90,
                          Nr=nominal.Nr * 0.90, Nrr=nominal.Nrr * 0.90)
        assert plant.params == HydroParams(**values)
        plant_inputs.append(truth.copy())
        return forward_with_wrench(plant, truth, held, wrench, t0_s)

    monkeypatch.setattr(robustness.FusionSolver, "from_contract", lambda _: nullcontext())
    monkeypatch.setattr(robustness, "_pooled_gp", lambda _: gp)
    monkeypatch.setattr(robustness, "FusionController", SpyController)
    monkeypatch.setattr(robustness, "WorldFrameDOB", SpyDOB)
    monkeypatch.setattr(robustness, "forward_with_wrench", plant_step)
    for _ in range(2):
        plant_inputs.clear()
        updates.clear()
        predictions.clear()
        run = robustness.run_robustness_episode(
            ep, arm_name, "R5_combined_harsh", ticks=4, plant_profile=mode, keep_trajectory=True, arm_override=arm,
        )
        assert run["success"] and run["plant_profile"] == mode
        assert len(updates) == 3 and observers[-1].updates == 3
        noise = NavigationNoiseModel.from_preset("N2", ep["seed"], 4)
        for tick, (prev, control, curr, residual) in enumerate(updates):
            np.testing.assert_array_equal(prev, noise.corrupt(plant_inputs[tick], tick))
            np.testing.assert_array_equal(control, run["u_exec"][tick])
            np.testing.assert_array_equal(curr, noise.corrupt(plant_inputs[tick + 1], tick + 1))
            _, eso_in, held = predictions[tick]
            np.testing.assert_array_equal(held, control)
            np.testing.assert_array_equal(residual, mock_residual + (0.01 * eso_in[3:6] if arm.gp else 0.0))
    assert observers[0] is not observers[1]


@pytest.mark.parametrize("mode", ["nominal", "negative_combination"])
def test_plant_profile_cli_records_applied_mode(mode, tmp_path):
    assert robustness.main([
        "--split", "calibration", "--out", str(tmp_path), "--plant-profile", mode, "--arms", "tuned_los_pid",
        "--seeds", "0", "--workers", "1", "--smoke", "--ticks", "4",
    ]) == 0
    summary = robustness._read_json(tmp_path / "robustness_summary.json")
    assert summary["metadata"]["plant_profile_mode"] == mode
    scales = robustness.NEGATIVE_PLANT_SCALES if mode == "negative_combination" else {}
    assert summary["metadata"]["plant_parameter_scales"] == scales
    episode, = summary["runs"]
    assert episode["plant_profile"] == mode
    assert episode["plant_model_file"] is None
    assert episode["success"]


def test_energy_v2_contract_runs_native_solver_and_cli(tmp_path):
    if not Path(DEFAULT_LIB_PATH).is_file():
        pytest.skip("native acados solver is unavailable")
    contract = json.loads(E2_V2.read_text(encoding="utf-8"))
    with FusionSolver.from_contract(E2_V2) as solver:
        ref = np.zeros((6, 21))
        ref[0] = np.arange(21) * contract["cruise_speed"] * DT
        ref[3] = contract["cruise_speed"]
        control, _ = solver.solve(np.zeros(6), ref, np.zeros((3, 21)), np.zeros(2), 0.0)
    assert np.isfinite(control).all()
    assert robustness.main([
        "--split", "calibration", "--out", str(tmp_path), "--contract", str(E2_V2),
        "--arms", "nominal_nmpc", "--seeds", "0", "--workers", "1", "--smoke", "--ticks", "4",
    ]) == 0
    doc = robustness._read_json(tmp_path / "robustness_summary.json")
    assert doc["metadata"]["artifacts"]["contract"] == {
        "path": str(E2_V2), "sha256": robustness.sha256_file(E2_V2),
    }
    episode, = doc["runs"]
    assert episode["success"]
    assert episode["signed_surge_error_mps"] < 0.0
