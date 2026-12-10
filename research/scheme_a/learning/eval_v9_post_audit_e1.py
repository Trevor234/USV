#!/usr/bin/env python3
"""WO-3 calibration and one paired held-out evaluation on the Variant 2A stack."""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
from contextlib import nullcontext
from dataclasses import asdict, dataclass, replace
from functools import cache
from itertools import product
import json
import multiprocessing
import os
from pathlib import Path
from unittest.mock import patch

from eval_v9_post_audit_ab import CONTRACT, DEFAULT_LIB, LEARNING, WORKTREE, _load_benchmark


DEFAULT_OUT = Path(
    "/home/trevor/MPC/03_方案A_研发全周期产物库/08_后续研发与新批次产物/"
    "scheme_A_v9_post_audit_work/wo_03_trust_gate"
)
D12 = "d12_analytic"
V9 = "v9_s42_best_cte"
C02 = "adaptive_gp_dob_nmpc"
PAIRED_ARMS = (D12, V9)
CAL_RMSE_MAX_DELTA_MM = 0.5
CAL_BETA_TV_MAX_RATIO = 1.05
SUSTAIN_TICKS = 5
# Sensitivity around the default separation and bad-error thresholds, with
# gentle/strong pulls and neutral/conservative targets. Fixed before calibration.
GRID = (
    ("baseline", 0.25, 1.0, 0.00, 0.0),
    ("c1", 0.25, 1.0, 0.02, 0.0),
    ("c2", 0.25, 1.0, 0.08, 0.0),
    ("c3", 0.25, 1.0, 0.20, -0.1),
    ("c4", 0.125, 1.0, 0.08, 0.0),
    ("c5", 0.50, 1.0, 0.08, 0.0),
    ("c6", 0.50, 2.0, 0.08, -0.1),
)
CRITERION = (
    "Allow at most +0.5 mm mean steady-state RMSE and +5% mean beta TV per arm in calibration. "
    "Among eligible nonzero-rate candidates minimize total sustained unreached across both arms, "
    "then mean post-switch RMSE across both arms, then grid order. If no candidate is eligible, "
    "evaluate the best switch-ranked candidate for evidence and retain the disabled default."
)


@dataclass(frozen=True)
class Task:
    episode: dict
    profile: str
    regime: str
    arm: str
    gate: str
    snapshot_path: str
    config: tuple[float, float, float, float]
    target: str | None = None

    @property
    def key(self) -> tuple:
        return (
            self.arm, self.gate, self.profile, self.target, self.regime,
            self.episode["episode_name"], self.episode.get("seed_offset", 0),
        )


def _row_key(row: dict) -> tuple:
    return tuple(row[name] for name in (
        "arm", "gate", "profile", "target", "regime", "episode_name", "seed_offset",
    ))


def _gate_options(config: tuple) -> dict:
    return dict(zip((
        "low_exc_d2_thresh", "low_exc_r_bad_thresh", "low_exc_decay_rate", "low_exc_score_target",
    ), config, strict=True))


def _entry(mask, ticks, dt: float, switch_tick: int, sustain: int) -> float | None:
    """Timestamp of the first sample in the confirmed run of consecutive ticks."""
    length = 0
    for inside, tick in zip(mask, ticks, strict=True):
        length = length + 1 if inside else 0
        if length == sustain:
            return (tick - sustain + 1 - switch_tick) * dt
    return None


def _worker_init() -> None:
    global _cached_snapshot
    benchmark = _load_benchmark()
    _cached_snapshot = cache(benchmark.HorizonPolicySnapshot.from_json)


