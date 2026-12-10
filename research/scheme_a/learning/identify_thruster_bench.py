#!/usr/bin/env python3
"""Fit each thruster's static response and delayed first-order dynamics offline."""
from __future__ import annotations

import argparse
import csv
from pathlib import Path

import numpy as np
from scipy.optimize import least_squares

from replay_ep53_hardware_attribution import MeasuredHardwareProfile, output_dir, write_artifact, write_json


SIDES = ('left', 'right')
DIRECTIONS = ('forward', 'reverse')


def read_csv(path, required):
    with Path(path).open(encoding='utf-8-sig', newline='') as stream:
        reader = csv.DictReader(stream)
        missing = set(required) - set(reader.fieldnames or ())
        if missing:
            raise ValueError(f'{path}: missing CSV fields {sorted(missing)}')
        rows = list(reader)
    if not rows:
        raise ValueError(f'{path}: empty CSV')
    for row in rows:
        row['side'] = row['side'].strip().lower()
        if row['side'] not in SIDES:
            raise ValueError(f"{path}: invalid side {row['side']!r}")
    return rows


def numeric(rows, key):
    values = np.array([float(row[key]) for row in rows])
    if not np.all(np.isfinite(values)):
        raise ValueError(f'{key} must be finite')
    return values


def diagnostics(y, prediction):
    residual = y - prediction
    sse = float(residual @ residual)
    centered = y - y.mean()
    sst = float(centered @ centered)
    return dict(n=len(y), r2=1. - sse / sst if sst > 0 else None,
                rmse_n=float(np.sqrt(sse / len(y))), max_abs_residual_n=float(np.max(np.abs(residual))))


def fit_static(rows, plateau_n, thrust_magnitude):
    direction = [{'fwd': 'forward', 'rev': 'reverse'}.get(r['direction'].lower().strip(),
                                                       r['direction'].lower().strip()) for r in rows]
    if set(direction) != set(DIRECTIONS):
        raise ValueError('Bollard-pull requires forward and reverse groups for each side')
    reverse = np.array(direction) == 'reverse'
    command = numeric(rows, 'command_n')
    if np.any((command < 0.) & ~reverse):
        raise ValueError('Forward bollard-pull command must be nonnegative')
    command = np.abs(command)
    measured = numeric(rows, 'measured_thrust_n')
    if thrust_magnitude and np.any(measured < 0):
        raise ValueError('Magnitude-mode bollard-pull thrust must be nonnegative')
    if not thrust_magnitude:
        measured = np.where(reverse, -measured, measured)
    plateau = np.abs(measured) <= plateau_n
    direction_data = {}
    for label, selected in zip(DIRECTIONS, (~reverse, reverse), strict=True):
        driven = command[selected & (measured > plateau_n)]
        if len(np.unique(driven)) < 2:
            raise ValueError(f'{label}: need at least two distinct driven command magnitudes')
        # A zero-thrust point after thrust starts is recorded as a potential anomaly.
        contiguous = selected & plateau & (command < driven.min())
        direction_data[label] = dict(
            plateau_max_command_n=float(command[contiguous].max()) if contiguous.any() else None,
            first_driven_command_n=float(driven.min()), plateau_points=int(contiguous.sum()),
            off_plateau_zero_points=int((selected & plateau & ~contiguous).sum()),
        )
    upper = min(item['first_driven_command_n'] for item in direction_data.values())
    detected = [item['plateau_max_command_n'] for item in direction_data.values()
                if item['plateau_max_command_n'] is not None]
    initial = min(max(detected, default=0.), .99 * upper)
    def predict(p):
        forward, reverse_gain, deadband = p
        return np.where(reverse, reverse_gain, forward) * np.maximum(command - deadband, 0.)

    fitted = least_squares(lambda p: predict(p) - measured, (1., 1., initial),
                           bounds=((0., 0., 0.), (np.inf, np.inf, upper)))
    gain_fwd, gain_rev, deadband = map(float, fitted.x)
    prediction = predict(fitted.x)
    for label, selected in zip(DIRECTIONS, (~reverse, reverse), strict=True):
        direction_data[label].update(diagnostics(measured[selected], prediction[selected]))
    return dict(gain_fwd=gain_fwd, gain_rev=gain_rev, deadband_n=deadband,
                plateau_threshold_n=plateau_n, directions=direction_data,
                **diagnostics(measured, prediction))


def evolve(thrust, target, elapsed, rise, fall):
    if thrust * target < 0.:
        crossing = fall * np.log1p(abs(thrust / target))
        if elapsed >= crossing:
            return target * -np.expm1(-(elapsed - crossing) / rise)
        return target + (thrust - target) * np.exp(-elapsed / fall)
    tau = rise if abs(target) >= abs(thrust) else fall
    return target + (thrust - target) * np.exp(-elapsed / tau)


