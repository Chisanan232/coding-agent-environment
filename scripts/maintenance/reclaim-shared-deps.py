#!/usr/bin/env python3
"""One-shot, founder-authorized (HORO-2679 comment 32228, "Option A", 2026-12-10) bounded reclaim of dependency artifacts in
~/.cargo/shared-target/debug/deps. Runs as the allowlisted `maintenance` class of scripts/disk-admission.py (SPE-217). It is NOT a
recurring deletion policy: the allowlist entry expires, and a second run needs a new reviewed entry.

Scope, all hard-coded (the allowlisted argv carries no arguments): at most 60 GiB (hard-link-deduplicated estimate), only files of
groups classified `no-recorded-root` by scripts/cargo-deps-reclaim.py (the group's own .d was read in full and records no source
root), only rlib/rmeta/o/rcgu.o files (never .d files, executables, shared libraries, release artifacts or anything outside
debug/deps), only files not modified for 72 hours, never a target whose path names a protected target, never while a Cargo build holds
its lock or any process has a path under debug/deps open (checked before classification and again before deletion). The deletion itself
is cargo-deps-reclaim.py `apply`, whose sha256 is pinned below: the allowlist pins only this script, so this script pins what it runs.
The 60 GiB is a total, not a per-run limit: before any deletion an execute run creates a durable O_EXCL marker bound to the authorization
id below and refuses when it already exists or cannot be created or read. The marker is created before the first unlink, so an interrupted
or failed run counts as the whole allowance spent; it is released only when the deletion step refused before it ran at all (no audit row
was written, so nothing was unlinked). A plan under 1 GiB refuses before the marker is created, with the plan size in the evidence. A further reclaim needs a new authorization id, which changes this script and so its pin.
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

CAP_GIB = 60.0                    # founder-authorized total
MIN_AGE_HOURS = 72.0
BATCH_GIB = 2.0
MIN_PRODUCTIVE_GIB = 1.0          # an execute run whose plan is smaller refuses without spending the one-shot allowance
CLASSIFY_BUDGET_S = 1500          # whole job must fit the allowlist max_ttl_s of 3600 with the two lsof checks and the apply budget
CLASSIFY_STEP_S = 300
APPLY_BUDGET_S = 900
VERDICT = 'no-recorded-root'
AUTHORIZATION_ID = 'horo2679-32228-option-a'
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


def marker_path(out_dir):
    return os.path.join(out_dir, 'deps-consumed-%s.json' % AUTHORIZATION_ID)


def check_unconsumed(out_dir):
    """Refuse when the one-shot allowance is spent. Anything at the marker path counts, whatever it is: an unreadable record is doubt."""
    try:
        os.lstat(marker_path(out_dir))
    except FileNotFoundError:
        return
    except OSError as exc:
        raise Refused('cannot check the one-shot marker: %s' % type(exc).__name__)
    raise Refused('the one-shot allowance %s is already consumed' % AUTHORIZATION_ID)


def consume(out_dir):
    """Atomically create the private marker (O_EXCL, 0600). Raises Refused when it exists or cannot be created and fsynced."""
    try:
        fd = os.open(marker_path(out_dir), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        raise Refused('the one-shot allowance %s is already consumed' % AUTHORIZATION_ID)
    except OSError as exc:
        raise Refused('cannot record the one-shot allowance: %s' % type(exc).__name__)
    with os.fdopen(fd, 'w') as handle:
        json.dump({'authorization': AUTHORIZATION_ID, 'cap_gib': CAP_GIB, 'started': time.strftime('%FT%TZ', time.gmtime()), 'pid': os.getpid()}, handle)
        handle.flush()
        os.fsync(handle.fileno())
    dir_fd = os.open(out_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dir_fd)                              # the marker must survive a crash, or a rerun could spend the allowance twice
    finally:
        os.close(dir_fd)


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
    rec = {'deps': deps, 'started': time.strftime('%FT%TZ', time.gmtime()), 'result': 'FAILED', 'reason': 'not finished', 'dry_run': dry_run,
           'limits': {'cap_gib': CAP_GIB, 'min_age_hours': MIN_AGE_HOURS, 'verdict': VERDICT}}
    try:
        try:
            check_paths(target, deps)
            if not dry_run:
                check_unconsumed(out_dir)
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
                              'the one-shot allowance was not spent' % (planned / GIB, MIN_PRODUCTIVE_GIB, rec['partitions_done']))
            out = io.StringIO()
            rows_before = audit_rows(state)
            if not dry_run:
                consume(out_dir)                          # before the first unlink: an interrupted run counts as spent
            try:
                with contextlib.redirect_stdout(out):
                    cdr.apply(argparse.Namespace(
                        deps=deps, state=str(state), execute=not dry_run, batch_gib=BATCH_GIB, max_gib=CAP_GIB,
                        max_seconds=APPLY_BUDGET_S, min_age_hours=MIN_AGE_HOURS))
            except SystemExit as exc:
                if not dry_run and audit_rows(state) == rows_before:
                    os.unlink(marker_path(out_dir))       # the deletion step refused before it ran: nothing was unlinked
                raise Refused(str(exc.code))
            finally:
                rec['apply_output'] = out.getvalue().splitlines()[-12:]
            audit = [json.loads(line) for line in (state / 'audit.jsonl').read_text().splitlines() if line][-1]
            rec['files_removed_or_would_remove'] = audit['files']
            rec['estimate_gib'] = round(audit['estimate_bytes'] / GIB, 3)
            rec['measured_free_delta_gib'] = round(audit['measured_free_delta_bytes'] / GIB, 3)
            if audit['estimate_bytes'] > CAP_GIB * GIB:
                raise RuntimeError('the estimate exceeds the cap')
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
        with open(os.path.join(out_dir, 'deps-evidence-%s.json' % stamp), 'w') as handle:
            json.dump(rec, handle, indent=1)
    except Exception as exc:
        rec['evidence_error'] = type(exc).__name__
    return EXIT[rec['result']], rec


def main(argv=None):
    parser = argparse.ArgumentParser(description='bounded one-shot reclaim of shared-target debug/deps (SPE-217)')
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
