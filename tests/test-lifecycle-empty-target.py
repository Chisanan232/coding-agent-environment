#!/usr/bin/env python3
"""scripts/lifecycle-empty-target.py (SPE-217): the pure guard against re-reclaiming a target that was just measured empty.

Everything here is in memory: no temp dirs, no files written, no subprocess, and the module under test imports nothing with side effects.
"""
import unittest
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = spec_from_file_location('lifecycle_empty_target', ROOT / 'scripts/lifecycle-empty-target.py')
et = module_from_spec(spec)
spec.loader.exec_module(et)
GIB = et.GIB
TARGET = '/Users/example/.cargo/shared-target/debug/incremental'
T0 = 1_798_063_906            # 2026-12-23T22:11:46Z, the finish time of the q002331 evidence below
FREE_AFTER_KB = 130_167_768   # the q002331 evidence: free_after_kb


def outcome(**over):
    """The reclaim script's evidence for q002331: DONE, du_before_kb 0, reclaimed -32 KB by df."""
    base = {'result': 'DONE', 'reason': 'deleted', 'du_before_kb': 0, 'free_before_kb': 130_167_800,
            'free_after_kb': FREE_AFTER_KB, 'reclaimed_kb_by_df': -32, 'finished': '2026-12-23T22:11:46Z'}
    base.update(over)
    return base


def evidence(**over):
    ev = et.evidence_from_outcome(outcome(), TARGET)
    ev.update(over)
    return ev


FREE_NOW = FREE_AFTER_KB * 1024


class ConfirmedEmpty(unittest.TestCase):
    def test_a_recent_empty_measurement_on_the_same_target_is_skipped(self):
        self.assertEqual(et.decide(evidence(), TARGET, FREE_NOW, T0 + 3600), (et.SKIP, 'confirmed-empty'))

    def test_the_real_q002331_evidence_is_confirmed_empty(self):
        ev = et.evidence_from_outcome(outcome(), TARGET)
        self.assertEqual(ev['finished_ts'], T0)
        self.assertEqual(et.decide(ev, TARGET, FREE_NOW - 32 * 1024, T0 + 3 * 3600), (et.SKIP, 'confirmed-empty'))

    def test_more_free_space_than_before_still_skips(self):
        self.assertEqual(et.decide(evidence(), TARGET, FREE_NOW + 10 * GIB, T0 + 60)[0], et.SKIP)

    def test_a_small_fall_below_the_drop_threshold_still_skips(self):
        self.assertEqual(et.decide(evidence(), TARGET, FREE_NOW - et.EMPTY_REGROWTH_FREE_DROP + 1, T0 + 60)[0], et.SKIP)


class LaterNewData(unittest.TestCase):
    def test_free_space_falling_by_the_threshold_means_regrowth(self):
        self.assertEqual(et.decide(evidence(), TARGET, FREE_NOW - et.EMPTY_REGROWTH_FREE_DROP - 1, T0 + 60), (et.RUN, 'regrowth'))

    def test_the_drop_boundary_and_its_neighbours(self):
        drop = et.EMPTY_REGROWTH_FREE_DROP
        cases = [(FREE_NOW - drop - 1, et.RUN), (FREE_NOW - drop, et.RUN),        # exactly the drop is regrowth, not a skip
                 (FREE_NOW - drop + 1, et.SKIP), (FREE_NOW - 1, et.SKIP), (FREE_NOW, et.SKIP), (FREE_NOW + 1, et.SKIP)]
        for free, expected in cases:
            self.assertEqual(et.decide(evidence(), TARGET, free, T0 + 60)[0], expected, free - FREE_NOW)

    def test_a_large_fall_means_regrowth(self):
        self.assertEqual(et.decide(evidence(), TARGET, FREE_NOW - 20 * GIB, T0 + 60), (et.RUN, 'regrowth'))

    def test_a_non_empty_last_measurement_is_never_skipped(self):
        self.assertEqual(et.decide(evidence(du_before_kb=1), TARGET, FREE_NOW, T0 + 60), (et.RUN, 'not-empty'))
        self.assertEqual(et.decide(evidence(du_before_kb=28_898_908), TARGET, FREE_NOW, T0 + 60), (et.RUN, 'not-empty'))


