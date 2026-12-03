#!/usr/bin/env python3
"""WO-5b unseen route, disturbance and plant acceptance evaluation."""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from functools import cache, partial
from itertools import product
import json
import math
import multiprocessing
import os
from pathlib import Path
from typing import NamedTuple

from acceptance_metrics import (
    DEFAULT_CTE_THRESHOLDS_M, MissionAcceptanceSpec, classify_episode_acceptance, nominal_trackability_passed,
    path_completion_fraction,
)
import eval_v9_wo5_heldout as wo
import numpy as np

from fusion_controller import DT, N_HORIZON, reference_window_options


SEED_BASE = 9100
FAMILIES = ("hairpin_uturn", "variable_scurve", "survey_lawnmower", "chicane_slalom")
DISTURBANCES = {
    "U1_rotating_current": "N1",
    "U2_midturn_gust": "N1",
    "U3_gust_rtk": "N2",
}
PLANT_SCALES = {
    "M1_heavy_damped": {"mass": 1.12, "Iz": 1.12, "Xu": 1.15, "Yv": 1.15, "Nr": 1.15, "Xuu": 1.12},
    "M2_light_underdamped": {"mass": 0.92, "Iz": 0.90, "Xu": 0.86, "Yv": 0.88, "Nr": 0.85, "Nrr": 0.88},
    "M3_cross_coupled": {"mass": 1.08, "Iz": 0.92, "Yv": 1.16, "Nr": 0.88, "Xu": 0.92},
}
ARMS = (*wo.BASELINES, *wo.PRIMARY)


@dataclass(frozen=True)
class Route:
    family: str
    variant: int
    speed: float
    duration_s: float
    scale: float

    @property
    def name(self):
        return f"{self.family}_v{self.variant + 1}"

    @property
    def ticks(self):
        return round(self.duration_s / DT)


ROUTES = tuple(
    Route(family, variant, speed, duration, scale)
    for family, variants in (
        ("hairpin_uturn", ((0.73, 50, 2.55), (0.79, 52, 2.95), (0.85, 54, 3.40))),
        ("variable_scurve", ((0.70, 54, 0.80), (0.78, 55, 1.00), (0.86, 56, 1.15))),
        ("survey_lawnmower", ((0.69, 58, 3.00), (0.76, 60, 3.45), (0.83, 62, 3.90))),
        ("chicane_slalom", ((0.70, 54, 0.80), (0.78, 55, 1.00), (0.86, 56, 1.12))),
    )
    for variant, (speed, duration, scale) in enumerate(variants)
)


class Reference(NamedTuple):
    path_rows: np.ndarray
    profile_rows: np.ndarray
    primary_turn_s: float

    @property
    def arrays(self):
        return self.path_rows[:, :3], self.profile_rows


def ramp(x):
    return 0.5 * (1.0 - np.cos(np.pi * np.clip(x, 0.0, 1.0)))


@cache
def build_reference(route: Route) -> Reference:
    # Leave the nominal run window clear of terminal clamping for the 20-stage preview.
    t = np.arange(route.ticks + N_HORIZON + 21) * DT
    mid = t + DT / 2
    speed = route.speed * (0.38 + 0.62 * ramp(mid / 3.5))
    sense = -1.0 if route.variant == 1 else 1.0
    if route.family in ("hairpin_uturn", "survey_lawnmower"):
        start = 8.0 if route.family == "hairpin_uturn" else 18.0
        transition = 2.8 if route.family == "hairpin_uturn" else 3.6
        width = math.pi * route.scale / route.speed + transition
        envelope = ramp((mid - start) / transition) * ramp((start + width - mid) / transition)
        yaw = sense * math.pi * envelope / (envelope.sum() * DT)
        primary_turn_s = start + width / 2
    else:
        fade = ramp((mid - 3.0) / 3.7) * ramp((route.duration_s - mid) / 4.0)
        elapsed = np.maximum(mid - 3.0, 0)
        if route.family == "variable_scurve":
            phase = 0.235 * elapsed + 0.0038 * elapsed**2 + 0.13 * route.variant
            curvature = 0.17 * np.sin(phase) + 0.052 * np.sin(2 * phase + 0.49)
            speed *= 1.0 - 0.14 * fade * np.sin(phase + 0.21)
        elif route.family == "chicane_slalom":
            phase = 0.42 * elapsed + 0.19 * route.variant
            curvature = 0.15 * np.sin(phase) + 0.096 * np.sin(1.91 * phase + 0.52)
            speed *= 1.0 - 0.58 * fade * np.abs(curvature)
        else:
            raise ValueError(f"Unknown route family {route.family}")
        yaw = sense * route.scale * speed * curvature * fade
        # Use the strongest turn in the middle half of the route for the gust.
        candidates = np.flatnonzero((mid >= 0.25 * route.duration_s) & (mid <= 0.75 * route.duration_s))
        primary_turn_s = float(mid[candidates[np.argmax(np.abs(yaw[candidates]))]])

    unwrapped = np.r_[0.0, np.cumsum(yaw[:-1] * DT)]
    mid_heading = unwrapped[:-1] + yaw[:-1] * DT / 2
    x = np.r_[0.0, np.cumsum(speed[:-1] * np.cos(mid_heading) * DT)]
    y = np.r_[0.0, np.cumsum(speed[:-1] * np.sin(mid_heading) * DT)]
    path = np.column_stack((x, y, np.arctan2(np.sin(unwrapped), np.cos(unwrapped)), t))
    profile = np.column_stack((speed, np.zeros_like(speed), yaw, t))
    path.setflags(write=False)
    profile.setflags(write=False)
    return Reference(path, profile, primary_turn_s)


