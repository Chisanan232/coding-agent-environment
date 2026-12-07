#!/usr/bin/env python3
"""Heavy-lane queue (SPE-111 PR2): durable entries, FIFO grant, non-preemptive lanes, no double booking."""
from importlib.util import module_from_spec, spec_from_file_location
from datetime import datetime, timedelta, timezone
import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = spec_from_file_location('disk_admission', ROOT / 'scripts/disk-admission.py')
da = module_from_spec(spec)
spec.loader.exec_module(da)
# These tests pin the two-lane mechanics (cap 2 at the wide tier); the shipped third-lane value is asserted in test-shadow-budget.
da.THIRD_LANE_ENABLED = False
GIB = 1024 ** 3
SECRET_ARG = 'sk-test-ARGV-SECRET-0123456789'


class QueueBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.path = root / 'admission/state.json'
        self.now = datetime(2026, 10, 30, 3, 0, tzinfo=timezone.utc)
        self.worktree = root / 'wt'
        self.worktree.mkdir()
        self.holders = []
        self.addCleanup(self.stop_holders)

    def stop_holders(self):
        for proc in self.holders:
            proc.kill()
            proc.wait()

    def holder(self, label, hours=1):
        """A real process that holds the heavy lane through a real reservation."""
        proc = subprocess.Popen(['/bin/sleep', '300'], stdin=subprocess.DEVNULL)
        self.holders.append(proc)
        result = da.reserve(label, 10 * GIB, proc.pid, self.path, lambda: 400 * GIB, now=self.now,
                            ttl=int(hours * 3600) if hours > 0 else 3600)
        self.assertTrue(result['admit'], result)
        return proc

    def enqueue(self, ticket='HORO-2070', label=None, argv=None, **extra):
        args = dict(label=label or 'nda-' + ticket.lower(), tickets=[ticket], repo='horonom/nda', worktree=str(self.worktree),
                    harness='codex', session_id='0b1d2e3f-aaaa-bbbb-cccc-1234567890ab', nbytes=20 * GIB,
                    argv=['cargo', 'nextest', 'run', '--token', SECRET_ARG] if argv is None else argv, now=self.now)
        args.update(extra)
        return da.queue_enqueue(self.path, **args)

    def advance(self, free=400 * GIB, now=None):
        return da.queue_advance(self.path, lambda: free, now=now or self.now)

    def entries(self):
        return {e['id']: e for e in da.queue_status(self.path, now=self.now)['entries']}

    def states(self):
        return [e['state'] for e in sorted(self.entries().values(), key=lambda e: e['seq'])]


class Enqueue(QueueBase):
    def test_entry_is_durable_private_and_identified(self):
        out = self.enqueue()
        self.assertTrue(out['ok'], out)
        entry = self.entries()[out['id']]
        self.assertEqual((entry['state'], entry['seq'], entry['harness'], entry['tickets']), ('QUEUED', 1, 'codex', ['HORO-2070']))
        self.assertEqual(entry['owner_uid'], os.getuid())
        self.assertEqual(entry['worktree'], str(self.worktree))
        self.assertEqual(len(entry['fingerprint']), 64)
        files = list((self.path.parent / 'queue').glob('q*.json'))
        self.assertEqual(len(files), 1)
        self.assertEqual(stat.S_IMODE(files[0].stat().st_mode), 0o600)

    def test_argv_is_never_stored_anywhere(self):
        self.enqueue()
        self.advance()
        for path in (self.path.parent).rglob('*'):
            if path.is_file():
                self.assertNotIn(SECRET_ARG, path.read_text(errors='replace'), str(path))

    def test_live_fingerprint_is_idempotent_and_released_needs_again(self):
        first = self.enqueue()
        again = self.enqueue()
        self.assertEqual((again['ok'], again['id']), (True, first['id']))
        self.assertEqual(len(self.entries()), 1)
        da.queue_cancel(self.path, first['id'], now=self.now)
        refused = self.enqueue()
        self.assertFalse(refused['ok'])
        self.assertIn('--again', refused['reason'])
        self.assertTrue(self.enqueue(again=True)['ok'])

    def test_bad_requests_are_refused(self):
        for bad in (dict(label='bad label!'), dict(tickets=['x y']), dict(tickets=[]), dict(harness='tmux'),
                    dict(session_id='x'), dict(nbytes=0), dict(worktree='/does/not/exist'), dict(argv=[]),
                    dict(worktree='relative/path')):
            self.assertFalse(self.enqueue(**bad)['ok'], bad)
        self.assertEqual(self.entries(), {})


class Grant(QueueBase):
    def test_fifo_and_one_grant_per_lane(self):
        a, b = self.enqueue('HORO-2070'), self.enqueue('HORO-2071')
        out = self.advance()
        self.assertEqual(out['granted'], [a['id']])
        self.assertEqual(self.states(), ['GRANTED', 'QUEUED'])
        self.assertEqual(self.advance()['granted'], [])  # an unclaimed grant occupies the lane
        self.assertEqual(self.states(), ['GRANTED', 'QUEUED'])
        self.assertTrue((self.path.parent / 'queue/granted' / a['id']).exists())
        self.assertFalse((self.path.parent / 'queue/granted' / b['id']).exists())

    def test_live_holder_blocks_then_release_grants_without_preempting(self):
        libra = self.holder('libra-c1-fullgate')
        a = self.enqueue()
        self.assertEqual(self.advance()['granted'], [])
        self.assertEqual(self.states(), ['QUEUED'])
        self.assertIsNone(libra.poll(), 'queue code must never touch the holder')
        libra.kill()
        libra.wait()
        self.assertEqual(self.advance()['granted'], [a['id']])

    def test_past_ttl_holder_still_blocks_the_grant(self):
        self.holder('libra-c1-fullgate')
        self.enqueue()
        later = self.now + timedelta(hours=9)
        self.assertEqual(self.advance(now=later)['granted'], [])

    def test_tier_without_heavy_lane_marks_first_in_line_eligible_only(self):
        self.enqueue('HORO-2070')
        self.enqueue('HORO-2071')
        out = self.advance(free=50 * GIB)
        self.assertEqual((out['granted'], self.states()), ([], ['ELIGIBLE', 'QUEUED']))

    def test_emergency_tier_grants_nothing(self):
        self.enqueue()
        out = self.advance(free=5 * GIB)
        self.assertEqual((out['granted'], self.states()), ([], ['ELIGIBLE']))

    def test_lapsed_grant_expires_and_passes_to_next(self):
        a, b = self.enqueue('HORO-2070'), self.enqueue('HORO-2071')
        self.advance()
        later = self.now + timedelta(hours=2)
        out = self.advance(now=later)
        self.assertEqual(out['expired'], [a['id']])
        self.assertEqual(out['granted'], [b['id']])
        self.assertEqual(self.states(), ['EXPIRED', 'GRANTED'])
        self.assertFalse((self.path.parent / 'queue/granted' / a['id']).exists())

    def test_wait_limit_expires_a_queued_entry(self):
        self.holder('libra-c1-fullgate')
        a = self.enqueue(wait_s=3600)
        out = self.advance(now=self.now + timedelta(hours=2))
        self.assertEqual(out['expired'], [a['id']])

    def test_cancel_frees_a_unclaimed_grant_for_the_next_entry(self):
        a, b = self.enqueue('HORO-2070'), self.enqueue('HORO-2071')
        self.advance()
        self.assertTrue(da.queue_cancel(self.path, a['id'], now=self.now)['ok'])
        self.assertEqual(self.advance()['granted'], [b['id']])
        self.assertFalse((self.path.parent / 'queue/granted' / a['id']).exists())
        self.assertFalse(da.queue_cancel(self.path, 'q999999', now=self.now)['ok'])


