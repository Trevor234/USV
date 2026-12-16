"""Render nine deterministic vector PDF and 300-DPI PNG figures for Route B v10.1."""

from __future__ import annotations

import os
import sys
from tempfile import TemporaryDirectory

import numpy as np

from .style import (
    ADAPTIVE, ADAPTIVE_H, AGGR_BOX, ANCHOR, CORE_PLOT, DIRECTIONS, FAMILIES, HARDWARE,
    HELDOUT_ALL, HW_STIFF, LEGACY, LOCKED, MEAN_BOX, OKABE_ITO, PACKAGE_DIR, PAPER_DIR,
    PRIOR, PROFILES, PROPOSED, REF_RL, REGIMES, SAFE_BOX, SEEDS, SERIES, STATIC_GP,
    close, load_frozen_sources, name, paired_cluster_bootstrap, require, rows_for,
)
from .terminology_guard import require_clean, scan_pdf_for_codenames

WIDTH = 7.28
DPI = 300
INK = "#16232c"
MUTED = "#4e606b"
LINE = "#d4dce1"
LIGHT = "#f3f6f8"

FIGURE_NAMES = (
    "graphical_abstract",
    "fig1_architecture",
    "fig2_pareto_and_safety_box",
    "fig3_heldout_benchmark",
    "fig4_regimes_and_paired",
    "fig5_unseen_generalization",
    "fig6_switching_and_guidance",
    "fig7_ros2_sil_and_orin",
    "fig8_hardware_stress",
)


def panels(plt, height, *args, **kwargs):
    return plt.subplots(*args, figsize=(WIDTH, height), layout="constrained", **kwargs)


def title(ax, letter, label):
    ax.set_title(f"({letter})  {label}", loc="left", fontweight="bold", pad=6)


def framed(ax, xy, size, heading, details, *, accent=OKABE_ITO[0], font=7.3):
    from matplotlib.patches import FancyBboxPatch

    x, y = xy
    w, h = size
    patch = FancyBboxPatch(
        xy, w, h, boxstyle="round,pad=0.008,rounding_size=0.013",
        fc=LIGHT, ec=LINE, lw=0.7, zorder=2,
    )
    ax.add_patch(patch)
    ax.plot(
        [x + 0.012, x + 0.012], [y + 0.024, y + h - 0.024],
        color=accent, lw=2.2, solid_capstyle="round", zorder=3,
    )
    ax.text(x + 0.028, y + h - 0.045, heading, va="top", color=INK, fontsize=font + 0.8, weight="bold", zorder=4)
    ax.text(x + 0.028, y + h - 0.125, details, va="top", color=MUTED, fontsize=font, linespacing=1.32, zorder=4)


def arrow(ax, start, finish, *, bend=0.0):
    ax.annotate(
        "", xy=finish, xytext=start,
        arrowprops=dict(arrowstyle="-|>", lw=0.9, color=MUTED, shrinkA=0, shrinkB=0, connectionstyle=f"arc3,rad={bend}"),
        zorder=1,
    )


def canvas(plt, height):
    fig = plt.figure(figsize=(WIDTH, height))
    ax = fig.add_axes([0.025, 0.04, 0.95, 0.92], xlim=(0, 1), ylim=(0, 1))
    ax.set_axis_off()
    return fig, ax


def graphical_abstract(plt, data):
    fig, ax = canvas(plt, 2.85)
    p5 = data["phase5_summary"]
    h_d12 = p5["heldout648"]["paired_vs_d12"][PROPOSED]["mean_difference_mm"] if "mean_difference_mm" in p5["heldout648"]["paired_vs_d12"][PROPOSED] else p5["heldout648"]["paired_vs_d12"][PROPOSED]["mean_diff_mm"]
    h_bm = p5["heldout648"]["paired_vs_static_bmean"][PROPOSED]["mean_diff_mm"]
    u_d12 = p5["unseen108"]["paired_vs_d12"][PROPOSED]["mean_diff_mm"]
    u_bm = p5["unseen108"]["paired_vs_static_bmean"][PROPOSED]["mean_diff_mm"]
    lag200_bm = p5["wo6_hw"]["lag_200ms"]["paired_vs_static_bmean"][PROPOSED]["mean_diff_mm"]
    orin_p99 = data["orin_parity"]["seeds"]["routeb_v10_1_s101"]["benchmark_10k_us"]["full_pipeline"]["p99_us"]

    ax.text(0, 0.975, "Safe-box dynamic NMPC cost-weight modulation for USV path following",
            fontsize=12.4, weight="bold", va="top", color=INK)
    ax.text(0, 0.870, "Equivariant RL modulates positive-definite weights while preserving zero-error equilibrium and real-time safety",
            fontsize=8.3, color=MUTED, va="top")

    x_values = (0.01, 0.345, 0.68)
    sizes = (0.31, 0.375)
    framed(ax, (x_values[0], 0.405), sizes, "Estimate disturbances",
           r"Dual-hypothesis $H_0/H_1$ WF-ESO" "\n" r"Innovation GP trust gate $\beta_{\rm GP}$" "\nUniform ISS between resets",
           accent=OKABE_ITO[2])
    framed(ax, (x_values[1], 0.405), sizes, "Modulate cost weights",
           r"72-D $SE(2)$-invariant, $\mathbb{Z}_2$-even PPO" "\n" r"Certified box $(Q_{\rm ct}, Q_\psi, R_d, \rho_{\rm ESO})$" "\nSlew-limited; frozen analytic prior",
           accent=OKABE_ITO[0])
    framed(ax, (x_values[2], 0.405), sizes, "Solve decoupled NMPC",
           r"Independent path tangent $\chi_{\rm path}$" "\nZero codegen; immutable hull model\nx86-64 & embedded ARM64 C++",
           accent=OKABE_ITO[1])
    for left, right in zip(x_values, x_values[1:]):
        arrow(ax, (left + 0.312, 0.59), (right - 0.004, 0.59))

    ax.plot([0, 1], [0.335, 0.335], color=LINE)
    for x, label, value, explain, color in (
        (0.01, "HELD-OUT (648 CASES)", f"{h_d12:+.1f} mm", f"vs Prior (-33.1%); {h_bm:+.1f} mm\nvs Static Mean-Box (12/12)", OKABE_ITO[0]),
        (0.26, "UNSEEN CURVES (108)", f"{u_d12:+.1f} mm", f"vs Prior (-33.1%); {u_bm:+.1f} mm\nvs Static Mean-Box (12/12)", OKABE_ITO[0]),
        (0.51, "HARDWARE STRESS (5,040)", "7/7 & 6/7", f"Sig. vs Prior / Mean-Box\n{lag200_bm:+.1f} mm at 200 ms lag", OKABE_ITO[2]),
        (0.76, "x86 & ARM64 LIVE SIL", "148/148 + Orin", f"0 misses; {orin_p99:.1f} us ARM64\npolicy P99; 0.0 Z2 error", OKABE_ITO[1]),
    ):
        ax.text(x, 0.275, label, fontsize=6.4, color=MUTED, weight="bold", va="top")
        ax.text(x, 0.212, value, fontsize=12.6, color=color, weight="bold", va="top")
        ax.text(x, 0.105, explain, fontsize=6.5, color=MUTED, va="top")
    return fig


