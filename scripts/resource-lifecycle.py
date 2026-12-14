#!/usr/bin/env python3
"""Shared development resource lifecycle (SPE-130): evidence-driven inventory, classification and bounded GC.

  resource-lifecycle.py inventory --self-session ID[,ID...] [--out DIR] [--consumers FILE] [--sessions-dir DIR]
  resource-lifecycle.py procs     --self-session ID[,ID...] [--min-cpu PCT] [--min-age-hours H] [--out DIR]
  resource-lifecycle.py verify    --manifest FILE
  resource-lifecycle.py apply     --manifest FILE --self-session ID [--ids a,b] [--dry-run]

Coordination layer only. It is NOT a cleanup engine of its own: Glomeris keeps discovery, policy and its typed
deletions; the SPE-109 adapter keeps admission and reservations. This tool adds what neither records: who owns a
directory, whether anything is using it right now, whether it holds unique evidence, and an exact-scope manifest.

`inventory` is read-only (it writes only its own report and manifests under --out, mode 0700/0600). Per resource it
records logical bytes, ALLOCATED bytes, the newest modification time, open handles and process working directories,
the owning session and product, the rebuild cost, and the protective markers found. Allocated bytes come from `du`
(block counts): APFS clones and shared blocks are counted once per path, so allocated is an UPPER BOUND on what a
deletion frees. The only reclaim number this tool reports is the measured change in filesystem free space.

Classes (age alone is never proof of inactivity):
  A  owned by this session (a `.ca-owner.json` receipt naming it), reproducible, no open handle, no protective
     marker, no escaping symlink. The only class `apply` deletes without an explicit id list.
  B  shared or foreign reproducible resources, and scratch of sessions that are no longer alive. Exact-scope manifest;
     `apply` deletes one only when named in --ids (the caller's host permission prompt is the ASK) and revalidation passes.
  C  unique evidence, credentials, source, active or unknown ownership, or anything that could not be fully checked.
     Never deleted.

Revalidation: `apply` re-measures and re-classifies each entry immediately before deleting it, compares the
recorded fingerprint, refuses a path whose real location moved or escaped its root, and deletes with the fd-based
symlink-safe remover. Any new handle, marker or fingerprint change skips the entry.
"""
import argparse
import datetime
import fcntl
import glob
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

HOME = Path.home()
OWNER_RECEIPT = '.ca-owner.json'
KEEP_MARKER = '.ca-keep'
CREDENTIAL = re.compile(r'(^\.env($|\.)|credential|secret|(^|[._-])token($|[._-])|auth\.json$|\.pem$|\.p12$|\.pfx$|'
                        r'id_(rsa|ed25519|ecdsa)|\.key$|\.keychain)', re.IGNORECASE)
EVIDENCE = re.compile(r'(^|[._-])(evidence|signoff|sign-off|attestation|receipt|qa-report|ledger|manifest)'
                      r'($|[._-])', re.IGNORECASE)
PRODUCTS = (('AASM', r'aaasm|aasm|agent-assembly'), ('Fornax', r'fornax|fornx'), ('NDA', r'(^|[-_./])nda([-_./]|$)'),
            ('Libra', r'libra|glomeris'), ('Circinus', r'circinus'), ('Octans', r'octans'), ('Ophiuchus', r'ophiuchus'),
            ('Eltanin', r'eltanin'), ('Eridanus', r'eridanus'), ('Horologium', r'horologium'), ('UAAP', r'uaap'))
# kind -> (reproducible, rebuild cost, shallow marker scan). Shallow kinds hold millions of generated files.
KINDS = {
    'cargo_target': (True, 'high: full cold rebuild', True),
    'cargo_incremental': (True, 'low: the next build of the workspace crates compiles non-incrementally, dependencies are untouched', True),
    'package_cache': (True, 'medium: network redownload', True),
    'ide_cache': (True, 'low: indexes rebuild', True),
    'session_scratch': (False, 'not reproducible: may hold unique QA evidence', False),
    'tmp_tree': (False, 'not reproducible: may hold copies of private files', False),
    'worktree': (False, 'not reproducible: branch state', True),
    'unknown': (False, 'unknown', False),
}
# Never a deletion root, whatever a consumers file says.
PROTECTED_ROOTS = tuple(str(HOME / p) for p in ('', '.claude', '.codex', '.agents', '.ssh', '.gnupg', '.config', 'Documents',
                                                 'Desktop', 'Library', 'Bryant-Developments', '.local', '.cargo'))


def default_consumers(tmp=None):
    d = HOME
    tmp = Path(tmp or os.environ.get('TMPDIR') or '/tmp')
    dev = d / 'Bryant-Developments'
    spec = [
        ('cargo_target', [str(d / '.cargo/shared-target'), str(d / '.cargo/nda-targets/*'), str(d / '.cargo/isolated-target*'),
                          str(d / '.cargo/isolated-targets/*'), str(d / 'aaasm-campaign-*'), str(d / '*-target-*'),
                          str(dev / '.cargo-target*'), str(dev / '.cargo-targets/*'), str(dev / '.*-target'),
                          # per-ticket targets that live inside ~/.cargo, the AASM worktree container and the temp root (SPE-111 audit
                          # 2026-11-02: ~50 GiB of qualification/QA/package-repro targets were invisible to the inventory)
                          str(d / '.cargo/qual-*'), str(d / '.cargo/private-target-*'), str(d / '.cargo/pkg-repro-target-*'),
                          str(dev / 'AI-agent-assembly/private-target-*'), '/private/tmp/*-target']),
        # Whole `<profile>/incremental` directories (SPE-162). Class B only: the shared target and other sessions' targets are
        # never pre-authorized, and `apply` takes Cargo's build locks before it deletes one.
        ('cargo_incremental', [str(d / '.cargo/shared-target/*/incremental'), str(d / '.cargo/nda-targets/*/*/incremental'),
                               str(d / '.cargo/isolated-target*/*/incremental'), str(d / '.cargo/isolated-targets/*/*/incremental'),
                               str(d / '.cargo/qual-*/*/incremental'), str(d / '.cargo/private-target-*/*/incremental'),
                               str(d / '.cargo/pkg-repro-target-*/*/incremental'), str(dev / '.cargo-target*/*/incremental'),
                               str(dev / '.cargo-targets/*/*/incremental'), str(dev / 'AI-agent-assembly/private-target-*/*/incremental'),
                               '/private/tmp/*-target/*/incremental']),
        ('package_cache', [str(dev / '.pnpm-store'), str(d / 'Library/pnpm'), str(d / '.npm'), str(d / '.cache/uv'),
                           str(d / 'Library/Caches/pypoetry'), str(d / '.cache/pre-commit'),
                           str(d / 'Library/Caches/ms-playwright'), str(d / 'Library/Caches/Homebrew'),
                           str(d / 'Library/Developer/Xcode/DerivedData')]),
        ('ide_cache', [str(d / 'Library/Caches/JetBrains')]),
        ('session_scratch', ['/private/tmp/claude-%d/*/*' % os.getuid()]),
        ('tmp_tree', [str(tmp / 'rehearse.*'), '/private/tmp/claude-%d/*/*/scratchpad/*' % os.getuid()]),
        ('worktree', [str(dev / '*')]),
    ]
    return spec


