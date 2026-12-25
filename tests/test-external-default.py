"""Default external routing (SPE-217): eligibility, reservation lifecycle through the supported writer, proof refresh, mount-loss pause and
resume, rollback switches. Fresh directories under tempfile; nothing is removed by this test (each run's directory is kept for inspection)."""
import importlib.util, io, json, os, signal, sys, tempfile, time, types, unittest, unittest.mock
H = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); sys.path.insert(0, H + '/scripts')
import external_default as E
import hdd_route as R
def load(name, path):
    sp = importlib.util.spec_from_file_location(name, path); m = importlib.util.module_from_spec(sp); sys.modules[name] = m; sp.loader.exec_module(m); return m
REAL = load('da_real', H + '/scripts/disk-admission.py'); G = 2**30
# Route-decision log isolation: a caller-built env dict without the override must never fall through to the machine's real
# ~/.cache/coding-agent-environment/external-route/decisions.jsonl, so every test process points the override at a fresh retained file.
os.environ.setdefault('CAE_EXTERNAL_DECISIONS', os.path.join(tempfile.mkdtemp(prefix='route-log-iso-'), 'decisions.jsonl'))
UUID = '7091EDF3-73AC-4672-9713-2893C65DA30C'
BASE = os.environ.get('EXT_DEFAULT_TEST_OUT') or tempfile.mkdtemp(prefix='ext-default-test-')

def fake_da(mount, uuid=UUID, free=500 * G, present=None):
    """The real module with the three live volume reads replaced: uuid (switchable), device (mount subtree = 7, everything else 3), capacity."""
    ns = types.SimpleNamespace(**{k: getattr(REAL, k) for k in dir(REAL) if not k.startswith('__')})
    state = {'present': True if present is None else present}
    ns.external_uuid_of = lambda m: uuid if state['present'] else None
    ns.external_dev_of = lambda path: 7 if os.path.realpath(path).startswith(os.path.realpath(mount)) else 3
    ns.external_capacity_of = lambda path: free
    ns.state = state
    return ns

class Env:
    def __init__(self, tag):
        self.root = tempfile.mkdtemp(prefix=tag + '-', dir=BASE)
        self.mount = os.path.realpath(os.path.join(self.root, 'vol')); os.makedirs(self.mount)
        self.res = os.path.join(self.mount, 'ncc-reservations'); os.makedirs(self.res)
        self.enrol = os.path.join(self.root, 'enrolment.json')
        self.write({'mount': self.mount, 'reservations': self.res, 'uuid': UUID})
        self.da = fake_da(self.mount)
        self.orig = os.path.join(self.root, 'work', 'proj', 'target'); os.makedirs(os.path.dirname(self.orig))
    def write(self, doc):
        with open(self.enrol, 'w') as handle: json.dump(doc, handle)
    def plan(self, command=('cargo', 'build', '-p', 'x'), cls='build-crate', label='job1', pid=None, env=None, host=('darwin', 'arm64'), orig=None):
        return E.plan(list(command), cls, self.enrol, self.orig if orig is None else orig, label, pid or os.getpid(), 10 * G, self.da, env=env if env is not None else {}, host=host, hdd_route=R)

