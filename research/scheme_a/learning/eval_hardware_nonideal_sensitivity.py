#!/usr/bin/env python3
"""Run WO-6 against the WO-5b controller and scorecard, with plant-side stress."""
from __future__ import annotations

import argparse
from collections import defaultdict, deque
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass
from functools import partial
from itertools import product
import json
import multiprocessing
from pathlib import Path
from unittest.mock import patch

import eval_v9_wo5_heldout as wo5
import numpy as np
import usv_rl.dynamics as dynamics


ab = wo5.ab
score = wo5.score
benchmark = ab._load_benchmark()
robustness = benchmark.robustness
legacy_episode = robustness.run_robustness_episode

LOCAL_OUT = ab.WORKTREE / "build/wo6_hw_local"
REPORT_STEM = "hardware_sensitivity_report"
ARMS = (*wo5.BASELINES, *wo5.PRIMARY)
PROFILES = ("manifest", "negative_combination")
REGIMES = wo5.SPOT_REGIMES
EXPECTED_CASES = score.EXPECTED_CLUSTERS * len(PROFILES) * len(REGIMES)
ENERGY_NOTE = (
    "energy_per_meter_speed_norm is a speed-normalized commanded-thrust proxy. "
    "Electrical power and energy require onboard voltage and current measurements."
)


@dataclass(frozen=True)
class HardwareCondition:
    left_scale: float = 1.0
    right_scale: float = 1.0
    tau_t_s: float = 0.0
    odom_delay_ticks: int = 0


IDEAL = HardwareCondition()
CONDITIONS = {
    "ideal": IDEAL,
    "asym_5pct": HardwareCondition(1.05, 0.95),
    "asym_10pct": HardwareCondition(1.10, 0.90),
    "lag_100ms": HardwareCondition(tau_t_s=0.10),
    "lag_200ms": HardwareCondition(tau_t_s=0.20),
    "odom_delay_1tick": HardwareCondition(odom_delay_ticks=1),
    "combined_hw": HardwareCondition(1.05, 0.95, 0.10, 1),
}


class DelayedNavigation:
    """Delay the true state by whole ticks, with the current tick's noise."""

    def __init__(self, noise, delay_ticks: int):
        self.noise = noise
        self.history = deque(maxlen=delay_ticks + 1)

    def corrupt(self, state: np.ndarray, tick: int) -> np.ndarray:
        self.history.append(state.copy())
        return self.noise.corrupt(self.history[0], tick)


def forward_with_actuator_lag(dyn, state, thrust, target, tau_t_s, wrench, t0_s):
    """RK4 on the joint state [x, T], sampling the body wrench at every stage."""
    params = dyn.params
    if wrench is not None:
        m11 = params.mass - params.Xu_dot
        m22 = params.mass - params.Yv_dot
        m23 = params.mass * params.xg - params.Yr_dot
        m32 = params.mass * params.xg - params.Nv_dot
        m33 = params.Iz - params.Nr_dot
        det = m22 * m33 - m23 * m32

    def ode(joint, time_s):
        vessel, actuator = joint[:6], joint[6:]
        derivative = np.empty(8)
        derivative[:6] = dyn.continuous_ode(vessel, actuator, params)
        if wrench is not None:
            ext_u, ext_v, ext_r = wrench.body_wrench(time_s, vessel[2])
            derivative[3] += ext_u / m11
            derivative[4] += (m33 * ext_v - m23 * ext_r) / det
            derivative[5] += (m22 * ext_r - m32 * ext_v) / det
        derivative[6:] = (target - actuator) / tau_t_s
        return derivative

    joint = np.concatenate((state, thrust))
    h = dyn.dt / dyn.rk4_substeps
    for substep in range(dyn.rk4_substeps):
        time_s = t0_s + substep * h
        k1 = ode(joint, time_s)
        k2 = ode(joint + 0.5 * h * k1, time_s + 0.5 * h)
        k3 = ode(joint + 0.5 * h * k2, time_s + 0.5 * h)
        k4 = ode(joint + h * k3, time_s + h)
        joint = joint + (h / 6.0) * (k1 + 2.0 * k2 + 2.0 * k3 + k4)
    joint[2] = robustness.wrap_angle(joint[2])
    return joint[:6], joint[6:]


