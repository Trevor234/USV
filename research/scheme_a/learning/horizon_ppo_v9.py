#!/usr/bin/env python3
"""Horizon-level physics-informed Z2-equivariant PPO (Phase D / v9).

Implements:
- 56-D observation contract `ppo-obs-v3` (43-D `ppo-obs-v2` + 13-D observer/GP diagnostics)
- Exact mixed-parity Z2 reflection & SE(2) invariance across `SymmetricVecNormalizeV3`
  and `EquivariantHorizonPolicy` (`[-1, 1]^3` -> `delta_psi_rad`, `rho_eso`, `delta_lead_s`)
- Pure-JSON `HorizonPolicySnapshot` for zero-delay C++/Python deterministic inference
- `HorizonFusionEnv` closed-loop training environment anchored to Option B's `c02` dual WF-ESO.
"""
from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, replace
import hashlib
import json
import math
from pathlib import Path
from typing import Any

import gymnasium as gym
from gymnasium import spaces
import numpy as np
from stable_baselines3.common.distributions import DiagGaussianDistribution
from stable_baselines3.common.policies import ActorCriticPolicy
from stable_baselines3.common.running_mean_std import RunningMeanStd
from stable_baselines3.common.vec_env import VecNormalize
from stable_baselines3.common.vec_env.base_vec_env import VecEnvStepReturn
import torch
from torch import nn

from fusion_controller import (
    DT,
    DualHypothesisGpTrustGate,
    FusionController,
    GpTrustGateConfig,
    HorizonShapingAction,
    HorizonShapingConfig,
    WorldFrameDOBConfig,
    YAW_RATE_CONSISTENCY_MODES,
    kinematic_yaw_rates,
    mirror_horizon_action_z2,
    reference_window_options,
)
from fusion_solver import FusionSolver, FusionSolverError
from gp_model import MultiChannelSparseGP
from ppo_proposal_node import (
    DEFAULT_LOOKAHEAD,
    advance_progress,
    compose_observation_scheme_a,
    reference_arcs_and_curvature,
)
from probe_horizon_leverage_d0 import curvature_preview
from usv_rl.dynamics import HydroParams, USVDynamicModel
from usv_rl.envs.reward import TrackingCostParams
from usv_rl.observation import apply_thrust_limits

OBS_V3_CONTRACT_VERSION = "ppo-obs-v3"
OBS_V3_DIM = 56
ACTION_V9_DIM = 4
ACTION_V9_3D_DIM = 3

# Base odd indices in 43-D ppo-obs-v2:
#   v(1), r(2), sin(e_psi)(5), r_ref_p(8), 8 x [dy_b, kappa_k]
_ODD_V2_IDXS = (
    (1, 2, 5, 8)
    + tuple(9 + 4 * k + 1 for k in range(8))
    + tuple(9 + 4 * k + 2 for k in range(8))
)
# New odd channels in 43..55:
#   w_bv(49), w_br(50), g_v(52), g_r(53), eps0_v(54), eps0_r(55)
_ODD_V3_DIAG_IDXS = (49, 50, 52, 53, 54, 55)
ODD_OBS_V3_IDXS = _ODD_V2_IDXS + _ODD_V3_DIAG_IDXS

OBS_V3_SE2_MASK = np.ones(OBS_V3_DIM, dtype=np.float32)
OBS_V3_SE2_MASK[3:5] = 0.0  # mask sin(psi), cos(psi)

OBS_V3_PERM_MATRIX = np.eye(OBS_V3_DIM, dtype=np.float32)
OBS_V3_PERM_MATRIX[ODD_OBS_V3_IDXS, ODD_OBS_V3_IDXS] = -1.0
OBS_V3_PERM_MATRIX[41:43, 41:43] = np.array([[0.0, 1.0], [1.0, 0.0]], dtype=np.float32)

# Action parities: delta_psi(-1), delta_n(-1), delta_r(-1), delta_lead_s(+1)
ACTION_V9_PARITY = np.array([-1.0, -1.0, -1.0, 1.0], dtype=np.float32)
# Active 3-D parities when unused delta_r (index 2) is dropped: delta_psi(-1), delta_n(-1), delta_lead_s(+1)
ACTION_V9_3D_PARITY = np.array([-1.0, -1.0, 1.0], dtype=np.float32)

DEFAULT_FROZEN_LEAD_S = 0.26
D12_K_CRAB = 0.05
D12_K_KAPPA = 0.50
D12_PSI_MAX_RAD = 0.25
D12_RHO_ESO = 0.98
D12_LEAD_S = 0.20

D12SK_K_CRAB = 0.05
D12SK_STAGE_KAPPA_GAIN = 0.50
D12SK_PSI_MAX_RAD = 0.25
D12SK_RHO_ESO = 0.98
D12SK_LEAD_S = 0.20

MAX_DELTA_PSI_RAD = 0.35
RESIDUAL_DELTA_PSI_SCALE = 0.20
MAX_DELTA_N_M = 0.25
RESIDUAL_DELTA_N_SCALE = 0.25
DEFAULT_DN_DECAY = 0.98
MAX_DELTA_R_RADPS = 0.25
RESIDUAL_DELTA_R_SCALE = 0.25
MAX_STAGE_KAPPA_PSI_RAD = 0.30
MIN_RHO_ESO = 0.92
MAX_RHO_ESO = 1.00
RESIDUAL_RHO_ESO_SCALE = 0.04
MIN_LEAD_S = 0.14
MAX_LEAD_S = 0.34
RESIDUAL_LEAD_S_SCALE = 0.08

# Legacy absolute mapping constants (used only when loading pre-r2 snapshots without "mode").
RHO_ESO_MID = 0.96
RHO_ESO_HALF = 0.04
MAX_DELTA_LEAD_S = 0.12

DEFAULT_HORIZON_V9_CONFIG = HorizonShapingConfig(
    psi_decay=1.0,
    max_delta_psi_rad=MAX_DELTA_PSI_RAD,
    min_rho_eso=MIN_RHO_ESO,
    min_lead_s=MIN_LEAD_S,
    max_lead_s=MAX_LEAD_S,
    dn_decay=DEFAULT_DN_DECAY,
    max_delta_n_m=MAX_DELTA_N_M,
    max_delta_r_radps=MAX_DELTA_R_RADPS,
    max_stage_kappa_psi_rad=MAX_STAGE_KAPPA_PSI_RAD,
)

C02_TRUST_CONFIG = GpTrustGateConfig(
    enabled=True,
    alpha_max=0.08,
    d0=0.2,
    s_score=0.12,
    tau0=0.0,
    alpha_beta=0.35,
    beta_min=0.0,
    beta_init=0.5,
    score_clip=2.0,
    sigma_u=0.02,
    sigma_v=0.02,
    sigma_r=0.01,
    gamma_d=0.0,
    alpha_min_wrench=0.0,
    f_ref_n=4.0,
    m_ref_nm=1.0,
)
LOCKED_WF_ESO_CONFIG = WorldFrameDOBConfig(
    enabled=True,
    pole_force=0.80,
    pole_moment=0.86,
    filter_velocity_for_mpc=True,
)
_HYDRO_FIELDS = set(HydroParams.__dataclass_fields__)


def mirror_obs_v3_np(obs: np.ndarray) -> np.ndarray:
    """Apply port-starboard Z2 reflection to batched or 1-D 56-D `ppo-obs-v3`."""
    arr = np.asarray(obs, dtype=np.float32)
    return arr @ OBS_V3_PERM_MATRIX


def canonicalize_se2_v3_np(obs: np.ndarray) -> np.ndarray:
    """Zero absolute heading (indices 3, 4) for SE(2) invariance."""
    arr = np.asarray(obs, dtype=np.float32)
    return arr * OBS_V3_SE2_MASK


def symmetrize_obs_v3_rms(rms: RunningMeanStd) -> None:
    """Project VecNormalize running mean/var onto SE(2) x Z2 observation symmetries."""
    rms.mean[3:5] = 0.0
    rms.var[3:5] = 1.0
    rms.mean[list(ODD_OBS_V3_IDXS)] = 0.0
    rms.mean[41:43] = rms.mean[41:43].mean()
    rms.var[41:43] = rms.var[41:43].mean()


def analytic_d12_base(
    state6: np.ndarray,
    gp_trust: DualHypothesisGpTrustGate,
    kappa_ahead: float,
    *,
    k_crab: float = D12_K_CRAB,
    k_kappa: float = D12_K_KAPPA,
    psi_max_rad: float = D12_PSI_MAX_RAD,
    rho_eso: float = D12_RHO_ESO,
    lead_s: float = D12_LEAD_S,
    frozen_lead_s: float = DEFAULT_FROZEN_LEAD_S,
) -> tuple[float, float, float]:
    """Return exact WP-D0 D12 physics prior `(base_delta_psi_rad, rho_eso, delta_lead_s)`."""
    psi = float(state6[2])
    fx_w, fy_w = (float(v) for v in gp_trust.force_world)
    w_bv = -math.sin(psi) * fx_w + math.cos(psi) * fy_w
    raw_psi = k_crab * w_bv + k_kappa * float(kappa_ahead)
    base_delta_psi = max(-psi_max_rad, min(psi_max_rad, raw_psi))
    return base_delta_psi, float(rho_eso), float(lead_s - frozen_lead_s)