class RegrowthSignal(unittest.TestCase):
    """The lifecycle's own regrowth signal (a fall of 15 GiB since its previous sample) is a real wake: the guard must never skip it."""

    def test_the_121_gib_empty_done_then_140_to_120_sequence_runs_only_with_the_signal(self):
        ev = et.evidence_from_outcome(outcome(free_after_kb=121 * 1024 * 1024), TARGET)
        free_now = 120 * GIB                                   # net fall since the evidence is only 1 GiB, below the 2 GiB drop
        self.assertEqual(et.decide(ev, TARGET, free_now, T0 + 4 * 3600), (et.SKIP, 'confirmed-empty'))
        self.assertEqual(et.decide(ev, TARGET, free_now, T0 + 4 * 3600, regrowing=True), (et.RUN, 'regrowing'))

    def test_a_true_signal_runs_even_when_everything_else_says_skip(self):
        self.assertEqual(et.decide(evidence(), TARGET, FREE_NOW, T0 + 60), (et.SKIP, 'confirmed-empty'))
        self.assertEqual(et.decide(evidence(), TARGET, FREE_NOW, T0 + 60, regrowing=True), (et.RUN, 'regrowing'))
        self.assertEqual(et.decide(None, TARGET, FREE_NOW, T0 + 60, regrowing=True), (et.RUN, 'regrowing'))

    def test_only_a_true_signal_stands_the_guard_down(self):
        for off in (False, 0, None):
            self.assertEqual(et.decide(evidence(), TARGET, FREE_NOW, T0 + 60, regrowing=off), (et.SKIP, 'confirmed-empty'), off)
        for on in (True, 1, 'yes'):
            self.assertEqual(et.decide(evidence(), TARGET, FREE_NOW, T0 + 60, regrowing=on), (et.RUN, 'regrowing'), on)

    def test_an_unchanged_empty_target_still_skips_on_every_tick_without_the_signal(self):
        for step in range(8):
            self.assertEqual(et.decide(evidence(), TARGET, FREE_NOW, T0 + 4 * 3600 + step * 900, regrowing=False)[0], et.SKIP, step)


class StaleOrMissingMeasurements(unittest.TestCase):
    def test_no_evidence_runs(self):
        self.assertEqual(et.decide(None, TARGET, FREE_NOW, T0), (et.RUN, 'no-evidence'))

    def test_an_old_measurement_is_stale(self):
        self.assertEqual(et.decide(evidence(), TARGET, FREE_NOW, T0 + et.EMPTY_EVIDENCE_MAX_AGE_S + 1), (et.RUN, 'stale-measurement'))
        self.assertEqual(et.decide(evidence(), TARGET, FREE_NOW, T0 + et.EMPTY_EVIDENCE_MAX_AGE_S)[0], et.SKIP)

    def test_any_measurement_from_the_future_is_not_believed(self):
        # evidence finished at T0; `now` before it means the evidence is dated in the future, by however little
        for ahead in (1, 2, 60, 299, 300, 301, 3600):
            self.assertEqual(et.decide(evidence(), TARGET, FREE_NOW, T0 - ahead), (et.RUN, 'future-measurement'), ahead)
        self.assertEqual(et.decide(evidence(), TARGET, FREE_NOW, T0)[0], et.SKIP)       # age 0 is the earliest believable instant
        self.assertEqual(et.decide(evidence(), TARGET, FREE_NOW, T0 + 1)[0], et.SKIP)

    def test_a_missing_or_odd_du_is_not_an_empty_measurement(self):
        for bad in (None, True, 0.0, '0', -1):
            ev = evidence()
            ev['du_before_kb'] = bad
            self.assertEqual(et.decide(ev, TARGET, FREE_NOW, T0 + 60), (et.RUN, 'missing-measurement'), bad)
        ev = evidence()
        del ev['du_before_kb']
        self.assertEqual(et.decide(ev, TARGET, FREE_NOW, T0 + 60), (et.RUN, 'missing-measurement'))

    def test_unreadable_free_space_or_clock_runs(self):
        for free in (None, float('nan'), float('inf'), -1, True, '1'):
            self.assertEqual(et.decide(evidence(), TARGET, free, T0 + 60), (et.RUN, 'unmeasured'), free)
        self.assertEqual(et.decide(evidence(), TARGET, FREE_NOW, float('nan')), (et.RUN, 'unmeasured'))

    def test_malformed_evidence_runs(self):
        for bad in ('x', 5, [], evidence(free_after_kb=None), evidence(free_after_kb=-1), evidence(finished_ts=None),
                    evidence(finished_ts=float('nan')), evidence(finished_ts=0)):
            self.assertEqual(et.decide(bad, TARGET, FREE_NOW, T0 + 60)[0], et.RUN)

    def test_a_failed_or_refused_attempt_proves_nothing(self):
        for result in ('FAILED', 'REFUSED', 'INTERRUPTED', 'PENDING', None):
            self.assertEqual(et.decide(evidence(result=result), TARGET, FREE_NOW, T0 + 60), (et.RUN, 'not-done'), result)


