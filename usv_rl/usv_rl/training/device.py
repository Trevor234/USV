"""训练设备解析与硬件元信息记录。"""
from __future__ import annotations

import torch


def resolve_device(requested: str) -> str:
    """把 auto 解析成实际 device，并对显式 cuda 做可用性前置校验。

    宁可在这里报错退出，也不要让 SB3 静默回落到 cpu —— 否则 train_meta.json
    记录的 device 与实际训练所用不一致，产物 provenance 就不可信了。
    """
    req = (requested or "cpu").strip().lower()
    if req == "auto":
        return "cuda" if torch.cuda.is_available() else "cpu"
    if req.startswith("cuda") and not torch.cuda.is_available():
        raise SystemExit(
            f"请求 device={requested!r}，但 torch.cuda.is_available() 为 False。\n"
            f"  torch={torch.__version__} cuda_build={torch.version.cuda}\n"
            "  排查：nvidia-smi 是否能通、内核模块版本是否与用户态库一致"
            "（HWE 内核升级后需同步安装 linux-modules-nvidia-<ver>-open-<kernel>）。"
        )
    return req


def describe_device(device: str) -> dict:
    """记录到 train_meta.json 的硬件事实，便于日后复算与归因。"""
    info = {
        "device": device,
        "torch": torch.__version__,
        "cuda_available": torch.cuda.is_available(),
        "cuda_build": torch.version.cuda,
        "torch_threads": torch.get_num_threads(),
    }
    if device.startswith("cuda"):
        info["gpu_name"] = torch.cuda.get_device_name(0)
        info["gpu_capability"] = "sm_%d%d" % torch.cuda.get_device_capability(0)
    return info


__all__ = ["resolve_device", "describe_device"]
