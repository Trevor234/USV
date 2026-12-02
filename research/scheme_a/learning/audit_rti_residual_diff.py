#!/usr/bin/env python3
"""WO-4a offline audit of same-basis GP+DOB residuals and RTI refinement."""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

sys.dont_write_bytecode = True

# Each process runs a separate solver. Keep BLAS from oversubscribing the pool.
for name in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "BLIS_NUM_THREADS"):
    os.environ[name] = "1"

import numpy as np
import yaml

import fusion_controller as fusion
from audit_yaw_rate_consistency import correlations, cte_trace, distribution, table
from closed_loop_metrics import load_jsonl, sha256_file
from eval_v9_post_audit_ab import CONTRACT, DEFAULT_LIB, WORKTREE, _load_benchmark
from fusion_controller import (
    DT, N_HORIZON, FusionController, HorizonShapingAction, HorizonShapingConfig,
    WorldFrameDOB, load_pooled_gp,
)
from usv_rl.dynamics import HydroParams

ROOT = Path(
    "/home/trevor/MPC/03_方案A_研发全周期产物库/08_后续研发与新批次产物/"
    "scheme_A_v9_post_audit_work"
)
OUT = ROOT / "wo_04a_rti_audit"
VARIANT = ROOT / "wo_02b_yaw_rate_consistency/variant_2a_derived"
LIVE = ROOT / "wo_01b_ros2_sync/live/manifest"
V9, D12 = "v9_s42_best_cte", "d12_analytic"
SIGMA = np.array([0.02, 0.02, 0.01])
THRESHOLDS = (0.5, 1.0, 2.0)
CHANNELS = ("max_diff_u", "max_diff_v", "max_diff_r")
ERRORS = ("pos_err_5step", "vel_err_5step", "pos_err_20step")
TRACKING = ("cross_track_max_m", "cross_track_rmse_m")
FEATURES = ("mean", "p95", "max", "pre_peak_mean", "pre_peak_p95", "pre_peak_max")
PEAK_CUT = 0.30


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def case_key(row):
    return tuple(row[k] for k in ("episode_name", "seed_offset", "profile", "regime"))


def summarize_residuals(raw):
    return {name: distribution(values) for name, values in zip(
        (*CHANNELS, "delta_norm"), raw.T, strict=True,
    )}


def residual_difference(pre, post):
    raw = np.max(np.abs(post[:, :N_HORIZON] - pre[:, :N_HORIZON]), axis=1)
    if not np.all(np.isfinite(raw)):
        raise ValueError("Nonfinite residual difference")
    return raw, float(np.max(raw / SIGMA))


def ros_parameters(run, node):
    data = yaml.safe_load((run / f"{node}.params.yaml").read_text(encoding="utf-8"))
    return next(iter(data.values()))["ros__parameters"]


def gp_options(params):
    if not params.get("gp_allow_ood_fallback_zero", True):
        raise ValueError("The Python GP evaluator requires OOD zero fallback")
    return dict(
        symmetrize_z2=params.get("gp_symmetrize_z2", False),
        smooth_ood=params.get("gp_smooth_ood", False),
        smooth_ood_inner_ratio=params.get("gp_smooth_ood_inner_ratio", 0.75),
    )


