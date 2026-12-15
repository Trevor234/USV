#!/usr/bin/env python3
"""融合控制器克隆（Python 侧）——逐行复现 C++ 生产路径的输入构造。

**边界**：OCP 求解本身不在这里（见 `fusion_solver.py` 的 C ABI 绑定）。本模块只负责
构造求解器输入，语义必须与以下 C++ 实现逐位一致：

  * `usv_nmpc::build_frozen_reference`  （usv_nmpc/src/p1_input_core.cpp）
  * `usv_mpc::sample_path_profile_at_time` （usv_nmpc/src/utils.cpp）
  * `p1_gp_snap::build_gp_rollout_guess`  （.../src/p1_gp_snapshot.cpp）
  * `p1_gp_snap::evaluate_gp_horizon`     （同上）

正确性由 `verify_fusion_clone.py` 用真实运行记录做回放校验（参考门 / 残差门 /
求解门），不是靠"读起来一样"。
"""
from __future__ import annotations

import math
from collections.abc import Callable
from copy import copy
from dataclasses import dataclass, replace
from inspect import Parameter, signature
from pathlib import Path
from typing import Any

import numpy as np

from fusion_solver import FusionSolverAbiError

N_HORIZON = 20
DT = 0.2
YAW_RATE_CONSISTENCY_MODES = ("legacy", "derived_from_psi", "bounded_soft")
RK4_SUBSTEPS = 4
OOD_POS_THRESHOLD_M = 0.75
OOD_YAW_THRESHOLD_RAD = 0.5


def wrap_angle(angle: float) -> float:
    return math.atan2(math.sin(angle), math.cos(angle))


def _clip(v: float, lo: float, hi: float) -> float:
    return lo if v < lo else (hi if v > hi else v)


@dataclass(frozen=True)
class SmoothGateConfig:
    enabled: bool = False
    kappa_lo: float = 0.02
    kappa_hi: float = 0.08
    cte_lo: float = 0.015
    cte_hi: float = 0.06
    psi_lo: float = 0.02
    psi_hi: float = 0.10
    gp_std_lo: float = 0.04
    gp_std_hi: float = 0.12
    gp_min_scale: float = 0.0
    near_stages: int = 5

    def __post_init__(self) -> None:
        if not self.enabled:
            return
        bounds = ((self.kappa_lo, self.kappa_hi), (self.cte_lo, self.cte_hi),
                  (self.psi_lo, self.psi_hi), (self.gp_std_lo, self.gp_std_hi))
        if (not all(_valid_smoothstep_bounds(lo, hi) for lo, hi in bounds)
                or not 0.0 <= self.gp_min_scale <= 1.0
                or type(self.near_stages) is not int or self.near_stages < 0):
            raise ValueError("invalid PPO smooth gate configuration")


@dataclass(frozen=True)
class HorizonShapingAction:
    delta_psi_rad: float = 0.0
    delta_beta_gp: float = 0.0
    rho_eso: float = 1.0
    delta_lead_s: float = 0.0
    delta_n_m: float = 0.0
    delta_r_radps: float = 0.0
    stage_kappa_gain: float = 0.0
    q_ct: float | None = None
    q_psi: float | None = None
    rd: float | None = None

    def __post_init__(self) -> None:
        if not all(
            map(
                math.isfinite,
                (
                    self.delta_psi_rad,
                    self.delta_beta_gp,
                    self.rho_eso,
                    self.delta_lead_s,
                    self.delta_n_m,
                    self.delta_r_radps,
                    self.stage_kappa_gain,
                ),
            )
        ):
            raise ValueError("horizon action components must be finite")
        for name, val in (("q_ct", self.q_ct), ("q_psi", self.q_psi), ("rd", self.rd)):
            if val is not None and (not math.isfinite(val) or val <= 0.0):
                raise ValueError(f"horizon action {name} must be finite and > 0, got {val!r}")


@dataclass(frozen=True)
class HorizonShapingConfig:
    psi_decay: float = 1.0
    max_delta_psi_rad: float = 0.35
    min_rho_eso: float = 0.5
    min_lead_s: float = 0.0
    max_lead_s: float = 1.2
    dn_decay: float = 0.98
    max_delta_n_m: float = 0.25
    max_delta_r_radps: float = 0.25
    max_stage_kappa_psi_rad: float = 0.30
    yaw_rate_consistency_mode: str = "legacy"
    max_yaw_rate_inconsistency_radps: float = 0.05

    def __post_init__(self) -> None:
        if self.yaw_rate_consistency_mode not in YAW_RATE_CONSISTENCY_MODES:
            raise ValueError(f"unknown yaw-rate consistency mode: {self.yaw_rate_consistency_mode!r}")
        if not all(
            map(
                math.isfinite,
                (
                    self.psi_decay,
                    self.max_delta_psi_rad,
                    self.min_rho_eso,
                    self.min_lead_s,
                    self.max_lead_s,
                    self.dn_decay,
                    self.max_delta_n_m,
                    self.max_delta_r_radps,
                    self.max_stage_kappa_psi_rad,
                    self.max_yaw_rate_inconsistency_radps,
                ),
            )
        ):
            raise ValueError("horizon config components must be finite")
        if not (
            0.0 < self.psi_decay <= 1.0
            and self.max_delta_psi_rad >= 0.0
            and 0.0 < self.min_rho_eso <= 1.0
            and 0.0 <= self.min_lead_s <= self.max_lead_s
            and 0.0 < self.dn_decay <= 1.0
            and self.max_delta_n_m >= 0.0
            and self.max_delta_r_radps >= 0.0
            and self.max_stage_kappa_psi_rad >= 0.0
            and self.max_yaw_rate_inconsistency_radps >= 0.0
        ):
            raise ValueError("invalid horizon shaping bounds")


_DEFAULT_HORIZON_CONFIG = HorizonShapingConfig()
_NEUTRAL_HORIZON_ACTION = HorizonShapingAction()


def mirror_horizon_action_z2(action: HorizonShapingAction) -> HorizonShapingAction:
    return HorizonShapingAction(
        -action.delta_psi_rad,
        action.delta_beta_gp,
        action.rho_eso,
        action.delta_lead_s,
        -action.delta_n_m,
        -action.delta_r_radps,
        action.stage_kappa_gain,
        action.q_ct,
        action.q_psi,
        action.rd,
    )


def _valid_smoothstep_bounds(lo: float, hi: float) -> bool:
    return math.isfinite(lo) and math.isfinite(hi) and 0.0 <= lo < hi


def smoothstep_c1(x: float, lo: float, hi: float) -> float:
    if not math.isfinite(x) or not _valid_smoothstep_bounds(lo, hi):
        raise ValueError("invalid smoothstep input or bounds")
    if x <= lo:
        return 0.0
    if x >= hi:
        return 1.0
    t = (x - lo) / (hi - lo)
    return t * t * (3.0 - 2.0 * t)


def compute_smooth_gate_weight(
    x0: np.ndarray, ref: np.ndarray, stage0_std_rms: float, cfg: SmoothGateConfig,
) -> float:
    if not cfg.enabled:
        return 1.0
    if np.shape(x0) != (6,) or ref.ndim != 2 or ref.shape[0] != 6 or ref.shape[1] == 0:
        raise ValueError("invalid PPO smooth gate state or reference shape")
    kappa_near = 0.0
    for k in range(min(cfg.near_stages, ref.shape[1] - 1) + 1):
        speed, yaw_rate = float(ref[3, k]), float(ref[5, k])
        if not math.isfinite(speed) or not math.isfinite(yaw_rate):
            raise ValueError("nonfinite PPO smooth gate reference")
        kappa_near = max(kappa_near, abs(yaw_rate) / max(abs(speed), 0.1))
    dx, dy = float(x0[0] - ref[0, 0]), float(x0[1] - ref[1, 0])
    psi_ref = float(ref[2, 0])
    e_ct = abs(-math.sin(psi_ref) * dx + math.cos(psi_ref) * dy)
    e_psi = abs(wrap_angle(float(x0[2]) - psi_ref))
    g_kappa = smoothstep_c1(kappa_near, cfg.kappa_lo, cfg.kappa_hi)
    g_cte = smoothstep_c1(e_ct, cfg.cte_lo, cfg.cte_hi)
    g_psi = smoothstep_c1(e_psi, cfg.psi_lo, cfg.psi_hi)
    g_geom = 1.0 - (1.0 - g_kappa) * (1.0 - g_cte) * (1.0 - g_psi)
    g_conf = 1.0 - (1.0 - cfg.gp_min_scale) * smoothstep_c1(
        stage0_std_rms, cfg.gp_std_lo, cfg.gp_std_hi,
    )
    return g_geom * g_conf


