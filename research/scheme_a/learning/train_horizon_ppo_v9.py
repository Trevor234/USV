#!/usr/bin/env python3
"""Train Phase D (v9) mixed-parity Z2-equivariant horizon PPO controller."""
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
from dataclasses import replace
import hashlib
import json
import math
from pathlib import Path
import time

import numpy as np
import torch
from stable_baselines3 import PPO
from stable_baselines3.common.callbacks import BaseCallback
from stable_baselines3.common.monitor import Monitor
from stable_baselines3.common.vec_env import DummyVecEnv, SubprocVecEnv, VecNormalize

from calibrate_phase_b import E2_V2
from closed_loop_metrics import sha256_file
from eval_robustness_ablation import GP_POOLED, REGIMES
import fusion_controller
import horizon_ppo_v9
from fusion_controller import YAW_RATE_CONSISTENCY_MODES
from horizon_ppo_v9 import (
    ACTION_V9_3D_DIM,
    ACTION_V9_DIM,
    DEFAULT_HORIZON_V9_CONFIG,
    EquivariantHorizonPolicy,
    HorizonFusionEnv,
    RESIDUAL_DELTA_N_SCALE,
    RESIDUAL_DELTA_PSI_SCALE,
    SymmetricVecNormalizeV3,
    export_horizon_policy_snapshot,
)

LEARNING_DIR = Path(__file__).resolve().parent
for _module in (horizon_ppo_v9, fusion_controller):
    if Path(_module.__file__).resolve().parent != LEARNING_DIR:
        raise RuntimeError(
            f"Expected {_module.__name__} in {LEARNING_DIR}, imported {_module.__file__}"
        )

DEFAULT_CONTRACT = E2_V2
EXPECTED_E2_V2_SHA256 = "bf413e6903cf59e8b9def3157d78c6edc223b474c3ee93974a492888016c2452"

WORKDIR_D = Path(
    "/home/trevor/MPC/03_方案A_研发全周期产物库/08_后续研发与新批次产物/"
    "scheme_A_oe_paper_v9_horizon_ppo_work"
)
DEFAULT_OUT_ROOT = LEARNING_DIR.parents[2] / "build" / "rl_models"


def _verify_contract_metadata(contract_path: Path) -> tuple[str, float]:
    resolved = Path(contract_path).resolve()
    raw = resolved.read_bytes()
    sha256 = hashlib.sha256(raw).hexdigest()
    doc = json.loads(raw.decode("utf-8"))
    lead_s = float(doc["reference_lead_s"])
    if resolved == E2_V2.resolve():
        if resolved.name != "contract_controlled_sim_energy_v2.json":
            raise RuntimeError(f"unexpected E2_V2 filename: {resolved.name}")
        if sha256 != EXPECTED_E2_V2_SHA256:
            raise RuntimeError(f"E2_V2 sha256 mismatch: {sha256} != {EXPECTED_E2_V2_SHA256}")
        if abs(lead_s - 0.26) >= 1e-12:
            raise RuntimeError(f"E2_V2 reference_lead_s mismatch: {lead_s}")
    return sha256, lead_s


def linear_floor_schedule(initial_lr: float, floor_frac: float = 0.1):
    """Linearly decay learning rate down to `floor_frac * initial_lr` floor."""
    init = float(initial_lr)
    floor = float(floor_frac)

    def _schedule(progress_remaining: float) -> float:
        return init * max(floor, float(progress_remaining))

    return _schedule


def build_deterministic_eval_schedule(
    eval_seed: int, n_episodes: int = 27,
) -> list[tuple[str, str, str, int]]:
    """Deterministic schedule spanning 3 mismatch buckets x 3 coupled regimes x 3 repeats."""
    buckets = ("positive", "nominal", "negative")
    regimes = (("W0", "N0"), ("W1", "N1"), ("W2", "N2"))
    combos = [(b, w, n) for b in buckets for (w, n) in regimes]
    return [
        (*combos[idx % len(combos)], int(eval_seed + idx))
        for idx in range(n_episodes)
    ]


def make_horizon_env(
    seed: int,
    rank: int = 0,
    eval_schedule: list[tuple[str, str, str, int]] | None = None,
    contract_path: Path = DEFAULT_CONTRACT,
    **env_options,
):
    def _init():
        env = HorizonFusionEnv(
            contract_path=contract_path, gp_snapshot=GP_POOLED,
            eval_schedule=eval_schedule, **env_options,
        )
        env.reset(seed=seed + rank)
        return Monitor(env)

    return _init


