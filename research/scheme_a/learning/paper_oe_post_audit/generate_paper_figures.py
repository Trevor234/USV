"""Render vector and raster figures from the pinned experimental records."""

from __future__ import annotations

import os
from tempfile import TemporaryDirectory

import numpy as np

from .style import (
    ADAPTIVE, CORE, DIRECTIONS, DURATION, FAMILIES, HARDWARE, HELDOUT, LOCKED, MEAN, MEDIUM,
    OKABE_ITO, PAPER_DIR, PEAK, PRIOR, PROBES, PROFILES, PROPOSED, REGIMES, RMSE, ROS,
    SEEDS, SERIES, SWITCH, attribution_rows, calibration_rows, close, guidance_csv,
    load_frozen_sources, name, require, ros_contrasts, rows_for,
)
from .terminology_guard import require_clean, scan_pdf_for_codenames

WIDTH = 7.28
DPI = 300
INK = "#16232c"
MUTED = "#4e606b"
LINE = "#d4dce1"
LIGHT = "#f3f6f8"
FIGURE_NAMES = (
    "graphical_abstract", "fig1_architecture", "fig2_calibration_and_ablation",
    "fig3_heldout_benchmark", "fig4_regimes_and_paired", "fig5_unseen_generalization",
    "fig6_switching_and_guidance", "fig7_ros2_sil", "fig8_hardware_stress",
)


def panels(plt, height, *args, **kwargs):
    return plt.subplots(*args, figsize=(WIDTH, height), layout="constrained", **kwargs)


def title(ax, letter, label):
    ax.set_title(f"({letter})  {label}", loc="left", fontweight="bold", pad=7)


def line(ax, x, y, arm, **kwargs):
    s = SERIES[arm]
    return ax.plot(x, y, color=s.color, ls=s.linestyle, label=s.name, **kwargs)[0]


def comparison(ax, x, y, lo, hi, color, marker="o"):
    ax.plot([lo, hi], [y, y], color=color, lw=1.25, solid_capstyle="round")
    ax.plot(x, y, marker=marker, color=color, ms=4, ls="none", zorder=3)


def framed(ax, xy, size, heading, details, *, accent=OKABE_ITO[0], font=7.5):
    from matplotlib.patches import FancyBboxPatch

    x, y = xy
    w, h = size
    patch = FancyBboxPatch(xy, w, h, boxstyle="round,pad=0.008,rounding_size=0.013",
                           fc=LIGHT, ec=LINE, lw=0.7, zorder=2)
    ax.add_patch(patch)
    ax.plot([x + 0.012, x + 0.012], [y + 0.026, y + h - 0.026],
            color=accent, lw=2.2, solid_capstyle="round", zorder=3)
    ax.text(x + 0.028, y + h - 0.05, heading, va="top", color=INK, fontsize=font + 0.8, weight="bold", zorder=4)
    ax.text(x + 0.028, y + h - 0.13, details, va="top", color=MUTED, fontsize=font, linespacing=1.33, zorder=4)


def arrow(ax, start, finish, *, bend=0.0):
    ax.annotate("", xy=finish, xytext=start,
                arrowprops=dict(arrowstyle="-|>", lw=0.9, color=MUTED,
                                shrinkA=0, shrinkB=0, connectionstyle=f"arc3,rad={bend}"), zorder=1)


def canvas(plt, height):
    fig = plt.figure(figsize=(WIDTH, height))
    ax = fig.add_axes([0.025, 0.04, 0.95, 0.92], xlim=(0, 1), ylim=(0, 1))
    ax.set_axis_off()
    return fig, ax


