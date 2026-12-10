"""Cross-language parity and closed-loop inputs for the dual-hypothesis WF-ESO."""
from dataclasses import asdict, replace
import json
import math
import os
from pathlib import Path
import subprocess

import numpy as np
import pytest

from fusion_controller import (
    DT, DualHypothesisGpTrustGate, FusionController, GpTrustGateConfig, WorldFrameDOB,
    WorldFrameDOBConfig, build_gp_rollout_guess, evaluate_gp_horizon, evaluate_gp_horizon_with_ood,
)
from usv_rl.dynamics import HydroParams, USVDynamicModel
from verify_fusion_clone import gate_residuals

ROOT = Path(__file__).resolve().parents[4]
CLI = (ROOT / "install/scheme_a/usv_research_safety_cpp/lib/usv_research_safety_cpp"
       / "p1_gp_trust_eval_cli")
DOB = WorldFrameDOBConfig(enabled=True, pole_force=0.80, pole_moment=0.86)
HYDRO = HydroParams(Nr_dot=-1.621220, Nr=-4.286144, Nrr=-0.001, Yr_dot=0.7, Nv_dot=-0.8)
VELOCITY_REFLECTION = np.array([1, -1, -1])
STATE_REFLECTION = np.tile(VELOCITY_REFLECTION, 2)
VECTOR_KEYS = ("nu_hat", "wrench", "residual", "wrench_no_gp", "wrench_with_gp")
SCALAR_KEYS = ("beta_gp", "score", "j0", "j1", "d2", "delta")
STATUS_KEYS = ("updated", "updates", "has_velocity_estimate")


def _wrench(observer):
    return [*observer.force_world, observer.moment_r]


def _steps():
    x = np.array([1.0, 0.8, 0.3, 0.55, -0.12, 0.09])
    for k in range(240):
        dt = [0.1, DT, 0.25][k % 3]
        u = np.array([4 + np.sin(0.17 * k), 5 + np.cos(0.12 * k)])
        gp = np.array([0.04 * np.sin(0.24 * k), -0.01, 0.02 * np.cos(0.13 * k)])
        curr = USVDynamicModel(dt=dt, params=HYDRO).forward(x, u)
        curr[3:] += gp * (1 if k < 110 else -0.5) + np.array([0.015, -0.01, 0.008])
        step = dict(prev=x.tolist(), command=u.tolist(), curr=curr.tolist(), gp=gp.tolist(),
                    dt=dt, query_psi=x[2] + 0.25, reset=k in (83, 167))
        if k in (10, 83):
            step["gp"][1] = None
        if k == 93:
            step["dt"] = 0.01
        if k == 185:
            step["curr"][4] = None
        if k == 201:
            step["dt"] = None
        yield step
        x = curr


def _mirrored(step):
    def reflect(values, signs):
        return [None if value is None else float(value * sign) for value, sign in zip(values, signs)]

    return dict(step, prev=reflect(step["prev"], STATE_REFLECTION),
                curr=reflect(step["curr"], STATE_REFLECTION), command=step["command"][::-1],
                gp=reflect(step["gp"], VELOCITY_REFLECTION), query_psi=-step["query_psi"])


def _replay_python(config, steps):
    gate = DualHypothesisGpTrustGate(HYDRO, DOB, config)
    for step in steps:
        if step["reset"]:
            gate.reset()
        dt = step["dt"] if step["dt"] is not None else float("nan")
        success = gate.update(step["prev"], step["command"], step["curr"], step["gp"], dt)
        yield dict(updated=success, updates=gate.updates, has_velocity_estimate=gate.has_velocity_estimate(),
                   beta_gp=gate.beta_gp, score=gate.score, j0=gate.j0, j1=gate.j1,
                   d2=gate.last_d2, delta=gate.last_delta, nu_hat=gate.filtered_velocity().tolist(),
                   wrench=_wrench(gate), residual=gate.stage_velocity_residual(step["query_psi"], dt).tolist(),
                   wrench_no_gp=_wrench(gate.dob_no_gp), wrench_with_gp=_wrench(gate.dob_with_gp))


def _replay_cpp(config, steps):
    payload = dict(config=asdict(config), dob_config=asdict(DOB), hydro=asdict(HYDRO), steps=steps)
    run = subprocess.run([str(CLI)], input=json.dumps(payload), capture_output=True, text=True, check=True)
    return json.loads(run.stdout)


