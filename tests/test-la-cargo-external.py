"""la-cargo through the shared default external-routing adapter (SPE-217): routed declaration and target, explicit 40 GiB estimate handling, wait on an
absent volume, internal path unchanged when not enrolled / switched off / ineligible, delayed-claim proof refresh. The volume layer is a fake over the real
disk-admission code; the admission runner is a recording stub; fresh directories under tempfile, never removed by the test."""
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader, spec_from_file_location
import contextlib, io, json, os, sys, tempfile, unittest, unittest.mock
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); sys.path.insert(0, ROOT + '/scripts')
loader = SourceFileLoader('la_cargo_ext', ROOT + '/scripts/la-cargo'); la = module_from_spec(spec_from_loader('la_cargo_ext', loader)); loader.exec_module(la)
import external_default as E, hdd_route as R
spec = spec_from_file_location('tdef', ROOT + '/tests/test-external-default.py'); T = module_from_spec(spec); spec.loader.exec_module(T)
# Route-decision log isolation: a caller-built env dict without the override must never fall through to the machine's real
# ~/.cache/coding-agent-environment/external-route/decisions.jsonl, so every test process points the override at a fresh retained file.
os.environ.setdefault('CAE_EXTERNAL_DECISIONS', os.path.join(tempfile.mkdtemp(prefix='route-log-iso-'), 'decisions.jsonl'))
G = 2**30
BASE = os.environ.get('LA_EXT_TEST_OUT') or tempfile.mkdtemp(prefix='la-ext-test-')

class Case(unittest.TestCase):
    def setUp(self):
        T.BASE = BASE; self.e = T.Env('la')
        real = la._load_lib
        self.p1 = unittest.mock.patch.object(la, '_load_lib', lambda path, name: self.e.da if path == la.RUNNER else real(path, name)); self.p1.start(); self.addCleanup(self.p1.stop)
        self.p2 = unittest.mock.patch.object(la, 'EXTERNAL_ENROLMENT', self.e.enrol); self.p2.start(); self.addCleanup(self.p2.stop)
        self.p3 = unittest.mock.patch.object(la, 'TARGET', self.e.orig); self.p3.start(); self.addCleanup(self.p3.stop)
        for name, rel in (('EXTERNAL_LIB', '/scripts/external_default.py'), ('HDD_ROUTE_LIB', '/scripts/hdd_route.py')):
            q = unittest.mock.patch.object(la, name, ROOT + rel); q.start(); self.addCleanup(q.stop)
        self.p4 = unittest.mock.patch.object(la, '_wait_s', lambda: 0); self.p4.start(); self.addCleanup(self.p4.stop)
        self.env = {'PATH': os.environ.get('PATH', ''), 'CARGO_TARGET_DIR': self.e.orig}
        la._EXTERNAL['route'] = None
    def build(self, args=('build', '--workspace'), calls=None, rcs=(0,), proof_on=(0,), env=None):
        calls = [] if calls is None else calls
        def fake_call(cmd, env=None):
            i = len(calls); calls.append(dict(cmd=cmd, target=(env or {}).get('CARGO_TARGET_DIR'), res=os.path.exists(os.path.join(self.e.res, 'la-cargo-%d.res' % os.getpid()))))
            if i in proof_on: open(cmd[cmd.index('--') + 1:][4], 'w').close()
            return rcs[min(i, len(rcs) - 1)]
        err = io.StringIO()
        with unittest.mock.patch.object(la.subprocess, 'call', fake_call), unittest.mock.patch.object(la, '_release'), unittest.mock.patch.object(la, 'log'), contextlib.redirect_stderr(err):
            rc = la.admitted_build(list(args), self.env if env is None else env)
        return rc, calls, err.getvalue()
    def res(self): return os.path.join(self.e.res, 'la-cargo-%d.res' % os.getpid())

