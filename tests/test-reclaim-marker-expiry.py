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
REAL_OBSERVE = so.observe_reclaim_marker
BASE = os.environ.get('RECLAIM_EXPIRY_TEST_OUT') or tempfile.mkdtemp(prefix='reclaim-expiry-test-')   # kept: nothing here removes it
EXPIRES = '2027-01-01T00:00:00Z'
DEADLINE = calendar.timegm(time.strptime(EXPIRES, '%Y-%m-%dT%H:%M:%SZ'))
DAY = 86400
STANDING = {'authorization_id': 'horo2679-standing-2026-12', 'cap_gib': 100.0, 'started': '2026-12-20T14:50:00Z', 'root': '/Users/bryant/Bryant-Developments',
            'expires': EXPIRES, 'allow_release': False, 'min_idle_hours': 72, 'source': 'standing directive (fields only; text omitted)'}


def read_json(path):
    with open(path) as f:
        return json.load(f)


def fresh():
    return tempfile.mkdtemp(prefix='m-', dir=BASE)


def write_marker(directory, doc=None, mode=0o600):
    doc = dict(STANDING if doc is None else doc)
    path = os.path.join(directory, 'target-reclaim-consumed-%s.json' % doc['authorization_id'])
    with open(path, 'w') as f:
        json.dump(doc, f)
    os.chmod(path, mode)
    return path