DU_TIMEOUT = 90
SCAN_SECONDS = 20
SCAN_LIMIT = 20000
# One entry may use at most this share of the global inventory budget, so a single huge tree (the shared cargo target)
# cannot starve every entry behind it. The floor keeps a tiny --max-seconds from producing a useless slice.
ENTRY_MIN_S = 15
ENTRY_SHARE_DIVISOR = 8


def entry_budget(max_seconds, remaining):
    """Seconds one entry may use: a share of the whole budget, never more than what is left."""
    return max(0, min(remaining, max(ENTRY_MIN_S, max_seconds / ENTRY_SHARE_DIVISOR)))


def _now():
    return time.monotonic()


def _remaining(deadline, cap):
    """Seconds a step may still use: its own cap, shortened to the inventory deadline (None means no deadline)."""
    return cap if deadline is None else min(cap, deadline - _now())


def du_kb(path, apparent=False, timeout=DU_TIMEOUT):
    """Block (or apparent) kilobytes of one path via du; None on failure or timeout (the record then fails closed)."""
    if timeout <= 0:
        return None
    cmd = ['du', '-sk']
    if apparent:
        cmd.insert(1, '-A' if sys.platform == 'darwin' else '--apparent-size')
    try:
        out = subprocess.run(cmd + [str(path)], capture_output=True, text=True, timeout=timeout).stdout.split()
        return int(out[0]) if out else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


def free_bytes(path='/System/Volumes/Data'):
    probe = path if os.path.exists(path) else '/'
    st = os.statvfs(probe)
    return st.f_bavail * st.f_frsize


def open_paths(deadline=None):
    """(paths with an open handle or used as a working directory, known). One lsof for everything. Each attempt is
    capped by the time left before the deadline; without a result the handles are unknown and every resource is class C."""
    out = ''
    for timeout in (120, 300):
        timeout = _remaining(deadline, timeout)
        if timeout <= 0:
            break
        try:
            out = subprocess.run(['lsof', '-nP', '-w', '-F', 'n'], capture_output=True, text=True, timeout=timeout).stdout
            break
        except (OSError, subprocess.TimeoutExpired):
            continue
    paths = {l[1:] for l in out.splitlines() if l.startswith('n/')}
    return paths, bool(paths)


def fold(text):
    """Comparison form for paths on a case-insensitive, normalization-insensitive volume (APFS)."""
    return unicodedata.normalize('NFC', str(text)).casefold()


def has_handle(root, paths):
    """True when an open file or working directory sits at or under the root. lsof prints real paths, so the root is
    compared both as given and resolved (`/tmp` is `/private/tmp`, `/var` is `/private/var` on macOS)."""
    roots = {fold(str(root).rstrip('/')), fold(os.path.realpath(root))}
    for p in paths:
        q = fold(p)
        if any(q == r or q.startswith(r + '/') for r in roots):
            return True
    return False


BUILD_LOCKS = ('.cargo-lock', '.cargo-build-lock', '.cargo-artifact-lock')


def take_build_locks(profile):
    """Non-blocking exclusive flock on every Cargo build lock in a profile directory: (fds, None) when all were taken, ([], reason)
    otherwise. A lock someone else holds means a build is running; no lock file at all means that cannot be ruled out."""
    held = []
    for name in BUILD_LOCKS:
        path = os.path.join(profile, name)
        if not os.path.isfile(path):
            continue
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            release_build_locks(held)
            return [], 'active:build-lock-held'
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            release_build_locks(held)
            return [], 'active:build-lock-held'
        held.append(fd)
    return (held, None) if held else ([], 'build-lock-unverifiable')


def release_build_locks(held):
    for fd in held:
        os.close(fd)


# rustc's incremental layout: <crate_ident>-<13 base36>/ holds `s-<a>-<b>-<c>` session dirs and `s-<a>-<b>.lock` files; a session
# dir holds only the closed set of regular files below (measured over every session dir of the real shared target, SPE-176).
INCR_CRATE_DIR = re.compile(r'[a-z0-9_]+-[0-9a-z]{13}')
INCR_SESSION_DIR = re.compile(r's-[0-9a-z]+-[0-9a-z]+-[0-9a-z]+(-working)?')
INCR_SESSION_LOCK = re.compile(r's-[0-9a-z]+-[0-9a-z]+\.lock')
INCR_SESSION_FILES = frozenset(('dep-graph.bin', 'dep-graph.part.bin', 'query-cache.bin', 'work-products.bin', 'metadata.rmeta'))
INCR_OBJECT_FILE = re.compile(r'[0-9a-z]{25}\.o')
INCR_LOCK_MAX_BYTES = 0   # every real lock file is empty; any content under a lock name is not rustc's
INCR_TREE_LIMIT = 1_000_000


def is_generated_incremental_tree(root, limit=INCR_TREE_LIMIT, seconds=None, clock=time.monotonic):
    """True only when the tree is positively rustc's: every top-level child is a non-empty crate directory holding only
    session dirs (regular files of the closed set, nothing deeper) and small regular lock files, with no link anywhere.
    Any deviation, unreadable entry or exhausted entry or time budget is False, so the name markers then apply."""
    deadline = clock() + (SCAN_SECONDS if seconds is None else seconds)
    count = 0

    def tick():
        nonlocal count
        count += 1
        return count > limit or (count % 64 == 0 and clock() > deadline)

    def regular(e):
        return e.is_file(follow_symlinks=False) and not e.is_symlink()

    try:
        with os.scandir(root) as crates:
            for crate in crates:
                if tick() or not (INCR_CRATE_DIR.fullmatch(crate.name) and crate.is_dir(follow_symlinks=False)):
                    return False
                seen = 0
                with os.scandir(crate.path) as entries:
                    for e in entries:
                        seen += 1
                        if tick():
                            return False
                        if regular(e) and INCR_SESSION_LOCK.fullmatch(e.name):
                            if e.stat(follow_symlinks=False).st_size > INCR_LOCK_MAX_BYTES:
                                return False
                        elif e.is_dir(follow_symlinks=False) and not e.is_symlink() and INCR_SESSION_DIR.fullmatch(e.name):
                            with os.scandir(e.path) as files:
                                for f in files:
                                    if tick() or not regular(f) or not (f.name in INCR_SESSION_FILES
                                                                        or INCR_OBJECT_FILE.fullmatch(f.name)):
                                        return False
                                    # Real object files are never empty (smallest observed 584 bytes).
                                    if f.name.endswith('.o') and f.stat(follow_symlinks=False).st_size == 0:
                                        return False
                        else:
                            return False
                if not seen:
                    return False
    except OSError:
        return False
    return True