def architecture(plt, data):
    fig, ax = canvas(plt, 3.65)
    horizon = data["contract"]["N"]
    wb = data["policy_s101"]["weight_box"]
    boxes = [
        ((0.015, 0.675), (0.27, 0.275), "Parallel WF-ESOs",
         r"$H_0$ nominal dynamics" "\n" r"$H_1$ symmetrized GP increment" "\nDual-branch innovations", OKABE_ITO[2]),
        ((0.365, 0.675), (0.27, 0.275), "Innovation trust gate",
         r"Normalized contrast $\to \beta_{\rm GP}$" "\nBlends world-frame wrench\nFeeds frozen prior & actor", OKABE_ITO[2]),
        ((0.715, 0.675), (0.27, 0.275), "Equivariant weight actor",
         r"72-D $SE(2)$-invariant input" "\n" r"All-even $\mathbb{Z}_2$ reflection parity" "\n"
         rf"Slew guard $|\Delta a_w| \leq {wb['max_delta_action']:g}$", OKABE_ITO[0]),
        ((0.015, 0.275), (0.27, 0.275), "Route and sensors",
         r"Measured pose & velocities" "\n" r"Ordered monotonic progress" "\n" r"Geometric tangent $\chi_{\rm path}$", OKABE_ITO[6]),
        ((0.365, 0.275), (0.27, 0.275), "Frozen analytic prior",
         r"Crab + curvature heading" "\nDerived finite-diff yaw rate\nEquilibrium unshifted", OKABE_ITO[3]),
        ((0.715, 0.275), (0.27, 0.275), "Decoupled RTI-NMPC",
         rf"$N={horizon}$, positive-definite box" "\n" r"$Q_{\rm ct}, Q_\psi, R_{d,L}=R_{d,R}, \rho_{\rm ESO}$" "\nZero codegen; immutable hull", OKABE_ITO[1]),
    ]
    for xy, size, heading, details, color in boxes:
        framed(ax, xy, size, heading, details, accent=color)

    for start, end in (
        ((0.285, 0.81), (0.36, 0.81)),
        ((0.635, 0.81), (0.71, 0.81)),
        ((0.15, 0.55), (0.15, 0.67)),
        ((0.50, 0.675), (0.50, 0.555)),
        ((0.85, 0.675), (0.85, 0.555)),
        ((0.285, 0.405), (0.36, 0.405)),
        ((0.635, 0.405), (0.71, 0.405)),
    ):
        arrow(ax, start, end)

    ax.text(0.865, 0.615, "Bounded PD\ncost weights", fontsize=6.6, color=OKABE_ITO[0], weight="bold", va="center")
    ax.plot([0.15, 0.15, 0.79], [0.270, 0.195, 0.195], color=OKABE_ITO[6], lw=0.85)
    arrow(ax, (0.79, 0.195), (0.79, 0.270))
    ax.text(0.45, 0.206, r"Unmodified path tangent $\chi_{\rm path}$", ha="center", va="bottom", fontsize=7.0, color=MUTED)
    ax.plot([0.90, 0.90, 0.08], [0.270, 0.068, 0.068], color=MUTED, lw=0.85)
    arrow(ax, (0.08, 0.068), (0.08, 0.270))
    ax.text(0.14, 0.080, "Applied twin thrust -> 3-DOF vessel plant -> state measurements", fontsize=7.2, color=MUTED)
    ax.text(0.885, 0.125, "4-tick chattering & wave telemetry -> 72-D obs", ha="right", fontsize=7.1, color=OKABE_ITO[0], weight="bold")
    return fig


