#!/usr/bin/env python3
"""Calibrate the Phase B energy contract and sweep the frozen reference lead."""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
import csv
from dataclasses import asdict, dataclass, replace
from functools import partial
from itertools import product
import json
import math
import multiprocessing
import os
from pathlib import Path

import eval_robustness_ablation as robustness
from eval_fusion_arms import CONTRACT as E0_BASE

E2_CURRENT = robustness.CONTRACT
E2_V2 = E2_CURRENT.with_name("contract_controlled_sim_energy_v2.json")
CALIBRATION_REGIMES = ("R0_clean", "R2_wrench_strong", "R4_combined_nominal", "R5_combined_harsh")
COARSE_REGIMES = ("R0_clean", "R4_combined_nominal")
ARM = "gp_dob_nmpc"
MAX_SOLVER_MS = 1.5
MAX_SURGE_ERROR = 0.005
MIN_PROGRESS_RATIO = 1.0
MAX_CLEAN_RAW_ENERGY_RATIO = 0.85
MAX_TV_RATIO = 1.15
MAX_CLEAN_CTE_RATIO = 0.95
MAX_DISTURBED_CTE_RATIO = 1.01
NORM_ENERGY_KEY = "energy_per_meter_speed_norm"
PARETO_SCHEMA = "phase-b-speed-energy-cte-v1"
PARETO_FIELDS = (
    "reference_lead_s", "regime", "episodes", "signed_surge_error_mps", "along_track_progress_m",
    "energy_per_meter", NORM_ENERGY_KEY, "cross_track_rmse_m", "tv_per_step",
    "success_pct", "solver_failure_ticks", "contract_sha256",
)


@dataclass(frozen=True)
class Weights:
    q_lag: int
    q_ct: int
    r_cm: float
    r_dm: float
    drag_ff_gain: float
    rd: float
    reference_lead_s: float
    q_u: int = 25

    def contract(self, template: dict) -> dict:
        return {
            **template,
            "Q": [self.q_lag, self.q_ct, 60, self.q_u, 1, 8],
            "Qf_scale": 8,
            "R": [self.r_cm, self.r_dm],
            "Rd": [self.rd, self.rd],
            "drag_ff_gain": self.drag_ff_gain,
            "reference_projection_mode": "polyline_time",
            "reference_lead_s": self.reference_lead_s,
            "reference_monotonic_window": True,
        }


def hydro_steady_energy_per_meter(u_mps: float, xu: float, xuu: float) -> float:
    u = max(0.1, float(u_mps))
    drag_n = (-float(xu) - float(xuu) * abs(u)) * u
    return (drag_n * drag_n) / (2.0 * u)


def speed_normalized_energy_per_meter(
    energy_per_meter: float,
    signed_surge_error_mps: float,
    *,
    u_nom: float = 0.6,
    xu: float = -2.272063,
    xuu: float = -11.571784,
) -> float:
    u_eff = max(0.1, float(u_nom) + float(signed_surge_error_mps))
    return float(energy_per_meter) * (
        hydro_steady_energy_per_meter(u_nom, xu, xuu)
        / hydro_steady_energy_per_meter(u_eff, xu, xuu)
    )


def hydro_params(template: dict) -> dict[str, float]:
    return {
        "u_nom": float(template["cruise_speed"]),
        "xu": float(template["hydro"]["Xu"]),
        "xuu": float(template["hydro"]["Xuu"]),
    }


def _normalized_energy(row: dict, **hydro: float) -> float | None:
    energy, surge = row["energy_per_meter"], row["signed_surge_error_mps"]
    if energy is None or surge is None:
        return None
    return speed_normalized_energy_per_meter(energy, surge, **hydro)


