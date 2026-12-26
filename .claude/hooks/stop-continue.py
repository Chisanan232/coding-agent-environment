#!/usr/bin/env python3
"""Scoped Stop continuation hook for the main Claude Code session on an M3 host (SPE-217).

Claude Code runs a Stop hook when the main agent finishes responding. The hook may answer `{"decision": "block", "reason": "..."}`
(exit 0) to make the agent continue with `reason` as its next instruction; printing nothing lets the session stop. The hook input
is JSON on stdin with `session_id`, `transcript_path`, `cwd`, `hook_event_name` and `stop_hook_active` (true while the agent is
already continuing because of a Stop hook). A user interrupt does not run Stop hooks, so a manual stop is never overridden by
the hook itself; a recorded manual stop is honoured too.

What this hook trusts, and what it never does:
- It continues a session ONLY from trusted structured local task state: `<dir>/<session_id>.json`, written by
  scripts/continuation-state.py (0600, owned by the user, no symlink, at most 16 KiB, schema 1, not expired). No state, an
  unreadable or malformed state, an unknown item status, an expired state, a manual stop, or a non-M3 host means the session stops
  normally.
- It NEVER reads `transcript_path`, the prompt, or any model output, and never executes any text it is given. The text it feeds the
  agent is a fixed template plus the item id and a title restricted to a conservative character set and length, taken from the
  trusted state.
- It continues only an item whose status is `actionable`. `waiting` (a live dependency), `owner_only`, `unknown` and `done` items never
  restart a session; a state with no actionable item lets the session stop. Independent actionable work is continued even while another
  item waits.
- Loop bounds, all from the hook's own runtime counters (`<dir>/<session_id>.runtime.json`): at most `max_per_item` continuations per
  item, at most `max_total` per session, no second continuation of an item whose `progress` token has not changed (no progress), none
  within `dedup_s` seconds of the previous one, and none while `stop_hook_active` is true unless the progress token changed.
- It changes no permission, auto-mode or other hook, makes no network call, starts no process, and fails open: any error lets the
  session stop.

Intel hosts and every other platform are out of scope: the hook does nothing unless it runs on Darwin arm64.
"""
import json
import os
import platform
import re
import stat
import sys
import tempfile
import time

DEFAULT_DIR = os.path.expanduser("~/.cache/coding-agent-environment/continuation")
STATUSES = ("actionable", "waiting", "owner_only", "unknown", "done")
SESSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{7,63}")
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
TITLE_BAD = re.compile(r"[^A-Za-z0-9 ._:/#,()+-]")
PROGRESS_RE = re.compile(r"[A-Za-z0-9._:+/-]{0,64}")
MAX_BYTES = 16 * 1024
DEFAULT_LIMITS = {"max_per_item": 3, "max_total": 10, "dedup_s": 30}
HARD_LIMITS = {"max_per_item": 10, "max_total": 50, "dedup_s": 3600}   # a state file can lower, never raise past these
RECEIPT_MAX = 256 * 1024


def state_dir():
    return os.environ.get("CAE_CONTINUATION_DIR") or DEFAULT_DIR


def host_ok():
    return platform.system() == "Darwin" and platform.machine() == "arm64"


