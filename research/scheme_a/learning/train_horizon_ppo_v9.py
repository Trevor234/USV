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
from eval_robustness_ablation import GP_POOLED
from horizon_ppo_v9 import (
    ACTION_V9_DIM,
    EquivariantHorizonPolicy,
    HorizonFusionEnv,
    SymmetricVecNormalizeV3,
    export_horizon_policy_snapshot,
)

DEFAULT_CONTRACT = E2_V2
EXPECTED_E2_V2_SHA256 = "bf413e6903cf59e8b9def3157d78c6edc223b474c3ee93974a492888016c2452"

WORKDIR_D = Path(
    "/home/trevor/MPC/03_方案A_研发全周期产物库/08_后续研发与新批次产物/"
    "scheme_A_oe_paper_v9_horizon_ppo_work"
)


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
):
    def _init():
        kwargs = {}
        if eval_schedule is not None:
            kwargs["eval_schedule"] = eval_schedule
        env = HorizonFusionEnv(contract_path=contract_path, gp_snapshot=GP_POOLED, **kwargs)
        env.reset(seed=seed + rank)
        return Monitor(env)

    return _init


def _evaluate_horizon_schedule(
    eval_env: SymmetricVecNormalizeV3,
    n_episodes: int,
    model=None,
) -> dict:
    """Evaluate a deterministic eval schedule once, returning reward, CTE RMSE (mm), and progress."""
    eval_env.training = False
    eval_env.norm_reward = False
    eval_env.env_method("reset_eval_cycle")
    obs = eval_env.reset()
    ep_rews: list[float] = []
    ep_ctes_mm: list[float] = []
    ep_progs_m: list[float] = []
    ep_lens: list[int] = []
    ep_succs: list[bool] = []
    cur_rew = 0.0
    cur_ct2: list[float] = []
    cur_len = 0
    while len(ep_rews) < n_episodes:
        if model is None:
            actions = np.zeros((eval_env.num_envs, ACTION_V9_DIM), dtype=np.float32)
        else:
            actions, _ = model.predict(obs, deterministic=True)
        obs, rewards, dones, infos = eval_env.step(actions)
        info = infos[0]
        cur_rew += float(rewards[0])
        cur_ct2.append(float(info["e_ct"]) ** 2)
        cur_len += 1
        if bool(dones[0]):
            ep_rews.append(cur_rew)
            ep_ctes_mm.append(math.sqrt(sum(cur_ct2) / max(1, len(cur_ct2))) * 1000.0)
            ep_progs_m.append(float(info["traveled_s"]))
            ep_lens.append(cur_len)
            ep_succs.append(bool(info.get("is_success", False)))
            cur_rew = 0.0
            cur_ct2 = []
            cur_len = 0
    return {
        "mean_reward": float(np.mean(ep_rews)),
        "std_reward": float(np.std(ep_rews)),
        "mean_cte_mm": float(np.mean(ep_ctes_mm)),
        "mean_prog_m": float(np.mean(ep_progs_m)),
        "mean_ep_length": float(np.mean(ep_lens)),
        "success_rate": float(np.mean(ep_succs)),
    }


