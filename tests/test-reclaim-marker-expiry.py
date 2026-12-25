#!/usr/bin/env python3
"""HORO-2959: expiry lifecycle of a target-reclaim authorization marker (e.g. horo2679-standing-2026-12): visibility, advance notice, safe expired status.

Synthetic clock only (the system clock is never read or changed). Markers are written into fresh directories under a retained base that this file never
removes: no cleanup is registered, no delete API is called, and nothing outside those directories is touched. `plan`/`apply`/builds/admission are not run;
`apply` is exercised only up to its refusal. The standing marker's exact fields are reproduced from the owner-written file as read on 2026-12-25.
"""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import calendar
import io
import contextlib
import json
import os
import re
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]


def load(name, file):
    spec = spec_from_file_location(name, ROOT / 'scripts' / file)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tr = load('target_reclaim_exp', 'target-reclaim.py')
so = load('scheduler_observe_exp', 'scheduler-observe.py')
BASE = os.environ.get('RECLAIM_EXPIRY_TEST_OUT') or tempfile.mkdtemp(prefix='reclaim-expiry-test-')   # kept: nothing here removes it
EXPIRES = '2027-01-01T00:00:00Z'
DEADLINE = calendar.timegm(time.strptime(EXPIRES, '%Y-%m-%dT%H:%M:%SZ'))
DAY = 86400
STANDING = {'authorization_id': 'horo2679-standing-2026-12', 'cap_gib': 100.0, 'started': '2026-12-20T14:50:00Z', 'root': '/Users/bryant/Bryant-Developments',
            'expires': EXPIRES, 'allow_release': False, 'min_idle_hours': 72, 'source': 'standing directive (fields only; text omitted)'}


def fresh():
    return tempfile.mkdtemp(prefix='m-', dir=BASE)


def write_marker(directory, doc=None, mode=0o600):
    doc = dict(STANDING if doc is None else doc)
    path = os.path.join(directory, 'target-reclaim-consumed-%s.json' % doc['authorization_id'])
    with open(path, 'w') as f:
        json.dump(doc, f)
    os.chmod(path, mode)
    return path


class MarkerState(unittest.TestCase):
    def setUp(self):
        self.dir = fresh()
        write_marker(self.dir)
        self.id = STANDING['authorization_id']

    def at(self, seconds_before_deadline):
        return tr.marker_status(self.dir, self.id, DEADLINE - seconds_before_deadline)

    def test_long_before_the_notice_window_it_is_valid_with_exact_scope_and_deadline(self):
        s = self.at(30 * DAY)
        self.assertEqual((s['state'], s['expires'], s['remaining_s'], s['cap_gib'], s['allow_release'], s['min_idle_hours'], s['root'], s['started']),
                         ('valid', EXPIRES, 30 * DAY, 100.0, False, 72.0, '/Users/bryant/Bryant-Developments', '2026-12-20T14:50:00Z'))
        self.assertNotIn('renewal', s)

    def test_one_second_outside_the_window_is_valid_and_exactly_on_it_is_expiring(self):
        self.assertEqual(self.at(tr.NOTICE_WINDOW_S + 1)['state'], 'valid')
        edge = self.at(tr.NOTICE_WINDOW_S)
        self.assertEqual(edge['state'], 'expiring'); self.assertIn('renewal', edge)

    def test_the_observed_state_on_2026_12_25_is_expiring_with_about_six_days_left(self):
        s = tr.marker_status(self.dir, self.id, calendar.timegm((2026, 12, 25, 12, 41, 44)))
        self.assertEqual(s['state'], 'expiring'); self.assertEqual(s['remaining_s'], DEADLINE - calendar.timegm((2026, 12, 25, 12, 41, 44)))
        self.assertTrue(6 * DAY < s['remaining_s'] < 7 * DAY)

    def test_the_second_before_the_deadline_is_expiring_and_the_deadline_itself_is_expired(self):
        self.assertEqual(self.at(1)['state'], 'expiring')
        at = self.at(0); self.assertEqual((at['state'], at['remaining_s']), ('expired', 0))
        after = tr.marker_status(self.dir, self.id, DEADLINE + 5 * DAY)
        self.assertEqual((after['state'], after['remaining_s']), ('expired', -5 * DAY))

    def test_the_renewal_text_names_the_smallest_decision_and_says_nothing_else_is_affected(self):
        text = self.at(DAY)['renewal']
        for part in ('new authorization id', 'cap 100 GiB', 'allow_release false', 'min_idle_hours 72', 'never writes, renews or extends', 'unaffected'):
            self.assertIn(part, text)
        self.assertIn('before ' + EXPIRES, text); self.assertIn('after ' + EXPIRES, tr.marker_status(self.dir, self.id, DEADLINE + 1)['renewal'])

    def test_unreadable_markers_report_the_precise_state_not_valid(self):
        empty = fresh()
        self.assertEqual(tr.marker_status(empty, self.id, DEADLINE - DAY)['state'], 'absent')
        loose = fresh(); write_marker(loose, mode=0o666)
        self.assertEqual(tr.marker_status(loose, self.id, DEADLINE - DAY)['state'], 'unsafe')
        for doc in (dict(STANDING, cap_gib=0), dict(STANDING, allow_release='no'), dict(STANDING, expires='soon'), dict(STANDING, started='')):
            bad = fresh(); write_marker(bad, doc)
            self.assertEqual(tr.marker_status(bad, self.id, DEADLINE - DAY)['state'], 'invalid', doc)
        mismatch = fresh(); path = write_marker(mismatch, dict(STANDING, authorization_id='someone-else'))
        os.link(path, os.path.join(mismatch, 'target-reclaim-consumed-%s.json' % self.id))      # a file named for this id whose content names another id
        self.assertEqual(tr.marker_status(mismatch, self.id, DEADLINE - DAY)['state'], 'invalid')

    def test_marker_status_writes_nothing(self):
        before = sorted(os.listdir(self.dir)); path = os.path.join(self.dir, 'target-reclaim-consumed-%s.json' % self.id)
        stamp = os.stat(path).st_mtime_ns
        for ahead in (30 * DAY, DAY, 0, -DAY):
            tr.marker_status(self.dir, self.id, DEADLINE - ahead)
        self.assertEqual((sorted(os.listdir(self.dir)), os.stat(path).st_mtime_ns), (before, stamp))


