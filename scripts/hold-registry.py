#!/usr/bin/env python3
"""Hold registry (SPE-217): every real blocker carries a source, scope, owner, expiry and resume condition.

  hold-registry.py add --kind K --source S --scope SC --owner O --resume-condition TEXT (--expires-hours H | --no-expiry --owner-stop) [--id ID]
  hold-registry.py list [--all]                    active holds (and, with --all, expired and released ones with their state)
  hold-registry.py check --scope SC                exit 1 while an ACTIVE hold covers the scope, 0 otherwise (expired and released holds never block)
  hold-registry.py release --id ID --reason TEXT --by WHO   appends a release event; nothing is ever deleted. An owner_stop or host_denial hold can only be
                                                   released from a terminal (a tool call without one cannot lift the owner's stop or a host refusal). The terminal check guards against accidents and
                                                   unattended tool calls; it is NOT authentication, and --by is an unverified claim

The ledger is an append-only JSON-lines file (~/.cache/coding-agent-environment/holds/ledger.jsonl, mode 0600; CAE_HOLDS_DIR overrides it for tests). State is
derived: the latest event per id wins. A hold WITHOUT an expiry exists only as an explicit owner stop (`--no-expiry --owner-stop`): the owner's own decision to
stop something, kept until the owner releases it; an owner stop can NOT carry an expiry, so it never lapses silently. The first add of an id wins and adds are
serialised by a lock; `check` fails CLOSED when the ledger has a damaged line. Every other kind needs an expiry of at most 30 days, so a stale transient hold (a resource wait, a one-shot
limit, a review gate, a host denial) lapses by itself and is rechecked rather than inherited. Kinds: owner_stop, one_shot, resource, review_gate, host_denial,
policy. This tool records and reports holds; it grants no permission, changes no policy and never overrides a host denial or an owner stop.
"""
import argparse
import fcntl
import json
import posixpath
import os
import re
import sys
import time

KINDS = ("owner_stop", "one_shot", "resource", "review_gate", "host_denial", "policy")
MAX_EXPIRY_HOURS = 30 * 24
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
TEXT_BAD = re.compile(r"[\x00-\x1f]")
FIELD_MAX = 240


def ledger_dir():
    return os.environ.get("CAE_HOLDS_DIR") or os.path.expanduser("~/.cache/coding-agent-environment/holds")


