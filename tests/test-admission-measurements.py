#!/usr/bin/env python3
"""Admission measurement log (SPE-150 PR2): observational lines, summary evidence rules, no effect on decisions."""
from importlib.util import module_from_spec, spec_from_file_location
from datetime import datetime, timedelta, timezone
import contextlib
import io
import json
import os
import stat
import subprocess
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = spec_from_file_location('disk_admission', ROOT / 'scripts/disk-admission.py')
da = module_from_spec(spec)
spec.loader.exec_module(da)
ORIGINAL_PROCESS_ROWS = da._process_rows
ORIGINAL_SWAP_USED = da._read_swap_used
GIB = 1024 ** 3
SECRET_ARG = 'sk-test-ARGV-SECRET-0123456789'
NOW = datetime(2026, 10, 31, 3, 0, tzinfo=timezone.utc)


def rows_for(pid, kib=1024):
    """A fake ps table: pid with a child and a grandchild, plus an unrelated process."""
    return {pid: (1, kib, 1.5), pid + 1: (pid, kib, 2.0), pid + 2: (pid + 1, kib, 0.5), 999999: (1, 7777, 9.0)}


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name).resolve() / 'admission/state.json'
        self.log = self.path.parent / 'measurements.jsonl'
        self.holders = []
        self.addCleanup(self.stop_holders)
        self.patch('_process_rows', lambda: rows_for(self.pid))
        self.patch('_read_pressure', lambda: 1)
        self.patch('_read_swap_used', lambda: 3 * GIB)
        self.pid = 4242

    def patch(self, name, value):
        patcher = unittest.mock.patch.object(da, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def stop_holders(self):
        for proc in self.holders:
            proc.kill()
            proc.wait()

    def real_holder(self):
        proc = subprocess.Popen(['/bin/sleep', '300'], stdin=subprocess.DEVNULL)
        self.holders.append(proc)
        return proc

    def reserve(self, label='build-a', proc=None, **kwargs):
        proc = proc or self.real_holder()
        self.pid = proc.pid
        return da.reserve(label, 10 * GIB, proc.pid, self.path, lambda: 400 * GIB, now=NOW, **kwargs)

    def lines(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]


class Append(Base):
    def test_reserve_appends_subtree_totals_with_a_private_file(self):
        result = self.reserve()
        self.assertTrue(result['admit'], result)
        line = self.lines()[0]
        self.assertEqual((line['event'], line['label'], line['procs'], line['rss_bytes'], line['cpu_s']),
                         ('reserve', 'build-a', 3, 3 * 1024 * 1024, 4.0))
        self.assertEqual((line['pressure'], line['concurrent'], line['free_bytes']), (1, 1, 400 * GIB))
        self.assertEqual(stat.S_IMODE(self.log.stat().st_mode), 0o600)

    def test_lines_carry_swap_in_use_additively(self):
        self.reserve()
        self.assertEqual(self.lines()[0]['swap_used_bytes'], 3 * GIB)
        self.assertEqual(self.lines()[0]['v'], da.MEASUREMENT_VERSION)   # same schema version: older readers ignore the new key
        self.patch('_read_swap_used', lambda: None)
        da._measure(self.path, 'snapshot', None, NOW)
        self.assertIsNone(self.lines()[-1]['swap_used_bytes'])
        self.assertIsNotNone(da.measurements_summary(self.path)['classes'])

    def test_swap_usage_is_parsed_from_sysctl_text_and_unreadable_is_none(self):
        text = 'total = 69632.00M  used = 2048.50M  free = 630.75M  (encrypted)'
        done = subprocess.CompletedProcess([], 0, stdout=text, stderr='')
        with unittest.mock.patch.object(da.subprocess, 'run', return_value=done):
            self.assertEqual(ORIGINAL_SWAP_USED(), int(2048.5 * 1024 ** 2))
        with unittest.mock.patch.object(da.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, stdout='garbage', stderr='')):
            self.assertIsNone(ORIGINAL_SWAP_USED())
        with unittest.mock.patch.object(da.subprocess, 'run', side_effect=OSError('no sysctl')):
            self.assertIsNone(ORIGINAL_SWAP_USED())

    def test_existing_file_with_wider_mode_is_tightened(self):
        self.path.parent.mkdir(parents=True)
        self.log.write_text('')
        os.chmod(self.log, 0o644)
        self.reserve()
        self.assertEqual(stat.S_IMODE(self.log.stat().st_mode), 0o600)

    def test_snapshot_and_advance_sample_each_live_holder(self):
        self.reserve()
        da.snapshot(self.path, lambda: (400 * GIB, 'injected'), now=NOW)
        da.queue_advance(self.path, lambda: 400 * GIB, now=NOW)
        self.assertEqual([line['event'] for line in self.lines()], ['reserve', 'snapshot', 'advance'])

    def test_refused_reserve_logs_nothing(self):
        result = da.reserve('build-a', 10 * GIB, 1, self.path, lambda: 5 * GIB, now=NOW)
        self.assertFalse(result['admit'])
        self.assertFalse(self.log.exists())

    def test_release_writes_end_line_with_duration_and_free_change(self):
        proc = self.real_holder()
        self.reserve(proc=proc)
        with unittest.mock.patch.object(da, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = NOW + timedelta(seconds=90)
            da.release('build-a', self.path, lambda: 390 * GIB)
        end = self.lines()[-1]
        self.assertEqual((end['event'], end['duration_s'], end['free_delta_bytes']), ('end', 90, -10 * GIB))

    def test_a_footprint_line_leaves_solo_and_duration_of_the_end_line_unchanged(self):
        proc = self.real_holder()
        self.reserve(proc=proc)
        start = self.lines()[0]
        da._append_measurement(self.path, {'label': start['label'], 'pid': start['pid'], 'start_token': start['start_token'],
                                           'v': 1, 'event': 'footprint', 'ts': da.iso_utc(NOW + timedelta(seconds=80)), 'fp_v': 1})
        with unittest.mock.patch.object(da, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = NOW + timedelta(seconds=90)
            da.release('build-a', self.path, lambda: 390 * GIB)
        end = self.lines()[-1]
        self.assertEqual((end['event'], end['duration_s'], end['solo']), ('end', 90, True))
        self.assertEqual(da.measurements_summary(self.path)['classes'].get('footprint'), None)

    def footprint(self, born=GIB, attribution='exclusive', truncated=False, host='m3', cls='build-cold-isolated', kind='cargo-isolated', fp_v=1,
                  reason='ok'):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        da._append_measurement(self.path, {'label': 'fp', 'v': 1, 'event': 'footprint', 'fp_v': fp_v, 'ts': da.iso_utc(NOW), 'host': host,
                                           'class': cls, 'resource': {'key': 'cargo-target:/t', 'kind': kind}, 'attribution': attribution,
                                           'reason': reason, 'born_bytes': born, 'rewritten_bytes': 0,
                                           'walk': {'truncated': truncated, 'entries': 5, 'seconds': 0.1, 'method': 'm'}})

    def groups(self):
        return {(g['host'], g['class'], g['kind']): g for g in da.measurements_summary(self.path)['footprints']['groups']}

    def test_footprint_estimate_needs_three_exclusive_complete_walks(self):
        for born in (GIB, 3 * GIB):
            self.footprint(born=born)
        group = self.groups()[('m3', 'build-cold-isolated', 'cargo-isolated')]
        self.assertEqual((group['qualifying_runs'], group['observation'], group['max_end_born_bytes']), (2, 'insufficient evidence', None))
        self.footprint(born=2 * GIB)
        group = self.groups()[('m3', 'build-cold-isolated', 'cargo-isolated')]
        self.assertEqual((group['qualifying_runs'], group['max_end_born_bytes'], group['observation']),
                         (3, 3 * GIB, 'max end-of-job born 3.00 GiB over 3 exclusive runs (not a peak)'))

    def test_unproven_footprints_are_counted_with_reasons_but_never_qualify(self):
        self.footprint(attribution='unknown', reason='truncated', truncated=True, born=9 * GIB)
        self.footprint(attribution='exclusive', truncated=True, born=9 * GIB)      # contradictory line: still refused
        self.footprint(attribution='shared', reason='shared-daemon', born=9 * GIB)
        self.footprint(born=-5)
        self.footprint(born=True)
        group = self.groups()[('m3', 'build-cold-isolated', 'cargo-isolated')]
        self.assertEqual((group['runs'], group['qualifying_runs'], group['max_end_born_bytes']), (5, 0, None))
        self.assertEqual(group['attribution'], {'unknown': 1, 'exclusive': 3, 'shared': 1})
        self.assertEqual(group['reasons']['truncated'], 1)

    def test_hosts_classes_and_resource_kinds_are_never_pooled(self):
        for host, cls, kind in (('m3', 'a', 'cargo-isolated'), ('intel', 'a', 'cargo-isolated'), ('m3', 'b', 'cargo-isolated'),
                                ('m3', 'a', 'cargo-shared')):
            self.footprint(host=host, cls=cls, kind=kind)
        self.assertEqual(len(self.groups()), 4)

    def test_unknown_footprint_versions_and_malformed_lines_are_skipped_and_counted(self):
        self.footprint(fp_v=2)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        da._append_measurement(self.path, {'label': 'fp', 'v': 1, 'event': 'footprint', 'fp_v': 1, 'ts': da.iso_utc(NOW)})
        summary = da.measurements_summary(self.path)['footprints']
        self.assertEqual((summary['groups'], summary['skipped_lines']), ([], 2))

    def test_footprint_lines_leave_the_rss_classes_untouched_and_show_in_the_report(self):
        before = da.measurements_summary(self.path)['classes']
        for _ in range(3):
            self.footprint()
        summary = da.measurements_summary(self.path)
        self.assertEqual(summary['classes'], before)
        text = da.format_measurements(summary)
        self.assertIn('footprint m3 build-cold-isolated cargo-isolated runs=3 qualifying=3', text)
        self.assertIn('max end-of-job born 1.00 GiB over 3 exclusive runs (not a peak)', text)

    def test_hostile_footprint_lines_never_crash_or_forge_report_rows(self):
        self.footprint(born=10 ** 400)                                    # would overflow float division in the display
        self.footprint(born=2 ** 50 + 1)
        self.footprint(host='m3\nfootprint forged row')
        self.footprint(cls='x\ny')
        self.footprint(fp_v=True)
        self.footprint(fp_v=1.0)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for odd in ({'walk': [], 'resource': 'x'}, {'walk': {'truncated': None}}, {'attribution': ['x']}, {'host': 7}, {'class': 5},
                    {'reason': 'r' * 10_000}, {'born_bytes': 1.5}, {'born_bytes': 'a'}, {'born_bytes': None}):
            line = {'label': 'fp', 'v': 1, 'event': 'footprint', 'fp_v': 1, 'ts': da.iso_utc(NOW), 'host': 'm3', 'class': 'c',
                    'resource': {'kind': 'cargo-isolated'}, 'attribution': 'exclusive', 'walk': {'truncated': False}, 'born_bytes': GIB}
            line.update(odd)
            da._append_measurement(self.path, line)
        summary = da.measurements_summary(self.path)
        text = da.format_measurements(summary)
        self.assertNotIn('forged row', text)
        self.assertEqual(sum(1 for row in text.splitlines() if row.startswith('footprint ')), len(summary['footprints']['groups']))
        self.assertTrue(all(g['qualifying_runs'] == 0 or g['max_end_born_bytes'] is None or g['max_end_born_bytes'] <= 2 ** 50
                            for g in summary['footprints']['groups']))
        self.assertGreaterEqual(summary['footprints']['skipped_lines'], 5)

    def test_an_oversized_byte_count_cannot_reach_the_display_even_when_it_would_qualify(self):
        for _ in range(3):
            self.footprint(born=10 ** 400)
        group = self.groups()[('m3', 'build-cold-isolated', 'cargo-isolated')]
        self.assertEqual((group['runs'], group['qualifying_runs']), (3, 0))
        da.format_measurements(da.measurements_summary(self.path))        # must not raise OverflowError

    def test_a_boolean_or_float_version_is_never_version_one(self):
        for bad in (True, 1.0):
            for _ in range(3):
                self.footprint(fp_v=bad)
        self.assertEqual(self.groups(), {})
        self.assertEqual(da.measurements_summary(self.path)['footprints']['skipped_lines'], 6)

    def test_distinct_reasons_are_capped_and_still_add_up_to_the_runs(self):
        for index in range(40):
            self.footprint(attribution='unknown', reason='r%d' % index)
        self.footprint(attribution='unknown', reason='x' * 500)
        self.footprint(attribution='unknown', reason='bad\nreason')
        group = self.groups()[('m3', 'build-cold-isolated', 'cargo-isolated')]
        self.assertLessEqual(len(group['reasons']), 17)
        self.assertEqual(sum(group['reasons'].values()), group['runs'])
        self.assertEqual(group['reasons']['other'], 26)                   # 24 distinct past the cap + the oversized and non-printable ones
        self.assertNotIn('x' * 500, json.dumps(group))

    def test_a_missing_walk_or_unproven_truncation_never_qualifies(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for walk in (None, {}, {'truncated': None}, {'truncated': 0}):
            for _ in range(3):
                line = {'label': 'fp', 'v': 1, 'event': 'footprint', 'fp_v': 1, 'ts': da.iso_utc(NOW), 'host': 'm3', 'class': 'c',
                        'resource': {'kind': 'cargo-isolated'}, 'attribution': 'exclusive', 'born_bytes': GIB}
                if walk is not None:
                    line['walk'] = walk
                da._append_measurement(self.path, line)
        self.assertEqual(self.groups()[('m3', 'c', 'cargo-isolated')]['qualifying_runs'], 0)

    def test_release_of_missing_reservation_logs_nothing(self):
        da.release('nobody', self.path)
        self.assertFalse(self.log.exists())

    def test_no_argv_or_command_text_reaches_the_log(self):
        proc = subprocess.Popen(['/bin/sh', '-c', 'sleep 300', SECRET_ARG], stdin=subprocess.DEVNULL)
        self.holders.append(proc)
        self.assertTrue(self.reserve(proc=proc)['admit'])
        da.snapshot(self.path, lambda: (400 * GIB, 'injected'), now=NOW)
        da.release('build-a', self.path)
        text = self.log.read_text()
        self.assertEqual(len(self.lines()), 3)
        self.assertNotIn(SECRET_ARG, text)
        self.assertNotIn('sleep', text)

    def test_ps_is_asked_for_numbers_only(self):
        seen = []
        real_run = subprocess.run

        def spy(cmd, *args, **kwargs):
            seen.append(cmd)
            return real_run(cmd, *args, **kwargs)

        with unittest.mock.patch.object(da.subprocess, 'run', spy):
            ORIGINAL_PROCESS_ROWS()
        columns = [c for c in seen if c[0] == '/bin/ps'][0]
        self.assertEqual(columns, ['/bin/ps', '-axo', 'pid=,ppid=,rss=,time='])

    def test_rotation_at_one_mib_keeps_one_backup(self):
        self.path.parent.mkdir(parents=True)
        self.log.write_text('x' * (da.RECEIPT_ROTATE_BYTES + 1))
        self.reserve()
        backup = self.log.with_name('measurements.jsonl.1')
        self.assertTrue(backup.exists())
        self.assertEqual(len(self.lines()), 1)


class Review(Base):
    def test_reused_pid_with_a_different_start_token_is_not_sampled(self):
        proc = self.real_holder()
        self.reserve(proc=proc)
        self.log.unlink()
        record = json.loads((self.path.parent / 'reservations/build-a.json').read_text())
        record['start_token'] = 'Thu Jan  1 00:00:00 1970'
        (self.path.parent / 'reservations/build-a.json').write_text(json.dumps(record))
        da._measure(self.path, 'snapshot', None, NOW)
        self.assertFalse(self.log.exists())

    def test_unreadable_token_skips_the_sample(self):
        self.reserve()
        self.log.unlink()
        self.patch('process_token', unittest.mock.Mock(side_effect=da.ReservationError('no ps')))
        da._measure(self.path, 'snapshot', None, NOW)
        self.assertFalse(self.log.exists())

    def test_oversized_log_is_read_from_the_newest_end(self):
        write_runs(self.log, 'old', [(1, 5, 1, 1)])
        with open(self.log, 'a') as handle:
            handle.write(('x' * 99 + '\n') * (4 * da.RECEIPT_ROTATE_BYTES // 100 + 10))
        write_runs(self.log, 'new', [(2, 6, 1, 1)])
        classes = da.measurements_summary(self.path)['classes']
        self.assertIn('new', classes)
        self.assertNotIn('old', classes)

    def test_second_rotation_attempt_never_replaces_the_backup_with_a_fresh_file(self):
        self.path.parent.mkdir(parents=True)
        self.log.write_text('x' * (da.RECEIPT_ROTATE_BYTES + 1))
        da._rotate_once(self.log)
        self.log.write_text('fresh\n')
        da._rotate_once(self.log)
        self.assertEqual(self.log.read_text(), 'fresh\n')
        self.assertEqual(self.log.with_name('measurements.jsonl.1').stat().st_size, da.RECEIPT_ROTATE_BYTES + 1)


class Isolation(Base):
    def test_log_failure_does_not_change_the_reserve_result(self):
        proc = self.real_holder()
        self.pid = proc.pid
        baseline = da.reserve('build-a', 10 * GIB, proc.pid, self.path, lambda: 400 * GIB, now=NOW)
        da.release('build-a', self.path)
        self.patch('_append_measurement', unittest.mock.Mock(side_effect=OSError('disk full')))
        before = da.MEASUREMENT_FAILURES
        again = da.reserve('build-a', 10 * GIB, proc.pid, self.path, lambda: 400 * GIB, now=NOW)
        self.assertEqual(again, baseline)
        self.assertGreater(da.MEASUREMENT_FAILURES, before)

    def test_unusable_ps_never_raises_and_is_counted(self):
        self.patch('_process_rows', lambda: None)
        before = da.MEASUREMENT_FAILURES
        self.assertTrue(self.reserve()['admit'])
        self.assertEqual(da.MEASUREMENT_FAILURES, before + 1)
        self.assertFalse(self.log.exists())

    def test_log_path_as_directory_does_not_break_snapshot_or_release(self):
        self.path.parent.mkdir(parents=True)
        self.log.mkdir()
        proc = self.real_holder()
        self.assertTrue(self.reserve(proc=proc)['admit'])
        self.assertNotIn('error', da.snapshot(self.path, lambda: (400 * GIB, 'injected'), now=NOW))
        self.assertTrue(da.release('build-a', self.path)['admit'])

    def test_sampling_happens_after_the_lock_is_dropped(self):
        held = []
        self.patch('_process_rows', lambda: held.append(self.lock_is_held()) or rows_for(self.pid))
        self.reserve()
        self.assertEqual(held, [False])

    def lock_is_held(self):
        import fcntl
        descriptor = os.open(str(self.path) + '.lock', os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except OSError:
            return True
        finally:
            os.close(descriptor)


def write_runs(path, label, runs, **extra):
    """runs: list of (pid, peak_kib, concurrent, pressure); one sample line each."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'a') as handle:
        for pid, kib, concurrent, pressure in runs:
            line = dict({'v': 1, 'ts': '2026-10-31T03:00:00Z', 'event': 'snapshot', 'label': label, 'pid': pid,
                         'start_token': 'tok%d' % pid, 'rss_bytes': kib * 1024, 'cpu_s': 1.0, 'procs': 2,
                         'pressure': pressure, 'concurrent': concurrent, 'free_bytes': GIB}, **extra)
            handle.write(json.dumps(line) + '\n')


class Summary(Base):
    def test_three_solo_runs_at_pressure_one_give_an_estimate(self):
        write_runs(self.log, 'cargo-build', [(1, 100, 1, 1), (2, 300, 1, 1), (3, 200, 1, 1)])
        entry = da.measurements_summary(self.path)['classes']['cargo-build']
        self.assertEqual((entry['runs'], entry['solo_runs'], entry['max_rss_bytes']), (3, 3, 300 * 1024))
        self.assertEqual(entry['estimate_rss_bytes'], 300 * 1024)

    def test_fewer_than_three_solo_runs_is_insufficient_evidence(self):
        write_runs(self.log, 'cargo-build', [(1, 100, 1, 1), (2, 300, 1, 1)])
        entry = da.measurements_summary(self.path)['classes']['cargo-build']
        self.assertEqual(entry['estimate'], 'insufficient evidence')
        self.assertIsNone(entry['estimate_rss_bytes'])

    def test_concurrent_and_pressured_runs_do_not_count_toward_the_estimate(self):
        write_runs(self.log, 'e2e', [(1, 100, 1, 1), (2, 100, 2, 1), (3, 100, 1, 2), (4, 100, 1, None)])
        entry = da.measurements_summary(self.path)['classes']['e2e']
        self.assertEqual((entry['solo_runs'], entry['concurrent_runs'], entry['pressured_samples']), (3, 1, 1))
        self.assertEqual(entry['qualifying_solo_runs'], 1)
        self.assertEqual(entry['estimate'], 'insufficient evidence')

    def test_class_field_wins_over_label_and_legacy_lines_are_grouped_safely(self):
        write_runs(self.log, 'a-1', [(1, 10, 1, 1)], **{'class': 'rust'})
        write_runs(self.log, 'b-2', [(2, 20, 1, 1)], **{'class': 'rust'})
        classes = da.measurements_summary(self.path)['classes']
        self.assertEqual(list(classes), ['rust'])
        self.assertEqual(classes['rust']['runs'], 2)

    def test_p95_uses_per_run_peaks_and_bad_lines_are_skipped(self):
        write_runs(self.log, 'x', [(i, i * 10, 1, 1) for i in range(1, 21)])
        with open(self.log, 'a') as handle:
            handle.write('not json\n{"label": 1}\n')
        summary = da.measurements_summary(self.path)
        self.assertEqual(summary['classes']['x']['p95_rss_bytes'], 190 * 1024)
        self.assertEqual(summary['skipped_lines'], 2)

    def test_cli_states_lower_bound_and_is_read_only(self):
        write_runs(self.log, 'x', [(1, 10, 1, 1)])
        before = self.log.read_bytes()
        for flags in ([], ['--json']):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = da.run(['measurements'] + flags, state_path=self.path, free_fn=lambda: 400 * GIB)
            self.assertEqual(rc, 0)
            self.assertIn('lower bounds', out.getvalue())
        self.assertEqual(self.log.read_bytes(), before)
        self.assertFalse(self.path.exists())

    def test_empty_log_reports_none(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(da.run(['measurements'], state_path=self.path), 0)
        self.assertIn('no measurements recorded', out.getvalue())


# Solo peaks recorded in ADR 0017 revision 4 (process-tree RSS, `disk-admission.py measurements`, 2026-11-12). An estimate below
# 1.3x its measured peak, or one that grew past the previous guess, needs a new ADR revision, not a passing edit.
MEASURED_SOLO_PEAK_GIB = {'build-crate': 4.39, 'build-workspace': 4.90, 'container-suite': 1.98}
RECALIBRATED_ESTIMATE_GIB = {'build-crate': 6, 'build-workspace': 8, 'container-suite': 4}


class ClassEstimateCalibrationTests(unittest.TestCase):
    def default_gib(self, name):
        spec = da.WORKLOAD_CLASSES[name]
        return (spec['mem_base_mib'] + spec['mem_per_job_mib'] * spec['jobs']) / 1024

    def test_estimates_match_the_adr_revision_4_table(self):
        for name, expected in RECALIBRATED_ESTIMATE_GIB.items():
            self.assertEqual(self.default_gib(name), expected, name)

    def test_every_estimate_keeps_a_margin_over_the_measured_peak(self):
        for name, peak in MEASURED_SOLO_PEAK_GIB.items():
            self.assertGreaterEqual(self.default_gib(name), 1.3 * peak, name)

    def test_the_class_without_enough_runs_is_not_recalibrated(self):
        self.assertEqual(self.default_gib('build-cold-isolated'), 16)


if __name__ == '__main__':
    unittest.main()