def graphical_abstract(plt, data):
    fig, ax = canvas(plt, 2.75)
    held = data["wo05b_heldout_v2"]
    unseen = data["wo05b_unseen_v2"]
    hardware = data["wo06_hw"]["conditions"]
    ros = data["stage1b_ros2"]["total"]
    a = held["arms"][PROPOSED]["paired_vs_d12"]["mean_difference_mm"]
    b = unseen["arms"][PROPOSED]["paired_vs_d12"]["mean_difference_mm"]
    delay = hardware["odom_delay_1tick"]["arms"][PROPOSED]["paired_vs_d12"]["mean_difference_mm"]
    combined = hardware["combined_hw"]["arms"][PROPOSED]["paired_vs_d12"]["mean_difference_mm"]
    ax.text(0, 0.975, "Horizon shaping for USV path following", fontsize=17, weight="bold", va="top", color=INK)
    ax.text(0, 0.865, "Tracking across hull profiles, unseen maneuvers and hardware non-idealities",
            fontsize=9, color=MUTED, va="top")
    x_values = (0.01, 0.345, 0.68)
    sizes = (0.31, 0.365)
    framed(ax, (x_values[0], 0.40), sizes, "Estimate the disturbance",
           r"$H_0$ and $H_1$ wave-filtered ESOs" "\nInnovation-weighted GP trust", accent=OKABE_ITO[2])
    framed(ax, (x_values[1], 0.40), sizes, "Shape the reference",
           "Analytic prior + equivariant actor\nCausally aligned 3-D PPO\nKinematically derived yaw rate")
    framed(ax, (x_values[2], 0.40), sizes, "Track the geometric path",
           "Independent path tangent\nDecoupled RTI-NMPC\nSame-basis residual monitor", accent=OKABE_ITO[1])
    for left, right in zip(x_values, x_values[1:]):
        arrow(ax, (left + 0.311, 0.58), (right - 0.004, 0.58))
    ax.plot([0, 1], [0.33, 0.33], color=LINE)
    for x, label, value, explain, color in (
        (0.01, "STATIC HELD-OUT", f"{a:+.1f} mm", f"Mean RMSE vs prior\n{held['paired_cases_per_arm']} matched cases", OKABE_ITO[0]),
        (0.25, "UNSEEN MANEUVERS", f"{b:+.1f} mm", f"Mean RMSE vs prior\n{unseen['paired_cases_per_arm']} matched cases", OKABE_ITO[0]),
        (0.49, "LIVE ROS 2 SIL", f"{ros['all_passed']}/{ros['planned']}", f"Runs passed\n{ros['timed_ticks']:,} timed solves", OKABE_ITO[2]),
        (0.72, "DELAY AND COMBINED HARDWARE", f"{delay:+.1f} / {combined:+.1f} mm",
         "Mean RMSE vs prior", OKABE_ITO[0]),
    ):
        ax.text(x, 0.265, label, fontsize=6.6, color=MUTED, weight="bold", va="top")
        ax.text(x, 0.206, value, fontsize=14, color=color, weight="bold", va="top")
        ax.text(x, 0.096, explain, fontsize=6.7, color=MUTED, va="top")
    return fig


def architecture(plt, data):
    fig, ax = canvas(plt, 3.55)
    training = data["training"]
    horizon = data["contract"]["N"]
    boxes = [
        ((0.015, 0.68), (0.27, 0.27), "Parallel WF-ESOs",
         r"$H_0$ nominal prediction" "\n" r"$H_1$ GP-augmented prediction" "\nState and innovation residuals", OKABE_ITO[2]),
        ((0.365, 0.68), (0.27, 0.27), "Innovation trust gate",
         r"Innovation likelihoods $\to \beta_{\mathrm{GP}}$" "\nBlend disturbance hypotheses\nand forward the estimate", OKABE_ITO[2]),
        ((0.715, 0.68), (0.27, 0.27), "Equivariant horizon actor",
         r"SE(2)-invariant observations" "\n" r"$\mathbb{Z}_2$-equivariant residuals"
         "\nWarm-started causal 3-D PPO", OKABE_ITO[0]),
        ((0.015, 0.27), (0.27, 0.27), "Route and state",
         r"Measured pose and velocities" "\n" r"Geometric tangent $\chi_{\rm path}$" "\nOrdered path progress", OKABE_ITO[6]),
        ((0.365, 0.27), (0.27, 0.27), "Shape the horizon",
         r"Analytic prior + actor residuals" "\n" r"Shaped command heading $\psi_{\rm cmd}$" "\nYaw rate from heading", OKABE_ITO[0]),
        ((0.715, 0.27), (0.27, 0.27), "Decoupled RTI-NMPC",
         r"$\chi_{\rm path}$ in the path cost" "\n" r"$\psi_{\rm cmd}$ in the heading cost" "\n" f"{horizon} stages, twin thrust", OKABE_ITO[1]),
    ]
    for xy, size, heading, details, color in boxes:
        framed(ax, xy, size, heading, details, accent=color)
    for start, end in (
        ((0.285, 0.82), (0.36, 0.82)), ((0.635, 0.82), (0.71, 0.82)),
        ((0.15, 0.54), (0.15, 0.675)), ((0.50, 0.68), (0.50, 0.545)),
        ((0.77, 0.68), (0.60, 0.545)), ((0.285, 0.39), (0.36, 0.39)),
        ((0.635, 0.39), (0.710, 0.39)),
    ):
        arrow(ax, start, end)
    # Tangent is routed independently below the shaping block.
    ax.plot([0.15, 0.15, 0.80], [0.265, 0.197, 0.197], color=OKABE_ITO[6], lw=0.8)
    arrow(ax, (0.80, 0.197), (0.80, 0.265))
    ax.text(0.44, 0.208, r"Unmodified $\chi_{\rm path}$", ha="center", va="bottom", fontsize=7, color=MUTED)
    ax.plot([0.90, 0.90, 0.09], [0.265, 0.067, 0.067], color=MUTED, lw=0.8)
    arrow(ax, (0.09, 0.067), (0.09, 0.264))
    ax.text(0.17, 0.077, "Twin thrust → 3-DOF plant → measurements", fontsize=7.5, color=MUTED)
    ax.text(0.875, 0.123, "Same-basis RTI residual monitor", ha="right", fontsize=7.5,
            color=OKABE_ITO[1], weight="bold")
    return fig