def validate_reference(route: Route) -> dict:
    path, profile, primary_turn_s = build_reference(route)
    delta = np.diff(path[:, :2], axis=0)
    expected_heading = path[:-1, 2] + profile[:-1, 2] * DT
    midpoint = path[:-1, 2] + profile[:-1, 2] * DT / 2
    expected_delta = DT * profile[:-1, :1] * np.column_stack((np.cos(midpoint), np.sin(midpoint)))
    yaw_error = path[1:, 2] - expected_heading
    max_error = float(max(np.max(np.abs(delta - expected_delta)),
                          np.max(np.abs(np.arctan2(np.sin(yaw_error), np.cos(yaw_error))))))
    length = np.linalg.norm(delta, axis=1)
    if (not np.isfinite(path).all() or not np.isfinite(profile).all() or not np.all(length > 0)
            or not np.array_equal(path[:, 3], profile[:, 3]) or max_error > 1e-12):
        raise ValueError(f"Invalid midpoint kinematics for {route.name}")

    # Include touching and collinear overlap between non-adjacent segments.
    i, j = np.triu_indices(len(delta), k=2)
    a, b, c, d = path[i, :2], path[i + 1, :2], path[j, :2], path[j + 1, :2]
    bounds_overlap = np.all(
        np.maximum(np.minimum(a, b), np.minimum(c, d)) <= np.minimum(np.maximum(a, b), np.maximum(c, d)),
        axis=1,
    )

    def side(start, end, point):
        p, q = (end - start).T, (point - start).T
        return np.sign(p[0] * q[1] - p[1] * q[0])

    if np.any(bounds_overlap & (side(a, b, c) * side(a, b, d) <= 0)
              & (side(c, d, a) * side(c, d, b) <= 0)):
        raise ValueError(f"Self-intersecting route {route.name}")
    return {
        "route": route.name, "family": route.family, "duration_s": route.duration_s,
        "reference_duration_s": float(path[-1, 3]), "nominal_speed_mps": route.speed,
        "arc_length_m": float(length[:route.ticks].sum()), "self_intersections": 0,
        "midpoint_max_abs_error": max_error, "primary_turn_s": primary_turn_s,
        "minimum_radius_m": float(1 / np.max(np.abs(profile[:, 2] / profile[:, 0]))),
        "integrated_yaw_rad": float(DT * profile[:, 2].sum()),
    }


@dataclass(frozen=True)
class Wrench:
    name: str
    phase: float
    step_s: float

    def world_force(self, t_s):
        if self.name == "U1_rotating_current":
            angle = self.phase + 0.08 * t_s
            return 3.5 * math.cos(angle), 3.5 * math.sin(angle)
        if self.name == "U2_midturn_gust":
            return 0.0, 4.2 * (t_s >= self.step_s)
        return (
            1.3 * math.sin(0.59 * t_s + self.phase) + 0.65 * math.sin(1.7 * t_s),
            2.0 * math.sin(0.81 * t_s + self.phase) + 0.75 * math.cos(1.27 * t_s),
        )

    def yaw_moment(self, t_s):
        if self.name == "U1_rotating_current":
            return 0.0
        if self.name == "U2_midturn_gust":
            return 0.35 * (t_s >= self.step_s)
        return 0.24 * math.sin(0.93 * t_s + self.phase) + 0.09 * math.cos(1.61 * t_s)

    def body_wrench(self, t_s, psi):
        fx, fy = self.world_force(t_s)
        return np.array((math.cos(psi) * fx + math.sin(psi) * fy,
                         -math.sin(psi) * fx + math.cos(psi) * fy, self.yaw_moment(t_s)))


@dataclass
class HeldRTKNoise:
    base: object
    dropout: np.ndarray
    last_position: np.ndarray | None = None

    def corrupt(self, state, tick):
        noisy = self.base.corrupt(state, tick)
        if self.dropout[tick]:
            noisy[:2] = self.last_position
        else:
            self.last_position = noisy[:2].copy()
        return noisy


