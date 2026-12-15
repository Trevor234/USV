"""Render the seven main journal tables and the supplementary tables."""

from __future__ import annotations

import math
from itertools import groupby, product
from statistics import mean

import numpy as np

from .style import (
    ADAPTIVE, CORE, COURSES, DIRECTIONS, DURATION, EFFORT, FACTORS, FAMILIES, HARDWARE,
    HELDOUT, LEGACY, LOCKED, MASKS, MEAN, MEDIUM, ORIENTATIONS, PAPER_DIR, PEAK, PRIOR,
    PROBES, PROFILES, PROGRESS, PROPOSED, REGIMES, RMSE, ROS, SEEDS, SWITCH, UNSEEN_DISTURBANCES,
    attribution_rows, calibration_rows, cpp_timing, load_frozen_sources, name, observation,
    pooled_rms, probe_label, require, rmse_interval, ros_contrasts, rows_for, stage_dimension,
)
from .terminology_guard import require_clean


def tex(value):
    return str(value).replace("%", r"\%").replace("&", r"\&").replace("_", r"\_").replace("±", r"$\pm$")


def num(value, digits=1, *, signed=False):
    if value is None:
        return "--"
    if not math.isfinite(value):
        raise ValueError(f"Nonfinite publication value: {value}")
    return format(value, f"{'+' if signed else ''}.{digits}f")


def pct(fraction):
    return num(None if fraction is None else 100 * fraction)


def triple(values, digits=1, *, separator=" / "):
    return separator.join(num(v, digits) for v in values)


def interval(value, bounds, factor=1, *, stacked=False):
    estimate = num(value * factor, signed=True)
    lower, upper = (num(bound * factor) for bound in bounds)
    if stacked:
        return rf"\raisebox{{-0.45em}}{{{stack(estimate, f'[{lower},{upper}]')}}}"
    return f"{estimate} [{lower}, {upper}]"


def paired(row, *, stacked=False):
    return interval(row["mean_difference_mm"], row["ci95_mm"], stacked=stacked)


def stack(*parts):
    return r"\shortstack[r]{" + r"\\".join("{" + part + "}" for part in parts) + "}"


def lines(headers, rows, *, grouped=False):
    if grouped:
        for label, group in groupby(rows, key=lambda row: row[0]):
            yield rf"\multicolumn{{{len(headers)}}}{{@{{}}l}}{{\textbf{{{label}}}}} \\"
            yield from lines(headers, (row[1:] for row in group))
        return
    for row in rows:
        if len(row) != len(headers):
            raise ValueError(f"Unexpected table row width for {headers}: {row}")
        yield " & ".join(map(str, row)) + r" \\"


def grid(headers, rows, *, columns=None, title=None, grouped=False):
    spec = columns or "l" + "r" * (len(headers) - 1)
    return "\n".join((
        rf"\par\smallskip\textbf{{{title}}}\par\smallskip" if title else "",
        rf"\begin{{tabular}}{{@{{}}{spec}@{{}}}}", r"\toprule",
        " & ".join(headers) + r" \\", r"\midrule",
        *lines(headers, rows, grouped=grouped), r"\bottomrule", r"\end{tabular}\par",
    ))


TABLE_FONT = r"\def\baselinestretch{1}\fontsize{10}{11}\selectfont"


def table(caption, label, panels, *, notes="", array_stretch=1.04):
    return "\n".join((
        r"\begin{table*}[!tbp]", r"\centering", TABLE_FONT,
        r"\setlength{\tabcolsep}{2pt}", rf"\renewcommand{{\arraystretch}}{{{array_stretch}}}",
        rf"\caption{{{caption}}}", rf"\label{{tab:{label}}}",
        *panels,
        rf"\smallskip\parbox{{0.98\linewidth}}{{\raggedright {notes}}}" if notes else "",
        r"\end{table*}", "",
    ))


def si_grid(caption, label, headers, rows, *, columns=None, grouped=False, rows_per_page=30):
    rows = list(rows)
    pages = []
    for start in range(0, len(rows), rows_per_page):
        continuation = r" (continued)" if start else ""
        heading = rf"\noindent\textbf{{Table \thetable.}} {caption}{continuation}\par"
        counter = rf"\refstepcounter{{table}}\label{{tab:si-{label}}}" if start == 0 else ""
        pages.extend((r"\clearpage", counter, heading, r"\smallskip",
                      grid(headers, rows[start:start + rows_per_page], columns=columns, grouped=grouped)))
    return "\n".join(pages)


def duration(summary, field=DURATION):
    value = summary["corridor_exceedance"][field]
    return value["mean_s"] if isinstance(value, dict) else None


def peaks(summary, *, separator=" / "):
    return triple((summary["episode_cross_track_max_mm"][k] for k in ("p95", "p99", "max")), separator=separator)


def mean_rmse(summary):
    return summary["mean_episode_cross_track_rmse_mm"]