def _run_case(task: Task, _hydro: dict) -> dict:
    import numpy as np

    benchmark = _load_benchmark()
    robustness = benchmark.robustness
    ep = task.episode
    switch, post, ticks, dt = (
        benchmark.E1_SWITCH_TICK, benchmark.E1_POST_START, benchmark.TICKS, benchmark.DT,
    )
    ref = robustness._reference(ep, ticks)
    arm = benchmark.BASE_C02_ARM
    gate = replace(arm.gp_trust_config, **_gate_options(task.config))
    options = {}
    if task.arm != C02:
        with patch.object(benchmark.HorizonPolicySnapshot, "from_json", _cached_snapshot):
            snapshot, policy, _ = benchmark._make_horizon_policy_fn(
                task.snapshot_path, *ref, zero_residual=task.arm == D12,
            )
        options.update(
            horizon_policy=policy,
            horizon_config=replace(snapshot.horizon_config(), yaw_rate_consistency_mode="derived_from_psi"),
        )
    innovations = []
    record_innovations = task.target is not None and ep["split"] == "final_test"

    class TracedGate(robustness.DualHypothesisGpTrustGate):
        def update(self, *args, **kwargs):
            ok = super().update(*args, **kwargs)
            innovations.append((self.last_d2, self.last_r0, self.last_r1) if ok else (None,) * 3)
            return ok

    with patch.object(robustness, "DualHypothesisGpTrustGate", TracedGate) if record_innovations else nullcontext():
        sim = robustness.run_robustness_episode(
            ep, task.arm, task.regime, ticks=ticks, plant_profile=task.profile,
            contract_path=CONTRACT, arm_override=replace(arm, gp_trust_config=gate),
            reference=ref, keep_trajectory=True,
            plant_switch=(switch, task.target) if task.target is not None else None,
            **options,
        )
    if not sim["all_finite"] or sim["ticks_executed"] != ticks or sim["solver_failures"]:
        raise RuntimeError(f"Incomplete simulation {task.key}: {sim['first_solver_error']}")
    states, beta = sim["states_end"], np.asarray(sim["gp_trust_beta_trace"])
    if beta.shape != (ticks,) or not np.isfinite(beta).all():
        raise RuntimeError(f"Incomplete beta trace {task.key}")

    steady = benchmark.path_polyline_metrics(states[post:], ref[0])
    row = {
        **dict(zip(("arm", "gate", "profile", "target", "regime", "episode_name", "seed_offset"), task.key)),
        "seed": ep["seed"], "split": ep["split"], "ticks_executed": ticks, "success": sim["success"],
        "rmse_mm": 1000 * sim[benchmark.CTE],
        "steady_rmse_mm": 1000 * steady[benchmark.CTE],
        "peak_mm": 1000 * sim["cross_track_max_m"],
        "beta_tv": sim["gp_trust_beta_tv"],
    }
    if task.target is None:
        return row

    rising = task.target == "manifest"
    beta_window = beta[switch + 1:]
    in_band = beta_window >= 0.80 if rising else beta_window <= 0.20
    beta_ticks = range(switch + 1, ticks)
    row.update(
        entry_s=_entry(in_band, beta_ticks, dt, switch, 1),
        sustained_entry_s=_entry(in_band, beta_ticks, dt, switch, SUSTAIN_TICKS),
        post_cte_mm=row["steady_rmse_mm"],
        post_peak_max_mm=1000 * steady["cross_track_max_m"],
    )
    if record_innovations:
        if len(innovations) != ticks - 1 or any(sample[0] is None for sample in innovations):
            raise RuntimeError(f"Incomplete innovation trace {task.key}")
        cte = np.array([benchmark.path_polyline_metrics(s[None], ref[0])[benchmark.CTE]
                        for s in states[switch:]])
        state_ticks = range(switch + 1, ticks + 1)
        row.update(
            recovery_20_s=_entry(cte <= 0.20, state_ticks, dt, switch, SUSTAIN_TICKS),
            recovery_15_s=_entry(cte <= 0.15, state_ticks, dt, switch, SUSTAIN_TICKS),
            trace={
                "first_observation_tick": switch + 1,
                "beta_gp": beta_window.tolist(),
                "innovation_columns": ["d2", "r0", "r1"],
                "innovations": innovations[switch:],
                "first_state_end_tick": switch,
                "abs_cte_m": cte.tolist(),
            },
        )
    return row


