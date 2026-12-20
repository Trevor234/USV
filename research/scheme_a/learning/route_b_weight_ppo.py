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
from stable_baselines3 import PPO
from stable_baselines3.common.distributions import DiagGaussianDistribution
from stable_baselines3.common.policies import ActorCriticPolicy
from stable_baselines3.common.running_mean_std import RunningMeanStd
from stable_baselines3.common.utils import explained_variance
from stable_baselines3.common.vec_env import VecNormalize
from stable_baselines3.common.vec_env.base_vec_env import VecEnvStepReturn
import torch
from torch import nn
import torch.nn.functional as F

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
OBS_PRIV_DIM = 16
OBS_V4_PRIV_DIM = OBS_V4_DIM + OBS_PRIV_DIM  # 88 (training-only critic extension)
HISTORY_WINDOW_TICKS = 4
HW_DR_STRATEGIES = ("legacy", "stratified_v1", "stratified_v1b")

# Training-only 16-D privileged critic features appended at indices 72..87:
#   72: hw_odom_delay_ticks                (even +1)
#   73: hw_tau_t_s / 0.20                  (even +1)
#   74: (0.5*(sL + sR) - 1.0) / 0.10       (even +1)
#   75: (0.5*(sL - sR)) / 0.10             (odd  -1)  -- port/starboard swap flips sign
#   76: hw_tier / 2.0                      (even +1)
#   77: e_ct_true / 0.25                   (odd  -1)
#   78: e_lag_true / 0.50                  (even +1)
#   79: (u_true - v_ref) / 1.0             (even +1)
#   80: v_true / 0.5                       (odd  -1)
#   81: r_true / 0.5                       (odd  -1)
#   82: tau_ext_u / 5.0                    (even +1)
#   83: tau_ext_v / 5.0                    (odd  -1)
#   84: tau_ext_r / 2.0                    (odd  -1)
#   85: (T_act_L + T_act_R) / 50.0         (even +1)
#   86: (T_act_L - T_act_R) / 50.0         (odd  -1)
#   87: mismatch_code (-1 / 0 / +1)        (even +1)
PRIV_OBS_PARITY = np.array(
    [1.0, 1.0, 1.0, -1.0, 1.0, -1.0, 1.0, 1.0, -1.0, -1.0, 1.0, -1.0, -1.0, 1.0, -1.0, 1.0],
    dtype=np.float32,
)
_ODD_PRIV_IDXS = tuple(OBS_V4_DIM + i for i, p in enumerate(PRIV_OBS_PARITY) if p < 0.0)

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

ODD_OBS_V4_PRIV_IDXS = ODD_OBS_V4_IDXS + _ODD_PRIV_IDXS
OBS_V4_PRIV_SE2_MASK = np.ones(OBS_V4_PRIV_DIM, dtype=np.float32)
OBS_V4_PRIV_SE2_MASK[:OBS_V4_DIM] = OBS_V4_SE2_MASK

OBS_V4_PRIV_PERM_MATRIX = np.eye(OBS_V4_PRIV_DIM, dtype=np.float32)
OBS_V4_PRIV_PERM_MATRIX[:OBS_V4_DIM, :OBS_V4_DIM] = OBS_V4_PERM_MATRIX
OBS_V4_PRIV_PERM_MATRIX[OBS_V4_DIM:, OBS_V4_DIM:] = np.diag(PRIV_OBS_PARITY)


def mirror_obs_v4_np(obs: np.ndarray) -> np.ndarray:
    """Apply exact port-starboard Z2 reflection to 1-D or batched 72-D `ppo-obs-v4`."""
    arr = np.asarray(obs, dtype=np.float32)
    return arr @ OBS_V4_PERM_MATRIX


def mirror_obs_v4_priv_np(obs: np.ndarray) -> np.ndarray:
    """Apply exact port-starboard Z2 reflection to 88-D (72-D actor + 16-D critic) obs."""
    arr = np.asarray(obs, dtype=np.float32)
    return arr @ OBS_V4_PRIV_PERM_MATRIX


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


def symmetrize_obs_v4_priv_rms(rms: RunningMeanStd) -> None:
    """Project 88-D VecNormalize running mean/var onto exact SE(2) x Z2 symmetries."""
    rms.mean[3:5] = 0.0
    rms.var[3:5] = 1.0
    rms.mean[list(ODD_OBS_V4_PRIV_IDXS)] = 0.0
    rms.mean[41:43] = rms.mean[41:43].mean()
    rms.var[41:43] = rms.var[41:43].mean()