def _max_diff(left, right, reflect=False):
    assert len(left) == len(right) == 240
    maximum = 0.0
    for a, b in zip(left, right):
        for key in STATUS_KEYS:
            assert a[key] == b[key]
        for key in (*SCALAR_KEYS, *VECTOR_KEYS):
            sign = VELOCITY_REFLECTION if reflect and key in VECTOR_KEYS else 1
            diff = float(np.max(np.abs(np.asarray(a[key]) - np.asarray(b[key]) * sign)))
            assert np.isfinite(diff)
            maximum = max(maximum, diff)
    return maximum


@pytest.mark.parametrize("gamma", [0.0, 0.4])
def test_release_cpp_python_parity_and_reflection(gamma):
    config = GpTrustGateConfig(enabled=True, gamma_d=gamma)
    steps = list(_steps())
    mirror = [_mirrored(step) for step in steps]
    py = list(_replay_python(config, steps))
    cpp = _replay_cpp(config, steps)
    py_mirror = list(_replay_python(config, mirror))
    cpp_mirror = _replay_cpp(config, mirror)
    parity = max(_max_diff(py, cpp), _max_diff(py_mirror, cpp_mirror))
    z2 = max(_max_diff(py, py_mirror, reflect=True), _max_diff(cpp, cpp_mirror, reflect=True))
    print(f"gamma_d={gamma}: max parity diff={parity:.17g}, max Z2 diff={z2:.17g}")
    assert parity <= 1e-12
    assert z2 <= 1e-12
    assert py[9]["updated"]
    for idx in (10, 93, 185, 201):
        assert not py[idx]["updated"]
        assert py[idx]["updates"] == py[idx - 1]["updates"]
        for key in (*SCALAR_KEYS, "nu_hat", "wrench_no_gp", "wrench_with_gp"):
            assert py[idx][key] == py[idx - 1][key]
    assert not py[83]["updated"] and not py[83]["has_velocity_estimate"]
    assert py[83]["updates"] == 0 and py[83]["beta_gp"] == config.beta_init
    assert py[84]["updates"] == 1 and py[167]["updates"] == 1


@pytest.mark.parametrize(("field", "value"), [
    ("low_exc_d2_thresh", 0.0),
    ("low_exc_r_bad_thresh", float("inf")),
    ("low_exc_decay_rate", float("nan")),
    ("low_exc_decay_rate", -0.01),
    ("low_exc_decay_rate", 1.01),
    ("low_exc_score_target", 2.01),
])
def test_invalid_low_excitation_config(field, value):
    with pytest.raises(ValueError, match="low-excitation"):
        GpTrustGateConfig(**{field: value})


def test_c02_disabled_is_bit_identical_and_low_excitation_only_pulls_back_both_bad():
    from horizon_ppo_v9 import C02_TRUST_CONFIG

    assert C02_TRUST_CONFIG.low_exc_decay_rate == 0.0
    config = replace(C02_TRUST_CONFIG, low_exc_decay_rate=0.3, low_exc_score_target=-0.1)
    hydro = replace(HYDRO, Xu=0.0, Xuu=0.0)
    dob = replace(DOB, max_force_n=0.0)
    legacy = DualHypothesisGpTrustGate(hydro, dob, C02_TRUST_CONFIG)
    tuned = DualHypothesisGpTrustGate(hydro, dob, config)
    prev, command = np.zeros(6), np.zeros(2)
    score, beta = 0.0, C02_TRUST_CONFIG.beta_init
    for tick in range(140):
        curr, gp = prev.copy(), np.zeros(3)
        h0 = tuned.dob_no_gp.filtered_velocity()[0]
        h1 = tuned.dob_with_gp.filtered_velocity()[0]
        if tick < 60:
            gp[0] = 0.06 * (-1)**tick
            curr[3] = h1 + gp[0]
        else:
            gp[0] = h0 - h1
            curr[3] = h0 + (0.005 if tick < 80 else 0.04)
        previous_score, previous_beta = tuned.score, tuned.beta_gp
        assert legacy.update(prev, command, curr, gp, DT)
        assert tuned.update(prev, command, curr, gp, DT)

        weight = config.alpha_max * legacy.last_d2 / (legacy.last_d2 + config.d0)
        score = (1.0 - weight) * score + weight * legacy.last_delta
        z = (score - config.tau0) / config.s_score
        exp_z = math.exp(-abs(z))
        raw = (1.0 if z >= 0.0 else exp_z) / (1.0 + exp_z)
        beta = min(1.0, max(config.beta_min, (1.0 - config.alpha_beta) * beta + config.alpha_beta * raw))
        assert (legacy.score.hex(), legacy.beta_gp.hex()) == (score.hex(), beta.hex())

        if tick < 60:
            continue
        assert tuned.last_d2 < config.low_exc_d2_thresh
        if tick < 80:
            assert max(tuned.last_r0, tuned.last_r1) <= config.low_exc_r_bad_thresh
            assert tuned.score == legacy.score and tuned.beta_gp == legacy.beta_gp > 0.95
        else:
            assert min(tuned.last_r0, tuned.last_r1) > config.low_exc_r_bad_thresh
            assert tuned.score <= previous_score and tuned.beta_gp < previous_beta
    assert tuned.score == pytest.approx(config.low_exc_score_target, abs=1e-8)
    assert tuned.beta_gp == pytest.approx(1.0 / (1.0 + math.exp(0.1 / config.s_score)), abs=1e-8)
    assert legacy.beta_gp > 0.95


