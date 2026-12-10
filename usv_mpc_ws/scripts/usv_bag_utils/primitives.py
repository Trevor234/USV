"""Shared validation, hashing, timestamp, and statistics primitives for USV bag/contract scripts."""
from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping
from numbers import Real
from pathlib import Path
from typing import Any

NS = 1_000_000_000


def finite(value: Any) -> bool:
    return isinstance(value, Real) and not isinstance(value, bool) and math.isfinite(value)


def integer(value: Any, minimum: int = 0) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= minimum


def vector(value: Any, size: int) -> bool:
    return isinstance(value, (list, tuple)) and len(value) == size and all(finite(x) for x in value)


def sha256_hex(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def hash_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def hash_bag(bag: str | Path) -> dict[str, str]:
    """Hash every regular file in a rosbag directory and reject symlinks."""
    bag_path = Path(bag)
    result: dict[str, str] = {}
    for path in sorted(bag_path.rglob("*")):
        if path.is_symlink():
            raise ValueError("bag contains symlink; readonly provenance requires regular contained files")
        if path.is_file():
            result[str(path.relative_to(bag_path))] = hash_file(path)
    return result


def stamp_ns(value: Any, *, allow_negative_sec: bool = True) -> int:
    if not isinstance(value, Mapping):
        raise ValueError("invalid stamp mapping")
    sec = value.get("sec")
    nanos = value.get("nanosec")
    if not isinstance(sec, int) or isinstance(sec, bool):
        raise ValueError("invalid sec")
    if not allow_negative_sec and sec < 0:
        raise ValueError("timestamp out of range")
    if not integer(nanos) or nanos >= NS:
        raise ValueError("invalid nanosec")
    return sec * NS + nanos


def finite_tree(value: Any) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, Mapping):
        return all(finite_tree(v) for v in value.values())
    if isinstance(value, (tuple, list)):
        return all(finite_tree(v) for v in value)
    return True


def first_nonfinite_path(value: Any, path: str = "payload") -> str | None:
    """Return dotted path to the first non-finite numeric entry, or None."""
    if isinstance(value, Real) and not isinstance(value, bool):
        if not math.isfinite(value):
            return path
    elif isinstance(value, Mapping):
        for key, child in value.items():
            result = first_nonfinite_path(child, f"{path}.{key}")
            if result is not None:
                return result
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(value):
            result = first_nonfinite_path(child, f"{path}[{index}]")
            if result is not None:
                return result
    return None


def distribution(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "min": None, "median": None, "p95": None, "max": None, "mean": None}
    ordered = sorted(values)
    return {
        "count": len(values),
        "min": ordered[0],
        "median": ordered[(len(ordered) - 1) // 2],
        "p95": ordered[min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1)],
        "max": ordered[-1],
        "mean": sum(values) / len(values),
    }


def external_report_path(bag: Path, output: Path) -> None:
    if output == bag or output.is_relative_to(bag):
        raise ValueError("reports must be outside the original bag directory")
    if output.exists():
        raise ValueError("report directory already exists; choose a new output directory")


__all__ = [
    "NS",
    "finite",
    "integer",
    "vector",
    "sha256_hex",
    "hash_file",
    "hash_bag",
    "stamp_ns",
    "finite_tree",
    "first_nonfinite_path",
    "distribution",
    "external_report_path",
]