def predict_step(t, command_target, initial, delay, rise, fall):
    """Evaluate exact held-command response at irregular measurement timestamps."""
    changes = np.flatnonzero(np.diff(command_target)) + 1
    event_times = t[changes] + delay
    event_values = command_target[changes]
    predicted = np.empty_like(t)
    predicted[0] = thrust = initial
    last = t[0]
    target = command_target[0]
    j = 0
    for i, now in enumerate(t[1:], 1):
        while j < len(changes) and event_times[j] < now:
            thrust = evolve(thrust, target, event_times[j] - last, rise, fall)
            last = event_times[j]
            target = event_values[j]
            j += 1
        thrust = evolve(thrust, target, now - last, rise, fall)
        predicted[i] = thrust
        last = now
    return predicted


def fit_step(rows, static, max_delay_s, max_tau_s):
    t = numeric(rows, 'timestamp_s')
    order = np.argsort(t)
    t = t[order]
    if len(t) < 8 or np.any(np.diff(t) <= 0.):
        raise ValueError('Step response needs at least eight samples and unique timestamps per side')
    t -= t[0]
    command = numeric(rows, 'command_n')[order]
    measured = numeric(rows, 'measured_thrust_n')[order]
    gain = np.where(command < 0., static['gain_rev'], static['gain_fwd'])
    target = gain * np.sign(command) * np.maximum(abs(command) - static['deadband_n'], 0.)
    transitions = np.flatnonzero(np.diff(target)) + 1
    abs_changes = np.diff(np.abs(target))[transitions - 1]
    if not ((abs_changes > 0.).any() and (abs_changes < 0.).any()):
        raise ValueError('Step CSV must include both rising and falling thrust magnitude steps per side')
    if t[-1] - t[transitions[-1]] <= max_delay_s:
        raise ValueError('Step CSV needs a tail after the final step longer than the delay search limit')

    def residual(p):
        return predict_step(t, target, measured[0], *p) - measured

    tau_start = min(.10, max_tau_s / 2)
    candidates = [
        least_squares(residual, (d, tau_start, tau_start),
                      bounds=((0., 1e-6, 1e-6), (max_delay_s, max_tau_s, max_tau_s)),
                      x_scale=(max_delay_s, max_tau_s, max_tau_s))
        for d in np.linspace(0., max_delay_s, 5)
    ]
    best = min((fit for fit in candidates if fit.success), key=lambda fit: fit.cost, default=None)
    if best is None:
        raise ValueError('Step response optimizer failed to converge')
    delay, rise, fall = map(float, best.x)
    at_bounds = [key for key, value, upper in zip(('delay', 'rise', 'fall'), best.x,
                                                (max_delay_s, max_tau_s, max_tau_s), strict=True)
                 if value >= .99 * upper]
    return dict(transport_delay_s=delay, tau_rise_s=rise, tau_fall_s=fall,
                median_sample_interval_s=float(np.median(np.diff(t))),
                rise_steps=int((abs_changes > 0).sum()), fall_steps=int((abs_changes < 0).sum()),
                observed_steps=len(transitions), near_upper_search_bound=at_bounds,
                **diagnostics(measured[1:], predict_step(t, target, measured[0], *best.x)[1:]))


def fit_bench(bollard, step, *, plateau_n=.10, max_delay_s=.5, max_tau_s=2., thrust_magnitude=False):
    for name, val in dict(plateau_n=plateau_n, max_delay_s=max_delay_s, max_tau_s=max_tau_s).items():
        if not np.isfinite(val) or val <= 0.:
            raise ValueError(f'{name} must be positive and finite')
    if max_tau_s <= 1e-6:
        raise ValueError('max_tau_s must exceed 1 µs')
    static_rows = read_csv(bollard, ('side', 'direction', 'command_n', 'measured_thrust_n'))
    step_rows = read_csv(step, ('side', 'timestamp_s', 'command_n', 'measured_thrust_n'))
    sides, profile_fields = {}, {}
    for side in SIDES:
        steady = [r for r in static_rows if r['side'] == side]
        transient = [r for r in step_rows if r['side'] == side]
        static = fit_static(steady, plateau_n, thrust_magnitude)
        dynamic = fit_step(transient, static, max_delay_s, max_tau_s)
        electrical = {}
        for name in ('bus_voltage_v', 'esc_current_a'):
            for label, group in (('bollard', steady), ('step', transient)):
                samples = [r for r in group if r.get(name)]
                if samples:
                    values = numeric(samples, name)
                    electrical[f'{label}_{name}'] = dict(n=len(values), min=float(min(values)),
                                                          median=float(np.median(values)), max=float(max(values)))
        sides[side] = dict(static=static, step=dynamic, electrical=electrical)
        profile_fields.update({f'{side}_{suffix}': value for suffix, value in dict(
            fwd_scale=static['gain_fwd'], rev_scale=static['gain_rev'], deadband_n=static['deadband_n'],
            transport_delay_s=dynamic['transport_delay_s'], tau_rise_s=dynamic['tau_rise_s'],
            tau_fall_s=dynamic['tau_fall_s'],
        ).items()})
    return MeasuredHardwareProfile(**profile_fields), sides