def audit_live(gp_path, gp, gp_file_sha):
    runs, all_ticks, proofs = [], [], []
    canonical_sha = read_json(gp_path)["snapshot_sha256"]
    for run in sorted(LIVE.glob("*/*/attempt-*/run")):
        reg_path, worker_path = (run / f"{name}.source.jsonl" for name in ("regulator", "worker"))
        reg = ros_parameters(run, "regulator")
        worker = ros_parameters(run, "worker")
        for params in (reg, worker):
            if (Path(params["gp_snapshot_file"]) != gp_path
                    or params["gp_snapshot_sha256"] != gp_file_sha
                    or not params["dob_enabled"]):
                raise ValueError(f"Unexpected GP or DOB configuration in {run}")
        if (not reg["gp_trust_enabled"]
                or [reg[f"gp_trust_sigma_{c}"] for c in ("u", "v", "r")] != SIGMA.tolist()):
            raise ValueError(f"Unexpected trust configuration in {run}")
        hydro = HydroParams(**read_json(run / "contract.json")["hydro"])
        reg_options, worker_options = gp_options(reg), gp_options(worker)
        submitted = [row["job"] for row in load_jsonl(reg_path) if row["type"] == "job"]
        jobs = {job["job_id"]: job for job in submitted}
        records = [row for row in load_jsonl(worker_path) if row["type"] == "candidate"]
        ticks, seen = [], set()
        clone = read_json(run / "fusion_clone_verification.json")["residual_gate"]
        if len(jobs) != len(submitted) or not clone["passed"] or clone["checked"] != len(jobs):
            raise ValueError(f"Archived pre-residual reconstruction did not cover {run}")
        for record in records:
            if not (record["solver_invoked"] and record["success"] and record["prediction_available"]
                    and record["native_solve_entries_this_job"] == 1):
                raise ValueError(f"Expected a usable single-pass prediction in {run}")
            candidate = record["job"]
            job = jobs[candidate["job_id"]]
            if job["job_id"] in seen or any(
                candidate[k] != job[k] for k in (
                    "run_id", "gp_generation", "target_tick", "stage_residuals", "stage_residuals_digest",
                )
            ) or not (
                job["gp_snapshot_sha256"] == candidate["gp_snapshot_sha256"]
                == record["applied_gp_snapshot_sha256"] == canonical_sha
                and record["applied_gp_generation"] == job["gp_generation"]
            ):
                raise ValueError(f"Candidate/job identity mismatch in {run}")
            seen.add(job["job_id"])
            action = HorizonShapingAction(**job["horizon_action"]) if job["horizon_ppo_enabled"] else None
            beta = float(np.clip(job["gp_trust_beta"] + (action.delta_beta_gp if action else 0), 0, 1))
            rho = action.rho_eso if action else 1.0
            # The regulator logs the already-clamped effective decay.
            config = HorizonShapingConfig(min_rho_eso=rho)
            wrench = job["dob_wrench_world"]
            dob = WorldFrameDOB.from_wrench_estimate(hydro, wrench)
            dt = job["dt"]
            if dt != DT or job["N"] != N_HORIZON:
                raise ValueError(f"Unexpected horizon in {run}")
            frozen = dict(
                **reg_options, dt=dt, dob=dob, gp_residual_scale=beta,
                horizon_action=action, horizon_config=config,
            )
            x = np.asarray(record["X"]).reshape(N_HORIZON + 1, 6).T
            u = np.asarray(record["U"]).reshape(N_HORIZON, 2).T
            pre = np.asarray(job["stage_residuals"]).reshape(N_HORIZON + 1, 3).T
            post = fusion.evaluate_gp_horizon(gp, x, u, **frozen)
            legacy_post = fusion.evaluate_gp_horizon(gp, x, u, dt=dt, **worker_options)
            raw, norm = residual_difference(pre, post)
            legacy_raw, legacy_norm = residual_difference(pre, legacy_post)
            logged = record["gp_local_approx_max_diff"]
            legacy_error = abs(float(legacy_raw.max()) - logged)
            if legacy_error > 1e-9 or np.any(pre[:, -1] != 0.0):
                raise ValueError(f"Legacy telemetry or terminal residual mismatch in {run}, job {job['job_id']}")
            ticks.append(dict(
                job_id=job["job_id"], target_tick=job["target_tick"],
                eff_gp_beta=beta, dob_wrench_world=wrench, eff_eso_decay=rho,
                gp_local_approx_max_diff=logged, legacy_delta_norm=legacy_norm,
                legacy_reproduction_error=legacy_error,
                **dict(zip(CHANNELS, raw.tolist(), strict=True)), delta_norm=norm,
            ))
            if not proofs or proofs[-1]["run_id"] != job["run_id"]:
                if any(wrench) and 0 < beta < 1:
                    # Start with a real 20-stage GP+DOB rollout and give both evaluations identical inputs.
                    x_guess, u_guess = fusion.build_gp_rollout_guess(
                        np.asarray(job["target_state"]),
                        np.asarray(job["reference"]).reshape(N_HORIZON + 1, 6).T,
                        np.asarray(job["anchor_n"]), hydro, gp, **frozen,
                    )
                    same_pre, _ = fusion.evaluate_gp_horizon_with_ood(gp, x_guess, u_guess, **frozen)
                    same_post, _ = fusion.evaluate_gp_horizon_with_ood(
                        gp, x_guess.copy(), u_guess.copy(), **frozen,
                    )
                    max_diff = float(np.max(np.abs(same_post - same_pre)))
                    if max_diff != 0.0:
                        raise AssertionError(f"Identical inputs produced max|diff| = {max_diff}")
                    pure_post, _ = fusion.evaluate_gp_horizon_with_ood(
                        gp, x_guess, u_guess, dt=dt, **reg_options,
                    )
                    mixed_diff = float(np.max(np.abs(pure_post - same_pre)))
                    if mixed_diff <= 0.0:
                        raise AssertionError("The mixed-basis witness was degenerate")
                    proofs.append(dict(
                        run_id=job["run_id"], job_id=job["job_id"], max_abs_diff=max_diff,
                        pure_gp_minus_blended_max_abs=mixed_diff, eff_gp_beta=beta,
                        dob_wrench_world=wrench, eff_eso_decay=rho,
                    ))
        if seen != jobs.keys() or len({tick["target_tick"] for tick in ticks}) != len(ticks):
            raise ValueError(f"Unmatched or duplicate solved ticks in {run}")
        runs.append(dict(
            arm=run.parts[-4], episode_name=run.parts[-3], run_directory=str(run),
            regulator_log_sha256=sha256_file(reg_path), worker_log_sha256=sha256_file(worker_path),
            archived_pre_reconstruction_max_abs=clone["max_abs_diff"],
            regulator_gp_options=reg_options, worker_gp_options=worker_options,
            summary=live_summary(ticks), ticks=ticks,
        ))
        all_ticks.extend(ticks)
    if len(runs) != 4 or len(proofs) != len(runs):
        raise ValueError(f"Expected four live runs and four invariance checks, got {len(runs)}, {len(proofs)}")
    return dict(runs=runs, summary=live_summary(all_ticks), invariance=dict(
        max_abs_diff=max(proof["max_abs_diff"] for proof in proofs), checks=proofs,
    ))