def calibration(plt, data):
    fig, (ax, trade) = panels(plt, 3.0, 1, 2, gridspec_kw={"width_ratios": [0.93, 1.07]})
    probe = data["d0"]["candidates"]
    labels = list(PROBES.values())[1:]
    change = [1000 * (probe[key]["pooled"][RMSE] - probe[ADAPTIVE]["pooled"][RMSE]) for key in list(PROBES)[1:]]
    ax.barh(np.arange(len(change)), change, height=0.58, color=OKABE_ITO[2])
    ax.set(yticks=np.arange(len(change)), yticklabels=labels, xlabel="Mean RMSE change vs Adaptive GP-ESO (mm)")
    ax.invert_yaxis()
    ax.axvline(0, color=MUTED, lw=0.7)
    ax.grid(axis="x")
    title(ax, "a", "Calibration leverage")

    rows = calibration_rows(data)
    arms = (PRIOR, MEAN, MEDIUM, "v9_h4800_s42")
    for arm in arms:
        r = rows[name(arm)]
        trade.scatter(r["rmse_mm"], r["peak_p95_mm"], color=SERIES[arm].color, marker=SERIES[arm].marker,
                      s=35, label=name(arm))
    trade.set(xlabel="Mean episode RMSE (mm)", ylabel="Peak P95 (mm)")
    trade.grid()
    title(trade, "b", "Corridor-hinge selection")
    trade.legend(fontsize=6.6, loc="upper right")
    inset = trade.inset_axes([0.14, 0.20, 0.35, 0.34])
    series = data["wo05b_heldout_v2"]["arms"]
    metrics = [series[arm]["mean_episode_cross_track_rmse_mm"] for arm in SEEDS]
    inset.plot(range(1, len(SEEDS) + 1), metrics, color=OKABE_ITO[0], marker="o", ms=2.8, lw=0.8)
    inset.set(xticks=range(1, len(SEEDS) + 1), title="Held-out RMSE (mm)", xlabel="Seed")
    inset.tick_params(labelsize=5.8, length=2)
    inset.xaxis.label.set_size(6)
    inset.title.set_size(6)
    inset.grid(axis="y")
    return fig


