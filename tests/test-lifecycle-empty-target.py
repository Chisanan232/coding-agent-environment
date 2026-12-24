#!/usr/bin/env python3
"""scripts/lifecycle-empty-target.py (SPE-217): the pure guard against re-reclaiming a target that was just measured empty.

Everything here is in memory: no temp dirs, no files written, no subprocess, and the module under test imports nothing with side effects.
"""
import json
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
        # The wake-history verdict labels are names, not thresholds: wake_history takes `drop` from its caller and the guard owns no tier or floor.
        self.assertEqual(public, {'GIB', 'EMPTY_EVIDENCE_MAX_AGE_S', 'EMPTY_REGROWTH_FREE_DROP', 'SKIP', 'RUN',
                                  'HISTORY_STANDING', 'HISTORY_RECOVERED', 'HISTORY_INCOMPLETE'})
        self.assertTrue(all(isinstance(getattr(et, n), str) for n in public if n.startswith(('HISTORY_', 'SKIP', 'RUN'))))

    def test_only_one_case_can_skip(self):
        actions = {et.decide(ev, TARGET, free, now)[0]
                   for ev in (None, evidence(), evidence(du_before_kb=5), evidence(result='FAILED'), evidence(target_id='x'))
                   for free in (FREE_NOW, FREE_NOW - 50 * GIB, None)
                   for now in (T0 + 60, T0 + 10 ** 7)}
        self.assertEqual(actions, {et.SKIP, et.RUN})
        self.assertEqual([et.decide(evidence(), TARGET, FREE_NOW, T0 + 60)], [(et.SKIP, 'confirmed-empty')])


# --- regrowth-wake history (SPE-217 #428 follow-up): pure parser and predicate, all in memory ---------------------------------------
W_TS = 1_800_000_000
W_PEAK, W_FREE = 190 * GIB, 120 * GIB
DROP = 15 * GIB


def row(ts, free_bytes):
    return json.dumps({'ts': ts, 'free_bytes': free_bytes})


def gib_row(ts, gib):
    return row(ts, gib * GIB)


def wake(**over):
    w = {'ts': W_TS, 'peak_bytes': W_PEAK, 'free_bytes': W_FREE}
    w.update(over)
    return w


OWN = gib_row(W_TS, 120)                                    # the wake's own row, appended by the tick that stored it
FALL_OUT = [gib_row(W_TS + 3600, 172), gib_row(W_TS + 5400, 160), gib_row(W_TS + 7200, 148)]   # >= DROP below the 190 peak: never a recovery
FALL_LIT = [gib_row(W_TS + 3600, 177), gib_row(W_TS + 5400, 164), gib_row(W_TS + 7200, 151)]   # the reported numbers: 177 is within DROP of 190
TRUNCATED = '{"ts": %d, "free_by' % (W_TS + 1800)


def verdict(lines, w=None, drop=DROP):
    return et.wake_history(wake() if w is None else w, et.parse_sample_lines(lines), drop)


class WakeHistoryControls(unittest.TestCase):
    def test_an_intact_recovery_row_ends_the_wake(self):
        for fall in (FALL_OUT, FALL_LIT):
            self.assertEqual(verdict([gib_row(W_TS - 60, 190), OWN, gib_row(W_TS + 1800, 190)] + fall), et.HISTORY_RECOVERED)

    def test_the_reported_literal_numbers_recover_even_without_the_190_row(self):
        self.assertEqual(verdict([OWN, TRUNCATED] + FALL_LIT), et.HISTORY_RECOVERED)        # 190 - 177 = 13 GiB < DROP, so 177 itself recovers

    def test_a_fresh_deferral_stands(self):
        self.assertEqual(verdict([gib_row(W_TS - 60, 190), OWN]), et.HISTORY_STANDING)

    def test_a_legitimate_gradual_fall_without_any_recovery_stands(self):
        w = wake(free_bytes=170 * GIB)
        self.assertEqual(verdict([gib_row(W_TS - 60, 190), gib_row(W_TS, 170), gib_row(W_TS + 1800, 165), gib_row(W_TS + 3600, 160)], w), et.HISTORY_STANDING)

    def test_malformed_rows_and_blank_lines_before_the_own_row_do_not_matter(self):
        self.assertEqual(verdict(['', '{"ts": 1, "fre', 'garbage', gib_row(W_TS - 60, 190), '', OWN]), et.HISTORY_STANDING)
        self.assertEqual(verdict([OWN, '', '   ', gib_row(W_TS + 900, 150)]), et.HISTORY_STANDING)       # blank lines after it are not rows

    def test_rows_dated_before_the_wake_are_ignored_only_when_they_come_before_the_own_row(self):
        self.assertEqual(verdict([gib_row(W_TS - 3600, 190), OWN]), et.HISTORY_STANDING)


