"""Audit the OE v8 submission against the frozen evidence without regenerating it.

Run with python -m paper_oe_v8.verify_paper_submission in the paper environment.
The JSON includes failed checks and the command returns nonzero on any failure.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from collections import Counter
from hashlib import file_digest
from pathlib import Path

from .build_paper_tables import METRICS, ROS_COMPARISONS, render_tables
from .style import BASELINE, CONTRACT_PATH, ENSEMBLE, GATE3_DIR, NO_GATE, PAPER_DIR, SMOOTH, SOURCE_PATHS, load_frozen_sources

CTE, RAW, NORM, TV = (key for key, _, _ in METRICS)
MISS_KEYS = (
    "deadline_150ms_misses", "deadline_200ms_misses", "job_deadline_rejections",
    "worker_original_deadline_misses",
)
FIGURES = {
    "fig1_architecture": "fig:architecture",
    "fig2_equivariance_bilevel": "fig:equivariance_bilevel",
    "fig3_energy_pareto": "fig:energy_pareto",
    "fig4_main_7arm_ablation": "fig:main_7arm_ablation",
    "fig5_paired_forest_5seed": "fig:paired_forest_5seed",
    "fig6_bidirectional_mismatch": "fig:bidirectional_mismatch",
    "fig7_monotonic_case_study": "fig:monotonic_case_study",
    "fig8_ros2_realtime_gate": "fig:ros2_realtime_gate",
    "graphical_abstract": None,
}
PDF_LOGS = {
    "main": "main", "main_twocol_preview": "twocol", "supplementary": "supplementary",
}
NUMBERS = re.compile(r"(?<![\w.])[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:e[+-]?\d+)?(?!\w|\.\d)")
REF = r"\\(?:ref|eqref|autoref|pageref)\{([^{}]+)\}"
WORDS = re.compile(r"[A-Za-z0-9]+(?:(?:[.'’-]|--)[A-Za-z0-9]+)*")
NUMBER_WORDS = dict(zip(("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"), range(10)))


def read_tex(path: Path) -> str:
    return re.sub(r"(?<!\\)%[^\n]*", "", path.read_text(encoding="utf-8"))


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def fixed(value: float, places: int, scale: int = 1) -> str:
    return f"{value * scale:.{places}f}"


def normalize_number(token: str) -> str:
    mantissa, separator, exponent = token.replace(",", "").lstrip("+").partition("e")
    return f"{mantissa}e{int(exponent)}" if separator else mantissa


def pairs(row: dict, scale: int, *, p: bool = True) -> list[str]:
    values = [fixed(row["mean_diff"], 4, scale)]
    values.extend(fixed(row[key], 4, scale) for key in ("bootstrap_ci95_low", "bootstrap_ci95_high"))
    if p:
        values.append(f"{row['wilcoxon_p']:.3g}")
    return values


class Audit:
    def __init__(self) -> None:
        self.checks: list[dict] = []

    def expect(self, name: str, actual, expected, path: Path | None = None) -> None:
        self.checks.append({
            "check": name, "status": "PASS" if actual == expected else "FAIL",
            "actual": actual, "expected": expected, **({"path": str(path)} if path else {}),
        })

    def capture(self, name: str, path: Path, body: str, pattern: str, expected) -> None:
        matches = re.findall(pattern, body)
        self.expect(name, matches, [expected], path)

    def numbers(self, name: str, path: Path, body: str, pattern: str, expected) -> None:
        """Extract numbers from a specific clause or paragraph in its printed order."""
        matches = re.findall(pattern, body)
        actual = []
        for match in matches:
            match = re.sub(r"\\mathrm\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}", "", match)
            match = match.replace("--", " ").replace(r"\pm", " ")
            simplified = re.sub(r"\\times\s*10\^\{(-?\d+)\}", r"e\1", match)
            actual.append([normalize_number(n) for n in NUMBERS.findall(simplified)])
        self.expect(name, actual, [[normalize_number(str(s)) for s in expected]], path)

    def run(self, name: str, check, *args) -> None:
        try:
            check(self, *args)
        except (OSError, ValueError, KeyError, IndexError, TypeError, subprocess.SubprocessError) as error:
            self.expect(name, f"{type(error).__name__}: {error}", "completed")


def audit_bindings(audit: Audit, source: dict, supplemental: Path) -> None:
    calibration = source["calibration"]
    primary = calibration["primary"]
    contract = sha256(CONTRACT_PATH)
    policy = primary["onnx"]["sha256"]
    suite = source["suite_ab"]["metadata"]["inputs"]
    audit.expect("Suite A/B calibration SHA-256", sha256(SOURCE_PATHS["calibration"]), suite["selection"]["sha256"])
    audit.expect("Suite A/B contract SHA-256", suite["contract"]["sha256"], contract)
    audit.expect("Locked ONNX SHA-256", sha256(Path(primary["onnx"]["path"])), policy)
    for name, binding in {
        "Suite A/B": suite["policies"][str(primary["seed"])]["onnx"]["sha256"],
        "Suite D": source["ros2"]["configuration"]["primary"]["onnx"]["sha256"],
        "Suite E": source["case_study"]["metadata"]["policy"]["sha256"],
    }.items():
        audit.expect(f"{name} ONNX lock", binding, policy)
    body = read_tex(supplemental)
    for name, stem, digest in (
        ("contract", r"Energy v2 contract", contract), ("ONNX", rf"seed-{primary['seed']} ONNX", policy),
    ):
        audit.capture(f"Supplement {name} SHA-256", supplemental, body,
                      stem + r" SHA-256 is\s*\\nolinkurl\{([0-9a-f]+)\}", digest)
    audit.capture("Supplement selection lock", supplemental, body,
                  r"The lock was seed (\d+) with \\texttt\{([^}]+)\}, \\\(\\lambda_\\pi=([\d.]+)\\\) and \\texttt\{([^}]+)\}",
                  (str(primary["seed"]), primary["checkpoint"].replace("_", r"\_"),
                   str(primary["lambda_pi"]), primary["gate_mode"].replace("_", r"\_")))


def tabular_rows(body: str) -> list[list[str]]:
    """Keep row text, headings and group boundaries while ignoring source whitespace."""
    blocks = re.findall(r"\\begin\{tabular\}([^\n]*)\n(.*?)\\end\{tabular\}", body, re.S)
    return [[columns, *(" ".join(line.split()) for line in rows.splitlines() if line.strip())]
            for columns, rows in blocks]


def audit_main_table(audit: Audit, path: Path, expected: str) -> None:
    observed = tabular_rows(read_tex(path))
    reference = tabular_rows(expected)
    audit.expect("Table panels", len(observed), len(reference), path)
    for panel, (actual, required) in enumerate(zip(observed, reference), 1):
        audit.expect(f"Panel {panel} row count", len(actual) - 1, len(required) - 1, path)
        for row, (actual_row, expected_row) in enumerate(zip(actual, required)):
            audit.expect(f"Panel {panel} row {row}", actual_row, expected_row, path)


def calibration_gain(baseline: dict, metrics: dict) -> float:
    return sum(1 - metrics[key] / baseline[key] for key, _, _ in METRICS) / len(METRICS)


def audit_calibration(audit: Audit, source: dict, protocol: Path, supplement: Path, table: Path) -> None:
    calibration = source["calibration"]
    primary = calibration["primary"]
    authority, seed = str(primary["lambda_pi"]), str(primary["seed"])
    ranking = calibration["selection"]["ranking"]
    chosen = ranking[authority]
    protocol_text = read_tex(protocol)
    audit.capture("Protocol policy lock", protocol, protocol_text,
                  r"locked export is seed (\d+), \\code\{([^}]+)\}, \\\(\\lambda_\\pi=([\d.]+)\\\)",
                  (seed, primary["checkpoint"].replace("_", r"\_"), authority))
    audit.numbers("Protocol ensemble gain", protocol, protocol_text,
                  r"The ensemble at (.*?) joint fractional gain at",
                  [authority, fixed(chosen["joint_fractional_gain"], 3, 100)])
    audit.numbers("Supplement ensemble gain", supplement, read_tex(supplement),
                  r"Its ensemble joint fractional gain was \\\(([\d.]+)\\%",
                  [fixed(chosen["joint_fractional_gain"], 3, 100)])
    for participant, checks, pattern in (
        ("ensemble", chosen["ensemble_checks"], r"The ensemble at .*? passed all (\w+) checks"),
        ("seed", chosen["seed_checks"][seed], rf"Seed {seed} passed all (\w+)"),
    ):
        counts = re.findall(pattern, protocol_text)
        audit.expect(f"Protocol {participant} eligibility", [NUMBER_WORDS.get(s, s) for s in counts],
                     [sum(checks.values())], protocol)
        audit.expect(f"Locked {participant} calibration gates", [sum(checks.values()), len(checks)], [8, 8])

    cte_scopes = ["Pooled", *calibration["metadata"]["regimes"]]
    baseline = calibration["baseline"]["Pooled"]["metrics"]
    dash = r"\textemdash"
    checkpoint_metrics = ((CTE, 1000), (RAW, 1), (TV, 1), ("solver_ms_mean", 1))
    pooled_metrics = ((CTE, 1000), (RAW, 1), (NORM, 1), (TV, 1), ("solver_ms_mean", 1))

    def means(data, metrics):
        return [fixed(data[key], 4, scale) for key, scale in metrics]

    def paired_cells(data, scale=1):
        delta, lo, hi = (f"{data[key] * scale:+.4f}" for key in
                         ("mean_diff", "bootstrap_ci95_low", "bootstrap_ci95_high"))
        wtl = "/".join(str(data[key]) for key in ("wins", "ties", "losses"))
        return [str(data["n"]), delta, f"[{lo}, {hi}]", f"{data['wilcoxon_p']:.4g}", wtl]

    panels = [
        [[dash, "GP+DOB", dash, *means(calibration["checkpoint_baseline"]["metrics"], checkpoint_metrics)]],
        [[dash, "GP+DOB", *means(baseline, pooled_metrics), dash]],
        [], [], [], [], [],
    ]
    seeds = [str(s) for s in calibration["metadata"]["training_seeds"]]
    for seed_id in seeds:
        candidates = calibration["checkpoint_validation"][seed_id]
        selected = calibration["selected_checkpoints"][seed_id]
        for checkpoint in ("s4_dr", "best"):
            panels[0].append([seed_id, checkpoint.replace("_", r"\_"),
                              "Yes" if checkpoint == selected else "No",
                              *means(candidates[checkpoint]["Pooled"]["metrics"], checkpoint_metrics)])
    for sweep_name, sweep in calibration["sweeps"].items():
        weight = sweep_name.split("=")[1]
        no_gate = sweep_name.startswith("no_gate ")
        for seed_id in [*seeds, "Ensemble"]:
            ensemble = seed_id == "Ensemble"
            cases = sweep["v8_ensemble"] if ensemble else sweep["seeds"][seed_id]
            pooled = cases["Pooled"]
            prefix = [weight + (" (no gate)" if no_gate else ""), seed_id]
            checks = {} if no_gate else (
                ranking[weight]["ensemble_checks"] if ensemble else ranking[weight]["seed_checks"][seed_id]
            )
            panel_score = calibration_gain(baseline, pooled["metrics"])
            panels[1].append([*prefix, *means(pooled["metrics"], pooled_metrics),
                              f"{sum(checks.values())}/{len(checks)}" if checks else dash])
            panels[2].append([*prefix, *(f"{cases[scope]['paired'][CTE]['mean_diff'] * 1000:+.4f}"
                                         for scope in cte_scopes), fixed(panel_score, 4, 100)])
            for panel, key in zip(panels[3:6], (RAW, NORM, TV), strict=True):
                panel.append([*prefix, *paired_cells(pooled["paired"][key])])
    direct = calibration["no_gate_vs_smooth_ensemble"]["Pooled"]["paired"]
    for label, key, scale in zip(("CTE", "raw effort", "normalized effort", "TV/step"),
                                  (CTE, RAW, NORM, TV), (1000, 1, 1, 1), strict=True):
        panels[6].append([label, *paired_cells(direct[key], scale)])

    blocks = tabular_rows(read_tex(table))
    audit.expect("Calibration table panels", len(blocks), len(panels), table)
    for letter, block, expected in zip("ABCDEFG", blocks, panels):
        actual = [row.removesuffix(r"\\").strip().split(" & ") for row in block if " & " in row][1:]
        audit.expect(f"Calibration panel {letter} row count", len(actual), len(expected), table)
        for index, (actual_row, expected_row) in enumerate(zip(actual, expected), 1):
            audit.expect(f"Calibration panel {letter} row {index}", actual_row, expected_row, table)


def audit_results(audit: Audit, source: dict, results: Path, frontmatter: Path, conclusion: Path) -> None:
    body = read_tex(results)
    abstract = environment(read_tex(frontmatter), "abstract")
    final = read_tex(conclusion)

    def claim(name, pattern, expected):
        audit.numbers(name, results, body, pattern, expected)

    suite = source["suite_ab"]
    pareto = source["pareto"]
    contract = source["contract"]
    r0, r4, r5 = "R0_clean", "R4_combined_nominal", "R5_combined_harsh"
    sweep = {row["reference_lead_s"]: row for row in pareto["rows"] if row["regime"] == r0}
    leads = pareto["metadata"]["reference_leads_s"]
    claim("Phase B sweep leads", r"varies the lead over (.*?) s\.", [fixed(lead, 2) for lead in leads])
    claim("Phase B clean sweep endpoints", r"At R0 the (.*?) This range", [
        value for lead in (min(sweep), max(sweep)) for value in (
            fixed(lead, 2), fixed(sweep[lead]["along_track_progress_m"], 2),
            fixed(sweep[lead][CTE], 3, 1000), fixed(sweep[lead][RAW], 3),
        )
    ])
    variants = suite["phase_b_pareto"]["variants"]
    e2, v2 = variants["E2_current"], variants["E2_v2"]
    for scope, pattern in (
        (r0, r"At the frozen lead, R0 progress increases from (.*?) In R4,"),
        (r4, r"In R4, progress increases from (.*?) E0 base"),
    ):
        claim(f"Phase B {scope} E2 to E2_v2", pattern, [
            fixed(series[scope][key], precision, scale)
            for key, precision, scale in (("along_track_progress_m", 2, 1), (CTE, 3, 1000), (RAW, 3, 1), (NORM, 3, 1))
            for series in (e2, v2)
        ])
    from report_phase_b_gate2 import HELDOUT_MAX_SURGE_ERROR

    claim("Phase B clean surge and retained lead", r"The frozen R0 mean error was (.*?) sweep characterizes", [
        fixed(v2[r0]["signed_surge_error_mps"], 4), fixed(HELDOUT_MAX_SURGE_ERROR, 3),
        fixed(contract["reference_lead_s"], 2),
    ])

    means = suite["suite_a"]
    pooled = suite["paired"]["Pooled"]
    smooth = pooled[SMOOTH][BASELINE]
    ensemble = pooled[ENSEMBLE][BASELINE]
    n = smooth[CTE]["N"]
    claim("Suite A rollout and feasibility totals", r"Suite A completed (.*?) NMPC rollouts were feasible", [
        suite["metadata"]["task_counts"]["a"], suite["solver_verification"]["nmpc_runs"],
    ])
    audit.expect("Offline feasibility and failed ticks", [
        suite["solver_verification"]["all_nmpc_feasible"], suite["solver_verification"]["solver_failure_ticks"],
    ], [True, 0])
    claim("Suite A observer comparison", r"In R2, GP-NMPC and DOB-NMPC recorded (.*?)\n\n", [
        *(fixed(means["R2_wrench_strong"][arm][CTE], 3, 1000) for arm in ("gp_z2_only", "dob_nmpc", BASELINE)),
        *(fixed(means[r0][arm][CTE], 3, 1000) for arm in ("gp_z2_only", BASELINE)),
        fixed(means["Pooled"][BASELINE][CTE], 3, 1000),
    ])
    claim("Suite A locked paired case count", r"On the (\d+) matched cases, the locked smooth arm", [n])
    claim("Suite A smooth paired effects against GP+DOB", r"CTE difference from GP\+DOB-NMPC was (.*?) The win/tie/loss", [
        *pairs(smooth[CTE], 1000)[:1], 95, *pairs(smooth[CTE], 1000)[1:],
        *(number for key in (RAW, NORM, TV) for number in pairs(smooth[key], 1)),
    ])
    claim("Suite A smooth wins, ties and losses", r"The win/tie/loss counts were (.*?) R5 illustrates", [
        smooth[k][stat] for k in (CTE, RAW) for stat in ("wins", "ties", "losses")
    ])
    paired_r5 = suite["paired"][r5][SMOOTH][BASELINE]
    claim("Suite A R5 paired effects", r"Its CTE effect was (.*?) The pooled reductions", [
        *pairs(paired_r5[CTE], 1000), *pairs(paired_r5[NORM], 1),
    ])
    spread = suite["five_seed_mean_std"]["Pooled"]
    claim("Suite A ensemble pooled mean and sample SD", r"pooled means and sample standard deviations were (.*?) The matched", [
        fixed(spread[key][stat], 3, scale) for key, _, scale in METRICS for stat in ("mean", "sample_std")
    ])
    claim("Suite A ensemble paired effects", r"matched case-average differences against GP\+DOB-NMPC were (.*?) Figure", [
        value for key, _, scale in METRICS for value in pairs(ensemble[key], scale, p=False)
    ])
    audit.numbers("Abstract matched Suite A effects", frontmatter, abstract,
                  r"Across (.*?) relative to the combined Gaussian process", [
                      n, *(fixed(-smooth[key]["mean_diff"], 4, scale) for key, scale in ((CTE, 1000), (RAW, 1), (TV, 1))),
                  ])
    audit.numbers("Conclusion paired case count and locked policy", conclusion, final,
                  r"locked on calibration at seed (.*?) paired held-out cases",
                  [source["calibration"]["primary"]["seed"], source["calibration"]["primary"]["lambda_pi"], n])

    mismatch = {profile: data["Pooled"] for profile, data in suite["mismatch_common_regimes"].items()}

    def delta(profile, key, scale=1, direction=1):
        arms = mismatch[profile]
        return fixed(direction * (arms[SMOOTH][key] - arms[BASELINE][key]), 3, scale)

    nominal, negative, single, combined = "nominal", "negative_combination", "single_plant", "heldout_combination"
    claim("Suite B cases per arm", r"There are (.*?) On the nominal plant", [
        mismatch[nominal][BASELINE]["episodes"], mismatch[single][BASELINE]["episodes"],
    ])
    for profile, pattern, effects in (
        (nominal, r"On the nominal plant, DOB-NMPC reached (.*?) On the negative-combination plant",
         [delta(nominal, CTE, 1000), delta(nominal, RAW, direction=-1),
          delta(nominal, TV, direction=-1), delta(nominal, NORM)]),
        (negative, r"On the negative-combination plant, DOB-NMPC reached (.*?) Deltas are",
         [delta(negative, CTE, 1000), delta(negative, NORM), delta(negative, RAW, direction=-1),
          delta(negative, TV, direction=-1)]),
    ):
        claim(f"Suite B {profile} DOB comparison and smooth effects", pattern, [
            *(fixed(mismatch[profile][arm][CTE], 3, 1000) for arm in ("dob_nmpc", BASELINE)), *effects,
        ])
    for profile, pattern, wording in (
        (nominal, r"(raised) CTE by .*? while (lowering) raw effort .*? Normalized effort (increased)",
         ["raised", "lowering", "increased"]),
        (negative, r"(increased) CTE by .*? while raw effort (decreased)",
         ["increased", "decreased"]),
    ):
        matches = [list(match) for match in re.findall(pattern, body)]
        audit.expect(f"Suite B {profile} direction in prose", matches, [wording], results)
    claim("Suite B single-plant effects", r"On the single-plant subset the smooth prior changed CTE by (.*?) On the held-out",
          [delta(single, key, scale) for key, _, scale in METRICS])
    claim("Suite B held-out combined means and effects", r"Its CTE was (.*?) The improvement on that combined", [
        fixed(mismatch[combined][SMOOTH][CTE], 3, 1000), fixed(mismatch[combined][SMOOTH][TV], 3),
        *(delta(combined, key, scale) for key, scale in ((CTE, 1000), (TV, 1), (RAW, 1), (NORM, 1))),
        fixed(mismatch[combined]["tuned_los_pid"][RAW], 3), fixed(mismatch[combined]["gp_z2_only"][NORM], 3),
    ])
    audit_case_study(audit, source["case_study"], results, body, frontmatter, abstract)
    audit_ros2(audit, source["ros2"], contract, results, body, frontmatter, abstract)


def audit_case_study(audit, case_study, results, body, frontmatter, abstract):
    cases = case_study["cases"]
    metadata = case_study["metadata"]
    crossing = cases["figure8"]
    global_run, local = crossing["global"], crossing["monotonic"]
    survey = cases["survey_line"]["global"]
    audit.numbers("Suite E ordered gate geometry", results, body, r"Completion uses ordered gates at (.*?) acceptance radius",
                  [fixed(metadata["ordered_gate_spacing_m"], 1), fixed(metadata["ordered_gate_radius_m"], 2)])
    audit.numbers("Suite E global jump count and largest index change", results, body,
                  r"under global search made (.*?) With the monotonic window",
                  [global_run["jump_count"], global_run["max_abs_delta_idx"]])
    for label, pattern, expected in (
        ("Global backward resets", r"index jumps and (\w+) backward resets", [global_run["backward_resets"]]),
        ("Windowed jumps and resets", r"jumps and backward resets were both (\w+)", [local["jump_count"], local["backward_resets"]]),
        ("Windowed largest index change", r"largest absolute index change was (\w+)", [local["max_abs_delta_idx"]]),
    ):
        matches = [NUMBER_WORDS.get(word, word) for word in re.findall(pattern, body)]
        if label == "Windowed jumps and resets":
            matches = matches * 2
        audit.expect(f"Suite E {label}", matches, expected, results)
    audit.numbers("Suite E crossing completion, CTE, peak CTE, effort and ticks", results, body,
                  r"Ordered completion increased from (.*?) ticks without a failed solve", [
                      *(fixed(run["path_completion_pct"], places) for run, places in ((global_run, 1), (local, 0))),
                      *(fixed(run[k], places, scale) for k, places, scale in
                        ((CTE, 1, 1000), ("cross_track_max_m", 1, 1000), (RAW, 2, 1))
                        for run in (global_run, local)),
                      global_run["ticks_executed"],
                  ])
    audit.numbers("Suite E survey completion, ticks and metrics", results, body,
                  r"On the survey line, both modes reached (.*?) The same window", [
                      fixed(survey["path_completion_pct"], 0), survey["ticks_executed"],
                      fixed(survey[CTE], 1, 1000), fixed(survey["cross_track_max_m"], 1, 1000), fixed(survey[RAW], 2),
                  ])
    audit.capture("Suite E survey zero events in prose", results, body,
                  r"(zero jumps, zero resets and zero failed solves)", "zero jumps, zero resets and zero failed solves")
    audit.expect("Suite E survey and crossing zero events", [
        *(run[key] for run in cases["survey_line"].values() for key in ("jump_count", "backward_resets", "solver_failures")),
        global_run["solver_failures"], local["solver_failures"],
    ], [0] * 8)
    audit.expect("Suite E survey parity", cases["survey_line"]["monotonic"], survey)
    audit.expect("Suite E all planned crossing ticks", [global_run["ticks_executed"], local["ticks_executed"]],
                 [global_run["ticks"], local["ticks"]])
    audit.numbers("Abstract crossing jumps and completion", frontmatter, abstract,
                  r"local reference search eliminated (.*?) with higher peak", [
                      global_run["jump_count"] - local["jump_count"],
                      fixed(global_run["path_completion_pct"], 1), fixed(local["path_completion_pct"], 0),
                  ])


def audit_ros2(audit, ros, contract, results, body, frontmatter, abstract):
    total, arms = ros["total"], ros["arms"]
    planned = total["planned"]
    audit.expect("ROS 2 distribution", ros["configuration"]["ros_distro"], "jazzy")
    for label, row in [("Pooled", total), *arms.items()]:
        audit.expect(f"Suite D {label} passes", [
            row[key] for key in ("runner_passed", "checker_passed", "clone_passed", "all_passed", "closed_loop_success")
        ] + list(row["clone_gates"].values()), [row["planned"]] * 8)
        audit.expect(f"Suite D {label} misses", [row[key] for key in MISS_KEYS], [0] * len(MISS_KEYS))

    def claim(name, pattern, expected):
        audit.numbers(name, results, body, pattern, expected)

    claim("Suite D audited episodes", r"All (\d+) live episodes passed the runner", [planned])
    claim("Suite D per-arm runs", r"Each arm completed (\d+) runs", [arms[SMOOTH]["planned"]])
    claim("Suite D clone maxima", r"reference gate maximum was (.*?) N maximum absolute first-command difference", [
        f"{total['clone_reference_max_abs_diff']:.3g}", f"{total['clone_residual_max_abs_diff']:.3g}",
        fixed(total["clone_solve_max_abs_diff_n"], 0),
    ])
    decision_counts = [run["decisions_total"] for run in ros["runs"]]
    active_counts = [run["active_geometric_tracking"]["samples"] for run in ros["runs"]]
    claim("Suite D decision and active-tracking sample ranges", r"Those ranges were (.*?), respectively", [
        min(decision_counts), max(decision_counts), min(active_counts), max(active_counts),
    ])
    native, e2e = total["solver_backend_ms"], total["freeze_to_publish_e2e_ms"]
    claim("Suite D pooled sample count and latencies", r"Across ([\d,]+ candidates,.*?) The \\\(", [
        native["count"], *(fixed(series[key], 3) for series in (native, e2e) for key in ("mean", "p99", "max")),
    ])
    claim("Suite D deadline thresholds", r"The (\\\([\d.]+\\\) and \\\([\d.]+\\\)) ms latency-miss counts", [
        contract["deadline_ns"] // 1_000_000, contract["T_ns"] // 1_000_000,
    ])
    audit.capture("Suite D all four miss categories in prose", results, body,
                  r"(latency-miss counts, regulator deadline rejections and worker original-deadline misses were all zero)",
                  "latency-miss counts, regulator deadline rejections and worker original-deadline misses were all zero")
    gated, ungated = (arms[arm]["ppo_telemetry"] for arm in (SMOOTH, NO_GATE))
    claim("Suite D smooth-gate telemetry", r"The smooth arm used proposals on (.*?) in proposal telemetry", [
        gated["ppo_used_jobs"], gated["submitted_jobs"], gated["smooth_gate_attenuated_jobs"],
        fixed(gated["lambda_pi"]["mean"], 5),
    ])
    claim("Suite D no-gate telemetry", r"The no-gate arm used proposals on (.*?) when a proposal was used", [
        ungated["ppo_used_jobs"], ungated["submitted_jobs"], fixed(ungated["lambda_pi"]["mean"], 2),
    ])
    smooth, no_gate = (ros["paired"][ROS_COMPARISONS[arm]] for arm in (BASELINE, NO_GATE))
    claim("Suite D paired against GP+DOB", r"Against GP\+DOB-NMPC, the smooth arm changed CTE by (.*?) respectively", [
        *pairs(smooth[CTE], 1000),
        *(fixed(-smooth[key]["mean_diff"], 4) for key in (RAW, NORM, TV)),
    ])
    audit.expect("Suite D baseline CTE includes zero and effort intervals below zero", [
        smooth[CTE]["bootstrap_ci95_low"] <= 0 <= smooth[CTE]["bootstrap_ci95_high"],
        *(smooth[key]["bootstrap_ci95_high"] < 0 for key in (RAW, NORM, TV)),
    ], [True] * 4)
    claim("Suite D paired against no-gate", r"Against no-gate PPO, the smooth arm changed CTE by (.*?) The live comparisons",
          [*pairs(no_gate[CTE], 1000), *pairs(no_gate[RAW], 1)])
    claim("Suite D paired case count", r"live comparisons concern (\d+) matched cases", [smooth[CTE]["N"]])
    audit.numbers("Abstract Suite D episodes and timing", frontmatter, abstract,
                  r"All (.*?) with zero observed deadline misses",
                  [planned, 2, fixed(native["mean"], 3), fixed(e2e["p99"], 3)])


def environment(body: str, name: str) -> str:
    return body.split(rf"\begin{{{name}}}", 1)[1].split(rf"\end{{{name}}}", 1)[0]


def prose_words(body: str, *, count_numeric_math: bool = False) -> int:
    """Count headings/captions, ignore TeX commands, citations, refs, tables and body math."""
    body = re.sub(r"\\begin\{(equation\*?|align\*?|gather\*?|tabular|table\*?)\}.*?\\end\{\1\}",
                  " ", body, flags=re.S)
    body = re.sub(r"\\\[.*?\\\]", " ", body, flags=re.S)

    def inline(match):
        math = match[1] if match[1] is not None else match[2]
        if count_numeric_math and (number := NUMBERS.match(math)):
            return f" {number[0]} "
        return " "

    body = re.sub(r"\\\((.*?)\\\)|\$(.*?)\$", inline, body, flags=re.S)
    body = re.sub(r"\\(?:label|ref|eqref|autoref|pageref|cite\w*|includegraphics|input|bibliographystyle|"
                  r"bibliography)(?:\[[^\]]*\])*\{[^{}]*\}", " ", body)
    body = re.sub(r"\\(?:linespread|ifnum\\jtype=)\{?\d+\}?", "", body)
    body = re.sub(r"\\(?:begin|end)\{[^}]+\}(?:\[[^\]]*\])?", " ", body)
    body = re.sub(r"\\[A-Za-z@]+\*?|\\[,!;: ]", " ", body)
    return len(WORDS.findall(body))


def audit_editorial(audit: Audit, manuscript: Path, sections: dict[Path, str], bibliography: Path, receipt: Path) -> dict:
    front = sections[manuscript / "sections/00_frontmatter.tex"]
    highlights = [" ".join(item.split()) for item in re.split(r"\\item\b", environment(front, "highlights"))[1:]]
    lengths = [len(item) for item in highlights]
    words = prose_words(environment(front, "abstract"), count_numeric_math=True)
    total = words + sum(prose_words(body) for path, body in sections.items() if path.name != "00_frontmatter.tex")
    audit.expect("Five highlights", len(lengths), 5)
    audit.expect("Highlights over 85 characters", [length for length in lengths if length > 85], [])
    audit.expect("Abstract within 250 words", 0 < words <= 250, True)
    audit.expect("Manuscript prose within 8,000–10,000 words", 8000 <= total <= 10000, True)

    bib = load_json(receipt)
    keys = re.findall(r"(?m)^@\w+\s*\{\s*([^,\s]+)\s*,", read_tex(bibliography))
    verified = sorted(entry["key"] for entry in bib["entries"] if entry["status"] == "verified")
    cited = {key.strip() for content in sections.values()
             for citation in re.findall(r"\\cite\w*\*?(?:\[[^\]]*\])*\{([^}]+)\}", content)
             for key in citation.split(",")}
    audit.expect("Bibliography unique entry count", len(set(keys)), 42, bibliography)
    audit.expect("Bibliography key duplicates", duplicate_labels(keys), [], bibliography)
    audit.expect("Bibliography verified entries", verified, sorted(keys), receipt)
    audit.expect("Bibliography receipt SHA-256", sha256(bibliography), bib["bibliography_sha256"], receipt)
    audit.expect("Uncited bibliography keys", sorted(set(keys) - cited), [])
    audit.expect("Undefined citation keys", sorted(cited - set(keys)), [])
    return {"highlights": [{"text": item, "characters": len(item)} for item in highlights],
            "abstract_words": words, "manuscript_prose_words": total, "verified_cited_keys": len(verified)}


def duplicate_labels(labels) -> list[str]:
    return sorted(label for label, count in Counter(labels).items() if count > 1)


def table_coverage(body: str, labels: list[str]) -> set[str]:
    referenced = set(re.findall(REF, body))
    for first, last in re.findall(REF + r"\s*--+\s*" + REF, body):
        if first in labels and last in labels:
            referenced.update(labels[labels.index(first):labels.index(last) + 1])
    return referenced


def audit_references(audit: Audit, manuscript: Path, sections: dict[Path, str], tables: Path) -> None:
    sections_text = "\n".join(sections.values())
    table_includes = re.findall(r"\\input\{\.\./tables/([^{}]+)\}", sections_text)
    audit.expect("Six generated main tables included once",
                 sorted(f"{name}.tex" for name in table_includes), sorted(path.name for path in tables.glob("*.tex")))
    tables_text = "\n".join(read_tex(tables / f"{name}.tex") for name in table_includes)
    main = sections_text + "\n" + tables_text
    main_labels = re.findall(r"\\label\{([^}]+)\}", main)
    audit.expect("Main duplicate labels", duplicate_labels(main_labels), [])
    audit.expect("Main undefined references", sorted(set(re.findall(REF, main)) - set(main_labels)), [])
    table_labels = [label for label in main_labels if label.startswith("tab:")]
    audit.expect("Number of main table labels", len(table_labels), 6)
    audit.expect("Main tables without textual references", sorted(set(table_labels) - set(re.findall(REF, sections_text))), [])
    figures = re.findall(r"\\begin\{figure\*?\}.*?\\end\{figure\*?\}", sections_text, re.S)
    figure_pairs = [(re.findall(r"\\includegraphics(?:\[[^\]]*\])?\{([^{}]+)\}", fig),
                     re.findall(r"\\label\{([^{}]+)\}", fig)) for fig in figures if r"\includegraphics" in fig or r"\label{fig:" in fig]
    audit.expect("Numbered artwork matches figure labels", figure_pairs,
                 [([f"{stem}.pdf"], [label]) for stem, label in FIGURES.items() if label])
    audit.expect("Numbered figures without textual references", [
        label for label in FIGURES.values() if label and label not in set(re.findall(REF, sections_text))
    ], [])
    ga = environment(sections[manuscript / "sections/00_frontmatter.tex"], "graphicalabstract")
    audit.capture("Graphical abstract inclusion", manuscript / "sections/00_frontmatter.tex", ga,
                  r"\\includegraphics(?:\[[^\]]*\])?\{([^{}]+)\}", "graphical_abstract.pdf")

    supplemental = read_tex(manuscript / "supplementary.tex")
    archive_inputs = re.findall(r"(?m)^\\inputarchivetables\{([^{}]+)\}", supplemental)
    audit.expect("Supplement archive table files included once", sorted(f"{name}.tex" for name in archive_inputs),
                 sorted(path.name for path in (GATE3_DIR / "paper_tables").glob("*.tex")))
    supplements = [read_tex(manuscript / "supplementary_calibration.tex"),
                   *(read_tex(GATE3_DIR / "paper_tables" / f"{name}.tex") for name in archive_inputs)]
    audit.expect("Calibration table included once", re.findall(r"\\input\{supplementary_calibration\}", supplemental),
                 [r"\input{supplementary_calibration}"])
    supp_labels = re.findall(r"\\label\{([^}]+)\}", supplemental + "\n".join(supplements))
    supp_refs = set(re.findall(REF, supplemental + "\n".join(supplements)))
    audit.expect("Supplement duplicate labels", duplicate_labels(supp_labels), [])
    audit.expect("Supplement undefined references", sorted(supp_refs - set(supp_labels)), [])
    supp_tables = [label for label in supp_labels if label.startswith("tab:")]
    audit.expect("Supplement table labels", len(supp_tables), 29)
    audit.expect("Supplement tables outside reference ranges",
                 sorted(set(supp_tables) - table_coverage(supplemental, supp_tables)), [])


def pdf_pages(path: Path) -> int:
    output = subprocess.run(["pdfinfo", str(path)], check=True, capture_output=True, text=True, timeout=30).stdout
    matches = re.findall(r"(?m)^Pages:\s+([1-9]\d*)$", output)
    if len(matches) != 1:
        raise ValueError(f"No valid page count for {path}")
    return int(matches[0])


def audit_compile(audit: Audit, log: Path, pages: int) -> dict:
    report = log.read_text(encoding="utf-8")
    header, output = report.split("--- Tectonic output ---", 1)
    # Inspect the recorded final TeX and BibTeX logs as well as the process output.
    counters = {}
    for label in ("Exit code", "LaTeX/BibTeX errors", "Undefined citations/references", "Missing figures", "Duplicate labels"):
        values = re.findall(rf"(?m)^{label}: (\d+)$", header)
        counters[label] = int(values[0]) if len(values) == 1 else None
        audit.expect(f"Compile report {label}", counters[label], 0, log)
    audit.capture("Compile report PDF page count", log, header, r"(?m)^PDF pages: (\d+)$", str(pages))
    audit.expect("Raw TeX log attached", "--- TeX log ---" in output, True, log)
    issues = {
        "errors": r"(?im)^(?:!|error:|.*(?:LaTeX Error|Emergency stop|Fatal error)).*$",
        "unresolved_references": r"(?im)^.*(?:undefined (?:references?|citations?)|(?:Reference|Citation).*undefined|\?\?).*$",
        "duplicate_labels": r"(?im)^.*(?:multiply.defined|duplicate label).*$",
        "missing_figures": r"(?im)^.*(?:file .*? (?:not found|does not exist)|(?:missing|unable to (?:load|read)) (?:figure|image|graphic)).*$",
    }
    for category, pattern in issues.items():
        matches = re.findall(pattern, output)
        counters[category] = len(matches)
        audit.expect(f"Raw compile {category}", matches, [], log)
    widths = [float(width) for width in re.findall(r"Overfull \\hbox \(([\d.]+)pt too wide", output)]
    maximum = max(widths, default=0)
    announced = re.findall(r"Overfull hboxes >10 pt: (\d+) \(maximum: ([\d.]+) pt\)", header)
    audit.expect("Compile summary agrees with raw maximum", [(int(bad), float(width)) for bad, width in announced],
                 [(sum(width > 10 for width in widths), maximum)], log)
    audit.expect("Overfull hbox maximum within 10 pt", maximum <= 10.0, True, log)
    return {"path": str(log), "sha256": sha256(log), "max_overfull_hbox_pt": maximum, **counters}


def audit_pdf(audit: Audit, path: Path, log: Path, pages: int) -> dict:
    report = audit_compile(audit, log, pages)
    output = subprocess.run(["pdftotext", "-layout", str(path), "-"], check=True, capture_output=True,
                            text=True, timeout=45).stdout
    audit.expect("Unresolved question-mark references in compiled PDF", output.count("??"), 0, path)
    captions = Counter(re.findall(r"\b(Table|Figure)\s+(S?[1-9]\d*):", output))
    if path.stem == "supplementary":
        expected = {("Table", f"S{i}"): 7 if i == 1 else 1 for i in range(1, 30)}
    else:
        expected = {("Figure", str(i)): 1 for i in range(1, 9)}
        expected.update({("Table", str(i)): (2 if i in (2, 3, 6) else 1) for i in range(1, 7)})
    audit.expect("Compiled caption numbering and continuation panels",
                 {f"{kind} {num}": count for (kind, num), count in captions.items()},
                 {f"{kind} {num}": count for (kind, num), count in expected.items()}, path)
    return report


def inventory(audit: Audit, paper: Path) -> list[dict]:
    from PIL import Image

    figures = paper / "figures"
    expected = {f"{name}.{ext}" for name in FIGURES for ext in ("pdf", "png")}
    audit.expect("All nine artwork pairs", sorted(path.name for path in figures.iterdir()), sorted(expected), figures)
    roles = {
        "main": "Review manuscript", "main_twocol_preview": "Advisor layout preview",
        "supplementary": "Supplementary material",
    }
    paths = [*(paper / "manuscript" / f"{name}.pdf" for name in PDF_LOGS),
             *sorted(figures.iterdir()), *sorted((paper / "tables").glob("*")),
             paper / "manuscript/references.bib"]
    items = []
    for path in paths:
        if path.parent == paper / "manuscript" and path.suffix == ".pdf":
            role = roles[path.stem]
        elif path.parent == figures:
            role = ("Graphical abstract" if path.stem == "graphical_abstract" else "Figure artwork")
        else:
            role = "Editable table source" if path.suffix == ".tex" else "Bibliography source"
        pages = pdf_pages(path) if path.suffix == ".pdf" else None
        if path.parent == figures:
            if path.suffix == ".pdf":
                audit.expect("Artwork PDF pages", pages, 1, path)
            elif path.suffix == ".png":
                with Image.open(path) as image:
                    audit.expect("Artwork PNG format", image.format, "PNG", path)
                    image.verify()
        items.append({"path": str(path), "role": role, "pages": pages, "sha256": sha256(path)})
    return items


def audit_submission(paper: Path = PAPER_DIR) -> dict:
    audit = Audit()
    manuscript = paper / "manuscript"
    supplemental = manuscript / "supplementary.tex"
    sections = {path: read_tex(path) for path in sorted((manuscript / "sections").glob("*.tex"))}
    audit.expect("Manuscript section source count", len(sections), 8)
    editorial = {}
    files = []
    compiles = {}
    try:
        editorial = audit_editorial(audit, manuscript, sections, manuscript / "references.bib",
                                    paper / "audit/bibliography_audit.json")
    except (OSError, ValueError, KeyError, IndexError) as error:
        audit.expect("Editorial inputs", str(error), "readable and complete")
    audit.run("Figure and table references", audit_references, manuscript, sections, paper / "tables")
    try:
        files = inventory(audit, paper)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        audit.expect("Submission inventory", str(error), "readable and complete")
    for name, log in PDF_LOGS.items():
        pdf = manuscript / f"{name}.pdf"
        log_path = paper / "audit" / f"wp_p4_{log}_compile.log"
        try:
            compiles[name] = audit_pdf(audit, pdf, log_path, pdf_pages(pdf))
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            audit.expect(f"{name} PDF and compile log", str(error), "readable and complete")
    sources = {}
    try:
        sources = {key: {"path": str(path), "sha256": sha256(path)}
                   for key, path in {"contract": CONTRACT_PATH, **SOURCE_PATHS}.items()}
        source = load_frozen_sources()
    except (OSError, ValueError, KeyError, TypeError) as error:
        audit.expect("Frozen sources", str(error), "readable and consistent")
    else:
        audit.run("Contract and policy bindings", audit_bindings, source, supplemental)
        audit.run("Calibration parity", audit_calibration, source, manuscript / "sections/04_experimental_protocol.tex",
                  supplemental, manuscript / "supplementary_calibration.tex")
        audit.run("Results parity", audit_results, source, manuscript / "sections/05_results.tex",
                  manuscript / "sections/00_frontmatter.tex", manuscript / "sections/07_conclusion.tex")
        expected_tables = render_tables(source)
        audit.expect("Generated main table inventory", sorted(path.name for path in (paper / "tables").glob("*")),
                     sorted(expected_tables))
        for name, table in expected_tables.items():
            audit.run(name, audit_main_table, paper / "tables" / name, table)
    counts = Counter(check["status"] for check in audit.checks)
    return {"status": "FAIL" if counts["FAIL"] else "PASS",
            "checks_passed": counts["PASS"], "checks_failed": counts["FAIL"], "editorial": editorial,
            "frozen_sources": sources, "inventory": files, "compilation": compiles, "checks": audit.checks}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--paper-dir", type=Path, default=PAPER_DIR, help="paper directory to audit")
    args = parser.parse_args()
    paper = args.paper_dir.resolve()
    audit_path = paper / "audit/wp_p5_submission_audit.json"
    report = audit_submission(paper)
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    audit_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{report['status']}: {report['checks_passed']} passed, {report['checks_failed']} failed — {audit_path}")
    for check in report["checks"]:
        if check["status"] == "FAIL":
            print(f"{check['check']}: observed {check['actual']!r}; expected {check['expected']!r}")
    return int(report["status"] != "PASS")


if __name__ == "__main__":
    raise SystemExit(main())