@dataclass(frozen=True)
class WorldFrameDOBConfig:
    enabled: bool = False
    pole_force: float = 0.85
    pole_moment: float = 0.85
    max_force_n: float = 8.0
    max_moment_nm: float = 2.0
    max_innov_force_n: float = 15.0
    max_innov_moment_nm: float = 4.0
    min_dt_s: float = 0.05
    max_dt_s: float = 0.5
    compensate_delay_prediction: bool = True
    filter_velocity_for_mpc: bool = True


class WorldFrameDOB:
    """Estimate body velocity and an unmodeled world-frame wrench from admitted transitions."""

    def __init__(self, hydro=None, config: WorldFrameDOBConfig = WorldFrameDOBConfig()):
        from usv_rl.dynamics import HydroParams

        # Match usv_mpc::HydroParams when no explicit contract hydro is supplied.
        self.hydro = HydroParams(Nr_dot=-1.621220, Nr=-4.286144, Nrr=-0.001) if hydro is None else hydro
        self.config = config
        p = self.hydro
        self._m11 = p.mass - p.Xu_dot
        self._m22 = p.mass - p.Yv_dot
        self._m23 = p.mass * p.xg - p.Yr_dot
        self._m32 = p.mass * p.xg - p.Nv_dot
        self._m33 = p.Iz - p.Nr_dot
        self._det2 = self._m22 * self._m33 - self._m23 * self._m32
        limits = (config.max_force_n, config.max_moment_nm,
                  config.max_innov_force_n, config.max_innov_moment_nm)
        if self.enabled and (
            not 0.0 < config.pole_force < 1.0
            or not 0.0 < config.pole_moment < 1.0
            or not all(math.isfinite(limit) and limit >= 0.0 for limit in limits)
            or not (0.0 < config.min_dt_s <= config.max_dt_s and math.isfinite(config.max_dt_s))
            or not all(math.isfinite(v) and v != 0.0 for v in (self._m11, self._det2))
        ):
            raise ValueError("invalid world-frame ESO configuration or mass matrix")
        self._l1 = np.array([
            1.0 - config.pole_force * config.pole_force,
            1.0 - config.pole_force * config.pole_force,
            1.0 - config.pole_moment * config.pole_moment,
        ])
        self._l2_force = (1.0 - config.pole_force) * (1.0 - config.pole_force)
        self._l2_moment = (1.0 - config.pole_moment) * (1.0 - config.pole_moment)
        self.reset()

    @property
    def enabled(self) -> bool:
        return self.config.enabled

    @classmethod
    def from_wrench_estimate(
        cls, hydro, wrench_world, base_config: WorldFrameDOBConfig = WorldFrameDOBConfig(),
        velocity=None,
    ) -> WorldFrameDOB:
        """Restore the frozen wrench used for a recorded horizon rollout."""
        fx, fy, moment = map(float, wrench_world)
        if not all(math.isfinite(value) for value in (fx, fy, moment)):
            raise ValueError("invalid world-frame wrench estimate")
        dob = cls(hydro, replace(base_config, enabled=True))
        dob._fx, dob._fy, dob._moment = fx, fy, moment
        if velocity is not None:
            nu_hat = np.asarray(velocity, dtype=np.float64)
            if nu_hat.shape != (3,) or not np.isfinite(nu_hat).all():
                raise ValueError("invalid world-frame velocity estimate")
            dob._nu_hat = nu_hat.copy()
            dob._has_nu_hat = True
        return dob

    @property
    def force_world(self) -> np.ndarray:
        return np.array([self._fx, self._fy])

    @property
    def moment_r(self) -> float:
        return self._moment

    def has_velocity_estimate(self) -> bool:
        return self._has_nu_hat

    def filtered_velocity(self) -> np.ndarray:
        return self._nu_hat.copy()

    @property
    def updates(self) -> int:
        return self._updates

    def reset(self) -> None:
        self._fx = self._fy = self._moment = 0.0
        self._nu_hat = np.zeros(3)
        self._has_nu_hat = False
        self._updates = 0

    @staticmethod
    def _clamp_force(fx: float, fy: float, limit: float) -> tuple[float, float]:
        norm = math.hypot(fx, fy)
        if norm > limit:
            scale = limit / norm
            return fx * scale, fy * scale
        return fx, fy

    def update(
        self, prev_state6, prev_control2, curr_state6, gp_residual_prev3, dt_s,
        return_innovation: bool = False,
    ) -> bool | tuple[bool, np.ndarray]:
        from usv_rl.dynamics import USVDynamicModel

        cfg = self.config
        if not self.enabled or not math.isfinite(dt_s) or not cfg.min_dt_s <= dt_s <= cfg.max_dt_s:
            return (False, np.zeros(3)) if return_innovation else False
        prev, control, curr, gp = (
            np.asarray(values, dtype=np.float64)
            for values in (prev_state6, prev_control2, curr_state6, gp_residual_prev3)
        )
        if ((prev.shape, control.shape, curr.shape, gp.shape) != ((6,), (2,), (6,), (3,))
                or not all(np.isfinite(values).all() for values in (prev, control, curr, gp))):
            return (False, np.zeros(3)) if return_innovation else False
        x_prev_hat = prev.copy()
        if self._has_nu_hat:
            x_prev_hat[3:6] = self._nu_hat
        nominal = USVDynamicModel(dt=dt_s, rk4_substeps=RK4_SUBSTEPS, params=self.hydro)
        try:
            nu_pred = (nominal.forward(x_prev_hat, control)[3:6] + gp
                       + self.stage_velocity_residual(float(prev[2]), dt_s))
        except (ValueError, OverflowError, FloatingPointError):
            return (False, np.zeros(3)) if return_innovation else False
        innovation = curr[3:6] - nu_pred
        nu_hat = nu_pred + self._l1 * innovation
        e_u, e_v, e_r = map(float, innovation)
        f_u = self._m11 * e_u / dt_s
        f_v = (self._m22 * e_v + self._m23 * e_r) / dt_s
        moment = (self._m32 * e_v + self._m33 * e_r) / dt_s
        c, s = math.cos(prev[2]), math.sin(prev[2])
        fx, fy = c * f_u - s * f_v, s * f_u + c * f_v
        if not np.isfinite(nu_hat).all() or not math.isfinite(math.hypot(fx, fy)) or not math.isfinite(moment):
            return (False, np.zeros(3)) if return_innovation else False
        fx, fy = self._clamp_force(fx, fy, cfg.max_innov_force_n)
        moment = _clip(moment, -cfg.max_innov_moment_nm, cfg.max_innov_moment_nm)
        fx, fy = self._clamp_force(
            self._fx + self._l2_force * fx, self._fy + self._l2_force * fy, cfg.max_force_n,
        )
        moment = _clip(self._moment + self._l2_moment * moment, -cfg.max_moment_nm, cfg.max_moment_nm)
        if not math.isfinite(fx) or not math.isfinite(fy):
            return (False, np.zeros(3)) if return_innovation else False
        self._nu_hat = nu_hat
        self._has_nu_hat = True
        self._fx, self._fy, self._moment = fx, fy, moment
        self._updates += 1
        return (True, innovation.copy()) if return_innovation else True

    def stage_velocity_residual(self, psi_rad: float, dt_s: float) -> np.ndarray:
        if not self.enabled or not math.isfinite(psi_rad) or not math.isfinite(dt_s) or dt_s <= 0.0:
            return np.zeros(3)
        c, s = math.cos(psi_rad), math.sin(psi_rad)
        f_u = c * self._fx + s * self._fy
        f_v = -s * self._fx + c * self._fy
        return np.array([
            dt_s * f_u / self._m11,
            dt_s * (self._m33 * f_v - self._m23 * self._moment) / self._det2,
            dt_s * (-self._m32 * f_v + self._m22 * self._moment) / self._det2,
        ])