def parameters(data):
    ctrl = data["contract"]
    hydro = ctrl["hydro"]
    snapshot = data["policy_s101"]
    prior = snapshot["action_mapping"]
    layers = [snapshot["obs_dim"], *(len(layer["bias"]) for layer in snapshot["actor_layers"])]
    weights = sum(len(row) for layer in snapshot["actor_layers"] for row in layer["weight"])
    parameters = weights + sum(len(layer["bias"]) for layer in snapshot["actor_layers"])
    train = data["training"]
    cpp = cpp_timing(data)
    poles = ", ".join(num(p, 2) for p in data["d0"]["metadata"]["wf_eso_poles"])
    rows = [
        ("Plant dynamics", rf"3-DOF planar hydrodynamic model, $m={hydro['mass']:g}$ kg, "
         rf"$I_z={hydro['Iz']:g}~\mathrm{{kg\,m^2}}$"),
        ("Decoupled RTI-NMPC", rf"$N={ctrl['N']}$, $\Delta t={ctrl['dt']:g}$ s, {stage_dimension(data)} stage parameters"),
        ("Reference geometry", r"Independent tangent $\chi_{\rm path}$ and shaped heading $\psi_{\rm cmd}$"),
        ("Disturbance estimate", rf"Dual-hypothesis WF-ESO with innovation trust gate. Observer poles ({poles})"),
        ("Analytic horizon prior", rf"Crab gain {prior['d12_k_crab']:g}, curvature gain {prior['d12_k_kappa']:g}, "
         rf"ESO decay {prior['d12_rho_eso']:g}, lead {prior['d12_lead_s']:g} s"),
        ("Equivariant actor", "$" + r"\to".join(map(str, layers)) + f"$, {parameters:,} parameters ({weights:,} weights plus biases)"),
        ("Kinematic consistency", "Yaw-rate reference derived from the shaped heading sequence"),
        ("Equivariant PPO training", rf"{len(SEEDS)} seeds, {train['total_steps']:,} transitions, "
         rf"3 active channels (zero-padded yaw rate), causal 1-tick reward, regime centering, "
         rf"$\gamma={train['gamma']:g}$, $\lambda={train['gae_lambda']:g}$, "
         rf"$\log\sigma\in[{train['log_std_init']:g},{train['log_std_max_end']:g}]$, "
         rf"warm-start ($k_n={train['warmstart_k_dn']:g}$, $k_\psi={train['warmstart_k_dpsi']:g}$)"),
        ("C++ Release footprint", f"Actor / horizon pipeline means "
         f"{cpp['actor_ms']['mean_ms']:.4f} / {cpp['horizon_pipeline_ms']['mean_ms']:.4f} ms"),
    ]
    return table("Plant, controller and learned horizon-shaping parameters.", "parameters",
                 [grid(("Component", "Configuration"), rows, columns=r"lp{0.65\linewidth}")])


CAL_HEADER = ("Calibration arm", "$n$", "RMSE", "Peak P95", "$>0.30$ m (s)", "Progress (m)", "Effort")


def calibration(data):
    d0 = data["d0"]["candidates"]
    probe = [(label, r["cases"], num(1000 * r[RMSE]), "--", "--", num(r[PROGRESS]), num(r[EFFORT]))
             for key, label in PROBES.items() for r in [d0[key]["pooled"]]]
    selection = calibration_rows(data)
    four = (name(PRIOR), name(MEAN), name(MEDIUM), "Strong-Hinge Policy")
    lock = [(label, int(r["n"]), num(r["rmse_mm"]), num(r["peak_p95_mm"]), num(r[DURATION], 2),
             num(r["prog_m"]), num(r["norm_energy"])) for label in four for r in [selection[label]]]
    return probe + lock


def gate_deltas(data):
    rows = data["wo03_e1"]
    stat = data["wo03_static"]["arms"]
    for arm in ("d12_analytic", "v9_s42_best_cte"):
        switch = [[r for r in rows if r["arm"] == arm and r["gate"] == gate] for gate in ("baseline", "tuned")]
        static = [next(r for r in stat if r["arm"] == arm and r["gate"] == gate) for gate in ("baseline", "tuned")]
        a, b = switch
        s0, s1 = static
        yield (
            "Analytic Prior" if arm == "d12_analytic" else "Mean-Objective Policy",
            (mean(r["post_cte_mm"] for r in b) - mean(r["post_cte_mm"] for r in a)),
            (max(r["post_peak_max_mm"] for r in b) - max(r["post_peak_max_mm"] for r in a)),
            s1["beta_tv"] - s0["beta_tv"],
        )