class GrantNeedsMemory(QueueBase):
    """A grant is only worth making when the claim that follows can pass the memory gate (SPE-175)."""

    def advance_with(self, memory_fn, free=400 * GIB, now=None):
        return da.queue_advance(self.path, lambda: free, now=now or self.now, memory_fn=memory_fn)

    def test_refusal_grants_nothing_and_keeps_fifo(self):
        a, b = self.enqueue('HORO-2070'), self.enqueue('HORO-2071')
        out = self.advance_with(lambda: (False, 'REFUSE heavy | hysteresis: recovering (0/3)'))
        self.assertEqual(out['granted'], [])
        self.assertTrue(out['reason'].startswith('memory-gate: '), out)
        self.assertEqual(self.states(), ['QUEUED', 'QUEUED'])
        self.assertFalse((self.path.parent / 'queue/granted' / a['id']).exists())
        out = self.advance_with(lambda: (True, 'ADMIT'))
        self.assertEqual(out['granted'], [a['id']])     # the head, never the later entry
        self.assertEqual(self.states(), ['GRANTED', 'QUEUED'])
        self.assertNotIn(b['id'], out['granted'])

    def test_admission_grants_like_before_and_asks_the_gate_once(self):
        a = self.enqueue('HORO-2070')
        calls = []
        out = self.advance_with(lambda: calls.append(1) or (True, 'ADMIT'))
        self.assertEqual((out['granted'], len(calls)), ([a['id']], 1))

    def test_gate_is_not_asked_when_no_grant_is_possible(self):
        self.enqueue('HORO-2070')
        calls = []
        out = self.advance_with(lambda: calls.append(1) or (True, 'ADMIT'), free=110 * GIB)   # 20 GiB request would break the 100 GiB floor
        self.assertEqual((out['granted'], calls), ([], []))
        self.assertEqual(self.states(), ['QUEUED'])
        self.assertEqual(self.advance_with(lambda: calls.append(1) or (True, 'ADMIT'), free=5 * GIB)['granted'], [])
        self.assertEqual(calls, [])                      # emergency tier: still no gate call

    def test_refusal_still_expires_a_lapsed_grant_and_does_not_hand_its_lane_on(self):
        a, b = self.enqueue('HORO-2070'), self.enqueue('HORO-2071')
        self.advance()
        out = self.advance_with(lambda: (False, 'REFUSE'), now=self.now + timedelta(hours=2))
        self.assertEqual((out['expired'], out['granted']), ([a['id']], []))
        self.assertEqual(self.states(), ['EXPIRED', 'QUEUED'])

    def test_the_two_passes_write_one_shadow_budget_receipt_per_decision(self):
        host = {'ram': 128 * GIB, 'used': 20 * GIB, 'cores': 16, 'load1': 0.0, 'time': self.now, 'window_s': 2.0, 'rows': {},
                'rows_prev': {}, 'workloads': [], 'band': 'GREEN'}

        def budget_receipts():
            lines = (self.path.parent / 'queue/receipts.jsonl').read_text().splitlines()
            return len([line for line in lines if '"shadow-budget"' in line])

        def advance_once(memory_fn):
            self.path = Path(self.temp.name).resolve() / ('state-%s/admission/state.json' % ('memory' if memory_fn else 'library'))
            self.enqueue('HORO-2070')
            da.queue_advance(self.path, lambda: 400 * GIB, now=self.now, host_fn=lambda: host, memory_fn=memory_fn)
            return budget_receipts()

        library = advance_once(None)
        self.assertGreaterEqual(library, 1)
        self.assertEqual(advance_once(lambda: (True, 'ADMIT')), library)        # one receipt per decision, same as without the gate
        self.assertEqual(advance_once(lambda: (False, 'REFUSE')), library)

    def test_no_memory_fn_keeps_the_library_behaviour(self):
        a = self.enqueue('HORO-2070')
        self.assertEqual(self.advance()['granted'], [a['id']])


class GrantStamp(QueueBase):
    """Every grant names the runner that made it and whether the memory gate vouched for it (SPE-176: outdated-caller detection)."""

    def advance_with(self, memory_fn):
        return da.queue_advance(self.path, lambda: 400 * GIB, now=self.now, memory_fn=memory_fn)

    def grant_of(self, entry):
        return next(e for e in da._queue_entries(self.path)[0] if e['id'] == entry['id'])['grant']

    def granted_receipt(self):
        lines = [json.loads(l) for l in (self.path.parent / 'queue/receipts.jsonl').read_text().splitlines()]
        return [l for l in lines if l.get('event') == 'granted'][0]

    def test_the_grant_object_stays_exactly_at_and_expires(self):
        # A hand-off consumer validates the grant as a closed key set; two extra keys made the HORO-2139 executor refuse it (2026-11-19).
        a = self.enqueue('HORO-2070')
        self.advance_with(lambda: (True, 'ADMIT'))
        self.assertEqual(set(self.grant_of(a)), {'at', 'expires'})
        self.advance()      # also without the memory gate
        self.assertEqual(set(self.grant_of(a)), {'at', 'expires'})

    def test_the_runner_and_memory_gate_stamp_goes_in_the_granted_receipt(self):
        self.enqueue('HORO-2070')
        self.advance_with(lambda: (True, 'ADMIT'))
        receipt = self.granted_receipt()
        self.assertEqual(receipt['runner']['protocol'], da.RUNNER_PROTOCOL)
        self.assertEqual(receipt['runner']['checkout'], Path(da.__file__).resolve().parent.parent.name)
        self.assertEqual(receipt['memory_gate'], 'admitted')

    def test_a_library_grant_without_a_gate_says_so_in_the_receipt(self):
        self.enqueue('HORO-2070')
        self.advance()
        self.assertEqual(self.granted_receipt()['memory_gate'], 'not-asked')


class HandoffWindow(QueueBase):
    """SPE-176 / ADR 0019: an entry without a declared waiter is a manual hand-off with a bounded 20 minute grant window."""

    def waiter_entry(self, ticket):
        proc = subprocess.Popen(['/bin/sleep', '300'], stdin=subprocess.DEVNULL)
        self.holders.append(proc)
        qid = self.enqueue(ticket=ticket, waiter_pid=proc.pid, ancestor_fn=lambda pid: True)['id']
        return qid

    def grant(self, qid):
        return next(e for e in da._queue_entries(self.path)[0] if e['id'] == qid)['grant']

    def seconds(self, qid):
        grant = self.grant(qid)
        return (da._parse_time(grant['expires']) - da._parse_time(grant['at'])).total_seconds()

    def test_handoff_entry_gets_the_bounded_window_and_expires_then(self):
        a = self.enqueue('HORO-2070')
        self.advance()
        self.assertEqual(da.HANDOFF_GRANT_S, 1200)
        self.assertEqual(self.seconds(a['id']), 1200)
        receipt = [json.loads(l) for l in (self.path.parent / 'queue/receipts.jsonl').read_text().splitlines()]
        granted = [r for r in receipt if r.get('event') == 'granted'][0]
        self.assertEqual(granted['expires'], self.grant(a['id'])['expires'])
        marker = json.loads((self.path.parent / 'queue/granted' / a['id']).read_text())
        self.assertEqual(marker['expires'], self.grant(a['id'])['expires'])
        self.assertEqual(self.advance(now=self.now + timedelta(seconds=1199))['expired'], [])
        self.assertEqual(self.advance(now=self.now + timedelta(seconds=1200))['expired'], [a['id']])

    def test_waiter_entry_keeps_the_full_window(self):
        qid = self.waiter_entry('HORO-2070')
        self.advance()
        self.assertEqual(self.seconds(qid), da.QUEUE_GRANT_S)

    def test_fifo_order_holds_when_a_handoff_lapses(self):
        a, b = self.enqueue('HORO-2070'), self.enqueue('HORO-2071')
        self.assertEqual(self.advance()['granted'], [a['id']])
        out = self.advance(now=self.now + timedelta(seconds=1200))
        self.assertEqual(out['expired'], [a['id']])
        self.assertEqual(out['granted'], [b['id']])
        self.assertEqual(self.states(), ['EXPIRED', 'GRANTED'])

    def test_claim_inside_the_window_still_works(self):
        a = self.enqueue('HORO-2070')
        self.advance()
        proc = subprocess.Popen(['/bin/sleep', '300'], stdin=subprocess.DEVNULL)
        self.holders.append(proc)
        out = da.queue_claim(self.path, a['id'], 'nda-horo-2070', 20 * GIB, ['cargo', 'nextest', 'run', '--token', SECRET_ARG], str(self.worktree), lambda: 400 * GIB,
                             pid=proc.pid, now=self.now + timedelta(seconds=1100), memory_fn=lambda: (True, 'ok'),
                             exec_fn=lambda program, args: None)
        self.assertTrue(out['ok'], out)
        self.assertEqual(self.entries()[a['id']]['state'], 'CLAIMED')

    def test_grant_key_set_is_at_and_expires(self):
        a = self.enqueue('HORO-2070')
        self.advance()
        self.assertEqual(set(self.grant(a['id'])), {'at', 'expires'})

    def test_explicit_smaller_grant_window_wins(self):
        a = self.enqueue('HORO-2070')
        da.queue_advance(self.path, lambda: 400 * GIB, now=self.now, grant_s=300)
        self.assertEqual(self.seconds(a['id']), 300)
        w = self.waiter_entry('HORO-2071')
        da.queue_cancel(self.path, a['id'], now=self.now)
        da.queue_advance(self.path, lambda: 400 * GIB, now=self.now, grant_s=300)
        self.assertEqual(self.seconds(w), 300)


class MemoryPreconditionText(unittest.TestCase):
    """The refusal text a claim or advance reports must carry the gate's reason, not only its metrics line (SPE-175)."""

    def run_gate(self, stdout, rc):
        done = subprocess.CompletedProcess([], rc, stdout=stdout, stderr='')
        with unittest.mock.patch.object(da.subprocess, 'run', lambda *a, **k: done):
            return da._memory_precondition()

    def test_refusal_carries_the_reason_line(self):
        admitted, text = self.run_gate('REFUSE heavy | pressure=1 swapIO=0.0MiB/s compressor=28% load/core=0.5\n'
                                       '  reason: hysteresis: recovering (0/3 good checks >= 30s apart); exit blocked by compressor 28% > exit 25%\n', 77)
        self.assertFalse(admitted)
        self.assertIn('compressor=28%', text)
        self.assertIn('exit blocked by compressor 28% > exit 25%', text)

    def test_admission_and_empty_output_keep_their_meaning(self):
        self.assertEqual(self.run_gate('ADMIT heavy | pressure=1 swapIO=0.0MiB/s compressor=5% load/core=0.5\n', 0),
                         (True, 'ADMIT heavy | pressure=1 swapIO=0.0MiB/s compressor=5% load/core=0.5'))
        self.assertEqual(self.run_gate('', 77), (False, 'memory gate exit 77'))


