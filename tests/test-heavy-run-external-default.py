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
# Route-decision log isolation: a caller-built env dict without the override must never fall through to the machine's real
# ~/.cache/coding-agent-environment/external-route/decisions.jsonl, so every test process points the override at a fresh retained file.
os.environ.setdefault('CAE_EXTERNAL_DECISIONS', os.path.join(tempfile.mkdtemp(prefix='route-log-iso-'), 'decisions.jsonl'))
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
    def test_absent_volume_is_pending_never_an_internal_fallback(self):
        self.e.da.state['present'] = False; a = self.args(); a.max_wait_s = 0; route, err = self.run_default(a)
        self.assertIsNone(route); self.assertIn('pending-timeout', a.external_pending); self.assertEqual(a.bytes, 10 * G); self.assertEqual(a.external_proof, '')
        self.assertEqual([n for n in os.listdir(self.e.res) if n.endswith('.res')], [])
    def test_wrong_volume_is_pending_too(self):
        self.e.da.external_uuid_of = lambda m: '00000000-0000-0000-0000-000000000000'; a = self.args(); a.max_wait_s = 0; route, err = self.run_default(a)
        self.assertIsNone(route); self.assertIn('pending-timeout', a.external_pending)
    def test_main_reports_not_started_and_never_runs_the_command(self):
        self.e.da.state['present'] = False
        with unittest.mock.patch.object(hr, 'admitted') as ran, unittest.mock.patch.object(hr, 'classify_auto', return_value={'weight': 'heavy', 'class': 'build-crate', 'reason': 'x'}), \
             unittest.mock.patch.dict(os.environ, self.env), contextlib.redirect_stderr(io.StringIO()) as err:
            rc = hr.main(['--label', 'job1', '--class', 'auto', '--bytes', str(10 * G), '--max-wait-s', '0', '--', 'cargo', 'build', '-p', 'x'])
        self.assertEqual(rc, hr.TIMEOUT_EXIT); ran.assert_not_called(); self.assertIn('NOT started', err.getvalue()); self.assertIn('no internal rebuild', err.getvalue())
    def test_begin_waits_then_routes_when_the_volume_returns(self):
        self.e.da.state['present'] = False; slept = []
        def sleep(n):
            slept.append(n); self.e.da.state['present'] = True
        p, why = E.begin(['cargo', 'build'], 'build-crate', self.e.enrol, self.e.orig, 'job1', os.getpid(), 10 * G, self.e.da, env={}, host=('darwin', 'arm64'), hdd_route=R,
                         wait_s=600, poll_s=15, notify=lambda m: slept.append(m), sleep=sleep, clock=iter(range(0, 10000, 10)).__next__)
        self.assertIsNone(why); self.assertEqual(slept[0][:7], 'PENDING'); self.assertEqual(slept[1], 15); self.assertIsNotNone(p)
    def test_other_refusals_do_not_wait(self):
        self.e.da.external_capacity_of = lambda path: 105 * G
        slept = []; p, why = E.begin(['cargo', 'build'], 'build-crate', self.e.enrol, self.e.orig, 'job1', os.getpid(), 10 * G, self.e.da, env={}, host=('darwin', 'arm64'), hdd_route=R,
                                    wait_s=600, sleep=slept.append); self.assertIsNone(p); self.assertIn('floor', why); self.assertEqual(slept, [])
    def test_estimate_below_the_default_is_raised_first_exactly_as_legacy_does(self):
        # heavy-run raises a smaller estimate to the class default before routing (legacy refuses/raises it too), so the split starts from the default.
        for declared in (5, 8, 10):
            self.assertEqual(E.internal_charge('build-crate', declared * G, self.e.da), 2 * G)
        self.assertEqual(E.internal_charge('build-crate', 12 * G, self.e.da), 4 * G); self.assertEqual(E.internal_charge('build-workspace', 40 * G, self.e.da), 6 * G)
        with unittest.mock.patch.dict(os.environ, self.env), unittest.mock.patch.object(hr, 'admitted_external') as ae, unittest.mock.patch.object(hr, 'admitted'), \
             unittest.mock.patch.object(hr, 'classify_auto', return_value={'weight': 'heavy', 'class': 'build-crate', 'reason': 'x'}), contextlib.redirect_stderr(io.StringIO()):
            hr.main(['--label', 'job1', '--class', 'auto', '--bytes', str(5 * G), '--', 'cargo', 'build', '-p', 'x'])
            self.assertEqual(ae.call_args[0][0].bytes, 2 * G); self.assertEqual(json.load(open(os.path.join(self.e.res, 'job1.res')))['gib'], 10)
    def test_explicit_estimate_above_the_class_default_is_never_silently_reduced(self):
        a = hr.parse(['--label', 'job1', '--class', 'build-crate', '--bytes', str(32 * G), '--', 'cargo', 'build', '-p', 'x']); route, err = self.run_default(a)
        self.assertEqual(a.bytes, 2 * G + 22 * G); self.assertEqual(json.load(open(os.path.join(self.e.res, 'job1.res')))['gib'], 32)
        b = hr.parse(['--label', 'job2', '--class', 'build-workspace', '--bytes', str(40 * G), '--', 'cargo', 'build', '--workspace']); route2, err = self.run_default(b, dict(self.env, CARGO_TARGET_DIR=self.e.orig + '2'))
        self.assertEqual(b.bytes, 6 * G, err)
    def test_a_library_that_exits_at_import_is_the_legacy_path_not_a_silent_exit(self):
        a = self.args()
        def boom(path, name): raise SystemExit(0)
        err = io.StringIO()
        with unittest.mock.patch.object(hr, '_load_lib', boom), contextlib.redirect_stderr(err): route = hr.default_external(a, self.env)
        self.assertIsNone(route); self.assertEqual(a.bytes, 10 * G); self.assertIn('external routing skipped', err.getvalue())
    def test_main_runs_the_command_and_returns_its_real_rc_when_routing_fails(self):
        """A routing library that exits at import must neither end heavy-run silently (false success) nor hide the command's own failure."""
        def boom(path, name): raise SystemExit(0)
        for command_rc in (0, 101):
            with unittest.mock.patch.object(hr, '_load_lib', boom), unittest.mock.patch.object(hr, 'admitted', return_value=command_rc) as ran, \
                 unittest.mock.patch.object(hr, 'classify_auto', return_value={'weight': 'heavy', 'class': 'build-crate', 'reason': 'x'}), \
                 unittest.mock.patch.dict(os.environ, self.env), contextlib.redirect_stderr(io.StringIO()) as err:
                rc = hr.main(['--label', 'job1', '--class', 'auto', '--bytes', str(10 * G), '--max-wait-s', '0', '--', 'cargo', 'build', '-p', 'x'])
            self.assertEqual(rc, command_rc); ran.assert_called_once(); self.assertIn('external routing skipped', err.getvalue())
            self.assertEqual((ran.call_args[0][0].external_proof, ran.call_args[0][0].bytes), ('', 10 * G))   # the unchanged internal declaration, full charge
    def test_termination_during_routing_is_not_absorbed_and_the_import_exit_control_still_is(self):
        import signal
        self.addCleanup(hr._TERMINATING.clear); hr._TERMINATING.clear()
        def killed(path, name): hr._terminate(signal.SIGTERM, None)          # the handler function, called directly: no real signal
        a = self.args(); err = io.StringIO()
        with unittest.mock.patch.object(hr, '_load_lib', killed), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as caught: hr.default_external(a, self.env)
        self.assertEqual(caught.exception.code, 128 + signal.SIGTERM); self.assertNotIn('using the internal disk', err.getvalue()); self.assertEqual(a.bytes, 10 * G)
        hr._TERMINATING.clear()
        def boom(path, name): raise SystemExit(0)                              # control: an import-time exit with no signal is still the legacy path
        b = self.args()
        with unittest.mock.patch.object(hr, '_load_lib', boom), contextlib.redirect_stderr(io.StringIO()): self.assertIsNone(hr.default_external(b, self.env))
    def test_a_stop_raised_inside_the_nested_writer_call_is_not_absorbed(self):
        import signal
        self.addCleanup(hr._TERMINATING.clear); hr._TERMINATING.clear()
        real = hr._load_lib
        def load(path, name):
            mod = real(path, name)
            if path == hr.HDD_ROUTE_LIB:
                mod.main = lambda argv, da=None, out=None: hr._terminate(signal.SIGHUP, None)    # the handler function, called directly: no signal
            return mod
        a = self.args()
        with unittest.mock.patch.object(hr, '_load_lib', load), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as caught: hr.default_external(a, self.env)
        self.assertEqual(caught.exception.code, 128 + signal.SIGHUP); self.assertEqual(a.bytes, 10 * G); self.assertEqual(a.external_proof, '')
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
    def test_prestart_refusal_with_the_volume_gone_is_pending_not_internal(self):
        a = self.args(); a.max_wait_s = 0; route, _ = self.run_default(a); seen = []
        def fake(args, env):
            seen.append(env.get('CARGO_TARGET_DIR')); args.prestart_failure = True; self.e.da.state['present'] = False; return 64
        with unittest.mock.patch.object(hr, 'admitted', fake), contextlib.redirect_stderr(io.StringIO()) as err:
            rc = hr.admitted_external(a, self.env, route)
        self.assertEqual(rc, hr.TIMEOUT_EXIT); self.assertEqual(len(seen), 1); self.assertNotEqual(seen[0], self.e.orig); self.assertIn('NOT started', err.getvalue())
        self.assertFalse(os.path.exists(os.path.join(self.e.res, 'job1.res')))
    def test_prestart_refusal_retries_once_on_legacy_with_full_charge(self):
        a = self.args(); rc, calls, err = self.run_ext(a, [dict(rc=64, pre=True), dict(rc=0)]); self.assertEqual(rc, 0); self.assertEqual(len(calls), 2)
        self.assertEqual((calls[1]['bytes'], calls[1]['proof'], calls[1]['target'], calls[1]['res']), (10 * G, '', self.e.orig, False)); self.assertEqual(a.external_enrolment, '')
    def test_no_third_attempt(self):
        a = self.args(); rc, calls, err = self.run_ext(a, [dict(rc=64, pre=True), dict(rc=64, pre=True)]); self.assertEqual(rc, 64); self.assertEqual(len(calls), 2)
    def test_unchanged_warm_target_is_a_neutral_note_not_output_and_not_the_warning(self):
        a = self.args(); route, _ = self.run_default(a); target = route['plan']['target']; os.makedirs(os.path.join(target, 'debug', 'deps'))
        route['plan']['baseline'], route['plan']['baseline_complete'] = E.signature(target); calls = []
        def fake(args, env): args.prestart_failure = False; return 0
        err = io.StringIO()
        with unittest.mock.patch.object(hr, 'admitted', fake), contextlib.redirect_stderr(err):
            rc = hr.admitted_external(a, self.env, route)
        self.assertEqual(rc, 0); self.assertNotIn('WARNING', err.getvalue()); self.assertIn('not counted as this job', err.getvalue())
    def test_a_log_that_is_not_private_is_skipped_and_the_job_outcome_is_unchanged(self):
        log = os.path.join(self.e.root, 'shared.jsonl'); open(log, 'w').close(); os.chmod(log, 0o644); self.env[E.DECISIONS_ENV] = log      # group/other readable
        for command_rc in (0, 101):
            self.env['CARGO_TARGET_DIR'] = self.e.orig                                                                        # a fresh job: the previous one rewrote the env
            a = self.args(); rc, calls, err = self.run_ext(a, [dict(rc=command_rc, write=True)])
            self.assertEqual(rc, command_rc); self.assertEqual(len(calls), 1); self.assertFalse(os.path.exists(os.path.join(self.e.res, 'job1.res')))   # same exit code, released
        self.assertEqual(os.path.getsize(log), 0); self.assertEqual(os.stat(log).st_mode & 0o777, 0o644)       # nothing written, nothing repaired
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

