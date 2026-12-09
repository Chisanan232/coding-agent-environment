#!/usr/bin/env python3
"""One-shot, founder-authorized (HORO-2679, 2026-12-08) reclaim of ~/.cargo/shared-target/debug/incremental.
Runs as the allowlisted `maintenance` class of scripts/disk-admission.py (SPE-217): it is granted only while no queued job can use the
target. Refuses on any doubt (symlink, non-exact path, foreign owner, an open file that a build uses, any failure of the open-file
check) and never touches anything outside the one exact path. Always writes an evidence JSON (REFUSED, FAILED, INTERRUPTED or DONE).

Test hooks (CAE_RECLAIM_TEST_ROOT, CAE_RECLAIM_TEST_LSOF) are honored only when the interpreter is NOT isolated. The allowlisted
argv is `/usr/bin/python3 -I <this script>`, so it never honors them, whatever the environment says."""
import json, os, pwd, shutil, signal, subprocess, sys, time

LSOF = '/usr/sbin/lsof'
SETTLE_S = 5
EXIT = {'DONE': 0, 'REFUSED': 2, 'FAILED': 5, 'INTERRUPTED': 6}


class Interrupted(BaseException):
    """SIGTERM or SIGINT arrived."""


class Refused(Exception):
    pass


def resolve_paths(environ, isolated):
    """(home, target, path, out_dir). The account database decides the home; the test root applies only outside isolated mode."""
    root = environ.get('CAE_RECLAIM_TEST_ROOT')
    testing = bool(root) and not isolated and os.path.isabs(root)
    home = root if testing else pwd.getpwuid(os.getuid()).pw_dir
    target = os.path.join(home, '.cargo/shared-target')
    return (home, target, os.path.join(target, 'debug/incremental'),
            os.path.join(home, '.cache/coding-agent-environment/reclaim'), testing)


def free_kb():
    return int(subprocess.run(['/bin/df', '-k', '/System/Volumes/Data'], capture_output=True, text=True, timeout=30).stdout.split('\n')[1].split()[3])


def open_paths(target, lsof):
    """[(path, process name)] for every path at or under `target` that some process has open. Raises Refused on any failure of the check:
    a missing binary, a timeout, an exception, or a non-zero exit (lsof's documented "nothing found" is exit 1 with empty stdout and empty
    stderr). Only the process name (lsof's `c` field) is kept, never a command line."""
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
    found, comm = set(), '?'
    for line in done.stdout.splitlines():
        if line.startswith('p'):
            comm = '?'
        elif line.startswith('c'):
            comm = line[1:][:64]
        elif line.startswith('n') and (line[1:] == target or line[1:].startswith(target + '/')):
            found.add((line[1:], comm))
    return sorted(found)


def is_consumer(path, target):
    """True when an open `path` can be using the incremental cache: the deletion target itself, a Cargo build lock anywhere under the
    target (a build is running), or the build bookkeeping a running build writes (debug/.fingerprint, debug/build). Other open paths, such
    as the proc-macro dylibs a language server maps from debug/deps, do not read the incremental directory, and deleting it leaves them
    untouched, so they do not block."""
    rel = os.path.relpath(path, target)
    parts = rel.split(os.sep)
    return (os.path.basename(path) == '.cargo-lock' or parts[:2] in (['debug', 'incremental'], ['debug', '.fingerprint'], ['debug', 'build']))


def summarize(opened, target):
    """{'by_subdir': {first two path components: count}, 'process_names': sorted names}: counts and names only, no paths or command lines."""
    counts = {}
    for path, _ in opened:
        key = '/'.join(os.path.relpath(path, target).split(os.sep)[:2])
        counts[key] = counts.get(key, 0) + 1
    return {'by_subdir': dict(sorted(counts.items())), 'process_names': sorted({comm for _, comm in opened})}


def _rmtree(path):
    shutil.rmtree(path)


def reclaim(environ=None, isolated=None):
    """Run once; returns (exit code, evidence record). Always writes the evidence file when the directory is writable."""
    environ = os.environ if environ is None else environ
    isolated = bool(sys.flags.isolated) if isolated is None else isolated
    home, target, path, out_dir, testing = resolve_paths(environ, isolated)
    lsof = environ.get('CAE_RECLAIM_TEST_LSOF', LSOF) if testing else LSOF
    stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
    rec = {'path': path, 'started': time.strftime('%FT%TZ', time.gmtime()), 'result': 'FAILED', 'reason': 'not finished'}
    deleted_started = False
    try:
        try:
            for check in (target, path):
                try:
                    info = os.lstat(check)
                except OSError as exc:
                    raise Refused('cannot stat %s: %s' % (check, type(exc).__name__))
                if os.path.islink(check) or not os.path.isdir(check) or os.path.realpath(check) != check:
                    raise Refused('path is not the exact real directory: %s' % check)
                if info.st_uid != os.getuid():
                    raise Refused('path is not owned by the current user: %s' % check)
            opened = open_paths(target, lsof)
            rec['open_elsewhere'] = summarize([o for o in opened if not is_consumer(o[0], target)], target)
            consumers = [o for o in opened if is_consumer(o[0], target)]
            if consumers:
                rec['consumer_sample'] = sorted({os.path.relpath(p, target) for p, _ in consumers})[:5]
                rec['consumer_process_names'] = sorted({c for _, c in consumers})
                raise Refused('%d open path(s) use the incremental cache or a running build' % len(consumers))
            rec['free_before_kb'] = free_kb()
            try:
                rec['du_before_kb'] = int(subprocess.run(['/usr/bin/du', '-sk', path], capture_output=True, text=True, timeout=600).stdout.split()[0])
            except Exception as exc:   # informational only: the deletion does not depend on it
                rec['du_error'] = type(exc).__name__
            deleted_started = True
            _rmtree(path)
            rec.update(result='DONE', reason='deleted')
        except Refused as exc:
            rec.update(result='REFUSED', reason=str(exc))
        except Interrupted:
            rec.update(result='INTERRUPTED', reason='SIGTERM or SIGINT' + ('; the deletion may be partial' if deleted_started else ''))
        except Exception as exc:
            rec.update(result='FAILED', reason='%s: %s' % (type(exc).__name__, exc))
        if deleted_started:
            try:
                os.makedirs(path, exist_ok=True)   # cargo recreates it anyway; keep the directory present, also after a partial deletion
            except OSError as exc:
                rec['recreate_error'] = type(exc).__name__
            if rec['result'] == 'DONE':
                time.sleep(SETTLE_S)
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
        with open(os.path.join(out_dir, 'evidence-%s.json' % stamp), 'w') as handle:
            json.dump(rec, handle, indent=1)
    except Exception as exc:
        rec['evidence_error'] = type(exc).__name__
    return EXIT[rec['result']], rec


def main():
    def stop(signum, frame):
        raise Interrupted()
    try:
        for name in (signal.SIGTERM, signal.SIGINT):
            signal.signal(name, stop)
    except ValueError:
        pass
    code, rec = reclaim()
    print(json.dumps(rec))
    sys.exit(code)


if __name__ == '__main__':
    main()