def pareto_and_safety_box(plt, data):
    fig, (ax, bx) = panels(plt, 3.25, 1, 2, gridspec_kw={"width_ratios": [1.05, 1.0]})
    g0 = data["gate0_pareto"]
    all_c = g0["all_configs"]

    ideals = np.array([c["by_hw"]["ideal"]["cte_mm"] for c in all_c])
    combs = np.array([c["by_hw"]["combined_hw"]["cte_mm"] for c in all_c])
    is_safe = np.array([c["by_hw"]["combined_hw"]["cte_mm"] <= 98.0 and c["by_hw"]["combined_hw"]["tv_n"] <= 1.15 for c in all_c])

    ax.scatter(ideals[~is_safe], combs[~is_safe], s=14, color="#c2ccd3", alpha=0.75, label="Unsafe / high-TV grid", zorder=2)
    ax.scatter(ideals[is_safe], combs[is_safe], s=18, color=OKABE_ITO[5], alpha=0.85, label="Safe weight region", zorder=3)

    marks = [
        (g0["d12_base"]["by_hw"]["ideal"]["cte_mm"], g0["d12_base"]["by_hw"]["combined_hw"]["cte_mm"], "Analytic Prior", OKABE_ITO[3], "^", (-12, 8)),
        (g0["w_static_safe"]["by_hw"]["ideal"]["cte_mm"], g0["w_static_safe"]["by_hw"]["combined_hw"]["cte_mm"], "Static Safe-Box", OKABE_ITO[2], "s", (6, -11)),
        (g0["w_static_aggr"]["by_hw"]["ideal"]["cte_mm"], g0["w_static_aggr"]["by_hw"]["combined_hw"]["cte_mm"], "Static Aggressive", OKABE_ITO[1], "X", (6, -4)),
        (g0["oracle_summary"]["ideal_mean_cte_mm"], g0["oracle_summary"]["combined_hw_mean_cte_mm"], "Per-slice Oracle", OKABE_ITO[0], "*", (6, -3)),
    ]
    for x, y, lbl, col, mk, dxy in marks:
        ax.scatter(x, y, s=62 if mk == "*" else 44, color=col, marker=mk, edgecolors="white", linewidths=0.5, zorder=5)
        ax.annotate(lbl, (x, y), xytext=dxy, textcoords="offset points", fontsize=6.4, color=INK, weight="bold")

    ax.set(xlabel="Calibration ideal CTE RMSE (mm)", ylabel="Calibration combined-stress RMSE (mm)")
    ax.grid()
    ax.legend(fontsize=6.3, loc="lower right")
    title(ax, "a", "Offline positive-definite weight grid (121 configs)")

    h648 = data["phase5_summary"]["heldout648"]["arms"]
    pts = [
        (SAFE_BOX, "Static Safe-Box", (-48, 6)),
        (MEAN_BOX, "Static Mean-Box", (6, -8)),
        (ANCHOR, "Static Anchor", (6, 4)),
        (HW_STIFF, "Static Stiff-D.", (-30, -11)),
        (AGGR_BOX, "Static Aggr.", (-46, 5)),
        (PROPOSED, "Proposed (3-seed)", (7, -10)),
    ]
    for arm, lbl, dxy in pts:
        r = h648[arm]
        s = SERIES[arm]
        bx.scatter(r["tv_mean_n"], r["cte_mean_mm"], s=52 if arm == PROPOSED else 36,
                   color=s.color, marker=s.marker, edgecolors="white", linewidths=0.5, zorder=4)
        bx.annotate(lbl, (r["tv_mean_n"], r["cte_mean_mm"]), xytext=dxy, textcoords="offset points",
                    fontsize=6.4, color=INK, weight="bold" if arm == PROPOSED else "normal")
    for arm in SEEDS:
        r = h648[arm]
        bx.scatter(r["tv_mean_n"], r["cte_mean_mm"], s=18, color=OKABE_ITO[0], alpha=0.45, zorder=3)

    bx.set(xlabel="Mean thrust total variation per step (N)", ylabel="Held-out 648 mean CTE RMSE (mm)",
           xlim=(1.08, 1.48), ylim=(67.5, 81.5))
    bx.grid()
    title(bx, "b", "Held-out accuracy vs thrust smoothness")

    inset = bx.inset_axes([0.55, 0.56, 0.41, 0.36])
    vals = [h648[a]["cte_mean_mm"] for a in SEEDS]
    inset.bar([1, 2, 3], vals, width=0.52, color=OKABE_ITO[0], alpha=0.85)
    inset.axhline(h648[ANCHOR]["cte_mean_mm"], color=OKABE_ITO[6], ls="--", lw=0.8)
    inset.set(xticks=[1, 2, 3], ylim=(69.5, 73.5), xlabel="Seed", title="3-seed RMSE (mm)")
    inset.tick_params(labelsize=5.8, length=2)
    inset.title.set_size(6.0)
    inset.xaxis.label.set_size(5.8)
    inset.grid(axis="y")
    return fig


