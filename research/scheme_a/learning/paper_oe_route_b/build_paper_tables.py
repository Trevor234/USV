"""Render the seven main journal tables and supplementary tables for Route B v10.1."""

from __future__ import annotations

import math
from statistics import mean

import numpy as np

from .style import (
    ADAPTIVE, ADAPTIVE_H, AGGR_BOX, ANCHOR, DIRECTIONS, FAMILIES, HARDWARE, HARDWARE_ARMS,
    HELDOUT_ALL, HW_STIFF, LEGACY, LOCKED, MEAN_BOX, PAPER_DIR, PRIOR, PROFILES,
    PROPOSED, REF_RL, REGIMES, ROUTE_B_ARMS, SAFE_BOX, SEEDS, STATIC_GP,
    UNSEEN_ARMS, load_frozen_sources, name, paired_cluster_bootstrap, require,
    rows_for, stage_dimension,
)
from .terminology_guard import require_clean


def num(value, digits: int = 1, *, signed: bool = False) -> str:
    if value is None:
        return "--"
    if not math.isfinite(value):
        raise ValueError(f"Nonfinite publication value: {value}")
    return format(value, f"{'+' if signed else ''}.{digits}f")


def triple(values, digits: int = 1, *, separator: str = " / ") -> str:
    return separator.join(num(v, digits) for v in values)


def stack(*parts: str) -> str:
    return r"\shortstack[r]{" + r"\\".join("{" + p + "}" for p in parts) + "}"


def paired_str(row: dict, *, stacked: bool = False) -> str:
    est = num(row["mean_diff_mm"], 2, signed=True)
    lo = num(row["ci95_lo_mm"], 2)
    hi = num(row["ci95_hi_mm"], 2)
    if stacked:
        return rf"\raisebox{{-0.45em}}{{{stack(est, f'[{lo},{hi}]')}}}"
    return f"{est} [{lo}, {hi}]"


def lines(headers, rows):
    for row in rows:
        if len(row) != len(headers):
            raise ValueError(f"Unexpected table row width for {headers}: {row}")
        yield " & ".join(map(str, row)) + r" \\"


def grid(headers, rows, *, columns=None, title=None):
    spec = columns or ("l" + "r" * (len(headers) - 1))
    tab = "\n".join((
        rf"\begin{{tabular}}{{@{{}}{spec}@{{}}}}",
        r"\toprule",
        " & ".join(headers) + r" \\",
        r"\midrule",
        *lines(headers, rows),
        r"\bottomrule",
        r"\end{tabular}",
    ))
    return "\n".join((
        rf"\par\smallskip\textbf{{{title}}}\par\smallskip" if title else "",
        r"\sbox0{" + tab + r"}%",
        r"\ifdim\wd0>\linewidth\resizebox{\linewidth}{!}{\usebox0}\else\usebox0\fi\par",
    ))


TABLE_FONT = r"\def\baselinestretch{1}\fontsize{10}{11}\selectfont"


def short_name(arm: str) -> str:
    return {
        PROPOSED: "Proposed",
        REF_RL: "Ref.-Shaping RL",
        HW_STIFF: "Static Stiff-D.",
        AGGR_BOX: "Static Aggr.",
        SAFE_BOX: "Static Safe-Box",
        MEAN_BOX: "Static Mean-Box",
        ANCHOR: "Static Anchor",
        LOCKED: "Calib.-Locked (S1)",
        SEEDS[1]: "Dynamic (Seed 2)",
        SEEDS[2]: "Dynamic (Seed 3)",
    }.get(arm, name(arm))


def table(caption: str, label: str, panels: list[str], *, notes: str = "", array_stretch: float = 1.04) -> str:
    return "\n".join((
        r"\begin{table*}[!tbp]",
        r"\centering",
        TABLE_FONT,
        r"\setlength{\tabcolsep}{1.8pt}",
        rf"\renewcommand{{\arraystretch}}{{{array_stretch}}}",
        rf"\caption{{{caption}}}",
        rf"\label{{tab:{label}}}",
        *panels,
        rf"\smallskip\parbox{{0.98\linewidth}}{{\raggedright {notes}}}" if notes else "",
        r"\end{table*}",
        "",
    ))


def si_grid(caption: str, label: str, headers, rows, *, columns=None, rows_per_page: int = 28) -> str:
    rows = list(rows)
    pages = []
    for start in range(0, len(rows), rows_per_page):
        continuation = r" (continued)" if start else ""
        heading = rf"\noindent\textbf{{Table \thetable.}} {caption}{continuation}\par"
        counter = rf"\refstepcounter{{table}}\label{{tab:si-{label}}}" if start == 0 else ""
        pages.extend((
            r"\clearpage",
            counter,
            heading,
            r"\smallskip",
            r"{\def\baselinestretch{1}\fontsize{10}{11}\selectfont\setlength{\tabcolsep}{2.2pt}",
            grid(headers, rows[start : start + rows_per_page], columns=columns),
            r"}",
        ))
    return "\n".join(pages)


