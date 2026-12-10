"""向后兼容垫片：保持历史 model.zip / vecnormalize.pkl 反序列化路径稳定。

本体已迁至 `usv_rl.policies.equivariant`。SB3 保存的检查点与 pickle 序列化
`SymmetricVecNormalize` 时按模块路径 `usv_rl.equivariant_policy` 查找类对象，
因此保留本模块做透明 re-export。
"""
from usv_rl.policies.equivariant import (
    ACTION_SWAP_MATRIX,
    ODD_OBS_IDXS,
    SE2_MASK,
    Z2_PERM_MATRIX,
    EquivariantActorCriticPolicy,
    SymmetricVecNormalize,
    canonicalize_se2_np,
    mirror_obs_np,
    symmetrize_obs_rms,
)

__all__ = [
    "ODD_OBS_IDXS",
    "SE2_MASK",
    "ACTION_SWAP_MATRIX",
    "Z2_PERM_MATRIX",
    "mirror_obs_np",
    "canonicalize_se2_np",
    "symmetrize_obs_rms",
    "SymmetricVecNormalize",
    "EquivariantActorCriticPolicy",
]
