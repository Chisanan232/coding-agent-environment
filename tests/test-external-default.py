"""Default external routing (SPE-217): eligibility, reservation lifecycle through the supported writer, proof refresh, mount-loss pause and
resume, rollback switches. Fresh directories under tempfile; nothing is removed by this test (each run's directory is kept for inspection)."""
import importlib.util, io, json, os, signal, sys, tempfile, types, unittest
H = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); sys.path.insert(0, H + '/scripts')
import external_default as E
import hdd_route as R
def load(name, path):
    sp = importlib.util.spec_from_file_location(name, path); m = importlib.util.module_from_spec(sp); sys.modules[name] = m; sp.loader.exec_module(m); return m
REAL = load('da_real', H + '/scripts/disk-admission.py'); G = 2**30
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
    def plan(self, command=('cargo', 'build', '-p', 'x'), cls='build-crate', label='job1', pid=None, env=None, host=('darwin', 'arm64'), orig=None, declared=False):
        return E.plan(list(command), cls, self.enrol, self.orig if orig is None else orig, label, pid or os.getpid(), 10 * G, self.da, env=env if env is not None else {}, host=host, hdd_route=R, declared=declared)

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

AASM_SCRIPT = ('#!/bin/bash\nC=/Users/bryant/.cargo/bin/cargo\ncd /work/proj\nfind aa-security -name \'*.rs\' -exec touch {} +\n'
               '$C nextest run -p aa-security --no-fail-fast 2>&1 | tail -25\necho "EXIT=${PIPESTATUS[0]}"\n$C clippy -p aa-security -- -D warnings 2>&1 | tail -10\n')