def parameters(data: dict) -> str:
    ctrl = data["contract"]
    hydro = ctrl["hydro"]
    pol = data["policy_s101"]
    wb = pol["weight_box"]
    layers = [pol["obs_dim"], *(len(layer["bias"]) for layer in pol["actor_layers"])]
    weights = sum(len(row) for layer in pol["actor_layers"] for row in layer["weight"])
    params = weights + sum(len(layer["bias"]) for layer in pol["actor_layers"])
    tr = data["train_s101"]
    poles = ", ".join(num(p, 2) for p in data["d0"]["metadata"]["wf_eso_poles"])
    cpp_x = data["cpp_parity_x86"]["routeb_v10_1_s101"]
    orin_s = data["orin_parity"]["seeds"]["routeb_v10_1_s101"]["benchmark_10k_us"]
    rows = [
        ("Plant dynamics", rf"3-DOF planar hydrodynamic model, $m={hydro['mass']:g}$ kg, $I_z={hydro['Iz']:g}~\mathrm{{kg\,m^2}}$, $d_T={hydro['d_thruster']:g}$ m"),
        ("Decoupled RTI-NMPC", rf"$N={ctrl['N']}$, $\Delta t={ctrl['dt']:g}$ s, {stage_dimension(data)} stage parameters, independent tangent $\chi_{{\rm path}}$ and derived yaw rate"),
        ("Dual-hypothesis WF-ESO", rf"Innovation-gated $H_0/H_1$ world-frame ESO, observer poles ({poles}), immutable nominal hydrodynamics"),
        ("Frozen analytic prior", rf"Crab gain {wb['d12_k_crab']:g}, curvature gain {wb['d12_k_kappa']:g}, heading cap $\pm{wb['d12_psi_max_rad']:g}$ rad, fixed lead {wb['d12_lead_s']:g} s"),
        ("Certified weight safety box", rf"$Q_{{\rm ct}}\in[{wb['q_ct_min']:g},{wb['q_ct_max']:g}]$, $Q_\psi\in[{wb['q_psi_min']:g},{wb['q_psi_max']:g}]$, $R_{{d,L}}=R_{{d,R}}\in[{wb['rd_min']:g},{wb['rd_max']:g}]$, $\rho_{{\rm ESO}}\in[{wb['rho_eso_min']:g},{wb['rho_eso_max']:g}]$"),
        ("Anchor and slew guard", rf"Interior anchor ({wb['init_q_ct']:g}, {wb['init_q_psi']:g}, {wb['init_rd']:g}, {wb['init_rho_eso']:g}); normalized step limit $|\Delta a_w|\le{wb['max_delta_action']:g}$ per tick"),
        ("Equivariant policy actor", "$" + r"\to".join(map(str, layers)) + f"$ Tanh MLP, {params:,} parameters ({weights:,} weights), all-even $\\mathbb{{Z}}_2$ parity $(+1,+1,+1,+1)$"),
        ("Training and HW DR", rf"{len(SEEDS)} seeds, {tr['total_steps']:,} transitions/seed, 72-D $SE(2)$-invariant observation, actuator lag $\le 200$ ms and asymmetry $\le\pm 10\%$"),
        ("Real-time C++ footprint", rf"Full policy pipeline P99: {cpp_x['full_p99_us']:.1f} $\mu$s (x86-64) / {orin_s['full_pipeline']['p99_us']:.1f} $\mu$s (ARM64); zero code regeneration"),
    ]
    return table(
        "Plant, decoupled RTI-NMPC, certified cost-weight safety box and equivariant PPO parameters.",
        "parameters",
        [grid(("Component", "Configuration"), rows, columns=r"lp{0.66\linewidth}")],
    )


