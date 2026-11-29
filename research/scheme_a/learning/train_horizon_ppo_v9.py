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
import json
from pathlib import Path
import time

import torch
from stable_baselines3 import PPO
from stable_baselines3.common.callbacks import EvalCallback
from stable_baselines3.common.monitor import Monitor
from stable_baselines3.common.vec_env import DummyVecEnv, SubprocVecEnv, VecNormalize

from eval_robustness_ablation import CONTRACT, GP_POOLED
from horizon_ppo_v9 import (
    EquivariantHorizonPolicy,
    HorizonFusionEnv,
    SymmetricVecNormalizeV3,
    export_horizon_policy_snapshot,
)

WORKDIR_D = Path(
    "/home/trevor/MPC/03_方案A_研发全周期产物库/08_后续研发与新批次产物/"
    "scheme_A_oe_paper_v9_horizon_ppo_work"
)


def linear_floor_schedule(initial_lr: float, floor_frac: float = 0.1):
    """Linearly decay learning rate down to `floor_frac * initial_lr` floor."""
    init = float(initial_lr)
    floor = float(floor_frac)

    def _schedule(progress_remaining: float) -> float:
        return init * max(floor, float(progress_remaining))

    return _schedule


def build_deterministic_eval_schedule(
    eval_seed: int, n_episodes: int = 18,
) -> list[tuple[str, str, str, int]]:
    """Deterministic schedule spanning 3 mismatch buckets x 3 coupled regimes x 2 repeats."""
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
):
    def _init():
        kwargs = {}
        if eval_schedule is not None:
            kwargs["eval_schedule"] = eval_schedule
        env = HorizonFusionEnv(contract_path=CONTRACT, gp_snapshot=GP_POOLED, **kwargs)
        env.reset(seed=seed + rank)
        return Monitor(env)

    return _init


