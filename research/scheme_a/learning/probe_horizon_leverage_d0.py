#!/usr/bin/env python3
"""Measure the leverage of fixed horizon shaping on the frozen WP-K1b calibration split."""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict, dataclass, replace
from functools import cache
from itertools import product
import json
import math
import multiprocessing
import os
from pathlib import Path
from time import monotonic
from tempfile import NamedTemporaryFile

# Each process owns a solver. Avoid nested BLAS pools in the GP predictor.
THREAD_VARIABLES = (
    "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
    "BLIS_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "NUMEXPR_NUM_THREADS",
)

import numpy as np

import eval_robustness_ablation as robustness
from calibrate_phase_b import E2_V2, NORM_ENERGY_KEY, _normalized_energy, hydro_params
from fusion_controller import FusionController, GpTrustGateConfig, HorizonShapingAction, HorizonShapingConfig

WORKDIR_D = robustness.SPLIT_MANIFEST.parents[2] / "scheme_A_oe_paper_v9_horizon_ppo_work"
OUT = WORKDIR_D / "d0_probe"
PROFILES = ("manifest", "nominal", "negative_combination")
REGIMES = ("R0_clean", "R4_combined_nominal", "R5_combined_harsh")
TICKS, DT, CASE_COUNT = 301, 0.2, 108
CONTRACT_SHA256 = "bf413e6903cf59e8b9def3157d78c6edc223b474c3ee93974a492888016c2452"
MANIFEST_SHA256 = "dd02b70a9990bf1b700940af893990fc4b442a9d91f6470a83ee7d83b017f5aa"
GP_SHA256 = "0458ff42752f45838b2c5c1f866533027d450a13ee7da087ea26378ea8f7578e"
SOLVER_SHA256 = "91924f79d2c8bf0a97dc281a48e9458e2503f51459f2af08e934b0454d1d723d"
ANCHOR_CTE_MM, ANCHOR_TOL_MM = 120.453, 0.001
CURVATURE_LOOKAHEAD_M = 0.6
PROGRESS_TOL_M = 0.5
TOP_PER_AXIS = 3
CTE = "cross_track_rmse_m"
PROGRESS = "along_track_progress_m"
SOLVE_MAX = "solver_ms_max"
METRICS = (CTE, "energy_per_meter", NORM_ENERGY_KEY, "tv_per_step", PROGRESS,
           "signed_surge_error_mps", "solver_ms_mean", SOLVE_MAX)
C02 = GpTrustGateConfig(
    enabled=True, alpha_max=0.08, d0=0.2, s_score=0.12, tau0=0.0,
    alpha_beta=0.35, beta_min=0.0, beta_init=0.5, score_clip=2.0,
    sigma_u=0.02, sigma_v=0.02, sigma_r=0.01, gamma_d=0.0,
    alpha_min_wrench=0.0, f_ref_n=4.0, m_ref_nm=1.0,
)
BASE_ARM = replace(
    robustness.ARMS["gp_dob_nmpc"], gp_trust_enabled=True, gp_trust_config=C02,
    dob_pole_force=0.80, dob_pole_moment=0.86, gp_rti_max_passes=1,
)


@dataclass(frozen=True)
class Case:
    episode: dict
    profile: str
    regime: str

    @property
    def key(self) -> tuple:
        return self.episode["episode_name"], self.episode["seed"], self.profile, self.regime


@dataclass(frozen=True)
class Candidate:
    name: str
    phase: str
    arm: str = "gp_dob_nmpc"
    k_crab: float = 0.0
    psi_max: float = 0.35
    psi_decay: float = 1.0
    k_kappa: float = 0.0
    rho_eso: float = 1.0
    lead_s: float | None = None
    oracle_beta: bool = False
    parents: tuple[str, ...] = ()


def calibration_cases() -> list[Case]:
    if robustness.sha256_file(robustness.SPLIT_MANIFEST) != MANIFEST_SHA256:
        raise ValueError("The split manifest differs from the frozen WP-K1b input")
    episodes = sorted(
        (row for row in robustness._read_json(robustness.SPLIT_MANIFEST)["episodes"]
         if row["split"] == "calibration"),
        key=lambda row: row["episode_name"],
    )
    if len(episodes) != 12 or len({ep["episode_name"] for ep in episodes}) != 12:
        raise ValueError("Expected 12 distinct calibration episodes")
    return [Case(ep, profile, regime) for ep, profile, regime in product(episodes, PROFILES, REGIMES)]