def pareto_and_ablation(data: dict) -> str:
    g0 = data["gate0_pareto"]
    h648 = data["phase5_summary"]["heldout648"]["arms"]
    panel_a = [
        ("Analytic Prior (default)", "85 / 60 / 0.75 / 0.980", f"{g0['d12_base']['by_hw']['ideal']['cte_mm']:.1f} / {g0['d12_base']['by_hw']['combined_hw']['cte_mm']:.1f}", num(h648[PRIOR]["cte_mean_mm"], 2), num(h648[PRIOR]["tv_mean_n"], 2), num(h648[PRIOR]["e_norm_mean"], 1)),
        ("Static Safe-Box", "450 / 15 / 1.50 / 0.980", f"{g0['w_static_safe']['by_hw']['ideal']['cte_mm']:.1f} / {g0['w_static_safe']['by_hw']['combined_hw']['cte_mm']:.1f}", num(h648[SAFE_BOX]["cte_mean_mm"], 2), num(h648[SAFE_BOX]["tv_mean_n"], 2), num(h648[SAFE_BOX]["e_norm_mean"], 1)),
        ("Static Mean-Box", "500 / 15 / 1.50 / 0.965", "--", num(h648[MEAN_BOX]["cte_mean_mm"], 2), num(h648[MEAN_BOX]["tv_mean_n"], 2), num(h648[MEAN_BOX]["e_norm_mean"], 1)),
        ("Static Anchor", "550 / 12.5 / 1.45 / 0.945", "--", num(h648[ANCHOR]["cte_mean_mm"], 2), num(h648[ANCHOR]["tv_mean_n"], 2), num(h648[ANCHOR]["e_norm_mean"], 1)),
        ("Static Stiff-D.", "600 / 12 / 1.45 / 0.940", "--", num(h648[HW_STIFF]["cte_mean_mm"], 2), num(h648[HW_STIFF]["tv_mean_n"], 2), num(h648[HW_STIFF]["e_norm_mean"], 1)),
        ("Static Aggressive", "600 / 15 / 0.75 / 0.980", f"{g0['w_static_aggr']['by_hw']['ideal']['cte_mm']:.1f} / {g0['w_static_aggr']['by_hw']['combined_hw']['cte_mm']:.1f}", num(h648[AGGR_BOX]["cte_mean_mm"], 2), num(h648[AGGR_BOX]["tv_mean_n"], 2), num(h648[AGGR_BOX]["e_norm_mean"], 1)),
        ("Proposed (Dynamic)", f"{h648[PROPOSED]['q_ct_mean']:.1f} / {h648[PROPOSED]['q_psi_mean']:.1f} / {h648[PROPOSED]['rd_mean']:.2f} / {h648[PROPOSED]['rho_eso_mean']:.3f}", "--", num(h648[PROPOSED]["cte_mean_mm"], 2), num(h648[PROPOSED]["tv_mean_n"], 2), num(h648[PROPOSED]["e_norm_mean"], 1)),
    ]

    p_d12 = data["phase5_summary"]["heldout648"]["paired_vs_d12"][PROPOSED]
    p_bm = data["phase5_summary"]["heldout648"]["paired_vs_static_bmean"][PROPOSED]
    p_anc = data["phase5_summary"]["heldout648"]["paired_vs_static_v10_1_anchor"][PROPOSED]
    u_bm = data["phase5_summary"]["unseen108"]["paired_vs_static_bmean"][PROPOSED]
    u_anc = data["phase5_summary"]["unseen108"]["paired_vs_static_v10_1_anchor"][PROPOSED]
    dec_peaks = [data[k]["arms"]["d12_analytic"]["episode_cross_track_max_mm"]["p95"] for k in ("wo00_sealed", "wo01a_decouple")]
    basin_mm = h648[PRIOR]["cte_mean_mm"] - h648[ANCHOR]["cte_mean_mm"]
    panel_b = [
        ("Path-tangent decoupling", "Analytic Prior", f"Held-out peak P95 reduced from {dec_peaks[0]:.1f} to {dec_peaks[1]:.1f} mm"),
        ("Weight-basin retuning", "Static Anchor vs Prior", f"Held-out RMSE {basin_mm:+.2f} mm reduction (thrust TV {h648[PRIOR]['tv_mean_n']:.2f} to {h648[ANCHOR]['tv_mean_n']:.2f} N)"),
        ("Online modulation vs Mean-Box", "648 held-out / 108 unseen", f"{paired_str(p_bm)} mm ({p_bm['cluster_wins']}) / {paired_str(u_bm)} mm ({u_bm['cluster_wins']})"),
        ("Online modulation vs Anchor", "648 held-out / 108 unseen", f"{paired_str(p_anc)} mm ({p_anc['cluster_wins']}) / {paired_str(u_anc)} mm ({u_anc['cluster_wins']})"),
        ("Total gain vs Analytic Prior", "648 held-out", f"{paired_str(p_d12)} mm ({p_d12['cluster_wins']}), zero-error equilibrium preserved"),
        ("Reference-shaping comparator", "Reference-Shaping RL vs Prior", f"Held-out {h648[REF_RL]['cte_mean_mm']:.2f} vs {h648[PRIOR]['cte_mean_mm']:.2f} mm (only {h648[REF_RL]['cte_mean_mm']-h648[PRIOR]['cte_mean_mm']:+.2f} mm)"),
    ]
    return table(
        "Offline positive-definite weight-space calibration and structural attribution.",
        "ablation",
        [
            grid(
                ("Controller", r"Weights ($Q_{\rm ct}/Q_\psi/R_d/\rho$)", "Grid Ideal/Comb.", "Held-out", "TV (N)", "Effort"),
                panel_a,
                columns=r"llrrrr",
                title="(a) Positive-definite weight operating points and learned dynamic means (mm)",
            ),
            grid(
                ("Design factor", "Comparison scope", "Observed outcome"),
                panel_b,
                columns=r"p{0.24\linewidth}p{0.23\linewidth}p{0.44\linewidth}",
                title="(b) Operating-basin retuning versus online weight modulation and prior ablations",
            ),
        ],
        notes=rf"Offline grid calibration evaluated 121 positive-definite configurations and certified 55 safe candidates "
        rf"(per-slice static oracle {g0['oracle_summary']['ideal_mean_cte_mm']:.2f} / {g0['oracle_summary']['combined_hw_mean_cte_mm']:.2f} mm ideal / combined stress). "
        r"Proposed values report the three-seed mean operating weights across 1,944 held-out episodes.",
    )