@dataclass(frozen=True)
class GpTrustGateConfig:
    enabled: bool = False
    alpha_max: float = 0.16
    d0: float = 0.45
    s_score: float = 0.18
    tau0: float = 0.0
    alpha_beta: float = 0.25
    beta_min: float = 0.0
    beta_init: float = 0.5
    score_clip: float = 2.0
    sigma_u: float = 0.02
    sigma_v: float = 0.02
    sigma_r: float = 0.01
    gamma_d: float = 0.0
    alpha_min_wrench: float = 0.02
    f_ref_n: float = 4.0
    m_ref_nm: float = 1.0
    low_exc_d2_thresh: float = 0.25
    low_exc_r_bad_thresh: float = 1.0
    low_exc_decay_rate: float = 0.0
    low_exc_score_target: float = 0.0

    def __post_init__(self) -> None:
        if (
            not all(math.isfinite(value) and value > 0.0
                    for value in (self.low_exc_d2_thresh, self.low_exc_r_bad_thresh))
            or not 0.0 <= self.low_exc_decay_rate <= 1.0
            or not (math.isfinite(self.low_exc_score_target)
                    and abs(self.low_exc_score_target) <= self.score_clip)
        ):
            raise ValueError("invalid low-excitation GP trust gate configuration")
        positive = (self.d0, self.s_score, self.score_clip, self.sigma_u,
                    self.sigma_v, self.sigma_r, self.f_ref_n, self.m_ref_nm)
        if self.enabled and (
            not 0.0 < self.alpha_max <= 1.0
            or not all(math.isfinite(value) and value > 0.0 for value in positive)
            or not math.isfinite(self.tau0)
            or not 0.0 < self.alpha_beta <= 1.0
            or not 0.0 <= self.beta_min <= self.beta_init <= 1.0
            or not (math.isfinite(self.gamma_d) and self.gamma_d >= 0.0)
            or not 0.0 <= self.alpha_min_wrench <= self.alpha_max
        ):
            raise ValueError("invalid GP trust gate configuration")


class DualHypothesisGpTrustGate:
    """Compare two independent WF-ESOs that propagate without and with the GP."""

    def __init__(
        self, hydro=None, dob_config: WorldFrameDOBConfig = WorldFrameDOBConfig(),
        config: GpTrustGateConfig = GpTrustGateConfig(),
    ) -> None:
        if config.enabled and not dob_config.enabled:
            raise ValueError("gp_trust_enabled requires dob_enabled")
        self.config = config
        self.dob_config = dob_config
        self.dob_no_gp = WorldFrameDOB(hydro, dob_config)
        self.hydro = self.dob_no_gp.hydro
        self.dob_with_gp = WorldFrameDOB(self.hydro, dob_config)
        self.reset()

    @property
    def enabled(self) -> bool:
        return self.config.enabled

    def reset(self) -> None:
        self.dob_no_gp.reset()
        self.dob_with_gp.reset()
        self.score = self.j0 = self.j1 = self.last_d2 = self.last_delta = 0.0
        self.last_r0 = self.last_r1 = 0.0
        self.last_eps0 = np.zeros(3, dtype=np.float64)
        self.beta_gp = self.config.beta_init
        self.updates = 0

    def _wrench_cost(self, dob: WorldFrameDOB) -> float:
        f = math.hypot(*dob.force_world) / self.config.f_ref_n
        m = dob.moment_r / self.config.m_ref_nm
        return self.config.gamma_d * (f * f + m * m)

    def update(self, prev_state, prev_control, curr_state, gp_residual_h1, dt_s) -> bool:
        if not self.enabled:
            return False

        # WorldFrameDOB.update replaces its velocity array, so staging shallow copies is safe.
        no_gp, with_gp = copy(self.dob_no_gp), copy(self.dob_with_gp)
        ok0, e0 = no_gp.update(prev_state, prev_control, curr_state, np.zeros(3), dt_s, True)
        ok1, e1 = with_gp.update(prev_state, prev_control, curr_state, gp_residual_h1, dt_s, True)
        if not ok0 or not ok1:
            return False

        cfg = self.config
        sigma = (cfg.sigma_u, cfg.sigma_v, cfg.sigma_r)
        w0 = tuple(float(e) / s for e, s in zip(e0, sigma))
        w1 = tuple(float(e) / s for e, s in zip(e1, sigma))
        d_u, d_v, d_r = (a - b for a, b in zip(w0, w1))
        r0 = (w0[0] * w0[0] + w0[1] * w0[1]) + w0[2] * w0[2]
        r1 = (w1[0] * w1[0] + w1[1] * w1[1]) + w1[2] * w1[2]
        d2 = (d_u * d_u + d_v * d_v) + d_r * d_r
        cost_difference = self._wrench_cost(no_gp) - self._wrench_cost(with_gp) if cfg.gamma_d > 0.0 else 0.0
        denominator = d2 + cfg.d0
        if not all(math.isfinite(v) for v in (r0, r1, denominator, cost_difference)):
            return False

        lambda_t = cfg.alpha_max * d2 / denominator
        lambda_eff = max(lambda_t, cfg.alpha_min_wrench) if cfg.gamma_d > 0.0 else lambda_t
        delta = _clip(((r0 - r1) + cost_difference) / denominator, -cfg.score_clip, cfg.score_clip)
        retain = 1.0 - lambda_eff
        score = retain * self.score + lambda_eff * delta
        if cfg.low_exc_decay_rate > 0.0:
            min_r = min(r0, r1)
            if d2 < cfg.low_exc_d2_thresh and min_r > cfg.low_exc_r_bad_thresh:
                sep_fac = 1.0 - d2 / cfg.low_exc_d2_thresh
                err_fac = min(1.0, (min_r - cfg.low_exc_r_bad_thresh) / cfg.low_exc_r_bad_thresh)
                pull = cfg.low_exc_decay_rate * sep_fac * err_fac
                score = (1.0 - pull) * score + pull * cfg.low_exc_score_target
        j0 = retain * self.j0 + lambda_eff * r0
        j1 = retain * self.j1 + lambda_eff * r1
        if not all(math.isfinite(v) for v in (score, j0, j1)):
            return False

        z = (score - cfg.tau0) / cfg.s_score
        exp_z = math.exp(-abs(z))
        beta_raw = (1.0 if z >= 0.0 else exp_z) / (1.0 + exp_z)

        self.dob_no_gp, self.dob_with_gp = no_gp, with_gp
        self.score, self.j0, self.j1 = score, j0, j1
        self.last_r0, self.last_r1 = float(r0), float(r1)
        self.last_eps0 = np.asarray(e0, dtype=np.float64).copy()
        self.last_d2, self.last_delta = d2, delta
        self.beta_gp = _clip((1.0 - cfg.alpha_beta) * self.beta_gp + cfg.alpha_beta * beta_raw,
                             cfg.beta_min, 1.0)
        self.updates += 1
        return True

    def has_velocity_estimate(self) -> bool:
        return self.dob_no_gp.has_velocity_estimate() and self.dob_with_gp.has_velocity_estimate()

    def _blend(self, no_gp, with_gp):
        return (1.0 - self.beta_gp) * no_gp + self.beta_gp * with_gp

    def filtered_velocity(self) -> np.ndarray:
        return self._blend(self.dob_no_gp.filtered_velocity(), self.dob_with_gp.filtered_velocity())

    @property
    def force_world(self) -> np.ndarray:
        return self._blend(self.dob_no_gp.force_world, self.dob_with_gp.force_world)

    @property
    def moment_r(self) -> float:
        return self._blend(self.dob_no_gp.moment_r, self.dob_with_gp.moment_r)

    def stage_velocity_residual(self, psi_rad: float, dt_s: float) -> np.ndarray:
        return self._blend(self.dob_no_gp.stage_velocity_residual(psi_rad, dt_s),
                           self.dob_with_gp.stage_velocity_residual(psi_rad, dt_s))

    def blended_dob(self) -> WorldFrameDOB:
        velocity = self.filtered_velocity() if self.has_velocity_estimate() else None
        return WorldFrameDOB.from_wrench_estimate(
            self.hydro, (*self.force_world, self.moment_r), self.dob_config, velocity,
        )

    def h1_filtered_or_prev_velocity(self, prev_state) -> np.ndarray:
        if self.dob_with_gp.has_velocity_estimate():
            return self.dob_with_gp.filtered_velocity()
        return np.asarray(prev_state, dtype=np.float64)[3:6].copy()

    def obs_filtered_or_state(self, obs_state) -> np.ndarray:
        if self.has_velocity_estimate():
            return self.filtered_velocity()
        return np.asarray(obs_state, dtype=np.float64)[3:6].copy()


