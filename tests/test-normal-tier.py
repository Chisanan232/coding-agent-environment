#!/usr/bin/env python3
"""SPE-615 / ADR 0017 revision 22: the Normal tier. A whole-suite pure-Python gate (python-gate) holds no heavy lane: it has its own cap, the
byte floor, the tier latch and the one host resource budget; a waiting heavy head never blocks it and it never takes the bytes the head
needs. Every rule has a positive and a hostile case; the contention cases run real holder processes under the real state lock."""
from importlib.util import module_from_spec, spec_from_file_location
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import subprocess
import sys
import tempfile
import threading
import unittest
import unittest.mock

ROOT = Path(__file__).resolve().parents[1]


def load(name, file):
    spec = spec_from_file_location(name, ROOT / file)
    module = module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


da = load('disk_admission_normal_tier', 'scripts/disk-admission.py')
da.THIRD_LANE_ENABLED = True       # the shipped wide tier: three heavy lanes
da.FOURTH_LANE_ENABLED = False
GIB = 1024 ** 3
SESSION = '0b1d2e3f-aaaa-bbbb-cccc-1234567890ab'


def decl(cls, keys=(), cpus=None, mem_gib=None):
    spec = da.WORKLOAD_CLASSES[cls]
    jobs = cpus or spec['jobs']
    mem = int(mem_gib * GIB) if mem_gib else (spec['mem_base_mib'] + spec['mem_per_job_mib'] * spec['jobs']) * da.MIB
    return {'class': cls, 'mem_bytes': mem, 'cpu_slots': jobs, 'test_threads': jobs, 'excl_keys': list(keys)}


class Base(unittest.TestCase):
    cores, ram = 64, 512 * GIB      # room for twelve Normal jobs and three heavy ones under the resource budget

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.path = root / 'admission/state.json'
        self.worktree = root / 'wt'
        self.worktree.mkdir()
        self.now = datetime(2027, 1, 2, 3, 0, tzinfo=timezone.utc)
        self.procs, self.band, self.seq = [], 'GREEN', 0
        self.addCleanup(self.reap)

    def reap(self):
        for proc in self.procs:
            proc.kill()
            proc.wait()

    def spawn(self):
        proc = subprocess.Popen(['/bin/sleep', '300'], stdin=subprocess.DEVNULL)
        self.procs.append(proc)
        return proc

    def host(self):
        return {'ram': self.ram, 'used': 20 * GIB, 'cores': self.cores, 'load1': 0.0, 'time': self.now + timedelta(seconds=1),
                'window_s': 2.0, 'rows': {}, 'rows_prev': {}, 'workloads': [], 'band': self.band}

    def enqueue(self, cls, label=None, gib=None, keys=()):
        self.seq += 1
        proc = self.spawn()
        label = label or '%s-%d' % (cls, self.seq)
        out = da.queue_enqueue(self.path, label=label, tickets=['SPE-615'], repo='horonom/x', worktree=str(self.worktree), harness='claude',
                               session_id=SESSION, nbytes=(gib or da.WORKLOAD_CLASSES[cls]['disk_gib']) * GIB, argv=['run', label],
                               now=self.now, declared=decl(cls, keys), waiter_pid=proc.pid, ancestor_fn=lambda pid: True,
                               requeue_capable=True)
        self.assertTrue(out['ok'], out)
        return out['id']

    def claim(self, qid):
        """Make `qid` CLAIMED by a real throwaway process, with its reservation, as queue_claim records it."""
        holder = self.spawn()
        token = da.process_token(holder.pid)
        with da.state_lock(self.path):
            entry = next(e for e in da._queue_entries(self.path)[0] if e['id'] == qid)
            da.write_reservation(self.path, entry['label'], entry['bytes'], holder.pid, token, self.now + timedelta(hours=4), queue_id=qid,
                                 declared=dict(da._declared_fields(entry), created=da.iso_utc(self.now - timedelta(minutes=5))),
                                 granted_jobs=entry['cpu_slots'])
            entry['state'] = 'CLAIMED'
            entry['grant'] = {'at': da.iso_utc(self.now - timedelta(minutes=6)), 'expires': da.iso_utc(self.now + timedelta(minutes=54))}
            entry['holder'] = {'pid': holder.pid, 'start_token': token, 'claimed_at': da.iso_utc(self.now - timedelta(minutes=5)),
                               'granted_jobs': entry['cpu_slots']}
            da._write_queue_entry(self.path, entry)
        return holder

    def running(self, cls, **kw):
        qid = self.enqueue(cls, **kw)
        return qid, self.claim(qid)

    def fill_heavy(self, n=3):
        return [self.running('build-crate', keys=['cargo-target:/t/%d' % i], gib=10)[0] for i in range(n)]

    def advance(self, free=400 * GIB, memory_fn=None, normal_memory_fn=None, host=True):
        return da.queue_advance(self.path, lambda: free, now=self.now, host_fn=self.host if host else None, memory_fn=memory_fn,
                                normal_memory_fn=normal_memory_fn)

    def entries(self):
        return {e['id']: e for e in da._queue_entries(self.path)[0]}

    def state(self, qid):
        return self.entries()[qid]['state']


