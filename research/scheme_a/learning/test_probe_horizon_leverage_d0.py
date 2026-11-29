"""Controller invariants and receipt checks for the frozen WP-D0 calibration probe."""
from dataclasses import replace
import json

import numpy as np
import pytest

from fusion_controller import (
    DT, N_HORIZON, DualHypothesisGpTrustGate, FusionController, HorizonShapingAction,
    HorizonShapingConfig, WorldFrameDOB, WorldFrameDOBConfig, build_frozen_reference,
    evaluate_gp_horizon, evaluate_gp_horizon_with_ood, mirror_horizon_action_z2,
)
from eval_robustness_ablation import GP_POOLED, _pooled_gp
from fusion_solver import FusionSolver
from probe_horizon_leverage_d0 import (
    ANCHOR_CTE_MM, ANCHOR_TOL_MM, C02, CASE_COUNT, CTE, E2_V2, OUT, PROFILES, PROGRESS,
    REGIMES, TICKS, Candidate, aggregate, calibration_cases, curvature_preview, energy_contract,
    make_policy, progress_eligible, reference,
)
from usv_rl.dynamics import HydroParams, USVDynamicModel

DOB = WorldFrameDOBConfig(enabled=True, pole_force=0.80, pole_moment=0.86)
VELOCITY_SIGNS = np.array([1, -1, -1])
STATE_SIGNS = np.tile(VELOCITY_SIGNS, 2)
GP_MEAN = np.array([0.06, -0.04, 0.03])


def new_trust(hydro):
    return DualHypothesisGpTrustGate(hydro, DOB, C02)


def assert_same_bits(actual, expected):
    np.testing.assert_array_equal(np.asarray(actual).tobytes(), np.asarray(expected).tobytes())


def test_neutral_c02_multistep_bitwise():
    contract = energy_contract()
    hydro = HydroParams(**contract["hydro"])
    ep = calibration_cases()[0].episode
    path, profile = reference(ep["maneuver"], ep["seed"], ep["cruise_speed"])
    model = USVDynamicModel(dt=DT, params=hydro)

    def rollout(solver, action):
        trust = new_trust(hydro)
        controller = FusionController(
            solver, gp=_pooled_gp(GP_POOLED), symmetrize_z2=True, smooth_ood=True,
            gp_trust=trust, hydro=hydro, projection_mode=contract["reference_projection_mode"],
            lead_s=contract["reference_lead_s"], monotonic_window=True,
        )
        state, held = np.zeros(6), np.zeros(2)
        prev_state = prev_held = prev_x = prev_u = None
        for k in range(16):
            if k:
                gp_h1 = controller.observer_gp_residual(prev_state, prev_held)
                assert trust.update(prev_state, prev_held, state, gp_h1, DT)
            target = controller.predict_delayed_state(state, held)
            options = {"horizon_action": action} if action is not None else {}
            command, info = controller.step(
                target, path, profile, held, (0.0, 0.0), 0.0,
                prev_x=prev_x, prev_u=prev_u, tick_shift=int(k > 0), **options,
            )
            prev_x, prev_u = info["pred_x"], info["pred_u"]
            controller.commit(command)
            next_state = model.forward(state, held)
            next_state[3:] += np.array([0.004, -0.005, 0.003])
            yield command, target, next_state, {k: v for k, v in info.items() if k != "solver_ms"}
            prev_state, prev_held = state, held
            state, held = next_state, command

    with FusionSolver.from_contract(E2_V2) as plain, FusionSolver.from_contract(E2_V2) as shaped:
        for expected, actual in zip(rollout(plain, None), rollout(shaped, HorizonShapingAction()), strict=True):
            for left, right in zip(expected[:3], actual[:3], strict=True):
                assert_same_bits(right, left)
            assert expected[3].keys() == actual[3].keys()
            for key in expected[3]:
                assert_same_bits(actual[3][key], expected[3][key])


class _RecordingSolver:
    def solve(self, state, reference, residuals, q_pi, lambda_pi):
        self.state = np.repeat(state[:, None], N_HORIZON + 1, axis=1)
        return np.zeros(2), 0.0

    def get_prediction(self):
        return self.state, np.zeros((2, N_HORIZON))

    def relinearize_candidate(self):
        pass