def ablations(data):
    prior_peaks = [data[key]["arms"]["d12_analytic"]["episode_cross_track_max_mm"]["p95"]
                   for key in ("wo00_sealed", "wo01a_decouple")]
    variant = data["wo02b_yaw_ab"]["selection"]["metrics"]
    rows = [
        ("Path-tangent decoupling", "Analytic Prior", f"Peak P95 {num(prior_peaks[0])} to {num(prior_peaks[1])} mm"),
        *((("Yaw-rate consistency", label, f"{num(r['v9_mean_rmse_mm'])} RMSE / {num(r['v9_peak_p95_mm'])} peak P95 (mm)")
           for key, label in (("2A", "Derived"), ("2B", "Soft-Bounded"), ("WO-1a", "Uncoupled"))
           for r in [variant[key]])),
        *(("Low-excitation trust decay", label, f"{num(post, signed=True)} / {num(peak, signed=True)} mm, "
           rf"$\Delta$ gate TV {num(tv, 2, signed=True)}") for label, post, peak, tv in gate_deltas(data)),
        *(("Second-pass RTI", f"Threshold {float(key):g}", f"Mean peak change {num(1000 * v['mean_delta'][PEAK], signed=True)} mm")
          for key, v in data["wo04a_rti"]["counterfactual"]["worst_peak"].items()),
    ]
    return table("Calibration leverage, corridor-hinge selection and architectural ablations.", "ablation",
                 [grid(CAL_HEADER, calibration(data), title="(a) Calibration probe and checkpoint selection"),
                  grid(("Design comparison", "Condition", "Observed result"), rows,
                       columns=r"lp{0.25\linewidth}p{0.38\linewidth}",
                       title="(b) Held-out and counterfactual comparisons")],
                 notes=r"CTE statistics are in mm. Effort is the speed-normalized commanded thrust-effort proxy. "
                 r"Probe logs omit episode peaks and duration. Trust-decay entries give post-switch RMSE change, "
                 r"worst post-switch peak change and static total variation (TV) of the gate. "
                 r"Second-pass values use the worst-peak cohort.")


def heldout_benchmark(data):
    doc = data["wo05b_heldout_v2"]
    all_rows = data["heldout_rows"]
    reference = rows_for(all_rows, PRIOR)
    means, tail = [], []
    for arm in HELDOUT:
        rows = rows_for(all_rows, arm)
        summary = doc["arms"].get(arm)
        delta = summary["paired_vs_d12"] if summary else rmse_interval(rows, reference, doc["bootstrap"])
        means.append((name(arm), num(1000 * mean(r[RMSE] for r in rows)),
                      *(num(1000 * mean(r[RMSE] for r in rows if r["profile"] == profile))
                        for profile in tuple(PROFILES)[:3]), "--" if arm == PRIOR else paired(delta),
                      "--" if arm == PRIOR else delta["improved_clusters"]))
        peak = 1000 * observation(rows, PEAK)
        peak_columns = triple([*np.percentile(peak, (95, 99)), max(peak)])
        # Old progress logs retained per-run peaks, so corridor compliance can be reconstructed.
        compliance = summary["corridor_compliance_rate"] if summary else float(np.mean(peak <= 1000 * doc["acceptance_spec"]["corridor_threshold_m"]))
        tail.append((name(arm), peak_columns, num(duration(summary), 2) if summary else "--",
                     pct(compliance), num(mean(r[PROGRESS] for r in rows)), num(mean(r[EFFORT] for r in rows)),
                     sum(r["solver_failures"] for r in rows)))
    seed_note = ", ".join(f"{name(arm, seeds=True)} {num(mean_rmse(doc['arms'][arm]))} mm" for arm in SEEDS)
    return table(
        f"Static held-out benchmark over {doc['paired_cases_per_arm']} matched cases.", "heldout",
        [grid(("Controller", "Pooled", "In-Dist.", "Nominal", "Sign-Rev.", r"$\Delta$ [95\% CI]", "Improved"),
              means, columns=r"p{0.22\linewidth}rrrrrr", title="(a) Mean episode CTE RMSE (mm)"),
         grid(("Controller", stack("Peak CTE", "P95 / P99 / max"), stack("$>0.30$ m", "(s)"),
               stack("Corridor", r"(\%)"), stack("Progress", "(m)"), "Effort", "Fails"),
              tail, title="(b) Peak CTE (mm), corridor compliance and control effort")],
        notes=f"Paired differences use {doc['bootstrap']['clusters']} episode clusters and Analytic Prior as reference. "
        f"Each seed uses the same matched cases. {seed_note}. Seed 1 is the calibration-locked policy. "
        "Legacy episode peaks establish zero-excursion compliance. Legacy durations were unrecorded.",
    )


UNSEEN_HEADER = ("Controller", "RMSE", stack(r"$\Delta$ RMSE", r"[95\% CI]"), stack("Peaks", "P95/P99/max"),
                 stack("Time", "(s)"), stack("Completion", r"(\%)"))
UNSEEN_NAMES = {MEAN: "Mean-Obj. Policy", PROPOSED: "Proposed"}


def unseen_rows(data, arms):
    doc = data["wo05b_unseen_v2"]
    for family, entries in (("pooled", doc["arms"]), *doc["route_families"].items()):
        for arm in arms:
            r = entries[arm]
            delta = r.get("paired_vs_d12")
            if family != "pooled" and arm != PRIOR:
                rows = data["unseen_progress"]
                selected = rows_for(rows, arm, route_family=family)
                baseline = rows_for(rows, PRIOR, route_family=family)
                clusters = len({row["episode_name"] for row in baseline})
                delta = rmse_interval(selected, baseline, doc["bootstrap"], cluster_count=clusters)
            yield (FAMILIES.get(family, "Pooled"), UNSEEN_NAMES.get(arm, name(arm, seeds=True)), num(mean_rmse(r)),
                   paired(delta, stacked=True) if arm != PRIOR else "--", peaks(r, separator="/"),
                   triple((duration(r), duration(r, "cte_exceed_s_050")), 2, separator="/"),
                   "/".join(pct(r[k]) for k in ("run_completion_rate", "task_completion_rate", "corridor_compliance_rate")))


