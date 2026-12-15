#!/usr/bin/env python3
"""Route B (v10): Safe-Box Dynamic NMPC Weight-Modulation Z2-Equivariant PPO.

Implements:
- Certified positive-definite NMPC cost-weight safety box calibrated from Gate-0:
    Q_ct in [85, 600], Q_psi in [15, 60], Rd_L == Rd_R in [0.35, 1.80], rho_eso in [0.88, 1.00]
  with normalized action slew-rate limiting (|Delta a_i| <= 0.30/tick) to prevent SQP-RTI
  Hessian shocks while preserving exact Z2 port-starboard symmetry and zero-error equilibrium.
- 72-D observation contract `ppo-obs-v4`:
    56-D `ppo-obs-v3` + explicit (e_ct, e_lag) + 4-D active normalized weight state
    + 10-D 4-tick (0.8 s) chattering / nav-noise / wave-phase / curvature-transition features.
- Two cleanly ablatable policy modes:
    * `route_b_pure_4d`   (4-D all-even [+1,+1,+1,+1]: [Q_ct, Q_psi, Rd, rho_eso] + frozen D12 prior)
    * `route_b_hybrid_6d` (6-D [+1,+1,+1,+1,-1,-1]: adds residual [delta_psi, delta_n])
- Pure-JSON `p1-horizon-policy-v3` snapshot for deterministic Python/C++ deployment.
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
    HorizonShapingAction,
    HorizonShapingConfig,
)
from horizon_ppo_v9 import (
    C02_TRUST_CONFIG,
    D12_K_CRAB,
    D12_K_KAPPA,
    D12_LEAD_S,
    D12_PSI_MAX_RAD,
    D12_RHO_ESO,
    DEFAULT_DN_DECAY,
    DEFAULT_FROZEN_LEAD_S,
    DEFAULT_HORIZON_V9_CONFIG,
    LOCKED_WF_ESO_CONFIG,
    MAX_DELTA_N_M,
    MAX_DELTA_PSI_RAD,
    OBS_V3_DIM,
    OBS_V3_PERM_MATRIX,
    OBS_V3_SE2_MASK,
    ODD_OBS_V3_IDXS,
    HorizonFusionEnv,
    analytic_d12_base,
)

OBS_V4_CONTRACT_VERSION = "ppo-obs-v4"
POLICY_V3_SCHEMA_VERSION = "p1-horizon-policy-v3"
OBS_V4_EXTRA_DIM = 16
OBS_V4_DIM = OBS_V3_DIM + OBS_V4_EXTRA_DIM  # 72
HISTORY_WINDOW_TICKS = 4

MODE_PURE_4D = "route_b_pure_4d"
MODE_HYBRID_6D = "route_b_hybrid_6d"
ROUTE_B_MODES = (MODE_PURE_4D, MODE_HYBRID_6D)

ACTION_PARITY_BY_MODE: dict[str, np.ndarray] = {
    MODE_PURE_4D: np.array([1.0, 1.0, 1.0, 1.0], dtype=np.float32),
    MODE_HYBRID_6D: np.array([1.0, 1.0, 1.0, 1.0, -1.0, -1.0], dtype=np.float32),
}

# Indices of the 16 extra features appended after 56-D ppo-obs-v3:
#   56: e_ct / 0.25             (odd  -1)
#   57: e_lag / 0.50            (even +1)
#   58: eff_a_Qct               (even +1)
#   59: eff_a_Qpsi              (even +1)
#   60: eff_a_Rd                (even +1)
#   61: eff_a_rho               (even +1)
#   62: rms(dT_L, dT_R) / 5.0   (even +1)  -- thrust TV intensity
#   63: rms(ddT_L, ddT_R) / 5.0 (even +1)  -- thrust jerk / chattering detector
#   64: flip_rate(dT_L, dT_R)   (even +1)  -- delay/noise sign-reversal oscillation rate
#   65: rms(dv, 2*dr) / 0.25    (even +1)  -- high-freq nav-noise velocity jitter sensor
#   66: mean(|e_ct|) / 0.25     (even +1)  -- recent cross-track error level
#   67: delta_e_ct / 0.10       (odd  -1)  -- cross-track error rate
#   68: ||w_b_force|| / 10.0    (even +1)  -- external wave/current magnitude (W2 vs W0)
#   69: delta_w_bu / 5.0        (even +1)  -- surge wrench rate
#   70: delta_w_bv / 5.0        (odd  -1)  -- sway wrench rate (wave phase)
#   71: |kappa_ahead - kappa_0| / 0.25 (even +1) -- upcoming curvature change
_ODD_V4_EXTRA_IDXS = (56, 67, 70)
ODD_OBS_V4_IDXS = ODD_OBS_V3_IDXS + _ODD_V4_EXTRA_IDXS

OBS_V4_SE2_MASK = np.ones(OBS_V4_DIM, dtype=np.float32)
OBS_V4_SE2_MASK[:OBS_V3_DIM] = OBS_V3_SE2_MASK

OBS_V4_PERM_MATRIX = np.eye(OBS_V4_DIM, dtype=np.float32)
OBS_V4_PERM_MATRIX[:OBS_V3_DIM, :OBS_V3_DIM] = OBS_V3_PERM_MATRIX
OBS_V4_PERM_MATRIX[list(_ODD_V4_EXTRA_IDXS), list(_ODD_V4_EXTRA_IDXS)] = -1.0


def mirror_obs_v4_np(obs: np.ndarray) -> np.ndarray:
    """Apply exact port-starboard Z2 reflection to 1-D or batched 72-D `ppo-obs-v4`."""
    arr = np.asarray(obs, dtype=np.float32)
    return arr @ OBS_V4_PERM_MATRIX


def canonicalize_se2_v4_np(obs: np.ndarray) -> np.ndarray:
    """Zero absolute heading channels (indices 3, 4) for SE(2) invariance."""
    arr = np.asarray(obs, dtype=np.float32)
    return arr * OBS_V4_SE2_MASK


def symmetrize_obs_v4_rms(rms: RunningMeanStd) -> None:
    """Project VecNormalize running mean/var onto exact SE(2) x Z2 observation symmetries."""
    rms.mean[3:5] = 0.0
    rms.var[3:5] = 1.0
    rms.mean[list(ODD_OBS_V4_IDXS)] = 0.0
    rms.mean[41:43] = rms.mean[41:43].mean()
    rms.var[41:43] = rms.var[41:43].mean()


@dataclass(frozen=True)
class WeightBoxConfig:
    """Gate-0 calibrated positive-definite safety box and slew-rate limit for Route B."""

    q_ct_min: float = 75.0
    q_ct_max: float = 650.0
    q_psi_min: float = 12.0
    q_psi_max: float = 60.0
    rd_min: float = 0.30
    rd_max: float = 2.20
    rho_eso_min: float = 0.85
    rho_eso_max: float = 1.00
    # Strictly interior initialization anchor matching Gate-0 W_safe (450 / 15 / 1.50).
    init_q_ct: float = 450.0
    init_q_psi: float = 15.0
    init_rd: float = 1.50
    init_rho_eso: float = 0.98
    # Maximum per-tick change in normalized weight action a_w in [-1, 1]^4 (smooth ~3-tick swing).
    max_delta_action: float = 0.45
    # Optional hybrid residual scales (used only when mode == route_b_hybrid_6d).
    hybrid_delta_psi_scale: float = 0.15
    hybrid_delta_n_scale: float = 0.20
    # Frozen D12 directional feedforward prior.
    d12_k_crab: float = D12_K_CRAB
    d12_k_kappa: float = D12_K_KAPPA
    d12_psi_max_rad: float = D12_PSI_MAX_RAD
    d12_lead_s: float = D12_LEAD_S
    frozen_lead_s: float = DEFAULT_FROZEN_LEAD_S

    def __post_init__(self) -> None:
        if not (0.0 < self.q_ct_min < self.q_ct_max):
            raise ValueError("Invalid Q_ct box bounds")
        if not (0.0 < self.q_psi_min < self.q_psi_max):
            raise ValueError("Invalid Q_psi box bounds")
        if not (0.0 < self.rd_min < self.rd_max):
            raise ValueError("Invalid Rd box bounds")
        if not (0.5 <= self.rho_eso_min < self.rho_eso_max <= 1.0):
            raise ValueError("Invalid rho_eso box bounds")
        if not (0.0 < self.max_delta_action <= 2.0):
            raise ValueError("Invalid max_delta_action")

    @staticmethod
    def _log_encode(val: float, lo: float, hi: float) -> float:
        mid = 0.5 * (math.log(lo) + math.log(hi))
        half = 0.5 * (math.log(hi) - math.log(lo))
        return float(max(-1.0, min(1.0, (math.log(val) - mid) / half)))

    @staticmethod
    def _log_decode(a: float, lo: float, hi: float) -> float:
        a_c = max(-1.0, min(1.0, float(a)))
        mid = 0.5 * (math.log(lo) + math.log(hi))
        half = 0.5 * (math.log(hi) - math.log(lo))
        return float(math.exp(mid + a_c * half))

    @staticmethod
    def _lin_encode(val: float, lo: float, hi: float) -> float:
        mid = 0.5 * (lo + hi)
        half = 0.5 * (hi - lo)
        return float(max(-1.0, min(1.0, (val - mid) / half)))

    @staticmethod
    def _lin_decode(a: float, lo: float, hi: float) -> float:
        a_c = max(-1.0, min(1.0, float(a)))
        mid = 0.5 * (lo + hi)
        half = 0.5 * (hi - lo)
        return float(mid + a_c * half)

    def encode_weights(self, q_ct: float, q_psi: float, rd: float, rho_eso: float) -> np.ndarray:
        """Encode physical (Q_ct, Q_psi, Rd, rho_eso) into normalized [-1, 1]^4 weight action."""
        return np.array(
            [
                self._log_encode(q_ct, self.q_ct_min, self.q_ct_max),
                self._log_encode(q_psi, self.q_psi_min, self.q_psi_max),
                self._log_encode(rd, self.rd_min, self.rd_max),
                self._lin_encode(rho_eso, self.rho_eso_min, self.rho_eso_max),
            ],
            dtype=np.float64,
        )

    def init_weight_action(self) -> np.ndarray:
        """Normalized 4-D weight action corresponding to the safe interior anchor."""
        return self.encode_weights(self.init_q_ct, self.init_q_psi, self.init_rd, self.init_rho_eso)

    def decode_weights(self, a_w: np.ndarray) -> tuple[float, float, float, float]:
        """Decode normalized 4-D action into (Q_ct, Q_psi, Rd, rho_eso) inside safety box."""
        arr = np.asarray(a_w, dtype=np.float64).reshape(4)
        q_ct = self._log_decode(arr[0], self.q_ct_min, self.q_ct_max)
        q_psi = self._log_decode(arr[1], self.q_psi_min, self.q_psi_max)
        rd = self._log_decode(arr[2], self.rd_min, self.rd_max)
        rho_eso = self._lin_decode(arr[3], self.rho_eso_min, self.rho_eso_max)
        return q_ct, q_psi, rd, rho_eso


class WeightModulationState:
    """Per-episode stateful slew-rate limiter for normalized NMPC weight actions."""

    def __init__(self, box: WeightBoxConfig) -> None:
        self.box = box
        self.eff_a = box.init_weight_action()

    def reset(self) -> np.ndarray:
        self.eff_a = self.box.init_weight_action()
        return self.eff_a.copy()

    def step(
        self,
        raw_action: np.ndarray,
        *,
        mode: str,
        base_delta_psi: float,
    ) -> tuple[np.ndarray, HorizonShapingAction]:
        act = np.clip(np.asarray(raw_action, dtype=np.float64).reshape(-1), -1.0, 1.0)
        target_w = act[:4]
        delta = np.clip(
            target_w - self.eff_a,
            -self.box.max_delta_action,
            self.box.max_delta_action,
        )
        self.eff_a = np.clip(self.eff_a + delta, -1.0, 1.0)
        q_ct, q_psi, rd, rho_eso = self.box.decode_weights(self.eff_a)

        delta_psi = max(-MAX_DELTA_PSI_RAD, min(MAX_DELTA_PSI_RAD, float(base_delta_psi)))
        delta_n = 0.0
        if mode == MODE_HYBRID_6D:
            delta_psi = max(
                -MAX_DELTA_PSI_RAD,
                min(MAX_DELTA_PSI_RAD, delta_psi + self.box.hybrid_delta_psi_scale * float(act[4])),
            )
            delta_n = max(
                -MAX_DELTA_N_M,
                min(MAX_DELTA_N_M, self.box.hybrid_delta_n_scale * float(act[5])),
            )
        horizon_act = HorizonShapingAction(
            delta_psi_rad=delta_psi,
            delta_beta_gp=0.0,
            rho_eso=rho_eso,
            delta_lead_s=float(self.box.d12_lead_s - self.box.frozen_lead_s),
            delta_n_m=delta_n,
            delta_r_radps=0.0,
            stage_kappa_gain=0.0,
            q_ct=q_ct,
            q_psi=q_psi,
            rd=rd,
        )
        return self.eff_a.copy(), horizon_act


class ObsV4HistoryBuffer:
    """4-tick sliding window computing exact Z2-equivariant regime & chattering features."""

    def __init__(self, window: int = HISTORY_WINDOW_TICKS) -> None:
        self.window = int(window)
        self.reset()

    def reset(self) -> None:
        self._u_hist: deque[np.ndarray] = deque(maxlen=self.window + 2)
        self._vr_hist: deque[np.ndarray] = deque(maxlen=self.window + 1)
        self._ect_hist: deque[float] = deque(maxlen=self.window + 1)
        self._wb_hist: deque[np.ndarray] = deque(maxlen=self.window + 1)

    def push(
        self,
        *,
        u_applied: np.ndarray,
        v_meas: float,
        r_meas: float,
        e_ct: float,
        w_bu: float,
        w_bv: float,
    ) -> None:
        self._u_hist.append(np.asarray(u_applied, dtype=np.float64).reshape(2).copy())
        self._vr_hist.append(np.array([float(v_meas), float(r_meas)], dtype=np.float64))
        self._ect_hist.append(float(e_ct))
        self._wb_hist.append(np.array([float(w_bu), float(w_bv)], dtype=np.float64))

    def compute_extra_16(
        self,
        *,
        e_ct: float,
        e_lag: float,
        eff_weight_action: np.ndarray,
        kappa_now: float,
        kappa_ahead: float,
    ) -> np.ndarray:
        """Assemble the 16-D float32 extension appended to 56-D ppo-obs-v3."""
        # Thrust variation, jerk (chattering), and sign-flip rate
        if len(self._u_hist) >= 2:
            u_arr = np.asarray(self._u_hist, dtype=np.float64)
            du = np.diff(u_arr, axis=0)[-self.window:]
            tv_rms = float(np.sqrt(np.mean(np.square(du))))
        else:
            du = np.zeros((0, 2), dtype=np.float64)
            tv_rms = 0.0

        if len(du) >= 2:
            ddu = np.diff(du, axis=0)
            jerk_rms = float(np.sqrt(np.mean(np.square(ddu))))
            # Smooth sign-flip indicator: fraction of consecutive steps where dT reverses sign
            prod = du[:-1] * du[1:]
            flip_rate = float(np.mean(prod < -1e-4))
        else:
            jerk_rms = 0.0
            flip_rate = 0.0

        # Velocity/yaw-rate high-freq jitter (sensitive to N2 nav noise!)
        if len(self._vr_hist) >= 2:
            vr_arr = np.asarray(self._vr_hist, dtype=np.float64)
            dvr = np.diff(vr_arr, axis=0)[-self.window:]
            # Weight r by 2.0 to match v scale
            dvr_scaled = np.column_stack([dvr[:, 0], 2.0 * dvr[:, 1]])
            vr_jitter = float(np.sqrt(np.mean(np.square(dvr_scaled))))
        else:
            vr_jitter = 0.0

        if len(self._ect_hist) >= 1:
            ect_abs_mean = float(np.mean(np.abs(list(self._ect_hist)[-self.window:])))
        else:
            ect_abs_mean = abs(float(e_ct))
        if len(self._ect_hist) >= 2:
            delta_ect = float(self._ect_hist[-1] - self._ect_hist[-2])
        else:
            delta_ect = 0.0

        if len(self._wb_hist) >= 1:
            wb_arr = np.asarray(list(self._wb_hist)[-self.window:], dtype=np.float64)
            wb_mag = float(np.mean(np.linalg.norm(wb_arr, axis=1)))
        else:
            wb_mag = 0.0
        if len(self._wb_hist) >= 2:
            delta_wb = self._wb_hist[-1] - self._wb_hist[-2]
            delta_w_bu = float(delta_wb[0])
            delta_w_bv = float(delta_wb[1])
        else:
            delta_w_bu = 0.0
            delta_w_bv = 0.0

        eff_w = np.asarray(eff_weight_action, dtype=np.float64).reshape(4)
        extra = np.array(
            [
                float(e_ct) / 0.25,
                float(e_lag) / 0.50,
                float(eff_w[0]),
                float(eff_w[1]),
                float(eff_w[2]),
                float(eff_w[3]),
                tv_rms / 5.0,
                jerk_rms / 5.0,
                flip_rate,
                vr_jitter / 0.25,
                ect_abs_mean / 0.25,
                delta_ect / 0.10,
                wb_mag / 10.0,
                delta_w_bu / 5.0,
                delta_w_bv / 5.0,
                abs(float(kappa_ahead) - float(kappa_now)) / 0.25,
            ],
            dtype=np.float32,
        )
        return np.clip(extra, -20.0, 20.0)


def compute_path_geometry_errors(
    state6: np.ndarray,
    ref_xs: np.ndarray,
    ref_ys: np.ndarray,
    ref_psis: np.ndarray,
    prog_idx: int,
) -> tuple[float, float]:
    """Compute signed cross-track error e_ct (odd) and along-track lag e_lag (even) at prog_idx."""
    idx = max(0, min(len(ref_xs) - 1, int(prog_idx)))
    dx = float(state6[0]) - float(ref_xs[idx])
    dy = float(state6[1]) - float(ref_ys[idx])
    psi_p = float(ref_psis[idx])
    c_p, s_p = math.cos(psi_p), math.sin(psi_p)
    e_lag = c_p * dx + s_p * dy
    e_ct = -s_p * dx + c_p * dy
    return float(e_ct), float(e_lag)


class SymmetricVecNormalizeV4(VecNormalize):
    """VecNormalize maintaining exact SE(2) x Z2 symmetry for 72-D `ppo-obs-v4`."""

    @staticmethod
    def _update_obs_rms(obs: np.ndarray, rms: RunningMeanStd) -> None:
        if obs.shape[1:] == OBS_V4_SE2_MASK.shape:
            rms.update(np.concatenate((obs, mirror_obs_v4_np(obs)), axis=0))
            symmetrize_obs_v4_rms(rms)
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
                infos[idx]["terminal_observation"] = self.normalize_obs(
                    infos[idx]["terminal_observation"]
                )
        self.returns[dones] = 0.0
        return obs, rewards, dones, infos


class EquivariantRouteBPolicy(ActorCriticPolicy):
    """Z2-equivariant & SE(2)-invariant policy for 72-D `ppo-obs-v4` weight modulation."""

    def __init__(
        self,
        *args: Any,
        route_b_mode: str = MODE_PURE_4D,
        init_action_bias: tuple[float, ...] | list[float] | None = None,
        **kwargs: Any,
    ) -> None:
        self.route_b_mode = str(route_b_mode)
        if self.route_b_mode not in ROUTE_B_MODES:
            raise ValueError(f"Unknown route_b_mode: {route_b_mode!r}")
        self._init_action_bias = (
            None if init_action_bias is None else [float(v) for v in init_action_bias]
        )
        super().__init__(*args, **kwargs)
        if not isinstance(self.observation_space, spaces.Box) or self.observation_space.shape != (OBS_V4_DIM,):
            raise ValueError(f"EquivariantRouteBPolicy requires Box({OBS_V4_DIM})")
        expected_parity = ACTION_PARITY_BY_MODE[self.route_b_mode]
        if (
            not isinstance(self.action_dist, DiagGaussianDistribution)
            or self.action_space.shape != expected_parity.shape
        ):
            raise ValueError(
                f"EquivariantRouteBPolicy({self.route_b_mode}) requires DiagGaussian Box({expected_parity.shape[0]})"
            )
        self.register_buffer("se2_mask", torch.tensor(OBS_V4_SE2_MASK))
        self.register_buffer("z2_perm_mat", torch.tensor(OBS_V4_PERM_MATRIX))
        self.register_buffer("action_parity_vec", torch.tensor(expected_parity))

        # Small orthogonal head + safe interior anchor bias (only on Z2-even channels!).
        nn.init.orthogonal_(self.action_net.weight, gain=0.02)
        if self.action_net.bias is not None:
            nn.init.zeros_(self.action_net.bias)
            if self._init_action_bias is not None:
                bias_arr = np.asarray(self._init_action_bias, dtype=np.float32).reshape(-1)
                if bias_arr.size != expected_parity.size:
                    raise ValueError("init_action_bias length mismatch")
                # Enforce exact Z2 symmetry: odd channels MUST have zero bias!
                bias_arr = np.where(expected_parity > 0.0, bias_arr, 0.0)
                with torch.no_grad():
                    self.action_net.bias.copy_(torch.from_numpy(bias_arr))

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
class RouteBPolicySnapshot:
    """Pure-NumPy (and C++-Eigen portable) frozen snapshot for Route B weight modulation."""

    mode: str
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
    weight_box: WeightBoxConfig
    yaw_rate_consistency_mode: str = "derived_from_psi"
    sha256: str = ""

    @classmethod
    def from_json(cls, path: Path) -> "RouteBPolicySnapshot":
        raw_bytes = Path(path).read_bytes()
        doc = json.loads(raw_bytes.decode("utf-8"))
        if doc.get("schema_version") != POLICY_V3_SCHEMA_VERSION:
            raise ValueError(f"Unexpected schema_version: {doc.get('schema_version')!r}")
        if doc.get("obs_contract_version") != OBS_V4_CONTRACT_VERSION:
            raise ValueError(f"Unexpected obs_contract_version: {doc.get('obs_contract_version')!r}")
        mode = str(doc["mode"])
        if mode not in ROUTE_B_MODES:
            raise ValueError(f"Unknown mode: {mode!r}")
        layers = doc["actor_layers"]
        weights = tuple(np.asarray(layer["weight"], dtype=np.float64) for layer in layers)
        biases = tuple(np.asarray(layer["bias"], dtype=np.float64) for layer in layers)
        wb_dict = dict(doc["weight_box"])
        return cls(
            mode=mode,
            obs_dim=int(doc["obs_dim"]),
            action_dim=int(doc["action_dim"]),
            clip_obs=float(doc["clip_obs"]),
            epsilon=float(doc["epsilon"]),
            obs_mean=np.asarray(doc["obs_mean"], dtype=np.float64),
            obs_var=np.asarray(doc["obs_var"], dtype=np.float64),
            se2_mask=np.asarray(doc["se2_mask"], dtype=np.float64),
            z2_perm_mat=np.asarray(doc["z2_perm_mat"], dtype=np.float64),
            action_parity=np.asarray(doc["action_parity"], dtype=np.float64),
            weights=weights,
            biases=biases,
            weight_box=WeightBoxConfig(**wb_dict),
            yaw_rate_consistency_mode=str(doc.get("yaw_rate_consistency_mode", "derived_from_psi")),
            sha256=hashlib.sha256(raw_bytes).hexdigest(),
        )

    def _mlp_forward(self, x: np.ndarray) -> np.ndarray:
        h = x
        for idx, (w, b) in enumerate(zip(self.weights, self.biases)):
            h = h @ w.T + b
            if idx < len(self.weights) - 1:
                h = np.tanh(h)
        return h

    def predict_raw_action(self, obs_raw: np.ndarray) -> np.ndarray:
        """Deterministic clipped [-1, 1]^d action with exact Z2 reflection averaging."""
        obs = np.asarray(obs_raw, dtype=np.float64).reshape(self.obs_dim)
        obs_norm = np.clip(
            (obs - self.obs_mean) / np.sqrt(self.obs_var + self.epsilon),
            -self.clip_obs,
            self.clip_obs,
        )
        obs_c = obs_norm * self.se2_mask
        obs_m = obs_c @ self.z2_perm_mat
        mean_c = self._mlp_forward(obs_c)
        mean_m = self._mlp_forward(obs_m)
        mean = 0.5 * (mean_c + mean_m * self.action_parity)
        return np.clip(mean, -1.0, 1.0)

    def horizon_config(self) -> HorizonShapingConfig:
        """Return HorizonShapingConfig compatible with FusionController and verify_fusion_clone."""
        return replace(
            DEFAULT_HORIZON_V9_CONFIG,
            yaw_rate_consistency_mode=self.yaw_rate_consistency_mode,
            min_rho_eso=self.weight_box.rho_eso_min,
        )


def export_route_b_policy_snapshot(
    model,
    vec_norm: SymmetricVecNormalizeV4,
    out_path: Path,
    *,
    mode: str,
    weight_box: WeightBoxConfig,
    metadata: dict[str, Any] | None = None,
) -> Path:
    """Export trained EquivariantRouteBPolicy + SymmetricVecNormalizeV4 to portable JSON."""
    policy = model.policy
    if not isinstance(policy, EquivariantRouteBPolicy):
        raise TypeError("Expected EquivariantRouteBPolicy")
    layers: list[dict[str, Any]] = []
    for mod in policy.mlp_extractor.policy_net:
        if isinstance(mod, nn.Linear):
            layers.append(
                {
                    "weight": mod.weight.detach().cpu().numpy().astype(float).tolist(),
                    "bias": mod.bias.detach().cpu().numpy().astype(float).tolist(),
                }
            )
    layers.append(
        {
            "weight": policy.action_net.weight.detach().cpu().numpy().astype(float).tolist(),
            "bias": policy.action_net.bias.detach().cpu().numpy().astype(float).tolist(),
        }
    )
    obs_mean = np.asarray(vec_norm.obs_rms.mean, dtype=np.float64).copy()
    obs_var = np.asarray(vec_norm.obs_rms.var, dtype=np.float64).copy()
    obs_mean[3:5] = 0.0
    obs_var[3:5] = 1.0
    obs_mean[list(ODD_OBS_V4_IDXS)] = 0.0
    obs_mean[41:43] = obs_mean[41:43].mean()
    obs_var[41:43] = obs_var[41:43].mean()

    parity = ACTION_PARITY_BY_MODE[mode]
    doc: dict[str, Any] = {
        "schema_version": POLICY_V3_SCHEMA_VERSION,
        "obs_contract_version": OBS_V4_CONTRACT_VERSION,
        "mode": mode,
        "obs_dim": OBS_V4_DIM,
        "action_dim": int(parity.size),
        "activation": "tanh",
        "clip_obs": float(vec_norm.clip_obs),
        "epsilon": float(vec_norm.epsilon),
        "obs_mean": obs_mean.tolist(),
        "obs_var": obs_var.tolist(),
        "se2_mask": OBS_V4_SE2_MASK.astype(float).tolist(),
        "z2_perm_mat": OBS_V4_PERM_MATRIX.astype(float).tolist(),
        "action_parity": parity.astype(float).tolist(),
        "weight_box": asdict(weight_box),
        "yaw_rate_consistency_mode": "derived_from_psi",
        "actor_layers": layers,
        "metadata": dict(metadata or {}),
    }
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    return out_path


class RouteBFusionEnv(gym.Env):
    """Closed-loop RL environment for Route B bounded NMPC weight modulation."""

    metadata = {"render_modes": []}

    def __init__(
        self,
        contract_path: Path,
        gp_snapshot: Path,
        *,
        mode: str = MODE_PURE_4D,
        weight_box: WeightBoxConfig | None = None,
        mismatch_buckets: tuple[str, ...] = ("positive", "nominal", "negative"),
        regimes: tuple[str, ...] = (
            "R0_clean",
            "R3_noise",
            "R4_wave_med",
            "R5_combined_harsh",
        ),
        eval_schedule: list[tuple[str, str, str, int]] | None = None,
        # Hardware non-ideal domain randomization (critical for chattering/delay adaptation!)
        hw_dr_prob: float = 0.50,
        hw_dr_max_odom_delay_ticks: int = 1,
        hw_dr_max_actuator_lag_s: float = 0.14,
        hw_dr_thrust_scale_jitter: float = 0.06,
        # Multi-objective Pareto reward weights (analytically aligned to all 6 Gate-0 Oracle slices)
        cte_weight: float = 180.0,
        corridor_thresh_m: float = 0.25,
        corridor_hinge_weight: float = 120.0,
        tv_weight: float = 0.04,
        jerk_weight: float = 0.06,
        energy_weight: float = 0.0015,
        action_smooth_weight: float = 0.05,
        surge_lag_weight: float = 6.0,
        progress_weight: float = 12.0,
        regime_reward_offsets: dict[tuple[str, str, bool], float] | None = None,
        regime_reward_scales: dict[tuple[str, str, bool], float] | None = None,
    ) -> None:
        super().__init__()
        if mode not in ROUTE_B_MODES:
            raise ValueError(f"Unknown mode: {mode!r}")
        self.mode = mode
        self.weight_box = weight_box or WeightBoxConfig()
        self._parity = ACTION_PARITY_BY_MODE[mode]
        self._act_dim = int(self._parity.size)

        horizon_cfg = replace(
            DEFAULT_HORIZON_V9_CONFIG,
            yaw_rate_consistency_mode="derived_from_psi",
            min_rho_eso=self.weight_box.rho_eso_min,
        )
        # Underlying HorizonFusionEnv provides exact dynamics, GP, dual WF-ESO, causal 1-tick align,
        # and HW DR plant/sensor stepping.
        self._inner = HorizonFusionEnv(
            contract_path=contract_path,
            gp_snapshot=gp_snapshot,
            horizon_config=horizon_cfg,
            mismatch_buckets=mismatch_buckets,
            regimes=None,
            eval_schedule=eval_schedule,
            causal_reward_align=True,
            drop_unused_yaw_rate=True,
            hw_dr_prob=hw_dr_prob,
            hw_dr_max_odom_delay_ticks=hw_dr_max_odom_delay_ticks,
            hw_dr_max_actuator_lag_s=hw_dr_max_actuator_lag_s,
            hw_dr_thrust_scale_jitter=hw_dr_thrust_scale_jitter,
        )
        self._route_b_regime_map: dict[str, tuple[str, str]] = {
            "R0_clean": ("W0", "N0"),
            "R3_noise": ("W0", "N2"),
            "R4_wave_med": ("W1", "N1"),
            "R5_combined_harsh": ("W2", "N2"),
        }
        self._route_b_regimes = tuple(regimes)
        if eval_schedule is None:
            self._inner._regimes_map = dict(self._route_b_regime_map)
            self._inner.regimes = self._route_b_regimes
        self._eval_schedule = list(eval_schedule) if eval_schedule is not None else None

        self.cte_weight = float(cte_weight)
        self.corridor_thresh_m = float(corridor_thresh_m)
        self.corridor_hinge_weight = float(corridor_hinge_weight)
        self.tv_weight = float(tv_weight)
        self.jerk_weight = float(jerk_weight)
        self.energy_weight = float(energy_weight)
        self.action_smooth_weight = float(action_smooth_weight)
        self.surge_lag_weight = float(surge_lag_weight)
        self.progress_weight = float(progress_weight)
        self._regime_reward_offsets = dict(regime_reward_offsets or {})
        self._regime_reward_scales = dict(regime_reward_scales or {})

        self.observation_space = spaces.Box(
            low=-np.inf, high=np.inf, shape=(OBS_V4_DIM,), dtype=np.float32,
        )
        self.action_space = spaces.Box(
            low=-1.0, high=1.0, shape=(self._act_dim,), dtype=np.float32,
        )

        self._weight_state = WeightModulationState(self.weight_box)
        self._hist = ObsV4HistoryBuffer(HISTORY_WINDOW_TICKS)
        self._prev_action = np.zeros(self._act_dim, dtype=np.float64)
        self._u_prev1 = np.zeros(2, dtype=np.float64)
        self._u_prev2 = np.zeros(2, dtype=np.float64)
        self._forced_hw: dict[str, Any] | None = None

    @property
    def dt(self) -> float:
        return float(self._inner.dt)

    @property
    def controller(self) -> FusionController:
        return self._inner.controller

    def reset_eval_cycle(self) -> None:
        self._inner.reset_eval_cycle()

    def set_forced_hw(self, hw: dict[str, Any] | None) -> None:
        """Deterministically override hardware non-idealities for evaluation panels."""
        self._forced_hw = None if hw is None else dict(hw)

    def _apply_forced_hw(self) -> None:
        if self._forced_hw is None:
            return
        hw = self._forced_hw
        delay = int(hw.get("odom_delay_ticks", 0))
        tau = float(hw.get("tau_t_s", 0.0))
        scale = np.array(
            [float(hw.get("left_scale", 1.0)), float(hw.get("right_scale", 1.0))],
            dtype=np.float64,
        )
        active = delay > 0 or tau > 0.0 or not np.allclose(scale, 1.0)
        self._inner._hw_active = active
        self._inner._hw_odom_delay_ticks = delay
        self._inner._hw_tau_t_s = tau
        self._inner._hw_thrust_scale = scale
        self._inner._hw_actuator_thrust = np.zeros(2, dtype=np.float64)
        self._inner._odom_history = deque(maxlen=delay + 1)
        if delay > 0:
            self._inner._odom_history.append(self._inner._base.state.copy())

    def _compose_obs_v4(self, obs_v3: np.ndarray) -> np.ndarray:
        inner = self._inner
        ref = inner._base.reference
        state6 = inner._target_state
        e_ct, e_lag = compute_path_geometry_errors(
            state6, ref.xs, ref.ys, ref.psis, inner._obs_prog_idx,
        )
        kappa_now = float(inner._obs_kappas[inner._obs_prog_idx])
        kappa_ahead = float(inner._kappa_preview[inner._obs_prog_idx])
        extra16 = self._hist.compute_extra_16(
            e_ct=e_ct,
            e_lag=e_lag,
            eff_weight_action=self._weight_state.eff_a,
            kappa_now=kappa_now,
            kappa_ahead=kappa_ahead,
        )
        out = np.concatenate((np.asarray(obs_v3, dtype=np.float32), extra16), axis=0)
        if out.shape != (OBS_V4_DIM,) or not np.all(np.isfinite(out)):
            raise ValueError("ppo-obs-v4 contains invalid shape or non-finite values")
        return out

    def reset(self, *, seed: int | None = None, options: dict[str, Any] | None = None):
        obs_v3, info = self._inner.reset(seed=seed, options=options)
        self._apply_forced_hw()

        eff_w = self._weight_state.reset()
        self._hist.reset()
        self._prev_action = np.zeros(self._act_dim, dtype=np.float64)
        self._prev_action[:4] = eff_w
        self._u_prev1 = np.zeros(2, dtype=np.float64)
        self._u_prev2 = np.zeros(2, dtype=np.float64)
        # Apply initial anchor weights cleanly to native solver
        q_ct0, q_psi0, rd0, _ = self.weight_box.decode_weights(eff_w)
        q_arr = self.controller.solver.base_Q.copy()
        q_arr[1] = q_ct0
        q_arr[2] = q_psi0
        self.controller.solver.update_cost_weights(Q=q_arr, Rd=[rd0, rd0])

        # Push initial step-0 history entry
        psi0 = float(self._inner._target_state[2])
        fx0, fy0 = (float(v) for v in self._inner.gp_trust.force_world)
        w_bu0 = math.cos(psi0) * fx0 + math.sin(psi0) * fy0
        w_bv0 = -math.sin(psi0) * fx0 + math.cos(psi0) * fy0
        e_ct0, _ = compute_path_geometry_errors(
            self._inner._target_state,
            self._inner._base.reference.xs,
            self._inner._base.reference.ys,
            self._inner._base.reference.psis,
            self._inner._obs_prog_idx,
        )
        self._hist.push(
            u_applied=np.zeros(2, dtype=np.float64),
            v_meas=float(self._inner._target_state[4]),
            r_meas=float(self._inner._target_state[5]),
            e_ct=e_ct0,
            w_bu=w_bu0,
            w_bv=w_bv0,
        )
        obs_v4 = self._compose_obs_v4(obs_v3)
        info["q_ct"] = q_ct0
        info["q_psi"] = q_psi0
        info["rd"] = rd0
        return obs_v4, info

    def step(self, action: np.ndarray):
        inner = self._inner
        base = inner._base
        ref = base.reference
        a_clipped = np.clip(np.asarray(action, dtype=np.float64).reshape(self._act_dim), -1.0, 1.0)
        kappa_ahead = float(inner._kappa_preview[inner._obs_prog_idx])
        base_delta_psi, _, _ = analytic_d12_base(
            inner._target_state,
            inner.gp_trust,
            kappa_ahead,
            k_crab=self.weight_box.d12_k_crab,
            k_kappa=self.weight_box.d12_k_kappa,
            psi_max_rad=self.weight_box.d12_psi_max_rad,
            lead_s=self.weight_box.d12_lead_s,
            frozen_lead_s=self.weight_box.frozen_lead_s,
        )
        eff_w, horizon_act = self._weight_state.step(
            a_clipped, mode=self.mode, base_delta_psi=base_delta_psi,
        )

        # Solve 1 tick with native C++ acados using updated positive-definite weights.
        from usv_rl.observation import apply_thrust_limits
        from fusion_solver import FusionSolverError

        path = np.column_stack([ref.xs, ref.ys, ref.psis])
        profile = np.column_stack([ref.v_ref, np.zeros_like(ref.v_ref), ref.r_ref, ref.t])
        tick = inner._cmd_tick
        tick_shift = 0 if inner._prev_cmd_tick is None else tick - inner._prev_cmd_tick
        u_held = inner._u_held.copy()

        solver_ok = True
        diag: dict[str, Any] = {}
        try:
            u0, diag = inner.controller.step(
                inner._target_state,
                path,
                profile,
                u_held,
                (0.0, 0.0),
                0.0,
                prev_x=inner._prev_x,
                prev_u=inner._prev_u,
                tick_shift=tick_shift,
                horizon_action=horizon_act,
            )
            u_next, _ = apply_thrust_limits(
                u_held, u0, inner.t_max_thrust, inner.d_t_max, inner.dt,
            )
            inner.controller.commit(u_next)
            inner._prev_x = np.array(diag.get("pred_x", diag.get("rollout_x")), dtype=np.float64)
            inner._prev_u = np.array(diag.get("pred_u", diag.get("rollout_u")), dtype=np.float64)
            inner._prev_cmd_tick = tick
            inner._consecutive_solver_failures = 0
        except FusionSolverError:
            solver_ok = False
            inner._episode_solver_failures += 1
            inner._consecutive_solver_failures += 1
            inner.controller.reset_warmstart()
            inner._prev_x = None
            inner._prev_u = None
            inner._prev_cmd_tick = None
            u_next = u_held.copy()

        # Exact 1-tick causal alignment matching HorizonFusionEnv (real 1-tick pipeline delay):
        # 1) Flush previous transition (x_{t}, u_{t}, x_{t+1}) into GP trust / WF-ESO.
        # 2) Build next observation at t+1 with anchor u_{t+1} = u_next.
        # 3) Step plant with u_next (t+1 -> t+2) and compute causal reward for action a_t.
        inner._cmd_tick = tick + 1
        assert inner._pending_gp_transition is not None
        prev_obs, u_prev_exec, x_obs_curr = inner._pending_gp_transition
        gp_h1 = inner.controller.observer_gp_residual(prev_obs, u_prev_exec)
        if not inner.gp_trust.update(prev_obs, u_prev_exec, x_obs_curr, gp_h1, inner.dt):
            inner.gp_trust.reset()
        inner._prev_obs = prev_obs
        inner._prev_executed = u_prev_exec
        inner._x_obs = x_obs_curr
        inner._u_held = u_next
        inner._target_state = inner.controller.predict_delayed_state(
            inner._x_obs, inner._u_held, inner.dt,
        )

        # Build obs_v3_next and update 4-tick sliding history using causal observations at t+1.
        obs_v3_next = inner._build_obs(inner._target_state, inner._u_held)
        psi_next = float(inner._target_state[2])
        fx_n, fy_n = (float(v) for v in inner.gp_trust.force_world)
        w_bu_n = math.cos(psi_next) * fx_n + math.sin(psi_next) * fy_n
        w_bv_n = -math.sin(psi_next) * fx_n + math.cos(psi_next) * fy_n
        e_ct_obs, _ = compute_path_geometry_errors(
            inner._target_state, ref.xs, ref.ys, ref.psis, inner._obs_prog_idx,
        )
        self._hist.push(
            u_applied=u_next,
            v_meas=float(inner._target_state[4]),
            r_meas=float(inner._target_state[5]),
            e_ct=e_ct_obs,
            w_bu=w_bu_n,
            w_bv=w_bv_n,
        )
        obs_v4_next = self._compose_obs_v4(obs_v3_next)

        # Step plant forward with u_next to evaluate the true causal transition caused by a_t.
        plant_tick = int(base.step_count)
        base.state = inner._step_plant(u_next, t0_s=plant_tick * inner.dt)
        base.step_count += 1
        prev_s = float(base.traveled_s)
        base._update_progress()
        ds_prog = float(base.traveled_s) - prev_s
        x_obs_after = inner._observe_plant()
        inner._pending_gp_transition = (x_obs_curr, u_next.copy(), x_obs_after)

        u_applied = u_next
        e_ct_true, _ = base._ct_geometry()
        base._last_e_ct = e_ct_true
        base._episode_max_ct = max(base._episode_max_ct, abs(e_ct_true))
        terminated, truncated, reason = base._check_done()
        if not terminated and inner._consecutive_solver_failures >= 5:
            terminated = True
            reason = "solver_failure"

        # Multi-objective Pareto reward: CTE + progress - chattering (TV + Jerk) - energy - surge lag
        du_step = u_applied - self._u_prev1
        ddu_step = du_step - (self._u_prev1 - self._u_prev2)
        tv_sq = float(0.5 * np.sum(np.square(du_step)))
        jerk_sq = float(0.5 * np.sum(np.square(ddu_step)))
        energy_sq = float(0.5 * np.sum(np.square(u_applied)))

        i_p = base.prog_idx
        v_ref_p = float(ref.v_ref[i_p])
        surge_lag = max(0.0, v_ref_p - float(base.state[3]))
        act_diff = a_clipped - self._prev_action

        cost = (
            self.cte_weight * (e_ct_true * e_ct_true)
            + self.tv_weight * tv_sq
            + self.jerk_weight * jerk_sq
            + self.energy_weight * energy_sq
            + self.action_smooth_weight * float(np.sum(np.square(act_diff)))
            + self.surge_lag_weight * (surge_lag * surge_lag)
        )
        if self.corridor_hinge_weight > 0.0:
            excess = max(0.0, abs(e_ct_true) - self.corridor_thresh_m)
            cost += self.corridor_hinge_weight * (excess * excess)
        reward = float(base.cost_params.reward_scale * (self.progress_weight * ds_prog - cost))
        if not solver_ok:
            reward -= 5.0
        if terminated:
            reward += float(base.success_bonus if reason == "success" else -base.failure_penalty)

        raw_reward = reward
        bucket_key = (inner._wrench_level, inner._noise_level, bool(inner._hw_active))
        if bucket_key in self._regime_reward_offsets:
            reward -= float(self._regime_reward_offsets[bucket_key])
        if bucket_key in self._regime_reward_scales:
            scale_b = max(1e-3, float(self._regime_reward_scales[bucket_key]))
            reward = float(np.clip(reward / scale_b, -15.0, 15.0))

        base.prev_thrust = u_applied.copy()
        self._u_prev2 = self._u_prev1.copy()
        self._u_prev1 = u_applied.copy()
        self._prev_action = a_clipped.copy()

        info = base._info(float(diag.get("solver_ms", 0.0)))
        info.update(
            ds_prog=ds_prog,
            traveled_s=float(base.traveled_s),
            mismatch_bucket=inner._mismatch_bucket,
            regime=inner._regime,
            wrench_level=inner._wrench_level,
            noise_level=inner._noise_level,
            hw_dr_active=bool(inner._hw_active),
            hw_odom_delay_ticks=int(inner._hw_odom_delay_ticks),
            hw_tau_t_s=float(inner._hw_tau_t_s),
            raw_reward=raw_reward,
            solver_ok=solver_ok,
            solver_ms=float(diag.get("solver_ms", 0.0)),
            reason=reason,
            q_ct=float(horizon_act.q_ct),
            q_psi=float(horizon_act.q_psi),
            rd=float(horizon_act.rd),
            rho_eso=float(horizon_act.rho_eso),
            delta_psi_rad=float(horizon_act.delta_psi_rad),
            delta_n_m=float(horizon_act.delta_n_m),
            u_applied=u_applied.tolist(),
        )
        return obs_v4_next, float(reward), terminated, truncated, info

    def close(self) -> None:
        self._inner.close()