def curved_reference():
    angle = np.arange(120) * 0.021
    path = np.c_[6 * np.sin(angle), 6 * (1 - np.cos(angle)), angle]
    profile = np.c_[np.full(len(path), 0.63), np.zeros(len(path)),
                    np.full(len(path), 0.105), np.arange(len(path)) * DT]
    return path, profile


@pytest.mark.parametrize("passes", [1, 2])
def test_z2_reflection_of_controller_horizon_shaping(passes):
    def symmetric_gp(z):
        u, v, r, left, right = z
        return np.array([0.02 * u, 0.03 * v + 0.01 * (right - left), 0.04 * r])

    hydro = HydroParams()
    state = np.array([0.4, 0.21, 0.08, 0.6, -0.02, 0.09])
    command, wrench = np.array([4.0, 5.0]), np.array([0.7, -1.9, 0.12])
    path, profile = curved_reference()
    action = HorizonShapingAction(-0.27, 0.12, 0.85, -0.12)
    mirrored = mirror_horizon_action_z2(action)
    assert mirrored == replace(action, delta_psi_rad=0.27)
    assert mirror_horizon_action_z2(mirrored) == action
    config = HorizonShapingConfig(psi_decay=0.94, max_delta_psi_rad=0.25)

    def run(x, u, w, path, profile, action):
        trust = new_trust(hydro)
        trust.dob_no_gp = WorldFrameDOB.from_wrench_estimate(hydro, w, DOB)
        trust.dob_with_gp = WorldFrameDOB.from_wrench_estimate(hydro, 0.8 * w, DOB)
        controller = FusionController(
            _RecordingSolver(), gp_predict=symmetric_gp, gp_trust=trust, projection_mode="polyline_time",
            gp_rti_max_passes=passes, gp_rti_relinearize_tol=0,
        )
        _, info = controller.step(x, path, profile, u, (0.0, 0.0), 0.0,
                                  horizon_action=action, horizon_config=config)
        assert info["gp_rti_passes"] == passes
        return info

    reflected_path = path * VELOCITY_SIGNS
    reflected_profile = profile * [1, -1, -1, 1]
    actual = run(state, command, wrench, path, profile, action)
    reflected = run(state * STATE_SIGNS, command[::-1], wrench * VELOCITY_SIGNS,
                    reflected_path, reflected_profile, mirrored)
    for key in ("reference", "rollout_x", "pred_x"):
        np.testing.assert_allclose(actual[key], reflected[key] * STATE_SIGNS[:, None], atol=1e-12, rtol=0)
    for key in ("rollout_u", "pred_u"):
        np.testing.assert_allclose(actual[key], reflected[key][::-1], atol=1e-12, rtol=0)
    np.testing.assert_allclose(actual["residuals"], reflected["residuals"] * VELOCITY_SIGNS[:, None],
                               atol=1e-12, rtol=0)
    np.testing.assert_array_equal(curvature_preview(path), -curvature_preview(reflected_path))


def test_analytic_heading_uses_lateral_force_and_signed_curvature():
    path, _ = curved_reference()
    candidate = Candidate("analytic_test", "A", k_crab=-0.08, k_kappa=0.3)
    state = np.array([*path[12], 0.6, -0.02, 0.09])
    wrench = np.array([1.1, -2.1, 0.12])
    hydro = HydroParams()

    def action(x, w, p):
        trust = new_trust(hydro)
        trust.dob_no_gp = WorldFrameDOB.from_wrench_estimate(hydro, w, DOB)
        trust.dob_with_gp = WorldFrameDOB.from_wrench_estimate(hydro, w, DOB)
        controller = FusionController(_RecordingSolver(), gp_trust=trust)
        return make_policy(candidate, "manifest", p)(controller, x)

    actual = action(state, wrench, path)
    expected = candidate.k_crab * (-np.sin(state[2]) * wrench[0] + np.cos(state[2]) * wrench[1])
    expected += candidate.k_kappa * curvature_preview(path)[12]
    assert actual.delta_psi_rad == pytest.approx(expected, abs=1e-15)
    mirrored = action(state * STATE_SIGNS, wrench * VELOCITY_SIGNS, path * VELOCITY_SIGNS)
    assert mirrored == mirror_horizon_action_z2(actual)


