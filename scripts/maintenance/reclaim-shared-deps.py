#!/usr/bin/env python3
"""Bounded, cumulative, owner-authorized (founder directive FOUNDER-20270102-NIGHT-ARE-01 (2027-01-02), 40 GiB total, independent of the earlier 2026-12-24 40 GiB, 77 GiB, 100 GiB P0 and
"Option A" of comment 32228 authorizations, which keep their own ledgers and are never read here) bounded reclaim of dependency artifacts in
~/.cargo/shared-target/debug/deps. Runs as the allowlisted `maintenance` class of scripts/disk-admission.py (SPE-217). It is NOT a
recurring deletion policy: the allowlist entry expires, runs are charged against the cumulative cap, and anything beyond the cap or the deadline needs a new reviewed entry.

Scope, all hard-coded (the allowlisted argv carries no arguments): at most 40 GiB (hard-link-deduplicated estimate), only files of
groups classified `no-recorded-root` by scripts/cargo-deps-reclaim.py (the group's own .d was read in full and records no source
root), only rlib/rmeta/o/rcgu.o files (never .d files, executables, shared libraries, release artifacts or anything outside
debug/deps), only files not modified for 72 hours, never a target whose path names a protected target, never while a Cargo build holds
its lock or any process has a path under debug/deps open (checked before classification and again before deletion). The deletion itself
is cargo-deps-reclaim.py `apply`, whose sha256 is pinned below: the allowlist pins only this script, so this script pins what it runs.
The 40 GiB is one cumulative authorization, not a per-run limit, and not renewed by this script: a durable ledger
(deps-budget-<authorization id>.json, same directory) holds total_bytes and an append-only list of charges. Before any deletion an execute
run durably records (flock, atomic rename, fsync of file and directory) a `reserved` charge of min(plan, remaining) and caps the deletion to
it; afterwards it finalizes that charge to max(estimate, measured free-space delta) (never below the bytes it removed). A run that dies
leaves its charge `reserved`, still counted in full, so no interruption can reset or exceed the authorization. The first run of this
ledger starts empty. Its authorization record (deps-consumed-<id>.json: the authorization id and the start time, which this script never edits
and which must exist or the ledger cannot be created) is written once by the owner session when the grant is recorded; evidence stamped before
that start belongs to an earlier authorization and does not block the first ledger. A run refuses when under 1 GiB remains or the plan is under 1 GiB (before reserving).
A further reclaim beyond the 40 GiB total needs a new authorization id, which changes this script and so its pin.
Always writes an evidence JSON; refuses (deletes nothing) on any doubt.

Run with `--dry-run` (not allowlisted, so it cannot run through the maintenance class) to classify and report without deleting.
Test hooks (CAE_RECLAIM_TEST_ROOT, CAE_RECLAIM_TEST_LSOF) are honored only when the interpreter is NOT isolated; the allowlisted argv
is `/usr/bin/python3 -I <this script>`, so it never honors them, whatever the environment says."""
import argparse
import contextlib
import fcntl
import hashlib
import io
import json
import os
import pwd
import signal
import stat
import subprocess
import sys
import time
import types
from pathlib import Path

LSOF = '/usr/sbin/lsof'
EXIT = {'DONE': 0, 'REFUSED': 2, 'FAILED': 5, 'INTERRUPTED': 6}
GIB = 2 ** 30

