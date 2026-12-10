import ctypes
import json
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest

import fusion_env
import fusion_solver
from fusion_controller import (
    FusionController, build_gp_rollout_guess, compute_same_basis_residual_diff,
    evaluate_gp_horizon_with_ood,
)
from fusion_solver import DEFAULT_LIB_PATH, FusionSolver, FusionSolverAbiError, FusionSolverError
from gp_model import MultiChannelSparseGP, SparseChannelGP
from usv_rl.dynamics import HydroParams


def test_resolve_default_lib_path_priority(tmp_path, monkeypatch):
    monkeypatch.setattr(
        fusion_solver, "__file__", str(tmp_path / "research/scheme_a/learning/fusion_solver.py"),
    )
    monkeypatch.delenv("USV_ACADOS_LIB", raising=False)
    lib_name = "libusv_acados_backend.so"
    local_path = tmp_path / "install/scheme_a/usv_acados/lib" / lib_name
    for var in ("AMENT_PREFIX_PATH", "COLCON_PREFIX_PATH", "CMAKE_PREFIX_PATH"):
        monkeypatch.setenv(var, str(tmp_path / var))
    assert fusion_solver.resolve_default_lib_path() == str(local_path)

    candidates = [
        tmp_path / "CMAKE_PREFIX_PATH/lib" / lib_name,
        tmp_path / "COLCON_PREFIX_PATH/usv_acados/lib" / lib_name,
        tmp_path / "AMENT_PREFIX_PATH/lib" / lib_name,
        local_path,
    ]
    for candidate in candidates:
        candidate.parent.mkdir(parents=True)
        candidate.touch()
        assert fusion_solver.resolve_default_lib_path() == str(candidate)

    override = str(tmp_path / ".." / lib_name)
    monkeypatch.setenv("USV_ACADOS_LIB", override)
    assert fusion_solver.resolve_default_lib_path() == override
    monkeypatch.setenv("USV_ACADOS_LIB", "")
    assert fusion_solver.resolve_default_lib_path() == str(local_path)


def test_mocked_legacy_solver_abi_guard(tmp_path, monkeypatch):
    from calibrate_phase_b import E2_V2
    from eval_robustness_ablation import GP_POOLED
    from horizon_ppo_v9 import HorizonFusionEnv

    lib_path = tmp_path / "legacy.so"
    lib_path.touch()
    legacy = Mock(spec=[
        "p1_fusion_create_v2", "p1_fusion_destroy", "p1_fusion_solve",
        "p1_fusion_get_prediction", "p1_fusion_set_anchor", "p1_fusion_accept",
        "p1_fusion_reset_warmstart", "p1_fusion_has_warmstart", "p1_fusion_last_error",
    ])
    legacy._name = str(lib_path)
    monkeypatch.setattr(ctypes, "CDLL", Mock(return_value=legacy))

    def create(*args):
        ctypes.cast(args[-1], ctypes.POINTER(ctypes.c_void_p))[0] = 1
        return 0

    legacy.p1_fusion_create_v2.side_effect = create
    monkeypatch.setenv("USV_ACADOS_LIB", str(lib_path))
    with pytest.raises(FusionSolverAbiError, match="p1_fusion_solve_v2") as error:
        FusionSolver(np.zeros(31), require_solve_v2=True)
    assert str(lib_path) in str(error.value)
    assert not isinstance(error.value, FusionSolverError)

    with pytest.raises(FusionSolverAbiError, match="p1_fusion_solve_v2"):
        HorizonFusionEnv(
            contract_path=E2_V2, gp_snapshot=GP_POOLED, solver_lib=str(lib_path),
            decouple_path_tangent=True,
        )
    legacy.p1_fusion_create_v2.assert_not_called()

    with FusionSolver(np.zeros(31), lib_path=str(lib_path)) as solver:
        assert solver.supports_solve_v2 is False
        with pytest.raises(FusionSolverAbiError, match="p1_fusion_solve_v2") as error:
            FusionController(solver, decouple_path_tangent=True)
        assert str(lib_path) in str(error.value)
        FusionController(solver, decouple_path_tangent=False)
        with pytest.raises(FusionSolverAbiError, match="p1_fusion_solve_v2"):
            solver.solve(
                np.zeros(6), np.zeros((6, 21)), np.zeros((3, 21)), (0.0, 0.0), 0.0,
                chi_path=np.zeros(21),
            )
    legacy.p1_fusion_solve.assert_not_called()