@pytest.mark.parametrize("rate", [0.0, 0.2])
def test_randomized_c02_low_excitation_cpp_python_parity(rate):
    from horizon_ppo_v9 import C02_TRUST_CONFIG

    config = replace(C02_TRUST_CONFIG, low_exc_d2_thresh=0.5, low_exc_decay_rate=rate,
                     low_exc_score_target=-0.1)
    gate = DualHypothesisGpTrustGate(HYDRO, DOB, config)
    rng = np.random.default_rng(7291)
    count = 600
    payload = [f"{config.low_exc_d2_thresh} {config.low_exc_r_bad_thresh} {rate} "
               f"{config.low_exc_score_target} {count}"]
    classes = set()
    prev = np.array([1.0, 0.8, 0.3, 0.55, -0.12, 0.09])
    for tick in range(count):
        reset = tick in (151, 333)
        if reset:
            gate.reset()
        dt = float(rng.uniform(0.1, 0.25))
        command = rng.uniform(3.0, 6.0, size=2)
        gp = rng.normal(0, 0.004 if tick % 60 < 40 else 0.03, size=3)
        curr = USVDynamicModel(dt=dt, params=HYDRO).forward(prev, command)
        curr[3:] += gp + rng.normal(0, 0.03 if tick % 60 < 20 else 0.004, size=3)
        assert gate.update(prev, command, curr, gp, dt)
        classes.add((gate.last_d2 < config.low_exc_d2_thresh,
                     min(gate.last_r0, gate.last_r1) > config.low_exc_r_bad_thresh))
        values = (dt, *prev, *curr, *command, *gp, gate.score, gate.beta_gp, gate.j0, gate.j1,
                  gate.last_d2, gate.last_delta, gate.last_r0, gate.last_r1,
                  *gate.filtered_velocity(), *gate.force_world, gate.moment_r)
        payload.append(f"{int(reset)} " + " ".join(str(float(v)) for v in values))
        prev = curr
    assert {(True, True), (True, False)} <= classes
    executable = (Path(os.environ.get("USV_SCHEME_A_BUILD_BASE", ROOT / "build/scheme_a"))
                  / "usv_research_safety_cpp/test_p1_gp_trust_gate")
    result = subprocess.run(
        [str(executable), "--gtest_filter=GpTrustGate.RandomizedPythonReplay"],
        input="\n".join(payload), capture_output=True, text=True, timeout=30,
        env={**os.environ, "USV_GP_TRUST_PYTHON_REPLAY": "1"},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "maximum C++/Python gate difference" in result.stdout
    print(f"low_exc_decay_rate={rate}: " + result.stdout.split("maximum C++/Python", 1)[1].splitlines()[0])


def test_dob_reports_pre_update_innovation_without_changing_default_api():
    x, u = np.zeros(6), np.zeros(2)
    curr = np.array([0., 0., 0., 0.02, -0.02, 0.03])
    gp = np.array([0.01, -0.02, -0.03])
    dob = WorldFrameDOB(HYDRO, DOB)
    ok, innovation = dob.update(x, u, curr, gp, DT, return_innovation=True)
    assert ok is True
    np.testing.assert_array_equal(innovation, curr[3:] - gp)
    before = dob.filtered_velocity()
    ok, innovation = dob.update(x, u, curr, gp, -DT, return_innovation=True)
    assert ok is False
    np.testing.assert_array_equal(innovation, np.zeros(3))
    np.testing.assert_array_equal(dob.filtered_velocity(), before)
    assert dob.update(x, u, curr, gp, DT) is True


class _Solver:
    def solve(self, state, reference, residuals, q_pi, lambda_pi):
        self.state = state.copy()
        return np.array([3.0, 4.0]), 0.0

    def get_prediction(self):
        return np.tile(self.state[:, None], (1, 21)), np.zeros((2, 20))

    def reset_warmstart(self):
        pass


def _gp(features):
    u, v, r, left, right = features
    return np.array([0.04 * u, -0.05 * v + 0.01 * (right - left), -0.03 * r])


def _run_controller(controller, state, command, scale=1.0):
    target = controller.predict_delayed_state(state, command, gp_residual_scale=scale)
    path = np.c_[np.linspace(0, 30, 80), np.zeros((80, 2))]
    return target, controller.step(target, path, None, command, (0.0, 0.0), 0.0, gp_residual_scale=scale)


@pytest.mark.parametrize("beta", [0.0, 1.0, None])
def test_gate_endpoints_and_disabled_path_match_legacy_controller_exactly(beta):
    # The floor gives exactly one; the stable sigmoid underflows cleanly to zero.
    config = GpTrustGateConfig(enabled=beta is not None, beta_init=0.5 if beta is None else beta,
                               beta_min=1.0 if beta == 1.0 else 0.0, tau0=1e6 if beta == 0.0 else 0.0)
    gate = DualHypothesisGpTrustGate(HYDRO, DOB, config)
    dob, legacy_dob = WorldFrameDOB(HYDRO, DOB), WorldFrameDOB(HYDRO, DOB)
    baseline_gp = None if beta == 0.0 else _gp
    legacy = FusionController(_Solver(), gp_predict=baseline_gp, dob=legacy_dob)
    adapted = FusionController(_Solver(), gp_predict=_gp, dob=dob, gp_trust=gate)
    state = np.array([1., 0.2, 0.1, 0.45, -0.08, 0.05])
    command = np.array([5., 6.])
    for k in range(18):
        next_state = USVDynamicModel(dt=DT, params=HYDRO).forward(state, command)
        next_state[3:] += (0.02, 0.01, 0.03)
        raw_gp = adapted.observer_gp_residual(state, command)
        if beta is not None:
            np.testing.assert_array_equal(raw_gp, _gp([*gate.h1_filtered_or_prev_velocity(state), *command]))
            assert gate.update(state, command, next_state, raw_gp, DT)
            assert gate.beta_gp == beta
        else:
            assert not gate.update(state, command, next_state, raw_gp, DT)
            assert dob.update(state, command, next_state, raw_gp, DT)
        assert legacy_dob.update(state, command, next_state, legacy.observer_gp_residual(state, command), DT)
        target, (u, info) = _run_controller(adapted, next_state, command)
        expected_target, (expected_u, expected_info) = _run_controller(legacy, next_state, command)
        np.testing.assert_array_equal(target, expected_target)
        np.testing.assert_array_equal(u, expected_u)
        for key, value in expected_info.items():
            np.testing.assert_array_equal(info[key], value, err_msg=key)
        if beta is None:
            assert info.keys() == expected_info.keys()
        else:
            assert info["gp_trust_beta"] == beta
            assert set(info) - set(expected_info) == {"gp_trust_beta", "gp_trust_score", "gp_trust_d2"}
        state = next_state
    adapted.reset_warmstart()
    assert gate.updates == 0 and not gate.has_velocity_estimate()


def test_mid_episode_mismatch_switch_and_zero_excitation():
    hydro = replace(HYDRO, Xu=0.0, Xuu=0.0)
    config = GpTrustGateConfig(enabled=True)
    gate = DualHypothesisGpTrustGate(hydro, DOB, config)
    x, u = np.zeros(6), np.zeros(2)
    x[3] = 0.6
    for _ in range(20):
        assert gate.update(x, u, x, np.zeros(3), DT)
        assert gate.last_d2 == gate.score == gate.j0 == gate.j1 == 0.0
        assert gate.beta_gp == config.beta_init
    for k in range(160):
        gp = np.array([0.06 * (-1)**k, 0., 0.])
        curr = x.copy()
        if k < 80:
            curr[3:] += gp
        assert gate.update(x, u, curr, gp, DT)
        if k == 79:
            assert gate.beta_gp > 0.95 and gate.j1 < gate.j0
        x = curr
    assert gate.beta_gp < 0.05 and gate.j0 < gate.j1


def test_scaling_precedes_dob_clipping_and_is_frozen_in_replay_evidence():
    x = np.array([0., 0., 0.3, 0.4, 0.04, 0.02])
    anchor = np.array([5., 6.])
    ref = np.zeros((6, 21))
    ref[3, :] = 0.6
    mean = np.array([0.20, -0.09, 0.035])
    gp = lambda _features: mean
    wrench = [26.0, 0.5, -0.02]
    dob = WorldFrameDOB.from_wrench_estimate(HYDRO, wrench)
    scale = 0.35
    rollout_x, rollout_u, residual, _ = build_gp_rollout_guess(
        x, ref, anchor, HYDRO, None, gp_predict=gp, dob=dob, return_eval=True, gp_residual_scale=scale,
    )
    model = USVDynamicModel(dt=DT, params=HYDRO)
    for k in range(20):
        expected = np.clip(scale * mean + dob.stage_velocity_residual(rollout_x[2, k], DT), -0.35, 0.35)
        np.testing.assert_array_equal(residual[:, k], expected)
        predicted = model.forward(rollout_x[:, k], rollout_u[:, k])
        predicted[3:] += expected
        np.testing.assert_array_equal(predicted, rollout_x[:, k + 1])
    np.testing.assert_array_equal(residual[:, -1], 0.0)
    kwargs = dict(gp_predict=gp, dob=dob, gp_residual_scale=scale)
    np.testing.assert_array_equal(evaluate_gp_horizon(None, rollout_x, rollout_u, **kwargs), residual)
    np.testing.assert_array_equal(evaluate_gp_horizon_with_ood(None, rollout_x, rollout_u, **kwargs)[0], residual)
    controller = FusionController(_Solver(), gp_predict=gp, hydro=HYDRO, dob=dob)
    predicted = controller.predict_delayed_state(x, anchor, gp_residual_scale=scale)
    expected = model.forward(controller.observer_state(x), anchor)
    expected[3:] += np.clip(scale * mean + dob.stage_velocity_residual(x[2], DT), -0.35, 0.35)
    np.testing.assert_array_equal(predicted, expected)

    job = dict(job_id=1, target_tick=2, reference=ref.T.ravel().tolist(), target_state=x.tolist(),
               anchor_n=anchor.tolist(), stage_residuals=residual.T.ravel().tolist())
    evidence = {"gp_rollout_tick_shift": 0, "dob_wrench_world": wrench, "gp_trust_beta": scale}
    options = dict(fusion_options={"dob_enabled": True, "gp_trust_enabled": True},
                   logged_jobs={1: {"job": evidence}})
    assert gate_residuals([{"job": job}], None, HYDRO, gp_predict=gp, **options)["passed"]
    del evidence["gp_trust_beta"]
    failed = gate_residuals([{"job": job}], None, HYDRO, gp_predict=gp, **options)
    assert not failed["passed"]
    assert failed["missing_or_invalid_gp_trust_beta_job_ids"] == [1]


def test_robustness_episode_records_and_aggregates_beta(monkeypatch):
    import eval_robustness_ablation as robustness

    class GP:
        def predict(self, features):
            return {"mean": np.array([_gp(features[0]) + [0.07, -0.03, 0.02]]), "ood": [False]}

    monkeypatch.setattr(robustness, "_pooled_gp", lambda _: GP())
    episode = {"episode_name": "trust-test", "seed": 2110, "maneuver": "right_turn", "cruise_speed": 0.7}
    arm = robustness.Arm("GP trust", dob_enabled=True, gp_trust_enabled=True)
    run = robustness.run_robustness_episode(
        episode, "trust", "R0_clean", ticks=12, keep_trajectory=True, plant_profile="nominal",
        arm_override=arm,
    )
    trace = np.asarray(run["gp_trust_beta_trace"])
    assert run["success"] and len(trace) == run["ticks_executed"] == 12
    assert trace[0] == GpTrustGateConfig().beta_init and np.ptp(trace) > 0
    assert run["gp_trust_beta_mean"] == np.mean(trace)
    assert run["gp_trust_beta_final"] == trace[-1]
    assert run["gp_trust_beta_p10"] == np.percentile(trace, 10)
    assert run["gp_trust_beta_p90"] == np.percentile(trace, 90)
    assert run["gp_trust_beta_tv"] == np.abs(np.diff(trace)).sum()
    legacy = {key: value for key, value in run.items() if not key.startswith("gp_trust_")}
    assert "gp_trust_beta_mean" not in robustness._aggregate([legacy])
    assert robustness._aggregate([legacy, run])["gp_trust_beta_mean"] == run["gp_trust_beta_mean"]