def analytic_d12sk_base(
    state6: np.ndarray,
    gp_trust: DualHypothesisGpTrustGate,
    *,
    k_crab: float = D12SK_K_CRAB,
    psi_max_rad: float = D12SK_PSI_MAX_RAD,
    rho_eso: float = D12SK_RHO_ESO,
    lead_s: float = D12SK_LEAD_S,
    stage_kappa_gain: float = D12SK_STAGE_KAPPA_GAIN,
    frozen_lead_s: float = DEFAULT_FROZEN_LEAD_S,
) -> tuple[float, float, float, float]:
    """Return D12_sk physics prior `(base_delta_psi_rad, rho_eso, delta_lead_s, stage_kappa_gain)`."""
    psi = float(state6[2])
    fx_w, fy_w = (float(v) for v in gp_trust.force_world)
    w_bv = -math.sin(psi) * fx_w + math.cos(psi) * fy_w
    base_delta_psi = max(-psi_max_rad, min(psi_max_rad, k_crab * w_bv))
    return base_delta_psi, float(rho_eso), float(lead_s - frozen_lead_s), float(stage_kappa_gain)


def action_v9_to_horizon(
    action: np.ndarray,
    *,
    base_delta_psi: float = 0.0,
    residual_mode: bool = True,
    mode: str | None = None,
    delta_psi_scale: float | None = None,
    max_delta_psi_rad: float = MAX_DELTA_PSI_RAD,
    delta_n_scale: float = RESIDUAL_DELTA_N_SCALE,
    max_delta_n_m: float = MAX_DELTA_N_M,
    delta_r_scale: float = RESIDUAL_DELTA_R_SCALE,
    max_delta_r_radps: float = MAX_DELTA_R_RADPS,
    stage_kappa_gain: float | None = None,
    d12_rho_eso: float = D12_RHO_ESO,
    rho_eso_scale: float = RESIDUAL_RHO_ESO_SCALE,
    min_rho_eso: float = MIN_RHO_ESO,
    max_rho_eso: float = MAX_RHO_ESO,
    d12_lead_s: float = D12_LEAD_S,
    lead_s_scale: float = RESIDUAL_LEAD_S_SCALE,
    min_lead_s: float = MIN_LEAD_S,
    max_lead_s: float = MAX_LEAD_S,
    frozen_lead_s: float = DEFAULT_FROZEN_LEAD_S,
) -> HorizonShapingAction:
    """Map normalized `a in [-1, 1]^{4 or 3}` to typed `HorizonShapingAction`."""
    flat = np.asarray(action, dtype=np.float64).reshape(-1)
    resolved_mode = mode
    if resolved_mode is None:
        if not residual_mode:
            resolved_mode = "absolute"
        elif flat.size == ACTION_V9_DIM:
            resolved_mode = "d12_residual_4d"
        else:
            resolved_mode = "d12_residual"

    if resolved_mode in ("d12_residual_4d", "d12sk_residual_4d"):
        a = np.clip(flat.reshape(4), -1.0, 1.0)
        psi_scale = RESIDUAL_DELTA_PSI_SCALE if delta_psi_scale is None else float(delta_psi_scale)
        delta_psi = max(-max_delta_psi_rad, min(max_delta_psi_rad, float(base_delta_psi) + psi_scale * float(a[0])))
        delta_n = max(-max_delta_n_m, min(max_delta_n_m, float(delta_n_scale) * float(a[1])))
        delta_r = max(-max_delta_r_radps, min(max_delta_r_radps, float(delta_r_scale) * float(a[2])))
        lead_s = max(min_lead_s, min(max_lead_s, float(d12_lead_s) + float(lead_s_scale) * float(a[3])))
        if stage_kappa_gain is None:
            eff_sk = D12SK_STAGE_KAPPA_GAIN if resolved_mode == "d12sk_residual_4d" else 0.0
        else:
            eff_sk = float(stage_kappa_gain)
        return HorizonShapingAction(
            delta_psi_rad=delta_psi,
            delta_beta_gp=0.0,
            rho_eso=float(d12_rho_eso),
            delta_lead_s=lead_s - float(frozen_lead_s),
            delta_n_m=delta_n,
            delta_r_radps=delta_r,
            stage_kappa_gain=eff_sk,
        )

    a = np.clip(flat.reshape(3), -1.0, 1.0)
    if resolved_mode == "d12_residual":
        psi_scale = RESIDUAL_DELTA_PSI_SCALE if delta_psi_scale is None else float(delta_psi_scale)
        delta_psi = max(-max_delta_psi_rad, min(max_delta_psi_rad, float(base_delta_psi) + psi_scale * float(a[0])))
        rho_eso = max(min_rho_eso, min(max_rho_eso, float(d12_rho_eso) + float(rho_eso_scale) * float(a[1])))
        lead_s = max(min_lead_s, min(max_lead_s, float(d12_lead_s) + float(lead_s_scale) * float(a[2])))
        delta_lead = lead_s - float(frozen_lead_s)
    else:
        psi_scale = MAX_DELTA_PSI_RAD if delta_psi_scale is None else float(delta_psi_scale)
        delta_psi = psi_scale * float(a[0])
        rho_eso = RHO_ESO_MID + RHO_ESO_HALF * float(a[1])
        delta_lead = MAX_DELTA_LEAD_S * float(a[2])
    return HorizonShapingAction(
        delta_psi_rad=delta_psi,
        delta_beta_gp=0.0,
        rho_eso=rho_eso,
        delta_lead_s=delta_lead,
    )


def compose_observation_v3(
    state6: np.ndarray,
    ref_xs: np.ndarray,
    ref_ys: np.ndarray,
    ref_psis: np.ndarray,
    ref_kappas: np.ndarray,
    ref_v: np.ndarray,
    ref_r: np.ndarray,
    ref_s: np.ndarray,
    prog_idx: int,
    prev_thrust: np.ndarray,
    gp_trust: DualHypothesisGpTrustGate,
    gp_step_res: np.ndarray,
    lookahead: tuple[float, ...] = DEFAULT_LOOKAHEAD,
) -> np.ndarray:
    """Assemble 56-D float32 `ppo-obs-v3` from kinematics, gate diagnostics, and stage-0 GP."""
    obs_v2 = compose_observation_scheme_a(
        state6, ref_xs, ref_ys, ref_psis, ref_kappas, ref_v, ref_r, ref_s,
        prog_idx, prev_thrust, lookahead=lookahead,
    )
    psi = float(state6[2])
    c_psi, s_psi = math.cos(psi), math.sin(psi)
    fx_w, fy_w = (float(v) for v in gp_trust.force_world)
    w_bu = c_psi * fx_w + s_psi * fy_w
    w_bv = -s_psi * fx_w + c_psi * fy_w
    w_br = float(gp_trust.moment_r)
    g_res = np.asarray(gp_step_res, dtype=np.float64).reshape(3)
    eps0 = np.asarray(gp_trust.last_eps0, dtype=np.float64).reshape(3)
    diag13 = np.array(
        [
            math.log1p(max(0.0, float(gp_trust.last_r0))),
            math.log1p(max(0.0, float(gp_trust.last_r1))),
            math.log1p(max(0.0, float(gp_trust.last_d2))),
            float(gp_trust.score),
            float(gp_trust.beta_gp),
            w_bu / 10.0,
            w_bv / 10.0,
            w_br / 2.0,
            float(g_res[0]) / 0.1,
            float(g_res[1]) / 0.1,
            float(g_res[2]) / 0.1,
            float(eps0[1]) / 0.1,
            float(eps0[2]) / 0.1,
        ],
        dtype=np.float32,
    )
    out = np.concatenate((obs_v2, diag13), axis=0)
    if out.shape != (OBS_V3_DIM,) or not np.all(np.isfinite(out)):
        raise ValueError("ppo-obs-v3 contains invalid shape or non-finite values")
    return out


class SymmetricVecNormalizeV3(VecNormalize):
    """VecNormalize maintaining SE(2) x Z2 symmetry for 56-D `ppo-obs-v3`."""

    @staticmethod
    def _update_obs_rms(obs: np.ndarray, rms: RunningMeanStd) -> None:
        if obs.shape[1:] == OBS_V3_SE2_MASK.shape:
            rms.update(np.concatenate((obs, mirror_obs_v3_np(obs)), axis=0))
            symmetrize_obs_v3_rms(rms)
        else:
            rms.update(obs)

    def _update_obs(self, obs: np.ndarray | dict[str, np.ndarray]) -> None:
        if self.training and self.norm_obs:
            if isinstance(obs, dict):
                for key, rms in self.obs_rms.items():
                    self._update_obs_rms(obs[key], rms)
            else:
                self._update_obs_rms(obs, self.obs_rms)

    def reset(self) -> np.ndarray | dict[str, np.ndarray]:
        obs = self.venv.reset()
        self.old_obs = obs
        self.returns = np.zeros(self.num_envs)
        self._update_obs(obs)
        return self.normalize_obs(obs)

    def step_wait(self) -> VecEnvStepReturn:
        obs, rewards, dones, infos = self.venv.step_wait()
        self.old_obs = obs
        self.old_reward = rewards
        self._update_obs(obs)
        obs = self.normalize_obs(obs)

        if self.training:
            self._update_reward(rewards)
        rewards = self.normalize_reward(rewards)

        for idx, done in enumerate(dones):
            if done and "terminal_observation" in infos[idx]:
                infos[idx]["terminal_observation"] = self.normalize_obs(infos[idx]["terminal_observation"])
        self.returns[dones] = 0.0
        return obs, rewards, dones, infos