# ----------------------------------------------------------------------
# 参考轨迹（build_frozen_reference 的 profile_time 分支）
# ----------------------------------------------------------------------
@dataclass
class ProfileSample:
    x: float
    y: float
    psi: float
    v: float
    r: float
    j: int


def sample_path_profile_at_time(
    path_xypsi: np.ndarray,
    times: np.ndarray,
    vs: np.ndarray,
    rs: np.ndarray,
    tk: float,
    j_hint: int,
) -> ProfileSample:
    """与 C++ 同语义：从 j_hint 起前推定位时间段，再线性插值。"""
    last = len(path_xypsi) - 1
    j = int(j_hint)
    while j < last and times[j + 1] < tk:
        j += 1
    if j >= last:
        p = path_xypsi[last]
        return ProfileSample(float(p[0]), float(p[1]), float(p[2]),
                             float(vs[last]), float(rs[last]), last)
    t_seg = float(times[j + 1] - times[j])
    a = _clip((tk - times[j]) / t_seg, 0.0, 1.0) if t_seg > 1e-9 else 0.0
    x = path_xypsi[j][0] + a * (path_xypsi[j + 1][0] - path_xypsi[j][0])
    y = path_xypsi[j][1] + a * (path_xypsi[j + 1][1] - path_xypsi[j][1])
    dpsi = wrap_angle(float(path_xypsi[j + 1][2] - path_xypsi[j][2]))
    psi = wrap_angle(float(path_xypsi[j][2]) + a * dpsi)
    v = vs[j] + a * (vs[j + 1] - vs[j])
    r = rs[j] + a * (rs[j + 1] - rs[j])
    return ProfileSample(float(x), float(y), float(psi), float(v), float(r), j)


def reference_window_options(contract: dict) -> tuple[bool, int, int]:
    enabled = contract.get("reference_monotonic_window", False)
    back = contract.get("reference_window_back", 5)
    ahead = contract.get("reference_window_ahead", 60)
    if type(enabled) is not bool:
        raise ValueError("reference_monotonic_window must be a boolean")
    if type(back) is not int or not 0 <= back <= 2**31 - 1:
        raise ValueError("reference_window_back must be a nonnegative 32-bit integer")
    if type(ahead) is not int or not 1 <= ahead <= 2**31 - 1:
        raise ValueError("reference_window_ahead must be a positive 32-bit integer")
    return enabled, back, ahead


def build_frozen_reference(
    state6: np.ndarray,
    path_xypsi: np.ndarray,
    profile_rows: np.ndarray | None,
    N: int = N_HORIZON,
    dt: float = DT,
    offset: int = 2,
    cruise: float = 0.6,
    projection_mode: str = "discrete_offset",
    lead_s: float | None = None,
    search_start_index: int = -1,
    search_window_back: int = 5,
    search_window_ahead: int = 60,
    return_nearest: bool = False,
    projection_observer: Callable[[int, int, float], None] | None = None,
    *,
    return_path_tangent: bool = False,
    horizon_action: HorizonShapingAction | None = None,
    horizon_config: HorizonShapingConfig | None = None,
) -> np.ndarray | tuple[np.ndarray, int | np.ndarray] | tuple[np.ndarray, int, np.ndarray]:
    """返回 (6, N+1) 参考：行 = [x, y, psi, v, 0, r]。

    profile 与 path 等长时走 profile_time 分支（生产运行器的正常路径）；
    否则退回匀速弧长采样（与 C++ cruise_arc_fallback 一致）。
    return_nearest=True 时同时返回最近路径点的索引，空路径为 -1。
    return_path_tangent=True 时在返回值末尾附加未整形的路径切向角。
    """
    if projection_mode not in ("discrete_offset", "polyline_time"):
        raise ValueError(f"unknown reference projection mode: {projection_mode!r}")
    lead = -1.0 if lead_s is None else float(lead_s)
    if not math.isfinite(lead) or (lead < 0.0 and lead != -1.0):
        raise ValueError("reference lead must be nonnegative or -1")
    config = horizon_config or _DEFAULT_HORIZON_CONFIG
    if horizon_action is not None and horizon_action.delta_lead_s != 0.0:
        base_lead = max(1, int(offset)) * dt if lead == -1.0 else lead
        lead = _clip(base_lead + horizon_action.delta_lead_s, config.min_lead_s, config.max_lead_s)
    if search_window_back < 0 or search_window_ahead < 1:
        raise ValueError("reference window requires back >= 0 and ahead >= 1")

    path = np.asarray(path_xypsi, dtype=np.float64)
    ref = np.zeros((6, N + 1), dtype=np.float64)
    if len(path) == 0:
        if return_path_tangent:
            chi_path = ref[2, :].copy()
            return (ref, -1, chi_path) if return_nearest else (ref, chi_path)
        return (ref, -1) if return_nearest else ref
    x0, y0 = float(state6[0]), float(state6[1])
    last = len(path) - 1
    request_projection = projection_mode == "polyline_time"
    synced = profile_rows is not None and len(profile_rows) == len(path)
    if request_projection and last == 0:
        synced = False
    project = request_projection and synced
    first_allowed, last_allowed = 0, last
    if search_start_index >= 0:
        first_allowed = min(last, max(0, search_start_index - search_window_back))
        last_allowed = min(last, search_start_index + search_window_ahead)
    window = path[first_allowed:last_allowed + 1]
    if project:
        distances = np.sum((window[:, :2] - (x0, y0)) ** 2, axis=1)
    else:
        distances = np.hypot(window[:, 0] - x0, window[:, 1] - y0)
    nearest = first_allowed + int(np.argmin(distances))
    idx = min(nearest + max(1, int(offset)), last)

    def finish_reference():
        chi_path = ref[2, :].copy() if return_path_tangent else None
        _shape_reference_heading(ref, horizon_action, config, dt)
        if request_projection:
            heading = float(state6[2])
            _unwrap_reference_heading(ref[2, :], heading)
            if chi_path is not None:
                _unwrap_reference_heading(chi_path, heading)
        if chi_path is not None:
            return (ref, nearest, chi_path) if return_nearest else (ref, chi_path)
        return (ref, nearest) if return_nearest else ref

    if synced:
        pr = np.asarray(profile_rows, dtype=np.float64)
        times, vs, rs = pr[:, 3], pr[:, 0], pr[:, 2]
        t0 = float(times[idx])
        if project:
            idx, alpha = _project_adjacent_segments(
                path, nearest, x0, y0, first_allowed, last_allowed,
            )
            if projection_observer is not None:
                projection_observer(nearest, idx, alpha)
            t_proj = float(times[idx])
            if idx < last_allowed:
                t_proj += alpha * (float(times[idx + 1]) - t_proj)
            t0 = t_proj + (lead if lead >= 0.0 else max(1, int(offset)) * dt)
        j = idx
        for k in range(N + 1):
            s = sample_path_profile_at_time(path, times, vs, rs, t0 + k * dt, j)
            ref[0, k], ref[1, k], ref[2, k] = s.x, s.y, s.psi
            ref[3, k], ref[4, k], ref[5, k] = s.v, 0.0, s.r
            j = s.j
        return finish_reference()

    # cruise_arc_fallback
    arc = [0.0]
    for i in range(idx, len(path) - 1):
        arc.append(arc[-1] + math.hypot(path[i + 1][0] - path[i][0], path[i + 1][1] - path[i][1]))
    for k in range(N + 1):
        s_des = cruise * dt * k
        j = 0
        while j < len(arc) - 1 and arc[j + 1] < s_des:
            j += 1
        ii = min(idx + j, len(path) - 1)
        if ii < len(path) - 1 and j < len(arc) - 1:
            seg_len = arc[j + 1] - arc[j]
            if seg_len > 1e-6:
                t = _clip((s_des - arc[j]) / seg_len, 0.0, 1.0)
                ref[0, k] = path[ii][0] + t * (path[ii + 1][0] - path[ii][0])
                ref[1, k] = path[ii][1] + t * (path[ii + 1][1] - path[ii][1])
                dpsi = wrap_angle(float(path[ii + 1][2] - path[ii][2]))
                ref[2, k] = wrap_angle(float(path[ii][2]) + t * dpsi)
            else:
                ref[0, k], ref[1, k], ref[2, k] = path[ii][0], path[ii][1], path[ii][2]
        else:
            ref[0, k], ref[1, k], ref[2, k] = path[ii][0], path[ii][1], path[ii][2]
        ref[3, k], ref[4, k], ref[5, k] = cruise, 0.0, 0.0
    return finish_reference()


