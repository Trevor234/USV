"""Synthetic calibration and timestamp data, with independent expected values."""
import csv
import json
import sys

import numpy as np
import pytest

import audit_odom_timing_chain as timing
import identify_thruster_bench as bench
from replay_ep53_hardware_attribution import MeasuredHardwareProfile


def write_csv(path, rows):
    fields = list(dict.fromkeys(key for row in rows for key in row))
    with path.open('w', newline='', encoding='utf-8') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def write_jsonl(path, rows):
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')


@pytest.fixture
def bench_inputs(tmp_path):
    parameters = {
        'left': (1.07, .91, 1.2, .063, .107, .172),
        'right': (.94, 1.11, .7, .087, .193, .131),
    }
    static, steps = [], []
    for side, (fwd, rev, deadband, delay, rise, fall) in parameters.items():
        for direction, sign, gain in (('forward', 1., fwd), ('reverse', -1., rev)):
            for command in (0., .3, .6, 1., 1.4, 2., 5., 12., 20.):
                static.append(dict(side=side, direction=direction, command_n=sign * command,
                                   measured_thrust_n=sign * gain * max(command - deadband, 0.),
                                   bus_voltage_v=23.8, esc_current_a=command / 5.))
        rng = np.random.default_rng(8)
        sample_times = np.arange(0., 8., .02)
        sample_times[1:] += rng.uniform(-.003, .003, len(sample_times) - 1)
        transitions = [(sample_times[i], cmd) for i, cmd in [(0, 0), (50, 15), (125, 0), (200, -12), (275, 0)]]
        starts = []
        initial = target = 0.
        prev_time = 0.
        tau = rise
        for change, cmd in transitions:
            arrival = change + delay
            initial = target + (initial - target) * np.exp(-(arrival - prev_time) / tau)
            new_target = np.sign(cmd) * (fwd if cmd >= 0 else rev) * max(abs(cmd) - deadband, 0.)
            tau = rise if abs(new_target) > abs(initial) else fall
            starts.append((arrival, initial, new_target, tau))
            prev_time, target = arrival, new_target
        for t in sample_times:
            command = next(c for time, c in reversed(transitions) if time <= t)
            arrived = next((a for a in reversed(starts) if a[0] <= t), None)
            thrust = 0.
            if arrived:
                arrival, initial, target, tau = arrived
                thrust = target + (initial - target) * np.exp(-(t - arrival) / tau)
            steps.append(dict(side=side, timestamp_s=t, command_n=command, measured_thrust_n=thrust,
                              bus_voltage_v=23.7, esc_current_a=abs(command) / 5.))
    bollard, step = tmp_path / 'bollard.csv', tmp_path / 'step.csv'
    write_csv(bollard, static)
    write_csv(step, steps)
    return bollard, step, parameters


def test_bench_parameter_recovery_and_cli_profile(bench_inputs, tmp_path, monkeypatch):
    bollard, step, parameters = bench_inputs
    out = tmp_path / 'bench'
    monkeypatch.setattr(sys, 'argv', ['identify_thruster_bench.py', '--bollard', str(bollard), '--step', str(step),
                                     '--out', str(out), '--max-delay-s', '.3'])
    assert bench.main() == 0
    profile = MeasuredHardwareProfile.from_json(out / 'measured_hardware_profile.json')
    fields = ('fwd_scale', 'rev_scale', 'deadband_n', 'transport_delay_s', 'tau_rise_s', 'tau_fall_s')
    for side, expected in parameters.items():
        actual = [getattr(profile, f'{side}_{field}') for field in fields]
        assert actual == pytest.approx(expected, abs=2e-5)
    report = (out / 'thruster_bench_report.md').read_text()
    assert 'lag_200ms' in report and 'RMSE' in report and 'bus_voltage_v' in report


def test_step_reversal_uses_fall_until_zero_then_rise():
    crossing = .2 * np.log1p(5. / 4.)
    assert bench.evolve(5., -4., crossing, .1, .2) == pytest.approx(0.)
    assert bench.evolve(5., -4., crossing + .1, .1, .2) == pytest.approx(-4 * (1 - np.exp(-1)))