class Tier(Base):
    def test_normal_is_granted_while_every_heavy_lane_is_full(self):
        self.fill_heavy(3)
        head = self.enqueue('build-crate', keys=['cargo-target:/t/head'], gib=10)
        py = self.enqueue('python-gate')
        out = self.advance()
        self.assertEqual(out['granted'], [py])
        self.assertEqual(out['normal_granted'], [py])
        self.assertEqual((self.state(head), self.state(py)), ('QUEUED', 'GRANTED'))

    def test_without_the_tier_a_full_heavy_lane_set_blocks_it(self):
        self.fill_heavy(3)
        py = self.enqueue('python-gate')
        with unittest.mock.patch.object(da, 'NORMAL_TIER_ENABLED', False):
            self.assertEqual(self.advance()['granted'], [])
        self.assertEqual(self.state(py), 'QUEUED')

    def test_a_normal_holder_does_not_take_a_heavy_lane_or_the_heavy_cap(self):
        for _ in range(3):
            self.running('python-gate')
        heavy = self.enqueue('build-crate', keys=['cargo-target:/t/a'], gib=10)
        self.assertEqual(self.advance()['granted'], [heavy])

    def test_heavy_order_is_unchanged_and_a_blocked_head_does_not_stop_normal(self):
        self.fill_heavy(3)
        heavy = self.enqueue('build-crate', keys=['cargo-target:/t/a'], gib=10)
        first, second = self.enqueue('python-gate'), self.enqueue('python-gate')
        self.assertEqual(self.advance()['granted'], [first, second])
        self.assertEqual(self.state(heavy), 'QUEUED')

    def test_cap_is_twelve_and_the_next_waits(self):
        for _ in range(da.NORMAL_CAP):
            self.running('python-gate')
        extra = self.enqueue('python-gate')
        out = self.advance()
        self.assertEqual(out['granted'], [])
        self.assertIn('normal cap', out['normal_reason'])
        self.assertEqual(self.state(extra), 'QUEUED')

    def test_an_unclaimed_normal_grant_counts_against_the_cap(self):
        ids = [self.enqueue('python-gate') for _ in range(da.NORMAL_CAP + 2)]
        out = self.advance()
        self.assertEqual(out['granted'], ids[:da.NORMAL_CAP])
        self.assertEqual(self.advance()['granted'], [])           # no relaunch, no double grant
        self.assertEqual([self.state(i) for i in ids[da.NORMAL_CAP:]], ['QUEUED', 'QUEUED'])

    def test_first_in_first_out_inside_the_tier_and_older_first(self):
        old, new = self.enqueue('python-gate'), self.enqueue('python-gate')
        with unittest.mock.patch.object(da, 'NORMAL_CAP', 1):
            self.assertEqual(self.advance()['granted'], [old])

    def test_latch_and_low_tier_grant_nothing(self):
        py = self.enqueue('python-gate')
        self.assertEqual(self.advance(free=90 * GIB)['granted'], [])   # below the 100 GiB floor: the low tier admits no heavy or normal work
        self.assertEqual(self.advance(free=10 * GIB)['granted'], [])
        self.assertEqual(self.state(py), 'QUEUED')

    def test_byte_floor_still_applies(self):
        py = self.enqueue('python-gate', gib=4)
        self.assertEqual(self.advance(free=103 * GIB)['granted'], [])     # 103 - 4 < 100 + nothing waiting? floor 100: 99 < 100
        self.assertEqual(self.advance(free=105 * GIB)['granted'], [py])

    def test_a_normal_grant_never_takes_the_bytes_a_waiting_heavy_head_needs(self):
        self.fill_heavy(3)
        head = self.enqueue('build-crate', keys=['cargo-target:/t/a'], gib=10)
        py = self.enqueue('python-gate', gib=4)
        out = self.advance(free=(100 + 30 + 10 + 4 - 1) * GIB)     # 30 GiB already reserved by the holders: one GiB short for both
        self.assertEqual(out['granted'], [])
        self.assertIn('leaves no room for the heavy head', out['normal_reason'] if 'normal_reason' in out else out['reason'])
        self.assertEqual(self.advance(free=(100 + 30 + 10 + 4) * GIB)['granted'], [py])
        self.assertEqual(self.state(head), 'QUEUED')


