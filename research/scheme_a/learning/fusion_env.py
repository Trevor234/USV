#!/usr/bin/env python3
"""融合闭环 Gymnasium 环境（P5.4）——PPO 在真实融合环里训练。

参考生成、观测、跟踪奖励和成功判据复用 `UsvTrackingEnv`。
可选的 r_qpi_u0 惩罚衡量策略提议与实际执行推力的差异。每步执行链路：

    action ∈ [-1,1]² → q_pi = 25·a
    → FusionController.step(state, path, profile, anchor=上一拍执行推力, q_pi, λπ)
      → [build_frozen_reference + GP rollout + GP residual]  → C ABI 求解器
    → 求解器给出的 u0 经速率限制/幅值限制后**实际执行**
    → 用执行推力推进动力学，再按父类口径算奖励/终止

`prev_thrust` 存的是**执行**推力（与部署侧的 confirmed executed thrust 同义），
因此 `obs_prev_thrust_timing="post_update"` 的语义成立。

求解器不可用时不静默降级：构造即失败（没有可信求解器就不该产生训练数据）。
"""
from __future__ import annotations

from dataclasses import asdict, replace
import json
from pathlib import Path
from typing import Any

import gymnasium as gym
import numpy as np
from gymnasium import spaces

from fusion_controller import SmoothGateConfig, WorldFrameDOB, WorldFrameDOBConfig
from ppo_proposal_node import (
    advance_progress, compose_observation_scheme_a, forward_nominal_rk4, reference_arcs_and_curvature,
)
from usv_rl.dynamics import HydroParams
from usv_rl.observation import apply_thrust_limits

# usv_rl 不依赖 scheme A 目录；这里按需延迟导入，便于仅训练方案C时无该目录
_FUSION_IMPORTS: dict[str, Any] = {}


def _fusion_modules():
    if not _FUSION_IMPORTS:
        from fusion_controller import FusionController, load_pooled_gp
        from fusion_solver import FusionSolver

        _FUSION_IMPORTS.update(
            FusionController=FusionController,
            FusionSolver=FusionSolver,
            load_pooled_gp=load_pooled_gp,
        )
    return _FUSION_IMPORTS


