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

    def tick(self, free_gib, now=T0, dry_run=False, **extra):
        env = {'CAE_LIFECYCLE_TEST_ROOT': self.home, 'CAE_LIFECYCLE_TEST_DF_KB': str(int(free_gib * KB_PER_GIB)), 'CAE_LIFECYCLE_TEST_NOW': str(now)}
        env.update({'CAE_LIFECYCLE_TEST_' + k: str(v) for k, v in extra.items()})
        with unittest.mock.patch.object(lc, '_exec', self.fake_exec):
            return lc.tick(dry_run=dry_run, environ=env, isolated=False)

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


class Seeded(Wiring):
    """Seeded lifecycle state in a fresh directory: attempts, samples and the NOW every sequence is anchored on."""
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



class RegrowthWake(Seeded):
    """A real regrowth wake (free space fell 15 GiB since the previous sample) survives tiny or empty DONE attempts and is not repeated."""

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


class DeferredWake(Seeded):
    """A regrowth edge that lands on a busy tick is a deferral, not a loss: the wake resumes when the host is idle (documented behaviour), within a
    bounded freshness window, never after the free space recovered, and exactly once."""
    BUSY = {'LOAD': 40}

    def tiny_pair(self):
        return [self.empty_done(T0 - 4 * 3600), self.empty_done(T0)]    # two tiny empty DONEs, the later one ended 4 h before NOW

    def state_wake(self):
        return self.state().get('wake')

    def test_busy_then_idle_resumes_the_wake_after_two_tiny_dones(self):
        self.seed(self.tiny_pair(), [self.sample(self.NOW - 900, 140)])
        self.assertEqual(self.tick(120, now=self.NOW, **self.BUSY)[1]['action'], 'deferred-busy')
        self.assertEqual(self.calls, [])
        self.assertEqual(self.tick(120, now=self.NOW + 900)[1]['action'], 'ran')   # no edge on this tick: the stored wake carries it
        self.assertEqual(len(self.calls), 1)

    def test_busy_then_idle_resumes_the_wake_after_one_tiny_done(self):
        self.seed([self.empty_done(T0)], [self.sample(self.NOW - 900, 140)])
        self.assertEqual(self.tick(120, now=self.NOW, **self.BUSY)[1]['action'], 'deferred-busy')
        self.assertEqual(self.tick(120, now=self.NOW + 900)[1]['action'], 'ran')   # not skip-empty: the guard stands down for the wake
        self.assertEqual(len(self.calls), 1)

    def test_repeated_busy_keeps_one_wake_until_idle(self):
        self.seed(self.tiny_pair(), [self.sample(self.NOW - 900, 140)])
        for step in range(3):
            self.assertEqual(self.tick(120, now=self.NOW + step * 900, **self.BUSY)[1]['action'], 'deferred-busy', step)
        wake = self.state_wake()
        self.assertEqual(wake['ts'], int(self.NOW))                       # the first edge's time: repeated busy does not extend freshness
        self.assertEqual(self.tick(120, now=self.NOW + 3 * 900)[1]['action'], 'ran')
        self.assertEqual(len(self.calls), 1)

    def test_an_expired_wake_is_not_resumed(self):
        self.seed(self.tiny_pair(), [self.sample(self.NOW - 900, 140)])
        self.assertEqual(self.tick(120, now=self.NOW, **self.BUSY)[1]['action'], 'deferred-busy')
        for late in (lc.REGROWTH_WINDOW_S + 1, lc.REGROWTH_WINDOW_S + 900):
            rec = self.tick(120, now=self.NOW + late)[1]
            self.assertEqual((rec['action'], rec['reason']), ('cooldown', 'backoff'), late)
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.state_wake())                              # the stale wake was dropped, not left to revive

    def test_a_wake_at_exactly_the_window_still_resumes(self):
        self.seed(self.tiny_pair(), [self.sample(self.NOW - 900, 140)])
        self.tick(120, now=self.NOW, **self.BUSY)
        self.assertEqual(self.tick(120, now=self.NOW + lc.REGROWTH_WINDOW_S)[1]['action'], 'ran')

    def test_recovery_cancels_the_wake_for_good(self):
        self.seed(self.tiny_pair(), [self.sample(self.NOW - 900, 140)])
        self.assertEqual(self.tick(120, now=self.NOW, **self.BUSY)[1]['action'], 'deferred-busy')
        rec = self.tick(131, now=self.NOW + 900)[1]                       # free recovered to within 9 GiB of the old peak
        self.assertEqual((rec['action'], rec['reason']), ('cooldown', 'backoff'))
        self.assertIsNone(self.state_wake())
        rec = self.tick(120, now=self.NOW + 1800)[1]                      # a later slow fall back to 120 is not the old wake
        self.assertEqual((rec['action'], rec['reason']), ('cooldown', 'backoff'))
        self.assertEqual(self.calls, [])

    def test_one_successful_consumption_clears_the_wake_and_it_does_not_repeat(self):
        self.outcome = self.empty_outcome(self.NOW + 910)
        self.seed(self.tiny_pair(), [self.sample(self.NOW - 900, 140)])
        self.tick(120, now=self.NOW, **self.BUSY)
        self.assertEqual(self.tick(120, now=self.NOW + 900)[1]['action'], 'ran')
        self.assertIsNone(self.state_wake())
        for step in range(1, 12):
            self.assertEqual(self.tick(120, now=self.NOW + 900 + step * 900)[1]['action'], 'cooldown', step)   # cooldown, then backoff
        self.assertEqual(len(self.calls), 1)

    def test_after_a_large_reclaim_the_consumed_wake_is_followed_by_skips_not_repeats(self):
        big = dict(self.empty_done(T0), reclaimed_kb=23_242_644, du_before_kb=28_898_908)
        self.outcome = self.empty_outcome(self.NOW + 910)
        self.seed([big], [self.sample(self.NOW - 900, 140)])
        self.tick(120, now=self.NOW, **self.BUSY)
        self.assertEqual(self.tick(120, now=self.NOW + 900)[1]['action'], 'ran')
        for step in range(4):
            self.assertEqual(self.tick(120, now=self.NOW + 900 + 3 * 3600 + 60 + step * 900)[1]['action'], 'skip-empty', step)
        self.assertEqual(len(self.calls), 1)

    def test_the_normal_cooldown_still_gates_a_stored_wake(self):
        self.seed([self.empty_done(self.NOW - 1800)], [self.sample(self.NOW - 900, 140)])
        rec = self.tick(120, now=self.NOW, **self.BUSY)[1]
        self.assertEqual(rec['action'], 'cooldown')                       # cooldown is checked before the busy deferral, as before
        self.assertIsNone(self.state_wake())
        self.assertEqual(self.calls, [])

    def test_a_busy_tick_without_an_edge_stores_no_wake(self):
        self.seed(self.tiny_pair(), [self.sample(self.NOW - 900, 121)])
        self.tick(120, now=self.NOW, **self.BUSY)
        self.assertIsNone(self.state_wake())

    def test_dry_run_stores_nothing(self):
        self.seed(self.tiny_pair(), [self.sample(self.NOW - 900, 140)])
        before = self.state()
        self.assertEqual(self.tick(120, now=self.NOW, dry_run=True, **self.BUSY)[1]['action'], 'deferred-busy')
        self.assertEqual(self.state(), before)

    def test_a_malformed_stored_wake_is_ignored(self):
        self.seed(self.tiny_pair(), [self.sample(self.NOW - 900, 121)])
        state = self.state()
        for bad in ('x', 5, [], {'ts': 'a'}, {'ts': self.NOW, 'peak_bytes': None, 'free_bytes': 1}, {'ts': float('nan'), 'peak_bytes': 1, 'free_bytes': 1}):
            state['wake'] = bad
            lc.write_state(os.path.join(self.home, '.cache/coding-agent-environment/lifecycle'), state)
            rec = self.tick(120, now=self.NOW + 60)[1]
            self.assertEqual(rec['action'], 'cooldown', bad)
        self.assertEqual(self.calls, [])

    def test_below_the_emergency_line_nothing_defers_and_nothing_is_stored(self):
        self.seed(self.tiny_pair(), [self.sample(self.NOW - 900, 140)])
        self.assertEqual(self.tick(110, now=self.NOW, **self.BUSY)[1]['action'], 'ran')
        self.assertIsNone(self.state_wake())