class Eligibility(unittest.TestCase):
    def test_direct_cargo_and_launchers(self):
        for c in (['cargo', 'build'], ['env', 'A=1', 'cargo', 'test'], ['rtk', 'cargo', 'build'], ['/opt/x/cargo', 'check'], ['time', 'nohup', 'cargo', 'build']):
            self.assertTrue(E.target_is_ours(c)[0], c)
    def test_own_target_not_ours(self):
        for c in (['cargo', 'build', '--target-dir', '/x'], ['cargo', 'build', '--target-dir=/x'], ['python3', 'x.py'], ['make'], ['bash', '-c', 'CARGO_TARGET_DIR=/x cargo build'],
                  ['bash', '-c', 'export CARGO_TARGET_DIR=$HOME/t; cargo b'], ['bash', '-c', 'cargo build --target-dir t']):
            self.assertFalse(E.target_is_ours(c)[0], c)
    def test_script_without_target_is_ours(self):
        self.assertTrue(E.target_is_ours(['bash', '-c', 'cargo build && cargo test'])[0])
        d = tempfile.mkdtemp(dir=BASE); f = os.path.join(d, 's.sh'); open(f, 'w').write('cargo build\n'); self.assertTrue(E.target_is_ours(['bash', f])[0])
        g = os.path.join(d, 't.sh'); open(g, 'w').write('export CARGO_TARGET_DIR=/q\ncargo build\n'); self.assertFalse(E.target_is_ours(['bash', g])[0])
        self.assertFalse(E.target_is_ours(['bash', os.path.join(d, 'missing.sh')])[0])
    def test_expansion_bypasses_found_in_review_are_refused(self):
        for text in ('cargo build --target-\\\ndir=/x', 'cargo build "--target-\\\ndir=/x"', 'cargo build --target-{dir,}=/x', 'cargo build --target-d* /x', 'cargo build --target-d? /x',
                     'cargo build --target-[d]ir /x', 'cargo build # --target-dir /x', 'cargo build !x', 'cargo build --target-dir="$X"', "cargo build '--target-dir' /x",
                     'RUSTFLAGS=--out-dir=/x cargo build', 'RUSTC_WRAPPER=/w cargo build', 'CARGO_X=1 cargo build', 'cargo -C /x build', 'cargo --color always build', 'cargo -Zfoo build'):
            self.assertFalse(E.target_is_ours(['bash', '-c', text])[0], text)
        self.assertTrue(E.target_is_ours(['bash', '-c', 'cargo build -p my-crate --features a,b --release'])[0])
    def test_whole_command_checks_precede_the_script_branch(self):
        self.assertFalse(E.target_is_ours(['env', 'CARGO_TARGET_DIR=/x', 'bash', '-c', 'cargo build'])[0])
        d = tempfile.mkdtemp(dir=BASE); sub = os.path.join(d, 'evidence-dir'); os.makedirs(sub); f = os.path.join(sub, 's.sh'); open(f, 'w').write('cargo build\n')
        self.assertFalse(E.target_is_ours(['bash', f])[0])
        self.assertFalse(E.target_is_ours(['env', 'RUSTFLAGS=-Cx', 'cargo', 'build'])[0])
    def test_aliases_and_unknown_subcommands_refused_builtins_kept(self):
        for c in (['cargo', 'myalias'], ['cargo', 'xtask', 'dist'], ['cargo'], ['cargo', '--version']): self.assertFalse(E.target_is_ours(c)[0], c)
        for c in (['cargo', 'b'], ['cargo', '+nightly', 'build'], ['cargo', 'nextest', 'run'], ['cargo', 'test', '--workspace'], ['cargo', 'clippy']): self.assertTrue(E.target_is_ours(c)[0], c)
    def test_argv_overrides_and_every_word_checked(self):
        for c in (['CARGO_TARGET_DIR=/x', 'cargo', 'build'], ['env', 'CARGO_BUILD_TARGET_DIR=/x', 'cargo', 'build'], ['cargo', '--config', 'build.target-dir="/x"', 'build'],
                  ['cargo', '--config=build.target-dir="/x"', 'build'], ['env', '-u', 'HOME', 'cargo', 'build'], ['env', '-i', 'cargo', 'build'],
                  ['cargo', 'build', '--manifest-path', '/a/private-target-x/Cargo.toml'], ['cargo', 'build', '--manifest-path=/a/secrets/Cargo.toml'],
                  ['cargo', '-C', '/a/website', 'build'], ['cargo', 'build', '-C'], ['cargo', 'build', '-p', 'evidence-tool'], ['cargo', 'build', 'CARGO_HOME=/x']):
            self.assertFalse(E.target_is_ours(c)[0], c)
        self.assertTrue(E.target_is_ours(['cargo', 'build', '--manifest-path', 'Cargo.toml'])[0])
    def test_script_text_deny_and_cd(self):
        for text in ('cd /x && cargo build', 'pushd sub; cargo build', 'cargo build # uses evidence dir', 'cargo build && cat ~/.ssh/x'):
            self.assertFalse(E.target_is_ours(['bash', '-c', text])[0], text)
        self.assertTrue(E.target_is_ours(['bash', '-c', 'cargo build && cargo test'])[0])
    def test_nested_and_complex_scripts_are_not_ours(self):
        for text in ("cargo build --'target'-dir=/Users/x/Private/t", 'cargo \'--target\'"-dir" /x build', "set -- --'target'-dir /x; cargo build \"$@\"", 'set -e\ncargo build', 'cargo build > out.txt',
                     'cargo build 2>&1', 'cargo build < in', '(cargo build)', 'cargo build $X', 'cargo build ~/x', 'cargo myalias', 'cargo build CARGO_BUILD_BUILD_DIR=/x', 'cargo -Z build-dir build',
                     'cat <<EOF\ncargo build\nEOF', './build-all.sh', 'source env.sh; cargo build', 'cargo build | tee x', 'cargo build &', 'make', 'cargo build && ./post.sh', 'x=$(cargo build)', '`cargo build`'):
            self.assertFalse(E.target_is_ours(['bash', '-c', text])[0], text)
        for text in ('cargo build && cargo test', 'cargo build\n# note\ncargo test', 'cargo build || cargo test', 'cargo "build"'):
            self.assertTrue(E.target_is_ours(['bash', '-c', text])[0], text)
    def test_script_over_the_read_bound_is_not_judged_by_its_head(self):
        d = tempfile.mkdtemp(dir=BASE); f = os.path.join(d, 'big.sh'); open(f, 'w').write('cargo build\n' + '# pad\n' * 60000 + 'export CARGO_TARGET_DIR=/x\n')
        self.assertGreater(os.path.getsize(f), E.SCRIPT_MAX); self.assertFalse(E.target_is_ours(['bash', f])[0])
    def test_deny_list(self):
        e = Env('deny')
        for bad in ('private-target-x/target', 'a/.rc8-evidence/t/target', 'local-agent-evidence-HORO-2403/target', 'fornax-cloud-final-b37403d1/target', 'secrets/t', 'website/t', 'p/.ssh/t'):
            path = os.path.join(e.root, bad); os.makedirs(os.path.dirname(path), exist_ok=True)
            t, why = e.plan(orig=path); self.assertIsNone(t, bad); self.assertIn('protected', why)
    def test_cwd_deny(self):
        e = Env('cwd'); old = os.getcwd(); d = os.path.join(e.root, 'evidence-x'); os.makedirs(d); os.chdir(d)
        try: self.assertIn('protected', e.plan()[1])
        finally: os.chdir(old)
    def test_host_class_switch(self):
        e = Env('host')
        self.assertIn('M3', e.plan(host=('darwin', 'x86_64'))[1]); self.assertIn('M3', e.plan(host=('linux', 'arm64'))[1])
        self.assertIn('not offered', e.plan(cls='container-suite')[1]); self.assertIn('not offered', e.plan(cls='python-gate')[1])
        self.assertIn('disabled', e.plan(env={'CAE_EXTERNAL_TARGET': 'off'})[1])
        self.assertEqual(os.listdir(e.res), [])
    def test_no_target_and_relative(self):
        e = Env('nt'); self.assertIsNone(e.plan(orig='')[0]); self.assertIsNone(e.plan(orig='rel/target')[0])