def require_calibration_case(case: Case) -> None:
    episode = case.episode
    if (episode["split"] != "calibration" or episode.get("seed_offset", 0) != 0
            or case.profile not in PROFILES or case.regime not in REGIMES):
        raise ValueError("WP-D0 accepts only unmodified calibration cases in the frozen matrix")


@cache
def reference(maneuver: str, seed: int, cruise_speed: float):
    return robustness._reference(dict(maneuver=maneuver, seed=seed, cruise_speed=cruise_speed), TICKS)


@cache
def energy_contract() -> dict:
    return robustness._read_json(E2_V2)


def curvature_preview(path: np.ndarray):
    """Return signed d(heading)/d(arc length) from the segment 0.6 m ahead."""
    lengths = np.linalg.norm(np.diff(path[:, :2], axis=0), axis=1)
    arc = np.r_[0.0, np.cumsum(lengths)]
    heading_steps = np.diff(path[:, 2])
    heading_steps = np.arctan2(np.sin(heading_steps), np.cos(heading_steps))
    curvature = np.divide(heading_steps, lengths, out=np.zeros_like(lengths), where=lengths > 1e-9)
    segments = np.searchsorted(arc[1:], arc + CURVATURE_LOOKAHEAD_M, side="right")
    # A preview beyond the sampled path has zero curvature.
    return np.r_[curvature, 0.0][segments]


def make_policy(candidate: Candidate, profile: str, path: np.ndarray):
    contract = energy_contract()
    base_lead = contract.get("reference_lead_s", -1.0)
    if base_lead is None or base_lead == -1.0:
        base_lead = contract["reference_start_offset"] * DT
    delta_lead = 0.0 if candidate.lead_s is None else candidate.lead_s - base_lead
    target_beta = float(profile == "manifest")
    preview = curvature_preview(path) if candidate.k_kappa != 0.0 else None
    path_xy = path[:, :2]

    def act(controller: FusionController, x: np.ndarray) -> HorizonShapingAction:
        trust = controller.gp_trust
        heading = 0.0
        if candidate.k_crab != 0.0:
            fx_w, fy_w = trust.force_world
            psi = float(x[2])
            w_by = -math.sin(psi) * fx_w + math.cos(psi) * fy_w
            heading = candidate.k_crab * w_by
        if preview is not None:
            delta_xy = path_xy - x[:2]
            nearest = int(np.argmin(np.sum(delta_xy * delta_xy, axis=1)))
            heading += candidate.k_kappa * float(preview[nearest])
        delta_beta = target_beta - trust.beta_gp if candidate.oracle_beta else 0.0
        return HorizonShapingAction(heading, delta_beta, candidate.rho_eso, delta_lead)

    return act


def run_case(candidate: Candidate, case: Case) -> dict:
    require_calibration_case(case)
    ep = case.episode
    ref = reference(ep["maneuver"], ep["seed"], ep["cruise_speed"])
    use_trust = candidate.name not in ("dob_nmpc", "gp_dob_nmpc")
    policy = make_policy(candidate, case.profile, ref[0]) if candidate.oracle_beta or candidate.phase != "anchors" else None
    row = robustness.run_robustness_episode(
        ep, candidate.arm, case.regime, ticks=TICKS, plant_profile=case.profile,
        contract_path=E2_V2, arm_override=BASE_ARM if use_trust else None, reference=ref,
        horizon_policy=policy, horizon_config=HorizonShapingConfig(
            psi_decay=candidate.psi_decay, max_delta_psi_rad=candidate.psi_max,
        ),
    )
    row[NORM_ENERGY_KEY] = _normalized_energy(row, **hydro_params(energy_contract()))
    return {
        "key": list(case.key), "ticks": row["ticks_executed"],
        "success": bool(row["success"] and row["ticks_executed"] == TICKS),
        "solver_failures": row["solver_failures"], "first_solver_error": row["first_solver_error"],
        "metrics": {key: value if value is not None and math.isfinite(value) else None
                    for key in METRICS for value in (row[key],)},
    }


def write_atomic(path: Path, content: str) -> None:
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temp:
        temp_path = Path(temp.name)
        try:
            temp.write(content)
            temp.close()
            temp_path.replace(path)
        finally:
            temp_path.unlink(missing_ok=True)