class SyncVecNormalizeHorizonEvalCallback(BaseCallback):
    """Single-pass deterministic evaluator saving both max-reward (`best`) and min-CTE (`best_cte`)."""

    def __init__(
        self,
        eval_env: SymmetricVecNormalizeV3,
        *,
        train_env: SymmetricVecNormalizeV3,
        best_dir: Path,
        best_cte_dir: Path,
        log_path: Path,
        eval_freq: int,
        n_eval_episodes: int,
        d12_eval_cte_mm: float,
        min_eval_prog_m: float,
        verbose: int = 1,
    ) -> None:
        super().__init__(verbose=verbose)
        self.eval_env = eval_env
        self._train_env_ref = train_env
        self.best_dir = Path(best_dir)
        self.best_cte_dir = Path(best_cte_dir)
        self.log_path = Path(log_path)
        self.eval_freq = int(eval_freq)
        self.n_eval_episodes = int(n_eval_episodes)
        self.d12_eval_cte_mm = float(d12_eval_cte_mm)
        self.min_eval_prog_m = float(min_eval_prog_m)
        self.best_mean_reward = -math.inf
        self.best_eval_cte_mm = math.inf
        self.last_mean_reward = -math.inf
        self.eval_history: list[dict] = []

    def _save_bundle(self, target_dir: Path) -> None:
        target_dir.mkdir(parents=True, exist_ok=True)
        self.model.save(target_dir / "best_model.zip")
        self._train_env_ref.save(target_dir / "vecnormalize.pkl")

    def _on_step(self) -> bool:
        if self.eval_freq <= 0 or self.n_calls % self.eval_freq != 0:
            return True
        if self._train_env_ref.norm_obs:
            self.eval_env.obs_rms = self._train_env_ref.obs_rms
        self.eval_env.ret_rms = self._train_env_ref.ret_rms

        stats = _evaluate_horizon_schedule(self.eval_env, self.n_eval_episodes, model=self.model)
        mean_rew = stats["mean_reward"]
        mean_cte = stats["mean_cte_mm"]
        mean_prog = stats["mean_prog_m"]
        self.last_mean_reward = mean_rew

        entry = {"timesteps": int(self.num_timesteps), **stats}
        self.eval_history.append(entry)
        self.log_path.mkdir(parents=True, exist_ok=True)
        (self.log_path / "eval_history.json").write_text(
            json.dumps(self.eval_history, indent=2) + "\n", encoding="utf-8",
        )

        self.logger.record("eval/mean_reward", mean_rew)
        self.logger.record("eval/mean_cte_mm", mean_cte)
        self.logger.record("eval/mean_prog_m", mean_prog)
        self.logger.record("eval/mean_ep_length", stats["mean_ep_length"])
        self.logger.record("eval/success_rate", stats["success_rate"])
        self.logger.dump(self.num_timesteps)

        print(
            f"Eval num_timesteps={self.num_timesteps} eval_cte_mm={mean_cte:.3f} "
            f"(vs D12={mean_cte - self.d12_eval_cte_mm:+.3f}) eval_prog_m={mean_prog:.2f} "
            f"(min={self.min_eval_prog_m:.2f}) mean_reward={mean_rew:.2f} +/- {stats['std_reward']:.2f} "
            f"success_rate={stats['success_rate']:.4f}",
            flush=True,
        )

        if mean_rew > self.best_mean_reward:
            self.best_mean_reward = mean_rew
            self._save_bundle(self.best_dir)
            print("New best mean reward!", flush=True)

        if mean_cte < self.best_eval_cte_mm and mean_prog >= self.min_eval_prog_m:
            self.best_eval_cte_mm = mean_cte
            self._save_bundle(self.best_cte_dir)
            print("New best eval CTE!", flush=True)
        return True