def live_summary(ticks):
    return {
        "solved_ticks": len(ticks),
        **{k: distribution(np.array([row[k] for row in ticks])) for k in (
            "gp_local_approx_max_diff", *CHANNELS, "delta_norm", "legacy_delta_norm",
        )},
        "legacy_reproduction_max_abs_error": max(row["legacy_reproduction_error"] for row in ticks),
    }


def choose_cases(source_rows):
    ranked = sorted(
        (row for row in source_rows if row["arm"] == V9),
        key=lambda row: (row["cross_track_max_m"], case_key(row)),
    )
    if len(ranked) != 648 or len({case_key(row) for row in ranked}) != len(ranked):
        raise ValueError("Expected 648 unique v9 Variant 2A cells")
    focus = {
        "best": "R0_clean", "median": "R4_combined_nominal", "worst": "R5_combined_harsh",
    }
    indices = {
        "best": range(len(ranked)),
        "median": sorted(range(len(ranked)), key=lambda i: (abs(i - (len(ranked) - 1) / 2), i)),
        "worst": range(len(ranked) - 1, -1, -1),
    }
    selected = {}
    for stratum, regime in focus.items():
        anchors = [row for row in ranked if row["episode_name"].startswith(("ep_50_", "ep_51_"))
                   and row["profile"] == "manifest" and row["seed_offset"] == 0 and row["regime"] == regime]
        if len(anchors) != 2:
            raise ValueError(f"Missing focus cells for {regime}")
        pool = {case_key(row): True for row in anchors}
        for index in indices[stratum]:
            if len(pool) == 32:
                break
            if case_key(ranked[index]) not in pool:
                pool[case_key(ranked[index])] = False
        if selected.keys() & pool.keys():
            raise ValueError("Sample strata overlap")
        selected.update({key: (stratum, anchor) for key, anchor in pool.items()})
    worst = [case_key(row) for row in reversed(ranked[-16:])]
    if not all(selected[key][0] == "worst" for key in worst):
        raise ValueError("Worst 16 cases were lost during sampling")
    source = {(row["arm"], case_key(row)): row for row in source_rows}
    if len(source) != 2 * len(ranked):
        raise ValueError("Variant 2A arms are unpaired")
    return selected, worst, source


class AuditController(FusionController):
    """Capture first-pass diagnostics and reuse the controller's native refinement path."""

    def __init__(self, *args, threshold, **kwargs):
        super().__init__(*args, **kwargs, decouple_path_tangent=True)
        if not self._solver_accepts_path_tangent or self.gp_rti_max_passes != (1 if threshold is None else 2):
            raise ValueError("Unexpected controller replay options")
        self.threshold = threshold
        self.trace = []
        self.predictions = []
        self.extra_solve_ms = []
        self.first_solve_ms = []

    def step(self, *args, horizon_action=None, horizon_config=None, gp_residual_scale=1.0, **kwargs):
        horizon_config = self.horizon_config if horizon_config is None else horizon_config
        dob, scale = self._residual_options(gp_residual_scale, horizon_action)
        frozen = dict(
            dob=dob, gp_residual_scale=scale, horizon_action=horizon_action, horizon_config=horizon_config,
            symmetrize_z2=self.symmetrize_z2, smooth_ood=self.smooth_ood,
            smooth_ood_inner_ratio=self.smooth_ood_inner_ratio,
        )
        options = dict(horizon_action=horizon_action, horizon_config=horizon_config,
                       gp_residual_scale=gp_residual_scale, **kwargs)

        def evaluate(x, u):
            return fusion.evaluate_gp_horizon_with_ood(self.gp, x, u, self.gp_predict, **frozen)[0]

        if self.threshold is None:
            control, diag = super().step(*args, **options)
            pre = evaluate(diag["rollout_x"], diag["rollout_u"])
            if not np.array_equal(pre, diag["residuals"]):
                raise AssertionError("Re-evaluated guess differs from the first-pass solver residual")
            post = evaluate(diag["pred_x"], diag["pred_u"])
            self.predictions.append(diag["pred_x"].copy())
            self.first_solve_ms.append(diag["solver_ms"])
        else:
            # Scope the hooks to this offline step. The original evaluator supplies resid_2 and
            # FusionController owns relinearization, the second solve, and warm-start/anchor handling.
            native_solve = self.solver.solve
            evaluator = fusion.evaluate_gp_horizon_with_ood
            sent, solve_times = [], []
            post = None

            def record_solve(state, ref, residuals, q_pi, lambda_pi, **solve_options):
                result = native_solve(state, ref, residuals, q_pi, lambda_pi, **solve_options)
                sent.append(residuals.copy())
                solve_times.append(result[1])
                return result

            def select_raw_cutoff(*eval_args, **eval_options):
                nonlocal post
                post, ood_count = evaluator(*eval_args, **eval_options)
                raw, norm = residual_difference(sent[0], post)
                # Convert the normalized decision to an equivalent cutoff for this tick's
                # strict raw comparison. At equality the existing branch skips the second pass.
                self.gp_rti_relinearize_tol = 0.0 if norm > self.threshold else float(raw.max())
                return post, ood_count

            with (patch.object(self.solver, "solve", record_solve),
                  patch.object(fusion, "evaluate_gp_horizon_with_ood", select_raw_cutoff)):
                control, diag = super().step(*args, **options)
            pre = evaluate(diag["rollout_x"], diag["rollout_u"])
            if not np.array_equal(pre, sent[0]) or post is None:
                raise AssertionError("Counterfactual residual capture disagrees with the native first pass")
            raw, norm = residual_difference(pre, post)
            triggered = norm > self.threshold
            if (diag["gp_local_approx_diff"] != float(raw.max())
                    or len(sent) != 1 + triggered or diag["gp_rti_passes"] != len(sent)
                    or (triggered and not np.array_equal(sent[1], post))):
                raise AssertionError("Counterfactual did not solve with the intended same-basis residual")
            self.first_solve_ms.append(solve_times[0])
            if triggered:
                self.extra_solve_ms.append(solve_times[1])
        raw, norm = residual_difference(pre, post)
        self.trace.append([*raw.tolist(), norm])
        return control, diag


