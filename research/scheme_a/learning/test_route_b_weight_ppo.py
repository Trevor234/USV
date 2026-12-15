#!/usr/bin/env python3
"""Unit tests for Route B (v10) weight-modulation PPO, obs-v4 symmetries, and C ABI integration."""
from __future__ import annotations

from pathlib import Path
import numpy as np
import pytest
import torch
from stable_baselines3 import PPO
from stable_baselines3.common.vec_env import DummyVecEnv

from calibrate_phase_b import E2_V2
from eval_robustness_ablation import GP_POOLED
from fusion_controller import HorizonShapingAction, mirror_horizon_action_z2
from route_b_weight_ppo import (
    ACTION_PARITY_BY_MODE,
    MODE_HYBRID_6D,
    MODE_PURE_4D,
    OBS_V4_DIM,
    EquivariantRouteBPolicy,
    ObsV4HistoryBuffer,
    RouteBFusionEnv,
    RouteBPolicySnapshot,
    SymmetricVecNormalizeV4,
    WeightBoxConfig,
    WeightModulationState,
    export_route_b_policy_snapshot,
    mirror_obs_v4_np,
)


def test_weight_box_encode_decode_and_rate_limit():
    box = WeightBoxConfig()
    a0 = box.init_weight_action()
    q_ct, q_psi, rd, rho = box.decode_weights(a0)
    assert np.isclose(q_ct, box.init_q_ct, rtol=1e-6)
    assert np.isclose(q_psi, box.init_q_psi, rtol=1e-6)
    assert np.isclose(rd, box.init_rd, rtol=1e-6)
    assert np.isclose(rho, box.init_rho_eso, rtol=1e-6)

    state = WeightModulationState(box)
    eff0 = state.reset()
    # Jump to extreme +1 -> clamped by max_delta_action!
    eff1, h1 = state.step(np.array([1.0, 1.0, -1.0, -1.0]), mode=MODE_PURE_4D, base_delta_psi=0.05)
    assert np.all(np.abs(eff1 - eff0) <= box.max_delta_action + 1e-12)
    assert box.q_ct_min <= h1.q_ct <= box.q_ct_max
    assert box.q_psi_min <= h1.q_psi <= box.q_psi_max
    assert box.rd_min <= h1.rd <= box.rd_max
    assert box.rho_eso_min <= h1.rho_eso <= box.rho_eso_max
    assert h1.delta_n_m == 0.0

    # Mirror horizon action preserves Z2-even cost weights and flips signed reference offsets.
    h_hyb = HorizonShapingAction(delta_psi_rad=0.12, delta_n_m=-0.08, q_ct=310.0, q_psi=22.0, rd=1.15)
    h_mir = mirror_horizon_action_z2(h_hyb)
    assert h_mir.delta_psi_rad == -0.12
    assert h_mir.delta_n_m == 0.08
    assert h_mir.q_ct == 310.0 and h_mir.q_psi == 22.0 and h_mir.rd == 1.15


def test_obs_v4_history_z2_symmetry():
    h1 = ObsV4HistoryBuffer(4)
    h2 = ObsV4HistoryBuffer(4)
    rng = np.random.default_rng(7)
    for _ in range(5):
        u = rng.uniform(-10.0, 10.0, size=2)
        v, r, e_ct, w_bu, w_bv = rng.normal(size=5)
        h1.push(u_applied=u, v_meas=v, r_meas=r, e_ct=e_ct, w_bu=w_bu, w_bv=w_bv)
        # Port-starboard mirror: swap T_L <-> T_R, negate v, r, e_ct, w_bv; keep w_bu.
        h2.push(u_applied=u[::-1], v_meas=-v, r_meas=-r, e_ct=-e_ct, w_bu=w_bu, w_bv=-w_bv)

    eff_w = np.array([0.3, -0.4, 0.5, 0.2])
    e1 = h1.compute_extra_16(e_ct=0.12, e_lag=-0.05, eff_weight_action=eff_w, kappa_now=0.1, kappa_ahead=0.2)
    e2 = h2.compute_extra_16(e_ct=-0.12, e_lag=-0.05, eff_weight_action=eff_w, kappa_now=-0.1, kappa_ahead=-0.2)

    obs1 = np.zeros(OBS_V4_DIM, dtype=np.float32)
    obs2 = np.zeros(OBS_V4_DIM, dtype=np.float32)
    obs1[56:] = e1
    obs2[56:] = e2
    mir1 = mirror_obs_v4_np(obs1)
    assert np.allclose(mir1[56:], obs2[56:], atol=1e-6)