def incremental_blockers(root):
    """Reasons a `<target>/<profile>/incremental` directory is not safe to remove now (empty when it is)."""
    profile = os.path.dirname(root)
    target = os.path.dirname(profile)
    why = []
    # Lexical and real location must agree: a symlinked ancestor could make the target/profile/lock checks describe one
    # directory while the removal acts on another.
    if os.path.realpath(root) != os.path.normpath(root):
        why.append('symlinked-ancestor')
    try:
        if os.lstat(target).st_uid != os.getuid():
            why.append('target-not-owned')
    except OSError:
        why.append('target-unreadable')
    if os.path.basename(root) != 'incremental' or not (os.path.isfile(os.path.join(target, 'CACHEDIR.TAG'))
                                                       or os.path.isfile(os.path.join(target, '.rustc_info.json'))):
        why.append('not-a-cargo-incremental-dir')
    if any(os.path.exists(os.path.join(place, KEEP_MARKER)) for place in (target, profile)):
        why.append('marker:keep-marker')
    held, reason = take_build_locks(profile)
    release_build_locks(held)
    if reason:
        why.append(reason)
    return why


def etime_seconds(pid):
    out = subprocess.run(['ps', '-o', 'etime=', '-p', str(pid)], capture_output=True, text=True).stdout.strip()
    m = re.fullmatch(r'(?:(?:(\d+)-)?(\d+):)?(\d+):(\d+)', out)
    if not m:
        return None
    d, h, mi, s = (int(g or 0) for g in m.groups())
    return ((d * 24 + h) * 60 + mi) * 60 + s


def live_sessions_checked(sessions_dir):
    """({sessionId: pid}, known, uncertain ids). A session is live when its pid is alive and its start time still matches (pid reuse
    safe). `known` is False when the sessions directory is missing or unreadable or a record cannot be parsed, because
    then absence from the map proves nothing."""
    live, known, uncertain = {}, True, set()
    try:
        records = list(Path(sessions_dir).glob('*.json'))
        known = Path(sessions_dir).is_dir()
    except OSError:
        return live, False, uncertain
    for record in records:
        try:
            d = json.loads(record.read_text())
            pid, sid, started = int(d['pid']), str(d['sessionId']), int(d['startedAt'])
        except (OSError, ValueError, KeyError, TypeError):
            known = False
            continue
        elapsed = etime_seconds(pid)
        if elapsed is None:
            continue                                   # the pid is gone: the session is not running
        if abs((time.time() - elapsed) - started / 1000) <= 120:
            live[sid.lower()] = pid
        else:
            uncertain.add(sid.lower())                 # a process holds the pid but is not the recorded session
    return live, known, uncertain


def live_sessions(sessions_dir):
    return live_sessions_checked(sessions_dir)[0]


WORKTREE_SKIP = frozenset(('node_modules', 'target', '.venv', 'venv', '__pycache__'))
WORKTREE_DEPTH = 6


def scan_markers(root, shallow, limit=None, seconds=None, max_depth=None, skip=(), paths=None):
    """Protective markers and symlink escapes. Shallow kinds look two levels deep only. Returns (markers, complete);
    complete is False when the entry or time budget ran out, which classifies the resource C. When `paths` is a dict, the
    entries behind the two name markers are recorded in it (kind -> [path])."""
    limit = SCAN_LIMIT if limit is None else limit
    deadline = time.monotonic() + (SCAN_SECONDS if seconds is None else seconds)
    markers, count = set(), 0
    root = str(root)
    real_root = os.path.realpath(root)
    stack = [(root, 0)]
    while stack:
        cur, depth = stack.pop()
        try:
            entries = list(os.scandir(cur))
        except OSError:
            markers.add('unreadable')
            continue
        for e in entries:
            count += 1
            if count > limit or (count % 256 == 0 and time.monotonic() > deadline):
                return markers, False
            name = e.name
            if name == KEEP_MARKER:
                markers.add('keep-marker')
            if CREDENTIAL.search(name):
                markers.add('credential-name')
                if paths is not None:
                    paths.setdefault('credential-name', []).append(e.path)
            if EVIDENCE.search(name):
                markers.add('evidence-name')
                if paths is not None:
                    paths.setdefault('evidence-name', []).append(e.path)
            if e.is_symlink():
                target = os.path.realpath(e.path)
                if not (target == real_root or target.startswith(real_root + '/')):
                    markers.add('escaping-symlink')
                continue
            if e.is_dir(follow_symlinks=False):
                if name == '.git':
                    markers.add('git-metadata')
                cap = 1 if shallow else max_depth
                if name not in skip and (cap is None or depth < cap):
                    stack.append((e.path, depth + 1))
    return markers, True


def session_from_path(path):
    """Session id for anything under /private/tmp/claude-UID/<project>/<sessionId>/..., else None."""
    m = re.match(r'^/private/tmp/claude-\d+/[^/]+/([0-9a-fA-F-]{36})(/|$)', str(path))
    return m.group(1) if m else None


def newest_mtime(path, depth=2):
    """Newest modification time among the root and its entries to a bounded depth (cheap activity signal)."""
    newest = int(os.lstat(path).st_mtime)
    stack = [(str(path), 0)]
    while stack:
        cur, d = stack.pop()
        try:
            for e in os.scandir(cur):
                newest = max(newest, int(e.stat(follow_symlinks=False).st_mtime))
                if d + 1 < depth and e.is_dir(follow_symlinks=False):
                    stack.append((e.path, d + 1))
        except OSError:
            continue
    return newest


def read_receipt(root):
    """The owner receipt, only if it is a small regular file owned by this user that nobody else can write. A receipt
    anyone could have forged would promote a directory to class A, so it is ignored instead."""
    path = Path(root) / OWNER_RECEIPT
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022
                or info.st_size > 65536):
            return None
        d = json.loads(os.read(fd, 65537).decode('utf-8'))
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None
    finally:
        os.close(fd)