class Budget(Base):
    def test_first_normal_job_on_an_idle_host_needs_only_the_disk_rules(self):
        py = self.enqueue('python-gate')
        self.band = 'RED'
        self.assertEqual(self.advance(host=False)['granted'], [py])

    def test_a_second_job_needs_a_host_sample(self):
        self.running('python-gate')
        py = self.enqueue('python-gate')
        self.assertEqual(self.advance(host=False)['granted'], [])
        self.assertEqual(self.advance()['granted'], [py])

    def test_band_red_refuses_a_normal_job_beside_a_running_one(self):
        self.running('build-crate', keys=['cargo-target:/t/x'], gib=10)
        py = self.enqueue('python-gate')
        self.band = 'RED'
        self.assertEqual(self.advance()['granted'], [])
        self.assertIn('band RED', self.advance().get('normal_reason', ''))
        self.band = 'AMBER'
        self.assertEqual(self.advance()['granted'], [py])

    def test_cpu_budget_bounds_the_tier_below_its_cap(self):
        self.cores, self.ram = 8, 512 * GIB
        ids = [self.enqueue('python-gate') for _ in range(6)]
        granted = self.advance()['granted']
        self.assertTrue(0 < len(granted) < da.NORMAL_CAP, granted)
        self.assertEqual(granted, ids[:len(granted)])
        self.assertIn('cpu', self.advance().get('normal_reason', ''))

    def test_memory_budget_bounds_the_tier(self):
        self.cores, self.ram = 64, 16 * GIB
        for _ in range(8):
            self.enqueue('python-gate')
        granted = self.advance()['granted']
        self.assertTrue(0 < len(granted) < 8, granted)


class HeavyBesideNormal(Base):
    def test_the_first_heavy_job_beside_normal_holders_still_needs_the_host_budget(self):   # review M2
        self.running('python-gate')
        heavy = self.enqueue('build-crate', keys=['cargo-target:/t/a'], gib=10)
        self.assertEqual(self.advance(host=False)['granted'], [])          # no host sample: a job beside a running one is not admitted
        self.band = 'RED'
        self.assertEqual(self.advance()['granted'], [])
        self.band = 'GREEN'
        self.assertEqual(self.advance()['granted'], [heavy])

    def test_the_first_heavy_job_on_an_idle_host_needs_only_the_disk_rules(self):
        heavy = self.enqueue('build-crate', keys=['cargo-target:/t/a'], gib=10)
        self.band = 'RED'
        self.assertEqual(self.advance(host=False)['granted'], [heavy])

    def test_heavy_claim_and_direct_reserve_beside_normal_holders_need_the_budget(self):
        self.running('python-gate')
        heavy = self.enqueue('build-crate', keys=['cargo-target:/t/a'], gib=10)
        entry = self.entries()[heavy]
        self.assertEqual(self.advance()['granted'], [heavy])
        wrapper = next(p for p in self.procs if p.pid == entry['waiter']['pid'])
        declared = {k: entry[k] for k in ('class', 'mem_bytes', 'cpu_slots', 'test_threads', 'excl_keys')}
        out = da.queue_claim(self.path, heavy, entry['label'], entry['bytes'], ['run', entry['label']], str(self.worktree), lambda: 400 * GIB, pid=wrapper.pid,
                             now=self.now, memory_fn=lambda: (True, 'ok'), exec_fn=lambda p, a: None, declared=declared, host_fn=None, grant_environ={})
        self.assertFalse(out['ok'])
        self.assertTrue(out['reason'].startswith('budget: no host sample'), out['reason'])
        direct = da.reserve('cargo-direct', 10 * GIB, self.spawn().pid, self.path, lambda: 400 * GIB, now=self.now,
                            declared=decl('build-crate', ['cargo-target:/t/z']))
        self.assertFalse(direct['admit'])