def _project_adjacent_segments(
    path: np.ndarray, nearest: int, px: float, py: float,
    first_allowed: int, last_allowed: int,
) -> tuple[int, float]:
    first = max(first_allowed, nearest - 1)
    best_i, best_alpha, best_d2 = nearest, 0.0, math.inf
    for i in range(first, min(nearest, last_allowed - 1) + 1):
        ax, ay = map(float, path[i, :2])
        bx, by = map(float, path[i + 1, :2])
        dx, dy = bx - ax, by - ay
        length2 = dx * dx + dy * dy
        if length2 <= 1e-12:
            alpha = 0.0
            ex, ey = px - ax, py - ay
        else:
            alpha = _clip(((px - ax) * dx + (py - ay) * dy) / length2, 0.0, 1.0)
            ex, ey = px - (ax + alpha * dx), py - (ay + alpha * dy)
        d2 = ex * ex + ey * ey
        if i == first or d2 < best_d2:
            best_i, best_alpha, best_d2 = i, alpha, d2
    return best_i, best_alpha


def _shape_reference_heading(
    ref: np.ndarray, action: HorizonShapingAction | None, config: HorizonShapingConfig,
    dt: float = DT,
) -> None:
    yaw_rate_mode = config.yaw_rate_consistency_mode
    if action is None and yaw_rate_mode == "legacy":
        return
    if yaw_rate_mode != "legacy" and (not math.isfinite(dt) or dt <= 0.0):
        raise ValueError("yaw-rate consistency requires a finite positive dt")
    action = action or _NEUTRAL_HORIZON_ACTION
    delta_psi = (
        _clip(action.delta_psi_rad, -config.max_delta_psi_rad, config.max_delta_psi_rad)
        if action.delta_psi_rad != 0.0 else 0.0
    )
    delta_n = (
        _clip(action.delta_n_m, -config.max_delta_n_m, config.max_delta_n_m)
        if action.delta_n_m != 0.0 else 0.0
    )
    delta_r = (
        _clip(action.delta_r_radps, -config.max_delta_r_radps, config.max_delta_r_radps)
        if action.delta_r_radps != 0.0 else 0.0
    )
    stage_kappa = float(action.stage_kappa_gain)
    if delta_psi != 0.0 or delta_n != 0.0 or delta_r != 0.0 or stage_kappa != 0.0:
        for k in range(ref.shape[1]):
            # Capture unshaped path tangent & yaw rate before mutating ref for exact Z2 symmetry.
            psi_path_k = float(ref[2, k])
            r_path_k = float(ref[5, k])
            if delta_n != 0.0:
                dk = delta_n * (config.dn_decay ** k)
                ref[0, k] += -math.sin(psi_path_k) * dk
                ref[1, k] += math.cos(psi_path_k) * dk
            if delta_psi != 0.0:
                ref[2, k] += delta_psi * (config.psi_decay ** k)
            if stage_kappa != 0.0:
                v_k = max(0.25, float(ref[3, k]))
                kap_k = r_path_k / v_k
                ref[2, k] += _clip(stage_kappa * kap_k, -config.max_stage_kappa_psi_rad, config.max_stage_kappa_psi_rad)
            if delta_r != 0.0:
                ref[5, k] += delta_r

    if yaw_rate_mode != "legacy" and ref.shape[1] > 1:
        r_kin = kinematic_yaw_rates(ref[2], dt)
        if yaw_rate_mode == "derived_from_psi":
            ref[5, :-1] = r_kin
            ref[5, -1] = r_kin[-1]
        else:
            bound = config.max_yaw_rate_inconsistency_radps
            np.clip(ref[5, :-1], r_kin - bound, r_kin + bound, out=ref[5, :-1])
            ref[5, -1] = _clip(ref[5, -1], r_kin[-1] - bound, r_kin[-1] + bound)


def kinematic_yaw_rates(headings: np.ndarray, dt: float) -> np.ndarray:
    """Compute one wrapped forward-difference yaw rate per heading interval."""
    return np.fromiter(
        (wrap_angle(float(delta)) / dt for delta in np.diff(headings)),
        dtype=np.float64,
        count=len(headings) - 1,
    )


def _unwrap_reference_heading(headings: np.ndarray, heading: float) -> None:
    for k, value in enumerate(headings):
        heading += wrap_angle(float(value) - heading)
        headings[k] = heading


# ----------------------------------------------------------------------
# 初猜 rollout + GP 残差
# ----------------------------------------------------------------------
def _validate_gp_residual_scale(scale: float) -> None:
    if not (math.isfinite(scale) and 0.0 <= scale <= 1.0):
        raise ValueError("gp_residual_scale must be finite and in [0, 1]")


def _horizon_eso_decay(
    action: HorizonShapingAction | None, config: HorizonShapingConfig | None,
) -> float:
    if action is None or action.rho_eso == 1.0:
        return 1.0
    return _clip(action.rho_eso, (config or _DEFAULT_HORIZON_CONFIG).min_rho_eso, 1.0)