def _table(headers, rows) -> str:
    def line(values):
        return "| " + " | ".join(map(str, values)) + " |\n"
    return line(headers) + line(["---"] * len(headers)) + "".join(map(line, rows))


def _arm_rows(rows: list[dict], arm: str, gate: str) -> list[dict]:
    return [row for row in rows if row["arm"] == arm and row["gate"] == gate]


def _avg(rows: list[dict], key: str) -> float:
    from statistics import mean

    return mean(row[key] for row in rows)


def _calibrate(switches: list[dict], guards: list[dict], out: Path, benchmark) -> dict:
    records = []
    for name, *params in GRID:
        switch = [row for row in switches if row["gate"] == name]
        metrics = {}
        for arm in PAIRED_ARMS:
            guard = _arm_rows(guards, arm, name)
            ref = _arm_rows(guards, arm, "baseline")
            arm_switch = _arm_rows(switch, arm, name)
            metrics[arm] = {
                "guard_cases": len(guard),
                "steady_rmse_mm": _avg(guard, "steady_rmse_mm"),
                "steady_rmse_delta_mm": _avg(guard, "steady_rmse_mm") - _avg(ref, "steady_rmse_mm"),
                "beta_tv": _avg(guard, "beta_tv"),
                "beta_tv_ratio": _avg(guard, "beta_tv") / _avg(ref, "beta_tv"),
                "sustained_unreached": sum(row["sustained_entry_s"] is None for row in arm_switch),
                "switches": len(arm_switch),
                "post_cte_mm": _avg(arm_switch, "post_cte_mm"),
            }
        eligible = all(m["steady_rmse_delta_mm"] <= CAL_RMSE_MAX_DELTA_MM and
                       m["beta_tv_ratio"] <= CAL_BETA_TV_MAX_RATIO for m in metrics.values())
        records.append({
            "gate": name, "parameters": _gate_options(params), "arms": metrics, "eligible": eligible,
            "unreached": sum(m["sustained_unreached"] for m in metrics.values()),
            "post_cte_mm": _avg(switch, "post_cte_mm"),
        })
    candidates = records[1:]
    eligible = [row for row in candidates if row["eligible"]]
    chosen = min(eligible or candidates, key=lambda row: (row["unreached"], row["post_cte_mm"]))
    lines = []
    for row in records:
        arm_cells = []
        for arm in PAIRED_ARMS:
            m = row["arms"][arm]
            arm_cells.extend((
                f'{m["sustained_unreached"]}/{m["switches"]}',
                f'{m["post_cte_mm"]:.3f}', f'{m["steady_rmse_delta_mm"]:+.3f}',
                f'{m["beta_tv"]:.3f} ({100 * (m["beta_tv_ratio"] - 1):+.2f}%)',
            ))
        values = ", ".join(f"{x:g}" for x in row["parameters"].values())
        lines.append((row["gate"], values, *arm_cells, "yes" if row["eligible"] else "no"))
    headers = ["Gate", "d², r_bad, decay, target"]
    for arm in ("D12", "v9_s42"):
        headers.extend(f"{arm} {label}" for label in ("unreached", "post RMSE mm", "steady Δ mm", "β TV (Δ%)"))
    headers.append("Guard pass")
    benchmark._write_atomic(out / "calibration_tuning.md", (
        "# WO-3 calibration tuning\n\n" + CRITERION + "\n\n"
        "Each arm and candidate uses 72 switches and 72 paired non-switching cases. "
        "The non-switching cases span both switch endpoint profiles and the same three regimes. "
        "Steady-state RMSE covers ticks 175–300. β TV covers the full episode.\n\n"
        + _table(headers, lines) + f'\nFrozen candidate **{chosen["gate"]}**.\n'
    ))
    benchmark._write_json(out / "calibration_selection.json", {
        "criterion": CRITERION, "split": "calibration", "rows": records, "chosen": chosen,
    })
    return chosen


