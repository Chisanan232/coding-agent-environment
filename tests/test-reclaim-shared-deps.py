#!/usr/bin/env python3
"""The committed bounded deps reclaim script (SPE-217): hard limits, refusals, evidence, pinned machinery, test hooks only outside -I."""
from importlib.util import module_from_spec, spec_from_file_location
import hashlib
import json
import os
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/maintenance/reclaim-shared-deps.py'
spec = spec_from_file_location('reclaim_deps', SCRIPT)
rd = module_from_spec(spec)
spec.loader.exec_module(rd)

OLD = time.time() - 5 * 86400
H = 'a' * 16


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = str(Path(self.temp.name).resolve())
        self.target = os.path.join(self.home, '.cargo/shared-target')
        self.deps = Path(self.target, 'debug/deps')
        self.deps.mkdir(parents=True)
        Path(self.target, 'CACHEDIR.TAG').write_text('Signature: 8a477f597d28d172789f06886806bc55\n')
        Path(self.target, 'debug/.cargo-lock').write_text('')
        self.fake = Path(self.home) / 'fake-lsof'
        self.lsof('exit 1')
        self.env = {'CAE_RECLAIM_TEST_ROOT': self.home, 'CAE_RECLAIM_TEST_LSOF': str(self.fake)}
        self.crate('rootless', H, None)
        self.out = Path(self.home, '.cache/coding-agent-environment/reclaim')
        self.out.mkdir(parents=True)
        self.marker().write_text(json.dumps({'authorization': rd.AUTHORIZATION_ID, 'cap_gib': 60.0, 'started': '2026-12-10T05:00:00Z', 'pid': 1}))
        patcher = unittest.mock.patch.object(rd, 'MIN_PRODUCTIVE_GIB', 0.0)     # the fixtures are a few KiB
        patcher.start()
        self.addCleanup(patcher.stop)
        # The shipped authorization starts empty; these cases exercise the generic ledger mechanism through the legacy-seed path, so they
        # run with the earlier Option A figures. ShippedAuthorization below pins the real constants.
        for name, value in (('CAP_GIB', 60.0), ('SEED_ESTIMATE_GIB', 34.125), ('SEED_MEASURED_GIB', 33.9), ('SEED_CHARGED_GIB', 36.6),
                            ('SEED_EVIDENCE', 'deps-evidence-20261210T055645Z.json')):
            seed_patch = unittest.mock.patch.object(rd, name, value)
            seed_patch.start()
            self.addCleanup(seed_patch.stop)

    def marker(self):
        return self.out / ('deps-consumed-%s.json' % rd.AUTHORIZATION_ID)

    def ledger(self):
        return json.loads((self.out / ('deps-budget-%s.json' % rd.AUTHORIZATION_ID)).read_text())

    def lsof(self, body):
        self.fake.write_text('#!/bin/sh\n' + body + '\n')
        self.fake.chmod(0o755)

    def opened(self, *entries):
        self.lsof('; '.join('echo p%d; echo c%s; echo n%s/%s' % (100 + i, comm, self.target, rel) for i, (comm, rel) in enumerate(entries)))

    def crate(self, stem, digest, root, files=('rlib', 'rmeta', 'd', 'x.cgu.0.rcgu.o'), old=True):
        for suffix in files:
            path = self.deps / ('%s-%s.%s' % (stem, digest, suffix))
            if suffix == 'd':
                path.write_text('# env-dep:CARGO_MANIFEST_DIR=%s\n' % root if root else 'x: y.rs\n')
            else:
                path.write_bytes(b'x' * 8192)
            if old:
                os.utime(path, (OLD, OLD))

    def names(self):
        return {p.name for p in self.deps.iterdir()}

    def run_it(self, dry_run=False):
        return rd.reclaim(self.env, False, dry_run)

    def evidence(self):
        files = sorted(Path(self.home, '.cache/coding-agent-environment/reclaim').glob('deps-evidence-*.json'))
        self.assertEqual(len(files), 1)
        return json.loads(files[0].read_text())