def build_gp_rollout_guess(
    x0: np.ndarray,
    ref: np.ndarray,
    anchor: np.ndarray,
    hydro,
    gp,
    prev_x: np.ndarray | None = None,
    prev_u: np.ndarray | None = None,
    tick_shift: int = 0,
    dt: float = DT,
    t_min: float = -25.0,
    t_max: float = 25.0,
    dt_max: float = 80.0,
    gp_predict=None,
    return_eval: bool = False,
    *,
    symmetrize_z2: bool = False,
    smooth_ood: bool = False,
    smooth_ood_inner_ratio: float = 0.75,
    dob: WorldFrameDOB | None = None,
    return_stage0_std: bool = False,
    gp_residual_scale: float = 1.0,
    horizon_action: HorizonShapingAction | None = None,
    horizon_config: HorizonShapingConfig | None = None,
) -> (tuple[np.ndarray, np.ndarray] | tuple[np.ndarray, np.ndarray, np.ndarray, int]
      | tuple[np.ndarray, np.ndarray, np.ndarray, int, float]):
    """Return the rollout, including the nominal preview used by Python callers without a GP."""
    from usv_rl.dynamics import USVDynamicModel

    _validate_gp_residual_scale(gp_residual_scale)
    rho_eso = _horizon_eso_decay(horizon_action, horizon_config)
    out_x = np.zeros((6, N_HORIZON + 1), dtype=np.float64)
    out_u = np.zeros((2, N_HORIZON), dtype=np.float64)
    residuals = np.zeros((3, N_HORIZON + 1), dtype=np.float64) if return_eval else None
    if return_stage0_std and not return_eval:
        raise ValueError("stage-0 uncertainty requires rollout evaluation")
    stage0_std_rms = 0.0
    ood_count = 0
    use_shifted_u = False
    if (
        prev_x is not None and prev_u is not None
        and prev_x.shape == (6, N_HORIZON + 1) and prev_u.shape == (2, N_HORIZON)
        and 1 <= int(tick_shift) <= 4
    ):
        pos_diff = float(np.linalg.norm(np.asarray(x0[:2]) - np.asarray(prev_x[:2, tick_shift])))
        yaw_diff = abs(wrap_angle(float(x0[2]) - float(prev_x[2, tick_shift])))
        use_shifted_u = bool(pos_diff < OOD_POS_THRESHOLD_M and yaw_diff < OOD_YAW_THRESHOLD_RAD)

    dT_step = dt_max * dt
    dyn = USVDynamicModel(dt=dt, rk4_substeps=RK4_SUBSTEPS, params=hydro)
    x = np.asarray(x0, dtype=np.float64).copy()
    u_prev = np.asarray(anchor, dtype=np.float64).copy()
    out_x[:, 0] = x
    d_thruster = max(float(getattr(hydro, "d_thruster", 0.25)), 0.05)

    for k in range(N_HORIZON):
        if use_shifted_u:
            src_k = min(k + int(tick_shift), N_HORIZON - 1)
            u_cand = np.asarray(prev_u[:, src_k], dtype=np.float64).copy()
        else:
            u_ref = float(ref[3, k])
            r_ref = float(ref[5, k])
            psi_err = wrap_angle(float(ref[2, k]) - float(x[2]))
            f_cmd = _clip(12.0 * (u_ref - float(x[3])) + 6.0 * u_ref, -40.0, 40.0)
            tau_cmd = _clip(2.5 * psi_err + 1.2 * (r_ref - float(x[5])), -12.0, 12.0)
            u_cand = np.array([
                0.5 * (f_cmd - tau_cmd / d_thruster),
                0.5 * (f_cmd + tau_cmd / d_thruster),
            ])
        for ch in range(2):
            u_cand[ch] = _clip(u_cand[ch], u_prev[ch] - dT_step, u_prev[ch] + dT_step)
            u_cand[ch] = _clip(u_cand[ch], t_min, t_max)
        out_u[:, k] = u_cand
        x_next = np.asarray(dyn.forward(x, u_cand), dtype=np.float64)
        mean, ood, std_rms = _predict_gp_stage(
            gp, gp_predict, [x[3], x[4], x[5], u_cand[0], u_cand[1]], with_ood=return_eval,
            symmetrize_z2=symmetrize_z2, smooth_ood=smooth_ood,
            smooth_ood_inner_ratio=smooth_ood_inner_ratio,
            compute_variance=return_stage0_std and k == 0,
        )
        if k == 0:
            stage0_std_rms = std_rms
        if gp_residual_scale != 1.0:
            mean = mean * gp_residual_scale
        if dob is not None and dob.enabled:
            mean = _add_dob_residual(gp, mean, dob, float(x[2]), dt, rho_eso ** k)
        if residuals is not None:
            residuals[:, k] = mean
            ood_count += ood
        x_next[3] += mean[0]
        x_next[4] += mean[1]
        x_next[5] += mean[2]
        x = x_next
        out_x[:, k + 1] = x
        u_prev = u_cand
    if return_stage0_std:
        return out_x, out_u, residuals, ood_count, stage0_std_rms
    if residuals is not None:
        return out_x, out_u, residuals, ood_count
    return out_x, out_u


def _predict_gp_stage(
    gp, gp_predict, z: list[float], *, with_ood: bool = False,
    symmetrize_z2: bool = False, smooth_ood: bool = False, smooth_ood_inner_ratio: float = 0.75,
    compute_variance: bool = False,
) -> tuple[np.ndarray, int, float]:
    if gp_predict is not None:
        return np.asarray(gp_predict(z), dtype=np.float64).reshape(3), 0, 0.0
    if gp is None:
        return np.zeros(3), 0, 0.0
    from gp_model import MultiChannelSparseGP

    features = np.asarray(z, dtype=np.float64).reshape(1, 5)
    options = {"compute_variance": compute_variance} if isinstance(gp, MultiChannelSparseGP) else {}
    if symmetrize_z2 or smooth_ood:
        options.update(symmetrize_z2=symmetrize_z2, smooth_ood=smooth_ood,
                       smooth_ood_inner_ratio=smooth_ood_inner_ratio)
    pred = gp.predict(features, **options)
    mean = np.asarray(pred["mean"], dtype=np.float64).reshape(3)
    std_rms = 0.0
    if compute_variance and "latent_std" in pred:
        a, b, c = map(float, np.asarray(pred["latent_std"]).reshape(3))
        std_rms = math.sqrt((a * a + b * b + c * c) / 3.0)
    flags = np.asarray(pred["ood"]).reshape(-1) if with_ood else ()
    return mean, int(flags[0]) if len(flags) else 0, std_rms


def _add_dob_residual(
    gp, residual: np.ndarray, dob: WorldFrameDOB, psi: float, dt: float, eso_scale: float = 1.0,
) -> np.ndarray:
    bounds = getattr(gp, "clip_bounds", getattr(gp, "residual_clip_bounds", None))
    eso = dob.stage_velocity_residual(psi, dt)
    if eso_scale != 1.0:
        eso = eso * eso_scale
    combined = residual + eso
    if bounds is None:
        return np.clip(combined, -0.35, 0.35)
    clips = np.asarray(bounds)
    return np.clip(combined, clips[:, 0], clips[:, 1])


def evaluate_gp_horizon_with_ood(
    gp, x: np.ndarray, u: np.ndarray, gp_predict=None, *,
    symmetrize_z2: bool = False, smooth_ood: bool = False, smooth_ood_inner_ratio: float = 0.75,
    dt: float = DT, dob: WorldFrameDOB | None = None,
    gp_residual_scale: float = 1.0,
    horizon_action: HorizonShapingAction | None = None,
    horizon_config: HorizonShapingConfig | None = None,
) -> tuple[np.ndarray, int]:
    """返回 (residuals(3,N+1), ood_stage_count)。训练环境需要 OOD 作为诊断指标。"""
    _validate_gp_residual_scale(gp_residual_scale)
    rho_eso = _horizon_eso_decay(horizon_action, horizon_config)
    res = np.zeros((3, N_HORIZON + 1), dtype=np.float64)
    ood = 0
    if gp is None and gp_predict is None and (dob is None or not dob.enabled):
        return res, ood
    for k in range(N_HORIZON):
        z = [x[3, k], x[4, k], x[5, k], u[0, k], u[1, k]]
        res[:, k], stage_ood, _ = _predict_gp_stage(
            gp, gp_predict, z, with_ood=True, symmetrize_z2=symmetrize_z2, smooth_ood=smooth_ood,
            smooth_ood_inner_ratio=smooth_ood_inner_ratio,
        )
        if gp_residual_scale != 1.0:
            res[:, k] *= gp_residual_scale
        if dob is not None and dob.enabled:
            res[:, k] = _add_dob_residual(gp, res[:, k], dob, float(x[2, k]), dt, rho_eso ** k)
        ood += stage_ood
    res[:, N_HORIZON] = 0.0
    return res, ood