def heldout(plt, data):
    fig = plt.figure(figsize=(WIDTH, 4.7), layout="constrained")
    spec = fig.add_gridspec(2, 3, width_ratios=(1.68, 1.0, 0.72), height_ratios=(1, 0.08))
    ax, tail, dur = (fig.add_subplot(spec[0, i]) for i in range(3))
    profile_legend = fig.add_subplot(spec[1, 0])
    peak_legend = fig.add_subplot(spec[1, 1:])
    for leg in (profile_legend, peak_legend):
        leg.set_axis_off()

    h648 = data["phase5_summary"]["heldout648"]
    v9_rows = data["v9_heldout_progress"]
    d2_rows = data["d2_progress"] + data["legacy_progress"]
    fields = ("pooled", "manifest", "nominal", "negative_combination")
    offsets = np.linspace(-0.28, 0.28, len(fields))

    for i, arm in enumerate(HELDOUT_ALL):
        if arm in LEGACY or arm == ADAPTIVE:
            src = d2_rows if arm in LEGACY else v9_rows
            src_key = ADAPTIVE_H if arm == ADAPTIVE else arm
            rows = [r for r in src if r.get("arm") == src_key]
            vals = [1000.0 * np.mean([r["cross_track_rmse_m"] for r in rows if f == "pooled" or r["profile"] == f]) for f in fields]
        else:
            vals = [
                h648["arms"][arm]["cte_mean_mm"] if f == "pooled" else h648["by_profile"][f][arm]["cte_mean_mm"]
                for f in fields
            ]
        for j, (f, v, off) in enumerate(zip(fields, vals, offsets, strict=True)):
            ax.plot(v, i + off, marker=("o", "s", "^", "D")[j], color=OKABE_ITO[j],
                    ms=3.6, ls="none", label=PROFILES[f] if i == 0 else None)

    ax.set(yticks=np.arange(len(HELDOUT_ALL)), yticklabels=[name(a) for a in HELDOUT_ALL],
           xlabel="Mean episode CTE RMSE (mm)", ylim=(len(HELDOUT_ALL) - 0.5, -0.5))
    ax.grid(axis="x")
    title(ax, "a", "Held-out tracking across 15 controllers")
    profile_legend.legend(*ax.get_legend_handles_labels(), loc="center", ncols=2, fontsize=6.6)

    group = (ADAPTIVE, PRIOR, REF_RL, MEAN_BOX, ANCHOR, PROPOSED)
    labels_short = ["Adaptive", "Prior", "Ref.-RL", "Mean-Box", "Anchor", "Proposed"]
    h_rows = data["heldout648_rows"]
    v9_doc = data["v9_heldout"]
    for i, arm in enumerate(group):
        if arm == ADAPTIVE:
            r = v9_doc["arms"][ADAPTIVE_H]
            vals = [r["episode_cross_track_max_mm"][k] for k in ("p95", "p99", "max")]
            d_s = r["corridor_exceedance"]["cte_exceed_s_030"]["mean_s"]
        else:
            s = h648["arms"][arm]
            arows = rows_for(h_rows, arm)
            p99 = float(np.percentile([1000.0 * r["cross_track_max_m"] for r in arows], 99))
            vals = [s["peak_p95_mm"], p99, s["peak_max_mm"]]
            d_s = s["exceed_030_s"]
        tail.plot(vals, [i] * 3, color=LINE, lw=1.1)
        for j, v in enumerate(vals):
            tail.plot(v, i, color=SERIES[arm].color, marker=("o", "|", "D")[j], ms=4.8, ls="none")
        dur.barh(i, d_s, height=0.38, color=SERIES[arm].color)

    for sub in (tail, dur):
        sub.set_ylim(len(group) - 0.5, -0.5)
        sub.set_yticks(np.arange(len(group)))
        sub.grid(axis="x")
    tail.set_yticklabels(labels_short)
    dur.set_yticklabels([])
    tail.set_xlabel("Peak CTE (mm)")
    dur.set_xlabel("Above 0.30 m (s)")
    for marker, lbl in zip(("o", "|", "D"), ("P95", "P99", "Max"), strict=True):
        tail.plot([], [], color=MUTED, marker=marker, ms=4.8, ls="none", label=lbl)
    peak_legend.legend(*tail.get_legend_handles_labels(), loc="center", ncols=3, fontsize=6.6)
    title(tail, "b", "Tail peaks & duration")
    return fig