class ApplyStillRefuses(unittest.TestCase):
    """read_marker keeps its exact refusals (the refactor shares one parser)."""
    class Clock:
        def __init__(self, now): self._now = now
        def now(self): return self._now

    def setUp(self):
        self.dir = fresh(); write_marker(self.dir); self.id = STANDING['authorization_id']; self.root = os.path.realpath(STANDING['root'])

    def refusal(self, now, cap=100.0, root=None):
        with self.assertRaises(tr.Refused) as caught:
            tr.read_marker(self.dir, self.id, cap, root or self.root, self.Clock(now))
        return str(caught.exception)

    def test_before_the_deadline_the_marker_authorizes_exactly_its_scope(self):
        got = tr.read_marker(self.dir, self.id, 100.0, self.root, self.Clock(DEADLINE - DAY))
        self.assertEqual((got['cap_bytes'], got['allow_release'], got['min_idle_hours']), (100 * 2**30, False, 72.0))

    def test_at_and_after_the_deadline_apply_is_refused_as_expired(self):
        self.assertEqual(self.refusal(DEADLINE), 'authorization-expired')
        self.assertEqual(self.refusal(DEADLINE + 3600), 'authorization-expired')

    def test_other_refusals_and_their_order_are_unchanged(self):
        self.assertEqual(self.refusal(DEADLINE - DAY, cap=50.0), 'cap-differs-from-marker')
        self.assertEqual(self.refusal(DEADLINE - DAY, root='/elsewhere'), 'root-differs-from-marker')
        self.assertEqual(self.refusal(DEADLINE + 1, cap=50.0), 'authorization-expired')      # expiry is judged before the cap, as before


class StatusCommand(unittest.TestCase):
    def test_status_output_carries_the_marker_state_with_and_without_a_ledger(self):
        directory = fresh(); write_marker(directory)

        class Clock:
            def __init__(self, now): self.t = now
            def now(self): return self.t
        for now, state in ((DEADLINE - 30 * DAY, 'valid'), (DEADLINE - 2 * DAY, 'expiring'), (DEADLINE + 1, 'expired')):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = tr.main(['status', '--authorization-id', STANDING['authorization_id'], '--ledger-dir', directory], runner=Clock(now))
            rec = json.loads(out.getvalue().splitlines()[-1])
            self.assertEqual(rc, 0); self.assertEqual((rec['marker_present'], rec['ledger_exists'], rec['marker']['state']), (True, False, state))


