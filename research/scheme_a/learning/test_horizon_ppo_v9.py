"""Unit & parity tests for Phase D (v9) horizon PPO env, Z2 equivariance, and JSON snapshot."""
from __future__ import annotations

import numpy as np
import pytest
from stable_baselines3 import PPO
from stable_baselines3.common.vec_env import DummyVecEnv
import torch

from eval_robustness_ablation import CONTRACT, GP_POOLED
from fusion_controller import DualHypothesisGpTrustGate, HorizonShapingAction, mirror_horizon_action_z2
from horizon_ppo_v9 import (
    ACTION_V9_DIM,
    ACTION_V9_PARITY,
    C02_TRUST_CONFIG,
    DEFAULT_HORIZON_V9_CONFIG,
    EquivariantHorizonPolicy,
    HorizonFusionEnv,
    HorizonPolicySnapshot,
    LOCKED_WF_ESO_CONFIG,
    OBS_V3_DIM,
    SymmetricVecNormalizeV3,
    action_v9_to_horizon,
    canonicalize_se2_v3_np,
    compose_observation_v3,
    export_horizon_policy_snapshot,
    mirror_obs_v3_np,
)
from ppo_proposal_node import reference_arcs_and_curvature
from usv_rl.dynamics import HydroParams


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
    a = np.array([0.4, -0.5, 0.25])
    h = action_v9_to_horizon(a)
    assert abs(h.delta_psi_rad - 0.14) < 1e-12
    assert abs(h.delta_beta_gp) == 0.0
    assert abs(h.rho_eso - 0.94) < 1e-12
    assert abs(h.delta_lead_s - 0.03) < 1e-12
    h_mir = action_v9_to_horizon(a * ACTION_V9_PARITY)
    assert h_mir == mirror_horizon_action_z2(h)
    assert DEFAULT_HORIZON_V9_CONFIG.min_rho_eso <= h.rho_eso <= 1.0


def test_equivariant_policy_and_snapshot_export_parity(tmp_path):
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

        snap_path = tmp_path / "horizon_policy.json"
        meta = export_horizon_policy_snapshot(model, vn, snap_path)
        assert meta["max_torch_diff"] < 1e-5
        assert meta["max_z2_diff"] < 1e-12
        snap = HorizonPolicySnapshot.from_json(snap_path)
        assert snap.sha256 == meta["sha256"]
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
            act = np.array([0.25 if step % 2 == 0 else -0.25, 0.5, -0.5], dtype=np.float32)
            next_obs, reward, term, trunc, step_info = env.step(act)
            assert next_obs.shape == (OBS_V3_DIM,)
            assert np.all(np.isfinite(next_obs))
            assert np.isfinite(reward)
            assert step_info["solver_ok"] is True
            assert 0.0 <= step_info["beta_gp"] <= 1.0
    finally:
        env.close()