def write_json(path: Path, data: dict) -> None:
    write_atomic(path, json.dumps(data, indent=2, allow_nan=False) + "\n")


def frozen_metadata(cases: list[Case]) -> dict:
    contract = energy_contract()
    if (contract["dt"], robustness.DT, robustness.DEFAULT_TICKS) != (DT, DT, TICKS):
        raise ValueError("The timing differs from the frozen WP-K1b calibration")
    files = {
        "manifest": (robustness.SPLIT_MANIFEST, MANIFEST_SHA256),
        "contract": (E2_V2, CONTRACT_SHA256),
        "pooled_gp": (robustness.GP_POOLED, GP_SHA256),
        "solver": (Path(robustness.DEFAULT_LIB_PATH), SOLVER_SHA256),
    }
    inputs = {name: robustness._artifact(path) for name, (path, _) in files.items()}
    for name, (_, digest) in files.items():
        if inputs[name]["sha256"] != digest:
            raise ValueError(f"The {name} differs from the frozen WP-K1b input")
    sources = set(Path(robustness.__file__).parent / name for name in (
        "eval_robustness_ablation.py", "fusion_controller.py", "fusion_solver.py",
        "gp_model.py", "maneuver_reference.py", "closed_loop_metrics.py", "calibrate_phase_b.py",
    ))
    sources.add(Path(__file__))
    # Logical names keep checkpoints portable across trees with the same code.
    inputs["source_sha256"] = {path.name: robustness.sha256_file(path) for path in sorted(sources)}
    inputs["plant_sha256"] = {
        path: robustness.sha256_file(Path(path)) for path in sorted({c.episode["plant_model_file"] for c in cases})
    }
    return {
        "split": "calibration", "seed_offset": 0, "ticks": TICKS, "dt_s": DT,
        "profiles": list(PROFILES), "regimes": list(REGIMES), "cases_per_candidate": CASE_COUNT,
        "case_keys": [list(c.key) for c in cases], "inputs": inputs, "c02": asdict(C02),
        "wf_eso_poles": [0.80, 0.86], "reference_lead_s": contract["reference_lead_s"],
        "curvature_lookahead_m": CURVATURE_LOOKAHEAD_M, "progress_tolerance_m": PROGRESS_TOL_M,
        "thread_environment": dict.fromkeys(THREAD_VARIABLES, "1"),
    }


def run_batch(pool, candidates: list[Candidate], cases: list[Case], checkpoints: Path) -> dict:
    results, pending, finished = {}, {}, {}
    start = monotonic()
    case_keys = [list(case.key) for case in cases]
    configs = {candidate.name: asdict(candidate) for candidate in candidates}
    if len({name.casefold() for name in configs}) != len(candidates):
        raise ValueError("Checkpoint identifiers must be unique on case-insensitive filesystems")
    missing = []
    for candidate in candidates:
        path = checkpoints / f"{candidate.name}.json"
        config = json.loads(json.dumps(configs[candidate.name]))
        if path.exists():
            receipt = robustness._read_json(path)
            if receipt["config"] != config or [row["key"] for row in receipt["rows"]] != case_keys:
                raise ValueError(f"Checkpoint configuration/case mismatch for {candidate.name}")
            results[candidate.name] = receipt["rows"]
            continue
        missing.append(candidate)
    for candidate in missing:
        results[candidate.name] = [None] * len(cases)
        finished[candidate.name] = 0
        for index, case in enumerate(cases):
            pending[pool.submit(run_case, candidate, case)] = candidate.name, index
    phases = ", ".join(dict.fromkeys(candidate.phase for candidate in candidates))
    print(f"{phases}: {len(pending)} rollouts scheduled for {len(candidates)} candidates", flush=True)
    for future in as_completed(pending):
        name, index = pending[future]
        rows = results[name]
        rows[index] = future.result()
        finished[name] += 1
        if finished[name] == len(cases):
            write_json(checkpoints / f"{name}.json", {"config": configs[name], "rows": rows})
            print(f"{name} complete after {monotonic() - start:.1f} s", flush=True)
    return results


def aggregate(rows: list[dict]) -> dict:
    result = {
        "cases": len(rows), "successful_cases": sum(row["success"] for row in rows),
        "solver_failures": sum(row["solver_failures"] for row in rows),
    }
    for key in METRICS:
        values = [row["metrics"][key] for row in rows]
        result[key] = None
        if all(value is not None for value in values):
            result[key] = max(values) if key == SOLVE_MAX else math.fsum(values) / len(values)
    return result


