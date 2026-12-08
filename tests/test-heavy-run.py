#!/usr/bin/env python3
"""heavy-run (ADR 0017): declared class, queue entry point, FIFO-safe start, release after exit, conservative unknown accounting.

The admission runner is a fake script in a temp directory that records every call and, like the real one, execs the job only on a
claim; no real admission state is touched. The accounting tests use the real budget arithmetic.
"""
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader, spec_from_file_location
import contextlib
import io
import json
import os
import signal
import stat
import sys
import tempfile
import textwrap
import time
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GIB = 2 ** 30
loader = SourceFileLoader('heavy_run', str(ROOT / 'scripts/heavy-run'))
hr = module_from_spec(spec_from_loader('heavy_run', loader))
loader.exec_module(hr)


def load(name, file):
    spec = spec_from_file_location(name, ROOT / file)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


shadow = load('shadow_budget_tests', 'tests/test-shadow-budget.py')
da = shadow.da

FAKE_RUNNER = '''\
#!/usr/bin/env python3
import json, os, subprocess, sys
d = os.environ['FAKE_DIR']
argv = sys.argv[1:]
mode = open(os.path.join(d, 'mode')).read().strip()
def log(**kw):
    with open(os.path.join(d, 'runner.jsonl'), 'a') as f:
        f.write(json.dumps(kw) + '\\n')
def counter(name):
    path = os.path.join(d, name)
    n = int(open(path).read()) if os.path.exists(path) else 0
    open(path, 'w').write(str(n + 1))
    return n
cmd = argv[0]
log(argv=argv)
if mode in ('revoked', 'lapsed', 'expired', 'revokedforever', 'adopt'):
    # SPE-176: 'revoked' grants q000900, revokes its claim (the entry turns EXPIRED), accepts --requeue-of and grants the replacement;
    # 'expired' is an ordinary expiry the runner refuses to re-queue; 'revokedforever' accepts every re-queue and expires each one.
    cur_path, revoked = os.path.join(d, 'current'), os.path.join(d, 'revoked')
    cur = open(cur_path).read() if os.path.exists(cur_path) else 'q000900'
    if cmd == 'run':
        if '--queue-id' in argv and argv[argv.index('--queue-id') + 1] != 'q000900' and mode in ('revoked', 'lapsed'):
            job = argv[argv.index('--') + 1:]
            log(event='job-start', claim=True, id=argv[argv.index('--queue-id') + 1])
            os.execvp(job[0], job)
        if '--queue-id' in argv:
            open(revoked, 'w').write('1')    # backfill-revoked at claim: refused, the entry is EXPIRED from now on
        sys.exit(77)
    if cmd == 'queue' and argv[1] == 'enqueue':
        if '--requeue-of' in argv:
            old = argv[argv.index('--requeue-of') + 1]
            if mode == 'adopt':                  # a runner reply that is not old's replacement: another live entry of the job
                print(json.dumps({'ok': True, 'id': 'q000777', 'existing': True}))
                sys.exit(0)
            if mode == 'expired' or old != cur:
                print(json.dumps({'ok': False, 'reason': 'not-requeueable: did not lose a backfilled grant'}))
                sys.exit(77)
            cur = 'q%06d' % (int(cur[1:]) + 1)
            open(cur_path, 'w').write(cur)
            print(json.dumps({'ok': True, 'id': cur, 'requeue_of': old,
                              'evidence': 'backfill-lapsed' if mode == 'lapsed' else 'backfill-revoked'}))
        else:
            print(json.dumps({'ok': True, 'id': cur}))
    elif cmd == 'queue' and argv[1] == 'status':
        if mode in ('revoked', 'lapsed'):
            state = 'GRANTED' if cur != 'q000900' or not os.path.exists(revoked) else 'EXPIRED'
        else:
            state = 'EXPIRED'
        print(json.dumps({'entries': [{'id': cur, 'state': state}]}))
    sys.exit(0)
if cmd == 'run':
    job = argv[argv.index('--') + 1:]
    queued = '--queue-id' in argv
    if mode == 'claimrefused' and queued and counter('claims') == 0:
        sys.exit(77)                       # the first claim is refused (gate), the grant is kept
    if mode == 'free' or (mode in ('queue', 'claimrefused', 'preleased', 'flaky', 'scoped') and queued):
        log(event='job-start', claim=queued)
        os.execvp(job[0], job)             # like the real runner: the job replaces the runner, so its exit status is the wrapper's input
    if mode in ('queue', 'claimrefused', 'cancelled', 'preleased'):
        sys.exit(77)                       # queue-ahead: entries already wait, a direct start is refused
    if mode == 'broken':
        sys.exit(2)
    sys.exit(77)
if cmd == 'queue' and argv[1] == 'release' and mode == 'preleased':
    print(json.dumps({'ok': False, 'reason': 'q000900 is RELEASED; only a claimed entry is released here'}))
    sys.exit(1)
if cmd == 'queue' and argv[1] == 'enqueue':
    print(json.dumps({'ok': True, 'id': 'q000900'}))
elif cmd == 'queue' and argv[1] == 'status':
    n = counter('polls')
    if mode == 'flaky':
        # every kind of poll that says nothing about the entry, then a healthy answer, then GRANTED
        bad = [lambda: sys.exit(1), lambda: print('garbage'), lambda: print('{"entries": [{"id"'),
               lambda: print(json.dumps({'entries': [], 'problems': ['queue-entry-unreadable: q000900.json: boom'], 'readable': True})),
               lambda: print(json.dumps({'entries': [], 'problems': ['queue-unreadable: x'], 'readable': False})),
               lambda: print(json.dumps({'ok': True}))]
        if n < len(bad):
            bad[n]()
            sys.exit(0)
        print(json.dumps({'entries': [{'id': 'q000900', 'state': 'GRANTED' if n >= len(bad) + 1 else 'QUEUED'}], 'readable': True}))
        sys.exit(0)
    if mode == 'statusdown':
        sys.exit(1)
    if mode == 'absent':
        print(json.dumps({'entries': [], 'problems': [], 'readable': True}))
        sys.exit(0)
    if mode == 'scoped':
        # a runner that supports `status --id` (QUEUE_STATUS_SCOPED): answers only for the entry asked about
        if '--id' not in argv:
            print(json.dumps({'entries': [{'id': 'q000111', 'state': 'QUEUED'}] * 3000}))
            sys.exit(0)
        print(json.dumps({'entries': [{'id': argv[argv.index('--id') + 1], 'state': 'GRANTED' if n >= 1 else 'QUEUED'}], 'readable': True,
                          'found': True, 'scoped': argv[argv.index('--id') + 1]}))
        sys.exit(0)
    state = 'GRANTED' if mode in ('queue', 'claimrefused', 'preleased') and n >= 2 else ('CANCELLED' if mode == 'cancelled' else 'QUEUED')
    print(json.dumps({'entries': [{'id': 'q000900', 'state': state}]}))
'''