def heldout(plt, data):
    fig = plt.figure(figsize=(WIDTH, 4.3), layout="constrained")
    spec = fig.add_gridspec(2, 3, width_ratios=(1.65, 1, 0.73), height_ratios=(1, 0.08))
    ax, tail, dur = (fig.add_subplot(spec[0, i]) for i in range(3))
    profile_legend = fig.add_subplot(spec[1, 0])
    peak_legend = fig.add_subplot(spec[1, 1:])
    for legend in (profile_legend, peak_legend):
        legend.set_axis_off()
    rows = data["heldout_rows"]
    fields = ("pooled", *tuple(PROFILES)[:3])
    offsets = np.linspace(-0.30, 0.30, len(fields))
    for i, arm in enumerate(HELDOUT):
        values = [1000 * np.mean([r[RMSE] for r in rows_for(rows, arm)
                                  if field == "pooled" or r["profile"] == field]) for field in fields]
        for j, (field, value, offset) in enumerate(zip(fields, values, offsets, strict=True)):
            ax.plot(value, i + offset, marker=("o", "s", "^", "D")[j], color=OKABE_ITO[j],
                    ms=3.8, ls="none", label=PROFILES[field] if i == 0 else None)
    ax.set(yticks=np.arange(len(HELDOUT)), yticklabels=[name(arm) for arm in HELDOUT],
           xlabel="Mean episode RMSE (mm)", ylim=(len(HELDOUT)-0.5, -0.5))
    ax.grid(axis="x")
    title(ax, "a", "Held-out tracking")
    handles, labels = ax.get_legend_handles_labels()
    profile_legend.legend(handles, labels, loc="center", ncols=2)
    summaries = data["wo05b_heldout_v2"]["arms"]
    group = (ADAPTIVE, PRIOR, MEAN, PROPOSED)
    for i, arm in enumerate(group):
        r = summaries[arm]
        values = [r["episode_cross_track_max_mm"][k] for k in ("p95", "p99", "max")]
        tail.plot(values, [i] * 3, color=LINE, lw=1.1)
        for j, value in enumerate(values):
            tail.plot(value, i, color=SERIES[arm].color, marker=("o", "|", "D")[j], ms=5, ls="none")
        dur.barh(i, r["corridor_exceedance"][DURATION]["mean_s"], height=0.34, color=SERIES[arm].color)
    for sub in (tail, dur):
        sub.set_ylim(len(group)-0.5, -0.5)
        sub.set_yticks(np.arange(len(group)))
        sub.grid(axis="x")
    tail.set_yticklabels(["Adaptive", "Analytic", "Mean-Obj.", "Proposed"])
    dur.set_yticklabels([])
    tail.set_xlabel("Peak CTE (mm)")
    dur.set_xlabel("Above 0.30 m (s)")
    for marker, label in zip(("o", "|", "D"), ("P95", "P99", "Max"), strict=True):
        tail.plot([], [], color=MUTED, marker=marker, ms=5, ls="none", label=label)
    peak_legend.legend(*tail.get_legend_handles_labels(), loc="center", ncols=3)
    title(tail, "b", "Tail risk")
    return fig


def regimes_and_paired(plt, data):
    fig = plt.figure(figsize=(WIDTH, 3.45), layout="constrained")
    grid = fig.add_gridspec(2, 2, width_ratios=(1.12, 1), height_ratios=(1, 0.1))
    ax, ci = (fig.add_subplot(grid[0, col]) for col in range(2))
    legend = fig.add_subplot(grid[1, :])
    legend.set_axis_off()
    rows = data["heldout_rows"]
    for arm in CORE:
        line(ax, range(len(REGIMES)),
             [1000 * np.mean([r[RMSE] for r in rows_for(rows, arm, regime=key)]) for key in REGIMES],
             arm, marker=SERIES[arm].marker, ms=3.5)
    ax.set_xticks(range(len(REGIMES)), ["Undisturbed", "Mod. Wrench", "Strong Wrench", "Pos. Noise",
                                                   "Nom. Combined", "Harsh Combined"], rotation=28, ha="right")
    ax.set_ylabel("Mean episode RMSE (mm)")
    legend.legend(*ax.get_legend_handles_labels(), loc="center", ncols=4)
    ax.grid(axis="y")
    title(ax, "a", "Disturbance and noise regimes")
    doc = data["wo05b_heldout_v2"]
    groups = (ADAPTIVE, MEAN, PROPOSED)
    for i, arm in enumerate(groups):
        delta = doc["arms"][arm]["paired_vs_d12"]
        for offset, marker, key, interval in ((-0.23, "o", "mean_difference_mm", "ci95_mm"),
                                              (0, "s", "peak_p95_diff_mm", "peak_p95_ci95_mm"),
                                              (0.23, "^", "peak_p99_diff_mm", "peak_p99_ci95_mm")):
            comparison(ci, delta[key], i + offset, *delta[interval], SERIES[arm].color, marker)
    ci.set(yticks=np.arange(len(groups)), yticklabels=["Adaptive GP-ESO", "Mean-Obj. Policy", "Proposed"],
           xlabel="Change vs Analytic Prior (mm)", ylim=(2.55, -0.55))
    ci.axvline(0, ls="--", color=MUTED, lw=0.8)
    ci.grid(axis="x")
    for marker, label in zip(("o", "s", "^"), ("RMSE", "Peak P95", "Peak P99")):
        ci.plot([], [], color=MUTED, marker=marker, ms=4, ls="none", label=label)
    ci.legend(fontsize=6.5, loc="lower right")
    title(ci, "b", f"{doc['bootstrap']['clusters']}-cluster paired contrasts (95% CI)")
    return fig