def prediction_errors(predictions, states_end):
    """Align stage 0 with states_end[t], the boundary after the preceding held command."""
    errors = {}
    for horizon in (5, N_HORIZON):
        steps = np.arange(1, horizon + 1)
        origins = len(states_end) - horizon
        realized = states_end[np.arange(origins)[:, None] + steps]
        diff = predictions[:origins, :, 1:horizon + 1].transpose(0, 2, 1) - realized
        pos_sq = np.sum(diff[:, :, :2] ** 2, axis=2)
        errors[f"pos_err_{horizon}step"] = np.sqrt(pos_sq.mean(axis=1))
        if horizon == 5:
            vel_sq = np.sum(diff[:, :, 3:5] ** 2, axis=2)
            errors["vel_err_5step"] = np.sqrt(vel_sq.mean(axis=1))
    return errors


def replay_case(task):
    source, snapshot_path, ep, yaw_limit, threshold = task
    benchmark = _load_benchmark()
    robustness = benchmark.robustness
    reference = robustness._reference(ep, benchmark.TICKS)
    snapshot, policy, _ = benchmark._make_horizon_policy_fn(
        snapshot_path, *reference, zero_residual=source["arm"] == D12,
    )
    horizon_config = replace(
        snapshot.horizon_config(), yaw_rate_consistency_mode="derived_from_psi",
        max_yaw_rate_inconsistency_radps=yaw_limit,
    )
    controller = None

    def make_controller(*args, **kwargs):
        nonlocal controller
        controller = AuditController(*args, threshold=threshold, **kwargs)
        return controller

    arm = replace(benchmark.BASE_C02_ARM, gp_rti_max_passes=1 if threshold is None else 2)
    with patch.object(robustness, "FusionController", make_controller):
        replay = robustness.run_robustness_episode(
            ep, source["arm"], source["regime"], ticks=benchmark.TICKS, plant_profile=source["profile"],
            contract_path=CONTRACT, arm_override=arm, reference=reference, keep_trajectory=True,
            horizon_policy=policy, horizon_config=horizon_config,
        )
    if controller is None or not replay["all_finite"] or replay["ticks_executed"] != benchmark.TICKS:
        raise ValueError(f"Incomplete replay for {source['arm']} {case_key(source)} tol={threshold}")
    trace = np.asarray(controller.trace)
    tracking = {key: replay[key] for key in TRACKING}
    out = dict(
        arm=source["arm"], case=list(case_key(source)), seed=source["seed"], threshold=threshold,
        ticks=replay["ticks_executed"], solved_ticks=len(trace), solver_failures=replay["solver_failures"],
        first_solver_error=replay["first_solver_error"],
        **tracking, solver_ms_mean=replay["solver_ms_mean"], solver_ms_max=replay["solver_ms_max"],
        first_solve_ms_total=sum(controller.first_solve_ms),
    )
    if threshold is not None:
        second_pass_ticks = len(controller.extra_solve_ms)
        if (second_pass_ticks != replay["gp_rti_second_pass_ticks"]
                or second_pass_ticks != np.count_nonzero(trace[:, -1] > threshold)):
            raise AssertionError("Counterfactual trigger count disagrees with the native replay")
        return dict(
            **out, delta_norm=distribution(trace[:, -1]), trigger_ticks=int(second_pass_ticks),
            extra_solve_ms=controller.extra_solve_ms,
        )
    if replay["solver_failures"] or len(trace) != benchmark.TICKS:
        raise ValueError(f"Baseline contains failed ticks for {source['arm']} {case_key(source)}")
    baseline_abs_error = {key: abs(tracking[key] - source[key]) for key in TRACKING}
    if max(baseline_abs_error.values()) > 1e-9:
        raise ValueError(f"Variant 2A replay mismatch for {source['arm']} {case_key(source)}: {baseline_abs_error}")
    cte = cte_trace(replay["states_end"], reference[0])
    peak_tick = int(np.argmax(cte))
    if abs(float(cte[peak_tick]) - tracking["cross_track_max_m"]) > 1e-12:
        raise AssertionError("CTE trace peak does not match canonical path metric")
    pre_peak = trace[max(0, peak_tick - 15):peak_tick, -1]
    errors = prediction_errors(np.asarray(controller.predictions), replay["states_end"])
    residuals = summarize_residuals(trace)
    return dict(
        **out, peak_tick=peak_tick, pre_peak_ticks=len(pre_peak), baseline_abs_error=baseline_abs_error,
        residuals=residuals, pre_peak=distribution(pre_peak) if len(pre_peak) else None,
        **{metric: float(np.sqrt(np.mean(values ** 2))) for metric, values in errors.items()},
        trace={**dict(zip((*CHANNELS, "delta_norm"), trace.T.tolist(), strict=True)),
               "cte_m": cte.tolist(), **{metric: values.tolist() for metric, values in errors.items()}},
    )