COMMAND = '''\
#!/usr/bin/env python3
import os, sys
open(os.path.join(os.environ['FAKE_DIR'], 'command.ran'), 'a').write('x')
if os.environ.get('FAKE_COMMAND_KILL'):
    os.kill(os.getpid(), int(os.environ['FAKE_COMMAND_KILL']))
sys.exit(int(os.environ.get('FAKE_COMMAND_RC', '0')))
'''


class Wrapper(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)
        for name, body in (('runner', FAKE_RUNNER), ('command', COMMAND)):
            path = self.dir / name
            path.write_text(body)
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
        old = hr.RUNNER
        hr.RUNNER = str(self.dir / 'runner')
        self.addCleanup(setattr, hr, 'RUNNER', old)
        # No test registers this process for real: the wrapper registry is off unless a test points it at a temp directory.
        patcher = unittest.mock.patch.object(hr, 'RECOVERY_LIB', str(self.dir / 'absent-recovery.py'))
        patcher.start()
        self.addCleanup(patcher.stop)
        # The fake runner is not an admission module and no test may append to the live measurement log.
        self.env = {'PATH': os.environ['PATH'], 'FAKE_DIR': str(self.dir), hr.NO_FOOTPRINT_ENV: '1'}
        self.now = 0.0
        for sig in (hr.signal.SIGTERM, hr.signal.SIGHUP):
            self.addCleanup(hr.signal.signal, sig, hr.signal.getsignal(sig))   # main() installs handlers into this process

    def mode(self, value):
        (self.dir / 'mode').write_text(value)

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

    def invoke(self, extra=('--class', 'build-workspace'), max_wait=3600, rc=0):
        self.env['FAKE_COMMAND_RC'] = str(rc)
        argv = ['--label', 'pricing-fix-full4', '--bytes', str(40 * GIB), '--max-wait-s', str(max_wait), *extra, '--',
                str(self.dir / 'command')]
        args = hr.parse(argv)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = hr.admitted(args, self.env, sleep=self.sleep, clock=self.clock)
        return code, err.getvalue()

    def calls(self):
        path = self.dir / 'runner.jsonl'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def argvs(self, *prefix):
        return [c['argv'] for c in self.calls() if 'argv' in c and c['argv'][:len(prefix)] == list(prefix)]

    def ran(self):
        path = self.dir / 'command.ran'
        return len(path.read_text()) if path.exists() else 0

    def test_a_free_lane_runs_the_command_with_the_declared_class_and_releases_after_exit(self):
        self.mode('free')
        code, _ = self.invoke(rc=3)
        self.assertEqual(code, 3)                                  # the command's own exit code, not the wrapper's
        run = self.argvs('run')[0]
        self.assertEqual(run[run.index('--class') + 1], 'build-workspace')
        self.assertEqual(run[run.index('--bytes') + 1], str(40 * GIB))
        self.assertEqual(self.argvs('queue', 'enqueue'), [])
        self.assertEqual(self.argvs('release'), [['release', '--label', 'pricing-fix-full4']])
        self.assertEqual(self.ran(), 1)

    def test_a_job_that_cannot_start_directly_queues_with_the_same_class_and_argv_and_starts_only_after_the_grant(self):
        self.mode('queue')
        code, _ = self.invoke()
        self.assertEqual(code, 0)
        direct, claim = self.argvs('run')
        enqueue = self.argvs('queue', 'enqueue')[0]
        self.assertNotIn('--queue-id', direct)
        self.assertEqual(claim[claim.index('--queue-id') + 1], 'q000900')
        for argv in (enqueue, claim):                              # the fingerprint covers class, bytes and argv: they must match
            self.assertEqual(argv[argv.index('--class') + 1], 'build-workspace')
            self.assertEqual(argv[argv.index('--bytes') + 1], str(40 * GIB))
        self.assertEqual(enqueue[enqueue.index('--') + 1:], claim[claim.index('--') + 1:])
        waiter = enqueue[enqueue.index('--waiter-pid') + 1]       # SPE-176: the supervising wrapper, so a dead one frees its place
        self.assertTrue(waiter.isdigit() and int(waiter) > 0, waiter)
        self.assertNotIn('--waiter-pid', claim)
        self.assertGreaterEqual(len(self.argvs('queue', 'advance')), 3)   # it waited through QUEUED polls
        starts = [c for c in self.calls() if c.get('event') == 'job-start']
        self.assertEqual([s['claim'] for s in starts], [True])     # started once, and only as the claim: never as the direct attempt
        self.assertEqual(self.ran(), 1)

    def test_the_queue_entry_is_released_after_the_command_exits_with_its_own_session(self):
        self.mode('queue')
        self.invoke(rc=5)
        enqueue = self.argvs('queue', 'enqueue')[0]
        release = self.argvs('queue', 'release')[0]
        self.assertEqual(release[release.index('--id') + 1], 'q000900')
        self.assertEqual(release[release.index('--session-id') + 1], enqueue[enqueue.index('--session-id') + 1])
        self.assertEqual(self.argvs('queue', 'cancel'), [])
        order = [c['argv'][0] if c['argv'][0] != 'queue' else 'queue ' + c['argv'][1] for c in self.calls() if 'argv' in c]
        self.assertEqual(order[-1], 'queue release')               # released last, after the claimed command exited

    def test_a_command_that_exits_77_itself_is_not_mistaken_for_a_refusal(self):
        self.mode('free')
        code, _ = self.invoke(rc=77)
        self.assertEqual(code, 77)
        self.assertEqual(self.argvs('queue', 'enqueue'), [])
        self.assertEqual(self.ran(), 1)
        self.assertEqual(len(self.argvs('release')), 1)

    def test_waiting_past_the_bound_never_starts_the_command_and_cancels_the_entry(self):
        self.mode('refuse')
        code, err = self.invoke(max_wait=90)
        self.assertEqual(code, hr.TIMEOUT_EXIT)
        self.assertEqual(self.ran(), 0)
        self.assertIn('NOT started', err)
        self.assertEqual(len(self.argvs('queue', 'cancel')), 1)

    def test_a_runner_failure_other_than_a_refusal_fails_closed(self):
        self.mode('broken')
        code, err = self.invoke()
        self.assertEqual(code, 2)
        self.assertEqual(self.ran(), 0)
        self.assertEqual(self.argvs('queue', 'enqueue'), [])
        self.assertIn('fail closed', err)

    def test_a_job_without_a_class_declares_none_and_says_it_is_charged_as_unknown(self):
        self.mode('free')
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            code = hr.main(['--label', 'x1', '--bytes', str(GIB), '--', str(self.dir / 'command')], self.env)
        self.assertEqual(code, 0)
        self.assertNotIn('--class', self.argvs('run')[0])
        self.assertIn('unknown workload', out.getvalue())

    def test_a_declared_light_step_the_classifier_recognises_runs_at_once_and_never_contacts_the_queue(self):
        self.mode('queue')   # lanes full: a heavy step would wait
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            code = hr.main(['--label', 'light1', '--class', 'light', '--bytes', str(GIB), '--', 'git', '--version'], self.env)
        self.assertEqual(code, 0)
        self.assertEqual(self.calls(), [])

    def test_a_declared_light_step_the_classifier_cannot_vouch_for_still_goes_through_admission(self):
        self.mode('free')
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            code = hr.main(['--label', 'light2', '--class', 'light', '--bytes', str(GIB), '--', str(self.dir / 'command')], self.env)
        self.assertEqual(code, 0)
        self.assertEqual(len(self.argvs('run')), 1)
        self.assertIn('light', self.argvs('run')[0])

    def test_a_job_already_inside_a_lane_is_not_charged_again(self):
        self.mode('free')
        env = dict(self.env, **{hr.HOLDER_ENV: 'outer:%d' % os.getpid()})
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = hr.main(['--label', 'x2', '--class', 'build-workspace', '--bytes', str(40 * GIB), '--', str(self.dir / 'command')], env)
        self.assertEqual(code, 0)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.ran(), 1)

    def test_a_refused_claim_keeps_the_grant_and_retries_without_starting_the_job_outside_a_lane(self):
        self.mode('claimrefused')
        code, err = self.invoke()
        self.assertEqual(code, 0)
        self.assertEqual(len(self.argvs('run')), 3)                # direct (refused), claim (refused), claim (started)
        self.assertEqual([c['claim'] for c in self.calls() if c.get('event') == 'job-start'], [True])
        self.assertIn('retrying', err)
        self.assertEqual(self.argvs('queue', 'cancel'), [])

    def test_a_queue_entry_that_is_no_longer_waiting_refuses_and_starts_nothing(self):
        self.mode('cancelled')
        code, err = self.invoke()
        self.assertEqual(code, hr.REFUSED_EXIT)
        self.assertEqual(self.ran(), 0)
        self.assertIn('CANCELLED', err)

    def test_failed_or_unreadable_status_polls_are_retried_and_a_healthy_entry_is_never_cancelled(self):
        self.mode('flaky')
        code, err = self.invoke()
        self.assertEqual(code, 0)
        self.assertEqual(self.ran(), 1)
        self.assertEqual(self.argvs('queue', 'cancel'), [])
        self.assertIn('unavailable', err)
        self.assertNotIn('missing', err)

    def test_status_that_stays_unavailable_ends_the_wait_after_the_bound_without_starting_the_job(self):
        self.mode('statusdown')
        code, err = self.invoke()
        self.assertEqual(code, hr.REFUSED_EXIT)
        self.assertEqual(self.ran(), 0)
        self.assertEqual(len(self.argvs('queue', 'status')), hr.UNKNOWN_MAX + 1)
        self.assertIn('unavailable on', err)
        self.assertEqual(len(self.argvs('queue', 'cancel')), 1)        # nothing started: the entry is cancelled, as before

    def test_an_entry_absent_from_a_readable_listing_is_confirmed_before_it_is_called_missing(self):
        self.mode('absent')
        code, err = self.invoke()
        self.assertEqual(code, hr.REFUSED_EXIT)
        self.assertEqual(len(self.argvs('queue', 'status')), hr.ABSENT_CONFIRMS)
        self.assertIn('missing', err)
        self.assertEqual(self.ran(), 0)

    def test_a_runner_with_scoped_status_is_asked_for_the_one_entry_never_the_whole_listing(self):
        (self.dir / 'runner').write_text(FAKE_RUNNER + '\n# QUEUE_STATUS_SCOPED\n')
        self.mode('scoped')
        code, err = self.invoke()
        self.assertEqual(code, 0)
        statuses = self.argvs('queue', 'status')
        self.assertTrue(statuses and all(a[-2:] == ['--id', 'q000900'] for a in statuses))

    def test_the_checkouts_own_runner_offers_scoped_status(self):
        self.assertTrue(hr._scoped_supported({}))

    def test_a_revoked_backfill_grant_is_requeued_once_and_the_job_runs_when_the_replacement_is_granted(self):
        self.mode('revoked')
        code, err = self.invoke(max_wait=3600)
        self.assertEqual(code, 0)
        self.assertIn('backfill grant revoked; re-queued as q000901', err)
        first, requeue = self.argvs('queue', 'enqueue')
        self.assertNotIn('--requeue-of', first)
        self.assertEqual(requeue[requeue.index('--requeue-of') + 1], 'q000900')
        # The same job, session and waiter as the lost entry, so the runner can match it; --again because the old entry is EXPIRED.
        for flag in ('--session-id', '--waiter-pid', '--label', '--bytes', '--class', '--ticket', '--worktree'):
            self.assertEqual(requeue[requeue.index(flag) + 1], first[first.index(flag) + 1], flag)
        self.assertEqual(requeue[requeue.index('--') + 1:], first[first.index('--') + 1:])
        self.assertIn('--again', requeue)
        self.assertLessEqual(int(requeue[requeue.index('--wait-s') + 1]), 3600)   # the original deadline, not a fresh one
        self.assertEqual([(c['claim'], c['id']) for c in self.calls() if c.get('event') == 'job-start'], [(True, 'q000901')])
        self.assertEqual(self.ran(), 1)
        release = self.argvs('queue', 'release')
        self.assertEqual([r[r.index('--id') + 1] for r in release], ['q000901'])
        self.assertEqual(self.argvs('queue', 'cancel'), [])

    def test_an_ordinary_expiry_still_refuses_with_77_and_queues_nothing_new(self):
        self.mode('expired')
        code, err = self.invoke()
        self.assertEqual(code, hr.REFUSED_EXIT)
        self.assertEqual(self.ran(), 0)
        self.assertIn('heavy-run: queue entry q000900 is EXPIRED; refusing.', err)
        self.assertNotIn('re-queued', err)
        cancel = self.argvs('queue', 'cancel')
        self.assertEqual([c[c.index('--id') + 1] for c in cancel], ['q000900'])

    def test_the_requeue_capability_is_declared_only_to_a_runner_that_accepts_it(self):
        self.mode('revoked')
        self.invoke()
        self.assertFalse([a for a in self.argvs('queue', 'enqueue') if '--requeue-capable' in a])   # the fake has no such flag
        for name in ('runner.jsonl', 'current', 'revoked', 'polls', 'command.ran'):
            (self.dir / name).unlink(missing_ok=True)
        with open(self.dir / 'runner', 'a') as handle:
            handle.write("# accepts '--requeue-capable'\n")
        code, _ = self.invoke()
        self.assertEqual(code, 0)
        enqueues = self.argvs('queue', 'enqueue')
        self.assertEqual(len(enqueues), 2)
        first, requeue = enqueues
        self.assertIn('--requeue-capable', first[:first.index('--')])
        # The re-queue omits it (the replacement inherits the field), so a runner that lost the flag mid-wait cannot refuse it.
        self.assertIn('--requeue-of', requeue)
        self.assertNotIn('--requeue-capable', requeue)

    def test_the_checkouts_own_runner_accepts_the_capability(self):
        with unittest.mock.patch.object(hr, 'RUNNER', str(ROOT / 'scripts/disk-admission.py')):
            self.assertTrue(hr.runner_requeue_capable())
        args = da.build_parser().parse_args(['queue', 'enqueue', '--label', 'x1', '--ticket', 'T-1', '--repo', 'r', '--worktree', '/tmp',
                                             '--harness', 'claude', '--session-id', 'heavy-run-1-2', '--bytes', '1', '--again',
                                             '--requeue-capable', '--', 'x'])
        self.assertTrue(args.requeue_capable)

    def test_a_lapsed_unclaimed_backfill_grant_says_so(self):
        self.mode('lapsed')
        code, err = self.invoke()
        self.assertEqual(code, 0)
        self.assertIn('backfill grant lapsed unclaimed; re-queued as q000901', err)
        self.assertNotIn('revoked', err)

    def test_a_reply_that_is_not_the_replacement_is_a_refusal_and_never_adopted(self):
        self.mode('adopt')
        code, err = self.invoke()
        self.assertEqual(code, hr.REFUSED_EXIT)
        self.assertEqual(self.ran(), 0)
        self.assertNotIn('re-queued', err)
        self.assertIn('heavy-run: queue entry q000900 is EXPIRED; refusing.', err)
        self.assertEqual([c[c.index('--id') + 1] for c in self.argvs('queue', 'cancel')], ['q000900'])   # q000777 is never touched
        self.assertFalse([a for a in self.calls() if 'argv' in a and 'q000777' in a['argv']])

    def bounded(self):
        """A regression that loops without advancing the fake clock must fail, not hang the suite."""
        def expired(_signum, _frame):
            raise AssertionError('the wrapper did not stop within 60 s')
        old = signal.signal(signal.SIGALRM, expired)
        signal.alarm(60)
        try:
            return self.invoke()
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old)

    def test_requeues_are_bounded_then_the_wrapper_refuses_and_cancels_the_last_entry(self):
        self.mode('revokedforever')
        code, err = self.bounded()
        self.assertEqual(code, hr.REFUSED_EXIT)
        self.assertEqual(self.ran(), 0)
        requeues = [a for a in self.argvs('queue', 'enqueue') if '--requeue-of' in a]
        self.assertEqual([a[a.index('--requeue-of') + 1] for a in requeues], ['q000900', 'q000901', 'q000902'])
        self.assertEqual(len(requeues), hr.REQUEUE_MAX)
        self.assertIn('q000903 is EXPIRED after 3 backfill re-queues (limit 3); refusing', err)
        self.assertEqual([c[c.index('--id') + 1] for c in self.argvs('queue', 'cancel')], ['q000903'])

    def test_an_entry_the_runner_already_released_is_not_a_release_failure(self):
        self.mode('preleased')
        code, err = self.invoke()
        self.assertEqual(code, 0)
        self.assertNotIn('WARNING', err)

    def test_a_command_killed_by_a_signal_exits_as_a_shell_would(self):
        self.mode('free')
        self.env['FAKE_COMMAND_KILL'] = '9'
        code, _ = self.invoke()
        self.assertEqual(code, 137)

    def test_an_interrupt_after_the_claim_started_the_job_releases_the_entry_instead_of_cancelling_it(self):
        self.mode('queue')
        real_call = hr.subprocess.call

        def call(cmd, **kw):
            if '--queue-id' in cmd:
                proof = cmd[cmd.index('--') + 5]                    # /bin/sh -c SCRIPT heavy-run PROOF ...
                Path(proof).touch()
                raise KeyboardInterrupt
            return real_call(cmd, **kw)

        hr.subprocess.call = call
        self.addCleanup(setattr, hr.subprocess, 'call', real_call)
        with self.assertRaises(KeyboardInterrupt):
            self.invoke()
        self.assertEqual(len(self.argvs('queue', 'release')), 1)
        self.assertEqual(self.argvs('queue', 'cancel'), [])

    def test_a_ttl_the_runner_would_refuse_is_a_usage_error_not_a_retry_loop(self):
        for ttl in ('0', '-5', '14401'):
            with contextlib.redirect_stderr(io.StringIO()):
                code = hr.main(['--label', 'x', '--bytes', '1', '--ttl-s', ttl, '--', str(self.dir / 'command')], self.env)
            self.assertEqual(code, 64, ttl)
        self.assertEqual(self.calls(), [])

    def test_a_missing_command_inside_a_lane_exits_127_without_a_traceback(self):
        env = dict(self.env, **{hr.HOLDER_ENV: 'outer:%d' % os.getpid()})
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = hr.main(['--label', 'x', '--bytes', '1', '--', str(self.dir / 'no-such-command')], env)
        self.assertEqual(code, 127)
        self.assertIn('cannot run', err.getvalue())

    def test_a_forged_holder_marker_for_an_unrelated_pid_is_ignored(self):
        self.assertIsNone(hr.inherited_holder({hr.HOLDER_ENV: 'outer:1999999'}))
        self.assertIsNone(hr.inherited_holder({hr.HOLDER_ENV: 'bad marker'}))

    def test_usage_errors_exit_64_and_the_runner_is_the_checkouts_own(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(hr.main(['--label', 'x', '--bytes', '1'], self.env), 64)
        fresh_loader = SourceFileLoader('heavy_run_fresh', str(ROOT / 'scripts/heavy-run'))
        fresh = module_from_spec(spec_from_loader('heavy_run_fresh', fresh_loader))
        fresh_loader.exec_module(fresh)
        self.assertEqual(fresh.RUNNER, str(ROOT / 'scripts/disk-admission.py'))


class Registry(Wrapper):
    """ADR 0019: a queued wrapper records itself for the monitor's guarded recovery; a failure to do so never fails the job."""

    def setUp(self):
        super().setUp()
        self.registry = self.dir / 'wrappers'
        patch_env = unittest.mock.patch.dict(os.environ, {'ADMISSION_WRAPPERS_DIR': str(self.registry)})
        patch_env.start()
        self.addCleanup(patch_env.stop)
        self.use_lib(str(ROOT / 'scripts/admission-recovery.py'))
        self.seen = []

    def use_lib(self, path, identity='python3 heavy-run'):
        """Point the wrapper at a recovery library; this test process is not a heavy-run script, so its identity is fixed to one."""
        real = spec_from_file_location

        def fake(name, location):
            spec = real(name, location)
            inner = spec.loader

            class Loader:
                def create_module(self, spec):
                    return None

                def exec_module(self, module):
                    inner.exec_module(module)
                    module.exe_identity = lambda pid, run=None, timeout=5: identity
            spec.loader = Loader()
            return spec
        patchers = [unittest.mock.patch.object(hr, 'RECOVERY_LIB', path), unittest.mock.patch.object(hr, 'spec_from_file_location', fake)]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def sleep(self, seconds):
        self.seen.append({p.name: json.loads(p.read_text()) for p in self.registry.glob('q*.json')} if self.registry.exists() else {})
        super().sleep(seconds)

    def left(self):
        return sorted(p.name for p in self.registry.iterdir()) if self.registry.exists() else []

    def test_a_queued_job_is_recorded_while_it_waits_and_removed_after_it_exits(self):
        self.mode('queue')
        code, _ = self.invoke()
        self.assertEqual(code, 0)
        waiting = [snap for snap in self.seen if snap]
        self.assertTrue(waiting, 'the record was never present during the wait')
        record = waiting[0]['q000900.json']
        self.assertEqual((record['qid'], record['kind'], record['pid'], record['exe_id']), ('q000900', 'heavy-run', os.getpid(), 'python3 heavy-run'))
        self.assertEqual(set(record), set(('qid', 'pid', 'start_token', 'pgid', 'ppid', 'exe_id', 'kind', 'created')))
        self.assertEqual(self.left(), [])

    def test_the_record_holds_no_command_line_and_is_private(self):
        self.mode('queue')
        modes = []
        original = self.sleep

        def spy(seconds):
            for p in self.registry.glob('q*.json'):
                modes.append((oct(p.stat().st_mode & 0o777), oct(self.registry.stat().st_mode & 0o777), p.read_text()))
            original(seconds)
        self.sleep = spy
        self.invoke()
        self.assertTrue(modes)
        for file_mode, dir_mode, text in modes:
            self.assertEqual((file_mode, dir_mode), ('0o600', '0o700'))
            self.assertNotIn(str(self.dir / 'command'), text)
            self.assertNotIn('pricing-fix-full4', text)

    def test_a_job_that_starts_in_a_free_lane_registers_nothing(self):
        self.mode('free')
        self.assertEqual(self.invoke()[0], 0)
        self.assertEqual(self.left(), [])
        self.assertFalse(any(self.seen))

    def test_a_refused_entry_and_a_timeout_remove_the_record(self):
        self.mode('cancelled')
        self.assertEqual(self.invoke()[0], hr.REFUSED_EXIT)
        self.assertEqual(self.left(), [])
        self.mode('queue')
        self.assertEqual(self.invoke(max_wait=0)[0], hr.TIMEOUT_EXIT)
        self.assertEqual(self.left(), [])

    def test_an_interrupt_still_removes_the_record(self):
        self.mode('queue')
        calls = []

        def boom(seconds):
            calls.append(1)
            if any(self.registry.glob('q*.json')) and len(calls) >= 2:
                raise SystemExit(143)
            self.now += seconds
        self.sleep = boom
        with self.assertRaises(SystemExit):
            self.invoke()
        self.assertEqual(self.left(), [])

    def signal_during_registration(self, signum):
        """A signal that arrives while the registry is being written (an injected slow register): the wrapper's handlers raise as in production."""
        self.mode('queue')
        for sig in (signal.SIGTERM, signal.SIGHUP):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))
            signal.signal(sig, hr._terminate)
        self.addCleanup(signal.signal, signal.SIGINT, signal.getsignal(signal.SIGINT))
        signal.signal(signal.SIGINT, signal.default_int_handler)      # a background launch inherits SIGINT as ignored, which would make the test a no-op

        def slow_register(qid, kind):
            os.kill(os.getpid(), signum)
            time.sleep(5)
            return None
        with unittest.mock.patch.object(hr, '_register', slow_register), self.assertRaises((SystemExit, KeyboardInterrupt)) as raised:
            self.invoke()
        return raised.exception

    def test_a_signal_during_registration_still_cancels_the_entry_with_the_same_exit_code(self):
        for signum in (signal.SIGTERM, signal.SIGHUP):
            (self.dir / 'runner.jsonl').unlink(missing_ok=True)
            stopped = self.signal_during_registration(signum)
            self.assertEqual((type(stopped), stopped.code), (SystemExit, 128 + signum))      # the exit status a signal always had
            cancel = self.argvs('queue', 'cancel')
            self.assertEqual([c[c.index('--id') + 1] for c in cancel], ['q000900'], signum)
            self.assertEqual((self.ran(), self.argvs('queue', 'release')), (0, []))

    def test_an_interrupt_during_registration_still_cancels_the_entry(self):
        (self.dir / 'runner.jsonl').unlink(missing_ok=True)
        stopped = self.signal_during_registration(signal.SIGINT)
        self.assertIsInstance(stopped, KeyboardInterrupt)
        self.assertEqual(len(self.argvs('queue', 'cancel')), 1)

    def test_unregister_is_the_last_cleanup_step_and_its_failure_changes_nothing(self):
        self.mode('cancelled')
        order = []

        class Lib:
            @staticmethod
            def unregister_wrapper(directory, qid):
                order.append('unregister')
                raise RuntimeError('registry')
        real_capture = hr._capture

        def spy(cmd, env):
            if 'cancel' in cmd:
                order.append('cancel')
            return real_capture(cmd, env)
        with unittest.mock.patch.object(hr, '_register', lambda qid, kind: (Lib, '/x')), unittest.mock.patch.object(hr, '_capture', spy):
            self.assertEqual(self.invoke()[0], hr.REFUSED_EXIT)
        self.assertEqual(order, ['cancel', 'unregister'])

    def test_a_registration_error_of_any_kind_is_ignored(self):
        self.mode('queue')
        class Odd(BaseException):
            pass
        bad = self.dir / 'odd-recovery.py'
        bad.write_text('class Odd(BaseException):\n    pass\nraise Odd()\n')
        self.use_lib(str(bad))
        self.assertEqual(self.invoke()[0], 0)
        self.assertEqual(self.ran(), 1)

    def test_a_registry_that_cannot_be_written_never_fails_the_job(self):
        self.mode('queue')
        blocker = self.dir / 'blocker'
        blocker.write_text('x')
        for broken in ({'ADMISSION_WRAPPERS_DIR': str(blocker / 'wrappers')}, {'ADMISSION_WRAPPERS_DIR': '/proc/nope/wrappers'}):
            with unittest.mock.patch.dict(os.environ, broken):
                (self.dir / 'command.ran').unlink(missing_ok=True)
                self.assertEqual(self.invoke()[0], 0, broken)
                self.assertEqual(self.ran(), 1)

    def test_a_missing_or_broken_recovery_library_never_fails_the_job(self):
        self.mode('queue')
        self.use_lib(str(self.dir / 'does-not-exist.py'))
        self.assertEqual(self.invoke()[0], 0)
        bad = self.dir / 'bad-recovery.py'
        bad.write_text('raise RuntimeError("boom")\n')
        self.use_lib(str(bad))
        (self.dir / 'command.ran').unlink(missing_ok=True)
        self.assertEqual(self.invoke()[0], 0)
        self.assertEqual(self.ran(), 1)
        self.assertEqual(self.left(), [])

    def test_an_unregister_failure_never_changes_the_exit_code(self):
        self.mode('queue')
        with unittest.mock.patch.object(hr, '_unregister', side_effect=lambda handle, qid: None):
            self.assertEqual(self.invoke(rc=5)[0], 5)
        self.assertEqual(self.left(), ['q000900.json'])      # a leftover record is harmless: the monitor never trusts it once the process is gone


class Accounting(unittest.TestCase):
    """Resource accounting with the real budget arithmetic: what the declared class changes for the other lanes."""
    WORKSPACE = {'class': 'build-workspace', 'mem_bytes': 8 * GIB, 'cpu_slots': 8, 'test_threads': 8}

    def test_a_job_without_a_declared_class_is_charged_the_whole_budget_and_blocks_a_second_lane(self):
        out = shadow.decide(holders=[shadow.holder('full4', {'bytes': 34 * GIB}, excl=())], req=shadow.request(shadow.CRATE))
        self.assertTrue(out['holders'][0]['legacy'])
        self.assertFalse(out['fits_if_cap_were_2'])

    def test_the_same_job_with_its_documented_class_leaves_room_for_a_second_lane(self):
        out = shadow.decide(holders=[shadow.holder('full4', self.WORKSPACE, excl=('cargo-target:/a',))], req=shadow.request(shadow.CRATE))
        self.assertFalse(out['holders'][0]['legacy'])
        self.assertLess(out['holders'][0]['charge_bytes'], 16 * GIB)
        self.assertTrue(out['fits_if_cap_were_2'], out.get('resource_reasons'))


if __name__ == '__main__':
    unittest.main()