def _evaluate_horizon_schedule(
    eval_env: SymmetricVecNormalizeV3,
    n_episodes: int,
    model=None,
    *,
    collect_raw_obs: bool = False,
) -> dict:
    """Evaluate tracking, reward, and solver failures on one schedule."""
    eval_env.training = False
    eval_env.norm_reward = False
    eval_env.env_method("reset_eval_cycle")
    obs = eval_env.reset()
    dt_s = float(eval_env.get_attr("dt", indices=0)[0])
    act_dim = int(eval_env.action_space.shape[0])
    raw_obs_frames: list[np.ndarray] = []
    ep_rews: list[float] = []
    ep_ctes_mm: list[float] = []
    ep_peaks_mm: list[float] = []
    ep_exceed_s_030: list[float] = []
    ep_progs_m: list[float] = []
    ep_lens: list[int] = []
    ep_succs: list[bool] = []
    pair_step_rew_sum: dict[tuple[str, str], float] = {}
    pair_step_counts: dict[tuple[str, str], int] = {}
    wrench_step_rew_sum: dict[str, float] = {}
    wrench_step_counts: dict[str, int] = {}
    cur_rew = 0.0
    cur_ct2: list[float] = []
    cur_peak_m = 0.0
    cur_exceed_count = 0
    cur_len = 0
    solver_failures = 0
    while len(ep_rews) < n_episodes:
        if collect_raw_obs:
            raw_obs_frames.append(np.asarray(eval_env.get_original_obs()[0], dtype=np.float32).copy())
        if model is None:
            actions = np.zeros((eval_env.num_envs, act_dim), dtype=np.float32)
        else:
            actions, _ = model.predict(obs, deterministic=True)
        obs, rewards, dones, infos = eval_env.step(actions)
        info = infos[0]
        r_step = float(rewards[0])
        cur_rew += r_step
        w_lvl = str(info.get("wrench_level", "W0"))
        n_lvl = str(info.get("noise_level", "N0"))
        pair = (w_lvl, n_lvl)
        pair_step_rew_sum[pair] = pair_step_rew_sum.get(pair, 0.0) + r_step
        pair_step_counts[pair] = pair_step_counts.get(pair, 0) + 1
        wrench_step_rew_sum[w_lvl] = wrench_step_rew_sum.get(w_lvl, 0.0) + r_step
        wrench_step_counts[w_lvl] = wrench_step_counts.get(w_lvl, 0) + 1
        abs_ct_m = abs(float(info["e_ct"]))
        cur_ct2.append(abs_ct_m**2)
        cur_peak_m = max(cur_peak_m, abs_ct_m)
        cur_exceed_count += int(abs_ct_m > 0.30)
        cur_len += 1
        if bool(dones[0]):
            solver_failures += int(info["solver_failures"])
            ep_rews.append(cur_rew)
            ep_ctes_mm.append(math.sqrt(sum(cur_ct2) / max(1, len(cur_ct2))) * 1000.0)
            ep_peaks_mm.append(cur_peak_m * 1000.0)
            ep_exceed_s_030.append(cur_exceed_count * dt_s)
            ep_progs_m.append(float(info["traveled_s"]))
            ep_lens.append(cur_len)
            ep_succs.append(bool(info.get("is_success", False)))
            cur_rew = 0.0
            cur_ct2 = []
            cur_peak_m = 0.0
            cur_exceed_count = 0
            cur_len = 0
    total_steps_eval = sum(pair_step_counts.values())
    overall_step_rew = sum(pair_step_rew_sum.values()) / max(1, total_steps_eval)
    wrench_mean = {
        w: wrench_step_rew_sum[w] / max(1, wrench_step_counts[w])
        for w in wrench_step_rew_sum
    }
    pair_mean = {
        f"{w}/{n}": pair_step_rew_sum[(w, n)] / max(1, pair_step_counts[(w, n)])
        for (w, n) in pair_step_rew_sum
    }
    result = {
        "mean_reward": float(np.mean(ep_rews)),
        "std_reward": float(np.std(ep_rews)),
        "mean_step_reward": float(overall_step_rew),
        "wrench_mean_step_reward": wrench_mean,
        "pair_mean_step_reward": pair_mean,
        "mean_cte_mm": float(np.mean(ep_ctes_mm)),
        "peak_cte_p95_mm": float(np.percentile(ep_peaks_mm, 95)),
        "peak_cte_max_mm": float(np.max(ep_peaks_mm)),
        "mean_cte_exceed_s_030": float(np.mean(ep_exceed_s_030)),
        "mean_prog_m": float(np.mean(ep_progs_m)),
        "mean_ep_length": float(np.mean(ep_lens)),
        "success_rate": float(np.mean(ep_succs)),
        "solver_failures": solver_failures,
    }
    if collect_raw_obs:
        result["_raw_obs_samples"] = np.asarray(raw_obs_frames, dtype=np.float32)
    return result