def run_hardware_episode(ep, arm_name, regime_id, *, condition: HardwareCondition, **options):
    """Keep the legacy episode loop and intercept only plant and sensor inputs."""
    if condition.odom_delay_ticks:
        noise = options.get("noise_model")
        if noise is None:
            _, noise_level = robustness.REGIMES[regime_id]
            noise = robustness.NavigationNoiseModel.from_preset(
                noise_level, ep["seed"], options.get("ticks", robustness.DEFAULT_TICKS),
            )
        options["noise_model"] = DelayedNavigation(noise, condition.odom_delay_ticks)

    if (condition.left_scale, condition.right_scale, condition.tau_t_s) == (1.0, 1.0, 0.0):
        return legacy_episode(ep, arm_name, regime_id, **options)

    scale = np.array([condition.left_scale, condition.right_scale])
    thrust = np.zeros(2)
    original_forward = robustness.forward_with_wrench

    def plant_step(dyn, state, held, wrench, t0_s):
        nonlocal thrust
        target = scale * held
        if not condition.tau_t_s:
            return original_forward(dyn, state, target, wrench, t0_s)
        state, thrust = forward_with_actuator_lag(
            dyn, state, thrust, target, condition.tau_t_s, wrench, t0_s,
        )
        return state

    # The benchmark runs one episode at a time in each spawned worker process.
    with patch.object(robustness, "forward_with_wrench", plant_step):
        return legacy_episode(ep, arm_name, regime_id, **options)


def select_panel(episodes):
    base = sorted(
        (ep for ep in episodes if ep["split"] == "final_test" and ep["seed_offset"] == 0),
        key=lambda ep: ep["episode_name"],
    )
    clusters = {ep["episode_name"] for ep in base}
    if len(base) != score.EXPECTED_CLUSTERS or len(clusters) != score.EXPECTED_CLUSTERS:
        raise ValueError(f"Expected 12 unique final_test base clusters, found {len(base)} rows / {len(clusters)} clusters")
    cases = list(product(base, PROFILES, REGIMES))
    if len(cases) != EXPECTED_CASES:
        raise ValueError(f"Expected {EXPECTED_CASES} balanced cases, found {len(cases)}")
    return cases


@dataclass(frozen=True)
class HardwareTask:
    condition: str
    heldout: benchmark.SuiteABTask

    @property
    def key(self):
        return (self.condition, *self.heldout.key)


def record_key(row):
    return (row["condition"], *ab._record_key(row))


def run_case(task: HardwareTask, hydro: dict):
    condition = CONDITIONS[task.condition]
    if condition == IDEAL:
        row = wo5.run_heldout(task.heldout, hydro, {})
    else:
        # WO-5 builds the exact arm, policy, projection and metrics. Substitute
        # only its episode call, then use its original loop inside the adapter.
        adapter = partial(run_hardware_episode, condition=condition)
        with patch.object(robustness, "run_robustness_episode", adapter):
            row = wo5.run_heldout(task.heldout, hydro, {})
    return {**row, "condition": task.condition}


