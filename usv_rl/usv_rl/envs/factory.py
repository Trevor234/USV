"""训练与评估共享的环境工厂（打破 evaluate -> train 的反向依赖）。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import gymnasium as gym
from stable_baselines3.common.monitor import Monitor
from stable_baselines3.common.vec_env import DummyVecEnv, SubprocVecEnv, VecNormalize

import usv_rl.envs as envs_pkg


def make_env_fn(env_cfg: dict[str, Any], seed: int, fusion_cfg: dict[str, Any] | None = None):
    """返回单个环境构造函数：FUSION_ENV=1 走方案 A 融合闭环，否则走方案 C 环境。"""
    fusion_factory = envs_pkg.make_env_factory(dict(env_cfg), seed, fusion_cfg=fusion_cfg)
    if fusion_factory is not None:
        return fusion_factory

    def _init():
        env = gym.make(envs_pkg._ENV_ID, **env_cfg)
        env.reset(seed=seed)
        return Monitor(env)

    return _init


def build_vec_env(
    env_cfg: dict[str, Any],
    n_envs: int,
    base_seed: int,
    use_subproc: bool,
    fusion_cfg: dict[str, Any] | None = None,
):
    """构造单进程 DummyVecEnv 或多进程 SubprocVecEnv。"""
    fns = [
        make_env_fn(dict(env_cfg), base_seed + i, fusion_cfg=fusion_cfg)
        for i in range(n_envs)
    ]
    if use_subproc and n_envs > 1:
        return SubprocVecEnv(fns, start_method="spawn")
    return DummyVecEnv(fns)


def build_eval_env(
    env_cfg: dict[str, Any],
    seed: int,
    vecnorm_path: str | Path | None = None,
    *,
    vecnormalize_cfg: dict[str, Any] | None = None,
    fusion_cfg: dict[str, Any] | None = None,
    vecnorm_cls: type[VecNormalize] = VecNormalize,
) -> VecNormalize:
    """构造单环境评估 VecNormalize（恒定 training=False, norm_reward=False）。"""
    venv = DummyVecEnv([make_env_fn(dict(env_cfg), seed, fusion_cfg=fusion_cfg)])
    if vecnorm_path and Path(vecnorm_path).exists():
        venv = VecNormalize.load(str(vecnorm_path), venv)
    else:
        options = {k: v for k, v in (vecnormalize_cfg or {}).items() if k != "norm_reward"}
        venv = vecnorm_cls(venv, training=False, norm_reward=False, **options)
    venv.training = False
    venv.norm_reward = False
    return venv


__all__ = ["make_env_fn", "build_vec_env", "build_eval_env"]