def warmstart_actor_from_obs_prior(
    model: PPO,
    train_env: SymmetricVecNormalizeV3,
    raw_obs_samples: np.ndarray,
    *,
    k_dn: float = -0.80,
    k_dpsi: float = -0.25,
    steps: int = 250,
    lr: float = 3.0e-3,
) -> dict:
    """Prime obs_rms and softly fit the equivariant actor to a gentle LOS prior on 56-D obs_v3.

    Uses only existing ppo-obs-v3 channels (sin(e_psi), cos(e_psi), dx_b(0.4m), dy_b(0.4m))
    so zero observation or C++ contract changes are introduced, while placing all random seeds
    inside the physically stable negative-e_ct basin before PPO fine-tuning.
    """
    raw = np.asarray(raw_obs_samples, dtype=np.float32)
    if raw.ndim != 2 or raw.shape[0] == 0:
        raise ValueError(f"Expected non-empty 2-D raw_obs_samples, got {raw.shape}")
    if train_env.norm_obs:
        train_env._update_obs(raw)
    obs_norm = train_env.normalize_obs(raw)
    # Approximate signed lateral error from the +0.4 m body-frame lookahead in ppo-obs-v3.
    e_ct_hat = -(raw[:, 5] * raw[:, 9] + raw[:, 6] * raw[:, 10])
    a0 = np.clip(float(k_dpsi) * e_ct_hat / RESIDUAL_DELTA_PSI_SCALE, -1.0, 1.0)
    a1 = np.clip(float(k_dn) * e_ct_hat / RESIDUAL_DELTA_N_SCALE, -1.0, 1.0)
    act_dim = int(model.action_space.shape[0])
    if act_dim == ACTION_V9_3D_DIM:
        targets_np = np.stack([a0, a1, np.zeros_like(a0)], axis=1).astype(np.float32)
    else:
        targets_np = np.stack([a0, a1, np.zeros_like(a0), np.zeros_like(a0)], axis=1).astype(np.float32)

    policy = model.policy
    device = policy.device
    obs_t = torch.as_tensor(obs_norm, dtype=torch.float32, device=device)
    tgt_t = torch.as_tensor(targets_np, dtype=torch.float32, device=device)
    actor_params = list(policy.mlp_extractor.policy_net.parameters()) + list(policy.action_net.parameters())
    opt = torch.optim.Adam(actor_params, lr=float(lr))

    with torch.no_grad():
        pred0, _ = policy._equivariant_latent(obs_t)
        init_mse = float(torch.mean((pred0 - tgt_t) ** 2).item())

    final_mse = init_mse
    for _ in range(max(1, int(steps))):
        opt.zero_grad()
        pred, _ = policy._equivariant_latent(obs_t)
        loss = torch.mean((pred - tgt_t) ** 2)
        loss.backward()
        opt.step()
        final_mse = float(loss.item())

    return {
        "k_dn": float(k_dn),
        "k_dpsi": float(k_dpsi),
        "steps": int(steps),
        "lr": float(lr),
        "samples": int(raw.shape[0]),
        "init_mse": init_mse,
        "final_mse": final_mse,
        "final_rmse": math.sqrt(max(0.0, final_mse)),
    }


def build_regime_reward_offsets(d12_eval: dict) -> dict[tuple[str, str], float]:
    """Build per-(wrench, noise) constant step-reward offsets from the D12 baseline eval."""
    overall = float(d12_eval.get("mean_step_reward", 0.0))
    wrench_mean = dict(d12_eval.get("wrench_mean_step_reward") or {})
    pair_mean = dict(d12_eval.get("pair_mean_step_reward") or {})
    offsets: dict[tuple[str, str], float] = {}
    for w_lvl, n_lvl in REGIMES.values():
        key = f"{w_lvl}/{n_lvl}"
        if key in pair_mean:
            offsets[(w_lvl, n_lvl)] = float(pair_mean[key])
        elif w_lvl in wrench_mean:
            offsets[(w_lvl, n_lvl)] = float(wrench_mean[w_lvl])
        else:
            offsets[(w_lvl, n_lvl)] = overall
    return offsets


