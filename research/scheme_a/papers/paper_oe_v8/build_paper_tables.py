"""Generate the Ocean Engineering main tables from the fixed WP-P1 inputs."""

from __future__ import annotations

import math
from pathlib import Path

from .style import BASELINE, ENSEMBLE, NO_GATE, PAPER_DIR, SERIES_STYLES, SMOOTH, load_frozen_sources

CORE_ARMS = ("tuned_los_pid", "nominal_nmpc", "dob_nmpc", "gp_z2_only", BASELINE, NO_GATE, SMOOTH)
COMPARATORS = (BASELINE, "dob_nmpc", "gp_z2_only", "nominal_nmpc", "tuned_los_pid", NO_GATE)
METRICS = (
    ("cross_track_rmse_m", "CTE (mm)", 1000),
    ("energy_per_meter", "E/m", 1),
    ("energy_per_meter_speed_norm", "E/m norm", 1),
    ("tv_per_step", "TV/step (N)", 1),
)
ROS_COMPARISONS = {
    BASELINE: "PPO v8 (smooth MPC gate) vs GP + DOB-NMPC",
    NO_GATE: "PPO v8 (smooth MPC gate) vs PPO v8 (no MPC gate)",
}
EFFORT_NOTE = r"E/m and E/m norm are thrust-effort proxies in \(\mathrm{N^2\,s\,m^{-1}}\)."


def _number(value, digits=None, scale=1) -> str:
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"Expected a finite source number, got {value!r}")
    scaled = value * scale
    return f"{scaled:.{digits}f}" if digits is not None else str(scaled)


def _scientific(value) -> str:
    mantissa, separator, exponent = f"{float(_number(value)):.3g}".partition("e")
    return rf"\({mantissa}\times 10^{{{int(exponent)}}}\)" if separator else mantissa


def _row(cells) -> str:
    return " & ".join(cells) + r" \\"


def _group(title: str, columns: int) -> str:
    return rf"\addlinespace[2pt]\multicolumn{{{columns}}}{{@{{}}l}}{{\textit{{{title}}}}} \\"


def _tabular(columns: str, headers, rows) -> str:
    return "\n".join([
        rf"\begin{{tabular}}{{@{{}}{columns}@{{}}}}",
        r"\toprule", _row(headers), r"\midrule", *rows, r"\bottomrule", r"\end{tabular}",
    ])


def _float(label: str, caption: str, *blocks: str, continued=False) -> str:
    # Reuse the number across float panels to keep the manuscript reference stable.
    lines = [
        r"\begin{table*}[tp]", r"\centering",
        r"\linespread{1}\fontsize{8}{10}\selectfont", r"\setlength{\tabcolsep}{4pt}",
    ]
    if continued:
        lines.append(r"\addtocounter{table}{-1}")
    lines.append(rf"\caption{{{caption}}}")
    if not continued:
        lines.append(rf"\label{{tab:{label}}}")
    return "\n".join([*lines, *blocks, r"\end{table*}", ""])


def _series(key: str, source: dict) -> str:
    name = SERIES_STYLES[key].name
    if key in (SMOOTH, NO_GATE):
        seed = source["calibration"]["primary"]["seed"]
        return f"s{seed} ({'smooth-gate' if key == SMOOTH else 'no-gate'})"
    if key == ENSEMBLE:
        count = len(source["suite_ab"]["metadata"]["training_seeds"])
        return "Five-seed ensemble" if count == 5 else f"{count}-seed ensemble"
    return name


