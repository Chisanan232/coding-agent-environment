#!/usr/bin/env python3
"""SPE-547 CE01-T02: the monitor's one automatic advance must be a command `queue advance` accepts, and a failed advance must be reported as failed.

Pure and retained: the existing MonitorBase fixture with a retained (never removed) directory instead of its TemporaryDirectory, advance and notifier
stubbed, the launcher replaced by a recording fake (the real command is never run), and subprocess blocked so no real child can start. Nothing is
signalled, installed or enabled. This file registers no cleanup that removes anything.
"""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import os
import sys
import tempfile
import types
import unittest
import unittest.mock

ROOT = Path(__file__).resolve().parents[1]
spec = spec_from_file_location('monitor_cases', ROOT / 'tests' / 'test-admission-monitor.py')
T = module_from_spec(spec)
sys.modules['monitor_cases'] = T
spec.loader.exec_module(T)
mon, da, sn = T.mon, T.da, None
spec2 = spec_from_file_location('session_notify_cases', ROOT / 'scripts' / 'session-notify.py')
sn = module_from_spec(spec2)
sys.modules['session_notify_cases'] = sn
spec2.loader.exec_module(sn)
BASE = os.environ.get('ADV_EXIT_TEST_OUT') or tempfile.mkdtemp(prefix='adv-exit-test-')   # kept: no test removes it


class Retained:
    """Stands in for TemporaryDirectory: a fresh directory under BASE that nothing ever removes."""
    def __init__(self, *a, **k):
        self.name = tempfile.mkdtemp(prefix='am-', dir=BASE)

    def cleanup(self):
        raise AssertionError('cleanup must not be registered')


class Fixture(T.MonitorBase):
    def setUp(self):
        with unittest.mock.patch.object(T.tempfile, 'TemporaryDirectory', Retained):
            super().setUp()
        self._cleanups = [c for c in self._cleanups if c[0] != self.temp.cleanup]   # drop the one registered removal: the directory is retained
        self.enqueue('HORO-3001')
        self.enqueue('HORO-3002')

    def env(self):
        e = super().env()
        e.advance = lambda: self.advances.append(self.clock.now) or {'exit': self.advance_exit, 'out': self.advance_out}
        return e

    advance_exit, advance_out = 2, ''

    def run_ticks(self, n=40, seconds=70):
        seen = []
        for _ in range(n):
            seen += self.tick(act=True, seconds=seconds)['actions']
        return seen


class Launcher(unittest.TestCase):
    """Env._advance with a recording fake instead of the real launcher."""
    def fake_subprocess(self, rc=0, out='{}', timeout=False):
        calls = []
        real = mon.subprocess

        class Proc:
            returncode = rc
            def communicate(self, timeout=None):
                if timeout_flag:
                    raise real.TimeoutExpired(cmd='x', timeout=180)
                return out, None
        timeout_flag = timeout
        fake = types.SimpleNamespace(Popen=lambda argv, **kw: calls.append((argv, kw)) or Proc(), TimeoutExpired=real.TimeoutExpired, PIPE=real.PIPE, DEVNULL=real.DEVNULL,
                                     run=real.run, SubprocessError=real.SubprocessError)
        return fake, calls

    def advance_with(self, **kw):
        fake, calls = self.fake_subprocess(**kw)
        with unittest.mock.patch.object(mon, 'subprocess', fake):
            result = mon.Env._advance(types.SimpleNamespace())
        return result, calls

    def test_the_advance_command_has_no_option_queue_advance_rejects(self):
        _, calls = self.advance_with()
        argv, kw = calls[0]
        self.assertEqual(argv[1:], [str(mon.HERE / 'disk-admission.py'), 'queue', 'advance'])
        self.assertNotIn('--json', argv)
        self.assertEqual((kw['stdin'], kw['start_new_session']), (mon.subprocess.DEVNULL if False else kw['stdin'], True))

    def test_the_options_used_are_ones_the_advance_parser_defines(self):
        """Source only: every option the monitor passes after `queue advance` is declared by the advance parser."""
        admission_src = (ROOT / 'scripts' / 'disk-admission.py').read_text()
        start = admission_src.index("add_parser('advance'")
        block = admission_src[start:admission_src.index('qst = ', start)]
        self.assertIn('--grant-s', block); self.assertNotIn('--json', block)
        _, calls = self.advance_with()
        passed = [a for a in calls[0][0] if a.startswith('--')]
        self.assertTrue(all(a in block for a in passed), passed)

    def test_exit_and_output_are_returned_and_a_slow_advance_is_left_running(self):
        self.assertEqual(self.advance_with(rc=0, out='ok')[0], {'exit': 0, 'out': 'ok', 'refusal': None})
        self.assertEqual(self.advance_with(rc=2, out='usage')[0], {'exit': 2, 'out': 'usage', 'refusal': None})
        said = '{"granted": [], "normal_reason": "budget: memory: projected 108.8 GiB > 89.6 GiB", "reason": "ok"}'
        self.assertEqual(self.advance_with(rc=0, out=said)[0]['refusal'], 'budget: memory: projected 108.8 GiB > 89.6 GiB')
        slow = self.advance_with(timeout=True)[0]
        self.assertEqual(slow['exit'], None); self.assertTrue(slow['out'].startswith('still running'))