@pytest.fixture
def fusion_factory(tmp_path, monkeypatch):
    contract = tmp_path / "contract.json"
    contract.write_text(json.dumps({"hydro": {}}), encoding="utf-8")
    controller = Mock()
    controller.step.return_value = (
        np.array([22.0, -21.0]), {"rollout_x": np.zeros((2, 6)), "rollout_u": np.zeros((1, 2))},
    )
    monkeypatch.setattr(fusion_env, "_FUSION_IMPORTS", {
        "FusionController": Mock(return_value=controller),
        "FusionSolver": Mock(),
        "load_pooled_gp": Mock(),
    })

    def make(**kwargs):
        return fusion_env.make_fusion_env(
            {"path_type": "straight", "dt": 0.2, "d_t_max": 80.0, "reward_scale": 0.2},
            42, contract_path=contract, gp_snapshot=tmp_path / "gp.json", **kwargs,
        )()

    return make


@pytest.mark.parametrize("penalty", [-0.0004, np.nan, np.inf, -np.inf])
def test_invalid_proposal_penalty(penalty, tmp_path):
    with pytest.raises(ValueError, match="r_qpi_u0"):
        fusion_env.FusionTrackingEnv(
            r_qpi_u0=penalty, contract_path=tmp_path / "contract.json", gp_snapshot=tmp_path / "gp.json",
        )


def test_zero_penalty_matches_default_reward_and_transition(fusion_factory):
    default = fusion_factory()
    zero = fusion_factory(r_qpi_u0=0.0)
    try:
        for env in (default, zero):
            env.reset(seed=42)
        action = np.array([0.4, -0.2])
        baseline = default.step(action)
        actual = zero.step(action)
        np.testing.assert_array_equal(actual[0], baseline[0])
        assert actual[1:4] == baseline[1:4]
        assert actual[4]["q_pi_penalty"] == baseline[4]["q_pi_penalty"] == 0.0
    finally:
        default.close()
        zero.close()


@pytest.mark.parametrize("action", [np.array([0.4, -0.2]), np.array([0.0, 0.0])])
def test_quadratic_penalty_uses_rate_limited_applied_thrust(fusion_factory, action):
    weight = 0.0004
    baseline = fusion_factory()
    penalized = fusion_factory(r_qpi_u0=weight)
    try:
        for env in (baseline, penalized):
            env.reset(seed=42)
        baseline_obs, baseline_reward, baseline_terminated, baseline_truncated, _ = baseline.step(action)
        obs, reward, terminated, truncated, info = penalized.step(action)
        applied = np.array([16.0, -16.0])
        proposal = 25.0 * action
        expected_penalty = 0.2 * weight * np.sum((proposal - applied) ** 2)
        np.testing.assert_array_equal(info["applied_thrust"], applied)
        np.testing.assert_array_equal(info["q_pi"], proposal)
        np.testing.assert_array_equal(info["u0"], [22.0, -21.0])
        assert info["q_pi_penalty"] == pytest.approx(expected_penalty)
        assert reward == pytest.approx(baseline_reward - expected_penalty)
        np.testing.assert_array_equal(obs, baseline_obs)
        assert (terminated, truncated) == (baseline_terminated, baseline_truncated)
    finally:
        baseline.close()
        penalized.close()


@pytest.fixture
def residual_gp():
    channel = SparseChannelGP(
        M=1, Z_m_std=np.zeros((1, 5)), signal_std=0.5, lengthscales=np.ones(5),
        noise_std=0.05, y_std_scale=0.04, alpha_mu_phys=np.array([0.01]),
        L_m_inv=np.array([[2.0]]), L_B_inv=np.array([[0.8]]), elbo=0.0,
    )
    bounds = np.array([1.5, 0.5, 0.5, 25.0, 25.0])
    return MultiChannelSparseGP(
        snapshot_id="fusion_test", nominal_model_hash="test", x_mean=np.zeros(5),
        x_std=np.array([0.5, 0.2, 0.3, 5.0, 5.0]), feature_min=-bounds,
        feature_max=bounds, feature_q01=-bounds, feature_q99=bounds,
        ood_max_nearest_std_dist=2.0, residual_clip_bounds=np.tile([-0.35, 0.35], (3, 1)),
        channels=[channel] * 3, offline_metrics={},
    )