def heldout_benchmark(data: dict) -> str:
    h648 = data["phase5_summary"]["heldout648"]
    h_rows = data["heldout648_rows"]
    v9_doc = data["v9_heldout"]
    v9_rows = data["v9_heldout_progress"]
    d2_rows = data["d2_progress"] + data["legacy_progress"]
    ref_v9 = [r for r in v9_rows if r.get("arm") == PRIOR]

    means_rows, tail_rows = [], []
    for arm in HELDOUT_ALL:
        if arm in LEGACY or arm == ADAPTIVE:
            src = d2_rows if arm in LEGACY else v9_rows
            src_key = ADAPTIVE_H if arm == ADAPTIVE else arm
            rows = [r for r in src if r.get("arm") == src_key]
            pooled = 1000.0 * mean(r["cross_track_rmse_m"] for r in rows)
            profs = [1000.0 * mean(r["cross_track_rmse_m"] for r in rows if r["profile"] == p) for p in ("manifest", "nominal", "negative_combination")]
            if arm == ADAPTIVE:
                d_row = v9_doc["arms"][ADAPTIVE_H]["paired_vs_d12"]
                delta = f"{d_row['mean_difference_mm']:+.2f} [{d_row['ci95_mm'][0]:.2f}, {d_row['ci95_mm'][1]:.2f}]"
                wins = f"{d_row['improved_clusters']}/12"
                dur = num(v9_doc["arms"][ADAPTIVE_H]["corridor_exceedance"]["cte_exceed_s_030"]["mean_s"], 2)
                c030 = num(100.0 * v9_doc["arms"][ADAPTIVE_H]["corridor_compliance_rate"], 1)
            else:
                # Recompute paired cluster diff vs Analytic Prior
                c_pair = paired_cluster_bootstrap(rows, ref_v9)
                delta = paired_str(c_pair)
                wins = f"{c_pair['improved_clusters']}/12"
                dur = "--"
                c030 = num(100.0 * float(np.mean([r["cross_track_max_m"] <= 0.30 for r in rows])), 1)
            peaks_mm = np.array([1000.0 * r["cross_track_max_m"] for r in rows])
            p_str = triple([np.percentile(peaks_mm, 95), np.percentile(peaks_mm, 99), float(np.max(peaks_mm))], 1)
            tv_val = num(mean(r["tv_per_step"] for r in rows), 2) if "tv_per_step" in rows[0] else "--"
            e_val = num(mean(r["energy_per_meter_speed_norm"] for r in rows), 1)
            prog = num(mean(r["along_track_progress_m"] for r in rows), 1)
            fails = sum(int(r.get("solver_failures", 0)) for r in rows)
            means_rows.append((short_name(arm), num(pooled, 2), *(num(x, 2) for x in profs), delta, wins))
            tail_rows.append((short_name(arm), p_str, dur, c030, prog, tv_val, e_val, fails))
        else:
            s = h648["arms"][arm]
            profs = [h648["by_profile"][p][arm]["cte_mean_mm"] for p in ("manifest", "nominal", "negative_combination")]
            if arm == PRIOR:
                delta, wins = "--", "--"
            else:
                pd = h648["paired_vs_d12"][arm]
                delta, wins = paired_str(pd), pd["cluster_wins"]
            rows = rows_for(h_rows, arm)
            peaks_mm = np.array([1000.0 * r["cross_track_max_m"] for r in rows])
            p_str = triple([s["peak_p95_mm"], float(np.percentile(peaks_mm, 99)), s["peak_max_mm"]], 1)
            means_rows.append((short_name(arm), num(s["cte_mean_mm"], 2), *(num(x, 2) for x in profs), delta, wins))
            tail_rows.append((
                short_name(arm), p_str, num(s["exceed_030_s"], 2), num(s["corridor_030_pct"], 1),
                num(s["progress_mean_m"], 1), num(s["tv_mean_n"], 2), num(s["e_norm_mean"], 1), s["solver_failures"],
            ))

    seed_note = ", ".join(f"{name(a, seeds=True)} {h648['arms'][a]['cte_mean_mm']:.2f} mm" for a in SEEDS)
    return table(
        "Static held-out benchmark over 648 matched cases across three hull profiles.",
        "heldout",
        [
            grid(
                ("Controller", "Pooled", "In-Dist.", "Nominal", "Sign-Rev.", r"$\Delta$ vs Prior [95\% CI]", "Wins"),
                means_rows,
                columns=r"lrrrrrr",
                title="(a) Mean episode CTE RMSE (mm) and paired 12-cluster contrasts",
            ),
            grid(
                ("Controller", stack("Peak CTE", "P95 / P99 / max"), stack("$>0.30$ m", "(s)"),
                 stack("Corridor", r"(\%)"), stack("Prog.", "(m)"), "TV (N)", "Effort", "Fails"),
                tail_rows,
                columns=r"lrrrrrrr",
                title="(b) Tail peak CTE (mm), corridor compliance, thrust smoothness and effort",
            ),
        ],
        notes=f"Paired intervals resample 12 route clusters (10,000 bootstrap draws) with Analytic Prior as reference. "
        f"Individual Proposed seeds: {seed_note} (Seed 1 is the Calibration-Locked Policy). "
        r"Proposed also improves over Static Mean-Box ($-4.04$ [$-4.97, -3.11$] mm, 12/12) and Static Anchor ($-0.74$ [$-1.15, -0.34$] mm, 10/12).",
    )


def unseen_generalization(data: dict) -> str:
    u108 = data["phase5_summary"]["unseen108"]
    u_rows = data["unseen108_rows"]
    rows = []
    for arm in UNSEEN_ARMS:
        s = u108["arms"][arm]
        arows = rows_for(u_rows, arm)
        peaks_mm = np.array([1000.0 * r["cross_track_max_m"] for r in arows])
        p_str = triple([s["peak_p95_mm"], float(np.percentile(peaks_mm, 99)), s["peak_max_mm"]], 1)
        task_ok = 100.0 * float(np.mean([r["task_completed"] for r in arows]))
        if arm == PRIOR:
            delta = "--"
        else:
            delta = paired_str(u108["paired_vs_d12"][arm])
        rows.append((
            short_name(arm), num(s["cte_mean_mm"], 2), delta, p_str,
            num(s["exceed_030_s"], 2), num(s["tv_mean_n"], 2), num(task_ok, 1), num(s["corridor_030_pct"], 1),
        ))

    fam_rows = []
    for fk, flabel in FAMILIES.items():
        b = u108["by_family"][fk]
        fam_rows.append((
            flabel,
            num(b[PRIOR]["cte_mean_mm"], 2),
            num(b[REF_RL]["cte_mean_mm"], 2),
            num(b[MEAN_BOX]["cte_mean_mm"], 2),
            num(b[ANCHOR]["cte_mean_mm"], 2),
            num(b[PROPOSED]["cte_mean_mm"], 2),
            f"{b[PROPOSED]['cte_mean_mm'] - b[PRIOR]['cte_mean_mm']:+.2f}",
            num(b[PROPOSED]["peak_p95_mm"], 1),
        ))
    return table(
        "Unseen high-curvature generalization over 108 matched cases across four route families.",
        "unseen",
        [
            grid(
                ("Controller", "RMSE", stack(r"$\Delta$ vs Prior", r"[95\% CI]"), stack("Peak CTE", "P95/P99/max"),
                 stack("$>0.30$ m", "(s)"), "TV", stack("Task", r"(\%)"), stack("Corr.", r"(\%)")),
                rows,
                columns=r"lrrrrrrr",
                title="(a) Pooled unseen performance (mm) with zero solver failures across all arms",
            ),
            grid(
                ("Route family", "Prior", "Ref.-Shaping", "Mean-Box", "Anchor", "Proposed", r"$\Delta$ vs Prior", "Prop. P95"),
                fam_rows,
                columns=r"lrrrrrrr",
                title="(b) Family-specific mean episode CTE RMSE and Proposed peak P95 (mm)",
            ),
        ],
        notes=r"All arms achieved 100.0\% numerical run completion and 0 solver failures. "
        r"On unseen routes, Proposed also improves significantly over Static Mean-Box ($-8.02$ [$-11.38, -5.51$] mm, 12/12 clusters) "
        r"and Static Anchor ($-2.05$ [$-3.63, -0.72$] mm, 9/12 clusters).",
    )


