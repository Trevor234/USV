"""Render six booktabs fragments using the reconciled WP-D0–D3 evidence."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from pathlib import Path
from statistics import mean

import numpy as np
from scipy.stats import wilcoxon

from .style import (
    AB_PROFILES, BASELINES, C02, CTE, D12, DEADLINES, ENERGY, FIVE, GP_DOB,
    MAIN_ARMS, MEAN_CTE, PAPER_DIR, PROFILE_LABELS, PROFILES, PROGRESS, REGIME_ARMS,
    ROS_ARMS, SERIES, TV, V9, actor_widths, load_frozen_sources, representative_probes, scope_stats, seed_arms,
)

CTE_NOTE = "CTE is the arithmetic mean of episode RMSE, in millimetres."
ENERGY_NOTE = r"E/m norm is the speed-normalized thrust-effort proxy (\(\mathrm{N^2\,s\,m^{-1}}\))."
MAIN_FILES = (
    "tab1_parameters.tex", "tab2_d0_d1_ablation.tex", "tab3_heldout_pooled.tex",
    "tab4_regime_and_switching.tex", "tab5_ros2_audit.tex", "si_tables.tex",
)
COURSES = {"figure8": "Figure-8", "survey_line": "Survey line"}


def tex(value: str) -> str:
    return re.sub(r"([&_#%$])", r"\\\1", value)


def number(value: float, digits: int = 3, *, scale: float = 1) -> str:
    if not math.isfinite(value):
        raise ValueError(f"Expected a finite source number: {value!r}")
    return f"{value * scale:.{digits}f}"


def sci(value: float, digits: int = 2) -> str:
    mantissa, sep, exp = f"{value:.{digits}g}".partition("e")
    return rf"\({mantissa}\times10^{{{int(exp)}}}\)" if sep else mantissa


def mean_sd(center: float, spread: float, *, scale: float = 1) -> str:
    return number(center, scale=scale) + r" \(\pm\) " + number(spread, scale=scale)


def mm(value: float) -> str:
    return number(value, scale=1000)


def label(arm: str) -> str:
    return tex(SERIES[arm].label)


def scope_label(scope: str) -> str:
    return PROFILE_LABELS.get(scope.removeprefix("profile:"), tex(scope.split(":")[-1].replace("_", " ").capitalize()))


def direction(profile: str) -> str:
    return r"Pos.\(\to\)neg." if profile == "manifest" else r"Neg.\(\to\)pos."


def _row(cells) -> str:
    return " & ".join(map(str, cells)) + r" \\"


def panel(reference: str, caption: str, columns: str, headers, rows, note="", *, continued=False, fit_width=False) -> str:
    return table(reference, caption, (tabular(columns, headers, rows, note, fit_width=fit_width),), continued=continued)


def tabular(columns: str, headers, rows, note="", *, heading="", fit_width=False) -> str:
    return "\n".join((
        *((rf"{heading}\par\smallskip",) if heading else ()),
        *((r"\setbox0=\hbox{%",) if fit_width else ()),
        rf"\begin{{tabular}}{{@{{}}{columns}@{{}}}}", r"\toprule", _row(headers), r"\midrule",
        *(_row(row) for row in rows), r"\bottomrule", r"\end{tabular}",
        *((r"}\ifdim\wd0>\linewidth\resizebox{\linewidth}{!}{\box0}\else\box0\fi",) if fit_width else ()),
        *((r"\par\smallskip", rf"\parbox{{0.97\linewidth}}{{\raggedright {note}}}") if note else ()),
    ))


def table(reference: str, caption: str, blocks, *, continued=False) -> str:
    return "\n".join((
        r"\begin{table*}[tp]", r"\centering\linespread{1}\fontsize{8}{9.5}\selectfont",
        r"\setlength{\tabcolsep}{2.6pt}", r"\renewcommand{\arraystretch}{1.05}",
        *((r"\addtocounter{table}{-1}",) if continued else ()),
        rf"\caption{{{caption}}}", *((rf"\label{{{reference}}}",) if reference else ()),
        "\n\\par\\medskip\n".join(blocks), r"\end{table*}", "",
    ))


def parameter_table(sources: dict) -> str:
    contract, policy = (sources[key] for key in ("contract", "policy_s42"))
    mapping, hydro = policy["action_mapping"], contract["hydro"]
    data = sources["d0"]["metadata"]
    gate = data["c02"]
    prior = sources["d0"]["candidates"][sources["d0"]["analytic_horizon_shaped_c02"]]["config"]
    train = sources["training_summary"]
    log = sources["training_log"]
    started = dict(word.split("=", 1) for word in log.splitlines()[0].split())
    milestones = [r["timesteps"] for r in train["eval_history"]]
    spacing = set(np.diff([0, *milestones]))
    if len(spacing) != 1 or int(started["total_steps"]) != train["total_steps"]:
        raise ValueError("Training log and evaluation schedule disagree")
    eval_episodes = re.search(r"D12 4-D eval baseline \((\d+) eps\)", log)[1]
    layers = policy["actor_layers"]
    params = sum(len(layer["bias"]) + sum(map(len, layer["weight"])) for layer in layers)
    widths = r"\to".join(map(str, actor_widths(policy)))
    parity = ",".join(f"{int(v):+d}" for v in policy["action_parity"])
    binary = sources["d1b"]
    timings = binary["timing_ms"]
    fields = [
        ("Vessel model", rf"E2\_V2. Mass {hydro['mass']:g} kg, yaw inertia {hydro['Iz']:g} kg\,m\(^2\), "
         rf"thruster lever arm {hydro['d_thruster']:g} m and contract cruise speed {contract['cruise_speed']:g} m/s."),
        ("RTI-NMPC", rf"\(N={contract['N']}\), \(\Delta t={contract['dt']:g}\) s, "
         rf"thrust \([{contract['command_min_n']}, {contract['command_max_n']}]\) N per thruster, "
         rf"slew limit {contract['backend_rate_n_s']} N/s. "
         rf"\(Q={contract['Q']}\), \(Q_f={contract['Qf_scale']}Q\), \(R={contract['R']}\), \(R_\Delta={contract['Rd']}\)."),
        ("Dual-hypothesis WF-ESO", rf"Force/moment poles \(({data['wf_eso_poles'][0]}, {data['wf_eso_poles'][1]})\). "
         "The GP-on and GP-off hypotheses inform the trust gate."),
        ("c02 trust gate", rf"\(\alpha_{{\max}}={gate['alpha_max']}\), \(d_0={gate['d0']}\), "
         rf"\(s_{{\rm score}}={gate['s_score']}\), \(\tau_0={gate['tau0']:g}\), "
         rf"\(\alpha_\beta={gate['alpha_beta']}\), \(\beta_{{\min}}={gate['beta_min']:g}\), "
         rf"\(\beta_0={gate['beta_init']}\), score clip {gate['score_clip']:g}. "
         rf"\((\sigma_u,\sigma_v,\sigma_r)=({gate['sigma_u']},{gate['sigma_v']},{gate['sigma_r']})\). "
         rf"\(\gamma_d={gate['gamma_d']:g}\), \(\alpha_{{\min,w}}={gate['alpha_min_wrench']:g}\), "
         rf"\(F_{{\rm ref}}={gate['f_ref_n']:g}\) N, \(M_{{\rm ref}}={gate['m_ref_nm']:g}\) N\,m."),
        ("D12 analytic prior", rf"Crab gain {prior['k_crab']:g}, curvature gain {prior['k_kappa']:g}, "
         rf"yaw bound \(\pm{prior['psi_max']:g}\) rad, yaw decay {prior['psi_decay']:g}, "
         rf"\(\rho_{{\rm ESO}}={prior['rho_eso']:g}\), lead {prior['lead_s']:g} s."),
        ("v9 deployed actor", rf"\texttt{{{tex(mapping['mode'])}}}, \({widths}\), {policy['activation']}, "
         rf"reflection parity \( [{parity}] \), normalized observation clip \(\pm{policy['clip_obs']:g}\). "
         rf"Nominal \(\rho_{{\rm ESO}}={mapping['d12_rho_eso']:g}\), stage curvature gain "
         f"{mapping['stage_kappa_gain']:.1f}."),
        ("v9 residual bounds", rf"\(|\delta\psi|\le {mapping['max_delta_psi_rad']:g}\) rad, "
         rf"\(|\delta n|\le {mapping['max_delta_n_m']:g}\) m, "
         rf"\(|\delta r|\le {mapping['max_delta_r_radps']:g}\) rad/s, "
         rf"lead \(\in[{mapping['min_lead_s']:g},{mapping['max_lead_s']:g}]\) s, "
         rf"ESO decay clip \([{mapping['min_rho_eso']:g},{mapping['max_rho_eso']:g}]\). "
         rf"Lateral decay {mapping['dn_decay']:g}, lead reference {mapping['frozen_lead_s']:g} s."),
        ("v9 action scales", f"{mapping['delta_psi_rad_scale']:g} rad, {mapping['delta_n_m_scale']:g} m, "
         f"{mapping['delta_r_radps_scale']:g} rad/s, {mapping['delta_lead_s_scale']:g} s "
         "for yaw, lateral offset, yaw rate and lead."),
        ("PPO schedule (s42)", rf"{train['total_steps']:,} transitions, {started['n_envs']} parallel environments, "
         rf"initial learning rate {sci(float(started['lr']))}, entropy coefficient {started['ent_coef']}, "
         rf"initial log standard deviation {started['log_std_init']}. "
         rf"Evaluation every {next(iter(spacing)):,} transitions with {eval_episodes} episodes."),
        ("Deployed footprint", f"{params:,} actor weights and biases. "
         rf"C++ {binary['build_type']} means {number(timings['mlp_only']['mean_ms'], 4)} ms (actor) "
         rf"and {number(timings['full_pipeline']['mean_ms'], 4)} ms (horizon pipeline)."),
    ]
    return panel("tab:v9-parameters", "Vessel, controller, training and deployment parameters.",
                 r"lp{0.69\linewidth}", ("Component", "Frozen configuration"), fields)


def calibration_table(sources: dict) -> str:
    d0, d1 = (sources[key] for key in ("d0", "d1"))
    candidates = d0["candidates"]
    d0_rows = []
    for key in representative_probes(d0):
        row = candidates[key]
        agg = row["pooled"]
        d0_rows.append((tex(key), tex(row["config"]["phase"]), mm(agg[CTE]),
                        number(agg[PROGRESS]), number(agg[ENERGY]), number(agg[TV]), agg["solver_failures"]))
    probes = tabular("llrrrrr", ("Candidate", "Axis", "CTE (mm)", "Prog. (m)", "E/m norm", "TV/step (N)", "Fails"),
                    d0_rows, "Probes shown are the lowest mean-CTE candidates among the fewest solver failures in "
                    "each axis, alongside the trust-gate anchors and the locked D12 prior. " + CTE_NOTE,
                    heading=f"(a) WP-D0 probes, {d0['metadata']['cases_per_candidate']} cases per candidate.")
    summaries = d1["multiseed_summary"]
    checkpoints = ("best_cte", "final")
    best, final = (summaries[key] for key in checkpoints)
    rows = [
        (f"s{seed}", *(mm(d1["candidates"][f"s{seed}_{key}"]["pooled"][CTE]) for key in checkpoints),
         *(d1["candidates"][f"s{seed}_{key}"]["pooled"]["solver_failures"] for key in checkpoints))
        for seed in best["seeds"]
    ]
    rows.append(("Seed mean and SD", *(mean_sd(e["cte_mean_mm"], e["cte_std_mm"]) for e in (best, final)),
                 best["total_solver_failures"], final["total_solver_failures"]))
    cases = sum(candidate["pooled"]["cases"] for candidate in d1["candidates"].values())
    fails = sum(candidate["pooled"]["solver_failures"] for candidate in d1["candidates"].values())
    checkpoints_block = tabular("lrrrr", ("Seed", "Best-CTE (mm)", "Final (mm)", "Best fails", "Final fails"), rows,
                        rf"Locked median \texttt{{{tex(best['median_candidate'])}}}. "
                        f"D12 calibration CTE {mm(d1['anchors']['D12']['pooled'][CTE])} mm. "
                        f"{best['seeds_beating_d12']}/{best['n_seeds']} best-CTE and "
                        f"{final['seeds_beating_d12']}/{final['n_seeds']} final policies beat D12. "
                        f"{fails}/{cases} solver failures across checkpoints.",
                        heading=f"(b) WP-D1 calibration, {d1['cases']} cases per checkpoint.")
    return table("tab:v9-calibration", "Calibration leverage and multi-seed results.",
                 (probes, checkpoints_block))


def added_paired_cte(sources: dict) -> dict:
    """Compare the descriptive-only baselines in a separate exploratory Holm family."""
    original = sources["d2"]["paired_holm"][V9][CTE]["pooled"]
    rows_by_arm = sources["ab_by_case"]
    target = rows_by_arm[V9]
    reports = {}
    for arm in BASELINES:
        if arm in original:
            continue
        ref = rows_by_arm[arm]
        deltas = np.asarray([target[key][CTE] - ref[key][CTE] for key in sorted(target)
                             if target[key]["success"] and ref[key]["success"]])
        draws = np.random.default_rng(42).integers(0, len(deltas), size=(10_000, len(deltas)))
        low, high = np.percentile(deltas[draws].mean(axis=1), [2.5, 97.5])
        p_value = wilcoxon(deltas, zero_method="wilcox", alternative="two-sided").pvalue
        reports[arm] = {"n": len(deltas), "mean_diff": float(deltas.mean()),
                        "bootstrap_ci95_low": float(low), "bootstrap_ci95_high": float(high),
                        "wilcoxon_p": float(p_value)}
    cumulative = 0.0
    for index, row in enumerate(sorted(reports.values(), key=lambda item: item["wilcoxon_p"])):
        cumulative = max(cumulative, min(1.0, (len(reports) - index) * row["wilcoxon_p"]))
        row["wilcoxon_p_holm"] = cumulative
    return reports


def comparison_cells(stats: dict) -> tuple:
    return (stats["n"], mm(stats["mean_diff"]),
            f"[{mm(stats['bootstrap_ci95_low'])}, {mm(stats['bootstrap_ci95_high'])}]",
            sci(stats["wilcoxon_p_holm"], 3))


def heldout_table(sources: dict) -> str:
    arms = sources["d2"]["suite_ab"]["arms"]
    seeds = seed_arms(sources)
    rows = []
    for arm in MAIN_ARMS:
        metrics = arms[arm]["pooled"]
        errors = [
            mean_sd(*scope_stats(arms, seeds, scope, MEAN_CTE), scale=1000)
            if arm == FIVE else mm(arms[arm][scope][MEAN_CTE])
            for scope in AB_PROFILES
        ]
        rows.append((label(arm), *errors, number(metrics[PROGRESS]), number(metrics[ENERGY]), number(metrics[TV])))
    sample = arms[V9]["pooled"]["N"]
    failures = sum(arms[arm]["pooled"]["solver_failures"] for arm in sources["ab_by_case"])
    panels = [panel("tab:v9-heldout", f"Held-out Suite A/B. (a) {sample} paired cases per controller.",
                    "lrrrrrrr", ("Controller", "Pooled", "Manifest", "Nominal", "Neg. comb.",
                                  "Prog. (m)", "E/m norm", "TV/step (N)"), rows,
                    CTE_NOTE + f" The seed summary reports mean and sample SD. {failures} solver failures. "
                    "Progress, effort and thrust variation are pooled here. " + ENERGY_NOTE, fit_width=True)]
    paired = sources["d2"]["paired_holm"]
    original = paired[V9][CTE]["pooled"]
    added = added_paired_cte(sources)
    rows = [(label(V9), label(arm), *comparison_cells((original | added)[arm]),
             "Frozen" if arm in original else "Exploratory") for arm in BASELINES]
    rows.extend((label(FIVE), label(arm), *comparison_cells(paired[FIVE][CTE]["pooled"][arm]), "Frozen")
                for arm in (C02, D12))
    panels.append(panel("", "Held-out Suite A/B (continued). (b) Pooled paired CTE comparisons.",
                        "llrrrll", ("Target", "Comparator", "$N$", r"$\Delta$ (mm)",
                                    "95\\% CI (mm)", r"$p_{\mathrm{Holm}}$", "Family"), rows,
                        "Differences are target minus comparator. Intervals use paired bootstrap resampling. "
                        "Frozen Holm corrections span all 12 scopes and five planned comparators per target. "
                        "The three additional pooled comparisons use their own exploratory Holm family. "
                        "The five-seed tests average CTE across policy seeds within each matched case.",
                        continued=True))
    return "\n".join(panels)


def grouped_switches(sources: dict) -> dict:
    grouped = defaultdict(list)
    for (src, dst, _, arm), rows in sources["e1_by_group"].items():
        grouped[src, dst, arm].extend(rows)
    return dict(grouped)


def switch_cells(rows: list[dict]) -> tuple:
    thresholds = {row["threshold"] for row in rows}
    if len(thresholds) != 1:
        raise ValueError(f"Mixed recovery thresholds: {thresholds}")
    reached = [r["settling"]["seconds"] for r in rows if r["settling"]["seconds"] is not None]
    return (len(rows), mm(mean(r[CTE] for r in rows)), mm(mean(r["post"][CTE] for r in rows)),
            number(next(iter(thresholds)), 2), f"{len(reached)}/{len(rows)}",
            number(mean(reached), 2) if reached else "Unreached")


def regime_table(sources: dict) -> str:
    arms = sources["d2"]["suite_ab"]["arms"]
    regimes = [key for key in arms[V9] if key.startswith("regime:")]
    rows = [
        (scope_label(scope), arms[V9][scope]["N"],
         *(mm(arms[arm][scope][MEAN_CTE]) for arm in REGIME_ARMS[:-1]),
         mean_sd(*scope_stats(arms, seed_arms(sources), scope, MEAN_CTE), scale=1000))
        for scope in regimes
    ]
    panels = [panel("tab:v9-regime", "Regime, switching and guidance tests. (a) Held-out regime CTE (mm).",
                    "lrrrrrrr", ("Regime", "$N$/arm", *(label(arm) for arm in REGIME_ARMS)), rows,
                    CTE_NOTE + " The five-seed column gives the mean and sample SD across seeds.")]
    main_e1 = ("dob_nmpc", GP_DOB, C02, D12, V9)
    rows = [(direction(src), label(arm), *switch_cells(items))
            for (src, _, arm), items in grouped_switches(sources).items() if arm in main_e1]
    at = sources["e1_switch_tick"] * sources["contract"]["dt"]
    switching = tabular("llrrrrrl", ("Direction", "Controller", "$N$", "CTE (mm)", "Post (mm)",
                                     r"$\beta$ threshold", "Reached", "Mean (s)"), rows,
                        rf"Positive is Manifest and negative is the negative-combination plant. Switch at {at:g} s. "
                        r"Recovery is the first post-switch tick with $\beta$ at or below the threshold for "
                        r"Pos.$\to$neg. and at or above it for Neg.$\to$pos. Mean time uses reached episodes.",
                        heading="(b) Suite E1 online switching.")
    keyed = {(r["course"], r["profile"], r["arm"], r["mode"]): r for r in sources["e2"]["cases"]}
    paired = [(r, keyed[r["course"], r["profile"], r["arm"], "monotonic"])
              for r in sources["e2"]["cases"] if r["mode"] == "discrete"]
    rows = [(COURSES[r["course"]], PROFILE_LABELS[r["profile"]], label(r["arm"]),
             f"{mm(mon[CTE])} / {mm(r[CTE])}",
             f"{number(mon['path_completion_pct'], 1)} / {number(r['path_completion_pct'], 1)}",
             f"{mon['jump_count']} / {r['jump_count']}",
             f"{mon['backward_resets']} / {r['backward_resets']}")
            for r, mon in paired]
    guidance = tabular("lllrrrr", ("Course", "Plant", "Controller", "CTE (mm)", "Completion (\\%)",
                                    "Jumps", "Resets"), rows,
                        "Each cell lists monotonic / discrete mode for the same course, plant and controller. "
                        "Resets are backward index resets.", heading="(c) Suite E2 guidance.")
    panels.append(table("", "Regime, switching and guidance tests (continued).",
                        (switching, guidance), continued=True))
    return "\n".join(panels)


def ros_table(sources: dict) -> str:
    ros, cpp = (sources[key] for key in ("ros", "d1b"))
    scopes, total, core = (ros[key] for key in ("scopes", "total", "core_108_total"))
    pooled = scopes["pooled"]["arms"]
    row_metrics = ("pooled", *PROFILES)
    rows = [(label(arm), f"{pooled[arm]['all_passed']}/{pooled[arm]['planned']}",
             *(mm(scopes[scope]["arms"][arm][CTE]) for scope in row_metrics))
            for arm in ROS_ARMS]
    cte = tabular("lrrrrr", ("Controller", "Passes", "Pooled", *(PROFILE_LABELS[p] for p in PROFILES)),
                    rows, f"{total['all_passed']}/{total['planned']} runs passed. The three-arm core had "
                    f"{core['all_passed']}/{core['planned']} passes. " + CTE_NOTE,
                    heading="(a) CTE (mm).")
    rows = []
    for arm in ROS_ARMS[:-1]:
        stat = scopes["pooled"]["paired"][f"{V9}_vs_{arm}"][CTE]
        rows.extend(((label(arm), "Case pairs", *comparison_cells(stat)),
                     (label(arm), "Episode clusters", *comparison_cells(stat["episode_cluster"]))))
    paired = tabular("llrrrl", ("Comparator", "Unit", "$N$", r"$\Delta$ (mm)", "95\\% CI (mm)",
                                   r"$p_{\mathrm{Holm}}$"), rows,
                        "Episode-cluster pairs average over the plant profiles within each episode. "
                        "Holm adjustment covers the planned contrasts separately for each pairing unit.",
                        heading="(b) Paired CTE, v9 s42 minus comparator.")
    rows = []
    for arm, metrics in (*pooled.items(), ("All runs", total)):
        latencies = [metrics[key] for key in ("horizon_policy_ms", "solver_plus_policy_ms", "freeze_to_publish_e2e_ms")]
        rows.append((label(arm) if arm in SERIES else arm,
                     *(f"{number(lat['mean'], 4)} / {number(lat['p99'], 4)}" for lat in latencies),
                     *(metrics[key] for key in DEADLINES[:2])))
    latency = tabular("lrrrrr", ("Controller", "Policy (ms)", r"\shortstack[r]{Solver +\\policy (ms)}",
                                   r"\shortstack[r]{Freeze to\\publish (ms)}",
                                   r"\shortstack[r]{150 ms\\misses}", r"\shortstack[r]{200 ms\\misses}"), rows,
                        "Latency cells give mean / P99 of recorded samples. "
                        f"Job deadline rejections {total['job_deadline_rejections']}. "
                        f"Worker original deadline misses {total['worker_original_deadline_misses']}.",
                        heading="(c) Timing and deadlines.")
    rows = [(label(arm) if arm in SERIES else arm,
             *(sci(metrics["clone_max_abs_diff"][key], 3)
               if metrics["clone_max_abs_diff"][key] is not None else "Inactive"
               for key in ("reference_gate", "residual_gate", "solve_gate_n", "horizon_action")))
            for arm, metrics in (*pooled.items(), ("All runs", total))]
    timing = cpp["timing_ms"]
    delta = max(cpp["parity_max_abs_diff"].values())
    note = (rf"C++ {cpp['build_type']} microbenchmark, {timing['mlp_only']['iters']:,} iterations per measurement. "
            f"Actor mean / P99 is {number(timing['mlp_only']['mean_ms'], 4)} / "
            f"{number(timing['mlp_only']['p99_ms'], 4)} ms. Horizon pipeline mean / P99 is "
            f"{number(timing['full_pipeline']['mean_ms'], 4)} / {number(timing['full_pipeline']['p99_ms'], 4)} ms. "
            f"Maximum absolute Python--C++ parity deviation was {sci(delta, 3)}.")
    clone = tabular("lrrrr", ("Controller", "Reference", "Residual", "Solve (N)", "Horizon action"),
                    rows, note, heading="(d) Worst absolute clone discrepancies.")
    title = f"Live ROS 2 {ros['configuration']['ros_distro'].capitalize()} simulation audit."
    return table("tab:v9-ros2", title, (cte, paired)) + table(
        "", "Live ROS 2 simulation audit (continued).", (latency, clone), continued=True)



def _chunks(rows, size):
    for index in range(0, len(rows), size):
        yield index // size, rows[index:index + size]


def supplementary_tables(sources: dict) -> str:
    arms = sources["d2"]["suite_ab"]["arms"]
    seeds = seed_arms(sources)
    panels = []
    compact_scopes = {"profile:negative_combination": "Neg. comb.",
                      "subgroup:heldout_combination": "Held-out comb."}
    for metric, title, key in ((MEAN_CTE, "arithmetic mean of episode CTE RMSE", "mean"),
                               (CTE, "pooled quadratic RMS CTE", "rms")):
        rows = [
            (scope.split(":", 1)[1].split("_")[0] if scope.startswith("regime:")
             else compact_scopes.get(scope, scope_label(scope)),
             arms[V9][scope]["N"], *(mm(arms[arm][scope][metric]) for arm in seeds),
             mean_sd(*scope_stats(arms, seeds, scope, metric), scale=1000),
             mm(arms[C02][scope][metric]), mm(arms[D12][scope][metric])) for scope in arms[V9]
        ]
        note = ("The summary column gives the mean and sample SD across individual policy seeds. "
                "R0--R5 are the six reported disturbance and noise regimes.")
        if metric == CTE:
            note = "Pooled quadratic RMS is the square root of the mean squared episode RMSE. " + note
        panels.append(panel(f"tab:v9-si-{key}", f"Locked held-out seeds, {title} (mm).",
                            "lrrrrrrrrr", ("Scope", "$N$/arm", *(label(arm).removeprefix("v9 ") for arm in seeds),
                                          "Seed mean / SD", "c02", "D12"), rows, note))

    rows = [(label(arm), arms[arm]["pooled"]["N"],
             *(mm(arms[arm]["pooled"][metric]) for metric in (MEAN_CTE, CTE)))
            for arm in (*BASELINES, V9)]
    rows.append((label(FIVE), arms[V9]["pooled"]["N"],
                 *(mean_sd(*scope_stats(arms, seeds, "pooled", metric), scale=1000)
                   for metric in (MEAN_CTE, CTE))))
    panels.append(panel("tab:v9-si-cte-definitions", "Pooled held-out comparison under both CTE definitions.",
                        "lrrr", ("Controller", "$N$/arm", "Mean episode RMSE (mm)", "Quadratic RMS (mm)"),
                        rows, "The five-seed row reports the mean and sample SD across individual policy seeds."))

    for index, scope in enumerate(AB_PROFILES[1:]):
        rows = [(label(arm), mm(arms[arm][scope][MEAN_CTE]),
                 number(arms[arm][scope][PROGRESS]), number(arms[arm][scope][ENERGY]),
                 number(arms[arm][scope][TV]), arms[arm][scope]["solver_failures"]) for arm in MAIN_ARMS]
        panels.append(panel("tab:v9-si-effort" if index == 0 else "",
                            f"Suite A/B per-profile effort and progress. {scope_label(scope)}.",
                            "lrrrrr", ("Controller", "CTE (mm)", "Prog. (m)", "E/m norm", "TV/step (N)", "Fails"),
                            rows, CTE_NOTE + " " + ENERGY_NOTE))

    d0 = sources["d0"]
    rows = []
    for key, candidate in d0["candidates"].items():
        cfg, stats = (candidate[field] for field in ("config", "pooled"))
        rows.append((tex(key), tex(cfg["phase"]), *(number(cfg[field], 2)
                     for field in ("k_crab", "psi_max", "psi_decay", "k_kappa", "rho_eso")),
                     number(cfg["lead_s"] if cfg["lead_s"] is not None else d0["metadata"]["reference_lead_s"], 2),
                     mm(stats[CTE]), number(stats[PROGRESS], 2), number(stats[ENERGY], 2),
                     number(stats[TV], 2), stats["solver_failures"]))
    for idx, chunk in _chunks(rows, 19):
        panels.append(panel("tab:v9-si-d0" if idx == 0 else "",
                            f"All WP-D0 candidates{' (continued)' if idx else ''}. "
                            f"{len(rows)} candidates, {d0['metadata']['cases_per_candidate']} cases per candidate.",
                            "llrrrrrrrrrrr", ("Candidate", "Axis", r"$k_c$", r"$\psi_{\max}$", r"$\rho_\psi$",
                                             r"$k_\kappa$", r"$\rho_{\rm ESO}$", "Lead", "CTE",
                                             "Prog.", "E/m norm", "TV", "Fails"), chunk,
                            "Lead is in s, CTE in mm, progress in m and TV in N. "
                            "Candidates without an override use the contract reference lead.",
                            continued=bool(idx)))
    rows = defaultdict(list)
    for group in sources["d2"]["suite_e1"]["groups"]:
        key = tuple(group[field] for field in ("from_profile", "to_profile", "regime", "arm"))
        sample, cte, post, beta, reached, elapsed = switch_cells(sources["e1_by_group"][key])
        rows[key[0]].append((key[2].split("_")[0], label(key[3]), sample, cte,
                            number(group["pre_cte_mm"]), post, number(group["pre_beta_mean"]),
                            number(group["post_beta_mean"]), beta, reached, elapsed, group["solver_failures"]))
    for index, (origin, records) in enumerate(rows.items()):
        for idx, chunk in _chunks(records, 18):
            continued = bool(index or idx)
            panels.append(panel("tab:v9-si-e1" if not continued else "",
                                f"All Suite E1 direction-by-regime groups{' (continued)' if continued else ''}. "
                                f"{direction(origin)}",
                                "llrrrrrrrrlr", ("Reg.", "Controller", "$N$", "CTE", "Pre", "Post",
                                                r"Pre $\beta$", r"Post $\beta$", r"Limit $\beta$", "Reached",
                                                "Mean (s)", "Fails"), chunk,
                                "CTE, pre and post report arithmetic mean episode RMSE in mm. Mean recovery time "
                                "uses reached episodes.", continued=continued))
    e2 = sources["e2"]["cases"]
    by_profile = defaultdict(list)
    for row in e2:
        by_profile[row["profile"]].append((
            COURSES[row["course"]], label(row["arm"]), row["mode"], mm(row[CTE]),
            mm(row["cross_track_max_m"]), number(row["ordered_progress_m"], 2),
            number(row["path_completion_pct"], 1), row["jump_count"], row["backward_resets"],
            row["max_abs_delta_idx"], row["solver_failures"],
        ))
    for index, (profile, records) in enumerate(by_profile.items()):
        for idx, chunk in _chunks(records, 15):
            continued = bool(index or idx)
            panels.append(panel("tab:v9-si-e2" if not continued else "",
                                f"All {len(e2)} Suite E2 guidance cases{' (continued)' if continued else ''}. "
                                f"{PROFILE_LABELS[profile]} plant.",
                                "lllrrrrrrrr", ("Course", "Controller", "Mode", "CTE", "Max CTE",
                                                "Prog.", "Comp.", "Jumps", "Resets", r"$|\Delta i|_{\max}$", "Fails"),
                                chunk, "CTE and maximum CTE are in mm. Progress is ordered along-track progress "
                                "in m, and completion is in percent.", continued=continued))
    diffs = sources["ros"]["option_b_live_comparison"]["diffs"]
    rows = [(label(arm), scope_label(scope), number(row["option_b_cte_mm"]), number(row["option_a_d3_cte_mm"]),
             number(row["delta_mm"])) for arm, scopes in diffs.items() for scope, row in scopes.items()]
    panels.append(panel("tab:v9-si-ros-repro", "Live Option B versus Option A reproducibility.",
                        "llrrr", ("Controller", "Profile", "Option B (mm)", "Option A (mm)", "A minus B (mm)"),
                        rows, CTE_NOTE))
    return "\n".join(panels)


def render_tables(sources: dict) -> dict[str, str]:
    return {name: "% Generated from reconciled frozen WP-D0--D3 evidence.\n" + render(sources)
            for name, render in zip(MAIN_FILES, (parameter_table, calibration_table, heldout_table,
                                                 regime_table, ros_table, supplementary_tables), strict=True)}


def build_tables(paper_dir: Path = PAPER_DIR) -> dict[str, str]:
    tables = render_tables(load_frozen_sources())
    output = paper_dir / "tables"
    output.mkdir(parents=True, exist_ok=True)
    for name, fragment in tables.items():
        (output / name).write_text(fragment, encoding="utf-8")
    return tables


if __name__ == "__main__":
    for filename in build_tables():
        print(PAPER_DIR / "tables" / filename)