def summarize(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row["condition"]].append(row)
    if groups.keys() != CONDITIONS.keys():
        raise ValueError(f"Incomplete condition coverage: {sorted(groups)}")

    paired_keys = {score.case_key(row) for row in groups["ideal"] if row["arm"] == wo5.D12}
    summaries = {}
    for name, condition in CONDITIONS.items():
        if {score.case_key(row) for row in groups[name]} != paired_keys:
            raise ValueError(f"{name} does not use the same paired cases as ideal")
        summaries[name] = {
            "hardware": asdict(condition),
            **wo5.summarize(groups[name], ARMS, EXPECTED_CASES),
        }
    ideal = summaries["ideal"]["arms"]
    for summary in summaries.values():
        summary["stress_vs_ideal"] = {}
        for arm in (wo5.D12, wo5.MEAN3):
            row, baseline = summary["arms"][arm], ideal[arm]
            exceed, base_exceed = (r["corridor_exceedance"]["cte_exceed_s_030"] for r in (row, baseline))
            summary["stress_vs_ideal"][arm] = {
                "delta_rmse_vs_ideal_mm": row["mean_episode_cross_track_rmse_mm"]
                - baseline["mean_episode_cross_track_rmse_mm"],
                "delta_p95_vs_ideal_mm": row["episode_cross_track_max_mm"]["p95"]
                - baseline["episode_cross_track_max_mm"]["p95"],
                "delta_p99_vs_ideal_mm": row["episode_cross_track_max_mm"]["p99"]
                - baseline["episode_cross_track_max_mm"]["p99"],
                "delta_exceed030_vs_ideal_s": exceed["mean_s"] - base_exceed["mean_s"],
                "delta_exceed030_vs_ideal_pp": 100.0 * (
                    exceed["episode_fraction_gt_zero"] - base_exceed["episode_fraction_gt_zero"]
                ),
            }
    return {
        "closed_loop_episodes": len(rows),
        "panel": {
            "cases_per_arm_condition": EXPECTED_CASES,
            "clusters": sorted({key[2] for key in paired_keys}),
            "plant_profiles": list(PROFILES),
            "regimes": list(REGIMES),
            "seed_offset": 0,
        },
        "energy_note": ENERGY_NOTE,
        "conditions": summaries,
    }


def render(doc):
    lines = [
        "# WO-6 hardware non-ideal sensitivity", "",
        f"{doc['closed_loop_episodes']:,} closed-loop runs. Each condition uses "
        f"{EXPECTED_CASES} paired cases across {score.EXPECTED_CLUSTERS} final_test route clusters.",
        "Each cluster contributes the two plant profiles and three disturbance regimes.",
        "W/L/T counts refer to route clusters with lower, higher or equal RMSE versus D12.",
        "Tracking uses true end-of-tick plant states. Commands retain the original one-tick hold.",
        doc["energy_note"], "",
        "| Condition | Left scale | Right scale | Actuator time constant (s) | Odom delay (ticks) |",
        "|---|---:|---:|---:|---:|",
    ]
    for name, summary in doc["conditions"].items():
        hw = summary["hardware"]
        lines.append(f"| `{name}` | {hw['left_scale']:.2f} | {hw['right_scale']:.2f} | "
                     f"{hw['tau_t_s']:.2f} | {hw['odom_delay_ticks']} |")
    lines.append("")
    for name, summary in doc["conditions"].items():
        lines.append(wo5.render(f"# {name}", summary))
    lines.extend([
        "## Degradation relative to each arm's own ideal condition", "",
        "| Condition | Arm | ΔRMSE vs ideal (mm) | ΔP95 vs ideal (mm) | ΔP99 vs ideal (mm) | "
        "ΔExceed030 vs ideal (s / pp) |",
        "|---|---|---:|---:|---:|---:|",
    ])
    for name, summary in doc["conditions"].items():
        for arm, delta in summary["stress_vs_ideal"].items():
            lines.append(
                f"| `{name}` | `{arm}` | {delta['delta_rmse_vs_ideal_mm']:+.3f} | "
                f"{delta['delta_p95_vs_ideal_mm']:+.3f} | {delta['delta_p99_vs_ideal_mm']:+.3f} | "
                f"{delta['delta_exceed030_vs_ideal_s']:+.3f} / {delta['delta_exceed030_vs_ideal_pp']:+.2f} |"
            )
    return "\n".join(lines) + "\n"