def read_small(path):
    """(dict, None) or (None, why): regular file, no symlink, user-owned, not group/other writable, at most MAX_BYTES, JSON object."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        return None, "unreadable (%s)" % type(exc).__name__
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o022 or st.st_size > MAX_BYTES:
            return None, "not a private regular file within the size cap"
        data = os.read(fd, MAX_BYTES + 1)
    finally:
        os.close(fd)
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, "not JSON"
    return (doc, None) if isinstance(doc, dict) else (None, "not an object")


def write_atomic(path, doc):
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(doc, handle, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def parse_time(text):
    try:
        return time.mktime(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ")) - time.timezone
    except (TypeError, ValueError):
        return None


def validate_state(doc, session_id, now):
    """(clean state, None) or (None, why). Anything not exactly understood is refused: an unknown status never restarts a session."""
    if doc.get("schema") != 1 or doc.get("session") != session_id:
        return None, "schema or session mismatch"
    expires = parse_time(doc.get("expires"))
    if expires is None or expires <= now:
        return None, "state expired or has no valid expiry"
    items = doc.get("items")
    if not isinstance(items, list) or not 0 < len(items) <= 32:
        return None, "no items"
    clean, seen = [], set()
    for item in items:
        if not isinstance(item, dict) or item.get("status") not in STATUSES:
            return None, "unknown item status"
        ident, progress = item.get("id"), item.get("progress", "")
        if not isinstance(ident, str) or not ID_RE.fullmatch(ident) or ident in seen or not isinstance(progress, str) or not PROGRESS_RE.fullmatch(progress):
            return None, "malformed item"
        seen.add(ident)
        title = item.get("title", "")
        title = TITLE_BAD.sub("?", title if isinstance(title, str) else "")[:120]
        clean.append({"id": ident, "title": title, "status": item["status"], "progress": progress})
    limits = dict(DEFAULT_LIMITS)
    for key, value in (doc.get("limits") or {}).items() if isinstance(doc.get("limits"), dict) else ():
        if key in limits and isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= HARD_LIMITS[key]:
            limits[key] = value
    return {"manual_stop": doc.get("manual_stop") is True, "items": clean, "limits": limits}, None


def decide(event, state, runtime, now):
    """(action, why, item, new_runtime): action is 'continue' or 'stop'. Pure."""
    runtime = {"total": int(runtime.get("total", 0)), "items": dict(runtime.get("items") or {}), "last": float(runtime.get("last", 0))}
    if state["manual_stop"]:
        return "stop", "manual stop recorded", None, runtime
    actionable = [i for i in state["items"] if i["status"] == "actionable"]
    if not actionable:
        return "stop", "no actionable item", None, runtime
    limits = state["limits"]
    if runtime["total"] >= limits["max_total"]:
        return "stop", "session continuation budget spent", None, runtime
    if now - runtime["last"] < limits["dedup_s"]:
        return "stop", "continued too recently", None, runtime
    for item in actionable:
        seen = runtime["items"].get(item["id"]) or {}
        count = int(seen.get("count", 0))
        if count >= limits["max_per_item"]:
            continue
        if count and seen.get("progress") == item["progress"]:
            continue   # no progress since the last continuation of this item
        runtime["total"] += 1
        runtime["last"] = now
        runtime["items"][item["id"]] = {"count": count + 1, "progress": item["progress"]}
        return "continue", "actionable", item, runtime
    return "stop", "every actionable item is spent or made no progress", None, runtime


def reason_text(item):
    return ("NCC continuation (item %s): the trusted local task state lists this item as actionable: %s. Continue it now and keep advancing "
            "independent work. Stop only when it is done, waiting on a live dependency, or owner-only, and update the task state when its status "
            "changes." % (item["id"], item["title"] or "(no title)"))


def receipt(directory, session_id, action, why, item):
    path = os.path.join(directory, "receipts.jsonl")
    try:
        if os.path.exists(path) and os.path.getsize(path) > RECEIPT_MAX:
            os.replace(path, path + ".1")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a") as handle:
            handle.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "session": session_id[:12], "action": action,
                                     "why": why, "item": item["id"] if item else None}) + "\n")
    except OSError:
        pass


def main(stdin=None, stdout=None, now=None):
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    try:
        event = json.loads(stdin.read(1 << 20) or "{}")
        session_id = event.get("session_id") if isinstance(event, dict) else None
        if not isinstance(session_id, str) or not SESSION_RE.fullmatch(session_id) or not host_ok():
            return 0
        directory, now = state_dir(), time.time() if now is None else now
        if os.path.lexists(os.path.join(directory, "STOP")) or os.path.lexists(os.path.join(directory, session_id + ".stop")):
            return 0
        doc, why = read_small(os.path.join(directory, session_id + ".json"))
        if doc is None:
            return 0
        state, why = validate_state(doc, session_id, now)
        if state is None:
            receipt(directory, session_id, "stop", why, None)
            return 0
        runtime, _ = read_small(os.path.join(directory, session_id + ".runtime.json"))
        action, why, item, runtime = decide(event, state, runtime or {}, now)
        if action != "continue":
            receipt(directory, session_id, "stop", why, None)
            return 0
        write_atomic(os.path.join(directory, session_id + ".runtime.json"), runtime)   # spent BEFORE the answer: a crash still counts
        receipt(directory, session_id, "continue", why, item)
        stdout.write(json.dumps({"decision": "block", "reason": reason_text(item)}))
        return 0
    except Exception:   # fail open: a broken hook must never trap a session
        return 0


if __name__ == "__main__":
    sys.exit(main())