def unseen_benchmark(data):
    doc = data["wo05b_unseen_v2"]
    spec = doc["acceptance_spec"]
    return table(f"Held-out generalization across {doc['paired_cases_per_arm']} unseen maneuver cases.", "unseen",
                 [grid(UNSEEN_HEADER, unseen_rows(data, CORE), grouped=True)],
                 notes=rf"CTE is in mm. Differences use Analytic Prior as reference. "
                 rf"Pooled intervals resample {doc['bootstrap']['clusters']} clusters. Family intervals resample "
                 rf"only the distinct route variants within that family. Durations refer to CTE above "
                 rf"{spec['corridor_threshold_m']:.2f} / 0.50 m. Task completion requires "
                 rf"$\geq {100 * spec['min_task_completion_fraction']:g}\%$ ordered progress. "
                 rf"Completion is run / task / corridor compliance. The corridor criterion requires no CTE above "
                 rf"{spec['corridor_threshold_m']:.2f} m. Proposed pools three seeds.")


SWITCH_HEADER = ("Direction", "Controller", stack("Full / post", "RMSE"), stack("Post", "max"),
                 stack("Gate misses", "/ median (s)"), stack("Recovery", "(s)"))
SWITCH_REGIMES = {**REGIMES, "pooled": "Pooled"}


def time_cell(timing):
    return "--" if timing is None else f"{timing['unreached']}/{timing['n']} / {num(timing['median_s'], 2)}"


def switch_row(group):
    return (DIRECTIONS[group["direction"]], name(group["arm"], seeds=True),
            triple(1000 * group[k] for k in (RMSE, "post_cte_rmse_m")),
            num(1000 * group["post_cte_max_m"]), time_cell(group["sustained_entry_s"]),
            num(group["recovery_20_s"]["median_s"], 2))


GUIDANCE_HEADER = ("Course", "Plant", "Mode", "RMSE (mm)", r"Complete (\%)", "Jumps", "Resets")


def guidance_row(r):
    return (COURSES[r["course"]], PROFILES[r["profile"]], r["mode"].capitalize(), num(1000 * r[RMSE]),
            num(r["path_completion_pct"]), r["jump_count"], r["backward_resets"])


def regimes_switching_guidance(data):
    held = data["heldout_rows"]
    primary = data["stage1a_switching"]
    n = next(g["rollouts"] for g in primary["groups"] if g["arm"] == "adaptive_gp_dob_nmpc" and g["direction"] == g["regime"] == "pooled")
    regime = [(label, *(num(1000 * mean(r[RMSE] for r in rows_for(held, arm, regime=key))) for arm in CORE))
              for key, label in REGIMES.items()]
    selected = [r for r in primary["groups"] if r["direction"] != "pooled" and r["regime"] == "pooled"
                and r["arm"] in (*SWITCH, "adaptive_gp_dob_nmpc")]
    crossing = [guidance_row(r) for r in data["stage1a_guidance"]["cases"] if r["arm"] == LOCKED]
    discrete_comparators = [r for r in data["stage1a_guidance"]["cases"]
                            if r["course"] == "figure8" and r["mode"] == "discrete"
                            and r["arm"] in ("adaptive_gp_dob_nmpc", PRIOR)]
    completion = sorted({r["path_completion_pct"] for r in discrete_comparators})
    require(len(discrete_comparators) == 4 and len(completion) == 1,
            "Discrete crossing comparator completion differs")
    return table(
        "Static disturbances, online plant switching and crossing guidance.", "regimes",
        [grid(("Disturbance", stack("Adaptive", "GP-ESO"), stack("Analytic", "Prior"),
               stack("Mean-Obj.", "Policy"), stack("Proposed", "(3 seeds)")), regime,
              title="(a) Static held-out mean CTE RMSE (mm)"),
         grid(SWITCH_HEADER[1:], map(switch_row, sorted(selected, key=lambda r: r["direction"])), grouped=True,
              title=f"(b) Online switching ({n} matched cases)"),
         grid(GUIDANCE_HEADER, crossing, columns="lllrrrr", title="(c) Crossing guidance for the Locked Policy")],
        notes=r"Switching CTE is in mm. The gate column reports misses among rollouts and the capped "
        r"median sustained-entry time. Recovery is the capped median time inside the physical 0.20 m corridor. "
        rf"Discrete Figure-8 completion for Adaptive GP-ESO and Analytic Prior was {num(completion[0], 2)}\% "
        r"on both hulls.",
    )


LATENCIES = {
    "solver_backend_ms": "Solver", "horizon_policy_ms": "Horizon policy", "solver_plus_policy_ms": "Solver + policy",
    "prepare_to_submit_ms": "Prepare to submit", "freeze_to_publish_e2e_ms": "Freeze to publish",
}