# Shaped like a timestamp, ranking above the real 2026-12-20 marker as text, yet not a complete real UTC time.
IMPOSSIBLE_STARTED = ('2099-02-30T00:00:00Z', '2099-13-01T00:00:00Z', '2099-12-31T24:00:00Z', '2099-12-31T23:59:59Z\n', '2099-12-31T23:59:59Z ',
                      ' 2099-12-31T23:59:59Z', '0000-01-01T00:00:00Z', '2099-04-31T10:00:00Z', '2099-12-31T23:60:60Z',
                      '2099-12-31T23:59:60Z', '2099-12-31T23:59:61Z', '2026-12-23T00:00:60Z', '2026-12-23T00:00:61Z',
                      '\u0662\u0660\u0669\u0669-12-31T23:59:59Z', '\uff12\uff10\uff19\uff19-12-31T23:59:59Z')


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
        for text in (self.at(DAY)['renewal'], tr.marker_status(self.dir, self.id, DEADLINE + 1)['renewal']):
            for part in ('new authorization id', 'cap 100 GiB', 'allow_release false', 'min_idle_hours 72', 'never writes, renews or extends', 'unaffected'):
                self.assertIn(part, text)

    def test_the_message_matches_what_apply_does_one_second_before_and_at_the_deadline(self):
        class Clock:
            def __init__(self, now): self.t = now
            def now(self): return self.t
        root = os.path.realpath(STANDING['root'])
        before, at = self.at(1), self.at(0)
        # one second before the deadline apply still accepts the marker, so the text must not say it refuses now
        self.assertEqual(tr.read_marker(self.dir, self.id, 100.0, root, Clock(DEADLINE - 1))['cap_bytes'], 100 * 2**30)
        self.assertEqual(before['state'], 'expiring')
        self.assertIn('stays valid until that deadline', before['renewal']); self.assertIn('will refuse with authorization-expired at and after it', before['renewal'])
        self.assertNotIn('refuses with', before['renewal']); self.assertIn('before ' + EXPIRES, before['renewal'])
        # at the deadline apply refuses, and only now is the refusal stated in the present tense
        with self.assertRaises(tr.Refused) as caught:
            tr.read_marker(self.dir, self.id, 100.0, root, Clock(DEADLINE))
        self.assertEqual(str(caught.exception), 'authorization-expired')
        self.assertEqual(at['state'], 'expired')
        self.assertIn('`apply` refuses with authorization-expired', at['renewal']); self.assertNotIn('stays valid', at['renewal']); self.assertIn('expired at ' + EXPIRES, at['renewal'])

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
        self.assertEqual(self.observe(directory, 3 * DAY), {'id': 'horo2679-standing-2026-12', 'state': 'expiring', 'unreadable': 0})
        self.assertEqual(self.observe(directory, -DAY), {'id': 'horo2679-standing-2026-12', 'state': 'expired', 'unreadable': 0})
        self.assertEqual(self.observe(directory, 20 * DAY), {'id': 'horo2679-standing-2026-12', 'state': 'valid', 'unreadable': 0})
        self.assertEqual(self.observe(fresh(), 0), {'id': '', 'state': 'none', 'unreadable': 0})
        self.assertEqual(self.observe(os.path.join(fresh(), 'missing'), 0), {'id': '', 'state': 'none', 'unreadable': 0})

    def test_an_unreadable_marker_file_never_replaces_or_hides_a_readable_markers_state(self):
        directory = fresh(); write_marker(directory)                                            # readable, expiring in 3 days
        path = os.path.join(directory, 'target-reclaim-consumed-OLD.json')
        with open(path, 'w') as f: f.write('{}')
        os.chmod(path, 0o644)                                                                     # unsafe and invalid: the reviewer's probe
        self.assertEqual(self.observe(directory, 3 * DAY), {'id': 'horo2679-standing-2026-12', 'state': 'expiring', 'unreadable': 1})
        corrupt = os.path.join(directory, 'target-reclaim-consumed-horo2679-standing-2027-01.json')
        with open(corrupt, 'w') as f: f.write('{not json')
        os.chmod(corrupt, 0o600)
        self.assertEqual(self.observe(directory, 3 * DAY), {'id': 'horo2679-standing-2026-12', 'state': 'expiring', 'unreadable': 2})

    def test_a_marker_with_an_unorderable_started_is_counted_and_never_breaks_the_comparison(self):
        for bad in (123, ['x'], {'a': 1}, True, 'yesterday', '2026-12-20', *IMPOSSIBLE_STARTED):
            directory = fresh(); write_marker(directory)                                              # the readable, expiring marker
            write_marker(directory, dict(STANDING, authorization_id='weird', started=bad))              # truthy but not an orderable timestamp
            got = self.observe(directory, 3 * DAY)
            self.assertEqual(got, {'id': 'horo2679-standing-2026-12', 'state': 'expiring', 'unreadable': 1}, bad)
            self.assertTrue(so.valid_fingerprint({'reclaim': got}))

    def test_parse_started_accepts_only_a_complete_real_utc_timestamp(self):
        self.assertEqual(so.parse_started('2026-12-20T14:50:00Z'), calendar.timegm((2026, 12, 20, 14, 50, 0)))
        self.assertEqual(so.parse_started('2024-02-29T00:00:00Z'), calendar.timegm((2024, 2, 29, 0, 0, 0)))          # a real leap day
        for bad in IMPOSSIBLE_STARTED + ('2025-02-29T00:00:00Z', '', None, 5, '2026-12-20T14:50:00'):
            self.assertIsNone(so.parse_started(bad), repr(bad))

    def test_the_real_marker_stays_visible_beside_each_impossible_or_trailing_newline_started(self):
        for bad in IMPOSSIBLE_STARTED:
            directory = fresh(); write_marker(directory)                                              # the real marker: started 2026-12-20, expiring in 3 days
            write_marker(directory, dict(STANDING, authorization_id='ghost', started=bad))
            self.assertEqual(self.observe(directory, 3 * DAY), {'id': 'horo2679-standing-2026-12', 'state': 'expiring', 'unreadable': 1}, repr(bad))

    def test_a_leap_second_started_never_rolls_into_the_next_minute_and_displaces_the_expiring_marker(self):
        for bad in ('2026-12-23T00:00:60Z', '2026-12-23T00:00:61Z'):                                  # otherwise ordinary date and minute
            self.assertIsNone(so.parse_started(bad), bad)
            directory = fresh(); write_marker(directory)                                              # the real marker, expiring in 1 day at DEADLINE - DAY
            write_marker(directory, dict(STANDING, authorization_id='ghost', started=bad, expires='2027-02-01T00:00:00Z'))   # a later deadline
            self.assertEqual(self.observe(directory, DAY), {'id': 'horo2679-standing-2026-12', 'state': 'expiring', 'unreadable': 1}, bad)

    def test_a_deeply_nested_or_oversized_marker_file_is_counted_and_never_hides_the_real_marker(self):
        for name, body in (('nested', '[' * 200000 + ']' * 200000), ('huge', ' ' * (so.MARKER_MAX_BYTES + 1) + '{}')):
            directory = fresh(); write_marker(directory)
            path = os.path.join(directory, 'target-reclaim-consumed-%s.json' % name)
            with open(path, 'w') as f:
                f.write(body)
            os.chmod(path, 0o600)
            self.assertEqual(self.observe(directory, 3 * DAY), {'id': 'horo2679-standing-2026-12', 'state': 'expiring', 'unreadable': 1}, name)

    def test_the_reported_id_keeps_all_64_characters_a_marker_id_may_have(self):
        directory = fresh(); long_id = 'a' * 63 + 'b'
        write_marker(directory, dict(STANDING, authorization_id=long_id))
        self.assertEqual(self.observe(directory, 3 * DAY)['id'], long_id)

    def test_a_real_newer_marker_still_outranks_an_older_real_one(self):
        directory = fresh(); write_marker(directory)
        write_marker(directory, dict(STANDING, authorization_id='horo2679-standing-2027-01', started='2026-12-31T00:00:00Z', expires='2027-02-01T00:00:00Z'))
        self.assertEqual(self.observe(directory, 3 * DAY)['id'], 'horo2679-standing-2027-01')

    def test_a_directory_whose_only_marker_has_a_truthy_unrankable_started_still_reports_its_deadline_state(self):
        # apply only needs a truthy started, so such a marker is honored by apply; the observer must not report it as absent.
        for bad in (777, 'yesterday', '2026-12-23T00:00:61Z', ['x'], '\u0662\u0660\u0669\u0669-12-31T23:59:59Z'):
            for ahead, state in ((20 * DAY, 'valid'), (3 * DAY, 'expiring'), (-DAY, 'expired')):
                directory = fresh(); write_marker(directory, dict(STANDING, started=bad))
                got = self.observe(directory, ahead)
                self.assertEqual(got, {'id': 'horo2679-standing-2026-12', 'state': state, 'unreadable': 1}, (bad, state))
                self.assertTrue(so.valid_fingerprint({'reclaim': got}))

    def test_an_unreadable_only_directory_is_still_none_with_a_count(self):
        directory = fresh()
        path = os.path.join(directory, 'target-reclaim-consumed-broken.json')
        with open(path, 'w') as f:
            f.write('{not json')
        os.chmod(path, 0o600)
        self.assertEqual(self.observe(directory, 3 * DAY), {'id': '', 'state': 'none', 'unreadable': 1})

    def test_the_unreadable_phrase_does_not_claim_apply_rejects_an_unrankable_started(self):
        text = so.unreadable_phrase({'unreadable': 1})
        self.assertNotIn('never used by apply', text)
        self.assertIn('unrankable', text); self.assertIn('apply may still accept', text); self.assertNotIn('/', text)

    def test_a_full_run_still_reports_the_readable_markers_expiry_beside_an_unorderable_one(self):
        h = Harness(self, ahead=3 * DAY)
        write_marker(h.directory, dict(STANDING, authorization_id='weird', started=['x']))
        first = h.run()
        self.assertIn(EXPIRING, first); self.assertIn('reclaim marker file(s) unreadable or unrankable (1)', first)
        self.assertEqual((h.run(), h.run()), ('NO_CHANGE', 'NO_CHANGE'))

    def test_only_unreadable_markers_give_none_with_a_count(self):
        directory = fresh(); path = os.path.join(directory, 'target-reclaim-consumed-X.json')
        with open(path, 'w') as f: f.write('[]')
        os.chmod(path, 0o600)
        self.assertEqual(self.observe(directory, 0), {'id': '', 'state': 'none', 'unreadable': 1})

    def test_a_marker_that_vanishes_between_listing_and_reading_is_skipped_not_reported(self):
        directory = fresh(); write_marker(directory)
        real_listdir = os.listdir
        so.os.listdir = lambda d: real_listdir(d) + ['target-reclaim-consumed-ghost.json']
        self.addCleanup(setattr, so.os, 'listdir', real_listdir)
        self.assertEqual(self.observe(directory, 3 * DAY), {'id': 'horo2679-standing-2026-12', 'state': 'expiring', 'unreadable': 0})
        only_ghost = fresh()
        so.os.listdir = lambda d: ['target-reclaim-consumed-ghost.json']
        self.assertEqual(self.observe(only_ghost, 3 * DAY), {'id': '', 'state': 'none', 'unreadable': 0})
        self.assertTrue(so.valid_fingerprint({'reclaim': self.observe(only_ghost, 3 * DAY)}))

    def delta(self, old_state, new_state, old_id='horo2679-standing-2026-12', new_id='horo2679-standing-2026-12'):
        return so.delta({'reclaim': {'id': old_id, 'state': old_state}}, {'reclaim': {'id': new_id, 'state': new_state}})

    def test_each_transition_raises_one_actionable_line_and_an_unchanged_state_raises_none(self):
        notify, _ = self.delta('valid', 'expiring'); self.assertEqual(notify, ['reclaim marker horo2679-standing-2026-12 expiring: renewal decision due'])
        notify, _ = self.delta('expiring', 'expired')
        self.assertEqual(len(notify), 1); self.assertIn('expired: reclaim apply refused, other work unaffected, renewal decision needed', notify[0])
        self.assertEqual(self.delta('expiring', 'expiring'), ([], [])); self.assertEqual(self.delta('expired', 'expired'), ([], []))
        self.assertEqual(self.delta('valid', 'valid'), ([], []))

    def test_a_rising_unreadable_count_is_reported_once_and_an_unchanged_one_is_quiet(self):
        base = {'id': 'horo2679-standing-2026-12', 'state': 'valid'}
        notify, _ = so.delta({'reclaim': dict(base, unreadable=0)}, {'reclaim': dict(base, unreadable=1)})
        self.assertEqual(notify, [so.unreadable_phrase({'unreadable': 1})])
        self.assertEqual(so.delta({'reclaim': dict(base, unreadable=1)}, {'reclaim': dict(base, unreadable=1)}), ([], []))
        self.assertEqual(so.delta({'reclaim': base}, {'reclaim': dict(base, unreadable=0)}), ([], []))      # an older state without the field counts as 0

    def test_a_renewal_with_a_new_id_is_reported_once_as_renewed(self):
        notify, _ = self.delta('expired', 'valid', new_id='horo2679-standing-2027-01')
        self.assertEqual(notify, ['reclaim marker renewed (horo2679-standing-2027-01)'])
        self.assertEqual(self.delta('valid', 'valid', new_id='horo2679-standing-2027-01'), ([], []))

    def test_the_observer_line_is_in_the_observers_closed_character_set(self):
        for text in [so.reclaim_phrase({'id': 'horo2679-standing-2026-12', 'state': s}) for s in ('expiring', 'expired')] + [so.unreadable_phrase({'unreadable': 2})]:
            self.assertEqual(so.SAFE.sub('', text), text)