CAP_GIB = 40.0                    # founder-authorized total (FOUNDER-20270102-NIGHT-ARE-01, scoped to verified inactive regenerable debug/deps), independent of the 2026-12-24 40 GiB, 77 GiB, 100 GiB and Option A ledgers
MIN_AGE_HOURS = 72.0
BATCH_GIB = 2.0
MIN_PRODUCTIVE_GIB = 1.0          # an execute run whose plan is smaller refuses without reserving anything
MIN_REMAINING_GIB = 1.0           # an execute run refuses when less than this remains of the cumulative authorization
# A new authorization starts with nothing charged (the earlier Option A authorization, horo2679-32228-option-a, keeps its own ledger and
# remaining 5.38 GiB, which this script never reads or spends). A non-zero SEED_CHARGED_GIB would seed one legacy charge as before.
SEED_ESTIMATE_GIB = 0.0
SEED_MEASURED_GIB = 0.0
SEED_CHARGED_GIB = 0.0
SEED_EVIDENCE = None
CLASSIFY_BUDGET_S = 1500          # whole job must fit the allowlist max_ttl_s of 3600 with the two lsof checks and the apply budget
CLASSIFY_STEP_S = 300
APPLY_BUDGET_S = 900
VERDICT = 'no-recorded-root'
AUTHORIZATION_ID = 'horo2679-founder-40gib-2027-01-02'
PROTECTED_NAMES = ('private-target-H-bdcca94a7',)
# The deletion machinery this script runs. Any edit to it needs this pin, and therefore the allowlist pin, to be reviewed again.
MACHINERY = 'cargo-deps-reclaim.py'
MACHINERY_SHA256 = 'f04235fc16679f7d3dde7813675af9b43c2896c2228c6b39fc24079f226c7dea'


class Interrupted(BaseException):
    """SIGTERM or SIGINT arrived."""


class Refused(Exception):
    pass


def resolve_paths(environ, isolated):
    """(home, target, deps, out_dir, testing). The account database decides the home; the test root applies only outside isolated mode."""
    root = environ.get('CAE_RECLAIM_TEST_ROOT')
    testing = bool(root) and not isolated and os.path.isabs(root)
    home = root if testing else pwd.getpwuid(os.getuid()).pw_dir
    target = os.path.join(home, '.cargo/shared-target')
    return home, target, os.path.join(target, 'debug/deps'), os.path.join(home, '.cache/coding-agent-environment/reclaim'), testing


def free_kb():
    return int(subprocess.run(['/bin/df', '-k', '/System/Volumes/Data'], capture_output=True, text=True, timeout=30).stdout.split('\n')[1].split()[3])


def load_machinery(path=None):
    """The pinned cargo-deps-reclaim module. The bytes are hashed once and those same bytes are compiled, so the file cannot change
    between the check and the load. Raises Refused when the hash differs."""
    path = Path(path) if path else Path(__file__).resolve().parent.parent / MACHINERY
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise Refused('cannot read %s: %s' % (MACHINERY, type(exc).__name__))
    if hashlib.sha256(data).hexdigest() != MACHINERY_SHA256:
        raise Refused('%s does not match the sha256 pinned in this script' % MACHINERY)
    module = types.ModuleType('cargo_deps_reclaim_pinned')
    module.__file__ = str(path)
    exec(compile(data, str(path), 'exec'), module.__dict__)
    return module


def check_real_dir(path, what):
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise Refused('cannot stat %s: %s' % (what, type(exc).__name__))
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or os.path.realpath(path) != path:
        raise Refused('%s is not the exact real directory' % what)
    if info.st_uid != os.getuid():
        raise Refused('%s is not owned by the current user' % what)


def check_paths(target, deps):
    for path, what in ((target, 'the shared target'), (os.path.join(target, 'debug'), 'debug'), (deps, 'debug/deps')):
        check_real_dir(path, what)
    for part in os.path.realpath(target).split(os.sep):
        if part in PROTECTED_NAMES:
            raise Refused('the target is a protected target')


