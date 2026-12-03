"""WO-9A numeric compatibility, reflection and measured hardware tests."""
from dataclasses import FrozenInstanceError

import numpy as np
import pytest

import eval_hardware_nonideal_sensitivity as wo6
import replay_ep53_hardware_attribution as replay
from usv_rl.dynamics import USVDynamicModel


def test_profile_roundtrip_and_side_swap(tmp_path):
    p = replay.MeasuredHardwareProfile(
        left_fwd_scale=1.05, left_rev_scale=.89, left_deadband_n=1.2, left_transport_delay_s=.03,
        right_tau_rise_s=.12, right_tau_fall_s=.08, odom_delay_samples_s=(.13, .24), odom_dropout_prob=.1,
    )
    path = tmp_path / 'measured.json'
    replay.write_json(path, p.to_dict())
    assert replay.MeasuredHardwareProfile.from_json(path) == p
    assert p.swapped_sides().right_rev_scale == .89
    assert p.swapped_sides().left_tau_rise_s == .12
    assert p.swapped_sides().right_transport_delay_s == .03
    assert p.swapped_sides().odom_delay_samples_s == (.13, .24)
    assert p.swapped_sides().swapped_sides() == p
    with pytest.raises(FrozenInstanceError):
        p.left_fwd_scale = 0.
    with pytest.raises(ValueError, match='one odometry'):
        replay.MeasuredHardwareProfile(odom_delay_ticks=1, odom_delay_s=.2)


@pytest.mark.parametrize('condition', tuple(wo6.CONDITIONS.values()))
def test_plant_and_navigation_match_wo6_for_same_commands(condition):
    robust = wo6.robustness
    profile = replay.MeasuredHardwareProfile.from_wo6(condition)
    actuator = replay.MeasuredActuator(profile)
    dyn = USVDynamicModel(dt=.2)
    wrench = robust.ExternalWrenchProfile.from_preset(robust.REGIMES[replay.REGIME][0], replay.SEED)
    noise = robust.NavigationNoiseModel.from_preset(robust.REGIMES[replay.REGIME][1], replay.SEED, 32)
    nav = replay.MeasuredNavigation(noise, profile, .2, replay.SEED)
    previous = wo6.DelayedNavigation(noise, condition.odom_delay_ticks)
    control = np.random.default_rng(306).uniform(-20., 20., (32, 2))
    state = expected = np.zeros(6)
    thrust = np.zeros(2)
    for tick, held in enumerate(control):
        np.testing.assert_array_equal(nav.corrupt(state, tick), previous.corrupt(expected, tick))
        state = actuator.advance(dyn, state, held, wrench, tick * .2, robust.forward_with_wrench)
        target = np.array([condition.left_scale, condition.right_scale]) * held
        if condition.tau_t_s:
            expected, thrust = wo6.forward_with_actuator_lag(
                dyn, expected, thrust, target, condition.tau_t_s, wrench, tick * .2,
            )
        else:
            expected = robust.forward_with_wrench(dyn, expected, target, wrench, tick * .2)
            thrust = target
        np.testing.assert_array_equal(state, expected)
        np.testing.assert_array_equal(actuator.thrust, thrust)


def test_real_ep53_mirror_reflects_reference_wrench_noise_and_initial_state():
    robust = wo6.robustness
    episode, = [ep for ep in wo6.benchmark.heldout_base_episodes() if ep['episode_name'] == replay.EPISODE]
    reference = robust._reference(episode, 24)
    level, nav_level = robust.REGIMES[replay.REGIME]
    wrench = robust.ExternalWrenchProfile.from_preset(level, replay.SEED)
    noise = robust.NavigationNoiseModel.from_preset(nav_level, replay.SEED, 24)
    initial = np.arange(1., 7.)
    (path, profile), flipped_wrench, flipped_noise, x0 = replay.mirror_inputs(reference, wrench, noise, initial)
    np.testing.assert_array_equal(path, reference[0] * [1, -1, -1])
    np.testing.assert_array_equal(profile, reference[1] * [1, -1, -1, 1])
    np.testing.assert_array_equal(x0, initial * replay.STATE_PARITY)
    np.testing.assert_array_equal(flipped_noise.eta_sequence, noise.eta_sequence * replay.STATE_PARITY)
    for t, psi in ((.1, .23), (2.5, -1.1), (60., 2.2)):
        np.testing.assert_array_equal(flipped_wrench.body_wrench(t, -psi),
                                      wrench.body_wrench(t, psi) * [1, -1, -1])