def regimes_and_paired(plt, data):
    fig = plt.figure(figsize=(WIDTH, 3.45), layout="constrained")
    spec = fig.add_gridspec(2, 2, width_ratios=(1.15, 1.0), height_ratios=(1, 0.12))
    ax, ci = (fig.add_subplot(spec[0, col]) for col in range(2))
    leg = fig.add_subplot(spec[1, :])
    leg.set_axis_off()

    h648 = data["phase5_summary"]["heldout648"]
    for arm in CORE_PLOT:
        s = SERIES[arm]
        ys = [h648["by_regime"][rk][arm]["cte_mean_mm"] for rk in REGIMES]
        ax.plot(range(len(REGIMES)), ys, color=s.color, ls=s.linestyle, marker=s.marker, ms=3.8, lw=1.2, label=s.name)
    ax.set_xticks(range(len(REGIMES)), ["Undisturbed", "Mod. Wrench", "Strong Wrench", "Pos. Noise", "Nom. Comb.", "Harsh Comb."],
                  rotation=26, ha="right")
    ax.set_ylabel("Mean episode CTE RMSE (mm)")
    ax.grid(axis="y")
    title(ax, "a", "Disturbance and noise regimes")
    leg.legend(*ax.get_legend_handles_labels(), loc="center", ncols=5, fontsize=6.4, columnspacing=0.9)

    h_rows = data["heldout648_rows"]
    rb_rows = rows_for(h_rows, PROPOSED)
    ref_rows = rows_for(h_rows, REF_RL)
    pair_ref = paired_cluster_bootstrap(rb_rows, ref_rows)
    contrasts = [
        ("vs Analytic Prior", h648["paired_vs_d12"][PROPOSED], OKABE_ITO[3]),
        ("vs Ref.-Shaping RL", pair_ref, OKABE_ITO[4]),
        ("vs Static Safe-Box", h648["paired_vs_static_safe"][PROPOSED], OKABE_ITO[5]),
        ("vs Static Mean-Box", h648["paired_vs_static_bmean"][PROPOSED], OKABE_ITO[2]),
        ("vs Static Anchor", h648["paired_vs_static_v10_1_anchor"][PROPOSED], OKABE_ITO[0]),
    ]
    for idx, (lbl, row, col) in enumerate(contrasts):
        ci.plot([row["ci95_lo_mm"], row["ci95_hi_mm"]], [idx, idx], color=col, lw=1.6, solid_capstyle="round")
        ci.plot(row["mean_diff_mm"], idx, marker="o", color=col, ms=4.5, ls="none", zorder=3)
        ci.text(row["ci95_hi_mm"] + 0.8, idx, f"{row['mean_diff_mm']:+.2f}", va="center", fontsize=6.3, color=INK)
    ci.axvline(0.0, ls="--", color=MUTED, lw=0.8)
    ci.set(yticks=range(len(contrasts)), yticklabels=[c[0] for c in contrasts],
           xlabel="Proposed minus comparator RMSE (mm)", ylim=(len(contrasts) - 0.5, -0.5), xlim=(-42, 7.5))
    ci.grid(axis="x")
    title(ci, "b", "12-cluster paired contrasts (95% CI)")
    return fig


def unseen_generalization(plt, data):
    learning_dir = str(PACKAGE_DIR.parent)
    if learning_dir not in sys.path:
        sys.path.insert(0, learning_dir)
    from eval_v9_unseen_acceptance import ROUTES, build_reference, validate_reference

    fig = plt.figure(figsize=(WIDTH, 4.9), layout="constrained")
    spec = fig.add_gridspec(2, 1, height_ratios=(0.86, 1.08))
    header = spec[0].subgridspec(2, 4, height_ratios=(0.10, 1))
    top = fig.add_subplot(header[0, :])
    top.axis("off")
    top.text(0, 0.5, "(a)  Unseen high-curvature reference trajectories and minimum turning radii", weight="bold", va="center")
    variants = ("-", "--", ":")
    stored = {item["route"]: item for item in data["v9_unseen"]["reference_geometry"]}
    for idx, (family, label) in enumerate(FAMILIES.items()):
        ax = fig.add_subplot(header[1, idx])
        radii = []
        for route in [r for r in ROUTES if r.family == family]:
            path = build_reference(route).path_rows[: route.ticks + 1, :2]
            radius = stored[route.name]["minimum_radius_m"]
            close(validate_reference(route)["minimum_radius_m"], radius, "Reference turning radius")
            radii.append(radius)
            ax.plot(*path.T, color=OKABE_ITO[route.variant], ls=variants[route.variant], lw=1.0)
        ax.set_title(label, fontsize=7.0)
        ax.set_xlabel(f"Easting (m)\nMin. R: {min(radii):.2f}-{max(radii):.2f} m")
        ax.set_aspect("equal", adjustable="datalim")
        ax.tick_params(labelsize=6.0)
        if idx == 0:
            ax.set_ylabel("Northing (m)")
        ax.grid()

    bottom = spec[1].subgridspec(2, 2, height_ratios=(1, 0.14))
    tracking, tails = (fig.add_subplot(bottom[0, i]) for i in range(2))
    leg = fig.add_subplot(bottom[1, :])
    leg.set_axis_off()
    u108 = data["phase5_summary"]["unseen108"]["by_family"]
    offset = np.linspace(-0.28, 0.28, len(CORE_PLOT))
    for j, family in enumerate(FAMILIES):
        for arm, dy in zip(CORE_PLOT, offset, strict=True):
            r = u108[family][arm]
            s = SERIES[arm]
            tracking.plot(r["cte_mean_mm"], j + dy, color=s.color, marker=s.marker, ms=4.2, ls="none", label=s.name if j == 0 else None)
            tails.plot([r["peak_p95_mm"], r["peak_max_mm"]], [j + dy] * 2, color=s.color, lw=0.9)
            tails.plot(r["peak_p95_mm"], j + dy, color=s.color, marker=s.marker, ms=3.8, ls="none")
            tails.plot(r["peak_max_mm"], j + dy, color=s.color, marker="|", ms=5.2, ls="none")

    for sub in (tracking, tails):
        sub.set_ylim(3.55, -0.55)
        sub.set_yticks(range(len(FAMILIES)))
        sub.grid(axis="x")
    tracking.set_yticklabels(list(FAMILIES.values()))
    tails.set_yticklabels([])
    tracking.set_xlabel("Mean episode CTE RMSE (mm)")
    tails.set_xlabel("Peak P95 (symbol) to maximum (bar), mm")
    title(tracking, "b", "Family-specific unseen tracking and peak CTE")
    leg.legend(*tracking.get_legend_handles_labels(), ncols=5, loc="center", fontsize=6.4, columnspacing=0.8)
    return fig


