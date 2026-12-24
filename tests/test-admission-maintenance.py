#!/usr/bin/env python3
"""The allowlisted `maintenance` workload class (SPE-217, ADR 0017 revision 17).

A job that only frees space is granted without a lane or the byte floor, only for an allowlisted exact argv with a pinned script hash
before its deadline, and only while nothing else can use its exclusion key."""
from datetime import timedelta
from importlib.util import module_from_spec, spec_from_file_location
import hashlib
import json
import os
import subprocess
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(name, file):
    spec = spec_from_file_location(name, ROOT / file)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


queue_tests = load('admission_queue_tests', 'tests/test-admission-queue.py')
da = queue_tests.da
classify_step = load('classify_step', 'scripts/classify-step.py')
GIB = 1024 ** 3
MAINT_LABEL = 'ncc-reclaim-maint'


class MaintBase(queue_tests.QueueBase):
    def setUp(self):
        super().setUp()
        root = Path(self.temp.name).resolve()
        self.home = root / 'home'
        self.target = self.home / '.cargo/shared-target'
        self.target.mkdir(parents=True)
        self.script = root / 'reclaim.py'
        self.script.write_text('print("reclaim")\n')
        self.argv = ['/usr/bin/python3', '-I', str(self.script)]
        self.spec = {'argv': self.argv, 'sha256': hashlib.sha256(self.script.read_bytes()).hexdigest(), 'target': '.cargo/shared-target',
                     'not_after': '2026-12-12T00:00:00Z', 'max_ttl_s': 3600}
        for patcher in (unittest.mock.patch.dict(da.MAINTENANCE_ALLOWLIST, {'reclaim-shared-incremental': self.spec}, clear=True),
                        unittest.mock.patch.object(da, 'account_home', lambda: self.home),
                        unittest.mock.patch.dict(da.HEAVY_LANES, {'stable': 1, 'wide': 1})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.key = da.CARGO_KEY + os.path.realpath(self.target)

    # -- declarations and entries -----------------------------------------------------------------------------------------
    def maint_declared(self, now=None, argv=None):
        declared, error = da.resolve_workload('maintenance', None, None, 1, home=self.home, argv=argv or self.argv, now=now or self.now)
        self.assertIsNone(error)
        return declared

    def maint(self, label=MAINT_LABEL, ticket='SPE-217', **extra):
        return self.enqueue(ticket, label=label, argv=extra.pop('argv', self.argv), nbytes=1, declared=self.maint_declared(), **extra)

    def build_declared(self, target=None):
        declared, error = da.resolve_workload('build-crate', None, None, None, env={'CARGO_TARGET_DIR': str(target or self.target)},
                                              home=self.home, cwd=str(self.worktree))
        self.assertIsNone(error)
        return declared

    def build(self, n, target=None):
        out = self.enqueue('HORO-%d' % n, label='build-%d' % n, argv=['cargo', 'build', 'n%d' % n], nbytes=10 * GIB,
                           declared=self.build_declared(target))
        self.assertTrue(out['ok'], out)
        return out['id']

    def spawn(self):
        proc = subprocess.Popen(['/bin/sleep', '300'], stdin=subprocess.DEVNULL)
        self.holders.append(proc)
        return proc

    def claim(self, qid, label, argv, nbytes, declared, free=400 * GIB, now=None, ttl=da.DEFAULT_TTL, memory_ok=True, proc=None):
        calls = {'memory': 0, 'exec': []}

        def memory_fn():
            calls['memory'] += 1
            return (True, 'ok') if memory_ok else (False, 'memory pressure')

        out = da.queue_claim(self.path, qid, label, nbytes, argv, str(self.worktree), lambda: free, pid=(proc or self.spawn()).pid,
                             now=now or self.now, ttl=ttl, memory_fn=memory_fn, exec_fn=lambda program, args: calls['exec'].append(program),
                             declared=declared)
        out['calls'] = calls
        return out

    def claim_build(self, qid, n, **kw):
        return self.claim(qid, 'build-%d' % n, ['cargo', 'build', 'n%d' % n], 10 * GIB, self.build_declared(), **kw)

    def claim_maint(self, qid, label=MAINT_LABEL, **kw):
        kw.setdefault('ttl', 3600)
        return self.claim(qid, label, self.argv, 1, self.maint_declared(), **kw)

    def state(self, qid):
        return self.entries()[qid]['state']

    def force_granted(self, qid):
        entry = self.entries()[qid]
        entry['state'] = 'GRANTED'
        entry['grant'] = {'at': da.iso_utc(self.now), 'expires': da.iso_utc(self.now + timedelta(minutes=10))}
        da._write_queue_entry(self.path, entry)

    def reserve_build(self, label, target=None, declared=None):
        proc = self.spawn()
        out = da.reserve(label, 10 * GIB, proc.pid, self.path, lambda: 400 * GIB, now=self.now,
                         declared=self.build_declared(target) if declared is None else declared or None)
        self.assertTrue(out['admit'], out)
        return proc


class Granting(MaintBase):
    def test_granted_behind_six_floor_blocked_builds_while_builds_stay_unchanged(self):
        builds = [self.build(n) for n in range(1, 7)]
        frozen = self.advance(free=109 * GIB)
        self.assertEqual(frozen['granted'], [], 'baseline: at 109 GiB the head is floor-blocked and the queue is frozen')
        before = {qid: self.entries()[qid] for qid in builds}
        queued = self.maint()
        self.assertTrue(queued['ok'], queued)
        out = self.advance(free=109 * GIB)
        self.assertEqual(out['granted'], [queued['id']])
        self.assertEqual(self.state(queued['id']), 'GRANTED')
        self.assertTrue(out['reason'].startswith('maintenance-drain'), out['reason'])
        self.assertEqual({qid: self.entries()[qid] for qid in builds}, before)

    def test_waits_while_a_live_reservation_holds_the_key(self):
        self.reserve_build('holder')
        qid = self.maint()['id']
        self.assertEqual(self.advance()['granted'], [])
        self.assertEqual(self.state(qid), 'QUEUED')

    def test_waits_while_a_granted_entry_holds_the_key(self):
        build = self.build(1)
        self.assertEqual(self.advance(free=400 * GIB)['granted'], [build])   # granted, not yet claimed
        qid = self.maint()['id']
        self.assertEqual(self.advance(free=400 * GIB)['granted'], [])
        self.assertEqual(self.state(qid), 'QUEUED')

    def test_waits_while_a_claimed_entry_holds_the_key(self):
        build = self.build(1)
        self.advance(free=400 * GIB)
        self.assertTrue(self.claim_build(build, 1)['ok'])
        qid = self.maint()['id']
        self.assertEqual(self.advance(free=400 * GIB)['granted'], [])
        self.assertEqual(self.state(qid), 'QUEUED')

    def test_waits_while_a_claimed_orphan_without_reservation_holds_the_key(self):
        build = self.build(1)
        self.advance(free=400 * GIB)
        self.assertTrue(self.claim_build(build, 1)['ok'])
        da.release('build-1', self.path)   # the reservation file is gone; the job still runs
        qid = self.maint()['id']
        self.assertEqual(self.advance(free=400 * GIB)['granted'], [])
        self.assertEqual(self.state(qid), 'QUEUED')

    def test_waits_while_a_classless_live_reservation_exists(self):
        self.holder('legacy-job')   # no declared class: the whole budget, use of the target unknown
        qid = self.maint()['id']
        self.assertEqual(self.advance(free=400 * GIB)['granted'], [])
        self.assertEqual(self.state(qid), 'QUEUED')

    def test_a_holder_on_another_key_does_not_block_it(self):
        other = self.home / 'other-target'
        other.mkdir()
        self.reserve_build('elsewhere', target=other)
        qid = self.maint()['id']
        self.assertEqual(self.advance()['granted'], [qid])

    def test_light_class_holder_with_no_key_does_not_block_it(self):
        light, error = da.resolve_workload('light', None, None, None, home=self.home)
        self.assertIsNone(error)
        self.reserve_build('light-gate', declared=light)
        qid = self.maint()['id']
        self.assertEqual(self.advance()['granted'], [qid])

    def test_only_one_maintenance_entry_is_granted_or_claimed_at_a_time(self):
        first = self.maint(label='maint-one', ticket='SPE-217')['id']
        second = self.maint(label='maint-two', ticket='SPE-218')['id']
        self.assertEqual(self.advance()['granted'], [first])
        self.assertEqual(self.advance()['granted'], [])
        self.assertEqual(self.state(second), 'QUEUED')
        self.assertTrue(self.claim_maint(first, label='maint-one')['ok'])
        self.assertEqual(self.advance()['granted'], [])
        self.assertEqual(self.state(second), 'QUEUED')

    def test_grant_window_is_capped_at_the_backfill_window(self):
        qid = self.maint()['id']
        self.advance()
        grant = self.entries()[qid]['grant']
        self.assertEqual((da._parse_time(grant['expires']) - da._parse_time(grant['at'])).total_seconds(), da.BACKFILL_GRANT_S)
        self.assertEqual(set(grant), {'at', 'expires'})

    def test_low_tier_is_granted_but_a_latch_refuses(self):
        da.evaluate(None, self.path, lambda: 400 * GIB, now=self.now)   # a state file that is not latched
        qid = self.maint()['id']
        self.assertEqual(self.advance(free=60 * GIB)['granted'], [qid], 'tier low has no heavy lane, yet maintenance is granted')
        da.queue_cancel(self.path, qid, now=self.now)
        latched = self.maint(label='maint-two', ticket='SPE-218')['id']
        da.evaluate(None, self.path, lambda: 10 * GIB, now=self.now)   # below 20 GiB: latched until 50 GiB
        self.assertEqual(self.advance(free=40 * GIB)['granted'], [])
        self.assertEqual(self.state(latched), 'QUEUED')

    def test_memory_gate_withholds_the_grant_and_the_probe_asks_for_it(self):
        qid = self.maint()['id']
        probe = da.queue_advance(self.path, lambda: 400 * GIB, now=self.now, memory_fn=lambda: (False, 'swap'))
        self.assertEqual(probe['granted'], [])
        self.assertIn('memory-gate', probe['reason'])
        self.assertEqual(self.state(qid), 'QUEUED')
        granted = da.queue_advance(self.path, lambda: 400 * GIB, now=self.now, memory_fn=lambda: (True, 'ok'))
        self.assertEqual(granted['granted'], [qid])


class Drain(MaintBase):
    def test_same_key_ordinary_entries_are_held_while_maintenance_waits(self):
        proc = self.reserve_build('holder')
        maint = self.maint()['id']
        older_build = self.build(1)
        out = self.advance(free=400 * GIB)
        self.assertEqual(out['granted'], [])
        self.assertTrue(out['reason'].startswith('maintenance-drain'), out['reason'])
        self.assertEqual((self.state(maint), self.state(older_build)), ('QUEUED', 'QUEUED'))
        proc.kill()
        proc.wait()
        out = self.advance(free=400 * GIB)
        self.assertEqual(out['granted'], [maint])
        self.assertEqual(self.state(older_build), 'QUEUED', 'held back while the maintenance job is granted')

    def test_same_key_ordinary_entries_are_held_while_maintenance_runs_and_cannot_claim(self):
        maint = self.maint()['id']
        build = self.build(1)
        self.assertEqual(self.advance(free=400 * GIB)['granted'], [maint])
        self.assertTrue(self.claim_maint(maint)['ok'])
        out = self.advance(free=400 * GIB)
        self.assertEqual(out['granted'], [])
        self.assertTrue(out['reason'].startswith('maintenance-drain'), out['reason'])
        self.assertEqual(self.state(build), 'QUEUED')

    def test_an_ordinary_claim_is_refused_while_maintenance_holds_the_key(self):
        maint = self.maint()['id']
        self.assertEqual(self.advance(free=400 * GIB)['granted'], [maint])
        build = self.build(1)
        self.force_granted(build)   # an ordinary grant on the same key, as from before the maintenance entry existed
        out = self.claim_build(build, 1)
        self.assertFalse(out['ok'])
        self.assertTrue(out['reason'].startswith('maintenance-hold'), out['reason'])
        self.assertEqual(self.state(build), 'GRANTED')
        self.assertEqual(out['calls']['exec'], [])
        busy = self.claim_maint(maint)
        self.assertTrue(busy['reason'].startswith('maintenance-busy'), busy['reason'])

    def test_the_drain_is_bounded_by_the_two_hour_wait_cap(self):
        proc = self.reserve_build('holder')
        maint = self.maint(wait_s=24 * 3600)['id']
        entry = self.entries()[maint]
        self.assertEqual((da._parse_time(entry['wait_expires']) - da._parse_time(entry['created'])).total_seconds(), da.MAINTENANCE_WAIT_S)
        build = self.build(1)
        self.assertTrue(self.advance(free=400 * GIB, now=self.now + timedelta(hours=1, minutes=59))['reason'].startswith('maintenance-drain'))
        proc.kill()
        proc.wait()
        later = self.now + timedelta(hours=2, minutes=1)
        out = self.advance(free=400 * GIB, now=later)
        self.assertEqual(out['expired'], [maint])
        self.assertEqual(out['granted'], [build], 'once the maintenance entry lapses the drain is over')

    def test_other_key_ordinary_entries_ahead_are_granted_in_order(self):
        other = self.home / 'other-target'
        other.mkdir()
        ahead = self.build(1, target=other)
        maint = self.maint()['id']
        out = self.advance(free=400 * GIB)
        self.assertEqual(set(out['granted']), {ahead, maint})
        self.assertEqual(out['granted'][0], maint, 'the pre-pass runs first; the ordinary entry still gets its lane in order')

    def test_a_drained_entry_does_not_freeze_other_keys_behind_it(self):
        other = self.home / 'other-target'
        other.mkdir()
        running = self.maint()['id']
        self.advance(free=400 * GIB)
        self.assertTrue(self.claim_maint(running)['ok'])   # maintenance runs: no lane, same-key entries drain
        held = self.build(1)
        free_key = self.build(2, target=other)
        later_same_key = self.build(3)
        out = self.advance(free=400 * GIB)
        self.assertEqual(out['granted'], [free_key])
        self.assertEqual((self.state(held), self.state(later_same_key)), ('QUEUED', 'QUEUED'))

    def test_later_same_key_entries_cannot_overtake_a_drained_one(self):
        self.reserve_build('holder')
        self.maint()
        first, second = self.build(1), self.build(2)
        out = self.advance(free=400 * GIB)
        self.assertEqual(out['granted'], [])
        self.assertEqual((self.state(first), self.state(second)), ('QUEUED', 'QUEUED'))


class Lanes(MaintBase):
    def test_takes_no_heavy_lane_but_is_charged_to_the_memory_budget(self):
        busy = self.home / 'busy-target'
        busy.mkdir()
        self.reserve_build('lane-holder', target=busy)   # HEAVY_LANES is 1: the only lane is taken
        qid = self.maint()['id']
        self.assertEqual(self.advance(free=400 * GIB)['granted'], [qid])
        holders = da.budget_holders([], [], list(self.entries().values()), self.now)
        row = next(h for h in holders if h['label'] == MAINT_LABEL)
        self.assertEqual((row['class'], row['mem_bytes']), ('maintenance', 512 * 1024 ** 2))
        self.assertTrue(self.claim_maint(qid)['ok'], 'claim needs no lane either')

    def test_a_maintenance_holder_does_not_use_up_the_lane_of_an_ordinary_entry(self):
        other = self.home / 'other-target'
        other.mkdir()
        maint = self.maint()['id']
        self.advance(free=400 * GIB)
        self.assertTrue(self.claim_maint(maint)['ok'])
        build = self.build(1, target=other)
        self.assertEqual(self.advance(free=400 * GIB)['granted'], [build])
        self.assertTrue(self.claim_build(build, 1)['ok'])

    def test_a_maintenance_grant_is_not_revoked_beside_an_older_floor_blocked_head(self):
        head = self.build(1, target=self.home)   # an older head on another key, refused by the byte floor
        self.assertEqual(self.advance(free=109 * GIB)['granted'], [])
        maint = self.maint()['id']
        self.assertEqual(self.advance(free=109 * GIB)['granted'], [maint])
        out = self.claim_maint(maint, free=109 * GIB)
        self.assertTrue(out['ok'], out)
        self.assertEqual((self.state(maint), self.state(head)), ('CLAIMED', 'QUEUED'))

    def test_a_waiting_maintenance_entry_is_not_the_head_an_ordinary_grant_overtakes(self):
        waiting = self.maint()
        self.assertTrue(waiting['ok'])
        build = self.build(1, target=self.home)
        entry = self.entries()[build]
        self.assertIsNone(da._overtaken_head(list(self.entries().values()), entry, self.now))


class StaleEntry(MaintBase):
    def test_a_stale_older_entry_does_not_block_a_valid_one(self):
        stale = self.maint(label='maint-stale', ticket='SPE-216')['id']
        entry = self.entries()[stale]
        entry['excl_keys'] = [da.CARGO_KEY + '/stale']
        da._write_queue_entry(self.path, entry)
        valid = self.maint(label='maint-valid', ticket='SPE-217')['id']
        self.assertEqual(self.advance()['granted'], [valid])
        self.assertEqual(self.state(stale), 'QUEUED')


class Claim(MaintBase):
    def test_claim_runs_the_memory_gate_and_a_refusal_keeps_the_grant(self):
        maint = self.maint()['id']
        self.advance()
        refused = self.claim_maint(maint, memory_ok=False)
        self.assertFalse(refused['ok'])
        self.assertIn('memory-gate', refused['reason'])
        self.assertEqual(refused['calls']['memory'], 1)
        self.assertEqual(self.state(maint), 'GRANTED')
        ok = self.claim_maint(maint)
        self.assertTrue(ok['ok'], ok)
        self.assertEqual(ok['calls']['memory'], 1)
        record = json.loads((self.path.parent / 'reservations' / (MAINT_LABEL + '.json')).read_text())
        self.assertEqual((record['class'], record['bytes']), ('maintenance', 1))

    def test_claim_rechecks_the_script_hash(self):
        maint = self.maint()['id']
        self.advance()
        declared = self.maint_declared()
        self.script.write_text('print("tampered")\n')
        out = self.claim(maint, MAINT_LABEL, self.argv, 1, declared, ttl=3600)
        self.assertFalse(out['ok'])
        self.assertTrue(out['reason'].startswith('maintenance-not-allowed'), out['reason'])
        self.assertEqual(out['calls']['exec'], [])

    def test_claim_rechecks_the_deadline(self):
        self.spec['not_after'] = da.iso_utc(self.now + timedelta(minutes=5))
        maint = self.maint()['id']
        self.advance()
        out = self.claim_maint(maint, now=self.now + timedelta(minutes=6))
        self.assertFalse(out['ok'])
        self.assertIn('ended at', out['reason'])

    def test_claim_caps_the_ttl_at_the_allowlist_limit(self):
        maint = self.maint()['id']
        self.advance()
        too_long = self.claim_maint(maint, ttl=3601)
        self.assertFalse(too_long['ok'])
        self.assertIn('allowlist limit', too_long['reason'])
        self.assertTrue(self.claim_maint(maint, ttl=3600)['ok'])

    def test_claim_requires_the_key_to_be_free_again(self):
        maint = self.maint()['id']
        self.advance()
        self.force_granted(self.build(1))   # an ordinary grant on the key made after the maintenance grant
        out = self.claim_maint(maint)
        self.assertFalse(out['ok'])
        self.assertTrue(out['reason'].startswith('maintenance-busy'), out['reason'])
        self.assertEqual(self.state(maint), 'GRANTED')

    def test_claim_on_a_latched_host_is_refused(self):
        maint = self.maint()['id']
        self.advance()
        out = self.claim_maint(maint, free=10 * GIB)
        self.assertFalse(out['ok'])
        self.assertEqual(self.state(maint), 'GRANTED')


class Allowlist(MaintBase):
    def test_enqueue_refuses_an_unlisted_argv(self):
        for argv in (['/usr/bin/python3', '-I', str(self.script), '--extra'], ['/usr/bin/python3', str(self.script)],
                     ['/bin/sh', '-c', 'rm -rf /'], ['cargo', 'clean']):
            out = self.maint(argv=argv)
            self.assertFalse(out['ok'], argv)
            self.assertIn('maintenance', out['reason'])
        self.assertEqual(self.entries(), {})

    def test_enqueue_refuses_a_script_whose_hash_differs(self):
        declared = self.maint_declared()
        self.script.write_text('print("other")\n')
        out = self.enqueue('SPE-217', label=MAINT_LABEL, argv=self.argv, nbytes=1, declared=declared)
        self.assertFalse(out['ok'])
        self.assertIn('sha256', out['reason'])
        self.assertIn('sha256', da.resolve_workload('maintenance', None, None, 1, home=self.home, argv=self.argv, now=self.now)[1])

    def test_enqueue_refuses_after_the_deadline(self):
        out = self.maint(now=da._parse_time('2026-12-12T00:00:01Z'))
        self.assertFalse(out['ok'])
        self.assertIn('ended at', out['reason'])

    def test_the_class_needs_bytes_one_and_the_allowlisted_key(self):
        declared = self.maint_declared()
        for bad in (dict(nbytes=2), dict(declared=dict(declared, excl_keys=[da.CARGO_KEY + '/somewhere/else'])),
                    dict(declared=dict(declared, excl_keys=[]))):
            args = dict(nbytes=1, declared=declared)
            args.update(bad)
            self.assertFalse(self.enqueue('SPE-217', label=MAINT_LABEL, argv=self.argv, **args)['ok'], bad)
        error = da.resolve_workload('maintenance', None, None, 2, home=self.home, argv=self.argv, now=self.now)[1]
        self.assertIn('--bytes 1', error)

    def test_the_key_comes_from_the_allowlist_not_cwd_environment_or_cargo_config(self):
        elsewhere = self.home / 'elsewhere'
        (elsewhere / '.cargo').mkdir(parents=True)
        (elsewhere / '.cargo/config.toml').write_text('[build]\ntarget-dir = "/var/other"\n')
        declared, error = da.resolve_workload('maintenance', None, None, 1, env={'CARGO_TARGET_DIR': '/var/hostile'}, home=self.home,
                                              cwd=str(elsewhere), argv=self.argv + [], now=self.now)
        self.assertIsNone(error)
        self.assertEqual(declared['excl_keys'], [self.key])

    def test_the_heavy_run_proof_wrapper_is_accepted_only_in_its_exact_shape(self):
        prefix = list(da.HEAVY_RUN_PROOF_PREFIX)
        wrapped = prefix + ['/tmp/heavy-run-abc/started'] + self.argv
        self.assertIsNone(da.resolve_workload('maintenance', None, None, 1, home=self.home, argv=wrapped, now=self.now)[1])
        for bad in (prefix + ['/tmp/x/other'] + self.argv, prefix[:2] + ['touch x && exec "$@"', 'heavy-run', '/tmp/x/started'] + self.argv,
                    prefix + ['relative/started'] + self.argv):
            self.assertIsNotNone(da.resolve_workload('maintenance', None, None, 1, home=self.home, argv=bad, now=self.now)[1], bad)

    def test_a_forged_entry_whose_key_is_not_allowlisted_is_never_granted(self):
        qid = self.maint()['id']
        entry = self.entries()[qid]
        entry['excl_keys'] = [da.CARGO_KEY + '/forged']
        da._write_queue_entry(self.path, entry)
        out = self.advance()
        self.assertEqual(out['granted'], [])
        self.assertEqual(self.state(qid), 'QUEUED')

    def test_the_shipped_allowlist_pins_the_committed_script(self):
        fresh = load('disk_admission_shipped', 'scripts/disk-admission.py')
        self.assertTrue(fresh.MAINTENANCE_ALLOWLIST)
        for ident, spec in fresh.MAINTENANCE_ALLOWLIST.items():
            self.assertEqual(spec['argv'][:2], ['/usr/bin/python3', '-I'])
            self.assertEqual(Path(spec['argv'][2]).parent, ROOT / 'scripts/maintenance')
            self.assertEqual(hashlib.sha256(Path(spec['argv'][2]).read_bytes()).hexdigest(), spec['sha256'], ident)
            self.assertEqual(spec['max_ttl_s'], 3600)

    def test_the_shipped_deps_reclaim_entry_is_exact_short_lived_and_on_the_shared_target(self):
        fresh = load('disk_admission_shipped_deps', 'scripts/disk-admission.py')
        spec = fresh.MAINTENANCE_ALLOWLIST['reclaim-shared-deps']
        script = ROOT / 'scripts/maintenance/reclaim-shared-deps.py'
        self.assertEqual(spec['argv'], ['/usr/bin/python3', '-I', str(script)])
        self.assertEqual(spec['target'], '.cargo/shared-target')
        self.assertEqual(spec['not_after'], '2026-12-27T00:00:00Z')
        ident, matched, reason = fresh.maintenance_match(spec['argv'], now=da._parse_time('2026-12-11T00:00:00Z'))
        self.assertEqual((ident, reason), ('reclaim-shared-deps', None), reason)
        self.assertIsNone(fresh.maintenance_match(spec['argv'] + ['--dry-run'], now=da._parse_time('2026-12-11T00:00:00Z'))[0])
        self.assertIsNone(fresh.maintenance_match(spec['argv'], now=da._parse_time('2026-12-27T00:00:01Z'))[0])

    def test_the_shipped_deps_reclaim_entry_refuses_a_script_whose_hash_differs(self):
        fresh = load('disk_admission_shipped_deps2', 'scripts/disk-admission.py')
        spec = dict(fresh.MAINTENANCE_ALLOWLIST['reclaim-shared-deps'], sha256='0' * 64)
        with unittest.mock.patch.dict(fresh.MAINTENANCE_ALLOWLIST, {'reclaim-shared-deps': spec}):
            ident, _, reason = fresh.maintenance_match(spec['argv'], now=da._parse_time('2026-12-11T00:00:00Z'))
        self.assertIsNone(ident)
        self.assertIn('sha256', reason)

    def test_the_deps_script_pins_the_machinery_the_allowlist_does_not_cover(self):
        script = (ROOT / 'scripts/maintenance/reclaim-shared-deps.py').read_text()
        pinned = hashlib.sha256((ROOT / 'scripts/cargo-deps-reclaim.py').read_bytes()).hexdigest()
        self.assertIn("MACHINERY_SHA256 = '%s'" % pinned, script)


class DirectUse(MaintBase):
    def test_a_direct_reservation_is_refused(self):
        out = da.reserve(MAINT_LABEL, 1, os.getpid(), self.path, lambda: 400 * GIB, now=self.now, declared=self.maint_declared())
        self.assertFalse(out['admit'])
        self.assertIn('maintenance-queue-only', out['reason'])
        self.assertFalse((self.path.parent / 'reservations').exists() and list((self.path.parent / 'reservations').glob('*.json')))

    def test_the_run_command_without_a_queue_id_refuses_the_class(self):
        code = da.main(['run', '--bytes', '1', '--label', MAINT_LABEL, '--class', 'maintenance', '--'] + self.argv,
                       free_fn=lambda: 400 * GIB, state_path=self.path)
        self.assertEqual(code, da.REFUSED_EXIT)

    def test_the_reserve_command_refuses_the_class_too(self):
        code = da.main(['reserve', '--bytes', '1', '--pid', str(os.getpid()), '--label', MAINT_LABEL, '--class', 'maintenance'],
                       free_fn=lambda: 400 * GIB, state_path=self.path)
        self.assertEqual(code, da.REFUSED_EXIT)


class Compatibility(MaintBase):
    def test_an_older_reader_accepts_the_entry_and_it_has_no_new_fields(self):
        maint = self.maint()['id']
        build = self.build(1)
        entries = self.entries()
        self.assertEqual(set(entries[maint]), set(entries[build]))
        self.assertEqual(entries[maint]['bytes'], 1)
        path = self.path.parent / 'queue' / (maint + '.json')
        self.assertEqual(da._read_queue_entry(path)['class'], 'maintenance')
        self.assertTrue(set(entries[maint]) - {'version'} <= set(entries[build]))
        self.assertEqual(da.WORKLOAD_FIELDS, ('class', 'mem_bytes', 'cpu_slots', 'test_threads', 'excl_keys', 'created', 'owner',
                                                 'floor_proof', 'ext_target', 'ext_uuid'))   # floor_proof: ADR 0017 revision 20; ext_*: opt-in external-target record, absent on every legacy and maintenance entry (an older reader ignores them, tests/test-external-split-e2e.py)

    def test_the_cli_advance_treats_a_drain_as_a_normal_outcome(self):
        self.reserve_build('holder')
        self.maint()
        self.build(1)
        code_out = {}
        import contextlib
        import io
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code_out['code'] = da.main(['queue', 'advance'], free_fn=lambda: 400 * GIB, state_path=self.path)
        self.assertEqual(code_out['code'], 0, buffer.getvalue())

    def test_auto_classification_never_yields_maintenance(self):
        for argv in (self.argv, ['python3', '-I', 'scripts/maintenance/reclaim-shared-incremental.py'],
                     ['/usr/bin/python3', '-I', 'reclaim-shared-incremental.py'], ['disk-admission.py', 'run', '--class', 'maintenance'],
                     ['cargo', 'clean'], ['rm', '-rf', str(self.target / 'debug/incremental')], ['heavy-run', '--class', 'maintenance']):
            verdict = classify_step.classify(argv)
            self.assertNotEqual(verdict.get('class'), 'maintenance', argv)
        self.assertNotIn('maintenance', (ROOT / 'scripts/classify-step.py').read_text())


if __name__ == '__main__':
    unittest.main()
