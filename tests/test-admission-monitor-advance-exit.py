#!/usr/bin/env python3
"""SPE-547 CE01-T02 (source only): what the monitor does when its one automatic advance exits 2 and the queue stays frozen.

Pure: the existing MonitorBase fixture (fake clock, stubbed advance and notifier, subprocess blocked so no real child can start). No dispatch, hook,
install or daemon is touched, nothing is signalled, and nothing outside the fixture's own temporary directory is written or deleted.

Part 1 pins what the existing contract already guarantees (exit code recorded, bounded advances, one alert per cooldown carrying the exit code).
Part 2 is the acceptance bullet the current code does not meet: the result does not mark an exit-2 advance as FAILED (`advance: ran` is the same word
for exit 0 and exit 2, and the notifier phrase stays `advance-tried`). It is an expectedFailure so it turns into an unexpected success, and
therefore red, the moment the product is fixed and this file must be updated.
"""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = spec_from_file_location('monitor_cases', ROOT / 'tests' / 'test-admission-monitor.py')
T = module_from_spec(spec)
sys.modules['monitor_cases'] = T
spec.loader.exec_module(T)
mon, da = T.mon, T.da


class FailingAdvance(T.MonitorBase):
    def setUp(self):
        super().setUp()
        self.enqueue('HORO-3001')
        self.enqueue('HORO-3002')

    def env(self):
        e = super().env()
        e.advance = lambda: self.advances.append(self.clock.now) or {'exit': 2, 'out': ''}   # what `queue advance --json` does today: argparse refuses --json
        return e

    def run_ticks(self, n=40, seconds=70):
        seen = []
        for _ in range(n):
            seen += self.tick(act=True, seconds=seconds)['actions']
        return seen


class ExistingContract(FailingAdvance):
    def test_every_advance_result_carries_the_exit_code(self):
        ran = [a for a in self.run_ticks() if a.get('advance') == 'ran']
        self.assertGreaterEqual(len(ran), 2)
        self.assertTrue(all(a['exit'] == 2 for a in ran), ran)

    def test_failing_advances_stay_bounded_in_the_rolling_window(self):
        self.run_ticks()
        recent = [a for a in self.advances if a > self.clock.now - T.timedelta(seconds=mon.ADVANCE_WINDOW_S)]
        self.assertLessEqual(len(recent), mon.ADVANCE_MEMORY_MAX_PER_WINDOW)      # the fixture's cause is a memory-latch recovery, which has the faster bound (30 per window)
        self.assertGreater(len(recent), mon.ADVANCE_MAX_PER_WINDOW)              # so an advance that never succeeds still runs up to 30 times in 30 minutes

    def test_a_frozen_queue_with_a_failing_advance_raises_at_most_one_alert_per_cooldown_and_it_carries_the_exit_code(self):
        self.run_ticks(n=60)
        self.assertGreaterEqual(len(self.alerts), 1, 'a frozen queue whose only recovery exits 2 must reach a notification')
        self.assertLessEqual(len(self.alerts), 1 + (60 * 70) // mon.ALERT_COOLDOWN_S)
        alert = self.alerts[0]
        self.assertIn({'advance': 'ran', 'exit': 2}, alert['recovery'])
        self.assertEqual(alert['blocked_for_s'] >= mon.STALL_S, True)

    def test_the_alert_is_not_repeated_on_unchanged_state_inside_the_cooldown(self):
        self.run_ticks(n=60)
        first = len(self.alerts)
        self.run_ticks(n=20)
        self.assertEqual(len(self.alerts), first)


class AcceptanceGap(FailingAdvance):
    @unittest.expectedFailure
    def test_the_result_marks_an_exit_2_advance_as_failed(self):
        """CE01-T02 bullet 1. Today `advance: ran, exit: 2`; the word `ran` is identical for success, so a reader of status cannot tell failure from success without knowing the code."""
        actions = [a for a in self.run_ticks() if 'advance' in a and a.get('exit') == 2]
        self.assertTrue(actions)
        self.assertTrue(all(a['advance'] == 'failed' or a.get('failed') is True for a in actions), actions[:2])

    @unittest.expectedFailure
    def test_the_notifier_phrase_says_failed_not_tried(self):
        """The enum phrase handed to session-notify is `advance-tried` for an exit-2 advance too."""
        self.assertEqual(mon.recovery_phrase([{'advance': 'ran', 'exit': 2}], False), 'advance-failed')

    def test_an_exit_0_advance_and_an_exit_2_advance_are_the_same_phrase_today(self):
        self.assertEqual(mon.recovery_phrase([{'advance': 'ran', 'exit': 0}], False), mon.recovery_phrase([{'advance': 'ran', 'exit': 2}], False))


class SourceFacts(unittest.TestCase):
    def test_the_monitor_passes_an_argument_that_queue_advance_does_not_accept(self):
        """Reads source only: the monitor's argv includes --json; the advance parser defines no such option (a real run would exit 2 from argparse)."""
        monitor_src = (ROOT / 'scripts' / 'admission-monitor.py').read_text()
        self.assertIn("'queue', 'advance', '--json'", monitor_src)
        admission_src = (ROOT / 'scripts' / 'disk-admission.py').read_text()
        start = admission_src.index("add_parser('advance'") if "add_parser('advance'" in admission_src else admission_src.index('"advance"')
        block = admission_src[start:admission_src.index('qst = ', start)]      # the advance parser only
        self.assertNotIn('--json', block, 'if this fails, queue advance now accepts --json: re-check CE01-T01/T02 and update this file')


if __name__ == '__main__':
    unittest.main()
