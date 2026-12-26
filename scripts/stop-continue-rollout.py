#!/usr/bin/env python3
"""Install the Stop continuation hook (SPE-217) into a live Claude Code settings file: plan, apply, verify, rollback.

  stop-continue-rollout.py plan      [--settings S] [--hooks-dir D]       print the exact change and the sha256 of both inputs; writes nothing
  stop-continue-rollout.py apply     --expect-settings-sha H --expect-hook-sha H [--settings S] [--hooks-dir D] [--backups B]
  stop-continue-rollout.py verify    [--settings S] [--hooks-dir D]       the live install state: hook file identical to source and executable, exactly one Stop group of ours
  stop-continue-rollout.py rollback  --receipt R                          restores the saved settings.json and removes the installed hook file (moved aside, not deleted)

What `apply` does, and nothing more: copy `.claude/hooks/stop-continue.py` (standard library only) to `<hooks-dir>/stop-continue.py` (0755), back up the settings file (exclusive create, 0600), and append ONE group `{"hooks": [{"type": "command", "command": "python3 <hooks-dir>/stop-continue.py"}]}`
to `hooks.Stop`, preserving every other key, hook group and ordering (the file is re-serialised as JSON: `plan` says whether that changes any other byte, and `apply` then needs --accept-reformat); it refuses a symlinked settings file, malformed settings or a `hooks` / `Stop` of the wrong type; it writes atomically, preserves the file's mode, refuses when the settings file changed since `plan`
(the expected hashes), refuses when the hook is already installed, and refuses to touch `permissions`, `autoMode`, any other event or any other hook. It writes a
receipt (JSON, 0600) beside the backups. It does NOT activate the hook for a session by itself: a session is covered only after it has a continuation state and a real Stop
event produces a line in the receipts file; `verify` reports install state only and says so.
Merging this tool installs nothing; applying it is an explicit operator step, and the live settings path is never touched by the tests.
"""
import argparse
import fcntl
import hashlib
import json
import os
import pathlib
import shlex
import stat
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
HOOK_SRC = ROOT / ".claude/hooks/stop-continue.py"
HOME = pathlib.Path(os.path.expanduser("~"))
LIVE = HOME / ".claude/settings.json"
HOOKS_DIR = HOME / ".claude/hooks"
BACKUPS = HOME / ".claude/backups"
MARK = "stop-continue.py"


def sha_bytes(data):
    return hashlib.sha256(data).hexdigest()


def group_for(hooks_dir):
    return {"hooks": [{"type": "command", "command": "python3 " + shlex.quote("%s/%s" % (hooks_dir, MARK))}]}


def ours(group):
    return any(isinstance(h, dict) and isinstance(h.get("command"), str) and MARK in h["command"] for h in (group.get("hooks") or []) if isinstance(group, dict))


def stop_groups(doc):
    stop = (doc.get("hooks") or {}).get("Stop") or []
    return stop if isinstance(stop, list) else []


def installed_count(doc):
    return sum(1 for group in stop_groups(doc) if ours(group))


def with_hook(doc, hooks_dir):
    out = json.loads(json.dumps(doc))
    hooks = out.setdefault("hooks", {})
    if not isinstance(hooks, dict) or not isinstance(hooks.setdefault("Stop", []), list):
        raise ValueError("settings hooks or hooks.Stop has an unexpected type")
    hooks["Stop"].append(group_for(hooks_dir))
    return out


def load(path):
    if os.path.islink(path):
        raise ValueError("the settings file is a symlink; refusing to replace it (pass the real file with --settings)")
    raw = pathlib.Path(path).read_bytes()
    doc = json.loads(raw.decode("utf-8"))
    if not isinstance(doc, dict):
        raise ValueError("settings is not an object")
    return raw, doc