def evaluate_gp_horizon(
    gp, x: np.ndarray, u: np.ndarray, gp_predict=None, *,
    symmetrize_z2: bool = False, smooth_ood: bool = False, smooth_ood_inner_ratio: float = 0.75,
    dt: float = DT, dob: WorldFrameDOB | None = None,
    gp_residual_scale: float = 1.0,
    horizon_action: HorizonShapingAction | None = None,
    horizon_config: HorizonShapingConfig | None = None,
) -> np.ndarray:
    """返回 (3, N+1) 残差；末列显式清零（终端阶段不参与动力学）。"""
    _validate_gp_residual_scale(gp_residual_scale)
    rho_eso = _horizon_eso_decay(horizon_action, horizon_config)
    res = np.zeros((3, N_HORIZON + 1), dtype=np.float64)
    if gp is None and gp_predict is None and (dob is None or not dob.enabled):
        return res
    for k in range(N_HORIZON):
        res[:, k], _, _ = _predict_gp_stage(
            gp, gp_predict, [x[3, k], x[4, k], x[5, k], u[0, k], u[1, k]],
            symmetrize_z2=symmetrize_z2, smooth_ood=smooth_ood,
            smooth_ood_inner_ratio=smooth_ood_inner_ratio,
        )
        if gp_residual_scale != 1.0:
            res[:, k] *= gp_residual_scale
        if dob is not None and dob.enabled:
            res[:, k] = _add_dob_residual(gp, res[:, k], dob, float(x[2, k]), dt, rho_eso ** k)
    res[:, N_HORIZON] = 0.0
    return res


def compute_same_basis_residual_diff(
    resid_pre: np.ndarray, resid_post: np.ndarray,
    sigma: tuple[float, float, float] = (0.02, 0.02, 0.01),
) -> tuple[float, tuple[float, float, float], float]:
    """Compare the 20 dynamics stages of two residual horizons on the same basis."""
    du, dv, dr = map(float, np.max(
        np.abs(resid_post[:, :N_HORIZON] - resid_pre[:, :N_HORIZON]), axis=1,
    ))
    delta_norm = max(du / sigma[0], dv / sigma[1], dr / sigma[2])
    return max(du, dv, dr), (du, dv, dr), delta_norm