def coarse_grid() -> list[Weights]:
    q_pairs = ((25, 75), (25, 80), (30, 80), (30, 85))
    r_pairs = ((0.06, 0.18), (0.06, 0.20), (0.08, 0.20))
    leads = (0.25, 0.26, 0.27, 0.28)
    treatments = tuple(product((0.85, 1.0), (0.70, 0.75)))
    # Each Q/R pair sees all four leads. At each R pair, every gain/Rd
    # treatment also sees all four leads across the Q pairs.
    return [
        Weights(*q, *r, *treatment, leads[(i + 2 * j + k) % len(leads)])
        for (i, q), (j, r), (k, treatment) in product(enumerate(q_pairs), enumerate(r_pairs), enumerate(treatments))
    ]


def gate_checks(
    regimes: dict, e0: dict, e2: dict, *, u_nom: float = 0.6, xu: float = -2.272063, xuu: float = -11.571784,
) -> dict:
    """Apply the Gate 2 thresholds to regime means."""
    clean = regimes["R0_clean"]
    current_clean = e2["R0_clean"]
    progress, surge = clean["along_track_progress_m"], clean["signed_surge_error_mps"]
    hydro = dict(u_nom=u_nom, xu=xu, xuu=xuu)
    clean_norm = _normalized_energy(clean, **hydro)
    checks = {
        "all_episodes_successful": all(
            row["success_pct"] == 100 and row["solver_failure_ticks"] == 0 for row in regimes.values()
        ),
        "solver_ms_below_limit": all(
            row["solver_ms_mean"] is not None and row["solver_ms_mean"] < MAX_SOLVER_MS
            for row in regimes.values()
        ),
        "clean_surge_within_limit": surge is not None and abs(surge) <= MAX_SURGE_ERROR,
        "clean_progress_vs_e2": progress is not None and (
            progress >= MIN_PROGRESS_RATIO * current_clean["along_track_progress_m"]
        ),
        "clean_norm_energy_vs_e2": clean_norm is not None and (
            clean_norm <= _normalized_energy(current_clean, **hydro)
            and clean["energy_per_meter"] <= MAX_CLEAN_RAW_ENERGY_RATIO * e0["R0_clean"]["energy_per_meter"]
        ),
        "regimes": {},
    }
    for name in CALIBRATION_REGIMES:
        if name not in regimes:
            continue
        row, base, current = regimes[name], e0[name], e2[name]
        cte, energy, dm, opposing, tv = (row[key] for key in (
            "cross_track_rmse_m", "energy_per_meter", "diff_mode_l2_dt", "opposing_thrust_fraction", "tv_per_step",
        ))
        is_clean = name == "R0_clean"
        cte_limit = MAX_CLEAN_CTE_RATIO if is_clean else MAX_DISTURBED_CTE_RATIO
        current_dm = current["diff_mode_l2_dt"]
        if is_clean:
            dm_pass = dm is not None and (
                dm <= current_dm or (
                    progress is not None and progress > 0
                    and dm / progress < current_dm / current["along_track_progress_m"]
                )
            )
        else:
            dm_pass = dm is not None and opposing is not None and (
                dm < current_dm and opposing < current["opposing_thrust_fraction"]
            )
        checks["regimes"][name] = {
            "beats_e0_tracking_and_energy": cte is not None and energy is not None and (
                cte < base["cross_track_rmse_m"] and energy < base["energy_per_meter"]
            ),
            "cte_vs_e2": cte is not None and cte <= cte_limit * current["cross_track_rmse_m"],
            "dm_and_opposing_vs_e2": dm_pass,
            "tv_within_limit": tv is not None and (
                tv < base["tv_per_step"] and tv <= MAX_TV_RATIO * current["tv_per_step"]
            ),
        }
    return checks


def _failed_checks(checks: dict) -> list[str]:
    return [
        key for key, passed in checks.items() if key != "regimes" and not passed
    ] + [
        f"{regime}.{key}" for regime, gates in checks["regimes"].items() for key, passed in gates.items()
        if not passed
    ]