def test_fractional_delay_wrap_and_dropout_hold():
    noise = wo6.robustness.NavigationNoiseModel(np.zeros((5, 6)))
    profile = replay.MeasuredHardwareProfile(odom_delay_s=.1)
    nav = replay.MeasuredNavigation(noise, profile, .2, 2)
    x0, x1 = np.array([0., 0., 3.1, 0., 0., 0.]), np.array([2., 0., -3.1, 0., 0., 0.])
    nav.corrupt(x0, 0)
    observed = nav.corrupt(x1, 1)
    assert observed[0] == 1.
    assert abs(observed[2]) == pytest.approx(np.pi)
    assert nav.sample_tick == .5
    dropped = replay.MeasuredNavigation(noise, replay.MeasuredHardwareProfile(odom_dropout_prob=1.), .2, 2)
    initial = dropped.corrupt(x0, 0)
    np.testing.assert_array_equal(dropped.corrupt(x1, 1), initial)
    assert dropped.dropped and dropped.sample_tick == 0


def test_fractional_transport_deadband_lag_and_reverse_scale():
    profile = replay.MeasuredHardwareProfile(
        left_fwd_scale=1.2, left_rev_scale=.8, left_deadband_n=2., left_transport_delay_s=.05,
        left_tau_rise_s=.1, left_tau_fall_s=.2, right_deadband_n=1.,
    )
    dyn = USVDynamicModel(dt=.2)
    actuator = replay.MeasuredActuator(profile)
    forward = wo6.robustness.forward_with_wrench
    state = actuator.advance(dyn, np.zeros(6), np.array([12., .5]), None, 0., forward)
    expected = 12. * (1. - np.exp(-.15 / .1))
    assert actuator.thrust == pytest.approx([expected, 0.], abs=1e-12)
    actuator.advance(dyn, state, np.array([-12., 0.]), None, .2, forward)
    before = 12. + (expected - 12.) * np.exp(-.05 / .1)
    crossing = .2 * np.log1p(before / 8.)
    assert crossing > .15
    assert actuator.thrust[0] == pytest.approx(-8. + (before + 8.) * np.exp(-.15 / .2), abs=1e-12)


def test_full_combined_d12_archive_and_trace_schema():
    episode, snapshots, _ = replay.locked_episode()
    result, rows = replay.run_episode(episode, 'd12_2a', replay.COMBINED, snapshots)
    baseline = next(row for row in wo6.score.read_suite_rows(replay.WO6_ROWS) if (
        row['episode_name'], row['profile'], row['seed'], row['regime'], row['condition'], row['arm'])
        == (replay.EPISODE, 'manifest', replay.SEED, replay.REGIME, 'combined_hw', 'd12_2a'))
    for key in (replay.PEAK, replay.EXCEED):
        assert result[key] == pytest.approx(baseline[key], rel=0, abs=1e-12)
    first, second = rows[:2]
    assert replay.trace_events(rows)['first_gt_015']['tick'] == 17
    assert replay.trace_events(rows)['first_gt_030']['tick'] == 37
    assert replay.trace_events(rows)['peak']['tick'] == 83
    assert second['obs_age_ms'] == 200.
    assert first['u_cmd_l'] == second['u_held_l']
    assert first['u_cmd_r'] == second['u_held_r']
    assert all(len(first[key]) == 6 for key in ('x_true', 'x_obs', 'target_state'))
    assert set(('heading_err_rad', 'base_delta_psi', 'delta_psi', 'delta_n', 'delta_r', 'delta_lead',
                'delta_beta_gp', 'rho_eso', 'beta_gp', 'dob_fx', 'dob_fy', 'dob_mz',
                'target_pred_pos_err_m', 'gp_local_approx_norm_diff', 'exceed_030',
                'cont_exceed_030_s')) <= first.keys()