class Routed(Case):
    def test_normal_invocation_is_routed_and_released(self):
        rc, calls, err = self.build(); self.assertEqual(rc, 0); c = calls[0]['cmd']
        self.assertEqual(c[c.index('--bytes') + 1], str(6 * G)); self.assertIn('--external-proof', c); self.assertEqual(c[c.index('--class') + 1], 'build-workspace')
        self.assertTrue(calls[0]['target'].startswith(self.e.mount)); self.assertTrue(calls[0]['res']); self.assertFalse(os.path.exists(self.res()))
    def test_cargo_options_are_preserved_in_the_job(self):
        rc, calls, err = self.build(args=('test', '-p', 'x', '--lib', '--', '--nocapture')); job = calls[0]['cmd'][calls[0]['cmd'].index('--') + 1:]
        self.assertEqual(job[5:], ['cargo', 'test', '-p', 'x', '--lib', '--', '--nocapture'])
    def test_not_enrolled_or_switched_off_or_ineligible_is_the_unchanged_internal_path(self):
        os.unlink(self.e.enrol); rc, calls, err = self.build(); self.assertNotIn('--external-proof', calls[0]['cmd']); self.assertEqual(calls[0]['cmd'][calls[0]['cmd'].index('--bytes') + 1], str(40 * G)); self.assertEqual(calls[0]['target'], self.e.orig)
        self.e.write({'mount': self.e.mount, 'reservations': self.e.res, 'uuid': T.UUID})
        with unittest.mock.patch.dict(os.environ, {'LA_CARGO_EXTERNAL': 'off'}):
            rc, calls, err = self.build(); self.assertNotIn('--external-proof', calls[0]['cmd']); self.assertEqual(calls[0]['target'], self.e.orig)
        rc, calls, err = self.build(args=('build', '--target-dir', '/x')); self.assertNotIn('--external-proof', calls[0]['cmd']); self.assertIn('not used', err)
    def test_light_and_outer_holder_paths_are_not_routed(self):
        with unittest.mock.patch.object(la, 'inherited_holder', return_value='outer:1'), unittest.mock.patch.object(la.subprocess, 'call', return_value=0) as call, \
             unittest.mock.patch.object(la, 'log'), contextlib.redirect_stderr(io.StringIO()):
            la.run_heavy(['build'], self.env); self.assertEqual(call.call_args[0][0], ['cargo', 'build'])
        self.assertEqual([n for n in os.listdir(self.e.res) if n.endswith('.res')], [])

class Robust(Case):
    def test_a_library_that_exits_at_import_is_the_internal_path_not_a_silent_exit(self):
        def boom(path, name): raise SystemExit(0)
        with unittest.mock.patch.object(la, '_load_lib', boom), contextlib.redirect_stderr(io.StringIO()) as err:
            route, pending = la.external_route(['build'], self.env, 'x')
        self.assertEqual((route, pending), (None, None)); self.assertIn('external routing skipped', err.getvalue())
    def test_the_build_still_runs_with_its_real_rc_when_routing_fails(self):
        real = la._load_lib
        def boom(path, name):
            if path == la.EXTERNAL_LIB: raise SystemExit(0)
            return real(path, name)
        for command_rc in (0, 101):
            la._EXTERNAL['route'] = None
            with unittest.mock.patch.object(la, '_load_lib', boom):
                rc, calls, err = self.build(rcs=(command_rc,), proof_on=())
            self.assertEqual(rc, command_rc); self.assertEqual(len(calls), 1)          # the build ran exactly once (a silent exit 0 would leave no call)
            self.assertNotIn('--external-proof', calls[0]['cmd']); self.assertIn('external routing skipped', err)

