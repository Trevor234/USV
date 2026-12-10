"""配置加载、递归深合并与键白名单校验（纯标准库 + PyYAML）。

默认基础配置位于 `configs/base/{ppo,env}.yaml`（兼容根目录旧路径 `configs/{ppo,env}.yaml`）。
实验覆盖配置支持只写增量字段（通过 `deep_merge` 递归合并嵌套字典），并对未知键
fail-fast 报错，防止拼写错误静默失效。
"""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import yaml

USV_RL_ROOT = Path(__file__).resolve().parents[1]
CONFIGS_DIR = USV_RL_ROOT / "configs"

_ALLOWED_OVERRIDE_TOP_KEYS = frozenset({"ppo_override", "env_override"})
_EXTRA_PPO_TOP_KEYS = frozenset({"fusion"})
_EXTRA_POLICY_KWARG_KEYS = frozenset({"equivariant_z2_se2", "log_std_init"})
_ALLOWED_FUSION_KEYS = frozenset({
    "lambda_pi",
    "r_qpi_u0",
    "one_tick_delay",
    "symmetrize_z2",
    "smooth_ood",
    "dob_enabled",
    "dob_pole_force",
    "dob_pole_moment",
    "dob_filter_velocity",
    "wrench_levels",
    "noise_levels",
    "smooth_gate_enabled",
    "smooth_gate_config",
})
_EXTRA_ENV_KEYS = frozenset({"use_mode_energy", "r_cm", "r_dm", "drag_ff_gain"})


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """递归合并两个字典（不修改入参；嵌套 dict 深合并，标量/列表直接覆盖）。"""
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _base_config_path(filename: str) -> Path:
    base_candidate = CONFIGS_DIR / "base" / filename
    if base_candidate.is_file():
        return base_candidate
    legacy_candidate = CONFIGS_DIR / filename
    if legacy_candidate.is_file():
        return legacy_candidate
    raise FileNotFoundError(f"找不到基础配置文件: {base_candidate}")


def resolve_config_path(config_path: str | Path) -> Path:
    """解析覆盖配置路径；若传入旧平铺路径，在 configs/{release,archive,base} 中查找并报错提示。"""
    candidate = Path(config_path)
    if candidate.is_file():
        return candidate
    if not candidate.is_absolute():
        rel_candidate = USV_RL_ROOT / candidate
        if rel_candidate.is_file():
            return rel_candidate
    # 兼容旧路径 configs/<name>.yaml -> configs/{release,archive,base}/<name>.yaml
    name = candidate.name
    for sub in ("release", "archive", "base"):
        moved = CONFIGS_DIR / sub / name
        if moved.is_file() and (len(candidate.parts) == 1 or "configs" in candidate.parts):
            return moved
    raise FileNotFoundError(f"找不到配置文件: {config_path}")


def _check_unknown_keys(
    section: str,
    actual: dict[str, Any],
    allowed: set[str] | frozenset[str],
) -> None:
    unknown = sorted(set(actual.keys()) - set(allowed))
    if unknown:
        raise ValueError(f"配置段 '{section}' 包含未知键: {unknown}（允许键: {sorted(allowed)}）")


def _validate_override(
    override: dict[str, Any],
    base_ppo: dict[str, Any],
    base_env: dict[str, Any],
) -> None:
    if not isinstance(override, dict):
        raise ValueError(f"覆盖配置根节点必须是映射（dict），实际为 {type(override).__name__}")
    _check_unknown_keys("root", override, _ALLOWED_OVERRIDE_TOP_KEYS)

    ppo_override = override.get("ppo_override")
    if ppo_override is not None:
        if not isinstance(ppo_override, dict):
            raise ValueError("ppo_override 必须是 dict")
        _check_unknown_keys("ppo_override", ppo_override, set(base_ppo.keys()) | _EXTRA_PPO_TOP_KEYS)
        for nested in ("ppo", "eval", "vecnormalize"):
            if nested in ppo_override:
                if not isinstance(ppo_override[nested], dict):
                    raise ValueError(f"ppo_override.{nested} 必须是 dict")
                _check_unknown_keys(
                    f"ppo_override.{nested}",
                    ppo_override[nested],
                    set(base_ppo[nested].keys()),
                )
        if "policy_kwargs" in ppo_override:
            if not isinstance(ppo_override["policy_kwargs"], dict):
                raise ValueError("ppo_override.policy_kwargs 必须是 dict")
            _check_unknown_keys(
                "ppo_override.policy_kwargs",
                ppo_override["policy_kwargs"],
                set(base_ppo["policy_kwargs"].keys()) | _EXTRA_POLICY_KWARG_KEYS,
            )
        if "fusion" in ppo_override:
            if not isinstance(ppo_override["fusion"], dict):
                raise ValueError("ppo_override.fusion 必须是 dict")
            _check_unknown_keys("ppo_override.fusion", ppo_override["fusion"], _ALLOWED_FUSION_KEYS)

    env_override = override.get("env_override")
    if env_override is not None:
        if not isinstance(env_override, dict):
            raise ValueError("env_override 必须是 dict")
        _check_unknown_keys("env_override", env_override, set(base_env.keys()) | _EXTRA_ENV_KEYS)


def load_configs(config_path: str | Path | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """加载基础 ppo.yaml + env.yaml，并可选按深合并规则叠加实验覆盖 YAML。"""
    base_ppo = yaml.safe_load(_base_config_path("ppo.yaml").read_text(encoding="utf-8"))
    base_env = yaml.safe_load(_base_config_path("env.yaml").read_text(encoding="utf-8"))
    if not config_path:
        return base_ppo, base_env

    resolved = resolve_config_path(config_path)
    override = yaml.safe_load(resolved.read_text(encoding="utf-8")) or {}
    _validate_override(override, base_ppo, base_env)

    ppo_cfg = deep_merge(base_ppo, override.get("ppo_override") or {})
    env_cfg = deep_merge(base_env, override.get("env_override") or {})
    return ppo_cfg, env_cfg


__all__ = [
    "USV_RL_ROOT",
    "CONFIGS_DIR",
    "deep_merge",
    "resolve_config_path",
    "load_configs",
]