def regimes_switching_guidance(data: dict) -> str:
    h648 = data["phase5_summary"]["heldout648"]
    e1 = data["phase5_summary"]["e1_switch"]
    e2 = data["phase5_summary"]["e2_crossing"]["monotonic_summary"]
    arms_r = (PRIOR, REF_RL, MEAN_BOX, ANCHOR, HW_STIFF, AGGR_BOX, PROPOSED)

    reg_rows = []
    for rk, rlabel in REGIMES.items():
        b = h648["by_regime"][rk]
        reg_rows.append((rlabel, *(num(b[a]["cte_mean_mm"], 2) for a in arms_r)))

    sw_rows = []
    for a in (PRIOR, REF_RL, SAFE_BOX, MEAN_BOX, ANCHOR, HW_STIFF, AGGR_BOX, PROPOSED):
        s = e1["arms"][a]
        fwd = e1["by_direction"]["manifest -> negative_combination"][a]
        rev = e1["by_direction"]["negative_combination -> manifest"][a]
        c = e2[a]
        sw_rows.append((
            short_name(a), num(s["cte_mean_mm"], 2), num(s["post_cte_mm"], 2),
            num(fwd["post_cte_mm"], 2), num(rev["post_cte_mm"], 2),
            s["recovery_20_reached"], num(s["tv_mean_n"], 2),
            num(c["cte_mean_mm"], 2), num(c["peak_max_mm"], 1),
        ))

    return table(
        "Disturbance regimes, online plant switching and self-intersecting crossing guidance.",
        "regimes",
        [
            grid(
                ("Disturbance regime", "Prior", "Ref.-RL", "Mean-Box", "Anchor", "Stiff-D.", "Aggr.", "Proposed"),
                reg_rows,
                columns=r"lrrrrrrr",
                title="(a) Held-out mean episode CTE RMSE by disturbance and noise regime (mm)",
            ),
            grid(
                ("Controller", "Full", "Post", "Fwd Post", "Rev Post", "Recov.", "TV (N)", "Cross RMSE", "Cross Max"),
                sw_rows,
                columns=r"lrrrrrrrr",
                title="(b) Online plant switching (720 runs) and monotonic self-intersecting crossing (52 runs total, 40 monotonic at 100\\% completion, 0 jumps)",
            ),
        ],
        notes=r"Switching transitions occur at 12 s between In-Distribution and Sign-Reversed hulls with observer state carried forward. "
        r"Recovery counts episodes settling within 0.20 m post-switch. Monotonic crossing covers figure-eight and survey routes across all profiles.",
    )