@pytest.mark.parametrize("base", [None, -1.0, 0.26])
def test_heading_and_lead_match_closed_form(base):
    path, profile = curved_reference()
    x = np.array([0., 0., 0.02, 0.6, 0., 0.])
    config = HorizonShapingConfig(psi_decay=0.94, max_delta_psi_rad=0.15, max_lead_s=0.54)
    action = HorizonShapingAction(delta_psi_rad=0.53, delta_lead_s=0.7)
    kwargs = {"projection_mode": "polyline_time", "N": 2}
    plain = build_frozen_reference(x, path, profile, lead_s=base, **kwargs)
    neutral = build_frozen_reference(x, path, profile, lead_s=base, horizon_action=HorizonShapingAction(),
                                     horizon_config=config, **kwargs)
    assert_same_bits(neutral, plain)
    shaped = build_frozen_reference(x, path, profile, lead_s=base, horizon_action=action,
                                     horizon_config=config, **kwargs)
    expected = build_frozen_reference(x, path, profile, lead_s=0.54, **kwargs)
    assert_same_bits(shaped[[0, 1, 3, 4, 5]], expected[[0, 1, 3, 4, 5]])
    np.testing.assert_allclose(shaped[2] - expected[2], 0.15 * 0.94 ** np.arange(3), atol=1e-15, rtol=0)
    moved = build_frozen_reference(x, path, profile, lead_s=base,
                                    horizon_action=HorizonShapingAction(delta_lead_s=0.05), **kwargs)
    lead = (0.4 if base in (None, -1.0) else base) + 0.05
    assert_same_bits(moved, build_frozen_reference(x, path, profile, lead_s=lead, **kwargs))
    assert abs(shaped[0, 0] - plain[0, 0]) > 0.01


def test_heading_bias_precedes_unwrap_to_current_heading():
    # With bias, the first reference ends on the opposite side of the ±π branch.
    x = np.zeros(6)
    path = np.array([[0.0, 0.0, 3.10], [1.0, 0.0, 3.10]])
    profile = np.array([[0.6, 0.0, 0.0, 0.0], [0.6, 0.0, 0.0, 1.0]])
    info = build_frozen_reference(
        x, path, profile, N=0, projection_mode="polyline_time",
        horizon_action=HorizonShapingAction(delta_psi_rad=0.15),
    )
    assert info[2, 0] == pytest.approx(3.25 - 2 * np.pi, abs=1e-15)


@pytest.mark.parametrize(("beta_delta", "beta_expected"), [(0.21, 0.71), (100.0, 1.0), (-100.0, 0.0)])
def test_beta_and_eso_components_match_closed_form(beta_delta, beta_expected):
    hydro = HydroParams()
    trust = new_trust(hydro)
    trust.dob_no_gp = WorldFrameDOB.from_wrench_estimate(hydro, [1.5, -2.4, 0.25], DOB)
    trust.dob_with_gp = WorldFrameDOB.from_wrench_estimate(hydro, [2.7, -1.8, 0.40], DOB)
    dob = trust.blended_dob()
    state, anchor = np.array([0.0, 0.0, 0.2, 0.6, -0.04, 0.05]), np.array([4.0, 6.0])
    path, profile = curved_reference()
    controller = FusionController(_RecordingSolver(), gp_predict=lambda _: GP_MEAN, gp_trust=trust)
    action = HorizonShapingAction(delta_beta_gp=beta_delta, rho_eso=0.85)
    _, data = controller.step(state, path, profile, anchor, (0.0, 0.0), 0.0, horizon_action=action)
    assert trust.beta_gp == C02.beta_init
    expected = np.zeros_like(data["residuals"])
    for k in range(N_HORIZON):
        eso = dob.stage_velocity_residual(data["rollout_x"][2, k], DT)
        expected[:, k] = np.clip(beta_expected * GP_MEAN + 0.85 ** k * eso, -0.35, 0.35)
    np.testing.assert_allclose(data["residuals"], expected, atol=1e-15, rtol=0)
    kwargs = dict(gp_predict=lambda _: GP_MEAN, dob=dob, gp_residual_scale=beta_expected, horizon_action=action)
    args = (None, data["rollout_x"], data["rollout_u"])
    np.testing.assert_allclose(evaluate_gp_horizon(*args, **kwargs), expected, atol=1e-15, rtol=0)
    np.testing.assert_allclose(evaluate_gp_horizon_with_ood(*args, **kwargs)[0], expected, atol=1e-15, rtol=0)
    cfg = HorizonShapingConfig(min_rho_eso=0.85)
    floor_action = replace(action, rho_eso=0.01)
    floored = evaluate_gp_horizon(*args, **(kwargs | {"horizon_action": floor_action, "horizon_config": cfg}))
    np.testing.assert_allclose(floored, expected, atol=1e-15, rtol=0)

    disabled = FusionController(_RecordingSolver(), gp_predict=lambda _: GP_MEAN, dob=dob)
    _, baseline = disabled.step(state, path, profile, anchor, (0.0, 0.0), 0.0)
    _, biased = disabled.step(state, path, profile, anchor, (0.0, 0.0), 0.0,
                              horizon_action=HorizonShapingAction(delta_beta_gp=beta_delta))
    assert_same_bits(biased["residuals"], baseline["residuals"])


