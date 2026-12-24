"""Unit & parity tests for Phase D (v9) horizon PPO env, Z2 equivariance, and JSON snapshot."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from textwrap import dedent
from unittest.mock import DEFAULT, Mock

import numpy as np
import pytest
from stable_baselines3 import PPO
from stable_baselines3.common.vec_env import DummyVecEnv
import torch

from calibrate_phase_b import E2_V2
from eval_robustness_ablation import GP_POOLED, REGIMES
from fusion_controller import (
    DT, N_HORIZON, DualHypothesisGpTrustGate, FusionController, HorizonShapingAction,
    HorizonShapingConfig, WorldFrameDOB, WorldFrameDOBConfig, mirror_horizon_action_z2,
    build_frozen_reference, wrap_angle,
)
from fusion_solver import DEFAULT_LIB_PATH, FusionSolverAbiError, FusionSolverError

CONTRACT = E2_V2
from horizon_ppo_v9 import (
    ACTION_V9_DIM,
    ACTION_V9_PARITY,
    C02_TRUST_CONFIG,
    D12SK_LEAD_S,
    D12SK_RHO_ESO,
    D12SK_STAGE_KAPPA_GAIN,
    D12_LEAD_S,
    D12_RHO_ESO,
    DEFAULT_FROZEN_LEAD_S,
    DEFAULT_HORIZON_V9_CONFIG,
    EquivariantHorizonPolicy,
    HorizonFusionEnv,
    HorizonPolicySnapshot,
    LOCKED_WF_ESO_CONFIG,
    OBS_V3_DIM,
    SymmetricVecNormalizeV3,
    action_v9_to_horizon,
    analytic_d12_base,
    analytic_d12sk_base,
    canonicalize_se2_v3_np,
    compose_observation_v3,
    export_horizon_policy_snapshot,
    mirror_obs_v3_np,
)
from ppo_proposal_node import reference_arcs_and_curvature
from usv_rl.dynamics import HydroParams


def test_horizon_fusion_env_2a_default_native_solver_in_subprocess():
    learning_dir = Path(__file__).resolve().parent
    worktree = learning_dir.parents[2]
    child_env = os.environ.copy()
    child_env.pop("USV_ACADOS_LIB", None)
    child_env["PYTHONPATH"] = os.pathsep.join(
        filter(None, (str(learning_dir), child_env.get("PYTHONPATH")))
    )
    script = dedent("""\
        from dataclasses import replace
        from pathlib import Path

        import numpy as np

        from calibrate_phase_b import E2_V2
        from eval_robustness_ablation import GP_POOLED
        from horizon_ppo_v9 import ACTION_V9_DIM, DEFAULT_HORIZON_V9_CONFIG, HorizonFusionEnv

        env = HorizonFusionEnv(
            contract_path=E2_V2,
            gp_snapshot=GP_POOLED,
            horizon_config=replace(
                DEFAULT_HORIZON_V9_CONFIG, yaw_rate_consistency_mode="derived_from_psi",
            ),
            decouple_path_tangent=True,
        )
        try:
            expected_dir = Path.cwd() / "install/scheme_a/usv_acados/lib"
            loaded_path = env.solver.lib_path.resolve()
            assert str(loaded_path).startswith(f"{expected_dir}/"), loaded_path
            env.reset(seed=42)
            for tick in range(3):
                _, _, _, _, info = env.step(np.zeros(ACTION_V9_DIM, dtype=np.float32))
                assert info["solver_ok"] is True, (tick, info)
                assert info["solver_failures"] == 0, (tick, info)
        finally:
            env.close()
    """)
    proc = subprocess.run(
        [sys.executable, "-c", script], cwd=worktree, env=child_env,
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_horizon_fusion_env_rejects_real_legacy_solver_on_init():
    legacy_lib = Path(
        "/home/trevor/scheme_a/worktrees/usv_scheme_a_wt/install/scheme_a/usv_acados/lib/libusv_acados_backend.so"
    )
    if not legacy_lib.is_file():
        pytest.skip(f"Legacy solver unavailable at {legacy_lib}")
    with pytest.raises(FusionSolverAbiError, match="p1_fusion_solve_v2") as error:
        HorizonFusionEnv(
            contract_path=E2_V2, gp_snapshot=GP_POOLED, solver_lib=str(legacy_lib),
            decouple_path_tangent=True,
        )
    assert str(legacy_lib.resolve()) in str(error.value)


@pytest.mark.parametrize("limit", [0, -1, 1.5, True])
def test_horizon_fusion_env_validates_solver_failure_limit(limit):
    with pytest.raises(ValueError, match="max_consecutive_solver_failures"):
        HorizonFusionEnv(
            contract_path=E2_V2, gp_snapshot=GP_POOLED, max_consecutive_solver_failures=limit,
        )


def test_horizon_fusion_env_consecutive_solver_failure_guard(monkeypatch):
    env = HorizonFusionEnv(
        contract_path=E2_V2, gp_snapshot=GP_POOLED, max_consecutive_solver_failures=2,
    )
    numerical_error = FusionSolverError("injected numerical failure")
    solve = Mock(
        wraps=env.solver.solve,
        side_effect=[numerical_error, DEFAULT, numerical_error, numerical_error],
    )
    monkeypatch.setattr(env.solver, "solve", solve)
    action = np.zeros(ACTION_V9_DIM, dtype=np.float32)
    try:
        env.reset(seed=42)
        info = env.step(action)[-1]
        assert info["solver_ok"] is False and info["solver_failures"] == 1
        assert env._consecutive_solver_failures == 1

        info = env.step(action)[-1]
        assert info["solver_ok"] is True and info["solver_failures"] == 1
        assert env._consecutive_solver_failures == 0

        info = env.step(action)[-1]
        assert info["solver_ok"] is False and info["solver_failures"] == 2
        assert env._consecutive_solver_failures == 1
        tick = env.step_count
        with pytest.raises(RuntimeError, match="2 consecutive ticks") as error:
            env.step(action)
        assert error.value.__cause__ is numerical_error
        assert env.step_count == tick
        env.reset(seed=42)
        assert env._consecutive_solver_failures == 0

        abi_error = FusionSolverAbiError("injected ABI failure")
        solve.side_effect = abi_error
        with pytest.raises(FusionSolverAbiError) as error:
            env.step(action)
        assert error.value is abi_error
        assert env._consecutive_solver_failures == 0
    finally:
        env.close()


def _sample_path():
    xs = np.linspace(0.0, 20.0, 41)
    ys = 1.5 * np.sin(0.25 * xs)
    dx = np.gradient(xs)
    dy = np.gradient(ys)
    psis = np.arctan2(dy, dx)
    vs = np.full_like(xs, 0.7)
    rs = np.gradient(psis) / 0.2
    arcs, kappas = reference_arcs_and_curvature(xs, ys, vs, rs)
    return xs, ys, psis, kappas, vs, rs, arcs


def test_compose_observation_v3_z2_reflection_and_se2_invariance():
    xs, ys, psis, kappas, vs, rs, arcs = _sample_path()
    hydro = HydroParams()
    trust_a = DualHypothesisGpTrustGate(hydro, LOCKED_WF_ESO_CONFIG, C02_TRUST_CONFIG)
    trust_b = DualHypothesisGpTrustGate(hydro, LOCKED_WF_ESO_CONFIG, C02_TRUST_CONFIG)

    prev_s = np.array([1.0, 0.2, 0.15, 0.65, 0.04, -0.08])
    curr_s = np.array([1.15, 0.24, 0.13, 0.68, 0.03, -0.06])
    prev_u = np.array([4.2, 6.1])
    gp_h1 = np.array([0.005, -0.004, 0.012])

    state_refl = np.array([1.0, -1.0, -1.0, 1.0, -1.0, -1.0])
    u_refl = np.array([prev_u[1], prev_u[0]])
    gp_refl = gp_h1 * np.array([1.0, -1.0, -1.0])

    assert trust_a.update(prev_s, prev_u, curr_s, gp_h1, 0.2)
    assert trust_b.update(prev_s * state_refl, u_refl, curr_s * state_refl, gp_refl, 0.2)

    obs_a = compose_observation_v3(
        curr_s, xs, ys, psis, kappas, vs, rs, arcs, 2, prev_u, trust_a, gp_h1,
    )
    obs_b = compose_observation_v3(
        curr_s * state_refl, xs, -ys, -psis, -kappas, vs, -rs, arcs, 2, u_refl, trust_b, gp_refl,
    )
    assert obs_a.shape == (OBS_V3_DIM,)
    np.testing.assert_allclose(
        canonicalize_se2_v3_np(obs_b),
        mirror_obs_v3_np(canonicalize_se2_v3_np(obs_a)),
        atol=1e-6,
        rtol=1e-6,
    )
    np.testing.assert_allclose(obs_b[43:], mirror_obs_v3_np(obs_a)[43:], atol=1e-6, rtol=1e-6)

    obs_rot = compose_observation_v3(
        curr_s + np.array([0.0, 0.0, 0.75, 0.0, 0.0, 0.0]),
        xs, np.sin(0.75) * xs + np.cos(0.75) * ys, psis + 0.75, kappas, vs, rs, arcs, 2, prev_u, trust_a, gp_h1,
    )
    # Check global-heading mask zeroes indices 3, 4 on canonicalized observation.
    assert canonicalize_se2_v3_np(obs_a)[3] == 0.0 and canonicalize_se2_v3_np(obs_rot)[4] == 0.0


def test_action_v9_mapping_and_z2_parity():
    # Default 4-D exact-D12 residual mode: a = 0 -> (base_delta_psi, delta_n=0, delta_r=0, delta_lead_s=0.20-0.26, sk=0.0).
    base_psi = 0.08
    h_zero = action_v9_to_horizon(np.zeros(ACTION_V9_DIM), base_delta_psi=base_psi)
    assert abs(h_zero.delta_psi_rad - base_psi) < 1e-12
    assert abs(h_zero.delta_n_m) == 0.0
    assert abs(h_zero.delta_r_radps) == 0.0
    assert abs(h_zero.stage_kappa_gain) == 0.0
    assert abs(h_zero.rho_eso - D12_RHO_ESO) < 1e-12
    assert abs(h_zero.delta_lead_s - (D12_LEAD_S - DEFAULT_FROZEN_LEAD_S)) < 1e-12

    a = np.array([0.4, -0.5, 0.2, 0.25])
    h = action_v9_to_horizon(a, base_delta_psi=base_psi)
    assert abs(h.delta_psi_rad - (base_psi + 0.08)) < 1e-12
    assert abs(h.delta_n_m - (-0.125)) < 1e-12
    assert abs(h.delta_r_radps - 0.05) < 1e-12
    assert abs(h.stage_kappa_gain) == 0.0
    assert abs(h.rho_eso - D12_RHO_ESO) < 1e-12
    assert abs(h.delta_lead_s - (0.22 - DEFAULT_FROZEN_LEAD_S)) < 1e-12
    h_mir = action_v9_to_horizon(a * ACTION_V9_PARITY, base_delta_psi=-base_psi)
    h_exp = mirror_horizon_action_z2(h)
    assert abs(h_mir.delta_psi_rad - h_exp.delta_psi_rad) < 1e-12
    assert abs(h_mir.delta_n_m - h_exp.delta_n_m) < 1e-12
    assert abs(h_mir.delta_r_radps - h_exp.delta_r_radps) < 1e-12
    assert abs(h_mir.stage_kappa_gain - h_exp.stage_kappa_gain) < 1e-12
    assert abs(h_mir.rho_eso - h_exp.rho_eso) < 1e-12
    assert abs(h_mir.delta_lead_s - h_exp.delta_lead_s) < 1e-12
    assert DEFAULT_HORIZON_V9_CONFIG.min_rho_eso <= h.rho_eso <= 1.0

    # Backward-compatible d12sk_residual_4d mode retains stage_kappa_gain.
    h_sk = action_v9_to_horizon(np.zeros(ACTION_V9_DIM), base_delta_psi=base_psi, mode="d12sk_residual_4d")
    assert abs(h_sk.stage_kappa_gain - D12SK_STAGE_KAPPA_GAIN) < 1e-12
    assert abs(h_sk.rho_eso - D12SK_RHO_ESO) < 1e-12
    assert abs(h_sk.delta_lead_s - (D12SK_LEAD_S - DEFAULT_FROZEN_LEAD_S)) < 1e-12

    # Legacy 3-D residual and absolute modes remain supported cleanly.
    a3 = np.array([0.4, -0.5, 0.25])
    h3 = action_v9_to_horizon(a3, base_delta_psi=base_psi, mode="d12_residual")
    assert abs(h3.rho_eso - 0.96) < 1e-12
    assert action_v9_to_horizon(a3 * np.array([-1.0, 1.0, 1.0]), base_delta_psi=-base_psi, mode="d12_residual") == mirror_horizon_action_z2(h3)
    h_abs = action_v9_to_horizon(a3, residual_mode=False)
    assert abs(h_abs.delta_psi_rad - 0.14) < 1e-12
    assert action_v9_to_horizon(a3 * np.array([-1.0, 1.0, 1.0]), residual_mode=False) == mirror_horizon_action_z2(h_abs)


@pytest.mark.parametrize("yaw_rate_mode", ("legacy", "derived_from_psi", "bounded_soft"))
def test_fusion_controller_4d_horizon_shaping_z2_and_neutral_identity(yaw_rate_mode):
    class _RecSolver:
        def solve(self, state, reference, residuals, q_pi, lambda_pi):
            self.state = np.repeat(state[:, None], N_HORIZON + 1, axis=1)
            return np.zeros(2), 0.0

        def get_prediction(self):
            return self.state, np.zeros((2, N_HORIZON))

        def relinearize_candidate(self):
            pass

    angle = np.arange(120) * 0.021
    path = np.c_[6 * np.sin(angle), 6 * (1 - np.cos(angle)), angle]
    profile = np.c_[
        np.full(len(path), 0.63), np.zeros(len(path)), np.full(len(path), 0.105), np.arange(len(path)) * DT,
    ]
    hydro = HydroParams()
    state = np.array([0.4, 0.21, 0.08, 0.6, -0.02, 0.09])
    command = np.array([4.0, 5.0])
    wrench = np.array([0.7, -1.9, 0.12])
    cfg = replace(DEFAULT_HORIZON_V9_CONFIG, yaw_rate_consistency_mode=yaw_rate_mode)

    def run_once(x, u, w, p, pr, action):
        trust = DualHypothesisGpTrustGate(hydro, LOCKED_WF_ESO_CONFIG, C02_TRUST_CONFIG)
        trust.dob_no_gp = WorldFrameDOB.from_wrench_estimate(hydro, w, LOCKED_WF_ESO_CONFIG)
        trust.dob_with_gp = WorldFrameDOB.from_wrench_estimate(hydro, 0.8 * w, LOCKED_WF_ESO_CONFIG)
        ctrl = FusionController(
            _RecSolver(),
            gp_predict=lambda z: np.array([0.02 * z[0], 0.03 * z[1] + 0.01 * (z[4] - z[3]), 0.04 * z[2]]),
            gp_trust=trust,
            projection_mode="polyline_time",
            gp_rti_max_passes=1,
            horizon_config=cfg,
        )
        _, info = ctrl.step(x, p, pr, u, (0.0, 0.0), 0.0, horizon_action=action)
        return info

    # Neutral default HorizonShapingAction() matches None bit-for-bit.
    info_none = run_once(state, command, wrench, path, profile, None)
    info_zero = run_once(state, command, wrench, path, profile, HorizonShapingAction())
    for key in ("reference", "rollout_x", "pred_x", "pred_u", "residuals"):
        np.testing.assert_array_equal(info_none[key].tobytes(), info_zero[key].tobytes())

    # Full 4-D shaping is exactly Z2-equivariant.
    act = HorizonShapingAction(
        delta_psi_rad=-0.14, rho_eso=0.98, delta_lead_s=-0.06,
        delta_n_m=0.17, delta_r_radps=-0.11, stage_kappa_gain=0.50,
    )
    act_mir = mirror_horizon_action_z2(act)
    vel_signs = np.array([1.0, -1.0, -1.0])
    st_signs = np.tile(vel_signs, 2)
    info_a = run_once(state, command, wrench, path, profile, act)
    info_b = run_once(
        state * st_signs, command[::-1], wrench * vel_signs,
        path * vel_signs, profile * np.array([1.0, -1.0, -1.0, 1.0]), act_mir,
    )
    for key in ("reference", "rollout_x", "pred_x"):
        np.testing.assert_allclose(info_b[key], info_a[key] * st_signs[:, None], atol=1e-12, rtol=0.0)
    np.testing.assert_array_equal(info_b["reference"][5], -info_a["reference"][5])
    np.testing.assert_allclose(info_b["pred_u"], info_a["pred_u"][::-1], atol=1e-12, rtol=0.0)
    np.testing.assert_allclose(info_b["residuals"], info_a["residuals"] * vel_signs[:, None], atol=1e-12, rtol=0.0)


def test_build_frozen_reference_yaw_rate_consistency_and_legacy_bits():
    xs, ys, psis, *_ = _sample_path()
    path = np.column_stack([xs, ys, psis])
    state = np.zeros(6)
    profile = np.c_[np.full(len(path), 0.6), np.zeros(len(path)),
                    np.full(len(path), 0.3), np.arange(len(path)) * 0.13]
    config = HorizonShapingConfig(psi_decay=0.9)
    action = HorizonShapingAction(delta_psi_rad=0.17, delta_r_radps=0.8, stage_kappa_gain=0.2)
    args = (state, path, profile)
    kwargs = {"N": 4, "dt": 0.13, "projection_mode": "polyline_time", "horizon_action": action}
    legacy = build_frozen_reference(*args, **kwargs, horizon_config=config)
    explicit = replace(config, yaw_rate_consistency_mode="legacy")
    assert legacy.tobytes() == build_frozen_reference(*args, **kwargs, horizon_config=explicit).tobytes()
    nominal = build_frozen_reference(*args, **{**kwargs, "horizon_action": None})
    assert legacy[5].tobytes() == (nominal[5] + config.max_delta_r_radps).tobytes()
    rates = np.array([wrap_angle(b - a) / kwargs["dt"] for a, b in zip(legacy[2], legacy[2, 1:])])
    rates = np.r_[rates, rates[-1]]
    for mode, bound in (("derived_from_psi", 0.0), ("bounded_soft", 0.05), ("bounded_soft", 0.0)):
        cfg = replace(config, yaw_rate_consistency_mode=mode, max_yaw_rate_inconsistency_radps=bound)
        shaped = build_frozen_reference(*args, **kwargs, horizon_config=cfg)
        assert shaped[:5].tobytes() == legacy[:5].tobytes()
        np.testing.assert_allclose(shaped[5], np.clip(legacy[5], rates - bound, rates + bound), atol=1e-12, rtol=0)
        single = build_frozen_reference(*args, **{**kwargs, "N": 0}, horizon_config=cfg)
        assert single[5, 0] == legacy[5, 0]


@pytest.mark.parametrize("bound", (-0.01, np.inf, np.nan))
def test_invalid_yaw_rate_consistency_bound(bound):
    with pytest.raises(ValueError):
        HorizonShapingConfig(max_yaw_rate_inconsistency_radps=bound)


def test_analytic_d12_base_and_composed_z2_equivariance():
    hydro = HydroParams()
    trust_a = DualHypothesisGpTrustGate(hydro, LOCKED_WF_ESO_CONFIG, C02_TRUST_CONFIG)
    trust_b = DualHypothesisGpTrustGate(hydro, LOCKED_WF_ESO_CONFIG, C02_TRUST_CONFIG)
    prev_s = np.array([1.0, 0.2, 0.15, 0.65, 0.04, -0.08])
    curr_s = np.array([1.15, 0.24, 0.13, 0.68, 0.03, -0.06])
    prev_u = np.array([4.2, 6.1])
    gp_h1 = np.array([0.005, -0.004, 0.012])
    state_refl = np.array([1.0, -1.0, -1.0, 1.0, -1.0, -1.0])
    assert trust_a.update(prev_s, prev_u, curr_s, gp_h1, 0.2)
    assert trust_b.update(
        prev_s * state_refl,
        np.array([prev_u[1], prev_u[0]]),
        curr_s * state_refl,
        gp_h1 * np.array([1.0, -1.0, -1.0]),
        0.2,
    )
    kappa = 0.22
    base_a = analytic_d12_base(curr_s, trust_a, kappa)
    base_b = analytic_d12_base(curr_s * state_refl, trust_b, -kappa)
    assert abs(base_b[0] + base_a[0]) < 1e-12
    assert base_a[1] == D12_RHO_ESO and base_b[1] == D12_RHO_ESO
    assert abs(base_a[2] - (D12_LEAD_S - DEFAULT_FROZEN_LEAD_S)) < 1e-12

    raw_a = np.array([0.65, -0.35, 0.2, 0.4])
    base_sk_a = analytic_d12sk_base(curr_s, trust_a)
    base_sk_b = analytic_d12sk_base(curr_s * state_refl, trust_b)
    h_a = action_v9_to_horizon(raw_a, base_delta_psi=base_sk_a[0], mode="d12sk_residual_4d")
    h_b = action_v9_to_horizon(raw_a * ACTION_V9_PARITY, base_delta_psi=base_sk_b[0], mode="d12sk_residual_4d")
    h_exp = mirror_horizon_action_z2(h_a)
    assert abs(h_b.delta_psi_rad - h_exp.delta_psi_rad) < 1e-12
    assert abs(h_b.delta_n_m - h_exp.delta_n_m) < 1e-12
    assert abs(h_b.delta_r_radps - h_exp.delta_r_radps) < 1e-12
    assert abs(h_b.stage_kappa_gain - h_exp.stage_kappa_gain) < 1e-12
    assert abs(h_b.rho_eso - h_exp.rho_eso) < 1e-12
    assert abs(h_b.delta_lead_s - h_exp.delta_lead_s) < 1e-12


@pytest.mark.parametrize("horizon_config", [
    None,
    replace(
        DEFAULT_HORIZON_V9_CONFIG,
        yaw_rate_consistency_mode="derived_from_psi",
        max_yaw_rate_inconsistency_radps=0.075,
    ),
])
def test_equivariant_policy_and_snapshot_export_parity(tmp_path, horizon_config):
    env = DummyVecEnv([
        lambda: HorizonFusionEnv(
            contract_path=CONTRACT, gp_snapshot=GP_POOLED,
            maneuver_seconds=10.0, wrench_levels=("W0",), noise_levels=("N0",),
            mismatch_buckets=("nominal",),
        )
    ])
    vn = SymmetricVecNormalizeV3(env, norm_obs=True, norm_reward=True, clip_obs=10.0)
    try:
        model = PPO(
            EquivariantHorizonPolicy,
            vn,
            n_steps=8,
            batch_size=8,
            n_epochs=1,
            seed=7,
            device="cpu",
            policy_kwargs={
                "net_arch": {"pi": [32, 32], "vf": [32, 32]},
                "activation_fn": torch.nn.Tanh,
                "log_std_init": -1.0,
            },
        )
        obs = vn.reset()
        mir_obs = mirror_obs_v3_np(obs)
        rot_obs = obs.copy()
        rot_obs[:, 3:5] = np.array([[0.3, -0.95]], dtype=np.float32)

        with torch.no_grad():
            t_obs = torch.as_tensor(obs)
            t_mir = torch.as_tensor(mir_obs)
            t_rot = torch.as_tensor(rot_obs)
            m_obs, v_obs, _ = model.policy(t_obs, deterministic=True)
            m_mir, v_mir, _ = model.policy(t_mir, deterministic=True)
            m_rot, v_rot, _ = model.policy(t_rot, deterministic=True)

        parity = torch.tensor(ACTION_V9_PARITY)
        torch.testing.assert_close(m_mir, m_obs * parity, atol=1e-6, rtol=1e-6)
        torch.testing.assert_close(v_mir, v_obs, atol=1e-6, rtol=1e-6)
        torch.testing.assert_close(m_rot, m_obs, atol=1e-6, rtol=1e-6)
        torch.testing.assert_close(v_rot, v_obs, atol=1e-6, rtol=1e-6)
        assert float(torch.max(torch.abs(m_obs)).item()) < 0.05

        snap_path = tmp_path / "horizon_policy.json"
        meta = export_horizon_policy_snapshot(model, vn, snap_path, horizon_config=horizon_config)
        assert meta["max_torch_diff"] < 1e-5
        assert meta["max_z2_diff"] < 1e-12
        assert meta["max_composed_z2_diff"] < 1e-12
        snap = HorizonPolicySnapshot.from_json(snap_path)
        assert snap.sha256 == meta["sha256"]
        assert snap.mode == "d12_residual_4d"
        assert snap.stage_kappa_gain == 0.0
        cfg = snap.horizon_config()
        expected_cfg = horizon_config or DEFAULT_HORIZON_V9_CONFIG
        assert cfg.yaw_rate_consistency_mode == expected_cfg.yaw_rate_consistency_mode
        assert cfg.max_yaw_rate_inconsistency_radps == expected_cfg.max_yaw_rate_inconsistency_radps
        doc = json.loads(snap_path.read_text())
        mapping = doc["action_mapping"]
        if horizon_config is None:
            assert "yaw_rate_consistency_mode" not in mapping
            assert "max_yaw_rate_inconsistency_radps" not in mapping
        for field, invalid in (
            ("yaw_rate_consistency_mode", "invalid"),
            ("max_yaw_rate_inconsistency_radps", -0.01),
            ("max_yaw_rate_inconsistency_radps", "0.05"),
            ("max_yaw_rate_inconsistency_radps", float("inf")),
        ):
            doc["action_mapping"] = {**mapping, field: invalid}
            snap_path.write_text(json.dumps(doc))
            with pytest.raises(ValueError, match=field):
                HorizonPolicySnapshot.from_json(snap_path)
    finally:
        vn.close()


@pytest.mark.parametrize("bucket", ("positive", "nominal", "negative"))
def test_horizon_fusion_env_rollout_all_mismatch_buckets(bucket):
    env = HorizonFusionEnv(
        contract_path=CONTRACT,
        gp_snapshot=GP_POOLED,
        maneuver_seconds=12.0,
        wrench_levels=("W2",),
        noise_levels=("N2",),
        mismatch_buckets=(bucket,),
    )
    try:
        obs, info = env.reset(seed=101)
        assert obs.shape == (OBS_V3_DIM,)
        assert info["mismatch_bucket"] == bucket
        for step in range(5):
            act = np.array([0.25 if step % 2 == 0 else -0.25, 0.5, -0.3, -0.5], dtype=np.float32)
            next_obs, reward, term, trunc, step_info = env.step(act)
            assert next_obs.shape == (OBS_V3_DIM,)
            assert np.all(np.isfinite(next_obs))
            assert np.isfinite(reward)
            assert step_info["solver_ok"] is True
            assert 0.0 <= step_info["beta_gp"] <= 1.0
    finally:
        env.close()


def test_horizon_fusion_env_1tick_hold_and_deterministic_eval_cycle():
    schedule = [("nominal", "W1", "N1", 701), ("positive", "W2", "N2", 702)]
    env = HorizonFusionEnv(
        contract_path=CONTRACT,
        gp_snapshot=GP_POOLED,
        maneuver_seconds=10.0,
        eval_schedule=schedule,
    )
    try:
        obs0_a, info0 = env.reset(seed=999)
        _, _, _, _, step0 = env.step(np.zeros(ACTION_V9_DIM, dtype=np.float32))
        np.testing.assert_allclose(step0["applied_thrust"], np.zeros(2), atol=1e-12)
        queued0 = step0["queued_thrust"]
        assert np.allclose(queued0, env.controller.last_committed_anchor)

        _, _, _, _, step1 = env.step(np.zeros(ACTION_V9_DIM, dtype=np.float32))
        np.testing.assert_allclose(step1["applied_thrust"], queued0, atol=1e-12)

        # Next episode in schedule advances to positive / W2 / N2, then reset_eval_cycle replays ep0 bit-for-bit.
        _, info1 = env.reset(seed=999)
        assert info0["mismatch_bucket"] == "nominal" and info1["mismatch_bucket"] == "positive"
        env.reset_eval_cycle()
        obs0_b, info0_b = env.reset(seed=1234)
        np.testing.assert_array_equal(obs0_a, obs0_b)
        assert info0_b["mismatch_bucket"] == "nominal"
    finally:
        env.close()


def test_horizon_fusion_env_kinematic_consistency_penalty(monkeypatch):
    weight = 3.25
    cfg = replace(DEFAULT_HORIZON_V9_CONFIG, yaw_rate_consistency_mode="bounded_soft")
    env = HorizonFusionEnv(
        contract_path=CONTRACT, gp_snapshot=GP_POOLED, maneuver_seconds=12.0, dt=0.25,
        mismatch_buckets=("nominal",), wrench_levels=("W0",), noise_levels=("N0",),
        horizon_config=cfg, kinematic_consistency_weight=weight,
    )
    references = []
    controller_step = env.controller.step

    def record_step(*args, **kwargs):
        u, diag = controller_step(*args, **kwargs)
        references.append(diag["reference"])
        return u, diag

    monkeypatch.setattr(env.controller, "step", record_step)
    action = np.array([0.0, 0.0, 1.0, 0.0], dtype=np.float32)
    try:
        env.reset(seed=101)
        _, penalized_reward, _, _, info = env.step(action)
        assert info["solver_ok"]
        ref = references[-1]
        r_kin = np.array([wrap_angle(b - a) / DT for a, b in zip(ref[2], ref[2, 1:])])
        mean_sq_dr = np.mean((ref[5, :-1] - r_kin) ** 2)
        assert 0.0 < mean_sq_dr <= (cfg.max_yaw_rate_inconsistency_radps + 1e-12) ** 2
        assert info["yaw_rate_inconsistency_rms"] == pytest.approx(np.sqrt(mean_sq_dr), abs=1e-12)

        env.kinematic_consistency_weight = 0.0
        env.reset(seed=101)
        _, base_reward, _, _, info = env.step(action)
        assert info["solver_ok"] and "yaw_rate_inconsistency_rms" not in info
        np.testing.assert_array_equal(references[0], references[1])
        assert base_reward > penalized_reward
        assert base_reward - penalized_reward == pytest.approx(
            env._base.cost_params.reward_scale * weight * mean_sq_dr, abs=1e-12,
        )
    finally:
        env.close()


@pytest.mark.parametrize("mode,e_ct", [("legacy", 0.35), ("derived_from_psi", -0.35), ("derived_from_psi", 0.20)])
def test_horizon_fusion_env_corridor_and_unused_yaw_penalties(monkeypatch, mode, e_ct):
    cfg = replace(DEFAULT_HORIZON_V9_CONFIG, yaw_rate_consistency_mode=mode)
    env = HorizonFusionEnv(
        contract_path=CONTRACT, gp_snapshot=GP_POOLED, maneuver_seconds=12.0,
        mismatch_buckets=("nominal",), wrench_levels=("W0",), noise_levels=("N0",),
        horizon_config=cfg, decouple_path_tangent=False, corridor_hinge_thresh_m=0.20,
    )
    base_reward = env._base._reward

    def reward_with_cte(*args):
        reward = base_reward(*args)
        env._base._last_e_ct = e_ct
        return reward

    monkeypatch.setattr(env._base, "_reward", reward_with_cte)
    action = np.array([0.0, 0.0, -0.75, 0.0], dtype=np.float32)
    try:
        assert env.controller.decouple_path_tangent is False
        assert env.controller.horizon_config is env.horizon_config is cfg

        def step_reward():
            env.reset(seed=101)
            _, reward, _, _, info = env.step(action)
            assert info["solver_ok"]
            assert info["e_ct"] == e_ct
            return reward

        unpenalized = step_reward()
        scale = env._base.cost_params.reward_scale
        env.corridor_hinge_weight = 2400.0
        corridor_reward = step_reward()
        excess = max(0.0, abs(e_ct) - 0.20)
        assert unpenalized - corridor_reward == pytest.approx(scale * 2400.0 * excess**2, abs=1e-12)

        env.unused_yaw_rate_action_weight = 0.02
        yaw_penalty = scale * 0.02 * float(action[2])**2 if mode == "derived_from_psi" else 0.0
        assert corridor_reward - step_reward() == pytest.approx(yaw_penalty, abs=1e-12)
    finally:
        env.close()


@pytest.mark.parametrize("field,value", [
    ("corridor_hinge_weight", -1.0),
    ("corridor_hinge_thresh_m", float("nan")),
    ("unused_yaw_rate_action_weight", float("inf")),
])
def test_horizon_fusion_env_rejects_invalid_penalty_config(field, value):
    with pytest.raises(ValueError, match=field):
        HorizonFusionEnv(contract_path=CONTRACT, gp_snapshot=GP_POOLED, **{field: value})


def test_train_default_contract_is_energy_v2_and_coupled_regimes():
    from train_horizon_ppo_v9 import DEFAULT_CONTRACT, EXPECTED_E2_V2_SHA256, _verify_contract_metadata

    assert DEFAULT_CONTRACT.resolve() == E2_V2.resolve()
    sha256, lead_s = _verify_contract_metadata(DEFAULT_CONTRACT)
    assert sha256 == EXPECTED_E2_V2_SHA256
    assert lead_s == pytest.approx(0.26)

    env = HorizonFusionEnv(contract_path=DEFAULT_CONTRACT, gp_snapshot=GP_POOLED, maneuver_seconds=10.0)
    try:
        assert env.controller.lead_s == pytest.approx(0.26)
        assert env.controller.monotonic_window is True
        valid_pairs = {tuple(v) for v in REGIMES.values()}
        seen_regimes = set()
        for s in range(25):
            _, info = env.reset(seed=500 + s)
            assert info["regime"] in REGIMES
            assert (info["wrench_level"], info["noise_level"]) == tuple(REGIMES[info["regime"]])
            assert (info["wrench_level"], info["noise_level"]) in valid_pairs
            seen_regimes.add(info["regime"])
        assert len(seen_regimes) >= 4
    finally:
        env.close()


def test_train_seed_dual_checkpoint_export_smoke(tmp_path):
    from train_horizon_ppo_v9 import EXPECTED_E2_V2_SHA256, train_seed

    summary = train_seed(
        seed=7,
        run_prefix="smoke_r3",
        total_steps=16,
        n_envs=1,
        n_steps=8,
        batch_size=8,
        n_epochs=1,
        eval_freq_steps=8,
        n_eval_episodes=2,
        device="cpu",
        out_root=tmp_path,
        solver_lib=DEFAULT_LIB_PATH,
    )
    assert summary["contract_sha256"] == EXPECTED_E2_V2_SHA256
    lib_path = Path(DEFAULT_LIB_PATH).resolve()
    assert summary["native_solver"] == {
        "path": str(lib_path),
        "sha256": hashlib.sha256(lib_path.read_bytes()).hexdigest(),
    }
    assert summary["d12_eval_solver_failures"] == 0
    assert json.loads((tmp_path / "smoke_r3_s7/train_summary.json").read_text()) == summary
    assert summary["d12_eval_cte_mm"] > 0.0
    assert summary["final_snapshot"] is not None
    assert summary["best_snapshot"] is not None
    assert summary["best_cte_snapshot"] is not None
    for key in ("best_snapshot", "best_cte_snapshot", "final_snapshot"):
        snap_meta = summary[key]
        assert snap_meta["max_torch_diff"] < 1e-5
        assert snap_meta["max_composed_z2_diff"] < 1e-12


def test_train_seed_aborts_on_d12_solver_failures(tmp_path, monkeypatch):
    import train_horizon_ppo_v9 as trainer

    make_env = trainer.make_horizon_env
    step = HorizonFusionEnv.step

    def make_short_env(*args, **kwargs):
        return make_env(*args, max_steps=3, **kwargs)

    def fail_first_tick(env, action):
        if env.step_count == 0:
            with monkeypatch.context() as tick_patch:
                solve = Mock(side_effect=FusionSolverError("injected D12 numerical failure"))
                tick_patch.setattr(env.solver, "solve", solve)
                return step(env, action)
        return step(env, action)

    ppo = Mock()
    monkeypatch.setattr(trainer, "PPO", ppo)
    monkeypatch.setattr(trainer, "make_horizon_env", make_short_env)
    monkeypatch.setattr(HorizonFusionEnv, "step", fail_first_tick)

    with pytest.raises(RuntimeError, match="D12 baseline evaluation recorded 2 solver failures"):
        trainer.train_seed(out_root=tmp_path, n_eval_episodes=2, n_envs=1, device="cpu")
    ppo.assert_not_called()


def test_summarize_multiseed_aggregation_and_median_selection():
    from eval_horizon_ppo_v9_calib import (
        CTE,
        NORM_ENERGY_KEY,
        PROFILES,
        PROGRESS,
        REGIMES,
        render_markdown,
        summarize_multiseed,
    )

    def _scope(cte_mm: float, prog_m: float = 43.0, energy: float = 105.0, tv: float = 1.65, fails: int = 0) -> dict:
        return {
            CTE: cte_mm / 1000.0,
            PROGRESS: prog_m,
            NORM_ENERGY_KEY: energy,
            "tv_per_step": tv,
            "solver_failures": fails,
        }

    def _anchor(cte_mm: float) -> dict:
        return {
            "pooled": _scope(cte_mm, prog_m=43.1, energy=103.8, tv=1.60),
            "profiles": {p: _scope(cte_mm + idx) for idx, p in enumerate(PROFILES)},
            "regimes": {r: _scope(cte_mm + 2 * idx) for idx, r in enumerate(REGIMES)},
        }

    seeds = [42, 101, 202, 303, 404]
    # Intentionally non-monotonic order so sorted median seed (42 @ 109.0 mm) != index-2 seed (202 @ 113.5 mm).
    best_ctes_mm = {42: 109.0, 101: 107.0, 202: 113.5, 303: 108.0, 404: 110.0}
    final_ctes_mm = {42: 108.5, 101: 107.5, 202: 111.0, 303: 109.5, 404: 110.5}

    candidates = {}
    for ckpt, mapping in (("best_cte", best_ctes_mm), ("final", final_ctes_mm)):
        for seed in seeds:
            cte_mm = mapping[seed]
            candidates[f"s{seed}_{ckpt}"] = {
                "snapshot_path": f"/tmp/rl/{ckpt}_s{seed}.json",
                "snapshot_sha256": f"sha_{ckpt}_{seed}",
                "pooled": _scope(cte_mm, fails=(1 if (ckpt == "final" and seed == 202) else 0)),
                "profiles": {p: _scope(cte_mm + idx) for idx, p in enumerate(PROFILES)},
                "regimes": {r: _scope(cte_mm + 2 * idx) for idx, r in enumerate(REGIMES)},
                "action_stats": {"mean": [0.0] * 4, "std_within_ep": [0.1] * 4, "abs_mean": [0.15] * 4},
            }

    doc = {
        "anchors": {"c02": _anchor(120.0), "D12": _anchor(113.0)},
        "candidates": candidates,
    }
    ms = summarize_multiseed(doc, seeds, ["best_cte", "final"])
    doc["multiseed_summary"] = ms

    bc = ms["best_cte"]
    expected_mean = float(np.mean(list(best_ctes_mm.values())))
    expected_std = float(np.std(list(best_ctes_mm.values()), ddof=1))
    assert bc["n_seeds"] == 5
    assert bc["cte_mean_mm"] == pytest.approx(expected_mean, abs=1e-9)
    assert bc["cte_std_mm"] == pytest.approx(expected_std, abs=1e-9)
    assert bc["cte_min_mm"] == pytest.approx(107.0, abs=1e-9)
    assert bc["cte_max_mm"] == pytest.approx(113.5, abs=1e-9)
    assert bc["cte_median_mm"] == pytest.approx(109.0, abs=1e-9)
    assert bc["delta_vs_c02_mean_mm"] == pytest.approx(expected_mean - 120.0, abs=1e-9)
    assert bc["delta_vs_d12_mean_mm"] == pytest.approx(expected_mean - 113.0, abs=1e-9)
    assert bc["median_seed"] == 42
    assert bc["median_candidate"] == "s42_best_cte"
    assert bc["median_snapshot_path"] == "/tmp/rl/best_cte_s42.json"
    assert bc["median_snapshot_sha256"] == "sha_best_cte_42"
    assert bc["total_solver_failures"] == 0
    assert bc["seeds_beating_d12"] == 4
    assert [row["seed"] for row in bc["per_seed"]] == seeds
    assert bc["profiles"][PROFILES[1]]["delta_vs_d12_mean_mm"] == pytest.approx(expected_mean - 113.0, abs=1e-9)
    assert bc["regimes"][REGIMES[2]]["cte_mean_mm"] == pytest.approx(expected_mean + 4.0, abs=1e-9)

    fn = ms["final"]
    assert fn["median_seed"] == 303
    assert fn["median_candidate"] == "s303_final"
    assert fn["total_solver_failures"] == 1
    assert fn["seeds_beating_d12"] == 5

    md = render_markdown(doc, title="Synthetic Multi-Seed Test")
    assert "## Multi-Seed Pooled Summary" in md
    assert "## Multi-Seed By profiles" in md
    assert "## Multi-Seed By regimes" in md
    assert "`s42`" in md
    assert "`s303`" in md


@pytest.mark.parametrize("yaw_rate_mode,dt", [("legacy", 0.2), ("derived_from_psi", 0.25)])
def test_cpp_horizon_policy_parity_and_z2_symmetry(tmp_path, yaw_rate_mode, dt):
    from usv_rl.dynamics import HydroParams
    from fusion_controller import (
        DualHypothesisGpTrustGate,
        WorldFrameDOB,
        _add_dob_residual,
        build_frozen_reference,
    )
    from horizon_ppo_v9 import (
        C02_TRUST_CONFIG,
        HorizonPolicySnapshot,
        LOCKED_WF_ESO_CONFIG,
        compose_observation_v3,
    )
    from ppo_proposal_node import advance_progress, reference_arcs_and_curvature
    from probe_horizon_leverage_d0 import curvature_preview

    root = Path(__file__).resolve().parents[3]
    install = Path(os.environ.get("USV_SCHEME_A_INSTALL_BASE", root / "install/scheme_a"))
    cli = install / "usv_research_safety_cpp/lib/usv_research_safety_cpp/p1_horizon_policy_eval_cli"
    assert cli.is_file(), f"Missing Release CLI binary: {cli}"

    snapshot_path = Path(
        "/home/trevor/MPC/03_方案A_研发全周期产物库/08_后续研发与新批次产物/"
        "scheme_A_oe_paper_v9_horizon_ppo_work/rl_models/v9r5_horizon_s42/best_cte/horizon_policy.json"
    )
    assert snapshot_path.is_file(), f"Missing locked snapshot: {snapshot_path}"
    expected_sha = "1e0dfa032060003953cc5ba0829d95f6baf0313895a0ee97709147f2ab4f5b3f"
    assert hashlib.sha256(snapshot_path.read_bytes()).hexdigest() == expected_sha
    if yaw_rate_mode == "derived_from_psi":
        doc = json.loads(snapshot_path.read_bytes())
        doc["action_mapping"].update(
            yaw_rate_consistency_mode=yaw_rate_mode,
            max_yaw_rate_inconsistency_radps=0.075,
        )
        snapshot_path = tmp_path / snapshot_path.name
        snapshot_path.write_text(json.dumps(doc), encoding="utf-8")
        expected_sha = hashlib.sha256(snapshot_path.read_bytes()).hexdigest()
    snap = HorizonPolicySnapshot.from_json(snapshot_path)
    assert snap.sha256 == expected_sha
    hcfg = snap.horizon_config()

    from calibrate_phase_b import E2_V2
    hydro_e2 = HydroParams(**json.loads(Path(E2_V2).read_text(encoding="utf-8"))["hydro"])

    # Smooth curved reference trajectory + its Z2 port-starboard mirror.
    n_pts = 120
    s_grid = np.linspace(0.0, 30.0, n_pts)
    ys = 1.6 * np.sin(0.18 * s_grid)
    dys = 1.6 * 0.18 * np.cos(0.18 * s_grid)
    d2ys = -1.6 * (0.18 ** 2) * np.sin(0.18 * s_grid)
    psis = np.arctan2(dys, np.ones_like(s_grid))
    speeds = np.full_like(s_grid, 0.65)
    kappas_true = d2ys / ((1.0 + dys ** 2) ** 1.5)
    yaw_rates = speeds * kappas_true
    times = s_grid / speeds

    path_xypsi = np.column_stack([s_grid, ys, psis])
    prof_rows = np.column_stack([speeds, np.zeros_like(s_grid), yaw_rates, times])
    path_m = np.column_stack([s_grid, -ys, -psis])
    prof_m = np.column_stack([speeds, np.zeros_like(s_grid), -yaw_rates, times])

    def _run_trajectory_side(traj_path: np.ndarray, traj_prof: np.ndarray, sign_lat: float):
        arcs, kappas = reference_arcs_and_curvature(
            traj_path[:, 0], traj_path[:, 1], traj_prof[:, 0], traj_prof[:, 2]
        )
        kap_ahead_arr = curvature_preview(traj_path)
        gate = DualHypothesisGpTrustGate(
            hydro=hydro_e2,
            dob_config=LOCKED_WF_ESO_CONFIG,
            config=C02_TRUST_CONFIG,
        )
        steps_payload = []
        py_records = []
        prog_idx = 0
        for step_i in range(16):
            idx_base = 4 + 3 * step_i
            x_val = float(traj_path[idx_base, 0]) + 0.03
            y_val = float(traj_path[idx_base, 1]) + sign_lat * (-0.09 + 0.02 * np.sin(step_i))
            psi_val = float(traj_path[idx_base, 2]) + sign_lat * (0.06 * np.cos(0.5 * step_i))
            u_val = 0.62 + 0.03 * np.sin(0.3 * step_i)
            v_val = sign_lat * (-0.08 + 0.02 * np.cos(0.4 * step_i))
            r_val = sign_lat * (0.09 * np.sin(0.35 * step_i))
            state6 = np.array([x_val, y_val, psi_val, u_val, v_val, r_val], dtype=np.float64)
            u_pair = [4.2 + 0.5 * np.sin(step_i), 3.6 + 0.4 * np.cos(step_i)]
            prev_u = np.array(u_pair if sign_lat > 0 else u_pair[::-1], dtype=np.float64)
            gp_res = np.array([0.012, sign_lat * -0.018, sign_lat * 0.009], dtype=np.float64)

            if step_i > 0:
                prev_state = py_records[-1]["state6"]
                prev_cmd = py_records[-1]["prev_u"]
                assert gate.update(prev_state, prev_cmd, state6, gp_res * 0.8, 0.2)

            prog_idx = advance_progress(traj_path[:, 0], traj_path[:, 1], x_val, y_val, prog_idx)
            obs_56 = compose_observation_v3(
                state6,
                traj_path[:, 0],
                traj_path[:, 1],
                traj_path[:, 2],
                kappas,
                traj_prof[:, 0],
                traj_prof[:, 2],
                arcs,
                prog_idx,
                prev_u,
                gate,
                gp_res,
            )
            raw_act = snap.predict_raw_action(obs_56)
            h_act = snap.raw_to_horizon_action(
                raw_act,
                state6=state6,
                gp_trust=gate,
                kappa_ahead=float(kap_ahead_arr[prog_idx]),
            )
            ref_mat = build_frozen_reference(
                state6,
                traj_path,
                traj_prof,
                N=20,
                dt=dt,
                offset=2,
                cruise=0.6,
                projection_mode="polyline_time",
                lead_s=0.26,
                horizon_action=h_act,
                horizon_config=hcfg,
            )
            steps_payload.append({
                "obs_56": [float(v) for v in obs_56],
                "state6": state6.tolist(),
                "prev_thrust": prev_u.tolist(),
                "trust_diag": {
                    "force_world": [float(v) for v in gate.force_world],
                    "moment_r": float(gate.moment_r),
                    "beta_gp": float(gate.beta_gp),
                    "score": float(gate.score),
                    "last_r0": float(gate.last_r0),
                    "last_r1": float(gate.last_r1),
                    "last_d2": float(gate.last_d2),
                    "last_eps0": [float(v) for v in gate.last_eps0],
                },
                "gp_step_res": gp_res.tolist(),
                "base_lead_s": 0.26,
                "offset": 2,
                "dt": dt,
                "cruise": 0.6,
                "projection_mode": "polyline_time",
            })
            py_records.append({
                "state6": state6,
                "prev_u": prev_u,
                "prog_idx": prog_idx,
                "obs_56": obs_56,
                "raw_action": raw_act,
                "horizon_action": h_act,
                "ref": ref_mat,
            })

        req = {
            "snapshot_file": str(snapshot_path),
            "expected_sha256": expected_sha,
            "path": traj_path.tolist(),
            "profile": traj_prof.tolist(),
            "steps": steps_payload,
        }
        if sign_lat > 0:
            res_in = [[0.01 * (k % 3), -0.02, 0.005] for k in range(20)]
            req["eso_decay_check"] = {
                "force_world": [2.2, -1.5],
                "moment_r": 0.35,
                "rho_eso": 0.98,
                "state_psi": 0.42,
                "dt": 0.2,
                "residuals_in": res_in,
            }
        proc = subprocess.run(
            [str(cli)],
            input=json.dumps(req),
            text=True,
            capture_output=True,
            check=True,
        )
        return json.loads(proc.stdout), py_records, req

    cpp_orig, py_orig, req_orig = _run_trajectory_side(path_xypsi, prof_rows, +1.0)
    cpp_mirr, py_mirr, _ = _run_trajectory_side(path_m, prof_m, -1.0)

    assert cpp_orig["sha256"] == expected_sha
    assert cpp_orig["mode"] == "d12_residual_4d"

    parity_vec = np.array([-1.0, -1.0, -1.0, 1.0], dtype=np.float64)
    max_obs_diff = 0.0
    max_direct_raw_diff = 0.0
    max_e2e_raw_diff = 0.0
    max_h_act_diff = 0.0
    max_ref_diff = 0.0
    max_cpp_z2_diff = 0.0

    for c_rec, m_rec, p_rec in zip(cpp_orig["steps"], cpp_mirr["steps"], py_orig):
        assert c_rec["prog_idx"] == p_rec["prog_idx"]
        assert m_rec["prog_idx"] == c_rec["prog_idx"]

        direct_diff = float(np.max(np.abs(np.asarray(c_rec["direct_raw_action"]) - p_rec["raw_action"])))
        obs_diff = float(np.max(np.abs(np.asarray(c_rec["obs_56"]) - p_rec["obs_56"])))
        e2e_raw_diff = float(np.max(np.abs(np.asarray(c_rec["raw_action"]) - p_rec["raw_action"])))

        ch = c_rec["horizon_action"]
        ph = p_rec["horizon_action"]
        h_diff = max(
            abs(ch["delta_psi_rad"] - ph.delta_psi_rad),
            abs(ch["delta_beta_gp"] - ph.delta_beta_gp),
            abs(ch["rho_eso"] - ph.rho_eso),
            abs(ch["delta_lead_s"] - ph.delta_lead_s),
            abs(ch["delta_n_m"] - ph.delta_n_m),
            abs(ch["delta_r_radps"] - ph.delta_r_radps),
            abs(ch["stage_kappa_gain"] - ph.stage_kappa_gain),
        )
        ref_diff = float(np.max(np.abs(np.asarray(c_rec["ref"]) - p_rec["ref"])))
        z2_diff = float(np.max(np.abs(np.asarray(m_rec["raw_action"]) - np.asarray(c_rec["raw_action"]) * parity_vec)))

        max_direct_raw_diff = max(max_direct_raw_diff, direct_diff)
        max_obs_diff = max(max_obs_diff, obs_diff)
        max_e2e_raw_diff = max(max_e2e_raw_diff, e2e_raw_diff)
        max_h_act_diff = max(max_h_act_diff, h_diff)
        max_ref_diff = max(max_ref_diff, ref_diff)
        max_cpp_z2_diff = max(max_cpp_z2_diff, z2_diff)

    assert max_direct_raw_diff <= 1e-12
    assert max_obs_diff <= 1e-6
    assert max_e2e_raw_diff <= 1e-5
    assert max_h_act_diff <= 1e-5
    assert max_ref_diff <= 1e-5
    assert max_cpp_z2_diff <= 1e-12

    # Verify ESO decay residuals parity (rho_eso = 0.98) within <= 1e-12 matching usv_mpc::HydroParams{}.
    hydro_cpp_default = HydroParams(
        Nr_dot=-1.621220, Nr=-4.286144, Nrr=-0.001, Yr_dot=0.0, Nv_dot=-0.363545
    )
    dob_py = WorldFrameDOB.from_wrench_estimate(
        hydro_cpp_default, (2.2, -1.5, 0.35), LOCKED_WF_ESO_CONFIG,
    )
    max_eso_diff = 0.0
    for k, (r_in, c_out) in enumerate(zip(req_orig["eso_decay_check"]["residuals_in"], cpp_orig["eso_decay_residuals"])):
        py_out = _add_dob_residual(None, np.asarray(r_in, dtype=np.float64), dob_py, 0.42, 0.2, 0.98 ** k)
        max_eso_diff = max(max_eso_diff, float(np.max(np.abs(np.asarray(c_out) - py_out))))
    assert max_eso_diff <= 1e-12


def test_drop_unused_yaw_rate_3d_train_4d_export_and_cpp_cli_parity(tmp_path):
    from horizon_ppo_v9 import ACTION_V9_3D_DIM, ACTION_V9_3D_PARITY

    with pytest.raises(ValueError, match="drop_unused_yaw_rate"):
        HorizonFusionEnv(
            contract_path=CONTRACT, gp_snapshot=GP_POOLED,
            horizon_config=replace(DEFAULT_HORIZON_V9_CONFIG, yaw_rate_consistency_mode="legacy"),
            drop_unused_yaw_rate=True,
        )

    cfg_2a = replace(DEFAULT_HORIZON_V9_CONFIG, yaw_rate_consistency_mode="derived_from_psi")
    env = DummyVecEnv([
        lambda: HorizonFusionEnv(
            contract_path=CONTRACT, gp_snapshot=GP_POOLED,
            maneuver_seconds=10.0, wrench_levels=("W0",), noise_levels=("N0",),
            mismatch_buckets=("nominal",), horizon_config=cfg_2a,
            drop_unused_yaw_rate=True,
        )
    ])
    vn = SymmetricVecNormalizeV3(env, norm_obs=True, norm_reward=True, clip_obs=10.0)
    try:
        assert vn.action_space.shape == (ACTION_V9_3D_DIM,)
        model = PPO(
            EquivariantHorizonPolicy, vn, n_steps=8, batch_size=8, n_epochs=2,
            seed=19, device="cpu",
            policy_kwargs={"net_arch": {"pi": [32, 32], "vf": [32, 32]}, "activation_fn": torch.nn.Tanh},
        )
        model.learn(total_timesteps=8)

        obs = vn.reset()
        mir_obs = mirror_obs_v3_np(obs)
        with torch.no_grad():
            m_obs, v_obs, _ = model.policy(torch.as_tensor(obs), deterministic=True)
            m_mir, v_mir, _ = model.policy(torch.as_tensor(mir_obs), deterministic=True)
        torch.testing.assert_close(m_mir, m_obs * torch.tensor(ACTION_V9_3D_PARITY), atol=1e-6, rtol=1e-6)
        torch.testing.assert_close(v_mir, v_obs, atol=1e-6, rtol=1e-6)

        snap_path = tmp_path / "horizon_policy_3d_compat.json"
        meta = export_horizon_policy_snapshot(model, vn, snap_path, horizon_config=cfg_2a)
        assert meta["max_dead_yaw_rate"] == 0.0
        assert meta["max_torch_diff"] < 1e-5
        assert meta["max_z2_diff"] < 1e-12
        assert meta["max_composed_z2_diff"] < 1e-12

        snap = HorizonPolicySnapshot.from_json(snap_path)
        assert snap.action_dim == ACTION_V9_DIM
        assert snap.mode == "d12_residual_4d"

        # Verify bit-accurate drop-in loading by the already-compiled C++ CLI binary (zero C++ changes).
        root = Path(__file__).resolve().parents[3]
        install = Path(os.environ.get("USV_SCHEME_A_INSTALL_BASE", root / "install/scheme_a"))
        cli = install / "usv_research_safety_cpp/lib/usv_research_safety_cpp/p1_horizon_policy_eval_cli"
        assert cli.is_file(), f"Missing Release CLI binary: {cli}"

        xs, ys, psis, kappas, vs, rs, arcs = _sample_path()
        path_xypsi = np.column_stack([xs, ys, psis])
        prof_rows = np.column_stack([vs, np.zeros_like(xs), rs, np.arange(len(xs)) * 0.2])
        state6 = np.array([1.0, 0.12, 0.08, 0.62, -0.02, 0.03], dtype=np.float64)
        prev_u = np.array([4.0, 4.5], dtype=np.float64)
        gp_res = np.array([0.01, -0.01, 0.005], dtype=np.float64)
        gate = DualHypothesisGpTrustGate(HydroParams(), LOCKED_WF_ESO_CONFIG, C02_TRUST_CONFIG)
        obs_56 = compose_observation_v3(state6, xs, ys, psis, kappas, vs, rs, arcs, 2, prev_u, gate, gp_res)
        py_raw = snap.predict_raw_action(obs_56)
        assert py_raw[2] == 0.0

        req = {
            "snapshot_file": str(snap_path),
            "expected_sha256": snap.sha256,
            "path": path_xypsi.tolist(),
            "profile": prof_rows.tolist(),
            "steps": [{
                "obs_56": [float(v) for v in obs_56],
                "state6": state6.tolist(),
                "prev_thrust": prev_u.tolist(),
                "trust_diag": {
                    "force_world": [0.0, 0.0], "moment_r": 0.0, "beta_gp": float(gate.beta_gp),
                    "score": 0.0, "last_r0": 0.0, "last_r1": 0.0, "last_d2": 0.0,
                    "last_eps0": [0.0, 0.0, 0.0],
                },
                "gp_step_res": gp_res.tolist(),
                "base_lead_s": 0.26, "offset": 2, "dt": 0.2, "cruise": 0.6,
                "projection_mode": "polyline_time",
            }],
        }
        proc = subprocess.run([str(cli)], input=json.dumps(req), text=True, capture_output=True, check=True)
        cpp_out = json.loads(proc.stdout)
        cpp_raw = np.asarray(cpp_out["steps"][0]["direct_raw_action"], dtype=np.float64)
        assert cpp_raw[2] == 0.0
        np.testing.assert_allclose(cpp_raw, py_raw, atol=1e-12, rtol=0.0)
    finally:
        vn.close()


def test_causal_reward_align_bit_exact_trajectory_and_immediate_sensitivity():
    schedule = [("nominal", "W1", "N1", 701)]
    cfg_2a = replace(DEFAULT_HORIZON_V9_CONFIG, yaw_rate_consistency_mode="derived_from_psi")
    common = dict(
        contract_path=CONTRACT, gp_snapshot=GP_POOLED, maneuver_seconds=12.0,
        eval_schedule=schedule, horizon_config=cfg_2a,
        action_smooth_weight=0.0, drop_unused_yaw_rate=True,
    )
    env_legacy = HorizonFusionEnv(**common, causal_reward_align=False)
    env_causal = HorizonFusionEnv(**common, causal_reward_align=True)
    try:
        actions = [
            np.array([0.2, -0.4, 0.1], dtype=np.float32),
            np.array([-0.1, 0.6, -0.2], dtype=np.float32),
            np.array([0.3, -0.2, 0.0], dtype=np.float32),
            np.array([0.0, 0.5, 0.3], dtype=np.float32),
            np.array([-0.2, -0.3, -0.1], dtype=np.float32),
            np.array([0.1, 0.2, 0.0], dtype=np.float32),
        ]
        obs_l, _ = env_legacy.reset(seed=42)
        obs_c, _ = env_causal.reset(seed=42)
        np.testing.assert_array_equal(obs_c, obs_l)

        rew_l, rew_c = [], []
        for a in actions:
            obs_l, rl, _, _, info_l = env_legacy.step(a)
            obs_c, rc, _, _, info_c = env_causal.step(a)
            np.testing.assert_array_equal(obs_c, obs_l)
            np.testing.assert_array_equal(info_c["queued_thrust"], info_l["queued_thrust"])
            rew_l.append(rl)
            rew_c.append(rc)
        # Causal reward at tick t equals legacy reward at tick t+1 (exact 1-tick causal shift).
        np.testing.assert_allclose(rew_c[:-1], rew_l[1:], atol=1e-12, rtol=0.0)

        # Immediate causality check: changing a_0 alters reward_0 immediately only when aligned.
        a_zero = np.zeros(3, dtype=np.float32)
        a_push = np.array([0.5, 1.0, 0.0], dtype=np.float32)
        for aligned, expect_diff in ((False, False), (True, True)):
            e = env_causal if aligned else env_legacy
            e.reset_eval_cycle()
            e.reset(seed=42)
            _, r0_zero, _, _, _ = e.step(a_zero)
            e.reset_eval_cycle()
            e.reset(seed=42)
            _, r0_push, _, _, _ = e.step(a_push)
            if expect_diff:
                assert abs(r0_push - r0_zero) > 1e-4
            else:
                assert r0_push == pytest.approx(r0_zero, abs=1e-12)
    finally:
        env_legacy.close()
        env_causal.close()


def test_regime_reward_offsets_and_hw_dr_reproducibility():
    schedule = [("nominal", "W0", "N0", 801), ("nominal", "W2", "N2", 802)]
    cfg_2a = replace(DEFAULT_HORIZON_V9_CONFIG, yaw_rate_consistency_mode="derived_from_psi")
    offsets = {("W0", "N0"): -3.5, ("W2", "N2"): -13.0}
    env_raw = HorizonFusionEnv(
        contract_path=CONTRACT, gp_snapshot=GP_POOLED, maneuver_seconds=10.0,
        eval_schedule=schedule, horizon_config=cfg_2a, drop_unused_yaw_rate=True,
        causal_reward_align=True,
    )
    env_cen = HorizonFusionEnv(
        contract_path=CONTRACT, gp_snapshot=GP_POOLED, maneuver_seconds=10.0,
        eval_schedule=schedule, horizon_config=cfg_2a, drop_unused_yaw_rate=True,
        causal_reward_align=True, regime_reward_offsets=offsets,
    )
    env_hw = HorizonFusionEnv(
        contract_path=CONTRACT, gp_snapshot=GP_POOLED, maneuver_seconds=10.0,
        eval_schedule=schedule, horizon_config=cfg_2a, drop_unused_yaw_rate=True,
        causal_reward_align=True, hw_dr_prob=1.0,
    )
    try:
        act = np.array([0.1, -0.3, 0.0], dtype=np.float32)
        for expected_offset in (-3.5, -13.0):
            env_raw.reset(seed=1)
            env_cen.reset(seed=1)
            _, r_raw, _, _, info_raw = env_raw.step(act)
            _, r_cen, _, _, info_cen = env_cen.step(act)
            assert info_cen["raw_reward"] == pytest.approx(r_raw, abs=1e-12)
            assert r_cen == pytest.approx(r_raw - expected_offset, abs=1e-12)

        obs_hw, info_hw = env_hw.reset(seed=1)
        assert info_hw["hw_dr_active"] is True
        for _ in range(5):
            obs_hw, r_hw, _, _, step_hw = env_hw.step(act)
            assert np.all(np.isfinite(obs_hw)) and np.isfinite(r_hw)
            assert step_hw["solver_ok"] is True

        # Ensure sampled actuator lag never enters the stiff RK4 unstable zone across many seeds.
        rk4_h = env_hw.dt / max(1, int(env_hw._base.model.rk4_substeps))
        for s in range(25):
            _, info_s = env_hw.reset(seed=5000 + s)
            tau = float(info_s["hw_tau_t_s"])
            assert tau == 0.0 or tau >= 0.8 * rk4_h - 1e-12
    finally:
        env_raw.close()
        env_cen.close()
        env_hw.close()


def test_train_seed_v9_fix_pipeline_smoke(tmp_path):
    from train_horizon_ppo_v9 import train_seed

    summary = train_seed(
        seed=11,
        run_prefix="smoke_v9_fix",
        total_steps=16,
        n_envs=1,
        n_steps=8,
        batch_size=8,
        n_epochs=1,
        ent_coef=0.0,
        log_std_init=-1.2,
        log_std_max_end=-2.3,
        eval_freq_steps=8,
        min_best_save_steps=8,
        n_eval_episodes=3,
        device="cpu",
        out_root=tmp_path,
        yaw_rate_consistency_mode="derived_from_psi",
        drop_unused_yaw_rate=True,
        causal_reward_align=True,
        center_regime_rewards=True,
        hw_dr_prob=0.5,
        solver_lib=DEFAULT_LIB_PATH,
    )
    assert summary["drop_unused_yaw_rate"] is True
    assert summary["causal_reward_align"] is True
    assert summary["center_regime_rewards"] is True
    assert summary["regime_reward_offsets"] is not None
    assert len(summary["regime_reward_offsets"]) == len(REGIMES)
    # Final policy std should respect the annealed upper bound exp(-2.3) ~= 0.1003.
    final_std = summary["eval_history"][-1]["policy_std"]
    assert len(final_std) == 3
    assert max(final_std) <= float(np.exp(-2.3)) + 1e-4
    for key in ("best_snapshot", "final_snapshot"):
        assert summary[key] is not None
        assert summary[key]["max_dead_yaw_rate"] == 0.0
        assert summary[key]["max_composed_z2_diff"] < 1e-12


def test_warmstart_actor_from_obs_prior_and_smoke(tmp_path):
    from train_horizon_ppo_v9 import train_seed

    summary = train_seed(
        seed=13,
        run_prefix="smoke_v9_ws",
        total_steps=16,
        n_envs=1,
        n_steps=8,
        batch_size=8,
        n_epochs=1,
        learning_rate=3e-4,
        clip_range=0.15,
        gamma=0.95,
        gae_lambda=0.92,
        ent_coef=0.0,
        log_std_init=-1.3,
        log_std_max_end=-2.0,
        eval_freq_steps=8,
        min_best_save_steps=8,
        n_eval_episodes=3,
        device="cpu",
        out_root=tmp_path,
        yaw_rate_consistency_mode="derived_from_psi",
        drop_unused_yaw_rate=True,
        causal_reward_align=True,
        center_regime_rewards=True,
        warmstart_k_dn=-0.80,
        warmstart_k_dpsi=-0.25,
        warmstart_steps=150,
        solver_lib=DEFAULT_LIB_PATH,
    )
    assert summary["warmstart_fit"] is not None
    assert summary["warmstart_fit"]["final_rmse"] < 0.03
    assert summary["warmstart_init_eval"] is not None
    assert summary["warmstart_init_eval"]["solver_failures"] == 0
    for key in ("best_snapshot", "final_snapshot"):
        assert summary[key] is not None
        assert summary[key]["max_dead_yaw_rate"] == 0.0
        assert summary[key]["max_composed_z2_diff"] < 1e-12