def product_of(path):
    for name, rx in PRODUCTS:
        if re.search(rx, str(path), re.IGNORECASE):
            return name
    return 'unattributed'


def worktree_state(root):
    """('clean-reconciled' | 'dirty' | 'unpushed' | 'unknown') for a linked git worktree."""
    def git(*a):
        return subprocess.run(['git', '-C', str(root), '--no-optional-locks'] + list(a), capture_output=True, text=True,
                              timeout=60)
    try:
        status = git('status', '--porcelain')
        if status.returncode != 0:
            return 'unknown'
        if status.stdout.strip():
            return 'dirty'
        up = git('rev-parse', '--abbrev-ref', '--symbolic-full-name', '@{u}')
        if up.returncode != 0:
            return 'unpushed'
        ahead = git('rev-list', '--count', '@{u}..HEAD')
        if ahead.returncode != 0:
            return 'unknown'
        if ahead.stdout.strip() not in ('0', ''):
            return 'unpushed'
        return 'clean-reconciled'
    except (OSError, subprocess.TimeoutExpired):
        return 'unknown'


def branch_merged(root):
    """'merged' | 'not-merged' | 'unknown': is the worktree's HEAD already contained in its remote's default branch?

    Local refs only (no fetch), so a stale remote ref can only under-report. Ancestry cannot see a squash or rebase merge, which
    reports 'not-merged'; that is a missing proof, never a claim that the work is live. Informational: it labels the class B ask
    and never widens what may be removed."""
    def git(*a):
        return subprocess.run(['git', '-C', str(root), '--no-optional-locks'] + list(a), capture_output=True, text=True, timeout=60)
    try:
        up = git('rev-parse', '--abbrev-ref', '--symbolic-full-name', '@{u}')
        remote = up.stdout.strip().split('/', 1)[0] if up.returncode == 0 and '/' in up.stdout else ''
        if not remote:
            return 'unknown'
        default = git('symbolic-ref', '--quiet', 'refs/remotes/%s/HEAD' % remote)
        if default.returncode != 0 or not default.stdout.strip():
            return 'unknown'
        merged = git('merge-base', '--is-ancestor', 'HEAD', default.stdout.strip())
        return {0: 'merged', 1: 'not-merged'}.get(merged.returncode, 'unknown')
    except (OSError, subprocess.TimeoutExpired):
        return 'unknown'


def worktree_admin_dir(root):
    """The `.git/worktrees/<name>` directory that registers this linked worktree, or None unless the link is verifiably two-way:
    `<root>/.git` names the admin directory and the admin directory's `gitdir` file names `<root>/.git` back."""
    try:
        text = (Path(root) / '.git').read_text()
        if not text.startswith('gitdir:'):
            return None
        # git 2.48+ may write relative paths (worktree.useRelativePaths): anchor them to the file that holds them, never to the cwd.
        admin = Path(os.path.normpath(os.path.join(str(root), text.split(':', 1)[1].strip())))
        if admin.parent.name != 'worktrees' or not admin.is_dir() or admin.is_symlink():
            return None
        back = os.path.normpath(os.path.join(str(admin), (admin / 'gitdir').read_text().strip()))
        return admin if os.path.realpath(back) == os.path.realpath(str(Path(root) / '.git')) else None
    except (OSError, ValueError):   # ValueError: undecodable bytes; one corrupt file must not abort a whole inventory
        return None


def unregister_worktree(admin, path):
    """Drop only this worktree's registration once its directory is gone. `git worktree prune` is deliberately not used: it
    would also drop every other session's registration whose directory is momentarily missing."""
    admin = Path(admin)
    if os.path.lexists(path) or admin.parent.name != 'worktrees' or admin.is_symlink() or not admin.is_dir():
        return False
    if (admin / 'locked').exists():
        return False   # `git worktree lock` is an owner's explicit keep; prune honours it and so do we
    shutil.rmtree(admin)
    return True


WORKTREE_TRACKED_WALK = 5000