def build_disturbance(name, seed, route):
    from eval_robustness_ablation import NavigationNoiseModel, _paired_rng

    rng = _paired_rng("wo5_unseen_wrench", name, seed)
    phase = float(rng.uniform(-math.pi, math.pi))
    wrench = Wrench(name, phase, build_reference(route).primary_turn_s)
    noise = NavigationNoiseModel.from_preset(DISTURBANCES[name], seed, route.ticks)
    if name == "U3_gust_rtk":
        dropout = np.zeros(route.ticks, dtype=bool)
        # One deterministic short burst in each third, away from startup and the final sample.
        rng = _paired_rng("wo5_unseen_rtk_dropout", name, seed)
        for block in np.array_split(np.arange(2, route.ticks - 3), 3):
            start = int(rng.choice(block[:-2]))
            dropout[start:start + rng.integers(2, 4)] = True
        noise = HeldRTKNoise(noise, dropout)
    return wrench, noise


def build_plant(nominal, profile):
    if profile == "nominal":
        return nominal
    return replace(nominal, **{name: getattr(nominal, name) * factor
                               for name, factor in PLANT_SCALES[profile].items()})


@dataclass(frozen=True)
class Task:
    route: Route
    seed: int
    profile: str
    regime: str
    arm: str
    snapshot: str | None

    @property
    def key(self):
        return self.arm, self.profile, self.regime, self.route.name, self.seed


def task_schedule(snapshots):
    scenarios = product(ROUTES, DISTURBANCES, PLANT_SCALES)
    return [
        Task(route, seed, profile, regime, arm, str(snapshots[arm]) if arm in snapshots else None)
        for seed, (route, regime, profile) in enumerate(scenarios, SEED_BASE)
        for arm in ARMS
    ]


def verify_nonoverlap(tasks, manifest, heldout):
    seeds = {int(row["seed"]) for row in (*manifest, *heldout)}
    identities = {row["episode_name"] for row in manifest}
    maneuvers = {row["maneuver"] for row in manifest}
    cases = {(task.route.name, task.seed, task.profile, task.regime) for task in tasks}
    if (len(cases) != 108 or len({case[1] for case in cases}) != 108 or len({case[0] for case in cases}) != 12
            or seeds & {case[1] for case in cases} or min(case[1] for case in cases) < SEED_BASE
            or identities & {case[0] for case in cases} or maneuvers & set(FAMILIES)
            or len(tasks) != len(cases) * len(ARMS) or len({task.key for task in tasks}) != len(tasks)):
        raise ValueError("Unseen case coverage or manifest disjointness failed")


def record_key(row):
    return row["arm"], row["profile"], row["regime"], row["episode_name"], row["seed"]