class StaleWake(Seeded):
    """A wake whose free space has recovered must never be reused, however the recovery was seen and whatever fails on disk afterwards."""
    BUSY = {'LOAD': 40}

    def eligible_history(self, tiny=1):
        """Empty DONE history old enough for the 12 h maintenance cooldown, last free 121 GiB."""
        done = [self.empty_done(self.NOW - 13 * 3600 - 3600 * i) for i in range(tiny)][::-1]
        return done

    def recover_then_decline(self, tiny):
        self.seed(self.eligible_history(tiny), [self.sample(self.NOW - 900, 190)])
        self.assertEqual(self.tick(120, now=self.NOW, **self.BUSY)[1]['action'], 'deferred-busy')   # edge 190 -> 120 stored as a wake
        actions = []
        for step, gib in enumerate((190, 177, 164, 151, 138, 125, 120), start=1):                    # each decline < 15 GiB, all inside 3 h
            actions.append((gib, self.tick(gib, now=self.NOW + step * 900)[1]['action']))
        return actions

    def test_recovered_wake_is_not_reused_at_the_first_maintenance_tick_one_tiny_done(self):
        actions = self.recover_then_decline(1)
        self.assertEqual(self.calls, [], actions)                                                    # BUG on 6ddef10: ran at 151
        self.assertEqual(dict(actions)[151], 'skip-empty')

    def test_recovered_wake_is_not_reused_at_the_first_maintenance_tick_two_tiny_dones(self):
        actions = self.recover_then_decline(2)
        self.assertEqual(self.calls, [], actions)
        rec = dict(actions)
        self.assertEqual(rec[151], 'cooldown')                                                       # the 24 h yield backoff holds

    def test_a_healthy_tick_already_drops_the_recovered_wake(self):
        self.seed(self.eligible_history(1), [self.sample(self.NOW - 900, 190)])
        self.tick(120, now=self.NOW, **self.BUSY)
        self.assertIsNotNone(self.state().get('wake'))
        self.assertEqual(self.tick(190, now=self.NOW + 900)[1]['action'], 'none')
        self.assertIsNone(self.state().get('wake'))

    def test_a_failed_clear_cannot_replay_the_wake_because_recovery_is_read_from_the_samples(self):
        self.seed(self.eligible_history(2), [self.sample(self.NOW - 900, 190)])
        self.tick(120, now=self.NOW, **self.BUSY)
        with unittest.mock.patch.object(lc, 'write_state', side_effect=OSError('disk full')):       # every clear fails while the host is healthy
            for step, gib in ((1, 190), (2, 177), (3, 164)):                                         # declines of 13 GiB per 15 min: no new edge
                self.assertEqual(self.tick(gib, now=self.NOW + step * 900)[1]['action'], 'none')
        self.assertIsNotNone(self.state().get('wake'))                                               # still on disk ...
        rec = self.tick(151, now=self.NOW + 4 * 900)[1]
        self.assertEqual((rec['action'], rec['reason']), ('cooldown', 'backoff'))                    # ... but not honoured
        self.assertEqual(self.calls, [])

    SAMPLES = ('.cache/coding-agent-environment/lifecycle', 'samples.jsonl')

    def samples_path(self):
        return os.path.join(self.home, self.SAMPLES[0], self.SAMPLES[1])

    def force_rotation(self):
        """Make the next append_sample rotate samples.jsonl to samples.jsonl.1, exactly as the product does past SAMPLE_MAX_BYTES. Only the test's
        own fixture directory is touched."""
        return unittest.mock.patch.object(lc, 'SAMPLE_MAX_BYTES', os.path.getsize(self.samples_path()) - 1)

    def unreadable_samples(self):
        real_open = open

        def fake(path, mode='r', *args, **kwargs):
            if str(path).endswith('samples.jsonl') and 'r' in mode:
                raise OSError('unreadable sample history')
            return real_open(path, mode, *args, **kwargs)
        return unittest.mock.patch('builtins.open', fake)

    def failed_clear_run(self, tiny, hide):
        """190 -> busy 120 -> recover 190 -> 177 -> 164 -> 151 in 15 minute ticks with every clear failing; `hide` interferes with the sample history."""
        self.seed(self.eligible_history(tiny), [self.sample(self.NOW - 900, 190)])
        self.assertEqual(self.tick(120, now=self.NOW, **self.BUSY)[1]['action'], 'deferred-busy')
        with unittest.mock.patch.object(lc, 'write_state', side_effect=OSError('disk full')):
            self.assertEqual(self.tick(190, now=self.NOW + 900)[1]['action'], 'none')
            self.assertEqual(self.tick(177, now=self.NOW + 1800)[1]['action'], 'none')
            if hide == 'rotate':      # the rotation lands after 177 and before 164: 190 and 177 move to samples.jsonl.1
                with self.force_rotation():
                    self.assertEqual(self.tick(164, now=self.NOW + 2700)[1]['action'], 'none')
                self.assertTrue(os.path.exists(self.samples_path() + '.1'))
            else:
                self.assertEqual(self.tick(164, now=self.NOW + 2700)[1]['action'], 'none')
        self.assertIsNotNone(self.state().get('wake'))                                               # the wake is still on disk
        if hide == 'unreadable':
            with self.unreadable_samples():
                return self.tick(151, now=self.NOW + 3600)[1]
        return self.tick(151, now=self.NOW + 3600)[1]

    def test_a_rotation_after_177_cannot_revive_the_wake_one_tiny_done(self):
        rec = self.failed_clear_run(1, 'rotate')
        self.assertEqual((rec['action'], self.calls), ('skip-empty', []))

    def test_a_rotation_after_177_cannot_revive_the_wake_two_tiny_dones(self):
        rec = self.failed_clear_run(2, 'rotate')
        self.assertEqual((rec['action'], rec['reason'], self.calls), ('cooldown', 'backoff', []))

    def test_an_unreadable_sample_history_cannot_revive_the_wake(self):
        rec = self.failed_clear_run(2, 'unreadable')
        self.assertEqual((rec['action'], rec['reason'], self.calls), ('cooldown', 'backoff', []))
        rec = self.failed_clear_run_one_tiny_unreadable()
        self.assertEqual((rec['action'], self.calls), ('skip-empty', []))

    def failed_clear_run_one_tiny_unreadable(self):
        self.home = self.home + '-one'
        os.makedirs(self.home, exist_ok=False)
        self.calls = []
        return self.failed_clear_run(1, 'unreadable')

    def test_without_interference_the_failed_clear_run_is_still_safe(self):
        rec = self.failed_clear_run(2, 'none')
        self.assertEqual((rec['action'], rec['reason'], self.calls), ('cooldown', 'backoff', []))

    def test_a_fresh_deferral_survives_a_rotation_that_happens_on_its_own_tick(self):
        self.seed(self.eligible_history(2), [self.sample(self.NOW - 900, 190)])
        with self.force_rotation():                                                                   # the busy tick's own append rotates
            self.assertEqual(self.tick(120, now=self.NOW, **self.BUSY)[1]['action'], 'deferred-busy')
        self.assertTrue(os.path.exists(self.samples_path() + '.1'))
        self.assertEqual(self.tick(120, now=self.NOW + 900)[1]['action'], 'ran')                      # the wake's own sample is in the readable file

    def test_an_unsaved_wake_is_reported_not_swallowed(self):
        self.seed(self.eligible_history(2), [self.sample(self.NOW - 900, 190)])
        with unittest.mock.patch.object(lc, 'write_state', side_effect=OSError('read-only')):
            code, rec = self.tick(120, now=self.NOW, **self.BUSY)
        self.assertEqual((code, rec['action']), (5, 'deferred-busy'))
        self.assertIn('wake-not-saved', rec['warning'])

    def test_an_impossible_stored_edge_is_ignored_by_tick(self):
        for bad in ({'ts': int(self.NOW), 'peak_bytes': 190 * GIB, 'free_bytes': -1},
                    {'ts': int(self.NOW), 'peak_bytes': 190 * GIB, 'free_bytes': 180 * GIB}):       # fell only 10 GiB
            self.seed(self.eligible_history(2), [self.sample(self.NOW - 900, 121)])
            state = self.state()
            state['wake'] = bad
            lc.write_state(os.path.join(self.home, '.cache/coding-agent-environment/lifecycle'), state)
            rec = self.tick(120, now=self.NOW + 60)[1]
            self.assertEqual((rec['action'], rec['reason']), ('cooldown', 'backoff'), bad)
            self.assertIsNone(self.state().get('wake'))
            self.home = self.home + '-next'
            os.makedirs(self.home, exist_ok=False)
        self.assertEqual(self.calls, [])