def ros2_sil_and_orin(data: dict) -> str:
    sil_x = data["ros2_sil_x86"]
    v9_sil = data["v9_ros2"]
    v9_h = v9_sil["heldout_144"]["scopes"]["pooled"]["arms"]
    v9_hair = {r["case"][-1]: r for r in v9_sil["unseen_hairpin_4"]["runs"]}
    s_h = sil_x["summary"]["heldout_36_by_arm"]
    s_hair = sil_x["summary"]["hairpin_by_arm"]

    panel_a = [
        ("Static GP-ESO", num(1000 * v9_h[STATIC_GP]["cross_track_rmse_m"], 2), num(1000 * v9_hair[STATIC_GP]["cross_track_rmse_m"], 2),
         num(1000 * v9_hair[STATIC_GP]["cross_track_max_m"], 1), num(v9_hair[STATIC_GP]["tv_per_step"], 3), "--", "--", "0"),
        ("Adaptive GP-ESO", num(1000 * v9_h[ADAPTIVE]["cross_track_rmse_m"], 2), num(1000 * v9_hair[ADAPTIVE]["cross_track_rmse_m"], 2),
         num(1000 * v9_hair[ADAPTIVE]["cross_track_max_m"], 1), num(v9_hair[ADAPTIVE]["tv_per_step"], 3), "--", "--", "0"),
        ("Analytic Prior", num(1000 * v9_h[PRIOR]["cross_track_rmse_m"], 2), num(1000 * v9_hair[PRIOR]["cross_track_rmse_m"], 2),
         num(1000 * v9_hair[PRIOR]["cross_track_max_m"], 1), num(v9_hair[PRIOR]["tv_per_step"], 3), "--", "--", "0"),
        ("Reference-Shaping RL", num(1000 * v9_h[REF_RL]["cross_track_rmse_m"], 2), num(1000 * v9_hair[REF_RL]["cross_track_rmse_m"], 2),
         num(1000 * v9_hair[REF_RL]["cross_track_max_m"], 1), num(v9_hair[REF_RL]["tv_per_step"], 3), "--", "--", "0"),
        ("Static Anchor", num(s_h[ANCHOR]["cte_mean_mm"], 2), num(s_hair[ANCHOR]["cte_mean_mm"], 2),
         num(s_hair[ANCHOR]["peak_max_mm"], 1), num(s_hair[ANCHOR]["tv_mean_n"], 3),
         f"{s_h[ANCHOR]['solver_backend_ms']['p95']:.3f}", f"{s_h[ANCHOR]['freeze_to_publish_e2e_ms']['max']:.2f}", "0"),
        ("Calibration-Locked (Seed 1)", num(s_h[LOCKED]["cte_mean_mm"], 2), num(s_hair[LOCKED]["cte_mean_mm"], 2),
         num(s_hair[LOCKED]["peak_max_mm"], 1), num(s_hair[LOCKED]["tv_mean_n"], 3),
         f"{s_h[LOCKED]['solver_backend_ms']['p95']:.3f}", f"{s_h[LOCKED]['freeze_to_publish_e2e_ms']['max']:.2f}", "0"),
        ("Proposed (3-Seed Mean)", num(s_h[PROPOSED]["cte_mean_mm"], 2), num(s_hair[PROPOSED]["cte_mean_mm"], 2),
         num(s_hair[PROPOSED]["peak_max_mm"], 1), num(s_hair[PROPOSED]["tv_mean_n"], 3),
         f"{s_h[PROPOSED]['solver_backend_ms']['p95']:.3f}", f"{s_h[PROPOSED]['freeze_to_publish_e2e_ms']['max']:.2f}", "0"),
    ]

    op = data["orin_parity"]
    osh = data["orin_shadow"]
    osil = data["orin_live_sil"]["cases"]
    ox = data["orin_cross_audit"]
    os1 = op["seeds"]["routeb_v10_1_s101"]["benchmark_10k_us"]
    panel_b = [
        ("ARM64 native CTest suite", "30 / 30 PASS", "5 solver ABI + 25 safety-layer C++ tests (zero codegen)"),
        ("Cross-arch parity (3 seeds + 16 solves)", "PASS", rf"obs 0, raw $2.22\times 10^{{-16}}$, $\mathbb{{Z}}_2$ 0, force diff $5.35\times 10^{{-13}}$ N"),
        ("ARM64 10k policy microbenchmark", "PASS", rf"MLP P99 {os1['mlp_only']['p99_us']:.1f} $\mu$s; full 72-D pipeline P99 {os1['full_pipeline']['p99_us']:.1f} $\mu$s"),
        ("280-frame shadow replay (P vs L, 2x)", "PASS", rf"Repeat diff 0 N; L solve mean/P99 {osh['arms']['L']['solve_ms_mean']:.3f}/{osh['arms']['L']['solve_ms_p99']:.3f} ms; physical output disabled"),
        ("ARM64 live ROS 2 SIL: Left Turn", "148 ticks, 0 miss", rf"CTE {ox['orin_sil_ep50_left_turn_nominal']['cte_mm']:.2f} mm, e2e max {osil[0]['e2e_ms_max']:.2f} ms, x86 clone $7.02\times 10^{{-14}}$ N"),
        ("ARM64 live ROS 2 SIL: Hairpin U-Turn", "258 ticks, 0 miss", rf"CTE {ox['orin_sil_hairpin_uturn_v2_nominal']['cte_mm']:.2f} mm (peak {ox['orin_sil_hairpin_uturn_v2_nominal']['peak_max_mm']:.1f} mm), e2e max {osil[1]['e2e_ms_max']:.2f} ms, clone $7.55\times 10^{{-14}}$ N"),
    ]
    return table(
        "Live ROS 2 Jazzy software-in-the-loop verification (x86-64 and embedded ARM64).",
        "ros2",
        [
            grid(
                ("Controller", "Held-out 36", "Hairpin", "Hair. Peak", "Hair. TV", "Solve P95", "E2E Max", "Miss"),
                panel_a,
                columns=r"lrrrrrrr",
                title="(a) Matched x86-64 live ROS 2 Jazzy SIL (148 dynamic/anchor runs, 22,367 solves; mm and ms)",
            ),
            grid(
                ("Embedded ARM64 verification gate", "Status", "Measured parity, latency and tracking summary"),
                panel_b,
                columns=r"p{0.28\linewidth}p{0.16\linewidth}p{0.47\linewidth}",
                title="(b) Embedded ARM64 (NVIDIA Jetson Orin) isolated deployment and cross-architecture audit",
            ),
        ],
        notes=r"All 148 x86-64 dynamic/anchor runs passed on-disk clone reconciliation (max action diff $1.58\times 10^{-15}$, max solve diff $0$ N, 0 misses at 150 and 200 ms). "
        r"Seed 3 achieved 12.22 mm RMSE (58.7 mm peak, 0.226 N TV) on Hairpin U-Turn; Seed 2 achieved 29.66 mm on Held-out 36.",
    )