class EquivariantHorizonPolicy(ActorCriticPolicy):
    """Mixed-parity Z2-equivariant & SE(2)-invariant diagonal-Gaussian policy/critic."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if not isinstance(self.observation_space, spaces.Box) or self.observation_space.shape != (OBS_V3_DIM,):
            raise ValueError(f"EquivariantHorizonPolicy requires Box({OBS_V3_DIM})")
        if not isinstance(self.action_dist, DiagGaussianDistribution) or self.action_space.shape not in (
            (ACTION_V9_DIM,),
            (ACTION_V9_3D_DIM,),
        ):
            raise ValueError(
                f"EquivariantHorizonPolicy requires DiagGaussian Box({ACTION_V9_DIM}) or Box({ACTION_V9_3D_DIM})"
            )
        self.register_buffer("se2_mask", torch.tensor(OBS_V3_SE2_MASK))
        self.register_buffer("z2_perm_mat", torch.tensor(OBS_V3_PERM_MATRIX))
        action_parity = (
            ACTION_V9_3D_PARITY if self.action_space.shape == (ACTION_V9_3D_DIM,) else ACTION_V9_PARITY
        )
        self.register_buffer("action_parity_vec", torch.tensor(action_parity))
        # Initialize residual head near zero so training begins smoothly on top of D12.
        nn.init.orthogonal_(self.action_net.weight, gain=0.01)
        if self.action_net.bias is not None:
            nn.init.zeros_(self.action_net.bias)

    def _equivariant_latent(self, obs: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        obs_c = obs * self.se2_mask
        obs_m = obs_c @ self.z2_perm_mat
        features = self.extract_features(torch.cat((obs_c, obs_m), dim=0))
        if self.share_features_extractor:
            latent_pi, latent_vf = self.mlp_extractor(features)
        else:
            pi_features, vf_features = features
            latent_pi = self.mlp_extractor.forward_actor(pi_features)
            latent_vf = self.mlp_extractor.forward_critic(vf_features)

        mean_c, mean_m = self.action_net(latent_pi).chunk(2, dim=0)
        value_c, value_m = self.value_net(latent_vf).chunk(2, dim=0)
        mean_actions = 0.5 * (mean_c + mean_m * self.action_parity_vec)
        values = 0.5 * (value_c + value_m)
        return mean_actions, values

    def forward(
        self, obs: torch.Tensor, deterministic: bool = False,
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        mean_actions, values = self._equivariant_latent(obs)
        dist = self.action_dist.proba_distribution(mean_actions, self.log_std)
        actions = dist.get_actions(deterministic=deterministic)
        return actions.reshape(-1, *self.action_space.shape), values, dist.log_prob(actions)

    def _predict(self, observation: torch.Tensor, deterministic: bool = False) -> torch.Tensor:
        return self.get_distribution(observation).get_actions(deterministic=deterministic)

    def evaluate_actions(
        self, obs: torch.Tensor, actions: torch.Tensor,
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        mean_actions, values = self._equivariant_latent(obs)
        dist = self.action_dist.proba_distribution(mean_actions, self.log_std)
        return values, dist.log_prob(actions), dist.entropy()

    def get_distribution(self, obs: torch.Tensor) -> DiagGaussianDistribution:
        mean_actions, _ = self._equivariant_latent(obs)
        return self.action_dist.proba_distribution(mean_actions, self.log_std)

    def predict_values(self, obs: torch.Tensor) -> torch.Tensor:
        _, values = self._equivariant_latent(obs)
        return values


@dataclass(frozen=True)
class HorizonPolicySnapshot:
    """Pure-NumPy (and C++-Eigen portable) frozen snapshot of EquivariantHorizonPolicy + VecNormalize."""

    obs_dim: int
    action_dim: int
    clip_obs: float
    epsilon: float
    obs_mean: np.ndarray
    obs_var: np.ndarray
    se2_mask: np.ndarray
    z2_perm_mat: np.ndarray
    action_parity: np.ndarray
    weights: tuple[np.ndarray, ...]
    biases: tuple[np.ndarray, ...]
    mode: str = "d12_residual_4d"
    max_delta_psi_rad: float = MAX_DELTA_PSI_RAD
    delta_psi_scale: float = RESIDUAL_DELTA_PSI_SCALE
    max_delta_n_m: float = MAX_DELTA_N_M
    delta_n_scale: float = RESIDUAL_DELTA_N_SCALE
    dn_decay: float = DEFAULT_DN_DECAY
    max_delta_r_radps: float = MAX_DELTA_R_RADPS
    delta_r_scale: float = RESIDUAL_DELTA_R_SCALE
    stage_kappa_gain: float = 0.0
    max_stage_kappa_psi_rad: float = MAX_STAGE_KAPPA_PSI_RAD
    d12_k_crab: float = D12_K_CRAB
    d12_k_kappa: float = D12_K_KAPPA
    d12_psi_max_rad: float = D12_PSI_MAX_RAD
    d12_rho_eso: float = D12_RHO_ESO
    rho_eso_scale: float = RESIDUAL_RHO_ESO_SCALE
    min_rho_eso: float = MIN_RHO_ESO
    max_rho_eso: float = MAX_RHO_ESO
    d12_lead_s: float = D12_LEAD_S
    lead_s_scale: float = RESIDUAL_LEAD_S_SCALE
    min_lead_s: float = MIN_LEAD_S
    max_lead_s: float = MAX_LEAD_S
    frozen_lead_s: float = DEFAULT_FROZEN_LEAD_S
    sha256: str = ""
    yaw_rate_consistency_mode: str = "legacy"
    max_yaw_rate_inconsistency_radps: float = 0.05

    @classmethod
    def from_json(cls, path: Path) -> "HorizonPolicySnapshot":
        raw_bytes = Path(path).read_bytes()
        doc = json.loads(raw_bytes.decode("utf-8"))
        if doc.get("obs_contract_version") != OBS_V3_CONTRACT_VERSION:
            raise ValueError(f"unexpected obs_contract_version: {doc.get('obs_contract_version')!r}")
        act_dim = int(doc["action_dim"])
        if int(doc["obs_dim"]) != OBS_V3_DIM or act_dim not in (3, ACTION_V9_DIM):
            raise ValueError("snapshot dimensions do not match ppo-obs-v3 / v9 action contract")
        layers = doc["actor_layers"]
        weights = tuple(np.asarray(layer["weight"], dtype=np.float64) for layer in layers)
        biases = tuple(np.asarray(layer["bias"], dtype=np.float64) for layer in layers)
        mapping = doc.get("action_mapping", {})
        yaw_rate_mode = mapping.get("yaw_rate_consistency_mode", "legacy")
        if yaw_rate_mode not in YAW_RATE_CONSISTENCY_MODES:
            raise ValueError("invalid action_mapping.yaw_rate_consistency_mode")
        yaw_rate_bound = mapping.get("max_yaw_rate_inconsistency_radps", 0.05)
        if type(yaw_rate_bound) not in (int, float):
            raise ValueError("action_mapping.max_yaw_rate_inconsistency_radps must be numeric")
        try:
            yaw_rate_bound = float(yaw_rate_bound)
        except OverflowError:
            yaw_rate_bound = math.inf
        if not math.isfinite(yaw_rate_bound) or yaw_rate_bound < 0.0:
            raise ValueError("action_mapping.max_yaw_rate_inconsistency_radps must be finite and nonnegative")
        mode = str(mapping.get("mode", "d12_residual_4d" if act_dim == 4 else "absolute"))
        default_psi_scale = (
            RESIDUAL_DELTA_PSI_SCALE
            if mode in ("d12_residual", "d12sk_residual_4d", "d12_residual_4d")
            else MAX_DELTA_PSI_RAD
        )
        return cls(
            obs_dim=int(doc["obs_dim"]),
            action_dim=act_dim,
            clip_obs=float(doc["clip_obs"]),
            epsilon=float(doc["epsilon"]),
            obs_mean=np.asarray(doc["obs_mean"], dtype=np.float64),
            obs_var=np.asarray(doc["obs_var"], dtype=np.float64),
            se2_mask=np.asarray(doc["se2_mask"], dtype=np.float64),
            z2_perm_mat=np.asarray(doc["z2_perm_mat"], dtype=np.float64),
            action_parity=np.asarray(doc["action_parity"], dtype=np.float64),
            weights=weights,
            biases=biases,
            mode=mode,
            max_delta_psi_rad=float(mapping.get("max_delta_psi_rad", MAX_DELTA_PSI_RAD)),
            delta_psi_scale=float(mapping.get("delta_psi_rad_scale", default_psi_scale)),
            max_delta_n_m=float(mapping.get("max_delta_n_m", MAX_DELTA_N_M)),
            delta_n_scale=float(mapping.get("delta_n_m_scale", RESIDUAL_DELTA_N_SCALE)),
            dn_decay=float(mapping.get("dn_decay", DEFAULT_DN_DECAY)),
            max_delta_r_radps=float(mapping.get("max_delta_r_radps", MAX_DELTA_R_RADPS)),
            delta_r_scale=float(mapping.get("delta_r_radps_scale", RESIDUAL_DELTA_R_SCALE)),
            stage_kappa_gain=float(mapping.get("stage_kappa_gain", D12SK_STAGE_KAPPA_GAIN if mode == "d12sk_residual_4d" else 0.0)),
            max_stage_kappa_psi_rad=float(mapping.get("max_stage_kappa_psi_rad", MAX_STAGE_KAPPA_PSI_RAD)),
            d12_k_crab=float(mapping.get("d12_k_crab", D12_K_CRAB)),
            d12_k_kappa=float(mapping.get("d12_k_kappa", D12_K_KAPPA)),
            d12_psi_max_rad=float(mapping.get("d12_psi_max_rad", D12_PSI_MAX_RAD)),
            d12_rho_eso=float(mapping.get("d12_rho_eso", D12_RHO_ESO)),
            rho_eso_scale=float(mapping.get("rho_eso_scale", mapping.get("rho_eso_half", RESIDUAL_RHO_ESO_SCALE))),
            min_rho_eso=float(mapping.get("min_rho_eso", MIN_RHO_ESO)),
            max_rho_eso=float(mapping.get("max_rho_eso", MAX_RHO_ESO)),
            d12_lead_s=float(mapping.get("d12_lead_s", D12_LEAD_S)),
            lead_s_scale=float(mapping.get("delta_lead_s_scale", RESIDUAL_LEAD_S_SCALE)),
            min_lead_s=float(mapping.get("min_lead_s", MIN_LEAD_S)),
            max_lead_s=float(mapping.get("max_lead_s", MAX_LEAD_S)),
            frozen_lead_s=float(mapping.get("frozen_lead_s", DEFAULT_FROZEN_LEAD_S)),
            sha256=hashlib.sha256(raw_bytes).hexdigest(),
            yaw_rate_consistency_mode=yaw_rate_mode,
            max_yaw_rate_inconsistency_radps=yaw_rate_bound,
        )

    def horizon_config(self) -> HorizonShapingConfig:
        return HorizonShapingConfig(
            psi_decay=1.0,
            max_delta_psi_rad=self.max_delta_psi_rad,
            min_rho_eso=self.min_rho_eso,
            min_lead_s=self.min_lead_s,
            max_lead_s=self.max_lead_s,
            dn_decay=self.dn_decay,
            max_delta_n_m=self.max_delta_n_m,
            max_delta_r_radps=self.max_delta_r_radps,
            max_stage_kappa_psi_rad=self.max_stage_kappa_psi_rad,
            yaw_rate_consistency_mode=self.yaw_rate_consistency_mode,
            max_yaw_rate_inconsistency_radps=self.max_yaw_rate_inconsistency_radps,
        )

    def _mlp_forward(self, obs_norm_masked: np.ndarray) -> np.ndarray:
        x = obs_norm_masked
        for w, b in zip(self.weights[:-1], self.biases[:-1]):
            x = np.tanh(x @ w.T + b)
        return x @ self.weights[-1].T + self.biases[-1]

    def predict_raw_action(self, obs_raw: np.ndarray) -> np.ndarray:
        """Evaluate deterministic clipped [-1, 1]^{3 or 4} policy action from unnormalized 56-D obs."""
        raw = np.asarray(obs_raw, dtype=np.float64).reshape(self.obs_dim)
        norm = np.clip((raw - self.obs_mean) / np.sqrt(self.obs_var + self.epsilon), -self.clip_obs, self.clip_obs)
        obs_c = norm * self.se2_mask
        obs_m = obs_c @ self.z2_perm_mat
        mean_c = self._mlp_forward(obs_c)
        mean_m = self._mlp_forward(obs_m)
        mean = 0.5 * (mean_c + mean_m * self.action_parity)
        return np.clip(mean, -1.0, 1.0)

    def raw_to_horizon_action(
        self,
        raw_act: np.ndarray,
        *,
        state6: np.ndarray | None = None,
        gp_trust: DualHypothesisGpTrustGate | None = None,
        kappa_ahead: float = 0.0,
        base_delta_psi: float | None = None,
    ) -> HorizonShapingAction:
        if self.mode == "d12_residual_4d":
            if base_delta_psi is None:
                if state6 is None or gp_trust is None:
                    raise ValueError("d12_residual_4d mode requires either base_delta_psi or (state6, gp_trust)")
                base_delta_psi, _, _ = analytic_d12_base(
                    state6,
                    gp_trust,
                    kappa_ahead,
                    k_crab=self.d12_k_crab,
                    k_kappa=self.d12_k_kappa,
                    psi_max_rad=self.d12_psi_max_rad,
                    rho_eso=self.d12_rho_eso,
                    lead_s=self.d12_lead_s,
                    frozen_lead_s=self.frozen_lead_s,
                )
            return action_v9_to_horizon(
                raw_act,
                base_delta_psi=float(base_delta_psi),
                mode="d12_residual_4d",
                delta_psi_scale=self.delta_psi_scale,
                max_delta_psi_rad=self.max_delta_psi_rad,
                delta_n_scale=self.delta_n_scale,
                max_delta_n_m=self.max_delta_n_m,
                delta_r_scale=self.delta_r_scale,
                max_delta_r_radps=self.max_delta_r_radps,
                stage_kappa_gain=0.0,
                d12_rho_eso=self.d12_rho_eso,
                d12_lead_s=self.d12_lead_s,
                lead_s_scale=self.lead_s_scale,
                min_lead_s=self.min_lead_s,
                max_lead_s=self.max_lead_s,
                frozen_lead_s=self.frozen_lead_s,
            )
        if self.mode == "d12sk_residual_4d":
            if base_delta_psi is None:
                if state6 is None or gp_trust is None:
                    raise ValueError("d12sk_residual_4d mode requires either base_delta_psi or (state6, gp_trust)")
                base_delta_psi, _, _, _ = analytic_d12sk_base(
                    state6,
                    gp_trust,
                    k_crab=self.d12_k_crab,
                    psi_max_rad=self.d12_psi_max_rad,
                    rho_eso=self.d12_rho_eso,
                    lead_s=self.d12_lead_s,
                    stage_kappa_gain=self.stage_kappa_gain,
                    frozen_lead_s=self.frozen_lead_s,
                )
            return action_v9_to_horizon(
                raw_act,
                base_delta_psi=float(base_delta_psi),
                mode="d12sk_residual_4d",
                delta_psi_scale=self.delta_psi_scale,
                max_delta_psi_rad=self.max_delta_psi_rad,
                delta_n_scale=self.delta_n_scale,
                max_delta_n_m=self.max_delta_n_m,
                delta_r_scale=self.delta_r_scale,
                max_delta_r_radps=self.max_delta_r_radps,
                stage_kappa_gain=self.stage_kappa_gain,
                d12_rho_eso=self.d12_rho_eso,
                d12_lead_s=self.d12_lead_s,
                lead_s_scale=self.lead_s_scale,
                min_lead_s=self.min_lead_s,
                max_lead_s=self.max_lead_s,
                frozen_lead_s=self.frozen_lead_s,
            )
        if self.mode != "d12_residual":
            return action_v9_to_horizon(
                raw_act,
                residual_mode=False,
                mode="absolute",
                delta_psi_scale=self.delta_psi_scale,
            )
        if base_delta_psi is None:
            if state6 is None or gp_trust is None:
                raise ValueError("d12_residual mode requires either base_delta_psi or (state6, gp_trust)")
            base_delta_psi, _, _ = analytic_d12_base(
                state6,
                gp_trust,
                kappa_ahead,
                k_crab=self.d12_k_crab,
                k_kappa=self.d12_k_kappa,
                psi_max_rad=self.d12_psi_max_rad,
                rho_eso=self.d12_rho_eso,
                lead_s=self.d12_lead_s,
                frozen_lead_s=self.frozen_lead_s,
            )
        return action_v9_to_horizon(
            raw_act,
            base_delta_psi=float(base_delta_psi),
            residual_mode=True,
            mode="d12_residual",
            delta_psi_scale=self.delta_psi_scale,
            max_delta_psi_rad=self.max_delta_psi_rad,
            d12_rho_eso=self.d12_rho_eso,
            rho_eso_scale=self.rho_eso_scale,
            min_rho_eso=self.min_rho_eso,
            max_rho_eso=self.max_rho_eso,
            d12_lead_s=self.d12_lead_s,
            lead_s_scale=self.lead_s_scale,
            min_lead_s=self.min_lead_s,
            max_lead_s=self.max_lead_s,
            frozen_lead_s=self.frozen_lead_s,
        )

    def predict_horizon_action(
        self,
        obs_raw: np.ndarray,
        *,
        state6: np.ndarray | None = None,
        gp_trust: DualHypothesisGpTrustGate | None = None,
        kappa_ahead: float = 0.0,
        base_delta_psi: float | None = None,
    ) -> HorizonShapingAction:
        raw_act = self.predict_raw_action(obs_raw)
        return self.raw_to_horizon_action(
            raw_act,
            state6=state6,
            gp_trust=gp_trust,
            kappa_ahead=kappa_ahead,
            base_delta_psi=base_delta_psi,
        )


def export_horizon_policy_snapshot(
    model,
    vecnorm: VecNormalize,
    out_json: Path,
    extra_meta: dict | None = None,
    *,
    horizon_config: HorizonShapingConfig | None = None,
) -> dict:
    """Export trained `EquivariantHorizonPolicy` + `SymmetricVecNormalizeV3` to verified JSON."""
    policy = model.policy
    if not isinstance(policy, EquivariantHorizonPolicy):
        raise TypeError(f"Expected EquivariantHorizonPolicy, got {type(policy)}")
    actor_net = policy.mlp_extractor.policy_net
    hidden_linears = [m for m in actor_net if isinstance(m, nn.Linear)]
    layers = [
        {"weight": m.weight.detach().cpu().numpy().tolist(), "bias": m.bias.detach().cpu().numpy().tolist()}
        for m in hidden_linears
    ]
    w_out = policy.action_net.weight.detach().cpu().numpy()
    b_out = policy.action_net.bias.detach().cpu().numpy()
    is_3d_compat = w_out.shape[0] == ACTION_V9_3D_DIM
    if is_3d_compat:
        # Pad the unused delta_r slot (index 2) with exact zeros so exported JSON remains
        # 100% compatible with 4-D d12_residual_4d Python/C++ consumers.
        w_pad = np.zeros((ACTION_V9_DIM, w_out.shape[1]), dtype=w_out.dtype)
        b_pad = np.zeros((ACTION_V9_DIM,), dtype=b_out.dtype)
        w_pad[[0, 1, 3], :] = w_out
        b_pad[[0, 1, 3]] = b_out
        layers.append({"weight": w_pad.tolist(), "bias": b_pad.tolist()})
    else:
        layers.append({"weight": w_out.tolist(), "bias": b_out.tolist()})
    export_meta = dict(extra_meta or {})
    if is_3d_compat:
        export_meta.setdefault("dropped_unused_yaw_rate", True)
    rms = vecnorm.obs_rms
    doc = {
        "schema_version": "p1-horizon-policy-v2",
        "obs_contract_version": OBS_V3_CONTRACT_VERSION,
        "obs_dim": OBS_V3_DIM,
        "action_dim": ACTION_V9_DIM,
        "clip_obs": float(vecnorm.clip_obs),
        "epsilon": float(vecnorm.epsilon),
        "obs_mean": rms.mean.astype(float).tolist(),
        "obs_var": rms.var.astype(float).tolist(),
        "se2_mask": OBS_V3_SE2_MASK.astype(float).tolist(),
        "z2_perm_mat": OBS_V3_PERM_MATRIX.astype(float).tolist(),
        "action_parity": ACTION_V9_PARITY.astype(float).tolist(),
        "activation": "tanh",
        "action_mapping": {
            "mode": "d12_residual_4d",
            "d12_k_crab": D12_K_CRAB,
            "d12_k_kappa": D12_K_KAPPA,
            "stage_kappa_gain": 0.0,
            "max_stage_kappa_psi_rad": MAX_STAGE_KAPPA_PSI_RAD,
            "d12_psi_max_rad": D12_PSI_MAX_RAD,
            "d12_rho_eso": D12_RHO_ESO,
            "d12_lead_s": D12_LEAD_S,
            "delta_psi_rad_scale": RESIDUAL_DELTA_PSI_SCALE,
            "max_delta_psi_rad": MAX_DELTA_PSI_RAD,
            "delta_n_m_scale": RESIDUAL_DELTA_N_SCALE,
            "max_delta_n_m": MAX_DELTA_N_M,
            "dn_decay": DEFAULT_DN_DECAY,
            "delta_r_radps_scale": RESIDUAL_DELTA_R_SCALE,
            "max_delta_r_radps": MAX_DELTA_R_RADPS,
            "min_rho_eso": MIN_RHO_ESO,
            "max_rho_eso": MAX_RHO_ESO,
            "frozen_lead_s": DEFAULT_FROZEN_LEAD_S,
            "delta_lead_s_scale": RESIDUAL_LEAD_S_SCALE,
            "min_lead_s": MIN_LEAD_S,
            "max_lead_s": MAX_LEAD_S,
        },
        "actor_layers": layers,
        "extra_meta": export_meta,
    }
    if horizon_config is not None:
        doc["action_mapping"].update(
            yaw_rate_consistency_mode=horizon_config.yaw_rate_consistency_mode,
            max_yaw_rate_inconsistency_radps=float(horizon_config.max_yaw_rate_inconsistency_radps),
        )
    out_json = Path(out_json)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

    # Verify strict numerical parity & exact Z2 equivariance (raw + composed 4-D) after export.
    snap = HorizonPolicySnapshot.from_json(out_json)
    rng = np.random.default_rng(12345)
    sample_obs = rng.normal(0.0, 0.5, size=(16, OBS_V3_DIM)).astype(np.float32)
    sample_obs[:, 47] = np.clip(rng.uniform(0.0, 1.0, size=16), 0.0, 1.0)
    max_torch_diff = 0.0
    max_z2_diff = 0.0
    max_composed_z2_diff = 0.0
    max_dead_yaw_rate = 0.0
    for idx, obs_row in enumerate(sample_obs):
        obs_norm = vecnorm.normalize_obs(obs_row)
        act_torch, _ = model.predict(obs_norm, deterministic=True)
        if is_3d_compat:
            act_torch_4d = np.array([act_torch[0], act_torch[1], 0.0, act_torch[2]], dtype=np.float64)
        else:
            act_torch_4d = np.asarray(act_torch, dtype=np.float64)
        act_snap = snap.predict_raw_action(obs_row)
        max_torch_diff = max(max_torch_diff, float(np.max(np.abs(act_torch_4d - act_snap))))
        if is_3d_compat:
            max_dead_yaw_rate = max(max_dead_yaw_rate, abs(float(act_snap[2])))
        obs_mir = mirror_obs_v3_np(obs_row.astype(np.float64))
        act_mir = snap.predict_raw_action(obs_mir)
        max_z2_diff = max(max_z2_diff, float(np.max(np.abs(act_mir - act_snap * ACTION_V9_PARITY))))

        base_psi = float(rng.uniform(-D12_PSI_MAX_RAD, D12_PSI_MAX_RAD))
        h_a = snap.raw_to_horizon_action(act_snap, base_delta_psi=base_psi)
        h_b = snap.raw_to_horizon_action(act_mir, base_delta_psi=-base_psi)
        h_exp = mirror_horizon_action_z2(h_a)
        max_composed_z2_diff = max(
            max_composed_z2_diff,
            abs(h_b.delta_psi_rad - h_exp.delta_psi_rad),
            abs(h_b.delta_n_m - h_exp.delta_n_m),
            abs(h_b.delta_r_radps - h_exp.delta_r_radps),
            abs(h_b.stage_kappa_gain - h_exp.stage_kappa_gain),
            abs(h_b.rho_eso - h_exp.rho_eso),
            abs(h_b.delta_lead_s - h_exp.delta_lead_s),
        )
    if max_torch_diff > 1e-5 or max_z2_diff > 1e-12 or max_composed_z2_diff > 1e-12 or (is_3d_compat and max_dead_yaw_rate > 0.0):
        raise RuntimeError(
            f"Export check failed: torch_diff={max_torch_diff}, z2_diff={max_z2_diff}, "
            f"composed_z2_diff={max_composed_z2_diff}, dead_yaw_rate={max_dead_yaw_rate}"
        )
    result = {
        "path": str(out_json),
        "sha256": snap.sha256,
        "max_torch_diff": max_torch_diff,
        "max_z2_diff": max_z2_diff,
        "max_composed_z2_diff": max_composed_z2_diff,
    }
    if is_3d_compat:
        result["max_dead_yaw_rate"] = max_dead_yaw_rate
    return result


def _sample_mismatch_hydro(base: HydroParams, bucket: str, rng: np.random.Generator) -> HydroParams:
    if bucket == "nominal":
        return replace(base)
    if bucket == "positive":
        m_scale = float(rng.uniform(1.00, 1.12))
        d_scale = float(rng.uniform(1.00, 1.18))
        return replace(
            base,
            mass=base.mass * m_scale,
            Xu=base.Xu * d_scale,
            Xuu=base.Xuu * d_scale,
            Nr=base.Nr * d_scale,
            Nrr=base.Nrr * d_scale,
        )
    if bucket == "negative":
        m_scale = float(rng.uniform(0.92, 1.00))
        d_scale = float(rng.uniform(0.85, 1.00))
        return replace(
            base,
            mass=base.mass * m_scale,
            Xu=base.Xu * d_scale,
            Xuu=base.Xuu * d_scale,
            Nr=base.Nr * d_scale,
            Nrr=base.Nrr * d_scale,
        )
    raise ValueError(f"unknown mismatch bucket: {bucket!r}")


class HorizonFusionEnv(gym.Env):
    """Closed-loop v9 Gymnasium environment wrapping Option B's `c02` + `FusionController`."""

    metadata = {"render_modes": []}

    def __init__(
        self,
        *,
        contract_path: Path,
        gp_snapshot: Path,
        solver_lib: str | None = None,
        regimes: tuple[str, ...] | None = None,
        wrench_levels: tuple[str, ...] | None = None,
        noise_levels: tuple[str, ...] | None = None,
        mismatch_buckets: tuple[str, ...] = ("positive", "nominal", "negative"),
        action_smooth_weight: float = 0.01,
        surge_lag_weight: float = 15.0,
        eval_schedule: list[tuple[str, str, str, int]] | None = None,
        kinematic_consistency_weight: float = 0.0,
        horizon_config: HorizonShapingConfig | None = None,
        decouple_path_tangent: bool = True,
        corridor_hinge_weight: float = 0.0,
        corridor_hinge_thresh_m: float = 0.20,
        unused_yaw_rate_action_weight: float = 0.0,
        drop_unused_yaw_rate: bool = False,
        causal_reward_align: bool = False,
        regime_reward_offsets: dict[tuple[str, str], float] | None = None,
        hw_dr_prob: float = 0.0,
        hw_dr_max_odom_delay_ticks: int = 1,
        hw_dr_max_actuator_lag_s: float = 0.10,
        hw_dr_thrust_scale_jitter: float = 0.05,
        max_consecutive_solver_failures: int | None = 5,
        **env_kwargs: Any,
    ) -> None:
        super().__init__()
        from eval_robustness_ablation import NOISE_PRESETS, REGIMES, WRENCH_PRESETS
        from usv_rl.envs.usv_tracking_env import UsvTrackingEnv

        if max_consecutive_solver_failures is not None and (
            isinstance(max_consecutive_solver_failures, bool)
            or not isinstance(max_consecutive_solver_failures, int)
            or max_consecutive_solver_failures <= 0
        ):
            raise ValueError("max_consecutive_solver_failures must be None or a positive int")
        self.max_consecutive_solver_failures = max_consecutive_solver_failures

        self.horizon_config = horizon_config or DEFAULT_HORIZON_V9_CONFIG
        self.drop_unused_yaw_rate = bool(drop_unused_yaw_rate)
        if self.drop_unused_yaw_rate and self.horizon_config.yaw_rate_consistency_mode != "derived_from_psi":
            raise ValueError("drop_unused_yaw_rate requires yaw_rate_consistency_mode='derived_from_psi'")
        self.causal_reward_align = bool(causal_reward_align)
        self.hw_dr_prob = float(hw_dr_prob)
        self.hw_dr_max_odom_delay_ticks = hw_dr_max_odom_delay_ticks
        self.hw_dr_max_actuator_lag_s = float(hw_dr_max_actuator_lag_s)
        self.hw_dr_thrust_scale_jitter = float(hw_dr_thrust_scale_jitter)
        if not math.isfinite(self.hw_dr_prob) or not 0.0 <= self.hw_dr_prob <= 1.0:
            raise ValueError("hw_dr_prob must be finite and in [0, 1]")
        if isinstance(self.hw_dr_max_odom_delay_ticks, bool) or not isinstance(self.hw_dr_max_odom_delay_ticks, int) or self.hw_dr_max_odom_delay_ticks < 0:
            raise ValueError("hw_dr_max_odom_delay_ticks must be a nonnegative int")
        if not math.isfinite(self.hw_dr_max_actuator_lag_s) or self.hw_dr_max_actuator_lag_s < 0.0:
            raise ValueError("hw_dr_max_actuator_lag_s must be finite and nonnegative")
        if not math.isfinite(self.hw_dr_thrust_scale_jitter) or not 0.0 <= self.hw_dr_thrust_scale_jitter < 0.5:
            raise ValueError("hw_dr_thrust_scale_jitter must be finite and in [0, 0.5)")
        self._regime_reward_offsets: dict[tuple[str, str], float] = {}
        if regime_reward_offsets is not None:
            for key, val in regime_reward_offsets.items():
                if isinstance(key, str) and "/" in key:
                    pair = tuple(key.split("/", 1))
                else:
                    pair = (str(key[0]), str(key[1]))
                fval = float(val)
                if not math.isfinite(fval):
                    raise ValueError(f"regime_reward_offsets[{key!r}] must be finite")
                self._regime_reward_offsets[(str(pair[0]), str(pair[1]))] = fval

        self.corridor_hinge_weight = float(corridor_hinge_weight)
        self.corridor_hinge_thresh_m = float(corridor_hinge_thresh_m)
        self.unused_yaw_rate_action_weight = float(unused_yaw_rate_action_weight)
        for name, value in (
            ("corridor_hinge_weight", self.corridor_hinge_weight),
            ("corridor_hinge_thresh_m", self.corridor_hinge_thresh_m),
            ("unused_yaw_rate_action_weight", self.unused_yaw_rate_action_weight),
        ):
            if not math.isfinite(value) or value < 0.0:
                raise ValueError(f"{name} must be finite and nonnegative")

        defaults = {
            "path_type": "scheme_a_mix",
            "maneuver_seconds": 55.0,
            "maneuver_cruise_speed": (0.55, 0.85),
            "init_pos_noise": 0.03,
            "init_psi_noise": 0.03,
            "init_vel_noise": 0.015,
            "early_termination": False,
            "q_ct": 1800.0,
            "ct_linear_m": 0.30,
            "q_psi": 0.0,
            "q_u": 60.0,
            "q_v": 1.0,
            "q_r": 4.0,
            "r_thrust": 0.08,
            "r_dthrust": 0.25,
            "use_mode_energy": True,
            "r_cm": 0.02,
            "r_dm": 0.05,
            "drag_ff_gain": 1.0,
            "w_progress": 0.0,
            "reward_scale": 0.2,
            "hydro_dr_frac": 0.0,
            "thrust_delay_max_steps": 0,
        }
        defaults.update(env_kwargs)
        self._base = UsvTrackingEnv(**defaults)
        self.dt = self._base.dt
        self.t_max_thrust = float(self._base.t_max_thrust)
        self.d_t_max = float(self._base.d_t_max)
        self.contract_path = Path(contract_path)
        self.gp_snapshot = Path(gp_snapshot)
        if wrench_levels is None and noise_levels is None:
            self.regimes: tuple[str, ...] | None = (
                tuple(regimes)
                if regimes is not None
                else (
                    "R0_clean",
                    "R1_wrench_mod",
                    "R2_wrench_strong",
                    "R3_noise_rtk",
                    "R4_combined_nominal",
                    "R5_combined_harsh",
                )
            )
            for r_name in self.regimes:
                if r_name not in REGIMES:
                    raise ValueError(f"unknown regime: {r_name!r}")
            self._regimes_map: dict[str, tuple[str, str]] = {
                r_name: (str(REGIMES[r_name][0]), str(REGIMES[r_name][1])) for r_name in self.regimes
            }
            self.wrench_levels = tuple(dict.fromkeys(self._regimes_map[r][0] for r in self.regimes))
            self.noise_levels = tuple(dict.fromkeys(self._regimes_map[r][1] for r in self.regimes))
        else:
            if regimes is not None:
                raise ValueError("pass either regimes or wrench_levels/noise_levels, not both")
            self.regimes = None
            self._regimes_map = {}
            self.wrench_levels = tuple(wrench_levels) if wrench_levels is not None else ("W0", "W1", "W2")
            self.noise_levels = tuple(noise_levels) if noise_levels is not None else ("N0", "N1", "N2")
        self.mismatch_buckets = tuple(mismatch_buckets)
        for lvl in self.wrench_levels:
            if lvl not in WRENCH_PRESETS:
                raise ValueError(f"unknown wrench level: {lvl!r}")
        for lvl in self.noise_levels:
            if lvl not in NOISE_PRESETS:
                raise ValueError(f"unknown noise level: {lvl!r}")
        for bkt in self.mismatch_buckets:
            if bkt not in ("positive", "nominal", "negative"):
                raise ValueError(f"unknown mismatch bucket: {bkt!r}")
        self.action_smooth_weight = float(action_smooth_weight)
        self.surge_lag_weight = float(surge_lag_weight)
        self.kinematic_consistency_weight = float(kinematic_consistency_weight)
        if not math.isfinite(self.kinematic_consistency_weight) or self.kinematic_consistency_weight < 0.0:
            raise ValueError("kinematic_consistency_weight must be finite and nonnegative")

        self._active_action_dim = ACTION_V9_3D_DIM if self.drop_unused_yaw_rate else ACTION_V9_DIM
        self.observation_space = spaces.Box(-np.inf, np.inf, (OBS_V3_DIM,), dtype=np.float32)
        self.action_space = spaces.Box(-1.0, 1.0, (self._active_action_dim,), dtype=np.float32)

        contract_doc = json.loads(self.contract_path.read_text(encoding="utf-8"))
        projection_mode = contract_doc.get("reference_projection_mode", "discrete_offset")
        lead_s = float(contract_doc["reference_lead_s"]) if "reference_lead_s" in contract_doc else None
        monotonic_window, window_back, window_ahead = reference_window_options(contract_doc)
        hydro_doc = contract_doc["hydro"]
        self.base_hydro = HydroParams(**{k: float(v) for k, v in hydro_doc.items() if k in _HYDRO_FIELDS})
        self._base.base_hydro = self.base_hydro
        self._base.cost_params = replace(
            self._base.cost_params, ff_xu=self.base_hydro.Xu, ff_xuu=self.base_hydro.Xuu,
        )

        self.gp = MultiChannelSparseGP.load(self.gp_snapshot)
        self.gp_trust = DualHypothesisGpTrustGate(self.base_hydro, LOCKED_WF_ESO_CONFIG, C02_TRUST_CONFIG)
        self.solver = FusionSolver.from_contract(
            self.contract_path, lib_path=solver_lib, require_solve_v2=decouple_path_tangent,
        )
        self.controller = FusionController(
            self.solver,
            gp=self.gp,
            hydro=self.base_hydro,
            t_min=-self.t_max_thrust,
            t_max=self.t_max_thrust,
            dt_max=self.d_t_max,
            cruise=float(contract_doc.get("cruise_speed", 0.6)),
            reference_offset=int(contract_doc.get("reference_start_offset", 2)),
            projection_mode=projection_mode,
            lead_s=lead_s,
            monotonic_window=monotonic_window,
            search_window_back=window_back,
            search_window_ahead=window_ahead,
            symmetrize_z2=True,
            smooth_ood=True,
            gp_rti_max_passes=1,
            gp_trust=self.gp_trust,
            decouple_path_tangent=decouple_path_tangent,
            horizon_config=self.horizon_config,
        )
        self._prev_x: np.ndarray | None = None
        self._prev_u: np.ndarray | None = None
        self._prev_cmd_tick: int | None = None
        self._prev_obs: np.ndarray | None = None
        self._prev_executed = np.zeros(2, dtype=np.float64)
        self._u_held = np.zeros(2, dtype=np.float64)
        self._x_obs = np.zeros(6, dtype=np.float64)
        self._target_state = np.zeros(6, dtype=np.float64)
        self._obs_arcs = np.zeros(1)
        self._obs_kappas = np.zeros(1)
        self._kappa_preview = np.zeros(1)
        self._obs_prog_idx = 0
        self._prev_action = np.zeros(self._active_action_dim, dtype=np.float64)
        self._cmd_tick = 0
        self._pending_gp_transition: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None
        self._hw_active = False
        self._hw_odom_delay_ticks = 0
        self._hw_tau_t_s = 0.0
        self._hw_thrust_scale = np.ones(2, dtype=np.float64)
        self._hw_actuator_thrust = np.zeros(2, dtype=np.float64)
        self._odom_history: deque[np.ndarray] = deque(maxlen=1)
        self._wrench = None
        self._noise = None
        self._regime: str | None = None
        self._wrench_level = "W0"
        self._noise_level = "N0"
        self._mismatch_bucket = "nominal"
        self._episode_solver_failures = 0
        self._consecutive_solver_failures = 0
        self._eval_schedule = list(eval_schedule) if eval_schedule is not None else None
        self._eval_cursor = 0

    def reset_eval_cycle(self) -> None:
        """Reset deterministic evaluation schedule index before each eval pass."""
        self._eval_cursor = 0

    def __getattr__(self, name: str) -> Any:
        base = self.__dict__.get("_base")
        if base is None:
            raise AttributeError(name)
        return getattr(base, name)

    def reset(self, *, seed: int | None = None, options: dict[str, Any] | None = None):
        from eval_robustness_ablation import ExternalWrenchProfile, NavigationNoiseModel

        base = self._base
        if self._eval_schedule is not None:
            bucket, wrench_lvl, noise_lvl, sched_seed = self._eval_schedule[
                self._eval_cursor % len(self._eval_schedule)
            ]
            self._eval_cursor += 1
            base.reset(seed=int(sched_seed), options=options)
            self._mismatch_bucket = str(bucket)
            plant_hydro = _sample_mismatch_hydro(
                self.base_hydro, self._mismatch_bucket, np.random.default_rng(int(sched_seed) + 17),
            )
            self._regime = None
            self._wrench_level = str(wrench_lvl)
            self._noise_level = str(noise_lvl)
            ep_seed = int(sched_seed)
        else:
            base.reset(seed=seed, options=options)
            self._mismatch_bucket = str(base._rng.choice(self.mismatch_buckets))
            plant_hydro = _sample_mismatch_hydro(self.base_hydro, self._mismatch_bucket, base._rng)
            if self.regimes is not None:
                regime_name = str(base._rng.choice(self.regimes))
                self._regime = regime_name
                self._wrench_level, self._noise_level = self._regimes_map[regime_name]
            else:
                self._regime = None
                self._wrench_level = str(base._rng.choice(self.wrench_levels))
                self._noise_level = str(base._rng.choice(self.noise_levels))
            ep_seed = seed if seed is not None else int(base._rng.integers(2**31 - 1))

        base.model.params = plant_hydro
        base.prev_thrust = np.zeros(2, dtype=np.float64)
        self.controller.reset_warmstart()

        self._prev_x = None
        self._prev_u = None
        self._prev_cmd_tick = None
        self._prev_obs = None
        self._prev_executed = np.zeros(2, dtype=np.float64)
        self._u_held = np.zeros(2, dtype=np.float64)
        self._prev_action = np.zeros(self._active_action_dim, dtype=np.float64)
        self._cmd_tick = 0
        self._pending_gp_transition = None
        self._episode_solver_failures = 0
        self._consecutive_solver_failures = 0

        self._hw_active = False
        self._hw_odom_delay_ticks = 0
        self._hw_tau_t_s = 0.0
        self._hw_thrust_scale = np.ones(2, dtype=np.float64)
        self._hw_actuator_thrust = np.zeros(2, dtype=np.float64)
        if self.hw_dr_prob > 0.0:
            hw_rng = np.random.default_rng(int(ep_seed) + 31337)
            if float(hw_rng.random()) < self.hw_dr_prob:
                self._hw_active = True
                if self.hw_dr_max_odom_delay_ticks > 0:
                    # Emphasize 1-tick odom delay (~60%) when HW DR triggers.
                    if self.hw_dr_max_odom_delay_ticks == 1:
                        self._hw_odom_delay_ticks = int(hw_rng.random() < 0.6)
                    else:
                        self._hw_odom_delay_ticks = int(hw_rng.integers(0, self.hw_dr_max_odom_delay_ticks + 1))
                if self.hw_dr_max_actuator_lag_s > 0.0:
                    rk4_h = self.dt / max(1, int(base.model.rk4_substeps))
                    min_stable_tau = 0.8 * rk4_h  # keeps |h / tau| <= 1.25 (RK4 limit is 2.785)
                    if self.hw_dr_max_actuator_lag_s <= min_stable_tau:
                        self._hw_tau_t_s = 0.0
                    elif float(hw_rng.random()) < 0.7:
                        self._hw_tau_t_s = float(hw_rng.uniform(min_stable_tau, self.hw_dr_max_actuator_lag_s))
                    else:
                        self._hw_tau_t_s = 0.0
                if self.hw_dr_thrust_scale_jitter > 0.0:
                    self._hw_thrust_scale = 1.0 + hw_rng.uniform(
                        -self.hw_dr_thrust_scale_jitter, self.hw_dr_thrust_scale_jitter, size=2,
                    )
        self._odom_history = deque(maxlen=self._hw_odom_delay_ticks + 1)

        self._wrench = ExternalWrenchProfile.from_preset(self._wrench_level, ep_seed)
        self._noise = NavigationNoiseModel.from_preset(self._noise_level, ep_seed, base.max_steps + 4)

        ref = base.reference
        self._obs_arcs, self._obs_kappas = reference_arcs_and_curvature(
            ref.xs, ref.ys, ref.v_ref, ref.r_ref,
        )
        self._kappa_preview = curvature_preview(np.column_stack([ref.xs, ref.ys, ref.psis]))
        self._obs_prog_idx = 0
        self._x_obs = self._observe_plant()
        self._target_state = self.controller.predict_delayed_state(self._x_obs, self._u_held, self.dt)
        obs = self._build_obs(self._target_state, self._u_held)
        if self.causal_reward_align:
            # Advance the predetermined tick-0 free roll (u_held=0) without touching gp_trust
            # so step(a_0) immediately observes the transition caused by a_0 (u_1).
            base.state = self._step_plant(self._u_held, t0_s=0.0)
            base.step_count += 1
            base._update_progress()
            e_ct_0, _ = base._ct_geometry()
            base._last_e_ct = e_ct_0
            base._episode_max_ct = max(base._episode_max_ct, abs(e_ct_0))
            base.prev_thrust = self._u_held.copy()
            x_obs_1 = self._observe_plant()
            self._pending_gp_transition = (self._x_obs, self._u_held.copy(), x_obs_1)
        info = base._info(0.0)
        info.update(
            ds_prog=0.0,
            traveled_s=0.0,
            mismatch_bucket=self._mismatch_bucket,
            regime=self._regime,
            wrench_level=self._wrench_level,
            noise_level=self._noise_level,
            beta_gp=float(self.gp_trust.beta_gp),
            hw_dr_active=self._hw_active,
            hw_odom_delay_ticks=self._hw_odom_delay_ticks,
            hw_tau_t_s=self._hw_tau_t_s,
        )
        return obs, info

    def _step_plant(self, u_cmd: np.ndarray, *, t0_s: float) -> np.ndarray:
        from eval_robustness_ablation import forward_with_wrench

        base = self._base
        if not self._hw_active:
            return forward_with_wrench(base.model, base.state, u_cmd, self._wrench, t0_s=t0_s)
        target = self._hw_thrust_scale * u_cmd
        rk4_h = self.dt / max(1, int(base.model.rk4_substeps))
        if self._hw_tau_t_s < 0.8 * rk4_h:
            self._hw_actuator_thrust = target.copy()
            return forward_with_wrench(base.model, base.state, target, self._wrench, t0_s=t0_s)
        from eval_hardware_nonideal_sensitivity import forward_with_actuator_lag

        state_next, act_next = forward_with_actuator_lag(
            base.model, base.state, self._hw_actuator_thrust, target, self._hw_tau_t_s, self._wrench, t0_s,
        )
        self._hw_actuator_thrust = act_next
        return state_next

    def _observe_plant(self) -> np.ndarray:
        base = self._base
        if self._hw_odom_delay_ticks > 0:
            self._odom_history.append(base.state.copy())
            measured = self._odom_history[0]
        else:
            measured = base.state
        return (
            measured.copy()
            if self._noise_level == "N0"
            else self._noise.corrupt(measured, base.step_count)
        )

    def _expand_action(self, action: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        a_active = np.clip(np.asarray(action, dtype=np.float64).reshape(self._active_action_dim), -1.0, 1.0)
        if self.drop_unused_yaw_rate:
            a_4d = np.array([a_active[0], a_active[1], 0.0, a_active[2]], dtype=np.float64)
        else:
            a_4d = a_active
        return a_active, a_4d

    def _compute_step_reward(
        self,
        *,
        u_applied: np.ndarray,
        ds_prog: float,
        a_active: np.ndarray,
        a_4d: np.ndarray,
        solver_ok: bool,
        mean_sq_dr: float,
        terminated: bool,
        reason: str,
    ) -> tuple[float, float]:
        base = self._base
        ref = base.reference
        reward = base._reward(u_applied, ds_prog)
        i_p = base.prog_idx
        v_ref_p = float(ref.v_ref[i_p])
        surge_lag = max(0.0, v_ref_p - float(base.state[3]))
        act_diff = a_active - self._prev_action
        reward -= base.cost_params.reward_scale * (
            self.action_smooth_weight * float(np.sum(np.square(act_diff)))
            + self.surge_lag_weight * (surge_lag * surge_lag)
        )
        if self.corridor_hinge_weight > 0.0:
            excess = max(0.0, abs(base._last_e_ct) - self.corridor_hinge_thresh_m)
            reward -= base.cost_params.reward_scale * self.corridor_hinge_weight * excess**2
        if (
            not self.drop_unused_yaw_rate
            and self.horizon_config.yaw_rate_consistency_mode == "derived_from_psi"
            and self.unused_yaw_rate_action_weight > 0.0
        ):
            reward -= (
                base.cost_params.reward_scale * self.unused_yaw_rate_action_weight * float(a_4d[2] * a_4d[2])
            )
        if not solver_ok:
            reward -= 5.0
        elif self.kinematic_consistency_weight > 0.0:
            reward -= base.cost_params.reward_scale * self.kinematic_consistency_weight * mean_sq_dr
        if terminated:
            reward += base.success_bonus if reason == "success" else -base.failure_penalty
        raw_reward = float(reward)
        if self._regime_reward_offsets:
            reward -= self._regime_reward_offsets.get((self._wrench_level, self._noise_level), 0.0)
        return float(reward), raw_reward

    def _build_obs(self, state6: np.ndarray, anchor_u: np.ndarray) -> np.ndarray:
        base = self._base
        ref = base.reference
        self._obs_prog_idx = advance_progress(
            ref.xs, ref.ys, float(state6[0]), float(state6[1]), self._obs_prog_idx,
        )
        gp_res0 = self.controller.observer_gp_residual(state6, anchor_u)
        return compose_observation_v3(
            state6, ref.xs, ref.ys, ref.psis, self._obs_kappas, ref.v_ref, ref.r_ref,
            self._obs_arcs, self._obs_prog_idx, anchor_u, self.gp_trust, gp_res0,
            lookahead=base.lookahead,
        )

    def step(self, action: np.ndarray):
        base = self._base
        a_active, a_4d = self._expand_action(action)
        kappa_ahead = float(self._kappa_preview[self._obs_prog_idx])
        base_delta_psi, _, _ = analytic_d12_base(self._target_state, self.gp_trust, kappa_ahead)
        horizon_act = action_v9_to_horizon(a_4d, base_delta_psi=base_delta_psi, mode="d12_residual_4d")
        ref = base.reference
        path = np.column_stack([ref.xs, ref.ys, ref.psis])
        profile = np.column_stack([ref.v_ref, np.zeros_like(ref.v_ref), ref.r_ref, ref.t])
        tick = self._cmd_tick if self.causal_reward_align else int(base.step_count)
        tick_shift = 0 if self._prev_cmd_tick is None else tick - self._prev_cmd_tick
        u_held = self._u_held.copy()

        solver_ok = True
        diag: dict[str, Any] = {}
        try:
            u0, diag = self.controller.step(
                self._target_state, path, profile, u_held, (0.0, 0.0), 0.0,
                prev_x=self._prev_x, prev_u=self._prev_u, tick_shift=tick_shift,
                horizon_action=horizon_act,
            )
            u_next, _ = apply_thrust_limits(u_held, u0, self.t_max_thrust, self.d_t_max, self.dt)
            self.controller.commit(u_next)
            self._prev_x = np.array(diag.get("pred_x", diag.get("rollout_x")), dtype=np.float64)
            self._prev_u = np.array(diag.get("pred_u", diag.get("rollout_u")), dtype=np.float64)
            self._prev_cmd_tick = tick
        except FusionSolverError as exc:
            solver_ok = False
            self._episode_solver_failures += 1
            self._consecutive_solver_failures += 1
            if (
                self.max_consecutive_solver_failures is not None
                and self._consecutive_solver_failures >= self.max_consecutive_solver_failures
            ):
                raise RuntimeError(
                    f"NMPC failed {self._consecutive_solver_failures} consecutive ticks "
                    f"(latest tick {tick}): {exc}"
                ) from exc
            self.controller.reset_warmstart()
            self._prev_x = self._prev_u = self._prev_cmd_tick = None
            u_next = u_held.copy()
        else:
            self._consecutive_solver_failures = 0

        mean_sq_dr = 0.0
        if solver_ok and self.kinematic_consistency_weight > 0.0:
            command_ref = diag["reference"]
            # The solver reference uses its fixed horizon step, even if the plant step differs.
            delta_r = command_ref[5, :-1] - kinematic_yaw_rates(command_ref[2], DT)
            mean_sq_dr = float(np.mean(np.square(delta_r)))

        if self.causal_reward_align:
            self._cmd_tick = tick + 1
            assert self._pending_gp_transition is not None
            prev_obs, u_prev_exec, x_obs_curr = self._pending_gp_transition
            gp_h1 = self.controller.observer_gp_residual(prev_obs, u_prev_exec)
            if not self.gp_trust.update(prev_obs, u_prev_exec, x_obs_curr, gp_h1, self.dt):
                self.gp_trust.reset()
            self._prev_obs = prev_obs
            self._prev_executed = u_prev_exec
            self._x_obs = x_obs_curr
            self._u_held = u_next
            self._target_state = self.controller.predict_delayed_state(self._x_obs, self._u_held, self.dt)
            obs = self._build_obs(self._target_state, self._u_held)

            plant_tick = int(base.step_count)
            base.state = self._step_plant(u_next, t0_s=plant_tick * self.dt)
            base.step_count += 1
            prev_s = base.traveled_s
            base._update_progress()
            ds_prog = base.traveled_s - prev_s
            x_obs_after = self._observe_plant()
            self._pending_gp_transition = (x_obs_curr, u_next.copy(), x_obs_after)

            u_applied = u_next
            # Compute _last_e_ct via _reward before updating _episode_max_ct and checking done.
            reward, raw_reward = self._compute_step_reward(
                u_applied=u_applied,
                ds_prog=ds_prog,
                a_active=a_active,
                a_4d=a_4d,
                solver_ok=solver_ok,
                mean_sq_dr=mean_sq_dr,
                terminated=False,
                reason="",
            )
            base._episode_max_ct = max(base._episode_max_ct, abs(base._last_e_ct))
            terminated, truncated, reason = base._check_done()
            if terminated:
                bonus = base.success_bonus if reason == "success" else -base.failure_penalty
                reward += bonus
                raw_reward += bonus
            base.prev_thrust = u_applied.copy()
            self._prev_action = a_active
        else:
            # Execute the 1-tick held thrust on the plant to match closed-loop NMPC timing.
            base.state = self._step_plant(u_held, t0_s=tick * self.dt)
            base.step_count += 1
            prev_s = base.traveled_s
            base._update_progress()
            ds_prog = base.traveled_s - prev_s

            u_applied = u_held
            reward, raw_reward = self._compute_step_reward(
                u_applied=u_applied,
                ds_prog=ds_prog,
                a_active=a_active,
                a_4d=a_4d,
                solver_ok=solver_ok,
                mean_sq_dr=mean_sq_dr,
                terminated=False,
                reason="",
            )
            base._episode_max_ct = max(base._episode_max_ct, abs(base._last_e_ct))
            terminated, truncated, reason = base._check_done()
            if terminated:
                bonus = base.success_bonus if reason == "success" else -base.failure_penalty
                reward += bonus
                raw_reward += bonus
            base.prev_thrust = u_held
            self._prev_action = a_active

            prev_obs = self._x_obs
            x_obs_next = self._observe_plant()
            gp_h1 = self.controller.observer_gp_residual(prev_obs, u_held)
            if not self.gp_trust.update(prev_obs, u_held, x_obs_next, gp_h1, self.dt):
                self.gp_trust.reset()
            self._prev_obs = prev_obs
            self._prev_executed = u_held
            self._x_obs = x_obs_next
            self._u_held = u_next
            self._target_state = self.controller.predict_delayed_state(self._x_obs, self._u_held, self.dt)
            obs = self._build_obs(self._target_state, self._u_held)

        info = base._info(ds_prog, reason=reason)
        info.update(
            applied_thrust=u_applied.copy(),
            queued_thrust=u_next.copy(),
            action_v9=a_4d.copy(),
            base_delta_psi=float(base_delta_psi),
            kappa_ahead=float(kappa_ahead),
            horizon_action=asdict(horizon_act),
            beta_gp=float(self.gp_trust.beta_gp),
            e_ct=float(base._last_e_ct),
            traveled_s=float(base.traveled_s),
            mismatch_bucket=self._mismatch_bucket,
            regime=self._regime,
            wrench_level=self._wrench_level,
            noise_level=self._noise_level,
            raw_reward=raw_reward,
            hw_dr_active=self._hw_active,
            hw_odom_delay_ticks=self._hw_odom_delay_ticks,
            hw_tau_t_s=self._hw_tau_t_s,
            solver_ok=solver_ok,
            solver_failures=self._episode_solver_failures,
        )
        if solver_ok and self.kinematic_consistency_weight > 0.0:
            info["yaw_rate_inconsistency_rms"] = math.sqrt(mean_sq_dr)
        return obs, float(reward), terminated, truncated, info

    def close(self) -> None:
        try:
            self.solver.close()
        finally:
            self._base.close()
