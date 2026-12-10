"""训练期评估与归一化统计同步回调。"""
from __future__ import annotations

from pathlib import Path

from stable_baselines3.common.callbacks import EvalCallback
from stable_baselines3.common.vec_env import VecNormalize


class SyncVecNormalizeEvalCallback(EvalCallback):
    """每次评估前把训练 VecNormalize 的 obs 统计同步给评估环境（SB3 官方示例模式）。"""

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
        prev_best = getattr(self, "best_mean_reward", None)
        keep_training = super()._on_step()
        new_best = getattr(self, "best_mean_reward", None)
        # best_model.zip 没有配对归一化统计就等于不可用（外部评估/导出都要它）。
        # EvalCallback 自己没有 save_vecnormalize 参数（只有 CheckpointCallback 有），
        # 所以在"最优模型刚被刷新"这一刻手动存一份。
        if (self.best_model_save_path is not None and new_best is not None
                and (prev_best is None or new_best > prev_best)):
            venv = self.model.get_vec_normalize_env()
            if venv is not None:
                Path(self.best_model_save_path).mkdir(parents=True, exist_ok=True)
                venv.save(Path(self.best_model_save_path) / "vecnormalize.pkl")
        return keep_training


__all__ = ["SyncVecNormalizeEvalCallback"]