class WakeHistoryRegressionB(unittest.TestCase):
    """B: the recovery row is malformed. It used to be skipped silently, so a gradual fall below it left the wake standing."""
    def test_a_truncated_recovery_row_makes_the_history_incomplete(self):
        self.assertEqual(verdict([gib_row(W_TS - 60, 190), OWN, TRUNCATED] + FALL_OUT), et.HISTORY_INCOMPLETE)

    def test_every_kind_of_unreadable_row_after_the_own_row_is_incomplete(self):
        bad = ['not json', '[1, 2]', '5', 'null', '"x"', '{"ts": %d}' % (W_TS + 5), '{"free_bytes": 5}', '{"ts": true, "free_bytes": 5}',
               '{"ts": "a", "free_bytes": 5}', '{"ts": %d, "free_bytes": NaN}' % (W_TS + 5), '{"ts": %d, "free_bytes": -1}' % (W_TS + 5),
               '{"ts": %d, "free_bytes": Infinity}' % (W_TS + 5), '[' * 200000]
        for line in bad:
            self.assertEqual(verdict([OWN, line] + FALL_OUT), et.HISTORY_INCOMPLETE, line[:40])

    def test_a_non_text_row_is_unreadable_too(self):
        self.assertEqual(et.parse_sample_lines([OWN, None, b'x', 5]), [(W_TS, 120 * GIB), None, None, None])


class WakeHistoryRegressionC(unittest.TestCase):
    """C: a recovery appended in the wake's own second was excluded by a strict later-second test."""
    def test_a_same_second_recovery_after_the_own_row_ends_the_wake(self):
        self.assertEqual(verdict([gib_row(W_TS - 60, 190), OWN, gib_row(W_TS, 190)] + FALL_OUT), et.HISTORY_RECOVERED)

    def test_order_is_by_position_so_a_same_second_row_before_the_own_row_is_not_a_recovery(self):
        self.assertEqual(verdict([gib_row(W_TS, 190), OWN] + FALL_OUT), et.HISTORY_STANDING)

    def test_a_later_row_in_the_same_second_with_a_lower_free_value_is_fine(self):
        self.assertEqual(verdict([OWN, gib_row(W_TS, 119)] + FALL_OUT), et.HISTORY_STANDING)


class WakeHistoryRegressionE(unittest.TestCase):
    """E: any row in the wake's second used to count as the wake's own row."""
    def test_a_healthy_row_in_the_same_second_is_not_the_own_row(self):
        self.assertEqual(verdict([gib_row(W_TS - 60, 190), gib_row(W_TS, 190)] + FALL_OUT), et.HISTORY_INCOMPLETE)

    def test_a_row_with_the_wakes_second_but_another_free_value_is_not_the_own_row(self):
        self.assertEqual(verdict([gib_row(W_TS, 121)] + FALL_OUT), et.HISTORY_INCOMPLETE)

    def test_a_row_with_the_wakes_free_value_but_another_second_is_not_the_own_row(self):
        self.assertEqual(verdict([gib_row(W_TS + 1, 120)] + FALL_OUT), et.HISTORY_INCOMPLETE)

    def test_two_identical_own_rows_are_ambiguous(self):
        self.assertEqual(verdict([OWN, OWN] + FALL_OUT), et.HISTORY_INCOMPLETE)
        self.assertEqual(verdict([OWN, gib_row(W_TS + 60, 130), OWN]), et.HISTORY_INCOMPLETE)

    def test_no_rows_at_all_is_incomplete(self):
        self.assertEqual(verdict([]), et.HISTORY_INCOMPLETE)
        self.assertEqual(verdict(['', '  ']), et.HISTORY_INCOMPLETE)