class DelayedClaim(Case):
    """q002354 case: the proof written at enqueue is older than the 60 s freshness limit when the grant arrives. The freshness check stays; the claim
    re-validates through the supported refresh against the same live reservation, mount and job identity, and queue order is not touched."""
    def test_stale_proof_is_refused_and_refresh_makes_the_same_reservation_verifiable(self):
        a = self.args(); route, _ = self.run_default(a); plan = route['plan']; res_path = os.path.join(self.e.res, 'job1.res'); before = open(res_path).read()
        proof0 = REAL_DA.load_external_proof(plan['proof'])[0]; enrol = REAL_DA.load_external_proof(self.e.enrol)[0]
        def verify(proof_doc, now):
            return REAL_DA.verify_external_target(proof_doc, enrol, plan['target'], now, 3, uuid_fn=self.e.da.external_uuid_of, dev_fn=self.e.da.external_dev_of,
                                                  label='job1', free_fn=self.e.da.external_capacity_of)
        ext, fields, why = verify(proof0, proof0['ts'] + 1); self.assertIsNone(why)
        self.assertEqual(REAL_DA.external_residual('build-crate', ext, proof0['ts'] + 1)[0], 2 * G)
        ext, fields, why = verify(proof0, proof0['ts'] + 120)           # the delayed claim: same proof 120 s later
        self.assertIsNone(why); self.assertIn('stale', REAL_DA.external_residual('build-crate', ext, proof0['ts'] + 120)[1])   # the freshness check still refuses
        self.assertTrue(E.refresh_plan(plan, R)); proof1 = REAL_DA.load_external_proof(plan['proof'])[0]
        self.assertGreater(proof1['ts'], proof0['ts']); self.assertEqual((proof1['target'], proof1['uuid']), (proof0['target'], proof0['uuid']))
        ext, fields, why = verify(proof1, proof1['ts'] + 1); self.assertIsNone(why); self.assertEqual(REAL_DA.external_residual('build-crate', ext, proof1['ts'] + 1)[0], 2 * G)
        self.assertEqual(open(res_path).read(), before)                 # the reservation (job id, pid, target, GiB, timestamp) is the same file content
    def test_refresh_refused_when_the_volume_is_gone_or_the_job_identity_differs(self):
        a = self.args(); route, _ = self.run_default(a); plan = route['plan']
        self.e.da.state['present'] = False; self.assertFalse(E.refresh_plan(plan, R)); self.e.da.state['present'] = True
        other = dict(plan, owner_pid=plan['owner_pid'] + 1); self.assertFalse(E.refresh_plan(other, R))
        self.assertFalse(E.refresh_plan(dict(plan, target=plan['target'] + 'x'), R))
    def test_granted_claim_refreshes_the_proof_before_run_and_keeps_the_entry(self):
        a = self.args(); route, _ = self.run_default(a); a.external_route = route; plan = route['plan']; first = plan['proof']
        declare = ['--label', 'job1', '--bytes', str(a.bytes), '--external-proof', first, '--external-enrolment', self.e.enrol]
        seen = []
        def fake_call(cmd, env=None):
            seen.append(cmd); job = cmd[cmd.index('--') + 1:]
            if '--queue-id' in cmd: open(job[4], 'w').close()
            return 0
        proof_file = os.path.join(tempfile.mkdtemp(dir=BASE), 'started'); job = ['/bin/sh', '-c', 'x', 'heavy-run', proof_file, 'cargo', 'build']
        with unittest.mock.patch.object(hr, '_capture', return_value=(0, json.dumps({'ok': True, 'id': 'q009999'}))), \
             unittest.mock.patch.object(hr, 'runner_requeue_capable', return_value=True), unittest.mock.patch.object(hr, '_register', return_value=None), \
             unittest.mock.patch.object(hr, '_unregister'), unittest.mock.patch.object(hr, '_release') as released, unittest.mock.patch.object(hr, 'record_footprint'), \
             unittest.mock.patch.object(hr, 'entry_status', return_value=('ok', {'state': 'GRANTED'})), unittest.mock.patch.object(hr.subprocess, 'call', fake_call), \
             contextlib.redirect_stderr(io.StringIO()):
            a.ticket, a.repo, a.harness, a.max_wait_s = 'SPE-217', 'x', 'claude', 3600
            rc = hr._queued(a, declare, ['--ttl-s', '60'], job, proof_file, 'sess', self.env, lambda s: None, lambda: 0.0)
        self.assertEqual(rc, 0); claim = [c for c in seen if '--queue-id' in c][0]
        used = claim[claim.index('--external-proof') + 1]
        self.assertNotEqual(used, first); self.assertEqual(used, plan['proof']); self.assertTrue(os.path.exists(used)); self.assertEqual(claim[claim.index('--queue-id') + 1], 'q009999')
        self.assertEqual(claim[claim.index('--label') + 1], 'job1')
    def test_unrefreshable_claim_keeps_the_old_proof_so_admission_refuses_never_downgrades(self):
        a = self.args(); route, _ = self.run_default(a); a.external_route = route; first = route['plan']['proof']; declare = ['--external-proof', first]
        self.e.da.state['present'] = False; hr.refresh_external(a, declare); self.assertEqual(declare[1], first)

REAL_DA = T.REAL

if __name__ == '__main__':
    unittest.main()
