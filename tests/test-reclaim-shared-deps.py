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
        patcher = unittest.mock.patch.object(rd, 'MIN_PRODUCTIVE_GIB', 0.0)     # the fixtures are a few KiB
        patcher.start()
        self.addCleanup(patcher.stop)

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
        self.assertEqual((seen['max_gib'], seen['min_age_hours'], seen['execute']), (60.0, 72.0, True))
        with self.assertRaises(SystemExit):
            rd.main(['--max-gib', '1000'])

    def test_files_younger_than_72_hours_are_kept(self):
        for p in self.deps.iterdir():
            os.utime(p, (time.time() - 48 * 3600,) * 2)
        before = self.names()
        self.assertEqual(self.run_it()[1]['result'], 'DONE')
        self.assertEqual(self.names(), before)

    def test_the_cap_stops_the_deletion(self):
        for i in range(5):
            self.crate('more%d' % i, '%x' % (10 + i) * 16, None)
        with unittest.mock.patch.object(rd, 'CAP_GIB', 0.00005):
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


class OneShot(Base):
    """The 60 GiB is a total: a durable marker is created before the first unlink."""
    def marker(self):
        return Path(self.home, '.cache/coding-agent-environment/reclaim/deps-consumed-%s.json' % rd.AUTHORIZATION_ID)

    def wipe_evidence(self):
        for f in Path(self.home, '.cache').rglob('deps-evidence-*.json'):
            f.unlink()

    def test_a_second_execute_run_is_refused_and_deletes_nothing(self):
        self.assertEqual(self.run_it()[1]['result'], 'DONE')
        self.assertTrue(self.marker().exists())
        self.assertEqual(oct(self.marker().stat().st_mode & 0o777), '0o600')
        self.wipe_evidence()
        self.crate('later', 'b' * 16, None)
        before = self.names()
        code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (2, 'REFUSED'))
        self.assertIn('consumed', rec['reason'])
        self.assertEqual(self.names(), before)

    def test_an_interrupted_run_counts_as_spent(self):
        cdr = rd.load_machinery()
        cdr.apply = lambda args, **kw: (_ for _ in ()).throw(rd.Interrupted())
        with unittest.mock.patch.object(rd, 'load_machinery', lambda: cdr):
            code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (6, 'INTERRUPTED'))
        self.assertTrue(self.marker().exists())
        self.wipe_evidence()
        self.assertEqual(self.run_it()[1]['result'], 'REFUSED')

    def test_an_unreadable_or_odd_record_refuses(self):
        marker = self.marker()
        marker.parent.mkdir(parents=True)
        for make in (lambda: marker.mkdir(), lambda: os.symlink('/nonexistent', marker), lambda: marker.write_text('{broken')):
            make()
            before = self.names()
            code, rec = self.run_it()
            self.assertEqual((code, rec['result']), (2, 'REFUSED'))
            self.assertEqual(self.names(), before)
            self.wipe_evidence()
            if marker.is_dir() and not marker.is_symlink():
                marker.rmdir()
            else:
                marker.unlink()

    def test_a_marker_that_cannot_be_created_refuses_before_deleting(self):
        real = os.open

        def deny(path, *a, **kw):
            if str(path).endswith('deps-consumed-%s.json' % rd.AUTHORIZATION_ID) and a and a[0] & os.O_CREAT:
                raise PermissionError(13, 'denied')
            return real(path, *a, **kw)
        before = self.names()
        with unittest.mock.patch.object(rd.os, 'open', deny):
            code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (2, 'REFUSED'))
        self.assertIn('one-shot', rec['reason'])
        self.assertEqual(self.names(), before)

    def test_a_dry_run_leaves_no_marker_and_can_follow_a_consumed_run(self):
        self.assertEqual(self.run_it(dry_run=True)[1]['result'], 'DONE')
        self.assertFalse(self.marker().exists())
        self.wipe_evidence()
        self.assertEqual(self.run_it()[1]['result'], 'DONE')
        self.wipe_evidence()
        self.assertEqual(self.run_it(dry_run=True)[1]['result'], 'DONE')

    def test_a_refusal_before_the_deletion_ran_does_not_spend_the_allowance(self):
        import fcntl
        fd = os.open(os.path.join(self.target, 'debug/.cargo-lock'), os.O_RDONLY)
        self.addCleanup(os.close, fd)
        cdr = rd.load_machinery()
        real = cdr.apply

        def lock_then_apply(args, **kw):
            fcntl.flock(fd, fcntl.LOCK_EX)            # a build starts between the last check and the deletion step
            return real(args, **kw)
        cdr.apply = lock_then_apply
        with unittest.mock.patch.object(rd, 'load_machinery', lambda: cdr):
            code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (2, 'REFUSED'))
        self.assertFalse(self.marker().exists())
        self.assertIn('rootless-%s.rlib' % H, self.names())

    def test_the_marker_is_created_before_anything_is_unlinked(self):
        cdr = rd.load_machinery()
        real = cdr.apply
        seen = {}

        def spy(args, **kw):
            seen['marker'] = self.marker().exists()
            return real(args, **kw)
        cdr.apply = spy
        with unittest.mock.patch.object(rd, 'load_machinery', lambda: cdr):
            self.run_it()
        self.assertTrue(seen['marker'])


class Productive(Base):
    def setUp(self):
        super().setUp()
        unittest.mock.patch.stopall()
        for p in self.deps.iterdir():
            os.utime(p, (OLD, OLD))

    def marker(self):
        return Path(self.home, '.cache/coding-agent-environment/reclaim/deps-consumed-%s.json' % rd.AUTHORIZATION_ID)

    def test_a_plan_under_one_gib_refuses_without_spending_the_allowance(self):
        before = self.names()
        code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (2, 'REFUSED'))
        self.assertIn('unproductive', rec['reason'])
        self.assertIn('planned_gib', self.evidence())
        self.assertFalse(self.marker().exists())
        self.assertEqual(self.names(), before)

    def test_a_dry_run_reports_the_plan_even_when_it_is_small(self):
        code, rec = self.run_it(dry_run=True)
        self.assertEqual((code, rec['result']), (0, 'DONE'))
        self.assertIn('planned_gib', rec)

    def test_a_plan_over_the_threshold_runs(self):
        with unittest.mock.patch.object(rd, 'MIN_PRODUCTIVE_GIB', 0.00001):
            self.assertEqual(self.run_it()[1]['result'], 'DONE')
        self.assertTrue(self.marker().exists())

    def test_the_marker_directory_is_synced(self):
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