def _timing(rows: list[dict], key: str, cap: float) -> dict:
    import numpy as np

    times = [row[key] for row in rows]
    unreached = times.count(None)
    q1, median, q3 = np.percentile([cap if v is None else v for v in times], (25, 50, 75), method="linear")
    return {"unreached": unreached, "n": len(times), "median_s": float(median),
            "q1_s": float(q1), "q3_s": float(q3), "cap_s": cap}


def _e1_group(rows: list[dict], options: dict, beta_cap: float, recovery_cap: float) -> dict:
    import numpy as np

    data = np.asarray([sample for row in rows for sample in row["trace"]["innovations"]])
    low = data[:, 0] < options["low_exc_d2_thresh"]
    bad = np.minimum(data[:, 1], data[:, 2]) > options["low_exc_r_bad_thresh"]
    return {
        "switches": len(rows),
        "innovations": {
            "ticks": int(len(data)),
            **{name: {"mean": float(np.mean(col)), "median": float(np.median(col))}
               for name, col in zip(("d2", "r0", "r1"), data.T, strict=True)},
            "low_sep": float(np.mean(low)),
            "low_sep_both_good": float(np.mean(low & ~bad)),
            "low_sep_both_bad": float(np.mean(low & bad)),
        },
        **{key: _timing(rows, key, beta_cap if key.endswith("entry_s") else recovery_cap)
           for key in ("entry_s", "sustained_entry_s", "recovery_20_s", "recovery_15_s")},
        "post_cte_mm": _avg(rows, "post_cte_mm"),
        "post_peak_max_mm": max(row["post_peak_max_mm"] for row in rows),
    }


def _timing_cell(row: dict) -> str:
    def fmt(value):
        prefix = "≥" if value == row["cap_s"] else ""
        return f"{prefix}{value:.2f}"
    return (f'{row["unreached"]}/{row["n"]}, {fmt(row["median_s"])} '
            f'[{fmt(row["q1_s"])}, {fmt(row["q3_s"])}]')


def _e1_table(groups: list[dict]) -> str:
    lines = []
    for row in groups:
        i = row["innovations"]
        means = [f'{i[name]["mean"]:.3f}/{i[name]["median"]:.3f}' for name in ("d2", "r0", "r1")]
        fractions = [f'{100 * i[key]:.1f}%' for key in ("low_sep", "low_sep_both_good", "low_sep_both_bad")]
        lines.append((
            row["direction"], row["regime"], row["arm"], row["gate"], *means, " / ".join(fractions),
            *(_timing_cell(row[key]) for key in ("entry_s", "sustained_entry_s", "recovery_20_s", "recovery_15_s")),
            f'{row["post_cte_mm"]:.3f} / {row["post_peak_max_mm"]:.3f}',
        ))
    return _table((
        "Direction", "Regime", "Arm", "Gate", "d² μ/med", "r0 μ/med", "r1 μ/med",
        "Low sep / good / bad", "First β entry", "Sustained β entry",
        "Recovery 0.20 m", "Recovery 0.15 m", "Post RMSE / max peak mm",
    ), lines)


