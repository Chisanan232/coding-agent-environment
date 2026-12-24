#!/usr/bin/env python3
"""scripts/disk-lifecycle.py wiring of the empty-target guard (SPE-217): tick skips a reclaim only for a target just measured empty.

The reclaim itself is a fake: no maintenance tool runs. Each test works in its own fresh directory under CW_TEST_OUT (supplied by the caller);
nothing is deleted by the tests.
"""
import json
import os
import time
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
OUT = os.environ['CW_TEST_OUT']


def stamp(epoch):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(epoch))


class Wiring(unittest.TestCase):
    def setUp(self):
        self.home = os.path.join(OUT, self.id().split('.')[-1])
        os.makedirs(self.home, exist_ok=False)
        self.calls = []
        self.outcome = self.empty_outcome(T0 + 30)

    @staticmethod
    def empty_outcome(finished):
        return {'result': 'DONE', 'reason': 'deleted', 'du_before_kb': 0, 'reclaimed_kb_by_df': 0, 'finished': stamp(finished)}

    def fake_exec(self, argv, timeout):
        self.calls.append(argv)
        return 0, 'heavy-run: granted\n' + json.dumps(self.outcome) + '\n'

    def tick(self, free_gib, now=T0):
        env = {'CAE_LIFECYCLE_TEST_ROOT': self.home, 'CAE_LIFECYCLE_TEST_DF_KB': str(int(free_gib * KB_PER_GIB)), 'CAE_LIFECYCLE_TEST_NOW': str(now)}
        with unittest.mock.patch.object(lc, '_exec', self.fake_exec):
            return lc.tick(environ=env, isolated=False)

    def state(self):
        return json.loads(Path(self.home, '.cache/coding-agent-environment/lifecycle/state.json').read_text())


class SkipOnlyWhenConfirmedEmpty(Wiring):
    def test_a_second_attempt_on_a_target_just_measured_empty_is_skipped(self):
        self.assertEqual(self.tick(130)[1]['action'], 'ran')
        code, rec = self.tick(130, now=T0 + 4 * 3600)   # past the 3 h priority cooldown
        self.assertEqual((code, rec['action'], rec['reason']), (0, 'skip-empty', 'confirmed-empty'))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.state()['attempts']), 1)   # a skip records no attempt, so no cooldown starts

    def test_free_space_falling_since_the_empty_measurement_lets_the_next_attempt_run(self):
        self.tick(130)
        self.assertEqual(self.tick(127, now=T0 + 4 * 3600)[1]['action'], 'ran')   # fell 3 GiB: something may have repopulated it
        self.assertEqual(len(self.calls), 2)

    def test_a_fall_of_exactly_two_gib_counts_as_regrowth(self):
        self.tick(130)
        self.assertEqual(self.tick(128, now=T0 + 4 * 3600)[1]['action'], 'ran')   # 130 -> 128 GiB is exactly the 2 GiB drop

    def test_just_under_two_gib_does_not_wake_the_reclaim(self):
        self.tick(130)
        self.assertEqual(self.tick(128.001, now=T0 + 4 * 3600)[1]['action'], 'skip-empty')

    def test_a_small_fall_does_not_wake_the_reclaim(self):
        self.tick(130)
        self.assertEqual(self.tick(129, now=T0 + 4 * 3600)[1]['action'], 'skip-empty')

    def test_a_stale_empty_measurement_runs_again(self):
        self.tick(130)
        self.assertEqual(self.tick(130, now=T0 + 25 * 3600)[1]['action'], 'ran')

    def test_a_non_empty_last_target_is_never_skipped(self):
        self.outcome = dict(self.empty_outcome(T0 + 30), du_before_kb=28_898_908, reclaimed_kb_by_df=23_242_644)
        self.tick(130)
        self.assertEqual(self.tick(130, now=T0 + 4 * 3600)[1]['action'], 'ran')

    def test_an_old_state_without_the_new_fields_behaves_as_before(self):
        self.outcome = {'result': 'DONE', 'reclaimed_kb_by_df': 0}
        self.tick(130)
        self.assertEqual(self.tick(130, now=T0 + 4 * 3600)[1]['action'], 'ran')

    def test_the_cooldown_still_decides_first(self):
        self.tick(130)
        self.assertEqual(self.tick(130, now=T0 + 3600)[1]['action'], 'cooldown')

    def test_near_the_heavy_floor_nothing_is_ever_skipped(self):
        self.tick(110)
        self.assertEqual(self.tick(110, now=T0 + 4 * 3600)[1]['action'], 'ran')

    def test_without_the_guard_module_the_tick_behaves_as_before(self):
        self.tick(130)
        with unittest.mock.patch.object(lc, 'load_empty_target_guard', lambda: None):
            self.assertEqual(self.tick(130, now=T0 + 4 * 3600)[1]['action'], 'ran')

    def test_a_different_home_is_a_different_target(self):
        self.tick(130)
        attempts = self.state()['attempts']
        self.assertEqual((attempts[-1]['du_before_kb'], attempts[-1]['target']), (0, lc.target_id(self.home)))
        self.assertEqual(lc.empty_target_skip(self.state(), self.home, 130 * GIB, T0 + 4 * 3600), 'confirmed-empty')
        self.assertIsNone(lc.empty_target_skip(self.state(), self.home + '-other', 130 * GIB, T0 + 4 * 3600))

    def test_a_record_without_a_stored_target_proves_nothing(self):
        self.tick(130)
        state = self.state()
        del state['attempts'][-1]['target']
        self.assertIsNone(lc.empty_target_skip(state, self.home, 130 * GIB, T0 + 4 * 3600))