class Reclaim(Base):
    def test_deletes_only_reclaimable_rootless_files_and_writes_evidence(self):
        self.crate('rooted', 'b' * 16, self.home)
        (self.deps / ('rootless-%s' % H)).write_bytes(b'bin')
        code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (0, 'DONE'), rec)
        self.assertEqual(self.names() - {n for n in self.names() if n.startswith('rooted-')},
                         {'rootless-%s.d' % H, 'rootless-%s' % H})
        self.assertEqual(rec['partitions_done'], 16)
        self.assertEqual(self.evidence()['result'], 'DONE')

    def test_dry_run_deletes_nothing_but_writes_evidence(self):
        before = self.names()
        code, rec = self.run_it(dry_run=True)
        self.assertEqual((code, rec['result']), (0, 'DONE'))
        self.assertEqual(self.names(), before)
        self.assertTrue(self.evidence()['dry_run'])

    def test_the_limits_are_the_authorized_ones(self):
        self.assertEqual((rd.CAP_GIB, rd.MIN_AGE_HOURS, rd.VERDICT), (60.0, 72.0, 'no-recorded-root'))
        self.assertIn('private-target-H-bdcca94a7', rd.PROTECTED_NAMES)

    def test_the_cap_and_age_are_passed_to_apply_and_not_overridable(self):
        cdr = rd.load_machinery()
        seen = {}
        real = cdr.apply
        cdr.apply = lambda args, **kw: (seen.update(vars(args)), real(args, **kw))[1]
        with unittest.mock.patch.object(rd, 'load_machinery', lambda: cdr):
            self.assertEqual(self.run_it()[0], 0)
        self.assertEqual((seen['min_age_hours'], seen['execute']), (72.0, True))
        self.assertLessEqual(seen['max_gib'], 60.0 - rd.SEED_CHARGED_GIB)
        with self.assertRaises(SystemExit):
            rd.main(['--max-gib', '1000'])

    def test_files_younger_than_72_hours_are_kept(self):
        for p in self.deps.iterdir():
            os.utime(p, (time.time() - 48 * 3600,) * 2)
        before = self.names()
        self.assertEqual(self.run_it()[1]['result'], 'REFUSED')      # nothing eligible: nothing to reserve, nothing deleted
        self.assertEqual(self.names(), before)
        self.assertEqual(len(self.ledger()['charges']) if (self.out / ('deps-budget-%s.json' % rd.AUTHORIZATION_ID)).exists() else 1, 1)

    def test_the_cap_stops_the_deletion(self):
        for i in range(5):
            self.crate('more%d' % i, '%x' % (10 + i) * 16, None)
        with unittest.mock.patch.object(rd, 'CAP_GIB', 0.00005), unittest.mock.patch.object(rd, 'SEED_CHARGED_GIB', 0.0), \
                unittest.mock.patch.object(rd, 'MIN_REMAINING_GIB', 0.0):
            code, rec = self.run_it()
        self.assertEqual(code, 0)
        self.assertLessEqual(rec['estimate_gib'], 0.00005)
        self.assertTrue(any(n.endswith('.rlib') for n in self.names()))


