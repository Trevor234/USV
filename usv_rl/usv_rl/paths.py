"""运行产物目录解析 —— 唯一真源。

训练产物（rl_models/ 与 rl_runs/）集中到 usv_rl/artifacts/ 下（与
usv_mpc_ws/artifacts/ 对称），与源码包 usv_rl/usv_rl/ 分离。需要覆盖位置时设
USV_ARTIFACTS_DIR。

本模块刻意不做「旧位置回退」：训练入口会自动 mkdir，若在找不到 artifacts/
时静默回落到旧目录，会让产物在两个位置各写一半且无从察觉。
"""
import os
from pathlib import Path

__all__ = [
    "PROJECT_ROOT",
    "ARTIFACTS_ROOT",
    "RL_MODELS",
    "RL_RUNS",
    "SCHEME_A_LEARNING_DIR",
]

# <repo>/usv_rl/usv_rl/paths.py -> <repo>
PROJECT_ROOT = Path(__file__).resolve().parents[2]
_USV_RL_ROOT = Path(__file__).resolve().parents[1]

# 空字符串（`export USV_ARTIFACTS_DIR=`）视同未设置——否则 Path("") == "."，
# 产物会静默落到当前工作目录。相对路径按 cwd 解析后统一 resolve。
_override = os.environ.get("USV_ARTIFACTS_DIR", "").strip()
ARTIFACTS_ROOT = (
    Path(_override).expanduser() if _override else _USV_RL_ROOT / "artifacts"
).resolve()

RL_MODELS = ARTIFACTS_ROOT / "rl_models"
RL_RUNS = ARTIFACTS_ROOT / "rl_runs"

_scheme_a_override = os.environ.get("USV_SCHEME_A_LEARNING_DIR", "").strip()
SCHEME_A_LEARNING_DIR = (
    Path(_scheme_a_override).expanduser()
    if _scheme_a_override
    else PROJECT_ROOT / "research" / "scheme_a" / "learning"
).resolve()