def test_csv_four_stage_latency_jitter_dropout_and_export(tmp_path, monkeypatch):
    start = 1_769_100_000_000_000_001
    ms = 1_000_000
    rows = []
    for tick, age in enumerate((100, 200, 300, 500)):
        freeze = start + tick * 1_000 * ms
        rows.append(dict(tick=tick, common_clock='steady', sensor_source_stamp_ns=freeze - age * ms,
                         ros_odom_receipt_ns=freeze - 20 * ms, mpc_freeze_ns=freeze,
                         cmd_effective_ns=freeze + 50 * ms, odom_dropped=False))
    rows.append(dict(tick=4, common_clock='steady', mpc_freeze_ns=start + 4_000 * ms, odom_dropped=True))
    data = tmp_path / 'timing.csv'
    write_csv(data, rows)
    # Header declarations bind CSV stamps on each row to a common clock.
    doc = timing.audit([data], common_clock='steady')
    assert doc['aligned_complete_rows'] == 4
    assert doc['stage_coverage'][timing.FREEZE] == 5
    age = doc['intervals']['source_to_freeze']
    assert age['median_ms'] == 250
    assert age['p95_ms'] == pytest.approx(470)
    assert age['p99_ms'] == pytest.approx(494)
    assert age['max_ms'] == 500
    assert age['jitter_std_ms'] == pytest.approx(np.std([100, 200, 300, 500]))
    assert age['p95_abs_successive_change_ms'] == pytest.approx(190)
    assert age['fraction_ge_200ms'] == .75
    assert doc['intervals']['source_to_receipt']['median_ms'] == 230
    assert doc['intervals']['receipt_to_freeze']['median_ms'] == 20
    assert doc['intervals']['freeze_to_effective']['median_ms'] == 50
    assert doc['intervals']['source_to_effective']['median_ms'] == 300
    assert doc['dropout']['rate'] == .2
    out = tmp_path / 'audit'
    monkeypatch.setattr(sys, 'argv', ['audit_odom_timing_chain.py', str(data), '--common-clock', 'steady',
                                     '--out', str(out)])
    assert timing.main() == 0
    profile = MeasuredHardwareProfile.from_json(out / 'measured_odom_delay_dist.json')
    assert profile.odom_delay_samples_s == (.1, .2, .3, .5)
    assert profile.odom_dropout_prob == .2


def test_clock_event_chain_with_explicit_offset_and_real_native_partial_events(tmp_path):
    data = tmp_path / 'clock.jsonl'
    write_jsonl(data, [
        {'type': 'clock_diagnostics_header', 'clock': 'CLOCK_MONOTONIC'},
        {'type': 'clock_diagnostics', 'event': 'cmd_effective', 'tick': 3, 'at_ns': 1_050_000_000},
        {'type': 'clock_diagnostics', 'event': 'ros_odom_receipt', 'tick': 3, 'at_ns': 980_000_000},
        {'type': 'clock_diagnostics', 'event': 'sensor_source_stamp', 'tick': 3, 'at_ns': 15_800_000_000},
        {'type': 'clock_diagnostics', 'event': 'mpc_freeze', 'tick': 3, 'at_ns': 1_000_000_000},
        {'type': 'clock_diagnostics', 'event': 'tick_begin', 'call_id': 10, 'stream': 'regulator_tick',
         'at_ns': 990_000_000, 'sim_ns': 20, 'origin_ns': 800, 'mapped_steady_ns': 820},
        {'type': 'clock_diagnostics', 'event': 'tick_end', 'call_id': 10, 'stream': 'regulator_tick',
         'at_ns': 1_010_000_000},
        {'type': 'clock_diagnostics_summary', 'dropped': 0, 'complete': True},
    ])
    unaligned = timing.audit([data])
    assert unaligned['aligned_complete_rows'] == 0
    assert unaligned['replay_profile'] is None
    aligned = timing.audit([data], source_offset_ns=-15_000_000_000)
    assert aligned['aligned_complete_rows'] == 1
    assert aligned['intervals']['source_to_freeze']['median_ms'] == 200
    assert aligned['intervals']['source_to_receipt']['median_ms'] == 180
    assert aligned['diagnostic_proxies']['diagnostic_tick_begin_to_end']['median_ms'] == 20
    assert aligned['dropout']['rate'] is None