def run_case(task, hydro, *, acceptance_spec: MissionAcceptanceSpec = MissionAcceptanceSpec()):
    from calibrate_phase_b import _normalized_energy
    from closed_loop_metrics import path_polyline_metrics
    from usv_rl.dynamics import HydroParams

    benchmark = wo.ab._load_benchmark()
    robustness = benchmark.robustness
    contract = robustness._read_json(wo.ab.CONTRACT)
    reference = build_reference(task.route).arrays
    options = {}
    if task.snapshot:
        snapshot, policy, _ = benchmark._make_horizon_policy_fn(
            task.snapshot, *reference, zero_residual=task.arm == wo.D12,
        )
        options.update(horizon_policy=policy, horizon_config=replace(snapshot.horizon_config(), **wo.YAW))
    episode = {
        "episode_name": task.route.name, "seed": task.seed, "maneuver": task.route.family,
        "cruise_speed": task.route.speed, "profile": task.profile,
    }
    nominal = task.regime == "R0_clean"
    if not nominal:
        wrench, noise = build_disturbance(task.regime, task.seed, task.route)
        options.update(wrench=wrench, noise_model=noise)
    row = robustness.run_robustness_episode(
        episode, task.arm, "R0_clean" if nominal else "R4_combined_nominal",
        ticks=task.route.ticks, contract_path=wo.ab.CONTRACT, plant_profile="nominal",
        actual_plant=build_plant(HydroParams(**contract["hydro"]), task.profile),
        arm_override=benchmark.BASE_C02_ARM, reference=reference, keep_trajectory=True,
        keep_projection=nominal, acceptance_spec=acceptance_spec, **options,
    )
    states = row.pop("states_end")
    row.pop("u_exec")
    row.pop("gp_trust_beta_trace", None)
    thresholds = (*DEFAULT_CTE_THRESHOLDS_M, acceptance_spec.corridor_threshold_m)
    geometry = path_polyline_metrics(states, reference[0], reference[1][:, :3], dt_s=DT,
                                     cte_thresholds_m=tuple(dict.fromkeys(thresholds)))
    row["path_completion_fraction"] = path_completion_fraction(
        row[wo.score.PROGRESS], validate_reference(task.route)["arc_length_m"],
    )
    if nominal:
        projections = row.pop("projections")
        enabled, back, ahead = reference_window_options(contract)
        indices = [p[0] for p in projections]
        high = 0
        valid = enabled and len(indices) == task.route.ticks and bool(indices)
        for index in indices:
            valid &= max(0, high - back) <= index <= high + ahead
            high = max(high, index)
        row["monotonic_projection_window_passed"] = bool(valid)
        row["projected_index_max"] = high
        row["projected_index_final"] = indices[-1] if indices else None
        row["nominal_path_completion_fraction"] = row["path_completion_fraction"]
    result = {
        **{key: benchmark._finite_or_none(value) if isinstance(value, float) else value
           for key, value in row.items()},
        "profile": task.profile, "plant_profile": task.profile, "regime": task.regime,
        "split": "unseen_acceptance", "route_family": task.route.family, "worker_pid": os.getpid(),
        "success": row["success"] and row["ticks_executed"] == task.route.ticks,
        wo.score.ENERGY: _normalized_energy(row, **hydro),
        **{key: benchmark._finite_or_none(value) if isinstance(value, float) else value
           for key, value in geometry.items() if key.startswith("cte_")},
    }
    result.update(classify_episode_acceptance(result, acceptance_spec))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=wo.OUT)
    parser.add_argument("--workers", type=int, default=wo.MAX_WORKERS)
    parser.add_argument("--acceptance-spec", type=Path)
    args = parser.parse_args()
    if not 1 <= args.workers <= min(wo.MAX_WORKERS, len(os.sched_getaffinity(0))):
        parser.error("worker count exceeds the 12-worker or CPU-affinity cap")
    from calibrate_phase_b import hydro_params

    spec = MissionAcceptanceSpec.from_json(args.acceptance_spec) if args.acceptance_spec else MissionAcceptanceSpec()
    worker = partial(run_case, acceptance_spec=spec)
    benchmark = wo.ab._load_benchmark()
    out = wo.score.prepare_output_dir(args.out)
    snapshots, provenance = wo.locked_inputs(out, benchmark)
    provenance["snapshots"].pop(wo.ABLATION)
    provenance["source_files"] = [wo.artifact(wo.ab.LEARNING / name) for name in (
        Path(__file__).name, "eval_v9_wo5_heldout.py", "eval_v9_post_audit_ab.py",
        "eval_horizon_ppo_v9_benchmark.py", "eval_robustness_ablation.py", "fusion_controller.py",
        "fusion_solver.py", "closed_loop_metrics.py", "audit_v9_scorecard.py", "acceptance_metrics.py",
    )]
    provenance["acceptance_spec"] = spec.to_dict()
    robustness = benchmark.robustness
    tasks = task_schedule(snapshots)
    manifest = robustness._read_json(robustness.SPLIT_MANIFEST)["episodes"]
    verify_nonoverlap(tasks, manifest, benchmark.expand_seed_episodes(benchmark.heldout_base_episodes()))
    geometry = [validate_reference(route) for route in ROUTES]
    hydro = hydro_params(robustness._read_json(wo.ab.CONTRACT))
    nominal_tasks = [Task(route, SEED_BASE + i * 9, "nominal", "R0_clean", wo.D12, str(snapshots[wo.D12]))
                     for i, route in enumerate(ROUTES)]
    progress = out / "unseen_acceptance_progress.jsonl"
    with ProcessPoolExecutor(max_workers=args.workers, mp_context=multiprocessing.get_context("spawn"),
                             initializer=wo.ab._load_benchmark) as pool:
        nominal = list(pool.map(worker, nominal_tasks, [hydro] * len(nominal_tasks)))
        if any(not nominal_trackability_passed(row, spec) for row in nominal):
            wo.score.write_artifact(out / "unseen_nominal_failure.json", json.dumps(nominal, indent=2))
            raise ValueError("Nominal D12 trackability failed")
        rows = benchmark._run_resumable(pool, progress, tasks, worker, record_key, provenance, hydro)
    provenance["worker_count"] = {"max_workers": args.workers, "host_cpu_count": os.cpu_count(),
                                  "observed_worker_pids": sorted({row["worker_pid"] for row in rows})}
    doc = wo.summarize(rows, ARMS, 108, families=FAMILIES, spec=spec)
    doc.update(provenance=provenance, progress=wo.artifact(progress), nominal_trackability=nominal,
               reference_geometry=geometry, disturbance_noise=DISTURBANCES, plant_mismatch_scales=PLANT_SCALES,
               seed_range=[SEED_BASE, SEED_BASE + 107])
    wo.publish(out, "unseen_acceptance_scorecard", "WO-5b unseen acceptance scorecard", doc)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
