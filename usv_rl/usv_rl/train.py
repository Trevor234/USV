"""PPO 训练 CLI 薄入口（方案 C / 方案 A 融合闭环共用）。

用法:
    python -m usv_rl.train --run-name v0 --total-steps 10000000
    python -m usv_rl.train --run-name v0 --stage s4_dr
    python -m usv_rl.train --run-name v0 --config configs/release/scheme_a_v8_dob.yaml
    python -m usv_rl.train --run-name v0 --resume <artifacts>/rl_models/v0/s3_mix/model.zip

核心实现已解耦至：
- `usv_rl.config`: 递归深合并配置与键校验
- `usv_rl.envs.factory`: 训练/评估环境工厂
- `usv_rl.policies`: SE(2) & Z2 等变策略与对称归一化
- `usv_rl.training`: 设备、学习率调度、同步评估回调与课程执行器
"""
from __future__ import annotations

import argparse
import time

from usv_rl.config import USV_RL_ROOT as ROOT, load_configs
from usv_rl.envs.factory import build_vec_env, make_env_fn
from usv_rl.training import (
    SyncVecNormalizeEvalCallback,
    describe_device,
    linear_schedule_fn,
    resolve_device,
    run_training,
    segment_linear_schedule_fn,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="USV PPO 训练入口")
    parser.add_argument("--run-name", default=f"run_{time.strftime('%Y%m%d_%H%M%S')}")
    parser.add_argument("--config", default=None, help="覆盖 YAML（ppo_override/env_override）")
    parser.add_argument("--total-steps", type=int, default=None, help="覆盖课程总步数")
    parser.add_argument("--stage", default=None, help="只训练指定课程阶段")
    parser.add_argument("--n-envs", type=int, default=None)
    parser.add_argument("--resume", default=None, help="model.zip 路径（需同目录 vecnormalize.pkl）")
    parser.add_argument("--no-subproc", action="store_true")
    parser.add_argument(
        "--device",
        default=None,
        help="覆盖 ppo.yaml 的 device：cpu | cuda | auto（默认取配置，即 cpu）",
    )
    parser.add_argument(
        "--finetune-lr",
        type=float,
        default=None,
        help="续训峰值学习率；仅 --resume 时有效，需单一课程阶段",
    )
    parser.add_argument("--seed", type=int, default=None, help="覆盖 ppo.yaml 的 seed")
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    run_training(
        run_name=args.run_name,
        config_path=args.config,
        total_steps=args.total_steps,
        stage=args.stage,
        n_envs=args.n_envs,
        resume=args.resume,
        no_subproc=args.no_subproc,
        device_override=args.device,
        finetune_lr=args.finetune_lr,
        seed_override=args.seed,
    )


__all__ = [
    "ROOT",
    "load_configs",
    "make_env_fn",
    "build_vec_env",
    "resolve_device",
    "describe_device",
    "linear_schedule_fn",
    "segment_linear_schedule_fn",
    "SyncVecNormalizeEvalCallback",
    "build_parser",
    "run_training",
    "main",
]


if __name__ == "__main__":
    main()