def serialise(doc, raw):
    """Same indentation the file already uses (2 or 4 spaces, else 2), a trailing newline only if it had one."""
    indent = 2
    for line in raw.decode("utf-8").splitlines()[1:3]:
        stripped = len(line) - len(line.lstrip(" "))
        if stripped in (2, 4):
            indent = stripped
            break
    return (json.dumps(doc, indent=indent, ensure_ascii=False) + ("\n" if raw.endswith(b"\n") else "")).encode("utf-8")


def write_exclusive(path, data, mode):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def replace_atomic(path, data, mode):
    if os.path.islink(path):
        raise ValueError("refusing to replace a symlink")
    directory = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-stop-rollout-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def paths(args):
    absolute = lambda value: pathlib.Path(os.path.abspath(os.path.expanduser(str(value))))   # the hook command must not depend on the session's cwd
    return absolute(args.settings), absolute(args.hooks_dir), absolute(getattr(args, "backups", None) or BACKUPS)


def reformat_note(raw, doc):
    """Re-serialising rewrites the whole file; say whether anything beyond the added group would change."""
    if serialise(doc, raw) == raw:
        return "re-serialising changes no other byte"
    return "re-serialising REFORMATS other bytes of the file (semantics unchanged); apply needs --accept-reformat, the backup keeps the original"


def cmd_plan(args):
    settings, hooks_dir, _ = paths(args)
    raw, doc = load(settings)
    hook_bytes = HOOK_SRC.read_bytes()
    dest = hooks_dir / MARK
    print("settings: %s sha256 %s" % (settings, sha_bytes(raw)))
    print("hook source: %s sha256 %s" % (HOOK_SRC, sha_bytes(hook_bytes)))
    print("hook destination: %s (%s)" % (dest, "exists, identical" if dest.exists() and dest.read_bytes() == hook_bytes else "exists, DIFFERENT" if dest.exists() else "absent"))
    print("Stop groups now: %d, of which ours: %d" % (len(stop_groups(doc)), installed_count(doc)))
    if installed_count(doc):
        print("plan: already installed; apply would refuse")
        return 0
    print("plan: append ONE group to hooks.Stop: %s" % json.dumps(group_for(str(hooks_dir))))
    print("plan: " + reformat_note(raw, doc))
    print("plan: no other key, hook, permission or auto-mode entry changes")
    return 0


