#!/usr/bin/env python3
"""Audit recorded odometry and command timestamps without executing control."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
import json
from pathlib import Path

import numpy as np

from replay_ep53_hardware_attribution import output_dir, write_artifact, write_json


STAGES = ('sensor_source_stamp_ns', 'ros_odom_receipt_ns', 'mpc_freeze_ns', 'cmd_effective_ns')
SENSOR, RECEIPT, FREEZE, EFFECTIVE = STAGES
INTERVALS = {
    'source_to_receipt': (SENSOR, RECEIPT),
    'receipt_to_freeze': (RECEIPT, FREEZE),
    'source_to_freeze': (SENSOR, FREEZE),
    'freeze_to_effective': (FREEZE, EFFECTIVE),
    'source_to_effective': (SENSOR, EFFECTIVE),
}
WO6_MS = 200.
NATIVE_JOB_FIELDS = {SENSOR: 'odom_stamp_ns', RECEIPT: 'odom_receive_ns', FREEZE: 'freeze_steady_ns'}


def timestamp(value):
    if value is None or value == '':
        return None
    if type(value) is int:
        return value
    if isinstance(value, str):
        return int(value)
    raise ValueError(f'Expected an integer nanosecond timestamp or sequence, found {value!r}')


def truth(value):
    if value in (True, 'true', 'True', '1'):
        return True
    if value in (False, 'false', 'False', '0'):
        return False
    if value is None or value == '':
        return None
    raise ValueError(f'Invalid dropout flag {value!r}')


def records(path):
    with Path(path).open(encoding='utf-8-sig', newline='') as stream:
        if Path(path).suffix.lower() == '.csv':
            yield from csv.DictReader(stream)
        else:
            for line in stream:
                if line.strip():
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        raise ValueError(f'{path}: each JSONL line must be an object')
                    yield row


def merge_value(row, field, value):
    if value is None:
        return
    if field in row and row[field] != value:
        raise ValueError(f'Conflicting values for {field} on the same capture/sample identifier')
    row[field] = value


def normalize(paths):
    grouped = {}
    capture_notes = Counter()
    native_events = defaultdict(list)
    clocks = {}
    for path in paths:
        clock_header = False
        clock_summary = False
        default_capture = str(Path(path).resolve())
        native_calls = {}
        for index, record in enumerate(records(path)):
            if isinstance(record.get('data'), str) and record['data'].lstrip().startswith('{'):
                record = {**record, **json.loads(record['data'])}
            kind = record.get('type')
            capture = record.get('capture_id') or default_capture
            if kind == 'clock_diagnostics_header':
                clock_header = True
                capture_notes['clock_diagnostics_headers'] += 1
            if record.get('common_clock'):
                merge_value(clocks, capture, record['common_clock'])
            if kind == 'clock_diagnostics_summary':
                clock_summary = True
                capture_notes['diagnostic_buffer_dropped_records'] += timestamp(record.get('dropped')) or 0
                if record.get('complete') is not True:
                    capture_notes['incomplete_clock_diagnostics_summaries'] += 1
            event = record.get('event')
            at_ns = timestamp(record.get('at_ns'))
            if kind == 'clock_diagnostics' and event in ('tick_begin', 'tick_locked', 'tick_end') and at_ns is not None:
                key = (record.get('stream'), record.get('call_id'))
                if key[1] is not None:
                    merge_value(native_calls.setdefault(key, {}), event, at_ns)
            if all(record.get(k) is not None for k in ('sim_ns', 'mapped_steady_ns', 'origin_ns')):
                capture_notes['clock_map_checks'] += 1
                if timestamp(record['origin_ns']) + timestamp(record['sim_ns']) != timestamp(record['mapped_steady_ns']):
                    capture_notes['clock_map_mismatches'] += 1

            status = record.get('status') if isinstance(record.get('status'), dict) else record
            status_odom = (status.get('inputs') or {}).get('odom')
            if isinstance(status_odom, dict):
                capture_notes['commissioning_status_rows'] += 1
                now = timestamp(status.get('at_ns'))
                age = timestamp(status_odom.get('receipt_age_ns'))
                if age is not None and age < 0:
                    raise ValueError('Negative commissioning odometry receipt age')
                if age is not None:
                    native_events['commissioning_receipt_to_status'].append(age / 1e6)
                native_fields = {SENSOR: status_odom.get('source_stamp_ns'),
                                 RECEIPT: now - age if None not in (now, age) else None}
            else:
                native_fields = {}
            native_job = all(record.get(name) not in (None, '') for name in NATIVE_JOB_FIELDS.values())
            if native_job:
                capture_notes['frozen_solve_job_rows'] += 1
                native_fields.update({stage: record[name] for stage, name in NATIVE_JOB_FIELDS.items()})
            explicit = {stage: record.get(stage, status.get(stage)) for stage in STAGES}
            stage_event = next((stage for stage in STAGES if event in (stage, stage.removesuffix('_ns'))), None)
            if stage_event and explicit[stage_event] in (None, ''):
                logged = timestamp(record.get('timestamp_ns'))
                explicit[stage_event] = at_ns if logged is None else logged
            stage_values = {stage: timestamp(explicit[stage] if explicit[stage] not in ('', None)
                                             else native_fields.get(stage)) for stage in STAGES}
            if not (any(v is not None for v in stage_values.values()) or stage_event or status_odom is not None
                    or any(stage in record for stage in STAGES) or 'odom_dropped' in record):
                continue
            # Native status seq is a publishing counter, so each status observation is independent.
            if status_odom is not None and not any(v is not None for v in explicit.values()):
                sample = ('status_row', str(path), index)
            elif record.get('target_tick') not in (None, '') and record.get('tick') in (None, ''):
                sample = ('tick', str(record['target_tick']))
            else:
                sample = next(((k, str(record[k])) for k in ('tick', 'sample_id', 'sequence')
                               if record.get(k) not in (None, '')), ('row', str(path), index))
            row = grouped.setdefault((capture, sample), {'capture_id': capture, 'sample': sample})
            if clock_header and kind == 'clock_diagnostics' and stage_event in (RECEIPT, FREEZE, EFFECTIVE):
                merge_value(row, f'{stage_event}_clock', 'CLOCK_MONOTONIC')
            for stage, value in stage_values.items():
                merge_value(row, stage, value)
                merge_value(row, f'{stage}_clock', record.get(f'{stage}_clock') or status.get(f'{stage}_clock'))
            if native_job:
                for stage in (RECEIPT, FREEZE):
                    row.setdefault(f'{stage}_clock', 'CLOCK_MONOTONIC')
            elif RECEIPT in native_fields and stage_values[RECEIPT] is not None and explicit[RECEIPT] in (None, ''):
                row.setdefault(f'{RECEIPT}_clock', 'CLOCK_MONOTONIC')
            # SolveJobs select one of the received packets per freeze. Gaps in
            # the selected odometry sequence can be caused by this decimation.
            if not native_job:
                merge_value(row, 'odom_sequence', timestamp(record.get('odom_sequence')))
            merge_value(row, 'odom_dropped', truth(record.get('odom_dropped')))
            if RECEIPT in record:
                row['receipt_column_recorded'] = True
        if clock_header and not clock_summary:
            capture_notes['missing_clock_diagnostics_summaries'] += 1
        for event in native_calls.values():
            for label, a, b in (('diagnostic_tick_begin_to_locked', 'tick_begin', 'tick_locked'),
                                ('diagnostic_tick_begin_to_end', 'tick_begin', 'tick_end')):
                if a in event and b in event and event[b] >= event[a]:
                    native_events[label].append((event[b] - event[a]) / 1e6)
    return list(grouped.values()), dict(capture_notes), dict(native_events), clocks


def stats(values):
    if not values:
        return dict(count=0, median_ms=None, p95_ms=None, p99_ms=None, max_ms=None,
                    jitter_std_ms=None, p95_abs_successive_change_ms=None, fraction_ge_200ms=None)
    a = np.asarray(values, dtype=np.float64)
    q = np.percentile(a, [50, 95, 99])
    return dict(count=len(a), median_ms=float(q[0]), p95_ms=float(q[1]), p99_ms=float(q[2]),
                max_ms=float(a.max()), jitter_std_ms=float(a.std()),
                p95_abs_successive_change_ms=float(np.percentile(np.abs(np.diff(a)), 95)) if len(a) > 1 else None,
                fraction_ge_200ms=float(np.mean(a >= WO6_MS)))


def sample_dropout(row, receipt_captures):
    if row.get('odom_dropped') is not None:
        return row['odom_dropped'], 'explicit_flag'
    if (row.get('receipt_column_recorded') and FREEZE in row
            and row['sample'][0] == 'tick' and row['capture_id'] in receipt_captures):
        return RECEIPT not in row, 'empty_receipt_in_sample_row'
    return None, None


def dropout_stats(rows, receipt_captures):
    tick_expected = tick_dropped = sequence_expected = sequence_dropped = 0
    semantics = Counter()
    sequence_by_capture = defaultdict(set)
    captures_with_tick_evidence = set()
    for row in rows:
        capture = row['capture_id']
        if row.get('odom_sequence') is not None and RECEIPT in row and FREEZE not in row:
            sequence_by_capture[capture].add(row['odom_sequence'])
        dropped, method = sample_dropout(row, receipt_captures)
        if method:
            captures_with_tick_evidence.add(capture)
            tick_expected += 1
            tick_dropped += dropped
            semantics[method] += 1
    for capture, seqs in sequence_by_capture.items():
        if capture not in captures_with_tick_evidence and len(seqs) >= 2:
            span = max(seqs) - min(seqs) + 1
            sequence_expected += span
            sequence_dropped += span - len(seqs)
            semantics['receive_sequence_gaps'] += span
    expected, dropped = tick_expected + sequence_expected, tick_dropped + sequence_dropped
    return dict(expected=expected, dropped=dropped, rate=dropped / expected if expected else None,
                evidence=dict(semantics),
                per_tick_rate=tick_dropped / tick_expected if tick_expected else None,
                receipt_sequence_gap_rate=sequence_dropped / sequence_expected if sequence_expected else None,
                replay_tick_probability=tick_dropped / tick_expected if tick_expected and not sequence_expected else None)


def audit(paths, *, common_clock=None, source_offset_ns=None, max_age_ms=10_000.):
    if not np.isfinite(max_age_ms) or max_age_ms <= 0.:
        raise ValueError('Clock plausibility bound must be positive and finite')
    rows, notes, native_events, declared_clocks = normalize(paths)
    receipt_captures = {r['capture_id'] for r in rows
                        if r.get('receipt_column_recorded') and r['sample'][0] == 'tick'
                        and FREEZE in r and RECEIPT in r}
    coverage = Counter()
    invalid = Counter()
    intervals = {name: defaultdict(list) for name in INTERVALS}
    aligned_ns = []
    invalid_full = full = 0
    capture_freezes = {}
    source_regressions = reused_source_stamps = 0
    # Stage logs can be flushed by stream. Order successive changes by freeze, receipt,
    # or source, within each independent capture.
    rows.sort(key=lambda r: (r['capture_id'], r.get(FREEZE, r.get(RECEIPT, r.get(SENSOR, -1)))))
    for row in rows:
        capture = row['capture_id']
        coverage.update(k for k in STAGES if k in row)
        default = common_clock or declared_clocks.get(capture)
        clock = {k: row.get(f'{k}_clock') or default for k in STAGES}
        stamps = {k: row[k] for k in STAGES if k in row}
        if source_offset_ns is not None and SENSOR in stamps:
            stamps[SENSOR] += source_offset_ns
            clock[SENSOR] = next((clock[k] for k in (RECEIPT, FREEZE, EFFECTIVE) if k in stamps), None)
            clock[SENSOR] = clock[SENSOR] or 'explicit_source_offset'
        if (RECEIPT in stamps and FREEZE in stamps and stamps[RECEIPT] > stamps[FREEZE]
                or FREEZE in stamps and EFFECTIVE in stamps and stamps[FREEZE] > stamps[EFFECTIVE]):
            invalid['nonmonotonic_stage_order'] += 1
        valid = set()
        if FREEZE in stamps and SENSOR in stamps:
            previous = capture_freezes.get(capture)
            if previous is not None and stamps[FREEZE] > previous[0]:
                source_regressions += int(stamps[SENSOR] < previous[1])
                reused_source_stamps += int(stamps[SENSOR] == previous[1])
            capture_freezes[capture] = (stamps[FREEZE], stamps[SENSOR])
        for label, (a, b) in INTERVALS.items():
            if a not in stamps or b not in stamps:
                continue
            same = clock[a] is not None and clock[a] == clock[b]
            mapped_by_offset = a == SENSOR and source_offset_ns is not None and (
                clock[b] is None or clock[b] == clock[a])
            if not (same or mapped_by_offset):
                invalid[f'{label}_unknown_or_mismatched_clock'] += 1
                continue
            ns = stamps[b] - stamps[a]
            if ns < 0. or ns > max_age_ms * 1e6:
                invalid[f'{label}_negative_or_implausible'] += 1
                continue
            intervals[label][capture].append(ns / 1e6)
            valid.add(label)
            if label == 'source_to_freeze' and sample_dropout(row, receipt_captures)[0] is not True:
                aligned_ns.append(ns)
        if len(stamps) == 4:
            full += 1
            invalid_full += not {'source_to_receipt', 'receipt_to_freeze', 'freeze_to_effective'}.issubset(valid)
    dropout = dropout_stats(rows, receipt_captures)
    quality_problem = bool(invalid or source_regressions or notes.get('clock_map_mismatches')
                           or notes.get('incomplete_clock_diagnostics_summaries')
                           or notes.get('missing_clock_diagnostics_summaries'))
    profile = None
    if aligned_ns and not quality_problem:
        profile = dict(odom_delay_samples_s=[x / 1e9 for x in aligned_ns])
        if dropout['replay_tick_probability'] is not None:
            profile['odom_dropout_prob'] = dropout['replay_tick_probability']
    interval_stats = {}
    for label, by_capture in intervals.items():
        result = stats([x for values in by_capture.values() for x in values])
        # Adjacent captures have no well-defined successive jitter.
        successive = [abs(b - a) for values in by_capture.values() for a, b in zip(values, values[1:])]
        result['p95_abs_successive_change_ms'] = float(np.percentile(successive, 95)) if successive else None
        interval_stats[label] = result
    return dict(stage_coverage={stage: coverage[stage] for stage in STAGES}, samples=len(rows),
                complete_rows=full, aligned_complete_rows=full - invalid_full,
                clock_alignment=dict(common_clock=common_clock, declared_capture_clocks=declared_clocks,
                                     source_offset_ns=source_offset_ns,
                                     max_age_ms=max_age_ms, invalid=dict(invalid),
                                     source_stamp_regressions=source_regressions, quality_problem=quality_problem),
                intervals=interval_stats,
                diagnostic_proxies={k: stats(v) for k, v in native_events.items()},
                diagnostics=notes, dropout={**dropout, 'reused_source_stamps_at_freeze': reused_source_stamps},
                odom_delay_1tick_ms=WO6_MS, replay_profile=profile)


def render(doc):
    lines = ['# Odometry timing chain audit', '',
             'The replay observation age is sensor source to MPC freeze. Physical command effectiveness is a separate stage. '
             'All arithmetic uses integer nanosecond timestamps before converting to ms. Percentiles use linear interpolation. '
             'Jitter is population standard deviation, with P95 of absolute successive age changes also reported.', '',
             f"Observed {doc['samples']} grouped samples, {doc['complete_rows']} with all four fields, "
             f"{doc['aligned_complete_rows']} with valid aligned four-stage timing.", '',
             '| Recorded stage | Samples |', '|---|---:|']
    for stage, count in doc['stage_coverage'].items():
        lines.append(f'| {stage} | {count} |')
    lines += ['', '| Interval | n | Median ms | P95 ms | P99 ms | Max ms | Jitter ms | Successive Δ P95 ms | ≥200 ms |',
              '|---|---:|---:|---:|---:|---:|---:|---:|---:|']
    for label, stats_row in (doc['intervals'] | doc['diagnostic_proxies']).items():
        values = ['—' if v is None else f'{v:.3f}' if isinstance(v, float) else str(v) for v in stats_row.values()]
        lines.append(f"| {label} | " + ' | '.join(values) + ' |')
    clock = doc['clock_alignment']
    lines += ['', f"Declared shared clock {clock['common_clock']}. Source-to-local offset {clock['source_offset_ns']} ns. "
              f"Source timestamp regressions {clock['source_stamp_regressions']}.",
              f"Clock and stage-order issues {clock['invalid'] or 'none observed'}. "
              f"Diagnostic capture counters {doc['diagnostics'] or 'unavailable'}."]
    drop = doc['dropout']
    if drop['rate'] is None:
        lines += ['Odometry dropout rate unavailable. The capture has no dropout flags or measurable receipt sequence.']
    else:
        lines += [f"Odometry dropout {drop['dropped']}/{drop['expected']} ({drop['rate']:.3%}), "
                  f"using {drop['evidence']}. Per-tick rate {drop['per_tick_rate']}, "
                  f"receipt sequence gap rate {drop['receipt_sequence_gap_rate']}."]
    lines += [f"Repeated source stamps across successive freezes {drop['reused_source_stamps_at_freeze']}. "
              'A repeat can indicate stale data or reuse of a valid slower-rate sample.']
    if doc['replay_profile'] is None:
        lines += ['Replay distribution unavailable. Collect aligned source and freeze observations and resolve clock evidence gaps.']
    elif 'odom_dropout_prob' not in doc['replay_profile']:
        lines += ['Replay distribution contains measured ages. A per-control-tick dropout probability is unavailable.']
    lines += ['', 'Native commissioning status and clock diagnostics can expose partial timing and scheduler durations. '
              'The diagnostic proxy rows describe those observations. The four chain stages require directly logged '
              'or explicitly correlated timestamps. Preserve the capture identity across files when joining stage events.']
    return '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('logs', type=Path, nargs='+', help='JSONL or CSV input logs')
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--common-clock', help='Clock name when all supplied canonical stage stamps have verified alignment')
    parser.add_argument('--source-offset-ns', type=int, help='Add a measured offset to source stamps to map them to the receipt clock')
    parser.add_argument('--max-age-ms', type=float, default=10_000.)
    args = parser.parse_args()
    try:
        doc = audit(args.logs, common_clock=args.common_clock, source_offset_ns=args.source_offset_ns,
                    max_age_ms=args.max_age_ms)
        out = output_dir(args.out)
        targets = [out / name for name in ('measured_odom_delay_dist.json', 'odom_timing_report.md')]
        if {p.resolve() for p in targets} & {p.resolve() for p in args.logs}:
            raise ValueError('Output would replace an input file')
        write_json(targets[0], doc)
        write_artifact(targets[1], render(doc))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