def switching_and_guidance(plt, data):
    fig, (ax, bx) = panels(plt, 3.45, 1, 2, gridspec_kw={"width_ratios": [1.08, 1.0]})
    e1 = data["phase5_summary"]["e1_switch"]
    arms = (PRIOR, REF_RL, SAFE_BOX, MEAN_BOX, ANCHOR, PROPOSED)
    x = np.arange(len(arms))
    w = 0.28
    fwd = [e1["by_direction"]["manifest -> negative_combination"][a]["post_cte_mm"] for a in arms]
    rev = [e1["by_direction"]["negative_combination -> manifest"][a]["post_cte_mm"] for a in arms]
    ax.bar(x - w / 2, fwd, width=w, color=OKABE_ITO[0], alpha=0.88, label="Forward (In-Dist. -> Sign-Rev.)")
    ax.bar(x + w / 2, rev, width=w, color=OKABE_ITO[2], alpha=0.85, label="Reverse (Sign-Rev. -> In-Dist.)")
    for xi, f, r in zip(x, fwd, rev, strict=True):
        ax.text(xi - w / 2, f + 1.4, f"{f:.1f}", ha="center", va="bottom", fontsize=5.8, color=INK)
        ax.text(xi + w / 2, r + 1.4, f"{r:.1f}", ha="center", va="bottom", fontsize=5.8, color=INK)
    ax.set_xticks(x, ["Prior", "Ref.-RL", "Safe-Box", "Mean-Box", "Anchor", "Proposed"], rotation=20, ha="right")
    ax.set(ylabel="Post-switch CTE RMSE (mm)", ylim=(0, 122))
    ax.grid(axis="y")
    ax.legend(fontsize=6.4, loc="upper right")
    title(ax, "a", "Online plant switching (720 runs, 216/216 recovered)")

    e2 = data["phase5_summary"]["e2_crossing"]["monotonic_summary"]
    arms_e2 = (PRIOR, REF_RL, SAFE_BOX, MEAN_BOX, ANCHOR, HW_STIFF, AGGR_BOX, PROPOSED)
    y = np.arange(len(arms_e2))
    rmses = [e2[a]["cte_mean_mm"] for a in arms_e2]
    peaks = [e2[a]["peak_max_mm"] for a in arms_e2]
    colors = [SERIES[a].color for a in arms_e2]
    bx.barh(y, rmses, height=0.52, color=colors, alpha=0.88)
    for yi, rv, pv in zip(y, rmses, peaks, strict=True):
        bx.text(rv + 1.5, yi, f"{rv:.1f} (max {pv:.0f})", va="center", fontsize=6.0, color=INK)
    bx.set_yticks(y, [name(a).replace("Proposed (Dynamic Weights)", "Proposed") for a in arms_e2])
    bx.set(xlabel="Monotonic crossing mean CTE RMSE (mm)", ylim=(len(arms_e2) - 0.5, -0.5), xlim=(0, 165))
    bx.grid(axis="x")
    title(bx, "b", "Self-intersecting crossing (0 jumps)")
    return fig