class SyncVecNormalizeHorizonEvalCallback(EvalCallback):
    """Sync SymmetricVecNormalizeV3 stats to eval env and pair best vecnormalize.pkl."""

    def __init__(self, *args, train_env: VecNormalize, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._train_env_ref = train_env

    def _on_step(self) -> bool:
        train_norm = self._train_env_ref
        if isinstance(train_norm, VecNormalize):
            if train_norm.norm_obs:
                self.eval_env.obs_rms = train_norm.obs_rms
            self.eval_env.ret_rms = train_norm.ret_rms
        self.eval_env.training = False
        self.eval_env.norm_reward = False
        if self.eval_freq > 0 and self.n_calls % self.eval_freq == 0:
            self.eval_env.env_method("reset_eval_cycle")
        prev_best = getattr(self, "best_mean_reward", None)
        keep_training = super()._on_step()
        new_best = getattr(self, "best_mean_reward", None)
        if (
            self.best_model_save_path is not None
            and new_best is not None
            and (prev_best is None or new_best > prev_best)
        ):
            venv = self.model.get_vec_normalize_env()
            if venv is not None:
                save_dir = Path(self.best_model_save_path)
                save_dir.mkdir(parents=True, exist_ok=True)
                venv.save(save_dir / "vecnormalize.pkl")
        return keep_training


def train_seed(
    *,
    seed: int = 42,
    run_prefix: str = "v9r2_horizon",
    total_steps: int = 262_144,
    n_envs: int = 16,
    n_steps: int = 512,
    batch_size: int = 1024,
    n_epochs: int = 10,
    learning_rate: float = 3.0e-4,
    lr_floor_frac: float = 0.1,
    clip_range: float = 0.20,
    ent_coef: float = 0.002,
    log_std_init: float = -0.7,
    eval_freq_steps: int = 32_768,
    n_eval_episodes: int = 18,
    device: str = "cuda",
    out_root: Path | None = None,
) -> dict:
    t0 = time.monotonic()
    root = (out_root or (WORKDIR_D / "rl_models")) / f"{run_prefix}_s{seed}"
    best_dir = root / "best"
    final_dir = root / "final"
    best_dir.mkdir(parents=True, exist_ok=True)
    final_dir.mkdir(parents=True, exist_ok=True)

    resolved_device = "cuda" if device == "cuda" and torch.cuda.is_available() else "cpu"
    print(
        f"device={resolved_device} run_prefix={run_prefix} seed={seed} "
        f"n_envs={n_envs} total_steps={total_steps} lr={learning_rate}",
        flush=True,
    )

    train_fns = [make_horizon_env(seed, rank=i) for i in range(n_envs)]
    raw_train = SubprocVecEnv(train_fns, start_method="spawn") if n_envs > 1 else DummyVecEnv(train_fns)
    train_env = SymmetricVecNormalizeV3(raw_train, norm_obs=True, norm_reward=True, clip_obs=10.0)

    eval_seed = 900_000 + seed * 100
    eval_schedule = build_deterministic_eval_schedule(eval_seed, n_episodes=n_eval_episodes)
    raw_eval = DummyVecEnv([make_horizon_env(eval_seed, rank=0, eval_schedule=eval_schedule)])
    eval_env = SymmetricVecNormalizeV3(raw_eval, norm_obs=True, norm_reward=False, clip_obs=10.0)
    eval_env.training = False

    callback = SyncVecNormalizeHorizonEvalCallback(
        eval_env,
        train_env=train_env,
        best_model_save_path=str(best_dir),
        log_path=str(root / "eval_logs"),
        eval_freq=max(1, eval_freq_steps // n_envs),
        n_eval_episodes=n_eval_episodes,
        deterministic=True,
        verbose=1,
    )

    model = PPO(
        EquivariantHorizonPolicy,
        train_env,
        learning_rate=linear_floor_schedule(learning_rate, floor_frac=lr_floor_frac),
        n_steps=n_steps,
        batch_size=batch_size,
        n_epochs=n_epochs,
        gamma=0.99,
        gae_lambda=0.95,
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

    try:
        model.learn(total_timesteps=total_steps, callback=callback, progress_bar=False)
        model.save(final_dir / "model.zip")
        train_env.save(final_dir / "vecnormalize.pkl")
        final_export = export_horizon_policy_snapshot(
            model, train_env, final_dir / "horizon_policy.json",
            extra_meta={"seed": seed, "checkpoint": "final", "total_steps": total_steps},
        )
        best_export = None
        if (best_dir / "best_model.zip").is_file() and (best_dir / "vecnormalize.pkl").is_file():
            best_vn = SymmetricVecNormalizeV3.load(str(best_dir / "vecnormalize.pkl"), raw_eval)
            best_vn.training = False
            best_vn.norm_reward = False
            best_model = PPO.load(str(best_dir / "best_model.zip"), device="cpu")
            best_export = export_horizon_policy_snapshot(
                best_model, best_vn, best_dir / "horizon_policy.json",
                extra_meta={
                    "seed": seed, "checkpoint": "best",
                    "best_mean_reward": float(callback.best_mean_reward),
                    "total_steps": total_steps,
                },
            )
    finally:
        train_env.close()
        eval_env.close()

    summary = {
        "seed": seed,
        "total_steps": total_steps,
        "wall_time_s": round(time.monotonic() - t0, 2),
        "best_mean_reward": float(callback.best_mean_reward) if callback.best_mean_reward is not None else None,
        "best_snapshot": best_export,
        "final_snapshot": final_export,
    }
    (root / "train_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(f"DONE: {json.dumps(summary)}", flush=True)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--run-prefix", default="v9r2_horizon")
    parser.add_argument("--total-steps", type=int, default=262_144)
    parser.add_argument("--n-envs", type=int, default=16)
    parser.add_argument("--learning-rate", type=float, default=3.0e-4)
    parser.add_argument("--eval-freq-steps", type=int, default=32_768)
    parser.add_argument("--n-eval-episodes", type=int, default=18)
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--out-root", type=Path, default=None)
    args = parser.parse_args()
    train_seed(
        seed=args.seed,
        run_prefix=args.run_prefix,
        total_steps=args.total_steps,
        n_envs=args.n_envs,
        learning_rate=args.learning_rate,
        eval_freq_steps=args.eval_freq_steps,
        n_eval_episodes=args.n_eval_episodes,
        device=args.device,
        out_root=args.out_root,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