class WakeFunctions(unittest.TestCase):
    """The pure predicates behind the stored wake: bounded freshness and recovery."""
    PEAK, FREE, TS = 140 * GIB, 120 * GIB, 1_800_000_000

    def wake(self, **over):
        w = {'ts': self.TS, 'peak_bytes': self.PEAK, 'free_bytes': self.FREE}
        w.update(over)
        return w

    def test_new_wake_only_for_an_edge(self):
        self.assertEqual(lc.new_wake((self.PEAK, self.TS - 900), self.FREE, self.TS, True), self.wake())
        self.assertIsNone(lc.new_wake((self.PEAK, self.TS - 900), self.FREE, self.TS, False))
        self.assertIsNone(lc.new_wake(None, self.FREE, self.TS, True))

    def test_freshness_window_boundaries(self):
        w = self.wake()
        self.assertTrue(lc.wake_valid(w, self.FREE, self.TS + lc.REGROWTH_WINDOW_S))
        self.assertFalse(lc.wake_valid(w, self.FREE, self.TS + lc.REGROWTH_WINDOW_S + 1))
        self.assertTrue(lc.wake_valid(w, self.FREE, self.TS))
        self.assertFalse(lc.wake_valid(w, self.FREE, self.TS - 1))        # dated in the future

    def test_recovery_boundary_uses_the_same_drop_as_the_edge(self):
        w = self.wake()
        self.assertTrue(lc.wake_valid(w, self.PEAK - lc.REGROWTH_DROP, self.TS + 60))        # exactly the drop below the peak still counts
        self.assertFalse(lc.wake_valid(w, self.PEAK - lc.REGROWTH_DROP + 1, self.TS + 60))   # one byte of recovery cancels it
        self.assertTrue(lc.wake_valid(w, 0, self.TS + 60))

    def test_impossible_stored_edges_are_rejected(self):
        for bad in (self.wake(free_bytes=-1), self.wake(free_bytes=self.PEAK - lc.REGROWTH_DROP + 1),   # fell by less than the drop
                    self.wake(free_bytes=self.PEAK), self.wake(free_bytes=self.PEAK + 1)):                  # no fall, or a rise
            self.assertFalse(lc.wake_valid(bad, 0, self.TS + 60), bad)
        self.assertTrue(lc.wake_valid(self.wake(free_bytes=self.PEAK - lc.REGROWTH_DROP), 0, self.TS + 60))   # exactly the drop is a real edge

    def test_new_wake_refuses_an_inconsistent_edge(self):
        self.assertIsNone(lc.new_wake((self.PEAK, self.TS - 900), self.PEAK - lc.REGROWTH_DROP + 1, self.TS, True))
        self.assertIsNone(lc.new_wake((self.PEAK, self.TS - 900), -1, self.TS, True))
        self.assertIsNotNone(lc.new_wake((self.PEAK, self.TS - 900), self.PEAK - lc.REGROWTH_DROP, self.TS, True))

    def verdict(self, *rows, w=None):
        guard = lc.load_empty_target_guard()
        return guard.wake_history(self.wake() if w is None else w, list(rows), lc.REGROWTH_DROP), guard

    def test_recovery_is_read_from_the_samples_after_the_wake(self):
        own, later = (self.TS, self.FREE), self.TS + 900
        v, g = self.verdict(own)
        self.assertEqual(v, g.HISTORY_STANDING)
        self.assertEqual(self.verdict(own, (later, self.FREE + 1))[0], g.HISTORY_STANDING)
        self.assertEqual(self.verdict(own, (later, self.PEAK))[0], g.HISTORY_RECOVERED)                      # back at the peak
        self.assertEqual(self.verdict(own, (later, self.PEAK - lc.REGROWTH_DROP + 1))[0], g.HISTORY_RECOVERED)  # within the drop of the peak
        self.assertEqual(self.verdict(own, (later, self.PEAK - lc.REGROWTH_DROP))[0], g.HISTORY_STANDING)    # exactly the drop is not recovered
        self.assertEqual(self.verdict((self.TS - 900, self.PEAK), own)[0], g.HISTORY_STANDING)               # samples before the wake say nothing
        self.assertEqual(self.verdict((self.TS - 900, self.PEAK))[0], g.HISTORY_INCOMPLETE)                  # no own row: recovery cannot be ruled out
        self.assertEqual(self.verdict(own, (self.TS, self.PEAK))[0], g.HISTORY_RECOVERED)                    # a same-second recovery AFTER the own row counts

    def test_history_is_complete_only_when_the_wakes_own_sample_is_readable(self):
        own = (self.TS, self.FREE)
        v, g = self.verdict(own, (self.TS + 900, self.PEAK - 1))
        self.assertNotEqual(v, g.HISTORY_INCOMPLETE)
        self.assertEqual(self.verdict()[0], g.HISTORY_INCOMPLETE)                                             # unreadable or empty history
        self.assertEqual(self.verdict((self.TS + 900, self.FREE))[0], g.HISTORY_INCOMPLETE)                   # rotated away: only later samples remain
        self.assertEqual(self.verdict((self.TS - 900, self.PEAK))[0], g.HISTORY_INCOMPLETE)                   # only earlier samples
        self.assertEqual(self.verdict((self.TS, self.PEAK))[0], g.HISTORY_INCOMPLETE)                         # a same-second row that is not the own row
        self.assertEqual(self.verdict(own, None)[0], g.HISTORY_INCOMPLETE)                                    # an unreadable row after it

    def test_malformed_wakes_are_never_valid(self):
        for bad in (None, 'x', 5, [], {}, self.wake(ts='a'), self.wake(ts=True), self.wake(peak_bytes=None), self.wake(peak_bytes=-1),
                    self.wake(free_bytes='x'), self.wake(ts=float('nan')), self.wake(peak_bytes=float('inf'))):
            self.assertFalse(lc.wake_valid(bad, self.FREE, self.TS + 60), bad)
        self.assertFalse(lc.wake_valid(self.wake(), float('nan'), self.TS + 60))
        self.assertFalse(lc.wake_valid(self.wake(), self.FREE, float('nan')))