def ros2_sil_and_orin(plt, data):
    fig, ((ax, bx), (cx, dx)) = panels(plt, 4.75, 2, 2)

    # Panel (a): x86-64 live ROS 2 SIL held-out 36 & Hairpin
    v9_h = data["v9_ros2"]["heldout_144"]["scopes"]["pooled"]["arms"]
    v9_hair = {r["case"][-1]: r for r in data["v9_ros2"]["unseen_hairpin_4"]["runs"]}
    s_h = data["ros2_sil_x86"]["summary"]["heldout_36_by_arm"]
    s_hair = data["ros2_sil_x86"]["summary"]["hairpin_by_arm"]
    labels = ["Static GP", "Adaptive", "Prior", "Ref.-RL", "Anchor", "Proposed"]
    held_vals = [
        1000 * v9_h[STATIC_GP]["cross_track_rmse_m"],
        1000 * v9_h[ADAPTIVE]["cross_track_rmse_m"],
        1000 * v9_h[PRIOR]["cross_track_rmse_m"],
        1000 * v9_h[REF_RL]["cross_track_rmse_m"],
        s_h[ANCHOR]["cte_mean_mm"],
        s_h[PROPOSED]["cte_mean_mm"],
    ]
    hair_vals = [
        1000 * v9_hair[STATIC_GP]["cross_track_rmse_m"],
        1000 * v9_hair[ADAPTIVE]["cross_track_rmse_m"],
        1000 * v9_hair[PRIOR]["cross_track_rmse_m"],
        1000 * v9_hair[REF_RL]["cross_track_rmse_m"],
        s_hair[ANCHOR]["cte_mean_mm"],
        s_hair[PROPOSED]["cte_mean_mm"],
    ]
    x = np.arange(len(labels))
    w = 0.34
    ax.bar(x - w / 2, held_vals, width=w, color=OKABE_ITO[0], alpha=0.88, label="Held-out (36 cases)")
    ax.bar(x + w / 2, hair_vals, width=w, color=OKABE_ITO[2], alpha=0.85, label="Unseen Hairpin")
    for xi, hv, uv in zip(x, held_vals, hair_vals, strict=True):
        ax.text(xi - w / 2, hv + 1.2, f"{hv:.1f}", ha="center", va="bottom", fontsize=5.6)
        ax.text(xi + w / 2, uv + 1.2, f"{uv:.1f}", ha="center", va="bottom", fontsize=5.6)
    ax.set_xticks(x, labels, rotation=22, ha="right")
    ax.set(ylabel="Live ROS 2 SIL CTE RMSE (mm)", ylim=(0, 92))
    ax.grid(axis="y")
    ax.legend(fontsize=6.3, loc="upper right")
    title(ax, "a", "Live x86-64 ROS 2 Jazzy SIL (148/148 pass)")

    # Panel (b): Live ARM64 (Jetson Orin) Hairpin U-Turn online weight modulation trace
    jobs = [r for r in data["orin_hairpin_reg"] if r.get("type") == "job"]
    t_s = np.arange(len(jobs)) * 0.2
    q_ct = np.array([j["job"]["horizon_action"]["q_ct"] for j in jobs])
    q_psi = np.array([j["job"]["horizon_action"]["q_psi"] for j in jobs])
    rd = np.array([j["job"]["horizon_action"]["rd"] for j in jobs])
    rho = np.array([j["job"]["horizon_action"]["rho_eso"] for j in jobs])

    l1 = bx.plot(t_s, q_ct, color=OKABE_ITO[0], lw=1.2, label=r"$Q_{\rm ct}$ (left)")
    bx.set(xlabel="Time (s)", ylabel=r"Lateral weight $Q_{\rm ct}$", ylim=(480, 740))
    bx.grid(axis="y")
    bx2 = bx.twinx()
    bx2.spines["right"].set_visible(True)
    bx2.spines["right"].set_color(MUTED)
    l2 = bx2.plot(t_s, q_psi, color=OKABE_ITO[1], lw=1.05, ls="--", label=r"$Q_\psi$ (right)")
    l3 = bx2.plot(t_s, rd * 10.0, color=OKABE_ITO[2], lw=1.05, ls="-.", label=r"$10\,R_d$ (right)")
    bx2.set_ylabel(r"$Q_\psi$ and $10\,R_d$", color=MUTED)
    bx2.set_ylim(6, 28)
    bx2.tick_params(labelsize=6.6)
    lines_all = l1 + l2 + l3
    bx.legend(lines_all, [l.get_label() for l in lines_all], fontsize=6.0, loc="lower right", ncols=3, columnspacing=0.6)
    title(bx, "b", "ARM64 online weight modulation")

    # Panel (c): Cross-architecture real-time latency comparison (x86-64 vs ARM64)
    x86_cases = data["ros2_sil_x86"]["cases"]
    x86_solve_p95 = max(c["solver_backend_ms"]["p95"] for c in x86_cases)
    x86_e2e_p95 = max(c["freeze_to_publish_e2e_ms"]["p95"] for c in x86_cases)
    x86_e2e_max = max(c["freeze_to_publish_e2e_ms"]["max"] for c in x86_cases)
    orin_cases = data["orin_live_sil"]["cases"]
    orin_solve_p95 = max(c["solver_ms_p95"] for c in orin_cases)
    orin_e2e_p95 = max(c["e2e_ms_p95"] for c in orin_cases)
    orin_e2e_max = max(c["e2e_ms_max"] for c in orin_cases)
    osh_l = data["orin_shadow"]["arms"]["L"]

    cats = ["x86-64 SIL\nSolve P95", "x86-64 SIL\nE2E P95/Max", "ARM64 Shadow\nSolve P99", "ARM64 SIL\nSolve P95", "ARM64 SIL\nE2E P95/Max"]
    vals_p = [x86_solve_p95, x86_e2e_p95, osh_l["solve_ms_p99"], orin_solve_p95, orin_e2e_p95]
    vals_m = [x86_solve_p95, x86_e2e_max, osh_l["solve_ms_max"], orin_cases[1]["solver_ms_max"], orin_e2e_max]
    y_pos = np.arange(len(cats))
    cx.barh(y_pos, vals_p, height=0.48, color=[OKABE_ITO[0], OKABE_ITO[0], OKABE_ITO[2], OKABE_ITO[1], OKABE_ITO[1]], alpha=0.86, label="P95 / P99")
    cx.scatter(vals_m, y_pos, marker="D", color=INK, s=18, zorder=4, label="Max")
    for yi, vp, vm in zip(y_pos, vals_p, vals_m, strict=True):
        cx.text(vm + 0.14, yi, f"{vp:.2f} / {vm:.2f} ms", va="center", fontsize=6.0, color=INK)
    cx.set_yticks(y_pos, cats)
    cx.set(xlabel="Latency (ms; deadline 150 ms, period 200 ms)", ylim=(len(cats) - 0.5, -0.5), xlim=(0, 7.6))
    cx.grid(axis="x")
    cx.legend(fontsize=6.2, loc="upper right")
    title(cx, "c", "x86-64 vs ARM64 real-time latency")

    # Panel (d): Live embedded ARM64 Hairpin U-Turn XY trajectory
    plant_states = [r["state"] for r in data["orin_hairpin_plant"] if r.get("type") == "plant_sensors"]
    px = np.array([s[0] for s in plant_states])
    py = np.array([s[1] for s in plant_states])
    # Extract reference target coordinates from first stage of each job
    ref_x = np.array([j["job"]["reference"][0] for j in jobs])
    ref_y = np.array([j["job"]["reference"][1] for j in jobs])
    dx.plot(ref_x, ref_y, color=MUTED, ls="--", lw=1.1, label="Reference route")
    dx.plot(px, py, color=OKABE_ITO[0], lw=1.35, label="ARM64 live ROS 2 SIL")
    dx.scatter(px[0], py[0], color=OKABE_ITO[2], s=26, zorder=4, label="Start")
    ox_h = data["orin_cross_audit"]["orin_sil_hairpin_uturn_v2_nominal"]
    dx.text(0.04, 0.94, f"RMSE: {ox_h['cte_mm']:.2f} mm\nPeak: {ox_h['peak_max_mm']:.1f} mm\nTV: {ox_h['tv_n']:.3f} N",
            transform=dx.transAxes, va="top", fontsize=6.3, bbox=dict(boxstyle="round,pad=0.25", fc=LIGHT, ec=LINE, lw=0.6))
    dx.set(xlabel="Easting (m)", ylabel="Northing (m)")
    dx.set_aspect("equal", adjustable="datalim")
    dx.grid()
    dx.legend(fontsize=6.0, loc="lower right")
    title(dx, "d", "ARM64 live Hairpin tracking")
    return fig