def feature_value(row, feature):
    if feature.startswith("pre_peak_"):
        return None if row["pre_peak"] is None else row["pre_peak"][feature.removeprefix("pre_peak_")]
    return row["residuals"]["delta_norm"][feature]


def decile_lift(rows, feature):
    ranked = sorted(
        ((feature_value(row, feature), tuple(row["case"]), row["cross_track_max_m"]) for row in rows
         if feature_value(row, feature) is not None),
    )
    n_top = math.ceil(len(ranked) * 0.1)
    top = np.array([peak for _, _, peak in ranked[-n_top:]])
    rest = np.array([peak for _, _, peak in ranked[:-n_top]])
    top_rate, rest_rate = float(np.mean(top > PEAK_CUT)), float(np.mean(rest > PEAK_CUT))
    return dict(
        n_top=len(top), n_rest=len(rest), min_top_delta=ranked[-n_top][0],
        top_peak_mean_m=float(top.mean()), rest_peak_mean_m=float(rest.mean()),
        peak_mean_lift=float(top.mean() / rest.mean()) if rest.mean() else None,
        top_exceed_count=int(np.count_nonzero(top > PEAK_CUT)),
        rest_exceed_count=int(np.count_nonzero(rest > PEAK_CUT)),
        top_exceed_probability=top_rate, rest_exceed_probability=rest_rate,
        exceed_probability_lift=top_rate / rest_rate if rest_rate else None,
    )


def episode_statistics(rows):
    stats = {}
    for feature in FEATURES:
        complete = [(feature_value(row, feature), row) for row in rows
                    if feature_value(row, feature) is not None]
        x = np.array([value for value, _ in complete])
        stats[feature] = dict(
            correlations={metric: correlations(x, np.array([row[metric] for _, row in complete]))
                          for metric in (*ERRORS, *TRACKING)},
            decile_lift=decile_lift(rows, feature),
        )
    return stats


def counterfactual_summary(keys, baseline, trials):
    out = {}
    for tol in THRESHOLDS:
        cases, extra_times = [], []
        for key in keys:
            old, new = baseline[key], trials[key, tol]
            extra_times.extend(new["extra_solve_ms"])
            change = {metric: new[metric] - old[metric] for metric in TRACKING}
            cases.append(dict(
                **{k: new[k] for k in ("case", "ticks", "solved_ticks", "solver_failures",
                                      "first_solver_error", "trigger_ticks", "first_solve_ms_total",
                                      "solver_ms_mean", "solver_ms_max", "delta_norm")},
                baseline_would_trigger_ticks=sum(x > tol for x in old["trace"]["delta_norm"]),
                baseline_first_solve_ms_total=old["first_solve_ms_total"],
                baseline={key: old[key] for key in TRACKING}, refined={key: new[key] for key in TRACKING},
                change=change, extra_solve_ms_total=sum(new["extra_solve_ms"]),
                extra_solve_ms=distribution(np.array(new["extra_solve_ms"])) if new["extra_solve_ms"] else None,
            ))
        mean_delta = {metric: float(np.mean([c["change"][metric] for c in cases])) for metric in TRACKING}
        extra = np.array(extra_times)
        failures = sum(row["solver_failures"] for row in cases)
        old_exceed = sum(row["baseline"]["cross_track_max_m"] > PEAK_CUT for row in cases)
        new_exceed = sum(row["refined"]["cross_track_max_m"] > PEAK_CUT for row in cases)
        ticks = sum(row["ticks"] for row in cases)
        out[str(tol)] = dict(
            cases=cases, ticks=ticks, trigger_ticks=sum(row["trigger_ticks"] for row in cases),
            baseline_would_trigger_ticks=sum(row["baseline_would_trigger_ticks"] for row in cases),
            solver_failures=failures,
            extra_solve_ms_total=float(extra.sum()), extra_solve_ms_per_tick=float(extra.sum() / ticks),
            extra_solve_ms_when_triggered=distribution(extra) if len(extra) else None,
            baseline_solver_ms_total=sum(row["baseline_first_solve_ms_total"] for row in cases),
            counterfactual_solver_ms_total=sum(row["first_solve_ms_total"] for row in cases) + float(extra.sum()),
            baseline_exceed_count=old_exceed, counterfactual_exceed_count=new_exceed,
            mean_delta=mean_delta,
            median_delta={metric: float(np.median([c["change"][metric] for c in cases])) for metric in TRACKING},
            peak_improved_cases=sum(row["change"]["cross_track_max_m"] < -1e-9 for row in cases),
            peak_worsened_cases=sum(row["change"]["cross_track_max_m"] > 1e-9 for row in cases),
            rmse_improved_cases=sum(row["change"]["cross_track_rmse_m"] < -1e-9 for row in cases),
            rmse_worsened_cases=sum(row["change"]["cross_track_rmse_m"] > 1e-9 for row in cases),
            net_benefit=(failures == 0 and new_exceed <= old_exceed
                         and all(mean_delta[metric] < -1e-9 for metric in TRACKING)),
        )
    return out


