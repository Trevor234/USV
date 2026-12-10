"""WP-C1 numerical parity and delayed closed-loop regression tests."""
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
from unittest.mock import Mock
import xml.etree.ElementTree as ET

import numpy as np
import pytest

import calibrate_phase_c_v8 as phase_c
import eval_robustness_ablation as robustness
from fusion_controller import (
    FusionController, HorizonShapingAction, HorizonShapingConfig, SmoothGateConfig,
    WorldFrameDOB, _shape_reference_heading, _unwrap_reference_heading, build_gp_rollout_guess,
    compute_smooth_gate_weight, load_pooled_gp, smoothstep_c1,
)
from fusion_env import FusionTrackingEnv
from fusion_solver import DEFAULT_LIB_PATH
from ppo_proposal_node import ProposalEngine
from usv_rl.dynamics import HydroParams
from usv_rl.envs.usv_tracking_env import UsvTrackingEnv
from usv_rl.equivariant_policy import mirror_obs_np
from usv_rl.reference import ReferenceTrajectory

ROOT = Path(__file__).resolve().parents[3]
CONTRACT = ROOT / "research/scheme_a/src/usv_research_safety_cpp/model/contract_controlled_sim_energy_v2.json"
NATIVE_BUILD = (
    Path(os.environ.get("USV_SCHEME_A_BUILD_BASE", ROOT / "build/scheme_a"))
    / "usv_research_safety_cpp"
)
PARITY_BIN = NATIVE_BUILD / "test_p1_smooth_gate"
STATE_REFLECTION = np.array([1, -1, -1, 1, -1, -1])
GP_OPTIONS = {"symmetrize_z2": True, "smooth_ood": True}
GATE = SmoothGateConfig(enabled=True)
CONFIDENCE_TEST_GATE = replace(GATE, gp_std_lo=0.0, gp_std_hi=0.04)


CALIBRATION_BASELINE = dict(zip(phase_c.PAIRED_METRICS, (0.1, 10.0, 10.0, 1.0)))


def _calibration_summary(cte=0.08, energy=9.0, tv=0.9, norm_energy=9.0, episodes=144):
    metrics = dict(zip(phase_c.PAIRED_METRICS, (cte, energy, norm_energy, tv)))
    return {
        "metrics": {
            "episodes": episodes, "success_pct": 100.0, "solver_failure_ticks": 0, "solver_ms_mean": 0.8,
            **metrics,
        },
        "paired": {
            key: {"n": episodes, "mean_diff": value - CALIBRATION_BASELINE[key],
                  "bootstrap_ci95_high": -0.001, "wilcoxon_p": 0.001}
            for key, value in metrics.items()
        },
    }


def _calibration_scopes(pooled):
    return {phase_c.POOLED: pooled, **{regime: _calibration_summary(episodes=36) for regime in phase_c.REGIMES}}


@pytest.mark.parametrize(("columns", "field", "value", "check"), [
    (("metrics",), "success_pct", 99.99, "all_successful"),
    (("metrics",), "solver_failure_ticks", 1, "zero_solver_failures"),
    (("metrics",), "solver_ms_mean", 1.5, "solve_mean_below_1p5_ms"),
    (("metrics",), "solver_ms_mean", None, "solve_mean_below_1p5_ms"),
    (("paired", phase_c.CTE), "n", 143, "pooled_cte_non_degrading"),
    (("paired", phase_c.CTE), "mean_diff", 0.00001, "pooled_cte_non_degrading"),
    *[(("paired", metric), field, value, check)
      for metric, check in ((phase_c.ENERGY, "raw_energy_significant"),
                            (phase_c.NORM_ENERGY_KEY, "normalized_energy_significant"),
                            (phase_c.TV, "tv_significant"))
      for field, value in (("n", 143), ("mean_diff", 0.0), ("bootstrap_ci95_high", 0.0), ("wilcoxon_p", 0.01))],
])
def test_phase_c_deployment_checks(columns, field, value, check):
    summary = _calibration_summary()
    scopes = _calibration_scopes(summary)
    checks = phase_c.deployment_checks(scopes, CALIBRATION_BASELINE)
    assert len(checks) == 8 and all(checks.values())
    target = summary
    for column in columns:
        target = target[column]
    target[field] = value
    checks = phase_c.deployment_checks(scopes, CALIBRATION_BASELINE)
    assert [name for name, passed in checks.items() if not passed] == [check]