def _parameter_table(source: dict) -> str:
    contract = source["contract"]
    hydro = contract["hydro"]
    primary = source["calibration"]["primary"]
    gate = source["smooth_gate"]
    eso = source["wf_eso"]

    def values(data, keys) -> list[str]:
        return [_number(data[k]) for k in keys]

    def sequence(entries) -> str:
        return ", ".join(entries)

    def vector(entries) -> str:
        return "[" + sequence(map(_number, entries)) + "]"

    def bounds(lo, hi) -> str:
        return "[" + sequence(values(gate, (lo, hi))) + "]"

    pairs = [
        (r"Rigid body \((m,I_z,x_g,d_T)\)", sequence(values(hydro, ("mass", "Iz", "xg", "d_thruster")))
         + r" (kg, \(\mathrm{kg\,m^2}\), m, m)"),
        (r"Added mass \((X_{\dot u},Y_{\dot v},Y_{\dot r},N_{\dot v},N_{\dot r})\)",
         sequence(values(hydro, ("Xu_dot", "Yv_dot", "Yr_dot", "Nv_dot", "Nr_dot")))),
        (r"Linear damping \((X_u,Y_v,Y_r,N_v,N_r)\)",
         sequence(values(hydro, ("Xu", "Yv", "Yr", "Nv", "Nr")))),
        (r"Quadratic damping \((X_{uu},Y_{vv},Y_{rr},N_{vv},N_{rr})\)",
         sequence(values(hydro, ("Xuu", "Yvv", "Yrr", "Nvv", "Nrr")))),
        (r"OCP state cost \((Q,Q_f\text{ scale})\)",
         f"{vector(contract['Q'])}, {_number(contract['Qf_scale'])}"),
        (r"OCP input and rate costs \((R,R_d)\)", f"{vector(contract['R'])}, {vector(contract['Rd'])}"),
        ("Drag-FF gain, reference lead",
         sequence(values(contract, ("drag_ff_gain", "reference_lead_s"))) + " s (lead)"),
        ("Horizon, tick, cruise speed",
         sequence(values(contract, ("N", "dt", "cruise_speed"))) + " (steps, s, m/s)"),
        ("Thrust bounds and slew limit",
         f"[{sequence(values(contract, ('command_min_n', 'command_max_n')))}] N, "
         f"{_number(contract['backend_rate_n_s'])} N/s"),
        ("WF-ESO force and moment poles", sequence(values(eso, ("dob_pole_force", "dob_pole_moment")))),
        (r"Gate geometry \((\kappa,e_{\rm ct},e_\psi)\)",
         sequence([bounds("kappa_lo", "kappa_hi"), bounds("cte_lo", "cte_hi"), bounds("psi_lo", "psi_hi")])
         + r" \((\mathrm{m}^{-1},\mathrm{m},\mathrm{rad})\)"),
        (r"Gate confidence \((\sigma_{\rm GP},g_{\rm min},k_{\rm near})\)",
         sequence([bounds("gp_std_lo", "gp_std_hi"), *values(gate, ("gp_min_scale", "near_stages"))])),
        (r"PPO (seed, checkpoint, \(\lambda_\pi\), prediction)",
         rf"{primary['seed']}, \texttt{{{primary['checkpoint'].replace('_', r'\_')}}}, "
         rf"{_number(primary['lambda_pi'])}, \texttt{{predict\_1tick}} "
         f"({'on' if source['calibration']['metadata']['policy_predict_1tick'] else 'off'})"),
    ]
    rows = [_row(pair) for pair in pairs]
    rows.append(_group(
        r"Wrench \((F_0,F_1,F_2,\omega_1,\omega_2,b_{r,\max},M_1,M_2,\omega_{r1},\omega_{r2})\)", 2
    ))
    for name, data in source["wrench_presets"].items():
        keys = ("F0", "F1", "F2", "w1", "w2", "b_r_abs", "M1", "M2", "wr1", "wr2")
        rows.append(_row((name, sequence(values(data, keys)))))
    rows.append(_group(r"Navigation noise SD \((x,y,\psi,u,v,r)\), SI units", 2))
    for name, (_, noise) in source["noise_presets"].items():
        rows.append(_row((name, sequence(f"{float(_number(value)):.6g}" for value in noise))))
    rows.append(_group("Disturbance and navigation-noise regimes", 2))
    regimes = [f"{key.split('_')[0]}: {w}/{n}" for key, (w, n) in source["regimes"].items()]
    rows.extend(_row((label, sequence(presets))) for label, presets in (
        ("Clean or individual stressors", regimes[:4]), ("Combined stressors", regimes[4:]),
    ))
    return _float("system_params", "Nominal planar vessel, Energy v2 controller, and test presets. "
                  r"Wrench forces are in N, yaw moments in N\,m and angular frequencies in rad/s. "
                  "Hydrodynamic derivatives use the model's signed SI convention.",
                  _tabular(r"p{.44\linewidth}p{.50\linewidth}", ("Component", "Setting"), rows))


def _metric_headers() -> tuple[str, ...]:
    return tuple(name for _, name, _ in METRICS)


def _means(row: dict, digits=3) -> list[str]:
    return [_number(row[key], digits, scale) for key, _, scale in METRICS]