@pytest.mark.parametrize("kwargs", [
    {"psi_decay": 0.0}, {"psi_decay": 1.1}, {"psi_decay": np.nan}, {"max_delta_psi_rad": -0.1},
    {"min_rho_eso": 0.0}, {"min_rho_eso": np.inf}, {"min_lead_s": -0.1}, {"max_lead_s": -0.1},
])
def test_invalid_shaping_config(kwargs):
    with pytest.raises(ValueError):
        HorizonShapingConfig(**kwargs)


@pytest.mark.parametrize("name", ["delta_psi_rad", "delta_beta_gp", "rho_eso", "delta_lead_s"])
def test_nonfinite_action(name):
    with pytest.raises(ValueError, match="finite"):
        HorizonShapingAction(**{name: np.nan})


def test_d0_calibration_receipt():
    path = OUT / "d0_leverage_summary.json"
    assert path.is_file(), f"Run probe_horizon_leverage_d0.py to create {path}"
    doc = json.loads(path.read_text(encoding="utf-8"))
    meta, candidates, raw = doc["metadata"], doc["candidates"], doc["case_results"]
    assert meta["split"] == "calibration"
    assert (meta["seed_offset"], meta["ticks"], meta["dt_s"], meta["cases_per_candidate"]) == (0, TICKS, DT, CASE_COUNT)
    keys = [list(case.key) for case in calibration_cases()]
    assert meta["case_keys"] == keys
    assert len(set(map(tuple, keys))) == CASE_COUNT
    assert set(raw) == set(candidates)
    phase_counts = {"anchors": 4, "A": 42, "A-curvature": 4, "B": 7, "C": 8, "D": 27}
    for phase, count in phase_counts.items():
        assert sum(item["config"]["phase"] == phase for item in candidates.values()) == count
    for name, candidate in candidates.items():
        rows = raw[name]
        assert [row["key"] for row in rows] == keys
        assert all(row["ticks"] == TICKS and row["success"] for row in rows), name
        assert candidate["pooled"] == aggregate(rows)
        assert candidate["pooled"]["cases"] == candidate["pooled"]["successful_cases"] == CASE_COUNT
        assert not candidate["pooled"]["solver_failures"], name
        for field, values, key_index in (("profiles", PROFILES, 2), ("regimes", REGIMES, 3)):
            for value in values:
                group = candidate[field][value]
                assert group["cases"] == 36
                assert group == aggregate([row for row in rows if row["key"][key_index] == value])
    c02 = candidates["c02"]["pooled"]
    assert abs(c02[CTE] * 1000 - ANCHOR_CTE_MM) <= ANCHOR_TOL_MM
    static_name = doc["analytic_horizon_shaped_c02"]
    static = candidates[static_name]["pooled"]
    assert abs(static[PROGRESS] - c02[PROGRESS]) <= 0.5
    combined = [item for item in candidates.values() if item["config"]["phase"] == "D"]
    assert static[CTE] == min(item["pooled"][CTE] for item in combined if progress_eligible(item["pooled"], c02))
    for label, n in (("Per regime", 3), ("Per episode × regime", 36)):
        oracle = doc["oracles"][label]
        assert len(oracle["choices"]) == n and oracle["pooled"]["cases"] == CASE_COUNT
        assert all(candidates[c["candidate"]]["config"]["phase"] == "D" for c in oracle["choices"])
        assert oracle["gain_vs_static_mm"] == pytest.approx(1000 * (static[CTE] - oracle["pooled"][CTE]))
        assert oracle["gain_vs_static_mm"] >= -1e-10