def ros_benchmark(data):
    doc = data["stage1b_ros2"]
    held, hair = doc["heldout_144"], doc["unseen_hairpin_4"]
    tracking = [(PROFILES[scope], name(arm), r["all_passed"], num(1000 * r[RMSE]),
                 num(1000 * r["peak_cte_m"]["p95"]), num(1000 * r["peak_cte_m"]["max"]))
                for scope, entry in held["scopes"].items() for arm in ROS for r in [entry["arms"][arm]]]
    hairpin = ", ".join(
        f"{name(r['case'][-1])} {num(1000 * r[RMSE])}/{num(1000 * r[PEAK])}"
        for r in hair["runs"]
    )
    contrast_names = {"Proposed (locked)": "Locked", "Static GP-ESO": "Static",
                      "Adaptive GP-ESO": "Adaptive", "Analytic Prior": "Prior"}
    contrasts = [(" vs ".join(contrast_names[side] for side in label.split(" vs ")),
                  interval(r["mean_diff"], (r["bootstrap_ci95_low"], r["bootstrap_ci95_high"]), 1000),
                  f"{r['wilcoxon_p_holm']:.3g}",
                  interval(e["mean_diff"], (e["bootstrap_ci95_low"], e["bootstrap_ci95_high"]), 1000),
                  f"{e['wilcoxon_p_holm']:.3g}") for label, r in ros_contrasts(data) for e in [r["episode_cluster"]]]
    total = doc["total"]
    timing = [(label, *(num(total[key][stat], 3) for stat in ("mean", "p95", "p99", "max")))
              for key, label in LATENCIES.items()]
    residual = total["same_basis_rti"]
    clone = total["clone_max_abs_diff"]
    clone_fields = ("reference_gate", "path_tangent", "residual_gate", "solve_gate_n", "horizon_action")
    pairs = next(iter(ros_contrasts(data)))[1]
    raw = " / ".join(f"{residual['gp_local_approx_max_diff'][k]:.5g}" for k in ("p95", "max"))
    normalized = " / ".join(f"{residual['gp_local_approx_norm_diff'][k]:.5g}" for k in ("p95", "max"))
    return table(
        f"Live ROS 2 Jazzy SIL verification of {total['all_passed']} runs ({total['timed_ticks']:,} timed solves).",
        "ros2",
        [grid(("Plant / scope", "Controller", "Passed", "RMSE (mm)", "Peak P95", "Peak max"), tracking,
              columns="llrrrr"),
         grid(("Contrast", f"{pairs['n']} pairs", r"Holm $p$", f"{pairs['episode_cluster']['n']} clusters", r"Holm $p$"),
              contrasts, title=r"Paired RMSE changes (mm), 95\% CI and Holm--Wilcoxon tests"),
         grid(("Timing channel (ms)", "Mean", "P95", "P99", "Max"), timing, title="Latency distributions")],
        notes=f"Peak CTE is in mm. {held['total']['all_passed']} held-out and "
        f"{hair['total']['all_passed']} unseen runs passed. The hairpin RMSE/peak pairs (mm) were {hairpin}. "
        "Contrasts abbreviate the four controller names above. "
        f"{total['deadline_150ms_misses']} deadline misses at 150 ms. "
        f"Same-basis raw RTI residual P95 / max {raw}. Normalized P95 / max {normalized}. "
        "Worst clone differences (reference, tangent, residual, solve in N, action) "
        + " / ".join(f"{clone[k]:.3g}" for k in clone_fields)
        + f". C++ Release microbenchmarks used {data['stage1a_cpp']['timing_iterations']:,} iterations each.",
    )


