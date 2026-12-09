#!/usr/bin/env python3
"""The committed reclaim script (SPE-217): refuses on any doubt, always writes evidence, and honors its test root only outside -I."""
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
import stat
import subprocess
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/maintenance/reclaim-shared-incremental.py'
spec = spec_from_file_location('reclaim', SCRIPT)
rc = module_from_spec(spec)
spec.loader.exec_module(rc)


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = str(Path(self.temp.name).resolve())
        self.target = os.path.join(self.home, '.cargo/shared-target')
        self.path = os.path.join(self.target, 'debug/incremental')
        os.makedirs(os.path.join(self.path, 'crate-abc'))
        Path(self.path, 'crate-abc/data').write_text('x' * 100)
        self.fake = Path(self.home) / 'fake-lsof'
        self.lsof('exit 1')
        self.env = {'CAE_RECLAIM_TEST_ROOT': self.home, 'CAE_RECLAIM_TEST_LSOF': str(self.fake)}
        patcher = unittest.mock.patch.object(rc, 'SETTLE_S', 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def lsof(self, body):
        self.fake.write_text('#!/bin/sh\n' + body + '\n')
        self.fake.chmod(0o755)

    def run_it(self):
        return rc.reclaim(self.env, False)

    def evidence(self):
        files = sorted(Path(self.home, '.cache/coding-agent-environment/reclaim').glob('evidence-*.json'))
        self.assertEqual(len(files), 1)
        return json.loads(files[0].read_text())


class Refusals(Base):
    def test_nothing_open_is_deleted_with_evidence(self):
        code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (0, 'DONE'))
        self.assertEqual(os.listdir(self.path), [], 'the directory is recreated empty')
        for key in ('free_before_kb', 'free_after_kb', 'du_before_kb', 'reclaimed_kb_by_df'):
            self.assertIn(key, rec)
        self.assertEqual(self.evidence()['result'], 'DONE')

    def test_a_symlinked_incremental_is_refused(self):
        real = Path(self.home) / 'elsewhere'
        real.mkdir()
        os.rename(self.path, str(real / 'moved'))
        os.symlink(str(real), self.path)
        code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (2, 'REFUSED'))
        self.assertTrue(real.exists() and (real / 'moved/crate-abc/data').exists())
        self.assertEqual(self.evidence()['result'], 'REFUSED')

    def test_a_symlinked_target_is_refused(self):
        moved = Path(self.home) / 'real-target'
        os.rename(self.target, str(moved))
        os.symlink(str(moved), self.target)
        code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (2, 'REFUSED'))
        self.assertTrue((moved / 'debug/incremental/crate-abc/data').exists())

    def test_a_non_exact_path_is_refused(self):
        self.env['CAE_RECLAIM_TEST_ROOT'] = self.home + '/.cargo/../'   # realpath differs from the joined path
        code, rec = self.run_it()
        self.assertEqual(code, 2)
        self.assertTrue(Path(self.path, 'crate-abc/data').exists())

    def test_a_missing_directory_is_refused(self):
        os.remove(os.path.join(self.path, 'crate-abc/data'))
        os.rmdir(os.path.join(self.path, 'crate-abc'))
        os.rmdir(self.path)
        self.assertEqual(self.run_it()[0], 2)

    def test_a_foreign_owner_is_refused(self):
        with unittest.mock.patch.object(rc.os, 'getuid', return_value=os.getuid() + 1):
            code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (2, 'REFUSED'))
        self.assertIn('owned', rec['reason'])
        self.assertTrue(Path(self.path, 'crate-abc/data').exists())

    def test_an_open_path_is_refused(self):
        self.lsof('echo p1; echo n%s/debug/incremental/crate-abc/data' % self.target)
        code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (2, 'REFUSED'))
        self.assertIn('open path', rec['reason'])
        self.assertTrue(Path(self.path, 'crate-abc/data').exists())

    def test_every_lsof_failure_is_refused(self):
        for body in ('exit 2', 'echo boom >&2; exit 1', 'echo noise; exit 1', 'kill -9 $$'):
            self.lsof(body)
            code, rec = self.run_it()
            self.assertEqual((code, rec['result']), (2, 'REFUSED'), body)
            self.assertIn('lsof', rec['reason'])
            self.assertTrue(Path(self.path, 'crate-abc/data').exists(), body)
            for f in Path(self.home, '.cache').rglob('evidence-*.json'):
                f.unlink()

    def test_a_missing_lsof_binary_is_refused(self):
        self.env['CAE_RECLAIM_TEST_LSOF'] = str(Path(self.home) / 'no-such-lsof')
        code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (2, 'REFUSED'))
        self.assertIn('missing', rec['reason'])

    def test_an_lsof_timeout_is_refused(self):
        with unittest.mock.patch.object(rc.subprocess, 'run', side_effect=rc.subprocess.TimeoutExpired('lsof', 240)):
            code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (2, 'REFUSED'))
        self.assertIn('timed out', rec['reason'])

    def test_an_lsof_exception_is_refused(self):
        with unittest.mock.patch.object(rc.subprocess, 'run', side_effect=OSError('nope')):
            code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (2, 'REFUSED'))
        self.assertTrue(Path(self.path, 'crate-abc/data').exists())


