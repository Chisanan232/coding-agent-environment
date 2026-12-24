"""heavy-run default external routing (SPE-217): the wiring around scripts/external_default.py. No flag is passed by the caller. The volume layer
is a fake (real disk-admission code, replaced uuid/device/capacity reads); the admission runner is replaced by a recording stub. Fresh directories
under tempfile, never removed by the test."""
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import contextlib, io, json, os, sys, tempfile, types, unittest, unittest.mock
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); sys.path.insert(0, ROOT + '/scripts')
loader = SourceFileLoader('heavy_run_ext', ROOT + '/scripts/heavy-run'); hr = module_from_spec(spec_from_loader('heavy_run_ext', loader)); loader.exec_module(hr)
import external_default as E, hdd_route as R
sys.path.insert(0, ROOT + '/tests')
spec = __import__('importlib.util').util.spec_from_file_location('tdef', ROOT + '/tests/test-external-default.py'); T = module_from_spec(spec); spec.loader.exec_module(T)
G = 2**30
BASE = os.environ.get('HR_EXT_TEST_OUT') or tempfile.mkdtemp(prefix='hr-ext-test-')

class Case(unittest.TestCase):
    def setUp(self):
        T.BASE = BASE
        self.e = T.Env('hr'); self.env = {'CAE_EXTERNAL_ENROLMENT': self.e.enrol, 'PATH': os.environ.get('PATH', '')}
        self.env['CARGO_TARGET_DIR'] = self.e.orig
        real = hr._load_lib
        def load(path, name):
            return self.e.da if path == hr.RUNNER else real(path, name)
        self.da_cargo = self.e.da._cargo_target_dir
        self.patch = unittest.mock.patch.object(hr, '_load_lib', load); self.patch.start(); self.addCleanup(self.patch.stop)
    def args(self, extra=(), cmd=('cargo', 'build', '-p', 'x'), cls='build-crate'):
        a = hr.parse(['--label', 'job1', '--class', cls, '--bytes', str(10 * G), *extra, '--', *cmd]); return a
    def run_default(self, a, env=None):
        err = io.StringIO()
        with contextlib.redirect_stderr(err): route = hr.default_external(a, self.env if env is None else env)
        return route, err.getvalue()

class Apply(Case):
    def test_normal_invocation_is_routed_without_flags(self):
        a = self.args(); route, err = self.run_default(a)
        self.assertIsNotNone(route, err); self.assertEqual(a.bytes, 2 * G); self.assertEqual(a.external_proof, route['plan']['proof']); self.assertEqual(a.external_enrolment, self.e.enrol)
        self.assertEqual(self.env['CARGO_TARGET_DIR'], route['plan']['target']); self.assertTrue(route['plan']['target'].startswith(self.e.mount))
        self.assertEqual(os.listdir(self.e.res).count('job1.res'), 1)
    def test_workspace_class_gets_its_own_residual(self):
        a = self.args(cls='build-workspace', cmd=('cargo', 'build', '--workspace')); route, err = self.run_default(a); self.assertEqual(a.bytes, 6 * G)
    def test_not_enrolled_is_silent_legacy(self):
        os.unlink(self.e.enrol); a = self.args(); route, err = self.run_default(a); self.assertIsNone(route); self.assertEqual(err, ''); self.assertEqual(a.bytes, 10 * G); self.assertEqual(a.external_proof, '')
    def test_explicit_flags_or_no_cargo_or_other_class_untouched(self):
        for kw in (dict(extra=('--external-proof', '/p', '--external-enrolment', '/e')), dict(extra=('--no-cargo-target',)), dict(cls='python-gate', cmd=('pytest',))):
            a = self.args(**kw); before = (a.bytes, a.external_proof); route, err = self.run_default(a); self.assertIsNone(route); self.assertEqual((a.bytes, a.external_proof), before)
    def test_ineligible_command_reports_reason_and_keeps_legacy(self):
        a = self.args(cmd=('cargo', 'build', '--target-dir', '/x')); route, err = self.run_default(a); self.assertIsNone(route); self.assertIn('not used', err); self.assertEqual(a.bytes, 10 * G)
        self.assertEqual([n for n in os.listdir(self.e.res) if n.endswith('.res')], [])
    def test_kill_switch(self):
        env = dict(self.env, CAE_EXTERNAL_TARGET='off'); a = self.args(); route, err = self.run_default(a, env); self.assertIsNone(route); self.assertIn('disabled', err)
    def test_unmounted_volume_falls_back_to_legacy(self):
        self.e.da.state['present'] = False; a = self.args(); route, err = self.run_default(a); self.assertIsNone(route); self.assertIn('not mounted', err); self.assertEqual(a.bytes, 10 * G)
    def test_any_exception_is_legacy(self):
        self.e.da._cargo_target_dir = lambda *x, **k: (_ for _ in ()).throw(RuntimeError('x'))
        a = self.args(); route, err = self.run_default(a); self.assertIsNone(route); self.assertIn('skipped', err); self.assertEqual(a.bytes, 10 * G)