def _ab_summary(rows: list[dict], expected: int) -> tuple[list[dict], bool]:
    import numpy as np

    result = []
    for arm in PAIRED_ARMS:
        refs = _arm_rows(rows, arm, "baseline")
        for gate in ("baseline", "tuned"):
            cell = _arm_rows(rows, arm, gate)
            if len(cell) != expected:
                raise ValueError(f"Unexpected A/B case count for {arm}/{gate}")
            if {(_row_key(row)[2:]) for row in cell} != {(_row_key(row)[2:]) for row in refs}:
                raise ValueError(f"Unexpected A/B pairing for {arm}/{gate}")
            result.append({
                "arm": arm, "gate": gate, "n": len(cell),
                "rmse_mm": _avg(cell, "rmse_mm"), "steady_rmse_mm": _avg(cell, "steady_rmse_mm"),
                "peak_p95_mm": float(np.percentile([row["peak_mm"] for row in cell], 95, method="linear")),
                "beta_tv": _avg(cell, "beta_tv"), "success": sum(row["success"] for row in cell),
            })
    passed = True
    for baseline, tuned in zip(result[::2], result[1::2], strict=True):
        keys = ("rmse_mm", "steady_rmse_mm", "peak_p95_mm", "beta_tv")
        tuned["delta"] = delta = {key: tuned[key] - baseline[key] for key in keys}
        tuned["guard_pass"] = (
            delta["rmse_mm"] <= 0.5 and delta["steady_rmse_mm"] <= 0.5 and
            delta["peak_p95_mm"] <= 0.0 and delta["beta_tv"] <= 0.0 and
            tuned["success"] >= baseline["success"]
        )
        passed &= tuned["guard_pass"]
    return result, passed


def _ab_table(rows: list[dict]) -> str:
    return _table(("Arm", "Gate", "Cases", "RMSE mm (Δ)", "Steady RMSE mm (Δ)",
                   "Peak P95 mm (Δ)", "Mean β TV (Δ)", "Success", "Guard pass"), [
        (row["arm"], row["gate"], row["n"],
         *(f'{row[key]:.4f}' + (f' ({row["delta"][key]:+.4f})' if "delta" in row else "")
           for key in ("rmse_mm", "steady_rmse_mm", "peak_p95_mm", "beta_tv")),
         f'{row["success"]}/{row["n"]}', {True: "yes", False: "no", None: "—"}[row.get("guard_pass")])
        for row in rows
    ])