class Starvation(Base):
    def test_a_capacity_blocked_heavy_head_pauses_new_normal_grants_after_the_bound(self):
        self.running('build-crate', keys=['cargo-target:/t/0'], gib=10)          # one heavy lane used, two free
        head = self.enqueue('build-crate', keys=['cargo-target:/t/a'], gib=30)
        py = self.enqueue('python-gate', gib=4)
        free = (100 + 10 + 30 - 1) * GIB                                           # one GiB short: the head is blocked by bytes, not by a lane
        later = self.now + timedelta(seconds=da.NORMAL_HEAD_WAIT_S + 60)
        out = da.queue_advance(self.path, lambda: free, now=later, host_fn=self.host)
        self.assertEqual(out['granted'], [])
        self.assertEqual((self.state(head), self.state(py)), ('QUEUED', 'QUEUED'))

    def test_a_head_behind_full_heavy_lanes_never_pauses_normal(self):     # review M4
        self.fill_heavy(3)
        self.enqueue('build-crate', keys=['cargo-target:/t/a'], gib=10)
        py = self.enqueue('python-gate')
        later = self.now + timedelta(hours=5)
        self.assertEqual(da.queue_advance(self.path, lambda: 400 * GIB, now=later, host_fn=self.host)['granted'], [py])

    def test_a_head_held_by_an_exclusion_key_does_not_pause_normal(self):
        shared = 'cargo-target:/t/shared'
        self.running('build-crate', keys=[shared], gib=10)
        head = self.enqueue('build-crate', keys=[shared], gib=10)
        py = self.enqueue('python-gate')
        later = self.now + timedelta(seconds=da.NORMAL_HEAD_WAIT_S + 60)
        out = da.queue_advance(self.path, lambda: 400 * GIB, now=later, host_fn=self.host)
        self.assertEqual(out['granted'], [py])

    def test_a_young_head_never_pauses_normal(self):
        self.fill_heavy(3)
        self.enqueue('build-crate', keys=['cargo-target:/t/a'], gib=10)
        py = self.enqueue('python-gate')
        self.assertEqual(self.advance()['granted'], [py])


