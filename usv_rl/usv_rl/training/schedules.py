"""PPO 学习率调度器（从头训练与按段续训）。"""
from __future__ import annotations


def linear_schedule_fn(initial_lr: float):
    """SB3 调度接口：progress_remaining ∈ [0,1] 线性衰减到 0。"""
    def func(progress_remaining: float) -> float:
        return progress_remaining * initial_lr
    return func


def segment_linear_schedule_fn(peak_lr: float, base_steps: int, segment_steps: int):
    """续训专用线性调度：按**本段**步数归一化，不再按整个训练史归一化。

    直接复用 linear_schedule_fn 的问题是 progress_remaining 由 SB3 以
    (total_timesteps - num_timesteps)/total_timesteps 计算；续训时 num_timesteps
    已经是 1e7 量级，而本段只有 1.5e6 步，progress_remaining 起步就 ~0.87，
    peak 却按"剩余整个训练史"衰到段末 —— 实际学习率落到 1e-6 量级，等于空转。
    这里把段首映射到 peak、段末映射到 0：p0 = 段步数/(历史+段步数) 是段首的
    progress_remaining，段内线性衰减。
    """
    p0 = segment_steps / float(base_steps + segment_steps)

    def fn(progress_remaining: float) -> float:
        return float(max(0.0, min(1.0, progress_remaining / p0)) * peak_lr)

    return fn


__all__ = ["linear_schedule_fn", "segment_linear_schedule_fn"]