@pytest.mark.parametrize("use_callback", [False, True])
def test_controller_evaluates_gp_once_per_stage(residual_gp, use_callback):
    gp = Mock(wraps=residual_gp)
    gp_predict = None
    if use_callback:
        gp_predict = Mock(side_effect=lambda z: residual_gp.predict(np.asarray(z))["mean"])
    predict_spy = gp_predict if use_callback else gp.predict
    hydro = HydroParams()
    state = np.zeros(6)
    anchor = np.zeros(2)
    path = np.column_stack([np.linspace(0.0, 10.0, 41), np.zeros((41, 2))])
    prev_x = np.zeros((6, 21))
    prev_u = np.full((2, 20), 1.0)
    prev_u[:, 5:] = 20.0
    shifted = {"prev_x": prev_x, "prev_u": prev_u, "tick_shift": 1}
    solver = Mock()
    solver.solve.return_value = (np.array([0.5, 1.0]), 0.25)
    solver.get_prediction.return_value = (prev_x, prev_u)
    controller = FusionController(solver, gp=gp, hydro=hydro, gp_predict=gp_predict)

    _, diag = controller.step(state, path, None, anchor, np.zeros(2), 0.0, **shifted)
    assert predict_spy.call_count == 20
    assert diag["gp_rti_passes"] == 1
    assert diag["gp_local_approx_diff"] == 0.0
    assert diag["gp_local_approx_channel_diff"] == (0.0, 0.0, 0.0)
    assert diag["gp_local_approx_norm_diff"] == 0.0
    assert solver.solve.call_count == 1
    solver.relinearize_candidate.assert_not_called()
    assert diag["pred_x"] is prev_x and diag["pred_u"] is prev_u
    predict_spy.reset_mock()
    x, u, res, count = build_gp_rollout_guess(
        state, diag["reference"], anchor, hydro, gp, gp_predict=gp_predict, return_eval=True,
        **shifted,
    )
    assert predict_spy.call_count == 20
    ref_x, ref_u = build_gp_rollout_guess(
        state, diag["reference"], anchor, hydro, gp, gp_predict=gp_predict, **shifted,
    )
    expected, ood = evaluate_gp_horizon_with_ood(gp, ref_x, ref_u, gp_predict=gp_predict)
    if use_callback:
        assert ood == 0
    else:
        assert 0 < ood < 20
    assert diag["gp_ood_stage_count"] == count == ood
    for actual, wanted in [
        (x, ref_x), (u, ref_u), (res, expected),
        (diag["rollout_x"], ref_x), (diag["rollout_u"], ref_u), (diag["residuals"], expected),
        (solver.solve.call_args.args[2], expected),
    ]:
        np.testing.assert_allclose(actual, wanted, atol=1e-14, rtol=0)
    np.testing.assert_array_equal(res[:, -1], 0.0)
    assert compute_same_basis_residual_diff(res, expected) == (0.0, (0.0, 0.0, 0.0), 0.0)


def test_native_predictions_drive_shifted_rollout_across_env_steps(tmp_path, monkeypatch, residual_gp):
    lib = Path(DEFAULT_LIB_PATH)
    if not lib.is_file():
        pytest.skip(f"Build the native FusionSolver library at {lib}")
    contract = (
        Path(fusion_env.__file__).resolve().parents[1] / "src" / "usv_research_safety_cpp"
        / "model" / "contract_controlled_sim_energy.json"
    )
    snapshot = tmp_path / "gp.json"
    residual_gp.save(snapshot)
    env = fusion_env.FusionTrackingEnv(
        contract_path=contract, gp_snapshot=snapshot, solver_lib=str(lib), path_type="straight",
        dt=0.2, d_t_max=80.0, reward_scale=0.2,
    )
    try:
        env.reset(seed=42)
        with pytest.raises(FusionSolverError, match="no valid prediction"):
            env.solver.get_prediction()
        step = env.controller.step
        previous = None

        def check_step(state, path, profile, anchor, q_pi, lambda_pi, **kwargs):
            nonlocal previous
            u0, diag = step(state, path, profile, anchor, q_pi, lambda_pi, **kwargs)
            pred_x, pred_u = env.solver.get_prediction()
            assert pred_x.shape == (6, 21) and pred_u.shape == (2, 20)
            assert np.isfinite(pred_x).all() and np.isfinite(pred_u).all()
            np.testing.assert_array_equal(diag["pred_x"], pred_x)
            np.testing.assert_array_equal(diag["pred_u"], pred_u)
            # The native solver enforces the stage-zero state to numerical tolerance.
            np.testing.assert_allclose(pred_x[:, 0], state, atol=1e-9, rtol=0)
            np.testing.assert_array_equal(pred_u[:, 0], u0)
            if previous is None:
                assert kwargs == {"prev_x": None, "prev_u": None, "tick_shift": 0}
            else:
                assert kwargs["tick_shift"] == 1
                np.testing.assert_array_equal(kwargs["prev_x"], previous[0])
                np.testing.assert_array_equal(kwargs["prev_u"], previous[1])
                u = anchor
                for k, shifted_u in enumerate(previous[1][:, [*range(1, 20), 19]].T):
                    u = np.clip(np.clip(shifted_u, u - 16.0, u + 16.0), -25.0, 25.0)
                    np.testing.assert_allclose(diag["rollout_u"][:, k], u, atol=1e-14, rtol=0)
            previous = pred_x, pred_u
            return u0, diag

        monkeypatch.setattr(env.controller, "step", check_step)
        for _ in range(4):
            env.step(np.array([0.4, -0.2]))
        env.reset(seed=42)
        previous = None
        with pytest.raises(FusionSolverError, match="no valid prediction"):
            env.solver.get_prediction()
        env.step(np.array([0.4, -0.2]))
    finally:
        env.close()


