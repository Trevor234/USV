"""Mission acceptance rules shared by episode evaluators and scorecards."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import math
from pathlib import Path
from typing import Any


DEFAULT_CTE_THRESHOLDS_M = (0.25, 0.30, 0.50)


def threshold_tag(threshold_m: float) -> str:
    return f"{threshold_m:.2f}".replace(".", "")


@dataclass(frozen=True)
class MissionAcceptanceSpec:
    min_nominal_completion_fraction: float = 0.98
    min_task_completion_fraction: float = 0.95
    corridor_threshold_m: float = 0.30
    max_corridor_exceed_s: float | None = None
    max_continuous_exceed_s: float | None = None
    max_recovery_s: float | None = None
    allow_unrecovered: bool = True

    @classmethod
    def from_json(cls, path: str | Path) -> MissionAcceptanceSpec:
        return cls(**json.loads(Path(path).read_text(encoding="utf-8")))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def path_completion_fraction(progress_m: float | None, length_m: float) -> float | None:
    if progress_m is None or not math.isfinite(progress_m) or length_m <= 0.0:
        return None
    return min(1.0, progress_m / length_m)


def corridor_within_limits(row: dict, spec: MissionAcceptanceSpec) -> bool | None:
    """Return None when the recorded telemetry cannot decide corridor compliance."""
    tag = threshold_tag(spec.corridor_threshold_m)
    exceed_s = row.get(f"cte_exceed_s_{tag}")
    if exceed_s is None or not math.isfinite(exceed_s):
        return None
    if exceed_s == 0.0:
        return True
    if spec.max_corridor_exceed_s is None or exceed_s > spec.max_corridor_exceed_s:
        return False

    continuous = row.get(f"cte_max_cont_exceed_s_{tag}")
    recovery_key = f"cte_recovery_max_s_{tag}"
    recovery = row.get(recovery_key)
    unrecovered = row.get(f"cte_unrecovered_{tag}")
    limits = []
    if spec.max_continuous_exceed_s is not None:
        limits.append(None if continuous is None or not math.isfinite(continuous)
                      else continuous <= spec.max_continuous_exceed_s)
    if spec.max_recovery_s is not None:
        limits.append(None if recovery_key not in row or (recovery is not None and not math.isfinite(recovery))
                      else recovery is None or recovery <= spec.max_recovery_s)
    if not spec.allow_unrecovered:
        limits.append(None if unrecovered is None else not unrecovered)
    return False if False in limits else (None if None in limits else True)


def classify_episode_acceptance(row: dict, spec: MissionAcceptanceSpec) -> dict[str, bool]:
    peak = row.get("cross_track_max_m")
    expected_ticks = row.get("expected_ticks", row.get("ticks"))
    ticks_executed = row.get("ticks_executed")
    run_completed = bool(
        row.get("all_finite") and row.get("solver_failures") == 0
        and peak is not None and math.isfinite(peak) and peak < 3.0
        and ticks_executed is not None and expected_ticks is not None and ticks_executed >= expected_ticks
    )
    fraction = row.get("path_completion_fraction", row.get("completion_fraction"))
    return {
        "run_completed": run_completed,
        "task_completed": run_completed and fraction is not None and math.isfinite(fraction)
        and fraction >= spec.min_task_completion_fraction,
        "corridor_compliant": run_completed and corridor_within_limits(row, spec) is True,
    }


def nominal_trackability_passed(row: dict, spec: MissionAcceptanceSpec) -> bool:
    fraction = row.get("nominal_path_completion_fraction")
    return bool(row["success"] and row["monotonic_projection_window_passed"]
                and fraction is not None and math.isfinite(fraction) and fraction >= spec.min_nominal_completion_fraction)