def classify_hw_tier(
    odom_delay_ticks: int,
    tau_t_s: float,
    thrust_scale: np.ndarray | tuple[float, float] | list[float],
) -> int:
    """Classify hardware non-ideality into 3 tiers: 0=ideal, 1=mild/single-axis, 2=severe combined."""
    delay = int(odom_delay_ticks)
    tau = float(tau_t_s)
    scale = np.asarray(thrust_scale, dtype=np.float64).reshape(2)
    scale_active = not np.allclose(scale, 1.0, atol=1e-9)
    if delay <= 0 and tau <= 1e-9 and not scale_active:
        return 0
    if delay >= 1 and tau >= 0.08:
        return 2
    return 1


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
    """VecNormalize maintaining exact SE(2) x Z2 symmetry for 72-D or 88-D (privileged) obs."""

    def __init__(self, *args: Any, freeze_obs_rms: bool = False, **kwargs: Any) -> None:
        self.freeze_obs_rms = bool(freeze_obs_rms)
        super().__init__(*args, **kwargs)

    @staticmethod
    def _update_obs_rms(obs: np.ndarray, rms: RunningMeanStd) -> None:
        if obs.shape[1:] == (OBS_V4_DIM,):
            rms.update(np.concatenate((obs, mirror_obs_v4_np(obs)), axis=0))
            symmetrize_obs_v4_rms(rms)
        elif obs.shape[1:] == (OBS_V4_PRIV_DIM,):
            rms.update(np.concatenate((obs, mirror_obs_v4_priv_np(obs)), axis=0))
            symmetrize_obs_v4_priv_rms(rms)
        else:
            rms.update(obs)

    def _update_obs(self, obs: np.ndarray | dict[str, np.ndarray]) -> None:
        if getattr(self, "freeze_obs_rms", False):
            return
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


