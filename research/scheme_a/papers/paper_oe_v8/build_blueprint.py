"""Render the v8 manuscript blueprint and validate its front matter."""

from __future__ import annotations

import re
from string import Template

from .build_paper_tables import METRICS, ROS_COMPARISONS
from .style import BASELINE, CONTRACT_SHA256, ENSEMBLE, NO_GATE, PAPER_DIR, SERIES_STYLES, SMOOTH, load_frozen_sources

CTE, ENERGY, NORM, TV = (key for key, _, _ in METRICS)


class Blueprint(Template):
    delimiter = "@"


def _effect(stats: dict, scale: int = 1) -> str:
    mean, low, high = (stats[k] * scale for k in ("mean_diff", "bootstrap_ci95_low", "bootstrap_ci95_high"))
    return f"{mean:+.4f} [{low:+.4f}, {high:+.4f}], *p* = {stats['wilcoxon_p']:.3g}"


def validate_front_matter(markdown: str) -> tuple[list[int], int]:
    highlights = markdown.split("## Highlights\n\n", 1)[1].split("\n\n", 1)[0].splitlines()
    lengths = [len(line.removeprefix("- ")) for line in highlights]
    abstract = markdown.split("## Abstract\n\n", 1)[1].split("\n\n", 1)[0]
    words = len(re.findall(r"\S+", abstract))
    if not 3 <= len(highlights) <= 5 or any(length > 85 for length in lengths):
        raise ValueError(f"Highlights exceed the format limits: {lengths}")
    if not 0 < words <= 250:
        raise ValueError(f"Abstract has {words} words")
    return lengths, words