def trusted_tracked_files(root):
    """Absolute paths of regular files git tracks in this worktree in the normal state, or None when git cannot say.

    `ls-files -v` tags assume-unchanged (h) and skip-worktree (S) entries differently from a normal one (H): those can hide a
    local modification from `git status`, so they are not trusted to be what the remote holds. A gitlink (mode 160000, a
    submodule) is not a file: its own history can hold commits that were never pushed anywhere, so it is never trusted."""
    def listing(*args):
        try:
            out = subprocess.run(['git', '-C', str(root), '--no-optional-locks', 'ls-files', *args, '-z'], capture_output=True,
                                 timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return out.stdout if out.returncode == 0 else None
    tagged, staged = listing('-v'), listing('-s')
    if tagged is None or staged is None:
        return None
    gitlinks = set()
    for entry in staged.split(b'\0'):
        meta, _, name = entry.partition(b'\t')
        if meta[:6] == b'160000':
            gitlinks.add(os.path.join(str(root), os.fsdecode(name)))
    files = set()
    for entry in tagged.split(b'\0'):
        if entry[:2] == b'H ':
            path = os.path.join(str(root), os.fsdecode(entry[2:]))
            if path not in gitlinks:
                files.add(path)
    return files


def upstream_is_remote(root):
    """True when the current branch's upstream is a configured remote, not a local branch (`branch.<b>.remote = .`): a local
    upstream proves nothing about what has been pushed."""
    try:
        head = subprocess.run(['git', '-C', str(root), '--no-optional-locks', 'symbolic-ref', '-q', 'HEAD'], capture_output=True,
                              text=True, timeout=60)
        if head.returncode != 0:
            return False
        out = subprocess.run(['git', '-C', str(root), '--no-optional-locks', 'for-each-ref', '--format=%(upstream:remotename)',
                              head.stdout.strip()], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return out.returncode == 0 and out.stdout.strip() not in ('', '.')


def name_markers_all_tracked(paths, trusted):
    """True when every entry behind a name marker is a trusted tracked file, or a directory holding only trusted tracked files.
    An untracked, ignored or skip-worktree file with such a name is local content the remote does not have. Anything the walk
    cannot read, and any symlinked directory, counts as not tracked."""
    unreadable = []
    for path in paths:
        if os.path.isdir(path) and not os.path.islink(path):
            seen = 0
            for base, dirs, names in os.walk(path, onerror=unreadable.append):
                if unreadable or any(os.path.islink(os.path.join(base, d)) for d in dirs):
                    return False
                for name in names:
                    seen += 1
                    if seen > WORKTREE_TRACKED_WALK or os.path.join(base, name) not in trusted:
                        return False
            if unreadable:   # os.walk reports a directory it could not list after the parent was already yielded
                return False
        elif path not in trusted:
            return False
    return True


def fingerprint(root):
    st = os.lstat(root)
    return {'dev': st.st_dev, 'ino': st.st_ino, 'mtime': int(st.st_mtime)}


def touches_protected(real, protected):
    """True when the resolved root equals or contains a protected root. Compared case-folded and NFC-normalised (APFS is
    case-insensitive, and realpath does not canonicalise case) and by inode, so a case variant cannot slip through."""
    pr = os.path.realpath(protected)
    a, b = fold(real).rstrip('/'), fold(pr).rstrip('/')
    if a == b or b.startswith(a + '/'):
        return True
    try:
        return os.path.samefile(real, pr)
    except OSError:
        return False


def classify(rec, ctx):
    """Deterministic class and reasons from a measured record. Anything uncertain lands in C."""
    root, kind = rec['path'], rec['kind']
    why = []
    receipt = rec.get('receipt')
    owned = bool(receipt and receipt.get('session_id') in ctx['self_sessions'] and receipt.get('reproducible') is True)
    reproducible = KINDS.get(kind, KINDS['unknown'])[0]
    if os.path.islink(root):
        why.append('root-is-symlink')
    real = os.path.realpath(root)
    # A deletion root may sit inside a protected tree (a target under ~/.cargo) but may never equal one or contain one.
    if any(touches_protected(real, p) for p in PROTECTED_ROOTS):
        why.append('protected-root')
    for m in sorted(rec['markers']):
        # An owner may assert, in its receipt, that name-based evidence guesses (a copied ledger file) are false
        # positives. Credentials, keep markers and escaping symlinks can never be waived this way.
        if m == 'evidence-name' and owned and receipt.get('evidence_free') is True:
            continue
        why.append('marker:' + m)
    if not rec['scan_complete']:
        why.append('scan-incomplete')
    if not ctx['handles_known']:
        why.append('open-handles-unknown')
    elif has_handle(root, ctx['handles']):
        why.append('active:open-handle-or-cwd')
    if rec.get('session_alive') and not (owned and rec.get('session') in ctx['self_sessions']):
        why.append('active:live-session')
    if rec.get('session') and not owned and (not ctx.get('sessions_known', True)
                                              or str(rec['session']).lower() in ctx.get('uncertain_sessions', ())):
        why.append('session-liveness-unknown')
    if kind == 'session_scratch' and not rec.get('session') and not owned:
        why.append('owner-unattributed')
    if kind == 'worktree' and rec.get('worktree_state') != 'clean-reconciled':
        why.append('worktree-' + str(rec.get('worktree_state')))
    if kind == 'worktree':
        admin = worktree_admin_dir(root)
        if admin is not None and (admin / 'locked').exists():
            why.append('worktree-locked')   # removing the directory would bypass `git worktree lock`
    if kind == 'unknown':
        why.append('unknown-kind')
    # A directory below a Cargo target that is itself a build directory (its own .rustc_info.json) is a piece of that one
    # target (debug/, a target-triple dir, tmp/), not a target of its own: an open handle on a sibling would not protect it.
    if kind == 'cargo_target' and os.path.isfile(os.path.join(os.path.dirname(root), '.rustc_info.json')) \
            and not os.path.isfile(os.path.join(root, '.rustc_info.json')):
        why.append('not-a-target-root')
    if kind == 'cargo_incremental':
        why += incremental_blockers(root)
    if why:
        return 'C', why
    # SPE-109/ADR-0001: shared or redirected Cargo targets are never preauthorizable. A target is class A only when its
    # receipt claims it is private to the owner, and the machine-wide shared target never is.
    shared_target = os.path.realpath(root) == os.path.realpath(str(HOME / '.cargo/shared-target'))
    private_ok = kind != 'cargo_target' or (receipt.get('private') is True and not shared_target) if owned else False
    if owned and private_ok and kind in ('cargo_target', 'package_cache', 'ide_cache', 'tmp_tree', 'session_scratch'):
        return 'A', ['owned-reproducible-idle']
    if reproducible or kind in ('session_scratch', 'tmp_tree', 'worktree'):
        reason = ['shared-or-foreign'] if not owned else ['owned-but-not-claimed-private-needs-ask']
        if kind in ('session_scratch', 'tmp_tree'):
            reason = ['owner-session-not-alive', 'may-hold-unique-evidence']
        elif kind == 'worktree':
            reason = ['worktree-clean-reconciled-needs-ask',
                      'branch-merged-into-default' if rec.get('branch_merged') == 'merged' else 'branch-merge-unverified']
        return 'B', reason
    return 'C', ['not-classifiable']


def measure(path, kind, ctx):
    shallow = KINDS.get(kind, KINDS['unknown'])[2]
    deadline = ctx.get('deadline')
    scan_s = max(0, _remaining(deadline, SCAN_SECONDS))
    if kind == 'cargo_incremental':
        # rustc writes only generated session files here; a marker scan of millions of them would never finish and would
        # fail the resource closed. The top level is still checked, and `safe_remove` never follows a link.
        markers, complete = scan_markers(path, False, max_depth=0, seconds=scan_s)
        # Crate names such as `agent_id_bound_to_token_test-<hash>` are compiler-generated, not secrets (SPE-176). Only a
        # positively verified rustc layout drops the two name markers; every other marker still stands.
        if complete and is_generated_incremental_tree(path):
            markers -= {'credential-name', 'evidence-name'}
    elif kind == 'worktree':
        # Ignored local files (.env.local, a sqlite database) are invisible to `git status`: scan deep, skipping the
        # reproducible dependency and build trees.
        marker_paths = {}
        markers, complete = scan_markers(path, False, max_depth=WORKTREE_DEPTH, skip=WORKTREE_SKIP, seconds=scan_s, paths=marker_paths)
        wt_state = worktree_state(path)
        # A name-only guess (credential-like or evidence-like file name) says nothing about a file that git tracks, has no
        # local change to, and has already pushed: the remote holds that content. Only a clean, fully pushed worktree gets this,
        # and only the two name markers; keep-marker, escaping links, unreadable entries and any untracked or ignored file with
        # such a name still protect it.
        if wt_state == 'clean-reconciled' and complete and marker_paths and upstream_is_remote(path):
            trusted = trusted_tracked_files(path)
            if trusted is not None:
                markers -= {kind for kind, found in marker_paths.items() if name_markers_all_tracked(found, trusted)}
    else:
        markers, complete = scan_markers(path, shallow, seconds=scan_s)
    logical = du_kb(path, apparent=True, timeout=_remaining(deadline, DU_TIMEOUT))
    allocated = du_kb(path, timeout=_remaining(deadline, DU_TIMEOUT))
    session_id = session_from_path(path)
    session_alive = bool(session_id) and (session_id.lower() in ctx['live_sessions'] or session_id in ctx['self_sessions'])
    try:
        newest = newest_mtime(path)
    except OSError:
        newest = 0
    rec = {'path': str(path), 'kind': kind, 'product': product_of(path), 'session': session_id,
           'session_alive': session_alive, 'logical_bytes': None if logical is None else logical * 1024,
           'allocated_bytes': None if allocated is None else allocated * 1024, 'newest_mtime': newest,
           'rebuild_cost': KINDS.get(kind, KINDS['unknown'])[1], 'markers': sorted(markers), 'scan_complete': complete,
           'receipt': read_receipt(path), 'fingerprint': fingerprint(path), 'realpath': os.path.realpath(path)}
    if kind == 'worktree':
        rec['worktree_state'] = wt_state
        rec['branch_merged'] = branch_merged(path) if rec['worktree_state'] == 'clean-reconciled' else 'unknown'
    return rec


def make_ctx(self_session, sessions_dir=None, deadline=None):
    handles, known = open_paths() if deadline is None else open_paths(deadline)
    live, sessions_known, uncertain = live_sessions_checked(sessions_dir or HOME / '.claude/sessions')
    return {'self_session': self_session, 'self_sessions': set(filter(None, (self_session or '').split(','))),
            'handles': handles, 'handles_known': known, 'live_sessions': live, 'sessions_known': sessions_known,
            'uncertain_sessions': uncertain, 'deadline': deadline}


def discover(consumers, deadline=None):
    """Matching directories. A single glob cannot be interrupted; the deadline is checked between patterns."""
    seen, out = set(), []
    for kind, patterns in consumers:
        for pattern in patterns:
            if deadline is not None and _now() > deadline:
                return out
            for hit in sorted(glob.glob(pattern)):
                real = os.path.realpath(hit)
                if hit in seen or not os.path.isdir(hit):
                    continue
                if kind == 'worktree' and not (Path(hit) / '.git').is_file():
                    continue  # a main checkout (.git directory) or a plain directory is not a linked worktree
                seen.add(hit)
                out.append((kind, hit, real))
    return out


def inventory(args):
    cores = os.cpu_count() or 1
    load = os.getloadavg()[0] / cores
    if load > args.max_load_per_core and not args.force_busy:
        print('refusing: load per core %.1f > %.1f; an inventory reads a lot of the disk. Retry when the host is calmer '
              'or pass --force-busy.' % (load, args.max_load_per_core), file=sys.stderr)
        return 75
    deadline = _now() + args.max_seconds
    consumers = load_consumers(args.consumers)
    if args.only:
        consumers = [c for c in consumers if c[0] in args.only.split(',')]
    ctx = make_ctx(args.self_session, args.sessions_dir, deadline)
    before = free_bytes()
    partial_reason = partial_entry = None
    unmeasured = []

    def expired():
        return _now() > deadline

    if expired() and not ctx['handles_known']:
        partial_reason = 'handles'
    records, found = [], discover(consumers, deadline)
    if partial_reason is None and expired():
        partial_reason = 'discover'
    for n, (kind, hit, real) in enumerate(found, 1):
        if expired():
            partial_reason, partial_entry = partial_reason or 'measure', partial_entry or hit
            break
        t0 = time.monotonic()
        entry_deadline = _now() + entry_budget(args.max_seconds, deadline - _now())
        rec = measure(hit, kind, dict(ctx, deadline=entry_deadline))
        if not expired() and entry_deadline < deadline and _now() >= entry_deadline and None in (rec['logical_bytes'], rec['allocated_bytes']):
            # Over its own share while the global budget is alive: not measured, so never reclaimable (class C, kept out
            # of the resources list and every manifest), and the loop moves on to the next entry.
            unmeasured.append({'path': str(hit), 'kind': kind, 'class': 'C', 'reasons': ['entry-budget'],
                               'logical_bytes': None, 'allocated_bytes': None})
            print('[%d/%d] skipped %s %s: entry budget exceeded' % (n, len(found), kind, hit), file=sys.stderr, flush=True)
            continue
        if expired() and None in (rec['logical_bytes'], rec['allocated_bytes']):
            # a measurement cut short by the deadline is dropped, never reported with unknown sizes
            partial_reason, partial_entry = partial_reason or 'measure', hit
            break
        rec['class'], rec['reasons'] = classify(rec, ctx)
        records.append(rec)
        print('[%d/%d] %s %s %.0fs' % (n, len(found), rec['class'], kind, time.monotonic() - t0), file=sys.stderr, flush=True)
    if partial_reason:
        print('stopping: --max-seconds reached (phase %s, entry %s) after %d of %d resources; the report is partial'
              % (partial_reason, partial_entry or '-', len(records), len(found)), file=sys.stderr)
    if unmeasured:
        print('%d of %d resources skipped by the per-entry budget (unmeasured, class C); see "unmeasured" in the report'
              % (len(unmeasured), len(found)), file=sys.stderr)
    records.sort(key=lambda r: -(r['allocated_bytes'] or 0))
    out = Path(args.out or HOME / '.local/state/coding-agent-environment/gc')
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    report = {'schema': 1, 'generated': stamp, 'free_bytes': before, 'self_session': args.self_session,
              'handles_known': ctx['handles_known'], 'partial': partial_reason is not None,
              'partial_reason': partial_reason, 'partial_entry': partial_entry, 'resources': records,
              'unmeasured_count': len(unmeasured), 'unmeasured': unmeasured,
              'note': 'allocated_bytes is an upper bound (APFS clones/shared blocks); only measured free-space change counts as reclaimed'}
    path = out / ('inventory-%s.json' % stamp)
    write_private(path, report)
    for cls in 'ABC':
        manifest = {'schema': 1, 'class': cls, 'generated': stamp, 'free_bytes_at_generation': before,
                    'self_session': args.self_session,
                    'entries': [dict(id=entry_id(r), **r) for r in records if r['class'] == cls]}
        write_private(out / ('manifest-%s-%s.json' % (cls, stamp)), manifest)
    summary(records, before)
    print('report: %s' % path)
    return 0


def entry_id(rec):
    return hashlib.sha256(rec['path'].encode()).hexdigest()[:12]


def write_private(path, obj):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as handle:
        json.dump(obj, handle, indent=2, sort_keys=True)


def gib(n):
    return 'n/a' if n is None else '%.1f GiB' % (n / 2 ** 30)


def summary(records, free):
    print('free space now: %s (ground truth; allocated sizes below are upper bounds)' % gib(free))
    totals = {}
    for r in records:
        totals.setdefault(r['class'], [0, 0])
        totals[r['class']][0] += 1
        totals[r['class']][1] += r['allocated_bytes'] or 0
    for cls in 'ABC':
        n, b = totals.get(cls, [0, 0])
        print('class %s: %d resources, <= %s allocated' % (cls, n, gib(b)))
    for r in records[:15]:
        print('  %s %-9s %-10s %s  [%s]' % (r['class'], r['product'], r['kind'], gib(r['allocated_bytes']),
                                            ','.join(r['reasons'])[:60]))


def state_dir(arg=None):
    return Path(arg) if arg else HOME / '.local/state/coding-agent-environment/gc'


def load_manifest(path, directory=None):
    """Only a manifest this tool wrote: inside the private state directory, owned by this user, mode 0600."""
    path, base = Path(path), state_dir(directory)
    try:
        info, dinfo = path.lstat(), base.lstat()
    except OSError:
        raise SystemExit('refusing: manifest or state directory is missing')
    if (stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or stat.S_ISLNK(dinfo.st_mode) or stat.S_IMODE(dinfo.st_mode) != 0o700
            or path.resolve().parent != base.resolve()):
        raise SystemExit('refusing: manifest must be a private file inside the private state directory')
    d = json.loads(path.read_text())
    if d.get('schema') != 1 or not isinstance(d.get('entries'), list):
        raise SystemExit('refusing: unrecognised manifest')
    return d


def check_binding(manifest, consumers):
    """Every entry must be what the inventory would have produced: id, real path and (kind, path) under a consumer."""
    known = {(kind, hit) for kind, hit, _ in discover(consumers)}
    for entry in manifest['entries']:
        path = entry.get('path')
        if (not isinstance(path, str) or not os.path.isabs(path) or entry.get('id') != hashlib.sha256(path.encode()).hexdigest()[:12]
                or entry.get('realpath') != os.path.realpath(path) or (entry.get('kind'), path) not in known):
            raise SystemExit('refusing: manifest entry does not match the configured consumers (tampered or stale)')


def revalidate(entry, ctx):
    """(still_class, reasons): fresh measurement of the same path, compared to what the manifest recorded."""
    path = entry['path']
    if not os.path.isdir(path) or os.path.islink(path):
        return 'GONE', ['path-missing-or-now-a-symlink']
    now = measure(path, entry['kind'], ctx)
    if now['fingerprint']['dev'] != entry['fingerprint']['dev'] or now['fingerprint']['ino'] != entry['fingerprint']['ino']:
        return 'C', ['identity-changed']
    cls, why = classify(now, ctx)
    if now['newest_mtime'] != entry['newest_mtime']:
        why = list(why) + ['modified-since-manifest']
        cls = 'C'  # something changed since it was listed: it needs a fresh manifest, whatever its class was
    return cls, why


def load_consumers(path):
    return json.loads(Path(path).read_text()) if path else default_consumers()


def verify(args):
    manifest = load_manifest(args.manifest, args.out)
    check_binding(manifest, load_consumers(args.consumers))
    ctx = make_ctx(manifest.get('self_session'))
    bad = 0
    for entry in manifest['entries']:
        cls, why = revalidate(entry, ctx)
        ok = cls == manifest['class']
        bad += not ok
        print('%s %s %s %s' % ('OK  ' if ok else 'STOP', entry['id'], cls, ','.join(why)))
    return 1 if bad else 0


def safe_remove(path, fingerprint):
    """Remove one directory tree. The parent is resolved once and opened without following a link, the leaf is looked
    up relative to that descriptor and must still be the directory the manifest recorded (device and inode), and the
    recursive remover then works from that descriptor, so swapping a path component after revalidation cannot redirect
    the deletion."""
    if not shutil.rmtree.avoids_symlink_attacks:
        raise SystemExit('refusing: this platform has no symlink-safe recursive remover')
    parent, name = os.path.split(str(path).rstrip('/'))
    pfd = os.open(os.path.realpath(parent), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.lstat(name, dir_fd=pfd)
        if (not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != (fingerprint['dev'], fingerprint['ino'])):
            raise SystemExit('refusing: %s is no longer the directory that was listed' % name)
        shutil.rmtree(name, dir_fd=pfd)
    finally:
        os.close(pfd)


def apply(args):
    manifest = load_manifest(args.manifest, args.out)
    check_binding(manifest, load_consumers(args.consumers))
    if set(filter(None, (manifest.get('self_session') or '').split(','))) != set(filter(None, args.self_session.split(','))):
        raise SystemExit('refusing: the manifest was generated for a different owner session')
    ids = set(filter(None, (args.ids or '').split(',')))
    cls = manifest['class']
    if cls == 'C':
        raise SystemExit('refusing: class C is never deleted')
    if cls == 'B' and not ids:
        raise SystemExit('refusing: class B needs explicit --ids (the host ASK covers exactly these entries)')
    state = state_dir(args.out)
    audit = state / 'gc-audit.jsonl'
    removed = 0
    free_start = free_bytes()
    for entry in manifest['entries']:
        if cls == 'B' and entry['id'] not in ids:
            continue
        if ids and entry['id'] not in ids:
            continue
        ctx = make_ctx(args.self_session)
        now_cls, why = revalidate(entry, ctx)
        record = {'ts': time.time(), 'id': entry['id'], 'path': entry['path'], 'class': cls, 'now': now_cls, 'why': why}
        if now_cls != cls:
            record['action'] = 'skipped'
        elif args.dry_run:
            record['action'] = 'would-remove'
        else:
            # The handle snapshot taken for revalidation predates a measurement that can run for minutes: look again,
            # immediately before deleting.
            last = make_ctx(args.self_session)
            if not last['handles_known'] or has_handle(entry['path'], last['handles']):
                record['action'] = 'skipped'
                record['why'] = why = ['active:handle-appeared-before-delete']
            else:
                held, blocked = [], None
                if entry['kind'] == 'cargo_incremental':
                    held, blocked = take_build_locks(os.path.dirname(entry['path']))
                if blocked:
                    record['action'] = 'skipped'
                    record['why'] = why = [blocked]
                else:
                    before = free_bytes()
                    admin = worktree_admin_dir(entry['path']) if entry['kind'] == 'worktree' else None
                    try:
                        safe_remove(entry['path'], entry['fingerprint'])
                        record['action'] = 'removed'
                        removed += 1
                        if admin is not None:
                            try:
                                record['unregistered'] = unregister_worktree(admin, entry['path'])
                            except OSError as error:   # the directory is already gone: do not report the removal as failed
                                record['unregistered'] = 'failed:%s' % type(error).__name__
                    except (OSError, SystemExit) as error:
                        record['action'] = 'failed:%s' % type(error).__name__
                    finally:
                        release_build_locks(held)
                    record['free_delta_bytes'] = free_bytes() - before
        with os.fdopen(os.open(audit, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), 'a') as handle:
            handle.write(json.dumps(record, sort_keys=True) + '\n')
        print('%-12s %s %s' % (record['action'], entry['id'], ','.join(why)))
    print('removed %d; measured free-space change over the batch: %+d bytes (%s)' %
          (removed, free_bytes() - free_start, 'ground truth, not the logical sizes'))
    return 0


def etime_to_seconds(text):
    m = re.fullmatch(r'(?:(?:(\d+)-)?(\d+):)?(\d+):(\d+)', text.strip())
    if not m:
        return None
    d, h, mi, s = (int(g or 0) for g in m.groups())
    return ((d * 24 + h) * 60 + mi) * 60 + s


def process_table():
    """{pid: {ppid, age_s, cpu, rss_kb, state, comm}} from ps. The command line is never read or stored."""
    out = subprocess.run(['ps', '-axo', 'pid=,ppid=,etime=,pcpu=,rss=,state=,comm='], capture_output=True, text=True).stdout
    table = {}
    for line in out.splitlines():
        parts = line.split(None, 6)
        if len(parts) < 7:
            continue
        age = etime_to_seconds(parts[2])
        try:
            table[int(parts[0])] = {'ppid': int(parts[1]), 'age_s': age, 'cpu': float(parts[3]), 'rss_kb': int(parts[4]),
                                    'state': parts[5], 'comm': os.path.basename(parts[6])}
        except ValueError:
            continue
    return table


def process_cwds(pids):
    if not pids:
        return {}
    try:
        out = subprocess.run(['lsof', '-a', '-d', 'cwd', '-p', ','.join(map(str, pids)), '-Fpn'], capture_output=True,
                             text=True, timeout=60).stdout
    except (OSError, subprocess.TimeoutExpired):
        return {}
    cwds, pid = {}, None
    for line in out.splitlines():
        if line.startswith('p'):
            pid = int(line[1:])
        elif line.startswith('n') and pid is not None:
            cwds[pid] = line[1:]
    return cwds


def owner_of(pid, table, pid_to_session):
    """Walk the parent chain to a live session process: (session id or None, 'orphan' | 'session' | 'unknown')."""
    seen = set()
    while pid in table and pid not in seen:
        seen.add(pid)
        if pid in pid_to_session:
            return pid_to_session[pid], 'session'
        pid = table[pid]['ppid']
        if pid == 1:
            return None, 'orphan'
    return None, 'unknown'


def procs(args):
    table = process_table()
    live = live_sessions(args.sessions_dir or HOME / '.claude/sessions')
    pid_to_session = {pid: sid for sid, pid in live.items()}
    own = set(filter(None, args.self_session.split(',')))
    flagged = {p: r for p, r in table.items() if r['cpu'] >= args.min_cpu and (r['age_s'] or 0) >= args.min_age_hours * 3600}
    cwds = process_cwds(sorted(flagged))
    groups = {}
    for pid, r in flagged.items():
        sid, how = owner_of(pid, table, pid_to_session)
        key = (r['ppid'], r['comm'], sid, how)
        g = groups.setdefault(key, {'ppid': r['ppid'], 'comm': r['comm'], 'owner_session': sid, 'attribution': how,
                                    'pids': [], 'cpu': 0.0, 'rss_kb': 0, 'oldest_age_s': 0, 'cwd': cwds.get(pid)})
        g['pids'].append(pid)
        g['cpu'] += r['cpu']
        g['rss_kb'] += r['rss_kb']
        g['oldest_age_s'] = max(g['oldest_age_s'], r['age_s'] or 0)
    result = []
    for g in groups.values():
        # A: descended from this session's own process. B: another live session's. C: orphaned or unknown owner.
        g['class'] = 'A' if g['owner_session'] in own else ('B' if g['attribution'] == 'session' else 'C')
        g['pids'].sort()
        result.append(g)
    result.sort(key=lambda g: -g['cpu'])
    out = state_dir(args.out)
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    write_private(out / ('procs-%s.json' % stamp), {'schema': 1, 'generated': stamp, 'groups': result,
                                                   'note': 'attribution by parent chain; command lines are never read; nothing is signalled'})
    print('stale busy processes (>= %.0f%% cpu, >= %.0f h old): %d groups' % (args.min_cpu, args.min_age_hours, len(result)))
    for g in result:
        print('  %s %-8s x%-3d %6.0f%% cpu %5.1f GiB  oldest %s  %s  pids %s%s' % (
            g['class'], g['comm'][:10], len(g['pids']), g['cpu'], g['rss_kb'] / 2 ** 20, '%dh' % (g['oldest_age_s'] // 3600),
            g['attribution'], ','.join(map(str, g['pids'][:6])), '...' if len(g['pids']) > 6 else ''))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest='cmd', required=True)
    inv = sub.add_parser('inventory')
    inv.add_argument('--self-session', required=True)
    inv.add_argument('--out')
    inv.add_argument('--consumers')
    inv.add_argument('--sessions-dir')
    inv.add_argument('--only', help='comma separated kinds, e.g. cargo_target,session_scratch')
    inv.add_argument('--max-seconds', type=int, default=900)
    inv.add_argument('--max-load-per-core', type=float, default=8.0)
    inv.add_argument('--force-busy', action='store_true')
    pr = sub.add_parser('procs')
    pr.add_argument('--self-session', required=True)
    pr.add_argument('--min-cpu', type=float, default=5.0)
    pr.add_argument('--min-age-hours', type=float, default=6.0)
    pr.add_argument('--sessions-dir')
    pr.add_argument('--out')
    ver = sub.add_parser('verify')
    ver.add_argument('--manifest', required=True)
    ver.add_argument('--out')
    ver.add_argument('--consumers')
    app = sub.add_parser('apply')
    app.add_argument('--manifest', required=True)
    app.add_argument('--self-session', required=True)
    app.add_argument('--ids')
    app.add_argument('--out')
    app.add_argument('--consumers')
    app.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv)
    return {'inventory': inventory, 'verify': verify, 'apply': apply, 'procs': procs}[args.cmd](args)


if __name__ == '__main__':
    sys.exit(main())