class Refusals(Base):
    def refused(self, fragment=None):
        code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (2, 'REFUSED'), rec)
        if fragment:
            self.assertIn(fragment, rec['reason'])
        self.assertIn('rootless-%s.rlib' % H, self.names())
        self.assertEqual(self.evidence()['result'], 'REFUSED')

    def test_a_protected_target_is_refused(self):
        protected = os.path.join(self.home, 'private-target-H-bdcca94a7')
        os.rename(self.target, protected)
        os.makedirs(os.path.dirname(self.target), exist_ok=True)
        os.symlink(protected, self.target)
        self.refused()
        self.assertIn(protected.split('/')[-1], os.listdir(self.home))

    def test_a_target_below_a_protected_name_is_refused(self):
        outer = os.path.join(self.home, 'private-target-H-bdcca94a7')
        os.makedirs(outer)
        os.rename(os.path.join(self.home, '.cargo'), os.path.join(outer, '.cargo'))
        self.env['CAE_RECLAIM_TEST_ROOT'] = outer
        code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (2, 'REFUSED'))
        self.assertIn('protected', rec['reason'])

    def test_a_symlinked_deps_directory_is_refused(self):
        real = Path(self.home) / 'elsewhere'
        os.rename(self.deps, real)
        os.symlink(real, self.deps)
        code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (2, 'REFUSED'))
        self.assertTrue((real / ('rootless-%s.rlib' % H)).exists())

    def test_a_foreign_owner_is_refused(self):
        with unittest.mock.patch.object(rd.os, 'getuid', return_value=os.getuid() + 1):
            self.refused('owned')

    def test_a_keep_marker_is_refused(self):
        Path(self.target, '.ca-keep').write_text('')
        self.refused('keep marker')

    def test_a_held_build_lock_is_refused(self):
        import fcntl
        fd = os.open(os.path.join(self.target, 'debug/.cargo-lock'), os.O_RDONLY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.refused('build')

    def test_open_paths_that_use_deps_or_a_build_refuse(self):
        for rel in ('debug/deps/libfoo.rlib', 'debug/.fingerprint/x/lib-x', 'debug/build/y/out', 'release/.cargo-lock'):
            self.opened(('rustc', rel))
            self.refused('open path')
            for f in Path(self.home, '.cache').rglob('deps-evidence-*.json'):
                f.unlink()

    def test_open_proc_macro_libraries_and_dep_info_are_ignored(self):
        self.opened(('rust-analyzer-proc-macro-srv', 'debug/deps/libfoo-%s.dylib' % H), ('rust-analyzer-proc-macro-srv', 'debug/deps/libbar-%s.so' % H),
                    ('rustc', 'debug/deps/foo-%s.d' % H))
        self.assertEqual(self.run_it()[1]['result'], 'DONE')

    def test_open_deletable_or_unknown_kinds_under_deps_refuse(self):
        for rel in ('debug/deps/libfoo-%s.rlib' % H, 'debug/deps/libfoo-%s.rmeta' % H, 'debug/deps/foo-%s.o' % H,
                    'debug/deps/foo-%s.x.cgu.0.rcgu.o' % H, 'debug/deps/foo-%s' % H, 'debug/deps/foo-%s.weird' % H,
                    'debug/deps', 'debug/deps/libfoo-%s.dylib.tmp' % H, 'debug/incremental/x/y'):
            self.opened(('rustc', rel))
            self.refused('open path')
            for f in Path(self.home, '.cache').rglob('deps-evidence-*.json'):
                f.unlink()

    def test_is_consumer_scope(self):
        t = '/t'
        for path, expected in (('/t/debug/deps/libx-1.dylib', False), ('/t/debug/deps/libx-1.so', False), ('/t/debug/deps/x-1.d', False),
                               ('/t/debug/deps/libx-1.rlib', True), ('/t/debug/deps/x-1', True), ('/t/debug/deps', True),
                               ('/t/debug/.cargo-lock', True), ('/t/release/.cargo-lock', True), ('/t/debug/.fingerprint/a/b', True),
                               ('/t/debug/build/a', True), ('/t/release/deps/libx-1.rlib', False)):
            self.assertIs(rd.is_consumer(path, t), expected, path)

    def test_unrelated_open_paths_do_not_block(self):
        self.opened(('libra-governor', 'debug/libra-governor/state'))
        self.assertEqual(self.run_it()[1]['result'], 'DONE')

    def test_every_lsof_failure_is_refused(self):
        for body in ('exit 2', 'echo boom >&2; exit 1', 'echo noise; exit 1', 'kill -9 $$'):
            self.lsof(body)
            self.refused('lsof')
            for f in Path(self.home, '.cache').rglob('deps-evidence-*.json'):
                f.unlink()

    def test_a_late_active_use_before_the_deletion_refuses(self):
        calls = []

        def second_check_fails(target, lsof):
            calls.append(1)
            if len(calls) == 2:
                raise rd.Refused('a build started')
        with unittest.mock.patch.object(rd, 'activity_check', second_check_fails):
            self.refused('a build started')
        self.assertEqual(len(calls), 2)

    def test_a_modified_machinery_file_is_refused(self):
        copy = Path(self.home) / 'tampered.py'
        copy.write_bytes((ROOT / 'scripts/cargo-deps-reclaim.py').read_bytes() + b'\n# tampered\n')
        with self.assertRaises(rd.Refused):
            rd.load_machinery(copy)
        real = rd.load_machinery
        with unittest.mock.patch.object(rd, 'load_machinery', lambda: real(copy)):
            self.refused('pinned')

    def test_the_pinned_machinery_hash_matches_the_committed_file(self):
        self.assertEqual(hashlib.sha256((ROOT / 'scripts/cargo-deps-reclaim.py').read_bytes()).hexdigest(), rd.MACHINERY_SHA256)


class IsolatedMode(Base):
    def test_the_test_root_is_ignored_when_isolated(self):
        home, *_ = rd.resolve_paths(self.env, True)
        self.assertNotEqual(home, self.home)
        self.assertEqual(rd.resolve_paths(self.env, False)[0], self.home)


class Budget(Base):
    """The 60 GiB is one cumulative authorization held in a durable ledger; the spent one-shot marker seeds it and is never touched."""
    def wipe_evidence(self):
        for f in self.out.glob('deps-evidence-*.json'):
            f.unlink()

    def ledger_file(self):
        return self.out / ('deps-budget-%s.json' % rd.AUTHORIZATION_ID)

    def test_the_first_ledger_is_seeded_from_the_marker_with_the_conservative_charge(self):
        rd.reserve(str(self.out), 'r1', 2 ** 30)
        ledger = self.ledger()
        self.assertEqual(ledger['total_bytes'], 60 * 2 ** 30)
        seed = ledger['charges'][0]
        self.assertEqual((seed['status'], seed['charged_bytes'], seed['evidence'], seed['ts']),
                         ('finalized', round(36.6 * 2 ** 30), 'deps-evidence-20261210T055645Z.json', '2026-12-10T05:00:00Z'))
        self.assertEqual((seed['estimated_bytes'], seed['measured_bytes']), (round(34.125 * 2 ** 30), round(33.9 * 2 ** 30)))
        self.assertAlmostEqual(rd.remaining_bytes({'total_bytes': ledger['total_bytes'], 'charges': ledger['charges'][:1]}) / 2 ** 30, 23.4, places=3)

    def test_seeding_is_idempotent_and_the_marker_is_left_untouched(self):
        before = (self.marker().read_bytes(), self.marker().stat().st_mtime_ns, self.marker().stat().st_ino)
        rd.reserve(str(self.out), 'r1', 2 ** 30)
        rd.reserve(str(self.out), 'r2', 2 ** 30)
        self.assertEqual([c['run_id'] for c in self.ledger()['charges']], ['legacy-%s' % rd.AUTHORIZATION_ID, 'r1', 'r2'])
        self.assertEqual((self.marker().read_bytes(), self.marker().stat().st_mtime_ns, self.marker().stat().st_ino), before)
        self.assertEqual(self.run_it()[1]['result'], 'DONE')
        self.assertEqual((self.marker().read_bytes(), self.marker().stat().st_mtime_ns, self.marker().stat().st_ino), before)

    def test_no_ledger_and_no_marker_refuses(self):
        self.marker().unlink()
        before = self.names()
        code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (2, 'REFUSED'))
        self.assertIn('legacy marker', rec['reason'])
        self.assertEqual(self.names(), before)
        self.assertFalse(self.ledger_file().exists())

    def test_an_unreadable_or_odd_marker_refuses_the_seeding(self):
        for make in (lambda: self.marker().mkdir(), lambda: os.symlink('/nonexistent', self.marker()), lambda: self.marker().write_text('{broken'),
                     lambda: self.marker().write_text('{"authorization": "other"}'), lambda: self.marker().write_text('[]')):
            if self.marker().is_dir() and not self.marker().is_symlink():
                self.marker().rmdir()
            elif self.marker().is_symlink() or self.marker().exists():
                self.marker().unlink()
            make()
            before = self.names()
            code, rec = self.run_it()
            self.assertEqual((code, rec['result']), (2, 'REFUSED'), rec)
            self.assertEqual(self.names(), before)
            self.assertFalse(self.ledger_file().exists())
            self.wipe_evidence()

    def test_a_run_reserves_then_finalizes_with_the_larger_of_estimate_and_measurement(self):
        code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (0, 'DONE'), rec)
        charge = self.ledger()['charges'][-1]
        self.assertEqual(charge['status'], 'finalized')
        self.assertEqual(charge['charged_bytes'], max(charge['estimated_bytes'], charge['measured_bytes']))
        self.assertGreater(charge['charged_bytes'], 0)
        self.assertLessEqual(charge['charged_bytes'], charge['reserved_bytes'] + max(0, charge['measured_bytes']))
        self.assertEqual(charge['evidence'], self.evidence_name())
        self.assertAlmostEqual(rec['remaining_after_gib'], 23.4 - charge['charged_bytes'] / 2 ** 30, places=3)

    def evidence_name(self):
        return [f.name for f in self.out.glob('deps-evidence-*.json')][0]

    def test_the_reservation_is_capped_at_the_remaining_allowance_and_caps_the_deletion(self):
        for i in range(5):
            self.crate('more%d' % i, '%x' % (10 + i) * 16, None)
        total = round(60 * 2 ** 30)
        left = 40000                       # bytes left after the seed charge
        with unittest.mock.patch.object(rd, 'SEED_CHARGED_GIB', (total - left) / 2 ** 30), unittest.mock.patch.object(rd, 'MIN_REMAINING_GIB', 0.0):
            code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (0, 'DONE'), rec)
        charge = self.ledger()['charges'][-1]
        self.assertEqual(charge['reserved_bytes'], left)
        self.assertLessEqual(rec['estimate_gib'] * 2 ** 30, left)
        self.assertTrue(any(n.endswith('.rlib') for n in self.names()))      # the plan was larger than what was left
        self.assertEqual(charge['charged_bytes'], max(charge['estimated_bytes'], charge['measured_bytes']))
        # The charge may exceed the reservation when df noise inflates the measurement: that overcharge fails closed, so it is not asserted.

    def test_a_run_that_dies_keeps_its_full_reservation_and_a_rerun_sees_less_left(self):
        cdr = rd.load_machinery()
        cdr.apply = lambda args, **kw: (_ for _ in ()).throw(rd.Interrupted())
        with unittest.mock.patch.object(rd, 'load_machinery', lambda: cdr):
            code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (6, 'INTERRUPTED'))
        left = self.ledger()['charges'][-1]
        self.assertEqual((left['status'], left['charged_bytes']), ('reserved', None))
        self.assertGreater(left['reserved_bytes'], 0)
        self.assertEqual(rd.remaining_bytes(self.ledger()), 60 * 2 ** 30 - round(36.6 * 2 ** 30) - left['reserved_bytes'])
        self.wipe_evidence()
        self.assertEqual(self.run_it()[1]['result'], 'DONE')
        self.assertEqual([c['status'] for c in self.ledger()['charges']], ['finalized', 'reserved', 'finalized'])

    def test_an_unexpected_failure_after_the_reservation_also_stays_reserved(self):
        cdr = rd.load_machinery()
        cdr.apply = lambda args, **kw: (_ for _ in ()).throw(RuntimeError('boom'))
        with unittest.mock.patch.object(rd, 'load_machinery', lambda: cdr):
            self.assertEqual(self.run_it()[1]['result'], 'FAILED')
        self.assertEqual(self.ledger()['charges'][-1]['status'], 'reserved')

    def test_concurrent_reservations_never_exceed_the_remaining_allowance(self):
        import threading
        results, gib = [], 2 ** 30

        def worker(i):
            try:
                results.append(rd.reserve(str(self.out), 'w%d' % i, 10 * gib))
            except rd.Refused:
                results.append(0)
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        ledger = self.ledger()
        self.assertEqual(sum(results), sum(c['reserved_bytes'] for c in ledger['charges'][1:]))
        self.assertLessEqual(rd.spent_bytes(ledger), ledger['total_bytes'])
        self.assertEqual(len(ledger['charges']), 1 + len([r for r in results if r]))

    def test_finalize_never_goes_below_the_estimate_and_never_settles_a_foreign_or_settled_run(self):
        reserved = rd.reserve(str(self.out), 'r1', 5 * 2 ** 30)
        self.assertEqual(rd.finalize(str(self.out), 'r1', 1000, -50, 'e.json'), 1000)        # a negative measurement is ignored
        self.assertEqual(self.ledger()['charges'][-1]['reserved_bytes'], reserved)
        rd.reserve(str(self.out), 'r2', 5 * 2 ** 30)
        self.assertEqual(rd.finalize(str(self.out), 'r2', 1000, 4000, 'e.json'), 4000)       # the measurement can exceed the estimate
        with self.assertRaises(rd.Refused):
            rd.finalize(str(self.out), 'r1', 1, 1, 'e.json')                                  # already settled
        with self.assertRaises(rd.Refused):
            rd.finalize(str(self.out), 'nobody', 1, 1, 'e.json')

    def test_a_clean_refusal_before_anything_was_unlinked_is_settled_at_zero(self):
        import fcntl
        fd = os.open(os.path.join(self.target, 'debug/.cargo-lock'), os.O_RDONLY)
        self.addCleanup(os.close, fd)
        cdr = rd.load_machinery()
        real = cdr.apply

        def lock_then_apply(args, **kw):
            fcntl.flock(fd, fcntl.LOCK_EX)
            return real(args, **kw)
        cdr.apply = lock_then_apply
        with unittest.mock.patch.object(rd, 'load_machinery', lambda: cdr):
            code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (2, 'REFUSED'))
        self.assertEqual((self.ledger()['charges'][-1]['status'], self.ledger()['charges'][-1]['charged_bytes']), ('finalized', 0))
        self.assertIn('rootless-%s.rlib' % H, self.names())

    def test_under_one_gib_remaining_refuses_before_classifying_or_reserving(self):
        before = self.names()
        with unittest.mock.patch.object(rd, 'SEED_CHARGED_GIB', 59.5):
            code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (2, 'REFUSED'))
        self.assertIn('left', rec['reason'])
        self.assertNotIn('partitions_done', rec)
        self.assertEqual(self.names(), before)
        self.assertFalse(self.ledger_file().exists())

    def test_a_ledger_that_became_exhausted_refuses_at_the_reservation(self):
        rd.reserve(str(self.out), 'r1', 100 * 2 ** 30)                 # takes everything that is left
        with self.assertRaises(rd.Refused):
            rd.reserve(str(self.out), 'r2', 2 ** 30)
        self.assertEqual(len(self.ledger()['charges']), 2)

    def test_a_dry_run_writes_no_ledger(self):
        self.assertEqual(self.run_it(dry_run=True)[1]['result'], 'DONE')
        self.assertFalse(self.ledger_file().exists())

    def test_a_tampered_or_foreign_ledger_refuses(self):
        rd.reserve(str(self.out), 'r1', 2 ** 30)
        good = self.ledger()
        for bad in ({**good, 'total_bytes': 120 * 2 ** 30}, {**good, 'authorization': 'x'}, {**good, 'charges': 'nope'},
                    {**good, 'charges': [{'run_id': 'a', 'status': 'weird', 'reserved_bytes': 1}]},
                    {**good, 'charges': [{'run_id': 'a', 'status': 'finalized', 'charged_bytes': -1}]}):
            self.ledger_file().write_text(json.dumps(bad))
            before = self.names()
            code, rec = self.run_it()
            self.assertEqual((code, rec['result']), (2, 'REFUSED'), rec)
            self.assertEqual(self.names(), before)
            self.wipe_evidence()
        self.ledger_file().write_text('{broken')
        self.assertEqual(self.run_it()[1]['result'], 'REFUSED')

    def test_the_ledger_is_replaced_atomically_with_file_and_directory_synced(self):
        synced = []
        real = os.fsync
        with unittest.mock.patch.object(rd.os, 'fsync', lambda fd: (synced.append(os.fstat(fd).st_mode), real(fd))[1]):
            rd.reserve(str(self.out), 'r1', 2 ** 30)
        import stat
        self.assertTrue(any(stat.S_ISDIR(m) for m in synced) and any(stat.S_ISREG(m) for m in synced))
        self.assertEqual(oct(self.ledger_file().stat().st_mode & 0o777), '0o600')
        self.assertEqual([p.name for p in self.out.iterdir() if '.tmp.' in p.name], [])

    def test_the_cumulative_arithmetic_matches_the_founder_figures(self):
        self.assertEqual((rd.CAP_GIB, rd.SEED_CHARGED_GIB, rd.MIN_REMAINING_GIB), (60.0, 36.6, 1.0))
        self.assertAlmostEqual(rd.CAP_GIB - rd.SEED_CHARGED_GIB, 23.4)