# ----------------------------------------------------------------------
# 控制器封装
# ----------------------------------------------------------------------
class FusionController:
    """把参考/残差/初猜交给 C ABI 求解器，维护热启动链与 anchor。"""

    def __init__(
        self,
        solver,
        gp=None,
        hydro=None,
        *,
        t_min: float = -25.0,
        t_max: float = 25.0,
        dt_max: float = 80.0,
        gp_predict=None,
        cruise: float = 0.6,
        reference_offset: int = 2,
        projection_mode: str = "discrete_offset",
        lead_s: float | None = None,
        monotonic_window: bool = False,
        search_window_back: int = 5,
        search_window_ahead: int = 60,
        symmetrize_z2: bool = False,
        smooth_ood: bool = False,
        smooth_ood_inner_ratio: float = 0.75,
        dob: WorldFrameDOB | None = None,
        gp_rti_max_passes: int = 1,
        gp_rti_relinearize_tol: float = 1e-3,
        gp_trust: DualHypothesisGpTrustGate | None = None,
        decouple_path_tangent: bool = True,
        horizon_config: HorizonShapingConfig | None = None,
    ) -> None:
        if decouple_path_tangent and getattr(solver, "supports_solve_v2", None) is False:
            raise FusionSolverAbiError(
                f"{getattr(solver, 'lib_path', '<unknown>')} lacks p1_fusion_solve_v2"
            )
        self.solver = solver
        self.decouple_path_tangent = decouple_path_tangent
        self.horizon_config = horizon_config
        # Injected solvers may still expose the original five-argument protocol.
        self._solver_accepts_path_tangent = solver is not None and any(
            p.name == "chi_path" or p.kind == Parameter.VAR_KEYWORD
            for p in signature(solver.solve).parameters.values()
        )
        self.gp = gp
        self.gp_trust = gp_trust if gp_trust is not None and gp_trust.enabled else None
        observer = self.gp_trust if self.gp_trust is not None else dob
        self.hydro = observer.hydro if hydro is None and observer is not None and observer.enabled else hydro
        self.t_min = float(t_min)
        self.t_max = float(t_max)
        self.dt_max = float(dt_max)
        self.gp_predict = gp_predict
        self.cruise = float(cruise)
        self.reference_offset = int(reference_offset)
        self.projection_mode = projection_mode
        self.lead_s = lead_s
        self.monotonic_window = monotonic_window
        self.search_window_back = search_window_back
        self.search_window_ahead = search_window_ahead
        self._reference_progress = -1
        self._progress_path: np.ndarray | None = None
        self.symmetrize_z2 = symmetrize_z2
        self.smooth_ood = smooth_ood
        self.smooth_ood_inner_ratio = smooth_ood_inner_ratio
        self.dob = dob
        self.gp_rti_max_passes = int(gp_rti_max_passes)
        self.gp_rti_relinearize_tol = float(gp_rti_relinearize_tol)
        if not math.isfinite(self.gp_rti_relinearize_tol) or self.gp_rti_relinearize_tol < 0.0:
            raise ValueError("gp_rti_relinearize_tol must be finite and nonnegative")
        self._last_residuals = np.zeros((3, N_HORIZON + 1))
        self._pending: dict[str, Any] | None = None
        self.last_committed_anchor = np.zeros(2, dtype=np.float64)

    def gp_step_residual(self, x: np.ndarray, u: np.ndarray) -> np.ndarray:
        """GP-only correction for one nominal tick at the supplied state and held command."""
        mean, _, _ = _predict_gp_stage(
            self.gp, self.gp_predict, [x[3], x[4], x[5], u[0], u[1]],
            symmetrize_z2=self.symmetrize_z2, smooth_ood=self.smooth_ood,
            smooth_ood_inner_ratio=self.smooth_ood_inner_ratio,
        )
        return mean

    def observer_state(self, x_obs: np.ndarray) -> np.ndarray:
        x_in = x_obs.copy()
        if self.gp_trust is not None:
            if self.gp_trust.dob_config.filter_velocity_for_mpc:
                x_in[3:6] = self.gp_trust.obs_filtered_or_state(x_obs)
        elif (self.dob is not None and self.dob.enabled and self.dob.config.filter_velocity_for_mpc
                and self.dob.has_velocity_estimate()):
            x_in[3:6] = self.dob.filtered_velocity()
        return x_in

    def observer_gp_residual(self, x_obs: np.ndarray, u_held: np.ndarray) -> np.ndarray:
        """GP correction for the ESO's current velocity estimate and executed thrust."""
        if self.gp_trust is not None:
            x_gp = x_obs.copy()
            x_gp[3:6] = self.gp_trust.h1_filtered_or_prev_velocity(x_obs)
            return self.gp_step_residual(x_gp, u_held)
        x_gp = self.observer_state(x_obs)
        if (self.dob is not None and self.dob.has_velocity_estimate()
                and not self.dob.config.filter_velocity_for_mpc):
            x_gp[3:6] = self.dob.filtered_velocity()
        return self.gp_step_residual(x_gp, u_held)

    def _residual_options(
        self, scale: float, horizon_action: HorizonShapingAction | None = None,
    ) -> tuple[WorldFrameDOB | None, float]:
        _validate_gp_residual_scale(scale)
        if self.gp_trust is None:
            return self.dob, scale
        beta = self.gp_trust.beta_gp
        if horizon_action is not None and horizon_action.delta_beta_gp != 0.0:
            beta = _clip(beta + horizon_action.delta_beta_gp, 0.0, 1.0)
        return self.gp_trust.blended_dob(), scale * beta

    def predict_delayed_state(
        self, x_obs: np.ndarray, u_held: np.ndarray, dt: float = DT, gp_residual_scale: float = 1.0,
    ) -> np.ndarray:
        from usv_rl.dynamics import USVDynamicModel

        dob, scale = self._residual_options(gp_residual_scale)
        nominal = USVDynamicModel(dt=dt, rk4_substeps=RK4_SUBSTEPS, params=self.hydro)
        x_in = self.observer_state(x_obs)
        x_nom = nominal.forward(x_in, u_held)
        if dob is not None and dob.enabled and dob.config.compensate_delay_prediction and math.isfinite(dt) and dt > 0.0:
            mean = self.gp_step_residual(x_in, u_held) * (dt / DT)
            if scale != 1.0:
                mean *= scale
            x_nom[3:6] += _add_dob_residual(self.gp, mean, dob, float(x_in[2]), dt)
        return x_nom

    def last_stage_residual(self, stage: int = 0) -> np.ndarray:
        """Return a copy of the last residual sent to the native solver at this stage."""
        return self._last_residuals[:, stage].copy()

    def step(
        self,
        state6: np.ndarray,
        path_xypsi: np.ndarray,
        profile_rows: np.ndarray | None,
        anchors: np.ndarray,
        q_pi,
        lambda_pi: float,
        *,
        prev_x: np.ndarray | None = None,
        prev_u: np.ndarray | None = None,
        tick_shift: int = 0,
        smooth_gate: SmoothGateConfig | None = None,
        projection_observer: Callable[[int, int, float], None] | None = None,
        gp_residual_scale: float = 1.0,
        horizon_action: HorizonShapingAction | None = None,
        horizon_config: HorizonShapingConfig | None = None,
    ) -> tuple[np.ndarray, dict[str, Any]]:
        if horizon_config is None:
            horizon_config = self.horizon_config
        dob, scale = self._residual_options(gp_residual_scale, horizon_action)
        if self.monotonic_window and not np.array_equal(path_xypsi, self._progress_path):
            self._progress_path = np.array(path_xypsi, dtype=np.float64, copy=True)
            self._reference_progress = -1
        reference = build_frozen_reference(
            state6, path_xypsi, profile_rows,
            N=N_HORIZON, dt=DT, offset=self.reference_offset, cruise=self.cruise,
            projection_mode=self.projection_mode, lead_s=self.lead_s,
            search_start_index=self._reference_progress,
            search_window_back=self.search_window_back, search_window_ahead=self.search_window_ahead,
            return_nearest=self.monotonic_window,
            return_path_tangent=True,
            projection_observer=projection_observer,
            horizon_action=horizon_action, horizon_config=horizon_config,
        )
        if self.monotonic_window:
            ref, nearest, chi_path = reference
        else:
            ref, chi_path = reference
            nearest = -1
        solve_kwargs = {}
        if self._solver_accepts_path_tangent:
            solve_kwargs["chi_path"] = chi_path if self.decouple_path_tangent else None
        anchor = np.asarray(anchors, dtype=np.float64).reshape(2)
        x_guess, u_guess, resid, ood_count, stage0_std_rms = build_gp_rollout_guess(
            np.asarray(state6, dtype=np.float64), ref, anchor, self.hydro, self.gp,
            prev_x=prev_x, prev_u=prev_u, tick_shift=int(tick_shift),
            dt=DT, t_min=self.t_min, t_max=self.t_max, dt_max=self.dt_max,
            gp_predict=self.gp_predict, return_eval=True, dob=dob, return_stage0_std=True,
            gp_residual_scale=scale, horizon_action=horizon_action, horizon_config=horizon_config,
            symmetrize_z2=self.symmetrize_z2, smooth_ood=self.smooth_ood,
            smooth_ood_inner_ratio=self.smooth_ood_inner_ratio,
        )
        gate_weight = (1.0 if smooth_gate is None else
                       compute_smooth_gate_weight(state6, ref, stage0_std_rms, smooth_gate))
        effective_lambda_pi = lambda_pi * gate_weight
        has_weight_override = (
            horizon_action is not None
            and (
                horizon_action.q_ct is not None
                or horizon_action.q_psi is not None
                or horizon_action.rd is not None
            )
        )
        if has_weight_override:
            q_arr = self.solver.base_Q.copy()
            rd_arr = self.solver.base_Rd.copy()
            if horizon_action.q_ct is not None:
                q_arr[1] = float(horizon_action.q_ct)
            if horizon_action.q_psi is not None:
                q_arr[2] = float(horizon_action.q_psi)
            if horizon_action.rd is not None:
                rd_arr[:] = float(horizon_action.rd)
            self.solver.update_cost_weights(Q=q_arr, Rd=rd_arr)
            self._weights_overridden = True
        elif getattr(self, "_weights_overridden", False):
            self.solver.reset_cost_weights()
            self._weights_overridden = False
        u0, solve_ms = self.solver.solve(state6, ref, resid, q_pi, effective_lambda_pi, **solve_kwargs)
        pred_x, pred_u = self.solver.get_prediction()
        rti_passes = 1
        local_approx_diff = 0.0
        ch_diff = (0.0, 0.0, 0.0)
        delta_norm = 0.0
        if self.gp_rti_max_passes >= 2:
            resid_2, ood_2 = evaluate_gp_horizon_with_ood(
                self.gp, pred_x, pred_u, self.gp_predict,
                symmetrize_z2=self.symmetrize_z2, smooth_ood=self.smooth_ood,
                smooth_ood_inner_ratio=self.smooth_ood_inner_ratio, dob=dob, gp_residual_scale=scale,
                horizon_action=horizon_action, horizon_config=horizon_config,
            )
            local_approx_diff, ch_diff, delta_norm = compute_same_basis_residual_diff(resid, resid_2)
            if local_approx_diff > self.gp_rti_relinearize_tol:
                self.solver.relinearize_candidate()
                u0, solve_ms_2 = self.solver.solve(
                    state6, ref, resid_2, q_pi, effective_lambda_pi, **solve_kwargs,
                )
                pred_x, pred_u = self.solver.get_prediction()
                resid, ood_count = resid_2, ood_2
                solve_ms += solve_ms_2
                rti_passes = 2
        self._last_residuals = resid.copy()
        self._pending = {"x": x_guess, "u": u_guess, "u0": u0}
        self._reference_progress = max(self._reference_progress, nearest)
        info = {
            "reference": ref,
            "path_tangent": chi_path,
            "rollout_x": x_guess,
            "rollout_u": u_guess,
            "pred_x": pred_x,
            "pred_u": pred_u,
            "residuals": resid,
            "solver_ms": solve_ms,
            "gp_ood_stage_count": ood_count,
            "gp_stage0_std_rms": stage0_std_rms,
            "smooth_gate_weight": gate_weight,
            "lambda_pi_effective": effective_lambda_pi,
            "gp_rti_passes": rti_passes,
            "gp_local_approx_diff": local_approx_diff,
            "gp_local_approx_channel_diff": ch_diff,
            "gp_local_approx_norm_diff": delta_norm,
        }
        if self.gp_trust is not None:
            info.update(gp_trust_beta=self.gp_trust.beta_gp, gp_trust_score=self.gp_trust.score,
                        gp_trust_d2=self.gp_trust.last_d2)
        return u0, info

    def commit(self, executed_anchor) -> None:
        """求解成功后提交：左移热启动链，并把执行推力写成新 anchor。"""
        self.solver.accept(executed_anchor)
        self.last_committed_anchor = np.asarray(executed_anchor, dtype=np.float64).reshape(2).copy()
        self._pending = None

    def reset_warmstart(self) -> None:
        self.solver.reset_warmstart()
        self._pending = None
        self.last_committed_anchor.fill(0.0)
        self._reference_progress = -1
        self._progress_path = None
        self._last_residuals.fill(0.0)
        if self.dob is not None and self.dob.enabled:
            self.dob.reset()
        if self.gp_trust is not None:
            self.gp_trust.reset()


def load_pooled_gp(pooled_snapshot: Path):
    """加载冻结 GP（需要 scipy）。"""
    from gp_model import MultiChannelSparseGP

    return MultiChannelSparseGP.load(Path(pooled_snapshot))
