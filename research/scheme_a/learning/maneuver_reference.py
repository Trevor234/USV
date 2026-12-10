#!/usr/bin/env python3
"""方案 A 机动参考生成器兼容薄壳 — 委托给单一真源 `usv_rl.maneuver_reference`。"""
from __future__ import annotations

from pathlib import Path
import sys

try:
    from usv_rl.maneuver_reference import (
        MANEUVER_TYPES,
        _smooth_step,
        generate_maneuver_path_and_profile,
    )
except ImportError:
    _USV_RL_ROOT = Path(__file__).resolve().parents[3] / "usv_rl"
    if _USV_RL_ROOT.is_dir() and str(_USV_RL_ROOT) not in sys.path:
        sys.path.insert(0, str(_USV_RL_ROOT))
    from usv_rl.maneuver_reference import (
        MANEUVER_TYPES,
        _smooth_step,
        generate_maneuver_path_and_profile,
    )

__all__ = ["MANEUVER_TYPES", "_smooth_step", "generate_maneuver_path_and_profile"]