class LedgerLoss(Base):
    """A deleted ledger must fail closed: it is reseeded only when nothing shows a real run happened."""
    def ledger_file(self):
        return self.out / ('deps-budget-%s.json' % rd.AUTHORIZATION_ID)

    def test_a_ledger_deleted_after_a_run_refuses_the_next_run(self):
        self.assertEqual(self.run_it()[1]['result'], 'DONE')
        self.ledger_file().unlink()
        for f in self.out.glob('deps-evidence-*.json'):
            f.unlink()                       # even with the evidence gone, the lock file shows a ledger existed
        self.crate('later', 'b' * 16, None)
        before = self.names()
        code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (2, 'REFUSED'), rec)
        self.assertIn('reconstruct', rec['reason'])
        self.assertEqual(self.names(), before)
        self.assertFalse(self.ledger_file().exists())

    def test_a_ledger_deleted_with_the_lock_file_is_still_caught_by_the_evidence(self):
        self.assertEqual(self.run_it()[1]['result'], 'DONE')
        self.ledger_file().unlink()
        (self.out / ('deps-budget-%s.lock' % rd.AUTHORIZATION_ID)).unlink()
        self.crate('later', 'b' * 16, None)
        before = self.names()
        code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (2, 'REFUSED'), rec)
        self.assertIn('reconstruct', rec['reason'])
        self.assertEqual(self.names(), before)

    def test_a_fresh_seed_still_works_next_to_the_seed_evidence_a_dry_run_and_a_refusal(self):
        (self.out / rd.SEED_EVIDENCE).write_text(json.dumps({'result': 'DONE', 'dry_run': False, 'reserved_gib': 1}))
        (self.out / 'deps-evidence-20261210T000001Z.json').write_text(json.dumps({'result': 'DONE', 'dry_run': True}))
        (self.out / 'deps-evidence-20261210T000002Z.json').write_text(json.dumps({'result': 'REFUSED', 'dry_run': False}))
        (self.out / 'deps-evidence-20261210T000003Z.json').write_text(json.dumps({'result': 'FAILED', 'dry_run': False, 'reason': 'early'}))
        self.assertEqual(rd.prior_run_evidence(str(self.out)), [])
        self.assertEqual(self.run_it()[1]['result'], 'DONE')

    def test_real_run_evidence_blocks_a_reseed(self):
        for i, rec in enumerate(({'result': 'DONE', 'dry_run': False}, {'result': 'INTERRUPTED', 'dry_run': False},
                                 {'result': 'FAILED', 'dry_run': False, 'apply_output': []})):
            name = self.out / ('deps-evidence-20261210T06010%dZ.json' % i)
            name.write_text(json.dumps(rec))
            before = self.names()
            code, run = self.run_it()
            self.assertEqual((code, run['result']), (2, 'REFUSED'), run)
            self.assertIn('reconstruct', run['reason'])
            self.assertEqual(self.names(), before)
            self.assertFalse(self.ledger_file().exists())
            for f in self.out.glob('deps-evidence-*.json'):
                f.unlink()

    def test_unreadable_evidence_refuses_the_seeding(self):
        for make in (lambda p: p.write_text('{broken'), lambda p: p.write_text('[]'), lambda p: p.mkdir()):
            path = self.out / 'deps-evidence-20261210T060200Z.json'
            make(path)
            code, rec = self.run_it()
            self.assertEqual((code, rec['result']), (2, 'REFUSED'), rec)
            self.assertFalse(self.ledger_file().exists())
            if path.is_dir():
                path.rmdir()
            else:
                path.unlink()
            for f in self.out.glob('deps-evidence-2026121*Z.json'):
                f.unlink()

    def test_the_lock_file_replaced_mid_wait_is_detected(self):
        lock = self.out / ('deps-budget-%s.lock' % rd.AUTHORIZATION_ID)
        real = rd.fcntl.flock

        def swap_then_lock(fd, how):
            lock.unlink()                    # deleted between the open and the lock: the held fd no longer is the file at the path
            lock.write_text('')
            return real(fd, how)
        with unittest.mock.patch.object(rd.fcntl, 'flock', swap_then_lock):
            with self.assertRaises(rd.Refused):
                with rd.ledger_lock(str(self.out)):
                    self.fail('must not run under a replaced lock file')

    def test_a_stale_temp_file_never_blocks_a_write(self):
        (self.out / ('deps-budget-%s.json.tmp.%d' % (rd.AUTHORIZATION_ID, os.getpid()))).write_text('stale')
        rd.reserve(str(self.out), 'r1', 2 ** 30)
        self.assertEqual(len(self.ledger()['charges']), 2)