def hardware_benchmark(data):
    doc = data["wo06_hw"]
    ideal = doc["conditions"]["ideal"]["arms"]
    condition_labels = {
        "ideal": "Ideal",
        "asym_5pct": "Thrust ±5%",
        "asym_10pct": "Thrust ±10%",
        "lag_100ms": "Lag (100 ms)",
        "lag_200ms": "Lag (200 ms)",
        "odom_delay_1tick": "Delay (200 ms)",
        "combined_hw": "Combined",
    }
    conditions = []
    for key in HARDWARE:
        panel = doc["conditions"][key]
        p, a = (panel["arms"][arm] for arm in (PROPOSED, PRIOR))
        delta_peak = [p["episode_cross_track_max_mm"][k] - a["episode_cross_track_max_mm"][k]
                      for k in ("p95", "p99", "max")]
        relative = [100 * (mean_rmse(panel["arms"][arm]) / mean_rmse(ideal[arm]) - 1)
                    for arm in (PRIOR, PROPOSED)]
        conditions.append((tex(condition_labels[key]), paired(p["paired_vs_d12"]), p["paired_vs_d12"]["improved_clusters"],
                           triple(delta_peak, separator="/"), num(duration(p) - duration(a), 2),
                           triple(relative, separator="/"), sum(v["total_solver_failures"] for v in panel["arms"].values())))
    attr = []
    for label, original, mirror in attribution_rows(data):
        values = [num(factor * panel[arm]["metrics"][metric], digits) if arm in panel else "--"
                  for arm, panel in product((PRIOR, SEEDS[2]), (original, mirror))
                  for metric, factor, digits in ((PEAK, 1000, 1), (DURATION, 1, 2))]
        attr.append((tex(label), *(" / ".join(values[i:i+2]) for i in range(0, len(values), 2))))
    return table(
        f"Tracking under hardware non-idealities across {doc['closed_loop_episodes']:,} closed-loop runs.", "hardware",
        [grid(("Condition", stack(r"$\Delta$ RMSE", r"[95\% CI]"), "Improved", r"$\Delta$ peaks",
               stack(r"$\Delta$ dur.", "(s)"), stack("RMSE rise", r"(\%)"), "Fails"),
              conditions,
              title="(a) Proposed (3 seeds) minus Analytic Prior"),
         grid(("Condition or intervention", "Prior original", "Prior mirror", "Seed 3 original", "Seed 3 mirror"), attr,
              title="(b) Worst-case factor and channel masking (peak mm / duration s)")],
        array_stretch=1,  # Let the table share a two-column page with the hardware figure.
        notes="Peak differences are P95 / P99 / max in mm. Improved counts matched clusters with lower RMSE. "
        "Duration covers CTE above 0.30 m. "
        "RMSE rise compares each controller with its ideal hardware result (Analytic Prior / Proposed). "
        "Mirroring swaps the thrust asymmetry. Masking uses the combined non-ideality condition.",
    )