class ChangedTarget(unittest.TestCase):
    def test_a_different_target_is_not_covered_by_the_old_measurement(self):
        self.assertEqual(et.decide(evidence(), TARGET + '-other', FREE_NOW, T0 + 60), (et.RUN, 'target-changed'))

    def test_an_empty_or_non_string_target_runs(self):
        self.assertEqual(et.decide(evidence(), '', FREE_NOW, T0 + 60)[0], et.RUN)
        self.assertEqual(et.decide(evidence(), None, FREE_NOW, T0 + 60)[0], et.RUN)
        self.assertEqual(et.decide(evidence(target_id=None), TARGET, FREE_NOW, T0 + 60), (et.RUN, 'target-changed'))


class EvidenceFromOutcome(unittest.TestCase):
    def test_keeps_only_the_closed_vocabulary(self):
        ev = et.evidence_from_outcome(outcome(path='/secret/path', open_elsewhere={'process_names': ['x']}), TARGET)
        self.assertEqual(set(ev), {'result', 'du_before_kb', 'free_after_kb', 'finished_ts', 'target_id'})

    def test_outcomes_that_cannot_support_a_decision_give_none(self):
        for bad in (None, 'x', {}, outcome(result='FAILED'), outcome(du_before_kb=None), outcome(du_before_kb=True), outcome(du_before_kb=-1),
                    outcome(free_after_kb=None), outcome(free_after_kb=1.5), outcome(finished='yesterday'), outcome(finished=None)):
            self.assertIsNone(et.evidence_from_outcome(bad, TARGET), bad)
        self.assertIsNone(et.evidence_from_outcome(outcome(), ''))
        self.assertIsNone(et.evidence_from_outcome(outcome(), None))


class NothingElseChanges(unittest.TestCase):
    def test_the_guard_carries_no_threshold_or_tier(self):
        public = {name for name in dir(et) if name.isupper()}
        self.assertEqual(public, {'GIB', 'EMPTY_EVIDENCE_MAX_AGE_S', 'EMPTY_REGROWTH_FREE_DROP', 'SKIP', 'RUN'})

    def test_only_one_case_can_skip(self):
        actions = {et.decide(ev, TARGET, free, now)[0]
                   for ev in (None, evidence(), evidence(du_before_kb=5), evidence(result='FAILED'), evidence(target_id='x'))
                   for free in (FREE_NOW, FREE_NOW - 50 * GIB, None)
                   for now in (T0 + 60, T0 + 10 ** 7)}
        self.assertEqual(actions, {et.SKIP, et.RUN})
        self.assertEqual([et.decide(evidence(), TARGET, FREE_NOW, T0 + 60)], [(et.SKIP, 'confirmed-empty')])


if __name__ == '__main__':
    unittest.main(verbosity=2)