class NoDoubleBooking(QueueBase):
    def test_plain_reserve_is_refused_behind_the_queue(self):
        self.enqueue()
        proc = subprocess.Popen(['/bin/sleep', '300'])
        self.holders.append(proc)
        refused = da.reserve('someone-else', 10 * GIB, proc.pid, self.path, lambda: 400 * GIB, now=self.now)
        self.assertFalse(refused['admit'])
        self.assertIn('queue-ahead', refused['reason'])

    def test_same_label_refresh_of_a_live_holder_still_passes(self):
        proc = self.holder('libra-c1-fullgate')
        self.enqueue()
        refreshed = da.reserve('libra-c1-fullgate', 10 * GIB, proc.pid, self.path, lambda: 400 * GIB, now=self.now)
        self.assertTrue(refreshed['admit'], refreshed)

    def test_reserve_is_unchanged_when_the_queue_is_empty_or_terminal(self):
        a = self.enqueue()
        da.queue_cancel(self.path, a['id'], now=self.now)
        proc = subprocess.Popen(['/bin/sleep', '300'])
        self.holders.append(proc)
        self.assertTrue(da.reserve('plain', 10 * GIB, proc.pid, self.path, lambda: 400 * GIB, now=self.now)['admit'])

    def test_corrupt_entry_blocks_the_queue_and_is_never_deleted(self):
        self.enqueue()
        bad = self.path.parent / 'queue/q000002.json'
        bad.write_text('{"not": "an entry"')
        out = self.advance()
        self.assertEqual(out['granted'], [])
        self.assertIn('queue-entry-unreadable', out['reason'])
        self.assertTrue(bad.exists())
        proc = subprocess.Popen(['/bin/sleep', '300'])
        self.holders.append(proc)
        refused = da.reserve('plain', 10 * GIB, proc.pid, self.path, lambda: 400 * GIB, now=self.now)
        self.assertFalse(refused['admit'])

    def test_concurrent_advance_grants_exactly_one(self):
        for n in range(3):
            self.enqueue('HORO-207%d' % n)
        results = []

        def work():
            results.append(da.queue_advance(self.path, lambda: 400 * GIB, now=self.now))

        threads = [threading.Thread(target=work) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(len(r['granted']) for r in results), 1, results)
        self.assertEqual(self.states().count('GRANTED'), 1)


class Receipts(QueueBase):
    def test_every_transition_leaves_a_private_receipt_line(self):
        a = self.enqueue()
        self.advance()
        da.queue_cancel(self.path, a['id'], now=self.now)
        receipts = self.path.parent / 'queue/receipts.jsonl'
        lines = [json.loads(line) for line in receipts.read_text().splitlines()]
        self.assertEqual([line['event'] for line in lines], ['enqueued', 'granted', 'cancelled'])
        self.assertTrue(all(line['id'] == a['id'] for line in lines))
        self.assertEqual(stat.S_IMODE(receipts.stat().st_mode), 0o600)


class Claim(QueueBase):
    ARGV = ['cargo', 'nextest', 'run', '--token', SECRET_ARG]

    def grant(self, ticket='HORO-2070'):
        qid = self.enqueue(ticket)['id']
        self.advance()
        return qid

    def claim(self, qid, argv=None, label=None, nbytes=20 * GIB, cwd=None, free=400 * GIB, pid=None, now=None, memory_ok=True,
              token_fn=None):
        calls = {'exec': [], 'memory': 0}

        def exec_fn(program, args):
            calls['exec'].append((program, list(args)))

        def memory_fn():
            calls['memory'] += 1
            return (True, 'ok') if memory_ok else (False, 'memory pressure')

        kwargs = {} if token_fn is None else {'token_fn': token_fn}
        out = da.queue_claim(self.path, qid, label or 'nda-horo-2070', nbytes, self.ARGV if argv is None else argv,
                             str(cwd or self.worktree), lambda: free, pid=pid or os.getpid(), now=now or self.now,
                             memory_fn=memory_fn, exec_fn=exec_fn, **kwargs)
        out['calls'] = calls
        return out

    def test_valid_claim_writes_the_holder_reservation_and_execs(self):
        qid = self.grant()
        out = self.claim(qid)
        self.assertTrue(out['ok'], out)
        self.assertEqual(out['calls']['exec'], [('cargo', self.ARGV)])
        self.assertEqual(out['calls']['memory'], 1)
        entry = self.entries()[qid]
        self.assertEqual(entry['state'], 'CLAIMED')
        self.assertEqual(entry['holder']['pid'], os.getpid())
        record = json.loads((self.path.parent / 'reservations/nda-horo-2070.json').read_text())
        self.assertEqual(record['queue_id'], qid)
        events = [json.loads(line)['event'] for line in (self.path.parent / 'queue/receipts.jsonl').read_text().splitlines()]
        self.assertEqual(events, ['enqueued', 'granted', 'claimed'])
        self.assertFalse((self.path.parent / 'queue/granted' / qid).exists())

    def test_wrong_job_worktree_label_or_bytes_is_refused_and_keeps_the_grant(self):
        qid = self.grant()
        other = Path(self.temp.name) / 'elsewhere'
        other.mkdir()
        cases = [dict(argv=['cargo', 'test']), dict(cwd=other), dict(label='someone-else'), dict(nbytes=21 * GIB)]
        for bad in cases:
            out = self.claim(qid, **bad)
            self.assertFalse(out['ok'], bad)
            self.assertEqual(out['calls']['exec'], [])
        self.assertEqual(self.entries()[qid]['state'], 'GRANTED')
        self.assertTrue(self.claim(qid)['ok'])

    def test_not_granted_or_lapsed_or_unknown_is_refused(self):
        qid = self.grant('HORO-2070')
        waiting = self.enqueue('HORO-2071')['id']
        self.assertIn('not granted', self.claim(waiting, label='nda-horo-2071')['reason'])
        late = self.claim(qid, now=self.now + timedelta(hours=3))
        self.assertFalse(late['ok'])
        self.assertIn('lapsed', late['reason'])
        self.assertFalse(self.claim('q999999')['ok'])

    def test_failed_entry_write_leaves_no_reservation_and_no_exec(self):
        qid = self.grant()
        real = da._write_queue_entry

        def broken(state_path, entry):
            raise OSError('disk full')

        da._write_queue_entry = broken
        try:
            out = self.claim(qid)
        finally:
            da._write_queue_entry = real
        self.assertFalse(out['ok'])
        self.assertEqual(out['calls']['exec'], [])
        self.assertFalse((self.path.parent / 'reservations/nda-horo-2070.json').exists())
        self.assertEqual(self.entries()[qid]['state'], 'GRANTED')

    def test_second_claim_of_the_same_grant_is_refused(self):
        qid = self.grant()
        self.assertTrue(self.claim(qid)['ok'])
        again = self.claim(qid)
        self.assertFalse(again['ok'])
        self.assertEqual(again['calls']['exec'], [])

    def test_memory_refusal_keeps_the_grant_and_a_retry_succeeds(self):
        qid = self.grant()
        refused = self.claim(qid, memory_ok=False)
        self.assertFalse(refused['ok'])
        self.assertEqual(refused['exit'], 77)
        self.assertEqual(self.entries()[qid]['state'], 'GRANTED')
        self.assertTrue(self.claim(qid)['ok'])

    @unittest.mock.patch.dict(da.HEAVY_LANES, {'stable': 1, 'wide': 1})   # this test is about the one-lane (rollback) state
    def test_a_holder_that_appeared_after_the_grant_blocks_the_claim(self):
        qid = self.grant()
        intruder = subprocess.Popen(['/bin/sleep', '300'])
        self.holders.append(intruder)
        with da.state_lock(self.path):  # bypasses reserve(): a wrapper that does not honour the queue guard
            da.write_reservation(self.path, 'late-intruder', 10 * GIB, intruder.pid, da.process_token(intruder.pid),
                                 self.now + timedelta(hours=1))
        out = self.claim(qid)
        self.assertFalse(out['ok'])
        self.assertIn('lane-cap', out['reason'])
        self.assertEqual(self.entries()[qid]['state'], 'GRANTED')

    def test_disk_floor_is_revalidated_at_claim_time(self):
        qid = self.grant()
        out = self.claim(qid, free=110 * GIB)
        self.assertFalse(out['ok'])
        self.assertIn('over-capacity', out['reason'])
        out = self.claim(qid, free=50 * GIB)
        self.assertFalse(out['ok'])

    def test_exec_failure_releases_the_reservation_and_the_entry(self):
        qid = self.grant()
        out = da.queue_claim(self.path, qid, 'nda-horo-2070', 20 * GIB, self.ARGV, str(self.worktree), lambda: 400 * GIB,
                             pid=os.getpid(), now=self.now, memory_fn=lambda: (True, 'ok'),
                             exec_fn=lambda program, args: (_ for _ in ()).throw(OSError('boom')))
        self.assertEqual(out['exit'], 127)
        self.assertFalse((self.path.parent / 'reservations/nda-horo-2070.json').exists())
        entry = self.entries()[qid]
        self.assertEqual((entry['state'], entry['release']['evidence']), ('RELEASED', 'exec-failed'))