def _heldout_table(source: dict) -> str:
    suite = source["suite_ab"]
    regimes = list(source["regimes"])
    panels = []
    for scopes in (regimes[:4], regimes[4:] + ["Pooled"]):
        rows = []
        for scope in scopes:
            values = suite["suite_a"][scope]
            spread = suite["five_seed_mean_std"][scope]
            n = values[BASELINE]["episodes"]
            rows.append(_group(f"{scope.split('_')[0]} ($N={n}$)", 5))
            arms = [*(values[a] for a in CORE_ARMS), {key: spread[key]["mean"] for key, _, _ in METRICS}]
            minima = {key: min(arm[key] for arm in arms) for key, _, _ in METRICS}
            for arm, arm_values in zip((*CORE_ARMS, ENSEMBLE), arms, strict=True):
                cells = []
                for key, _, scale in METRICS:
                    mean = _number(arm_values[key], 3, scale)
                    if arm_values[key] == minima[key]:
                        mean = rf"\textbf{{{mean}}}"
                    if arm == ENSEMBLE:
                        mean += rf" \(\pm\) {_number(spread[key]['sample_std'], 3, scale)}"
                    cells.append(mean)
                rows.append(_row((_series(arm, source), *cells)))
        panels.append(_tabular("lrrrr", ("Controller", *_metric_headers()), rows))
    caption = ("Held-out simulation across individual regimes and pooled cases. "
               r"Controller rows are episode means. The ensemble reports mean \(\pm\) sample SD "
               "across training-seed summaries. Bold marks each block's lowest mean. " + EFFORT_NOTE)
    return _float("heldout_7arm", caption, panels[0]) + _float(
        "heldout_7arm", "Held-out simulation (continued).", panels[1], continued=True
    )


def _paired_cells(row: dict, scale: int) -> list[str]:
    delta, lo, hi = (
        _number(row[k], 4, scale) for k in ("mean_diff", "bootstrap_ci95_low", "bootstrap_ci95_high")
    )
    wtl = "/".join(str(row[k]) for k in ("wins", "ties", "losses"))
    return [delta, f"[{lo}, {hi}]", _scientific(row["wilcoxon_p"]), wtl]


def _paired_block(by_comparator: dict, comparators, source: dict) -> str:
    rows = []
    for comparator in comparators:
        stats = by_comparator[comparator]
        for index, (key, metric, scale) in enumerate(METRICS):
            name = _series(comparator, source) if index == 0 else ""
            if index == 0 and rows:
                rows.append(r"\addlinespace[2pt]")
            rows.append(_row((name, metric, *_paired_cells(stats[key], scale))))
    return _tabular("llrrrr", ("Comparator", "Metric", r"Mean \(\Delta\)", r"95\% CI",
                              r"Wilcoxon \(p\)", "W/T/L"), rows)


def _paired_table(source: dict) -> str:
    suite = source["suite_ab"]
    pooled = suite["paired"]["Pooled"]
    n = pooled[SMOOTH][BASELINE][METRICS[0][0]]["N"]
    tie = _number(suite["metadata"]["cte_tie_tolerance_m"], scale=1000)
    title = rf"Pooled comparisons on \(N={n}\) matched cases for {_series(SMOOTH, source)}."
    notes = (r" Differences are target minus comparator. Intervals are paired bootstrap CIs. "
             rf"Wilcoxon \(p\) is two-sided and unadjusted. W/T/L counts favor lower values, "
             f"with a {tie} mm CTE tie tolerance and exact ties for other metrics. " + EFFORT_NOTE)
    return _float("paired_stats", title + notes, _paired_block(pooled[SMOOTH], COMPARATORS, source)) + _float(
        "paired_stats", f"Pooled comparisons for the {_series(ENSEMBLE, source).lower()} (continued). "
        "The target value is averaged across seeds within each matched case.",
        _paired_block(pooled[ENSEMBLE], COMPARATORS, source), continued=True,
    )


def _mismatch_table(source: dict) -> str:
    arms = [arm for arm in CORE_ARMS if arm != NO_GATE]
    mismatch = source["suite_ab"]["mismatch_common_regimes"]
    profiles = ("nominal", "negative_combination", "single_plant", "heldout_combination")
    rows = []
    for profile in profiles:
        pooled = mismatch[profile]["Pooled"]
        rows.append(_group(f"{profile.replace('_', ' ').capitalize()} ($N={pooled[BASELINE]['episodes']}$)", 5))
        rows.extend(_row((_series(arm, source), *_means(pooled[arm]))) for arm in arms)
    regimes = ", ".join(key.split("_")[0] for key in mismatch["nominal"] if key != "Pooled")
    return _float("bidirectional_mismatch",
                  f"Plant mismatch with {regimes} pooled. "
                  "Counts are cases per arm within each plant profile. " + EFFORT_NOTE,
                  _tabular("lrrrr", ("Controller", *_metric_headers()), rows))


