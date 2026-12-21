#!/usr/bin/env python3
"""Train Route B (v10 / v10.1 / v10.2 Tier 1) Safe-Box Dynamic NMPC Weight-Modulation Z2-Equivariant PPO."""
from __future__ import annotations

import os

for _var in (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "BLIS_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    "NUMEXPR_NUM_THREADS",
):
    os.environ[_var] = "1"

import argparse
from contextlib import ExitStack
from dataclasses import asdict
import json
import math
from pathlib import Path
import time
from typing import Any

import numpy as np
import torch
from stable_baselines3 import PPO
from stable_baselines3.common.callbacks import BaseCallback
from stable_baselines3.common.monitor import Monitor
from stable_baselines3.common.vec_env import DummyVecEnv, SubprocVecEnv

from probe_route_b_weight_pareto import HW_CONDITIONS, VAL_SCHEDULE
from route_b_weight_ppo import (
    ACTION_PARITY_BY_MODE,
    MODE_PURE_4D,
    OBS_PRIV_DIM,
    ROUTE_B_MODES,
    EquivariantRouteBPolicy,
    RouteBFusionEnv,
    RouteBPolicySnapshot,
    SymmetricVecNormalizeV4,
    Tier1RouteBPPO,
    WeightBoxConfig,
    export_route_b_policy_snapshot,
)

THIS_DIR = Path(__file__).resolve().parent
DEFAULT_OUT_ROOT = THIS_DIR.parents[2] / "build" / "rl_models_v10_routeb"

# Stratified Tier-1 training mix: mild emphasis on negative mismatch (40/30/30) and harsh R5 (35/25/20/20).
TIER1_MISMATCH_BUCKETS: tuple[str, ...] = (
    "negative", "negative", "negative", "negative",
    "nominal", "nominal", "nominal",
    "positive", "positive", "positive",
)
TIER1_REGIMES: tuple[str, ...] = (
    ("R0_clean",) * 4
    + ("R3_noise",) * 4
    + ("R4_wave_med",) * 5
    + ("R5_combined_harsh",) * 7
)

# Balanced 24-episode non-test validation panel (disjoint from 648 final_test):
# Covers ALL 6 maneuvers (4 episodes each: straight, left_turn, right_turn, s_turn,
# rate_limited_thrust_step, speed_transition) x 3 mismatch buckets x {W0_N0, W0_N2, W2_N2},
# explicitly including speed_transition & rate_limited_thrust_step under W2_N2!
VAL_SCHEDULE_V2: list[tuple[str, str, str, int]] = [
    # W0_N0 (6 episodes: 1 per maneuver)
    ("nominal",  "W0", "N0", 9103),  # straight
    ("negative", "W0", "N0", 9107),  # left_turn
    ("positive", "W0", "N0", 9100),  # right_turn
    ("nominal",  "W0", "N0", 9101),  # s_turn
    ("negative", "W0", "N0", 9102),  # rate_limited_thrust_step
    ("positive", "W0", "N0", 9129),  # speed_transition
    # W0_N2 (6 episodes: 1 per maneuver)
    ("negative", "W0", "N2", 9104),  # straight
    ("positive", "W0", "N2", 9108),  # left_turn
    ("nominal",  "W0", "N2", 9105),  # right_turn
    ("negative", "W0", "N2", 9106),  # s_turn
    ("positive", "W0", "N2", 9110),  # rate_limited_thrust_step
    ("nominal",  "W0", "N2", 9136),  # speed_transition
    # W2_N2 (12 episodes: 2 per maneuver, balanced across nominal/negative/positive)
    ("nominal",  "W2", "N2", 9109),  # straight
    ("negative", "W2", "N2", 9112),  # straight
    ("positive", "W2", "N2", 9121),  # left_turn
    ("negative", "W2", "N2", 9126),  # left_turn
    ("nominal",  "W2", "N2", 9111),  # right_turn
    ("positive", "W2", "N2", 9116),  # right_turn
    ("negative", "W2", "N2", 9113),  # s_turn
    ("positive", "W2", "N2", 9114),  # s_turn
    ("nominal",  "W2", "N2", 9128),  # rate_limited_thrust_step
    ("negative", "W2", "N2", 9131),  # rate_limited_thrust_step
    ("nominal",  "W2", "N2", 9149),  # speed_transition
    ("negative", "W2", "N2", 9150),  # speed_transition
]


def resolve_contract_path(cli_path: Path | None = None) -> Path:
    """Resolve contract JSON via CLI, env var, or worktree relative path."""
    candidates: list[Path] = []
    if cli_path is not None:
        candidates.append(Path(cli_path))
    env_p = os.environ.get("USV_CONTRACT_PATH")
    if env_p:
        candidates.append(Path(env_p))
    candidates.extend([
        THIS_DIR / "assets" / "contract_controlled_sim_energy_v2.json",
        THIS_DIR.parents[2] / "assets" / "contract_controlled_sim_energy_v2.json",
        THIS_DIR.parents[1] / "src" / "usv_research_safety_cpp" / "model" / "contract_controlled_sim_energy_v2.json",
    ])
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    from calibrate_phase_b import E2_V2
    return Path(E2_V2)


def resolve_gp_snapshot_path(cli_path: Path | None = None) -> Path:
    """Resolve pooled GP snapshot JSON via CLI, env var, or default path."""
    candidates: list[Path] = []
    if cli_path is not None:
        candidates.append(Path(cli_path))
    env_p = os.environ.get("USV_GP_SNAPSHOT")
    if env_p:
        candidates.append(Path(env_p))
    candidates.extend([
        THIS_DIR / "assets" / "gp_snapshot_pooled.json",
        THIS_DIR.parents[2] / "assets" / "gp_snapshot_pooled.json",
    ])
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    from eval_robustness_ablation import GP_POOLED
    return Path(GP_POOLED)


def linear_floor_schedule(initial_lr: float, floor_frac: float = 0.1, warmup_frac: float = 0.0):
    init = float(initial_lr)
    floor = float(floor_frac)
    warmup = float(warmup_frac)

    def _schedule(progress_remaining: float) -> float:
        prog = 1.0 - float(progress_remaining)
        if warmup > 0.0 and prog < warmup:
            return init * (0.25 + 0.75 * (prog / warmup))
        return init * max(floor, float(progress_remaining))

    return _schedule


def cosine_warmup_schedule(initial_lr: float, floor_frac: float = 0.02, warmup_frac: float = 0.05):
    init = float(initial_lr)
    floor = float(floor_frac)
    warmup = float(warmup_frac)

    def _schedule(progress_remaining: float) -> float:
        prog = min(1.0, max(0.0, 1.0 - float(progress_remaining)))
        if warmup > 0.0 and prog < warmup:
            return init * (0.20 + 0.80 * (prog / warmup))
        decay_prog = (prog - warmup) / max(1e-9, 1.0 - warmup)
        cos_fac = 0.5 * (1.0 + math.cos(math.pi * min(1.0, max(0.0, decay_prog))))
        return init * (floor + (1.0 - floor) * cos_fac)

    return _schedule


def make_route_b_env(
    seed: int,
    rank: int = 0,
    *,
    contract_path: Path,
    gp_snapshot: Path,
    eval_schedule: list[tuple[str, str, str, int]] | None = None,
    **env_kwargs,
):
    def _init():
        env = RouteBFusionEnv(
            contract_path=contract_path,
            gp_snapshot=gp_snapshot,
            eval_schedule=eval_schedule,
            **env_kwargs,
        )
        env.reset(seed=seed + rank)
        return Monitor(env)

    return _init