def stamp(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def clean(text):
    return TEXT_BAD.sub(" ", text).strip()[:FIELD_MAX]


def append(event, directory=None):
    directory = directory or ledger_dir()
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd = os.open(os.path.join(directory, "ledger.jsonl"), os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a") as handle:
        handle.write(json.dumps(event, sort_keys=True) + "\n")


def read_ledger(directory=None):
    """(events, damaged line count). A line that does not parse, or is not an add or release event, is counted as damaged."""
    path = os.path.join(directory or ledger_dir(), "ledger.jsonl")
    try:
        with open(path) as handle:
            lines = handle.read().splitlines()
    except FileNotFoundError:
        return [], 0
    except OSError:
        return [], 1   # the ledger exists but cannot be read: counted as damaged, so check fails closed
    events, damaged = [], 0
    for line in lines:
        try:
            doc = json.loads(line)
        except ValueError:
            damaged += 1
            continue
        if isinstance(doc, dict) and isinstance(doc.get("id"), str) and doc.get("event") in ("add", "release"):
            events.append(doc)
        else:
            damaged += 1
    return events, damaged


def read_events(directory=None):
    return read_ledger(directory)[0]


def states(now, directory=None):
    """{id: hold dict with 'state' in active|expired|released}."""
    holds = {}
    for event in read_events(directory):
        if event["event"] == "add":
            holds.setdefault(event["id"], dict(event))   # the FIRST add of an id wins: a later add can neither replace a hold nor clear its release
        elif event["id"] in holds:
            holds[event["id"]].update(released_at=event.get("at"), release_reason=event.get("reason"), released_by_claimed=event.get("by_claimed"))
    for hold in holds.values():
        if hold.get("released_at"):
            hold["state"] = "released"
        elif hold.get("expires") and hold["expires"] <= stamp(now):
            hold["state"] = "expired"
        else:
            hold["state"] = "active"
    return holds


def normalise_scope(scope):
    """The scope with surrounding spaces and trailing slashes removed; None when it is empty, has a `..` or empty segment, or contains a control character."""
    scope = scope.strip()
    if scope == "*":
        return scope
    scope = scope.rstrip("/")
    lead = "/" if scope.startswith("/") else ""
    body = scope[1:] if lead else scope
    # a segment with edge whitespace would normalise differently on a second pass ("x /" -> "x"), so it is refused rather than silently reshaped
    if not body or TEXT_BAD.search(scope) or any(part in ("", "..", ".") or part != part.strip() for part in body.split("/")):
        return None
    result = lead + posixpath.normpath(body)
    return result if normalise_scope_is_stable(result) else None


def normalise_scope_is_stable(scope):
    return scope == scope.strip() and not scope.endswith("/") or scope == "/"


def covers(hold_scope, scope):
    hold_scope, scope = normalise_scope(hold_scope), normalise_scope(scope)
    if hold_scope is None or scope is None:
        return False
    return hold_scope == scope or hold_scope == "*" or scope.startswith(hold_scope + "/")


def cmd_add(args, now):
    for name in ("source", "scope", "owner", "resume_condition"):
        if not clean(getattr(args, name) or ""):
            return refuse("%s is required" % name.replace("_", "-"))
    scope = normalise_scope(args.scope)
    if scope is None:
        return refuse("the scope is empty or has a '..', '.' or empty segment")
    if len(scope) > FIELD_MAX:
        return refuse("the scope is longer than %d characters" % FIELD_MAX)   # clean() would truncate it into a different, broader scope
    if args.kind == "owner_stop" and not (args.no_expiry and args.owner_stop):
        return refuse("an owner stop must be explicit and has no expiry (--kind owner_stop --no-expiry --owner-stop): it never lapses by itself")
    if args.no_expiry:
        if args.kind != "owner_stop" or not args.owner_stop:
            return refuse("only an explicit owner stop (--kind owner_stop --no-expiry --owner-stop) may have no expiry")
        expires = None
    else:
        if args.expires_hours is None or not 0 < args.expires_hours <= MAX_EXPIRY_HOURS:
            return refuse("an expiry of 0 to %d hours is required" % MAX_EXPIRY_HOURS)
        expires = stamp(now + args.expires_hours * 3600)
    ident = args.id or "hold-%d-%s" % (int(now), os.urandom(3).hex())
    if not ID_RE.fullmatch(ident):
        return refuse("malformed id")
    event = {"event": "add", "id": ident, "kind": args.kind, "source": clean(args.source), "scope": scope, "owner": clean(args.owner),
             "resume_condition": clean(args.resume_condition), "created": stamp(now), "expires": expires, "at": stamp(now)}
    os.makedirs(ledger_dir(), mode=0o700, exist_ok=True)
    lock = os.open(os.path.join(ledger_dir(), "ledger.lock"), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)   # the existence check and the append are one step
        if ident in read_states_ids():
            return refuse("id already exists")
        append(event)
    finally:
        os.close(lock)
    print("hold-registry: %s recorded (%s, expires %s)" % (ident, args.kind, expires or "never (owner stop)"))
    return 0


def read_states_ids():
    return {e["id"] for e in read_events() if e["event"] == "add"}


def cmd_list(args, now):
    damaged = read_ledger()[1]
    if damaged:
        print("hold-registry: warning: the ledger has %d damaged line(s)" % damaged, file=sys.stderr)
    shown = [h for h in states(now).values() if args.all or h["state"] == "active"]
    for hold in sorted(shown, key=lambda h: h["created"]):
        print(json.dumps({k: hold.get(k) for k in ("id", "state", "kind", "scope", "owner", "source", "expires", "resume_condition")}, sort_keys=True))
    return 0


def cmd_check(args, now):
    if normalise_scope(args.scope) is None:
        return refuse("malformed scope")
    damaged = read_ledger()[1]
    if damaged:
        print("hold-registry: the ledger has %d damaged line(s); failing closed: treating %s as blocked until the ledger is repaired by the owner" % (damaged, args.scope))
        return 1
    active = [h for h in states(now).values() if h["state"] == "active"]
    unreadable = [h["id"] for h in active if normalise_scope(h["scope"]) is None]
    if unreadable:   # a stored scope the checker cannot read must not silently stop covering anything
        print("hold-registry: active hold(s) %s have an unreadable scope; failing closed: treating %s as blocked until the owner repairs the ledger" % (", ".join(unreadable), args.scope))
        return 1
    blocking = [h for h in active if covers(h["scope"], args.scope)]
    for hold in blocking:
        print("hold-registry: %s (%s) blocks %s until %s; resume when: %s" % (hold["id"], hold["kind"], args.scope, hold["expires"] or "released by the owner", hold["resume_condition"]))
    return 1 if blocking else 0


def cmd_release(args, now):
    holds = states(now)
    if args.id not in holds:
        return refuse("unknown id")
    if holds[args.id]["state"] == "released":
        return refuse("already released")
    if not clean(args.reason or "") or not clean(args.by or ""):
        return refuse("a reason and the releaser's identity are required")
    if holds[args.id]["kind"] in ("owner_stop", "host_denial") and not sys.stdin.isatty():
        return refuse("an owner_stop or host_denial hold can only be released from a terminal")
    append({"event": "release", "id": args.id, "reason": clean(args.reason), "by_claimed": clean(args.by), "at": stamp(now)})
    print("hold-registry: %s released" % args.id)
    return 0


def refuse(why):
    print("hold-registry: refused: " + why, file=sys.stderr)
    return 2


def main(argv=None, now=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    a.add_argument("--kind", required=True, choices=KINDS)
    for name in ("source", "scope", "owner", "resume-condition"):
        a.add_argument("--" + name, required=True)
    a.add_argument("--expires-hours", type=float)
    a.add_argument("--no-expiry", action="store_true")
    a.add_argument("--owner-stop", action="store_true")
    a.add_argument("--id")
    li = sub.add_parser("list")
    li.add_argument("--all", action="store_true")
    c = sub.add_parser("check")
    c.add_argument("--scope", required=True)
    r = sub.add_parser("release")
    r.add_argument("--id", required=True)
    r.add_argument("--reason", required=True)
    r.add_argument("--by", required=True)
    args = ap.parse_args(argv)
    return {"add": cmd_add, "list": cmd_list, "check": cmd_check, "release": cmd_release}[args.cmd](args, time.time() if now is None else now)


if __name__ == "__main__":
    sys.exit(main())