class OutcomeParsing(unittest.TestCase):
    def test_keeps_a_valid_du_and_finished_and_drops_odd_ones(self):
        good = lc.parse_outcome(0, json.dumps({'result': 'DONE', 'du_before_kb': 0, 'finished': '2026-12-23T22:11:46Z'}))
        self.assertEqual((good['du_before_kb'], good['finished']), (0, '2026-12-23T22:11:46Z'))
        for odd in (True, -1, 1.5, None, '0'):
            parsed = lc.parse_outcome(0, json.dumps({'result': 'DONE', 'du_before_kb': odd}))
            self.assertNotIn('du_before_kb', parsed, odd)
        self.assertNotIn('finished', lc.parse_outcome(0, json.dumps({'result': 'DONE', 'finished': 'x' * 40})))
        self.assertNotIn('finished', lc.parse_outcome(0, json.dumps({'result': 'DONE', 'finished': 5})))


class SampleReadingIntegrity(Wiring):
    """Review findings on 81ba80c: the regrowth reference must not accept an ambiguous row, and a torn append must not poison the next row."""
    def rows(self, text):
        os.makedirs(self.home, exist_ok=True)
        with open(os.path.join(self.home, 'samples.jsonl'), 'w') as handle:
            handle.write(text)

    def test_last_sample_free_skips_a_repeated_key_row(self):
        good = json.dumps({'ts': 100, 'free_bytes': 150 * GIB})
        self.rows(good + '\n' + '{"ts":110,"free_bytes":%d,"free_bytes":%d}\n' % (200 * GIB, 119 * GIB))
        self.assertEqual(lc.last_sample_free(self.home), (150 * GIB, 100))

    def test_last_sample_free_still_reads_a_clean_newest_row(self):
        self.rows(json.dumps({'ts': 100, 'free_bytes': 150 * GIB}) + '\n' + json.dumps({'ts': 110, 'free_bytes': 119 * GIB}) + '\n')
        self.assertEqual(lc.last_sample_free(self.home), (119 * GIB, 110))

    def test_last_sample_free_none_when_no_row_is_readable(self):
        self.rows('{"ts":110,"ts":111,"free_bytes":5}\nnot json\n')
        self.assertIsNone(lc.last_sample_free(self.home))

    def test_append_after_a_torn_line_keeps_the_new_row_readable(self):
        self.rows('{"ts":130,"free_by')
        lc.append_sample(self.home, {'ts': 140, 'free_bytes': 120 * GIB, 'tier': 'priority'})
        with open(os.path.join(self.home, 'samples.jsonl')) as handle:
            text = handle.read()
        guard = lc.load_empty_target_guard()
        self.assertEqual(guard.parse_sample_lines(text.splitlines()), [None, (140, 120 * GIB)])

    def test_append_to_a_clean_file_adds_no_blank_line(self):
        lc.append_sample(self.home, {'ts': 1, 'free_bytes': 1, 'tier': 'ok'}); lc.append_sample(self.home, {'ts': 2, 'free_bytes': 2, 'tier': 'ok'})
        with open(os.path.join(self.home, 'samples.jsonl')) as handle:
            self.assertEqual(len(handle.read().splitlines()), 2)


if __name__ == '__main__':
    unittest.main(verbosity=2)