def test_same_basis_residual_diff_uses_channel_sigmas_and_ignores_terminal_stage():
    pre = np.zeros((3, 21))
    post = pre.copy()
    assert compute_same_basis_residual_diff(pre, post) == (0.0, (0.0, 0.0, 0.0), 0.0)
    post[0, 0] = 0.03
    post[1, 8] = -0.04
    post[2, 19] = -0.025
    post[:, 20] = 1.0
    assert compute_same_basis_residual_diff(pre, post) == (0.04, (0.03, 0.04, 0.025), 2.5)


def test_gp_rti_below_tolerance_keeps_first_candidate(residual_gp):
    solver = Mock()
    solver.solve.return_value = (np.zeros(2), 0.25)
    solver.get_prediction.return_value = (np.zeros((6, 21)), np.zeros((2, 20)))
    controller = FusionController(
        solver, gp=residual_gp, hydro=HydroParams(), gp_rti_max_passes=2,
        gp_rti_relinearize_tol=0.1,
    )
    path = np.column_stack([np.linspace(0.0, 10.0, 41), np.zeros((41, 2))])
    _, diag = controller.step(np.zeros(6), path, None, np.zeros(2), np.zeros(2), 0.0)
    assert diag["gp_rti_passes"] == 1
    assert 0.0 < diag["gp_local_approx_diff"] < 0.1
    post, _ = evaluate_gp_horizon_with_ood(residual_gp, diag["pred_x"], diag["pred_u"])
    max_diff, channels, delta_norm = compute_same_basis_residual_diff(diag["residuals"], post)
    assert diag["gp_local_approx_diff"] == max_diff
    assert diag["gp_local_approx_channel_diff"] == channels
    assert diag["gp_local_approx_norm_diff"] == delta_norm > 0.0
    assert solver.solve.call_count == 1
    solver.relinearize_candidate.assert_not_called()


def test_native_gp_rti_preserves_anchor_and_reduces_model_mismatch(residual_gp):
    contract = (
        Path(fusion_env.__file__).resolve().parents[1] / "src" / "usv_research_safety_cpp"
        / "model" / "contract_controlled_sim_energy.json"
    )
    hydro = HydroParams(**json.loads(contract.read_text())["hydro"])
    state = np.array([0., 0.1, 0.04, 0.32, 0.02, -0.01])
    anchor = np.array([-21.0, -20.0])
    path = np.column_stack([np.linspace(0.0, 10.0, 41), np.zeros((41, 2))])
    q_pi = np.array([25., 25.])
    with FusionSolver.from_contract(contract) as solver:
        with pytest.raises(FusionSolverError, match="no valid prediction"):
            solver.relinearize_candidate()
        solver.set_anchor(anchor)
        controller = FusionController(
            solver, gp=residual_gp, hydro=hydro, gp_rti_max_passes=2, gp_rti_relinearize_tol=1e-6,
        )
        control, diag = controller.step(state, path, None, anchor, q_pi, 2.0)
        assert diag["gp_rti_passes"] == 2
        assert solver.has_warmstart()
        np.testing.assert_array_equal(control, diag["pred_u"][:, 0])
        np.testing.assert_allclose(control, anchor + 16.0, atol=1e-8, rtol=0)
        np.testing.assert_array_equal(controller.last_stage_residual(), diag["residuals"][:, 0])
        post, _ = evaluate_gp_horizon_with_ood(residual_gp, diag["pred_x"], diag["pred_u"])
        final_mismatch = np.max(np.abs(post[:, :20] - diag["residuals"][:, :20]))
        first_mismatch = diag["gp_local_approx_diff"]
        print(f"Native GP-RTI max residual mismatch: {first_mismatch:.17g} -> {final_mismatch:.17g}")
        assert final_mismatch < first_mismatch