def unseen_generalization(plt, data):
    from eval_v9_unseen_acceptance import ROUTES, build_reference, validate_reference

    fig = plt.figure(figsize=(WIDTH, 5.1), layout="constrained")
    grid = fig.add_gridspec(2, 1, height_ratios=(0.86, 1.1))
    header = grid[0].subgridspec(2, 4, height_ratios=(0.08, 1))
    top = fig.add_subplot(header[0, :])
    top.axis("off")
    top.text(0, 0.5, "(a)  Unseen reference trajectories and minimum turning radii", weight="bold", va="center")
    variants = ("-", "--", ":")
    stored = {item["route"]: item for item in data["wo05b_unseen_v2"]["reference_geometry"]}
    for idx, (family, label) in enumerate(FAMILIES.items()):
        ax = fig.add_subplot(header[1, idx])
        radii = []
        for route in [r for r in ROUTES if r.family == family]:
            path = build_reference(route).path_rows[:route.ticks + 1, :2]
            radius = stored[route.name]["minimum_radius_m"]
            close(validate_reference(route)["minimum_radius_m"], radius, "Reference turning radius")
            radii.append(radius)
            ax.plot(*path.T, color=OKABE_ITO[route.variant], ls=variants[route.variant], lw=1.0)
        ax.set_title(label, fontsize=7)
        ax.set_xlabel(f"Easting (m)\nMin. radius: {min(radii):.2f}–{max(radii):.2f} m")
        ax.set_aspect("equal", adjustable="datalim")
        ax.tick_params(labelsize=6.2)
        if idx == 0:
            ax.set_ylabel("Northing (m)")
        ax.grid()
    bottom = grid[1].subgridspec(2, 2, height_ratios=(1, 0.13))
    tracking, tails = (fig.add_subplot(bottom[0, i]) for i in range(2))
    leg = fig.add_subplot(bottom[1, :])
    leg.set_axis_off()
    offset = np.linspace(-0.25, 0.25, len(CORE))
    entries = data["wo05b_unseen_v2"]["route_families"]
    for j, family in enumerate(FAMILIES):
        for arm, dy in zip(CORE, offset):
            r = entries[family][arm]
            s = SERIES[arm]
            tracking.plot(r["mean_episode_cross_track_rmse_mm"], j+dy, color=s.color, marker=s.marker, ms=4,
                          ls="none", label=s.name if j == 0 else None)
            peak = r["episode_cross_track_max_mm"]
            tails.plot([peak["p95"], peak["max"]], [j + dy] * 2, color=s.color, lw=0.85)
            tails.plot(peak["p95"], j + dy, color=s.color, marker=s.marker, ms=3.5, ls="none")
            tails.plot(peak["max"], j + dy, color=s.color, marker="|", ms=5, ls="none")
    for ax in (tracking, tails):
        ax.set_ylim(3.55, -0.55)
        ax.set_yticks(range(len(FAMILIES)))
        ax.grid(axis="x")
    tracking.set_yticklabels(FAMILIES.values())
    tails.set_yticklabels([])
    tracking.set_xlabel("Mean episode RMSE (mm)")
    tails.set_xlabel("Peak P95 (symbol) to maximum (bar), mm")
    title(tracking, "b", "Family-specific tracking and peak errors")
    leg.legend(*tracking.get_legend_handles_labels(), ncols=4, loc="center", fontsize=6.8)
    return fig


