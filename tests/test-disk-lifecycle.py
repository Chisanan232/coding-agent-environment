#!/usr/bin/env python3
"""scripts/disk-lifecycle.py (SPE-217): tiers, cooldowns, backoff, fail-closed state, locking, dry-run, sample rotation, plist, pinned command."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = spec_from_file_location('disk_lifecycle', ROOT / 'scripts/disk-lifecycle.py')
lc = module_from_spec(spec)
spec.loader.exec_module(lc)
GIB = lc.GIB
KB_PER_GIB = 1024 * 1024
T0 = 1_800_000_000.0


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = str(Path(self.temp.name).resolve())
        self.state_dir = os.path.join(self.home, '.cache/coding-agent-environment/lifecycle')
        self.calls = []
        self.outcome = {'result': 'DONE', 'reclaimed_kb_by_df': 50 * KB_PER_GIB}

    def env(self, free_gib, now=T0, **extra):
        env = {'CAE_LIFECYCLE_TEST_ROOT': self.home, 'CAE_LIFECYCLE_TEST_DF_KB': str(int(free_gib * KB_PER_GIB)),
               'CAE_LIFECYCLE_TEST_NOW': str(now)}
        env.update({'CAE_LIFECYCLE_TEST_' + k: str(v) for k, v in extra.items()})
        return env

    def fake_exec(self, argv, timeout):
        self.calls.append(argv)
        return 0, 'heavy-run: granted\n' + json.dumps(self.outcome) + '\n'

    def tick(self, free_gib, now=T0, dry_run=False, exec_=None, **extra):
        with unittest.mock.patch.object(lc, '_exec', exec_ or self.fake_exec):
            return lc.tick(dry_run=dry_run, environ=self.env(free_gib, now, **extra), isolated=False)

    def samples(self):
        path = os.path.join(self.state_dir, 'samples.jsonl')
        return [json.loads(line) for line in Path(path).read_text().splitlines()] if os.path.exists(path) else []

    def state(self):
        return json.loads(Path(self.state_dir, 'state.json').read_text())


class TierTests(Base):
    def test_boundaries(self):
        cases = [(200 * GIB, 'ok'), (200 * GIB - 1, 'watch'), (160 * GIB, 'watch'), (160 * GIB - 1, 'maintenance'),
                 (140 * GIB, 'maintenance'), (140 * GIB - 1, 'priority'), (0, 'priority')]
        for free, tier in cases:
            self.assertEqual(lc.tier_of(free), tier, free)

    def test_no_action_at_or_above_160(self):
        for gib in (500, 200, 199.9, 160):
            code, rep = self.tick(gib)
            self.assertEqual((code, rep['action']), (0, 'none'), gib)
        self.assertEqual(self.calls, [])
        self.assertEqual(len(self.samples()), 4)

    def test_sample_content(self):
        self.tick(170)
        self.assertEqual(self.samples(), [{'ts': int(T0), 'free_bytes': 170 * GIB, 'tier': 'watch'}])


class NonInterferenceTests(Base):
    """Founder directive 2026-12-14: maintenance never competes with active development; a busy host defers and later resumes by itself."""

    def test_a_busy_host_defers_without_recording_an_attempt_or_running_anything(self):
        for label, extra in (('load', {'LOAD': 40}), ('memory pressure', {'PRESSURE': 2}), ('critical pressure', {'PRESSURE': 4})):
            with self.subTest(label):
                code, rec = self.tick(130, **extra)
                self.assertEqual((code, rec['action']), (0, 'deferred-busy'))
                self.assertIn(rec['reason'].split()[0], ('load', 'memory'))
                self.assertEqual(self.calls, [])
                self.assertFalse(os.path.exists(os.path.join(self.state_dir, 'state.json')))

    def test_the_next_idle_tick_resumes_without_any_cooldown(self):
        self.assertEqual(self.tick(130, now=T0, LOAD=40)[1]['action'], 'deferred-busy')
        code, rec = self.tick(130, now=T0 + lc.INTERVAL_S, LOAD=0.5)
        self.assertEqual((code, rec['action']), (0, 'ran'))
        self.assertEqual(len(self.calls), 1)

    def test_a_load_at_or_below_the_threshold_is_not_busy(self):
        self.assertEqual(self.tick(130, LOAD=lc.MAX_LOAD_PER_CORE)[1]['action'], 'ran')

    def test_near_the_floor_a_busy_host_no_longer_defers(self):
        code, rec = self.tick(110, LOAD=40, PRESSURE=4)
        self.assertEqual((code, rec['action']), (0, 'ran'))
        self.assertEqual(self.tick(lc.EMERGENCY_AT / GIB - 1, now=T0 + 99999, LOAD=40)[1]['action'], 'ran')
        self.assertEqual(self.tick(lc.EMERGENCY_AT / GIB, now=T0 + 199999, LOAD=40)[1]['action'], 'deferred-busy')

    def test_dry_run_reports_the_deferral_and_still_writes_nothing(self):
        code, rec = self.tick(130, dry_run=True, LOAD=40)
        self.assertEqual(rec['action'], 'deferred-busy')
        self.assertFalse(os.path.exists(self.state_dir))

    def test_a_cooldown_still_wins_over_the_busy_check(self):
        self.tick(130, now=T0)
        self.assertEqual(self.tick(130, now=T0 + 60, LOAD=40)[1]['action'], 'cooldown')

    def test_the_real_host_reading_uses_loadavg_and_one_sysctl_and_nothing_else(self):
        seen = []

        def fake(argv, timeout):
            seen.append(argv)
            return 0, '1\n'
        with unittest.mock.patch.object(lc, '_exec', fake), unittest.mock.patch('os.getloadavg', return_value=(40.0, 30.0, 20.0)), \
                unittest.mock.patch('os.cpu_count', return_value=16):
            self.assertIn('load 2.50', lc.host_busy({}))
        with unittest.mock.patch.object(lc, '_exec', fake), unittest.mock.patch('os.getloadavg', return_value=(4.0, 4.0, 4.0)), \
                unittest.mock.patch('os.cpu_count', return_value=16):
            self.assertIsNone(lc.host_busy({}))
        self.assertEqual(seen, [[lc.SYSCTL, '-n', 'kern.memorystatus_vm_pressure_level']] * 2)
        with unittest.mock.patch.object(lc, '_exec', lambda a, t: (0, '4\n')), unittest.mock.patch('os.getloadavg', return_value=(1.0, 1.0, 1.0)), \
                unittest.mock.patch('os.cpu_count', return_value=16):
            self.assertIn('memory pressure level 4', lc.host_busy({}))
        with unittest.mock.patch.object(lc, '_exec', lambda a, t: (1, '')), unittest.mock.patch('os.getloadavg', return_value=(1.0, 1.0, 1.0)), \
                unittest.mock.patch('os.cpu_count', return_value=16):
            self.assertIsNone(lc.host_busy({}))   # an unreadable sysctl is no evidence of work

    def test_the_launchd_agent_stays_background_nice_and_session_free(self):
        text = lc.plist('/canonical/scripts/disk-lifecycle.py')
        for needle in ('<key>ProcessType</key><string>Background</string>', '<key>Nice</key><integer>10</integer>', '<key>LowPriorityIO</key><true/>',
                       '<string>-I</string>', '<string>tick</string>'):
            self.assertIn(needle, text)
        self.assertNotIn('claude', text.lower())


class ActionTests(Base):
    def test_runs_exactly_the_pinned_command(self):
        code, rep = self.tick(150)
        self.assertEqual((code, rep['action']), (0, 'ran'))
        canonical = ROOT
        self.assertEqual(self.calls, [[str(canonical / 'scripts/heavy-run'), '--label', 'ncc-lifecycle-incremental', '--class', 'maintenance',
                                       '--bytes', '1', '--max-wait-s', '900', '--cargo-target-dir', self.home + '/.cargo/shared-target',
                                       '--ticket', 'SPE-217', '--', '/usr/bin/python3', '-I',
                                       str(canonical / 'scripts/maintenance/reclaim-shared-incremental.py')]])

    def test_only_df_and_pinned_command_are_ever_executed(self):
        seen = []

        def popen(argv, **kwargs):
            seen.append(argv)
            raise RuntimeError('stop')
        env = {'CAE_LIFECYCLE_TEST_ROOT': self.home, 'CAE_LIFECYCLE_TEST_NOW': str(T0)}
        with unittest.mock.patch.object(lc.subprocess, 'Popen', popen):
            self.assertEqual(lc.tick(environ=env, isolated=False)[0], 4)   # df itself is the only call, and its failure is reported
        self.assertEqual(seen, [['/bin/df', '-k', '/System/Volumes/Data']])

    def test_outcome_recorded_with_before_after(self):
        self.tick(150)
        attempt = self.state()['attempts'][-1]
        self.assertEqual((attempt['result'], attempt['reclaimed_kb'], attempt['tier'], attempt['free_before']),
                         ('DONE', 50 * KB_PER_GIB, 'maintenance', 150 * GIB))
        self.assertEqual(attempt['free_after'], 150 * GIB)   # the fake df does not move

    def test_cooldowns(self):
        self.tick(150)
        for delta, expect in ((3600, 'cooldown'), (12 * 3600 - 1, 'cooldown'), (12 * 3600, 'ran')):
            self.assertEqual(self.tick(150, T0 + delta)[1]['action'], expect, delta)

    def test_priority_cooldown_is_shorter(self):
        self.tick(130)
        self.assertEqual(self.tick(130, T0 + 3 * 3600 - 1)[1]['action'], 'cooldown')
        self.assertEqual(self.tick(130, T0 + 3 * 3600)[1]['action'], 'ran')
        self.assertEqual(self.tick(150, T0 + 3 * 3600 + 3600)[1]['action'], 'cooldown')   # 12 h applies again at the maintenance tier

    def test_refused_retries_after_one_hour(self):
        self.outcome = {'result': 'REFUSED', 'reason': 'cargo build in progress'}
        self.tick(150)
        self.assertEqual(self.tick(150, T0 + 3599)[1]['action'], 'cooldown')
        self.assertEqual(self.tick(150, T0 + 3600)[1]['action'], 'ran')

    def test_failure_uses_the_normal_cooldown(self):
        self.outcome = {'result': 'FAILED', 'reason': 'x'}
        self.tick(150)
        self.assertEqual(self.tick(150, T0 + 3600)[1]['action'], 'cooldown')

    def test_backoff_after_two_small_reclaims(self):
        self.outcome = {'result': 'DONE', 'reclaimed_kb_by_df': KB_PER_GIB}   # 1 GiB < 2 GiB
        self.tick(130)
        self.tick(130, T0 + 4 * 3600)
        self.assertEqual(self.tick(130, T0 + 8 * 3600 - 1)[1]['reason'], 'backoff')
        self.assertEqual(self.tick(130, T0 + 4 * 3600 + 24 * 3600 - 1)[1]['action'], 'cooldown')
        self.assertEqual(self.tick(130, T0 + 4 * 3600 + 24 * 3600)[1]['action'], 'ran')

    def test_backoff_lapses_when_free_space_falls_fast(self):
        self.outcome = {'result': 'DONE', 'reclaimed_kb_by_df': KB_PER_GIB}
        self.tick(130)
        self.tick(130, T0 + 4 * 3600)
        self.tick(150, T0 + 8 * 3600)                                  # still backing off; this sample is the reference
        code, rep = self.tick(130, T0 + 9 * 3600)                      # 20 GiB lower than the previous sample: builds refill the cache
        self.assertEqual((code, rep['action']), (0, 'ran'))

    def test_a_small_fall_does_not_lift_the_backoff(self):
        self.outcome = {'result': 'DONE', 'reclaimed_kb_by_df': KB_PER_GIB}
        self.tick(130)
        self.tick(130, T0 + 4 * 3600)
        self.tick(150, T0 + 8 * 3600)
        rep = self.tick(138, T0 + 9 * 3600)[1]                         # 12 GiB lower: under the 15 GiB threshold
        self.assertEqual((rep['action'], rep['reason']), ('cooldown', 'backoff'))

    def test_regrowth_never_lifts_the_normal_cooldown(self):
        self.tick(150)
        self.tick(170, T0 + 3600)                                      # watch tier, only sampled
        rep = self.tick(130, T0 + 2 * 3600)[1]                         # a 40 GiB fall, but the last attempt was 2 h ago (priority cooldown 3 h)
        self.assertEqual((rep['action'], rep['reason']), ('cooldown', 'cooldown'))

    def test_odd_sample_lines_never_break_the_tick(self):
        os.makedirs(self.state_dir)
        Path(self.state_dir, 'samples.jsonl').write_text('123\n[1]\nnull\n"x"\n{"free_bytes": true, "ts": 5}\n{"free_bytes": -1, "ts": 5}\n\xff\n')
        code, rep = self.tick(130)
        self.assertEqual((code, rep['action']), (0, 'ran'))

    def test_huge_integers_in_samples_or_state_do_not_raise(self):
        huge = '9' * 400
        os.makedirs(self.state_dir)
        Path(self.state_dir, 'samples.jsonl').write_text('{"ts": 5, "free_bytes": %s}\n{"ts": %s, "free_bytes": 5}\n' % (huge, huge))
        code, rep = self.tick(130)
        self.assertEqual((code, rep['action']), (0, 'ran'))
        Path(self.state_dir, 'state.json').write_text('{"attempts": [{"ts": %s, "result": "DONE"}]}' % huge)
        code, rep = self.tick(130, T0 + 10 * 3600)
        self.assertEqual((code, rep['action']), (3, 'state-corrupt'))      # fail closed, not a crash

    def test_an_old_reference_sample_does_not_count_as_regrowth(self):
        self.outcome = {'result': 'DONE', 'reclaimed_kb_by_df': KB_PER_GIB}
        self.tick(130)
        self.tick(130, T0 + 4 * 3600)
        self.tick(150, T0 + 8 * 3600)
        rep = self.tick(130, T0 + 8 * 3600 + 4 * 3600)[1]             # 20 GiB lower, but the reference sample is 4 h old (window 3 h)
        self.assertEqual((rep['action'], rep['reason']), ('cooldown', 'backoff'))

    def test_no_backoff_when_one_reclaim_was_large(self):
        self.outcome = {'result': 'DONE', 'reclaimed_kb_by_df': 40 * KB_PER_GIB}
        self.tick(130)
        self.outcome = {'result': 'DONE', 'reclaimed_kb_by_df': KB_PER_GIB}
        self.tick(130, T0 + 4 * 3600)
        self.assertEqual(self.tick(130, T0 + 8 * 3600)[1]['action'], 'ran')

    def test_timeout_is_recorded_not_fatal(self):
        code, rep = self.tick(150, exec_=lambda argv, timeout: (None, ''))
        self.assertEqual((code, rep['outcome']['result']), (0, 'TIMEOUT'))

    def test_negative_df_delta_is_clamped_and_state_stays_readable(self):
        self.outcome = {'result': 'DONE', 'reclaimed_kb_by_df': -440}
        code, rep = self.tick(130)
        self.assertEqual((code, rep['outcome']['reclaimed_kb']), (0, 0))
        self.assertEqual(self.state()['attempts'][-1]['reclaimed_kb'], 0)
        code, rep = self.tick(130, T0 + 3 * 3600 + 1)
        self.assertEqual(code, 0)

    def test_legacy_negative_reclaimed_kb_in_state_is_tolerated(self):
        os.makedirs(self.state_dir)
        Path(self.state_dir, 'state.json').write_text(json.dumps({'attempts': [{'result': 'DONE', 'reclaimed_kb': -440, 'ts': int(T0) - 100}]}))
        code, rep = self.tick(130)
        self.assertEqual(code, 0)
        self.assertNotIn('corrupt', json.dumps(rep))

    def test_history_is_bounded(self):
        for i in range(lc.HISTORY_KEEP + 3):
            self.tick(130, T0 + i * 3 * 3600)
        self.assertEqual(len(self.state()['attempts']), lc.HISTORY_KEEP)


class SafetyTests(Base):
    def test_corrupt_state_fails_closed(self):
        os.makedirs(self.state_dir)
        for text in ('{not json', '[]', '{"attempts": [1]}', '{"attempts": [{"ts": "x", "result": "DONE"}]}'):
            Path(self.state_dir, 'state.json').write_text(text)
            code, rep = self.tick(130)
            self.assertEqual((code, rep['action']), (3, 'state-corrupt'), text)
        self.assertEqual(self.calls, [])
        self.assertEqual(Path(self.state_dir, 'state.json').read_text(), text)   # left for inspection, not overwritten

    def test_concurrent_tick_exits_immediately(self):
        import fcntl
        os.makedirs(self.state_dir)
        fd = os.open(os.path.join(self.state_dir, 'lock'), os.O_RDWR | os.O_CREAT)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            code, rep = self.tick(130)
        finally:
            os.close(fd)
        self.assertEqual((code, rep['action']), (0, 'busy'))
        self.assertEqual((self.calls, self.samples()), ([], []))

    def test_dry_run_runs_and_writes_nothing(self):
        code, rep = self.tick(130, dry_run=True)
        self.assertEqual((code, rep['action']), (0, 'would-run'))
        self.assertIn('--class', rep['command'])
        self.assertEqual(self.calls, [])
        self.assertFalse(os.path.exists(self.state_dir))

    def test_dry_run_respects_cooldown(self):
        self.tick(130)
        self.assertEqual(self.tick(130, T0 + 60, dry_run=True)[1]['action'], 'cooldown')

    def test_test_hooks_ignored_when_isolated(self):
        with unittest.mock.patch.object(lc.pwd, 'getpwuid', return_value=type('P', (), {'pw_dir': '/nonexistent-home'})()):
            home, _, hooks = lc.environment(self.env(150), isolated=True)
        self.assertEqual((home, hooks), ('/nonexistent-home', {}))

    def test_state_write_is_atomic_replace(self):
        self.tick(150)
        leftovers = [n for n in os.listdir(self.state_dir) if n.startswith('.state-')]
        self.assertEqual(leftovers, [])


class SampleTests(Base):
    def test_rotation_keeps_one_backup(self):
        os.makedirs(self.state_dir)
        path = Path(self.state_dir, 'samples.jsonl')
        path.write_text('x' * (lc.SAMPLE_MAX_BYTES + 1))
        self.tick(300)
        self.assertEqual(Path(self.state_dir, 'samples.jsonl.1').stat().st_size, lc.SAMPLE_MAX_BYTES + 1)
        self.assertEqual(len(self.samples()), 1)
        path.write_text('y' * (lc.SAMPLE_MAX_BYTES + 1))
        self.tick(300)
        self.assertEqual(Path(self.state_dir, 'samples.jsonl.1').read_text()[:1], 'y')
        self.assertEqual(sorted(n for n in os.listdir(self.state_dir) if n.startswith('samples')), ['samples.jsonl', 'samples.jsonl.1'])


class ReviewFixTests(Base):
    def put_state(self, attempts):
        os.makedirs(self.state_dir, exist_ok=True)
        Path(self.state_dir, 'state.json').write_text(json.dumps({'attempts': attempts}))

    def test_attempt_is_recorded_before_the_command_runs(self):
        seen = []

        def exec_(argv, timeout):
            seen.append(self.state()['attempts'][-1]['result'])
            return 0, json.dumps(self.outcome)
        self.tick(150, exec_=exec_)
        self.assertEqual(seen, ['PENDING'])
        self.assertEqual(self.state()['attempts'][-1]['result'], 'DONE')

    def test_write_failure_after_done_leaves_pending_that_counts_for_cooldown(self):
        real = lc.write_state
        calls = []

        def flaky(state_dir, data):
            calls.append(1)
            if len(calls) > 1:
                raise OSError(28, 'No space left on device')
            return real(state_dir, data)
        with unittest.mock.patch.object(lc, 'write_state', flaky):
            code, rep = self.tick(150)
        self.assertEqual((code, len(calls)), (5, 3))   # the pending write, then the finalize and its one retry
        self.assertEqual(self.state()['attempts'][-1]['result'], 'PENDING')
        self.calls.clear()
        self.assertEqual(self.tick(150, T0 + 900)[1]['action'], 'cooldown')
        self.assertEqual(self.tick(150, T0 + 12 * 3600)[1]['action'], 'ran')   # normal cooldown, not the 1 h REFUSED retry
        self.assertEqual(len(self.calls), 1)

    def test_finalize_retry_succeeds(self):
        real = lc.write_state
        calls = []

        def flaky(state_dir, data):
            calls.append(1)
            if len(calls) == 2:
                raise OSError(28, 'x')
            return real(state_dir, data)
        with unittest.mock.patch.object(lc, 'write_state', flaky):
            self.assertEqual(self.tick(150)[0], 0)
        self.assertEqual(self.state()['attempts'][-1]['result'], 'DONE')

    def test_pending_write_failure_runs_nothing(self):
        with unittest.mock.patch.object(lc, 'write_state', side_effect=OSError(28, 'x')):
            code, rep = self.tick(150)
        self.assertEqual((code, rep['action'], self.calls), (5, 'state-write-failed', []))

    def test_leftover_pending_after_kill_blocks_a_rerun(self):
        self.put_state([{'ts': int(T0), 'result': 'PENDING', 'tier': 'maintenance', 'reclaimed_kb': 0}])
        self.assertEqual(self.tick(150, T0 + 3600)[1]['action'], 'cooldown')
        self.assertEqual(self.calls, [])

    def test_validator_rejects_bad_values_fail_closed(self):
        good = {'ts': int(T0) - 100, 'result': 'DONE', 'reclaimed_kb': 1}
        bad = [dict(good, ts=float('nan')), dict(good, ts=float('inf')), dict(good, ts=1e18), dict(good, ts=int(T0) + 10000),
               dict(good, ts=0), dict(good, ts=-5), dict(good, reclaimed_kb='lots'), dict(good, reclaimed_kb=float('nan')),
               dict(good, reclaimed_kb=True), dict(good, reclaimed_kb=None)]
        for attempt in bad:
            self.put_state([attempt])
            Path(self.state_dir, 'state.json').write_text(json.dumps({'attempts': [attempt]}, allow_nan=True))
            code, rep = self.tick(130)
            self.assertEqual((code, rep['action']), (3, 'state-corrupt'), attempt)
        self.assertEqual(self.calls, [])

    def test_validator_accepts_a_good_record(self):
        self.put_state([{'ts': int(T0) - 100, 'result': 'DONE', 'reclaimed_kb': 5.5}])
        self.assertEqual(self.tick(130)[1]['action'], 'cooldown')

    def test_exit_77_is_refused_and_status_surfaces_it(self):
        code, rep = self.tick(150, exec_=lambda argv, timeout: (77, 'heavy-run: refused: not on the allowlist\n'))
        self.assertEqual(rep['outcome']['result'], 'REFUSED')
        self.assertIn('allowlist expired/refused', lc.status(environ=self.env(150, T0 + 60), isolated=False)['attention'])
        self.assertEqual(self.tick(150, T0 + 3600)[1]['action'], 'ran')   # retried after the 1 h refused interval

    def test_exit_75_is_failed_with_the_normal_cooldown(self):
        code, rep = self.tick(150, exec_=lambda argv, timeout: (75, ''))
        self.assertEqual((rep['outcome']['result'], rep['outcome']['reason']), ('FAILED', 'not-admitted'))
        self.assertNotIn('attention', lc.status(environ=self.env(150, T0 + 60), isolated=False))
        self.assertEqual(self.tick(150, T0 + 3600)[1]['action'], 'cooldown')

    def test_worktree_warning_in_tick_state_and_status(self):
        canon = Path(self.home, 'wt')
        (canon / 'scripts').mkdir(parents=True)
        (canon / '.git').write_text('gitdir: /elsewhere')
        fake_file = str(canon / 'scripts/disk-lifecycle.py')
        with unittest.mock.patch.object(lc, '__file__', fake_file):
            code, rep = self.tick(300)
            self.assertIn('linked-worktree', rep['warning'])
            self.assertIn('linked-worktree', self.state()['warning'])
            self.assertIn('linked-worktree', lc.status(environ=self.env(300), isolated=False)['warning'])


class PlistAndStatusTests(Base):
    def test_plist_content(self):
        text = lc.plist('/canon/scripts/disk-lifecycle.py')
        for needle in ('<string>/usr/bin/python3</string><string>-I</string><string>/canon/scripts/disk-lifecycle.py</string><string>tick</string>',
                       '<key>StartInterval</key><integer>900</integer>', '<key>Nice</key><integer>10</integer>', '<key>LowPriorityIO</key><true/>',
                       'com.coding-agent-environment.disk-lifecycle'):
            self.assertIn(needle, text)

    def test_plist_command_prints_and_installs_nothing(self):
        done = subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/disk-lifecycle.py'), 'plist', '--script', '/canon/x.py'],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0)
        self.assertIn('/canon/x.py', done.stdout)

    def test_status(self):
        self.tick(130)
        rec = lc.status(environ=self.env(130, T0 + 60), isolated=False)
        self.assertEqual((rec['tier'], rec['state'], rec['samples'], rec['last_attempt']['result']), ('priority', 'ok', 1, 'DONE'))
        self.assertEqual(rec['next_eligible_ts'], int(T0) + 3 * 3600)


class EndToEndTests(Base):
    def test_fake_heavy_run_process(self):
        fake = Path(self.home) / 'fake-heavy-run'
        fake.write_text('#!/bin/sh\necho \'%s\'\n' % json.dumps({'result': 'DONE', 'reclaimed_kb_by_df': 3 * KB_PER_GIB}))
        fake.chmod(0o755)
        env = dict(self.env(150), CAE_LIFECYCLE_TEST_HEAVY_RUN=str(fake))
        code, rep = lc.tick(environ=env, isolated=False)
        self.assertEqual((code, rep['outcome']['result'], rep['outcome']['reclaimed_kb']), (0, 'DONE', 3 * KB_PER_GIB))


class AllowlistContract(unittest.TestCase):
    """SPE-548 CE02-T08: the command the recurring job sends must stay on the real maintenance allowlist, or it is refused at claim time."""
    MIN_DAYS = 14

    @classmethod
    def setUpClass(cls):
        spec = spec_from_file_location('disk_admission_for_lifecycle', ROOT / 'scripts/disk-admission.py')
        cls.da = module_from_spec(spec)
        spec.loader.exec_module(cls.da)
        argv = lc.action_argv(ROOT, os.path.expanduser('~'), {})
        cls.argv, cls.inner = argv, argv[argv.index('--') + 1:]

    def test_the_inner_command_is_the_pinned_incremental_reclaim(self):
        ident, _spec, reason = self.da.maintenance_match(self.inner)
        self.assertEqual((ident, reason), ('reclaim-shared-incremental', None))

    def test_the_allowlist_entry_does_not_expire_within_the_warning_window(self):
        from datetime import datetime, timedelta, timezone
        spec = self.da.MAINTENANCE_ALLOWLIST['reclaim-shared-incremental']
        ends = self.da._parse_time(spec['not_after'])
        self.assertGreater(ends, datetime.now(timezone.utc) + timedelta(days=self.MIN_DAYS),
                           'the lifecycle job allowlist entry ends %s: renew it before the job starts being refused' % spec['not_after'])

    def test_class_and_byte_request_agree_with_the_allowlist(self):
        flags = dict(zip(self.argv[1:], self.argv[2:]))
        self.assertEqual(flags['--class'], self.da.MAINTENANCE_CLASS)
        self.assertGreaterEqual(int(flags['--bytes']), 1)
        self.assertEqual(self.da.MAINTENANCE_ALLOWLIST['reclaim-shared-incremental']['target'], '.cargo/shared-target')
        self.assertIn(os.path.join(os.path.expanduser('~'), '.cargo/shared-target'), self.argv)

    def test_a_changed_inner_command_is_refused(self):
        ident, _spec, reason = self.da.maintenance_match(self.inner + ['--extra'])
        self.assertIsNone(ident)
        self.assertIn('not on the maintenance allowlist', reason)


if __name__ == '__main__':
    unittest.main()
