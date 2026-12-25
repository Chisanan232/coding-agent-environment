#!/usr/bin/env python3
"""Bounded reclaim of whole per-ticket-worktree Cargo `target/` directories (HORO-2959).

  target-reclaim.py plan   [--root DIR] [--min-idle-hours H] [--exclude NAME ...] [--exclude-file F] [--allow-squash --pr-proof F]
  target-reclaim.py apply  --authorization-id ID --cap-gib G [--target-free-gib G] [plan options]
  target-reclaim.py status --authorization-id ID

Scope is regenerable build output only: the directory named `target` that sits directly in a git worktree root under --root.
Never the shared target, never `.cargo/private-target-*`, never a `.ca-keep` target, never a symlink, never anything whose
path (below and including the root's own name) looks like evidence/qa/release/credential, never outside --root. Repositories that
squash-merge (path matches --squash-pattern) are refused unless --allow-squash is given with --pr-proof naming a MERGED state at the
exact current HEAD, because ancestry proves nothing there.

Every entry is revalidated immediately before its deletion and every check fails closed (timeout, unreadable queue, scan error).
Deletion is `cargo clean --manifest-path <wt>/Cargo.toml --target-dir <wt>/target`, never rm -rf.

`apply` needs an owner-written authorization marker `target-reclaim-consumed-<id>.json` ({"authorization_id", "cap_gib", "started"})
next to the ledger; without it nothing is deleted. The marker's cap is authoritative and --cap-gib must equal it. The append-only
ledger `target-reclaim-<id>.jsonl` (0600, dir 0700, flock + fsync) records a `reserved` charge BEFORE deleting and finalizes it to
max(estimate, measured free-space delta) afterwards; a crashed run leaves its reservation counted in full. A whole directory is never
partially deleted, so an entry larger than the remaining cap is skipped. Nothing here runs automatically.

All process, clock, uid and free-space access goes through `Runner`; tests inject a subclass through main(argv, runner=...). There is
no environment-variable test hook, so the command line never honors one. Output is JSON lines and carries no secrets or command lines."""
import argparse
import contextlib
import datetime
import fcntl
import json
import math
import os
import re
import stat
import subprocess
import sys
import time
import calendar
import tomllib

GIB = 2 ** 30
MIN_REMAINING = GIB
FREE_DROP_LIMIT = 2 * GIB
TERMINAL_QUEUE = ('RELEASED', 'CANCELLED', 'EXPIRED')
BASE_REFS = ('origin/main', 'origin/master', 'remote/main', 'remote/master')
PROTECTED_RE = re.compile(r'evidence|release|credential|(^|[-_.])qa([-_.]|$)', re.I)
SHARED_NAMES = ('.cargo', 'shared-target')
ALLOWED_TOP = ('debug', 'doc', 'tmp', '.rustc_info.json', '.rustdoc_fingerprint.json', 'CACHEDIR.TAG', '.fingerprint', '.future-incompat-report.json', '.metadata_never_index')
MIN_IDLE_FLOOR = 24.0
DEFAULT_SQUASH_PATTERN = r'agent-assembly|aasm'
SKIP_DIRS = ('target', '.git', 'node_modules', '.venv')
DATA_VOLUME = '/System/Volumes/Data'
ADMISSION = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'disk-admission.py')
DEFAULT_CARGO = '~/.cargo/bin/cargo'
DEFAULT_TOOLCHAIN = 'stable'
DEFAULT_ROOT = '~/Bryant-Developments'
DEFAULT_LEDGER_DIR = '~/.cache/coding-agent-environment/reclaim'
ID_RE = re.compile(r'^[A-Za-z0-9._-]{1,64}$')


class RunError(Exception):
    """A command timed out or could not start; callers treat it as 'unknown' and fail closed."""


class Refused(Exception):
    pass


class Runner:
    @staticmethod
    def child_env(environ, scrub):
        """git must not refresh the index mtime we use as the idle clock; a build clean must not inherit cargo/rustc configuration."""
        env = {k: v for k, v in environ.items()
               if not (scrub and (k.startswith('CARGO_') or k.startswith('RUSTC') or k in ('RUSTFLAGS', 'RUSTDOCFLAGS', 'RUSTUP_TOOLCHAIN')))}
        env['GIT_OPTIONAL_LOCKS'] = '0'
        return env

    def run(self, argv, timeout, cwd=None, scrub_env=False, env_extra=None):
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, cwd=cwd,
                               env=dict(self.child_env(os.environ, scrub_env), **(env_extra or {})))
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise RunError(type(exc).__name__)
        return r.returncode, r.stdout, r.stderr

    def free_bytes(self):
        rc, out, _ = self.run(['/bin/df', '-kP', DATA_VOLUME], 30)
        try:
            if rc != 0:
                raise ValueError
            return int(out.strip().split('\n')[1].split()[3]) * 1024
        except (ValueError, IndexError):
            raise RunError('df')

    def device(self, path):
        return os.stat(path).st_dev

    def now(self):
        return time.time()

    def uid(self):
        return os.getuid()

    def sleep(self, seconds):
        time.sleep(seconds)