class WakeHistoryRegressionF(unittest.TestCase):
    """F: with an unparseable row after the own row the history is unknown, so the wake must not stand on the valid rows around it."""
    def test_an_unreadable_row_among_valid_falling_rows_is_incomplete(self):
        self.assertEqual(verdict([OWN, 'garbage'] + FALL_OUT), et.HISTORY_INCOMPLETE)
        self.assertEqual(verdict([OWN, FALL_OUT[0], 'garbage', FALL_OUT[1], FALL_OUT[2]]), et.HISTORY_INCOMPLETE)
        self.assertEqual(verdict([OWN] + FALL_OUT + ['garbage']), et.HISTORY_INCOMPLETE)

    def test_a_seen_recovery_wins_over_an_unreadable_row(self):
        self.assertEqual(verdict([OWN, 'garbage', gib_row(W_TS + 900, 190)]), et.HISTORY_RECOVERED)
        self.assertEqual(verdict([OWN, gib_row(W_TS + 900, 190), 'garbage']), et.HISTORY_RECOVERED)

    def test_time_going_backwards_after_the_own_row_is_incomplete(self):
        self.assertEqual(verdict([OWN, gib_row(W_TS - 1, 150)]), et.HISTORY_INCOMPLETE)
        self.assertEqual(verdict([OWN, gib_row(W_TS, 150)]), et.HISTORY_STANDING)             # the same second is in order


class WakeHistoryBoundaries(unittest.TestCase):
    def test_recovery_uses_the_same_drop_as_the_edge(self):
        self.assertEqual(verdict([OWN, row(W_TS + 900, W_PEAK - DROP)]), et.HISTORY_STANDING)          # exactly DROP below the peak is not recovered
        self.assertEqual(verdict([OWN, row(W_TS + 900, W_PEAK - DROP + 1)]), et.HISTORY_RECOVERED)     # one byte closer to the peak is
        self.assertEqual(verdict([OWN, row(W_TS + 900, W_PEAK)]), et.HISTORY_RECOVERED)
        self.assertEqual(verdict([OWN, row(W_TS + 900, W_PEAK + 5 * GIB)]), et.HISTORY_RECOVERED)      # above the peak

    def test_float_and_int_representations_of_the_same_value_match(self):
        self.assertEqual(et.wake_history(wake(ts=float(W_TS), free_bytes=float(W_FREE)), et.parse_sample_lines([OWN]), DROP), et.HISTORY_STANDING)

    def test_malformed_wake_or_arguments_are_incomplete(self):
        rows = et.parse_sample_lines([OWN])
        for bad in (None, 'x', 5, [], {}, wake(ts='a'), wake(ts=True), wake(peak_bytes=None), wake(free_bytes=float('nan')), wake(ts=float('inf'))):
            self.assertEqual(et.wake_history(bad, rows, DROP), et.HISTORY_INCOMPLETE, bad)
        for bad_rows in (None, 'x', 5, {}):
            self.assertEqual(et.wake_history(wake(), bad_rows, DROP), et.HISTORY_INCOMPLETE, bad_rows)
        for bad_drop in (None, 'x', True, float('nan')):
            self.assertEqual(et.wake_history(wake(), rows, bad_drop), et.HISTORY_INCOMPLETE, bad_drop)

    def test_hand_built_rows_are_validated_too(self):
        own = (W_TS, W_FREE)
        for later in (None, 'x', (1,), (1, 2, 3), (True, 5), (W_TS + 1, float('nan')), (W_TS + 1, -1), [W_TS + 1]):
            self.assertEqual(et.wake_history(wake(), [own, later], DROP), et.HISTORY_INCOMPLETE, later)
        self.assertEqual(et.wake_history(wake(), [own, [W_TS + 1, 150 * GIB]], DROP), et.HISTORY_STANDING)

    def test_the_answer_is_always_one_of_three_and_the_input_is_not_changed(self):
        rows = et.parse_sample_lines([OWN, 'garbage', gib_row(W_TS + 9, 150)]); before = list(rows)
        self.assertIn(et.wake_history(wake(), rows, DROP), (et.HISTORY_STANDING, et.HISTORY_RECOVERED, et.HISTORY_INCOMPLETE))
        self.assertEqual(rows, before)