class SyncVecNormalizeHorizonEvalCallback(BaseCallback):
    """Save reward, CTE, and peak-constrained CTE checkpoints from one evaluation."""

    def __init__(
        self,
        eval_env: SymmetricVecNormalizeV3,
        *,
        train_env: SymmetricVecNormalizeV3,
        best_dir: Path,
        best_cte_dir: Path,
        best_balanced_dir: Path,
        log_path: Path,
        eval_freq: int,
        n_eval_episodes: int,
        d12_eval_cte_mm: float,
        d12_eval_peak_p95_mm: float,
        min_eval_prog_m: float,
        total_steps: int = 0,
        min_best_save_steps: int = 0,
        log_std_max_start: float | None = None,
        log_std_max_end: float | None = None,
        log_std_min: float = -3.0,
        verbose: int = 1,
    ) -> None:
        super().__init__(verbose=verbose)
        self.eval_env = eval_env
        self._train_env_ref = train_env
        self.best_dir = Path(best_dir)
        self.best_cte_dir = Path(best_cte_dir)
        self.best_balanced_dir = Path(best_balanced_dir)
        self.log_path = Path(log_path)
        self.eval_freq = int(eval_freq)
        self.n_eval_episodes = int(n_eval_episodes)
        self.d12_eval_cte_mm = float(d12_eval_cte_mm)
        self.d12_eval_peak_p95_mm = float(d12_eval_peak_p95_mm)
        self.min_eval_prog_m = float(min_eval_prog_m)
        self.total_steps = int(total_steps)
        self.min_best_save_steps = int(min_best_save_steps)
        self.log_std_max_start = None if log_std_max_start is None else float(log_std_max_start)
        self.log_std_max_end = None if log_std_max_end is None else float(log_std_max_end)
        self.log_std_min = float(log_std_min)
        self.best_mean_reward = -math.inf
        self.best_eval_cte_mm = math.inf
        self.best_balanced_cte_mm = math.inf
        self.last_mean_reward = -math.inf
        self.eval_history: list[dict] = []
        self._eval_pending = False

    def _clamp_log_std(self) -> None:
        if (
            self.log_std_max_start is None
            or self.log_std_max_end is None
            or self.total_steps <= 0
            or not hasattr(self.model.policy, "log_std")
        ):
            return
        frac = min(1.0, max(0.0, float(self.num_timesteps) / float(self.total_steps)))
        cap = self.log_std_max_start + frac * (self.log_std_max_end - self.log_std_max_start)
        with torch.no_grad():
            self.model.policy.log_std.clamp_(min=self.log_std_min, max=cap)
        self.logger.record("train/log_std_cap", float(cap))

    def _save_bundle(self, target_dir: Path) -> None:
        target_dir.mkdir(parents=True, exist_ok=True)
        self.model.save(target_dir / "best_model.zip")
        self._train_env_ref.save(target_dir / "vecnormalize.pkl")

    def _on_training_start(self) -> None:
        self._clamp_log_std()

    def _on_step(self) -> bool:
        if self.eval_freq <= 0 or self.n_calls % self.eval_freq != 0:
            return True
        if self.n_calls % self.model.n_steps == 0:
            # SB3 calls on_step before PPO trains on the completed rollout.
            self._eval_pending = True
        else:
            self._evaluate()
        return True

    def _on_rollout_start(self) -> None:
        self._clamp_log_std()
        if self._eval_pending:
            self._eval_pending = False
            self._evaluate()

    def _on_training_end(self) -> None:
        self._clamp_log_std()
        if self._eval_pending:
            self._eval_pending = False
            self._evaluate()

    def _evaluate(self) -> None:
        if self._train_env_ref.norm_obs:
            self.eval_env.obs_rms = self._train_env_ref.obs_rms
        self.eval_env.ret_rms = self._train_env_ref.ret_rms

        stats = _evaluate_horizon_schedule(self.eval_env, self.n_eval_episodes, model=self.model)
        mean_rew = stats["mean_reward"]
        mean_cte = stats["mean_cte_mm"]
        mean_prog = stats["mean_prog_m"]
        peak_p95 = stats["peak_cte_p95_mm"]
        self.last_mean_reward = mean_rew
        policy_std = (
            torch.exp(self.model.policy.log_std).detach().cpu().numpy().astype(float).tolist()
            if hasattr(self.model.policy, "log_std")
            else []
        )

        entry = {"timesteps": int(self.num_timesteps), "policy_std": policy_std, **stats}
        self.eval_history.append(entry)
        self.log_path.mkdir(parents=True, exist_ok=True)
        (self.log_path / "eval_history.json").write_text(
            json.dumps(self.eval_history, indent=2) + "\n", encoding="utf-8",
        )

        self.logger.record("eval/mean_reward", mean_rew)
        self.logger.record("eval/mean_cte_mm", mean_cte)
        self.logger.record("eval/peak_cte_p95_mm", peak_p95)
        self.logger.record("eval/peak_cte_max_mm", stats["peak_cte_max_mm"])
        self.logger.record("eval/mean_cte_exceed_s_030", stats["mean_cte_exceed_s_030"])
        self.logger.record("eval/mean_prog_m", mean_prog)
        self.logger.record("eval/mean_ep_length", stats["mean_ep_length"])
        self.logger.record("eval/success_rate", stats["success_rate"])
        if policy_std:
            self.logger.record("eval/policy_std_mean", float(np.mean(policy_std)))
        self.logger.dump(self.num_timesteps)

        std_str = f" std={float(np.mean(policy_std)):.3f}" if policy_std else ""
        print(
            f"Eval num_timesteps={self.num_timesteps} eval_cte_mm={mean_cte:.3f} "
            f"(vs D12={mean_cte - self.d12_eval_cte_mm:+.3f}) eval_prog_m={mean_prog:.2f} "
            f"(min={self.min_eval_prog_m:.2f}) mean_reward={mean_rew:.2f} +/- {stats['std_reward']:.2f} "
            f"peak_cte_p95_mm={peak_p95:.3f} (limit={self.d12_eval_peak_p95_mm + 5.0:.3f}) "
            f"peak_cte_max_mm={stats['peak_cte_max_mm']:.3f} "
            f"mean_cte_exceed_s_030={stats['mean_cte_exceed_s_030']:.3f} "
            f"success_rate={stats['success_rate']:.4f}{std_str}",
            flush=True,
        )

        save_allowed = (
            self.num_timesteps >= self.min_best_save_steps
            or (self.total_steps > 0 and self.num_timesteps >= self.total_steps)
        )
        if not save_allowed:
            return

        if mean_rew > self.best_mean_reward:
            self.best_mean_reward = mean_rew
            self._save_bundle(self.best_dir)
            print("New best mean reward!", flush=True)

        if mean_cte < self.best_eval_cte_mm and mean_prog >= self.min_eval_prog_m:
            self.best_eval_cte_mm = mean_cte
            self._save_bundle(self.best_cte_dir)
            print("New best eval CTE!", flush=True)

        if (mean_cte < self.best_balanced_cte_mm
                and peak_p95 <= self.d12_eval_peak_p95_mm + 5.0
                and mean_prog >= self.min_eval_prog_m):
            self.best_balanced_cte_mm = mean_cte
            self._save_bundle(self.best_balanced_dir)
            print("New best balanced eval CTE!", flush=True)