def _score(row: dict, e0: dict, e2: dict, hydro: dict) -> tuple:
    checks = row["checks"] = gate_checks(row["regimes"], e0, e2, **hydro)
    failed = row["failed_checks"] = _failed_checks(checks)
    row["eligible"] = not failed
    tv_ratios, energy_cte_ratios = [], []
    for name, values in row["regimes"].items():
        current = e2[name]
        tv = values["tv_per_step"]
        norm, cte = values[NORM_ENERGY_KEY], values["cross_track_rmse_m"]
        if tv is not None:
            tv_ratios.append(tv / current["tv_per_step"])
        if norm is not None and cte is not None:
            energy_cte_ratios.append(norm / current[NORM_ENERGY_KEY] + cte / current["cross_track_rmse_m"])
    count = len(row["regimes"])
    row["mean_tv_ratio_vs_e2"] = math.fsum(tv_ratios) / count if len(tv_ratios) == count else None
    row["mean_norm_energy_plus_cte_ratio_vs_e2"] = (
        math.fsum(energy_cte_ratios) / count if len(energy_cte_ratios) == count else None
    )
    return (
        not row["eligible"], not checks["all_episodes_successful"], not checks["solver_ms_below_limit"],
        len(failed), row["mean_tv_ratio_vs_e2"] is None, row["mean_tv_ratio_vs_e2"],
        row["mean_norm_energy_plus_cte_ratio_vs_e2"] is None, row["mean_norm_energy_plus_cte_ratio_vs_e2"],
        row["id"],
    )


def stage2_shortlist(stage1: list[dict]) -> list[dict]:
    eligible = sorted((row for row in stage1 if row["eligible"]), key=lambda row: row["rank"])
    by_energy_and_cte = sorted(eligible, key=lambda row: (
        row["mean_norm_energy_plus_cte_ratio_vs_e2"] is None,
        row["mean_norm_energy_plus_cte_ratio_vs_e2"], row["rank"],
    ))
    shortlist = {}
    for row in eligible[:6] + by_energy_and_cte[:6] + eligible:
        shortlist.setdefault(row["id"], row)
        if len(shortlist) == 12:
            break
    return list(shortlist.values())