def switching_and_guidance(plt, data):
    fig = plt.figure(figsize=(WIDTH, 5.2), layout="constrained")
    grids = fig.add_gridspec(4, 2, height_ratios=(1, 0.85, 0.12, 0.08))
    cte, xy, beta, progress = (fig.add_subplot(grids[i, j]) for i, j in ((0, 0), (0, 1), (1, 0), (1, 1)))
    legend, guidance_legend, direction_key = (fig.add_subplot(grids[item]) for item in ((2, 0), (2, 1), (3, 0)))
    for key in (legend, guidance_legend, direction_key):
        key.set_axis_off()
    traces = data["switching_traces"]
    protocol = traces["protocol"]
    switch_arms = ("dob_nmpc", "gp_dob_nmpc", "adaptive_gp_dob_nmpc", PRIOR, PROPOSED)
    for direction, alpha in zip(tuple(DIRECTIONS)[:2], (1, 0.55), strict=True):
        for arm in switch_arms:
            series = [r for r in traces["traces"] if r["arm"] == arm and r["direction"] == direction]
            times = series[0]["t_s"]
            mean_cte = np.average([r["cte_m"] for r in series], weights=[r["rollouts"] for r in series], axis=0)
            linestyle = "-" if alpha == 1 else "--"
            cte.plot(times, 1000 * mean_cte, color=SERIES[arm].color, lw=1.15, alpha=alpha, ls=linestyle,
                     label=name(arm) if alpha == 1 else None)
            if series[0]["beta_gp"][0] is not None:
                values = np.average([r["beta_gp"] for r in series], weights=[r["rollouts"] for r in series], axis=0)
                beta.plot(times, values, color=SERIES[arm].color, lw=1.15, alpha=alpha, ls=linestyle)
    for ax in (cte, beta):
        ax.axvline(protocol["switch_t_s"], color=MUTED, lw=0.8, ls=":")
        ax.grid(axis="y")
    cte.set_ylabel("Mean absolute CTE (mm)")
    cte.tick_params(labelbottom=False)
    beta.set(xlabel="Time (s)", ylabel=r"Mean trust $\beta_{\rm GP}$", ylim=(-0.035, 1.02))
    title(cte, "a", "Plant switching: tracking error")
    title(beta, "b", "Plant switching: adaptive gate")
    direction_key.plot([], [], color=MUTED, ls="-", label="In-Dist. to Sign-Rev.")
    direction_key.plot([], [], color=MUTED, ls="--", label="Sign-Rev. to In-Dist.")
    direction_key.legend(loc="center", ncols=2, fontsize=6.5)
    legend.legend(*cte.get_legend_handles_labels(), loc="center", ncols=3, fontsize=6.1, columnspacing=0.8)

    cases = data["stage1a_guidance"]["cases"]
    for mode, color, ls in (("monotonic", OKABE_ITO[0], "-"), ("discrete", OKABE_ITO[1], "--")):
        case = next(r for r in cases if (r["arm"], r["course"], r["profile"], r["mode"]) ==
                    (LOCKED, "figure8", "negative_combination", mode))
        trace = guidance_csv(data, case)
        if mode == "monotonic":
            xy.scatter([r["ref_x"] for r in trace], [r["ref_y"] for r in trace], s=1.5, color="#b8c3c9",
                       label="Reference projections")
        xy.plot([r["x"] for r in trace], [r["y"] for r in trace], color=color, lw=1.1, ls=ls, label=mode.capitalize())
        progress.plot([r["t_s"] for r in trace], [r["progress_m"] for r in trace], color=color, ls=ls,
                      label=f"{mode.capitalize()}: {case['jump_count']} jumps, {case['path_completion_pct']:.0f}% complete")
        if mode == "discrete":
            jumps = [r for r in trace if r["jump_flag"]]
            progress.scatter([r["t_s"] for r in jumps], [r["progress_m"] for r in jumps], marker="|", color=color, s=17)
    xy.set(xlabel="Easting (m)", ylabel="Northing (m)")
    xy.set_aspect("equal", adjustable="datalim")
    guidance_legend.legend(*xy.get_legend_handles_labels(), loc="center", ncols=3,
                           fontsize=6.5, columnspacing=0.8)
    title(xy, "c", "Figure-8 on sign-reversed hull")
    progress.set(xlabel="Time (s)", ylabel="Ordered progress (m)")
    progress.grid(axis="y")
    progress.legend(fontsize=6.5, loc="upper left")
    title(progress, "d", "Ordered progress through crossing")
    # The constraint solver can differ at the last floating-point digit across
    # draws. Freeze the visible geometry before the PDF backend emits commands.
    fig.canvas.draw()
    fig.set_layout_engine("none")
    for axis in fig.axes:
        axis.set_position(np.round(axis.get_position().bounds, 9))
    xy.set_xlim(np.round(xy.get_xlim(), 9))
    xy.set_ylim(np.round(xy.get_ylim(), 9))
    xy.set_aspect("equal", adjustable="box")
    return fig