class ReleaseEvidence(QueueBase):
    def claimed(self, ticket='HORO-2070'):
        """Entry claimed by a real subprocess standing in for the exec'd job."""
        qid = self.enqueue(ticket)['id']
        self.advance()
        job = subprocess.Popen(['/bin/sleep', '300'])
        self.holders.append(job)
        out = da.queue_claim(self.path, qid, 'nda-' + ticket.lower(), 20 * GIB, Claim.ARGV, str(self.worktree), lambda: 400 * GIB,
                             pid=job.pid, now=self.now, memory_fn=lambda: (True, 'ok'), exec_fn=lambda program, args: None)
        self.assertTrue(out['ok'], out)
        return qid, job

    def test_exit_of_the_verified_holder_releases_and_grants_the_next_entry(self):
        a, job = self.claimed('HORO-2070')
        b = self.enqueue('HORO-2071')['id']
        self.assertEqual(self.advance()['granted'], [])
        self.assertEqual(self.entries()[a]['state'], 'CLAIMED')
        job.kill()
        job.wait()
        out = self.advance()
        self.assertEqual(out['granted'], [b])
        release = self.entries()[a]['release']
        self.assertEqual((self.entries()[a]['state'], release['evidence'], release['holder_alive']), ('RELEASED', 'holder-exited', False))
        self.assertTrue((self.path.parent / 'queue/granted' / b).exists())

    def test_queue_release_writes_a_run_end_measurement_with_the_solo_flag(self):
        a, job = self.claimed()
        self.advance()                    # samples the live holder: the run's first line
        job.kill()
        job.wait()
        self.advance(now=self.now + timedelta(seconds=120))
        lines = [json.loads(x) for x in (self.path.parent / 'measurements.jsonl').read_text().splitlines()]
        ends = [x for x in lines if x.get('event') == 'end']
        self.assertEqual(len(ends), 1, lines)
        self.assertEqual((ends[0]['queue_id'], ends[0]['label'], ends[0]['solo']), (a, 'nda-horo-2070', True))
        self.assertIn('free_delta_bytes', ends[0])
        self.advance(now=self.now + timedelta(seconds=240))     # already RELEASED: no second end line
        again = [x for x in (self.path.parent / 'measurements.jsonl').read_text().splitlines() if '"end"' in x]
        self.assertEqual(len(again), 1)

    def test_a_run_already_ended_by_the_legacy_release_gets_no_second_end_line(self):
        a, job = self.claimed()
        self.advance()
        da.release('nda-horo-2070', self.path, lambda: 390 * GIB)       # legacy path ends the run and deletes the reservation
        job.kill()
        job.wait()
        self.advance(now=self.now + timedelta(seconds=120))             # the queue's release pass now sees the exit too
        log = (self.path.parent / 'measurements.jsonl').read_text().splitlines()
        self.assertEqual(len([x for x in log if '"end"' in x]), 1)

    def test_past_ttl_but_alive_holder_is_not_released(self):
        a, job = self.claimed()
        self.enqueue('HORO-2071')
        out = self.advance(now=self.now + timedelta(hours=12))
        self.assertEqual(out['granted'], [])
        self.assertEqual(self.entries()[a]['state'], 'CLAIMED')

    def test_pid_reuse_is_recorded_as_such(self):
        a, job = self.claimed()
        self.advance()                    # witnessed running before the pid is "reused"
        reservation = self.path.parent / 'reservations/nda-horo-2070.json'
        entry_path = self.path.parent / 'queue' / (a + '.json')
        entry = json.loads(entry_path.read_text())
        entry['holder']['start_token'] = 'Mon Jan  1 00:00:00 2001'
        entry_path.write_text(json.dumps(entry))
        record = json.loads(reservation.read_text())
        record['start_token'] = 'Mon Jan  1 00:00:00 2001'
        reservation.write_text(json.dumps(record))
        self.advance()
        self.assertEqual(self.entries()[a]['release']['evidence'], 'pid-reused')

    def test_unverifiable_holder_stays_claimed(self):
        a, job = self.claimed()
        self.enqueue('HORO-2071')

        def broken(pid):
            raise da.ReservationError('ps unavailable')

        out = da.queue_advance(self.path, lambda: 400 * GIB, now=self.now, token_fn=broken)
        self.assertEqual(out['granted'], [])
        self.assertEqual(self.entries()[a]['state'], 'CLAIMED')

    def test_explicit_release_of_a_live_holder_does_not_free_the_lane(self):
        a, job = self.claimed()
        b = self.enqueue('HORO-2071')['id']
        da.release('nda-horo-2070', self.path)  # any same-uid caller can do this while the job runs
        out = self.advance()
        self.assertEqual(out['granted'], [])
        self.assertEqual(self.entries()[a]['state'], 'CLAIMED')
        proc = subprocess.Popen(['/bin/sleep', '300'])
        self.holders.append(proc)
        da.queue_cancel(self.path, b, now=self.now)
        refused = da.reserve('plain', 10 * GIB, proc.pid, self.path, lambda: 400 * GIB, now=self.now)
        self.assertFalse(refused['admit'], 'a removed reservation file must not free a running job lane')
        c = self.enqueue('HORO-2072')['id']
        job.kill()
        job.wait()
        out = self.advance()
        self.assertEqual(out['granted'], [c])
        self.assertEqual(self.entries()[a]['release']['evidence'], 'holder-exited')

    def test_cancel_cannot_free_the_lane_of_a_running_claimed_job(self):
        a, job = self.claimed()
        b = self.enqueue('HORO-2071')['id']
        self.assertFalse(da.queue_cancel(self.path, a, now=self.now)['ok'])
        da.release('nda-horo-2070', self.path)
        self.assertEqual(self.advance()['granted'], [])
        self.assertEqual(self.entries()[a]['state'], 'CLAIMED')

    def test_live_holder_can_refresh_its_own_label_after_release_and_with_a_corrupt_queue(self):
        a, job = self.claimed()
        da.release('nda-horo-2070', self.path)
        again = da.reserve('nda-horo-2070', 20 * GIB, job.pid, self.path, lambda: 400 * GIB, now=self.now)
        self.assertTrue(again['admit'], again)
        (self.path.parent / 'queue/q000099.json').write_text('{"bad"')
        refreshed = da.reserve('nda-horo-2070', 20 * GIB, job.pid, self.path, lambda: 400 * GIB, now=self.now)
        self.assertTrue(refreshed['admit'], refreshed)

    def test_a_different_process_cannot_take_a_running_claimed_jobs_label_or_lane(self):
        a, job = self.claimed()
        da.release('nda-horo-2070', self.path)
        other = subprocess.Popen(['/bin/sleep', '300'])
        self.holders.append(other)
        out = da.reserve('nda-horo-2070', 20 * GIB, other.pid, self.path, lambda: 400 * GIB, now=self.now)
        self.assertFalse(out['admit'], out)
        self.assertIn('label-in-use', out['reason'])

    def test_damaged_queue_allows_only_a_non_growing_refresh(self):
        a, job = self.claimed()
        (self.path.parent / 'queue/q000099.json').write_text('{"bad"')
        grow = da.reserve('nda-horo-2070', 30 * GIB, job.pid, self.path, lambda: 400 * GIB, now=self.now)
        self.assertFalse(grow['admit'], grow)
        same = da.reserve('nda-horo-2070', 20 * GIB, job.pid, self.path, lambda: 400 * GIB, now=self.now)
        self.assertTrue(same['admit'], same)

    def test_per_entry_unverifiable_holder_keeps_the_lane(self):
        a, job = self.claimed()
        self.enqueue('HORO-2071')
        calls = {'n': 0}
        real = da.process_token

        def flaky(pid):
            calls['n'] += 1
            if calls['n'] == 1:
                return real(pid)  # live_reservations sees a healthy holder
            raise da.ReservationError('ps unavailable')

        out = da.queue_advance(self.path, lambda: 400 * GIB, now=self.now, token_fn=flaky)
        self.assertGreaterEqual(calls['n'], 2)
        self.assertEqual((out['granted'], self.entries()[a]['state']), ([], 'CLAIMED'))

    def test_end_to_end_release_grant_claim_and_no_duplicate_run(self):
        libra = self.holder('libra-c1-fullgate')
        b = self.enqueue('HORO-2070')['id']
        self.assertEqual(self.advance()['granted'], [])
        self.assertIsNone(libra.poll())
        libra.kill()
        libra.wait()
        self.assertEqual(self.advance()['granted'], [b])
        self.assertTrue((self.path.parent / 'queue/granted' / b).exists())
        job = subprocess.Popen(['/bin/sleep', '300'])
        self.holders.append(job)
        runs = []
        first = da.queue_claim(self.path, b, 'nda-horo-2070', 20 * GIB, Claim.ARGV, str(self.worktree), lambda: 400 * GIB, pid=job.pid,
                               now=self.now, memory_fn=lambda: (True, 'ok'), exec_fn=lambda p, a: runs.append(p))
        second = da.queue_claim(self.path, b, 'nda-horo-2070', 20 * GIB, Claim.ARGV, str(self.worktree), lambda: 400 * GIB, pid=job.pid,
                                now=self.now, memory_fn=lambda: (True, 'ok'), exec_fn=lambda p, a: runs.append(p))
        self.assertEqual((first['ok'], second['ok'], runs), (True, False, ['cargo']))
        self.advance()                    # a snapshot cycle sees the job running: its exit can now be certified
        job.kill()
        job.wait()
        self.advance()
        self.assertEqual(self.entries()[b]['state'], 'RELEASED')