class RegrowthWake(Wiring):
    """A real regrowth wake (free space fell 15 GiB since the previous sample) survives tiny or empty DONE attempts and is not repeated."""
    NOW = T0 + 4 * 3600

    def seed(self, attempts, samples):
        state_dir = os.path.join(self.home, '.cache/coding-agent-environment/lifecycle')
        os.makedirs(state_dir, mode=0o700, exist_ok=False)
        lc.write_state(state_dir, {'attempts': attempts})
        for sample in samples:
            lc.append_sample(state_dir, sample)

    def empty_done(self, ts, free_after_gib=121):
        return {'result': 'DONE', 'reason': 'deleted', 'reclaimed_kb': 0, 'du_before_kb': 0, 'finished': stamp(ts + 10), 'ts': ts,
                'tier': 'priority', 'free_before': int(free_after_gib * GIB), 'free_after': int(free_after_gib * GIB),
                'target': lc.target_id(self.home)}

    @staticmethod
    def sample(ts, gib):
        return {'ts': ts, 'free_bytes': int(gib * GIB), 'tier': lc.tier_of(int(gib * GIB))}

    def test_a_121_gib_empty_done_then_140_to_120_runs(self):
        self.seed([self.empty_done(T0)], [self.sample(self.NOW - 900, 140)])
        code, rec = self.tick(120, now=self.NOW)
        self.assertEqual((code, rec['action']), (0, 'ran'))
        self.assertEqual(len(self.calls), 1)

    def test_two_small_dones_the_regrowth_tick_runs_and_the_next_tick_does_not_repeat(self):
        self.seed([self.empty_done(T0 - 4 * 3600), self.empty_done(T0)], [self.sample(self.NOW - 900, 140)])
        self.assertEqual(self.tick(120, now=self.NOW)[1]['action'], 'ran')   # the backoff is lifted and the guard stands down
        self.assertEqual(self.tick(120, now=self.NOW + 900)[1]['action'], 'cooldown')   # the attempt it just made starts the normal cooldown
        self.assertEqual(len(self.calls), 1)

    def test_a_wake_that_finds_the_target_empty_again_is_not_repeated(self):
        self.outcome = self.empty_outcome(self.NOW + 10)
        self.seed([self.empty_done(T0)], [self.sample(self.NOW - 900, 140)])
        self.assertEqual(self.tick(120, now=self.NOW)[1]['action'], 'ran')
        later = self.NOW + 3 * 3600 + 60                       # the 3 h cooldown has passed; the previous sample is 120, so no new edge
        for step in range(4):
            code, rec = self.tick(120, now=later + step * 900)
            # two small DONEs in a row: the existing 24 h yield backoff holds, which is the same protection by the older rule
            self.assertEqual((rec['action'], rec['reason']), ('cooldown', 'backoff'), step)
        self.assertEqual(len(self.calls), 1)

    def test_after_a_large_reclaim_a_wake_that_finds_it_empty_is_then_skipped_by_the_guard(self):
        big = dict(self.empty_done(T0), reclaimed_kb=23_242_644, du_before_kb=28_898_908)
        self.outcome = self.empty_outcome(self.NOW + 10)
        self.seed([big], [self.sample(self.NOW - 900, 140)])   # the wake is the first small DONE, so the yield backoff stays off
        self.assertEqual(self.tick(120, now=self.NOW)[1]['action'], 'ran')
        later = self.NOW + 3 * 3600 + 60
        for step in range(4):
            self.assertEqual(self.tick(120, now=later + step * 900)[1]['action'], 'skip-empty', step)
        self.assertEqual(len(self.calls), 1)

    def test_an_unchanged_empty_target_is_never_woken(self):
        self.seed([self.empty_done(T0)], [self.sample(self.NOW - 900 * (3 - i), 121) for i in range(3)])
        for step in range(5):
            self.assertEqual(self.tick(121, now=self.NOW + step * 900)[1]['action'], 'skip-empty', step)
        self.assertEqual(self.calls, [])

    def test_the_normal_cooldown_still_applies_to_a_regrowth_wake(self):
        self.seed([self.empty_done(self.NOW - 3600)], [self.sample(self.NOW - 900, 140)])
        self.assertEqual(self.tick(120, now=self.NOW)[1]['action'], 'cooldown')
        self.assertEqual(self.calls, [])

    def test_near_the_floor_with_the_signal_still_runs(self):
        self.seed([self.empty_done(T0, 111)], [self.sample(self.NOW - 900, 140)])
        self.assertEqual(self.tick(110, now=self.NOW)[1]['action'], 'ran')


class OutcomeParsing(unittest.TestCase):
    def test_keeps_a_valid_du_and_finished_and_drops_odd_ones(self):
        good = lc.parse_outcome(0, json.dumps({'result': 'DONE', 'du_before_kb': 0, 'finished': '2026-12-23T22:11:46Z'}))
        self.assertEqual((good['du_before_kb'], good['finished']), (0, '2026-12-23T22:11:46Z'))
        for odd in (True, -1, 1.5, None, '0'):
            parsed = lc.parse_outcome(0, json.dumps({'result': 'DONE', 'du_before_kb': odd}))
            self.assertNotIn('du_before_kb', parsed, odd)
        self.assertNotIn('finished', lc.parse_outcome(0, json.dumps({'result': 'DONE', 'finished': 'x' * 40})))
        self.assertNotIn('finished', lc.parse_outcome(0, json.dumps({'result': 'DONE', 'finished': 5})))


if __name__ == '__main__':
    unittest.main(verbosity=2)