def recommendation(statistics, worst):
    peak = "cross_track_max_m"
    primary = statistics[V9]
    best_r = max(FEATURES, key=lambda f: abs(primary[f]["correlations"][peak]["r"] or 0.0))
    best_lift = max(FEATURES, key=lambda f: primary[f]["decile_lift"]["peak_mean_lift"] or 0.0)
    r = primary[best_r]["correlations"][peak]["r"]
    lift = primary[best_lift]["decile_lift"]["peak_mean_lift"]
    association = abs(r or 0.0) >= 0.25 or (lift or 0.0) >= 1.5
    passing = [tol for tol in THRESHOLDS if worst[str(tol)]["net_benefit"]]
    chosen = min(
        passing, key=lambda tol: (worst[str(tol)]["mean_delta"][peak], worst[str(tol)]["extra_solve_ms_total"]),
        default=None,
    ) if association else None
    return dict(
        path="path_1_telemetry_only" if chosen is None else "path_2_conditional_2nd_rti",
        recommended_delta_norm_threshold=chosen,
        association_gate_passed=association, peak_r=r, peak_r_feature=best_r,
        peak_lift=lift, peak_lift_feature=best_lift, thresholds_with_net_benefit=passing,
    )


def fmt(value):
    return "—" if value is None else f"{value:.5g}"


def correlation_cells(stats):
    items = (stats["r"], stats["p_pearson"], stats["rho"], stats["p_spearman"])
    return f"{fmt(items[0])} (p={fmt(items[1])}) / {fmt(items[2])} (p={fmt(items[3])})"


def live_row(label, summary):
    def triple(key):
        return " / ".join(fmt(summary[key][which]) for which in ("mean", "p95", "max"))
    return (label, summary["solved_ticks"], triple("gp_local_approx_max_diff"),
            triple("legacy_delta_norm"), *(triple(c) for c in CHANNELS), triple("delta_norm"))


def counterfactual_table(group):
    rows = []
    for tol, row in group.items():
        extra = row["extra_solve_ms_when_triggered"]
        rows.append((
            tol, f"{row['trigger_ticks']}/{row['ticks']}", row["baseline_would_trigger_ticks"],
            fmt(row["extra_solve_ms_total"]), fmt(extra["p95"] if extra else None),
            fmt(row["extra_solve_ms_per_tick"]), fmt(row["mean_delta"]["cross_track_max_m"]),
            fmt(row["mean_delta"]["cross_track_rmse_m"]),
            f"{row['peak_improved_cases']}/{row['peak_worsened_cases']}",
            f"{row['rmse_improved_cases']}/{row['rmse_worsened_cases']}",
            f"{row['baseline_exceed_count']}→{row['counterfactual_exceed_count']}",
            row["solver_failures"], "yes" if row["net_benefit"] else "no",
        ))
    return table(
        ("tol", "Triggers", "Baseline triggers", "Added native ms total", "Added native ms P95 per trigger",
         "Added native ms / tick", "Mean Δ peak m", "Mean Δ RMSE m", "Peak improved/worse",
         "RMSE improved/worse", "Cases >0.30 m", "Solver failures", "Net benefit"),
        rows,
    )