def emit(rec):
    print(json.dumps(rec, sort_keys=True), flush=True)


def iso(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def within(path, parent):
    return path == parent or path.startswith(parent.rstrip(os.sep) + os.sep)


# ---------------------------------------------------------------- ledger
class Ledger:
    def __init__(self, directory, auth_id, cap_bytes, runner):
        self.dir = directory
        self.id = auth_id
        self.cap = cap_bytes
        self.runner = runner
        self.path = os.path.join(directory, 'target-reclaim-%s.jsonl' % auth_id)
        self.fd = None

    @staticmethod
    def check_dir(directory, create):
        if create:
            os.makedirs(directory, mode=0o700, exist_ok=True)
        st = os.lstat(directory)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise Refused('ledger-dir-unsafe')

    def open(self):
        self.check_dir(self.dir, True)
        self.fd = os.open(self.path, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with self._lock():
            records = self._read(repair=True)
            if not records:
                self._append({'kind': 'opened', 'authorization_id': self.id, 'cap_bytes': self.cap})
            elif records[0].get('kind') != 'opened' or records[0].get('cap_bytes') != self.cap:
                raise Refused('cap-mismatch')

    @contextlib.contextmanager
    def _lock(self):
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(self.fd, fcntl.LOCK_UN)

    def _read(self, repair=False):
        """A torn trailing line (a crash mid-append) is ignored, and cut off when `repair`; it never preceded a deletion because a
        reservation is fsynced before cargo clean. Unparsable content anywhere else refuses the run."""
        data = b''
        off = 0
        while True:
            chunk = os.pread(self.fd, 1 << 20, off)
            if not chunk:
                break
            data += chunk
            off += len(chunk)
        lines = data.split(b'\n')
        tail = lines.pop()  # empty when the file ends with a newline
        try:
            records = [json.loads(line) for line in lines if line.strip()]
            if not all(isinstance(r, dict) for r in records):
                raise ValueError('record')
            if tail.strip():
                try:
                    parsed = json.loads(tail)
                    if not isinstance(parsed, dict):
                        raise Refused('ledger-corrupt')
                    records.append(parsed)
                    if repair:
                        os.write(self.fd, b'\n')
                except ValueError:
                    if repair:
                        os.ftruncate(self.fd, len(data) - len(tail))
                    return records
            return records
        except ValueError:
            raise Refused('ledger-corrupt')

    def _append(self, rec):
        rec = dict(rec, at=iso(self.runner.now()))
        os.write(self.fd, (json.dumps(rec, sort_keys=True) + '\n').encode())
        os.fsync(self.fd)

    @staticmethod
    def totals(records):
        reserved, final = {}, {}
        for r in records:
            if r.get('kind') == 'reserved':
                reserved[r['rid']] = r['bytes']
            elif r.get('kind') == 'final':
                final[r['rid']] = r['bytes']
        used = sum(final.get(rid, b) for rid, b in reserved.items())
        open_bytes = sum(b for rid, b in reserved.items() if rid not in final)
        return {'used_bytes': used, 'open_reserved_bytes': open_bytes, 'finalized_bytes': sum(final.get(rid, 0) for rid in reserved if rid in final),
                'reservations': len(reserved)}

    def remaining(self):
        with self._lock():
            return self.cap - self.totals(self._read())['used_bytes']

    def reserve(self, path, est):
        """Durably charge min(est, remaining) before any deletion; None when the whole directory does not fit."""
        with self._lock():
            records = self._read()
            remaining = self.cap - self.totals(records)['used_bytes']
            if remaining < MIN_REMAINING or est > remaining:
                return None
            rid = 'r%d' % (sum(1 for r in records if r.get('kind') == 'reserved') + 1)
            self._append({'kind': 'reserved', 'rid': rid, 'path': path, 'bytes': min(est, remaining)})
            return rid

    def finalize(self, rid, charged, detail):
        with self._lock():
            self._append(dict(detail, kind='final', rid=rid, bytes=charged))

    def note(self, rec):
        with self._lock():
            self._append(rec)

    def summary(self):
        with self._lock():
            t = self.totals(self._read())
        t['cap_bytes'] = self.cap
        t['remaining_bytes'] = self.cap - t['used_bytes']
        return t


UNSAFE_PATH_RE = re.compile(r'["\\{}\s\x00-\x1f\x7f]')
TOOLCHAIN_MAX = 65536


def toml_string(path):
    """The path as a TOML basic string, or None when it does not round-trip exactly (never splice a raw path into a --config value)."""
    encoded = json.dumps(path)
    try:
        return encoded if tomllib.loads('v=' + encoded)['v'] == path else None
    except (tomllib.TOMLDecodeError, KeyError):
        return None


def toolchain_problem(wt):
    """Inspect worktree-controlled rust-toolchain files without ever blocking on them or following links."""
    for name in ('rust-toolchain.toml', 'rust-toolchain'):
        try:
            fd = os.open(os.path.join(wt, name), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            continue
        except OSError:
            return 'unsafe-toolchain-file'
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > TOOLCHAIN_MAX:
                return 'unsafe-toolchain-file'
            data = os.read(fd, TOOLCHAIN_MAX + 1).decode('utf-8', 'replace')
        finally:
            os.close(fd)
        try:
            doc = tomllib.loads(data)
        except tomllib.TOMLDecodeError:
            if name == 'rust-toolchain.toml':
                return 'unsafe-toolchain-file'
            continue  # legacy plain-text channel file
        table = doc.get('toolchain')
        if isinstance(table, dict) and 'path' in table:
            return 'toolchain-path-override'
    return None


def finite_positive(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x > 0


NOTICE_WINDOW_S = 7 * 86400   # a marker this close to its deadline is "expiring": the renewal decision is due


def _marker_doc(directory, auth_id):
    """Load and validate the owner-written marker file. Returns (doc, cap, expires_epoch, root); raises Refused with the precise reason."""
    path = os.path.join(directory, 'target-reclaim-consumed-%s.json' % auth_id)
    try:
        st = os.lstat(path)
    except OSError:
        raise Refused('authorization-marker-missing')
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o022:
        raise Refused('authorization-marker-unsafe')
    try:
        with open(path) as f:
            m = json.load(f)
        cap = m['cap_gib']
        expires = calendar.timegm(time.strptime(m['expires'], '%Y-%m-%dT%H:%M:%SZ'))
        marker_root = os.path.realpath(os.path.expanduser(m['root']))
    except (OSError, ValueError, KeyError, TypeError):
        raise Refused('authorization-marker-invalid')
    if (m.get('authorization_id') != auth_id or not m.get('started') or not finite_positive(cap)
            or not isinstance(m.get('allow_release'), bool)
            or ('min_idle_hours' in m and not finite_positive(m['min_idle_hours']))):
        raise Refused('authorization-marker-invalid')
    return m, cap, expires, marker_root


def read_marker(directory, auth_id, cap_gib, root, runner):
    """Validate the owner-written marker. It is an honor-system gate: any process with this uid can write one."""
    m, cap, expires, marker_root = _marker_doc(directory, auth_id)
    if marker_root != root:
        raise Refused('root-differs-from-marker')
    if expires <= runner.now():
        raise Refused('authorization-expired')
    if abs(cap - cap_gib) > 1e-9:
        raise Refused('cap-differs-from-marker')
    return {'cap_bytes': int(cap * GIB), 'allow_release': m['allow_release'], 'min_idle_hours': max(MIN_IDLE_FLOOR, float(m.get('min_idle_hours', 0)))}


def marker_status(directory, auth_id, now):
    """Read-only state of the marker for `status` and observers; it never writes, renews or extends anything. `state` is one of absent, unsafe,
    invalid, valid, expiring (within NOTICE_WINDOW_S of the deadline) or expired. This is the marker's own deadline, distinct from the script allowlist."""
    try:
        m, cap, expires, root = _marker_doc(directory, auth_id)
    except Refused as why:
        reason = str(why)
        return {'state': {'authorization-marker-missing': 'absent', 'authorization-marker-unsafe': 'unsafe'}.get(reason, 'invalid'), 'reason': reason}
    remaining = expires - int(now)
    state = 'expired' if remaining <= 0 else 'expiring' if remaining <= NOTICE_WINDOW_S else 'valid'
    out = {'state': state, 'expires': m['expires'], 'remaining_s': remaining, 'started': m['started'], 'cap_gib': cap, 'root': root,
           'allow_release': m['allow_release'], 'min_idle_hours': float(m.get('min_idle_hours', 0)), 'notice_window_s': NOTICE_WINDOW_S}
    if state != 'valid':
        scope = 'cap %g GiB, root %s, allow_release %s, min_idle_hours %g' % (cap, root, str(m['allow_release']).lower(), float(m.get('min_idle_hours', 0)))
        ask = ('an owner-written marker with a new authorization id (same scope: %s) under the standing directive; this tool never writes, renews or extends a marker'
               % scope)
        if state == 'expiring':
            out['renewal'] = ('renewal decision needed before %s: %s. The existing scope stays valid until that deadline; `apply` will refuse with authorization-expired '
                              'at and after it. `plan`, builds, admission and all other work are unaffected' % (m['expires'], ask))
        else:
            out['renewal'] = ('renewal decision needed (expired at %s): %s. Until a renewed marker exists `apply` refuses with authorization-expired; `plan`, builds, '
                              'admission and all other work are unaffected' % (m['expires'], ask))
    return out


# ---------------------------------------------------------------- discovery and eligibility
def discover(root, max_depth):
    """Yield (worktree, target) for every `target` directly inside a directory that has a `.git`."""
    stack = [(root, 0)]
    while stack:
        d, depth = stack.pop()
        try:
            entries = {e.name: e for e in os.scandir(d)}
        except OSError:
            continue
        if '.git' in entries and 'target' in entries:
            yield d, os.path.join(d, 'target')
        if depth >= max_depth:
            continue
        for name, e in sorted(entries.items()):
            if name not in SKIP_DIRS and e.is_dir(follow_symlinks=False):
                stack.append((e.path, depth + 1))


class Checker:
    def __init__(self, runner, a, release_ok=False, min_idle_floor=MIN_IDLE_FLOOR):
        self.r = runner
        self.root = os.path.realpath(os.path.expanduser(a.root))
        self.raw_root = os.path.abspath(os.path.expanduser(a.root))  # a process may have been started through a symlinked spelling of the root
        if len([c for c in self.root.split(os.sep) if c]) < 3 or self.root == os.path.realpath(os.path.expanduser('~')):
            raise Refused('root-too-broad')
        if not finite_positive(a.min_idle_hours) or a.min_idle_hours < min_idle_floor:
            raise Refused('min-idle-below-floor')
        self.min_idle = a.min_idle_hours
        self.release_ok = release_ok
        self.exclude = set(a.exclude or [])
        if a.exclude_file:
            with open(a.exclude_file) as f:
                self.exclude |= {x.strip() for x in f if x.strip() and not x.startswith('#')}
        try:
            self.squash = re.compile(a.squash_pattern, re.I)
        except re.error:
            raise Refused('invalid-squash-pattern')
        if not a.squash_pattern.strip() or self.squash.search(''):
            raise Refused('invalid-squash-pattern')
        self.allow_squash = a.allow_squash
        self.allow_main = a.allow_main_checkout
        self.proof = {}
        if a.pr_proof:
            with open(a.pr_proof) as f:
                self.proof = {os.path.realpath(k): v for k, v in json.load(f).items()}
        self.timeouts = {'git': 60, 'find': a.find_timeout, 'lsof': a.lsof_timeout, 'ps': 30, 'queue': 60}

    def git(self, wt, *args):
        return self.r.run(['git', '--no-optional-locks', '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null', '-C', wt] + list(args), self.timeouts['git'])

    def queued(self):
        rc, out, _ = self.r.run([sys.executable, ADMISSION, 'queue', 'status', '--json'], self.timeouts['queue'])
        if rc != 0:
            raise RunError('queue')
        try:
            live = [e for e in json.loads(out)['entries'] if e.get('state') not in TERMINAL_QUEUE]
            if not all(isinstance(e.get('worktree'), str) and e['worktree'].startswith('/') for e in live):
                raise ValueError('worktree')
            return [os.path.realpath(e['worktree']) for e in live]
        except (ValueError, KeyError, TypeError, AttributeError):
            raise RunError('queue-parse')

    def spellings(self, real_wt):
        forms = {real_wt}
        if within(real_wt, self.root):
            forms.add(self.raw_root + real_wt[len(self.root):])
        return forms

    def build_running(self, real_wt):
        """True when a cargo/rustc process has its cwd in the worktree, or any other process's command line names it, under either its
        resolved or its unresolved spelling (path boundary: `fornax-x` never matches `fornax`). This process and its ancestors are ignored;
        anything else naming the worktree (an editor, `claude --add-dir`) makes the entry skip conservatively."""
        forms = self.spellings(real_wt)
        rc, out, err = self.r.run(['/usr/sbin/lsof', '-w', '-a', '-d', 'cwd', '-c', 'cargo', '-c', 'rustc', '-Fpn'], self.timeouts['lsof'])
        if rc not in (0, 1) or (rc == 1 and err.strip()):
            raise RunError('lsof-cwd')
        for line in out.splitlines():
            if line.startswith('n') and any(within(os.path.realpath(line[1:]), f) or within(line[1:], f) for f in forms):
                return True
        rc, out, _ = self.r.run(['ps', '-axo', 'pid=,ppid=,command='], self.timeouts['ps'])
        if rc != 0:
            raise RunError('ps')
        rows, parent = [], {}
        for line in out.splitlines():
            parts = line.split(None, 2)
            if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
                rows.append((int(parts[0]), parts[2]))
                parent[int(parts[0])] = int(parts[1])
        mine, pid = set(), os.getpid()
        while pid and pid not in mine:
            mine.add(pid)
            pid = parent.get(pid, 0)
        named = re.compile('(?:%s)(?=/|\\s|$|[:,;=\'"])' % '|'.join(re.escape(f) for f in sorted(forms)))
        return any(pid not in mine and named.search(cmd) for pid, cmd in rows)

    def identity(self, wt, target):
        """Path identity shared by check and recheck: (reason, real_wt, real_t)."""
        if os.path.islink(wt) or os.path.islink(target) or not os.path.isdir(target):
            return 'symlink-or-missing', None, None
        real_wt, real_t = os.path.realpath(wt), os.path.realpath(target)
        if real_t != os.path.join(real_wt, 'target') or real_wt != os.path.abspath(wt):
            return 'symlink-or-missing', None, None
        if UNSAFE_PATH_RE.search(real_wt) or UNSAFE_PATH_RE.search(real_t):
            return 'unsafe-path', None, None
        if not within(real_t, self.root) or real_t == self.root:
            return 'outside-root', None, None
        if self.r.device(real_t) != self.r.device(DATA_VOLUME):
            return 'other-device', None, None
        return None, real_wt, real_t

    @staticmethod
    def cachedir_ok(real_t):
        tag = os.path.join(real_t, 'CACHEDIR.TAG')  # cargo clean refuses a target without it; skip instead of failing the whole run
        if os.path.islink(tag) or not os.path.isfile(tag):
            return False
        with open(tag, errors='replace') as f:
            return f.read(64).startswith('Signature: 8a477f597d28d172789f06886806bc55')

    def check(self, wt, target):
        """Return (reason, detail). reason None means eligible; detail carries idle_hours."""
        r = self.r
        try:
            reason, real_wt, real_t = self.identity(wt, target)
            if reason:
                return reason, {}
            parts = os.path.relpath(real_t, os.path.dirname(self.root)).split(os.sep)
            if any(p in SHARED_NAMES or p.startswith('private-target') for p in parts):
                return 'shared-target', {}
            if any(PROTECTED_RE.search(p) for p in parts):
                return 'protected-name', {}
            if os.path.basename(real_wt) in self.exclude:
                return 'excluded-by-owner', {}
            if os.path.exists(os.path.join(real_t, '.ca-keep')):
                return 'keep-marker', {}
            if os.lstat(real_t).st_uid != r.uid():
                return 'foreign-owner', {}
            if not self.release_ok:
                if self.contents_problem(real_t):
                    return 'contains-release-or-evidence', {}
            if not self.cachedir_ok(real_t):
                return 'no-cachedir-tag', {}
            if not os.path.isfile(os.path.join(real_wt, 'Cargo.toml')):
                return 'no-manifest', {}
            if not self.allow_main and not os.path.isfile(os.path.join(real_wt, '.git')):
                return 'main-checkout', {}
            problem = toolchain_problem(real_wt)
            if problem:
                return problem, {}
            rc, top, _ = self.git(real_wt, 'rev-parse', '--show-toplevel')
            if rc != 0 or os.path.realpath(top.strip()) != real_wt:
                return 'not-worktree-root', {}
            rc, gd, _ = self.git(real_wt, 'rev-parse', '--absolute-git-dir')
            if rc != 0:
                return 'git-error', {}
            ages = [r.now() - os.stat(os.path.join(gd.strip(), f)).st_mtime for f in ('HEAD', 'index') if os.path.exists(os.path.join(gd.strip(), f))]
            if not ages:
                return 'git-error', {}
            idle = min(ages) / 3600  # before any command that could touch the index
            detail = {'idle_hours': round(idle, 1)}
            if idle < self.min_idle:
                return 'git-active', detail
            rc, head, _ = self.git(real_wt, 'rev-parse', 'HEAD')
            if rc != 0:
                return 'git-error', detail
            if any(self.squash.search(p) for p in parts):
                p = self.proof.get(real_wt) if self.allow_squash else None
                if not (isinstance(p, dict) and p.get('state') == 'MERGED' and p.get('head_sha') == head.strip()):
                    return 'squash-repo-no-proof', detail
            else:
                bases = [b for b in BASE_REFS if self.git(real_wt, 'rev-parse', '--verify', '-q', b)[0] == 0]
                if not bases:
                    return 'no-base-ref', detail
                if not any(self.git(real_wt, 'merge-base', '--is-ancestor', 'HEAD', b)[0] == 0 for b in bases):
                    return 'not-merged', detail
            rc, status, _ = self.git(real_wt, 'status', '--porcelain', '--untracked-files=no')
            if rc != 0:
                return 'git-error', detail
            if status.strip():
                return 'dirty', detail
            if any(self.match_queue(q, real_wt) for q in self.queued()):
                return 'queued-dependency', detail
            rc, out, _ = r.run(['find', real_t, '-type', 'f', '-mmin', '-%d' % max(1, int(self.min_idle * 60)), '-print', '-quit'], self.timeouts['find'])
            if rc != 0:
                return 'scan-error', detail
            if out.strip():
                return 'recent-write', detail
            rc, out, err = r.run(['/usr/sbin/lsof', '-w', '+D', real_t], self.timeouts['lsof'])
            if rc not in (0, 1) or (rc == 1 and err.strip()):
                return 'scan-error', detail
            if out.strip():
                return 'open-handle', detail
            if self.build_running(real_wt):
                return 'build-running', detail
            return None, detail
        except RunError as exc:
            return 'scan-error' if str(exc) != 'queue' and str(exc) != 'queue-parse' else 'queue-unreadable', {}
        except OSError:
            return 'scan-error', {}

    def contents_problem(self, real_t):
        if self.release_ok:
            return None
        if any(n not in ALLOWED_TOP and not n.startswith('flycheck') for n in os.listdir(real_t)):
            return 'contains-release-or-evidence'
        return None

    def tracked_dirty(self, real_wt):
        rc, status, _ = self.git(real_wt, 'status', '--porcelain', '--untracked-files=no')
        if rc != 0:
            raise RunError('git-status')
        return bool(status.strip())

    def recent_write(self, real_t):
        rc, out, _ = self.r.run(['find', real_t, '-type', 'f', '-mmin', '-%d' % max(1, int(self.min_idle * 60)), '-print', '-quit'], self.timeouts['find'])
        if rc != 0:
            raise RunError('find')
        return bool(out.strip())

    def recheck(self, wt, target):
        """The deterministic and liveness checks repeated immediately before deletion: (reason or None, real_wt, real_t). The resolved
        paths are what cargo clean receives."""
        try:
            reason, real_wt, real_t = self.identity(wt, target)
            if reason:
                return reason, None, None
            checks = (
                lambda: 'queued-dependency' if any(self.match_queue(q, real_wt) for q in self.queued()) else None,
                lambda: 'keep-marker' if os.path.exists(os.path.join(real_t, '.ca-keep')) else None,
                lambda: 'contains-release-or-evidence' if self.contents_problem(real_t) else None,
                lambda: None if self.cachedir_ok(real_t) else 'no-cachedir-tag',
                lambda: 'dirty' if self.tracked_dirty(real_wt) else None,
                lambda: 'recent-write' if self.recent_write(real_t) else None,
                lambda: self.open_handle(real_t),
                lambda: 'build-running' if self.build_running(real_wt) else None)
            for check in checks:
                reason = check()
                if reason:
                    return reason, None, None
            reason, again_wt, again_t = self.identity(wt, target)  # the slow scans above must not have raced a path swap
            if reason or (again_wt, again_t) != (real_wt, real_t):
                return reason or 'symlink-or-missing', None, None
            return None, real_wt, real_t
        except RunError as exc:
            return ('queue-unreadable' if str(exc).startswith('queue') else 'scan-error'), None, None
        except OSError:
            return 'scan-error', None, None

    def open_handle(self, real_t):
        rc, out, err = self.r.run(['/usr/sbin/lsof', '-w', '+D', real_t], self.timeouts['lsof'])
        if rc not in (0, 1) or (rc == 1 and err.strip()):
            raise RunError('lsof')
        return 'open-handle' if out.strip() else None

    @staticmethod
    def match_queue(q, real_wt):
        return within(real_wt, q) or within(q, real_wt)

    def size(self, target, timeout):
        try:
            rc, out, _ = self.r.run(['du', '-sk', target], timeout)
            return int(out.split()[0]) * 1024 if rc == 0 else None
        except (RunError, ValueError, IndexError):
            return None


# ---------------------------------------------------------------- commands
def candidates(chk, a):
    found = list(discover(chk.root, a.max_depth))
    found.sort(key=lambda c: os.lstat(c[1]).st_mtime if os.path.lexists(c[1]) else 0)  # oldest build output first
    return found


def cmd_plan(a, runner):
    chk = Checker(runner, a, release_ok=a.include_release)
    total = n = 0
    for wt, target in candidates(chk, a):
        reason, detail = chk.check(wt, target)
        if reason:
            emit(dict(detail, kind='skip', path=target, reason=reason))
            continue
        est = chk.size(target, a.du_timeout)
        if est is None:
            emit(dict(detail, kind='skip', path=target, reason='size-unknown'))
            continue
        total += est
        n += 1
        emit(dict(detail, kind='entry', path=target, wt=wt, est_bytes=est, action='would-delete', release_needs_marker=a.include_release))
    emit({'kind': 'summary', 'command': 'plan', 'entries': n, 'est_bytes': total, 'deleted': 0})
    return 0


def trusted_cargo(path):
    """An absolute cargo executable owned by root or this user and not writable by others; never looked up on PATH."""
    path = os.path.expanduser(path)
    if not os.path.isabs(path):
        raise Refused('cargo-untrusted')
    try:
        real = os.path.realpath(path)
        st = os.stat(real)
    except OSError:
        raise Refused('cargo-untrusted')
    if not stat.S_ISREG(st.st_mode) or not os.access(real, os.X_OK) or st.st_uid not in (0, os.getuid()) or st.st_mode & 0o022:
        raise Refused('cargo-untrusted')
    return path


def still_present(target):
    """An empty leftover directory counts as removed; any doubt counts as present."""
    if not os.path.lexists(target):
        return False
    try:
        return not (os.path.isdir(target) and not os.path.islink(target) and not os.listdir(target))
    except OSError:
        return True


def clean_argv(cargo, wt, target, build_dir):
    return [cargo, 'clean', '--manifest-path', os.path.join(wt, 'Cargo.toml'), '--target-dir', target, '--config', 'build.build-dir=' + build_dir]


def skip(ledger, target, reason, detail=None):
    ledger.note({'kind': 'skipped', 'path': target, 'reason': reason})
    emit(dict(detail or {}, kind='skip', path=target, reason=reason))


def cmd_apply(a, runner):
    if not ID_RE.match(a.authorization_id):
        raise Refused('bad-authorization-id')
    directory = os.path.expanduser(a.ledger_dir)
    Ledger.check_dir(directory, True)
    if not finite_positive(a.cap_gib) or (a.target_free_gib is not None and not finite_positive(a.target_free_gib)):
        raise Refused('invalid-number')
    root = os.path.realpath(os.path.expanduser(a.root))
    try:
        if runner.device(root) != runner.device(DATA_VOLUME):
            raise Refused('root-on-other-device')
    except OSError:
        raise Refused('root-device-unknown')
    marker = read_marker(directory, a.authorization_id, a.cap_gib, os.path.realpath(os.path.expanduser(a.root)), runner)
    cargo = trusted_cargo(a.cargo)
    if not re.match(r'^[A-Za-z0-9._-]{1,64}$', a.toolchain):
        raise Refused('invalid-toolchain')
    ledger = Ledger(directory, a.authorization_id, marker['cap_bytes'], runner)
    run_lock = os.open(os.path.join(directory, 'target-reclaim-%s.lock' % a.authorization_id), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(run_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(run_lock)
        raise Refused('another-apply-running')
    try:
        return _apply_locked(a, runner, ledger, marker, cargo)
    finally:
        os.close(run_lock)
        if ledger.fd is not None:
            os.close(ledger.fd)


def _apply_locked(a, runner, ledger, marker, cargo):
    ledger.open()
    if ledger.remaining() < MIN_REMAINING:
        raise Refused('remaining-below-1gib')
    chk = Checker(runner, a, release_ok=a.include_release and marker['allow_release'], min_idle_floor=marker['min_idle_hours'])
    stopped, deleted, freed = None, 0, 0
    for wt, target in candidates(chk, a):
        try:
            free_before = runner.free_bytes()
        except RunError:
            stopped = 'free-space-unreadable'
            break
        if a.target_free_gib is not None and free_before >= a.target_free_gib * GIB:
            stopped = 'target-free-reached'
            break
        if ledger.remaining() < MIN_REMAINING:
            stopped = 'cap-reached'
            break
        est = chk.size(target, a.du_timeout)  # slow step first, so the liveness window below is as short as possible
        if est is None:
            skip(ledger, target, 'size-unknown')
            continue
        reason, detail = chk.check(wt, target)
        if reason:
            skip(ledger, target, reason, detail)
            continue
        rid = ledger.reserve(target, est)
        if rid is None:
            skip(ledger, target, 'exceeds-remaining-cap', {'est_bytes': est})
            continue
        reason, real_wt, real_t = chk.recheck(wt, target)  # immediately before cargo clean, after the reservation
        build_dir = toml_string(real_t) if reason is None else None
        if reason is None and not build_dir:
            reason = 'unsafe-path'
        if reason is None:
            try:
                free_before = runner.free_bytes()
            except RunError:
                reason = 'free-space-unreadable'
        if reason:
            ledger.finalize(rid, 0, {'path': target, 'released': True, 'reason': reason})
            skip(ledger, target, reason)
            continue
        try:
            # cwd is the ledger dir and the toolchain is pinned here, so a worktree's rust-toolchain, .cargo/config.toml or rustup
            # override cannot choose what runs. No --offline/--frozen: they add nothing to `cargo clean` and --frozen needs a lockfile.
            rc, _, err = runner.run(clean_argv(cargo, real_wt, real_t, build_dir),
                                    a.clean_timeout, cwd=ledger.dir, scrub_env=True, env_extra={'RUSTUP_TOOLCHAIN': a.toolchain})
        except RunError as exc:
            rc, err = -1, str(exc)
        runner.sleep(a.settle_seconds)
        try:
            free_after = runner.free_bytes()
        except RunError:
            free_after = free_before
        present = still_present(target)
        measured = max(0, free_after - free_before)
        # Conservative over-charge: the df delta may include other processes' frees, so it is capped at twice the estimate. The cap is an
        # honor-system same-uid limit, not a hard one.
        charged = max(est, min(measured, 2 * est))
        rec = {'path': target, 'rc': rc, 'est_bytes': est, 'measured_bytes': measured, 'free_before_bytes': free_before,
               'free_after_bytes': free_after, 'still_present': present}
        ledger.finalize(rid, charged, rec)
        emit(dict(rec, kind='deleted' if rc == 0 and not present else 'failed', charged_bytes=charged))
        if rc != 0 or present:
            stopped = 'deletion-failed'
            break
        deleted += 1
        freed += measured
        if free_after < free_before - FREE_DROP_LIMIT:
            stopped = 'free-space-inconsistent'
            break
    summary = dict(ledger.summary(), kind='summary', command='apply', deleted=deleted, measured_freed_bytes=freed, stopped=stopped or 'candidates-exhausted')
    emit(summary)
    return 1 if stopped in ('deletion-failed', 'free-space-inconsistent') else 0


def cmd_status(a, runner):
    if not ID_RE.match(a.authorization_id):
        raise Refused('bad-authorization-id')
    directory = os.path.expanduser(a.ledger_dir)
    marker = os.path.exists(os.path.join(directory, 'target-reclaim-consumed-%s.json' % a.authorization_id))
    marker_info = marker_status(directory, a.authorization_id, runner.now())
    path = os.path.join(directory, 'target-reclaim-%s.jsonl' % a.authorization_id)
    if not os.path.exists(path):
        emit({'kind': 'status', 'authorization_id': a.authorization_id, 'ledger_exists': False, 'marker_present': marker, 'marker': marker_info})
        return 0
    Ledger.check_dir(directory, False)
    ledger = Ledger(directory, a.authorization_id, 0, runner)
    ledger.fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW)
    with ledger._lock():
        records = ledger._read()
    t = Ledger.totals(records)
    cap = records[0].get('cap_bytes', 0) if records else 0
    emit(dict(t, kind='status', authorization_id=a.authorization_id, ledger_exists=True, marker_present=marker, marker=marker_info, cap_bytes=cap,
              remaining_bytes=cap - t['used_bytes'], skipped=sum(1 for r in records if r.get('kind') == 'skipped')))
    return 0


def parser():
    p = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = p.add_subparsers(dest='cmd', required=True)
    for name in ('plan', 'apply'):
        s = sub.add_parser(name)
        s.add_argument('--root', default=DEFAULT_ROOT)
        s.add_argument('--max-depth', type=int, default=4)
        s.add_argument('--min-idle-hours', type=float, default=72.0)
        s.add_argument('--exclude', action='append', help='worktree basename to skip (repeatable)')
        s.add_argument('--exclude-file')
        s.add_argument('--include-release', action='store_true', help='allow non-debug target contents; apply also needs allow_release in the marker')
        s.add_argument('--allow-squash', action='store_true')
        s.add_argument('--allow-main-checkout', action='store_true', help='also accept a repository root whose .git is a directory')
        s.add_argument('--pr-proof', help='JSON {worktree path: {"state": "MERGED", "head_sha": SHA}} for squash-merge repos')
        s.add_argument('--squash-pattern', default=DEFAULT_SQUASH_PATTERN)
        s.add_argument('--du-timeout', type=int, default=120)
        s.add_argument('--find-timeout', type=int, default=120)
        s.add_argument('--lsof-timeout', type=int, default=300)
    s = sub.choices['apply']
    s.add_argument('--authorization-id', required=True)
    s.add_argument('--cap-gib', type=float, required=True)
    s.add_argument('--target-free-gib', type=float)
    s.add_argument('--ledger-dir', default=DEFAULT_LEDGER_DIR)
    s.add_argument('--cargo', default=DEFAULT_CARGO, help='absolute path of the cargo to run (never PATH)')
    s.add_argument('--toolchain', default=DEFAULT_TOOLCHAIN, help='RUSTUP_TOOLCHAIN to pin; never inherited from the worktree')
    s.add_argument('--clean-timeout', type=int, default=1800)
    s.add_argument('--settle-seconds', type=float, default=3.0)
    s = sub.add_parser('status')
    s.add_argument('--authorization-id', required=True)
    s.add_argument('--ledger-dir', default=DEFAULT_LEDGER_DIR)
    return p


def main(argv=None, runner=None):
    a = parser().parse_args(argv)
    runner = runner or Runner()
    try:
        return {'plan': cmd_plan, 'apply': cmd_apply, 'status': cmd_status}[a.cmd](a, runner)
    except Refused as exc:
        emit({'kind': 'refused', 'reason': str(exc)})
        return 2
    except (RunError, ValueError, IndexError, KeyError, OSError) as exc:
        emit({'kind': 'error', 'reason': type(exc).__name__})
        return 2


if __name__ == '__main__':
    sys.exit(main())