class Interruption(Base):
    def partial(self, error):
        def half(path):
            os.remove(os.path.join(path, 'crate-abc/data'))
            os.rmdir(os.path.join(path, 'crate-abc'))
            os.rmdir(path)   # the whole directory is gone when the failure hits
            raise error
        return half

    def test_an_interrupted_deletion_writes_evidence_and_recreates_the_directory(self):
        with unittest.mock.patch.object(rc, '_rmtree', self.partial(rc.Interrupted())):
            code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (6, 'INTERRUPTED'))
        self.assertTrue(os.path.isdir(self.path))
        self.assertEqual(self.evidence()['result'], 'INTERRUPTED')

    def test_a_failed_deletion_writes_evidence_and_recreates_the_directory(self):
        with unittest.mock.patch.object(rc, '_rmtree', self.partial(OSError('disk'))):
            code, rec = self.run_it()
        self.assertEqual((code, rec['result']), (5, 'FAILED'))
        self.assertTrue(os.path.isdir(self.path))
        self.assertEqual(self.evidence()['result'], 'FAILED')

    def test_a_du_failure_does_not_stop_the_reclaim(self):
        real = rc.subprocess.run

        def run(cmd, *a, **kw):
            if cmd[0] == '/usr/bin/du':
                raise OSError('du')
            return real(cmd, *a, **kw)
        with unittest.mock.patch.object(rc.subprocess, 'run', run):
            code, rec = self.run_it()
        self.assertEqual((code, rec.get('du_error')), (0, 'OSError'))


class TestRootIsNeverHonoredWhenIsolated(unittest.TestCase):
    def test_isolated_mode_ignores_the_override(self):
        env = {'CAE_RECLAIM_TEST_ROOT': '/tmp/hostile', 'CAE_RECLAIM_TEST_LSOF': '/tmp/hostile/lsof'}
        home, target, path, out, testing = rc.resolve_paths(env, True)
        self.assertFalse(testing)
        self.assertFalse(home.startswith('/tmp/hostile'))
        self.assertTrue(path.endswith('.cargo/shared-target/debug/incremental'))
        self.assertTrue(rc.resolve_paths(env, False)[4])

    def test_the_allowlisted_argv_runs_isolated_and_ignores_the_override(self):
        probe = ('import importlib.util as u,sys,json;s=u.spec_from_file_location("r",%r);m=u.module_from_spec(s);s.loader.exec_module(m);'
                 'print(json.dumps([sys.flags.isolated, m.resolve_paths(dict(__import__("os").environ), bool(sys.flags.isolated))[4]]))' % str(SCRIPT))
        done = subprocess.run(['/usr/bin/python3', '-I', '-c', probe], capture_output=True, text=True,
                              env=dict(os.environ, CAE_RECLAIM_TEST_ROOT='/tmp/hostile'))
        self.assertEqual(json.loads(done.stdout), [1, False], done.stderr)

    def test_the_main_entry_honors_nothing_under_isolation(self):
        src = SCRIPT.read_text()
        self.assertIn('bool(sys.flags.isolated)', src)


if __name__ == '__main__':
    unittest.main()