class Observer(unittest.TestCase):
    """scheduler-observe (the read-only observer the supervisor tick already runs) raises each marker transition once."""
    def observe(self, directory, ahead):
        return so.observe_reclaim_marker(directory, now=DEADLINE - ahead)

    def test_the_observer_reports_the_newest_marker_and_its_state(self):
        directory = fresh(); write_marker(directory)
        write_marker(directory, dict(STANDING, authorization_id='horo2679-standing-2026-11', started='2026-11-01T00:00:00Z', expires='2026-12-01T00:00:00Z'))
        self.assertEqual(self.observe(directory, 3 * DAY), {'id': 'horo2679-standing-2026-12', 'state': 'expiring'})
        self.assertEqual(self.observe(directory, -DAY), {'id': 'horo2679-standing-2026-12', 'state': 'expired'})
        self.assertEqual(self.observe(directory, 20 * DAY), {'id': 'horo2679-standing-2026-12', 'state': 'valid'})
        self.assertEqual(self.observe(fresh(), 0), {'id': '', 'state': 'none'})
        self.assertEqual(self.observe(os.path.join(fresh(), 'missing'), 0), {'id': '', 'state': 'none'})

    def delta(self, old_state, new_state, old_id='horo2679-standing-2026-12', new_id='horo2679-standing-2026-12'):
        return so.delta({'reclaim': {'id': old_id, 'state': old_state}}, {'reclaim': {'id': new_id, 'state': new_state}})

    def test_each_transition_raises_one_actionable_line_and_an_unchanged_state_raises_none(self):
        notify, _ = self.delta('valid', 'expiring'); self.assertEqual(notify, ['reclaim marker horo2679-standing-2026-12 expiring: renewal decision due'])
        notify, _ = self.delta('expiring', 'expired')
        self.assertEqual(len(notify), 1); self.assertIn('expired: reclaim apply refused, other work unaffected, renewal decision needed', notify[0])
        self.assertEqual(self.delta('expiring', 'expiring'), ([], [])); self.assertEqual(self.delta('expired', 'expired'), ([], []))
        self.assertEqual(self.delta('valid', 'valid'), ([], []))

    def test_a_renewal_with_a_new_id_is_reported_once_as_renewed(self):
        notify, _ = self.delta('expired', 'valid', new_id='horo2679-standing-2027-01')
        self.assertEqual(notify, ['reclaim marker renewed (horo2679-standing-2027-01)'])
        self.assertEqual(self.delta('valid', 'valid', new_id='horo2679-standing-2027-01'), ([], []))

    def test_the_observer_line_is_in_the_observers_closed_character_set(self):
        for state in ('expiring', 'expired', 'invalid', 'unsafe'):
            self.assertEqual(so.SAFE.sub('', so.reclaim_phrase({'id': 'horo2679-standing-2026-12', 'state': state})), so.reclaim_phrase({'id': 'horo2679-standing-2026-12', 'state': state}))

    def test_a_marker_already_due_at_the_first_baseline_is_reported_once_through_run(self):
        directory = fresh(); write_marker(directory)
        state = os.path.join(fresh(), 'last.json')
        queue, sup = fresh(), fresh()
        with open(os.path.join(queue, 'receipts.jsonl'), 'w') as f: f.write('')
        with open(os.path.join(sup, 'telegram-health.json'), 'w') as f: json.dump({'status': 'running', 'completed_poll_batches': 1}, f)
        with open(os.path.join(sup, 'incident-status.json'), 'w') as f: json.dump({'open_incidents': []}, f)
        monitor = os.path.join(fresh(), 'monitor.json')
        with open(monitor, 'w') as f: f.write('{}')
        argv = ['--state', state, '--queue-dir', queue, '--monitor-status', monitor, '--supervisor-dir', sup, '--reclaim-dir', directory, '--no-prs',
                '--failure-file', os.path.join(fresh(), 'failures.json')]
        real = so.observe_reclaim_marker
        so.observe_reclaim_marker = lambda d, now=None: real(d, now=DEADLINE - 3 * DAY)
        self.addCleanup(setattr, so, 'observe_reclaim_marker', real)
        lines = []
        for _ in range(2):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                so.main(argv, environ={})
            lines.append(out.getvalue().strip())
        self.assertIn('reclaim marker horo2679-standing-2026-12 expiring: renewal decision due', lines[0])
        self.assertEqual(lines[1], 'NO_CHANGE')


class OrdinaryWorkUnaffected(unittest.TestCase):
    """A lapsed authorization must not touch admission, builds, memory gates or any other tool: only target-reclaim reads the marker."""
    def test_no_other_script_reads_a_reclaim_marker_except_the_read_only_observer(self):
        readers = sorted(p.name for p in (ROOT / 'scripts').rglob('*') if p.is_file() and p.suffix in ('.py', '.sh', '') and
                         'target-reclaim-consumed' in p.read_text(errors='ignore'))
        self.assertEqual(readers, ['scheduler-observe.py', 'target-reclaim.py'])

    def test_admission_and_launchers_do_not_mention_the_marker_or_the_reclaim_tool(self):
        for name in ('disk-admission.py', 'memory-admission.py', 'heavy-run', 'la-cargo', 'admission-monitor.py', 'external_default.py'):
            text = (ROOT / 'scripts' / name).read_text()
            self.assertNotIn('target-reclaim-consumed', text, name); self.assertNotIn('marker_status', text, name)

    def test_the_observer_cannot_fail_the_run_on_an_expired_marker(self):
        directory = fresh(); write_marker(directory)
        self.assertEqual(so.observe_reclaim_marker(directory, now=DEADLINE + 40 * DAY)['state'], 'expired')   # returns a state; never raises


if __name__ == '__main__':
    unittest.main()