def evaluate_route_b_panel_parallel(
    eval_vec: SymmetricVecNormalizeV4,
    model=None,
    *,
    const_action: np.ndarray | None = None,
    hw_names: tuple[str, ...] = ("ideal", "combined_hw"),
    use_3tier_buckets: bool = False,
    episodes_per_env: int = 1,
    robust_tail_guard: bool = False,
) -> dict[str, Any]:
    """Evaluate all validation panel episodes across eval_vec workers (supports multi-wave workers)."""
    eval_vec.training = False
    eval_vec.norm_reward = False
    n_envs = int(eval_vec.num_envs)
    ep_per_env = max(1, int(episodes_per_env))

    by_hw: dict[str, Any] = {}
    by_hw_regime: dict[str, dict[str, Any]] = {}
    weight_trace_by_slice: dict[str, dict[str, float]] = {}
    bucket_step_rewards: dict[tuple[str, str, Any], list[float]] = {}

    dt_s = float(eval_vec.get_attr("dt", indices=0)[0])

    for hw_name in hw_names:
        eval_vec.env_method("set_forced_hw", HW_CONDITIONS[hw_name])
        eval_vec.env_method("reset_eval_cycle")
        ep_rows: list[dict[str, Any]] = []

        for _wave in range(ep_per_env):
            obs = eval_vec.reset()
            finished = [False] * n_envs
            ct2 = [[] for _ in range(n_envs)]
            u_hist = [[] for _ in range(n_envs)]
            qct_hist = [[] for _ in range(n_envs)]
            qpsi_hist = [[] for _ in range(n_envs)]
            rd_hist = [[] for _ in range(n_envs)]
            rho_hist = [[] for _ in range(n_envs)]
            rew_sum = [0.0] * n_envs
            prog_last = [0.0] * n_envs
            fail_cnt = [0] * n_envs
            reg_label = [""] * n_envs

            while not all(finished):
                if model is not None:
                    actions, _ = model.predict(obs, deterministic=True)
                else:
                    assert const_action is not None
                    actions = np.repeat(const_action[None, :], n_envs, axis=0)
                obs, rewards, dones, infos = eval_vec.step(actions)
                for i in range(n_envs):
                    if finished[i]:
                        continue
                    info = infos[i]
                    raw_r = float(info.get("raw_reward", rewards[i]))
                    rew_sum[i] += raw_r
                    ct2[i].append(float(info["e_ct"]) ** 2)
                    u_hist[i].append(np.asarray(info["u_applied"], dtype=np.float64))
                    qct_hist[i].append(float(info["q_ct"]))
                    qpsi_hist[i].append(float(info["q_psi"]))
                    rd_hist[i].append(float(info["rd"]))
                    rho_hist[i].append(float(info["rho_eso"]))
                    prog_last[i] = float(info.get("traveled_s", prog_last[i]))
                    fail_cnt[i] += int(not info.get("solver_ok", True))
                    reg_label[i] = f"{info['wrench_level']}_{info['noise_level']}"
                    hw_key: Any = (
                        int(info.get("hw_tier", int(bool(info["hw_dr_active"]))))
                        if use_3tier_buckets
                        else bool(info["hw_dr_active"])
                    )
                    bkey = (str(info["wrench_level"]), str(info["noise_level"]), hw_key)
                    bucket_step_rewards.setdefault(bkey, []).append(raw_r)
                    if dones[i]:
                        finished[i] = True

            for i in range(n_envs):
                u_mat = np.asarray(u_hist[i], dtype=np.float64)
                du = np.diff(u_mat, axis=0) if len(u_mat) >= 2 else np.zeros((1, 2))
                ddu = np.diff(du, axis=0) if len(du) >= 2 else np.zeros((1, 2))
                tv_n = float(np.mean(0.5 * np.sum(np.abs(du), axis=1)))
                jerk_n = float(np.mean(0.5 * np.sum(np.abs(ddu), axis=1)))
                e_per_m = float(np.sum(np.square(u_mat)) * dt_s) / max(prog_last[i], 1.0)
                ep_rows.append(
                    {
                        "regime": reg_label[i],
                        "cte_mm": float(np.sqrt(np.mean(ct2[i])) * 1000.0),
                        "peak_mm": float(np.sqrt(np.max(ct2[i])) * 1000.0),
                        "tv_n": tv_n,
                        "jerk_n": jerk_n,
                        "e_per_m": e_per_m,
                        "progress_m": prog_last[i],
                        "raw_reward": rew_sum[i],
                        "solver_failures": fail_cnt[i],
                        "q_ct_mean": float(np.mean(qct_hist[i])),
                        "q_psi_mean": float(np.mean(qpsi_hist[i])),
                        "rd_mean": float(np.mean(rd_hist[i])),
                        "rho_mean": float(np.mean(rho_hist[i])),
                    }
                )

        def _agg(sub: list[dict[str, Any]]) -> dict[str, Any]:
            peaks = [r["peak_mm"] for r in sub]
            return {
                "n": len(sub),
                "cte_mm": float(np.mean([r["cte_mm"] for r in sub])),
                "peak_mm": float(np.mean(peaks)),
                "peak_p95_mm": float(np.percentile(peaks, 95)),
                "peak_max_mm": float(np.max(peaks)),
                "tv_n": float(np.mean([r["tv_n"] for r in sub])),
                "jerk_n": float(np.mean([r["jerk_n"] for r in sub])),
                "e_per_m": float(np.mean([r["e_per_m"] for r in sub])),
                "progress_m": float(np.mean([r["progress_m"] for r in sub])),
                "raw_reward": float(np.mean([r["raw_reward"] for r in sub])),
                "solver_failures": int(sum(r["solver_failures"] for r in sub)),
                "q_ct_mean": float(np.mean([r["q_ct_mean"] for r in sub])),
                "q_psi_mean": float(np.mean([r["q_psi_mean"] for r in sub])),
                "rd_mean": float(np.mean([r["rd_mean"] for r in sub])),
                "rho_mean": float(np.mean([r["rho_mean"] for r in sub])),
            }

        by_hw[hw_name] = _agg(ep_rows)
        by_hw_regime[hw_name] = {}
        for reg in ("W0_N0", "W0_N2", "W2_N2"):
            sub = [r for r in ep_rows if r["regime"] == reg]
            if sub:
                agg_s = _agg(sub)
                by_hw_regime[hw_name][reg] = agg_s
                weight_trace_by_slice[f"{hw_name}:{reg}"] = {
                    "cte_mm": agg_s["cte_mm"],
                    "tv_n": agg_s["tv_n"],
                    "e_per_m": agg_s["e_per_m"],
                    "raw_reward": agg_s["raw_reward"],
                    "q_ct_mean": agg_s["q_ct_mean"],
                    "q_psi_mean": agg_s["q_psi_mean"],
                    "rd_mean": agg_s["rd_mean"],
                    "rho_mean": agg_s["rho_mean"],
                }

    pareto_score = float(np.mean([by_hw[h]["raw_reward"] for h in hw_names]))
    if robust_tail_guard:
        # Penalize catastrophic single-episode peak excursions so a policy with a 900 mm blowup
        # cannot outrank a globally safer checkpoint.
        tail_pen = 0.0
        for h in hw_names:
            pk_cap = 420.0 if h == "ideal" else (620.0 if h in ("odom_delay_1tick", "lag_200ms") else 800.0)
            over_mm = max(0.0, float(by_hw[h]["peak_max_mm"]) - pk_cap)
            tail_pen += 0.05 * over_mm
        pareto_score -= tail_pen / max(1, len(hw_names))
    return {
        "pareto_score": float(pareto_score),
        "by_hw": by_hw,
        "by_hw_regime": by_hw_regime,
        "weight_trace_by_slice": weight_trace_by_slice,
        "_bucket_step_rewards": bucket_step_rewards,
    }


