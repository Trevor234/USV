"""Draw the eight Ocean Engineering figures from the frozen evidence."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path

import matplotlib
import numpy as np

matplotlib.use("Agg")

from matplotlib import pyplot as plt
from matplotlib.lines import Line2D
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch
from matplotlib.ticker import MaxNLocator

from .style import (
    AB_PROFILES, C02, CTE, D12, DEADLINES, DOUBLE_COL_W, DPI, FIVE, GP_DOB,
    MAIN_ARMS, MEAN_CTE, OKABE_ITO, PAPER_DIR, PROFILE_LABELS, PROFILES,
    REGIME_ARMS, ROS_ARMS, SERIES, V9, actor_widths, apply_oe_style, load_frozen_sources,
    load_trajectory, representative_probes, scope_stats, seed_arms,
)

FIGURE_NAMES = (
    "graphical_abstract", "fig1_architecture", "fig2_leverage_and_multiseed",
    "fig3_heldout_comparison", "fig4_regime_and_paired", "fig5_online_switching_e1",
    "fig6_guidance_figure8_e2", "fig7_ros2_live_audit",
)
INK = "#17232c"
MUTED = "#4b6575"
PALE = "#f2f6f8"
COLUMN_LABELS = ("Pooled", "Manifest", "Nominal", "Negative\ncombination")


def panel_title(ax, letter: str, title: str) -> None:
    ax.set_title(f"{letter}   {title}", loc="left", fontweight="bold", pad=8)


def new_figure(height: float):
    return plt.figure(figsize=(DOUBLE_COL_W, height), layout="constrained")


def arm_line(ax, x, y, arm, *, markers=True, **kwargs):
    style = SERIES[arm]
    return ax.plot(x, y, color=style.color, ls=style.linestyle,
                   marker=style.marker if markers else None, label=style.label, **kwargs)[0]


def arm_legend(figure, arms, *, labels=None):
    labels = labels or {}
    handles = [Line2D([], [], color=SERIES[arm].color, marker=SERIES[arm].marker,
                      ls=SERIES[arm].linestyle, label=labels.get(arm, SERIES[arm].label)) for arm in arms]
    figure.legend(handles=handles, loc="outside lower center", ncols=len(arms),
                  handlelength=2.1, columnspacing=1.3)


def box(ax, x, y, width, height, title, detail, accent, *, fill=PALE, detail_size=7.7):
    ax.add_patch(FancyBboxPatch((x, y), width, height, boxstyle="round,pad=0.008,rounding_size=0.015",
                                ec=accent, fc=fill, lw=0.95, transform=ax.transAxes))
    ax.text(x + width / 2, y + height * 0.67, title, ha="center", va="center",
            fontweight="bold", color=INK, transform=ax.transAxes)
    ax.text(x + width / 2, y + height * 0.31, detail, ha="center", va="center",
            size=detail_size, color=MUTED, transform=ax.transAxes)


def arrow(ax, start, end, *, color=MUTED):
    ax.add_patch(FancyArrowPatch(start, end, transform=ax.transAxes, arrowstyle="-|>", color=color,
                                 lw=1.15, mutation_scale=9, shrinkA=0, shrinkB=0))


def graphical_abstract(sources: dict):
    figure = new_figure(2.75)
    axes = figure.subplots(1, 2, gridspec_kw={"width_ratios": (1, 1.18)})
    diagram, ax = axes
    diagram.set_axis_off()
    panel_title(diagram, "a", "Horizon shaping")
    contract, policy = sources["contract"], sources["policy_s42"]
    levels = [
        (0.74, "Estimate and guide", "Dual-hypothesis WF-ESO + c02 trust", OKABE_ITO["blue"]),
        (0.42, "D12 prior + PPO residual", f"{policy['action_dim']} bounded horizon actions", OKABE_ITO["green"]),
        (0.10, "RTI-NMPC", f"{contract['N']} stages at {contract['dt']:g} s", OKABE_ITO["vermilion"]),
    ]
    for y, title, detail, color in levels:
        box(diagram, 0.10, y, 0.80, 0.20, title, detail, color)
    for top, bottom in ((0.735, 0.627), (0.415, 0.307)):
        arrow(diagram, (0.5, top), (0.5, bottom))

    ab = sources["d2"]["suite_ab"]["arms"]
    ros = sources["ros"]["scopes"]["pooled"]["arms"]
    arms = (C02, D12, V9)
    x = np.arange(2)
    for j, arm in enumerate(arms):
        values = [1000 * ab[arm]["pooled"][MEAN_CTE], 1000 * ros[arm][CTE]]
        bars = ax.bar(x + (j - 1) * .23, values, width=.20, color=SERIES[arm].color,
                      label=SERIES[arm].label, edgecolor=INK, linewidth=.35, hatch=("", "///", "..")[j])
        ax.bar_label(bars, fmt="%.1f", padding=2, fontsize=7.5)
    sample_ab = ab[V9]["pooled"]["N"]
    sample_ros = ros[V9]["planned"]
    ax.set_xticks(x, [f"Held-out A/B\n$n={sample_ab}$/arm", f"ROS 2 live\n$n={sample_ros}$/arm"])
    ax.set_ylabel("Mean episode CTE RMSE (mm)")
    ax.grid(axis="x", visible=False)
    ax.margins(y=.23)
    panel_title(ax, "b", "Tracking error")
    ax.legend(loc="upper center", ncols=len(arms), bbox_to_anchor=(.5, 1.02),
              columnspacing=.9, handlelength=1.3)
    return figure


def architecture(sources: dict):
    figure = new_figure(3.35)
    ax = figure.subplots()
    ax.set_axis_off()
    policy, contract = sources["policy_s42"], sources["contract"]
    m = policy["action_mapping"]
    widths = " → ".join(map(str, actor_widths(policy)))
    ax.set_title("Reference shaping and closed-loop control", loc="left", pad=8, fontweight="bold")
    cols = (.032, .356, .68)
    w = .288
    hi, lo, h = .685, .264, .235
    items = (
        (cols[0], hi, "State and reference", "Vessel state, path and progress", OKABE_ITO["blue"]),
        (cols[1], hi, "Dual-hypothesis WF-ESO", "GP-on and GP-off innovations → c02", OKABE_ITO["blue"]),
        (cols[2], hi, "Equivariant PPO actor", f"{widths}  •  {policy['activation']}", OKABE_ITO["green"]),
        (cols[2], lo, "D12 + bounded residual", f"Yaw, lateral offset, yaw rate and lead\n"
                                               f"ESO decay {m['d12_rho_eso']:g}", OKABE_ITO["green"]),
        (cols[1], lo, "RTI-NMPC", f"$N={contract['N']}$, $\\Delta t={contract['dt']:g}$ s\n"
                                  "Shaped reference and residuals", OKABE_ITO["orange"]),
        (cols[0], lo, "Vessel and measurements", "Port and starboard thrust", OKABE_ITO["orange"]),
    )
    for x, y, title, detail, accent in items:
        box(ax, x, y, w, h, title, detail, accent)
    for i in (0, 1):
        arrow(ax, (cols[i] + w + .007, hi + h / 2), (cols[i + 1] - .005, hi + h / 2))
        arrow(ax, (cols[i + 1] - .005, lo + h / 2), (cols[i] + w + .008, lo + h / 2))
    arrow(ax, (cols[2] + w / 2, hi - .014), (cols[2] + w / 2, lo + h + .014))
    arrow(ax, (cols[0] + w / 2, lo + h + .014), (cols[0] + w / 2, hi - .014))
    arrow(ax, (cols[1] + w / 2, hi - .014), (cols[1] + w / 2, lo + h + .014))
    ax.text(cols[0] + w / 2 + .02, .594, "feedback", transform=ax.transAxes, color=MUTED, size=7.5)
    ax.text(cols[1] + w / 2 + .02, .594, "model residuals", transform=ax.transAxes, color=MUTED, size=7.5)
    ax.text(cols[2] + w / 2 + .02, .594, "residual action", transform=ax.transAxes, color=MUTED, size=7.5)
    ax.text(.5, .09, "The trust-gated GP and WF-ESO residual feed the NMPC prediction model.",
            transform=ax.transAxes, ha="center", color=MUTED, size=8.2)
    return figure


def leverage_and_multiseed(sources: dict):
    figure = new_figure(3.55)
    left, right = figure.subplots(1, 2, gridspec_kw={"width_ratios": (1.04, 1)})
    d0, d1 = (sources[key] for key in ("d0", "d1"))
    keys = representative_probes(d0)
    d12 = d0["analytic_horizon_shaped_c02"]
    names = {"c02": "c02", "oracle_beta_c02": "Oracle β"}
    cte = [1000 * d0["candidates"][key]["pooled"][CTE] for key in keys]
    base = cte[0]
    for i, (key, error) in enumerate(zip(keys, cte, strict=True)):
        color = SERIES[C02 if key == "c02" else D12].color if key in ("c02", d12) else OKABE_ITO["blue"]
        left.hlines(i, min(error, base), max(error, base), color=color, linewidth=1, alpha=.65)
        left.plot(error, i, "o", color=color)
    left.axvline(base, color=SERIES[C02].color, ls=":", linewidth=1)
    left.set_yticks(range(len(keys)), [names.get(key, key) for key in keys])
    left.invert_yaxis()
    left.set_xlabel("Mean episode CTE RMSE (mm)")
    panel_title(left, "a", f"Leverage probes ($n={d0['metadata']['cases_per_candidate']}$ each)")

    selected = d1["multiseed_summary"]["best_cte"]
    seeds = selected["seeds"]
    for idx, (checkpoint, legend, marker, color) in enumerate(
        (("best_cte", "Best CTE", "o", SERIES[V9].color), ("final", "Final", "s", OKABE_ITO["blue"]))
    ):
        values = [1000 * d1["candidates"][f"s{seed}_{checkpoint}"]["pooled"][CTE] for seed in seeds]
        right.scatter(values, np.arange(len(seeds)) + (idx - .5) * .29, marker=marker,
                      color=color, label=legend, s=22, zorder=3)
    right.axvline(1000 * d1["anchors"]["D12"]["pooled"][CTE],
                  color=SERIES[D12].color, linewidth=1.2, ls="--", label="D12")
    right.set_yticks(range(len(seeds)),
                     [f"s{seed} (locked)" if seed == selected["median_seed"] else f"s{seed}" for seed in seeds])
    right.set_ylim(len(seeds) - .31, -.6)
    right.set_xlabel("Mean episode CTE RMSE (mm)")
    panel_title(right, "b", f"PPO calibration ($n={d1['cases']}$ per seed)")
    handles, labels = right.get_legend_handles_labels()
    figure.legend(handles, labels, loc="outside lower center", ncols=3, columnspacing=1.2)
    for ax in (left, right):
        ax.xaxis.set_major_locator(MaxNLocator(5))
    return figure


def heldout_comparison(sources: dict):
    figure = new_figure(4.1)
    left, right = figure.subplots(1, 2, sharey=True, gridspec_kw={"width_ratios": (1, 1.25)})
    arms = sources["d2"]["suite_ab"]["arms"]
    order = sorted(MAIN_ARMS, key=lambda arm: arms[arm]["pooled"][MEAN_CTE])
    y = np.arange(len(order))
    for i, arm in enumerate(order):
        style = SERIES[arm]
        value = 1000 * arms[arm]["pooled"][MEAN_CTE]
        left.hlines(i, 0, value, lw=1.3, color=style.color, alpha=.68)
        left.plot(value, i, style.marker, color=style.color, zorder=3)
        left.annotate(f"{value:.1f}", (value, i), xytext=(5, 0), textcoords="offset points",
                      va="center", size=7.3, color=INK)
    left.set_xlim(0, max(1000 * arms[arm]["pooled"][MEAN_CTE] for arm in order) * 1.23)
    left.set_yticks(y, [SERIES[key].label for key in order])
    left.invert_yaxis()
    panel_title(left, "a", f"Pooled ($n={arms[V9]['pooled']['N']}$ per arm)")

    for idx, (scope, marker, color) in enumerate(zip(AB_PROFILES[1:], ("o", "s", "^"),
                                                    ("blue", "orange", "green"), strict=True)):
        right.scatter([1000 * arms[key][scope][MEAN_CTE] for key in order], y + (idx - 1) * .22,
                      s=19, marker=marker, color=OKABE_ITO[color],
                      label=PROFILE_LABELS[scope.split(":")[1]], zorder=3)
    panel_title(right, "b", f"Plant profiles ($n={arms[V9][AB_PROFILES[1]]['N']}$ each)")
    right.legend(loc="upper center", bbox_to_anchor=(.5, -.17),
                 ncols=3, columnspacing=.85, handletextpad=.3)
    for ax in (left, right):
        ax.set_xlabel("Mean episode CTE RMSE (mm)")
        ax.xaxis.set_major_locator(MaxNLocator(6))
    return figure


def _forest(ax, rows):
    for i, (name, stat, key) in enumerate(rows):
        center, low, high = (1000 * stat[field] for field in
                             ("mean_diff", "bootstrap_ci95_low", "bootstrap_ci95_high"))
        style = SERIES[key]
        ax.errorbar(center, i, xerr=[[center - low], [high - center]], fmt=style.marker,
                    color=style.color, capsize=2.6, ms=4.2, lw=1.05, zorder=3)
    ax.axvline(0, color=MUTED, linestyle=":", lw=1)
    ax.set_yticks(range(len(rows)), [entry[0] for entry in rows])
    ax.invert_yaxis()
    ax.xaxis.set_major_locator(MaxNLocator(5))


def regime_and_paired(sources: dict):
    figure = new_figure(3.65)
    left, right = figure.subplots(1, 2, gridspec_kw={"width_ratios": (1, 1)})
    arms = sources["d2"]["suite_ab"]["arms"]
    regimes = [scope for scope in arms[V9] if scope.startswith("regime:")]
    x = np.arange(len(regimes))
    for arm in REGIME_ARMS:
        arm_line(left, x, [1000 * arms[arm][scope][MEAN_CTE] for scope in regimes], arm)
    spread = [1000 * scope_stats(arms, seed_arms(sources), scope, MEAN_CTE)[1] for scope in regimes]
    left.errorbar(x, [1000 * arms[FIVE][scope][MEAN_CTE] for scope in regimes], yerr=spread,
                  fmt="none", color=SERIES[FIVE].color, capsize=2.4, lw=.8)
    left.set_xticks(x, [name.split(":")[1].split("_")[0] for name in regimes])
    left.set_xlabel("Disturbance / noise regime")
    left.set_ylabel("Mean episode CTE RMSE (mm)")
    panel_title(left, "a", f"Regimes ($n={arms[V9][regimes[0]]['N']}$ each)")

    paired = sources["d2"]["paired_holm"]
    original = paired[V9][CTE]["pooled"]
    rows = [(SERIES[arm].label, original[arm], arm) for arm in (GP_DOB, "dob_nmpc", "gp_dob_ppo_v8_smooth", C02, D12)]
    rows.extend((f"5 seeds vs {SERIES[arm].label}", paired[FIVE][CTE]["pooled"][arm], FIVE) for arm in (C02, D12))
    _forest(right, rows)
    right.set_xlabel("v9 − comparator CTE (mm), 95% CI")
    panel_title(right, "b", f"Pooled paired CTE ($n={original[D12]['n']}$)")
    arm_legend(figure, REGIME_ARMS, labels={FIVE: "v9 (5 seeds ± SD)"})
    return figure


def online_switching(sources: dict):
    figure = new_figure(4.5)
    axes = figure.subplots(2, 2, sharex=True, sharey="row")
    dt = sources["contract"]["dt"]
    tick = sources["e1_switch_tick"]
    traces = defaultdict(list)
    for trace in sources["e1_traces"]["traces"]:
        traces[trace["profile"], trace["arm"]].append(trace)
    for column, profile in enumerate(("manifest", "negative_combination")):
        matched = traces[profile, V9]
        ordered = sorted(matched, key=lambda r: (r["regime"], r["episode_name"]))
        identities = [(record["regime"], record["episode_name"]) for record in ordered]
        ticks = np.asarray(ordered[0]["tick"])
        t = (ticks - tick) * dt
        for arm in (D12, V9):
            rows = sorted(traces[profile, arm], key=lambda r: (r["regime"], r["episode_name"]))
            if [(record["regime"], record["episode_name"]) for record in rows] != identities:
                raise ValueError(f"Suite E1 trace pairing differs for {profile}: {arm}")
            errors = np.asarray([row["cte_m"] for row in rows])
            cumulative_score = np.sqrt(np.cumsum(errors**2, axis=1) / (ticks + 1))
            betas = np.asarray([row["gp_trust_beta_trace"] for row in rows])
            arm_line(axes[0, column], t, 1000 * cumulative_score.mean(axis=0), arm, markers=False)
            arm_line(axes[1, column], t, betas.mean(axis=0), arm, markers=False)
        for ax in axes[:, column]:
            ax.axvline(0, color=MUTED, ls=":", lw=1.05, zorder=1)
            ax.set_xlim(t[0], t[-1])
        example = sources["e1_by_group"][profile, ordered[0]["to_profile"], ordered[0]["regime"], V9][0]
        threshold = example["threshold"]
        axes[1, column].axhline(threshold, color=MUTED, ls=":", lw=.9)
        title = "Positive → negative" if column == 0 else "Negative → positive"
        panel_title(axes[0, column], chr(97 + column), f"{title} ($n={len(matched)}$ per arm)")
        panel_title(axes[1, column], chr(99 + column), f"GP trust, recovery threshold {threshold:g}")
        axes[1, column].set_xlabel("Time from plant switch (s)")
    axes[0, 0].set_ylabel("Mean cumulative CTE\nRMSE (mm)")
    axes[1, 0].set_ylabel("Mean GP trust β")
    axes[1, 0].set_ylim(-.023, 1.023)
    figure.suptitle("Suite E1 online switching · saved matched traces", fontsize=10, fontweight="bold")
    arm_legend(figure, (D12, V9))
    return figure


def guidance_cases(sources: dict):
    figure = new_figure(5.1)
    axes = figure.subplots(2, 2)
    keys = {(r["course"], r["profile"], r["arm"], r["mode"]): r for r in sources["e2"]["cases"]}
    profile = "negative_combination"
    combinations = [
        (V9, "monotonic", SERIES[V9].color, "-", "v9 s42 monotonic"),
        (D12, "monotonic", SERIES[D12].color, "--", "D12 monotonic"),
        (V9, "discrete", OKABE_ITO["purple"], "-.", "v9 s42 discrete"),
    ]
    handles = []
    for col, (course, title) in enumerate((("figure8", "Figure-8"), ("survey_line", "Survey line"))):
        map_ax, prog_ax = axes[:, col]
        for arm, mode, color, line, legend in combinations:
            case = keys[course, profile, arm, mode]
            trace = load_trajectory(case, sources["trajectory_hashes"])
            map_ax.plot(trace["x"], trace["y"], color=color, ls=line, lw=1.45 if arm == V9 else 1.0)
            prog_ax.plot(trace["t_s"], trace["nearest_idx"], color=color, ls=line, lw=1.25 if arm == V9 else .9)
            jumps = trace["jump"] == 1
            prog_ax.plot(trace["t_s"][jumps], trace["nearest_idx"][jumps], "x", ms=3.4, color=color)
            if col == 0:
                handles.append(Line2D([], [], color=color, ls=line, label=legend))
        first = keys[course, profile, V9, "monotonic"]
        legacy = keys[course, profile, V9, "discrete"]
        panel_title(map_ax, chr(97 + col), f"{title} executed paths")
        map_ax.set_aspect("equal", adjustable="datalim")
        map_ax.set_xlabel("$x$ (m)")
        map_ax.set_ylabel("$y$ (m)")
        map_ax.xaxis.set_major_locator(MaxNLocator(5))
        map_ax.yaxis.set_major_locator(MaxNLocator(5))
        panel_title(prog_ax, chr(99 + col),
                    f"v9 jumps: {first['jump_count']} monotonic / {legacy['jump_count']} discrete")
        prog_ax.set_xlabel("Time (s)")
        prog_ax.set_ylabel("Nearest waypoint index")
    handles.append(Line2D([], [], color=MUTED, marker="x", ls="", label="Index jump"))
    figure.legend(handles=handles, loc="outside lower center", ncols=4, columnspacing=1.2)
    figure.suptitle("Suite E2 guidance · negative-combination plant · one run per trace",
                   fontsize=10, fontweight="bold")
    return figure


def ros2_live(sources: dict):
    figure = new_figure(5.2)
    grid = figure.add_gridspec(2, 6, height_ratios=(1.35, 1))
    cte_ax = figure.add_subplot(grid[0, :3])
    paired_ax = figure.add_subplot(grid[0, 3:])
    timings = [figure.add_subplot(grid[1, col:col + 2]) for col in (0, 2, 4)]
    ros = sources["ros"]
    scopes = ros["scopes"]
    pooled = scopes["pooled"]
    x = np.arange(4)
    for arm in ROS_ARMS:
        arm_line(cte_ax, x, [1000 * scopes[scope]["arms"][arm][CTE] for scope in ("pooled", *PROFILES)], arm)
    cte_ax.set_xticks(x, COLUMN_LABELS)
    cte_ax.set_ylabel("Mean episode CTE RMSE (mm)")
    sample = pooled["arms"][V9]["planned"]
    panel_title(cte_ax, "a", f"Tracking ($n={sample}$ per arm pooled)")
    rows = [(SERIES[arm].label, pooled["paired"][f"{V9}_vs_{arm}"][CTE]["episode_cluster"], arm)
            for arm in ROS_ARMS if arm != V9]
    _forest(paired_ax, rows)
    paired_ax.set_xlabel("v9 s42 − comparator CTE (mm), 95% CI")
    panel_title(paired_ax, "b", f"Episode clusters ($n={rows[0][1]['n']}$)")

    for idx, (ax, (key, title)) in enumerate(zip(timings, (
        ("horizon_policy_ms", "Horizon policy"),
        ("solver_plus_policy_ms", "Solver + policy"),
        ("freeze_to_publish_e2e_ms", "Freeze to publish"),
    ), strict=True)):
        for y, arm in enumerate(ROS_ARMS):
            row = pooled["arms"][arm][key]
            color = SERIES[arm].color
            ax.hlines(y, row["mean"], row["p99"], color=color, linewidth=1.2)
            ax.plot(row["mean"], y, "o", color=color, ms=4, zorder=3)
            ax.plot(row["p99"], y, "|", color=color, ms=9, zorder=3)
        ax.set_yticks(range(len(ROS_ARMS)), [SERIES[arm].label if idx == 0 else "" for arm in ROS_ARMS])
        ax.set_ylim(len(ROS_ARMS) - .5, -.5)
        ax.set_xlabel("Latency (ms)")
        ax.xaxis.set_major_locator(MaxNLocator(4))
        panel_title(ax, chr(99 + idx), title)
    total = ros["total"]
    total_misses = sum(total[key] for key in DEADLINES[:2])
    distro = ros["configuration"]["ros_distro"].capitalize()
    figure.suptitle(f"ROS 2 {distro} closed-loop audit · {total['all_passed']}/{total['planned']} passed · "
                    f"{total_misses} deadline misses\nLatency markers show mean (●) and P99 (|)",
                    fontsize=9.5, fontweight="bold")
    arm_legend(figure, ROS_ARMS)
    return figure


def generate_figures(paper_dir: Path = PAPER_DIR) -> tuple[Path, ...]:
    sources = load_frozen_sources()
    apply_oe_style()
    output = paper_dir / "figures"
    output.mkdir(parents=True, exist_ok=True)
    renderers = (graphical_abstract, architecture, leverage_and_multiseed, heldout_comparison,
                 regime_and_paired, online_switching, guidance_cases, ros2_live)
    assets = []
    for name, render in zip(FIGURE_NAMES, renderers, strict=True):
        figure = render(sources)
        try:
            pdf, png = (output / f"{name}.{ext}" for ext in ("pdf", "png"))
            figure.savefig(pdf, metadata={"Creator": "paper_oe_v9", "CreationDate": None, "ModDate": None})
            figure.savefig(png, dpi=DPI)
            assets.extend((pdf, png))
        finally:
            plt.close(figure)
    return tuple(assets)


if __name__ == "__main__":
    for path in generate_figures():
        print(path)