class Lifecycle(unittest.TestCase):
    def test_plan_reserves_and_release_removes_only_own(self):
        e = Env('life'); p, why = e.plan(); self.assertIsNone(why)
        self.assertTrue(p['target'].startswith(os.path.join(e.mount, 'ncc-build-outputs', 'targets') + '/')); self.assertTrue(os.path.isdir(p['target']))
        self.assertEqual(p['residual_bytes'], 2 * G); self.assertEqual(os.listdir(e.res).count('job1.res'), 1)
        doc = json.load(open(os.path.join(e.res, 'job1.res'))); self.assertEqual((doc['id'], doc['target'], doc['pid']), ('job1', p['target'], os.getpid()))
        other = R.reserve(e.res, 'other', 5, target=os.path.join(e.mount, 'x'), pid=os.getpid())
        E.release_plan(p, R); self.assertFalse(os.path.exists(os.path.join(e.res, 'job1.res'))); self.assertTrue(os.path.exists(other)); self.assertFalse(os.path.exists(p['proof']))
    def test_proof_verifies_in_the_unchanged_admission(self):
        e = Env('verify'); p, _ = e.plan()
        proof = REAL.load_external_proof(p['proof'])[0]; enrol = REAL.load_external_proof(e.enrol)[0]
        ext, fields, why = REAL.verify_external_target(proof, enrol, p['target'], __import__('time').time(), 3, uuid_fn=e.da.external_uuid_of, dev_fn=e.da.external_dev_of,
                                                       label='job1', free_fn=e.da.external_capacity_of)
        self.assertIsNone(why, why); self.assertEqual(fields['ext_target'], p['target']); self.assertEqual(REAL.external_residual('build-crate', ext, __import__('time').time())[0], 2 * G)
    def test_same_original_same_mirror_different_originals_differ(self):
        e = Env('mirror'); a = E.external_target_for(e.orig, '/V/b'); self.assertEqual(a, E.external_target_for(e.orig, '/V/b'))
        self.assertNotEqual(a, E.external_target_for(e.orig + '2', '/V/b')); self.assertTrue(a.endswith('/target'))
    def test_cap_two_then_queue_reason_and_no_leftover(self):
        e = Env('cap'); a, _ = e.plan(label='a'); b, _ = e.plan(label='b', orig=e.orig + 'b'); c, why = e.plan(label='c', orig=e.orig + 'c')
        self.assertTrue(a and b); self.assertIsNone(c); self.assertIn('QUEUE', why); self.assertEqual(sorted(os.listdir(e.res)), ['.lock', 'a.res', 'b.res'])
        E.release_plan(a, R); d, why = e.plan(label='c', orig=e.orig + 'c'); self.assertIsNone(why)
    def test_floor_refusal_reserves_nothing(self):
        e = Env('floor'); e.da.external_capacity_of = lambda path: 105 * G
        t, why = e.plan(); self.assertIsNone(t); self.assertIn('floor', why); self.assertEqual([n for n in os.listdir(e.res) if n.endswith('.res')], [])
    def test_unmounted_or_wrong_uuid_or_disabled_or_missing_enrolment(self):
        e = Env('mount'); e.da.state['present'] = False; self.assertIn('not mounted', e.plan()[1])
        e.da.state['present'] = True; e.da.external_uuid_of = lambda m: '00000000-0000-0000-0000-000000000000'; self.assertIn('UUID changed', e.plan()[1])
        e.da.external_uuid_of = lambda m: UUID; e.write({'mount': e.mount, 'reservations': e.res, 'uuid': UUID, 'enabled': False}); self.assertIn('disabled', e.plan()[1])
        os.unlink(e.enrol); self.assertIn('no usable enrolment', e.plan()[1])
    def test_dead_owner_reservation_is_reaped_before_reserving(self):
        e = Env('reap'); R.reserve(e.res, 'ghost1', 5, target=os.path.join(e.mount, 'g1'), pid=2**22 + 12345); R.reserve(e.res, 'ghost2', 5, target=os.path.join(e.mount, 'g2'), pid=2**22 + 12346)
        p, why = e.plan(); self.assertIsNone(why); self.assertNotIn('ghost1.res', os.listdir(e.res))
    def test_refresh_reissues_proof_for_own_reservation_only(self):
        e = Env('refresh'); p, _ = e.plan(); old = p['proof']; self.assertTrue(E.refresh_plan(p, R)); self.assertNotEqual(old, p['proof']); self.assertTrue(os.path.exists(p['proof']))
        q = dict(p, label='someone-else'); self.assertFalse(E.refresh_plan(q, R))
        E.release_plan(p, R); self.assertFalse(E.refresh_plan(dict(p), R))
    def test_target_already_external_is_not_remirrored(self):
        e = Env('already'); inside = os.path.join(e.mount, 'somewhere', 'target'); os.makedirs(inside); self.assertIn('already on the external', e.plan(orig=inside)[1])
    def test_honoured(self):
        e = Env('hon'); p, _ = e.plan(); self.assertFalse(E.honoured(p)); open(os.path.join(p['target'], 'CACHEDIR.TAG'), 'w').close(); self.assertTrue(E.honoured(p))

