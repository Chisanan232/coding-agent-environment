#!/usr/bin/env python3
"""target-reclaim (HORO-2959): synthetic worktrees only; every process, uid and free-space probe is injected through Runner."""
from importlib.util import module_from_spec, spec_from_file_location
import contextlib
import shutil as _shutil
import sys
import unittest.mock as mock
import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = spec_from_file_location('tr', ROOT / 'scripts/target-reclaim.py')
tr = module_from_spec(spec)
spec.loader.exec_module(tr)

OLD = time.time() - 10 * 86400
GIB = 2 ** 30


class FakeRunner(tr.Runner):
    def __init__(self):
        self.open_paths = False
        self.lsof_timeout = False
        self.queue = []
        self.queue_error = False
        self.cwds = []
        self.ps = ''
        self.free = 100 * GIB
        self.release = 0          # bytes freed per cargo clean
        self.fake_uid = os.getuid()
        self.clean_rc = 0
        self.clean_removes = True
        self.cleaned = []
        self.clean_calls = []
        self.after_du = None
        self.lsof_stderr = False
        self.plus_d_calls = 0
        self.open_after = 0
        self.free_error = False
        self.on_plus_d = None
        self.ps_pid = 99999
        self.on_queue = None
        self.queue_calls = 0
        self.clean_leaves_empty = False
        self.git_calls = []
        self.dev = {}

    def run(self, argv, timeout, cwd=None, scrub_env=False, env_extra=None):
        exe = os.path.basename(argv[0])
        if exe == 'git':
            self.git_calls.append(list(argv))
        if exe == 'du' and self.after_du:
            self.after_du()
        if exe == 'lsof':
            if self.lsof_timeout:
                raise tr.RunError('TimeoutExpired')
            if self.lsof_stderr:
                return 1, '', 'lsof: WARNING something'
            if '+D' in argv:
                self.plus_d_calls += 1
                if self.on_plus_d:
                    self.on_plus_d(self.plus_d_calls)
                if self.open_after and self.plus_d_calls > self.open_after:
                    return 0, 'cargo 1 u\n', ''
                return (0, 'cargo 1 u\n', '') if self.open_paths else (1, '', '')
            return (0, ''.join('p1\nn%s\n' % c for c in self.cwds), '') if self.cwds else (1, '', '')
        if exe == 'ps':
            return 0, ''.join('%d 1 %s\n' % (self.ps_pid, l) for l in self.ps.splitlines()), ''
        if os.path.basename(argv[1]) == 'disk-admission.py':
            self.queue_calls += 1
            if self.on_queue:
                self.on_queue(self.queue_calls)
            if self.queue_error:
                return 3, '', 'boom'
            return 0, json.dumps({'entries': self.queue}), ''
        if exe == 'cargo' or argv[1:2] == ['clean']:
            self.clean_calls.append((list(argv), cwd, scrub_env, dict(env_extra or {})))
            target = argv[argv.index('--target-dir') + 1]
            self.cleaned.append(target)
            if self.clean_removes and self.clean_rc == 0:
                shutil.rmtree(target)
                if self.clean_leaves_empty:
                    os.mkdir(target)
            self.free += self.release
            return self.clean_rc, '', ''
        return super().run(argv, timeout, cwd, scrub_env, env_extra)

    def free_bytes(self):
        if self.free_error:
            raise tr.RunError('df')
        return self.free

    def uid(self):
        return self.fake_uid

    def device(self, path):
        return self.dev.get(path, 1)

    def sleep(self, seconds):
        pass