def render_markdown(doc):
    live, decision, stats = doc["live_ros2"], doc["recommendation"], doc["episode_statistics"]
    threshold = decision["recommended_delta_norm_threshold"]
    lines = [
        "# WO-4a Evidence Packet", "",
        "## Recommendation", "",
        f"**`{decision['path']}`**. Recommended normalized threshold {fmt(threshold)}. "
        f"The largest absolute v9 peak-CTE Pearson coefficient was {fmt(decision['peak_r'])} "
        f"using {decision['peak_r_feature']}. The largest mean peak-CTE lift was "
        f"{fmt(decision['peak_lift'])}× using {decision['peak_lift_feature']}. "
        f"The association gate {'passed' if decision['association_gate_passed'] else 'failed'}. "
        f"Thresholds meeting the replay benefit gate {decision['thresholds_with_net_benefit']}.", "",
        "## Repository and identical-trajectory check", "",
        "```text", doc["git_status"], "```", "",
        f"**`max|diff| == {live['invariance']['max_abs_diff']:.1f}`** across "
        f"{len(live['invariance']['checks'])} identical-trajectory checks with frozen GP, C02 weight, "
        "nonzero world-frame DOB, horizon action and config. Both evaluations used Z2 symmetry and smooth OOD.", "",
        table(("Run ID", "Job", "Same-basis max |diff|", "Pure GP minus blended max |diff|"),
              [(p["run_id"], p["job_id"], fmt(p["max_abs_diff"]), fmt(p["pure_gp_minus_blended_max_abs"]))
               for p in live["invariance"]["checks"]]), "",
        "## WO-1b live ROS 2", "",
        "Cells show mean / P95 / max across matched solved ticks. Raw u and v are in m/s, raw r is in rad/s. "
        "The legacy raw scalar pools these units, and the legacy normalized column applies the same channel "
        "scales to its reconstructed mixed-basis differences.", "",
        table(
            ("Run", "Ticks", "Legacy raw scalar", "Legacy normalized", "Same-basis u", "Same-basis v",
             "Same-basis r", "Same-basis normalized"),
            [live_row("All runs", live["summary"])] + [
                live_row(f"{run['arm']} {run['episode_name'].split('_test_')[0]}", run["summary"])
                for run in live["runs"]
            ],
        ), "",
        f"The independently reproduced legacy scalar agreed with worker telemetry to "
        f"{fmt(live['summary']['legacy_reproduction_max_abs_error'])} maximum absolute error. "
        "The recorded worker used the default GP evaluation with Z2 symmetry and smooth OOD disabled. "
        "The regulator used both options, C02 weighting, per-stage ESO decay, and final clipping. "
        "The same-basis audit used those regulator settings and subtracted the submitted residual. "
        f"Archived pre-residual clone checks covered all jobs, with a maximum discrepancy of "
        f"{fmt(max(run['archived_pre_reconstruction_max_abs'] for run in live['runs']))}.", "",
        "## Variant 2A episode correlations", "",
        "The sample has 96 paired cases with 32 in each archived v9 peak-CTE stratum. "
        "Two original-seed manifest cases were reserved in each stratum for ep_50 and ep_51 in R0, R4 "
        "and R5 respectively. Remaining places use the best, median-nearest and worst archived ranks. "
        "Both arms were replayed with a decoupled path tangent and derived-from-psi yaw rate.", "",
        f"The maximum absolute difference from archived baseline tracking metrics was "
        f"{fmt(doc['baseline_archive_max_abs_error_m'])} m. Per tick, normalization uses "
        "σ=(0.02 m/s, 0.02 m/s, 0.01 rad/s) across stages 0–19. Pre-peak uses up to 15 "
        "ticks strictly before the realized peak, with the first maximum used for ties.", "",
        "Position and body-frame translational velocity error are RMS Euclidean errors over stages "
        "1–5 or 1–20 and all origins with a complete window. Prediction stage 0 is time-aligned with "
        "`states_end[t]` because of the simulated one-tick actuation delay. Stage k uses `states_end[t+k]`. "
        "These realized-trajectory errors include replanning, observation and plant effects.", "",
        "Cells show Pearson r (two-sided p) / Spearman ρ (two-sided p). "
        "The p-values are nominal and unadjusted. Outcome-stratified sampling, repeated maneuver families "
        "and retrospective peak alignment limit population and prospective interpretations.", "",
    ]
    for arm in (V9, D12):
        lines += [
            f"### {arm}", "",
            table(("Episode δ feature", "n", *ERRORS, "Peak CTE", "CTE RMSE"), [
                (feature, data["correlations"][ERRORS[0]]["n"], *(
                    correlation_cells(data["correlations"][metric]) for metric in (*ERRORS, *TRACKING)
                )) for feature, data in stats[arm].items()
            ]), "",
            table(("Episode δ feature", "Top / rest n", "Mean peak m top / rest", "Mean peak lift",
                   "P(peak >0.30 m) top / rest", "Probability lift"), [
                (feature, f"{lift['n_top']} / {lift['n_rest']}",
                 f"{fmt(lift['top_peak_mean_m'])} / {fmt(lift['rest_peak_mean_m'])}",
                 fmt(lift["peak_mean_lift"]),
                 f"{fmt(lift['top_exceed_probability'])} / {fmt(lift['rest_exceed_probability'])}",
                 fmt(lift["exceed_probability_lift"]))
                for feature, data in stats[arm].items() for lift in (data["decile_lift"],)
            ]), "",
        ]
    return "\n".join(lines + [
        "## Conditional second-pass replays", "",
        "Each threshold was tested in a fresh closed-loop replay using the first-pass normalized difference "
        "and the existing FusionController relinearization and solve path. The baseline trigger counts "
        "apply each threshold to the first-pass-only trajectory. The observed trigger counts reflect the "
        "resulting counterfactual trajectory. Added time measures second native solves directly. "
        "End-to-end time would also include residual evaluation, relinearization, and scheduling.", "",
        "### 16 highest archived v9 peak-CTE cases", "",
        counterfactual_table(doc["counterfactual"]["worst_peak"]), "",
        "### 16 highest episode maximum δ cases in the v9 sample", "",
        counterfactual_table(doc["counterfactual"]["highest_delta"]), "",
        "The decision requires (|Pearson r| ≥0.25 or mean peak-CTE lift ≥1.5×) for v9 peak CTE "
        "and net benefit on the worst-peak cohort at the proposed threshold. Net benefit requires "
        "lower cohort mean peak CTE and lower mean CTE RMSE, zero solver failures, and no increase in "
        "the count of episodes above 0.30 m. The timing results quantify offline solver cost.", "",
        "The JSON includes per-tick live and baseline measurements, paired cases, input hashes, "
        "individual replay results and threshold-specific timing.", "",
    ])