class FusionTrackingEnv(gym.Env):
    """以生产融合求解器为执行器、以 `UsvTrackingEnv` 为语义基线的训练环境。"""

    metadata = {"render_modes": []}

    def __init__(
        self,
        *,
        contract_path: Path,
        gp_snapshot: Path,
        lambda_pi: float = 0.005,
        solver_lib: str | None = None,
        thrust_scale_n: float = 25.0,
        r_qpi_u0: float = 0.0,
        one_tick_delay: bool = False,
        symmetrize_z2: bool = False,
        smooth_ood: bool = False,
        dob_enabled: bool = False,
        dob_pole_force: float = 0.80,
        dob_pole_moment: float = 0.86,
        dob_filter_velocity: bool = True,
        wrench_levels: tuple[str, ...] = ("W0",),
        noise_levels: tuple[str, ...] = ("N0",),
        smooth_gate_enabled: bool = False,
        smooth_gate_config: dict | SmoothGateConfig | None = None,
        **env_kwargs: Any,
    ) -> None:
        super().__init__()
        self.r_qpi_u0 = float(r_qpi_u0)
        if not np.isfinite(self.r_qpi_u0) or self.r_qpi_u0 < 0.0:
            raise ValueError("r_qpi_u0 must be finite and nonnegative")
        from usv_rl.envs.usv_tracking_env import UsvTrackingEnv

        # 组合而非继承：父类的 step() 是"策略直接给推力"，语义不同，覆写整段更清晰；
        # reset/_get_obs/_ct_geometry/_info/_check_done/_sample_reference 直接复用。
        self._base = UsvTrackingEnv(**env_kwargs)
        self.dt = self._base.dt
        self.t_max_thrust = float(thrust_scale_n)
        self.d_t_max = self._base.d_t_max
        self.lambda_pi = float(lambda_pi)
        self.gp_snapshot = Path(gp_snapshot)
        self.contract_path = Path(contract_path)
        self.observation_space = self._base.observation_space
        self.action_space = spaces.Box(-1.0, 1.0, (2,), np.float32)
        self.one_tick_delay = one_tick_delay
        self.wrench_levels = tuple(wrench_levels)
        self.noise_levels = tuple(noise_levels)
        self._transition_profiles = (one_tick_delay or self.wrench_levels != ("W0",)
                                     or self.noise_levels != ("N0",))
        if self._transition_profiles:
            from eval_robustness_ablation import NOISE_PRESETS, WRENCH_PRESETS

            if not self.wrench_levels or any(level not in WRENCH_PRESETS for level in self.wrench_levels):
                raise ValueError("wrench_levels must contain known wrench presets")
            if not self.noise_levels or any(level not in NOISE_PRESETS for level in self.noise_levels):
                raise ValueError("noise_levels must contain known navigation noise presets")
        self._gate_kwargs = {}
        if smooth_gate_enabled:
            config = (smooth_gate_config if isinstance(smooth_gate_config, SmoothGateConfig)
                      else SmoothGateConfig(**(smooth_gate_config or {})))
            self._gate_kwargs["smooth_gate"] = replace(config, enabled=True)

        contract_doc = json.loads(self.contract_path.read_text(encoding="utf-8"))
        projection_mode = contract_doc.get("reference_projection_mode", "discrete_offset")
        if projection_mode not in ("discrete_offset", "polyline_time"):
            raise ValueError(f"invalid contract reference_projection_mode: {projection_mode!r}")
        lead_s = None
        if "reference_lead_s" in contract_doc:
            lead = contract_doc["reference_lead_s"]
            if type(lead) not in (int, float) or not 0.0 <= lead <= 2.0:
                raise ValueError("contract reference_lead_s must be a finite number in [0, 2]")
            lead_s = float(lead)
        from fusion_controller import reference_window_options

        monotonic_window, window_back, window_ahead = reference_window_options(contract_doc)
        hydro_doc = contract_doc["hydro"]
        self.base_hydro = HydroParams(
            **{k: float(v) for k, v in hydro_doc.items() if k in _hydro_keys()}
        )
        self._nominal_hydro = asdict(self.base_hydro)
        self.dob = WorldFrameDOB(self.base_hydro, WorldFrameDOBConfig(
            enabled=True, pole_force=dob_pole_force, pole_moment=dob_pole_moment,
            filter_velocity_for_mpc=dob_filter_velocity,
        )) if dob_enabled else None
        self._base.base_hydro = self.base_hydro
        self._base.model.params = self.base_hydro
        self._base.cost_params = replace(
            self._base.cost_params, ff_xu=self.base_hydro.Xu, ff_xuu=self.base_hydro.Xuu,
        )
        mods = _fusion_modules()
        self.solver = mods["FusionSolver"].from_contract(self.contract_path, lib_path=solver_lib)
        self.gp = mods["load_pooled_gp"](self.gp_snapshot)
        self.controller = mods["FusionController"](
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
            symmetrize_z2=symmetrize_z2, smooth_ood=smooth_ood, dob=self.dob,
        )
        self._prev_x: np.ndarray | None = None
        self._prev_u: np.ndarray | None = None
        self._prev_cmd_tick: int | None = None
        self._last_solver_ms = 0.0
        self._last_q_pi = np.zeros(2)
        self._last_u0 = np.zeros(2)
        self._last_ood = 0

    # 代理父类属性/方法，保证外部（callbacks、测试）按 UsvTrackingEnv 用
    def __getattr__(self, name: str) -> Any:
        base = self.__dict__.get("_base")
        if base is None:
            raise AttributeError(name)
        return getattr(base, name)

    # ------------------------------------------------------------------
    def reset(self, *, seed: int | None = None, options: dict[str, Any] | None = None):
        base = self._base
        base.reset(seed=seed, options=options)
        self.controller.reset_warmstart()
        # 融合闭环的 anchor 从零开始（与受控仿真首拍一致）
        self._base.prev_thrust = np.zeros(2)
        self._prev_x = None
        self._prev_u = None
        self._prev_cmd_tick = None
        self._u_held = np.zeros(2)
        self._prev_obs = self._prev_gp_res = None
        self._prev_executed = np.zeros(2)
        self._wrench = self._noise = None
        self._wrench_level, self._noise_level = "W0", "N0"
        if self._transition_profiles:
            from eval_robustness_ablation import ExternalWrenchProfile, NavigationNoiseModel

            self._wrench_level = str(base._rng.choice(self.wrench_levels))
            self._noise_level = str(base._rng.choice(self.noise_levels))
            ep_seed = seed if seed is not None else int(base._rng.integers(2**31 - 1))
            self._wrench = ExternalWrenchProfile.from_preset(self._wrench_level, ep_seed)
            self._noise = NavigationNoiseModel.from_preset(self._noise_level, ep_seed, base.max_steps + 2)
        self._x_obs = self._observe_plant()
        if self.one_tick_delay:
            self._policy_prog_idx = 0
            ref = base.reference
            self._policy_arcs, self._policy_kappas = reference_arcs_and_curvature(
                ref.xs, ref.ys, ref.v_ref, ref.r_ref,
            )
            self._target_state = self.controller.predict_delayed_state(self._x_obs, self._u_held, self.dt)
        obs = self._policy_observation()
        info = base._info(0.0)
        info["ds_prog"] = 0.0
        return obs, info

    def _observe_plant(self) -> np.ndarray:
        base = self._base
        return (base.state.copy() if self._noise_level == "N0"
                else self._noise.corrupt(base.state, base.step_count))

    def _policy_observation(self) -> np.ndarray:
        base = self._base
        if not self.one_tick_delay:
            if self._noise_level == "N0":
                return base._get_obs()
            state = base.state
            try:
                base.state = self._x_obs
                return base._get_obs()
            finally:
                base.state = state
        # Deployment composes PPO observations from nominal RK4. The NMPC
        # target is cached separately with the controller's GP/ESO correction.
        state = forward_nominal_rk4(self._x_obs, self._u_held, self.dt, self._nominal_hydro)
        ref = base.reference
        self._policy_prog_idx = advance_progress(
            ref.xs, ref.ys, state[0], state[1], self._policy_prog_idx,
        )
        return compose_observation_scheme_a(
            state, ref.xs, ref.ys, ref.psis, self._policy_kappas, ref.v_ref, ref.r_ref,
            self._policy_arcs, self._policy_prog_idx, self._u_held, lookahead=base.lookahead,
        )

    # ------------------------------------------------------------------
    def step(self, action: np.ndarray):
        base = self._base
        a = np.clip(np.asarray(action, dtype=np.float64), -1.0, 1.0)
        q_pi = a * self.t_max_thrust
        ref = base.reference
        path = np.column_stack([ref.xs, ref.ys, ref.psis])
        profile = np.column_stack([ref.v_ref, np.zeros_like(ref.v_ref), ref.r_ref, ref.t])

        tick = int(base.step_count)
        tick_shift = 0 if self._prev_cmd_tick is None else tick - self._prev_cmd_tick
        held = self._u_held if self.one_tick_delay else base.prev_thrust
        target = self._target_state if self.one_tick_delay else (
            base.state if self._noise_level == "N0" else self._x_obs
        )
        if self.dob is not None:
            if not self.one_tick_delay:
                target = self.controller.observer_state(target)
            self._prev_gp_res = self.controller.observer_gp_residual(self._x_obs, held)
        u0, diag = self.controller.step(
            target, path, profile, held, q_pi, self.lambda_pi,
            prev_x=self._prev_x, prev_u=self._prev_u, tick_shift=tick_shift, **self._gate_kwargs,
        )
        # 执行层：幅值 + 变化率限制（与部署/受控仿真一致）
        if self.one_tick_delay:
            u_next, _ = apply_thrust_limits(held, u0, self.t_max_thrust, self.d_t_max, self.dt)
        else:
            max_delta = self.d_t_max * self.dt
            u_next = np.clip(
                held + np.clip(u0 - held, -max_delta, max_delta),
                -self.t_max_thrust, self.t_max_thrust,
            )
        applied = held if self.one_tick_delay else u_next
        if self.one_tick_delay:
            self._commit_step(u_next, diag, tick)
        if self._wrench is None:
            base.state = base.model.forward(base.state, applied)
        else:
            from eval_robustness_ablation import forward_with_wrench

            base.state = forward_with_wrench(base.model, base.state, applied, self._wrench, t0_s=tick * self.dt)
        base.step_count += 1
        prev_s = base.traveled_s
        base._update_progress()
        ds_prog = base.traveled_s - prev_s

        if self.one_tick_delay:
            base.prev_thrust = self._prev_executed
        reward = base._reward(applied, ds_prog)
        base._episode_max_ct = max(base._episode_max_ct, abs(base._last_e_ct))
        terminated, truncated, reason = base._check_done()
        if terminated:
            reward += base.success_bonus if reason == "success" else -base.failure_penalty
        qpi_pen = 0.0
        if self.r_qpi_u0 > 0.0:
            qpi_pen = base.cost_params.reward_scale * self.r_qpi_u0 * float(np.sum(np.square(q_pi - u_next)))
            reward -= qpi_pen
        base.prev_thrust = u_next

        if not self.one_tick_delay:
            self._commit_step(u_next, diag, tick)
        self._last_solver_ms = float(diag.get("solver_ms", 0.0))
        self._last_q_pi = np.asarray(q_pi, dtype=np.float64).copy()
        self._last_u0 = np.asarray(u0, dtype=np.float64).copy()
        self._last_ood = int(diag.get("gp_ood_stage_count", 0) or 0)

        info = base._info(ds_prog, reason=reason)
        info["applied_thrust"] = applied.copy()
        info["q_pi"] = self._last_q_pi
        info["q_pi_penalty"] = qpi_pen
        info["u0"] = self._last_u0
        info["solver_ms"] = self._last_solver_ms
        info["gp_ood_stage_count"] = self._last_ood
        x_obs_next = self._observe_plant()
        self._prev_obs, self._prev_executed = self._x_obs, applied
        if self.dob is not None:
            if not self.one_tick_delay:
                self._prev_gp_res = self.controller.observer_gp_residual(self._prev_obs, applied)
            if not self.dob.update(self._prev_obs, applied, x_obs_next, self._prev_gp_res, self.dt):
                self.dob.reset()
        self._x_obs = x_obs_next
        self._u_held = u_next
        if self.one_tick_delay:
            self._target_state = self.controller.predict_delayed_state(x_obs_next, u_next, self.dt)
            info["next_thrust"] = u_next.copy()
        if self._transition_profiles:
            info.update(wrench_level=self._wrench_level, noise_level=self._noise_level)
        if self._gate_kwargs:
            for key in ("smooth_gate_weight", "lambda_pi_effective", "gp_stage0_std_rms"):
                info[key] = diag[key]
        return self._policy_observation(), reward, terminated, truncated, info

    def _commit_step(self, u_next: np.ndarray, diag: dict, tick: int) -> None:
        prev_x = diag.get("pred_x", diag.get("rollout_x"))
        prev_u = diag.get("pred_u", diag.get("rollout_u"))
        self._prev_x = np.array(prev_x, dtype=np.float64) if prev_x is not None else None
        self._prev_u = np.array(prev_u, dtype=np.float64) if prev_u is not None else None
        self._prev_cmd_tick = tick
        # 求解成功后提交热启动链（失败时 controller.step 已抛，不会走到这里）
        try:
            self.controller.commit(u_next)
        except Exception:
            self._prev_x = None
            self._prev_u = None
            self._prev_cmd_tick = None
            self.controller.reset_warmstart()

    # ------------------------------------------------------------------
    def close(self) -> None:
        try:
            self.solver.close()
        finally:
            self._base.close()


def _hydro_keys() -> tuple[str, ...]:
    return ("mass", "Iz", "xg", "d_thruster", "Xu_dot", "Yv_dot", "Yr_dot", "Nv_dot",
            "Nr_dot", "Xu", "Yv", "Yr", "Nv", "Nr", "Xuu", "Yvv", "Yrr", "Nvv", "Nrr")


def make_fusion_env(env_cfg: dict, seed: int, *, contract_path: Path, gp_snapshot: Path,
                    lambda_pi: float = 0.005, solver_lib: str | None = None,
                    r_qpi_u0: float = 0.0, **fusion_options):
    """工厂：供 `usv_rl.train` 在 FUSION_ENV=1 时替换 `gym.make`。"""
    from stable_baselines3.common.monitor import Monitor

    def _init():
        env = FusionTrackingEnv(
            contract_path=contract_path, gp_snapshot=gp_snapshot,
            lambda_pi=lambda_pi, solver_lib=solver_lib, r_qpi_u0=r_qpi_u0, **{**env_cfg, **fusion_options},
        )
        env.reset(seed=seed)
        return Monitor(env)

    return _init