class AllowlistPin(unittest.TestCase):
    def test_the_allowlist_pins_this_exact_wrapper(self):
        da_spec = spec_from_file_location('da_pin', ROOT / 'scripts/disk-admission.py')
        da = module_from_spec(da_spec)
        da_spec.loader.exec_module(da)
        entry = da.MAINTENANCE_ALLOWLIST['reclaim-shared-deps']
        self.assertEqual(entry['sha256'], hashlib.sha256(SCRIPT.read_bytes()).hexdigest())


class ShippedAuthorization(Base):
    """The real constants: a 100 GiB cumulative authorization that starts empty, separate from Option A's ledger."""
    def setUp(self):
        super().setUp()
        unittest.mock.patch.stopall()
        unittest.mock.patch.object(rd, 'MIN_PRODUCTIVE_GIB', 0.0).start()
        self.addCleanup(unittest.mock.patch.stopall)
        self.marker().write_text(json.dumps({'authorization': rd.AUTHORIZATION_ID, 'cap_gib': 100.0, 'started': '2026-12-11T14:30:00Z'}))

    def test_the_shipped_limits(self):
        self.assertEqual((rd.CAP_GIB, rd.MIN_AGE_HOURS, rd.VERDICT, rd.SEED_CHARGED_GIB), (100.0, 72.0, 'no-recorded-root', 0.0))
        self.assertEqual(rd.AUTHORIZATION_ID, 'horo2679-founder-100gib-2026-12-11')

    def test_the_first_ledger_is_empty_and_the_whole_100_gib_remains(self):
        rd.reserve(str(self.out), 'r1', 2 ** 30)
        ledger = self.ledger()
        self.assertEqual(ledger['total_bytes'], 100 * 2 ** 30)
        self.assertEqual([c['run_id'] for c in ledger['charges']], ['r1'])
        self.assertEqual(rd.remaining_bytes(ledger), 99 * 2 ** 30)

    def test_earlier_authorization_evidence_does_not_block_the_first_ledger(self):
        (self.out / 'deps-evidence-20261210T131940Z.json').write_text(json.dumps({'result': 'DONE', 'dry_run': False}))
        rd.reserve(str(self.out), 'r1', 2 ** 30)
        self.assertEqual(len(self.ledger()['charges']), 1)

    def test_real_run_evidence_after_the_start_blocks_a_reseed(self):
        (self.out / 'deps-evidence-20261211T150000Z.json').write_text(json.dumps({'result': 'DONE', 'dry_run': False}))
        with self.assertRaises(rd.Refused):
            rd.reserve(str(self.out), 'r1', 2 ** 30)
        self.assertFalse((self.out / ('deps-budget-%s.json' % rd.AUTHORIZATION_ID)).exists())

    def test_a_marker_without_a_valid_start_refuses(self):
        self.marker().write_text(json.dumps({'authorization': rd.AUTHORIZATION_ID, 'cap_gib': 100.0}))
        with self.assertRaises(rd.Refused):
            rd.reserve(str(self.out), 'r1', 2 ** 30)