def _write_report(out: Path, benchmark, chosen: dict, e1_rows: list[dict], ab_rows: list[dict]) -> str:
    params = chosen["parameters"]
    groups = []
    for source, target, _ in benchmark.E1_DIRECTIONS:
        for arm, gate in (*product(PAIRED_ARMS, ("baseline", "tuned")), (C02, "baseline")):
            for regime in ("pooled", *benchmark.E1_REGIMES):
                cell = [row for row in e1_rows if row["profile"] == source and row["target"] == target and
                        row["arm"] == arm and row["gate"] == gate and
                        (regime == "pooled" or row["regime"] == regime)]
                if len(cell) != (36 if regime == "pooled" else 12):
                    raise ValueError(f"Unexpected E1 cell size for {source}/{target}/{arm}/{gate}/{regime}")
                dt, tick, ticks = benchmark.DT, benchmark.E1_SWITCH_TICK, benchmark.TICKS
                groups.append({
                    "direction": f"{source} → {target}", "arm": arm, "gate": gate, "regime": regime,
                    **_e1_group(cell, params, (ticks - 1 - tick) * dt, (ticks - tick) * dt),
                })

    ab, ab_pass = _ab_summary(ab_rows, 648)
    benchmark._write_json(out / "suite_e1_summary.json", groups)
    benchmark._write_json(out / "suite_ab/summary.json", {"arms": ab, "guard_pass": ab_pass})
    benchmark._write_atomic(out / "suite_ab/summary.md", "# Suite A/B\n\n" + _ab_table(ab))
    baseline = [row for row in e1_rows if row["gate"] == "baseline" and row["arm"] in PAIRED_ARMS]
    tuned = [row for row in e1_rows if row["gate"] == "tuned"]
    missed_base, missed_tuned = (
        sum(row["sustained_entry_s"] is None for row in rows) for rows in (baseline, tuned)
    )
    d12_base, v9_base = (_avg(_arm_rows(baseline, arm, "baseline"), "post_cte_mm") for arm in PAIRED_ARMS)
    d12_tuned, v9_tuned = (_avg(_arm_rows(tuned, arm, "tuned"), "post_cte_mm") for arm in PAIRED_ARMS)
    gap_base, gap_tuned = v9_base - d12_base, v9_tuned - d12_tuned
    e1_pass = missed_tuned < missed_base or (v9_tuned < v9_base - 1e-9 and gap_tuned < gap_base - 1e-9)
    verdict = "adopt" if chosen["eligible"] and e1_pass and ab_pass else "keep_disabled"
    benchmark._write_atomic(out / "wo_03_report.md", (
        f"# WO-3 GP trust gate\n\n**Verdict: `{verdict}`.**\n\n"
        f'Candidate `{chosen["gate"]}` was frozen on calibration with `{json.dumps(params)}`. '
        f'Calibration guard **{"pass" if chosen["eligible"] else "fail"}**. '
        f'Held-out E1 improvement **{"pass" if e1_pass else "fail"}**. '
        f'Suite A/B guard **{"pass" if ab_pass else "fail"}**.\n\n'
        f"E1 sustained unreached across D12 and v9_s42 moved from {missed_base}/144 to {missed_tuned}/144. "
        f"v9_s42 post-switch RMSE moved from {v9_base:.3f} to {v9_tuned:.3f} mm. "
        f"The v9_s42 minus D12 gap moved from {gap_base:+.3f} to {gap_tuned:+.3f} mm. "
        "Adoption requires fewer sustained misses or an improvement in both v9_s42 RMSE and its D12 gap, "
        "plus a passed calibration guard and Suite A/B guard on both arms. Suite A/B allows +0.5 mm on "
        "full and steady-state mean episode RMSE, with zero allowed increase in Peak P95 or mean β TV.\n\n"
        "## Held-out Suite E1\n\n"
        "Timing cells show unreached/N, then median [Q1, Q3] in seconds across all episodes, including "
        "unreached episodes at the administrative cap (30.0 s for β and 30.2 s for physical recovery). "
        "A ≥ prefix marks a cap-valued quantile. These are capped summaries, with unresolved raw times "
        "stored as null. The plant changes at the start of hold 150. The first new-plant observation "
        "and physical state are both at +0.2 s. Five consecutive ticks confirm entry or recovery. "
        "Recovery counts an episode already in the corridor if it stays there for five ticks. "
        "Innovation fractions use all post-switch observer updates with the same frozen candidate thresholds "
        "for every arm. Good means at least one hypothesis is within the error threshold. "
        "Post RMSE is mean episode RMSE and post peak is the maximum episode peak, "
        "both on state-end ticks 175–300.\n\n"
        + _e1_table(groups) + "\n## Held-out Suite A/B\n\n" + _ab_table(ab)
    ))
    return verdict


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--workers", type=int, default=16)
    parser.add_argument("--lib-path", type=Path, default=os.environ.get("USV_ACADOS_LIB") or DEFAULT_LIB)
    args = parser.parse_args(argv)
    if args.workers < 1:
        parser.error("--workers must be positive")
    for key in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        os.environ[key] = "1"
    lib = args.lib_path.resolve(strict=True)
    os.environ["USV_ACADOS_LIB"] = str(lib)

    benchmark = _load_benchmark()
    robustness = benchmark.robustness
    from audit_v9_scorecard import prepare_output_dir
    from closed_loop_metrics import sha256_file

    out = args.out_dir.resolve()
    if any(out.is_relative_to(root.resolve()) for root in (WORKTREE, robustness.WORKTREE)):
        parser.error("output must be outside both source worktrees")
    out = prepare_output_dir(out)
    snapshot = benchmark.WORKDIR_D / "rl_models/v9r5_horizon_s42/best_cte/horizon_policy.json"
    locked = (
        (snapshot, benchmark.EXPECTED_S42_BEST_CTE_SHA256),
        (robustness.SPLIT_MANIFEST, benchmark.EXPECTED_SPLIT_SHA256),
        (robustness.GP_POOLED, benchmark.EXPECTED_GP_SHA256),
        (CONTRACT, benchmark.EXPECTED_E2_V2_SHA256),
    )
    inputs = {str(path): sha256_file(path) for path, _ in locked}
    if any(inputs[str(path)] != expected for path, expected in locked):
        raise ValueError("Locked WO-3 input hash mismatch")
    provenance = {
        "inputs": {**inputs, str(lib): sha256_file(lib)},
        "sources": {name: sha256_file(LEARNING / name) for name in (
            Path(__file__).name, "eval_v9_post_audit_ab.py", "eval_horizon_ppo_v9_benchmark.py",
            "eval_robustness_ablation.py", "closed_loop_metrics.py", "fusion_controller.py",
            "fusion_solver.py", "horizon_ppo_v9.py",
        )},
        "baseline": asdict(benchmark.BASE_C02_ARM.gp_trust_config),
        "yaw_rate_consistency_mode": "derived_from_psi",
        "grid": GRID, "criterion": CRITERION,
    }
    episodes = robustness._read_json(robustness.SPLIT_MANIFEST)["episodes"]
    calibration = sorted((ep for ep in episodes if ep["split"] == "calibration"),
                         key=lambda ep: ep["episode_name"])
    if len(calibration) != 12 or len({ep["episode_name"] for ep in calibration}) != 12:
        raise ValueError("Expected 12 unique calibration episodes")
    benchmark._write_json(out / "run_meta.json", {**provenance, "workers": args.workers,
                                                  "calibration_episodes": [ep["episode_name"] for ep in calibration]})
    baseline = ("baseline", tuple(GRID[0][1:]))
    grid = [(row[0], tuple(row[1:])) for row in GRID]

    def switching(episodes, arm_gates):
        return [Task(ep, source, regime, arm, name, str(snapshot), params, target)
                for (arm, (name, params)), (source, target, _), regime, ep in
                product(arm_gates, benchmark.E1_DIRECTIONS, benchmark.E1_REGIMES, episodes)]

    def guards(episodes, arm_gates, profiles, regimes):
        return [Task(ep, profile, regime, arm, name, str(snapshot), params)
                for (arm, (name, params)), profile, regime, ep in product(arm_gates, profiles, regimes, episodes)]

    with ProcessPoolExecutor(max_workers=args.workers, mp_context=multiprocessing.get_context("spawn"),
                             initializer=_worker_init) as pool:
        def run(path, tasks, signature):
            return benchmark._run_resumable(pool, out / path, tasks, _run_case, _row_key, signature, {})

        cal_arms = list(product(PAIRED_ARMS, grid))
        cal_switch = run("calibration_switches.jsonl", switching(calibration, cal_arms), provenance)
        cal_guard = run("calibration_guards.jsonl",
                        guards(calibration, cal_arms, ("manifest", "negative_combination"), benchmark.E1_REGIMES),
                        provenance)
        chosen = _calibrate(cal_switch, cal_guard, out, benchmark)

        # The held-out tasks are constructed only after the calibration choice is on disk.
        final = benchmark.heldout_base_episodes()
        tuned = ("tuned", tuple(chosen["parameters"].values()))
        paired = list(product(PAIRED_ARMS, (baseline, tuned)))
        signature = {**provenance, "frozen_calibration_choice": chosen}
        e1 = run("suite_e1_cases.jsonl", switching(final, [*paired, (C02, baseline)]), signature)
        ab = run("suite_ab/cases.jsonl", guards(benchmark.expand_seed_episodes(final), paired,
                                             benchmark.PROFILES, benchmark.REGIMES), signature)
    verdict = _write_report(out, benchmark, chosen, e1, ab)
    print(f"WO-3 verdict {verdict}. Report {out / 'wo_03_report.md'}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