class Lifecycle(Case):
    def run_ext(self, a, outcomes):
        route, _ = self.run_default(a); calls = []
        def fake(args, env):
            calls.append(dict(bytes=args.bytes, proof=args.external_proof, target=env.get('CARGO_TARGET_DIR'), res=os.path.exists(os.path.join(self.e.res, 'job1.res'))))
            out = outcomes[len(calls) - 1]; args.prestart_failure = out.get('pre', False)
            if out.get('write'): open(os.path.join(route['plan']['target'], 'x'), 'w').close()
            return out['rc']
        err = io.StringIO()
        with unittest.mock.patch.object(hr, 'admitted', fake), contextlib.redirect_stderr(err):
            rc = hr.admitted_external(a, self.env, route)
        return rc, calls, err.getvalue()
    def test_success_releases_and_returns_job_rc(self):
        a = self.args(); rc, calls, err = self.run_ext(a, [dict(rc=0, write=True)]); self.assertEqual(rc, 0); self.assertEqual(len(calls), 1); self.assertTrue(calls[0]['res'])
        self.assertFalse(os.path.exists(os.path.join(self.e.res, 'job1.res'))); self.assertNotIn('WARNING', err)
    def test_job_failure_rc_passes_through_and_releases(self):
        a = self.args(); rc, calls, err = self.run_ext(a, [dict(rc=101, write=True)]); self.assertEqual(rc, 101); self.assertFalse(os.path.exists(os.path.join(self.e.res, 'job1.res')))
    def test_prestart_refusal_retries_once_on_legacy_with_full_charge(self):
        a = self.args(); rc, calls, err = self.run_ext(a, [dict(rc=64, pre=True), dict(rc=0)]); self.assertEqual(rc, 0); self.assertEqual(len(calls), 2)
        self.assertEqual((calls[1]['bytes'], calls[1]['proof'], calls[1]['target'], calls[1]['res']), (10 * G, '', self.e.orig, False)); self.assertEqual(a.external_enrolment, '')
    def test_no_third_attempt(self):
        a = self.args(); rc, calls, err = self.run_ext(a, [dict(rc=64, pre=True), dict(rc=64, pre=True)]); self.assertEqual(rc, 64); self.assertEqual(len(calls), 2)
    def test_not_honoured_warns(self):
        a = self.args(); rc, calls, err = self.run_ext(a, [dict(rc=0, write=False)]); self.assertIn('wrote nothing', err)
    def test_release_even_when_admitted_raises(self):
        a = self.args(); route, _ = self.run_default(a)
        with unittest.mock.patch.object(hr, 'admitted', side_effect=KeyboardInterrupt), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(KeyboardInterrupt): hr.admitted_external(a, self.env, route)
        self.assertFalse(os.path.exists(os.path.join(self.e.res, 'job1.res')))
    def test_watch_is_stopped_after_the_job(self):
        a = self.args(); route, _ = self.run_default(a); made = []
        real = E.MountWatch
        class W(real):
            def __init__(s, *x, **k): super().__init__(*x, **k); made.append(s)
        with unittest.mock.patch.object(E, 'MountWatch', W), unittest.mock.patch.object(hr, 'admitted', return_value=0), contextlib.redirect_stderr(io.StringIO()):
            route['libs'] = (E, R); hr.admitted_external(a, self.env, route)
        self.assertTrue(made[0]._halt.is_set())
    def test_refresh_rewrites_the_declaration_in_place(self):
        a = self.args(); route, _ = self.run_default(a); a.external_route = route; old = route['plan']['proof']
        declare = ['--label', 'job1', '--bytes', str(a.bytes), '--external-proof', old, '--external-enrolment', self.e.enrol]
        hr.refresh_external(a, declare); self.assertNotEqual(declare[5], old); self.assertEqual(declare[5], a.external_proof); self.assertTrue(os.path.exists(declare[5]))
    def test_refresh_without_route_is_a_noop(self):
        a = self.args(); d = ['x']; hr.refresh_external(a, d); self.assertEqual(d, ['x'])

if __name__ == '__main__':
    unittest.main()