def _write_json(path: Path, doc: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(doc, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def _evaluate(
    pool, episodes: list[dict], contract: Path, regimes: tuple[str, ...], hydro: dict, existing=None,
) -> dict:
    runs = {} if existing is None else dict(existing)
    missing = [regime for regime in regimes if regime not in runs]
    tasks = [
        (episode, ARM, regime, robustness.DEFAULT_TICKS, "manifest", None)
        for regime in missing for episode in episodes
    ]
    results = iter(pool.map(partial(robustness._run_task, contract_path=contract), tasks))
    for regime in missing:
        runs[regime] = [next(results) for _ in episodes]
    aggregates = {name: robustness._aggregate(runs[name]) for name in regimes}
    for row in aggregates.values():
        row[NORM_ENERGY_KEY] = _normalized_energy(row, **hydro)
    return {"contract": robustness._artifact(contract), "regimes": aggregates, "runs": runs}


def pareto_leads(frozen_lead: float) -> list[float]:
    return sorted({0.10, 0.15, 0.20, 0.25, 0.30, frozen_lead})


def _write_pareto(out: Path, doc: dict) -> None:
    _write_json(out.with_suffix(".json"), doc)
    temporary = out.with_suffix(".csv.tmp")
    with temporary.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=PARETO_FIELDS)
        writer.writeheader()
        writer.writerows(doc["rows"])
    temporary.replace(out.with_suffix(".csv"))


def _pareto_sweep(pool, episodes, args, seeds, frozen_path, out, existing=None) -> None:
    frozen = robustness._read_json(frozen_path)
    frozen_lead = float(frozen["reference_lead_s"])
    hydro = hydro_params(frozen)
    contract_dir = args.out / "pareto_contracts" / args.split
    contract_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for lead in pareto_leads(frozen_lead):
        path = frozen_path
        if lead != frozen_lead:
            path = contract_dir / f"lead_{lead:.2f}.json"
            _write_json(path, {**frozen, "reference_lead_s": lead})
        result = _evaluate(pool, episodes, path, COARSE_REGIMES, hydro, existing if lead == frozen_lead else None)
        for regime, values in result["regimes"].items():
            row = {"reference_lead_s": lead, "regime": regime, "contract_sha256": result["contract"]["sha256"]}
            rows.append({key: (row | values)[key] for key in PARETO_FIELDS})
        print(f"{args.split} Pareto lead {lead:.2f} s complete", flush=True)
    _write_pareto(out, {
        "schema": PARETO_SCHEMA,
        "metadata": {
            **robustness._metadata(args, seeds, episodes, [ARM], contract_path=frozen_path),
            "hydro_params": hydro,
            "regimes": COARSE_REGIMES,
            "reference_leads_s": pareto_leads(frozen_lead),
        },
        "rows": rows,
    })


def _report(doc: dict) -> str:
    selected = doc["selected"]
    stage2 = doc["stage2"]
    promoted = doc["metadata"]["stage2_promoted_ids"]
    sections = [
        "# Phase B calibration",
        "The calibration split supplied 12 episodes at seed offset 0. All configurations used GP + DOB-NMPC "
        "with WF-ESO poles (0.80, 0.86), Z2 GP and smooth OOD.",
        f"Stage 1 evaluated {len(doc['stage1'])} candidates on R0 and R4 and found "
        f"{sum(row['eligible'] for row in doc['stage1'])} eligible. Stage 2 added R2 and R5 "
        f"for {len(promoted)} promoted candidates and completed {len(stage2) - len(promoted)} local refinements.",
        "Promotion combines the six lowest TV ratios and six lowest sums of normalized E/m and CTE ratios, "
        "then fills any remaining places from the Stage 1 ranking of eligible candidates.",
        "Eligible candidates rank by mean TV/step relative to E2_current, then by mean relative normalized "
        "E/m plus relative CTE. Ineligible candidates rank by episode success, runtime, failed check count "
        "and the same metric ratios. The candidate identifier breaks ties.",
        f"**Calibration PASS.** Frozen `{selected['id']}` with SHA-256 `{selected['contract']['sha256']}`."
        if selected else "**Calibration FAIL.** No fully evaluated candidate qualified.",
        "The R0 gates require |signed surge| ≤ 0.005 m/s, progress ≥ E2_current, normalized E/m ≤ E2_current, "
        "raw E/m ≤ 0.85 × E0_base and CTE ≤ 0.95 × E2_current. Each gate regime requires lower CTE, "
        "raw E/m and TV/step than E0_base, plus TV/step ≤ 1.15 × E2_current. Disturbed regimes also "
        "require CTE ≤ 1.01 × E2_current and lower DM and opposing fraction than E2_current. R0 requires "
        "DM ≤ E2_current or lower DM per meter. All evaluated regimes require 100% success, zero failed "
        "solver ticks and mean solve time < 1.5 ms.",
    ]
    for label, candidates in (("Stage 2 frontier", stage2), ("Stage 1 frontier", doc["stage1"])):
        ranked = sorted(candidates, key=lambda row: row["rank"])
        sections.extend([
            f"## {label}",
            robustness._md_table(
                ["Candidate", "Weights", "Mean TV ÷ E2", "Mean E/m_norm ÷ E2 + CTE ÷ E2", "Failed checks"],
                [[row["id"], str(row["weights"]), _format(row["mean_tv_ratio_vs_e2"]),
                  _format(row["mean_norm_energy_plus_cte_ratio_vs_e2"]), ", ".join(row["failed_checks"]) or "PASS"]
                 for row in ranked],
            ),
        ])
        rows = []
        for candidate in [*doc["baselines"].values(), *ranked]:
            for name, values in candidate["regimes"].items():
                rows.append([
                    candidate["id"], name, *[_format(values[key]) for key in (
                        "cross_track_rmse_m", "energy_per_meter", NORM_ENERGY_KEY, "diff_mode_l2_dt",
                        "opposing_thrust_fraction", "tv_per_step", "along_track_progress_m",
                        "signed_surge_error_mps", "solver_ms_mean", "success_pct",
                    )], str(values["solver_failure_ticks"]),
                ])
        sections.append(robustness._md_table(
            ["Config", "Regime", "CTE (m)", "E/m", "E/m_norm", "DM", "Opposing fraction", "TV/step (N)",
             "Progress (m)", "Signed surge (m/s)", "Solve mean (ms)", "Success (%)", "Failed solver ticks"], rows,
        ))
    sections.append("Full precision, candidate parameters, contract hashes and episode metrics are in "
                    "`calibration_summary.json`.")
    return "\n\n".join(sections) + "\n"


def _format(value: float | None) -> str:
    return f"{value:.9g}" if value is not None else "—"


def _calibrate(pool, episodes, args, seeds) -> int:
    template = robustness._read_json(E2_CURRENT)
    hydro = hydro_params(template)
    contract_dir = args.out / "contracts"
    contract_dir.mkdir(exist_ok=True)
    doc = {
        "metadata": {
            **robustness._metadata(args, seeds, episodes, [ARM]),
            "calibration_script": robustness._artifact(Path(__file__).resolve()),
            "coarse_regimes": COARSE_REGIMES,
            "stage2_regimes": CALIBRATION_REGIMES,
            "max_solver_ms": MAX_SOLVER_MS,
            "max_clean_surge_error_mps": MAX_SURGE_ERROR,
            "min_clean_progress_ratio": MIN_PROGRESS_RATIO,
            "max_clean_raw_energy_ratio": MAX_CLEAN_RAW_ENERGY_RATIO,
            "max_tv_ratio": MAX_TV_RATIO,
            "max_clean_cte_ratio": MAX_CLEAN_CTE_RATIO,
            "max_disturbed_cte_ratio": MAX_DISTURBED_CTE_RATIO,
            "hydro_params": hydro,
        },
        "baselines": {}, "stage1": [], "stage2": [], "selected": None,
    }
    summary = args.out / "calibration_summary.json"
    for name, path in (("E0_base", E0_BASE), ("E2_current", E2_CURRENT)):
        doc["baselines"][name] = {"id": name, **_evaluate(pool, episodes, path, CALIBRATION_REGIMES, hydro)}
        print(f"Calibration baseline {name} complete", flush=True)
    base = doc["baselines"]["E0_base"]["regimes"]
    current = doc["baselines"]["E2_current"]["regimes"]

    def candidate(name: str, weights: Weights, regimes: tuple[str, ...], existing=None) -> dict:
        path = contract_dir / f"{name}.json"
        if existing is None:
            _write_json(path, weights.contract(template))
        row = {"id": name, "weights": asdict(weights), **_evaluate(pool, episodes, path, regimes, hydro, existing)}
        row["rank"] = _score(row, base, current, hydro)
        return row

    grid = coarse_grid()
    by_weights = {}
    for index, weights in enumerate(grid, 1):
        row = candidate(f"c{index:02d}", weights, COARSE_REGIMES)
        doc["stage1"].append(row)
        by_weights[weights] = row
        if index % 4 == 0 or index == len(grid):
            _write_json(summary, doc)
            print(f"Calibration stage 1 {index}/{len(grid)}", flush=True)

    shortlist = stage2_shortlist(doc["stage1"])
    doc["metadata"]["stage2_promoted_ids"] = [row["id"] for row in shortlist]
    for index, row in enumerate(shortlist, 1):
        weights = Weights(**row["weights"])
        full = candidate(row["id"], weights, CALIBRATION_REGIMES, row["runs"])
        doc["stage2"].append(full)
        by_weights[weights] = full
        _write_json(summary, doc)
        print(f"Calibration stage 2 {index}/{len(shortlist)}", flush=True)

    doc["stage2"].sort(key=lambda row: row["rank"])
    polish_index = 0
    for row in doc["stage2"][:2]:
        center = Weights(**row["weights"])
        leads = [round(center.reference_lead_s + delta, 2) for delta in (-0.01, 0, 0.01)]
        penalties = sorted({max(0.65, min(0.80, round(center.rd + delta, 2))) for delta in (-0.05, 0, 0.05)})
        for lead, rd in product(leads, penalties):
            weights = replace(center, reference_lead_s=lead, rd=rd)
            previous = by_weights.get(weights)
            if previous is not None and len(previous["regimes"]) == len(CALIBRATION_REGIMES):
                continue
            polish_index += 1
            name = previous["id"] if previous else f"polish_{polish_index:02d}"
            full = candidate(name, weights, CALIBRATION_REGIMES, previous["runs"] if previous else None)
            doc["stage2"].append(full)
            by_weights[weights] = full
            _write_json(summary, doc)
            print(f"Calibration polish {name} complete", flush=True)

    doc["stage2"].sort(key=lambda row: row["rank"])
    if not doc["stage2"] or not doc["stage2"][0]["eligible"]:
        _write_json(summary, doc)
        (args.out / "calibration_report.md").write_text(_report(doc), encoding="utf-8")
        print("Calibration FAIL. No candidate cleared all four regimes.", flush=True)
        return 1

    selected = doc["stage2"][0]
    frozen_path = args.contract_out
    frozen_path.write_bytes(Path(selected["contract"]["path"]).read_bytes())
    doc["selected"] = {
        "id": selected["id"], "weights": selected["weights"], "eligible": selected["eligible"],
        "checks": selected["checks"], "contract": robustness._artifact(frozen_path),
    }
    _pareto_sweep(pool, episodes, args, seeds, frozen_path, args.out / "pareto_sweep_calibration", selected["runs"])
    _write_json(summary, doc)
    (args.out / "calibration_report.md").write_text(_report(doc), encoding="utf-8")
    print(f"Calibration PASS, frozen {selected['id']}", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=("calibration", "final_test"), required=True)
    parser.add_argument("--seed", type=int, choices=(0,), help="calibration seed offset")
    parser.add_argument("--seeds", choices=("0,1,2",), help="held-out Pareto seed offsets (default: 0,1,2)")
    parser.add_argument("--contract-out", type=Path, help="v2 contract output for the calibration split")
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    calibration = args.split == "calibration"
    if args.workers < 1:
        parser.error("workers must be positive")
    if (calibration and args.seeds is not None) or (not calibration and args.seed is not None):
        parser.error("use --seed 0 for calibration and --seeds 0,1,2 for final_test")
    seeds = [0] if calibration else [0, 1, 2]
    if calibration:
        args.contract_out = (args.contract_out or E2_V2).resolve()
        if args.contract_out in (E0_BASE.resolve(), E2_CURRENT.resolve()):
            parser.error("--contract-out must be distinct from both baseline contracts")
    else:
        if args.contract_out is not None:
            parser.error("--contract-out is only available for the calibration split")
        summary = robustness._read_json(args.out / "calibration" / "calibration_summary.json")
        selected = summary["selected"]
        if not selected or not selected["eligible"]:
            parser.error("the Phase B v2 contract must match a passing calibration")
        frozen_path = Path(selected["contract"]["path"])
        if selected["contract"] != robustness._artifact(frozen_path):
            parser.error("the Phase B v2 contract checksum differs from the passing calibration")
    base_episodes = sorted(
        (row for row in robustness._read_json(robustness.SPLIT_MANIFEST)["episodes"] if row["split"] == args.split),
        key=lambda row: row["episode_name"],
    )
    if len(base_episodes) != 12:
        parser.error(f"expected 12 {args.split} episodes, found {len(base_episodes)}")
    episodes = [
        {**episode, "seed": int(episode["seed"]) + 10000 * offset, "seed_offset": offset}
        for offset in seeds for episode in base_episodes
    ]
    for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ[name] = "1"
    args.out.mkdir(parents=True, exist_ok=True)
    args.ticks, args.smoke, args.plant_profile = robustness.DEFAULT_TICKS, False, "manifest"
    with ProcessPoolExecutor(max_workers=args.workers, mp_context=multiprocessing.get_context("spawn")) as pool:
        if calibration:
            return _calibrate(pool, episodes, args, seeds)
        _pareto_sweep(pool, episodes, args, seeds, frozen_path, args.out / "pareto_sweep_heldout")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
