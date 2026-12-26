#!/usr/bin/env python3
"""Writer for the trusted task state that .claude/hooks/stop-continue.py reads (SPE-217).

  continuation-state.py set --session ID --item ITEM --status {actionable,waiting,owner_only,unknown,done} [--title T] [--progress TOKEN]
                            [--expires-hours H] [--max-per-item N] [--max-total N] [--dedup-s S]
  continuation-state.py enroll --session ID --item ITEM [--title T] [--progress TOKEN] [--expires-hours H]   (a session's first state; refuses if one is live)
  continuation-state.py handoff --session ID --from ITEM --to ITEM [--title T] [--progress TOKEN] --receipt TEXT   (a phase handoff: needs --from actionable)
  continuation-state.py manual-stop --session ID     (the hook then lets the session stop and never restarts it)
  continuation-state.py resume --session ID          (moves the manual-stop marker aside; needs a terminal, so a shell tool cannot clear a user's stop)
  continuation-state.py budget-reset --session ID    (moves the runtime counters aside; needs a terminal; also the repair for a damaged counter file)
  continuation-state.py show --session ID

The state lives in ~/.cache/coding-agent-environment/continuation (override CAE_CONTINUATION_DIR for tests), mode 0600. Only this tool and the
owning session's own tooling write it; nothing is taken from a transcript. `progress` is an opaque token that must change when real progress is
made (for example a commit or CI run id), so a continuation that achieves nothing is not repeated. The default expiry is 6 hours and at most 24 (the
hook enforces the same cap). `enroll` creates a session's state, `handoff` is the audited phase change (the finished item becomes `done`, the next
becomes `actionable`, one line with the SHA-256 of the receipt text goes to handoffs.jsonl), and each ITEM carries its own expiry and renewing or writing one item never renews another (a stale actionable item stays stale), so a state that is not renewed simply expires, after which
the session stops normally. The writer is a same-user tool: see the trust limit in .claude/hooks/stop-continue.py.
Refused: an unknown status, a malformed id, an expiry beyond 24 hours. The tool never writes outside the continuation directory.
"""
import argparse
import importlib.util
import json
import os
import pathlib
import sys
import time

_spec = importlib.util.spec_from_file_location("stop_continue", pathlib.Path(__file__).resolve().parent.parent / ".claude/hooks/stop-continue.py")
hook = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hook)

MAX_EXPIRY_HOURS = 24   # the hook enforces the same cap
DEFAULT_EXPIRY_HOURS = 6


import contextlib


@contextlib.contextmanager
def locked(directory, session):
    """The same per-session lock the hook takes, so a writer and a Stop event (or two writers) never interleave."""
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd = hook.open_lock(directory, session)
    try:
        yield
    finally:
        os.close(fd)