class ReviewRegressions(QueueBase):
    def test_rewound_sequence_counter_never_reuses_an_id(self):
        a = self.enqueue('HORO-2070')['id']
        (self.path.parent / 'queue/seq.json').write_text('{"next": 1}')
        b = self.enqueue('HORO-2071')['id']
        self.assertNotEqual(a, b)
        self.assertEqual(len(self.entries()), 2)

    def test_lapsed_entries_do_not_block_plain_reserve(self):
        self.enqueue(wait_s=3600)
        proc = subprocess.Popen(['/bin/sleep', '300'])
        self.holders.append(proc)
        later = self.now + timedelta(days=3)
        out = da.reserve('plain', 10 * GIB, proc.pid, self.path, lambda: 400 * GIB, now=later)
        self.assertTrue(out['admit'], out)

    def test_lapsed_grant_does_not_block_plain_reserve(self):
        self.enqueue()
        self.advance()
        proc = subprocess.Popen(['/bin/sleep', '300'])
        self.holders.append(proc)
        out = da.reserve('plain', 10 * GIB, proc.pid, self.path, lambda: 400 * GIB, now=self.now + timedelta(hours=2))
        self.assertTrue(out['admit'], out)

    def test_grant_requires_the_bytes_to_fit_above_the_floor(self):
        big = self.enqueue('HORO-2070', nbytes=500 * GIB)['id']
        out = self.advance(free=210 * GIB)
        self.assertEqual(out['granted'], [])
        self.assertIn('over-capacity', out['reason'])
        self.assertEqual(self.entries()[big]['state'], 'QUEUED')

    def test_symlinked_seq_file_is_refused(self):
        self.enqueue('HORO-2070')
        seq = self.path.parent / 'queue/seq.json'
        seq.unlink()
        target = Path(self.temp.name) / 'victim.json'
        target.write_text('{"next": 7}')
        os.symlink(target, seq)
        out = self.enqueue('HORO-2071')
        self.assertFalse(out['ok'])

    def test_status_on_a_symlinked_queue_dir_is_a_clean_refusal(self):
        self.enqueue()
        queue = self.path.parent / 'queue'
        moved = self.path.parent / 'queue-real'
        queue.rename(moved)
        os.symlink(moved, queue)
        out = da.queue_status(self.path, now=self.now)
        self.assertEqual(out['entries'], [])
        self.assertTrue(out['problems'])

    def test_a_scoped_status_reads_one_entry_and_tells_found_from_absent_from_unreadable(self):
        first = self.enqueue()['id']
        self.enqueue('HORO-2071', session_id='ffffffff-aaaa-bbbb-cccc-000000000000')
        one = da.queue_status(self.path, now=self.now, qid=first)
        self.assertEqual([e['id'] for e in one['entries']], [first])
        self.assertTrue(one['readable'] and one['found'])
        self.assertNotIn(SECRET_ARG, json.dumps(one))
        gone = da.queue_status(self.path, now=self.now, qid='q999999')
        self.assertEqual((gone['entries'], gone['readable'], gone['found']), ([], True, False))
        bad = da.queue_status(self.path, now=self.now, qid='../x')
        self.assertFalse(bad['readable'])
        (self.path.parent / 'queue' / (first + '.json')).write_text('{"truncated": ')
        broken = da.queue_status(self.path, now=self.now, qid=first)
        self.assertEqual(broken['entries'], [])
        self.assertFalse(broken['readable'])
        self.assertTrue(any(first + '.json' in p for p in broken['problems']))      # present but unreadable, never "absent"
        listing = da.queue_status(self.path, now=self.now)
        self.assertTrue(listing['readable'])
        self.assertTrue(any(first + '.json' in p for p in listing['problems']))

    def test_a_scoped_status_of_a_dangling_symlink_entry_is_unreadable_not_absent(self):
        first = self.enqueue()['id']
        entry = self.path.parent / 'queue' / (first + '.json')
        entry.unlink()
        os.symlink(self.path.parent / 'nowhere.json', entry)
        out = da.queue_status(self.path, now=self.now, qid=first)
        self.assertFalse(out['readable'])
        self.assertNotEqual(out.get('found'), False)
        self.assertTrue(any(first + '.json' in p for p in out['problems']))

    def test_a_scoped_status_in_an_unsearchable_queue_dir_is_unreadable_not_absent(self):
        first = self.enqueue()['id']
        queue = self.path.parent / 'queue'
        queue.chmod(0)
        self.addCleanup(queue.chmod, 0o700)
        out = da.queue_status(self.path, now=self.now, qid=first)
        self.assertFalse(out['readable'])
        self.assertNotEqual(out.get('found'), False)

    def test_the_full_listing_of_an_unreadable_queue_is_marked_unreadable(self):
        self.enqueue()
        queue = self.path.parent / 'queue'
        moved = self.path.parent / 'queue-real'
        queue.rename(moved)
        os.symlink(moved, queue)
        out = da.queue_status(self.path, now=self.now)
        self.assertFalse(out['readable'])
        self.assertFalse(da.queue_status(self.path, now=self.now, qid='q000001')['readable'])

    def test_handoff_of_an_entry_that_declares_only_a_class_is_built_without_an_estimate(self):
        entry = {'harness': 'claude', 'worktree': '/w', 'session_id': 's', 'id': 'q1', 'label': 'l', 'bytes': GIB, 'class': 'remote'}
        claim = da._handoff(entry)['claim']
        self.assertIn('--class remote', claim)
        self.assertNotIn('--mem-gib', claim)
        self.assertNotIn('--cpus', claim)

    def test_status_hides_the_handoff_of_a_lapsed_grant(self):
        self.enqueue()
        self.advance()
        later = self.now + timedelta(hours=2)
        entry = list(da.queue_status(self.path, now=later)['entries'])[0]
        self.assertNotIn('handoff', entry)

    def test_same_job_from_another_session_is_not_handed_the_first_sessions_entry(self):
        first = self.enqueue()
        other = self.enqueue(session_id='ffffffff-aaaa-bbbb-cccc-000000000000')
        self.assertFalse(other['ok'])
        self.assertIn(first['id'], other['reason'])

    def test_cancel_refuses_another_sessions_entry_when_a_session_is_given(self):
        a = self.enqueue()['id']
        self.assertFalse(da.queue_cancel(self.path, a, now=self.now, session_id='ffffffff-aaaa-bbbb-cccc-000000000000')['ok'])
        self.assertTrue(da.queue_cancel(self.path, a, now=self.now, session_id='0b1d2e3f-aaaa-bbbb-cccc-1234567890ab')['ok'])

    def test_fingerprint_is_salted_per_store(self):
        a = self.enqueue()['id']
        fp1 = self.entries()[a]['fingerprint']
        other = Path(self.temp.name) / 'other/state.json'
        da.queue_enqueue(other, label='nda-horo-2070', tickets=['HORO-2070'], repo='horonom/nda', worktree=str(self.worktree),
                         harness='codex', session_id='0b1d2e3f-aaaa-bbbb-cccc-1234567890ab', nbytes=20 * GIB,
                         argv=['cargo', 'nextest', 'run', '--token', SECRET_ARG], now=self.now)
        fp2 = [e for e in da.queue_status(other)['entries']][0]['fingerprint']
        self.assertNotEqual(fp1, fp2)

    def test_empty_salt_file_is_a_clean_refusal_with_recovery_advice(self):
        self.enqueue('HORO-2070')
        (self.path.parent / 'queue/fingerprint.salt').write_text('')
        out = self.enqueue('HORO-2071')
        self.assertFalse(out['ok'])
        self.assertIn('queue-salt-unreadable', out['reason'])

    def test_a_failing_receipt_does_not_report_a_persisted_change_as_failed(self):
        receipts = self.path.parent / 'queue/receipts.jsonl'
        self.enqueue('HORO-2070')
        receipts.unlink()
        os.symlink(Path(self.temp.name) / 'nowhere', receipts)
        out = self.enqueue('HORO-2071')
        self.assertTrue(out['ok'], out)
        self.assertIn(out['id'], self.entries())
        self.assertFalse(out['receipt_ok'])