class WakeHistoryAmbiguousRows(unittest.TestCase):
    """A row with a repeated JSON key is ambiguous: json.loads keeps the LAST value, so the row could be steered to hide a recovery or to pass for the
    wake's own row. Every such row is unreadable (None) whichever way round the duplicates are written."""
    @staticmethod
    def dup(first, second, key='free_bytes', ts=W_TS + 1, free=190 * GIB):
        pair = lambda k, v: '"%s": %d' % (k, v)
        if key == 'free_bytes':
            return '{"ts": %d, %s, %s}' % (ts, pair('free_bytes', first), pair('free_bytes', second))
        return '{%s, %s, "free_bytes": %d}' % (pair('ts', first), pair('ts', second), free)

    def test_a_row_with_a_repeated_key_is_unreadable_either_way_round(self):
        for a, b in ((190 * GIB, 119 * GIB), (119 * GIB, 190 * GIB), (150 * GIB, 150 * GIB)):
            self.assertEqual(et.parse_sample_lines([self.dup(a, b)]), [None], (a, b))
            self.assertEqual(et.parse_sample_lines([self.dup(W_TS + 1, W_TS + 2, key='ts')]), [None])
            self.assertEqual(et.parse_sample_lines([self.dup(W_TS + 2, W_TS + 1, key='ts')]), [None])

    def test_repeated_keys_of_any_name_or_depth_are_ambiguous(self):
        for line in ('{"ts": 5, "free_bytes": 5, "tier": "a", "tier": "b"}', '{"ts": 5, "free_bytes": 5, "x": {"k": 1, "k": 2}}',
                     '{"ts": 5, "ts": 5, "free_bytes": 5}', '{"a": 1, "ts": 5, "free_bytes": 5, "a": 1}'):
            self.assertEqual(et.parse_sample_lines([line]), [None], line)
        self.assertEqual(et.parse_sample_lines(['{"ts": 5, "free_bytes": 6, "tier": "a", "x": {"k": 1}}']), [(5, 6)])      # distinct keys still parse

    def test_the_reported_hidden_recovery_is_not_standing(self):
        for a, b in ((190 * GIB, 119 * GIB), (119 * GIB, 190 * GIB)):
            self.assertEqual(verdict([OWN, self.dup(a, b)] + FALL_OUT), et.HISTORY_INCOMPLETE, (a, b))

    def test_a_valid_recovery_still_wins_over_an_ambiguous_row(self):
        for rows in ([OWN, self.dup(190 * GIB, 119 * GIB), gib_row(W_TS + 900, 190)], [OWN, gib_row(W_TS + 900, 190), self.dup(119 * GIB, 190 * GIB)]):
            self.assertEqual(verdict(rows + FALL_OUT), et.HISTORY_RECOVERED)

    def test_a_duplicate_ts_cannot_counterfeit_the_own_row(self):
        for first, second in ((W_TS - 60, W_TS), (W_TS, W_TS - 60), (W_TS, W_TS)):
            line = '{"ts": %d, "ts": %d, "free_bytes": %d}' % (first, second, W_FREE)
            self.assertEqual(verdict([line] + FALL_OUT), et.HISTORY_INCOMPLETE, line)          # no real own row: nothing stands on the counterfeit
            self.assertEqual(verdict([OWN, line] + FALL_OUT), et.HISTORY_INCOMPLETE, line)     # after the real own row it is an unreadable row

    def test_an_ambiguous_row_before_the_real_own_row_changes_nothing(self):
        line = '{"ts": %d, "ts": %d, "free_bytes": %d}' % (W_TS - 60, W_TS, W_FREE)
        self.assertEqual(verdict([line, OWN] + FALL_OUT), et.HISTORY_STANDING)       # unique-own semantics: the counterfeit is not counted as a second own row


class WakeHistoryNeverStandsOnDoubt(unittest.TestCase):
    """Exhaustive over positions: one bad row anywhere after the own row can never leave a standing wake; before it, it changes nothing."""
    GOOD = [gib_row(W_TS + 900 * (i + 1), 172 - 4 * i) for i in range(5)]
    BAD = ['garbage', TRUNCATED, '{"ts": %d, "free_bytes": -5}' % (W_TS + 9), '[' * 100000,
           '{"ts": %d, "free_bytes": %d, "free_bytes": %d}' % (W_TS + 9, 190 * GIB, 119 * GIB)]

    def test_a_bad_row_inserted_after_the_own_row_at_any_position(self):
        self.assertEqual(verdict([OWN] + self.GOOD), et.HISTORY_STANDING)
        for bad in self.BAD:
            for i in range(len(self.GOOD) + 1):
                lines = [OWN] + self.GOOD[:i] + [bad] + self.GOOD[i:]
                self.assertNotEqual(verdict(lines), et.HISTORY_STANDING, (i, bad[:20]))

    def test_a_bad_row_inserted_before_the_own_row_changes_nothing(self):
        for bad in self.BAD:
            for i in range(3):
                pre = [gib_row(W_TS - 120, 190), gib_row(W_TS - 60, 185), gib_row(W_TS - 30, 150)]
                self.assertEqual(verdict(pre[:i] + [bad] + pre[i:] + [OWN] + self.GOOD), et.HISTORY_STANDING, (i, bad[:20]))


if __name__ == '__main__':
    unittest.main(verbosity=2)