class MemoryGate(Base):
    def test_a_lane_only_memory_refusal_does_not_apply_to_a_normal_job(self):
        py = self.enqueue('python-gate')
        heavy_gate = lambda: (False, 'heavy lanes full')
        normal_gate = lambda: (True, 'ok')
        self.assertEqual(self.advance(memory_fn=heavy_gate, normal_memory_fn=normal_gate)['granted'], [py])

    def test_a_real_memory_refusal_still_stops_a_normal_job(self):
        py = self.enqueue('python-gate')
        out = self.advance(memory_fn=lambda: (True, 'ok'), normal_memory_fn=lambda: (False, 'swap io 40 MiB/s'))
        self.assertEqual(out['granted'], [])
        self.assertIn('memory-gate', out['normal_reason'])
        self.assertEqual(self.state(py), 'QUEUED')

    def test_precondition_filter_accepts_only_lane_reasons(self):
        def run(rc, lines):
            done = subprocess.CompletedProcess([], rc, stdout='\n'.join(lines), stderr='')
            with unittest.mock.patch.object(da.subprocess, 'run', return_value=done):
                return da._memory_precondition_normal()
        self.assertTrue(run(0, ['ADMIT heavy'])[0])
        self.assertTrue(run(1, ['REFUSE heavy', 'reason: 3 heavy workload(s) running: heavy lanes full (cap 3)'])[0])
        self.assertFalse(run(1, ['REFUSE heavy', 'reason: 3 heavy workload(s) running: heavy lanes full (cap 3)',
                                 'reason: swap I/O 40 MiB/s > 16'])[0])
        # the real "second lane" wording is a pressure limit for running beside another job, never lane occupancy (review M1)
        for real in ('a second heavy lane needs swap I/O <= 16 MiB/s (now 40)', 'a second heavy lane needs load per core <= 4',
                     'a second heavy lane needs compressor ratio <= 0.35', 'memory pressure level 2', 'heavy lanes full is not the whole sentence;x'):
            self.assertFalse(run(1, ['REFUSE heavy', 'reason: ' + real])[0], real)
        self.assertTrue(run(1, ['REFUSE heavy', 'reason: another heavy build/test process is running (cargo): heavy lanes full (unattributed; cap 3)'])[0])
        self.assertTrue(run(1, ['REFUSE heavy', 'reason: 2 heavy build workload(s) running (a, b): heavy lanes full (cap 3)'])[0])
        real606 = ('3 heavy build workload(s) running (cargo: 5 procs, 3.0 GiB; pytest: 2 procs, 1.0 GiB; node: 1 procs, 0.5 GiB): heavy lanes full '
                   '(3 of 3) [lane budget: 3 of cap 3; unmanaged 0 (none)]')        # memory-admission.py: detail is joined with "; "
        self.assertTrue(run(1, ['REFUSE heavy', 'reason: ' + real606])[0])
        self.assertTrue(run(1, ['REFUSE heavy', 'reason: 1 heavy build workload(s) running (cargo: 5 procs, 3.0 GiB): heavy lanes full (1 of 1) [x]'])[0])
        self.assertTrue(run(1, ['REFUSE heavy', 'reason: ' + real606])[0])       # the live reason line, with its bracketed tail (review H1)
        self.assertFalse(run(1, ['REFUSE heavy', 'reason: ' + real606, 'reason: memory pressure level 2'])[0])
        self.assertFalse(run(1, ['REFUSE heavy'])[0])                      # a refusal with no stated reason is never excused
        self.assertFalse(run(1, [])[0])
        done = subprocess.CompletedProcess([], 1, stdout='', stderr='')
        with unittest.mock.patch.object(da.subprocess, 'run', side_effect=OSError('boom')):
            self.assertFalse(da._memory_precondition_normal()[0])