class ClaimCli(QueueBase):
    """`queue claim` is the supervising-process claim: it takes the lane for --pid and does NOT exec."""

    def setUp(self):
        super().setUp()
        self.now = datetime.now(timezone.utc)  # the CLI judges grant lapse by the real clock

    def run_cli(self, *argv, memory_ok=True, ancestor=True):
        out = io.StringIO()
        with unittest.mock.patch.object(da, '_memory_precondition', lambda: (memory_ok, 'ok' if memory_ok else 'pressure')), \
                unittest.mock.patch.object(da, '_is_strict_ancestor', lambda pid: ancestor), \
                contextlib.redirect_stdout(out):
            rc = da.run(list(argv), state_path=self.path, free_fn=lambda: 400 * GIB)
        return rc, out.getvalue()

    def in_worktree(self):
        cwd = os.getcwd()
        os.chdir(self.worktree)
        self.addCleanup(os.chdir, cwd)

    def test_claim_for_a_supervising_pid_does_not_exec_and_records_the_holder(self):
        qid = self.enqueue('HORO-2070', argv=['claude', '-p', '--resume', 'abc', 'do it'])['id']
        self.advance()
        job = subprocess.Popen(['/bin/sleep', '300'])
        self.holders.append(job)
        self.in_worktree()
        rc, out = self.run_cli('queue', 'claim', '--id', qid, '--label', 'nda-horo-2070', '--bytes', str(20 * GIB),
                               '--pid', str(job.pid), '--', 'claude', '-p', '--resume', 'abc', 'do it')
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(out)['ok'], True)
        entry = self.entries()[qid]
        self.assertEqual((entry['state'], entry['holder']['pid']), ('CLAIMED', job.pid))
        self.advance()                    # a snapshot cycle sees the job running: its exit can now be certified
        job.kill()
        job.wait()
        self.advance()
        self.assertEqual(self.entries()[qid]['release']['evidence'], 'holder-exited')

    def test_claim_refusals_exit_77_keep_the_grant_and_never_print_argv(self):
        qid = self.enqueue('HORO-2070')['id']
        self.advance()
        self.in_worktree()
        rc, memory_out = self.run_cli('queue', 'claim', '--id', qid, '--label', 'nda-horo-2070', '--bytes', str(20 * GIB),
                                      '--pid', str(os.getpid()), '--', 'cargo', 'nextest', 'run', '--token', SECRET_ARG,
                                      memory_ok=False)
        self.assertEqual(rc, 77)
        self.assertIn('memory-gate', memory_out)
        rc, wrong_out = self.run_cli('queue', 'claim', '--id', qid, '--label', 'nda-horo-2070', '--bytes', str(20 * GIB),
                                     '--pid', str(os.getpid()), '--', 'wrong', 'job', SECRET_ARG)
        self.assertEqual(rc, 77)
        self.assertIn('fingerprint mismatch', wrong_out)
        self.assertEqual(self.entries()[qid]['state'], 'GRANTED')
        for text in (memory_out, wrong_out):
            self.assertNotIn(SECRET_ARG, text)

    def test_pid_must_be_positive_and_a_live_ancestor_of_the_caller(self):
        qid = self.enqueue('HORO-2070')['id']
        self.advance()
        self.in_worktree()
        for pid, ancestor in (('0', True), ('-5', True), (str(os.getpid()), False)):
            rc, out = self.run_cli('queue', 'claim', '--id', qid, '--label', 'nda-horo-2070', '--bytes', str(20 * GIB),
                                   '--pid', pid, '--', 'cargo', 'nextest', 'run', '--token', SECRET_ARG, ancestor=ancestor)
            self.assertEqual(rc, 77, (pid, out))
            self.assertIn('ancestor', out)
        self.assertEqual(self.entries()[qid]['state'], 'GRANTED')

    def test_ancestor_walk_is_strict_and_fails_closed(self):
        me, parent = os.getpid(), os.getppid()
        chain = {parent: 50, 50: 10, 10: 1}
        self.assertFalse(da._is_strict_ancestor(me), 'the claiming command itself exits right after the claim')
        self.assertTrue(da._is_strict_ancestor(parent, ppid_fn=chain.get))
        self.assertTrue(da._is_strict_ancestor(50, ppid_fn=chain.get))
        self.assertFalse(da._is_strict_ancestor(999, ppid_fn=chain.get))
        self.assertFalse(da._is_strict_ancestor(1, ppid_fn=chain.get))
        self.assertFalse(da._is_strict_ancestor(50, ppid_fn=lambda p: (_ for _ in ()).throw(ValueError('ps broke'))))

    def test_real_parent_chain_matches_when_the_claim_runs_as_a_child_of_the_supervisor(self):
        script = 'import importlib.util,sys,os;s=importlib.util.spec_from_file_location("da",sys.argv[1]);m=importlib.util.module_from_spec(s);s.loader.exec_module(m);print(m._is_strict_ancestor(int(sys.argv[2])))'
        out = subprocess.run([sys.executable, '-c', script, str(ROOT / 'scripts/disk-admission.py'), str(os.getpid())],
                             capture_output=True, text=True, timeout=20)
        self.assertEqual(out.stdout.strip(), 'True')

    def test_an_unverifiable_process_is_a_refusal_not_a_crash(self):
        qid = self.enqueue('HORO-2070')['id']
        self.advance()

        def broken(pid):
            raise da.ReservationError('ps unavailable')

        out = da.queue_claim(self.path, qid, 'nda-horo-2070', 20 * GIB, ['cargo', 'nextest', 'run', '--token', SECRET_ARG],
                             str(self.worktree), lambda: 400 * GIB, pid=os.getpid(), now=self.now, token_fn=broken,
                             memory_fn=lambda: (True, 'ok'), exec_fn=lambda p, a: None)
        self.assertFalse(out['ok'])
        self.assertEqual(out['exit'], 77)


class Cli(QueueBase):
    memory = (True, 'ok')

    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), unittest.mock.patch.object(da, '_memory_precondition', lambda: self.memory):
            rc = da.run(list(argv), state_path=self.path, free_fn=lambda: 400 * GIB)
        return rc, out.getvalue()

    def test_the_status_command_accepts_id_and_the_runner_advertises_it(self):
        qid = json.loads(self.run_cli('queue', 'enqueue', '--label', 'nda-horo-2070', '--ticket', 'HORO-2070', '--repo', 'horonom/nda',
                                      '--worktree', str(self.worktree), '--harness', 'codex',
                                      '--session-id', '0b1d2e3f-aaaa-bbbb-cccc-1234567890ab', '--bytes', str(20 * GIB), '--', 'cargo', 'test')[1])['id']
        rc, out = self.run_cli('queue', 'status', '--json', '--id', qid)
        status = json.loads(out)
        self.assertEqual((rc, status['found'], [e['id'] for e in status['entries']]), (0, True, [qid]))
        self.assertTrue(da.QUEUE_STATUS_SCOPED)
        self.assertIn(b'QUEUE_STATUS_SCOPED', open(da.__file__, 'rb').read())

    def test_queue_commands_round_trip_and_status_prints_handoff_without_running_it(self):
        rc, out = self.run_cli('queue', 'enqueue', '--label', 'nda-horo-2070', '--ticket', 'HORO-2070', '--repo', 'horonom/nda',
                               '--worktree', str(self.worktree), '--harness', 'codex',
                               '--session-id', '0b1d2e3f-aaaa-bbbb-cccc-1234567890ab', '--bytes', str(20 * GIB), '--', 'cargo', 'test', SECRET_ARG)
        self.assertEqual(rc, 0, out)
        qid = json.loads(out)['id']
        self.assertEqual(self.run_cli('queue', 'advance')[0], 0)
        rc, out = self.run_cli('queue', 'status', '--json')
        status = json.loads(out)
        entry = [e for e in status['entries'] if e['id'] == qid][0]
        self.assertEqual(entry['state'], 'GRANTED')
        self.assertIn('codex exec resume', entry['handoff']['resume'])
        self.assertIn(qid, entry['handoff']['claim'])
        self.assertNotIn(SECRET_ARG, out)
        self.assertEqual(self.run_cli('queue', 'cancel', '--id', qid)[0], 0)
        self.assertNotEqual(self.run_cli('queue', 'cancel', '--id', 'q999999')[0], 0)

    def test_advance_cli_grants_nothing_while_the_memory_gate_refuses(self):
        rc, out = self.run_cli('queue', 'enqueue', '--label', 'nda-horo-2070', '--ticket', 'HORO-2070', '--repo', 'horonom/nda',
                               '--worktree', str(self.worktree), '--harness', 'codex',
                               '--session-id', '0b1d2e3f-aaaa-bbbb-cccc-1234567890ab', '--bytes', str(20 * GIB), '--', 'cargo', 'test')
        qid = json.loads(out)['id']
        self.memory = (False, 'REFUSE heavy | hysteresis: recovering (0/3)')
        rc, out = self.run_cli('queue', 'advance')
        result = json.loads(out)
        self.assertEqual((rc, result['ok'], result['granted']), (0, True, []))
        self.assertTrue(result['reason'].startswith('memory-gate: '), result)
        entry = [e for e in json.loads(self.run_cli('queue', 'status', '--json')[1])['entries'] if e['id'] == qid][0]
        self.assertEqual(entry['state'], 'QUEUED')
        self.memory = (True, 'ok')
        self.assertEqual(json.loads(self.run_cli('queue', 'advance')[1])['granted'], [qid])


DETACHER = """
import os, sys, time
pid = os.fork()
if pid == 0:
    os.close(0)
    os.setsid()
    open(sys.argv[1], 'w').write(str(os.getpid()))
    time.sleep(120)
    os._exit(0)
deadline = time.time() + 10
while not os.path.exists(sys.argv[1]) and time.time() < deadline:
    time.sleep(0.02)
print('ready', flush=True)
sys.stdin.read()
"""