def _export_saved_checkpoint(
    ckpt_dir: Path,
    raw_eval: DummyVecEnv,
    checkpoint_name: str,
    extra_meta: dict,
    *,
    horizon_config: fusion_controller.HorizonShapingConfig,
) -> dict | None:
    model_zip = ckpt_dir / "best_model.zip"
    vn_pkl = ckpt_dir / "vecnormalize.pkl"
    if not (model_zip.is_file() and vn_pkl.is_file()):
        return None
    vn = SymmetricVecNormalizeV3.load(str(vn_pkl), raw_eval)
    vn.training = False
    vn.norm_reward = False
    ckpt_model = PPO.load(str(model_zip), device="cpu")
    return export_horizon_policy_snapshot(
        ckpt_model, vn, ckpt_dir / "horizon_policy.json",
        extra_meta={"checkpoint": checkpoint_name, **extra_meta},
        horizon_config=horizon_config,
    )


def train_seed(
    *,
    seed: int = 42,
    run_prefix: str = "v9r5_horizon",
    contract_path: Path = DEFAULT_CONTRACT,
    total_steps: int = 393_216,
    n_envs: int = 16,
    n_steps: int = 512,
    batch_size: int = 1024,
    n_epochs: int = 10,
    learning_rate: float = 3.0e-4,
    lr_floor_frac: float = 0.15,
    clip_range: float = 0.20,
    gamma: float = 0.99,
    gae_lambda: float = 0.95,
    ent_coef: float = 0.0015,
    log_std_init: float = -0.8,
    log_std_max_end: float | None = None,
    log_std_min: float = -3.0,
    eval_freq_steps: int = 32_768,
    min_best_save_steps: int = 0,
    n_eval_episodes: int = 27,
    device: str = "cuda",
    out_root: Path | None = None,
    yaw_rate_consistency_mode: str = "legacy",
    max_yaw_rate_inconsistency_radps: float = 0.05,
    corridor_hinge_weight: float = 0.0,
    corridor_hinge_thresh_m: float = 0.20,
    unused_yaw_rate_action_weight: float = 0.0,
    drop_unused_yaw_rate: bool = False,
    causal_reward_align: bool = False,
    center_regime_rewards: bool = False,
    hw_dr_prob: float = 0.0,
    hw_dr_max_odom_delay_ticks: int = 1,
    hw_dr_max_actuator_lag_s: float = 0.10,
    hw_dr_thrust_scale_jitter: float = 0.05,
    warmstart_k_dn: float = 0.0,
    warmstart_k_dpsi: float = 0.0,
    warmstart_steps: int = 250,
    decouple_path_tangent: bool = True,
    solver_lib: str | None = None,
) -> dict:
    t0 = time.monotonic()
    contract_path = Path(contract_path)
    contract_sha256, contract_lead_s = _verify_contract_metadata(contract_path)

    horizon_config = replace(
        DEFAULT_HORIZON_V9_CONFIG,
        yaw_rate_consistency_mode=yaw_rate_consistency_mode,
        max_yaw_rate_inconsistency_radps=max_yaw_rate_inconsistency_radps,
    )
    eval_env_options = dict(
        horizon_config=horizon_config,
        corridor_hinge_weight=corridor_hinge_weight,
        corridor_hinge_thresh_m=corridor_hinge_thresh_m,
        unused_yaw_rate_action_weight=unused_yaw_rate_action_weight,
        drop_unused_yaw_rate=drop_unused_yaw_rate,
        causal_reward_align=False,
        hw_dr_prob=0.0,
        decouple_path_tangent=decouple_path_tangent,
        solver_lib=solver_lib,
    )
    root = ((out_root or DEFAULT_OUT_ROOT) / f"{run_prefix}_s{seed}").resolve()
    if root.is_relative_to(WORKDIR_D.resolve()) or root.is_relative_to(Path("/home/trevor/scheme_a/worktrees/usv_scheme_a_wt").resolve()):
        raise ValueError(f"training output must be outside read-only directories: {root}")
    best_dir = root / "best"
    best_cte_dir = root / "best_cte"
    best_balanced_dir = root / "best_balanced"
    final_dir = root / "final"
    best_dir.mkdir(parents=True, exist_ok=True)
    best_cte_dir.mkdir(parents=True, exist_ok=True)
    final_dir.mkdir(parents=True, exist_ok=True)

    resolved_device = "cuda" if device == "cuda" and torch.cuda.is_available() else "cpu"
    print(
        f"device={resolved_device} run_prefix={run_prefix} seed={seed} "
        f"n_envs={n_envs} n_steps={n_steps} batch_size={batch_size} n_epochs={n_epochs} "
        f"total_steps={total_steps} lr={learning_rate} gamma={gamma} gae_lambda={gae_lambda} "
        f"ent_coef={ent_coef} log_std_init={log_std_init} log_std_max_end={log_std_max_end} "
        f"drop_unused_yaw_rate={drop_unused_yaw_rate} causal_reward_align={causal_reward_align} "
        f"center_regime_rewards={center_regime_rewards} hw_dr_prob={hw_dr_prob}",
        flush=True,
    )
    print(
        f"contract={contract_path} sha256={contract_sha256} lead_s={contract_lead_s}",
        flush=True,
    )

    use_warmstart = abs(float(warmstart_k_dn)) > 0.0 or abs(float(warmstart_k_dpsi)) > 0.0
    regime_offsets: dict[tuple[str, str], float] | None = None
    warmstart_fit: dict | None = None
    warmstart_init_eval: dict | None = None
    with ExitStack() as envs:
        eval_seed = 900_000 + seed * 100
        eval_schedule = build_deterministic_eval_schedule(eval_seed, n_episodes=n_eval_episodes)
        raw_eval = DummyVecEnv([
            make_horizon_env(
                eval_seed, rank=0, eval_schedule=eval_schedule, contract_path=contract_path, **eval_env_options,
            ),
        ])
        envs.callback(raw_eval.close)
        eval_env = SymmetricVecNormalizeV3(raw_eval, norm_obs=True, norm_reward=False, clip_obs=10.0)
        eval_env.training = False
        native_solver_path = eval_env.get_attr("solver", indices=0)[0].lib_path
        native_solver = {"path": str(native_solver_path), "sha256": sha256_file(native_solver_path)}

        d12_eval = _evaluate_horizon_schedule(
            eval_env, n_eval_episodes, model=None, collect_raw_obs=use_warmstart,
        )
        raw_d12_obs = d12_eval.pop("_raw_obs_samples", None)
        if d12_eval["solver_failures"] > 0:
            raise RuntimeError(
                f"D12 baseline evaluation recorded {d12_eval['solver_failures']} solver failures "
                f"with {native_solver_path}"
            )
        if center_regime_rewards:
            regime_offsets = build_regime_reward_offsets(d12_eval)
            print(
                f"Regime step-reward offsets (from D12 eval): "
                f"{ {f'{w}/{n}': round(v, 4) for (w, n), v in regime_offsets.items()} }",
                flush=True,
            )
        min_eval_prog_m = float(d12_eval["mean_prog_m"] - 0.35)
        act_label = "3-D" if drop_unused_yaw_rate else "4-D"
        print(
            f"D12 {act_label} eval baseline ({n_eval_episodes} eps): cte={d12_eval['mean_cte_mm']:.3f}mm "
            f"prog={d12_eval['mean_prog_m']:.2f}m (min_eval_prog_m={min_eval_prog_m:.2f}m) "
            f"rew={d12_eval['mean_reward']:.2f} peak_cte_p95_mm={d12_eval['peak_cte_p95_mm']:.3f}",
            flush=True,
        )

        train_env_options = dict(
            eval_env_options,
            causal_reward_align=causal_reward_align,
            regime_reward_offsets=regime_offsets,
            hw_dr_prob=hw_dr_prob,
            hw_dr_max_odom_delay_ticks=hw_dr_max_odom_delay_ticks,
            hw_dr_max_actuator_lag_s=hw_dr_max_actuator_lag_s,
            hw_dr_thrust_scale_jitter=hw_dr_thrust_scale_jitter,
        )
        train_fns = [
            make_horizon_env(seed, rank=i, contract_path=contract_path, **train_env_options)
            for i in range(n_envs)
        ]
        raw_train = SubprocVecEnv(train_fns, start_method="spawn") if n_envs > 1 else DummyVecEnv(train_fns)
        envs.callback(raw_train.close)
        train_env = SymmetricVecNormalizeV3(
            raw_train, norm_obs=True, norm_reward=True, clip_obs=10.0, gamma=gamma,
        )

        callback = SyncVecNormalizeHorizonEvalCallback(
            eval_env,
            train_env=train_env,
            best_dir=best_dir,
            best_cte_dir=best_cte_dir,
            best_balanced_dir=best_balanced_dir,
            log_path=root / "eval_logs",
            eval_freq=max(1, eval_freq_steps // n_envs),
            n_eval_episodes=n_eval_episodes,
            d12_eval_cte_mm=d12_eval["mean_cte_mm"],
            d12_eval_peak_p95_mm=d12_eval["peak_cte_p95_mm"],
            min_eval_prog_m=min_eval_prog_m,
            total_steps=total_steps,
            min_best_save_steps=min_best_save_steps,
            log_std_max_start=(log_std_init if log_std_max_end is not None else None),
            log_std_max_end=log_std_max_end,
            log_std_min=log_std_min,
            verbose=1,
        )

        model = PPO(
            EquivariantHorizonPolicy,
            train_env,
            learning_rate=linear_floor_schedule(learning_rate, floor_frac=lr_floor_frac),
            n_steps=n_steps,
            batch_size=batch_size,
            n_epochs=n_epochs,
            gamma=gamma,
            gae_lambda=gae_lambda,
            clip_range=clip_range,
            ent_coef=ent_coef,
            vf_coef=0.5,
            max_grad_norm=0.5,
            seed=seed,
            device=resolved_device,
            policy_kwargs={
                "net_arch": {"pi": [128, 128], "vf": [128, 128]},
                "activation_fn": torch.nn.Tanh,
                "log_std_init": log_std_init,
            },
            verbose=1,
        )

        if use_warmstart:
            assert raw_d12_obs is not None
            warmstart_fit = warmstart_actor_from_obs_prior(
                model,
                train_env,
                raw_d12_obs,
                k_dn=warmstart_k_dn,
                k_dpsi=warmstart_k_dpsi,
                steps=warmstart_steps,
            )
            eval_env.obs_rms = train_env.obs_rms
            warmstart_init_eval = _evaluate_horizon_schedule(eval_env, n_eval_episodes, model=model)
            print(
                f"Actor warm-start fit (k_dn={warmstart_k_dn}, k_dpsi={warmstart_k_dpsi}, "
                f"samples={warmstart_fit['samples']}, rmse={warmstart_fit['final_rmse']:.4f}): "
                f"init_cte={warmstart_init_eval['mean_cte_mm']:.3f}mm "
                f"(vs D12={warmstart_init_eval['mean_cte_mm'] - d12_eval['mean_cte_mm']:+.3f}) "
                f"init_p95={warmstart_init_eval['peak_cte_p95_mm']:.3f}mm "
                f"init_rew={warmstart_init_eval['mean_reward']:.2f}",
                flush=True,
            )

        model.learn(total_timesteps=total_steps, callback=callback, progress_bar=False)
        model.save(final_dir / "model.zip")
        train_env.save(final_dir / "vecnormalize.pkl")
        final_export = export_horizon_policy_snapshot(
            model, train_env, final_dir / "horizon_policy.json",
            extra_meta={"seed": seed, "checkpoint": "final", "total_steps": total_steps},
            horizon_config=horizon_config,
        )
        best_export = _export_saved_checkpoint(
            best_dir, raw_eval, "best",
            {"seed": seed, "best_mean_reward": float(callback.best_mean_reward), "total_steps": total_steps},
            horizon_config=horizon_config,
        )
        best_cte_export = _export_saved_checkpoint(
            best_cte_dir, raw_eval, "best_cte",
            {"seed": seed, "best_eval_cte_mm": float(callback.best_eval_cte_mm), "total_steps": total_steps},
            horizon_config=horizon_config,
        )
        best_balanced_export = None
        if math.isfinite(callback.best_balanced_cte_mm):
            best_balanced_export = _export_saved_checkpoint(
                best_balanced_dir, raw_eval, "best_balanced",
                {"seed": seed, "best_eval_cte_mm": callback.best_balanced_cte_mm, "total_steps": total_steps},
                horizon_config=horizon_config,
            )
    summary = {
        "seed": seed,
        "run_prefix": run_prefix,
        "contract_path": str(contract_path),
        "contract_sha256": contract_sha256,
        "contract_lead_s": contract_lead_s,
        "native_solver": native_solver,
        "total_steps": total_steps,
        "n_envs": n_envs,
        "n_steps": n_steps,
        "batch_size": batch_size,
        "n_epochs": n_epochs,
        "gamma": gamma,
        "gae_lambda": gae_lambda,
        "ent_coef": ent_coef,
        "log_std_init": log_std_init,
        "log_std_max_end": log_std_max_end,
        "min_best_save_steps": min_best_save_steps,
        "wall_time_s": round(time.monotonic() - t0, 2),
        "d12_eval_cte_mm": d12_eval["mean_cte_mm"],
        "d12_eval_peak_p95_mm": d12_eval["peak_cte_p95_mm"],
        "d12_eval_prog_m": d12_eval["mean_prog_m"],
        "d12_eval_reward": d12_eval["mean_reward"],
        "d12_eval_solver_failures": d12_eval["solver_failures"],
        "min_eval_prog_m": min_eval_prog_m,
        "yaw_rate_consistency_mode": horizon_config.yaw_rate_consistency_mode,
        "max_yaw_rate_inconsistency_radps": horizon_config.max_yaw_rate_inconsistency_radps,
        "corridor_hinge_weight": corridor_hinge_weight,
        "corridor_hinge_thresh_m": corridor_hinge_thresh_m,
        "unused_yaw_rate_action_weight": unused_yaw_rate_action_weight,
        "drop_unused_yaw_rate": drop_unused_yaw_rate,
        "causal_reward_align": causal_reward_align,
        "center_regime_rewards": center_regime_rewards,
        "regime_reward_offsets": (
            {f"{w}/{n}": v for (w, n), v in regime_offsets.items()} if regime_offsets else None
        ),
        "hw_dr_prob": hw_dr_prob,
        "hw_dr_max_odom_delay_ticks": hw_dr_max_odom_delay_ticks,
        "hw_dr_max_actuator_lag_s": hw_dr_max_actuator_lag_s,
        "hw_dr_thrust_scale_jitter": hw_dr_thrust_scale_jitter,
        "warmstart_k_dn": warmstart_k_dn,
        "warmstart_k_dpsi": warmstart_k_dpsi,
        "warmstart_steps": warmstart_steps,
        "warmstart_fit": warmstart_fit,
        "warmstart_init_eval": warmstart_init_eval,
        "decouple_path_tangent": decouple_path_tangent,
        "best_mean_reward": float(callback.best_mean_reward) if math.isfinite(callback.best_mean_reward) else None,
        "best_eval_cte_mm": float(callback.best_eval_cte_mm) if math.isfinite(callback.best_eval_cte_mm) else None,
        "best_balanced_eval_cte_mm": (
            float(callback.best_balanced_cte_mm) if math.isfinite(callback.best_balanced_cte_mm) else None
        ),
        "eval_history": callback.eval_history,
        "best_snapshot": best_export,
        "best_cte_snapshot": best_cte_export,
        "best_balanced_snapshot": best_balanced_export,
        "final_snapshot": final_export,
    }
    (root / "train_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(f"DONE: {json.dumps(summary)}", flush=True)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--run-prefix", default="v9r5_horizon")
    parser.add_argument("--contract", type=Path, default=DEFAULT_CONTRACT)
    parser.add_argument("--solver-lib", help="Path to libusv_acados_backend.so")
    parser.add_argument("--total-steps", type=int, default=393_216)
    parser.add_argument("--n-envs", type=int, default=16)
    parser.add_argument("--n-steps", type=int, default=512)
    parser.add_argument("--batch-size", type=int, default=1024)
    parser.add_argument("--n-epochs", type=int, default=10)
    parser.add_argument("--learning-rate", type=float, default=3.0e-4)
    parser.add_argument("--clip-range", type=float, default=0.20)
    parser.add_argument("--gamma", type=float, default=0.99)
    parser.add_argument("--gae-lambda", type=float, default=0.95)
    parser.add_argument("--ent-coef", type=float, default=0.0015)
    parser.add_argument("--log-std-init", type=float, default=-0.8)
    parser.add_argument("--log-std-max-end", type=float, default=None)
    parser.add_argument("--log-std-min", type=float, default=-3.0)
    parser.add_argument("--eval-freq-steps", type=int, default=32_768)
    parser.add_argument("--min-best-save-steps", type=int, default=0)
    parser.add_argument("--n-eval-episodes", type=int, default=27)
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--out-root", type=Path, default=None)
    parser.add_argument("--yaw-rate-consistency-mode", choices=YAW_RATE_CONSISTENCY_MODES, default="legacy")
    parser.add_argument("--max-yaw-rate-inconsistency-radps", type=float, default=0.05)
    parser.add_argument("--corridor-hinge-weight", type=float, default=0.0)
    parser.add_argument("--corridor-hinge-thresh-m", type=float, default=0.20)
    parser.add_argument("--unused-yaw-rate-action-weight", type=float, default=0.0)
    parser.add_argument("--drop-unused-yaw-rate", action=argparse.BooleanOptionalAction, default=False)
    parser.add_argument("--causal-reward-align", action=argparse.BooleanOptionalAction, default=False)
    parser.add_argument("--center-regime-rewards", action=argparse.BooleanOptionalAction, default=False)
    parser.add_argument("--hw-dr-prob", type=float, default=0.0)
    parser.add_argument("--hw-dr-max-odom-delay-ticks", type=int, default=1)
    parser.add_argument("--hw-dr-max-actuator-lag-s", type=float, default=0.10)
    parser.add_argument("--hw-dr-thrust-scale-jitter", type=float, default=0.05)
    parser.add_argument("--warmstart-k-dn", type=float, default=0.0)
    parser.add_argument("--warmstart-k-dpsi", type=float, default=0.0)
    parser.add_argument("--warmstart-steps", type=int, default=250)
    parser.add_argument("--decouple-path-tangent", action=argparse.BooleanOptionalAction, default=True)
    args = parser.parse_args()
    train_seed(
        seed=args.seed,
        run_prefix=args.run_prefix,
        contract_path=args.contract,
        solver_lib=args.solver_lib,
        total_steps=args.total_steps,
        n_envs=args.n_envs,
        n_steps=args.n_steps,
        batch_size=args.batch_size,
        n_epochs=args.n_epochs,
        learning_rate=args.learning_rate,
        clip_range=args.clip_range,
        gamma=args.gamma,
        gae_lambda=args.gae_lambda,
        ent_coef=args.ent_coef,
        log_std_init=args.log_std_init,
        log_std_max_end=args.log_std_max_end,
        log_std_min=args.log_std_min,
        eval_freq_steps=args.eval_freq_steps,
        min_best_save_steps=args.min_best_save_steps,
        n_eval_episodes=args.n_eval_episodes,
        device=args.device,
        out_root=args.out_root,
        yaw_rate_consistency_mode=args.yaw_rate_consistency_mode,
        max_yaw_rate_inconsistency_radps=args.max_yaw_rate_inconsistency_radps,
        corridor_hinge_weight=args.corridor_hinge_weight,
        corridor_hinge_thresh_m=args.corridor_hinge_thresh_m,
        unused_yaw_rate_action_weight=args.unused_yaw_rate_action_weight,
        drop_unused_yaw_rate=args.drop_unused_yaw_rate,
        causal_reward_align=args.causal_reward_align,
        center_regime_rewards=args.center_regime_rewards,
        hw_dr_prob=args.hw_dr_prob,
        hw_dr_max_odom_delay_ticks=args.hw_dr_max_odom_delay_ticks,
        hw_dr_max_actuator_lag_s=args.hw_dr_max_actuator_lag_s,
        hw_dr_thrust_scale_jitter=args.hw_dr_thrust_scale_jitter,
        warmstart_k_dn=args.warmstart_k_dn,
        warmstart_k_dpsi=args.warmstart_k_dpsi,
        warmstart_steps=args.warmstart_steps,
        decouple_path_tangent=args.decouple_path_tangent,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