@pytest.mark.parametrize("regime", phase_c.REGIMES)
def test_phase_c_cte_checks_accept_zero_pooled_delta_and_one_mm_per_regime(regime):
    summary = _calibration_summary()
    summary["paired"][phase_c.CTE].update(mean_diff=0.0, bootstrap_ci95_high=0.01, wilcoxon_p=1.0)
    scopes = _calibration_scopes(summary)
    cte = scopes[regime]["paired"][phase_c.CTE]
    cte["mean_diff"] = 0.001
    assert all(phase_c.deployment_checks(scopes, CALIBRATION_BASELINE).values())
    for change in ({"n": 35}, {"mean_diff": 0.00101}):
        cte.update(n=36, mean_diff=0.001)
        cte.update(change)
        checks = phase_c.deployment_checks(scopes, CALIBRATION_BASELINE)
        assert [name for name, passed in checks.items() if not passed] == ["per_regime_cte_bounded"]


def test_phase_c_joint_pareto_gain_weights_four_fractional_changes_equally():
    baseline = CALIBRATION_BASELINE
    metrics = _calibration_summary(cte=0.09, energy=8.0, norm_energy=7.0, tv=0.6)["metrics"]
    assert phase_c.joint_pareto_gain(metrics, baseline) == pytest.approx(0.25)
    for key in phase_c.PAIRED_METRICS:
        assert phase_c.joint_pareto_gain({**metrics, key: None}, baseline) is None
        assert phase_c.joint_pareto_gain({k: v for k, v in metrics.items() if k != key}, baseline) is None
        assert phase_c.joint_pareto_gain(metrics, {k: v for k, v in baseline.items() if k != key}) is None
        for value in (None, 0.0, -1.0):
            assert phase_c.joint_pareto_gain(metrics, {**baseline, key: value}) is None


def test_phase_c_checkpoint_validation_prefers_joint_gain_then_s4_dr():
    baseline = {phase_c.CTE: 0.1, phase_c.ENERGY: 10.0}
    s4 = _calibration_summary()
    best = _calibration_summary(cte=0.07)

    def rank(name, summary):
        return phase_c.checkpoint_rank(name, summary, baseline)

    assert rank("best", best) < rank("s4_dr", s4)
    best["metrics"]["solver_failure_ticks"] = 1
    assert rank("s4_dr", s4) < rank("best", best)
    assert rank("s4_dr", s4) < rank("best", s4)


def test_phase_c_primary_requires_ensemble_and_individual_then_prefers_pareto_gain():
    baseline = CALIBRATION_BASELINE
    best_joint_seed = _calibration_scopes(_calibration_summary(cte=0.05, tv=0.95))
    low_tv_seed = _calibration_scopes(_calibration_summary(cte=0.075, tv=0.85))
    invalid = _calibration_scopes(_calibration_summary(cte=0.035))
    invalid[phase_c.REGIMES[-1]]["paired"][phase_c.CTE]["mean_diff"] = 0.002
    groups = {
        0.005: {"v8_ensemble": _calibration_scopes(_calibration_summary(cte=0.085)),
                "seeds": {42: best_joint_seed}},
        0.01: {"v8_ensemble": _calibration_scopes(_calibration_summary(cte=0.070)),
               "seeds": {42: best_joint_seed, 101: low_tv_seed, 202: invalid}},
        0.02: {"v8_ensemble": invalid, "seeds": {42: best_joint_seed}},
    }
    selected = phase_c.select_primary(groups, baseline)
    assert (selected["lambda_pi"], selected["seed"], selected["ablation_lambda_pi"]) == (0.01, 42, 0.01)
    groups[0.01]["seeds"] = {42: invalid}
    assert phase_c.select_primary(groups, baseline)["lambda_pi"] == 0.005
    groups.pop(0.005)
    selected = phase_c.select_primary(groups, baseline)
    assert (selected["lambda_pi"], selected["seed"], selected["ablation_lambda_pi"]) == (None, None, 0.01)
    groups.pop(0.01)
    selected = phase_c.select_primary(groups, baseline)
    assert (selected["lambda_pi"], selected["seed"], selected["ablation_lambda_pi"]) == (None, None, 0.02)