class Harness:
    """A full observer run (so.main) against fresh retained directories, with the marker clock injected."""
    def __init__(self, test, ahead=3 * DAY, marker=True):
        self.test = test
        self.directory = fresh()
        if marker:
            write_marker(self.directory)
        self.state = os.path.join(fresh(), 'last.json')
        self.queue, self.sup = fresh(), fresh()
        with open(os.path.join(self.queue, 'receipts.jsonl'), 'w') as f: f.write('')
        with open(os.path.join(self.sup, 'telegram-health.json'), 'w') as f: json.dump({'status': 'running', 'completed_poll_batches': 1}, f)
        with open(os.path.join(self.sup, 'incident-status.json'), 'w') as f: json.dump({'open_incidents': []}, f)
        self.monitor = os.path.join(fresh(), 'monitor.json')
        with open(self.monitor, 'w') as f: f.write('{}')
        self.failures = os.path.join(fresh(), 'failures.json')
        self.ahead, self.raises = ahead, False

        def fake(directory, now=None):
            if self.raises:
                raise OSError('reclaim directory unreadable')
            return REAL_OBSERVE(directory, now=DEADLINE - self.ahead)
        so.observe_reclaim_marker = fake
        test.addCleanup(setattr, so, 'observe_reclaim_marker', REAL_OBSERVE)

    def argv(self):
        return ['--state', self.state, '--queue-dir', self.queue, '--monitor-status', self.monitor, '--supervisor-dir', self.sup,
                '--reclaim-dir', self.directory, '--no-prs', '--failure-file', self.failures]

    def run(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            so.main(self.argv(), environ={})
        return out.getvalue().strip()


EXPIRING = 'reclaim marker horo2679-standing-2026-12 expiring: renewal decision due'
EXPIRED = 'reclaim marker horo2679-standing-2026-12 expired: reclaim apply refused, other work unaffected, renewal decision needed'


class RunAndMigration(unittest.TestCase):
    def test_a_marker_already_due_at_the_first_baseline_is_reported_once(self):
        h = Harness(self)
        first = h.run()
        self.assertTrue(first.startswith('CHANGE: ') and EXPIRING in first, first)
        self.assertEqual((h.run(), h.run()), ('NO_CHANGE', 'NO_CHANGE'))

    def test_an_older_valid_state_without_the_reclaim_source_still_reports_an_imminent_expiry_exactly_once(self):
        for ahead, phrase in ((3 * DAY, EXPIRING), (-DAY, EXPIRED)):
            h = Harness(self, ahead=ahead)
            so.save_state(h.state, {'prs': []}, {})                         # a schema-1 fingerprint written before this source existed
            first = h.run()
            self.assertEqual(first.count('reclaim marker'), 1, first); self.assertIn(phrase, first)
            self.assertEqual((h.run(), h.run()), ('NO_CHANGE', 'NO_CHANGE'))

    def test_an_older_valid_state_with_a_valid_marker_stays_quiet_and_then_records_it(self):
        h = Harness(self, ahead=30 * DAY)
        so.save_state(h.state, {'prs': []}, {})
        self.assertNotIn('reclaim', h.run()); self.assertEqual(h.run(), 'NO_CHANGE')
        self.assertEqual(read_json(h.state)['fingerprint']['reclaim'], {'id': 'horo2679-standing-2026-12', 'state': 'valid', 'unreadable': 0})
        h.ahead = 3 * DAY                                                    # the later transition is still caught by the normal comparison
        self.assertIn(EXPIRING, h.run()); self.assertEqual(h.run(), 'NO_CHANGE')

    def test_a_full_older_state_from_a_real_run_is_migrated_the_same_way(self):
        h = Harness(self, ahead=3 * DAY)
        h.raises = True; h.run()                                             # a run whose reclaim source failed: queue, monitor and supervisor recorded, reclaim absent
        self.assertNotIn('reclaim', read_json(h.state)['fingerprint'])
        h.raises = False
        self.assertIn(EXPIRING, h.run()); self.assertEqual(h.run(), 'NO_CHANGE')

    def test_a_source_that_failed_until_now_reports_the_due_marker_once_when_it_first_reads(self):
        h = Harness(self, ahead=-2 * DAY)
        h.raises = True
        self.assertEqual(h.run(), 'QUIET')                                   # the first failure of a source is quiet, as for every source
        h.raises = False
        first = h.run()
        self.assertEqual(first.count('reclaim marker'), 1); self.assertIn(EXPIRED, first)
        self.assertEqual(h.run(), 'NO_CHANGE')

    def test_other_sources_and_their_error_counts_survive_the_migration(self):
        h = Harness(self, ahead=3 * DAY)
        h.queue = os.path.join(fresh(), 'missing-queue')                      # the queue source cannot be read
        so.save_state(h.state, {'prs': []}, {'queue': {'class': 'FileNotFoundError', 'count': 1}})
        line = h.run()
        self.assertIn('source queue unreadable (FileNotFoundError) twice running', line); self.assertIn(EXPIRING, line)
        stored = read_json(h.state)
        self.assertEqual(stored['errors']['queue'], {'class': 'FileNotFoundError', 'count': 2})
        self.assertEqual(stored['fingerprint']['reclaim']['state'], 'expiring')
        self.assertIn('monitor', stored['fingerprint']); self.assertIn('supervisor', stored['fingerprint'])

    def test_a_leftover_unreadable_marker_does_not_hide_an_expiring_one_through_a_full_run(self):
        h = Harness(self, ahead=3 * DAY)
        path = os.path.join(h.directory, 'target-reclaim-consumed-OLD.json')
        with open(path, 'w') as f: f.write('{}')
        os.chmod(path, 0o644)
        first = h.run()
        self.assertIn(EXPIRING, first); self.assertIn('reclaim marker file(s) unreadable or unrankable (1)', first)
        self.assertEqual((h.run(), h.run()), ('NO_CHANGE', 'NO_CHANGE'))
        h.ahead = -DAY                                                                                  # the readable marker lapses: still reported once despite the leftover file
        self.assertIn(EXPIRED, h.run()); self.assertEqual(h.run(), 'NO_CHANGE')

    def test_no_marker_at_all_is_quiet_after_migration(self):
        h = Harness(self, marker=False)
        so.save_state(h.state, {'prs': []}, {})
        self.assertEqual((h.run(), h.run()), ('NO_CHANGE', 'NO_CHANGE'))
        self.assertEqual(read_json(h.state)['fingerprint']['reclaim'], {'id': '', 'state': 'none', 'unreadable': 0})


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