class DecisionLog(unittest.TestCase):
    """record_decision(): one line per begin() outcome, no command or path, bounded, never raises."""
    def run_begin(self, tag, command=('cargo', 'build'), **kw):
        e = Env(tag); log = os.path.join(e.root, 'decisions.jsonl'); env = {E.DECISIONS_ENV: log}
        p, why = E.begin(list(command), 'build-crate', e.enrol, e.orig, 'job-' + tag, os.getpid(), 10 * G, e.da, env=env, host=kw.get('host', ('darwin', 'arm64')),
                         hdd_route=R, wait_s=kw.get('wait_s', 0), poll_s=1, notify=lambda m: None)
        return e, log, p, why
    def lines(self, log):
        return [json.loads(l) for l in open(log)] if os.path.exists(log) else []
    def test_routed_job_is_recorded_without_command_or_path(self):
        e, log, p, why = self.run_begin('dlr', command=('cargo', 'build', '-p', 'uniquepkgname'))
        self.assertIsNotNone(p, why); rows = self.lines(log); self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['routed'], rows[0]['reason_code'], rows[0]['label_id'], rows[0]['class']), (True, None, E.opaque_id('job-dlr'), 'build-crate')); self.assertNotIn('label', rows[0]); self.assertNotIn('reason', rows[0])
        text = open(log).read(); self.assertNotIn('uniquepkgname', text); self.assertNotIn(e.root, text); self.assertEqual(len(rows[0]['target_id']), 16)
        self.assertEqual(os.stat(log).st_mode & 0o777, 0o600); E.release_plan(p, R)
    def test_ineligible_job_records_the_reason(self):
        e, log, p, why = self.run_begin('dli', command=('python3', 'check.py'))
        self.assertIsNone(p); rows = self.lines(log); self.assertEqual(len(rows), 1); self.assertFalse(rows[0]['routed']); self.assertEqual(rows[0]['reason_code'], 'ineligible-command'); self.assertNotIn(why, open(log).read())
    def test_protected_target_records_the_reason(self):
        e = Env('dlp'); log = os.path.join(e.root, 'd.jsonl'); orig = os.path.join(e.root, 'private-target-x', 'target')
        p, why = E.begin(['cargo', 'build'], 'build-crate', e.enrol, orig, 'j', os.getpid(), 10 * G, e.da, env={E.DECISIONS_ENV: log}, host=('darwin', 'arm64'), hdd_route=R, wait_s=0)
        self.assertIsNone(p); self.assertEqual(self.lines(log)[0]['reason_code'], 'protected-target')
    def test_absent_volume_timeout_is_recorded_once(self):
        e = Env('dla'); e.da.external_uuid_of = lambda path: None; log = os.path.join(e.root, 'd.jsonl')
        p, why = E.begin(['cargo', 'build'], 'build-crate', e.enrol, e.orig, 'j', os.getpid(), 10 * G, e.da, env={E.DECISIONS_ENV: log}, host=('darwin', 'arm64'), hdd_route=R,
                         wait_s=0, poll_s=1, notify=lambda m: None)
        self.assertTrue(why.startswith('pending-timeout')); rows = self.lines(log); self.assertEqual(len(rows), 1); self.assertEqual(rows[0]['reason_code'], 'pending-timeout')
    def test_unwritable_or_symlinked_log_never_raises_or_follows(self):
        e = Env('dlu'); target = os.path.join(e.root, 'victim'); open(target, 'w').write('keep'); link = os.path.join(e.root, 'link.jsonl'); os.symlink(target, link)
        E.record_decision('j', 'build-crate', True, '', e.orig, {E.DECISIONS_ENV: link}); self.assertEqual(open(target).read(), 'keep')
        E.record_decision('j', 'build-crate', True, '', e.orig, {E.DECISIONS_ENV: os.path.join(target, 'x', 'y.jsonl')})   # parent is a file
    def test_log_failure_never_changes_the_routing_outcome(self):
        e1, log1, p1, why1 = self.run_begin('dlf1'); E.release_plan(p1, R)
        e2 = Env('dlf2'); bad = os.path.join(e2.root, 'file'); open(bad, 'w').close()
        p2, why2 = E.begin(['cargo', 'build'], 'build-crate', e2.enrol, e2.orig, 'job-dlf1', os.getpid(), 10 * G, e2.da, env={E.DECISIONS_ENV: os.path.join(bad, 'x', 'd.jsonl')},
                           host=('darwin', 'arm64'), hdd_route=R, wait_s=0, poll_s=1, notify=lambda m: None)
        self.assertEqual((p1 is not None, why1), (p2 is not None, why2)); E.release_plan(p2, R)
    def test_log_is_bounded_by_repeated_appends(self):
        e = Env('dlr2'); log = os.path.join(e.root, 'd.jsonl'); env = {E.DECISIONS_ENV: log}; old = E.DECISIONS_MAX_BYTES; E.DECISIONS_MAX_BYTES = 2000
        try:
            for i in range(200): E.record_decision('job%d' % i, 'build-crate', False, 'r' * 50, e.orig, env)
        finally: E.DECISIONS_MAX_BYTES = old
        size = os.path.getsize(log); self.assertLessEqual(size, 2000); self.assertGreater(size, 0); self.assertTrue(all(json.loads(l) for l in open(log)))
    def test_the_serialised_line_never_pushes_the_log_over_the_cap(self):
        e = Env('dlc'); log = os.path.join(e.root, 'd.jsonl'); open(log, 'wb').write(b'x' * (E.DECISIONS_MAX_BYTES - 1)); os.chmod(log, 0o600)   # one byte below the cap
        E.record_decision('job', 'build-crate', True, '', e.orig, {E.DECISIONS_ENV: log}); self.assertEqual(os.path.getsize(log), E.DECISIONS_MAX_BYTES - 1)
        open(log, 'wb').write(b'x' * (E.DECISIONS_MAX_BYTES - 10**4)); os.chmod(log, 0o600); E.record_decision('job', 'build-crate', True, '', e.orig, {E.DECISIONS_ENV: log})
        self.assertGreater(os.path.getsize(log), E.DECISIONS_MAX_BYTES - 10**4); self.assertLessEqual(os.path.getsize(log), E.DECISIONS_MAX_BYTES)
    def test_a_writer_that_cannot_take_the_lock_skips_and_never_waits(self):
        import fcntl
        e = Env('dll'); log = os.path.join(e.root, 'd.jsonl'); holder = os.open(log, os.O_WRONLY | os.O_CREAT, 0o600); fcntl.flock(holder, fcntl.LOCK_EX)
        try:
            started = time.time(); E.record_decision('job', 'build-crate', True, '', e.orig, {E.DECISIONS_ENV: log}); self.assertLess(time.time() - started, 2)
        finally: os.close(holder)
        self.assertEqual(os.path.getsize(log), 0)
    def test_records_carry_only_codes_and_opaque_ids_never_raw_caller_strings(self):
        e = Env('dlo'); log = os.path.join(e.root, 'd.jsonl'); env = {E.DECISIONS_ENV: log}
        E.record_decision('label with /Users/someone/secret path', 'weird-class', False, 'no usable enrolment (/Users/someone/enrol.json)', '/Users/someone/proj/target', env)
        E.record_decision('x', 'build-crate', False, 'something never seen before /Users/x', e.orig, env)
        rows = self.lines(log); text = open(log).read(); self.assertNotIn('someone', text); self.assertNotIn('/Users', text)
        self.assertEqual((rows[0]['class'], rows[0]['reason_code']), ('other', 'enrolment-unusable')); self.assertEqual(rows[1]['reason_code'], 'other')
        self.assertTrue(all(len(r['label_id']) == 16 and (r['target_id'] is None or len(r['target_id']) == 16) for r in rows))
        self.assertTrue(all(set(r) == {'kind', 'label_id', 'class', 'routed', 'reason_code', 'target_id', 'ts'} for r in rows))
    def test_every_known_reason_maps_to_a_stable_code(self):
        for why, code in (('external routing is M3 (darwin arm64) only', 'not-m3'), ('class x is not offered', 'class-not-offered'), ('volume-absent: gone', 'volume-absent'),
                          ('external reservation REFUSE: floor', 'reservation-refused'), ('the script contains a backslash', 'ineligible-command'), ('enrolment is disabled', 'enrolment-disabled')):
            self.assertEqual(E.reason_code(why), code, why)
    def test_an_existing_log_that_is_not_a_private_regular_file_is_never_written(self):
        """Harmless fake metadata: the descriptor's fstat is replaced, the real file stays empty. The record is skipped, nothing is repaired, and the
        routing outcome is identical to a run with a healthy log."""
        import stat as st_mod
        real = os.fstat
        def fake(mode=None, uid=None):
            def fstat(fd):
                r = real(fd)
                class Meta:
                    st_mode = mode if mode is not None else r.st_mode; st_uid = uid if uid is not None else r.st_uid; st_size = r.st_size
                return Meta
            return fstat
        me = os.getuid(); cases = {'fifo': (st_mod.S_IFIFO | 0o600, None), 'directory': (st_mod.S_IFDIR | 0o700, None), 'character device': (st_mod.S_IFCHR | 0o600, None),
                                   'other owner': (None, me + 1), 'group readable': (st_mod.S_IFREG | 0o640, None), 'world readable': (st_mod.S_IFREG | 0o604, None),
                                   'group writable': (st_mod.S_IFREG | 0o620, None), 'world writable': (st_mod.S_IFREG | 0o602, None)}
        outcomes = {}
        for name, (mode, uid) in cases.items():
            e = Env('dlm-' + name.replace(' ', '')); log = os.path.join(e.root, 'd.jsonl'); open(log, 'w').close(); os.chmod(log, 0o600); env = {E.DECISIONS_ENV: log}
            class FakeOs:
                fstat = staticmethod(fake(mode, uid))
                def __getattr__(self, name): return getattr(os, name)
            with unittest.mock.patch.object(E, 'os', FakeOs()):
                p, why = E.begin(['cargo', 'build'], 'build-crate', e.enrol, e.orig, 'job-m', os.getpid(), 10 * G, e.da, env=env, host=('darwin', 'arm64'), hdd_route=R, wait_s=0, poll_s=1, notify=lambda m: None)
                E.record_output(p, 'unknown', env) if p else None
            self.assertEqual(os.path.getsize(log), 0, name)                                   # skipped: nothing written
            self.assertEqual(os.stat(log).st_mode & 0o777, 0o600, name)                       # and no permission repair either way
            outcomes[name] = (p is not None, why); E.release_plan(p, R) if p else None
        self.assertEqual(set(outcomes.values()), {(True, None)})                              # the job was routed exactly as with a healthy log
    def test_real_group_or_world_accessible_existing_files_are_skipped_and_private_ones_are_written(self):
        for mode, written in ((0o600, True), (0o400 | 0o200, True), (0o640, False), (0o660, False), (0o644, False), (0o666, False), (0o604, False)):
            e = Env('dlr-%o' % mode); log = os.path.join(e.root, 'd.jsonl'); open(log, 'w').close(); os.chmod(log, mode)
            E.record_decision('job', 'build-crate', True, '', e.orig, {E.DECISIONS_ENV: log})
            self.assertEqual(os.path.getsize(log) > 0, written, oct(mode)); self.assertEqual(os.stat(log).st_mode & 0o777, mode, oct(mode))   # never chmod'd
    def test_a_new_log_is_created_private_and_a_symlink_is_still_refused(self):
        e = Env('dln'); log = os.path.join(e.root, 'new.jsonl'); E.record_decision('job', 'build-crate', True, '', e.orig, {E.DECISIONS_ENV: log})
        self.assertEqual(os.stat(log).st_mode & 0o777, 0o600); self.assertGreater(os.path.getsize(log), 0)
        target = os.path.join(e.root, 'real.jsonl'); open(target, 'w').close(); os.chmod(target, 0o600); link = os.path.join(e.root, 'ln.jsonl'); os.symlink(target, link)
        E.record_decision('job', 'build-crate', True, '', e.orig, {E.DECISIONS_ENV: link}); self.assertEqual(os.path.getsize(target), 0)
    def test_a_caller_built_env_without_the_override_never_reaches_the_real_default_path(self):
        """Isolation regression: begin() with a bare env dict must follow the process override, not DECISIONS_PATH."""
        e = Env('dliso'); sentinel = os.path.join(e.root, 'must-stay-absent.jsonl'); proc_log = os.path.join(e.root, 'proc.jsonl')
        with unittest.mock.patch.object(E, 'DECISIONS_PATH', sentinel), unittest.mock.patch.dict(os.environ, {E.DECISIONS_ENV: proc_log}):
            p, why = E.begin(['cargo', 'build'], 'build-crate', e.enrol, e.orig, 'job-iso', os.getpid(), 10 * G, e.da, env={}, host=('darwin', 'arm64'), hdd_route=R, wait_s=0, poll_s=1, notify=lambda m: None)
        self.assertIsNotNone(p, why); E.release_plan(p, R)
        self.assertFalse(os.path.exists(sentinel)); self.assertGreater(os.path.getsize(proc_log), 0)
    def test_the_test_process_override_is_set_and_is_not_the_real_log(self):
        real = os.path.expanduser('~/.cache/coding-agent-environment/external-route/decisions.jsonl')
        self.assertNotEqual(os.path.realpath(os.environ.get(E.DECISIONS_ENV, '')), os.path.realpath(real)); self.assertTrue(os.environ.get(E.DECISIONS_ENV))
    def test_log_is_bounded(self):
        e = Env('dlb'); log = os.path.join(e.root, 'd.jsonl'); open(log, 'w').write('x' * E.DECISIONS_MAX_BYTES); os.chmod(log, 0o600)
        E.record_decision('j', 'build-crate', True, '', e.orig, {E.DECISIONS_ENV: log}); self.assertEqual(os.path.getsize(log), E.DECISIONS_MAX_BYTES)