def test_phase_c_primary_breaks_gain_ties_by_authority_then_seed_tv_and_number():
    higher_tv = _calibration_scopes(_calibration_summary(energy=7.5, tv=0.875))
    lower_tv = _calibration_scopes(_calibration_summary(energy=8.75, tv=0.75))
    group = {"v8_ensemble": higher_tv, "seeds": {404: lower_tv, 303: lower_tv, 42: higher_tv}}
    selected = phase_c.select_primary({0.02: group, 0.01: group}, CALIBRATION_BASELINE)
    assert (selected["lambda_pi"], selected["seed"], selected["ablation_lambda_pi"]) == (0.01, 303, 0.01)


def test_phase_c_ensemble_pairs_regime_episode_and_offset_before_inference():
    def case(regime, offset, value):
        return {
            **dict.fromkeys(phase_c.METRICS, value), "regime": regime, "episode_name": "calibration_case",
            "seed_offset": offset, "seed": 8 + 10000 * offset, "success": True, "solver_failures": 0,
        }

    baseline = [case(regime, offset, 1.0) for regime in phase_c.REGIMES for offset in (0, 1)]
    runs = {seed: [case(row["regime"], row["seed_offset"], 1.0 - 0.1 * i - 0.01 * row["seed_offset"])
                   for row in (baseline if i % 2 else reversed(baseline))]
            for i, seed in enumerate(phase_c.SEEDS)}
    group = phase_c.group_summary(runs, baseline)
    paired = group["v8_ensemble"][phase_c.POOLED]["paired"]
    assert tuple(paired) == phase_c.PAIRED_METRICS
    for stats in paired.values():
        assert (stats["n"], stats["wins"], stats["ties"], stats["losses"]) == (8, 8, 0, 0)
        assert stats["mean_diff"] == pytest.approx(-0.205)
    assert group["ensemble_cte_pooled_by_episode_offset"]["n"] == 2
    assert group["five_seed_mean_std"][phase_c.POOLED]["metrics"][phase_c.CTE]["std"] == pytest.approx(
        np.std([1.0 - 0.1 * i - 0.005 for i in range(5)], ddof=1)
    )
    first = phase_c.SEEDS[0]
    runs[first].pop()
    with pytest.raises(ValueError, match="case sets must match"):
        phase_c.ensemble_cases(runs)


