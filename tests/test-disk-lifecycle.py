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

    def env(self, free_gib, now=T0):
        return {'CAE_LIFECYCLE_TEST_ROOT': self.home, 'CAE_LIFECYCLE_TEST_DF_KB': str(int(free_gib * KB_PER_GIB)),
                'CAE_LIFECYCLE_TEST_NOW': str(now)}

    def fake_exec(self, argv, timeout):
        self.calls.append(argv)
        return 0, 'heavy-run: granted\n' + json.dumps(self.outcome) + '\n'

    def tick(self, free_gib, now=T0, dry_run=False, exec_=None):
        with unittest.mock.patch.object(lc, '_exec', exec_ or self.fake_exec):
            return lc.tick(dry_run=dry_run, environ=self.env(free_gib, now), isolated=False)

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

    def test_no_backoff_when_one_reclaim_was_large(self):
        self.outcome = {'result': 'DONE', 'reclaimed_kb_by_df': 40 * KB_PER_GIB}
        self.tick(130)
        self.outcome = {'result': 'DONE', 'reclaimed_kb_by_df': KB_PER_GIB}
        self.tick(130, T0 + 4 * 3600)
        self.assertEqual(self.tick(130, T0 + 8 * 3600)[1]['action'], 'ran')

    def test_timeout_is_recorded_not_fatal(self):
        code, rep = self.tick(150, exec_=lambda argv, timeout: (None, ''))
        self.assertEqual((code, rep['outcome']['result']), (0, 'TIMEOUT'))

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


if __name__ == '__main__':
    unittest.main()