def estimate_bucket_reward_stats(
    eval_vec: SymmetricVecNormalizeV4,
    *,
    mode: str,
    weight_box: WeightBoxConfig,
    hw_names: tuple[str, ...] = ("ideal", "combined_hw"),
    use_3tier_buckets: bool = False,
    episodes_per_env: int = 1,
    scale_clip: tuple[float, float] | None = None,
) -> tuple[dict[tuple[str, str, Any], float], dict[tuple[str, str, Any], float]]:
    """Compute per-(wrench, noise, hw) step-reward mean & std under interior anchor."""
    act_dim = int(ACTION_PARITY_BY_MODE[mode].size)
    anchor_act = np.zeros(act_dim, dtype=np.float32)
    anchor_act[:4] = weight_box.init_weight_action().astype(np.float32)
    res = evaluate_route_b_panel_parallel(
        eval_vec,
        model=None,
        const_action=anchor_act,
        hw_names=hw_names,
        use_3tier_buckets=use_3tier_buckets,
        episodes_per_env=episodes_per_env,
    )
    buckets = res["_bucket_step_rewards"]
    offsets: dict[tuple[str, str, Any], float] = {}
    scales: dict[tuple[str, str, Any], float] = {}
    for k, vals in buckets.items():
        arr = np.asarray(vals, dtype=np.float64)
        offsets[k] = float(np.mean(arr))
        sc = float(max(0.10, np.std(arr)))
        if scale_clip is not None:
            sc = float(min(scale_clip[1], max(scale_clip[0], sc)))
        scales[k] = sc
    hw_keys: tuple[Any, ...] = (0, 1, 2) if use_3tier_buckets else (False, True)
    for hw_k in hw_keys:
        offsets[("W1", "N1", hw_k)] = 0.5 * (
            offsets.get(("W0", "N0", hw_k), 0.0) + offsets.get(("W2", "N2", hw_k), 0.0)
        )
        sc_w1 = float(
            math.sqrt(
                scales.get(("W0", "N0", hw_k), 0.25) * scales.get(("W2", "N2", hw_k), 1.0)
            )
        )
        if scale_clip is not None:
            sc_w1 = float(min(scale_clip[1], max(scale_clip[0], sc_w1)))
        scales[("W1", "N1", hw_k)] = sc_w1
    return offsets, scales