def summarize(candidate: Candidate, rows: list[dict]) -> dict:
    return {
        "config": asdict(candidate), "pooled": aggregate(rows),
        "profiles": {key: aggregate([row for row in rows if row["key"][2] == key]) for key in PROFILES},
        "regimes": {key: aggregate([row for row in rows if row["key"][3] == key]) for key in REGIMES},
    }


def rank(summary: dict) -> tuple:
    metrics = summary["pooled"]
    cte = metrics[CTE] if metrics[CTE] is not None else math.inf
    return metrics["successful_cases"] != metrics["cases"], cte, summary["config"]["name"]


def progress_eligible(metrics: dict, anchor: dict) -> bool:
    return (metrics["successful_cases"] == metrics["cases"] and metrics["solver_failures"] == 0
            and metrics[PROGRESS] is not None and abs(metrics[PROGRESS] - anchor[PROGRESS]) <= PROGRESS_TOL_M)


def oracle(rows_by_candidate: dict, static: str, anchor: str, group_indices: tuple) -> dict:
    """Select one tested D config per group of paired cases."""
    groups = {}
    for index, row in enumerate(rows_by_candidate[anchor]):
        key = tuple(row["key"][i] for i in group_indices)
        groups.setdefault(key, []).append(index)
    chosen = []
    choices = []
    for key, indices in groups.items():
        by_name = {name: [rows[i] for i in indices] for name, rows in rows_by_candidate.items()}
        scores = {name: aggregate(rows) for name, rows in by_name.items()}
        baseline = scores[static]
        name = min(
            (name for name, metrics in scores.items()
             if name != anchor and metrics["successful_cases"] == metrics["cases"] and metrics[CTE] is not None),
            key=lambda name: (scores[name][CTE], name),
        )
        chosen.extend(by_name[name])
        choices.append({
            "group": list(key), "candidate": name, "metrics": scores[name],
            "gain_vs_static_mm": 1000 * (baseline[CTE] - scores[name][CTE]),
            "progress_delta_vs_c02_m": scores[name][PROGRESS] - scores[anchor][PROGRESS],
        })
    pooled = aggregate(chosen)
    static_metrics = aggregate(rows_by_candidate[static])
    return {"pooled": pooled, "choices": choices,
            "gain_vs_static_mm": 1000 * (static_metrics[CTE] - pooled[CTE])}