@pytest.mark.parametrize("mode", [MODE_PURE_4D, MODE_HYBRID_6D])
def test_policy_z2_se2_equivariance_and_snapshot_roundtrip(tmp_path: Path, mode: str):
    box = WeightBoxConfig()
    act_dim = int(ACTION_PARITY_BY_MODE[mode].size)
    init_bias = [0.0] * act_dim
    init_bias[:4] = box.init_weight_action().tolist()

    def _make():
        return RouteBFusionEnv(
            contract_path=E2_V2,
            gp_snapshot=GP_POOLED,
            mode=mode,
            weight_box=box,
            eval_schedule=[("nominal", "W0", "N0", 9000)],
            hw_dr_prob=0.0,
        )

    vec = SymmetricVecNormalizeV4(DummyVecEnv([_make]), norm_obs=True, norm_reward=False)
    try:
        model = PPO(
            EquivariantRouteBPolicy,
            vec,
            n_steps=16,
            batch_size=16,
            device="cpu",
            policy_kwargs={
                "route_b_mode": mode,
                "init_action_bias": init_bias,
                "net_arch": {"pi": [32, 32], "vf": [32, 32]},
                "activation_fn": torch.nn.Tanh,
            },
        )
        obs = vec.reset()
        for _ in range(3):
            a, _ = model.predict(obs, deterministic=True)
            obs, _, _, info = vec.step(a)
            # Confirm weights actually reached native C++ solver!
            raw_env = vec.venv.envs[0]
            q_got, _, rd_got, _ = raw_env.controller.solver.get_cost_weights()
            assert np.isclose(q_got[1], info[0]["q_ct"], rtol=1e-12)
            assert np.isclose(q_got[2], info[0]["q_psi"], rtol=1e-12)
            assert np.isclose(rd_got[0], info[0]["rd"], rtol=1e-12)
            assert np.isclose(rd_got[0], rd_got[1], atol=1e-12)

        # Export snapshot and test exact Z2 + SE(2) symmetry and PyTorch parity!
        snap_path = export_route_b_policy_snapshot(
            model, vec, tmp_path / f"{mode}.json", mode=mode, weight_box=box,
        )
        snap = RouteBPolicySnapshot.from_json(snap_path)
        rng = np.random.default_rng(123)
        raw_batch = rng.normal(size=(32, OBS_V4_DIM)).astype(np.float32)
        parity = ACTION_PARITY_BY_MODE[mode]

        max_pt_diff = 0.0
        max_z2_err = 0.0
        max_se2_err = 0.0
        for row in raw_batch:
            a_snap = snap.predict_raw_action(row)
            a_mir = snap.predict_raw_action(mirror_obs_v4_np(row))
            max_z2_err = max(max_z2_err, float(np.max(np.abs(a_mir - a_snap * parity))))

            row_rot = row.copy()
            row_rot[3] = 0.99
            row_rot[4] = -0.14
            a_rot = snap.predict_raw_action(row_rot)
            max_se2_err = max(max_se2_err, float(np.max(np.abs(a_rot - a_snap))))

            obs_norm = vec.normalize_obs(row[None, :])
            a_pt, _ = model.predict(obs_norm, deterministic=True)
            a_pt_clip = np.clip(a_pt[0], -1.0, 1.0)
            max_pt_diff = max(max_pt_diff, float(np.max(np.abs(a_pt_clip - a_snap))))

        assert max_z2_err <= 1e-14, f"Z2 equivariance error too large: {max_z2_err}"
        assert max_se2_err == 0.0, f"SE(2) invariance violated: {max_se2_err}"
        assert max_pt_diff < 1e-5, f"PyTorch vs JSON snapshot mismatch: {max_pt_diff}"
    finally:
        vec.close()