def test_phase_c_cli_rejects_other_splits_before_opening_artifacts(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        phase_c.main(["--split", "train", "--out", str(tmp_path)])
    assert exc.value.code == 2
    assert "invalid choice" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


def test_phase_c_progress_recovers_interrupted_append_and_binds_inputs(tmp_path):
    path = tmp_path / "progress.jsonl"
    inputs = {"split": "calibration", "contract": "frozen"}
    episode = {"arm": "policy", "regime": "R0_clean", "episode_name": "case", "seed_offset": 0}
    with path.open("a+b") as log:
        assert phase_c._load_progress(log, inputs) == {}
        phase_c._append_progress(log, episode)
        log.write(b'{"interrupted_record":')
    with path.open("a+b") as log:
        assert phase_c._load_progress(log, inputs) == {
            ("policy", "R0_clean", "case", 0): episode,
        }
        phase_c._append_progress(log, {**episode, "seed_offset": 1})
    with path.open("a+b") as log:
        assert len(phase_c._load_progress(log, inputs)) == 2
        with pytest.raises(ValueError, match="inputs changed"):
            phase_c._load_progress(log, {**inputs, "contract": "different"})


@pytest.mark.parametrize("legacy_uses_int_seeds", [False, True])
def test_phase_c_progress_migrates_verified_legacy_header_and_preserves_rows(tmp_path, legacy_uses_int_seeds):
    path = tmp_path / "progress.jsonl"
    legacy = tmp_path / "legacy.json"
    legacy_meta = {
        "split": "calibration", "contract": "frozen", "seed_offsets": (0, 1),
        "policies": {42: {"onnx": "first"}, 101: {"onnx": "second"}},
        "eligibility": {"old": True}, "selection_script": {"sha256": "old"}, "workers": 12,
    }
    legacy.write_text(json.dumps({"metadata": legacy_meta}))
    signed = legacy_meta if legacy_uses_int_seeds else json.loads(legacy.read_text())["metadata"]
    legacy_signature = sha256(json.dumps(signed, sort_keys=True).encode()).hexdigest()
    episode = {"arm": "policy", "regime": "R0_clean", "episode_name": "case", "seed_offset": 0}
    payload = (json.dumps(episode, indent=None, separators=(",", ":")) + "\n").encode()
    original = (json.dumps({"signature": legacy_signature}) + "\n").encode() + payload
    path.write_bytes(original)
    inputs = {**legacy_meta, "eligibility": {"new": True}, "selection_script": {"sha256": "new"}, "workers": 6}

    with pytest.raises(ValueError, match="inputs changed"):
        phase_c._migrate_progress(path, {**inputs, "contract": "different"}, legacy)
    assert path.read_bytes() == original

    phase_c._migrate_progress(path, inputs, legacy)
    header, restored_payload = path.read_bytes().split(b"\n", 1)
    sim_inputs = {
        "split": "calibration", "contract": "frozen", "seed_offsets": [0, 1],
        "policies": {"42": {"onnx": "first"}, "101": {"onnx": "second"}},
    }
    assert json.loads(header) == {"signature": sha256(json.dumps(sim_inputs, sort_keys=True).encode()).hexdigest()}
    assert restored_payload == payload
    with path.open("a+b") as log:
        assert phase_c._load_progress(log, {**inputs, "workers": 2}) == {("policy", "R0_clean", "case", 0): episode}

    phase_c._migrate_progress(path, inputs, legacy)
    assert path.read_bytes() == header + b"\n" + payload


def test_phase_c_progress_refuses_unverified_legacy_header(tmp_path):
    path = tmp_path / "progress.jsonl"
    legacy = tmp_path / "legacy.json"
    metadata = {"split": "calibration"}
    legacy.write_text(json.dumps({"metadata": metadata}))
    original = b'{"signature": "unknown"}\n'
    path.write_bytes(original)
    with pytest.raises(ValueError, match="inputs changed"):
        phase_c._migrate_progress(path, metadata, legacy)
    assert path.read_bytes() == original


def test_smoothstep_validation_and_endpoints():
    assert smoothstep_c1(0.0, 0.02, 0.08) == 0.0
    assert smoothstep_c1(0.05, 0.02, 0.08) == pytest.approx(0.5)
    assert smoothstep_c1(0.08, 0.02, 0.08) == 1.0
    for values in ((np.nan, 0, 1), (0, 1, 1), (0, -1, 1), (0, 0, np.inf)):
        with pytest.raises(ValueError):
            smoothstep_c1(*values)
    for options in ({"gp_std_hi": 0}, {"gp_min_scale": np.nan}, {"near_stages": -1}):
        with pytest.raises(ValueError):
            replace(GATE, **options)


def test_cpp_python_gate_and_stage0_uncertainty_parity(monkeypatch):
    if not PARITY_BIN.is_file():
        pytest.skip(f"Build the Release smooth gate test executable at {PARITY_BIN}")
    gp = load_pooled_gp(robustness.GP_POOLED)
    hydro = HydroParams(**json.loads(CONTRACT.read_text())["hydro"])
    rng = np.random.default_rng(20261128)
    half_range = 0.5 * (gp.feature_max - gp.feature_min)
    z_points = rng.uniform(gp.feature_min - half_range, gp.feature_max + half_range, (96, 5))
    rows, expected = [], []
    monkeypatch.setattr(gp, "predict", Mock(wraps=gp.predict))
    for query in z_points:
        x0 = np.r_[rng.uniform([-0.05, -0.05, -0.1], [0.05, 0.05, 0.1]), query[:3]]
        u = np.clip(query[3:], -25.0, 25.0)
        ref = np.zeros((6, 21))
        ref[2] = rng.uniform(-0.07, 0.07)
        ref[3] = 0.7
        ref[5] = rng.uniform(-0.05, 0.05, 21)
        for state, held, reference in ((x0, u, ref),
                                       (x0 * STATE_REFLECTION, u[::-1], ref * STATE_REFLECTION[:, None])):
            gp.predict.reset_mock()
            _, _, _, _, sigma = build_gp_rollout_guess(
                state, reference, held, hydro, gp, prev_x=np.tile(state[:, None], (1, 21)),
                prev_u=np.tile(held[:, None], (1, 20)), tick_shift=1, return_eval=True,
                return_stage0_std=True, **GP_OPTIONS,
            )
            assert [c.kwargs["compute_variance"] for c in gp.predict.call_args_list] == [True] + [False] * 19
            z = np.r_[state[3:], held]
            mirror = np.array([z[0], -z[1], -z[2], z[4], z[3]])
            std = gp.predict(z, **GP_OPTIONS)["latent_std"]
            raw = gp.predict(z, smooth_ood=True)["latent_std"]
            raw_mirror = gp.predict(mirror, smooth_ood=True)["latent_std"]
            np.testing.assert_allclose(std ** 2, 0.5 * (raw ** 2 + raw_mirror ** 2), atol=1e-16, rtol=0)
            assert sigma == pytest.approx(np.sqrt(np.mean(std ** 2)), abs=1e-16)
            rows.append({"state": state.tolist(), "held": held.tolist(), "ref": reference.tolist()})
            expected.append({
                "stage0_std_rms": sigma, "latent_std": std,
                "gate": compute_smooth_gate_weight(state, reference, sigma, GATE),
                "geometry_gate": compute_smooth_gate_weight(state, reference, 0.0, GATE),
                "confidence_gate": compute_smooth_gate_weight(state, reference, sigma, CONFIDENCE_TEST_GATE),
            })
    proc = subprocess.run(
        [str(PARITY_BIN), "--parity", str(robustness.GP_POOLED)], input=json.dumps(rows),
        capture_output=True, text=True, check=True,
    )
    observed = json.loads(proc.stdout)
    for key in expected[0]:
        py, cpp = (np.asarray([row[key] for row in series]) for series in (expected, observed))
        max_diff = float(np.max(np.abs(py - cpp)))
        mirror_diff = max(float(np.max(np.abs(values[::2] - values[1::2]))) for values in (py, cpp))
        print(f"WP-C1 {key} C++/Python max diff {max_diff:.17g}, mirror max diff {mirror_diff:.17g}")
        assert max_diff <= 1e-13
        assert mirror_diff == 0.0
    assert any(0.0 < row["gate"] < 1.0 for row in observed)
    assert any(0.0 < row["confidence_gate"] < row["geometry_gate"] for row in observed)


def test_cpp_python_yaw_rate_consistency_isomorphism(tmp_path):
    binary = NATIVE_BUILD / "test_p1_horizon_policy"
    assert binary.is_file(), f"Build the native horizon policy test at {binary}"
    xml_path = tmp_path / "horizon_policy.xml"
    subprocess.run(
        [str(binary), "--gtest_filter=HorizonPolicy.YawRateConsistency", f"--gtest_output=xml:{xml_path}"],
        capture_output=True, text=True, check=True,
    )
    prop = ET.parse(xml_path).find(".//property[@name='references']")
    assert prop is not None, "The native yaw-rate test did not record its reference matrices"
    native = json.loads(prop.attrib["value"])
    path_ref = np.array([
        [0.0, 0.1, 0.2, 0.3, 0.4],
        [0.1, 0.2, 0.0, -0.2, -0.1],
        [3.11, -3.12, -3.07, -3.13, 3.14],
        [0.6, 0.7, 0.2, 0.8, 0.5],
        [0.0, 0.0, 0.0, 0.0, 0.0],
        [0.28, -0.42, 0.03, -0.20, 0.55],
    ])
    action = HorizonShapingAction(
        delta_psi_rad=0.16, delta_n_m=0.08, delta_r_radps=0.75, stage_kappa_gain=0.18,
    )
    for mode in ("derived_from_psi", "bounded_soft"):
        cfg = HorizonShapingConfig(psi_decay=0.91, yaw_rate_consistency_mode=mode)
        ref = path_ref.copy()
        _shape_reference_heading(ref, action, cfg, dt=0.13)
        _unwrap_reference_heading(ref[2], 3.08)
        max_diff = float(np.max(np.abs(np.asarray(native[mode]) - ref)))
        print(f"WO-2b {mode} C++/Python maximum reference difference {max_diff:.17g}")
        assert max_diff <= 1e-12


@pytest.fixture
def native_scenario(monkeypatch):
    if not Path(DEFAULT_LIB_PATH).is_file():
        pytest.skip(f"Build the native FusionSolver library at {DEFAULT_LIB_PATH}")
    ep = {"episode_name": "left_turn", "seed": 42, "maneuver": "left_turn", "cruise_speed": 0.7}
    path, profile = robustness._reference(ep, 25)
    arcs = np.r_[0.0, np.cumsum(np.hypot(*np.diff(path[:, :2], axis=0).T))]
    kappas = profile[:, 2] / np.maximum(np.abs(profile[:, 0]), 0.1)
    ref = ReferenceTrajectory(*path.T, kappas, arcs, profile[:, 0], profile[:, 2], profile[:, 3])

    def sample_reference(base):
        base.reference = ref

    monkeypatch.setattr(UsvTrackingEnv, "_sample_reference", sample_reference)
    reset = UsvTrackingEnv.reset

    def reset_from_rest(base, **kwargs):
        obs, info = reset(base, **kwargs)
        base.state = np.zeros(6)
        return obs, info

    monkeypatch.setattr(UsvTrackingEnv, "reset", reset_from_rest)

    def make_env(**kwargs):
        return FusionTrackingEnv(
            contract_path=CONTRACT, gp_snapshot=robustness.GP_POOLED,
            one_tick_delay=True, **GP_OPTIONS, dob_enabled=True, wrench_levels=("W0", "W1"),
            noise_levels=("N0", "N1"), smooth_gate_enabled=True, r_qpi_u0=0.0004,
            init_pos_noise=0.0, init_psi_noise=0.0, init_vel_noise=0.0, **kwargs,
        )

    return ep, ref, make_env


@pytest.mark.parametrize("filter_velocity", [True, False])
def test_delayed_training_matches_robustness_ppo_and_wf_eso(native_scenario, monkeypatch, filter_velocity):
    ep, _, make_env = native_scenario
    observations, actions, solver_trace, observer_trace = [], [], [], []

    class RecordingProposal(ProposalEngine):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self._session = Mock(wraps=self._session)

        def evaluate(self, **kwargs):
            prop = super().evaluate(**kwargs)
            assert prop.valid
            observations.append(self._session.run.call_args.args[1]["obs"][0].copy())
            actions.append(np.asarray(prop.q_pi) / 25.0)
            return prop

    step = FusionController.step

    def record_step(self, state, *args, **kwargs):
        u, diag = step(self, state, *args, **kwargs)
        solver_trace.append(np.r_[
            state, u, diag["smooth_gate_weight"], diag["gp_stage0_std_rms"], diag["lambda_pi_effective"],
        ])
        return u, diag

    update = WorldFrameDOB.update

    def record_update(self, prev, control, curr, gp, dt):
        assert update(self, prev, control, curr, gp, dt)
        observer_trace.append(np.r_[prev, control, curr, gp, self.filtered_velocity(),
                                    self.force_world, self.moment_r])
        return True

    monkeypatch.setattr(robustness, "ProposalEngine", RecordingProposal)
    monkeypatch.setattr(FusionController, "step", record_step)
    monkeypatch.setattr(WorldFrameDOB, "update", record_update)
    arm = robustness.Arm(
        "WP-C1", onnx=robustness.V7_ONNX, lambda_pi=0.005, gate_mode="smooth_c1",
        ppo_predict_1tick=True, ppo_smooth_gate=True, **GP_OPTIONS, dob_enabled=True,
        dob_pole_force=0.80, dob_pole_moment=0.86, dob_filter_velocity=filter_velocity,
    )
    ticks = 25
    expected = robustness.run_robustness_episode(
        ep, "wp_c1", "R4_combined_nominal", arm_override=arm, ticks=ticks,
        plant_profile="nominal", keep_trajectory=True, contract_path=CONTRACT,
    )
    assert expected["solver_failures"] == 0 and expected["ppo_active_pct"] == 100.0
    expected_solver, expected_observer = solver_trace[:], observer_trace[:]
    solver_trace.clear()
    observer_trace.clear()

    env = make_env(dob_filter_velocity=filter_velocity)
    try:
        obs, _ = env.reset(seed=ep["seed"])
        assert (env._wrench_level, env._noise_level) == ("W1", "N1")
        np.testing.assert_array_equal(env.state, np.zeros(6))
        for tick, action in enumerate(actions):
            assert obs.shape == (43,) and np.isfinite(obs).all()
            np.testing.assert_array_equal(obs, observations[tick])
            held = env._u_held.copy()
            obs, reward, terminated, truncated, info = env.step(action)
            assert not terminated and not truncated and np.isfinite(reward)
            np.testing.assert_array_equal(info["applied_thrust"], held)
            np.testing.assert_array_equal(info["applied_thrust"], expected["u_exec"][tick])
            np.testing.assert_array_equal(env.state, expected["states_end"][tick])
            np.testing.assert_array_equal(obs[-2:], info["next_thrust"].astype(np.float32))
            assert info["q_pi_penalty"] == pytest.approx(
                env.cost_params.reward_scale * env.r_qpi_u0 * np.sum((info["q_pi"] - info["next_thrust"]) ** 2),
            )
        np.testing.assert_array_equal(solver_trace, expected_solver)
        np.testing.assert_array_equal(observer_trace[:-1], expected_observer)
        print(f"WP-C1 training/ablation {ticks} ticks, WF-ESO velocity filter {filter_velocity}: exact parity")

        env.reset(seed=3010)
        assert (env._wrench_level, env._noise_level) == ("W0", "N0")
        np.testing.assert_array_equal(env._x_obs, env.state)
        np.testing.assert_array_equal(env._u_held, np.zeros(2))
        assert env.dob.updates == 0
    finally:
        env.close()


def test_delayed_training_port_starboard_rollout(native_scenario):
    ep, ref, make_env = native_scenario
    left, right = make_env(), make_env()
    try:
        obs_left, _ = left.reset(seed=ep["seed"])
        right.reset(seed=ep["seed"])
        right._base.reference = replace(ref, ys=-ref.ys, psis=-ref.psis, kappas=-ref.kappas, r_ref=-ref.r_ref)
        right._wrench = left._wrench.mirrored()
        right._noise = robustness.NavigationNoiseModel(left._noise.eta_sequence * STATE_REFLECTION)
        right._policy_kappas = -left._policy_kappas
        right._x_obs = right._observe_plant()
        right._target_state = right.controller.predict_delayed_state(right._x_obs, right._u_held, right.dt)
        obs_right = right._policy_observation()
        max_thrust = max_state = max_gate = 0.0
        engine = ProposalEngine(gate_mode="smooth_c1")
        for _ in range(40):
            reflected = mirror_obs_np(obs_right)
            # The policy ignores absolute yaw. Physical reflection also negates sin(yaw).
            reflected[3] = -reflected[3]
            np.testing.assert_allclose(obs_left, reflected, atol=2e-7, rtol=0)
            thrust = engine._session.run(["thrust"], {"obs": np.stack((obs_left, obs_right))})[0]
            np.testing.assert_array_equal(thrust[0], thrust[1, ::-1])
            obs_left, _, _, _, il = left.step(thrust[0].astype(np.float64) / 25.0)
            obs_right, _, _, _, ir = right.step(thrust[1].astype(np.float64) / 25.0)
            max_thrust = max(max_thrust, np.max(np.abs(il["next_thrust"] - ir["next_thrust"][::-1])))
            max_state = max(max_state, np.max(np.abs(left.state - right.state * STATE_REFLECTION)))
            max_gate = max(max_gate, abs(il["smooth_gate_weight"] - ir["smooth_gate_weight"]))
        print(f"WP-C1 reflected native rollout max differences, thrust {max_thrust:.17g}, "
              f"state {max_state:.17g}, gate {max_gate:.17g}")
        assert max(max_thrust, max_state, max_gate) <= 1e-10
    finally:
        left.close()
        right.close()
