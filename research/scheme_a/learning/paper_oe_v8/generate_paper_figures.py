"""Render the nine Ocean Engineering v8 figures from frozen evidence."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import numpy as np
from matplotlib import use

use("Agg")

import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
from matplotlib.patches import Ellipse, FancyArrowPatch, FancyBboxPatch
from matplotlib.ticker import FixedLocator, FormatStrFormatter, MaxNLocator, NullLocator, ScalarFormatter
from PIL import Image

from closed_loop_metrics import load_jsonl, load_xy_psi_t, sha256_file
from ppo_proposal_node import DEFAULT_LOOKAHEAD, OBS_CONTRACT_VERSION, reference_arcs_and_curvature

if __package__:
    from .build_paper_tables import CORE_ARMS
    from .style import (
        BASELINE, DOUBLE_COL_W, ENSEMBLE, GATE3_DIR, NO_GATE, OKABE_ITO, PAPER_DIR,
        SERIES_STYLES, SMOOTH, apply_oe_style, load_frozen_sources,
    )
else:
    from paper_oe_v8.build_paper_tables import CORE_ARMS
    from paper_oe_v8.style import (
        BASELINE, DOUBLE_COL_W, ENSEMBLE, GATE3_DIR, NO_GATE, OKABE_ITO, PAPER_DIR,
        SERIES_STYLES, SMOOTH, apply_oe_style, load_frozen_sources,
    )

DPI = 300
GA_SIZE = (10.0, 4.0)
INK = "#182630"
MUTED = "#4F5D68"
RULE = "#DCE3E7"
BLUE = OKABE_ITO["blue"]
GREEN = OKABE_ITO["bluish_green"]
GOLD = "#B8860B"
AMBER = OKABE_ITO["orange"]
RED = OKABE_ITO["vermilion"]
CTE = "cross_track_rmse_m"
RAW = "energy_per_meter"
NORM = "energy_per_meter_speed_norm"
TV = "tv_per_step"
SURGE = "signed_surge_error_mps"
PROGRESS = "along_track_progress_m"
EFFORT_UNIT = "N² s/m"
LATENCY_KEYS = ("solver_backend_ms", "freeze_to_publish_e2e_ms")
ROS_ARMS = (BASELINE, NO_GATE, SMOOTH)
CASE_MODES = ("global", "monotonic")
CASE_NAMES = ("figure8", "survey_line")


def finite(values, name):
    data = np.asarray(values, dtype=float)
    if data.size == 0 or not np.isfinite(data).all():
        raise ValueError(f"{name}: expected nonempty finite data")
    return data


def metric(rows, key, scale=1):
    return finite([row[key] for row in rows], key) * scale


def panel(ax, letter, title):
    ax.set_title(f"({letter})  {title}", loc="left", color=INK, fontweight="bold", pad=8)


def plain_canvas(fig, rect=(0, 0, 1, 1)):
    ax = fig.add_axes(rect)
    ax.set(xlim=(0, 1), ylim=(0, 1))
    ax.set_axis_off()
    return ax


def card(ax, x, y, width, height, face="white", edge=RULE, *, dashed=False):
    box = FancyBboxPatch(
        (x, y), width, height, boxstyle="round,pad=0,rounding_size=0.014",
        facecolor=face, edgecolor=edge, linewidth=0.95, linestyle="--" if dashed else "-",
    )
    ax.add_patch(box)


def arrow(ax, start, end, color=MUTED, *, dashed=False):
    ax.add_patch(FancyArrowPatch(
        start, end, arrowstyle="-|>", mutation_scale=9, shrinkA=0, shrinkB=0,
        linewidth=1.05, linestyle="--" if dashed else "-", color=color,
    ))


def text(ax, x, y, label, *, size=9, color=INK, bold=False, **kwargs):
    return ax.text(x, y, label, fontsize=size, color=color,
                   fontweight="bold" if bold else "normal", **kwargs)


def series_style(arm):
    spec = SERIES_STYLES[arm]
    return {
        "color": GOLD if arm == ENSEMBLE else spec.color, "marker": spec.marker,
        "linestyle": spec.linestyle, "label": spec.name,
    }


def graphical_abstract(source):
    suite = source["suite_ab"]
    solver = suite["solver_verification"]
    n = solver["nmpc_runs"]
    feasible = n - len(solver["infeasible_runs"])
    stats = suite["paired"]["Pooled"][SMOOTH][BASELINE]
    cte = stats[CTE]["mean_diff"] * 1000
    raw = stats[RAW]["mean_diff"]
    tv = stats[TV]["mean_diff"]
    ros = source["ros2"]["total"]
    modes = source["case_study"]["cases"]["figure8"]
    jumps = [modes[mode]["jump_count"] for mode in CASE_MODES]
    finite([feasible / n, cte, raw, tv, ros[LATENCY_KEYS[0]]["mean"]], "graphical abstract")

    fig = plt.figure(figsize=GA_SIZE)
    ax = plain_canvas(fig)
    columns = (
        (0.024, 0.250, "Marine operating challenges", BLUE, "#F4F8FB"),
        (0.305, 0.371, "GP–ESO–NMPC + Equivariant PPO", GREEN, "#F1F8F6"),
        (0.707, 0.274, "Verified evidence", GOLD, "#FBF8EF"),
    )
    for x, width, title, color, face in columns:
        card(ax, x, .066, width, .866, face)
        ax.plot([x + .016, x + width - .016], [.779, .779], color=color, lw=1.6)
        text(ax, x + .015, .863 if color == GREEN else .844, title,
             size=9.8 if color == BLUE else 10.3, bold=True, va="center")
    text(ax, .320, .815, "Safety-isolated execution", size=8.6, color=MUTED, va="center")
    arrow(ax, (.277, .50), (.301, .50), BLUE)
    arrow(ax, (.679, .50), (.703, .50), GREEN)

    challenges = (
        ("Hydrodynamic mismatch", "Uncertain vessel dynamics"),
        ("Wind, waves and current", "World-frame wrench"),
        ("RTK / IMU noise", "Perturbed navigation state"),
        ("Crossing paths", "Ambiguous nearest-path index"),
    )
    for y, (label, detail) in zip((.684, .531, .378, .225), challenges, strict=True):
        ax.scatter(.048, y, s=25, facecolor=BLUE, edgecolor="none")
        text(ax, .066, y, label, bold=True, size=10, va="center")
        text(ax, .066, y - .062, detail, color=MUTED, size=8.7, va="center")

    stages = (
        ("5 Hz regulator", r"WF-ESO, $\mathbb{Z}_2$-GP, $C^1$ OOD taper and smooth_c1 gate"),
        ("acados lag–contouring NMPC", "Drag feedforward with hard thrust and slew bounds"),
        ("Asynchronous, read-only PPO", r"Thrust preference only, with $\lambda_{\pi}\to 0$ fallback"),
    )
    for y, (label, detail) in zip((.670, .465, .260), stages, strict=True):
        card(ax, .322, y - .104, .337, .153, "white")
        text(ax, .334, y + .004, label, bold=True, size=10, va="center")
        text(ax, .334, y - .053, detail, color=MUTED, size=8.9, va="center")

    badges = (
        (f"{feasible / n:.0%} feasible  ·  {feasible:,}/{n:,}", "Frozen simulation NMPC runs", 8.15),
        (f"{cte:+.3f} mm CTE · {raw:+.2f} {EFFORT_UNIT}",
         f"{tv:+.4f} N TV/step  ·  vs GP+DOB-NMPC", 8.15),
        (f"{ros['all_passed']}/{ros['planned']} ROS 2 passes",
         f"{ros[LATENCY_KEYS[0]]['mean']:.3f} ms mean solve · "
         f"{ros['deadline_150ms_misses']} deadline misses", 7.65),
        (f"{jumps[0]} → {jumps[1]} index jumps", "Figure-8 course with monotonic search", 8.15),
    )
    for y, (label, detail, size) in zip((.687, .532, .377, .222), badges, strict=True):
        card(ax, .721, y - .084, .246, .128, "white")
        text(ax, .731, y, label, size=9.5, bold=True, va="center")
        text(ax, .731, y - .049, detail, color=MUTED, size=size, va="center")
    return fig


def fig1_architecture(source):
    fig = plt.figure(figsize=(DOUBLE_COL_W, 4.12))
    ax = plain_canvas(fig)
    contract, eso = source["contract"], source["wf_eso"]
    hz = 1 / contract["dt"]
    deadline = contract["deadline_ns"] / 1e6
    card(ax, .029, .424, .425, .450, "#F1F8F6")
    card(ax, .592, .424, .379, .450, "#F4F8FB")
    text(ax, .049, .817, f"Regulator  ·  {hz:g} Hz", size=12, bold=True, va="center")
    text(ax, .612, .817, "acados SQP-RTI worker", size=11.6, bold=True, va="center")
    reg = (
        "Admit RTK/IMU and the executed thrust anchor",
        "Predict one tick ahead with RK4",
        f"Update WF-ESO  ({eso['dob_pole_force']:.2f}, {eso['dob_pole_moment']:.2f})",
        r"Single-pass $\mathbb{Z}_2$-GP and $C^1$ OOD weight",
        "Apply smooth_c1 gate and admit candidate",
    )
    worker = (
        f"Solve against the {deadline:g} ms deadline",
        r"$p_{\mathrm{global}}\in\mathbb{R}^{31}$  ·  frozen OCP parameters",
        "Lag–contouring and drag-FF OCP",
        f"Thrust bounds  [{contract['command_min_n']:g}, {contract['command_max_n']:g}] N",
        f"Slew limit  {contract['backend_rate_n_s']:g} N/s per thruster",
    )
    for x, texts in ((.049, reg), (.612, worker)):
        for y, label in zip((.735, .678, .621, .564, .507), texts, strict=True):
            text(ax, x, y, label, size=8.6, va="center")
    arrow(ax, (.458, .703), (.588, .703), BLUE)
    arrow(ax, (.588, .570), (.458, .570), BLUE)
    text(ax, .523, .727, "Frozen job", size=8, ha="center", va="bottom")
    text(ax, .523, .546, "Candidate", size=8, ha="center", va="top")

    card(ax, .029, .065, .543, .231, "#FAF8F1", GOLD, dashed=True)
    text(ax, .049, .251, "ProposalEngine", size=11, bold=True, va="center")
    text(ax, .049, .197, "Asynchronous read-only policy  ·  thrust preference only", size=8.6, va="center")
    text(ax, .049, .146, "Regulator validates policy SHA-256 and target_tick", size=8.6, va="center")
    text(ax, .049, .096, r"Missing or invalid proposal  $\Rightarrow\ \lambda_{\rm eff}\to 0$",
         size=9, va="center")
    arrow(ax, (.063, .417), (.063, .303), GOLD, dashed=True)
    arrow(ax, (.370, .303), (.370, .417), GOLD, dashed=True)
    text(ax, .074, .359, "Observation", size=8, va="center")
    text(ax, .380, .359, r"Proposal $q_\pi$", size=8, va="center")

    card(ax, .637, .132, .334, .109, "#F1F8F6")
    text(ax, .804, .187, "Regulator → plant command", size=8.6, bold=True, ha="center", va="center")
    # Route the accepted-command edge around the async isolation boundary.
    ax.plot([.448, .608, .608], [.422, .337, .187], color=GREEN, lw=1.05)
    arrow(ax, (.608, .187), (.631, .187), GREEN)
    text(ax, .969, .092, "Typed ROS 2 command", color=MUTED, size=8, ha="right")
    text(ax, .030, .945, "Safety-isolated ROS 2 execution contract", size=11, bold=True, va="center")
    return fig


def fig2_equivariance_bilevel(source):
    fig = plt.figure(figsize=(DOUBLE_COL_W, 6.45))
    sym = plain_canvas(fig, (.03, .520, .94, .463))
    text(sym, 0, .970, "(a)  Body-frame geometry and port–starboard symmetry",
         size=10.5, bold=True, va="top")
    offsets = ", ".join(f"{value:g}" for value in DEFAULT_LOOKAHEAD)
    card(sym, .005, .680, .990, .190, "#F4F8FB")
    text(sym, .023, .828, f"{OBS_CONTRACT_VERSION}  ·  43-dimensional observation", size=10, bold=True, va="center")
    text(sym, .023, .771, "9 state / reference + 8 × 4 spatial lookahead + 2 previous thrust",
         size=8.4, va="center")
    text(sym, .023, .717, f"Arc-length offsets  [{offsets}] m", size=8.4, va="center", color=MUTED)
    stations = np.asarray(DEFAULT_LOOKAHEAD) / DEFAULT_LOOKAHEAD[-1]
    path_fraction = np.linspace(0, 1, 50)
    # Illustrative path geometry for the observation contract.
    sym.plot(.701 + .258 * path_fraction, .738 + .057 * path_fraction ** 1.55, color=BLUE, lw=1)
    sym.scatter(.701 + .258 * stations, .738 + .057 * stations ** 1.55, s=13, color=BLUE,
                edgecolor="white", linewidth=.35, zorder=3)
    arrow(sym, (.699, .738), (.758, .738), MUTED)
    arrow(sym, (.699, .738), (.699, .817), MUTED)
    text(sym, .775, .710, r"$x_b$", size=8.5, va="center")
    text(sym, .679, .823, r"$y_b$", size=8.5, va="center")
    card(sym, .035, .476, .245, .100, "#F4F8FB")
    card(sym, .035, .274, .245, .100, "#F4F8FB")
    card(sym, .366, .476, .248, .100, "#F1F8F6")
    card(sym, .366, .274, .248, .100, "#F1F8F6")
    card(sym, .709, .274, .282, .302, "#FAF8F1")
    for y, obs, evals in (
        (.526, r"Original $o$", r"$\mu(o),\ V(o)$"),
        (.324, r"Reflected $P_{\mathbb{Z}_2}o$", r"$\mu(P_{\mathbb{Z}_2}o),\ V(P_{\mathbb{Z}_2}o)$"),
    ):
        text(sym, .157, y, obs, ha="center", va="center", size=9)
        text(sym, .490, y, evals, ha="center", va="center", size=9)
        arrow(sym, (.287, y), (.358, y))
        arrow(sym, (.622, y), (.701, y))
    text(sym, .490, .622, "Shared actor and critic", ha="center", va="center", size=8.5, bold=True)
    text(sym, .850, .530, r"$\mathbb{Z}_2$ group average", ha="center", va="center", size=9.6, bold=True)
    text(sym, .850, .446, r"$\bar\mu=\frac{1}{2}[\mu(o)+S_{\mathbb{Z}_2}\mu(P_{\mathbb{Z}_2}o)]$",
         ha="center", va="center", size=9.1)
    text(sym, .850, .361, r"$\bar V=\frac{1}{2}[V(o)+V(P_{\mathbb{Z}_2}o)]$",
         ha="center", va="center", size=9.1)
    text(sym, .006, .180, r"$P_{\mathbb{Z}_2}$ reflects the observation.  $S_{\mathbb{Z}_2}$ swaps thrusters.",
         va="center")
    text(sym, .006, .109,
         r"Exact mirror relations  $\bar\mu(P_{\mathbb{Z}_2}o)=S_{\mathbb{Z}_2}\bar\mu(o)$"
         r"  and  $\bar V(P_{\mathbb{Z}_2}o)=\bar V(o)$", va="center")
    text(sym, .006, .037, r"Relative path geometry removes $\mathrm{SE}(2)$ pose; "
         r"absolute heading channels ($\sin\psi, \cos\psi$) are masked before the policy.",
         size=8.2, color=MUTED, va="center")

    fusion = plain_canvas(fig, (.03, .068, .51, .415))
    text(fusion, 0, 1.037, "(b)  Training–deployment isomorphic fusion", size=10.5, bold=True, va="top")
    stages = (
        (.791, "FusionTrackingEnv  ·  PPO training", "Hydro randomization  ·  wrench W0/W1  ·  noise N0/N1"),
        (.581, "Shared constrained lower-level loop", r"WF-ESO + $\mathbb{Z}_2$-GP + native C-ABI acados"),
        (.371, "Explicit one-tick execution delay", r"Apply $u_{\rm held}$ now, score it and stage $u_{k+1}$"),
        (.161, "ROS 2 deployment  ·  same tick contract", "Read-only PPO preference  ·  regulator owns acceptance"),
    )
    for y, title, detail in stages:
        card(fusion, .002, y - .088, .911, .159, "#F1F8F6")
        text(fusion, .037, y + .019, title, size=9.2, bold=True, va="center")
        text(fusion, .037, y - .038, detail, size=8.2, va="center")
    for y in (.791, .581, .371):
        arrow(fusion, (.456, y - .092), (.456, y - .134), GREEN)
    fusion.plot([.920, .986, .986], [.383, .383, .791], lw=1.05, color=GREEN, ls="--")
    arrow(fusion, (.986, .791), (.921, .791), GREEN, dashed=True)

    contract = source["contract"]
    xu, xuu, speed, gain, r_cm, r_dm = finite(
        [contract["hydro"]["Xu"], contract["hydro"]["Xuu"], contract["cruise_speed"],
         contract["drag_ff_gain"], *contract["R"]], "CM/DM effort parameters",
    )
    center = gain * (-xu - xuu * abs(speed)) * speed / 2
    ax = fig.add_axes((.641, .123, .325, .280))
    for level, alpha in ((4.0, .48), (12.0, .72), (24.0, 1.0)):
        width = 2 * np.sqrt(level / (2 * r_cm))
        height = 2 * np.sqrt(level / (2 * r_dm))
        ax.add_patch(Ellipse((center, 0), width, height, fill=False, lw=1.15, edgecolor=BLUE, alpha=alpha))
    ax.plot([0, center], [0, 0], marker="o", ms=3, color=RED, ls=":")
    ax.annotate(f"{center:.2f} N", (center, 0), xytext=(5, 8), textcoords="offset points", fontsize=8)
    ax.set(xlim=(min(0, center - 13), max(0, center + 13)),
           ylim=(-9, 9), xlabel=r"$T_{\rm cm}$ (N)", ylabel=r"$T_{\rm dm}$ (N)")
    ax.set_aspect("equal", adjustable="box")
    ax.xaxis.set_major_locator(MaxNLocator(5))
    fig.text(.641, .442, "Drag-feedforward effort contours", fontsize=9.2, fontweight="bold", color=INK)
    fig.text(.641, .418, rf"$u_{{\mathrm{{ref}}}}={speed:g}$ m/s   $r_{{\rm cm}}={r_cm:.2f}$   $r_{{\rm dm}}={r_dm:.2f}$",
             fontsize=8.3, color=MUTED)
    fig.text(.641, .045, r"$2r_{\rm cm}(T_{\rm cm}-T_{\rm cm,ff})^2+2r_{\rm dm}T_{\rm dm}^2$",
             fontsize=8.6, color=INK)
    return fig


def fig3_energy_pareto(source):
    sweep = source["pareto"]
    anchors = source["suite_ab"]["phase_b_pareto"]["variants"]
    fig, axes = plt.subplots(2, 2, figsize=(DOUBLE_COL_W, 5.8), sharex="col")
    fig.subplots_adjust(left=.109, right=.976, bottom=.225, top=.875, hspace=.19, wspace=.285)
    effort_styles = ((RAW, BLUE, "o", "-"), (NORM, RED, "s", "--"))
    anchor_handles = []
    for column, regime in enumerate(sweep["metadata"]["regimes"]):
        effort, tracking = axes[:, column]
        rows = sorted((row for row in sweep["rows"] if row["regime"] == regime),
                      key=lambda row: row["reference_lead_s"])
        x = metric(rows, SURGE)
        title = regime.replace("_", " ")
        panel(effort, "ab"[column], title)
        for key, color, marker, ls in effort_styles:
            effort.plot(x, metric(rows, key), color=color, marker=marker, ls=ls, ms=3.6)
        tracking.plot(x, metric(rows, CTE, 1000), color=MUTED, marker="o", ms=3.4)
        for anchor, data in anchors.items():
            row = data[regime]
            specs = series_style(anchor)
            x_anchor = metric([row], SURGE).item()
            raw, norm = finite([row[RAW], row[NORM]], f"{anchor} effort")
            marker = {
                "marker": specs["marker"], "ms": 8, "mec": specs["color"],
                "mew": 1.35, "mfc": "none", "linestyle": "none", "zorder": 6,
            }
            effort.plot([x_anchor, x_anchor], [raw, norm], **marker)
            if anchor == "E0_base":
                effort.add_patch(FancyArrowPatch(
                    (x_anchor, norm), (x_anchor, raw), arrowstyle="-",
                    shrinkA=3, shrinkB=3, color=MUTED, linewidth=.8, linestyle=":",
                ))
                for label, value in (("Raw", raw), ("Norm", norm)):
                    effort.annotate(label, (x_anchor, value), xytext=(-7, 0), textcoords="offset points",
                                    fontsize=7, color=INK, ha="right", va="center",
                                    bbox={"facecolor": "white", "edgecolor": "none", "pad": .4})
            tracking.plot(x_anchor, metric([row], CTE, 1000), **marker)
            if column == 0:
                anchor_handles.append(Line2D([], [], label=specs["label"], **marker))
        for ax in (effort, tracking):
            ax.axvline(0, color="#74818A", lw=.8, ls=":")
            ax.set_xlim(-.047, .087)
            ax.xaxis.set_major_locator(FixedLocator([-.04, 0, .04, .08]))
            ax.xaxis.set_major_formatter(FormatStrFormatter("%+.2f"))
            ax.yaxis.set_major_locator(MaxNLocator(5))
        tracking.set_xlabel("Signed surge error (m/s)")
        current, selected = (anchors[key][regime] for key in ("E2_current", "E2_v2"))
        progress = metric([current, selected], PROGRESS)
        surge = metric([current, selected], SURGE)
        fig.text(effort.get_position().x0, .132, "E2 current → E2 v2", color=INK,
                 fontsize=8.6, fontweight="bold")
        fig.text(effort.get_position().x0, .098, f"Surge error {surge[0]:+.4f} → {surge[1]:+.4f} m/s",
                 color=MUTED, fontsize=8.4)
        fig.text(effort.get_position().x0, .067, f"Progress {progress[0]:.2f} → {progress[1]:.2f} m",
                 color=MUTED, fontsize=8.4)
    axes[0, 0].set_ylabel(f"Thrust effort ({EFFORT_UNIT})")
    axes[1, 0].set_ylabel("CTE RMSE (mm)")
    handles = [Line2D([], [], color=color, marker=marker, ls=ls, ms=4, label=label)
               for (_, color, marker, ls), label in zip(effort_styles, ("Raw E/m", "E/m norm"), strict=True)]
    fig.legend(handles=[*handles, *anchor_handles], loc="upper center", bbox_to_anchor=(.54, .997),
               ncol=5, handletextpad=.55, columnspacing=1.15)
    leads = metric(rows, "reference_lead_s")
    fig.text(.109, .029, "Sweep markers, left to right   " + "  /  ".join(f"{lead:.2f}" for lead in leads)
             + " s  ·  E2 v2 uses the 0.26 s sweep point", color=MUTED, fontsize=8)
    return fig


def grouped_points(ax, means, arms, key, scale=1, spread=None):
    x = np.arange(len(means))
    offsets = np.linspace(-.34, .34, len(arms))
    for offset, arm in zip(offsets, arms, strict=True):
        style = series_style(arm)
        style["linestyle"] = "none"
        if arm == ENSEMBLE:
            ax.errorbar(
                x + offset, metric(spread, "mean", scale), yerr=metric(spread, "sample_std", scale),
                capsize=2.0, elinewidth=.9, ms=6.2, zorder=5, **style,
            )
        else:
            ax.plot(x + offset, metric([row[arm] for row in means], key, scale), ms=4.7, **style)
    ax.set_xlim(-.52, len(means) - .48)
    for boundary in np.arange(len(means) - 1) + .5:
        ax.axvline(boundary, lw=.6, color=RULE, zorder=0)


def arm_legend(fig, arms, *, y=.998):
    handles = []
    for arm in arms:
        style = series_style(arm)
        style["linestyle"] = "none"
        if arm == ENSEMBLE:
            style["label"] = "Five-seed mean ± SD"
        handles.append(Line2D([], [], ms=5.5, **style))
    fig.legend(handles=handles, loc="upper center", bbox_to_anchor=(.53, y), ncol=4,
               columnspacing=1.35, handletextpad=.42, handlelength=1.1)


def scope_labels(regimes):
    return [name.split("_", 1)[0] for name in regimes]


def fig4_main_7arm_ablation(source):
    suite = source["suite_ab"]
    scopes = [*source["regimes"], "Pooled"]
    arms = (*CORE_ARMS, ENSEMBLE)
    means = [suite["suite_a"][scope] for scope in scopes]
    fig, axes = plt.subplots(3, 1, figsize=(DOUBLE_COL_W, 6.65), sharex=True)
    fig.subplots_adjust(left=.112, right=.981, bottom=.120, top=.850, hspace=.37)
    metrics = (
        (CTE, 1000, "Mean cross-track RMSE", "CTE (mm, log scale)"),
        (NORM, 1, "Speed-normalized thrust effort", f"E/m norm ({EFFORT_UNIT})"),
        (TV, 1, "Thrust variation", "TV/step (N)"),
    )
    for index, (ax, (key, scale, title, label)) in enumerate(zip(axes, metrics, strict=True)):
        if key == CTE:
            ax.set_yscale("log")
            ax.set_yticks([50, 100, 200, 400, 650])
            ax.yaxis.set_major_formatter(ScalarFormatter())
            ax.yaxis.set_minor_locator(NullLocator())
            ax.set_ylim(39, 745)
        else:
            ax.yaxis.set_major_locator(MaxNLocator(5))
        grouped_points(ax, means, arms, key, scale, [suite["five_seed_mean_std"][s][key] for s in scopes])
        ax.axvspan(5.5, 6.52, color="#F3F6F8", zorder=-1)
        ax.set_ylabel(label)
        panel(ax, "abc"[index], title)
    axes[-1].set_xticks(np.arange(len(scopes)), scope_labels(scopes))
    arm_legend(fig, arms)
    fig.text(.112, .032,
             f"Cases per controller   {means[0][BASELINE]['episodes']} per regime   ·   "
             f"{means[-1][BASELINE]['episodes']} pooled   ·   Sample SD across training seeds",
             fontsize=8.2, color=MUTED)
    return fig


def fig5_paired_forest_5seed(source):
    suite = source["suite_ab"]
    scopes = [*source["regimes"], "Pooled"]
    seeds = suite["metadata"]["training_seeds"]
    paired = suite["paired"]
    rows = np.arange(len(scopes))
    fig, axes = plt.subplots(2, 2, figsize=(DOUBLE_COL_W, 6.45))
    fig.subplots_adjust(left=.120, right=.975, bottom=.119, top=.848, wspace=.32, hspace=.46)
    metrics = (
        (CTE, 1000, "ΔCTE (mm)"),
        (RAW, 1, f"ΔE/m ({EFFORT_UNIT})"),
        (NORM, 1, f"ΔE/m norm ({EFFORT_UNIT})"),
        (TV, 1, "ΔTV/step (N)"),
    )
    for index, (ax, (key, scale, title)) in enumerate(zip(axes.flat, metrics, strict=True)):
        ax.grid(False)
        for y in rows[:-1]:
            ax.axhline(y + .5, color=RULE, lw=.55, zorder=0)
        for arm, offset in ((SMOOTH, -.19), (ENSEMBLE, .05)):
            stats = [paired[scope][arm][BASELINE][key] for scope in scopes]
            mean = metric(stats, "mean_diff", scale)
            bounds = np.vstack([mean - metric(stats, "bootstrap_ci95_low", scale),
                                metric(stats, "bootstrap_ci95_high", scale) - mean])
            specs = series_style(arm)
            specs["linestyle"] = "none"
            ax.errorbar(mean, rows + offset, xerr=bounds, capsize=2, elinewidth=1.05,
                        ms=5.75, mew=.55, zorder=4, **specs)
        seed_means = np.column_stack([
            metric([suite["five_seed_by_seed"][str(seed)][scope] for scope in scopes], key, scale)
            for seed in seeds
        ])
        baseline = metric([suite["suite_a"][scope][BASELINE] for scope in scopes], key, scale)
        seed_rows = rows[:, None] + np.linspace(.21, .37, len(seeds))
        ax.scatter(seed_means - baseline[:, None], seed_rows, s=12, color=GOLD, alpha=.50,
                   linewidth=.4, edgecolor=INK, zorder=3)
        ax.axvline(0, color="#53636E", lw=.85, ls="--")
        xmin, xmax = ax.get_xlim()
        ax.axvspan(xmin, 0, facecolor="#EAF6F1", zorder=-1)
        ax.set(xlim=(xmin, xmax), ylim=(6.58, -.53), xlabel=title)
        ax.set_yticks(rows, scope_labels(scopes))
        ax.xaxis.set_major_locator(MaxNLocator(5))
        panel(ax, "abcd"[index], title.split(" (")[0])
    samples = paired["Pooled"][SMOOTH][BASELINE][CTE]["N"]
    fig.text(.120, .965, f"Paired differences vs GP+DOB-NMPC   ·   {samples} matched cases pooled",
             fontsize=10, fontweight="bold", color=INK)
    handles = [Line2D([], [], linestyle="none", marker=series_style(arm)["marker"],
                      color=series_style(arm)["color"], label=series_style(arm)["label"])
               for arm in (SMOOTH, ENSEMBLE)]
    handles.append(Line2D([], [], linestyle="none", marker="o", ms=3.5, color=GOLD, alpha=.55,
                          label="Individual seeds"))
    fig.legend(handles=handles, loc="upper left", bbox_to_anchor=(.109, .946), ncol=3,
               handletextpad=.35, columnspacing=1.4)
    fig.text(.120, .029, "Bars show 95% paired bootstrap CIs   ·   Seed markers   "
             + ", ".join(map(str, seeds)) + "   ·   Shading marks improvement",
             color=MUTED, fontsize=8)
    return fig


def fig6_bidirectional_mismatch(source):
    profiles = source["suite_ab"]["mismatch_common_regimes"]
    keys = ("nominal", "negative_combination", "single_plant", "heldout_combination")
    pooled = [profiles[key]["Pooled"] for key in keys]
    labels = ("Nominal", "Negative\ncombination", "Single\nplant", "Held-out\ncombination")
    arms = tuple(arm for arm in CORE_ARMS if arm != NO_GATE)
    fig, axes = plt.subplots(2, 2, figsize=(DOUBLE_COL_W, 6.2))
    fig.subplots_adjust(left=.109, right=.970, bottom=.198, top=.844, wspace=.30, hspace=.49)
    metrics = (
        (CTE, 1000, "Mean cross-track RMSE", "CTE (mm)"),
        (CTE, 1000, "Mean difference vs DOB-NMPC", "ΔCTE (mm)"),
        (NORM, 1, "Speed-normalized thrust effort", f"E/m norm ({EFFORT_UNIT})"),
        (TV, 1, "Thrust variation", "TV/step (N)"),
    )
    for index, (ax, (key, scale, title, label)) in enumerate(zip(axes.flat, metrics, strict=True)):
        if index == 1:
            x = np.arange(len(pooled))
            dob = metric([row["dob_nmpc"] for row in pooled], CTE, 1000)
            for arm, offset in ((BASELINE, -.09), (SMOOTH, .09)):
                y = metric([row[arm] for row in pooled], CTE, 1000) - dob
                style = series_style(arm)
                style["linestyle"] = "none"
                ax.vlines(x + offset, 0, y, color=style["color"], lw=1.2, alpha=.65)
                ax.plot(x + offset, y, ms=5.8, **style)
            ax.axhline(0, color=MUTED, lw=.85, ls="--")
            ax.set_xlim(-.52, len(pooled) - .48)
        else:
            grouped_points(ax, pooled, arms, key, scale)
        ax.axvspan(2.5, 3.52, color="#EAF6F1", zorder=-1)
        ax.set_ylabel(label)
        ax.yaxis.set_major_locator(MaxNLocator(5))
        ax.set_xticks(np.arange(len(labels)), labels)
        panel(ax, "abcd"[index], title)
    arm_legend(fig, arms)
    fig.text(.109, .902, "Common regimes  " + " / ".join(scope_labels(
        [regime for regime in profiles["nominal"] if regime != "Pooled"]
    )), fontsize=8.6, color=MUTED)
    heldout = pooled[-1]
    smooth = heldout[SMOOTH]
    win = 1000 * (smooth[CTE] - heldout["dob_nmpc"][CTE])
    fig.text(.109, .107,
             f"Held-out combination  ·  Smooth-gate CTE {smooth[CTE] * 1000:.2f} mm ({win:+.2f} mm vs DOB-NMPC)",
             fontsize=8.3, fontweight="bold", color=INK)
    fig.text(.109, .065, "Nominal and negative mismatch favor DOB-only on CTE. The pattern is consistent with",
             fontsize=8.1, color=MUTED)
    fig.text(.109, .039, "overcompensation from a GP trained on positive-drag perturbations.",
             fontsize=8.1, color=MUTED)
    return fig


def read_cases(summary, directory=GATE3_DIR / "case_study"):
    trajectories = {}
    for case in CASE_NAMES:
        trajectories[case] = {}
        for mode in CASE_MODES:
            path = directory / f"{case}_{mode}.csv"
            samples = np.genfromtxt(path, delimiter=",", names=True, dtype=float, ndmin=1)
            finite([samples[field] for field in samples.dtype.names], path.name)
            row = summary["cases"][case][mode]
            jumps = samples["jump"] == 1
            differences = samples["delta_idx"]
            observed = (len(samples), int(jumps.sum()), int((differences[jumps] < 0).sum()),
                        np.max(np.abs(differences)))
            expected = tuple(row[k] for k in ("ticks_executed", "jump_count", "backward_resets", "max_abs_delta_idx"))
            if observed != expected:
                raise ValueError(f"{path.name}: CSV disagrees with the frozen case-study summary")
            trajectories[case][mode] = samples
    return trajectories


def fig7_monotonic_case_study(source):
    summary = source["case_study"]
    samples = read_cases(summary)
    cases = summary["cases"]
    global_case, window_case = (cases["figure8"][mode] for mode in CASE_MODES)
    global_xy = samples["figure8"]["global"]
    jumps = global_xy[global_xy["jump"] == 1]
    resets = jumps[jumps["delta_idx"] < 0]
    left_style = {"color": RED, "ls": "--", "label": "Global search"}
    right_style = {"color": BLUE, "ls": "-", "label": "Monotonic window"}

    fig = plt.figure(figsize=(DOUBLE_COL_W, 5.52))
    grid = fig.add_gridspec(3, 2, width_ratios=(1, 1.22), left=.093, right=.976,
                           bottom=.175, top=.844, wspace=.40, hspace=.41)
    xy = fig.add_subplot(grid[:, 0])
    idx = fig.add_subplot(grid[0, 1])
    ordered = fig.add_subplot(grid[1, 1], sharex=idx)
    cte_ax = fig.add_subplot(grid[2, 1], sharex=idx)
    for mode, style in zip(CASE_MODES, (left_style, right_style), strict=True):
        data = samples["figure8"][mode]
        xy.plot(data["x"], data["y"], **style)
        for ax, field in ((idx, "nearest_idx"), (ordered, "ordered_s"), (cte_ax, "cte_m")):
            ax.plot(data["t_s"], data[field], **style)
    xy.scatter(jumps["x"], jumps["y"], marker="x", linewidth=.95, s=27, color=RED, zorder=5)
    xy.scatter(global_xy["x"][0], global_xy["y"][0], marker="o", s=52, facecolor="none",
               edgecolor=INK, linewidth=1.0, zorder=6)
    xy.set(xlabel="World x (m)", ylabel="World y (m)", aspect="equal")
    xy.xaxis.set_major_locator(MaxNLocator(5))
    xy.yaxis.set_major_locator(MaxNLocator(5))
    panel(xy, "a", "Figure-8 trajectory")
    xy.text(.5, -.28, "Course completion", transform=xy.transAxes, ha="center",
            fontsize=8.7, fontweight="bold", color=INK)
    xy.text(.5, -.38, f"{global_case['path_completion_pct']:.1f}% global   /   "
            f"{window_case['path_completion_pct']:.0f}% monotonic",
            transform=xy.transAxes, ha="center", fontsize=8.3, color=MUTED)

    idx.scatter(resets["t_s"], resets["nearest_idx"], marker="v", facecolor="white",
                edgecolor=RED, linewidth=.8, s=21, zorder=5)
    idx.set_ylabel("Nearest index")
    ordered.set_ylabel("Ordered s (m)")
    cte_ax.set(ylabel="CTE (m)", xlabel="Time (s)")
    panel(idx, "b", "Index and ordered progress")
    panel(cte_ax, "c", "Geometric tracking error")
    for ax in (idx, ordered, cte_ax):
        ax.yaxis.set_major_locator(MaxNLocator(4))
    for ax in (idx, ordered):
        ax.tick_params(labelbottom=False)
    fig.text(.093, .960, f"Global search  ·  {global_case['jump_count']} index jumps  ·  "
             f"{global_case['backward_resets']} backward resets  ·  "
             f"max |Δindex| = {global_case['max_abs_delta_idx']}",
             fontsize=9.2, fontweight="bold", color=INK)
    handles = [
        Line2D([], [], **left_style), Line2D([], [], **right_style),
        Line2D([], [], color=INK, marker="o", mfc="none", mec=INK, ls="none", label="Start (0, 0)"),
        Line2D([], [], color=RED, marker="x", mec=RED, ls="none", label="Index jump"),
        Line2D([], [], color=RED, marker="v", mfc="white", mec=RED, ls="none", label="Backward reset"),
    ]
    fig.legend(handles=handles, loc="upper left", bbox_to_anchor=(.081, .933), ncol=5,
               columnspacing=1.0, handletextpad=.38)
    survey = cases["survey_line"]
    survey_jumps = [int(samples["survey_line"][mode]["jump"].sum()) for mode in CASE_MODES]
    fig.text(.093, .049, f"Survey line   ·   Jumps {survey_jumps[0]} / {survey_jumps[1]}   ·   "
             f"Completion {survey['global']['path_completion_pct']:.0f}% / "
             f"{survey['monotonic']['path_completion_pct']:.0f}% (global / monotonic)",
             fontsize=8.4, color=INK, bbox={"facecolor": "#F1F8F6", "edgecolor": RULE, "pad": 4})
    return fig


def latency_samples(ros):
    samples = {}
    for key in LATENCY_KEYS:
        by_arm = {}
        for arm in ROS_ARMS:
            values = [value for run in ros["runs"] if run["arm"] == arm for value in run["latency_samples_ms"][key]]
            data = finite(values, f"{arm} {key}")
            if len(data) != ros["arms"][arm][key]["count"] or np.min(data) <= 0:
                raise ValueError(f"{arm} {key}: invalid latency distribution")
            by_arm[arm] = np.sort(data)
        pooled = np.concatenate(list(by_arm.values()))
        stats = ros["total"][key]
        if len(pooled) != stats["count"] or not np.allclose(
            [np.mean(pooled), np.quantile(pooled, .99), np.max(pooled)],
            [stats["mean"], stats["p99"], stats["max"]], atol=1e-10, rtol=1e-10,
        ):
            raise ValueError(f"{key}: samples disagree with the frozen ROS 2 summary")
        samples[key] = by_arm
    return samples


def geometric_series(states, path, profile):
    """Project actual tick-end states onto the recorded reference polyline."""
    points = path[:, :2]
    segments = np.diff(points, axis=0)
    delta = states[:, None, :2] - points[None, :-1]
    length_squared = np.sum(segments ** 2, axis=1)
    along = np.einsum("ijk,jk->ij", delta, segments)
    tau = np.clip(np.divide(along, length_squared, out=np.zeros_like(along),
                            where=length_squared > 1e-12), 0, 1)
    distance_squared = np.sum((delta - tau[:, :, None] * segments) ** 2, axis=2)
    nearest = np.argmin(distance_squared, axis=1)
    samples = np.arange(len(states))
    direction = np.arctan2(segments[:, 1], segments[:, 0])
    tangent = np.where(length_squared > 1e-12, direction, path[:-1, 2])
    angle = states[:, 2] - tangent[nearest]
    ref_index = nearest + (tau[samples, nearest] >= .5)
    _, curvature = reference_arcs_and_curvature(path[:, 0], path[:, 1], profile[:, 0], profile[:, 2])
    return finite(
        [np.sqrt(distance_squared[samples, nearest]), np.abs(np.arctan2(np.sin(angle), np.cos(angle))),
         curvature[ref_index]], "geometric CTE, heading error and curvature",
    )


def turning_episode(ros):
    episode_name = "ep_50_test_heldout_combination_left_turn"
    run, = (row for row in ros["runs"] if row["arm"] == SMOOTH
            and row["episode"]["episode_name"] == episode_name and row["episode"]["seed_offset"] == 0)
    directory = Path(run["run_dir"]).resolve()
    if not directory.is_relative_to((GATE3_DIR / "ros2_108" / SMOOTH).resolve()):
        raise ValueError(f"Turning episode outside the frozen smooth-gate runs: {directory}")
    for filename in ("metrics.json", "regulator.source.jsonl", "scenario_path.txt", "scenario_profile.txt"):
        if sha256_file(directory / filename) != run["evidence_sha256"][filename]:
            raise ValueError(f"{directory / filename}: SHA-256 disagrees with the ROS 2 audit")
    metrics = json.loads((directory / "metrics.json").read_text(encoding="utf-8"))
    if metrics["run_id"] != run["run_id"] or metrics["geometric_tracking"] != run["geometric_tracking"]:
        raise ValueError("Turning metrics disagree with the ROS 2 audit")
    log = load_jsonl(directory / "regulator.source.jsonl")
    decisions = sorted((row for row in log if row["type"] == "decision"), key=lambda row: row["tick"])
    jobs = sorted((row["job"] for row in log if row["type"] == "job"), key=lambda job: job["target_tick"])
    ticks = metric(decisions, "tick")
    states = finite(metrics["states_end"], "turning episode states")
    if ticks.tolist() != metrics["decision_ticks"] or len(ticks) != len(states):
        raise ValueError("Turning states do not align to regulator decision ticks")

    profile = load_xy_psi_t(directory / "scenario_profile.txt")
    path = load_xy_psi_t(directory / "scenario_path.txt")
    cte, heading, curvature = geometric_series(states, path, profile)
    rms = np.sqrt(np.mean(np.stack([cte, heading]) ** 2, axis=1))
    expected = [metrics["geometric_tracking"][key] for key in (CTE, "heading_rmse_rad")]
    if not np.allclose(rms, expected, rtol=1e-9, atol=1e-12):
        raise ValueError("Reconstructed geometry disagrees with frozen tracking RMSE")
    used_jobs = [job for job in jobs if job["ppo_proposal_used"]]
    used = metric(used_jobs, "ppo_lambda_pi")
    weights = metric(used_jobs, "ppo_gate_weight")
    attenuated = weights < 1
    telemetry = metrics["ppo_telemetry"]
    if (len(jobs) != telemetry["submitted_jobs"] or len(used) != telemetry["ppo_used_jobs"]
            or int(np.sum(attenuated)) != telemetry["smooth_gate_attenuated_jobs"]
            or used.tolist() != telemetry["lambda_pi_samples"]):
        raise ValueError("Regulator jobs disagree with the frozen PPO metrics")
    return {
        "run": run, "directory": directory, "ticks": ticks, "cte": cte, "heading": heading, "curvature": curvature,
        "job_ticks": metric(used_jobs, "target_tick"), "job_lambda": used, "attenuated": attenuated,
        "decision_lambda": metric(decisions, "ppo_lambda_pi"), "submitted": len(jobs),
    }


def fig8_ros2_realtime_gate(source):
    ros = source["ros2"]
    latency = latency_samples(ros)
    turn = turning_episode(ros)
    deadline = source["contract"]["deadline_ns"] / 1e6
    total = ros["total"]
    event_count = total[LATENCY_KEYS[0]]["count"]
    misses = total["deadline_150ms_misses"]

    fig = plt.figure(figsize=(DOUBLE_COL_W, 7.75))
    cdf_ax = fig.add_axes((.115, .628, .850, .250))
    latency_styles = (("Native acados solve", "-"), ("Freeze to publish", "--"))
    ros_labels = ("GP+DOB-NMPC", "v8 no-gate", "v8 smooth-gate")
    arm_handles = []
    for arm, label in zip(ROS_ARMS, ros_labels, strict=True):
        style = series_style(arm)
        arm_handles.append(Line2D([], [], color=style["color"], label=label, lw=2))
        for key, (_, ls) in zip(LATENCY_KEYS, latency_styles, strict=True):
            data = latency[key][arm]
            # The prepended point includes the empirical CDF's jump at its minimum.
            cdf_ax.step(np.r_[data[0], data], np.arange(len(data) + 1) / len(data), where="post",
                        color=style["color"], ls=ls, lw=1.1, alpha=.86)
    cdf_ax.set(xscale="log", ylim=(0, 1.05), ylabel="Empirical CDF", xlabel="Latency (ms, log scale)")
    minimum = min(values[0] for by_arm in latency.values() for values in by_arm.values())
    cdf_ax.set_xlim(minimum * .80, deadline * 1.5)
    latency_ticks = [tick for tick in (.1, .2, .5, 1, 2, 5, 10, 50, deadline) if cdf_ax.get_xlim()[0] < tick]
    cdf_ax.set_xticks(latency_ticks, labels=[f"{tick:g}" for tick in latency_ticks])
    cdf_ax.xaxis.set_minor_locator(NullLocator())
    cdf_ax.axvline(deadline, color=INK, lw=.95, ls=":")
    cdf_ax.text(.928, .13, f"{deadline:g} ms deadline\n{misses} misses", transform=cdf_ax.transAxes,
                fontsize=8, ha="right", color=INK)
    panel(cdf_ax, "a", f"ROS 2 timing across {event_count:,} solver candidates")
    fig.legend(handles=[*arm_handles, *(Line2D([], [], color=INK, ls=ls, label=label)
                                       for label, ls in latency_styles)],
               loc="upper center", bbox_to_anchor=(.54, .992), ncol=5,
               handletextpad=.45, columnspacing=1.1)
    pairs = [f"{label}  {total[key]['p99']:.3f} / {total[key]['max']:.3f} ms"
             for key, (label, _) in zip(LATENCY_KEYS, latency_styles, strict=True)]
    fig.text(.115, .550, "P99 / max   ·   " + "   ·   ".join(pairs), fontsize=8.2, color=MUTED)

    grid = fig.add_gridspec(4, 1, left=.115, right=.965, top=.440, bottom=.105, hspace=.16)
    lam = fig.add_subplot(grid[0])
    strips = [fig.add_subplot(grid[index], sharex=lam) for index in (1, 2, 3)]
    dt = source["contract"]["dt"]
    t0 = turn["ticks"][0]
    times = (turn["ticks"] - t0) * dt
    job_times = (turn["job_ticks"] - t0) * dt
    used = turn["job_lambda"]
    diminished = turn["attenuated"]
    lam.step(times, turn["decision_lambda"], where="post", color=GREEN, lw=1.1)
    lam.scatter(job_times, used, s=5.5, color=INK, linewidth=0, zorder=3)
    lam.scatter(job_times[diminished], used[diminished], s=19, facecolor="white",
                edgecolor=GOLD, linewidth=.85, zorder=4)
    lam.set_ylabel(r"$\lambda_{\rm eff}$")
    lam.set_ylim(-.0017, max(used) * 1.20)
    lam.set_yticks([0, np.max(used)], labels=["0", f"{np.max(used):g}"])
    panel(lam, "b", "Held-out left turn (smooth-gate, offset 0)")
    fig.text(.965, .458, f"{int(diminished.sum())}/{turn['submitted']} submitted jobs attenuated",
             fontsize=8.4, color=MUTED, ha="right")
    for ax, key, label, color in (
        (strips[0], "cte", "CTE (mm)", BLUE),
        (strips[1], "heading", r"$|e_\psi|$ (°)", RED),
        (strips[2], "curvature", r"$\kappa_{\rm ref}$ (m$^{-1}$)", INK),
    ):
        values = turn[key]
        if key == "cte":
            values = values * 1000
        elif key == "heading":
            values = np.rad2deg(values)
        ax.plot(times, values, color=color, lw=1.15)
        ax.set_ylabel(label)
        ax.yaxis.set_major_locator(MaxNLocator(3, prune="both"))
    for ax in (lam, *strips[:-1]):
        ax.tick_params(labelbottom=False)
    strips[-1].set(xlim=(-.3, times[-1] + .3), xlabel="Time from first decision (s)")
    handles = [
        Line2D([], [], color=GREEN, label="Decision weight"),
        Line2D([], [], color=INK, marker="o", ms=2.5, ls="none", label="Submitted PPO weight"),
        Line2D([], [], color=GOLD, marker="o", mfc="white", mec=GOLD, ls="none", label="Attenuated job"),
    ]
    fig.legend(handles=handles, loc="lower center", bbox_to_anchor=(.54, .012), ncol=3,
               handletextpad=.45, columnspacing=1.35)
    return fig


GENERATORS = (
    graphical_abstract, fig1_architecture, fig2_equivariance_bilevel, fig3_energy_pareto,
    fig4_main_7arm_ablation, fig5_paired_forest_5seed, fig6_bidirectional_mismatch,
    fig7_monotonic_case_study, fig8_ros2_realtime_gate,
)


def verify_export(pdf, png, size_inches):
    info = subprocess.run(["pdfinfo", str(pdf)], check=True, capture_output=True, text=True).stdout
    pages = int(re.search(r"^Pages:\s+(\d+)", info, re.MULTILINE)[1])
    points = tuple(map(float, re.search(r"^Page size:\s+([\d.]+) x ([\d.]+) pts", info, re.MULTILINE).groups()))
    if pages != 1 or not np.allclose(points, np.asarray(size_inches) * 72, atol=.01, rtol=0):
        raise ValueError(f"{pdf.name}: expected a single PDF page measuring {size_inches} inches")
    with Image.open(png) as image:
        pixels = image.size
        dpi = tuple(image.info["dpi"])
        image.verify()
    if (pixels != tuple(round(value * DPI) for value in size_inches)
            or not np.allclose(dpi, DPI, atol=.01, rtol=0)):
        raise ValueError(f"{png.name}: expected {size_inches} inches at {DPI} dpi")
    if png.stem == graphical_abstract.__name__ and (pixels[0] < 1328 or pixels[1] < 531):
        raise ValueError(f"{png.name}: below Elsevier artwork dimensions")
    return {
        "pdf": {"file": pdf.name, "size_bytes": pdf.stat().st_size, "pages": pages,
                "width_pt": points[0], "height_pt": points[1]},
        "png": {"file": png.name, "size_bytes": png.stat().st_size, "width_px": pixels[0],
                "height_px": pixels[1], "dpi": DPI},
    }


def generate_paper_figures(paper_dir=PAPER_DIR):
    source = load_frozen_sources()
    figures_dir = paper_dir / "figures"
    figures_dir.mkdir(parents=True, exist_ok=True)
    manifest = {"schema": "oe-v8-wp-p2-figures-v1", "figures": {}}
    with plt.rc_context():
        apply_oe_style()
        for generator in GENERATORS:
            fig = generator(source)
            pdf, png = (figures_dir / f"{generator.__name__}.{suffix}" for suffix in ("pdf", "png"))
            try:
                fig.savefig(pdf, facecolor="white", metadata={"CreationDate": None})
                fig.savefig(png, dpi=DPI, facecolor="white")
                manifest["figures"][generator.__name__] = verify_export(pdf, png, fig.get_size_inches())
            finally:
                plt.close(fig)
    manifest_path = paper_dir / "audit" / "wp_p2_figures_manifest.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    return manifest_path


if __name__ == "__main__":
    print(generate_paper_figures())