class RouteBTrainCallback(BaseCallback):
    """Anneals log_std/ent_coef, freezes obs_rms cleanly, evaluates, and checkpoints for auto-resume."""

    def __init__(
        self,
        *,
        train_vec: SymmetricVecNormalizeV4,
        eval_vec: SymmetricVecNormalizeV4,
        out_dir: Path,
        mode: str,
        weight_box: WeightBoxConfig,
        total_steps: int,
        eval_freq: int,
        log_std_start: float,
        log_std_end: float,
        seed: int,
        eval_hw_names: tuple[str, ...] = ("ideal", "combined_hw"),
        ent_coef_start: float = 0.0,
        ent_coef_end: float = 0.0,
        obs_rms_freeze_frac: float = 1.0,
        use_3tier_buckets: bool = False,
        episodes_per_env: int = 1,
        robust_tail_guard: bool = False,
        save_latest_ckpt: bool = True,
        initial_best_score: float = -float("inf"),
        initial_history: list[dict[str, Any]] | None = None,
        prior_elapsed_s: float = 0.0,
        t0_monotonic: float | None = None,
    ) -> None:
        super().__init__(verbose=0)
        self.train_vec = train_vec
        self.eval_vec = eval_vec
        self.out_dir = out_dir
        self.mode = mode
        self.weight_box = weight_box
        self.total_steps = int(total_steps)
        self.eval_freq = int(eval_freq)
        self.log_std_start = float(log_std_start)
        self.log_std_end = float(log_std_end)
        self.seed = int(seed)
        self.eval_hw_names = tuple(eval_hw_names)
        self.ent_coef_start = float(ent_coef_start)
        self.ent_coef_end = float(ent_coef_end)
        self.obs_rms_freeze_frac = float(obs_rms_freeze_frac)
        self.use_3tier_buckets = bool(use_3tier_buckets)
        self.episodes_per_env = max(1, int(episodes_per_env))
        self.robust_tail_guard = bool(robust_tail_guard)
        self.save_latest_ckpt = bool(save_latest_ckpt)
        self.best_score = float(initial_best_score)
        self.history: list[dict[str, Any]] = list(initial_history or [])
        self.prior_elapsed_s = float(prior_elapsed_s)
        self._t0 = time.perf_counter() if t0_monotonic is None else float(t0_monotonic)
        self._next_eval = self.eval_freq
        self._logged_freeze = bool(getattr(train_vec, "freeze_obs_rms", False))

    def _on_training_start(self) -> None:
        if self.num_timesteps > 0:
            self._next_eval = ((self.num_timesteps // self.eval_freq) + 1) * self.eval_freq
        else:
            self._next_eval = self.eval_freq

    def _on_rollout_start(self) -> None:
        if self.num_timesteps >= self._next_eval:
            self._run_eval_and_checkpoint()
        frac = min(1.0, max(0.0, self.num_timesteps / max(1, self.total_steps)))
        target_log_std = self.log_std_start + frac * (self.log_std_end - self.log_std_start)
        with torch.no_grad():
            self.model.policy.log_std.clamp_(max=float(target_log_std))
        if self.ent_coef_start > 0.0 or self.ent_coef_end > 0.0:
            self.model.ent_coef = float(
                self.ent_coef_start + frac * (self.ent_coef_end - self.ent_coef_start)
            )
        if self.obs_rms_freeze_frac < 1.0 and frac >= self.obs_rms_freeze_frac:
            if not getattr(self.train_vec, "freeze_obs_rms", False):
                self.train_vec.freeze_obs_rms = True
            if not self._logged_freeze:
                self._logged_freeze = True
                print(
                    f"[step={self.num_timesteps:7d}] Froze SymmetricVecNormalizeV4 obs_rms "
                    f"(frac={frac:.2f} >= {self.obs_rms_freeze_frac:.2f})",
                    flush=True,
                )

    def _on_training_end(self) -> None:
        if self.num_timesteps >= self._next_eval:
            self._run_eval_and_checkpoint()

    def _on_step(self) -> bool:
        return True

    def _save_latest_checkpoint(self) -> None:
        if not self.save_latest_ckpt:
            return
        ckpt_dir = self.out_dir / "latest_ckpt"
        ckpt_dir.mkdir(parents=True, exist_ok=True)
        self.model.save(str(ckpt_dir / "model"))
        self.train_vec.save(str(ckpt_dir / "vecnormalize.pkl"))
        state_doc = {
            "num_timesteps": int(self.num_timesteps),
            "total_steps": int(self.total_steps),
            "seed": int(self.seed),
            "mode": self.mode,
            "best_score": float(self.best_score) if math.isfinite(self.best_score) else None,
            "obs_rms_frozen": bool(getattr(self.train_vec, "freeze_obs_rms", False)),
            "elapsed_s": float(self.prior_elapsed_s + (time.perf_counter() - self._t0)),
            "history": self.history,
        }
        (ckpt_dir / "train_state.json").write_text(
            json.dumps(state_doc, indent=2) + "\n", encoding="utf-8",
        )
        # Also write lightweight live history JSON at out_dir root for mid-run inspection.
        (self.out_dir / "train_history_live.json").write_text(
            json.dumps({"seed": self.seed, "total_steps": self.total_steps, "history": self.history}, indent=2) + "\n",
            encoding="utf-8",
        )

    def _run_eval_and_checkpoint(self) -> None:
        while self._next_eval <= self.num_timesteps:
            self._next_eval += self.eval_freq
        self.eval_vec.obs_rms.mean = self.train_vec.obs_rms.mean.copy()
        self.eval_vec.obs_rms.var = self.train_vec.obs_rms.var.copy()
        self.eval_vec.obs_rms.count = float(self.train_vec.obs_rms.count)

        res = evaluate_route_b_panel_parallel(
            self.eval_vec,
            self.model,
            hw_names=self.eval_hw_names,
            use_3tier_buckets=self.use_3tier_buckets,
            episodes_per_env=self.episodes_per_env,
            robust_tail_guard=self.robust_tail_guard,
        )
        res.pop("_bucket_step_rewards", None)
        res["step"] = int(self.num_timesteps)
        res["log_std"] = [float(x) for x in self.model.policy.log_std.detach().cpu().tolist()]
        res["obs_rms_frozen"] = bool(getattr(self.train_vec, "freeze_obs_rms", False))
        diag = getattr(self.model, "last_train_diag", None)
        if isinstance(diag, dict) and diag:
            res["train_diag"] = dict(diag)
        self.history.append(res)

        hi = res["by_hw"]["ideal"]
        hw = res["by_hw"]["combined_hw"]
        r0 = res["by_hw_regime"]["ideal"]["W0_N0"]
        r3_hw = res["by_hw_regime"]["combined_hw"]["W0_N2"]
        r5_id = res["by_hw_regime"]["ideal"]["W2_N2"]
        r5_hw = res["by_hw_regime"]["combined_hw"]["W2_N2"]
        kl_str = ""
        if isinstance(diag, dict) and diag:
            kl_str = (
                f" | kl={diag.get('approx_kl', 0.0):.4f} cf={diag.get('clip_fraction', 0.0):.3f} "
                f"ev={diag.get('explained_variance', 0.0):+.2f} sat={diag.get('sat_loss', 0.0):.4f}"
            )
        print(
            f"[step={self.num_timesteps:7d}] score={res['pareto_score']:7.2f} | "
            f"ideal={hi['cte_mm']:5.2f}mm (R0={r0['cte_mm']:4.1f} R5={r5_id['cte_mm']:5.1f} tv={hi['tv_n']:.2f}) | "
            f"HW={hw['cte_mm']:5.2f}mm (R3={r3_hw['cte_mm']:4.1f} R5={r5_hw['cte_mm']:5.1f} tv={hw['tv_n']:.2f} E/m={hw['e_per_m']:5.1f}) | "
            f"Qct(R0/HW_R3/HW_R5)={r0['q_ct_mean']:.0f}/{r3_hw['q_ct_mean']:.0f}/{r5_hw['q_ct_mean']:.0f} "
            f"Rd(R0/HW_R3/HW_R5)={r0['rd_mean']:.2f}/{r3_hw['rd_mean']:.2f}/{r5_hw['rd_mean']:.2f}{kl_str}",
            flush=True,
        )
        total_fails = sum(int(v["solver_failures"]) for v in res["by_hw"].values())
        if res["pareto_score"] > self.best_score and total_fails == 0:
            self.best_score = res["pareto_score"]
            best_dir = self.out_dir / "best_pareto"
            best_dir.mkdir(parents=True, exist_ok=True)
            self.model.save(str(best_dir / "model"))
            self.train_vec.save(str(best_dir / "vecnormalize.pkl"))
            export_route_b_policy_snapshot(
                self.model,
                self.train_vec,
                best_dir / "route_b_policy.json",
                mode=self.mode,
                weight_box=self.weight_box,
                metadata={
                    "seed": self.seed,
                    "step": int(self.num_timesteps),
                    "pareto_score": res["pareto_score"],
                    "val_summary": res["by_hw"],
                },
            )
            (best_dir / "eval_report.json").write_text(json.dumps(res, indent=2) + "\n", encoding="utf-8")
        self._save_latest_checkpoint()


def _build_eval_vec(
    *,
    seed: int,
    contract_path: Path,
    gp_snapshot: Path,
    eval_env_kwargs: dict[str, Any],
    eval_vec_mode: str,
    schedule: list[tuple[str, str, str, int]] | None = None,
    episodes_per_env: int = 1,
):
    sched = list(VAL_SCHEDULE if schedule is None else schedule)
    ep_per = max(1, int(episodes_per_env))
    assert len(sched) % ep_per == 0, f"Schedule length {len(sched)} must be divisible by episodes_per_env={ep_per}"
    n_workers = len(sched) // ep_per
    env_fns = [
        make_route_b_env(
            seed * 100 + 99,
            rank=idx,
            contract_path=contract_path,
            gp_snapshot=gp_snapshot,
            eval_schedule=sched[idx * ep_per : (idx + 1) * ep_per],
            **eval_env_kwargs,
        )
        for idx in range(n_workers)
    ]
    use_dummy = (eval_vec_mode == "dummy") or (
        eval_vec_mode == "auto" and (os.cpu_count() or 2) <= 2
    )
    return DummyVecEnv(env_fns) if use_dummy else SubprocVecEnv(env_fns)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--preset",
        choices=("v10", "v10_1", "v10_2_tier1", "v10_2_tier1_b", "v10_3_tier15", "v10_3_tier2"),
        default="v10",
    )
    parser.add_argument("--mode", choices=ROUTE_B_MODES, default=MODE_PURE_4D)
    parser.add_argument("--seed", type=int, default=101)
    parser.add_argument("--total-steps", type=int, default=None)
    parser.add_argument("--n-envs", type=int, default=None)
    parser.add_argument("--n-steps", type=int, default=None)
    parser.add_argument("--batch-size", type=int, default=None)
    parser.add_argument("--n-epochs", type=int, default=None)
    parser.add_argument("--lr", type=float, default=None)
    parser.add_argument("--gamma", type=float, default=0.95)
    parser.add_argument("--gae-lambda", type=float, default=0.90)
    parser.add_argument("--log-std-init", type=float, default=None)
    parser.add_argument("--log-std-end", type=float, default=None)
    parser.add_argument("--eval-freq", type=int, default=None)
    parser.add_argument("--hw-dr-prob", type=float, default=None)
    # Tier-1/2 specific overrides / ablations
    parser.add_argument("--no-privileged-critic", action="store_true", help="Disable 16-D privileged critic")
    parser.add_argument("--cvar-alpha", type=float, default=0.20)
    parser.add_argument("--cvar-tail-weight", type=float, default=None)
    parser.add_argument("--pre-sat-coef", type=float, default=None)
    parser.add_argument("--pre-sat-margin", type=float, default=None)
    parser.add_argument("--target-kl", type=float, default=None)
    parser.add_argument("--clip-range-vf", type=float, default=None)
    parser.add_argument("--ent-coef-start", type=float, default=None)
    parser.add_argument("--ent-coef-end", type=float, default=None)
    parser.add_argument("--obs-rms-freeze-frac", type=float, default=None)
    # Paths & runtime / resume options
    parser.add_argument("--contract-path", type=Path, default=None)
    parser.add_argument("--gp-snapshot", type=Path, default=None)
    parser.add_argument("--eval-vec-mode", choices=("auto", "subproc", "dummy"), default="auto")
    parser.add_argument("--train-vec-mode", choices=("auto", "subproc", "dummy"), default="auto")
    parser.add_argument("--resume-from", type=Path, default=None)
    parser.add_argument("--auto-resume", action="store_true", help="Automatically resume from <out_dir>/latest_ckpt if present")
    parser.add_argument("--out-dir", type=Path, default=None)
    args = parser.parse_args()

    is_v10_3 = args.preset in ("v10_3_tier15", "v10_3_tier2")
    is_tier2 = args.preset == "v10_3_tier2"
    is_tier1 = args.preset in ("v10_2_tier1", "v10_2_tier1_b", "v10_3_tier15", "v10_3_tier2")
    is_tier1_b = args.preset == "v10_2_tier1_b"
    cpu_cnt = max(1, int(os.cpu_count() or 2))

    # Resolve preset-aware defaults while keeping v10, v10_1, v10_2 bit-identical to legacy CLI defaults.
    if is_v10_3:
        n_envs = int(args.n_envs) if args.n_envs is not None else cpu_cnt
        default_n_steps = max(64, int(math.ceil(2048 / n_envs / 64) * 64))
        n_steps = int(args.n_steps) if args.n_steps is not None else default_n_steps
        rollout_size = n_envs * n_steps
        batch_size = int(args.batch_size) if args.batch_size is not None else min(256, rollout_size)
        n_epochs = int(args.n_epochs) if args.n_epochs is not None else 5
        lr = float(args.lr) if args.lr is not None else 3.5e-4
        total_steps = int(args.total_steps) if args.total_steps is not None else 307_200
        log_std_init = float(args.log_std_init) if args.log_std_init is not None else (-0.65 if is_tier2 else -0.55)
        log_std_end = float(args.log_std_end) if args.log_std_end is not None else -1.25
        eval_freq = int(args.eval_freq) if args.eval_freq is not None else 30_720
        hw_dr_prob = float(args.hw_dr_prob) if args.hw_dr_prob is not None else 0.65
        privileged_critic = not bool(args.no_privileged_critic)
        # Unbiased PPO: disable biased step-return CVaR weighting (rely on unbiased env tail hinges + DR).
        cvar_tail_weight = float(args.cvar_tail_weight) if args.cvar_tail_weight is not None else 1.0
        pre_sat_coef = float(args.pre_sat_coef) if args.pre_sat_coef is not None else (0.15 if is_tier2 else 0.35)
        pre_sat_margin = float(args.pre_sat_margin) if args.pre_sat_margin is not None else (1.50 if is_tier2 else 0.80)
        target_kl = float(args.target_kl) if args.target_kl is not None else 0.010
        clip_range_vf = args.clip_range_vf
        ent_coef_start = float(args.ent_coef_start) if args.ent_coef_start is not None else 0.0015
        ent_coef_end = float(args.ent_coef_end) if args.ent_coef_end is not None else 0.0003
        obs_rms_freeze_frac = float(args.obs_rms_freeze_frac) if args.obs_rms_freeze_frac is not None else 0.60
        use_3tier_buckets = True
        obs_version = "v5" if is_tier2 else "v4"
        squash_output = bool(is_tier2)
        eval_schedule_use = VAL_SCHEDULE_V2
        episodes_per_eval_env = 2
        robust_tail_guard = True
        bucket_scale_clip: tuple[float, float] | None = (0.70, 1.80)
    elif is_tier1:
        n_envs = int(args.n_envs) if args.n_envs is not None else cpu_cnt
        default_n_steps = max(64, int(math.ceil(2048 / n_envs / 64) * 64))
        n_steps = int(args.n_steps) if args.n_steps is not None else default_n_steps
        rollout_size = n_envs * n_steps
        batch_size = int(args.batch_size) if args.batch_size is not None else min(256, rollout_size)
        n_epochs = int(args.n_epochs) if args.n_epochs is not None else (5 if is_tier1_b else 6)
        lr = float(args.lr) if args.lr is not None else (3.5e-4 if is_tier1_b else 4.0e-4)
        total_steps = int(args.total_steps) if args.total_steps is not None else 307_200
        log_std_init = float(args.log_std_init) if args.log_std_init is not None else -0.55
        log_std_end = float(args.log_std_end) if args.log_std_end is not None else -1.60
        eval_freq = int(args.eval_freq) if args.eval_freq is not None else 30_720
        hw_dr_prob = float(args.hw_dr_prob) if args.hw_dr_prob is not None else (0.65 if is_tier1_b else 0.70)
        privileged_critic = not bool(args.no_privileged_critic)
        cvar_tail_weight = float(args.cvar_tail_weight) if args.cvar_tail_weight is not None else (1.40 if is_tier1_b else 1.75)
        pre_sat_coef = float(args.pre_sat_coef) if args.pre_sat_coef is not None else 0.02
        pre_sat_margin = float(args.pre_sat_margin) if args.pre_sat_margin is not None else 0.90
        target_kl = float(args.target_kl) if args.target_kl is not None else (0.012 if is_tier1_b else 0.015)
        clip_range_vf = args.clip_range_vf
        ent_coef_start = float(args.ent_coef_start) if args.ent_coef_start is not None else 0.002
        ent_coef_end = float(args.ent_coef_end) if args.ent_coef_end is not None else 0.0005
        obs_rms_freeze_frac = float(args.obs_rms_freeze_frac) if args.obs_rms_freeze_frac is not None else 0.60
        use_3tier_buckets = True
        obs_version = "v4"
        squash_output = False
        eval_schedule_use = VAL_SCHEDULE
        episodes_per_eval_env = 1
        robust_tail_guard = False
        bucket_scale_clip = None
    else:
        n_envs = int(args.n_envs) if args.n_envs is not None else 10
        n_steps = int(args.n_steps) if args.n_steps is not None else 64
        batch_size = int(args.batch_size) if args.batch_size is not None else 160
        n_epochs = int(args.n_epochs) if args.n_epochs is not None else 8
        lr = float(args.lr) if args.lr is not None else 3.0e-4
        total_steps = int(args.total_steps) if args.total_steps is not None else 184_320
        log_std_init = float(args.log_std_init) if args.log_std_init is not None else -0.55
        log_std_end = float(args.log_std_end) if args.log_std_end is not None else -2.0
        eval_freq = int(args.eval_freq) if args.eval_freq is not None else 35_840
        hw_dr_prob = float(args.hw_dr_prob) if args.hw_dr_prob is not None else 0.50
        privileged_critic = False
        cvar_tail_weight = float(args.cvar_tail_weight) if args.cvar_tail_weight is not None else 1.0
        pre_sat_coef = float(args.pre_sat_coef) if args.pre_sat_coef is not None else 0.0
        pre_sat_margin = float(args.pre_sat_margin) if args.pre_sat_margin is not None else 0.90
        target_kl = args.target_kl
        clip_range_vf = args.clip_range_vf
        ent_coef_start = float(args.ent_coef_start) if args.ent_coef_start is not None else 0.0
        ent_coef_end = float(args.ent_coef_end) if args.ent_coef_end is not None else 0.0
        obs_rms_freeze_frac = float(args.obs_rms_freeze_frac) if args.obs_rms_freeze_frac is not None else 1.0
        use_3tier_buckets = False
        obs_version = "v4"
        squash_output = False
        eval_schedule_use = VAL_SCHEDULE
        episodes_per_eval_env = 1
        robust_tail_guard = False
        bucket_scale_clip = None

    contract_path = resolve_contract_path(args.contract_path)
    gp_snapshot = resolve_gp_snapshot_path(args.gp_snapshot)

    out_dir = args.out_dir or (DEFAULT_OUT_ROOT / f"{args.mode}_{args.preset}_s{args.seed}")
    out_dir.mkdir(parents=True, exist_ok=True)
    torch.set_num_threads(1)
    torch.manual_seed(args.seed)
    np.random.seed(args.seed)

    if is_v10_3:
        weight_box = WeightBoxConfig(
            q_ct_min=320.0, q_ct_max=680.0,
            q_psi_min=13.5, q_psi_max=28.0,
            rd_min=0.95, rd_max=1.95,
            rho_eso_min=0.92, rho_eso_max=0.96,
            init_q_ct=580.0, init_q_psi=15.0, init_rd=1.50, init_rho_eso=0.945,
            max_delta_action=0.45,
            max_q_ct_to_q_psi_ratio=44.0 if is_tier2 else 0.0,
        )
        reward_kw: dict[str, Any] = dict(
            cte_weight=300.0,
            psi_weight=20.0,
            corridor_thresh_m=0.22,
            corridor_hinge_weight=260.0,
            peak_thresh_m=0.30,
            peak_hinge_weight=400.0,
            tv_weight=0.022,
            jerk_weight=0.030,
            energy_weight=0.0012,
            action_smooth_weight=0.10,
            executed_slew_smooth=True,
            slew_track_weight=0.015,
            reward_clip_min=-40.0,
            reward_clip_max=15.0,
            use_3tier_reward_buckets=True,
            maneuver_seconds=62.0,
        )
        hw_dr_kw: dict[str, Any] = dict(
            hw_dr_max_odom_delay_ticks=1,
            hw_dr_max_actuator_lag_s=0.22,
            hw_dr_thrust_scale_jitter=0.10,
            hw_dr_strategy="stratified_v1b",
            mismatch_buckets=TIER1_MISMATCH_BUCKETS,
            regimes=TIER1_REGIMES,
            high_curvature_prob=0.18,
        )
        eval_hw_names: tuple[str, ...] = ("ideal", "odom_delay_1tick", "lag_200ms", "combined_hw")
    elif args.preset in ("v10_1", "v10_2_tier1", "v10_2_tier1_b"):
        weight_box = WeightBoxConfig(
            q_ct_min=280.0, q_ct_max=720.0,
            q_psi_min=10.5 if is_tier1_b else 8.0, q_psi_max=32.0,
            rd_min=0.55, rd_max=1.85,
            rho_eso_min=0.88, rho_eso_max=0.99,
            init_q_ct=550.0, init_q_psi=12.5, init_rd=1.45, init_rho_eso=0.945,
            max_delta_action=0.45,
        )
        reward_kw = dict(
            cte_weight=300.0,
            corridor_thresh_m=0.22,
            corridor_hinge_weight=260.0,
            tv_weight=0.022,
            jerk_weight=0.030,
            energy_weight=0.0012,
        )
        hw_dr_kw = dict(
            hw_dr_max_odom_delay_ticks=1,
            hw_dr_max_actuator_lag_s=0.22 if is_tier1 else 0.20,
            hw_dr_thrust_scale_jitter=0.10,
        )
        if is_tier1_b:
            reward_kw.update(
                action_smooth_weight=0.09,
                executed_slew_smooth=True,
                slew_track_weight=0.015,
                reward_clip_min=-40.0,
                reward_clip_max=15.0,
                use_3tier_reward_buckets=True,
            )
            hw_dr_kw.update(
                hw_dr_strategy="stratified_v1b",
            )
        elif is_tier1:
            reward_kw.update(
                action_smooth_weight=0.15,
                executed_slew_smooth=True,
                slew_track_weight=0.02,
                reward_clip_min=-40.0,
                reward_clip_max=15.0,
                use_3tier_reward_buckets=True,
            )
            hw_dr_kw.update(
                hw_dr_strategy="stratified_v1",
                mismatch_buckets=TIER1_MISMATCH_BUCKETS,
                regimes=TIER1_REGIMES,
            )
        eval_hw_names = ("ideal", "lag_200ms", "combined_hw")
    else:
        weight_box = WeightBoxConfig()
        reward_kw = {}
        hw_dr_kw = {}
        eval_hw_names = ("ideal", "combined_hw")

    t0 = time.perf_counter()
    print(
        f"=== Route B Training: preset={args.preset}, mode={args.mode}, seed={args.seed}, "
        f"obs={obs_version}, squash={'tanh' if squash_output else 'clip'}, "
        f"total_steps={total_steps}, n_envs={n_envs}, n_steps={n_steps} (rollout={n_envs*n_steps}), "
        f"batch={batch_size}, epochs={n_epochs}, priv_critic={privileged_critic}, "
        f"cvar_w={cvar_tail_weight}, pre_sat={pre_sat_coef}@{pre_sat_margin}, kl={target_kl}, "
        f"val_eps={len(eval_schedule_use)} ===",
        flush=True,
    )
    print(f"    contract={contract_path}\n    gp_snapshot={gp_snapshot}", flush=True)

    eval_env_kwargs = dict(
        mode=args.mode,
        obs_version=obs_version,
        weight_box=weight_box,
        hw_dr_prob=0.0,
        privileged_critic=privileged_critic,
        regime_reward_offsets=None,
        regime_reward_scales=None,
        high_curvature_prob=0.0,
        **reward_kw,
    )

    resume_dir: Path | None = None
    if args.resume_from is not None:
        resume_dir = Path(args.resume_from)
    elif args.auto_resume and (out_dir / "latest_ckpt" / "model.zip").is_file():
        resume_dir = out_dir / "latest_ckpt"

    with ExitStack() as stack:
        raw_eval = _build_eval_vec(
            seed=args.seed,
            contract_path=contract_path,
            gp_snapshot=gp_snapshot,
            eval_env_kwargs=eval_env_kwargs,
            eval_vec_mode=args.eval_vec_mode,
            schedule=eval_schedule_use,
            episodes_per_env=episodes_per_eval_env,
        )
        stack.callback(raw_eval.close)
        eval_vec = SymmetricVecNormalizeV4(
            raw_eval, norm_obs=True, norm_reward=False, clip_obs=10.0, training=False,
        )

        bucket_cache = out_dir / "bucket_reward_stats.json"
        if resume_dir is not None and bucket_cache.is_file():
            bdoc = json.loads(bucket_cache.read_text(encoding="utf-8"))
            offsets = {
                (str(k[0]), str(k[1]), int(k[2]) if use_3tier_buckets else bool(k[2])): float(v)
                for k, v in bdoc["offsets"]
            }
            scales = {
                (str(k[0]), str(k[1]), int(k[2]) if use_3tier_buckets else bool(k[2])): float(v)
                for k, v in bdoc["scales"]
            }
            print("Loaded cached per-(wrench, noise, hw) reward stats for resume.", flush=True)
        else:
            print("Estimating per-(wrench, noise, hw) reward mean & std under interior anchor...", flush=True)
            offsets, scales = estimate_bucket_reward_stats(
                eval_vec,
                mode=args.mode,
                weight_box=weight_box,
                hw_names=eval_hw_names,
                use_3tier_buckets=use_3tier_buckets,
                episodes_per_env=episodes_per_eval_env,
                scale_clip=bucket_scale_clip,
            )
            bucket_cache.write_text(
                json.dumps(
                    {
                        "use_3tier_buckets": use_3tier_buckets,
                        "offsets": [[list(k), float(v)] for k, v in sorted(offsets.items())],
                        "scales": [[list(k), float(v)] for k, v in sorted(scales.items())],
                    },
                    indent=2,
                ) + "\n",
                encoding="utf-8",
            )
        print("Offsets:", {f"{k[0]}_{k[1]}_hw{int(k[2])}": round(v, 4) for k, v in sorted(offsets.items())}, flush=True)
        print("Scales :", {f"{k[0]}_{k[1]}_hw{int(k[2])}": round(v, 4) for k, v in sorted(scales.items())}, flush=True)

        train_env_kwargs = dict(
            mode=args.mode,
            obs_version=obs_version,
            weight_box=weight_box,
            hw_dr_prob=hw_dr_prob,
            privileged_critic=privileged_critic,
            regime_reward_offsets=offsets,
            regime_reward_scales=scales,
            **reward_kw,
            **hw_dr_kw,
        )
        train_fns = [
            make_route_b_env(
                args.seed * 100,
                rank=i,
                contract_path=contract_path,
                gp_snapshot=gp_snapshot,
                **train_env_kwargs,
            )
            for i in range(n_envs)
        ]
        use_dummy_train = (args.train_vec_mode == "dummy") or (
            args.train_vec_mode == "auto" and n_envs <= 1
        )
        raw_train = DummyVecEnv(train_fns) if use_dummy_train else SubprocVecEnv(train_fns)
        stack.callback(raw_train.close)

        algo_cls = Tier1RouteBPPO if is_tier1 else PPO
        prior_best_score = -float("inf")
        prior_history: list[dict[str, Any]] = []
        prior_elapsed_s = 0.0
        step0_eval: dict[str, Any] | None = None

        if resume_dir is not None and (resume_dir / "model.zip").is_file():
            print(f"Resuming from checkpoint: {resume_dir}", flush=True)
            train_vec = SymmetricVecNormalizeV4.load(str(resume_dir / "vecnormalize.pkl"), raw_train)
            train_vec.training = True
            train_vec.norm_reward = False
            model = algo_cls.load(str(resume_dir / "model"), env=train_vec, device="cpu")
            if isinstance(model, Tier1RouteBPPO):
                model.cvar_alpha = float(args.cvar_alpha)
                model.cvar_tail_weight = float(cvar_tail_weight)
                model.pre_sat_coef = float(pre_sat_coef)
                model.pre_sat_margin = float(pre_sat_margin)
            model.target_kl = target_kl
            state_path = resume_dir / "train_state.json"
            if state_path.is_file():
                st = json.loads(state_path.read_text(encoding="utf-8"))
                if st.get("best_score") is not None:
                    prior_best_score = float(st["best_score"])
                prior_history = list(st.get("history", []))
                prior_elapsed_s = float(st.get("elapsed_s", 0.0))
                train_vec.freeze_obs_rms = bool(st.get("obs_rms_frozen", getattr(train_vec, "freeze_obs_rms", False)))
            step0_cache = out_dir / "step0_eval.json"
            if step0_cache.is_file():
                step0_eval = json.loads(step0_cache.read_text(encoding="utf-8"))
            print(
                f"  Restored num_timesteps={model.num_timesteps}/{total_steps}, "
                f"best_score={prior_best_score:.2f}, history_len={len(prior_history)}, "
                f"obs_rms_frozen={getattr(train_vec, 'freeze_obs_rms', False)}",
                flush=True,
            )
        else:
            train_vec = SymmetricVecNormalizeV4(
                raw_train, norm_obs=True, norm_reward=False, clip_obs=10.0, gamma=args.gamma,
            )
            act_dim = int(ACTION_PARITY_BY_MODE[args.mode].size)
            init_bias = [0.0] * act_dim
            init_bias[:4] = weight_box.init_weight_action().tolist()

            policy_kwargs: dict[str, Any] = {
                "route_b_mode": args.mode,
                "obs_version": obs_version,
                "squash_output": squash_output,
                "init_action_bias": init_bias,
                "log_std_init": log_std_init,
                "privileged_dim": OBS_PRIV_DIM if privileged_critic else 0,
                "net_arch": {"pi": [64, 64], "vf": [128, 128] if privileged_critic else [64, 64]},
                "activation_fn": torch.nn.Tanh,
            }
            algo_extra: dict[str, Any] = {}
            if is_tier1:
                algo_extra = {
                    "cvar_alpha": float(args.cvar_alpha),
                    "cvar_tail_weight": float(cvar_tail_weight),
                    "pre_sat_coef": float(pre_sat_coef),
                    "pre_sat_margin": float(pre_sat_margin),
                }

            lr_sched = (
                cosine_warmup_schedule(lr, floor_frac=0.02, warmup_frac=0.05)
                if is_v10_3
                else linear_floor_schedule(
                    lr,
                    floor_frac=0.15 if is_tier1 else 0.10,
                    warmup_frac=0.05 if is_tier1_b else 0.0,
                )
            )
            model = algo_cls(
                EquivariantRouteBPolicy,
                train_vec,
                learning_rate=lr_sched,
                n_steps=n_steps,
                batch_size=batch_size,
                n_epochs=n_epochs,
                gamma=args.gamma,
                gae_lambda=args.gae_lambda,
                clip_range=0.20,
                clip_range_vf=clip_range_vf,
                target_kl=target_kl,
                ent_coef=ent_coef_start,
                vf_coef=0.5,
                max_grad_norm=0.5,
                seed=args.seed,
                device="cpu",
                policy_kwargs=policy_kwargs,
                verbose=0,
                **algo_extra,
            )

            eval_vec.obs_rms.mean = train_vec.obs_rms.mean.copy()
            eval_vec.obs_rms.var = train_vec.obs_rms.var.copy()
            eval_vec.obs_rms.count = float(train_vec.obs_rms.count)
            step0_eval = evaluate_route_b_panel_parallel(
                eval_vec,
                model,
                hw_names=eval_hw_names,
                use_3tier_buckets=use_3tier_buckets,
                episodes_per_env=episodes_per_eval_env,
                robust_tail_guard=robust_tail_guard,
            )
            step0_eval.pop("_bucket_step_rewards", None)
            (out_dir / "step0_eval.json").write_text(json.dumps(step0_eval, indent=2) + "\n", encoding="utf-8")
            print(
                f"[step=      0] score={step0_eval['pareto_score']:7.2f} | "
                f"ideal={step0_eval['by_hw']['ideal']['cte_mm']:5.2f}mm tv={step0_eval['by_hw']['ideal']['tv_n']:.2f} | "
                f"HW={step0_eval['by_hw']['combined_hw']['cte_mm']:5.2f}mm tv={step0_eval['by_hw']['combined_hw']['tv_n']:.2f} "
                f"E/m={step0_eval['by_hw']['combined_hw']['e_per_m']:5.1f}",
                flush=True,
            )

        cb = RouteBTrainCallback(
            train_vec=train_vec,
            eval_vec=eval_vec,
            out_dir=out_dir,
            mode=args.mode,
            weight_box=weight_box,
            total_steps=total_steps,
            eval_freq=eval_freq,
            log_std_start=log_std_init,
            log_std_end=log_std_end,
            seed=args.seed,
            eval_hw_names=eval_hw_names,
            ent_coef_start=ent_coef_start,
            ent_coef_end=ent_coef_end,
            obs_rms_freeze_frac=obs_rms_freeze_frac,
            use_3tier_buckets=use_3tier_buckets,
            episodes_per_env=episodes_per_eval_env,
            robust_tail_guard=robust_tail_guard,
            save_latest_ckpt=True,
            initial_best_score=prior_best_score,
            initial_history=prior_history,
            prior_elapsed_s=prior_elapsed_s,
            t0_monotonic=t0,
        )

        remaining_steps = max(0, total_steps - int(model.num_timesteps))
        if remaining_steps > 0:
            model.learn(
                total_timesteps=remaining_steps,
                callback=cb,
                progress_bar=False,
                reset_num_timesteps=(model.num_timesteps == 0),
            )
        else:
            print(f"Already reached total_steps={total_steps} (num_timesteps={model.num_timesteps}); skipping learn().", flush=True)

        final_dir = out_dir / "final"
        final_dir.mkdir(parents=True, exist_ok=True)
        model.save(str(final_dir / "model"))
        train_vec.save(str(final_dir / "vecnormalize.pkl"))
        snap_path = export_route_b_policy_snapshot(
            model,
            train_vec,
            final_dir / "route_b_policy.json",
            mode=args.mode,
            weight_box=weight_box,
            metadata={"preset": args.preset, "seed": args.seed, "step": int(model.num_timesteps)},
        )
        snap = RouteBPolicySnapshot.from_json(snap_path)
        eval_vec.obs_rms.mean = train_vec.obs_rms.mean.copy()
        eval_vec.obs_rms.var = train_vec.obs_rms.var.copy()
        eval_vec.obs_rms.count = float(train_vec.obs_rms.count)
        final_eval = evaluate_route_b_panel_parallel(
            eval_vec,
            model,
            hw_names=("ideal", "odom_delay_1tick", "lag_200ms", "combined_hw"),
            use_3tier_buckets=use_3tier_buckets,
            episodes_per_env=episodes_per_eval_env,
            robust_tail_guard=robust_tail_guard,
        )
        final_eval.pop("_bucket_step_rewards", None)
        (final_dir / "eval_report.json").write_text(json.dumps(final_eval, indent=2) + "\n", encoding="utf-8")

        best_eval_4hw = None
        best_dir = out_dir / "best_pareto"
        if (best_dir / "model.zip").is_file():
            best_model = algo_cls.load(str(best_dir / "model"), device="cpu")
            best_vn = SymmetricVecNormalizeV4.load(str(best_dir / "vecnormalize.pkl"), raw_eval)
            best_vn.training = False
            best_vn.norm_reward = False
            best_eval_4hw = evaluate_route_b_panel_parallel(
                best_vn,
                best_model,
                hw_names=("ideal", "odom_delay_1tick", "lag_200ms", "combined_hw"),
                use_3tier_buckets=use_3tier_buckets,
                episodes_per_env=episodes_per_eval_env,
                robust_tail_guard=robust_tail_guard,
            )
            best_eval_4hw.pop("_bucket_step_rewards", None)
            (best_dir / "eval_report_4hw.json").write_text(
                json.dumps(best_eval_4hw, indent=2) + "\n", encoding="utf-8",
            )

        elapsed = prior_elapsed_s + (time.perf_counter() - t0)
        summary = {
            "preset": args.preset,
            "mode": args.mode,
            "seed": args.seed,
            "total_steps": total_steps,
            "completed_steps": int(model.num_timesteps),
            "elapsed_s": elapsed,
            "tier1_config": {
                "obs_version": obs_version,
                "squash_output": squash_output,
                "privileged_critic": privileged_critic,
                "n_envs": n_envs,
                "n_steps": n_steps,
                "batch_size": batch_size,
                "n_epochs": n_epochs,
                "cvar_alpha": float(args.cvar_alpha),
                "cvar_tail_weight": float(cvar_tail_weight),
                "pre_sat_coef": float(pre_sat_coef),
                "pre_sat_margin": float(pre_sat_margin),
                "target_kl": target_kl,
                "clip_range_vf": clip_range_vf,
                "ent_coef_start": ent_coef_start,
                "ent_coef_end": ent_coef_end,
                "log_std_init": log_std_init,
                "log_std_end": log_std_end,
                "obs_rms_freeze_frac": obs_rms_freeze_frac,
                "use_3tier_buckets": use_3tier_buckets,
                "val_episodes": len(eval_schedule_use),
                "robust_tail_guard": robust_tail_guard,
                "bucket_scale_clip": list(bucket_scale_clip) if bucket_scale_clip is not None else None,
            },
            "weight_box": asdict(weight_box),
            "snapshot_sha256": snap.sha256,
            "step0_eval": step0_eval,
            "final_eval": final_eval,
            "best_pareto_score": cb.best_score if math.isfinite(cb.best_score) else None,
            "best_eval_4hw": best_eval_4hw,
            "history": cb.history,
        }
        (out_dir / "train_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

        print(f"\n=== FINISHED {args.preset}/{args.mode} seed={args.seed} in {elapsed:.1f}s (best_score={cb.best_score:.2f}) ===", flush=True)
        for tag, ev in (("FINAL", final_eval), ("BEST_PARETO", best_eval_4hw)):
            if ev is None:
                continue
            print(f"\n--- {tag} (score={ev['pareto_score']:.2f}) ---", flush=True)
            for hw_name, stats in ev["by_hw"].items():
                print(
                    f"  {hw_name:18s}: cte={stats['cte_mm']:6.2f} peak={stats['peak_mm']:5.1f} "
                    f"tv={stats['tv_n']:4.2f} jerk={stats['jerk_n']:4.2f} E/m={stats['e_per_m']:5.1f} "
                    f"prog={stats['progress_m']:4.1f} fail={stats['solver_failures']} | "
                    f"Qct={stats['q_ct_mean']:.0f} Qpsi={stats['q_psi_mean']:.1f} Rd={stats['rd_mean']:.2f} rho={stats['rho_mean']:.3f}",
                    flush=True,
                )
            print("  Per-slice adaptive weights:", flush=True)
            for k, v in ev["weight_trace_by_slice"].items():
                if k.startswith(("ideal:", "combined_hw:")):
                    print(
                        f"    {k:20s}: cte={v['cte_mm']:6.2f}mm tv={v['tv_n']:4.2f} E/m={v['e_per_m']:5.1f} R={v['raw_reward']:6.1f} | "
                        f"Qct={v['q_ct_mean']:5.1f} Qpsi={v['q_psi_mean']:4.1f} Rd={v['rd_mean']:.2f} rho={v['rho_mean']:.3f}",
                        flush=True,
                    )


if __name__ == "__main__":
    main()