def ros_sil(plt, data):
    fig = plt.figure(figsize=(WIDTH, 5.1), layout="constrained")
    grid = fig.add_gridspec(2, 2, height_ratios=(1, 0.92))
    ax, ci, timing = (fig.add_subplot(grid[item]) for item in ((0, 0), (0, 1), (1, slice(None))))
    doc = data["stage1b_ros2"]
    held = doc["heldout_144"]["scopes"]
    hair = {r["case"][-1]: r for r in doc["unseen_hairpin_4"]["runs"]}
    for j, arm in enumerate(ROS):
        values = [1000 * r["arms"][arm][RMSE] for r in held.values()] + [1000 * hair[arm][RMSE]]
        ax.plot(range(len(values)), values, color=SERIES[arm].color, ls="none", marker=SERIES[arm].marker,
                ms=4.5, label=name(arm))
    ax.set_xticks(range(5), ["In-Dist.", "Nominal", "Sign-Rev.", "Pooled", "Hairpin"], rotation=18, ha="right")
    ax.set_ylabel("Mean run RMSE (mm)")
    ax.grid(axis="y")
    ax.legend(fontsize=6.5, loc="upper right")
    title(ax, "a", "Live tracking")
    contrasts = ros_contrasts(data)
    shorthand = [(label.replace("Proposed (locked)", "Locked").replace("Analytic Prior", "Prior")
                  .replace("Adaptive GP-ESO", "Adaptive").replace("Static GP-ESO", "Static"), metrics)
                 for label, metrics in contrasts]
    for i, (_, r) in enumerate(shorthand):
        e = r["episode_cluster"]
        comparison(ci, 1000 * e["mean_diff"], i, 1000 * e["bootstrap_ci95_low"], 1000 * e["bootstrap_ci95_high"], OKABE_ITO[0])
    ci.set(yticks=np.arange(len(shorthand)), yticklabels=[label for label, _ in shorthand],
           xlabel="Paired RMSE change (mm)", ylim=(4.5, -0.5))
    ci.axvline(0, color=MUTED, lw=0.7, ls="--")
    ci.grid(axis="x")
    title(ci, "b", f"{shorthand[0][1]['episode_cluster']['n']}-cluster bootstrap (95% CI)")
    total = doc["total"]
    runs = [*doc["heldout_144"]["runs"], *doc["unseen_hairpin_4"]["runs"]]
    for field, label, color, ls in (
        ("solver_backend_ms", "Solver", OKABE_ITO[2], ":"),
        ("horizon_policy_ms", "Policy", OKABE_ITO[3], "-."),
        ("solver_plus_policy_ms", "Solver + policy", OKABE_ITO[0], "--"),
        ("freeze_to_publish_e2e_ms", "Freeze to publish", OKABE_ITO[1], "-"),
    ):
        values = np.sort(np.concatenate([r["latency_samples_ms"][field] for r in runs]))
        timing.step(values, np.arange(1, len(values)+1) / len(values), where="post", color=color, ls=ls, lw=1.35, label=label)
    raw = total["same_basis_rti"]["gp_local_approx_max_diff"]
    scaled = total["same_basis_rti"]["gp_local_approx_norm_diff"]
    timing.set(xlabel="Latency (ms)", ylabel="Empirical cumulative probability", ylim=(-0.02, 1.04))
    timing.grid()
    timing.legend(loc="center right", fontsize=6.7)
    timing.text(0.35, 0.64, f"Same-basis RTI residual P95 / max\nRaw {raw['p95']:.4g} / {raw['max']:.4g}"
                f"\nNormalized {scaled['p95']:.3f} / {scaled['max']:.3f}",
                transform=timing.transAxes, fontsize=7, va="bottom", bbox=dict(fc="white", ec="none", alpha=0.93))
    title(timing, "c", f"Latency across {total['timed_ticks']:,} solves, {total['deadline_150ms_misses']} deadline misses")
    return fig