def cmd_apply(args):
    settings, hooks_dir, backups = paths(args)
    raw, doc = load(settings)
    hook_bytes = HOOK_SRC.read_bytes()
    if sha_bytes(raw) != args.expect_settings_sha or sha_bytes(hook_bytes) != args.expect_hook_sha:
        return refuse("an input changed since plan (hash mismatch)")
    if installed_count(doc):
        return refuse("the Stop hook is already installed")
    if serialise(doc, raw) != raw and not args.accept_reformat:
        return refuse(reformat_note(raw, doc))
    dest = hooks_dir / MARK
    if dest.exists() and dest.read_bytes() != hook_bytes:
        return refuse("a different file already exists at the hook destination; refusing to overwrite it")
    os.makedirs(backups, mode=0o700, exist_ok=True)
    lock = os.open(str(backups / ".stop-rollout.lock"), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(lock)
        return refuse("another rollout is running")
    try:
        raw2, doc2 = load(settings)
        if raw2 != raw:
            return refuse("the settings file changed while taking the lock")
        new_doc = with_hook(doc2, str(hooks_dir))
        before = {k: v for k, v in doc2.items() if k != "hooks"}
        if {k: v for k, v in new_doc.items() if k != "hooks"} != before or {k: v for k, v in (new_doc.get("hooks") or {}).items() if k != "Stop"} != {k: v for k, v in (doc2.get("hooks") or {}).items() if k != "Stop"}:
            return refuse("internal check: the change would touch more than hooks.Stop")
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        backup = backups / ("settings.json.before-stop-continue-%s" % stamp)
        write_exclusive(str(backup), raw, 0o600)
        installed_hook = False
        os.makedirs(hooks_dir, exist_ok=True)
        if not dest.exists():
            write_exclusive(str(dest), hook_bytes, 0o755)
            installed_hook = True
        mode = stat.S_IMODE(os.stat(settings).st_mode)
        data = serialise(new_doc, raw)
        receipt = {"schema": 1, "at": stamp, "settings": str(settings), "settings_backup": str(backup), "settings_sha_before": sha_bytes(raw), "settings_sha_after": sha_bytes(data),
                   "hook": str(dest), "hook_sha": sha_bytes(hook_bytes), "hook_installed_by_apply": installed_hook, "command": group_for(str(hooks_dir))["hooks"][0]["command"]}
        receipt_path = backups / ("stop-continue-receipt-%s.json" % stamp)
        write_exclusive(str(receipt_path), json.dumps(receipt, indent=1, sort_keys=True).encode(), 0o600)   # before the settings write: a failed write still leaves the record
        replace_atomic(str(settings), data, mode)
    finally:
        os.close(lock)
    print("stop-continue-rollout: applied; receipt %s" % receipt_path)
    print("NOT_VERIFIED: activation. Install state only; a session is covered after it has a continuation state and a real Stop event writes a line to the continuation receipts.")
    return 0


def cmd_verify(args):
    settings, hooks_dir, _ = paths(args)
    raw, doc = load(settings)
    dest = hooks_dir / MARK
    problems = []
    count = installed_count(doc)
    if count != 1:
        problems.append("expected exactly one Stop group of ours, found %d" % count)
    if not dest.exists() or dest.read_bytes() != HOOK_SRC.read_bytes():
        problems.append("hook file missing or different from source")
    elif not os.access(dest, os.X_OK):
        problems.append("hook file is not executable")
    if problems:
        print("stop-continue-rollout: verify FAILED: " + "; ".join(problems))
        return 1
    print("stop-continue-rollout: install state OK (one Stop group, hook identical to source). Activation NOT_VERIFIED: needs a session state and a real Stop event receipt.")
    return 0


def cmd_rollback(args):
    receipt = json.loads(pathlib.Path(args.receipt).read_text())
    settings, backup = pathlib.Path(receipt["settings"]), pathlib.Path(receipt["settings_backup"])
    raw = settings.read_bytes()
    if sha_bytes(raw) != receipt["settings_sha_after"]:
        return refuse("the settings file changed after the install; refusing to overwrite later edits (restore by hand from the backup)")
    if sha_bytes(backup.read_bytes()) != receipt["settings_sha_before"]:
        return refuse("the backup is not the file the install saved")
    mode = stat.S_IMODE(os.stat(settings).st_mode)
    replace_atomic(str(settings), backup.read_bytes(), mode)
    hook = pathlib.Path(receipt["hook"])
    if receipt.get("hook_installed_by_apply") and hook.exists() and sha_bytes(hook.read_bytes()) == receipt["hook_sha"]:
        os.replace(hook, str(hook) + ".removed-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()))
    print("stop-continue-rollout: rolled back; settings restored from %s" % backup)
    return 0


def refuse(why):
    print("stop-continue-rollout: refused: " + why, file=sys.stderr)
    return 2


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("plan", "apply", "verify"):
        p = sub.add_parser(name)
        p.add_argument("--settings", default=str(LIVE))
        p.add_argument("--hooks-dir", default=str(HOOKS_DIR))
        if name == "apply":
            p.add_argument("--expect-settings-sha", required=True)
            p.add_argument("--expect-hook-sha", required=True)
            p.add_argument("--backups")
            p.add_argument("--accept-reformat", action="store_true")
    r = sub.add_parser("rollback")
    r.add_argument("--receipt", required=True)
    args = ap.parse_args(argv)
    try:
        return {"plan": cmd_plan, "apply": cmd_apply, "verify": cmd_verify, "rollback": cmd_rollback}[args.cmd](args)
    except (ValueError, OSError, KeyError, AttributeError) as exc:
        return refuse("%s: %s" % (type(exc).__name__, exc))


if __name__ == "__main__":
    sys.exit(main())
