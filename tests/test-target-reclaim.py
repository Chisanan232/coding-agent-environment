#!/usr/bin/env python3
"""target-reclaim (HORO-2959): synthetic worktrees only; every process, uid and free-space probe is injected through Runner."""
from importlib.util import module_from_spec, spec_from_file_location
import contextlib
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

    def run(self, argv, timeout):
        exe = os.path.basename(argv[0])
        if exe == 'lsof':
            if self.lsof_timeout:
                raise tr.RunError('TimeoutExpired')
            if '+D' in argv:
                return (0, 'cargo 1 u\n', '') if self.open_paths else (1, '', '')
            return (0, ''.join('p1\nn%s\n' % c for c in self.cwds), '') if self.cwds else (1, '', '')
        if exe == 'ps':
            return 0, self.ps, ''
        if os.path.basename(argv[1]) == 'disk-admission.py':
            if self.queue_error:
                return 3, '', 'boom'
            return 0, json.dumps({'entries': self.queue}), ''
        if exe == 'cargo':
            self.cleaned.append(argv[-1])
            if self.clean_removes and self.clean_rc == 0:
                shutil.rmtree(argv[-1])
            self.free += self.release
            return self.clean_rc, '', ''
        return super().run(argv, timeout)

    def free_bytes(self):
        return self.free

    def uid(self):
        return self.fake_uid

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
        f = target / 'debug' / 'blob'
        f.write_bytes(b'x' * size)
        if old_target:
            os.utime(f, (OLD, OLD))
        if idle:
            for n in ('HEAD', 'index'):
                os.utime(wt / '.git' / n, (OLD, OLD))
        return wt

    def argv(self, cmd, *extra, **kw):
        a = [cmd, '--root', str(self.root), '--min-idle-hours', '72']
        if cmd == 'apply':
            a += ['--authorization-id', 'A1', '--cap-gib', str(kw.get('cap', 10)), '--ledger-dir', str(self.ledger_dir), '--settle-seconds', '0']
        return a + list(extra)

    def marker(self, cap=10, auth='A1'):
        self.ledger_dir.mkdir(mode=0o700, exist_ok=True)
        p = self.ledger_dir / ('target-reclaim-consumed-%s.json' % auth)
        p.write_text(json.dumps({'authorization_id': auth, 'cap_gib': cap, 'started': '2026-12-20T00:00:00Z'}))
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

        def run(argv, timeout):
            if os.path.basename(argv[0]) == 'lsof' and '+D' in argv:
                return (0, 'x\n', '') if os.path.basename(os.path.dirname(argv[-1])) == 'open' else (1, '', '')
            if len(argv) > 1 and os.path.basename(argv[1]) == 'disk-admission.py':
                return 0, json.dumps({'entries': [{'state': 'GRANTED', 'worktree': str(self.root / 'queued')},
                                                      {'state': 'RELEASED', 'worktree': str(self.root / 'good')}]}), ''
            return base_run(argv, timeout)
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
        proof.write_text(json.dumps({'wt': {'state': 'MERGED', 'head_sha': head}}))
        argv = self.argv('plan', '--allow-squash', '--pr-proof', str(proof))
        self.assertEqual(self.reasons(argv)['wt'], 'ELIGIBLE')
        proof.write_text(json.dumps({'wt': {'state': 'MERGED', 'head_sha': '0' * 40}}))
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
        self.assertFalse((wt / 'target').exists())
        self.assertEqual([r['kind'] for r in recs if r['kind'] == 'deleted'], ['deleted'])
        status = self.run_tool(['status', '--authorization-id', 'A1', '--ledger-dir', str(self.ledger_dir)])[1][0]
        self.assertEqual(status['used_bytes'], 3 * GIB)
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


class CommandLine(unittest.TestCase):
    def test_no_environment_test_hook_exists(self):
        text = (ROOT / 'scripts/target-reclaim.py').read_text()
        self.assertEqual(text.count('os.environ'), 1)      # only the child-env copy that disables git's optional index lock
        self.assertNotIn('getenv', text)


if __name__ == '__main__':
    unittest.main()