def render(sides):
    lines = ['# Thruster bench identification', '',
             'Static map uses a shared deadband per side and separate forward and reverse gains. '
             'Plateau detection uses the absolute force threshold printed below. The dynamic fit uses that static map, '
             'the first observed thrust as the initial condition, and a pure delay followed by magnitude-dependent lag. '
             'The aggregate dynamic fit reports residual diagnostics across the full step series after initialization.', '',
             '| Side | Gain F / R | Deadband N | Delay ms | Rise / fall tau ms | Step R² | Step RMSE N | Step maximum residual N |',
             '|---|---|---:|---:|---|---:|---:|---:|']
    for side, entry in sides.items():
        s, d = entry['static'], entry['step']
        lines.append(f"| {side} | {s['gain_fwd']:.5f} / {s['gain_rev']:.5f} | {s['deadband_n']:.4f} "
                     f"| {1000*d['transport_delay_s']:.2f} | {1000*d['tau_rise_s']:.2f} / {1000*d['tau_fall_s']:.2f} "
                     f"| {d['r2'] if d['r2'] is not None else 'unavailable'} | {d['rmse_n']:.4f} | {d['max_abs_residual_n']:.4f} |")
    for side, entry in sides.items():
        s, d = entry['static'], entry['step']
        lines += ['', f'## {side.capitalize()}', '',
                  f"Plateau threshold {s['plateau_threshold_n']:.3f} N. "
                  f"Median step sample interval {1000*d['median_sample_interval_s']:.2f} ms. "
                  f"Rise/fall steps {d['rise_steps']}/{d['fall_steps']}."]
        if d['near_upper_search_bound']:
            lines += [f"Fit near upper search bound for {', '.join(d['near_upper_search_bound'])}."]
        for direction, stats in s['directions'].items():
            lines += [f"- {direction} plateau through {stats['plateau_max_command_n']} N "
                      f"({stats['plateau_points']} points), first driven at {stats['first_driven_command_n']} N, "
                      f"{stats['off_plateau_zero_points']} off-plateau zero readings. "
                      f"R² {stats['r2']}, RMSE {stats['rmse_n']:.4f} N, maximum residual {stats['max_abs_residual_n']:.4f} N."]
        if not entry['electrical']:
            lines += ['- Voltage and current coverage was unavailable.']
        for channel, stats in entry['electrical'].items():
            lines += [f"- {channel} min/median/max {stats['min']:.3f}/{stats['median']:.3f}/{stats['max']:.3f}, n={stats['n']}."]
    lines += ['', '## WO-6 comparison', '',
              'WO-6 asym_5pct and asym_10pct use directional gain differences of 10 and 20 percentage points '
              'around unit mean gain. The lag cases use a single tau of 100 or 200 ms per side with zero transport delay.', '']
    for direction in ('fwd', 'rev'):
        left, right = (sides[side]['static'][f'gain_{direction}'] for side in SIDES)
        lines += [f"- {direction} left/right deviations from unity {100*(left-1):+.2f}% / {100*(right-1):+.2f}%. "
                  f"Left minus right {100*(left-right):+.2f} percentage points."]
    for side, entry in sides.items():
        step = entry['step']
        for field in ('tau_rise_s', 'tau_fall_s'):
            tau = step[field]
            lines += [f"- {side} {field} {1000*tau:.2f} ms, {tau/.10:.2f}× lag_100ms and {tau/.20:.2f}× lag_200ms. "
                      f"Transport plus tau {1000*(tau+step['transport_delay_s']):.2f} ms."]
    return '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bollard', type=Path, required=True)
    parser.add_argument('--step', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--plateau-noise-n', type=float, default=.10)
    parser.add_argument('--max-delay-s', type=float, default=.5)
    parser.add_argument('--max-tau-s', type=float, default=2.)
    parser.add_argument('--bollard-thrust-magnitude', action='store_true')
    args = parser.parse_args()
    try:
        profile, diagnostics_by_side = fit_bench(
            args.bollard, args.step, plateau_n=args.plateau_noise_n, max_delay_s=args.max_delay_s,
            max_tau_s=args.max_tau_s, thrust_magnitude=args.bollard_thrust_magnitude,
        )
        out = output_dir(args.out)
        targets = [out / name for name in ('measured_hardware_profile.json', 'thruster_bench_report.md')]
        if {p.resolve() for p in targets} & {args.bollard.resolve(), args.step.resolve()}:
            raise ValueError('Output would replace an input file')
        write_json(targets[0], profile.to_dict())
        write_artifact(targets[1], render(diagnostics_by_side))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