def _export_saved_checkpoint(
    ckpt_dir: Path,
    raw_eval: DummyVecEnv,
    checkpoint_name: str,
    extra_meta: dict,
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
    ent_coef: float = 0.0015,
    log_std_init: float = -0.8,
    eval_freq_steps: int = 32_768,
    n_eval_episodes: int = 27,
    device: str = "cuda",
    out_root: Path | None = None,
) -> dict:
    t0 = time.monotonic()
    contract_path = Path(contract_path)
    contract_sha256, contract_lead_s = _verify_contract_metadata(contract_path)

    root = (out_root or (WORKDIR_D / "rl_models")) / f"{run_prefix}_s{seed}"
    best_dir = root / "best"
    best_cte_dir = root / "best_cte"
    final_dir = root / "final"
    best_dir.mkdir(parents=True, exist_ok=True)
    best_cte_dir.mkdir(parents=True, exist_ok=True)
    final_dir.mkdir(parents=True, exist_ok=True)

    resolved_device = "cuda" if device == "cuda" and torch.cuda.is_available() else "cpu"
    print(
        f"device={resolved_device} run_prefix={run_prefix} seed={seed} "
        f"n_envs={n_envs} total_steps={total_steps} lr={learning_rate} "
        f"ent_coef={ent_coef} log_std_init={log_std_init}",
        flush=True,
    )
    print(
        f"contract={contract_path} sha256={contract_sha256} lead_s={contract_lead_s}",
        flush=True,
    )

    train_fns = [make_horizon_env(seed, rank=i, contract_path=contract_path) for i in range(n_envs)]
    raw_train = SubprocVecEnv(train_fns, start_method="spawn") if n_envs > 1 else DummyVecEnv(train_fns)
    train_env = SymmetricVecNormalizeV3(raw_train, norm_obs=True, norm_reward=True, clip_obs=10.0)

    eval_seed = 900_000 + seed * 100
    eval_schedule = build_deterministic_eval_schedule(eval_seed, n_episodes=n_eval_episodes)
    raw_eval = DummyVecEnv([
        make_horizon_env(eval_seed, rank=0, eval_schedule=eval_schedule, contract_path=contract_path),
    ])
    eval_env = SymmetricVecNormalizeV3(raw_eval, norm_obs=True, norm_reward=False, clip_obs=10.0)
    eval_env.training = False

    d12_eval = _evaluate_horizon_schedule(eval_env, n_eval_episodes, model=None)
    min_eval_prog_m = float(d12_eval["mean_prog_m"] - 0.35)
    print(
        f"D12 4-D eval baseline ({n_eval_episodes} eps): cte={d12_eval['mean_cte_mm']:.3f}mm "
        f"prog={d12_eval['mean_prog_m']:.2f}m (min_eval_prog_m={min_eval_prog_m:.2f}m) "
        f"rew={d12_eval['mean_reward']:.2f}",
        flush=True,
    )

    callback = SyncVecNormalizeHorizonEvalCallback(
        eval_env,
        train_env=train_env,
        best_dir=best_dir,
        best_cte_dir=best_cte_dir,
        log_path=root / "eval_logs",
        eval_freq=max(1, eval_freq_steps // n_envs),
        n_eval_episodes=n_eval_episodes,
        d12_eval_cte_mm=d12_eval["mean_cte_mm"],
        min_eval_prog_m=min_eval_prog_m,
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
        best_export = _export_saved_checkpoint(
            best_dir, raw_eval, "best",
            {"seed": seed, "best_mean_reward": float(callback.best_mean_reward), "total_steps": total_steps},
        )
        best_cte_export = _export_saved_checkpoint(
            best_cte_dir, raw_eval, "best_cte",
            {"seed": seed, "best_eval_cte_mm": float(callback.best_eval_cte_mm), "total_steps": total_steps},
        )
    finally:
        train_env.close()
        eval_env.close()

    summary = {
        "seed": seed,
        "run_prefix": run_prefix,
        "contract_path": str(contract_path),
        "contract_sha256": contract_sha256,
        "contract_lead_s": contract_lead_s,
        "total_steps": total_steps,
        "wall_time_s": round(time.monotonic() - t0, 2),
        "d12_eval_cte_mm": d12_eval["mean_cte_mm"],
        "d12_eval_prog_m": d12_eval["mean_prog_m"],
        "d12_eval_reward": d12_eval["mean_reward"],
        "best_mean_reward": float(callback.best_mean_reward) if math.isfinite(callback.best_mean_reward) else None,
        "best_eval_cte_mm": float(callback.best_eval_cte_mm) if math.isfinite(callback.best_eval_cte_mm) else None,
        "eval_history": callback.eval_history,
        "best_snapshot": best_export,
        "best_cte_snapshot": best_cte_export,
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
    parser.add_argument("--total-steps", type=int, default=393_216)
    parser.add_argument("--n-envs", type=int, default=16)
    parser.add_argument("--learning-rate", type=float, default=3.0e-4)
    parser.add_argument("--ent-coef", type=float, default=0.0015)
    parser.add_argument("--log-std-init", type=float, default=-0.8)
    parser.add_argument("--eval-freq-steps", type=int, default=32_768)
    parser.add_argument("--n-eval-episodes", type=int, default=27)
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--out-root", type=Path, default=None)
    args = parser.parse_args()
    train_seed(
        seed=args.seed,
        run_prefix=args.run_prefix,
        contract_path=args.contract,
        total_steps=args.total_steps,
        n_envs=args.n_envs,
        learning_rate=args.learning_rate,
        ent_coef=args.ent_coef,
        log_std_init=args.log_std_init,
        eval_freq_steps=args.eval_freq_steps,
        n_eval_episodes=args.n_eval_episodes,
        device=args.device,
        out_root=args.out_root,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