def render_blueprint(src: dict) -> str:
    contract = src["contract"]
    calibration = src["calibration"]
    primary = calibration["primary"]
    cal_meta = calibration["metadata"]
    ranking = calibration["selection"]["ranking"]
    selected = ranking[str(primary["lambda_pi"])]
    suite = src["suite_ab"]
    suite_meta = suite["metadata"]
    r0, _, _, _, r4, r5 = src["regimes"]
    pairs = suite["paired"]["Pooled"]
    locked = pairs[SMOOTH][BASELINE]
    gate = pairs[SMOOTH][NO_GATE]
    ensemble = pairs[ENSEMBLE][BASELINE]
    spread = suite["five_seed_mean_std"]["Pooled"]
    ros = src["ros2"]
    total = ros["total"]
    telemetry = ros["arms"][SMOOTH]["ppo_telemetry"]
    live = ros["paired"][ROS_COMPARISONS[BASELINE]]
    live_gate = ros["paired"][ROS_COMPARISONS[NO_GATE]]
    case_doc = src["case_study"]
    cases = case_doc["cases"]
    case_meta = case_doc["metadata"]
    figure_eight = cases["figure8"]
    eso = src["wf_eso"]
    variants = suite["phase_b_pareto"]["variants"]

    abstract = (
        "Twin-thruster unmanned surface vehicles must follow survey paths under hydrodynamic mismatch, "
        "environmental loads, and noisy navigation. We combine a reflection-symmetrized sparse Gaussian "
        "process, a world-frame extended state observer, and nonlinear model predictive control with "
        "drag-feedforward effort shaping. A proximal policy optimization prior trained with an explicit "
        "one-tick delay enters the deployed optimizer as a smoothly weighted first-stage preference. "
        f"On {locked[CTE]['N']} held-out matched cases spanning {len(src['regimes'])} regimes, the locked "
        f"policy changed cross-track root-mean-square error by {1000 * locked[CTE]['mean_diff']:+.3f} mm, "
        f"thrust-squared effort per metre by {locked[ENERGY]['mean_diff']:+.3f} N² s/m, "
        f"and thrust variation per step by {locked[TV]['mean_diff']:+.4f} N relative to Gaussian "
        "process and disturbance-observer control. On the nominal and negative-mismatch plants, the same "
        "policy reduced raw thrust effort at the cost of higher tracking error versus that comparator. "
        f"All {total['all_passed']} live ROS 2 Jazzy "
        "software-in-the-loop episodes passed the runner, checker, and three clone gates. "
        f"The freeze-to-publish latency had a {total['freeze_to_publish_e2e_ms']['p99']:.3f} ms "
        "99th percentile on the audit host, with no observed deadline misses. The live tracking "
        "difference against the Gaussian process and observer baseline had a confidence interval "
        "spanning zero. A separate figure-eight simulation illustrates how local reference search "
        "can prevent progress-index jumps at a crossing."
    )
    highlights = [
        "A world-frame observer complements a reflection-symmetrized GP residual.",
        "Drag feedforward shapes common-mode thrust in constrained path following.",
        "Delay-matched PPO supplies a smoothly weighted first-stage thrust prior.",
        f"The locked policy reduced tracking error and effort over {locked[CTE]['N']} matched cases.",
        f"All {total['all_passed']} live ROS 2 simulation episodes passed the audit.",
    ]

    mismatch_rows = []
    for profile, group in suite["mismatch_common_regimes"].items():
        values = group["Pooled"]
        a, b = values[SMOOTH], values[BASELINE]
        metrics = " | ".join(f"{(a[key] - b[key]) * scale:+.3f}" for key, _, scale in METRICS)
        mismatch_rows.append(
            f"| `{profile}` | {a['episodes']} | {a[CTE] * 1000:.3f} | "
            f"{values['dob_nmpc'][CTE] * 1000:.3f} | {metrics} |"
        )

    phase_b_rows = []
    for regime in (r0, r4):
        for name, measurements in variants.items():
            row = measurements[regime]
            phase_b_rows.append(
                f"| {regime.split('_')[0]} | `{name}` | {row['along_track_progress_m']:.2f} | "
                f"{row['signed_surge_error_mps']:+.4f} | {row[CTE] * 1000:.2f} | "
                f"{row[ENERGY]:.3f} | {row[NORM]:.3f} | {row[TV]:.3f} |"
            )

    case_rows = []
    for course, modes in cases.items():
        for mode, row in modes.items():
            case_rows.append(
                f"| {course} | {mode} | {row['jump_count']} | {row['backward_resets']} | "
                f"{row['path_completion_pct']:.1f} | {1000 * row[CTE]:.1f} | "
                f"{1000 * row['cross_track_max_m']:.1f} | {row[ENERGY]:.2f} | {row['solver_failures']} |"
            )

    heldout = suite["mismatch_common_regimes"]["heldout_combination"]["Pooled"]
    cheapest = min(heldout, key=lambda arm: heldout[arm][ENERGY])
    lowest_normalized = min(heldout, key=lambda arm: heldout[arm][NORM])
    checks = selected["seed_checks"][str(primary["seed"])]
    ros_config = ros["configuration"]
    deadline_ms = contract["deadline_ns"] / 1e6
    tick_ms = contract["T_ns"] / 1e6

    substitutions = {
        "highlights": "\n".join(f"- {item}" for item in highlights),
        "abstract": abstract,
        "contract_hash": CONTRACT_SHA256,
        "policy_hash": primary["onnx"]["sha256"],
        "q": contract["Q"], "qf": contract["Qf_scale"],
        "r": "[" + ", ".join(f"{x:.2f}" for x in contract["R"]) + "]",
        "rd": contract["Rd"], "drag_gain": contract["drag_ff_gain"],
        "lead": f"{contract['reference_lead_s']:.2f}",
        "slew": contract["backend_rate_n_s"], "thrust": contract["command_max_n"],
        "horizon": contract["N"], "dt": contract["dt"], "cruise": contract["cruise_speed"],
        "substeps": src["pareto"]["metadata"]["rk4_substeps"],
        "force_pole": f"{eso['dob_pole_force']:.2f}", "moment_pole": f"{eso['dob_pole_moment']:.2f}",
        "policy_seed": primary["seed"], "checkpoint": primary["checkpoint"], "lambda_pi": primary["lambda_pi"],
        "training_seeds": ", ".join(map(str, cal_meta["training_seeds"])),
        "authority_grid": ", ".join(ranking),
        "cal_pairs": calibration["baseline"]["Pooled"]["metrics"]["episodes"],
        "cal_passed": sum(selected["ensemble_checks"].values()), "cal_checks": len(selected["ensemble_checks"]),
        "seed_passed": sum(checks.values()), "seed_checks": len(checks),
        "cal_gain": f"{100 * selected['joint_fractional_gain']:.3f}",
        "regime_count": len(src["regimes"]), "offsets": len(suite_meta["seed_offsets"]), "ticks": suite_meta["ticks"],
        "path_count": len({row["episode_name"] for row in suite["five_seed_matched_cases"]}),
        "matched": locked[CTE]["N"],
        "bootstrap_samples": f"{suite_meta['bootstrap_samples']:,}", "bootstrap_seed": suite_meta["bootstrap_seed"],
        "tie_mm": f"{suite_meta['cte_tie_tolerance_m'] * 1000:g}",
        "suite_a_runs": f"{suite_meta['task_counts']['a']:,}", "suite_b_runs": f"{suite_meta['task_counts']['b']:,}",
        "nmpc_runs": f"{suite['solver_verification']['nmpc_runs']:,}",
        "failed_ticks": suite["solver_verification"]["solver_failure_ticks"],
        "a_cte": _effect(locked[CTE], 1000), "a_raw": _effect(locked[ENERGY]),
        "a_norm": _effect(locked[NORM]), "a_tv": _effect(locked[TV]),
        "ens_cte": _effect(ensemble[CTE], 1000), "ens_raw": _effect(ensemble[ENERGY]),
        "ens_norm": _effect(ensemble[NORM]), "ens_tv": _effect(ensemble[TV]),
        "seed_spread": ", ".join(f"{spread[k]['mean'] * scale:.3f} ± {spread[k]['sample_std'] * scale:.3f}"
                                 for k, _, scale in METRICS),
        "gate_cte": _effect(gate[CTE], 1000), "gate_raw": _effect(gate[ENERGY]),
        "gate_norm": _effect(gate[NORM]), "gate_tv": _effect(gate[TV]),
        "r5_cte": _effect(suite["paired"][r5][SMOOTH][BASELINE][CTE], 1000),
        "r5_norm": _effect(suite["paired"][r5][SMOOTH][BASELINE][NORM]),
        "mass_change": f"{100 * (src['negative_plant_scales']['mass'] - 1):+.0f}",
        "damping_change": f"{100 * (src['negative_plant_scales']['Xu'] - 1):+.0f}",
        "pareto_leads": ", ".join(f"{x:.2f}" for x in src["pareto"]["metadata"]["reference_leads_s"]),
        "phase_b_rows": "\n".join(phase_b_rows),
        "mismatch_rows": "\n".join(mismatch_rows),
        "lowest_raw_arm": SERIES_STYLES[cheapest].name, "lowest_raw": f"{heldout[cheapest][ENERGY]:.3f}",
        "lowest_norm_arm": SERIES_STYLES[lowest_normalized].name,
        "lowest_norm": f"{heldout[lowest_normalized][NORM]:.3f}",
        "ros_planned": total["planned"], "ros_passed": total["all_passed"],
        "ros_per_arm": ros["arms"][SMOOTH]["planned"], "workers": ros_config["workers"],
        "decisions": ros_config["stop_after_decisions"], "ros_samples": f"{total['solver_backend_ms']['count']:,}",
        "ref_error": f"{total['clone_reference_max_abs_diff']:.3g}",
        "res_error": f"{total['clone_residual_max_abs_diff']:.3g}",
        "solve_error": f"{total['clone_solve_max_abs_diff_n']:g}",
        "native_mean": f"{total['solver_backend_ms']['mean']:.3f}",
        "native_p99": f"{total['solver_backend_ms']['p99']:.3f}",
        "native_max": f"{total['solver_backend_ms']['max']:.3f}",
        "e2e_p99": f"{total['freeze_to_publish_e2e_ms']['p99']:.3f}",
        "e2e_max": f"{total['freeze_to_publish_e2e_ms']['max']:.3f}",
        "deadline_ms": f"{deadline_ms:g}", "tick_ms": f"{tick_ms:g}",
        "ros_misses": "/".join(str(total[k]) for k in ("deadline_150ms_misses", "deadline_200ms_misses",
                                                        "job_deadline_rejections", "worker_original_deadline_misses")),
        "live_cte": _effect(live[CTE], 1000), "live_raw": _effect(live[ENERGY]),
        "live_norm": _effect(live[NORM]), "live_tv": _effect(live[TV]),
        "live_gate_cte": _effect(live_gate[CTE], 1000), "live_gate_raw": _effect(live_gate[ENERGY]),
        "live_gate_norm": _effect(live_gate[NORM]), "live_gate_tv": _effect(live_gate[TV]),
        "attenuated": f"{telemetry['smooth_gate_attenuated_jobs']:,}",
        "submitted": f"{telemetry['submitted_jobs']:,}", "mean_authority": f"{telemetry['lambda_pi']['mean']:.5f}",
        "case_rows": "\n".join(case_rows),
        "window_back": case_meta["search_window_back"], "window_ahead": case_meta["search_window_ahead"],
        "spacing": case_meta["ordered_gate_spacing_m"], "radius": case_meta["ordered_gate_radius_m"],
        "old_jumps": figure_eight["global"]["jump_count"], "new_jumps": figure_eight["monotonic"]["jump_count"],
    }
    output = Blueprint(OUTLINE).substitute(substitutions)
    validate_front_matter(output)
    return output