def locked_inputs():
    snapshots, provenance = wo5.locked_inputs(wo5.OUT, benchmark)
    historical = wo5.OUT / "heldout_648_scorecard.json"
    expected = robustness._read_json(historical)["provenance"]
    for key in ("contract", "native_solver", "split_manifest", "gp_snapshot"):
        if provenance[key]["sha256"] != expected[key]["sha256"]:
            raise ValueError(f"WO-5b {key} hash mismatch")
    provenance["snapshots"] = {arm: provenance["snapshots"][arm] for arm in ARMS if arm in snapshots}
    for arm, item in provenance["snapshots"].items():
        if item["sha256"] != expected["snapshots"][arm]["sha256"]:
            raise ValueError(f"WO-5b policy hash mismatch for {arm}")
    provenance["wo5_scorecard"] = wo5.artifact(historical)
    provenance["source_files"] = [
        wo5.artifact(ab.LEARNING / name)
        for name in (Path(__file__).name, "eval_v9_wo5_heldout.py", "eval_v9_post_audit_ab.py",
                     "eval_horizon_ppo_v9_benchmark.py", "eval_robustness_ablation.py",
                     "fusion_controller.py", "fusion_solver.py", "maneuver_reference.py",
                     "closed_loop_metrics.py", "audit_v9_scorecard.py", "acceptance_metrics.py", "calibrate_phase_b.py")
    ]
    provenance["source_files"].append(wo5.artifact(Path(dynamics.__file__)))
    return {arm: snapshots[arm] for arm in provenance["snapshots"]}, provenance


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=wo5.MAX_WORKERS)
    parser.add_argument("--out", type=Path, default=LOCAL_OUT)
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be positive")

    out = score.prepare_output_dir(args.out, protect_frozen_work_orders=True)
    progress = out / "hardware_sensitivity_progress.jsonl"
    if progress.is_symlink() or (progress.exists() and progress.stat().st_nlink != 1):
        raise ValueError(f"Expected an unlinked local progress file: {progress}")
    snapshots, provenance = locked_inputs()
    cases = select_panel(benchmark.heldout_base_episodes())
    provenance["manifest_plants"] = [
        wo5.artifact(Path(path)) for path in sorted({ep["plant_model_file"] for ep, _, _ in cases})
    ]
    provenance["integration"] = {"dt_s": benchmark.DT, "rk4_substeps": 4, "ticks": benchmark.TICKS}
    from calibrate_phase_b import hydro_params

    hydro = hydro_params(robustness._read_json(ab.CONTRACT))
    tasks = [
        HardwareTask(condition, wo5.make_task(benchmark, ep, profile, regime, arm, snapshots))
        for condition, (ep, profile, regime), arm in product(CONDITIONS, cases, ARMS)
    ]
    signature = {**provenance, "conditions": {key: asdict(value) for key, value in CONDITIONS.items()},
                 "tasks": [task.key for task in tasks]}
    print(f"WO-6: {len(tasks)} closed-loop episodes "
          f"({len(ARMS)} arms × {len(cases)} cases × {len(CONDITIONS)} conditions), "
          f"{args.workers} workers", flush=True)
    with ProcessPoolExecutor(max_workers=args.workers, mp_context=multiprocessing.get_context("spawn")) as pool:
        rows = benchmark._run_resumable(pool, progress, tasks, run_case, record_key, signature, hydro)
    provenance["worker_count"] = args.workers
    provenance["observed_worker_pids"] = sorted({row["worker_pid"] for row in rows})
    doc = summarize(rows)
    doc.update(provenance=provenance, progress=wo5.artifact(progress))
    score.write_artifact(out / f"{REPORT_STEM}.json", json.dumps(doc, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    score.write_artifact(out / f"{REPORT_STEM}.md", render(doc))
    print(f"WO-6 complete: {len(rows)}/{len(tasks)} episodes, "
          f"{sum(row['solver_failures'] for row in rows)} solver failures, "
          f"{sum(row['run_completed'] for row in rows)} completed runs", flush=True)
    print(f"Reports and progress staged in {out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