def si_tables(data):
    held = data["wo05b_heldout_v2"]
    unseen = data["wo05b_unseen_v2"]
    hw = data["wo06_hw"]
    attr = data["wo09a_attr"]
    panels = [r"\clearpage", r"\onecolumn", r"\begingroup", TABLE_FONT,
              r"\setlength{\tabcolsep}{2pt}",
              r"\renewcommand{\thetable}{S\arabic{table}}\setcounter{table}{0}"]
    panels.append(si_grid(
        "Mean episode RMSE and pooled quadratic RMS (mm). Pooled RMS weights by executed ticks.",
        "cte", ("Controller", "Runs", stack("Mean", "RMSE"), stack("Pooled", "RMS"),
                stack("Peak CTE", "P95 / P99 / max"), stack("Corridor", r"(\%)")),
        ((label, name(arm, seeds=True), len(rows), num(1000 * mean(r[RMSE] for r in rows)),
          num(1000 * pooled_rms(rows)), triple([*np.percentile(1000 * observation(rows, PEAK), (95, 99)),
                                              1000 * max(r[PEAK] for r in rows)]),
          pct(doc["arms"][arm]["corridor_compliance_rate"]) if arm in doc["arms"] else pct(mean(r[PEAK] <= doc["acceptance_spec"]["corridor_threshold_m"] for r in rows)))
         for label, doc, key, arms in (("Held-out", held, "heldout_rows", (*HELDOUT, *SEEDS, MEDIUM)),
                                       ("Unseen", unseen, "unseen_progress", (*CORE, *SEEDS)))
         for arm in arms for rows in [rows_for(data[key], arm)]), grouped=True))
    panels.append(si_grid(
        "Held-out proposed seed results by plant and disturbance. CTE is in mm. "
        "Duration is in seconds above 0.30 m CTE.", "heldout-seeds",
        ("Disturbance", "Controller", "$n$", stack("Mean", "RMSE"), stack("Pooled", "RMS"),
         "P95/P99/max", "Duration"),
        ((PROFILES[profile], REGIMES[regime], name(arm, seeds=True), len(rows),
          num(1000 * mean(r[RMSE] for r in rows)), num(1000 * pooled_rms(rows)),
          triple([*np.percentile(1000 * observation(rows, PEAK), (95, 99)),
                  1000 * max(r[PEAK] for r in rows)], separator="/"),
          num(mean(r[DURATION] for r in rows), 2))
         for profile, regime, arm in product(tuple(PROFILES)[:3], REGIMES, (*SEEDS, PROPOSED))
         for rows in [rows_for(data["heldout_progress"], arm, profile=profile, regime=regime)]),
        columns=r"p{0.18\linewidth}lrrrrr", grouped=True, rows_per_page=24))
    panels.append(si_grid(
        "All calibration leverage configurations. Probe records contain episode RMSE, progress and thrust effort.",
        "probe", ("Configuration", "$n$", stack("RMSE", "(mm)"), stack("Progress", "(m)"), "Effort"),
        ((tex(probe_label(key, r["config"])), r["pooled"]["cases"], num(1000 * r["pooled"][RMSE], 3),
          num(r["pooled"][PROGRESS], 3), num(r["pooled"][EFFORT], 3))
         for key, r in data["d0"]["candidates"].items()), columns=r"p{0.55\linewidth}rrrr", rows_per_page=14))
    panels.append(si_grid(
        "All archived corridor-hinge selection checkpoints. Durations refer to CTE above 0.25 / 0.30 / 0.50 m.",
        "lock", ("Checkpoint", "$n$", stack("RMSE", "(mm)"), stack("Peak (mm)", "P95/P99/max"),
                 stack("Duration", "(s)"), "Progress", "Effort", "Fails"),
        ((label, int(r["n"]), num(r["rmse_mm"], 3), triple((r["peak_p95_mm"], r["peak_p99_mm"], r["peak_max_mm"]), 3),
          triple((r["cte_exceed_s_025"], r[DURATION], r["cte_exceed_s_050"]), 3),
          num(r["prog_m"], 3), num(r["norm_energy"], 3), int(r["solver_failures"]))
         for label, r in calibration_rows(data).items()),
        columns=r"p{0.16\linewidth}rrp{0.17\linewidth}p{0.15\linewidth}rrr"))
    panels.extend((
        r"\begingroup\setlength{\tabcolsep}{1.4pt}",
        si_grid(
            "Unseen tracking (mm) and completion (run / task / corridor) by maneuver family and training seed. "
            "Durations refer to CTE above 0.30 / 0.50 m. Proposed pools three seeds.", "unseen", UNSEEN_HEADER,
            unseen_rows(data, (*CORE, *SEEDS)), grouped=True, rows_per_page=18),
        r"\endgroup",
    ))
    panels.append(si_grid(
        "Unseen tracking by plant mismatch and imposed disturbance.",
        "unseen-mismatch", ("Disturbance", "Controller", "$n$", stack("RMSE", "(mm)"),
                            stack("Peak (mm)", "P95 / P99 / max")),
        ((PROFILES[profile], UNSEEN_DISTURBANCES[regime], name(arm, seeds=True), len(rows),
          num(1000 * mean(r[RMSE] for r in rows)),
          triple([*np.percentile(1000 * observation(rows, PEAK), (95, 99)), 1000 * max(r[PEAK] for r in rows)]))
         for profile, regime, arm in product(tuple(PROFILES)[3:6], UNSEEN_DISTURBANCES, (*SEEDS, PROPOSED))
         for rows in [rows_for(data["unseen_progress"], arm, profile=profile, regime=regime)]),
        columns="llrrr", grouped=True))
    panels.append(si_grid(
        "Online switching across all recorded directions and disturbance strata. "
        "Gate entries report missed thresholds / capped median. Recovery uses the physical 0.20 m corridor.",
        "switching", ("Disturbance", *SWITCH_HEADER[1:]),
        ((direction, SWITCH_REGIMES[r["regime"]], *row)
         for r in sorted(data["stage1a_switching"]["groups"], key=lambda r: r["direction"])
         for direction, *row in [switch_row(r)]),
        columns="llrrrr", grouped=True))
    panels.append(si_grid(
        "All crossing guidance runs. Completion is measured from ordered ground-truth progress.",
        "guidance", ("Plant", "Mode", "Controller", stack("RMSE", "(mm)"), stack("Complete", r"(\%)"),
                     "Jumps", "Resets", stack("Peak", "(mm)")),
        ((course, plant, mode, name(r["arm"], seeds=True), *metrics, num(1000 * r[PEAK]))
         for r in sorted(data["stage1a_guidance"]["cases"], key=lambda r: r["course"])
         for course, plant, mode, *metrics in [guidance_row(r)]),
        columns="lllrrrrr", grouped=True))
    gate_data = data["wo03_e1"]
    panels.append(si_grid(
        "Low-excitation trust-decay switching counterfactuals. CTE is in mm and entry time is in seconds.",
        "trust-switching", ("Disturbance", "Controller", "Gate", "$n$", stack("Post", "RMSE"),
                            stack("Post", "peak"), stack("Misses", "/ median")),
        ((DIRECTIONS[r["direction"]], SWITCH_REGIMES[r["regime"]],
          "Mean-Objective Policy" if r["arm"] == "v9_s42_best_cte" else name(r["arm"]),
          "Decay" if r["gate"] == "tuned" else "Original",
          r["switches"], num(r["post_cte_mm"]), num(r["post_peak_max_mm"]), time_cell(r["sustained_entry_s"]))
         for r in gate_data), columns="lllrrrr", grouped=True))
    panels.append(si_grid(
        "Low-excitation trust-decay static counterfactuals. CTE is in mm.", "trust-static",
        ("Controller", "Gate", "$n$", "RMSE", stack("Steady", "RMSE"), stack("Peak", "P95"), "Gate TV", "Successes"),
        ((("Mean-Objective Policy" if r["arm"] == "v9_s42_best_cte" else name(r["arm"])),
          "Decay" if r["gate"] == "tuned" else "Original", r["n"], num(r["rmse_mm"]), num(r["steady_rmse_mm"]),
          num(r["peak_p95_mm"]), num(r["beta_tv"], 3), r["success"])
         for r in data["wo03_static"]["arms"]), columns="llrrrrrr"))
    panels.append(si_grid(
        "Second-pass RTI counterfactuals by trigger and cohort. Tracking changes are refined minus baseline.",
        "rti", ("Cohort", "Threshold", "Cases", "Triggers", stack("Mean peak", "change (mm)"),
                stack("Mean RMSE", "change (mm)"), stack("Extra", "ms/tick")),
        ((label, threshold, len(r["cases"]), r["trigger_ticks"], num(1000 * r["mean_delta"][PEAK]),
          num(1000 * r["mean_delta"][RMSE]), num(r["extra_solve_ms_per_tick"], 3))
         for key, label in (("worst_peak", "Worst peak"), ("highest_delta", "Highest peak gap"))
         for threshold, r in data["wo04a_rti"]["counterfactual"][key].items())))
    kinematic = data["wo02a_kinematic"]["episode_correlations"]
    predictors = {"v9": "Policy", "v9_minus_d12": "Policy minus prior"}
    outcomes = {"cross_track_max_m": "Peak CTE", "cte_exceed_s_030": "Corridor duration",
                "v9_minus_d12_peak_m": "Peak CTE difference"}
    diagnostics = {"abs_delta_all_stages": "All stages", "max_stage_abs": "Maximum stage",
                   "rms_stage_abs": "Stage RMS", "stage0_abs": "First stage"}
    panels.append(si_grid(
        "Yaw-rate consistency audit correlations for the absolute yaw-rate inconsistency.",
        "kinematic", ("Diagnostic", "Window", "Statistic", "$n$", "Pearson", "Spearman"),
        ((f"{outcomes[r['outcome']]} / {predictors[r['predictor']]}", diagnostics[r["metric"]],
          r["window"].replace("_", " "), r["statistic"], r["n"], num(r["r"], 3), num(r["rho"], 3))
         for r in sorted(kinematic, key=lambda r: (r["outcome"], r["predictor"]))),
        columns="lllrrr", grouped=True))
    panels.append(si_grid(
        "Hardware stress by condition and controller. CTE is in mm. "
        "Effort is the speed-normalized commanded thrust-effort proxy.",
        "hardware", ("Controller", "Runs", "RMSE", "P95 / P99 / max", stack("Duration", "(s)"), "Effort", "Fails"),
        ((tex(HARDWARE[key]), name(arm, seeds=True), r["cases"], num(mean_rmse(r)), peaks(r), num(duration(r), 2),
          num(r["mean_energy_per_meter_speed_norm"]), r["total_solver_failures"])
         for key, panel in hw["conditions"].items() for arm, r in panel["arms"].items()), grouped=True))
    panels.append(si_grid(
        "Worst-case factor decomposition for both orientations and all controllers. "
        "Swapped means the left and right thrust asymmetries were exchanged.",
        "attribution", ("Orientation", "Condition", "Controller", "Peak (mm)", "Duration (s)"),
        ((ORIENTATIONS[orient], tex(FACTORS[key]), name(arm, seeds=True), num(1000 * r["metrics"][PEAK]),
          num(r["metrics"][DURATION], 2)) for orient, cells in attr["matrix"].items()
         for key, arms in cells.items() for arm, r in arms.items()), columns="lllrr"))
    for orient, label in ORIENTATIONS.items():
        combined = "combined_hw" if orient == "ep_53" else "combined_hw_swapped"
        matrix = attr["matrix"][orient][combined]
        groups = [matrix[PRIOR], matrix[SEEDS[2]], *(attr["shaping_interventions"][key][orient] for key in MASKS)]
        recorder = [data["attribution:" + r["trace"].split("/")[-1]] for r in groups]
        panels.append(si_grid(
            f"{label} combined-hardware run with ordered tick-level CTE (mm). "
            "The reflected run uses swapped thrust hardware.",
            "ticks-" + label.lower(), ("Time (s)", stack("Analytic", "Prior"), "Seed 3",
                                         stack("Heading", "mask"), stack("Lateral", "mask"),
                                         stack("Yaw-rate", "mask"), stack("Lead", "mask"),
                                         stack("All", "masked")),
            ((num(r[0]["t_s"], 1), *(num(1000 * entry["cte_true_abs_m"], 2) for entry in r))
             for r in zip(*recorder, strict=True))))
    panels.extend((r"\endgroup", ""))
    return "\n".join(panels)


BUILDERS = {
    "tab1_architecture_params.tex": parameters,
    "tab2_calibration_and_ablation.tex": ablations,
    "tab3_heldout_benchmark.tex": heldout_benchmark,
    "tab4_unseen_generalization.tex": unseen_benchmark,
    "tab5_regimes_switching_guidance.tex": regimes_switching_guidance,
    "tab6_ros2_sil_audit.tex": ros_benchmark,
    "tab7_hardware_stress.tex": hardware_benchmark,
    "tab_si_all.tex": si_tables,
}


def render_tables(data):
    tables = {filename: build(data) for filename, build in BUILDERS.items()}
    for filename, content in tables.items():
        require_clean(content, filename)
    return tables


def main():
    tables = render_tables(load_frozen_sources())
    target = PAPER_DIR / "tables"
    target.mkdir(parents=True, exist_ok=True)
    for filename, content in tables.items():
        (target / filename).write_text(content, encoding="utf-8")
    print(f"Wrote {len(tables)} frozen-evidence LaTeX files")


if __name__ == "__main__":
    main()