OUTLINE = r"""# Ocean Engineering manuscript blueprint · v8

**Working title** — Disturbance observation and delay-matched policy guidance for constrained USV path following

The v8 manuscript retains the v7 twin-thruster plant, symmetry-aware GP and PPO, native NMPC, and isolated command path. Its evidence comes from the calibrated world-frame observer, the frozen Energy v2 controller, delay-matched PPO training, and matched held-out simulation and software-in-the-loop (SIL) audits. [v7 blueprint](../../scheme_A_energy_opt_20261122_work/phase2/v7_verify/ocean_engineering_paper_outline.md)

## Highlights

@highlights

## Abstract

@abstract

**Keywords** — Unmanned surface vehicle, nonlinear model predictive control, Gaussian process, disturbance observer, proximal policy optimization, path following.

## Nomenclature

| Symbol | Meaning |
| --- | --- |
| $\boldsymbol\eta=(x,y,\psi)$, $\boldsymbol\nu=(u,v,r)$ | Inertial pose and body-frame surge, sway, and yaw rate |
| $\boldsymbol T=(T_L,T_R)$, $T_{\mathrm{cm}}$, $T_{\mathrm{dm}}$ | Port and starboard thrust, half sum, and half difference (N) |
| $M$, $C(\boldsymbol\nu)$, $D(\boldsymbol\nu)$ | Rigid-body plus added mass, Coriolis, and damping operators |
| $e_{\mathrm{lag}}$, $e_{\mathrm{ct}}$, $e_\psi$, $\kappa$ | Path-tangent and path-normal errors, wrapped heading error, and reference curvature |
| $\Delta\boldsymbol\nu_{\mathrm{GP}}$, $\widehat{\boldsymbol w}$, $\sigma_{\mathrm{GP}}$ | GP body-velocity increment, estimated world-frame wrench, and RMS stage-zero GP standard deviation |
| $q_\pi$, $\lambda_\pi$, $g_{\mathrm{geom}}$, $g_{\mathrm{conf}}$ | Thrust proposal, authority cap, geometric demand, and confidence factor |
| $N$, $\Delta t$, $t_{\mathrm{lead}}$ | Prediction horizon, controller tick, and reference lead |
| CTE, $E/m$, $(E/m)_{\mathrm{norm}}$, TV/step | Episode cross-track RMSE, raw and speed-normalized thrust effort per metre, and mean per-step thrust variation |
| GP, WF-ESO, DOB, OOD, NMPC, PPO, SIL | Gaussian process, world-frame extended state observer, disturbance observer, out of distribution, nonlinear model predictive control, proximal policy optimization, and software in the loop |

## 1. Introduction

Frame the tracking, actuator effort, and timing problem for underactuated survey vessels with imperfect hydrodynamics. Explain the complementary roles of a learned body-frame model correction and an online world-frame wrench estimate. Review LOS/PID, GP-NMPC, disturbance observers, and learned MPC priors. Use three questions to organize the evidence. How does the observer change robustness under wrench and sensor noise? How do drag feedforward and a delayed learned prior change the tracking–effort trade-off? What does the frozen ROS 2 execution path demonstrate under its controlled simulation workload?

## 2. Plant, references, and metrics

Use planar kinematics and the coupled surge–sway–yaw model $M\dot{\nu}+C(\nu)\nu+D(\nu)\nu=\tau(\boldsymbol T)+w_{\mathrm{body}}$. Explain the twin-thruster allocation and the lack of direct sway actuation. Include the signed added-mass and damping terms in Table 1. Deploy with an @horizon-step horizon, @dt s tick, @cruise m/s contract cruise speed, @thrust N magnitude limit and @slew N/s slew limit per thruster. Describe the @substeps-substep RK4 plant integration used by the benchmark and the synthetic world-frame wrench and seeded navigation noise presets. The negative combination scales mass by @mass_change% and the selected surge and yaw damping coefficients by @damping_change%. The held-out combination is the archived manifest profile, with a different nominal reference for some coefficients.

Project onto a continuous polyline and evaluate CTE against the geometric path using truth. Average the episode CTE RMSEs. Define common and differential thrust as half sum and half difference. The thrust-squared integral is $E=\int(T_L^2+T_R^2)\,\mathrm{d}t=2\int(T_{\mathrm{cm}}^2+T_{\mathrm{dm}}^2)\,\mathrm{d}t$. Divide by along-track progress for $E/m$ and average the adjacent-step $\ell_1$ thrust increments for TV/step. For speed normalization, multiply raw $E/m$ by the ratio of nominal steady-state thrust effort per metre evaluated at contract cruise speed and at effective speed inferred from signed surge error. Use the same nominal linear and quadratic surge drag in both terms. Phase B corrects aggregate values. Suites A, B and D correct episode values before averaging. Both forms are thrust-effort proxies in N² s/m. Electrical power, propulsion efficiency, and battery consumption require additional measurements. [System parameters](tables/tab1_system_params.tex)

## 3. Methods

### Phase A · GP and world-frame observer

Describe the sparse GP transition target as the difference between observed and nominally propagated body velocities. The input combines body velocity and twin thrust. The port–starboard $\mathbb{Z}_2$ action flips sway and yaw rate and swaps thrusters. Symmetrize the GP by averaging its direct output with the reflected evaluation mapped back to the original frame. The reflected variance is averaged without sign changes. Explain the $C^1$ cubic OOD taper based on standardized distance and feature-box overshoot. The taper is smooth at the ramp endpoints, while nearest-point selection, max/min composition and clipping can create nonsmooth boundaries.

The WF-ESO updates from an admitted measurement transition and the thrust actually held over that transition. The GP-corrected prediction sets the innovation used to estimate residual wrench. Rotation keeps the planar force estimate in the world frame, and inverse rotation across prediction stages supplies a body-frame velocity increment. The calibrated force and moment poles are (@force_pole, @moment_pole). Describe clipping of the innovation and estimated wrench. Show the GP-only and DOB-only ablations before introducing their combination. [Phase A evidence](../phase_a_gate1/gate1_summary.md)

### Phase B · Energy v2 lag–contouring NMPC

In the SQP-RTI problem, project position error onto the reference tangent and normal. Use sine/cosine heading residuals, surge/sway/yaw errors, and terminal state scaling. Set $Q=@q$, terminal scale @qf, $R=@r$, and $R_d=@rd$. Penalize common-mode thrust about the nominal drag-feedforward target $T_{\mathrm{cm,ff}}=D_u(u_{\mathrm{ref}})/2$ with gain @drag_gain. Penalize differential thrust about zero and apply per-thruster increment costs and hard magnitude and slew bounds. Set the polyline-time reference lead to @lead s and use the monotonic progress window for the frozen contract. Compare with the prior E0 and E2 contracts and show the tested leads (@pareto_leads s). [Phase B held-out sweep](../phase_b_gate2/pareto_sweep_heldout.json) · [Phase B decision](../phase_b_gate2/gate2_summary.md)

### Phase C · Bilevel PPO and deployment timing

Use the body-relative observation and port–starboard equivariant policy interfaces retained from v7. For the isomorphic transition, show how `FusionTrackingEnv` propagates the held command during the current tick, scores the applied thrust, and stages the newly accepted command for the next tick. The PPO observation uses `predict_1tick` under nominal RK4, whereas the NMPC target uses GP and ESO correction. Describe the training-time hydro randomization, wrench/noise sampling, drag-aware common/differential effort shaping, and penalty for the gap between the proposal and the limited command. The native C-ABI solver closes the loop during training. Document matched delay, command limiting, observer updates, and policy inputs as the meaning of isomorphism in this experiment.

The ROS 2 proposal engine supplies a thrust preference. The C++ execution path owns the accepted command. NMPC adds the first-stage term $\lambda_{\mathrm{eff}}\|\boldsymbol T_0-q_\pi\|_2^2$. Compose $g_{\mathrm{geom}}$ as the soft union of curvature, absolute CTE, and absolute wrapped heading-error ramps. Multiply by $g_{\mathrm{conf}}$, which decreases over the GP uncertainty ramp. Then $\lambda_{\mathrm{eff}}=\lambda_\pi g_{\mathrm{geom}}g_{\mathrm{conf}}$. Table 1 gives the thresholds and near-horizon configuration. Both PPO arms use delay prediction and the `smooth_c1` proposal configuration. The ablation switches MPC-stage attenuation. Distinguish checks for freshness, acceptance and deadline supervision from closed-loop performance claims.

Select the checkpoint and policy authority using calibration only. The authority grid was @authority_grid. The selected policy was seed @policy_seed, checkpoint `@checkpoint`, and $\lambda_\pi=@lambda_pi$. On @cal_pairs pooled calibration cases, the five-seed selection passed @cal_passed/@cal_checks ensemble criteria with @cal_gain% joint fractional gain. The locked seed passed @seed_passed/@seed_checks checks. Training seeds were @training_seeds. Freeze this lock before inspecting held-out results. [Calibration selection JSON](../phase_c_ppo_v8/v8_calibration_selection.json)

## 4. Held-out design and statistical reporting

The simulation pairs use the same (regime, manifest episode, seed offset). Suite A uses @path_count manifest episodes, @offsets offsets and @regime_count regimes for @matched matched cases per arm at @ticks ticks per rollout. Suite B compares the same common clean and combined regimes for all plant profiles. The single-plant and held-out-combination subsets come from Suite A. Retain the designated smooth policy, ungated ablation, GP+DOB-NMPC, DOB-NMPC, GP-NMPC, nominal NMPC and tuned LOS+PID. The five-seed row describes between-seed variation of aggregate metrics. For paired tests, average the five policy outcomes within each shared case before pairing.

Publish target minus comparator with percentile intervals from @bootstrap_samples paired bootstrap resamples (random seed @bootstrap_seed), two-sided unadjusted Wilcoxon signed-rank values, and W/T/L. The CTE tie band is @tie_mm mm for W/T/L, with exact ties for the effort metrics. Nearby offsets and regimes reuse manifest paths. Interpret pooled intervals and unadjusted tests as within-benchmark evidence with shared-path dependence and multiple comparisons. [Suites A/B data](../phase_c_ppo_v8/gate3_final/suite_ab_summary.json)

## 5. Results

### Phase B contract selection

| Regime | Contract | Progress (m) | Signed surge (m/s) | CTE (mm) | E/m | E/m norm | TV/step (N) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
@phase_b_rows

Relative to E2 current, Energy v2 regained progress and reduced CTE in both displayed regimes, with higher raw effort and lower speed-normalized effort. E0 retained the greatest progress among the three contracts in both regimes. Use Table 5 for the complete lead sweep and report effort alongside speed and progress. [Table 5](tables/tab5_energy_v2_pareto.tex)

### Suite A · Held-out seven-arm comparison

Suite A includes @suite_a_runs simulation rollouts with extra training-seed evaluations. Suites A and B completed @nmpc_runs feasible NMPC runs with @failed_ticks failed solver ticks. Table 2 gives regime and pooled scores. Pooled five-seed means ± sample SD in metric order CTE (mm), E/m, E/m norm and TV/step (N) were @seed_spread.

| Metric | Locked smooth PPO vs GP+DOB-NMPC | Five-seed ensemble vs GP+DOB-NMPC |
| --- | --- | --- |
| CTE (mm) | @a_cte | @ens_cte |
| E/m | @a_raw | @ens_raw |
| E/m norm | @a_norm | @ens_norm |
| TV/step (N) | @a_tv | @ens_tv |

The strong combined regime had a locked-policy CTE effect (mm) of @r5_cte and a normalized-effort effect of @r5_norm. The pooled comparison describes mean performance. [Table 2](tables/tab2_heldout_7arm.tex) · [Table 3](tables/tab3_paired_stats.tex)

### Suite B · Mismatch direction

Suite B adds @suite_b_runs rollouts. The following deltas compare locked smooth PPO with GP+DOB-NMPC across the common regimes, with the DOB-only CTE shown for context.

| Plant | Cases/arm | Smooth PPO CTE (mm) | DOB-NMPC CTE (mm) | ΔCTE (mm) | ΔE/m | ΔE/m norm | ΔTV/step (N) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
@mismatch_rows

Under the nominal and negative profiles, DOB-NMPC tracks better than GP+DOB-NMPC and smooth PPO. The smooth policy trades CTE and normalized effort for reduced raw effort and variation against GP+DOB-NMPC. Under the held-out combination the locked policy improves all four means against GP+DOB-NMPC and leads the group in CTE and TV/step. @lowest_raw_arm has the lowest raw effort (@lowest_raw) and @lowest_norm_arm the lowest normalized effort (@lowest_norm). [Table 4](tables/tab4_bidirectional_mismatch.tex)

### Suite C · Artifact verification

Report the frozen Gate 3 table inclusion as a typesetting check. The WP-P1 manuscript tables have their own `elsarticle` validation in review and two-column layouts. Use the source manifest and checksums for reproducibility, including Energy v2 SHA-256 `@contract_hash` and locked ONNX SHA-256 `@policy_hash`. The Gate 3 snapshot records equal before/after inventory digests within that audit and an unresolved comparison with the historical requested digest. [Class smoke log](audit/wp_p1_elsarticle_smoke.log) · [WP-P1 table log](audit/wp_p1_tables_compile.log) · [Frozen inventory audit](../phase_c_ppo_v8/gate3_final/final_artifact_integrity.log)

### Suite D · Live ROS 2 Jazzy SIL

All @ros_passed/@ros_planned episodes passed the runner, checker, and all clone gates. Each arm ran @ros_per_arm episodes under the audited @workers-worker load. The model-switch protocol requested @decisions decisions with tick alignment. Report the reference, residual and solve gate maxima as @ref_error, @res_error and @solve_error N, respectively, with units for individual reference and residual channels specified in the audit. Across @ros_samples candidates, native solve mean/P99/max was @native_mean/@native_p99/@native_max ms. Freeze-to-publish P99/max was @e2e_p99/@e2e_max ms. The @deadline_ms ms and @tick_ms ms miss counts, regulator rejections and worker original-deadline misses were @ros_misses in that order.

| Metric | Smooth PPO vs GP+DOB-NMPC | Smooth PPO vs no-gate |
| --- | --- | --- |
| CTE (mm) | @live_cte | @live_gate_cte |
| E/m | @live_raw | @live_gate_raw |
| E/m norm | @live_norm | @live_gate_norm |
| TV/step (N) | @live_tv | @live_gate_tv |

The smooth gate attenuated @attenuated of @submitted submitted jobs and had mean effective authority @mean_authority in the smooth arm's proposal telemetry. Match by episode and offset within this audit and keep native solve and end-to-end latency distinct. [Table 6](tables/tab6_ros2_audit.tex) · [Live audit JSON](../phase_c_ppo_v8/gate3_final/ros2_108_summary.json)

### Suite E · Monotonic projection on crossing and survey routes

Compare global and monotonic search within each route using the locked policy and the same nominal plant, seed, and combined disturbance/noise regime. The window spans @window_back indices back and @window_ahead ahead of the high-water mark. Completion follows ordered truth gates every @spacing m with acceptance radius @radius m. The effort denominator includes traversed runout under the fixed simulation horizon.

| Course | Search | Jumps | Backward resets | Completion (%) | CTE RMSE (mm) | Peak CTE (mm) | E/m | Failed solves |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
@case_rows

At the figure-eight crossing, jumps fell from @old_jumps to @new_jumps and completion increased while peak CTE rose. The survey-line case returned the same performance in both modes at the displayed precision. Use a fixed-scale trajectory inset and synchronized projection-index trace. [Case-study JSON](../phase_c_ppo_v8/gate3_final/case_study/case_study_summary.json) · [Trajectory directory](../phase_c_ppo_v8/gate3_final/case_study/)

## 6. Discussion

**GP transfer under zero and negative mismatch.** An offline GP fit on positive-drag perturbations can overcompensate when the plant has nominal or reduced drag. The DOB-only and GP+DOB CTE ordering is consistent with this mechanism. The aggregate ablation provides comparative evidence. Establishing the mechanism requires signed residual and innovation traces, including a check for high-confidence bias inside the GP feature support. Reflection symmetrization preserves even surge components, and a feature-distance taper addresses extrapolation.

**Smooth-gate trade-off.** For simulation smooth versus no-gate, the CTE effect (mm) was @gate_cte. The raw E/m effect was @gate_raw, the normalized E/m effect was @gate_norm, and the TV/step effect (N) was @gate_tv. The normalized-effort bootstrap interval crosses zero while the signed-rank result reflects a rank shift. In live SIL, gating lowered CTE against the no-gate policy and increased raw effort. Against GP+DOB-NMPC, the live CTE interval crosses zero. Discuss the scope of each comparison and the influence of speed, progress, course mix, run duration, and timing.

**External validity.** The synthetic wrench and navigation noise describe stress presets. The live controller stack exercised an x86 controlled-simulation plant on a particular host, DDS configuration, and worker load. State that observed timing is a workload measurement. Open-water operation, different hulls and actuators, electrical energy, harsher faults, and onboard scheduling require separate evidence.

## 7. Conclusion

Summarize the held-out improvements against the strongest combined model-based reference, the dependence on mismatch direction, and the live audit scope. Describe conservative authority as a control trade-off supported by the ablation and report the crossing result as a paired case study.

## Figures and graphical abstract

Use the package's Okabe–Ito styles with paired line and marker encodings. Keep axis labels legible at intended column width. [Okabe and Ito, Color Universal Design](https://jfly.uni-koeln.de/color/)

| Item | Content and data |
| --- | --- |
| GA | Draw disturbance, mismatch and navigation input on the left. Show GP + WF-ESO prediction and delayed PPO preference entering Energy v2 NMPC in the center. Show the pooled matched simulation effects and the live SIL pass count on the right. |
| Fig. 1 | Plant and execution timeline. Show the held command, delay prediction, worker solve, acceptance and command staging using the Energy v2 contract and `fusion_env.py`. |
| Fig. 2 | GP reflection and uncertainty taper, world-frame observer signal flow, and smooth-gate ramps. Use `gp_model.py`, `fusion_controller.py`, and `p1_smooth_gate.hpp`. |
| Fig. 3 | Phase B speed–progress–effort trade-off by lead for clean and combined conditions. Label the frozen variant and use the held-out sweep JSON. |
| Fig. 4 | Held-out regime heatmap or small multiples of CTE, raw and normalized E/m, and TV/step. Show the five-seed spread using the Suite A summary. |
| Fig. 5 | Paired forest plot with units per metric. Show locked and ensemble targets against GP+DOB-NMPC, plus the smooth/ungated ablation from the pooled Suite A paired fields. |
| Fig. 6 | Mismatch profiles on common regimes. Show absolute CTE and raw versus normalized effort with DOB-NMPC and GP+DOB-NMPC as context from the mismatch summary. |
| Fig. 7 | ROS 2 timing distributions and smooth-gate telemetry. Pool native and freeze-to-publish samples within each arm using the live audit run records. |
| Fig. 8 | Figure-eight and survey-line trajectory, reference index, and ordered completion. Use the global/monotonic case-study CSVs. |

## Main and supplementary tables

| Table | Content |
| --- | --- |
| 1 | Hydrodynamics, Energy v2 weights and limits, observer and gate settings, PPO lock, and stress presets. [System parameters](tables/tab1_system_params.tex) |
| 2 | Held-out controller metrics by regime and pooled, including training-seed mean and SD. [Held-out comparison](tables/tab2_heldout_7arm.tex) |
| 3 | Pooled paired comparisons, bootstrap CIs, Wilcoxon tests, and W/T/L. [Paired statistics](tables/tab3_paired_stats.tex) |
| 4 | Common-regime mismatch pooled across the four plant profiles. [Mismatch comparison](tables/tab4_bidirectional_mismatch.tex) |
| 5 | Phase B contracts and held-out reference-lead sweep. [Energy v2 trade-off](tables/tab5_energy_v2_pareto.tex) |
| 6 | ROS 2 runner/checker/clone outcomes, latencies, deadlines, performance, and paired comparisons. [Live SIL](tables/tab6_ros2_audit.tex) |
| S1 | Phase A ESO calibration, tuned LOS gains, and prospective plant/perturbation definitions from the Phase A gate and the frozen parameter sources. |
| S2 | Phase C checkpoint and authority eligibility, per-seed metrics and lock provenance from the calibration and Suite A/B JSON. |
| S3 | Suite A regime-wise paired results and Suite B regime/subgroup breakdowns, with solver feasibility and metric denominators. |
| S4 | Live ROS 2 case settings, clone gates, sample counts, accepted-decision and policy telemetry from the live audit JSON. |
| S5 | Global versus monotonic projection per course, completion rules and sensitivity limits from Suite E. |

## Reproducibility

Retain the data split, treatment definitions, comparator settings, contract and policy digests, and the pairing and aggregation rules. Generate the manuscript table fragments and this blueprint with `python -m paper_oe_v8.build_paper_tables` and `python -m paper_oe_v8.build_blueprint` under the Scheme A environment. Reproduce the class and inclusion checks with `python -m paper_oe_v8.verify_latex`. [WP-P1 audit](audit/wp_p1_tables_compile.log) · [Frozen Gate 3 report](../phase_c_ppo_v8/gate3_final/gate3_summary.md)
"""


if __name__ == "__main__":
    document = render_blueprint(load_frozen_sources())
    (PAPER_DIR / "ocean_engineering_paper_outline_v8.md").write_text(document, encoding="utf-8")
    lengths, count = validate_front_matter(document)
    (PAPER_DIR / "audit/wp_p1_blueprint_validation.log").write_text(
        f"Highlights (characters): {lengths}\nAbstract (words): {count}\n", encoding="utf-8"
    )