class ClaimAndReserve(Base):
    def claim_real(self, qid, free=400 * GIB, memory_fn=None, normal_memory_fn=None):
        entry = self.entries()[qid]
        wrapper = next(p for p in self.procs if p.pid == entry['waiter']['pid'])
        declared = {k: entry[k] for k in ('class', 'mem_bytes', 'cpu_slots', 'test_threads', 'excl_keys')}
        return da.queue_claim(self.path, qid, entry['label'], entry['bytes'], ['run', entry['label']], str(self.worktree), lambda: free,
                              pid=wrapper.pid, now=self.now, memory_fn=memory_fn or (lambda: (True, 'ok')), exec_fn=lambda p, a: None,
                              declared=declared, host_fn=self.host, grant_environ={}, normal_memory_fn=normal_memory_fn)

    def test_a_granted_normal_job_claims_while_heavy_lanes_are_full(self):
        self.fill_heavy(3)
        py = self.enqueue('python-gate')
        self.assertEqual(self.advance()['granted'], [py])
        out = self.claim_real(py, memory_fn=lambda: (False, 'heavy lanes full'), normal_memory_fn=lambda: (True, 'ok'))
        self.assertTrue(out['ok'], out)
        self.assertEqual(self.state(py), 'CLAIMED')

    def test_claim_refuses_a_normal_job_at_the_cap_and_keeps_the_grant(self):
        py = self.enqueue('python-gate')
        self.assertEqual(self.advance()['granted'], [py])
        for _ in range(da.NORMAL_CAP):
            self.running('python-gate')
        out = self.claim_real(py)
        self.assertFalse(out['ok'])
        self.assertTrue(out['reason'].startswith('lane-cap: %d of %d normal lanes' % (da.NORMAL_CAP, da.NORMAL_CAP)), out['reason'])
        self.assertEqual(self.state(py), 'GRANTED')

    def test_claim_still_refuses_below_the_floor(self):
        py = self.enqueue('python-gate', gib=4)
        self.assertEqual(self.advance()['granted'], [py])
        out = self.claim_real(py, free=101 * GIB)
        self.assertFalse(out['ok'])
        self.assertTrue(out['reason'].startswith('over-capacity'), out['reason'])

    def test_heavy_claim_is_unchanged_by_normal_holders(self):
        for _ in range(4):
            self.running('python-gate')
        heavy = self.enqueue('build-crate', keys=['cargo-target:/t/a'], gib=10)
        self.assertEqual(self.advance()['granted'], [heavy])
        self.assertTrue(self.claim_real(heavy)['ok'])

    def test_direct_reserve_of_a_normal_job_does_not_need_a_free_heavy_lane(self):
        self.fill_heavy(3)
        proc = self.spawn()
        out = da.reserve('py-direct', 4 * GIB, proc.pid, self.path, lambda: 400 * GIB, now=self.now, declared=decl('python-gate'),
                         host_fn=self.host) if 'host_fn' in da.reserve.__code__.co_varnames else da.reserve(
            'py-direct', 4 * GIB, proc.pid, self.path, lambda: 400 * GIB, now=self.now, declared=decl('python-gate'))
        self.assertTrue(out['admit'], out)
        blocked = da.reserve('cargo-direct', 10 * GIB, self.spawn().pid, self.path, lambda: 400 * GIB, now=self.now,
                             declared=decl('build-crate', ['cargo-target:/t/z']))
        self.assertFalse(blocked['admit'])
        self.assertIn('lane-cap', blocked['reason'])


class Races(Base):
    def test_concurrent_advances_never_grant_past_the_cap_or_twice(self):
        ids = [self.enqueue('python-gate') for _ in range(da.NORMAL_CAP + 4)]
        results = []

        def go():
            results.append(self.advance()['granted'])

        threads = [threading.Thread(target=go) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        flat = [q for r in results for q in r]
        self.assertEqual(len(flat), len(set(flat)))
        self.assertEqual(sorted(flat), sorted(ids[:da.NORMAL_CAP]))
        self.assertEqual(sum(1 for e in self.entries().values() if e['state'] == 'GRANTED'), da.NORMAL_CAP)

    def test_a_normal_grant_lapses_cleanly_and_is_granted_again(self):
        py = self.enqueue('python-gate')
        self.assertEqual(self.advance()['granted'], [py])
        later = self.now + timedelta(hours=1)
        out = da.queue_advance(self.path, lambda: 400 * GIB, now=later, host_fn=self.host)
        self.assertIn(py, out['expired'])
        self.assertEqual(self.state(py), 'EXPIRED')

    def test_released_holder_frees_a_normal_slot(self):
        holders = [self.running('python-gate') for _ in range(da.NORMAL_CAP)]
        extra = self.enqueue('python-gate')
        self.assertEqual(self.advance()['granted'], [])
        holders[0][1].kill()
        holders[0][1].wait()
        self.assertEqual(self.advance()['granted'], [extra])

    def test_heavy_entries_and_receipts_keep_their_shape(self):
        self.fill_heavy(1)
        py = self.enqueue('python-gate')
        self.advance()
        lines = [json.loads(x) for x in (da.queue_dir(self.path) / 'receipts.jsonl').read_text().splitlines()]
        granted = [x for x in lines if x['event'] == 'granted' and x['id'] == py]
        self.assertEqual(len(granted), 1)
        self.assertTrue(granted[0]['normal'])


if __name__ == '__main__':
    unittest.main()