def _pareto_table(source: dict) -> str:
    sweep = source["pareto"]
    variants = source["suite_ab"]["phase_b_pareto"]["variants"]
    rows = []
    for regime in sweep["metadata"]["regimes"]:
        rows.append(_group(regime.split("_")[0], 8))
        block = [(name.replace("_", r"\_"), values[regime]) for name, values in variants.items()]
        block += [("Sweep", row) for row in sweep["rows"] if row["regime"] == regime]
        for name, row in block:
            lead = row["reference_lead_s"]
            rows.append(_row((name, _number(lead, 2) if lead is not None else r"\textemdash",
                              _number(row["along_track_progress_m"], 2),
                              _number(row["signed_surge_error_mps"], 4), *_means(row))))
    return _float("energy_v2_pareto", "Held-out GP+DOB-NMPC with frozen Phase B contracts and the Energy v2 "
                  "lead sweep. Signed surge denotes mean speed error. Phase B applies the speed "
                  "correction to aggregate effort and surge error. " + EFFORT_NOTE,
                  _tabular("lrrrrrrr", ("Contract", "Lead (s)", "Prog. (m)", "Surge (m/s)", *_metric_headers()), rows))


def _ros_table(source: dict) -> str:
    ros = source["ros2"]
    arms = (BASELINE, NO_GATE, SMOOTH)
    columns = [*(ros["arms"][arm] for arm in arms), ros["total"]]
    rows = []
    for label, key in (("Runner", "runner_passed"), ("Checker", "checker_passed"),
                       ("Clone (all gates)", "clone_passed"), ("Closed-loop success", "closed_loop_success")):
        rows.append(_row((label, *(f"{col[key]}/{col['planned']}" for col in columns))))
    for label, key, err in (
        ("Reference", "reference_gate", "clone_reference_max_abs_diff"),
        ("Residual", "residual_gate", "clone_residual_max_abs_diff"),
        ("Solve", "solve_gate", "clone_solve_max_abs_diff_n"),
    ):
        rows.append(_row((f"{label} passes", *(str(col["clone_gates"][key]) for col in columns))))
        rows.append(_row((f"{label} max error" + (" (N)" if label == "Solve" else ""),
                          *(_scientific(col[err]) for col in columns))))
    rows.append(_row(("Timing samples", *(str(col["solver_backend_ms"]["count"]) for col in columns))))
    for label, key, stats in (
        ("Native", "solver_backend_ms", ("mean", "p95", "p99", "max")),
        ("E2E", "freeze_to_publish_e2e_ms", ("mean", "p99", "max")),
    ):
        rows.extend(_row((f"{label} {stat.upper() if stat.startswith('p') else stat} (ms)",
                          *(_number(col[key][stat], 3) for col in columns))) for stat in stats)
    contract = source["contract"]
    rows.extend(_row((label, *(str(col[key]) for col in columns))) for label, key in (
        (f"{contract['deadline_ns'] / 1e6:g} ms misses", "deadline_150ms_misses"),
        (f"{contract['T_ns'] / 1e6:g} ms misses", "deadline_200ms_misses"),
        ("Job rejections", "job_deadline_rejections"), ("Worker deadline misses", "worker_original_deadline_misses"),
    ))
    rows.extend(_row((label, *(_number(col[key], 3, scale) for col in columns))) for key, label, scale in METRICS)
    header = ("Metric", *(_series(arm, source) for arm in arms), "Pooled")
    audit = _tabular("lrrrr", header, rows)
    paired = _paired_block(
        {arm: ros["paired"][ROS_COMPARISONS[arm]] for arm in ROS_COMPARISONS}, ROS_COMPARISONS, source
    )
    n = ros["paired"][ROS_COMPARISONS[BASELINE]][METRICS[0][0]]["N"]
    return _float(
        "ros2_audit", f"Live ROS 2 Jazzy audit on {ros['total']['planned']} episodes. "
        "Timing percentiles pool samples. End-to-end (E2E) spans freeze to publish. "
        "Clone errors are maximum absolute discrepancies. " + EFFORT_NOTE, audit,
    ) + _float(
        "ros2_audit", rf"Live ROS 2 Jazzy audit (continued). Differences are {_series(SMOOTH, source)} "
        rf"minus comparator on \(N={n}\) matched cases. CIs and W/T/L follow Table~\ref{{tab:paired_stats}}.",
        paired, continued=True,
    )


def render_tables(source: dict) -> dict[str, str]:
    builders = {
        "tab1_system_params": _parameter_table,
        "tab2_heldout_7arm": _heldout_table,
        "tab3_paired_stats": _paired_table,
        "tab4_bidirectional_mismatch": _mismatch_table,
        "tab5_energy_v2_pareto": _pareto_table,
        "tab6_ros2_audit": _ros_table,
    }
    return {f"{name}.tex": "% Generated by paper_oe_v8.build_paper_tables.\n" + build(source)
            for name, build in builders.items()}


def write_tables(directory: Path, source: dict) -> dict[str, str]:
    tables = render_tables(source)
    directory.mkdir(parents=True, exist_ok=True)
    for name, tex in tables.items():
        (directory / name).write_text(tex, encoding="utf-8")
    return tables


if __name__ == "__main__":
    write_tables(PAPER_DIR / "tables", load_frozen_sources())