def stamp(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def state_path(directory, session):
    return os.path.join(directory, session + ".json")


def build_item(args, previous, now):
    title = args.title if args.title is not None else (previous or {}).get("title", "")
    return {"id": args.item, "title": hook.TITLE_BAD.sub("?", title)[:120], "status": args.status, "progress": args.progress or "",
            "expires": stamp(now + args.expires_hours * 3600)}


def apply_limits(args, doc):
    for key in ("max_per_item", "max_total", "dedup_s"):
        value = getattr(args, key, None)
        if value is not None:
            if not 0 <= value <= hook.HARD_LIMITS[key]:
                return "%s must be between 0 and %d" % (key, hook.HARD_LIMITS[key])
            doc.setdefault("limits", {})[key] = value
    return None


def cmd_set(args, directory, now):
    if not hook.SESSION_RE.fullmatch(args.session) or not hook.ID_RE.fullmatch(args.item) or not hook.PROGRESS_RE.fullmatch(args.progress or ""):
        return refuse("malformed session, item or progress")
    if not 0 < args.expires_hours <= MAX_EXPIRY_HOURS:
        return refuse("expiry must be between 0 and %d hours" % MAX_EXPIRY_HOURS)
    with locked(directory, args.session):
        doc, _ = hook.read_small(state_path(directory, args.session))
        doc = doc or {"schema": 2, "session": args.session, "items": [], "limits": {}}
        doc["schema"] = 2
        doc.pop("expires", None)   # expiry is per item; a document-level date would let one item's renewal revive another
        previous = next((i for i in doc.get("items") or [] if isinstance(i, dict) and i.get("id") == args.item), None)
        items = [i for i in doc.get("items") or [] if isinstance(i, dict) and i.get("id") != args.item]
        items.append(build_item(args, previous, now))
        doc["items"] = items[-32:]
        bad = apply_limits(args, doc)
        if bad:
            return refuse(bad)
        clean, why = hook.validate_state(doc, args.session, now)
        if clean is None:
            return refuse("resulting state is invalid: " + why)
        hook.write_atomic(state_path(directory, args.session), doc)
    print("continuation-state: %s %s -> %s (this item expires %s; other items are not renewed)" % (args.session[:12], args.item, args.status, items[-1]["expires"]))
    return 0


def cmd_enroll(args, directory, now):
    if not hook.SESSION_RE.fullmatch(args.session):
        return refuse("malformed session")
    with locked(directory, args.session):
        doc, _ = hook.read_small(state_path(directory, args.session))
        if doc is not None and hook.validate_state(doc, args.session, now)[0] is not None:
            return refuse("a live state already exists for this session; use set or handoff")
        if doc is not None:   # an expired or invalid state is moved aside, never deleted
            os.replace(state_path(directory, args.session), state_path(directory, args.session) + ".replaced-" + stamp(now).replace(":", ""))
    args.status = "actionable"
    return cmd_set(args, directory, now)


def cmd_handoff(args, directory, now):
    import hashlib
    if not hook.SESSION_RE.fullmatch(args.session) or not hook.ID_RE.fullmatch(args.to_item) or not hook.ID_RE.fullmatch(args.from_item):
        return refuse("malformed session or item")
    if not hook.PROGRESS_RE.fullmatch(args.progress or "") or not 0 < args.expires_hours <= MAX_EXPIRY_HOURS:
        return refuse("malformed progress or expiry")
    if not args.receipt or len(args.receipt) > 200:
        return refuse("a receipt of 1 to 200 characters is required")
    with locked(directory, args.session):
        doc, why = hook.read_small(state_path(directory, args.session))
        clean, why = hook.validate_state(doc, args.session, now) if doc is not None else (None, "no state")
        if clean is None:
            return refuse("no live state to hand off from (%s)" % why)
        current = {i["id"]: i for i in clean["items"]}
        if args.from_item not in current or current[args.from_item]["status"] != "actionable":
            return refuse("--from must be a currently actionable item")
        doc["schema"] = 2
        doc.pop("expires", None)
        prior = {i.get("id"): i for i in doc.get("items") or [] if isinstance(i, dict)}
        items = [i for i in doc["items"] if isinstance(i, dict) and i.get("id") not in (args.from_item, args.to_item)]
        items.append(dict(prior[args.from_item], status="done", progress=args.progress or prior[args.from_item].get("progress", ""),
                          expires=stamp(now + args.expires_hours * 3600)))
        items.append({"id": args.to_item, "title": hook.TITLE_BAD.sub("?", args.title_next or "")[:120], "status": "actionable",
                      "progress": args.progress or "", "expires": stamp(now + args.expires_hours * 3600)})
        doc["items"] = items[-32:]
        clean, why = hook.validate_state(doc, args.session, now)
        if clean is None:
            return refuse("resulting state is invalid: " + why)       # nothing was written and no audit line exists
        hook.write_atomic(state_path(directory, args.session), doc)    # ONE write for both item changes
        line = {"ts": stamp(now), "session": args.session[:12], "from": args.from_item, "to": args.to_item,
                "receipt_sha256": hashlib.sha256(args.receipt.encode()).hexdigest(), "receipt": hook.TITLE_BAD.sub("?", args.receipt)[:80]}
        fd = os.open(os.path.join(directory, "handoffs.jsonl"), os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a") as handle:
            handle.write(json.dumps(line, sort_keys=True) + "\n")
    print("continuation-state: handoff %s -> %s recorded (receipt sha256 %s...)" % (args.from_item, args.to_item, line["receipt_sha256"][:12]))
    return 0


def cmd_budget_reset(args, directory, now):
    if not hook.SESSION_RE.fullmatch(args.session):
        return refuse("malformed session")
    if not sys.stdin.isatty():
        return refuse("budget-reset needs a terminal (a tool call without one cannot grant a session more continuations)")
    with locked(directory, args.session):
        path = os.path.join(directory, args.session + ".runtime.json")
        if os.path.lexists(path):
            os.replace(path, path + ".reset-" + stamp(now).replace(":", ""))   # moved aside, never deleted
    print("continuation-state: continuation budget reset for %s" % args.session[:12])
    return 0


def cmd_manual_stop(args, directory, now):
    if not hook.SESSION_RE.fullmatch(args.session):
        return refuse("malformed session")
    hook.write_atomic(os.path.join(directory, args.session + ".stop"), {"at": stamp(now)})
    print("continuation-state: manual stop recorded for %s" % args.session[:12])
    return 0


def cmd_resume(args, directory, now):
    if not hook.SESSION_RE.fullmatch(args.session):
        return refuse("malformed session")
    if not sys.stdin.isatty():
        return refuse("resume clears a manual stop and needs a terminal (a tool call without one cannot override the user)")
    marker = os.path.join(directory, args.session + ".stop")
    if os.path.lexists(marker):
        os.replace(marker, marker + ".cleared-" + stamp(now).replace(":", ""))   # moved aside, never deleted
    print("continuation-state: manual stop cleared for %s" % args.session[:12])
    return 0


def cmd_show(args, directory, now):
    doc, why = hook.read_small(state_path(directory, args.session))
    print(json.dumps(doc if doc else {"state": None, "why": why}, sort_keys=True, indent=1))
    return 0


def refuse(why):
    print("continuation-state: refused: " + why, file=sys.stderr)
    return 2


def main(argv=None, now=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("set")
    s.add_argument("--session", required=True)
    s.add_argument("--item", required=True)
    s.add_argument("--status", required=True, choices=hook.STATUSES)
    s.add_argument("--title")
    s.add_argument("--progress", default="")
    s.add_argument("--expires-hours", type=float, default=DEFAULT_EXPIRY_HOURS)
    s.add_argument("--max-per-item", dest="max_per_item", type=int)
    s.add_argument("--max-total", dest="max_total", type=int)
    s.add_argument("--dedup-s", dest="dedup_s", type=int)
    for name in ("enroll", "handoff"):
        q = sub.add_parser(name)
        q.add_argument("--session", required=True)
        q.add_argument("--progress", default="")
        q.add_argument("--title")
        q.add_argument("--expires-hours", type=float, default=DEFAULT_EXPIRY_HOURS)
        q.add_argument("--max-per-item", dest="max_per_item", type=int)
        q.add_argument("--max-total", dest="max_total", type=int)
        q.add_argument("--dedup-s", dest="dedup_s", type=int)
        if name == "enroll":
            q.add_argument("--item", required=True)
        else:
            q.add_argument("--from", dest="from_item", required=True)
            q.add_argument("--to", dest="to_item", required=True)
            q.add_argument("--title-next", dest="title_next", default="")
            q.add_argument("--receipt", required=True)
    for name in ("manual-stop", "resume", "show", "budget-reset"):
        sub.add_parser(name).add_argument("--session", required=True)
    args = ap.parse_args(argv)
    if not hook.SESSION_RE.fullmatch(args.session):   # every command: no filesystem access happens with a malformed session id
        return refuse("malformed session")
    directory = hook.state_dir()
    handler = {"set": cmd_set, "enroll": cmd_enroll, "handoff": cmd_handoff, "manual-stop": cmd_manual_stop, "resume": cmd_resume, "show": cmd_show, "budget-reset": cmd_budget_reset}[args.cmd]
    return handler(args, directory, time.time() if now is None else now)


if __name__ == "__main__":
    sys.exit(main())
