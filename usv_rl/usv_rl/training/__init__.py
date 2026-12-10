"""PPO 训练子包：设备、调度器、回调与执行器。"""
from usv_rl.training.callbacks import SyncVecNormalizeEvalCallback
from usv_rl.training.device import describe_device, resolve_device
from usv_rl.training.runner import run_training
from usv_rl.training.schedules import linear_schedule_fn, segment_linear_schedule_fn

__all__ = [
    "SyncVecNormalizeEvalCallback",
    "describe_device",
    "resolve_device",
    "linear_schedule_fn",
    "segment_linear_schedule_fn",
    "run_training",
]