class DeclaredScripts(unittest.TestCase):
    """SPE-610: a job whose owner declared --cargo-target-dir may be a plain shell FILE with pipes, variables and find/touch (the AASM proof
    scripts). Nothing is widened without the declaration, and a script that could set its own target or run another script stays internal."""
    def script(self, text, sub=None):
        d = tempfile.mkdtemp(dir=BASE); d = os.path.join(d, sub) if sub else d; os.makedirs(d, exist_ok=True)
        f = os.path.join(d, 's.sh'); open(f, 'w').write(text); return f
    def test_declared_script_with_pipes_and_variables_is_ours_undeclared_is_not(self):
        f = self.script(AASM_SCRIPT)
        self.assertFalse(E.target_is_ours(['bash', f])[0])                         # undeclared: unchanged, internal
        self.assertTrue(E.declared_script_is_ours(['bash', f])[0])
    def test_declared_script_that_sets_or_hides_its_own_target_is_refused(self):
        for text in ('export CARGO_TARGET_DIR=/x\ncargo build\n', 'cargo build --target-dir /x\n', 'cargo build --config build.target-dir=\\"/x\\"\n',
                     'cargo build --target-\\\ndir /x\n', 'CARGO_HOME=/x cargo build\n', 'RUSTFLAGS=-Cx cargo build\n', 'cargo b --config=foo\n',
                     'source ./env.sh\ncargo build\n', '. ./env.sh\ncargo build\n', 'bash other.sh\n', 'sh other.sh\n', './other.sh\n', 'exec ./other\n',
                     'eval "$X"\n', 'cargo build --target-"dir" /x\n', 'cargo "--target"-dir /x\n'):
            self.assertFalse(E.declared_script_is_ours(['bash', self.script(text)])[0], text)
    def test_declared_script_naming_a_protected_place_is_refused(self):
        self.assertFalse(E.declared_script_is_ours(['bash', self.script('cargo build --manifest-path private-target-x/Cargo.toml\n')])[0])
        self.assertFalse(E.declared_script_is_ours(['bash', self.script('cargo build\n', sub='evidence-dir')])[0])
        self.assertFalse(E.declared_script_is_ours(['bash', self.script('cat ~/.ssh/x; cargo build\n')])[0])
    def test_review_bypass_shapes_are_all_refused_and_indented_legit_shapes_accepted(self):
        for text in ('if true; then\n  bash o.sh\nfi\n', '\tbash o.sh\n', '  . ./x.sh\n', 'echo "${#}"; bash other.sh\n', "echo '#'; bash other.sh\n",
                     'then bash o.sh\n', 'do sh o.sh\n', '{ bash o.sh; }\n', 'time env -i cargo build\n', 'command env -i cargo build\n', 'nohup env cargo build\n',
                     'timeout 5 cargo build\n', 'sudo -E cargo build\n', 'nice cargo build\n', 'B=bash\n$B o.sh\n', '$SHELL o.sh\n', 'e=ev\n${e}al x\n',
                     'unset ${!CARGO*}\ncargo build\n', 'for v in a b; do unset $v; done\n', 'cargo myalias\n', 'cargo install foo\n', 'cargo -Zunstable-options build\n',
                     'cargo build --artifact-dir /x\n', 'cargo build --out-dir /x\n', 'gcc -o /x a.c\n', 'npm run build\n', 'go build ./...\n', 'rustc a.rs\n',
                     'x=`bash o.sh`\n', 'cargo build | tee out.txt\n', '\x0b#; touch /tmp/x\ncargo build\n', '\x0c# ; touch /tmp/x\ncargo build\n', '\xa0# ; touch /tmp/x\ncargo build\n', '\u2003#; touch /tmp/x\ncargo build\n', 'cargo build\r\ntouch /tmp/x\n', 'find / -exec touch {} +\n', 'find ../x -exec touch {} +\n', 'CC=/bin/sh\ncargo build\n', 'CDPATH=/etc\ncd x\ncargo build\n', 'SHELLOPTS=xtrace\ncargo build\n', 'TMPDIR=/x\ncargo build\n', '/tmp/evil/cargo build\n', 'C=/tmp/evil/cargo\n$C build\n', 'find . -name a -delete -exec touch {} +\n', 'find . -exec rm {} -exec touch {} +\n', 'find . -ok touch {} -exec touch {} +\n', 'find . -fprint /x -exec touch {} +\n', 'C=/x/.cargo/bin/cargo\nC=/bin/sh\n$C build\n', 'C=/x/.cargo/bin/cargo\ncargo build -p "$X"\n', 'C=/x/.cargo/bin/cargo\n$C build --features "${F}"\n', 'cargo build | grep "$P"\n', "cargo build 'x\n", 'cargo build > /x\n', 'cargo build && bash o.sh\n', 'cargo build; bash o.sh\n',
                     'C=/x/.cargo/bin/cargo\n$C build | sh\n', 'cargo build | bash\n', 'FOO=1 env -i cargo build\n', 'cargo test --workspace --target-dir /x\n'):
            self.assertFalse(E.declared_script_is_ours(['bash', self.script(text)])[0], text)
        for text in ('set -eu\ncd /w/proj\n  cargo nextest run -p a --no-fail-fast 2>&1 | tail -25\n  echo "EXIT=${PIPESTATUS[0]}"\n', 'C=/x/.cargo/bin/cargo\n$C clippy -p a -- -D warnings 2>&1 | tail -10\n',
                     'C=/x/.cargo/bin/cargo\n${C} test -p a --lib\n', "cargo nextest run -E 'test(a) | test(b)' 2>&1 | tail -3\n", "find a b -name '*.rs' -type f -exec touch {} +\n", 'C=/bin/sh\nC=/x/.cargo/bin/cargo\n$C build\n'):
            self.assertTrue(E.declared_script_is_ours(['bash', self.script(text)])[0], text)
    def test_absolute_cargo_path_is_fine_another_absolute_command_is_not(self):
        self.assertTrue(E.declared_script_is_ours(['bash', self.script('cd /w\n/Users/x/.cargo/bin/cargo nextest run -p a 2>&1 | tail -30\n')])[0])
        self.assertFalse(E.declared_script_is_ours(['bash', self.script('cd /w\n/opt/tools/build-all --release\n')])[0])
    def test_only_a_shell_file_qualifies(self):
        self.assertFalse(E.declared_script_is_ours(['python3', self.script(AASM_SCRIPT)])[0])
        self.assertFalse(E.declared_script_is_ours(['bash', '-c', 'cargo build | tail'])[0])
        self.assertFalse(E.declared_script_is_ours(['bash', '/nonexistent/s.sh'])[0])
        self.assertFalse(E.declared_script_is_ours(['env', 'RUSTFLAGS=-Cx', 'bash', self.script('cargo build\n')])[0])
        big = self.script('cargo build\n' + '# pad\n' * 60000); self.assertFalse(E.declared_script_is_ours(['bash', big])[0])
    def test_plan_routes_declared_script_external_and_keeps_undeclared_internal(self):
        e = Env('declscript'); f = self.script(AASM_SCRIPT)
        t, why = e.plan(command=('bash', f)); self.assertIsNone(t); self.assertIn('script', why)
        p, why = e.plan(command=('bash', f), declared=True); self.assertIsNone(why, why); self.assertTrue(p['target'].startswith(e.mount + '/'))
        self.assertEqual(p['residual_bytes'], 2 * G)
    def test_declared_script_with_unmounted_or_changed_volume_pauses_never_internal(self):
        e = Env('declpause'); f = self.script(AASM_SCRIPT)
        e.da.state['present'] = False
        t, why = e.plan(command=('bash', f), declared=True); self.assertIsNone(t); self.assertTrue(why.startswith(E.VOLUME_ABSENT))
        e.da.state['present'] = True; e.da.external_uuid_of = lambda m: '00000000-0000-0000-0000-000000000000'
        t, why = e.plan(command=('bash', f), declared=True); self.assertIsNone(t); self.assertTrue(why.startswith(E.VOLUME_ABSENT))
        p, why = E.begin(['bash', f], 'build-crate', e.enrol, e.orig, 'pj', os.getpid(), 10 * G, e.da, env={}, host=('darwin', 'arm64'), hdd_route=R,
                         wait_s=0, poll_s=0, notify=lambda m: None, sleep=lambda s: None, declared=True)
        self.assertIsNone(p); self.assertTrue(why.startswith('pending-timeout'))
        self.assertEqual([n for n in os.listdir(e.res) if n.endswith('.res')], [])
    def test_protected_declared_target_is_still_refused(self):
        e = Env('decldeny'); f = self.script(AASM_SCRIPT)
        path = os.path.join(e.root, 'private-target-x', 'target'); os.makedirs(os.path.dirname(path))
        t, why = e.plan(command=('bash', f), orig=path, declared=True); self.assertIsNone(t); self.assertIn('protected', why)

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