class Observation(unittest.TestCase):
    """honoured()/observation(): only this job's own output counts. Content that was already in the reused mirrored target is never attributed to it."""
    def warm(self, tag):
        """A plan whose reused target already holds a Cargo-shaped debug/ from an earlier job."""
        e = Env(tag); p, _ = e.plan(); deps = os.path.join(p['target'], 'debug', 'deps'); os.makedirs(deps); open(os.path.join(deps, 'libold.rlib'), 'w').close()
        os.makedirs(os.path.join(p['target'], 'debug', '.fingerprint'))
        E.release_plan(p, R); q, why = e.plan(); self.assertIsNotNone(q, why); return e, q, deps
    def test_preexisting_unchanged_content_is_unknown_not_honoured(self):
        e, q, deps = self.warm('obs1'); self.assertTrue(q['baseline'])
        self.assertEqual(E.observation(q), 'unknown'); self.assertFalse(E.honoured(q))
    def test_a_write_after_the_baseline_is_observed(self):
        e, q, deps = self.warm('obs2'); open(os.path.join(deps, 'libnew.rlib'), 'w').close(); st = os.stat(deps); os.utime(deps, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
        self.assertEqual(E.observation(q), 'changed'); self.assertTrue(E.honoured(q))
    def test_output_into_an_empty_target_is_observed_and_nothing_is_none(self):
        e = Env('obs3'); p, _ = e.plan(); self.assertEqual((p['baseline'], p['baseline_complete']), ({}, True)); self.assertEqual(E.observation(p), 'none')
        os.makedirs(os.path.join(p['target'], 'debug')); self.assertEqual(E.observation(p), 'changed')
    def test_cargo_lock_files_alone_are_not_output(self):
        e, q, deps = self.warm('obs4'); open(os.path.join(q['target'], 'debug', '.cargo-lock'), 'w').close(); open(os.path.join(q['target'], '.cargo-lock'), 'w').close()
        self.assertEqual(E.observation(q), 'unknown')
    def test_a_plan_without_a_baseline_is_unknown_never_observed(self):
        e, q, deps = self.warm('obs5'); q.pop('baseline'); self.assertEqual(E.observation(q), 'unknown')
    def test_signature_is_shallow_and_bounded(self):
        e, q, deps = self.warm('obs6'); os.makedirs(os.path.join(deps, 'deep', 'er'))
        sig, complete = E.signature(q['target']); self.assertTrue(complete); self.assertTrue(all(k.count('/') <= 1 for k in sig), sig)
        big = os.path.join(e.root, 'big'); os.makedirs(os.path.join(big, 'debug'))
        for i in range(E._SIG_MAX + 50): os.makedirs(os.path.join(big, 'debug', 'd%d' % i))
        sig_big, complete_big = E.signature(big); self.assertLessEqual(len(sig_big), E._SIG_MAX); self.assertFalse(complete_big)
    def test_an_unreadable_baseline_is_unknown_never_changed(self):
        e, q, deps = self.warm('obs8'); real = os.scandir
        def fail_once(path):
            raise PermissionError(13, 'denied')
        with unittest.mock.patch.object(E.os, 'scandir', fail_once):
            sig, complete = E.signature(q['target']); self.assertFalse(complete)
        q['baseline'], q['baseline_complete'] = sig, complete                       # an incomplete baseline, then a perfectly readable target
        self.assertEqual(E.observation(q), 'unknown'); self.assertFalse(E.honoured(q))
        q['baseline'], q['baseline_complete'] = {}, False; self.assertEqual(E.observation(q), 'unknown')   # not even an empty-looking baseline counts when it was incomplete
    def test_an_unreadable_current_sample_is_unknown(self):
        e, q, deps = self.warm('obs9')
        with unittest.mock.patch.object(E.os, 'scandir', side_effect=PermissionError(13, 'denied')):
            self.assertEqual(E.observation(q), 'unknown')
    def test_a_removal_only_delta_is_unknown(self):
        e, q, deps = self.warm('obs10'); open(os.path.join(q['target'], 'stray.txt'), 'w').close()
        q['baseline'], q['baseline_complete'] = E.signature(q['target'])
        os.remove(os.path.join(q['target'], 'stray.txt')); os.rmdir(os.path.join(q['target'], 'debug', '.fingerprint'))      # entries gone; nothing new, nothing changed
        self.assertEqual(E.observation(q), 'unknown'); self.assertFalse(E.honoured(q))
    def test_a_removal_inside_a_tracked_subdirectory_is_a_known_limit_it_moves_that_mtime(self):
        e, q, deps = self.warm('obs10b'); os.remove(os.path.join(deps, 'libold.rlib')); st = os.stat(deps); os.utime(deps, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
        self.assertEqual(E.observation(q), 'changed')   # documented: a shallow signature cannot tell an addition from a removal inside deps/, .fingerprint/ or incremental/
    def test_only_a_new_or_changed_current_entry_is_positive(self):
        e, q, deps = self.warm('obs11'); os.makedirs(os.path.join(q['target'], 'release')); self.assertEqual(E.observation(q), 'changed')
    def test_a_child_that_disappears_during_the_walk_is_incomplete_and_unknown_before_and_after(self):
        e, q, deps = self.warm('obs14'); real = os.scandir; debug = os.path.join(q['target'], 'debug')
        def vanish(path):
            if os.fspath(path) == debug: raise FileNotFoundError(2, 'gone')
            return real(path)
        with unittest.mock.patch.object(E.os, 'scandir', vanish):
            sig, complete = E.signature(q['target']); self.assertFalse(complete)
            self.assertEqual(E.observation(q), 'unknown')                                  # as the post-read: never 'none'
            q2 = dict(q); q2['baseline'], q2['baseline_complete'] = sig, complete
        self.assertEqual(E.observation(q2), 'unknown'); self.assertFalse(E.honoured(q2))    # as the baseline, on an unchanged target: never 'changed'
    def test_a_stat_that_fails_or_a_file_that_vanishes_during_the_walk_is_incomplete(self):
        e, q, deps = self.warm('obs15'); open(os.path.join(q['target'], 'f.txt'), 'w').close(); real = os.scandir
        class Entry:
            def __init__(self, entry): self.e = entry; self.name = entry.name; self.path = entry.path
            def is_dir(self, follow_symlinks=True): return self.e.is_dir(follow_symlinks=follow_symlinks)
            def stat(self, follow_symlinks=True): raise FileNotFoundError(2, 'gone')
        class Wrap:
            def __init__(self, it): self.it = it
            def __enter__(self): self.it.__enter__(); return self
            def __exit__(self, *a): return self.it.__exit__(*a)
            def __iter__(self): return (Entry(x) for x in self.it)
        with unittest.mock.patch.object(E.os, 'scandir', lambda path: Wrap(real(path))):
            sig, complete = E.signature(q['target'])
        self.assertFalse(complete)
    def test_only_an_absent_root_at_first_open_is_a_complete_empty_sample(self):
        gone = os.path.join(tempfile.mkdtemp(prefix='sigroot-', dir=BASE), 'nope'); self.assertEqual(E.signature(gone), ({}, True))
        e, q, deps = self.warm('obs16'); q['target'] = gone                                  # root absent after planning: complete, empty -> none
        self.assertEqual(E.observation(q), 'none')
    def test_a_missing_target_is_a_complete_empty_sample(self):
        self.assertEqual(E.signature(os.path.join(tempfile.mkdtemp(prefix='sigmissing-', dir=BASE), 'nope')), ({}, True))
    def test_enumeration_stops_at_the_bound_instead_of_scanning_everything(self):
        e, q, deps = self.warm('obs12'); big = os.path.join(e.root, 'big2'); os.makedirs(os.path.join(big, 'debug'))
        for i in range(E._SIG_MAX * 2): os.makedirs(os.path.join(big, 'debug', 'd%d' % i))
        seen = []; real = os.scandir
        class Counting:
            def __init__(self, it): self.it = it
            def __enter__(self): self.cm = self.it.__enter__(); return self
            def __exit__(self, *a): return self.it.__exit__(*a)
            def __iter__(self): return self
            def __next__(self): entry = next(self.cm); seen.append(entry.name); return entry
        with unittest.mock.patch.object(E.os, 'scandir', lambda path: Counting(real(path))):
            sig, complete = E.signature(big)
        self.assertFalse(complete); self.assertLessEqual(len(sig), E._SIG_MAX); self.assertLessEqual(len(seen), E._SIG_MAX + 2)   # stopped; did not read all 1024 children
    def test_a_truncated_sample_on_either_side_is_unknown(self):
        e, q, deps = self.warm('obs13'); os.makedirs(os.path.join(q['target'], 'release'))
        q['baseline_complete'] = False; self.assertEqual(E.observation(q), 'unknown')
    def test_output_record_holds_only_the_observation(self):
        e, q, deps = self.warm('obs7'); log = os.path.join(e.root, 'o.jsonl'); E.record_output(q, 'unknown', {E.DECISIONS_ENV: log})
        row = json.loads(open(log).read()); self.assertEqual((row['kind'], row['observation'], row['label_id']), ('output', 'unknown', E.opaque_id('job1'))); self.assertNotIn('job1', open(log).read()); self.assertNotIn(e.root, open(log).read())

class Watch(unittest.TestCase):
    def mk(self, e):
        calls = []; ps = lambda: '10 1\n11 10\n12 11\n14 12\n13 1\n'
        w = E.MountWatch(e.mount, UUID, 10, e.da, kill=lambda pid, sig: calls.append((pid, sig)), ps=ps, log=lambda m: calls.append(m)); return w, calls
    def test_descendants_only(self):
        self.assertEqual(sorted(E.descendants(10, lambda: '10 1\n11 10\n12 11\n13 1\nx y\n')), [11, 12])
        self.assertEqual(sorted(E.descendants(10, lambda: '10 1\n11 10\n12 11\n13 1\n', min_depth=2)), [12])
    def test_pause_on_loss_and_resume_on_return_touches_only_own_tree(self):
        e = Env('watch'); w, calls = self.mk(e); w.step(); self.assertEqual([c for c in calls if isinstance(c, tuple)], [])
        e.da.state['present'] = False; w.step(); w.step()
        stops = [c for c in calls if isinstance(c, tuple)]; self.assertEqual(sorted(stops), [(12, signal.SIGSTOP), (14, signal.SIGSTOP)]); self.assertTrue(w.paused)
        e.da.state['present'] = True; w.step()
        conts = [c for c in calls if isinstance(c, tuple)][2:]; self.assertEqual(sorted(conts), [(12, signal.SIGCONT), (14, signal.SIGCONT)]); self.assertFalse(w.paused); self.assertEqual(w.events, ['paused', 'resumed'])
    def test_never_signals_the_runner_or_acts_before_the_job_started(self):
        e = Env('watcharm'); w, calls = self.mk(e); started = []; w.armed = lambda: bool(started); e.da.state['present'] = False
        w.step(); self.assertFalse(w.paused); self.assertEqual([c for c in calls if isinstance(c, tuple)], [])
        started.append(1); w.step(); self.assertNotIn(11, [c[0] for c in calls if isinstance(c, tuple)])
    def test_process_started_after_the_pause_is_stopped_too(self):
        e = Env('watchrescan'); trees = ['10 1\n11 10\n12 11\n', '10 1\n11 10\n12 11\n15 12\n']; calls = []
        w = E.MountWatch(e.mount, UUID, 10, e.da, kill=lambda pid, sig: calls.append((pid, sig)), ps=lambda: trees[0], log=lambda m: None)
        e.da.state['present'] = False; w.step(); trees[0] = trees[1]; w.step(); w.step()
        self.assertEqual(sorted(c for c in calls if c[1] == signal.SIGSTOP), [(12, signal.SIGSTOP), (15, signal.SIGSTOP)]); e.da.state['present'] = True; w.step()
        self.assertIn((15, signal.SIGCONT), calls)
    def test_wrong_uuid_counts_as_loss(self):
        e = Env('watchuuid'); w, calls = self.mk(e); e.da.external_uuid_of = lambda m: '11111111-1111-1111-1111-111111111111'; w.step(); self.assertTrue(w.paused)
    def test_stop_resumes_anything_left_paused(self):
        e = Env('watchstop'); w, calls = self.mk(e); e.da.state['present'] = False; w.step(); w.stop()
        self.assertFalse(w.paused); self.assertIn((12, signal.SIGCONT), [c for c in calls if isinstance(c, tuple)])
    def test_kill_error_is_tolerated(self):
        e = Env('watcherr'); w, calls = self.mk(e); w.kill = lambda pid, sig: (_ for _ in ()).throw(ProcessLookupError()); e.da.state['present'] = False; w.step(); self.assertTrue(w.paused)

class Pins(unittest.TestCase):
    def test_residuals_match_the_admission_table(self):
        self.assertEqual(E.OFFERED_RESIDUAL_GIB, dict(REAL.EXTERNAL_RESIDUAL_GIB))

class Termination(unittest.TestCase):
    """The wrapper's stop request must cross the nested writer call; a writer that exits on its own is only a failed writer. Pure mocks: no signal is
    sent, nothing is installed and nothing is deleted."""
    @staticmethod
    def marked(code=143):
        stop = SystemExit(code); stop.cae_termination = True; return stop
    def hdd(self, exc):
        def main(argv, da=None, out=None): raise exc
        return types.SimpleNamespace(main=main)
    def test_a_marked_stop_passes_through_the_writer_call(self):
        for argv in (['reap'], ['release'], ['refresh'], ['reserve']):
            with self.assertRaises(SystemExit) as caught: E._call(self.hdd(self.marked()), argv)
            self.assertEqual(caught.exception.code, 143)
    def test_a_writer_that_exits_on_its_own_is_a_writer_error_not_a_stop(self):
        for exc in (SystemExit(2), SystemExit(0), SystemExit(143), ValueError('x'), OSError('x')):
            self.assertEqual(E._call(self.hdd(exc), ['reap']), (2, {'verdict': 'REFUSE', 'reason': 'writer-error'}), repr(exc))
    def test_begin_does_not_continue_after_a_stop_in_the_reap_call(self):
        e = Env('term-begin'); stop = self.marked()
        with self.assertRaises(SystemExit): E.begin(['cargo', 'build', '-p', 'x'], 'build-crate', e.enrol, e.orig, 'job1', os.getpid(), 10 * G, e.da, env={}, hdd_route=self.hdd(stop), wait_s=0, poll_s=0.01)
        self.assertEqual([n for n in os.listdir(e.res) if n.endswith('.res')], [])      # nothing reserved after the stop
    def test_release_and_refresh_do_not_absorb_a_stop(self):
        p = {'enrolment': 'x', 'label': 'job1', 'target': 'y', 'owner_pid': os.getpid(), 'proof': os.path.join(BASE, 'no-such-proof'), 'da': None}
        for call in (lambda: E.release_plan(p, self.hdd(self.marked())), lambda: E.refresh_plan(p, self.hdd(self.marked()))):
            with self.assertRaises(SystemExit): call()

if __name__ == '__main__':
    unittest.main()