def test_commissioning_status_reconstructs_receipt_only(tmp_path):
    data = tmp_path / 'commissioning.jsonl'
    write_jsonl(data, [
        {'type': 'commissioning_status', 'status': {
            'schema': 'p1-shipboard-commissioning-status-v1', 'at_ns': 1_000_000_000,
            'inputs': {'odom': {'count': 8, 'seen': True, 'source_stamp_ns': 940_000_000,
                                'receipt_age_ns': 20_000_000}}}},
    ])
    doc = timing.audit([data], source_offset_ns=0)
    assert doc['stage_coverage'] == dict(zip(timing.STAGES, (1, 1, 0, 0)))
    assert doc['intervals']['source_to_receipt']['median_ms'] == 40
    assert doc['diagnostic_proxies']['commissioning_receipt_to_status']['median_ms'] == 20
    assert doc['replay_profile'] is None
    assert doc['dropout']['rate'] is None


def test_invalid_clock_order_and_receive_sequence_dropout(tmp_path):
    path = tmp_path / 'bad.csv'
    write_csv(path, [
        {'tick': 1, 'odom_sequence': 11, 'sensor_source_stamp_ns': 200, 'ros_odom_receipt_ns': 150,
         'mpc_freeze_ns': 210, 'cmd_effective_ns': 220},
        {'tick': 2, 'odom_sequence': 13, 'sensor_source_stamp_ns': 290, 'ros_odom_receipt_ns': 305,
         'mpc_freeze_ns': 300, 'cmd_effective_ns': 315},
    ])
    doc = timing.audit([path], common_clock='steady')
    assert doc['clock_alignment']['invalid']['nonmonotonic_stage_order'] == 1
    assert doc['clock_alignment']['invalid']['source_to_receipt_negative_or_implausible'] == 1
    assert doc['replay_profile'] is None


def test_native_solve_job_uses_frozen_timestamps_and_ignores_scheduled_effect(tmp_path):
    jobs = tmp_path / 'solve_jobs.jsonl'
    write_jsonl(jobs, [{'target_tick': i, 'odom_sequence': 10 + 3 * i,
                        'odom_stamp_ns': 1_050_000_000 + i * 200_000_000,
                        'odom_receive_ns': 1_230_000_000 + i * 200_000_000,
                        'freeze_steady_ns': 1_300_000_000 + i * 200_000_000,
                        'target_steady_ns': 1_500_000_000 + i * 200_000_000} for i in range(2)])
    doc = timing.audit([jobs], source_offset_ns=100_000_000)
    assert doc['intervals']['source_to_freeze']['median_ms'] == 150
    assert doc['intervals']['receipt_to_freeze']['median_ms'] == 70
    assert doc['stage_coverage']['cmd_effective_ns'] == 0
    assert doc['dropout']['rate'] is None
    assert doc['replay_profile'] == {'odom_delay_samples_s': [.15, .15]}


def test_receipt_sequence_gap_is_not_a_control_tick_probability(tmp_path):
    data = tmp_path / 'received.csv'
    write_csv(data, [
        dict(odom_sequence=6, ros_odom_receipt_ns=100, sensor_source_stamp_ns=90),
        dict(odom_sequence=8, ros_odom_receipt_ns=200, sensor_source_stamp_ns=190),
    ])
    doc = timing.audit([data], common_clock='steady')
    assert doc['dropout']['receipt_sequence_gap_rate'] == pytest.approx(1/3)
    assert doc['dropout']['replay_tick_probability'] is None
    assert doc['replay_profile'] is None


def test_measured_freeze_ages_with_receipt_channel_entirely_unavailable(tmp_path):
    data = tmp_path / 'freeze.csv'
    write_csv(data, [
        dict(tick=8, common_clock='steady', sensor_source_stamp_ns=100_000_000,
             ros_odom_receipt_ns=None, mpc_freeze_ns=200_000_000),
        dict(tick=9, common_clock='steady', sensor_source_stamp_ns=200_000_000,
             ros_odom_receipt_ns=None, mpc_freeze_ns=400_000_000),
    ])
    doc = timing.audit([data])
    assert doc['dropout']['rate'] is None
    assert doc['intervals']['source_to_freeze']['median_ms'] == 150.
    assert doc['replay_profile'] == {'odom_delay_samples_s': [.1, .2]}