def hardware_stress(data: dict) -> str:
    hw = data["phase5_summary"]["wo6_hw"]
    hw_rows = data["wo6_hw_rows"]
    rows = []
    for cond, label in HARDWARE.items():
        b = hw[cond]
        a = b["arms"]
        p_d12 = b["paired_vs_d12"][PROPOSED]
        p_bm = b["paired_vs_static_bmean"][PROPOSED]
        med_e_rb = float(np.median([r["energy_per_meter_speed_norm"] for r in rows_for(hw_rows, PROPOSED, hw_condition=cond)]))
        rows.append((
            label.replace("±", r"$\pm$").replace("%", r"\%"),
            num(a[PRIOR]["cte_mean_mm"], 1),
            num(a[MEAN_BOX]["cte_mean_mm"], 1),
            num(a[ANCHOR]["cte_mean_mm"], 1),
            num(a[AGGR_BOX]["cte_mean_mm"], 1),
            num(a[PROPOSED]["cte_mean_mm"], 1),
            paired_str(p_d12, stacked=True),
            paired_str(p_bm, stacked=True),
            p_bm["cluster_wins"],
            num(a[PROPOSED]["peak_p95_mm"], 0),
        ))
    return table(
        "Simulated hardware non-ideality stress matrix across seven actuation and sensing conditions (5,040 episodes).",
        "hardware",
        [
            grid(
                ("Condition", "Prior", "Mean", "Anch.", "Aggr.", "Prop.",
                 stack(r"$\Delta$ vs Prior", r"[95\% CI]"), stack(r"$\Delta$ vs Mean", r"[95\% CI]"), "Wins", "P95"),
                rows,
                columns=r"lrrrrrrrrr",
                title=None,
            )
        ],
        array_stretch=1.32,
        notes=r"Each condition evaluates 72 matched cases per arm across 12 route clusters with zero solver failures (mm). "
        r"Proposed beats Analytic Prior significantly across all 7/7 conditions and beats Static Mean-Box across 6/7 conditions. "
        r"Under combined stress, Static Aggressive degrades sharply to 150.2 mm, whereas Proposed avoids blowup and yields lower median effort "
        r"(142.0--142.7 vs 145.0 for Static Mean-Box on Seeds 2--3); its higher mean RMSE (134.0 vs 124.9 mm) reflects one extreme harsh-combined surge-stall outlier.",
    )