def hardware_stress(plt, data):
    fig, (ax, bx) = panels(plt, 3.55, 1, 2, gridspec_kw={"width_ratios": [1.18, 1.0]})
    hw = data["phase5_summary"]["wo6_hw"]
    conds = list(HARDWARE.keys())
    labels = [HARDWARE[c] for c in conds]

    y = np.arange(len(conds))
    for i, c in enumerate(conds):
        p_d12 = hw[c]["paired_vs_d12"][PROPOSED]
        p_bm = hw[c]["paired_vs_static_bmean"][PROPOSED]
        ax.plot([p_d12["ci95_lo_mm"], p_d12["ci95_hi_mm"]], [i - 0.16, i - 0.16], color=OKABE_ITO[3], lw=1.5, solid_capstyle="round")
        ax.plot(p_d12["mean_diff_mm"], i - 0.16, marker="o", color=OKABE_ITO[3], ms=4.2, label="vs Analytic Prior (7/7 sig.)" if i == 0 else None)
        ax.plot([p_bm["ci95_lo_mm"], p_bm["ci95_hi_mm"]], [i + 0.16, i + 0.16], color=OKABE_ITO[0], lw=1.5, solid_capstyle="round")
        ax.plot(p_bm["mean_diff_mm"], i + 0.16, marker="s", color=OKABE_ITO[0], ms=4.0, label="vs Static Mean-Box (6/7 sig.)" if i == 0 else None)

    ax.axvline(0.0, ls="--", color=MUTED, lw=0.85)
    ax.set(yticks=y, yticklabels=labels, xlabel="Paired 12-cluster RMSE change (mm, 95% CI)", ylim=(len(conds) - 0.5, -0.5), xlim=(-72, 24))
    ax.grid(axis="x")
    ax.legend(fontsize=6.3, loc="upper left")
    title(ax, "a", "Hardware non-ideality contrasts (5,040 runs)")

    comb = hw["combined_hw"]["arms"]
    arms_c = (PRIOR, REF_RL, MEAN_BOX, ANCHOR, AGGR_BOX, PROPOSED)
    xc = np.arange(len(arms_c))
    w = 0.34
    means_c = [comb[a]["cte_mean_mm"] for a in arms_c]
    meds_c = [comb[a]["cte_median_mm"] for a in arms_c]
    bx.bar(xc - w / 2, means_c, width=w, color=[SERIES[a].color for a in arms_c], alpha=0.88, label="Mean RMSE")
    bx.bar(xc + w / 2, meds_c, width=w, color=[SERIES[a].color for a in arms_c], alpha=0.40, hatch="//", edgecolor=INK, lw=0.4, label="Median RMSE")
    for xi, mv, md in zip(xc, means_c, meds_c, strict=True):
        bx.text(xi - w / 2, mv + 2.2, f"{mv:.0f}", ha="center", va="bottom", fontsize=5.8)
        bx.text(xi + w / 2, md + 2.2, f"{md:.0f}", ha="center", va="bottom", fontsize=5.8)
    bx.set_xticks(xc, ["Prior", "Ref.-RL", "Mean-Box", "Anchor", "Aggr.", "Proposed"], rotation=22, ha="right")
    bx.set(ylabel="Combined-stress CTE RMSE (mm)", ylim=(0, 205))
    bx.grid(axis="y")
    bx.legend(fontsize=6.3, loc="upper right")
    title(bx, "b", "Combined stress: mean vs median")
    return fig


RENDERERS = (
    graphical_abstract,
    architecture,
    pareto_and_safety_box,
    heldout,
    regimes_and_paired,
    unseen_generalization,
    switching_and_guidance,
    ros2_sil_and_orin,
    hardware_stress,
)


def save_figures(plt, data, target):
    from matplotlib.text import Text

    plt.rcParams.update({
        "font.family": "DejaVu Sans", "font.size": 8, "axes.labelsize": 7.7, "axes.titlesize": 8.4,
        "xtick.labelsize": 6.8, "ytick.labelsize": 6.8, "legend.fontsize": 6.8, "legend.frameon": False,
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
            fig.savefig(
                target / f"{filename}.png", dpi=DPI,
                metadata={"Software": "Ocean Engineering publication assets"},
            )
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
    print(f"Wrote {len(FIGURE_NAMES)} vector PDFs and {len(FIGURE_NAMES)} {DPI}-dpi PNGs to {target}")


if __name__ == "__main__":
    main()