class DetachedWorkload(QueueBase):
    """A claimed job whose wrapper exits unreaped while detached work still runs keeps its lane; grants stay FIFO."""

    def claimed_with_detached_child(self):
        qid = self.enqueue('HORO-2070')['id']
        self.advance()
        marker = self.path.parent.parent / 'child.pid'
        wrapper = subprocess.Popen([sys.executable, '-c', DETACHER, str(marker)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   start_new_session=True)
        self.holders.append(wrapper)
        self.assertEqual(wrapper.stdout.readline().strip(), b'ready')
        child = int(marker.read_text())
        self.addCleanup(lambda: os.kill(child, 9) if self.alive(child) else None)
        out = da.queue_claim(self.path, qid, 'nda-horo-2070', 20 * GIB, Claim.ARGV, str(self.worktree), lambda: 400 * GIB,
                             pid=wrapper.pid, now=self.now, memory_fn=lambda: (True, 'ok'), exec_fn=lambda program, args: None)
        self.assertTrue(out['ok'], out)
        with da.state_lock(self.path):
            da.live_reservations(self.path, self.now)       # a later inspection records the descendant
        return qid, wrapper, child

    @staticmethod
    def alive(pid):
        state = subprocess.run(['/bin/ps', '-o', 'stat=', '-p', str(pid)], capture_output=True, text=True).stdout.strip()
        return bool(state) and not state.startswith('Z')

    def test_zombie_wrapper_with_detached_child_blocks_the_grant_until_the_child_ends_then_fifo(self):
        a, wrapper, child = self.claimed_with_detached_child()
        b = self.enqueue('HORO-2071')['id']
        c = self.enqueue('HORO-2072')['id']
        wrapper.stdin.close()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not subprocess.run(
                ['/bin/ps', '-o', 'stat=', '-p', str(wrapper.pid)], capture_output=True, text=True).stdout.strip().startswith('Z'):
            time.sleep(0.02)
        out = self.advance()
        self.assertEqual((out['granted'], out['released']), ([], []))
        self.assertEqual(self.entries()[a]['state'], 'CLAIMED')
        reservation = json.loads((self.path.parent / 'reservations/nda-horo-2070.json').read_text())
        self.assertEqual(reservation['bytes'], 20 * GIB)
        os.kill(child, 9)
        deadline = time.monotonic() + 5
        while self.alive(child) and time.monotonic() < deadline:
            time.sleep(0.02)
        out = self.advance()
        self.assertEqual((out['released'], out['granted']), ([a], [b]))       # first in line, not preempted by c
        self.assertEqual(self.entries()[a]['release']['evidence'], 'holder-exited')
        self.assertEqual(self.entries()[c]['state'], 'QUEUED')

    def test_explicitly_released_job_with_detached_child_still_counts_as_an_orphan_lane(self):
        a, wrapper, child = self.claimed_with_detached_child()
        da.release('nda-horo-2070', self.path)
        wrapper.stdin.close()
        wrapper.wait()                                   # wrapper reaped and gone, detached child runs
        b = self.enqueue('HORO-2071')['id']
        out = self.advance()
        self.assertEqual((out['granted'], out['released']), ([], []))
        self.assertEqual(self.entries()[a]['state'], 'CLAIMED')
        self.assertEqual(self.entries()[b]['state'], 'QUEUED')

    def test_unreadable_process_table_does_not_release_a_claimed_holder(self):
        a, wrapper, child = self.claimed_with_detached_child()
        self.enqueue('HORO-2071')

        def broken():
            raise da.ReservationError('ps unavailable')

        out = da.queue_advance(self.path, lambda: 400 * GIB, now=self.now, table_fn=broken)
        self.assertEqual((out['granted'], out['released']), ([], []))
        self.assertEqual(self.entries()[a]['state'], 'CLAIMED')


    def zombie_unresolved(self):
        """Claimed holder whose wrapper is gone while detached work runs; both later entries wait behind it."""
        a, wrapper, child = self.claimed_with_detached_child()
        b = self.enqueue('HORO-2071')['id']
        c = self.enqueue('HORO-2072')['id']
        wrapper.stdin.close()
        wrapper.wait()
        self.assertEqual(self.advance()['granted'], [])
        return a, b, c, child

    def test_owner_release_writes_one_run_end_measurement(self):
        a, b, c, child = self.zombie_unresolved()
        self.assertTrue(da.queue_release(self.path, a, now=self.now, confirm_ended=True, free_fn=lambda: 390 * GIB)['ok'])
        self.advance()
        log = (self.path.parent / 'measurements.jsonl').read_text().splitlines()
        ends = [json.loads(x) for x in log if '"end"' in x]
        self.assertEqual([(x['queue_id'], x['free_bytes']) for x in ends], [(a, 390 * GIB)])

    def test_owner_release_frees_an_unresolved_claim_and_fifo_resumes(self):
        a, b, c, child = self.zombie_unresolved()
        out = da.queue_release(self.path, a, now=self.now, confirm_ended=True)
        self.assertTrue(out['ok'], out)
        entry = self.entries()[a]
        self.assertEqual((entry['state'], entry['release']['evidence'], entry['release']['was']), ('RELEASED', 'owner-release', 'unresolved'))
        self.assertFalse((self.path.parent / 'reservations/nda-horo-2070.json').exists())
        self.assertTrue(self.alive(child))                  # nothing was signalled
        self.assertEqual(self.advance()['granted'], [b])    # first in line, never c
        self.assertEqual(self.entries()[c]['state'], 'QUEUED')

    def test_owner_release_is_refused_for_a_running_wrapper_other_users_and_other_sessions(self):
        a, wrapper, child = self.claimed_with_detached_child()
        self.assertFalse(da.queue_release(self.path, a, now=self.now, confirm_ended=True)['ok'])            # wrapper alive
        wrapper.stdin.close()
        wrapper.wait()
        self.assertFalse(da.queue_release(self.path, a, session_id='someone-else-entirely', now=self.now)['ok'])
        entry_path = self.path.parent / 'queue' / (a + '.json')
        entry = json.loads(entry_path.read_text())
        entry['owner_uid'] = os.getuid() + 1
        entry_path.write_text(json.dumps(entry))
        self.assertIn('another user', da.queue_release(self.path, a, now=self.now, confirm_ended=True)['reason'])
        self.assertEqual(self.entries()[a]['state'], 'CLAIMED')
        self.assertFalse(da.queue_release(self.path, 'q999999')['ok'])

    def test_owner_release_needs_the_entry_session_or_an_explicit_confirmation(self):
        a, b, c, child = self.zombie_unresolved()
        bare = da.queue_release(self.path, a, now=self.now)
        self.assertFalse(bare['ok'])
        self.assertIn('--confirm-ended', bare['reason'])
        self.assertEqual(self.entries()[a]['state'], 'CLAIMED')
        own = self.entries()[a]['session_id']
        out = da.queue_release(self.path, a, session_id=own, now=self.now)
        self.assertTrue(out['ok'], out)
        self.assertEqual((out['label'], out['was']), ('nda-horo-2070', 'unresolved'))

    def test_owner_release_refuses_when_the_holder_cannot_be_inspected(self):
        a, b, c, child = self.zombie_unresolved()

        def broken():
            raise da.ReservationError('ps unavailable')

        out = da.queue_release(self.path, a, now=self.now, confirm_ended=True, table_fn=broken)
        self.assertFalse(out['ok'])
        self.assertIn('cannot inspect', out['reason'])
        self.assertEqual(self.entries()[a]['state'], 'CLAIMED')
        self.assertTrue((self.path.parent / 'reservations/nda-horo-2070.json').exists())

    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = da.run(list(argv), state_path=self.path, free_fn=lambda: 400 * GIB)
        return rc, out.getvalue()

    def test_queue_release_cli(self):
        a, b, c, child = self.zombie_unresolved()
        rc, out = self.run_cli('queue', 'release', '--id', a, '--confirm-ended')
        self.assertEqual((rc, json.loads(out)['ok']), (0, True), out)
        self.assertEqual(self.entries()[a]['state'], 'RELEASED')

    def test_orphan_claim_keeps_its_workload_refreshed_after_an_explicit_release(self):
        a, wrapper, child = self.claimed_with_detached_child()
        da.release('nda-horo-2070', self.path)              # the reservation file is gone, the job still runs
        self.advance()
        holder = json.loads((self.path.parent / 'queue' / (a + '.json')).read_text())['holder']
        self.assertGreaterEqual(holder['workload']['refreshes'], 1)
        self.assertIn(child, [m['pid'] for m in holder['workload']['members']])


class WaiterAndClaimReceipts(QueueBase):
    """SPE-176: a waiter that is gone frees its place; a refused claim leaves a rate-limited receipt."""
    ARGV = ['cargo', 'nextest', 'run', '--token', SECRET_ARG]

    def waiter(self):
        proc = subprocess.Popen(['/bin/sleep', '300'], stdin=subprocess.DEVNULL)
        self.holders.append(proc)
        return proc

    def enqueue_waited(self, proc, ticket='HORO-2070', **extra):
        out = self.enqueue(ticket=ticket, waiter_pid=proc.pid, ancestor_fn=lambda pid: True, **extra)
        self.assertTrue(out['ok'], out)
        return out['id']

    def advance_out(self, **kwargs):
        return da.queue_advance(self.path, lambda: 400 * GIB, now=self.now, **kwargs)

    def receipts(self):
        return [json.loads(line) for line in (self.path.parent / 'queue/receipts.jsonl').read_text().splitlines()]

    def test_waiter_is_stored_with_its_start_token(self):
        proc = self.waiter()
        qid = self.enqueue_waited(proc)
        self.assertEqual(self.entries()[qid]['waiter'], {'pid': proc.pid, 'start_token': da.waiter_token(proc.pid)})

    def test_no_waiter_field_without_the_flag(self):
        qid = self.enqueue()['id']
        self.assertNotIn('waiter', self.entries()[qid])

    def test_dead_waiter_cancels_a_granted_entry_once_and_frees_the_lane(self):
        proc = self.waiter()
        a = self.enqueue_waited(proc, 'HORO-2070')
        b = self.enqueue('HORO-2071')['id']
        self.assertEqual(self.advance_out()['granted'], [a])
        self.assertEqual(self.states(), ['GRANTED', 'QUEUED'])
        proc.kill()
        proc.wait()
        out = self.advance_out()
        self.assertEqual((out['cancelled'], out['granted']), ([a], [b]))
        self.assertEqual(self.states(), ['CANCELLED', 'GRANTED'])
        self.assertFalse((self.path.parent / 'queue/granted' / a).exists())
        self.assertEqual(self.advance_out()['cancelled'], [])
        cancelled = [r for r in self.receipts() if r['event'] == 'cancelled']
        self.assertEqual([(r['id'], r['was'], r['evidence']) for r in cancelled], [(a, 'GRANTED', 'waiter-exited')])

    def test_dead_waiter_cancels_a_queued_entry(self):
        proc = self.waiter()
        self.holder('job-1')   # the lane is taken, so the entry stays QUEUED
        qid = self.enqueue_waited(proc)
        self.assertEqual(self.states(), ['QUEUED'])
        proc.kill()
        proc.wait()
        self.assertEqual(self.advance_out()['cancelled'], [qid])
        self.assertEqual(self.states(), ['CANCELLED'])

    def test_live_waiter_changes_nothing(self):
        proc = self.waiter()
        qid = self.enqueue_waited(proc)
        out = self.advance_out()
        self.assertEqual((out['cancelled'], out['granted']), ([], [qid]))
        self.assertEqual(self.states(), ['GRANTED'])

    def test_entry_without_waiter_is_never_cancelled(self):
        self.enqueue()
        out = self.advance_out(waiter_token_fn=lambda pid: None)   # every process looks gone
        self.assertEqual(out['cancelled'], [])
        self.assertEqual(self.states(), ['GRANTED'])

    def test_uninspectable_waiter_is_never_cancelled(self):
        proc = self.waiter()
        self.enqueue_waited(proc)

        def broken(pid):
            raise da.ReservationError('ps failed')
        out = self.advance_out(waiter_token_fn=broken)
        self.assertEqual(out['cancelled'], [])
        self.assertNotEqual(self.states(), ['CANCELLED'])

    def test_reused_pid_with_a_new_start_token_cancels(self):
        proc = self.waiter()
        qid = self.enqueue_waited(proc)
        out = self.advance_out(waiter_token_fn=lambda pid: 'Thu Jan  1 00:00:00 2099')
        self.assertEqual(out['cancelled'], [qid])

    def test_claimed_entry_is_never_touched_by_the_waiter_rule(self):
        proc = self.waiter()
        qid = self.enqueue_waited(proc)
        self.advance_out()
        self.assertTrue(self.claim(qid)['ok'])
        proc.kill()
        proc.wait()
        out = self.advance_out()
        self.assertEqual(out['cancelled'], [])
        self.assertEqual(self.entries()[qid]['state'], 'CLAIMED')

    def test_non_ancestor_pid_is_refused_at_enqueue(self):
        proc = self.waiter()
        out = self.enqueue(waiter_pid=proc.pid)
        self.assertFalse(out['ok'])
        self.assertIn('waiter-pid', out['reason'])
        self.assertEqual(self.entries(), {})

    def test_dead_or_invalid_pid_is_refused_at_enqueue(self):
        proc = self.waiter()
        proc.kill()
        proc.wait()
        self.assertFalse(self.enqueue(waiter_pid=proc.pid, ancestor_fn=lambda pid: True)['ok'])
        self.assertFalse(self.enqueue(waiter_pid=0)['ok'])
        self.assertFalse(self.enqueue(waiter_pid=True)['ok'])

    def test_self_and_parent_are_accepted_as_waiter(self):
        self.assertTrue(self.enqueue(ticket='HORO-2070', waiter_pid=os.getpid())['ok'])
        self.assertTrue(self.enqueue(ticket='HORO-2071', waiter_pid=os.getppid())['ok'])

    def test_timezone_change_does_not_cancel_a_live_waiter_but_a_reused_pid_does(self):
        proc = self.waiter()
        qid = self.enqueue_waited(proc)
        stored = self.entries()[qid]['waiter']['start_token']
        tokyo = da.waiter_token(proc.pid, tz='Asia/Tokyo')
        self.assertNotEqual(tokyo, stored)                      # the same process renders differently in another zone
        with unittest.mock.patch.dict(os.environ, {'TZ': 'Asia/Tokyo'}):
            self.assertEqual(da.waiter_token(proc.pid), stored)  # the waiter token is pinned to UTC
            self.assertEqual(self.advance_out()['cancelled'], [])
        self.assertEqual(self.states(), ['GRANTED'])
        reused = lambda pid: 'Thu Jan  1 00:00:01 2099'          # another process (later start) now answers for the stored pid
        self.assertEqual(self.advance_out(waiter_token_fn=reused)['cancelled'], [qid])

    def test_real_ancestor_chain_is_accepted_and_an_unrelated_pid_is_refused(self):
        # Run waiter_identity inside a grandchild of this test process: parent (us) -> child -> grandchild.
        script = ('import sys,os,json;from importlib.util import module_from_spec,spec_from_file_location as s;'
                  'sp=s("da",sys.argv[1]);m=module_from_spec(sp);sp.loader.exec_module(m);'
                  'print(json.dumps([m._waiter_identity(int(a),m.waiter_token,m.process_owner,None)[1] for a in sys.argv[2:]]))')
        wrapper = ('import subprocess,sys;sys.exit(subprocess.call([sys.executable,"-c",sys.argv[1]]+sys.argv[2:]))')
        sleeper = self.waiter()
        dead = self.waiter()
        dead.kill()
        dead.wait()
        out = subprocess.run([sys.executable, '-c', wrapper, script, str(ROOT / 'scripts/disk-admission.py'), str(os.getpid()),
                              str(sleeper.pid), str(dead.pid)], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        accepted, unrelated, gone = json.loads(out.stdout)
        self.assertIsNone(accepted)                                           # the test process is the grandchild's grandparent
        self.assertIn('supervising wrapper', unrelated)
        self.assertIn('not a running process', gone)

    def test_pid_one_and_below_are_rejected(self):
        for pid in (1, 0, -5):
            _, why = da._waiter_identity(pid, da.waiter_token, da.process_owner, lambda p: True)
            self.assertIsNotNone(why, pid)
        self.assertFalse(self.enqueue(waiter_pid=1, ancestor_fn=lambda p: True)['ok'])

    def test_waiter_pid_flag_is_accepted_by_the_cli(self):
        job = ['--', 'cargo', 'build']
        args = da.build_parser().parse_args(['queue', 'enqueue', '--label', 'nda-x', '--ticket', 'HORO-2070', '--repo', 'r',
                                             '--worktree', str(self.worktree), '--harness', 'codex', '--session-id',
                                             '0b1d2e3f-aaaa-bbbb-cccc-1234567890ab', '--bytes', str(GIB), '--waiter-pid',
                                             str(os.getpid())] + job)
        self.assertEqual(args.waiter_pid, os.getpid())

    def refused(self, qid, minutes, memory_ok=False):
        return self.claim(qid, now=self.now + timedelta(minutes=minutes), memory_ok=memory_ok)

    def test_claim_refusal_is_receipted_once_per_window_and_kind(self):
        qid = self.grant()
        for minutes in (0, 1, 9):
            out = self.refused(qid, minutes)
            self.assertEqual((out['ok'], out['exit']), (False, 77))
        refusals = [r for r in self.receipts() if r['event'] == 'claim-refused']
        self.assertEqual([(r['id'], r['kind']) for r in refusals], [(qid, 'memory-gate')])
        self.refused(qid, 11)
        self.assertEqual([r['kind'] for r in self.receipts() if r['event'] == 'claim-refused'], ['memory-gate'] * 2)
        self.assertEqual(self.entries()[qid]['state'], 'GRANTED')   # state untouched

    def test_changed_kind_is_receipted_inside_the_window(self):
        qid = self.grant()
        self.refused(qid, 0)
        out = self.claim(qid, now=self.now + timedelta(minutes=1), free=110 * GIB)   # 110 GiB free cannot hold 20 GiB above the floor
        self.assertEqual(out['exit'], 77)
        self.assertEqual([r['kind'] for r in self.receipts() if r['event'] == 'claim-refused'], ['memory-gate', 'floor'])

    def test_kind_is_a_fixed_enum_and_receipts_carry_no_argv(self):
        self.assertEqual({da._claim_refusal_kind(t) for t in (
            'memory-gate: x', 'over-capacity: y', 'lane-cap: z', 'budget: w', 'grant for q000001 lapsed', 'anything')},
            {'memory-gate', 'floor', 'lane', 'budget', 'other'})
        qid = self.grant()
        self.refused(qid, 0)
        text = (self.path.parent / 'queue/receipts.jsonl').read_text()
        self.assertNotIn(SECRET_ARG, text)
        line = [r for r in self.receipts() if r['event'] == 'claim-refused'][0]
        self.assertEqual(set(line), {'ts', 'event', 'id', 'label', 'tickets', 'kind'})

    def grant(self):
        qid = self.enqueue()['id']
        self.advance()
        return qid

    ARGV = ['cargo', 'nextest', 'run', '--token', SECRET_ARG]

    def claim(self, qid, now=None, memory_ok=True, free=400 * GIB):
        return da.queue_claim(self.path, qid, 'nda-horo-2070', 20 * GIB, self.ARGV, str(self.worktree), lambda: free,
                              pid=os.getpid(), now=now or self.now,
                              memory_fn=lambda: (True, 'ok') if memory_ok else (False, 'memory pressure'),
                              exec_fn=lambda program, args: None)


if __name__ == '__main__':
    unittest.main()