class Productive(Base):
    def setUp(self):
        super().setUp()
        unittest.mock.patch.stopall()
        for p in self.deps.iterdir():
            os.utime(p, (OLD, OLD))

    def test_a_plan_under_one_gib_refuses_without_spending_the_allowance(self):
        before = self.names()
        code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (2, 'REFUSED'))
        self.assertIn('unproductive', rec['reason'])
        self.assertIn('planned_gib', self.evidence())
        self.assertFalse((self.out / ('deps-budget-%s.json' % rd.AUTHORIZATION_ID)).exists())
        self.assertEqual(self.names(), before)

    def test_a_dry_run_reports_the_plan_even_when_it_is_small(self):
        code, rec = self.run_it(dry_run=True)
        self.assertEqual((code, rec['result']), (0, 'DONE'))
        self.assertIn('planned_gib', rec)

    def test_a_plan_over_the_threshold_runs(self):
        with unittest.mock.patch.object(rd, 'MIN_PRODUCTIVE_GIB', 0.00001):
            self.assertEqual(self.run_it()[1]['result'], 'DONE')
        self.assertEqual(len(self.ledger()['charges']), 1)      # the shipped authorization starts empty: only this run's charge

    def test_the_ledger_directory_is_synced(self):
        synced = []
        real = os.fsync
        with unittest.mock.patch.object(rd, 'MIN_PRODUCTIVE_GIB', 0.0), \
                unittest.mock.patch.object(rd.os, 'fsync', lambda fd: (synced.append(os.fstat(fd).st_mode), real(fd))[1]):
            self.assertEqual(self.run_it()[1]['result'], 'DONE')
        import stat
        self.assertTrue(any(stat.S_ISDIR(m) for m in synced))

    def test_lib_prefixed_artifacts_are_reclaimed_end_to_end(self):
        self.crate('libreal', 'c' * 16, None, files=('rlib', 'rmeta'))
        self.crate('real', 'c' * 16, None, files=('d',))
        with unittest.mock.patch.object(rd, 'MIN_PRODUCTIVE_GIB', 0.0):
            self.assertEqual(self.run_it()[1]['result'], 'DONE')
        self.assertFalse(any(n.startswith('libreal-') for n in self.names()))
        self.assertIn('real-%s.d' % ('c' * 16), self.names())


if __name__ == '__main__':
    unittest.main()