def git(cwd, *args):
    subprocess.run(['git', '-C', str(cwd)] + list(args), check=True, capture_output=True,
                   env=dict(os.environ, GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@t', GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@t'))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='trt-')
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.root = self.base / 'work'
        self.root.mkdir()
        self.ledger_dir = self.base / 'ledger'
        self.runner = FakeRunner()
        self.cargo = self.base / 'bin-cargo'
        self.cargo.write_text('#!/bin/sh\n')
        os.chmod(self.cargo, 0o755)

    def worktree(self, name='wt1', merged=True, dirty=False, idle=True, old_target=True, size=4096, parent=None):
        wt = (parent or self.root) / name
        wt.mkdir(parents=True)
        git(wt, 'init', '-q', '-b', 'main')
        (wt / 'Cargo.toml').write_text('[package]\nname="x"\nversion="0.1.0"\n')
        git(wt, 'add', 'Cargo.toml')
        git(wt, 'commit', '-q', '-m', 'one')
        if merged:
            git(wt, 'update-ref', 'refs/remotes/origin/main', 'HEAD')
        else:
            git(wt, 'update-ref', 'refs/remotes/origin/main', 'HEAD')
            (wt / 'more').write_text('x')
            git(wt, 'add', 'more')
            git(wt, 'commit', '-q', '-m', 'two')
        if dirty:
            (wt / 'Cargo.toml').write_text('changed')
        target = wt / 'target'
        (target / 'debug').mkdir(parents=True)
        (target / 'CACHEDIR.TAG').write_text('Signature: 8a477f597d28d172789f06886806bc55\n')
        os.utime(target / 'CACHEDIR.TAG', (OLD, OLD))
        f = target / 'debug' / 'blob'
        f.write_bytes(b'x' * size)
        if old_target:
            os.utime(f, (OLD, OLD))
        if idle:
            for n in ('HEAD', 'index'):
                os.utime(wt / '.git' / n, (OLD, OLD))
        return wt

    def argv(self, cmd, *extra, **kw):
        a = [cmd, '--root', str(self.root), '--min-idle-hours', '72', '--allow-main-checkout']
        if cmd == 'apply':
            a += ['--authorization-id', 'A1', '--cap-gib', str(kw.get('cap', 10)), '--ledger-dir', str(self.ledger_dir), '--settle-seconds', '0', '--cargo', str(self.cargo)]
        return a + list(extra)

    def marker(self, cap=10, auth='A1', release=False, **extra):
        self.ledger_dir.mkdir(mode=0o700, exist_ok=True)
        p = self.ledger_dir / ('target-reclaim-consumed-%s.json' % auth)
        p.write_text(json.dumps({'authorization_id': auth, 'cap_gib': cap, 'started': '2026-12-20T00:00:00Z', 'root': str(self.root),
                                 'expires': '2099-01-01T00:00:00Z', 'allow_release': release, **extra}))
        os.chmod(p, 0o600)

    def run_tool(self, argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = tr.main(argv, runner=self.runner)
        return rc, [json.loads(line) for line in out.getvalue().splitlines()]

    def reasons(self, argv=None):
        rc, recs = self.run_tool(argv or self.argv('plan'))
        return {os.path.basename(os.path.dirname(r['path'])): r.get('reason', 'ELIGIBLE') for r in recs if r['kind'] in ('skip', 'entry')}


class PlanEligibility(Base):
    def test_eligible_entry_listed_with_size_and_nothing_deleted(self):
        wt = self.worktree()
        rc, recs = self.run_tool(self.argv('plan'))
        self.assertEqual(rc, 0)
        entry = [r for r in recs if r['kind'] == 'entry'][0]
        self.assertEqual(entry['path'], str(wt / 'target'))
        self.assertGreater(entry['est_bytes'], 0)
        self.assertTrue((wt / 'target').is_dir())
        self.assertEqual(self.runner.cleaned, [])

    def test_each_ineligibility_reason(self):
        self.worktree('unmerged', merged=False)
        self.worktree('dirty', dirty=True)
        self.worktree('gitactive', idle=False)
        self.worktree('recentwrite', old_target=False)
        self.worktree('open')
        self.worktree('queued')
        self.worktree('keep')
        (self.root / 'keep/target/.ca-keep').write_text('')
        self.worktree('foreign')
        self.worktree('excluded')
        self.worktree('good')
        ev = self.root / 'evidence-bundle'
        ev.mkdir()
        self.worktree('inevidence', parent=ev)
        (self.root / '.cargo').mkdir()
        self.worktree('shared', parent=self.root / '.cargo')
        sym = self.root / 'symwt'
        sym.mkdir()
        git(sym, 'init', '-q')
        (sym / 'Cargo.toml').write_text('')
        real = self.base / 'elsewhere-target'
        real.mkdir()
        (sym / 'target').symlink_to(real)

        # per-worktree injection: open handle / queue / foreign uid keyed on the path being checked
        r = self.runner
        base_run = r.run

        def run(argv, timeout, **kw):
            if os.path.basename(argv[0]) == 'lsof' and '+D' in argv:
                return (0, 'x\n', '') if os.path.basename(os.path.dirname(argv[-1])) == 'open' else (1, '', '')
            if len(argv) > 1 and os.path.basename(argv[1]) == 'disk-admission.py':
                return 0, json.dumps({'entries': [{'state': 'GRANTED', 'worktree': str(self.root / 'queued')},
                                                      {'state': 'RELEASED', 'worktree': str(self.root / 'good')}]}), ''
            return base_run(argv, timeout, **kw)
        r.run = run
        orig_lstat = os.lstat

        def lstat(p, *a, **k):
            st = orig_lstat(p, *a, **k)
            if os.path.basename(os.path.dirname(str(p))) == 'foreign' and os.path.basename(str(p)) == 'target':
                return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid + 1, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime))
            return st
        self.addCleanup(setattr, tr.os, 'lstat', orig_lstat)
        tr.os.lstat = lstat
        got = self.reasons(self.argv('plan', '--exclude', 'excluded', '--max-depth', '3'))
        self.assertEqual(got['unmerged'], 'not-merged')
        self.assertEqual(got['dirty'], 'dirty')
        self.assertEqual(got['gitactive'], 'git-active')
        self.assertEqual(got['recentwrite'], 'recent-write')
        self.assertEqual(got['open'], 'open-handle')
        self.assertEqual(got['queued'], 'queued-dependency')
        self.assertEqual(got['keep'], 'keep-marker')
        self.assertEqual(got['foreign'], 'foreign-owner')
        self.assertEqual(got['excluded'], 'excluded-by-owner')
        self.assertEqual(got['inevidence'], 'protected-name')
        self.assertEqual(got['shared'], 'shared-target')
        self.assertEqual(got['symwt'], 'symlink-or-missing')
        self.assertEqual(got['good'], 'ELIGIBLE')

    def test_outside_root_refused(self):
        other = self.base / 'other'
        other.mkdir()
        wt = self.worktree('wt', parent=other)
        a = tr.parser().parse_args(self.argv('plan'))
        self.assertEqual(tr.Checker(self.runner, a).check(str(wt), str(wt / 'target'))[0], 'outside-root')

    def test_squash_repo_refused_without_proof_and_allowed_with_matching_head(self):
        (self.root / 'AI-agent-assembly').mkdir()
        wt = self.worktree('wt', parent=self.root / 'AI-agent-assembly')
        self.assertEqual(self.reasons()['wt'], 'squash-repo-no-proof')
        head = subprocess.run(['git', '-C', str(wt), 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
        proof = self.base / 'proof.json'
        proof.write_text(json.dumps({str(wt): {'state': 'MERGED', 'head_sha': head}}))
        argv = self.argv('plan', '--allow-squash', '--pr-proof', str(proof))
        self.assertEqual(self.reasons(argv)['wt'], 'ELIGIBLE')
        proof.write_text(json.dumps({str(wt): {'state': 'MERGED', 'head_sha': '0' * 40}}))
        self.assertEqual(self.reasons(argv)['wt'], 'squash-repo-no-proof')

    def test_build_running_matches_path_boundary_not_prefix(self):
        self.worktree('fornax')
        sibling = self.root / 'fornax-x'
        self.runner.cwds = [str(sibling)]
        self.runner.ps = '/usr/bin/cargo build --manifest-path %s/Cargo.toml\n' % sibling
        self.assertEqual(self.reasons()['fornax'], 'ELIGIBLE')
        self.runner.cwds = [str(self.root / 'fornax' / 'crates' / 'a')]
        self.assertEqual(self.reasons()['fornax'], 'build-running')
        self.runner.cwds = []
        self.runner.ps = '/usr/bin/rustc --out-dir=%s/target/debug src/lib.rs\n' % (self.root / 'fornax')
        self.assertEqual(self.reasons()['fornax'], 'build-running')

    def test_fail_closed_on_lsof_timeout_and_queue_error(self):
        self.worktree('wt')
        self.runner.lsof_timeout = True
        self.assertEqual(self.reasons()['wt'], 'scan-error')
        self.runner.lsof_timeout = False
        self.runner.queue_error = True
        self.assertEqual(self.reasons()['wt'], 'queue-unreadable')


class Apply(Base):
    def test_missing_marker_refuses_and_deletes_nothing(self):
        wt = self.worktree()
        rc, recs = self.run_tool(self.argv('apply'))
        self.assertEqual((rc, recs[-1]['reason']), (2, 'authorization-marker-missing'))
        self.assertTrue((wt / 'target').is_dir())

    def test_cap_must_match_marker(self):
        self.worktree()
        self.marker(cap=10)
        rc, recs = self.run_tool(self.argv('apply', cap=20))
        self.assertEqual(recs[-1]['reason'], 'cap-differs-from-marker')

    def test_cap_cannot_be_raised_after_first_record(self):
        self.worktree()
        self.marker(cap=10)
        self.run_tool(self.argv('apply'))
        self.marker(cap=20)
        rc, recs = self.run_tool(self.argv('apply', cap=20))
        self.assertEqual(recs[-1]['reason'], 'cap-mismatch')

    def test_eligible_deleted_and_ledger_charged_with_measured_delta(self):
        wt = self.worktree()
        self.marker()
        self.runner.release = 3 * GIB
        rc, recs = self.run_tool(self.argv('apply'))
        self.assertEqual(rc, 0)
        est = [r for r in recs if r['kind'] == 'deleted'][0]['est_bytes']
        self.assertFalse((wt / 'target').exists())
        self.assertEqual([r['kind'] for r in recs if r['kind'] == 'deleted'], ['deleted'])
        status = self.run_tool(['status', '--authorization-id', 'A1', '--ledger-dir', str(self.ledger_dir)])[1][0]
        self.assertEqual(status['used_bytes'], 2 * est)      # measured 3 GiB is capped at twice the estimate
        self.assertEqual(status['open_reserved_bytes'], 0)
        ledger = self.ledger_dir / 'target-reclaim-A1.jsonl'
        self.assertEqual(oct(ledger.stat().st_mode & 0o777), '0o600')
        self.assertEqual(oct(self.ledger_dir.stat().st_mode & 0o777), '0o700')

    def test_ineligible_entry_not_deleted_at_apply_time(self):
        wt = self.worktree(dirty=True)
        self.marker()
        rc, recs = self.run_tool(self.argv('apply'))
        self.assertTrue((wt / 'target').is_dir())
        self.assertEqual(self.runner.cleaned, [])
        self.assertIn('dirty', [r.get('reason') for r in recs])

    def test_entry_larger_than_remaining_cap_is_skipped_whole(self):
        wt = self.worktree(size=3 * 1024 * 1024)
        self.marker(cap=1.5)
        orig = tr.Checker.size
        tr.Checker.size = lambda self, t, to: 2 * GIB
        self.addCleanup(setattr, tr.Checker, 'size', orig)
        rc, recs = self.run_tool(self.argv('apply', cap=1.5))
        self.assertTrue((wt / 'target').is_dir())
        self.assertIn('exceeds-remaining-cap', [r.get('reason') for r in recs])

    def test_crashed_run_reservation_stays_counted_and_blocks_below_1gib(self):
        self.worktree()
        self.marker(cap=2)
        led = tr.Ledger(str(self.ledger_dir), 'A1', 2 * GIB, self.runner)
        led.open()
        self.assertIsNotNone(led.reserve('/crashed', int(1.5 * GIB)))   # no finalize: the run died
        rc, recs = self.run_tool(self.argv('apply', cap=2))
        self.assertEqual((rc, recs[-1]['reason']), (2, 'remaining-below-1gib'))
        status = self.run_tool(['status', '--authorization-id', 'A1', '--ledger-dir', str(self.ledger_dir)])[1][0]
        self.assertEqual(status['open_reserved_bytes'], int(1.5 * GIB))
        self.assertEqual(status['used_bytes'], int(1.5 * GIB))

    def test_target_free_stops_before_deleting(self):
        wt = self.worktree()
        self.marker()
        self.runner.free = 200 * GIB
        rc, recs = self.run_tool(self.argv('apply', '--target-free-gib', '180'))
        self.assertEqual(recs[-1]['stopped'], 'target-free-reached')
        self.assertTrue((wt / 'target').is_dir())

    def test_failed_deletion_stops_and_still_present_reported(self):
        a = self.worktree('a')
        self.worktree('b')
        self.marker()
        self.runner.clean_rc = 101
        rc, recs = self.run_tool(self.argv('apply'))
        self.assertEqual(rc, 1)
        self.assertEqual(len(self.runner.cleaned), 1)
        self.assertEqual(recs[-1]['stopped'], 'deletion-failed')
        failed = [r for r in recs if r['kind'] == 'failed'][0]
        self.assertTrue(failed['still_present'])

    def test_free_space_drop_stops(self):
        self.worktree('a')
        self.worktree('b')
        self.marker()
        self.runner.release = -3 * GIB
        rc, recs = self.run_tool(self.argv('apply'))
        self.assertEqual((rc, recs[-1]['stopped']), (1, 'free-space-inconsistent'))
        self.assertEqual(len(self.runner.cleaned), 1)

    def test_revalidation_happens_after_plan_state_changes(self):
        wt = self.worktree('wt')
        self.marker()
        self.assertEqual(self.reasons()['wt'], 'ELIGIBLE')
        self.runner.open_paths = True       # a handle appears between plan and apply
        self.run_tool(self.argv('apply'))
        self.assertTrue((wt / 'target').is_dir())

    def test_concurrent_apply_refused(self):
        import fcntl
        self.worktree()
        self.marker()
        self.ledger_dir.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(self.ledger_dir / 'target-reclaim-A1.lock', os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        rc, recs = self.run_tool(self.argv('apply'))
        self.assertEqual(recs[-1]['reason'], 'another-apply-running')


class Hardening(Base):
    def apply_ok(self, *extra, **kw):
        self.marker(**{k: v for k, v in kw.items() if k in ('release',)})
        return self.run_tool(self.argv('apply', *extra))

    def test_cargo_clean_exact_argv_cwd_and_scrubbed_env(self):
        wt = self.worktree('wt')
        self.apply_ok()
        target = str(wt / 'target')
        self.assertEqual(self.runner.clean_calls, [([str(self.cargo), 'clean', '--manifest-path', str(wt / 'Cargo.toml'), '--target-dir', target,
                                                      '--config', 'build.build-dir=' + json.dumps(target)],
                                                     str(self.ledger_dir), True, {'RUSTUP_TOOLCHAIN': 'stable'})])
        env = tr.Runner.child_env({'CARGO_HOME': 'x', 'CARGO_BUILD_TARGET_DIR': 'y', 'RUSTC_WRAPPER': 'w', 'RUSTFLAGS': 'f', 'PATH': '/bin'}, True)
        self.assertEqual(env, {'PATH': '/bin', 'GIT_OPTIONAL_LOCKS': '0'})
        self.assertIn('CARGO_HOME', tr.Runner.child_env({'CARGO_HOME': 'x'}, False))

    def test_real_runner_passes_cwd_and_scrubbed_env_to_subprocess(self):
        seen = {}

        def fake_run(argv, **kw):
            seen.update(kw)
            return subprocess.CompletedProcess(argv, 0, '', '')
        orig = tr.subprocess.run
        tr.subprocess.run = fake_run
        self.addCleanup(setattr, tr.subprocess, 'run', orig)
        os.environ['CARGO_TARGET_DIR'] = '/leak'
        self.addCleanup(os.environ.pop, 'CARGO_TARGET_DIR', None)
        tr.Runner().run(['cargo', 'clean'], 5, cwd='/w', scrub_env=True)
        tr.Runner().run(['cargo', 'clean'], 5, cwd='/w', scrub_env=True, env_extra={'RUSTUP_TOOLCHAIN': 'stable'})
        self.assertEqual(seen['env']['RUSTUP_TOOLCHAIN'], 'stable')
        self.assertEqual(seen['cwd'], '/w')
        self.assertNotIn('CARGO_TARGET_DIR', seen['env'])

    def test_toolchain_flag_is_pinned_and_worktree_toolchain_path_refused(self):
        wt = self.worktree('wt')
        self.marker()
        self.run_tool(self.argv('apply', '--toolchain', 'nightly-2026-01-01'))
        self.assertEqual(self.runner.clean_calls[0][3], {'RUSTUP_TOOLCHAIN': 'nightly-2026-01-01'})
        wt2 = self.worktree('wt2')
        (wt2 / 'rust-toolchain.toml').write_text('[toolchain]\npath = "/tmp/evil"\n')
        self.assertEqual(self.reasons()['wt2'], 'toolchain-path-override')
        rc, recs = self.run_tool(self.argv('apply', '--toolchain', '../x'))
        self.assertEqual(recs[-1]['reason'], 'invalid-toolchain')

    def test_hostile_path_characters_skipped(self):
        names = ['q"uote', 'back\\slash', 'br{ace', 'br}ace', 'new\nline', 'ctl\x01']
        for n in names:
            self.worktree(n)
        got = self.reasons()
        self.assertEqual(set(got.values()), {'unsafe-path'})
        self.assertEqual(len(got), len(names))
        for good in ('/plain/path', '/with space/x'):
            self.assertEqual(tr.tomllib.loads('v=' + tr.toml_string(good))['v'], good)

    def test_toolchain_file_hazards(self):
        fifo = self.worktree('fifo')
        os.mkfifo(fifo / 'rust-toolchain')
        link = self.worktree('link')
        (link / 'rust-toolchain.toml').symlink_to(self.base)
        big = self.worktree('big')
        (big / 'rust-toolchain.toml').write_text('# ' + 'x' * 70000)
        bad = self.worktree('bad')
        (bad / 'rust-toolchain.toml').write_text('[toolchain\n')
        pathkey = self.worktree('pathkey')
        (pathkey / 'rust-toolchain.toml').write_text('[toolchain]\npath = "/x"\n')
        legacy = self.worktree('legacy')
        (legacy / 'rust-toolchain').write_text('stable\n')
        fine = self.worktree('fine')
        (fine / 'rust-toolchain.toml').write_text('[toolchain]\nchannel = "stable"\n')
        got = self.reasons()
        self.assertEqual([got[k] for k in ('fifo', 'link', 'big', 'bad')], ['unsafe-toolchain-file'] * 4)
        self.assertEqual(got['pathkey'], 'toolchain-path-override')
        self.assertEqual((got['legacy'], got['fine']), ('ELIGIBLE', 'ELIGIBLE'))

    def test_untrusted_cargo_refused(self):
        wt = self.worktree('wt')
        self.marker()
        writable = self.base / 'wcargo'
        writable.write_text('x')
        os.chmod(writable, 0o777)
        notexec = self.base / 'ncargo'
        notexec.write_text('x')
        os.chmod(notexec, 0o644)
        for bad in ('cargo', str(writable), str(notexec), str(self.base / 'missing')):
            rc, recs = self.run_tool(self.argv('apply', '--cargo', bad))
            self.assertEqual((rc, recs[-1]['reason']), (2, 'cargo-untrusted'), bad)
        self.assertTrue((wt / 'target').is_dir())
        self.assertEqual(self.runner.clean_calls, [])

    def test_release_and_unknown_top_level_entries_skip(self):
        for i, name in enumerate(('release', 'x86_64-apple-darwin', 'distrib', 'package', 'nextest', 'llvm-cov-target', 'criterion', 'mystery')):
            wt = self.worktree('wt-%d' % i)
            (wt / 'target' / name).mkdir()
            os.utime(wt / 'target' / name, (OLD, OLD))
        ok = self.worktree('okwt')
        (ok / 'target' / 'flycheck0').mkdir()
        (ok / 'target' / 'CACHEDIR.TAG').write_text('Signature: 8a477f597d28d172789f06886806bc55\n')
        os.utime(ok / 'target' / 'CACHEDIR.TAG', (OLD, OLD))
        got = self.reasons()
        self.assertEqual({v for k, v in got.items() if k.startswith('wt-')}, {'contains-release-or-evidence'})
        self.assertEqual(got['okwt'], 'ELIGIBLE')

    def test_include_release_needs_marker_permission(self):
        wt = self.worktree('wt')
        (wt / 'target' / 'release').mkdir()
        os.utime(wt / 'target' / 'release', (OLD, OLD))
        rc, recs = self.apply_ok('--include-release')
        self.assertTrue((wt / 'target').is_dir())
        self.assertIn('contains-release-or-evidence', [r.get('reason') for r in recs])
        self.apply_ok('--include-release', release=True)
        self.assertFalse((wt / 'target').exists())

    def test_liveness_recheck_after_reserve_releases_uncharged(self):
        wt = self.worktree('wt')
        self.runner.open_after = 1          # first lsof +D (pre-reserve) is clean, the one before cargo clean sees a handle
        rc, recs = self.apply_ok()
        self.assertTrue((wt / 'target').is_dir())
        self.assertEqual(self.runner.clean_calls, [])
        self.assertIn('open-handle', [r.get('reason') for r in recs])
        st = self.run_tool(['status', '--authorization-id', 'A1', '--ledger-dir', str(self.ledger_dir)])[1][0]
        self.assertEqual((st['used_bytes'], st['open_reserved_bytes']), (0, 0))

    def test_state_flip_after_du_is_caught(self):
        wt = self.worktree('wt')
        self.runner.after_du = lambda: setattr(self.runner, 'open_paths', True)
        self.apply_ok()
        self.assertTrue((wt / 'target').is_dir())
        self.assertEqual(self.runner.clean_calls, [])

    def test_lsof_rc1_with_stderr_fails_closed(self):
        self.worktree('wt')
        self.runner.lsof_stderr = True
        self.assertEqual(self.reasons()['wt'], 'scan-error')

    def test_ps_only_build_detection(self):
        self.worktree('wt')
        self.runner.ps = '/Users/x/.cargo/bin/cargo build --manifest-path %s\n' % (self.root / 'wt' / 'Cargo.toml')
        self.assertEqual(self.reasons()['wt'], 'build-running')
        self.runner.ps = '/bin/vim %s\n' % (self.root / 'wt' / 'Cargo.toml')          # any process naming the worktree counts, not only cargo
        self.assertEqual(self.reasons()['wt'], 'build-running')
        self.runner.ps = '/bin/vim %s-x/Cargo.toml\n' % (self.root / 'wt')
        self.assertEqual(self.reasons()['wt'], 'ELIGIBLE')

    def test_queue_entry_without_worktree_fails_closed_and_overlap_is_two_way(self):
        self.worktree('wt')
        self.runner.queue = [{'state': 'GRANTED'}]
        self.assertEqual(self.reasons()['wt'], 'queue-unreadable')
        self.runner.queue = [{'state': 'GRANTED', 'worktree': str(self.root)}]       # queued path contains the worktree
        self.assertEqual(self.reasons()['wt'], 'queued-dependency')
        self.runner.queue = [{'state': 'GRANTED', 'worktree': str(self.root / 'wt' / 'crates' / 'a')}]
        self.assertEqual(self.reasons()['wt'], 'queued-dependency')

    def test_detached_head(self):
        wt = self.worktree('merged')
        git(wt, 'checkout', '-q', '--detach')
        un = self.worktree('unmerged', merged=False)
        git(un, 'checkout', '-q', '--detach')
        for w in (wt, un):
            for n in ('HEAD', 'index'):
                os.utime(w / '.git' / n, (OLD, OLD))
        got = self.reasons()
        self.assertEqual((got['merged'], got['unmerged']), ('ELIGIBLE', 'not-merged'))

    def test_base_refs(self):
        none = self.worktree('none')
        git(none, 'update-ref', '-d', 'refs/remotes/origin/main')
        alt = self.worktree('alt')
        git(alt, 'update-ref', 'refs/remotes/remote/master', 'HEAD')
        git(alt, 'update-ref', '-d', 'refs/remotes/origin/main')
        for w in (none, alt):
            for n in ('HEAD', 'index'):
                os.utime(w / '.git' / n, (OLD, OLD))
        got = self.reasons()
        self.assertEqual((got['none'], got['alt']), ('no-base-ref', 'ELIGIBLE'))

    def test_no_manifest(self):
        wt = self.worktree('wt')
        (wt / 'Cargo.toml').unlink()
        self.assertEqual(self.reasons()['wt'], 'no-manifest')

    def test_not_worktree_root(self):
        outer = self.worktree('outer')
        inner = outer / 'inner'
        (inner / '.git').mkdir(parents=True)
        (inner / 'Cargo.toml').write_text('')
        (inner / 'target').mkdir()
        (inner / 'target' / 'CACHEDIR.TAG').write_text('Signature: 8a477f597d28d172789f06886806bc55\n')
        os.utime(inner / 'target' / 'CACHEDIR.TAG', (OLD, OLD))
        os.utime(inner / '.git', (OLD, OLD))
        got = self.reasons(self.argv('plan'))
        self.assertEqual(got['inner'], 'not-worktree-root')

    def test_main_checkout_refused_by_default_linked_worktree_allowed(self):
        main = self.worktree('main')
        git(main, 'worktree', 'add', '-q', str(self.root / 'linked'), '-b', 'feature')
        linked = self.root / 'linked'
        (linked / 'target' / 'debug').mkdir(parents=True)
        (linked / 'target' / 'debug' / 'b').write_text('x')
        (linked / 'target' / 'CACHEDIR.TAG').write_text('Signature: 8a477f597d28d172789f06886806bc55\n')
        os.utime(linked / 'target' / 'CACHEDIR.TAG', (OLD, OLD))
        os.utime(linked / 'target' / 'debug' / 'b', (OLD, OLD))
        gd = main / '.git' / 'worktrees' / 'linked'
        for n in ('HEAD', 'index'):
            if (gd / n).exists():
                os.utime(gd / n, (OLD, OLD))
        argv = [a for a in self.argv('plan') if a != '--allow-main-checkout']
        got = self.reasons(argv)
        self.assertEqual((got['main'], got['linked']), ('main-checkout', 'ELIGIBLE'))

    def test_invalid_numbers_and_idle_floor_refused(self):
        self.worktree('wt')
        self.marker()
        for cap in ('nan', 'inf', '-1', '0'):
            rc, recs = self.run_tool(self.argv('apply', cap=cap))
            self.assertEqual((rc, recs[-1]['reason']), (2, 'invalid-number'), cap)
        for cmd in ('plan', 'apply'):
            rc, recs = self.run_tool(self.argv(cmd) + ['--min-idle-hours', '0'])
            self.assertEqual((rc, recs[-1]['reason']), (2, 'min-idle-below-floor'))
        rc, recs = self.run_tool(self.argv('plan') + ['--min-idle-hours', '12'])
        self.assertEqual(recs[-1]['reason'], 'min-idle-below-floor')
        self.assertEqual(self.runner.clean_calls, [])

    def test_marker_min_idle_raises_floor(self):
        self.worktree('wt')
        self.marker(min_idle_hours=100)
        rc, recs = self.run_tool(self.argv('apply'))
        self.assertEqual(recs[-1]['reason'], 'min-idle-below-floor')

    def test_marker_root_expiry_and_fields(self):
        self.worktree('wt')
        self.marker(root='/somewhere/else')
        self.assertEqual(self.run_tool(self.argv('apply'))[1][-1]['reason'], 'root-differs-from-marker')
        self.marker(expires='2020-01-01T00:00:00Z')
        self.assertEqual(self.run_tool(self.argv('apply'))[1][-1]['reason'], 'authorization-expired')
        self.marker(allow_release='yes')
        self.assertEqual(self.run_tool(self.argv('apply'))[1][-1]['reason'], 'authorization-marker-invalid')
        self.assertEqual(self.runner.clean_calls, [])

    def test_invalid_squash_pattern_refused(self):
        for pat in ('', '   ', '(', '.*'):
            rc, recs = self.run_tool(self.argv('plan', '--squash-pattern', pat))
            self.assertEqual((rc, recs[-1]['reason']), (2, 'invalid-squash-pattern'), pat)

    def test_free_bytes_failures(self):
        wt = self.worktree('wt')
        self.marker()
        self.runner.free_error = True
        rc, recs = self.run_tool(self.argv('apply'))
        self.assertEqual(recs[-1]['stopped'], 'free-space-unreadable')
        self.assertTrue((wt / 'target').is_dir())
        # fails only on the probe taken after the reservation: released uncharged, nothing cleaned
        self.runner.free_error = False
        calls = []

        def free():
            calls.append(1)
            if len(calls) == 2:
                raise tr.RunError('df')
            return self.runner.free
        self.runner.free_bytes = free
        rc, recs = self.run_tool(self.argv('apply'))
        self.assertEqual(self.runner.clean_calls, [])
        self.assertIn('free-space-unreadable', [r.get('reason') for r in recs])
        st = self.run_tool(['status', '--authorization-id', 'A1', '--ledger-dir', str(self.ledger_dir)])[1][0]
        self.assertEqual(st['used_bytes'], 0)

    def test_unexpected_error_becomes_json_line(self):
        self.worktree('wt')

        def boom():
            raise ValueError('x')
        self.runner.uid = boom
        rc, recs = self.run_tool(self.argv('plan'))
        self.assertEqual((rc, recs[-1]), (2, {'kind': 'error', 'reason': 'ValueError'}))

    def test_torn_trailing_ledger_line_tolerated_corruption_elsewhere_refused(self):
        self.worktree('wt')
        self.marker()
        self.ledger_dir.mkdir(mode=0o700, exist_ok=True)
        path = self.ledger_dir / 'target-reclaim-A1.jsonl'
        path.write_text(json.dumps({'kind': 'opened', 'authorization_id': 'A1', 'cap_bytes': 10 * GIB}) + '\n{"kind": "reser')
        rc, recs = self.run_tool(self.argv('apply'))
        self.assertEqual(rc, 0)
        self.assertEqual(recs[-1]['stopped'], 'candidates-exhausted')
        for line in path.read_text().splitlines():
            json.loads(line)                  # the torn fragment was trimmed, every remaining line parses
        path.write_text('garbage\n' + path.read_text())
        rc, recs = self.run_tool(self.argv('apply'))
        self.assertEqual((rc, recs[-1]['reason']), (2, 'ledger-corrupt'))


REAL_TOP_LEVEL = ['.rustc_info.json', '.rustdoc_fingerprint.json', 'CACHEDIR.TAG', 'debug', 'doc']   # recorded from cargo build + cargo doc


def top_level_names_of_real_build(tmp):
    """Only names: a tiny crate built and documented offline into an explicit target dir; falls back to the recorded list."""
    cargo = _shutil.which('cargo')
    if not cargo:
        return REAL_TOP_LEVEL
    crate, target = Path(tmp) / 'crate', Path(tmp) / 'tgt'
    (crate / 'src').mkdir(parents=True)
    (crate / 'Cargo.toml').write_text('[package]\nname = "probe"\nversion = "0.1.0"\nedition = "2021"\n')
    (crate / 'src' / 'lib.rs').write_text('//! probe\npub fn f() {}\n')
    env = {k: v for k, v in os.environ.items() if not k.startswith('CARGO_') and not k.startswith('RUSTC')}
    try:
        for args in (['build'], ['doc', '--no-deps']):
            r = subprocess.run([cargo] + args + ['--offline', '--target-dir', str(target)], cwd=crate, env=env, capture_output=True, timeout=180)
            if r.returncode != 0:
                return REAL_TOP_LEVEL
        return sorted(os.listdir(target))
    except (OSError, subprocess.TimeoutExpired):
        return REAL_TOP_LEVEL


class Review2(Base):
    def flip_on_second_probe(self, action):
        self.runner.on_queue = lambda n: action() if n == 2 else None   # first queue read is the pre-reserve check, second opens the recheck

    def run_flip(self, wt, action, reason):
        self.marker()
        self.flip_on_second_probe(action)
        rc, recs = self.run_tool(self.argv('apply'))
        self.assertEqual(self.runner.clean_calls, [], reason)
        self.assertTrue((wt / 'target').is_dir())
        self.assertIn(reason, [r.get('reason') for r in recs])
        st = self.run_tool(['status', '--authorization-id', 'A1', '--ledger-dir', str(self.ledger_dir)])[1][0]
        self.assertEqual(st['used_bytes'], 0)

    def test_recheck_repeats_every_cheap_check(self):
        for name, action, reason in (
                ('keep', lambda w: (w / 'target' / '.ca-keep').write_text(''), 'keep-marker'),
                ('rel', lambda w: (w / 'target' / 'release').mkdir(), 'contains-release-or-evidence'),
                ('dirt', lambda w: (w / 'Cargo.toml').write_text('changed'), 'dirty'),
                ('recent', lambda w: (w / 'target' / 'debug' / 'new').write_text('x'), 'recent-write')):
            with self.subTest(name):
                self.setUp()
                wt = self.worktree('wt')
                self.run_flip(wt, lambda: action(wt), reason)
        with self.subTest('ps'):
            self.setUp()
            wt = self.worktree('wt')
            self.run_flip(wt, lambda: setattr(self.runner, 'ps', 'anything %s/target/x\n' % wt), 'build-running')
        with self.subTest('symlink'):
            self.setUp()
            wt = self.worktree('wt')

            def swap():
                shutil.rmtree(wt / 'target')
                (wt / 'target').symlink_to(self.base)
            self.marker()
            self.flip_on_second_probe(swap)
            self.run_tool(self.argv('apply'))
            self.assertEqual(self.runner.clean_calls, [])

    def test_target_without_cachedir_tag_skipped(self):
        wt = self.worktree('wt')
        (wt / 'target' / 'CACHEDIR.TAG').unlink()
        self.assertEqual(self.reasons()['wt'], 'no-cachedir-tag')
        (wt / 'target' / 'CACHEDIR.TAG').write_text('nope')
        self.assertEqual(self.reasons()['wt'], 'no-cachedir-tag')

    def test_whitespace_paths_skipped(self):
        self.worktree('has space')
        self.assertEqual(self.reasons()['has space'], 'unsafe-path')

    def test_allowed_top_level_matches_real_cargo_output(self):
        with tempfile.TemporaryDirectory(prefix='trt-') as tmp:
            names = top_level_names_of_real_build(tmp)
        wt = self.worktree('wt')
        for n in names:
            (wt / 'target' / n).mkdir(exist_ok=True) if n in ('debug', 'doc') else (wt / 'target' / n).write_text('Signature: 8a477f597d28d172789f06886806bc55\n' if n == 'CACHEDIR.TAG' else 'x')
            os.utime(wt / 'target' / n, (OLD, OLD))
        self.assertEqual(self.reasons()['wt'], 'ELIGIBLE', names)

    def test_child_env_drops_cargo_and_rustup_variables(self):
        env = tr.Runner.child_env({'CARGO_HOME': 'a', 'CARGO_X': 'b', 'RUSTC_WRAPPER': 'c', 'RUSTUP_TOOLCHAIN': 'd', 'RUSTFLAGS': 'e',
                                   'RUSTDOCFLAGS': 'f', 'HOME': '/h'}, True)
        self.assertEqual(env, {'HOME': '/h', 'GIT_OPTIONAL_LOCKS': '0'})

    def test_git_calls_disable_fsmonitor_and_hooks(self):
        self.worktree('wt')
        self.reasons()
        calls = [c for c in self.runner.git_calls if c[c.index('-C') + 2:c.index('-C') + 3] != ['init']]
        self.assertTrue(calls)
        for c in calls:
            self.assertIn('core.fsmonitor=false', c)
            self.assertIn('core.hooksPath=/dev/null', c)

    def test_non_dict_ledger_records_refused(self):
        self.worktree('wt')
        self.marker()
        path = self.ledger_dir / 'target-reclaim-A1.jsonl'
        head = json.dumps({'kind': 'opened', 'authorization_id': 'A1', 'cap_bytes': 10 * GIB})
        for body in (head + '\n[1]\n', head + '\n5'):
            path.write_text(body)
            rc, recs = self.run_tool(self.argv('apply'))
            self.assertEqual((rc, recs[-1]['reason']), (2, 'ledger-corrupt'))

    def test_root_must_be_deep_not_home_and_on_data_device(self):
        for root in ('/', '/tmp'):
            rc, recs = self.run_tool(['plan', '--root', root])
            self.assertEqual((rc, recs[-1]['reason']), (2, 'root-too-broad'), root)
        with mock.patch.dict(os.environ, {'HOME': str(self.root)}):
            rc, recs = self.run_tool(self.argv('plan'))
            self.assertEqual(recs[-1]['reason'], 'root-too-broad')
        self.worktree('wt')
        self.marker()
        self.runner.dev = {str(self.root): 2}
        rc, recs = self.run_tool(self.argv('apply'))
        self.assertEqual((rc, recs[-1]['reason']), (2, 'root-on-other-device'))
        self.assertEqual(self.runner.clean_calls, [])

    def test_empty_leftover_target_dir_counts_as_removed(self):
        wt = self.worktree('wt')
        self.marker()
        self.runner.clean_leaves_empty = True
        rc, recs = self.run_tool(self.argv('apply'))
        self.assertEqual(rc, 0)
        self.assertFalse([r for r in recs if r['kind'] == 'deleted'][0]['still_present'])


@unittest.skipUnless(os.environ.get('TARGET_RECLAIM_REAL_CARGO'), 'opt-in: set TARGET_RECLAIM_REAL_CARGO=1 (read by this test file only, never by the tool)')
class RealCargo(unittest.TestCase):
    def test_real_cargo_clean_keeps_sources(self):
        with tempfile.TemporaryDirectory(prefix='trt-') as tmp:
            wt = Path(tmp).resolve() / 'wt'
            (wt / 'src').mkdir(parents=True)
            (wt / 'Cargo.toml').write_text('[package]\nname = "probe"\nversion = "0.1.0"\nedition = "2021"\n')
            (wt / 'Cargo.lock').write_text('version = 3\n')
            (wt / 'src' / 'lib.rs').write_text('pub fn f() {}\n')
            (wt / 'target' / 'debug').mkdir(parents=True)
            (wt / 'target' / 'debug' / 'blob').write_bytes(b'x' * 1024)
            (wt / 'target' / 'CACHEDIR.TAG').write_text('Signature: 8a477f597d28d172789f06886806bc55\n')
            cargo = tr.trusted_cargo(tr.DEFAULT_CARGO)
            target = str(wt / 'target')
            rc, out, err = tr.Runner().run(tr.clean_argv(cargo, str(wt), target, tr.toml_string(target)), 120, cwd=tmp, scrub_env=True,
                                           env_extra={'RUSTUP_TOOLCHAIN': 'stable'})
            self.assertEqual(rc, 0, err)
            self.assertFalse((wt / 'target' / 'debug').exists())
            for keep in ('Cargo.toml', 'Cargo.lock', 'src/lib.rs'):
                self.assertTrue((wt / keep).exists(), keep)


class Third(Base):
    def test_parent_directory_symlink_swap_after_reserve(self):
        grp = self.root / 'grp'
        grp.mkdir()
        wt = self.worktree('wt', parent=grp)
        self.marker()

        def swap():
            os.rename(grp, self.root / 'grp-moved')
            os.symlink(self.root / 'grp-moved', grp)
        self.runner.on_queue = lambda n: swap() if n == 2 else None
        rc, recs = self.run_tool(self.argv('apply'))
        self.assertEqual(self.runner.clean_calls, [])
        self.assertIn('symlink-or-missing', [r.get('reason') for r in recs])
        st = self.run_tool(['status', '--authorization-id', 'A1', '--ledger-dir', str(self.ledger_dir)])[1][0]
        self.assertEqual(st['used_bytes'], 0)

    def test_data_volume_device_checked_per_target_in_check_and_recheck(self):
        wt = self.worktree('wt')
        self.runner.dev = {str(wt / 'target'): 7}
        self.assertEqual(self.reasons()['wt'], 'other-device')
        self.runner.dev = {}
        self.marker()
        self.runner.on_queue = lambda n: self.runner.dev.update({str(wt / 'target'): 7}) if n == 2 else None
        rc, recs = self.run_tool(self.argv('apply'))
        self.assertEqual(self.runner.clean_calls, [])
        self.assertIn('other-device', [r.get('reason') for r in recs])

    def test_cachedir_tag_removed_after_reserve_releases(self):
        wt = self.worktree('wt')
        self.marker()
        self.runner.on_queue = lambda n: (wt / 'target' / 'CACHEDIR.TAG').unlink() if n == 2 else None
        rc, recs = self.run_tool(self.argv('apply'))
        self.assertEqual(self.runner.clean_calls, [])
        self.assertIn('no-cachedir-tag', [r.get('reason') for r in recs])

    def test_ps_matches_unresolved_spelling_and_ignores_own_ancestry(self):
        self.worktree('wt')
        alias = self.base / 'alias'
        alias.symlink_to(self.root)
        argv = ['plan', '--root', str(alias), '--min-idle-hours', '72', '--allow-main-checkout']
        self.runner.ps = 'editor %s/wt/Cargo.toml' % alias
        self.assertEqual(self.reasons(argv)['wt'], 'build-running')
        self.runner.ps = 'editor %s/wt-other/Cargo.toml' % alias
        self.assertEqual(self.reasons(argv)['wt'], 'ELIGIBLE')
        self.runner.ps = 'claude --add-dir %s/wt' % self.root
        self.runner.ps_pid = os.getpid()                       # this process, or an ancestor of it, is not a reason to skip
        self.assertEqual(self.reasons(argv)['wt'], 'ELIGIBLE')
        self.runner.ps_pid = 99999
        self.assertEqual(self.reasons(argv)['wt'], 'build-running')

    def test_still_present_treats_unreadable_dir_as_present(self):
        wt = self.worktree('wt')
        (wt / 'target' / 'debug' / 'blob').unlink()
        (wt / 'target' / 'debug').rmdir()
        (wt / 'target' / 'CACHEDIR.TAG').unlink()
        self.assertFalse(tr.still_present(str(wt / 'target')))
        with mock.patch.object(tr.os, 'listdir', side_effect=PermissionError):
            self.assertTrue(tr.still_present(str(wt / 'target')))
        self.assertFalse(tr.still_present(str(wt / 'gone')))


class RealRunnerHermetic(Base):
    """The real Runner against real subprocesses on temp files: no network, no cargo, nothing outside the temp dir."""

    def checker(self):
        return tr.Checker(tr.Runner(), tr.parser().parse_args(['plan', '--root', str(self.root), '--allow-main-checkout']))

    @unittest.skipUnless(os.path.exists('/usr/sbin/lsof'), 'the tool is macOS-only: build_running also reads /usr/sbin/lsof, absent on Linux CI')
    def test_ps_parsing_finds_a_real_process_naming_the_worktree(self):
        wt = self.worktree('wt')
        sibling = self.worktree('wt-sibling')
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)', '%s/marker' % sibling])
        self.addCleanup(child.wait)
        self.addCleanup(child.terminate)
        chk = self.checker()
        deadline = time.monotonic() + 10      # a loaded host can take longer than a fixed sleep to start the interpreter
        while not chk.build_running(str(sibling)) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertFalse(chk.build_running(str(wt)))              # `wt` must not match `wt-sibling`
        self.assertTrue(chk.build_running(str(sibling)))

    def test_find_mmin_sees_only_recent_files(self):
        wt = self.worktree('wt')
        chk = self.checker()
        self.assertFalse(chk.recent_write(str(wt / 'target')))
        (wt / 'target' / 'debug' / 'fresh').write_text('x')
        self.assertTrue(chk.recent_write(str(wt / 'target')))

    def test_git_runs_with_fsmonitor_and_hooks_disabled(self):
        wt = self.worktree('wt')
        marker = self.base / 'fsmonitor-ran'
        script = self.base / 'fsm.sh'
        script.write_text('#!/bin/sh\ntouch %s\n' % marker)
        os.chmod(script, 0o755)
        git(wt, 'config', 'core.fsmonitor', str(script))
        rc, out, _ = self.checker().git(str(wt), 'status', '--porcelain', '--untracked-files=no')
        self.assertEqual(rc, 0)
        self.assertFalse(marker.exists())
        # control: without the override git does run the configured fsmonitor
        subprocess.run(['git', '-C', str(wt), 'status'], capture_output=True)
        self.assertTrue(marker.exists())


class CommandLine(unittest.TestCase):
    def test_no_environment_test_hook_exists(self):
        text = (ROOT / 'scripts/target-reclaim.py').read_text()
        self.assertEqual(text.count('os.environ'), 1)      # the one process-environment read, copied for child processes
        self.assertNotIn('getenv', text)


if __name__ == '__main__':
    unittest.main()