class Termination(Case):
    """A requested termination (SIGTERM/SIGHUP handler ran) must unwind, never fall through to the internal path. The handler function is called
    directly: no real signal is sent and nothing is installed."""
    def term(self, signum):
        def fake_load(path, name):
            la._terminate(signum, None)
        return fake_load
    def setUp(self):
        super().setUp(); self.addCleanup(la._TERMINATING.clear); la._TERMINATING.clear()
    def test_termination_during_routing_is_not_absorbed(self):
        import signal
        for sig in (signal.SIGTERM, signal.SIGHUP):
            la._TERMINATING.clear()
            with unittest.mock.patch.object(la, '_load_lib', self.term(sig)), contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as caught: la.external_route(['build'], self.env, 'x')
            self.assertEqual(caught.exception.code, 128 + sig); self.assertNotIn('using the internal disk', err.getvalue())
    def test_termination_never_starts_the_build(self):
        import signal
        with unittest.mock.patch.object(la, '_load_lib', self.term(signal.SIGTERM)):
            with self.assertRaises(SystemExit) as caught:
                self.build(proof_on=())
        self.assertEqual(caught.exception.code, 128 + signal.SIGTERM)
    def test_the_build_call_count_is_zero_after_termination(self):
        import signal
        calls = []
        with unittest.mock.patch.object(la, '_load_lib', self.term(signal.SIGHUP)):
            with self.assertRaises(SystemExit): self.build(calls=calls, proof_on=())
        self.assertEqual(calls, [])
    def test_a_stop_raised_inside_the_nested_writer_call_never_starts_the_build(self):
        import signal
        real = la._load_lib
        def load(path, name):
            mod = real(path, name)
            if path == la.HDD_ROUTE_LIB:
                mod.main = lambda argv, da=None, out=None: la._terminate(signal.SIGTERM, None)   # the handler function, called directly: no signal
            return mod
        calls = []
        with unittest.mock.patch.object(la, '_load_lib', load):
            with self.assertRaises(SystemExit) as caught: self.build(calls=calls, proof_on=())
        self.assertEqual((caught.exception.code, calls), (128 + signal.SIGTERM, []))
        self.assertEqual([n for n in os.listdir(self.e.res) if n.endswith('.res')], [])
    def test_an_import_failure_exit_without_a_signal_is_still_the_internal_path(self):
        def boom(path, name): raise SystemExit(0)
        self.assertEqual(la._TERMINATING, [])
        with unittest.mock.patch.object(la, '_load_lib', boom), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(la.external_route(['build'], self.env, 'x'), (None, None))

class Pending(Case):
    def test_absent_volume_is_pending_not_an_internal_build(self):
        self.e.da.state['present'] = False; rc, calls, err = self.build(); self.assertEqual(rc, la.EXTERNAL_PENDING_EXIT); self.assertNotEqual(la.EXTERNAL_PENDING_EXIT, la.REFUSED_EXIT); self.assertEqual(calls, []); self.assertIn('NOT started', err); self.assertIn('no internal rebuild', err)
        self.assertEqual([n for n in os.listdir(self.e.res) if n.endswith('.res')], [])
    def test_wrong_volume_is_pending(self):
        self.e.da.external_uuid_of = lambda m: '00000000-0000-0000-0000-000000000000'; rc, calls, err = self.build(); self.assertEqual((rc, calls), (la.EXTERNAL_PENDING_EXIT, []))
    def test_prestart_refusal_with_volume_gone_does_not_rebuild_internally(self):
        def gone(): self.e.da.state['present'] = False
        calls = []
        def fake_call(cmd, env=None):
            calls.append(cmd); gone(); return 64
        with unittest.mock.patch.object(la.subprocess, 'call', fake_call), unittest.mock.patch.object(la, 'log'), contextlib.redirect_stderr(io.StringIO()) as err:
            rc = la.admitted_build(['build'], self.env)
        self.assertEqual((rc, len(calls)), (la.EXTERNAL_PENDING_EXIT, 1)); self.assertIn('NOT started', err.getvalue()); self.assertFalse(os.path.exists(self.res()))
    def test_prestart_refusal_with_volume_present_retries_once_internally_with_the_full_estimate(self):
        rc, calls, err = self.build(rcs=(64, 0), proof_on=(1,)); self.assertEqual(rc, 0); self.assertEqual(len(calls), 2)
        c = calls[1]['cmd']; self.assertEqual(c[c.index('--bytes') + 1], str(40 * G)); self.assertNotIn('--external-proof', c); self.assertEqual(calls[1]['target'], self.e.orig); self.assertFalse(os.path.exists(self.res()))

class Delayed(Case):
    def test_refresh_before_enqueue_and_claim(self):
        route, pending = la.external_route(['build'], self.env, 'la-cargo-%d' % os.getpid()); self.assertIsNotNone(route); la._EXTERNAL['route'] = route; first = route['plan']['proof']
        declare = ['--label', 'x', '--external-proof', first]; la.refresh_external(declare); self.assertNotEqual(declare[3 - 1 + 1], first); self.assertEqual(declare[3], route['plan']['proof'])
        self.assertTrue(os.path.exists(declare[3])); route['ext'].release_plan(route['plan'], route['hdd']); la._EXTERNAL['route'] = None
    def test_refresh_without_route_is_a_noop(self):
        d = ['a']; la.refresh_external(d); self.assertEqual(d, ['a'])

if __name__ == '__main__':
    unittest.main()