def open_paths(target, lsof, own_pid=None):
    """[(path, process name)] for every path at or under `target` that some process has open. Raises Refused on any failure of the check
    (lsof's documented "nothing found" is exit 1 with empty stdout and stderr). Paths this process holds are left out. Only the process
    name is kept, never a command line."""
    if not os.path.isfile(lsof) or not os.access(lsof, os.X_OK):
        raise Refused('lsof binary missing')
    try:
        done = subprocess.run([lsof, '-nP', '-Fcn'], capture_output=True, text=True, timeout=240, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise Refused('lsof timed out')
    except Exception as exc:
        raise Refused('lsof failed: %s' % type(exc).__name__)
    if done.returncode != 0 and not (done.returncode == 1 and not done.stdout.strip() and not done.stderr.strip()):
        raise Refused('lsof exit %d' % done.returncode)
    found, comm, pid = set(), '?', None
    for line in done.stdout.splitlines():
        if line.startswith('p'):
            comm, pid = '?', line[1:]
        elif line.startswith('c'):
            comm = line[1:][:64]
        elif line.startswith('n') and pid != str(own_pid) and (line[1:] == target or line[1:].startswith(target + '/')):
            found.add((line[1:], comm))
    return sorted(found)


IGNORED_DEPS_SUFFIXES = ('.dylib', '.so', '.d')   # never deleted by this job; a language server maps proc-macro libraries for hours


def is_consumer(path, target):
    """True when an open `path` can belong to a running build or be deleted by this job: a Cargo build lock anywhere under the target,
    the bookkeeping a running build writes (debug/.fingerprint, debug/build, debug/incremental), or anything under debug/deps except
    a proc-macro dylib/.so or a .d file. Unknown kinds, executables and the deps directory itself still count: only the three
    never-deleted kinds are ignored."""
    parts = os.path.relpath(path, target).split(os.sep)
    if os.path.basename(path) == '.cargo-lock' or parts[:2] in (['debug', '.fingerprint'], ['debug', 'build'], ['debug', 'incremental']):
        return True
    if parts[:2] == ['debug', 'deps']:
        return not (len(parts) > 2 and path.endswith(IGNORED_DEPS_SUFFIXES))
    return False


def activity_check(target, lsof):
    """Refuse when a Cargo build holds its lock or any consumer path is open. The lock is taken without O_CREAT (a missing file means no
    build ever ran there) and released again: the deletion step takes Cargo's locks itself and refuses when one is held."""
    lock = os.path.join(target, 'debug/.cargo-lock')
    fd = None
    try:
        fd = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise Refused('cannot open the cargo build lock: %s' % type(exc).__name__)
    try:
        if fd is not None:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise Refused('the cargo build lock is not a regular file')
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise Refused('cargo build in progress (the build lock is held)')
        consumers = [o for o in open_paths(target, lsof, os.getpid()) if is_consumer(o[0], target)]
    finally:
        if fd is not None:
            os.close(fd)
    if consumers:
        raise Refused('%d open path(s) belong to a running build or can be deleted by this job' % len(consumers))
    return None


def gib_bytes(gib):
    return int(round(gib * GIB))


def marker_path(out_dir):
    """The spent one-shot marker of the first run. Read-only here: never created, edited, cleared or deleted by this script."""
    return os.path.join(out_dir, 'deps-consumed-%s.json' % AUTHORIZATION_ID)


def ledger_path(out_dir):
    return os.path.join(out_dir, 'deps-budget-%s.json' % AUTHORIZATION_ID)


def read_marker(out_dir):
    """The legacy marker's record. Raises Refused when it is missing, not a regular file, unreadable or not this authorization's."""
    path = marker_path(out_dir)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        raise Refused('no budget ledger and no legacy marker: the cumulative allowance cannot be established')
    except OSError as exc:
        raise Refused('cannot check the legacy marker: %s' % type(exc).__name__)
    if not stat.S_ISREG(info.st_mode):
        raise Refused('the legacy marker is not a regular file')
    try:
        with open(path) as handle:
            record = json.load(handle)
    except (OSError, ValueError) as exc:
        raise Refused('the legacy marker is unreadable: %s' % type(exc).__name__)
    if not isinstance(record, dict) or record.get('authorization') != AUTHORIZATION_ID:
        raise Refused('the legacy marker is not for this authorization')
    return record


def stamp_of(started):
    """'2026-12-11T14:00:00Z' -> '20261211T140000Z', the form used in evidence file names; None when it is not that shape."""
    if not isinstance(started, str) or len(started) != 20 or started[4] != '-' or started[10] != 'T' or not started.endswith('Z'):
        return None
    return started.replace('-', '').replace(':', '')


def prior_run_evidence(out_dir, since=None):
    """Names of evidence files, other than the seed's own, that show a real run that may have deleted something (so a missing ledger
    cannot be reseeded). A dry run and a run that refused before reserving or deleting do not count. Evidence stamped before `since` (the
    authorization's own start) belongs to an earlier authorization and is ignored. Raises Refused on any unreadable evidence file: that
    is doubt."""
    found = []
    try:
        names = sorted(n for n in os.listdir(out_dir) if n.startswith('deps-evidence-') and n.endswith('.json') and n != SEED_EVIDENCE
                       and (since is None or n[len('deps-evidence-'):-len('.json')] >= since))
    except OSError as exc:
        raise Refused('cannot list the reclaim directory: %s' % type(exc).__name__)
    for name in names:
        try:
            with open(os.path.join(out_dir, name)) as handle:
                record = json.load(handle)
        except (OSError, ValueError) as exc:
            raise Refused('evidence file %s is unreadable (%s); the ledger cannot be reseeded' % (name, type(exc).__name__))
        if not isinstance(record, dict):
            raise Refused('evidence file %s is not a record; the ledger cannot be reseeded' % name)
        started_apply = any(k in record for k in ('reserved_gib', 'apply_output', 'files_removed_or_would_remove'))
        if not record.get('dry_run') and (record.get('result') in ('DONE', 'INTERRUPTED') or (record.get('result') == 'FAILED' and started_apply)):
            found.append(name)
    return found


def seed_ledger(out_dir):
    """The deterministic first ledger: the whole total and one finalized conservative charge for the run the marker records. Fail-closed:
    refuses when other evidence shows a real run happened, because the ledger would then be missing and not new."""
    record = read_marker(out_dir)
    since = stamp_of(record.get('started'))
    if since is None:
        raise Refused('the authorization record has no valid start time')
    prior = prior_run_evidence(out_dir, since)
    if prior:
        raise Refused('the budget ledger is missing but %d earlier run(s) left evidence (%s); an owner must reconstruct the ledger' % (len(prior), ', '.join(prior[:3])))
    started = record.get('started')
    charges = []
    if SEED_CHARGED_GIB > 0:
        charges.append({
            'run_id': 'legacy-%s' % AUTHORIZATION_ID, 'status': 'finalized', 'reserved_bytes': gib_bytes(SEED_CHARGED_GIB),
            'estimated_bytes': gib_bytes(SEED_ESTIMATE_GIB), 'measured_bytes': gib_bytes(SEED_MEASURED_GIB),
            'charged_bytes': gib_bytes(SEED_CHARGED_GIB), 'evidence': SEED_EVIDENCE,
            'ts': started if isinstance(started, str) else None, 'note': 'seeded from the spent one-shot marker; conservative founder charge'})
    return {'authorization': AUTHORIZATION_ID, 'total_bytes': gib_bytes(CAP_GIB), 'charges': charges}


def validate_ledger(ledger):
    if (not isinstance(ledger, dict) or ledger.get('authorization') != AUTHORIZATION_ID or ledger.get('total_bytes') != gib_bytes(CAP_GIB)
            or not isinstance(ledger.get('charges'), list)):
        raise Refused('the budget ledger is not valid for this authorization')
    for charge in ledger['charges']:
        if not isinstance(charge, dict) or charge.get('status') not in ('reserved', 'finalized') or not isinstance(charge.get('run_id'), str):
            raise Refused('the budget ledger holds an invalid charge')
        key = 'charged_bytes' if charge['status'] == 'finalized' else 'reserved_bytes'
        if not isinstance(charge.get(key), int) or isinstance(charge.get(key), bool) or charge[key] < 0:
            raise Refused('the budget ledger holds an invalid charge')
    return ledger


def load_ledger(out_dir):
    """The ledger on disk, or None when there is none. Anything present that is not a valid ledger refuses."""
    path = ledger_path(out_dir)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise Refused('cannot check the budget ledger: %s' % type(exc).__name__)
    if not stat.S_ISREG(info.st_mode):
        raise Refused('the budget ledger is not a regular file')
    try:
        with open(path) as handle:
            return validate_ledger(json.load(handle))
    except (OSError, ValueError) as exc:
        raise Refused('the budget ledger is unreadable: %s' % type(exc).__name__)


def spent_bytes(ledger):
    """Everything charged: finalized charges at their charged amount, reserved ones (a run in progress or one that died) in full."""
    return sum(c['charged_bytes'] if c['status'] == 'finalized' else c['reserved_bytes'] for c in ledger['charges'])


def remaining_bytes(ledger):
    return ledger['total_bytes'] - spent_bytes(ledger)


def write_ledger(out_dir, ledger):
    """Atomic replace: private temp file, fsync, rename, fsync of the directory. The previous ledger survives any crash before the rename."""
    path = ledger_path(out_dir)
    tmp = '%s.tmp.%s' % (path, os.urandom(8).hex())     # random, so a stale temp file from a crashed run can never collide
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        raise Refused('cannot write the budget ledger: %s' % type(exc).__name__)
    try:
        with os.fdopen(fd, 'w') as handle:
            json.dump(ledger, handle, indent=1)
            handle.flush()
            os.fsync(handle.fileno())
        os.rename(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    dir_fd = os.open(out_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


@contextlib.contextmanager
def ledger_lock(out_dir):
    """Exclusive flock on a sibling lock file (the ledger itself is replaced by rename, so it cannot carry the lock). After locking, the
    held descriptor must still be the file at the path (it could have been deleted and recreated meanwhile): one retry, then refuse.
    Yields the descriptor; a non-empty lock file records that a ledger was created here."""
    path = os.path.join(out_dir, 'deps-budget-%s.lock' % AUTHORIZATION_ID)
    for _ in range(2):
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                same = os.fstat(fd).st_ino == os.lstat(path).st_ino
            except OSError:
                same = False
            if same:
                yield fd
                return
        finally:
            os.close(fd)
    raise Refused('the budget ledger lock file keeps being replaced')


def peek_remaining(out_dir):
    """Remaining bytes without writing anything (the early refusal before the slow classification). Raises Refused like reserve()."""
    ledger = load_ledger(out_dir) or seed_ledger(out_dir)
    return remaining_bytes(ledger)


def reserve(out_dir, run_id, planned_bytes):
    """Write-ahead: durably record a `reserved` charge of min(planned, remaining) before the first unlink; returns its bytes. Seeds the
    ledger on first use. Refuses when under MIN_REMAINING_GIB remains or nothing positive could be reserved."""
    with ledger_lock(out_dir) as lock_fd:
        ledger = load_ledger(out_dir)
        fresh = ledger is None
        if fresh:
            if os.fstat(lock_fd).st_size:
                raise Refused('the budget ledger is missing but its lock file shows one was created; an owner must reconstruct the ledger')
            ledger = seed_ledger(out_dir)
        remaining = remaining_bytes(ledger)
        if remaining < gib_bytes(MIN_REMAINING_GIB):
            raise Refused('the cumulative allowance %s has %.3f GiB left (under %.1f GiB)' % (AUTHORIZATION_ID, remaining / GIB, MIN_REMAINING_GIB))
        if any(c['run_id'] == run_id for c in ledger['charges']):
            raise Refused('the run id is already in the budget ledger')
        reserved = min(planned_bytes, remaining)
        if reserved <= 0:
            raise Refused('nothing to reserve')
        ledger['charges'].append({'run_id': run_id, 'status': 'reserved', 'reserved_bytes': reserved, 'estimated_bytes': None,
                                  'measured_bytes': None, 'charged_bytes': None, 'evidence': None, 'ts': time.strftime('%FT%TZ', time.gmtime())})
        write_ledger(out_dir, ledger)
        if fresh:
            os.write(lock_fd, b'1')                     # a non-empty lock file records that a ledger existed: a deleted ledger is never reseeded
            os.fsync(lock_fd)
        return reserved


def finalize(out_dir, run_id, estimate_bytes, measured_bytes, evidence):
    """Settle this run's own reserved charge: max(estimate = bytes removed, measured free-space delta), never below the estimate, and
    never refunded further than that. Only the run that made the reservation calls this; a run that dies leaves it reserved in full."""
    with ledger_lock(out_dir):
        ledger = load_ledger(out_dir)
        if ledger is None:
            raise Refused('the budget ledger vanished before finalizing')
        for charge in ledger['charges']:
            if charge['run_id'] == run_id and charge['status'] == 'reserved':
                charge.update(status='finalized', estimated_bytes=estimate_bytes, measured_bytes=measured_bytes,
                              charged_bytes=max(estimate_bytes, measured_bytes, 0), evidence=evidence)
                write_ledger(out_dir, ledger)
                return charge['charged_bytes']
        raise Refused('no reserved charge for this run in the budget ledger')


def audit_rows(state):
    try:
        return len((state / 'audit.jsonl').read_text().splitlines())
    except FileNotFoundError:
        return 0


def summarize_keep(progress):
    return {reason: round(nbytes / GIB, 3) for reason, nbytes in sorted(progress.get('keep', {}).items())}


def reclaim(environ=None, isolated=None, dry_run=False):
    """Run once; returns (exit code, evidence record). Always writes the evidence file when the directory is writable."""
    environ = os.environ if environ is None else environ
    isolated = bool(sys.flags.isolated) if isolated is None else isolated
    home, target, deps, out_dir, testing = resolve_paths(environ, isolated)
    lsof = environ.get('CAE_RECLAIM_TEST_LSOF', LSOF) if testing else LSOF
    stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
    evidence_name = 'deps-evidence-%s.json' % stamp
    rec = {'deps': deps, 'started': time.strftime('%FT%TZ', time.gmtime()), 'result': 'FAILED', 'reason': 'not finished', 'dry_run': dry_run,
           'limits': {'cap_gib': CAP_GIB, 'min_age_hours': MIN_AGE_HOURS, 'verdict': VERDICT}}
    try:
        try:
            check_paths(target, deps)
            if not dry_run:
                before = peek_remaining(out_dir)
                rec['remaining_before_gib'] = round(before / GIB, 3)
                if before < gib_bytes(MIN_REMAINING_GIB):
                    raise Refused('the cumulative allowance %s has %.3f GiB left (under %.1f GiB)' % (
                        AUTHORIZATION_ID, rec['remaining_before_gib'], MIN_REMAINING_GIB))
            cdr = load_machinery()
            rec['machinery_sha256'] = MACHINERY_SHA256
            state = Path(out_dir) / 'deps-state'
            os.makedirs(out_dir, mode=0o700, exist_ok=True)
            rec['free_before_kb'] = free_kb()
            activity_check(target, lsof)
            with contextlib.redirect_stdout(io.StringIO()):
                deadline = time.monotonic() + CLASSIFY_BUDGET_S
                first = True
                while True:
                    cdr.classify(argparse.Namespace(
                        deps=deps, state=str(state), max_seconds=max(1, min(CLASSIFY_STEP_S, int(deadline - time.monotonic()))),
                        prefix=['/private/tmp'], reset=first, verdict=VERDICT))
                    first = False
                    progress = cdr.load_progress(cdr.private_state(state), deps)
                    if len(progress['done']) >= 16 or time.monotonic() >= deadline:
                        break
            rec['partitions_done'] = len(progress['done'])
            rec['files_seen'] = progress['seen']
            rec['planned_files'] = progress['obsolete']
            rec['kept_gib_by_reason'] = summarize_keep(progress)
            activity_check(target, lsof)                  # again, right before the deletion
            planned = cdr.dedup_bytes(cdr.eligible(cdr.read_plan(cdr.private_state(state), VERDICT), time.time(), MIN_AGE_HOURS * 3600))
            rec['planned_gib'] = round(planned / GIB, 3)
            if not dry_run and planned < MIN_PRODUCTIVE_GIB * GIB:
                raise Refused('unproductive: the plan frees about %.3f GiB (under %.1f GiB, %d of 16 partitions classified); '
                              'nothing was reserved' % (planned / GIB, MIN_PRODUCTIVE_GIB, rec['partitions_done']))
            out = io.StringIO()
            rows_before = audit_rows(state)
            run_id = '%s-%d-%s' % (stamp, os.getpid(), os.urandom(4).hex())
            reserved = None
            if not dry_run:
                reserved = reserve(out_dir, run_id, int(planned))     # before the first unlink: a run that dies stays charged in full
                rec['reserved_gib'] = round(reserved / GIB, 3)
            try:
                with contextlib.redirect_stdout(out):
                    cdr.apply(argparse.Namespace(
                        deps=deps, state=str(state), execute=not dry_run, batch_gib=BATCH_GIB,
                        max_gib=(reserved if reserved is not None else gib_bytes(CAP_GIB)) / GIB,
                        max_seconds=APPLY_BUDGET_S, min_age_hours=MIN_AGE_HOURS))
            except SystemExit as exc:
                if not dry_run and audit_rows(state) == rows_before:
                    finalize(out_dir, run_id, 0, 0, evidence_name)     # the deletion step refused before it ran: nothing was unlinked
                raise Refused(str(exc.code))
            finally:
                rec['apply_output'] = out.getvalue().splitlines()[-12:]
            audit = [json.loads(line) for line in (state / 'audit.jsonl').read_text().splitlines() if line][-1]
            rec['files_removed_or_would_remove'] = audit['files']
            rec['estimate_gib'] = round(audit['estimate_bytes'] / GIB, 3)
            rec['measured_free_delta_gib'] = round(audit['measured_free_delta_bytes'] / GIB, 3)
            if not dry_run:
                rec['charged_gib'] = round(finalize(out_dir, run_id, audit['estimate_bytes'], audit['measured_free_delta_bytes'], evidence_name) / GIB, 3)
                rec['remaining_after_gib'] = round(peek_remaining(out_dir) / GIB, 3)
            # Defensive only: apply() caps the estimate at the reservation, and finalize() above has already settled the charge in full
            # (an overcharge fails closed), so this can only add a FAILED note to the evidence.
            if audit['estimate_bytes'] > (reserved if reserved is not None else gib_bytes(CAP_GIB)):
                raise RuntimeError('the estimate exceeds the reservation')
            rec.update(result='DONE', reason='dry run only' if dry_run else 'reclaimed')
        except Refused as exc:
            rec.update(result='REFUSED', reason=str(exc))
        except SystemExit as exc:
            rec.update(result='REFUSED', reason=str(exc.code))
        except Interrupted:
            rec.update(result='INTERRUPTED', reason='SIGTERM or SIGINT; the deletion may be partial')
        except Exception as exc:
            rec.update(result='FAILED', reason='%s: %s' % (type(exc).__name__, exc))
        try:
            rec['free_after_kb'] = free_kb()
            if 'free_before_kb' in rec:
                rec['reclaimed_kb_by_df'] = rec['free_after_kb'] - rec['free_before_kb']
        except Exception as exc:
            rec['free_after_error'] = type(exc).__name__
    except Interrupted:
        rec.update(result='INTERRUPTED', reason='SIGTERM or SIGINT during cleanup')
    rec['finished'] = time.strftime('%FT%TZ', time.gmtime())
    try:
        os.makedirs(out_dir, mode=0o700, exist_ok=True)
        with open(os.path.join(out_dir, evidence_name), 'w') as handle:
            json.dump(rec, handle, indent=1)
    except Exception as exc:
        rec['evidence_error'] = type(exc).__name__
    return EXIT[rec['result']], rec


def main(argv=None):
    parser = argparse.ArgumentParser(description='bounded, cumulative-budget reclaim of shared-target debug/deps (SPE-217)')
    parser.add_argument('--dry-run', action='store_true', help='classify and report only; not allowlisted for the maintenance class')
    args = parser.parse_args(argv)

    def stop(signum, frame):
        raise Interrupted()
    try:
        for name in (signal.SIGTERM, signal.SIGINT):
            signal.signal(name, stop)
    except ValueError:
        pass
    code, rec = reclaim(dry_run=args.dry_run)
    print(json.dumps(rec))
    sys.exit(code)


if __name__ == '__main__':
    main()