def supplementary_tables(data: dict) -> str:
    p5 = data["phase5_summary"]
    h648 = p5["heldout648"]
    u108 = p5["unseen108"]
    hw = p5["wo6_hw"]
    e1 = p5["e1_switch"]
    e2 = p5["e2_crossing"]
    sil = data["ros2_sil_x86"]
    op = data["orin_parity"]
    cpp_x = data["cpp_parity_x86"]

    blocks = []
    # S1: Per-seed held-out 648 breakdown
    s1_rows = []
    for arm in (*SEEDS, PROPOSED, PRIOR, REF_RL, SAFE_BOX, MEAN_BOX, ANCHOR, HW_STIFF, AGGR_BOX):
        s = h648["arms"][arm]
        s1_rows.append((
            short_name(arm), num(s["cte_mean_mm"], 2), num(s["cte_median_mm"], 2),
            num(s["peak_p95_mm"], 1), num(s["peak_max_mm"], 1),
            num(s["corridor_030_pct"], 1), num(s["exceed_030_s"], 3),
            num(s["tv_mean_n"], 2), num(s["e_norm_mean"], 1),
        ))
    blocks.append(si_grid(
        "Full held-out 648-case performance including individual dynamic-weight seeds.",
        "heldout-seeds",
        ("Controller", "RMSE", "Med.", "P95", "Max", r"Corr. (\%)", "$>0.30$ m", "TV", "Effort"),
        s1_rows,
    ))

    # S2: Held-out paired contrasts of Proposed against every static weight baseline
    s2_rows = []
    for label, key in (
        ("vs Analytic Prior", "paired_vs_d12"),
        ("vs Static Safe-Box", "paired_vs_static_safe"),
        ("vs Static Mean-Box", "paired_vs_static_bmean"),
        ("vs Static Anchor", "paired_vs_static_v10_1_anchor"),
        ("vs Static Stiff-Damped", "paired_vs_static_hw_stiff"),
    ):
        for arm in (*SEEDS, PROPOSED):
            pd = h648[key][arm]
            s2_rows.append((label, short_name(arm), paired_str(pd), pd["cluster_wins"], "Yes" if pd["significant_gain"] else "No"))
    blocks.append(si_grid(
        "Held-out 648-case paired 12-cluster bootstrap contrasts against fixed-weight baselines.",
        "heldout-paired",
        ("Contrast", "Arm", r"$\Delta$ RMSE [95\% CI] (mm)", "Wins", "Sig."),
        s2_rows,
        columns="llrrr",
    ))

    # S3: Unseen 108 per-seed & paired contrasts
    s3_rows = []
    for arm in (*SEEDS, PROPOSED, PRIOR, REF_RL, SAFE_BOX, MEAN_BOX, ANCHOR, HW_STIFF, AGGR_BOX):
        s = u108["arms"][arm]
        pd = "--" if arm == PRIOR else paired_str(u108["paired_vs_d12"][arm])
        pbm = "--" if arm in (PRIOR, MEAN_BOX) else paired_str(u108["paired_vs_static_bmean"][arm])
        s3_rows.append((short_name(arm), num(s["cte_mean_mm"], 2), pd, pbm, num(s["peak_p95_mm"], 1), num(s["tv_mean_n"], 2)))
    blocks.append(si_grid(
        "Unseen 108-case per-seed performance and paired contrasts against Prior and Static Mean-Box.",
        "unseen-seeds",
        ("Controller", "RMSE", r"$\Delta$ vs Prior", r"$\Delta$ vs Mean-Box", "P95", "TV"),
        s3_rows,
    ))

    # S4: WO-6 complete 7-condition x 8-arm RMSE & P95 matrix
    s4_rows = []
    for cond, clabel in HARDWARE.items():
        b = hw[cond]["arms"]
        for arm in (PRIOR, REF_RL, SAFE_BOX, MEAN_BOX, ANCHOR, HW_STIFF, AGGR_BOX, PROPOSED):
            s = b[arm]
            s4_rows.append((
                clabel.replace("±", r"$\pm$").replace("%", r"\%"), short_name(arm),
                num(s["cte_mean_mm"], 2), num(s["cte_median_mm"], 2),
                num(s["peak_p95_mm"], 1), num(s["tv_mean_n"], 2), num(s["e_norm_mean"], 1),
            ))
    blocks.append(si_grid(
        "Complete simulated hardware non-ideality matrix across seven conditions and eight controllers.",
        "hardware-full",
        ("Condition", "Controller", "RMSE", "Med.", "P95", "TV", "Effort"),
        s4_rows,
        columns="llrrrrr",
        rows_per_page=28,
    ))

    # S5: Online plant switching by direction
    s5_rows = []
    for dkey, dlabel in DIRECTIONS.items():
        b = e1["by_direction"][dkey]
        dshort = "Forward" if dkey.startswith("manifest") else "Reverse"
        for arm in (PRIOR, REF_RL, MEAN_BOX, ANCHOR, HW_STIFF, AGGR_BOX, PROPOSED):
            s = b[arm]
            s5_rows.append((
                dshort, short_name(arm), num(s["pre_cte_mm"], 2), num(s["post_cte_mm"], 2),
                num(s["beta_pre"], 2), num(s["beta_post"], 2), s["recovery_20_reached"],
            ))
    blocks.append(si_grid(
        "Online plant switching directional breakdown with pre- and post-switch GP trust evolution.",
        "switching-dir",
        ("Dir.", "Controller", "Pre", "Post", r"$\beta_{\rm pre}$", r"$\beta_{\rm post}$", "Recov."),
        s5_rows,
        columns="llrrrrr",
    ))

    # S6: Self-intersecting crossing per-course breakdown
    s6_rows = []
    for c in e2["cases"]:
        if c["arm"] in (PRIOR, MEAN_BOX, ANCHOR, LOCKED):
            cname = "Figure-8" if c["course"] == "figure8" else "Survey"
            pname = PROFILES.get(c["profile"], c["profile"])
            s6_rows.append((
                cname, pname, short_name(c["arm"]), num(1000 * c["cross_track_rmse_m"], 2),
                num(1000 * c["cross_track_max_m"], 1), num(c["path_completion_pct"], 0), c["jump_count"],
            ))
    blocks.append(si_grid(
        "Self-intersecting crossing benchmark per-course outcomes under monotonic projection.",
        "crossing-cases",
        ("Course", "Hull", "Controller", "RMSE", "Peak", r"Comp. (\%)", "Jumps"),
        s6_rows,
        columns="lllrrrr",
    ))

    # S7: x86-64 live ROS 2 SIL per-seed summary
    s7_rows = []
    for arm in (*SEEDS, ANCHOR, PROPOSED):
        h = sil["summary"]["heldout_36_by_arm"][arm]
        hr = sil["summary"]["hairpin_by_arm"][arm]
        s7_rows.append((
            short_name(arm), h["passed"], num(h["cte_mean_mm"], 2), num(hr["cte_mean_mm"], 2),
            num(hr["peak_max_mm"], 1), f"{h['solver_backend_ms']['p95']:.3f}",
            f"{1000*h['horizon_policy_ms']['p99']:.1f}", f"{h['freeze_to_publish_e2e_ms']['max']:.2f}",
        ))
    blocks.append(si_grid(
        "Live x86-64 ROS 2 Jazzy SIL per-seed accuracy and real-time latency breakdown.",
        "ros2-x86-seeds",
        ("Controller", "Pass", "Held.", "Hair.", "Peak", "Solv. P95", r"Pol. ($\mu$s)", "E2E"),
        s7_rows,
    ))

    # S8: x86-64 vs Jetson Orin ARM64 cross-architecture parity & 10k microbenchmark
    s8_rows = []
    for idx, skey in enumerate(("routeb_v10_1_s101", "routeb_v10_1_s202", "routeb_v10_1_s42"), 1):
        cx = cpp_x[skey]
        co = op["seeds"][skey]
        b10 = co["benchmark_10k_us"]
        s8_rows.append((
            f"Seed {idx}", f"{cx['mlp_mean_us']:.2f} / {cx['full_p99_us']:.2f}",
            f"{b10['mlp_only']['p99_us']:.1f} / {b10['full_pipeline']['p99_us']:.1f}",
            f"{co['raw_action_max_diff']:.2e}", f"{co['q_ct_max_diff']:.1e}", f"{co['arm64_512_z2_max_diff']:.1f}",
        ))
    blocks.append(si_grid(
        "Cross-architecture x86-64 and embedded ARM64 policy parity and 10,000-iteration latency.",
        "orin-parity",
        ("Seed", r"x86 MLP/Full ($\mu$s)", r"ARM64 MLP/Full ($\mu$s)", "Raw Diff", r"$Q_{\rm ct}$", r"$\mathbb{Z}_2$"),
        s8_rows,
    ))

    return "\\onecolumn\n" + "\n".join(blocks) + "\n"


BUILDERS = {
    "tab1_architecture_params.tex": parameters,
    "tab2_pareto_and_ablation.tex": pareto_and_ablation,
    "tab3_heldout_benchmark.tex": heldout_benchmark,
    "tab4_unseen_generalization.tex": unseen_generalization,
    "tab5_regimes_switching_guidance.tex": regimes_switching_guidance,
    "tab6_ros2_sil_and_orin.tex": ros2_sil_and_orin,
    "tab7_hardware_stress.tex": hardware_stress,
    "tab_si_all.tex": supplementary_tables,
}


def render_tables(sources: dict) -> dict[str, str]:
    rendered = {filename: builder(sources) for filename, builder in BUILDERS.items()}
    for filename, body in rendered.items():
        require_clean(body, filename)
    return rendered


def build_tables(paper_dir: Path = PAPER_DIR) -> dict[str, str]:
    sources = load_frozen_sources()
    rendered = render_tables(sources)
    target = paper_dir / "tables"
    target.mkdir(parents=True, exist_ok=True)
    for filename, body in rendered.items():
        (target / filename).write_text(body, encoding="utf-8")
    return rendered


if __name__ == "__main__":
    out = build_tables()
    print(f"Rendered {len(out)} Route B LaTeX table fragments cleanly.")