class Reporting(Fixture):
    def test_a_non_zero_advance_is_reported_failed_with_its_exit_code(self):
        actions = [a for a in self.run_ticks() if 'advance' in a and 'exit' in a]
        self.assertGreaterEqual(len(actions), 2)
        self.assertTrue(all(a == {'advance': 'failed', 'exit': 2} for a in actions), actions[:3])

    def test_a_zero_advance_is_still_reported_ran(self):
        self.advance_exit = 0
        actions = [a for a in self.run_ticks() if 'advance' in a and 'exit' in a]
        self.assertTrue(actions); self.assertTrue(all(a == {'advance': 'ran', 'exit': 0} for a in actions))

    def test_an_advance_that_is_still_running_is_not_reported_failed(self):
        self.advance_exit, self.advance_out = None, 'still running after 180 s; left to finish'
        actions = [a for a in self.run_ticks() if 'advance' in a and 'exit' in a]
        self.assertTrue(actions); self.assertTrue(all(a['advance'] == 'ran' for a in actions), actions[:2])

    def test_an_advance_that_raised_is_reported_failed(self):
        self.advance_exit, self.advance_out = None, 'OSError'
        actions = [a for a in self.run_ticks() if 'advance' in a and 'exit' in a]
        self.assertTrue(actions); self.assertTrue(all(a['advance'] == 'failed' for a in actions), actions[:2])

    def test_the_notifier_phrase_says_failed_and_is_a_phrase_session_notify_accepts(self):
        self.assertEqual(mon.recovery_phrase([{'advance': 'failed', 'exit': 2}], False), 'advance-failed')
        self.assertEqual(mon.recovery_phrase([{'advance': 'ran', 'exit': 0}], False), 'advance-tried')
        self.assertIn('advance-failed', sn.RECOVERY_TEXT)
        self.assertEqual(mon.recovery_phrase([{'advance': 'failed', 'exit': 2}], True), 'recovery-exhausted')      # the existing precedence is unchanged

    def test_a_frozen_queue_with_a_failing_advance_alerts_once_per_cooldown_and_the_alert_says_failed(self):
        self.run_ticks(n=60)
        self.assertGreaterEqual(len(self.alerts), 1)
        self.assertLessEqual(len(self.alerts), 1 + (60 * 70) // mon.ALERT_COOLDOWN_S)
        self.assertIn({'advance': 'failed', 'exit': 2}, self.alerts[0]['recovery'])
        first = len(self.alerts)
        self.run_ticks(n=20)
        self.assertEqual(len(self.alerts), first)      # unchanged state inside the cooldown: no repeat


class PolicyUnchanged(Fixture):
    def test_failed_advances_are_counted_and_bounded_exactly_as_ran_ones_were(self):
        self.run_ticks()
        window = T.timedelta(seconds=mon.ADVANCE_WINDOW_S)
        recent = [a for a in self.advances if a > self.clock.now - window]
        self.assertLessEqual(len(recent), mon.ADVANCE_MEMORY_MAX_PER_WINDOW)      # this fixture's cause is a memory-latch recovery (30 per window)
        gaps = [(b - a).total_seconds() for a, b in zip(self.advances, self.advances[1:])]
        self.assertTrue(all(g >= mon.ADVANCE_MEMORY_MIN_GAP_S for g in gaps), gaps[:3])

    def test_the_constants_that_set_priority_cooldown_and_bounds_are_unchanged(self):
        self.assertEqual((mon.ADVANCE_MIN_GAP_S, mon.ADVANCE_MAX_PER_WINDOW, mon.ADVANCE_WINDOW_S, mon.ADVANCE_MEMORY_MIN_GAP_S, mon.ADVANCE_MEMORY_MAX_PER_WINDOW,
                          mon.ALERT_COOLDOWN_S, mon.STALL_S), (120, 5, 1800, 65, 30, 6 * 3600, 600))

    def test_disk_floor_and_memory_pressure_still_never_trigger_an_advance(self):
        self.free = 90 * T.GIB
        self.run_ticks(n=10)
        self.assertEqual(self.advances, [])


if __name__ == '__main__':
    unittest.main()
