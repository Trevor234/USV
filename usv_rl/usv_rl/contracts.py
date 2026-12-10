"""策略导出与部署共享的契约校验（纯标准库 + NumPy，零训练框架依赖）。

供训练导出（`usv_rl.export_policy`）与 ROS 推理节点（`usv_rl_ros.rl_policy_node`）
共同复用，确保 manifest 字段、哈希校验、观测契约与 ONNX 元数据检查只有单一真源。
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

import numpy as np

from usv_rl.observation import (
    LOOKAHEAD_M,
    OBS_CONTRACT_VERSION,
    PROGRESS_GATE_M,
    PROGRESS_WINDOW,
)

OBS_DIM = 43
ACTION_DIM = 2
POLICY_CONTRACT_VERSION = 1
DEFAULT_THRUST_SCALE_N = 25.0


def sha256_file(path: str | Path) -> str:
    """Stream SHA-256 hex digest of a file."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_observation_contract(train_meta_path: str | Path | None) -> dict:
    """从 train_meta.json 读出本次训练的观测契约；缺参数一律报错。

    没有契约的清单等于没有 provenance：部署侧的 43 维通道含义只能靠猜，
    而 lookahead / prev_thrust 时序每变一次，同一份权重就是另一套语义。
    """
    if not train_meta_path:
        raise ValueError(
            "train_meta.json is required: 用 --train-meta <run>/train_meta.json 绑定观测契约"
        )
    path = Path(train_meta_path)
    if not path.is_file():
        raise FileNotFoundError(f"train_meta.json 不存在: {path}")
    doc = json.loads(path.read_text(encoding="utf-8"))
    env = doc.get("env")
    if not isinstance(env, dict):
        raise ValueError(f"{path} 缺少 env 段，无法确定观测契约")
    lookahead = env.get("lookahead")
    if not isinstance(lookahead, (list, tuple)) or len(lookahead) != len(LOOKAHEAD_M):
        raise ValueError(
            f"{path} 的 env.lookahead 必须是 {len(LOOKAHEAD_M)} 项，实际 {lookahead!r}"
        )
    try:
        lookahead_f = [float(v) for v in lookahead]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{path} 的 env.lookahead 含非数值项: {lookahead!r}") from exc
    if not all(np.isfinite(v) for v in lookahead_f):
        raise ValueError(f"{path} 的 env.lookahead 含非有限值: {lookahead_f!r}")
    timing = env.get("obs_prev_thrust_timing")
    if timing not in ("pre_update", "post_update"):
        raise ValueError(
            f"{path} 的 env.obs_prev_thrust_timing 必须是 pre_update/post_update，实际 {timing!r}"
        )
    return {
        "version": OBS_CONTRACT_VERSION,
        "lookahead_m": lookahead_f,
        "prev_thrust_timing": timing,
        "reference_index": f"monotone_progress_window{PROGRESS_WINDOW}_gate{PROGRESS_GATE_M}",
        "input_dim": OBS_DIM,
        "_train_meta_path": str(path),
        "_train_meta_sha256": sha256_file(path),
    }


def load_policy_contract(model_path: str | Path, t_max: float) -> dict:
    """Validate the hash-bound physical-N deployment contract before inference."""
    model_path = Path(model_path)
    manifest_path = model_path.with_suffix(".manifest.json")
    try:
        contract = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read policy manifest: {manifest_path}") from exc
    if not isinstance(contract, dict):
        raise ValueError("policy manifest must be a JSON object")
    expected = {
        "contract_version": POLICY_CONTRACT_VERSION,
        "output_unit": "N",
        "action_order": ["T_L", "T_R"],
        "input_name": "obs",
        "input_dim": OBS_DIM,
        "output_name": "thrust",
        "output_dim": ACTION_DIM,
        "normalization_embedded": True,
    }
    for name, value in expected.items():
        actual = contract.get(name)
        # bool is an int in Python; reject it for dimensions/version.
        if type(actual) is not type(value) or actual != value:
            raise ValueError(f"invalid policy contract {name}: {actual!r}")
    if not math.isfinite(t_max) or not math.isclose(t_max, DEFAULT_THRUST_SCALE_N, abs_tol=1e-6):
        raise ValueError("this physical-N contract requires current t_max=25 N")
    scale = contract.get("thrust_scale_n")
    if (isinstance(scale, bool) or not isinstance(scale, (int, float))
            or not math.isfinite(scale)
            or not math.isclose(scale, DEFAULT_THRUST_SCALE_N, abs_tol=1e-6)):
        raise ValueError("policy thrust_scale_n must be 25 N")
    for name, value in (
        ("physical_low_n", [-DEFAULT_THRUST_SCALE_N, -DEFAULT_THRUST_SCALE_N]),
        ("physical_high_n", [DEFAULT_THRUST_SCALE_N, DEFAULT_THRUST_SCALE_N]),
    ):
        actual = contract.get(name)
        if (not isinstance(actual, list) or len(actual) != 2
                or any(isinstance(v, bool) or not isinstance(v, (int, float))
                       or not math.isfinite(v)
                       or not math.isclose(v, ref, abs_tol=1e-6)
                       for v, ref in zip(actual, value))):
            raise ValueError(f"invalid policy contract {name}: {actual!r}")
    actual_hash = sha256_file(model_path)
    if contract.get("onnx_sha256") != actual_hash:
        raise ValueError("policy ONNX SHA256 does not match manifest")
    return contract


def validate_policy_session(session, contract: dict) -> None:
    """Check the real ORT interface and any declared graph unit metadata."""
    for args, name, dim in (
        (session.get_inputs(), "obs", OBS_DIM),
        (session.get_outputs(), "thrust", ACTION_DIM),
    ):
        if len(args) != 1:
            raise ValueError(f"policy must have exactly one {name} tensor")
        arg = args[0]
        shape = arg.shape
        if (arg.name != name or arg.type != "tensor(float)"
                or not isinstance(shape, (tuple, list)) or len(shape) != 2
                or shape[1] != dim
                or not (shape[0] is None or isinstance(shape[0], str)
                        or (type(shape[0]) is int and shape[0] == 1))):
            raise ValueError(f"invalid policy tensor {name}: {arg.name}, {arg.type}, {shape}")
    metadata = session.get_modelmeta().custom_metadata_map or {}
    expected = {
        "usv.contract_version": str(contract["contract_version"]),
        "usv.output_unit": contract["output_unit"],
        "usv.action_order": ",".join(contract["action_order"]),
        "usv.input_dim": str(contract["input_dim"]),
        "usv.output_dim": str(contract["output_dim"]),
    }
    for name, value in expected.items():
        if name in metadata and metadata[name] != value:
            raise ValueError(f"ONNX metadata disagrees with manifest: {name}")
    if "usv.thrust_scale_n" in metadata:
        try:
            scale = float(metadata["usv.thrust_scale_n"])
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid ONNX thrust scale metadata") from exc
        if not math.isfinite(scale) or not math.isclose(
                scale, contract["thrust_scale_n"], abs_tol=1e-6):
            raise ValueError("ONNX thrust scale metadata disagrees with manifest")


__all__ = [
    "OBS_DIM",
    "ACTION_DIM",
    "POLICY_CONTRACT_VERSION",
    "DEFAULT_THRUST_SCALE_N",
    "sha256_file",
    "load_observation_contract",
    "load_policy_contract",
    "validate_policy_session",
]