def verify_inputs(benchmark, meta):
    if meta["yaw_rate_consistency_mode"] != "derived_from_psi" or benchmark.DT != DT or N_HORIZON != 20:
        raise ValueError("Unexpected Variant 2A replay basis")
    config = benchmark.C02_TRUST_CONFIG
    if [config.sigma_u, config.sigma_v, config.sigma_r] != SIGMA.tolist():
        raise ValueError("Normalization does not match C02")
    lib = Path(os.environ["USV_ACADOS_LIB"]).resolve(strict=True)
    if lib != DEFAULT_LIB.resolve(strict=True):
        raise ValueError(f"Unexpected native library {lib}")
    for module in (benchmark, benchmark.robustness, fusion):
        if Path(module.__file__).resolve().parent != Path(__file__).resolve().parent:
            raise ValueError(f"Imported a foreign module {module.__file__}")
    paths = dict(
        lib=lib, contract=CONTRACT, gp=benchmark.robustness.GP_POOLED,
        split=benchmark.robustness.SPLIT_MANIFEST, snapshot=Path(meta["snapshot_path"]),
    )
    result = {name: dict(path=str(path), sha256=sha256_file(path)) for name, path in paths.items()}
    for name, item in result.items():
        if item["sha256"] != meta[f"{name}_sha256"]:
            raise ValueError(f"Variant 2A input hash mismatch for {name}")
    for name, filename in (("variant_meta", "run_meta.json"), ("variant_progress", "progress_ab.jsonl")):
        path = VARIANT / filename
        result[name] = dict(path=str(path), sha256=sha256_file(path))
    return result


def execute(pool, tasks, label):
    results = []
    for row in pool.map(replay_case, tasks):
        results.append(row)
        if len(results) % 16 == 0 or len(results) == len(tasks):
            print(f"{label} {len(results)}/{len(tasks)}", flush=True)
    if len(results) != len(tasks):
        raise AssertionError(f"Incomplete {label} replays")
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args()
    if args.out_dir.resolve() != OUT.resolve():
        parser.error(f"--out-dir must be {OUT}")

    benchmark = _load_benchmark()
    meta = read_json(VARIANT / "run_meta.json")
    provenance = verify_inputs(benchmark, meta)
    gp_path = benchmark.robustness.GP_POOLED
    live = audit_live(gp_path, load_pooled_gp(gp_path), provenance["gp"]["sha256"])
    print(f"WO-1b {live['summary']['solved_ticks']} solved ticks, "
          f"identical-trajectory max|diff| == {live['invariance']['max_abs_diff']:.1f}", flush=True)

    selected, worst, source = choose_cases(load_jsonl(VARIANT / "progress_ab.jsonl"))
    episodes = {(ep["episode_name"], ep["seed_offset"]): ep for ep in
                benchmark.expand_seed_episodes(benchmark.heldout_base_episodes())}

    def task(arm, key, threshold=None):
        row, ep = source[arm, key], episodes[key[:2]]
        if row["seed"] != ep["seed"] or not row["success"]:
            raise ValueError(f"Unexpected archive metadata for {arm} {key}")
        return row, meta["snapshot_path"], ep, meta["max_yaw_rate_inconsistency_radps"], threshold

    with ProcessPoolExecutor(max_workers=min(16, len(os.sched_getaffinity(0)))) as pool:
        baseline = execute(pool, [task(arm, key) for key in selected for arm in (V9, D12)], "Baseline")
        by_arm = {arm: [row for row in baseline if row["arm"] == arm] for arm in (V9, D12)}
        v9 = {tuple(row["case"]): row for row in by_arm[V9]}
        highest_delta = sorted(v9, key=lambda key: (-feature_value(v9[key], "max"), key))[:16]
        trial_keys = list(dict.fromkeys(worst + highest_delta))
        trial_rows = execute(
            pool, [task(V9, key, threshold) for key in trial_keys for threshold in THRESHOLDS],
            "Conditional RTI",
        )
    trial_map = {(tuple(row["case"]), row["threshold"]): row for row in trial_rows}
    counterfactual = {
        "worst_peak": counterfactual_summary(worst, v9, trial_map),
        "highest_delta": counterfactual_summary(highest_delta, v9, trial_map),
        "cohort_overlap": len(set(worst) & set(highest_delta)),
    }
    stats = {arm: episode_statistics(rows) for arm, rows in by_arm.items()}
    for row in baseline:
        row["stratum"], row["is_focus_case"] = selected[tuple(row["case"])]
    git_status = subprocess.check_output(
        ["git", "-C", str(WORKTREE), "status", "-sb", "--untracked-files=all"], text=True,
    ).strip()
    expected_status = "## feat/v9-post-audit-nmpc\n?? research/scheme_a/learning/audit_rti_residual_diff.py"
    if git_status != expected_status:
        raise ValueError(f"Unexpected repository status:\n{git_status}")
    doc = dict(
        work_order="WO-4a", git_status=git_status, input_provenance=provenance,
        horizon_stages=N_HORIZON, dt_s=DT, sigma=SIGMA.tolist(), pre_peak_window_ticks=15,
        yaw_rate_consistency_mode="derived_from_psi", decouple_path_tangent=True,
        live_ros2=live, paired_sample_size=len(selected), baseline_replays=baseline,
        baseline_archive_max_abs_error_m=max(max(row["baseline_abs_error"].values()) for row in baseline),
        episode_statistics=stats, counterfactual=counterfactual,
        recommendation=recommendation(stats, counterfactual["worst_peak"]),
    )
    markdown = render_markdown(doc)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    for name, content in (
        ("rti_audit.json", json.dumps(doc, allow_nan=False, ensure_ascii=False, separators=(",", ":")) + "\n"),
        ("rti_audit.md", markdown),
    ):
        path = args.out_dir / name
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(content, encoding="utf-8")
        temporary.replace(path)
    print(markdown, flush=True)


if __name__ == "__main__":
    main()