def render_report(doc: dict) -> str:
    candidates = doc["candidates"]
    base = candidates["c02"]["pooled"]
    static = doc["analytic_horizon_shaped_c02"]

    def fmt(value, digits=6):
        return "—" if value is None else f"{value:.{digits}f}"

    def metrics_cells(row, anchor):
        cte = row[CTE]
        delta = None if cte is None else (cte - anchor[CTE]) * 1000
        return " | ".join([
            str(row["cases"]), fmt(None if cte is None else cte * 1000), fmt(delta),
            fmt(row["energy_per_meter"]), fmt(row[NORM_ENERGY_KEY]), fmt(row["tv_per_step"]),
            fmt(row[PROGRESS]), fmt(row["signed_surge_error_mps"]), str(row["solver_failures"]),
            fmt(row["solver_ms_mean"]), fmt(row[SOLVE_MAX]),
        ])

    metric_headers = ("Cases | CTE mm | ΔCTE vs c02 mm | E/m | E/m norm | TV/step N | Progress m | "
                      "Signed surge error m/s | Solver failures | Mean solve ms | Max solve ms")
    lines = [
        "# WP-D0 horizon leverage on calibration", "",
        "The frozen matrix has 12 episodes, three plant profiles and three disturbance regimes. "
        "Each candidate runs 301 ticks per case at 0.2 s with seed offset zero.", "",
        "CTE is the mean of case-level cross-track RMSEs. ΔCTE is candidate minus c02 for the same cases. "
        "E/m is the applied squared-thrust integral per meter of along-track progress in N²s/m. "
        "E/m norm applies the WP-K1b speed normalization per case. "
        "Max solve ms is the maximum over successful ticks in the group and includes host load. "
        "TV/step is the mean absolute thrust change summed over the two channels.", "",
        "The heading offset is the clipped sum of k_crab times body-frame ESO lateral force and "
        "k_kappa times signed path curvature 0.6 m ahead. The lateral force uses the delayed state heading "
        "at solve time. For curvature, the nearest sample uses Euclidean distance and the preview "
        "uses distance along the path and the wrapped heading change per meter. "
        "The beta oracle sets the horizon GP multiplier to one on manifest and zero otherwise. "
        "The observer and the one-tick predictor continue to use the c02 gate.", "",
        f"The frozen reference lead is {doc['metadata']['reference_lead_s']:.2f} s. "
        "The lead sweep uses absolute seconds. A zero delta preserves the frozen reference.", "",
        "## Selection", "",
        f"- c02 reproduced {base[CTE] * 1000:.9f} mm against the 120.453 mm anchor.",
    ]
    if static is not None:
        metrics = candidates[static]["pooled"]
        lines.append(f"- Analytic Horizon-Shaped c02 is **{static}** with {metrics[CTE] * 1000:.6f} mm CTE, "
                     f"{(base[CTE] - metrics[CTE]) * 1000:.6f} mm below c02 and "
                     f"{metrics[PROGRESS] - base[PROGRESS]:+.6f} m progress relative to c02.")
        for label, result in doc["oracles"].items():
            lines.append(f"- {label} oracle reaches {result['pooled'][CTE] * 1000:.6f} mm CTE "
                         f"with {result['gain_vs_static_mm']:.6f} mm additional calibration gain.")
    else:
        lines.append("- Every combined candidate failed the static selection criteria.")
    lines += [
        "", "The combined grid uses the top three pooled candidates from each axis. "
        "The fixed policy must have 108 successful cases, zero solver failures and pooled mean progress "
        "within 0.5 m of c02. The oracles choose the lowest CTE part of the tested D grid for each group "
        "with full success. Each episode × regime choice is shared across all three profiles. "
        "Their in-sample gains measure conditional selection within the grid.",
        "", "## Candidate parameters", "",
        "| Candidate | Probe | k_crab rad/N | ψ max rad | ψ decay | k_kappa rad·m | ρ ESO | Lead s | Parents |",
        "|---|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for name, item in candidates.items():
        c = item["config"]
        lead = "frozen" if c["lead_s"] is None else f"{c['lead_s']:.2f}"
        lines.append(f"| {name} | {c['phase']} | {c['k_crab']:+.2f} | {c['psi_max']:.2f} | "
                     f"{c['psi_decay']:.2f} | {c['k_kappa']:.2f} | {c['rho_eso']:.2f} | {lead} | "
                     f"{', '.join(c['parents'])} |")
    for section, group in [("pooled", None), *(("profiles", p) for p in PROFILES),
                           *(("regimes", r) for r in REGIMES)]:
        anchor = base if group is None else candidates["c02"][section][group]
        lines += ["", f"## {group or 'Pooled'}", "", f"| Candidate | {metric_headers} |",
                  "|---|" + "---:|" * 11]
        for name, item in candidates.items():
            metrics = item[section] if group is None else item[section][group]
            lines.append(f"| {name} | {metrics_cells(metrics, anchor)} |")
    for label, result in doc["oracles"].items():
        lines += ["", f"## {label} oracle", "",
                  f"| Group | Candidate | Gain vs static mm | Δprogress vs group c02 m | {metric_headers} |",
                  "|---|---|---:|---:|" + "---:|" * 11]
        lines.append(f"| Pooled | group selection | {result['gain_vs_static_mm']:.6f} | "
                     f"{result['pooled'][PROGRESS] - base[PROGRESS]:+.6f} | "
                     f"{metrics_cells(result['pooled'], base)} |")
        for choice in result["choices"]:
            metrics = choice["metrics"]
            key = tuple(choice["group"])
            indices = (3,) if len(key) == 1 else (0, 3)
            anchor = aggregate([row for row in doc["case_results"]["c02"]
                                if tuple(row["key"][i] for i in indices) == key])
            lines.append(f"| {' / '.join(key)} | {choice['candidate']} | {choice['gain_vs_static_mm']:.6f} | "
                         f"{choice['progress_delta_vs_c02_m']:+.6f} | {metrics_cells(metrics, anchor)} |")
    return "\n".join(lines) + "\n"


def run(workers: int) -> dict:
    OUT.mkdir(parents=True, exist_ok=True)
    checkpoints = OUT / "rollout_checkpoints"
    checkpoints.mkdir(exist_ok=True)
    cases = calibration_cases()
    for case in cases:
        require_calibration_case(case)
    metadata = frozen_metadata(cases)
    metadata_path = checkpoints / "metadata.json"
    if metadata_path.exists() and robustness._read_json(metadata_path) != metadata:
        raise ValueError("Existing checkpoints use different inputs or source code")
    write_json(metadata_path, metadata)
    anchors = [
        Candidate("dob_nmpc", "anchors", arm="dob_nmpc"), Candidate("gp_dob_nmpc", "anchors"),
        Candidate("c02", "anchors"), Candidate("oracle_beta_c02", "anchors", oracle_beta=True),
    ]
    crab = [Candidate(f"A{i:02d}", "A", k_crab=k, psi_max=limit, psi_decay=decay)
            for i, (k, limit, decay) in enumerate(product(
                (-0.12, -0.08, -0.05, -0.03, 0.03, 0.05, 0.08),
                (0.15, 0.25, 0.35), (1.0, 0.94),
            ), 1)]
    decay = [Candidate(f"B{i:02d}", "B", rho_eso=rho)
             for i, rho in enumerate((0.75, 0.80, 0.85, 0.90, 0.95, 0.98, 1.00), 1)]
    lead = [Candidate(f"lead-{i:02d}", "C", lead_s=seconds)
            for i, seconds in enumerate((0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.8), 1)]
    data, summaries = {}, {}

    def batch(pool, candidates):
        data.update(run_batch(pool, candidates, cases, checkpoints))
        summaries.update({c.name: summarize(c, data[c.name]) for c in candidates})

    def top(candidates, count):
        return sorted(candidates, key=lambda c: rank(summaries[c.name]))[:count]

    with ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context("spawn")) as pool:
        batch(pool, anchors)
        anchor = summaries["c02"]["pooled"]
        if anchor[CTE] is None or abs(anchor[CTE] * 1000 - ANCHOR_CTE_MM) > ANCHOR_TOL_MM:
            raise RuntimeError(f"Frozen c02 anchor mismatch: {anchor[CTE]} m")
        print(f"c02 anchor verified at {anchor[CTE] * 1000:.9f} mm", flush=True)
        batch(pool, [*crab, *decay, *lead])
        crab_best, = top(crab, 1)
        curvature = [replace(crab_best, name=f"A-kappa{i}", phase="A-curvature", k_kappa=k,
                             parents=(crab_best.name,))
                     for i, k in enumerate((0.0, 0.15, 0.30, 0.50))]
        batch(pool, curvature)
        combined = [
            replace(a, name=f"D{i:02d}", phase="D", rho_eso=b.rho_eso, lead_s=c.lead_s,
                    parents=(a.name, b.name, c.name))
            for i, (a, b, c) in enumerate(product(
                top(crab + curvature[1:], TOP_PER_AXIS), top(decay, TOP_PER_AXIS), top(lead, TOP_PER_AXIS),
            ), 1)
        ]
        batch(pool, combined)
    eligible = [c for c in combined if progress_eligible(summaries[c.name]["pooled"], anchor)]
    static = top(eligible, 1)[0].name if eligible else None
    choices = {name: data[name] for name in ("c02", *(c.name for c in combined))}
    # c02 supplies the progress and CTE reference for each group, while the oracle selects from D.
    oracles = {label: oracle(choices, static, "c02", keys) for label, keys in (
        ("Per regime", (3,)), ("Per episode × regime", (0, 3)),
    )} if static is not None else {}
    doc = {
        "metadata": metadata, "candidates": summaries, "case_results": data,
        "analytic_horizon_shaped_c02": static, "oracles": oracles,
    }
    write_json(OUT / "d0_leverage_summary.json", doc)
    write_atomic(OUT / "d0_leverage_summary.md", render_report(doc))
    return doc


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=min(16, len(os.sched_getaffinity(0))))
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be positive")
    for variable in THREAD_VARIABLES:
        os.environ[variable] = "1"
    result = run(args.workers)
    failures = sum(c["pooled"]["solver_failures"] for c in result["candidates"].values())
    incomplete = [name for name, c in result["candidates"].items()
                  if c["pooled"]["successful_cases"] != CASE_COUNT]
    print(f"{len(result['candidates'])} candidates, {failures} solver failures, best "
          f"{result['analytic_horizon_shaped_c02']}: {OUT}", flush=True)
    return int(bool(failures or incomplete or result["analytic_horizon_shaped_c02"] is None))


if __name__ == "__main__":
    raise SystemExit(main())