class AsymmetricMlpExtractor(nn.Module):
    """Separate-input MLP extractor: strict 72-D actor, full (72+priv)-D critic."""

    def __init__(
        self,
        pi_feature_dim: int,
        vf_feature_dim: int,
        net_arch: list[int] | dict[str, list[int]],
        activation_fn: type[nn.Module],
        device: torch.device | str = "cpu",
    ) -> None:
        super().__init__()
        self.pi_feature_dim = int(pi_feature_dim)
        self.vf_feature_dim = int(vf_feature_dim)
        if isinstance(net_arch, dict):
            pi_dims = list(net_arch.get("pi", [64, 64]))
            vf_dims = list(net_arch.get("vf", [128, 128]))
        else:
            pi_dims = list(net_arch)
            vf_dims = list(net_arch)

        pi_layers: list[nn.Module] = []
        last_pi = self.pi_feature_dim
        for d in pi_dims:
            pi_layers.append(nn.Linear(last_pi, int(d)))
            pi_layers.append(activation_fn())
            last_pi = int(d)

        vf_layers: list[nn.Module] = []
        last_vf = self.vf_feature_dim
        for d in vf_dims:
            vf_layers.append(nn.Linear(last_vf, int(d)))
            vf_layers.append(activation_fn())
            last_vf = int(d)

        self.latent_dim_pi = last_pi
        self.latent_dim_vf = last_vf
        self.policy_net = nn.Sequential(*pi_layers).to(device)
        self.value_net = nn.Sequential(*vf_layers).to(device)

    def forward(self, features: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        return self.forward_actor(features[:, :self.pi_feature_dim]), self.forward_critic(features)

    def forward_actor(self, features: torch.Tensor) -> torch.Tensor:
        return self.policy_net(features)

    def forward_critic(self, features: torch.Tensor) -> torch.Tensor:
        return self.value_net(features)


class EquivariantRouteBPolicy(ActorCriticPolicy):
    """Z2-equivariant & SE(2)-invariant policy for 72-D actor with optional 16-D privileged critic."""

    def __init__(
        self,
        *args: Any,
        route_b_mode: str = MODE_PURE_4D,
        init_action_bias: tuple[float, ...] | list[float] | None = None,
        privileged_dim: int = 0,
        **kwargs: Any,
    ) -> None:
        self.route_b_mode = str(route_b_mode)
        if self.route_b_mode not in ROUTE_B_MODES:
            raise ValueError(f"Unknown route_b_mode: {route_b_mode!r}")
        self.privileged_dim = int(privileged_dim)
        if self.privileged_dim not in (0, OBS_PRIV_DIM):
            raise ValueError(f"Unsupported privileged_dim={self.privileged_dim}; expected 0 or {OBS_PRIV_DIM}")
        self._init_action_bias = (
            None if init_action_bias is None else [float(v) for v in init_action_bias]
        )
        super().__init__(*args, **kwargs)
        expected_obs_dim = OBS_V4_DIM + self.privileged_dim
        if not isinstance(self.observation_space, spaces.Box) or self.observation_space.shape != (expected_obs_dim,):
            raise ValueError(f"EquivariantRouteBPolicy requires Box({expected_obs_dim})")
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
        self.register_buffer("priv_parity_vec", torch.tensor(PRIV_OBS_PARITY))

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

    def _build_mlp_extractor(self) -> None:
        if self.privileged_dim > 0:
            self.mlp_extractor = AsymmetricMlpExtractor(
                pi_feature_dim=OBS_V4_DIM,
                vf_feature_dim=OBS_V4_DIM + self.privileged_dim,
                net_arch=self.net_arch,
                activation_fn=self.activation_fn,
                device=self.device,
            )
        else:
            super()._build_mlp_extractor()

    def _equivariant_actor_mean(self, obs: torch.Tensor) -> torch.Tensor:
        obs_pi_c = obs[:, :OBS_V4_DIM] * self.se2_mask
        obs_pi_m = obs_pi_c @ self.z2_perm_mat
        if self.privileged_dim > 0:
            latent_pi = self.mlp_extractor.forward_actor(torch.cat((obs_pi_c, obs_pi_m), dim=0))
        else:
            features = self.extract_features(torch.cat((obs_pi_c, obs_pi_m), dim=0))
            if self.share_features_extractor:
                latent_pi = self.mlp_extractor.forward_actor(features)
            else:
                pi_features, _ = features
                latent_pi = self.mlp_extractor.forward_actor(pi_features)
        mean_c, mean_m = self.action_net(latent_pi).chunk(2, dim=0)
        return 0.5 * (mean_c + mean_m * self.action_parity_vec)

    def _equivariant_latent(self, obs: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        obs_pi_c = obs[:, :OBS_V4_DIM] * self.se2_mask
        obs_pi_m = obs_pi_c @ self.z2_perm_mat
        if self.privileged_dim > 0:
            obs_priv_c = obs[:, OBS_V4_DIM:OBS_V4_DIM + self.privileged_dim]
            obs_priv_m = obs_priv_c * self.priv_parity_vec
            obs_vf_c = torch.cat((obs_pi_c, obs_priv_c), dim=-1)
            obs_vf_m = torch.cat((obs_pi_m, obs_priv_m), dim=-1)
            latent_pi = self.mlp_extractor.forward_actor(torch.cat((obs_pi_c, obs_pi_m), dim=0))
            latent_vf = self.mlp_extractor.forward_critic(torch.cat((obs_vf_c, obs_vf_m), dim=0))
        else:
            features = self.extract_features(torch.cat((obs_pi_c, obs_pi_m), dim=0))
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
        values, log_prob, entropy, _ = self.evaluate_actions_with_mean(obs, actions)
        return values, log_prob, entropy

    def evaluate_actions_with_mean(
        self, obs: torch.Tensor, actions: torch.Tensor,
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
        mean_actions, values = self._equivariant_latent(obs)
        dist = self.action_dist.proba_distribution(mean_actions, self.log_std)
        return values, dist.log_prob(actions), dist.entropy(), mean_actions

    def get_distribution(self, obs: torch.Tensor) -> DiagGaussianDistribution:
        # Strictly actor-only path: never reads privileged critic channels obs[:, 72:]!
        mean_actions = self._equivariant_actor_mean(obs)
        return self.action_dist.proba_distribution(mean_actions, self.log_std)

    def predict_values(self, obs: torch.Tensor) -> torch.Tensor:
        _, values = self._equivariant_latent(obs)
        return values


class Tier1RouteBPPO(PPO):
    """PPO subclass with convex-mixture CVaR tail weighting, Huber VF loss, decoupled grad clip, and pre-saturation barrier."""

    def __init__(
        self,
        *args: Any,
        cvar_alpha: float = 0.20,
        cvar_tail_weight: float = 1.75,
        pre_sat_coef: float = 0.02,
        pre_sat_margin: float = 0.90,
        vf_huber_delta: float = 10.0,
        **kwargs: Any,
    ) -> None:
        self.cvar_alpha = float(cvar_alpha)
        self.cvar_tail_weight = float(cvar_tail_weight)
        self.pre_sat_coef = float(pre_sat_coef)
        self.pre_sat_margin = float(pre_sat_margin)
        self.vf_huber_delta = float(vf_huber_delta)
        self.last_train_diag: dict[str, float] = {}
        super().__init__(*args, **kwargs)

    def _split_actor_critic_params(self) -> tuple[list[torch.nn.Parameter], list[torch.nn.Parameter]]:
        actor_params: list[torch.nn.Parameter] = []
        critic_params: list[torch.nn.Parameter] = []
        for name, param in self.policy.named_parameters():
            if not param.requires_grad:
                continue
            if "value_net" in name or "vf_features_extractor" in name:
                critic_params.append(param)
            else:
                actor_params.append(param)
        return actor_params, critic_params

    def train(self) -> None:
        self.policy.set_training_mode(True)
        self._update_learning_rate(self.policy.optimizer)
        clip_range = self.clip_range(self._current_progress_remaining)  # type: ignore[operator]
        clip_range_vf = (
            self.clip_range_vf(self._current_progress_remaining)  # type: ignore[operator]
            if self.clip_range_vf is not None
            else None
        )
        actor_params, critic_params = self._split_actor_critic_params()

        # Compute rollout-level CVaR return threshold once per update.
        use_cvar = self.cvar_tail_weight > 1.0 and 0.0 < self.cvar_alpha < 1.0
        if use_cvar:
            ret_flat = np.asarray(self.rollout_buffer.returns, dtype=np.float64).reshape(-1)
            q_thresh = float(np.quantile(ret_flat, self.cvar_alpha))
            q_thresh_t = torch.tensor(q_thresh, dtype=torch.float32, device=self.device)
            mean_risk_w = (1.0 - self.cvar_alpha) + self.cvar_alpha * self.cvar_tail_weight
        else:
            q_thresh_t = None
            mean_risk_w = 1.0

        entropy_losses: list[float] = []
        pg_losses: list[float] = []
        value_losses: list[float] = []
        sat_losses: list[float] = []
        clip_fractions: list[float] = []
        tail_fracs: list[float] = []
        approx_kl_divs_all: list[float] = []
        actor_grad_norms: list[float] = []
        critic_grad_norms: list[float] = []
        early_stopped = False

        continue_training = True
        loss = torch.tensor(0.0, device=self.device)
        for _epoch in range(self.n_epochs):
            approx_kl_divs: list[float] = []
            for rollout_data in self.rollout_buffer.get(self.batch_size):
                actions = rollout_data.actions
                if hasattr(self.policy, "evaluate_actions_with_mean"):
                    values, log_prob, entropy, mean_actions = self.policy.evaluate_actions_with_mean(
                        rollout_data.observations, actions,
                    )
                else:
                    values, log_prob, entropy = self.policy.evaluate_actions(
                        rollout_data.observations, actions,
                    )
                    mean_actions = None
                values = values.flatten()

                advantages = rollout_data.advantages
                if self.normalize_advantage and len(advantages) > 1:
                    advantages = (advantages - advantages.mean()) / (advantages.std() + 1e-8)

                ratio = torch.exp(log_prob - rollout_data.old_log_prob)
                policy_loss_1 = advantages * ratio
                policy_loss_2 = advantages * torch.clamp(ratio, 1.0 - clip_range, 1.0 + clip_range)
                surr = -torch.min(policy_loss_1, policy_loss_2)
                if use_cvar and q_thresh_t is not None:
                    tail_mask = (rollout_data.returns <= q_thresh_t).float()
                    risk_w = (1.0 + (self.cvar_tail_weight - 1.0) * tail_mask) / mean_risk_w
                    policy_loss = torch.mean(surr * risk_w)
                    tail_fracs.append(float(tail_mask.mean().item()))
                else:
                    policy_loss = torch.mean(surr)

                pg_losses.append(float(policy_loss.item()))
                clip_fraction = float(torch.mean((torch.abs(ratio - 1.0) > clip_range).float()).item())
                clip_fractions.append(clip_fraction)

                if clip_range_vf is None:
                    values_pred = values
                else:
                    values_pred = rollout_data.old_values + torch.clamp(
                        values - rollout_data.old_values, -clip_range_vf, clip_range_vf,
                    )
                if self.vf_huber_delta > 0.0:
                    value_loss = F.smooth_l1_loss(values_pred, rollout_data.returns, beta=self.vf_huber_delta)
                else:
                    value_loss = F.mse_loss(rollout_data.returns, values_pred)
                value_losses.append(float(value_loss.item()))

                entropy_loss = -torch.mean(-log_prob) if entropy is None else -torch.mean(entropy)
                entropy_losses.append(float(entropy_loss.item()))

                if self.pre_sat_coef > 0.0 and mean_actions is not None:
                    sat_excess = torch.relu(torch.abs(mean_actions) - self.pre_sat_margin)
                    sat_loss = torch.mean(torch.sum(sat_excess * sat_excess, dim=-1))
                else:
                    sat_loss = torch.tensor(0.0, device=self.device)
                sat_losses.append(float(sat_loss.item()))

                loss = (
                    policy_loss
                    + self.ent_coef * entropy_loss
                    + self.vf_coef * value_loss
                    + self.pre_sat_coef * sat_loss
                )

                with torch.no_grad():
                    log_ratio = log_prob - rollout_data.old_log_prob
                    approx_kl_div = float(torch.mean((torch.exp(log_ratio) - 1.0) - log_ratio).cpu().item())
                    approx_kl_divs.append(approx_kl_div)
                    approx_kl_divs_all.append(approx_kl_div)

                if self.target_kl is not None and approx_kl_div > 1.5 * self.target_kl:
                    continue_training = False
                    early_stopped = True
                    break

                self.policy.optimizer.zero_grad()
                loss.backward()
                # Decoupled actor vs critic gradient clipping: prevents large unnormalized
                # critic return gradients from starving the actor's policy updates.
                if actor_params:
                    agn = float(torch.nn.utils.clip_grad_norm_(actor_params, self.max_grad_norm))
                    actor_grad_norms.append(agn)
                if critic_params:
                    cgn = float(torch.nn.utils.clip_grad_norm_(critic_params, self.max_grad_norm))
                    critic_grad_norms.append(cgn)
                self.policy.optimizer.step()

            self._n_updates += 1
            if not continue_training:
                break

        explained_var = float(
            explained_variance(self.rollout_buffer.values.flatten(), self.rollout_buffer.returns.flatten())
        )
        mean_kl = float(np.mean(approx_kl_divs_all)) if approx_kl_divs_all else 0.0
        mean_cf = float(np.mean(clip_fractions)) if clip_fractions else 0.0
        mean_sat = float(np.mean(sat_losses)) if sat_losses else 0.0
        mean_vl = float(np.mean(value_losses)) if value_losses else 0.0
        mean_tf = float(np.mean(tail_fracs)) if tail_fracs else 0.0
        self.last_train_diag = {
            "approx_kl": mean_kl,
            "explained_variance": explained_var,
            "clip_fraction": mean_cf,
            "sat_loss": mean_sat,
            "value_loss": mean_vl,
            "cvar_tail_frac": mean_tf,
            "actor_grad_norm": float(np.mean(actor_grad_norms)) if actor_grad_norms else 0.0,
            "critic_grad_norm": float(np.mean(critic_grad_norms)) if critic_grad_norms else 0.0,
            "kl_early_stopped": float(early_stopped),
            "ent_coef": float(self.ent_coef),
        }

        self.logger.record("train/entropy_loss", float(np.mean(entropy_losses)) if entropy_losses else 0.0)
        self.logger.record("train/policy_gradient_loss", float(np.mean(pg_losses)) if pg_losses else 0.0)
        self.logger.record("train/value_loss", mean_vl)
        self.logger.record("train/sat_loss", mean_sat)
        self.logger.record("train/approx_kl", mean_kl)
        self.logger.record("train/clip_fraction", mean_cf)
        self.logger.record("train/loss", float(loss.item()))
        self.logger.record("train/explained_variance", explained_var)
        if hasattr(self.policy, "log_std"):
            self.logger.record("train/std", float(torch.exp(self.policy.log_std).mean().item()))
        self.logger.record("train/n_updates", self._n_updates, exclude="tensorboard")
        self.logger.record("train/clip_range", clip_range)
        if clip_range_vf is not None:
            self.logger.record("train/clip_range_vf", clip_range_vf)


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
    if not layers or len(layers[0]["weight"][0]) != OBS_V4_DIM:
        raise ValueError(
            f"Exported actor input dim must be strictly {OBS_V4_DIM}, got "
            f"{len(layers[0]['weight'][0]) if layers else 0}"
        )
    layers.append(
        {
            "weight": policy.action_net.weight.detach().cpu().numpy().astype(float).tolist(),
            "bias": policy.action_net.bias.detach().cpu().numpy().astype(float).tolist(),
        }
    )
    # Strictly slice the first 72 deployed actor dims even when trained with 88-D privileged critic!
    obs_mean = np.asarray(vec_norm.obs_rms.mean[:OBS_V4_DIM], dtype=np.float64).copy()
    obs_var = np.asarray(vec_norm.obs_rms.var[:OBS_V4_DIM], dtype=np.float64).copy()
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
        hw_dr_strategy: str = "legacy",
        # Tier-1 pure-training extensions (zero inference / C++ contract changes):
        privileged_critic: bool = False,
        executed_slew_smooth: bool = False,
        slew_track_weight: float = 0.02,
        reward_clip_min: float = -15.0,
        reward_clip_max: float = 15.0,
        use_3tier_reward_buckets: bool = False,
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
        regime_reward_offsets: dict[tuple[str, str, Any], float] | None = None,
        regime_reward_scales: dict[tuple[str, str, Any], float] | None = None,
    ) -> None:
        super().__init__()
        if mode not in ROUTE_B_MODES:
            raise ValueError(f"Unknown mode: {mode!r}")
        if hw_dr_strategy not in HW_DR_STRATEGIES:
            raise ValueError(f"Unknown hw_dr_strategy: {hw_dr_strategy!r}")
        self.mode = mode
        self.weight_box = weight_box or WeightBoxConfig()
        self._parity = ACTION_PARITY_BY_MODE[mode]
        self._act_dim = int(self._parity.size)
        self.hw_dr_strategy = str(hw_dr_strategy)
        self.hw_dr_prob = float(hw_dr_prob)
        self.hw_dr_max_odom_delay_ticks = int(hw_dr_max_odom_delay_ticks)
        self.hw_dr_max_actuator_lag_s = float(hw_dr_max_actuator_lag_s)
        self.hw_dr_thrust_scale_jitter = float(hw_dr_thrust_scale_jitter)
        self.privileged_critic = bool(privileged_critic)
        self.executed_slew_smooth = bool(executed_slew_smooth)
        self.slew_track_weight = float(slew_track_weight)
        self.reward_clip_min = float(reward_clip_min)
        self.reward_clip_max = float(reward_clip_max)
        self.use_3tier_reward_buckets = bool(use_3tier_reward_buckets)

        horizon_cfg = replace(
            DEFAULT_HORIZON_V9_CONFIG,
            yaw_rate_consistency_mode="derived_from_psi",
            min_rho_eso=self.weight_box.rho_eso_min,
        )
        # Underlying HorizonFusionEnv provides exact dynamics, GP, dual WF-ESO, causal 1-tick align,
        # and HW DR plant/sensor stepping. When a stratified strategy is active, RouteBFusionEnv
        # owns HW DR sampling so HorizonFusionEnv keeps hw_dr_prob=0.0 (avoiding double randomization).
        inner_hw_prob = 0.0 if self.hw_dr_strategy.startswith("stratified_") else hw_dr_prob
        self._inner = HorizonFusionEnv(
            contract_path=contract_path,
            gp_snapshot=gp_snapshot,
            horizon_config=horizon_cfg,
            mismatch_buckets=mismatch_buckets,
            regimes=None,
            eval_schedule=eval_schedule,
            causal_reward_align=True,
            drop_unused_yaw_rate=True,
            hw_dr_prob=inner_hw_prob,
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

        obs_dim = OBS_V4_PRIV_DIM if self.privileged_critic else OBS_V4_DIM
        self.observation_space = spaces.Box(
            low=-np.inf, high=np.inf, shape=(obs_dim,), dtype=np.float32,
        )
        self.action_space = spaces.Box(
            low=-1.0, high=1.0, shape=(self._act_dim,), dtype=np.float32,
        )

        self._weight_state = WeightModulationState(self.weight_box)
        self._hist = ObsV4HistoryBuffer(HISTORY_WINDOW_TICKS)
        self._prev_action = np.zeros(self._act_dim, dtype=np.float64)
        self._prev_eff_w = self.weight_box.init_weight_action()
        self._u_prev1 = np.zeros(2, dtype=np.float64)
        self._u_prev2 = np.zeros(2, dtype=np.float64)
        self._forced_hw: dict[str, Any] | None = None
        self._hw_tier: int = 0
        self._strat_rng = np.random.default_rng(13579)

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

    def _apply_hw_params(self, delay: int, tau: float, scale: np.ndarray) -> None:
        delay_i = max(0, int(delay))
        tau_f = max(0.0, float(tau))
        scale_arr = np.asarray(scale, dtype=np.float64).reshape(2)
        active = delay_i > 0 or tau_f > 0.0 or not np.allclose(scale_arr, 1.0)
        self._inner._hw_active = active
        self._inner._hw_odom_delay_ticks = delay_i
        self._inner._hw_tau_t_s = tau_f
        self._inner._hw_thrust_scale = scale_arr
        self._inner._hw_actuator_thrust = np.zeros(2, dtype=np.float64)
        self._inner._odom_history = deque(maxlen=delay_i + 1)
        if delay_i > 0:
            self._inner._odom_history.append(self._inner._base.state.copy())
        self._hw_tier = classify_hw_tier(delay_i, tau_f, scale_arr)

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
        self._apply_hw_params(delay, tau, scale)

    def _apply_stratified_hw(self) -> None:
        """Sample hardware non-idealities with stratified tiers (v1: 30/40/30%, v1b: 35/45/20%)."""
        if self._forced_hw is not None or self.hw_dr_prob <= 0.0:
            return
        rng = self._strat_rng
        rk4_h = self.dt / max(1, int(self._inner._base.model.rk4_substeps))
        min_stable_tau = 0.8 * rk4_h
        max_tau = max(0.22, self.hw_dr_max_actuator_lag_s)
        max_jit = max(0.10, self.hw_dr_thrust_scale_jitter)
        p_ideal, p_mild_end = (0.35, 0.80) if self.hw_dr_strategy == "stratified_v1b" else (0.30, 0.70)
        u = float(rng.random())
        if u < p_ideal:
            # Tier 0: ideal nominal hardware
            self._apply_hw_params(0, 0.0, np.ones(2, dtype=np.float64))
        elif u < p_mild_end:
            # Tier 1: mild or single-axis hardware non-ideality
            sub = int(rng.integers(0, 3))
            if sub == 0:
                delay, tau, scale = 1, 0.0, 1.0 + rng.uniform(-0.06, 0.06, size=2)
            elif sub == 1:
                delay = 0
                tau = float(rng.uniform(max(min_stable_tau, 0.04), min(0.20, max_tau)))
                scale = 1.0 + rng.uniform(-0.06, 0.06, size=2)
            else:
                delay = 0
                tau = 0.0
                scale = 1.0 + rng.uniform(-max_jit, max_jit, size=2)
            self._apply_hw_params(delay, tau, scale)
        else:
            # Tier 2: severe combined corner (delay=1 + significant lag + asymmetric/depressed thrust)
            delay = max(1, self.hw_dr_max_odom_delay_ticks)
            tau = float(rng.uniform(max(min_stable_tau, 0.10), max_tau))
            if float(rng.random()) < 0.65:
                # Guaranteed port-starboard asymmetry >= 0.06 (random sign for Z2 symmetry)
                asym = float(rng.uniform(0.03, min(0.09, max_jit))) * (1.0 if rng.random() < 0.5 else -1.0)
                cm = float(rng.uniform(-0.04, 0.02))
                scale = np.clip(np.array([1.0 + cm + asym, 1.0 + cm - asym], dtype=np.float64), 0.85, 1.15)
            else:
                # Depressed common-mode thrust authority
                scale = 1.0 + rng.uniform(-max_jit, -0.02, size=2)
            self._apply_hw_params(delay, tau, scale)

    def _compute_privileged_16(self) -> np.ndarray:
        """Assemble training-only 16-D privileged critic features with exact Z2 parity."""
        inner = self._inner
        base = inner._base
        ref = base.reference
        state_true = base.state
        e_ct_t, e_lag_t = compute_path_geometry_errors(
            state_true, ref.xs, ref.ys, ref.psis, base.prog_idx,
        )
        i_p = max(0, min(len(ref.v_ref) - 1, int(base.prog_idx)))
        u_err = float(state_true[3]) - float(ref.v_ref[i_p])
        t_now = float(base.step_count) * float(inner.dt)
        if inner._wrench is not None:
            bw = inner._wrench.body_wrench(t_now, float(state_true[2]))
            tau_u, tau_v, tau_r = float(bw[0]), float(bw[1]), float(bw[2])
        else:
            tau_u = tau_v = tau_r = 0.0
        scale = np.asarray(inner._hw_thrust_scale, dtype=np.float64).reshape(2)
        s_cm = (0.5 * (scale[0] + scale[1]) - 1.0) / 0.10
        s_dm = (0.5 * (scale[0] - scale[1])) / 0.10
        t_act = (
            np.asarray(inner._hw_actuator_thrust, dtype=np.float64).reshape(2)
            if inner._hw_active
            else np.asarray(base.prev_thrust, dtype=np.float64).reshape(2)
        )
        t_cm = (t_act[0] + t_act[1]) / 50.0
        t_dm = (t_act[0] - t_act[1]) / 50.0
        mm_map = {"negative": -1.0, "nominal": 0.0, "positive": 1.0}
        mm_code = mm_map.get(str(inner._mismatch_bucket), 0.0)
        priv = np.array(
            [
                float(inner._hw_odom_delay_ticks),
                float(inner._hw_tau_t_s) / 0.20,
                float(s_cm),
                float(s_dm),
                float(self._hw_tier) / 2.0,
                float(e_ct_t) / 0.25,
                float(e_lag_t) / 0.50,
                float(u_err),
                float(state_true[4]) / 0.50,
                float(state_true[5]) / 0.50,
                float(tau_u) / 5.0,
                float(tau_v) / 5.0,
                float(tau_r) / 2.0,
                float(t_cm),
                float(t_dm),
                float(mm_code),
            ],
            dtype=np.float32,
        )
        return np.clip(priv, -20.0, 20.0)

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
        obs72 = np.concatenate((np.asarray(obs_v3, dtype=np.float32), extra16), axis=0)
        if obs72.shape != (OBS_V4_DIM,) or not np.all(np.isfinite(obs72)):
            raise ValueError("ppo-obs-v4 contains invalid shape or non-finite values")
        if not self.privileged_critic:
            return obs72
        priv16 = self._compute_privileged_16()
        out88 = np.concatenate((obs72, priv16), axis=0)
        if out88.shape != (OBS_V4_PRIV_DIM,) or not np.all(np.isfinite(out88)):
            raise ValueError("privileged obs contains invalid shape or non-finite values")
        return out88

    def reset(self, *, seed: int | None = None, options: dict[str, Any] | None = None):
        if seed is not None:
            self._strat_rng = np.random.default_rng(int(seed) + 7919)
        obs_v3, info = self._inner.reset(seed=seed, options=options)
        if self._forced_hw is not None:
            self._apply_forced_hw()
        elif self.hw_dr_strategy.startswith("stratified_"):
            self._apply_stratified_hw()
        else:
            self._hw_tier = classify_hw_tier(
                self._inner._hw_odom_delay_ticks,
                self._inner._hw_tau_t_s,
                self._inner._hw_thrust_scale,
            )

        eff_w = self._weight_state.reset()
        self._hist.reset()
        self._prev_action = np.zeros(self._act_dim, dtype=np.float64)
        self._prev_action[:4] = eff_w
        self._prev_eff_w = eff_w.copy()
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
        info["hw_tier"] = int(self._hw_tier)
        info["hw_dr_active"] = bool(self._inner._hw_active)
        info["hw_odom_delay_ticks"] = int(self._inner._hw_odom_delay_ticks)
        info["hw_tau_t_s"] = float(self._inner._hw_tau_t_s)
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
        if self.executed_slew_smooth:
            eff_diff = eff_w - self._prev_eff_w
            slew_gap = a_clipped[:4] - eff_w
            smooth_term = (
                self.action_smooth_weight * float(np.sum(np.square(eff_diff)))
                + self.slew_track_weight * float(np.sum(np.square(slew_gap)))
            )
            if self._act_dim > 4:
                smooth_term += self.action_smooth_weight * float(
                    np.sum(np.square(a_clipped[4:] - self._prev_action[4:]))
                )
        else:
            act_diff = a_clipped - self._prev_action
            smooth_term = self.action_smooth_weight * float(np.sum(np.square(act_diff)))

        cost = (
            self.cte_weight * (e_ct_true * e_ct_true)
            + self.tv_weight * tv_sq
            + self.jerk_weight * jerk_sq
            + self.energy_weight * energy_sq
            + smooth_term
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
        bucket_key: tuple[str, str, Any] = (
            (inner._wrench_level, inner._noise_level, int(self._hw_tier))
            if self.use_3tier_reward_buckets
            else (inner._wrench_level, inner._noise_level, bool(inner._hw_active))
        )
        if bucket_key in self._regime_reward_offsets:
            reward -= float(self._regime_reward_offsets[bucket_key])
        if bucket_key in self._regime_reward_scales:
            scale_b = max(1e-3, float(self._regime_reward_scales[bucket_key]))
            reward = float(np.clip(reward / scale_b, self.reward_clip_min, self.reward_clip_max))

        base.prev_thrust = u_applied.copy()
        self._u_prev2 = self._u_prev1.copy()
        self._u_prev1 = u_applied.copy()
        self._prev_action = a_clipped.copy()
        self._prev_eff_w = eff_w.copy()

        info = base._info(float(diag.get("solver_ms", 0.0)))
        info.update(
            ds_prog=ds_prog,
            traveled_s=float(base.traveled_s),
            mismatch_bucket=inner._mismatch_bucket,
            regime=inner._regime,
            wrench_level=inner._wrench_level,
            noise_level=inner._noise_level,
            hw_dr_active=bool(inner._hw_active),
            hw_tier=int(self._hw_tier),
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