def hardware(plt, data):
    fig = plt.figure(figsize=(WIDTH, 4.3), layout="constrained")
    spec = fig.add_gridspec(1, 2, width_ratios=(1.28, 1))
    left = spec[0].subgridspec(1, 2, width_ratios=(1, 0.62), wspace=0.08)
    ax, tail, attr = fig.add_subplot(left[0]), fig.add_subplot(left[1]), fig.add_subplot(spec[1])
    doc = data["wo06_hw"]["conditions"]
    labels = ["Ideal", "Asym. ±5%", "Asym. ±10%", "Lag 100 ms", "Lag 200 ms", "Odom. 200 ms", "Combined"]
    for i, condition in enumerate(HARDWARE):
        entry = doc[condition]
        proposed, prior = (entry["arms"][arm] for arm in (PROPOSED, PRIOR))
        delta = proposed["paired_vs_d12"]
        color = OKABE_ITO[0] if delta["ci95_mm"][1] < 0 else OKABE_ITO[1]
        comparison(ax, delta["mean_difference_mm"], i, *delta["ci95_mm"], color)
        p95 = proposed["episode_cross_track_max_mm"]["p95"] - prior["episode_cross_track_max_mm"]["p95"]
        tail.barh(i, p95, height=0.36, color=color)
    for sub in (ax, tail):
        sub.set_ylim(len(labels) - 0.55, -0.55)
        sub.set_yticks(range(len(labels)))
        sub.grid(axis="x")
        sub.axvline(0, color=MUTED, lw=0.8, ls="--")
    ax.set_yticklabels(labels)
    tail.set_yticklabels([])
    ax.set_xlabel("RMSE change (mm)")
    tail.set_xlabel("P95 change (mm)")
    title(ax, "a", "Hardware stress vs Analytic Prior")
    ax.text(0.02, -0.17, "Bars at left: 95% paired cluster CI", transform=ax.transAxes, fontsize=6.4)
    conditions = list(attribution_rows(data))
    for i, (_, original, mirror) in enumerate(conditions):
        for arm, mark, offset in ((PRIOR, "s", -0.14), (SEEDS[2], "o", 0.14)):
            if arm not in original:
                continue
            color = SERIES[arm].color
            orig = 1000 * original[arm]["metrics"][PEAK]
            mirrored = 1000 * mirror[arm]["metrics"][PEAK]
            y = i + offset
            attr.plot([orig, mirrored], [y, y], color=color, lw=1)
            attr.plot(mirrored, y, marker="|", ms=8, color=color, ls="none")
            attr.plot(orig, y, marker=mark, ms=3.5, color=color, ls="none",
                      label=("Prior" if arm == PRIOR else "Seed 3") if i == 0 else None)
    attr.axhline(5.5, color=LINE, lw=1.0)
    attr.set(yticks=np.arange(len(conditions)),
             yticklabels=["Ideal", "Asym. ±5%", "Lag 100 ms", "Odom. 200 ms", "Lag + odom.", "Combined",
                          "Mask Heading", "Mask Lateral", "Mask Yaw-Rate", "Mask Lead", "Mask All Residuals"],
             ylim=(len(conditions)-0.5, -0.5), xlabel="Peak CTE (mm)")
    attr.grid(axis="x")
    attr.legend(loc="upper right", fontsize=6.5)
    attr.text(0.96, 0.84, "Bar: mirrored", transform=attr.transAxes, ha="right", fontsize=6.5)
    for orient, condition in (("ep_53", "combined_hw"), ("ep_53_mirror", "combined_hw_swapped")):
        record = data["wo09a_attr"]
        prior = record["matrix"][orient][condition][PRIOR]["metrics"]
        masked = record["shaping_interventions"]["mask_all_residuals"][orient]["metrics"]
        require(prior == masked, "Masked residual run did not reproduce the Analytic Prior")
    attr.text(0.98, -0.17, "All residuals masked: same peak as Analytic Prior",
              transform=attr.transAxes, ha="right", fontsize=6.4)
    title(attr, "b", "Factors and residual masking")
    return fig


RENDERERS = (graphical_abstract, architecture, calibration, heldout, regimes_and_paired,
             unseen_generalization, switching_and_guidance, ros_sil, hardware)


def save_figures(plt, data, target):
    from matplotlib.text import Text

    plt.rcParams.update({
        "font.family": "DejaVu Sans", "font.size": 8, "axes.labelsize": 7.8, "axes.titlesize": 8.6,
        "xtick.labelsize": 7, "ytick.labelsize": 7, "legend.fontsize": 7, "legend.frameon": False,
        "axes.spines.top": False, "axes.spines.right": False, "axes.edgecolor": MUTED, "axes.linewidth": 0.6,
        "axes.labelcolor": INK, "text.color": INK, "xtick.color": INK, "ytick.color": INK,
        "grid.color": LINE, "grid.linewidth": 0.5, "axes.axisbelow": True,
        "pdf.fonttype": 42, "figure.dpi": 150, "savefig.facecolor": "white",
    })
    metadata = {"Creator": "Ocean Engineering publication assets", "CreationDate": None, "ModDate": None}
    for filename, render in zip(FIGURE_NAMES, RENDERERS, strict=True):
        fig = render(plt, data)
        try:
            fig.canvas.draw()
            for label in fig.findobj(Text):
                require_clean(label.get_text(), filename)
            pdf = target / f"{filename}.pdf"
            fig.savefig(pdf, metadata=metadata)
            require(not scan_pdf_for_codenames(pdf), f"Forbidden PDF terminology in {pdf}")
            fig.savefig(target / f"{filename}.png", dpi=DPI,
                        metadata={"Software": "Ocean Engineering publication assets"})
        finally:
            plt.close(fig)


def main():
    target = PAPER_DIR / "figures"
    target.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="mpl-", dir=target) as cache:
        os.environ["MPLCONFIGDIR"] = cache
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        save_figures(plt, load_frozen_sources(), target)
    print(f"Wrote {len(FIGURE_NAMES)} vector PDFs and {len(FIGURE_NAMES)} {DPI}-dpi PNGs")


if __name__ == "__main__":
    main()
