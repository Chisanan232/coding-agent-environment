#!/usr/bin/env python3
"""Host-aware resource routing (SPE-261).

A resource coordination request may only reach sessions that share the affected physical host, unless the resource is
explicitly shared. Session visibility, project name, account, username and CPU architecture never prove that two sessions
share a machine: only a verified host id does, and an unknown host id is never assumed equal to anything.

  host-routing.py host-id                          print this host's non-secret id (hash; the raw hardware id is never shown)
  host-routing.py route --request FILE.json        decide targets for one request (read-only, no message is sent)
  host-routing.py docker --context NAME            effective Docker context, endpoint locality and daemon id (read-only)

Trust model: the ORIGIN host id is computed locally. Peer and resource host ids arrive from the caller's peer registry and are
only format-checked here, so the registry that supplies them must itself be trusted (written by the owning host's own session).
`docker_scope` cannot prove that a unix socket is not a forwarded socket to another machine; `basis` says so.

Pure decision functions (`route`, `objection_applies`, `ack_state`, `docker_scope`) take all facts as arguments so tests need no
real host, daemon or peer.
"""
import argparse
import hashlib
import json
import os
import pathlib
import platform
import re
import subprocess
import sys

HOST_LOCAL_KINDS = frozenset({"disk", "ram", "swap", "process", "worktree", "docker", "admission", "cache", "port", "tmux"})
SHARED_KINDS = frozenset({"repository", "remote_service", "deployment_target", "cloud_resource", "shared_infrastructure"})

SAME_HOST_PEERS = "SAME_HOST_PEERS"
CROSS_HOST_ALLOWED = "CROSS_HOST_ALLOWED"
REFUSE_UNVERIFIED = "REFUSE_UNVERIFIED"
REFUSE_UNKNOWN_KIND = "REFUSE_UNKNOWN_KIND"

HOST_ID_RE = re.compile(r"^[0-9a-f]{16}$")
ACK_STATES = ("CREATED", "DELIVERED", "ACKNOWLEDGED", "NOT_DELIVERED", "EXPIRED")


def _hash_host(raw: str) -> str:
    return hashlib.sha256(("coding-agent-host-v1:" + raw.strip()).encode()).hexdigest()[:16]


def host_id(raw_provider=None) -> str | None:
    """Stable id of this physical machine, or None when it cannot be established. Only a hash leaves this function."""
    raw = raw_provider() if raw_provider else _raw_hardware_id()
    return _hash_host(raw) if raw and raw.strip() else None


def _raw_hardware_id() -> str | None:
    try:
        if platform.system() == "Darwin":
            out = subprocess.run(["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"], capture_output=True, text=True,
                                 timeout=5, stdin=subprocess.DEVNULL).stdout
            m = re.search(r'"IOPlatformUUID"\s*=\s*"([0-9A-Fa-f-]{36})"', out)
            return m.group(1) if m else None
        p = pathlib.Path("/etc/machine-id")
        v = p.read_text().strip() if p.is_file() else None
        return v if v and v.lower() not in ("uninitialized", "unknown") else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def valid_host(h) -> bool:
    return isinstance(h, str) and bool(HOST_ID_RE.match(h))


def scope_of(kind: str, explicitly_shared: bool = False) -> str:
    """HOST_LOCAL, SHARED or UNKNOWN. A shared kind needs an explicit statement; a host-local kind is never shared."""
    if kind in HOST_LOCAL_KINDS:
        return "HOST_LOCAL"
    if kind in SHARED_KINDS and explicitly_shared:
        return "SHARED"
    return "UNKNOWN"


def route(request: dict, origin_host, peers: list) -> dict:
    """Decide who may be asked. request: {kind, resource_host?, shared?}. peers: [{session, name, host}] (host None = unverified).
    A peer is identified by its unique `session` id; names are labels and may repeat. `targets` are {session, name, host} dicts."""
    out = {"scope": "UNKNOWN", "decision": REFUSE_UNVERIFIED, "targets": [], "excluded": [], "reason": ""}
    kind = request.get("kind")
    if not isinstance(kind, str):
        out.update(decision=REFUSE_UNKNOWN_KIND, reason="resource kind missing or not text; not routed")
        return out
    scope = scope_of(kind, request.get("shared") is True)
    out["scope"] = scope
    ids = [p.get("session") for p in peers]
    if any(not isinstance(i, str) or not i for i in ids) or len(set(ids)) != len(ids):
        out["reason"] = "peers need unique non-empty session ids"
        return out
    if scope == "UNKNOWN":
        out.update(decision=REFUSE_UNKNOWN_KIND, reason="resource kind is not classified; not routed")
        return out

    def item(p):
        return {"session": p["session"], "name": p.get("name", ""), "host": p.get("host")}

    def drop(why):
        out["excluded"] = [{"session": p["session"], "name": p.get("name", ""), "why": why} for p in peers]

    if scope == "SHARED":
        out.update(decision=CROSS_HOST_ALLOWED, targets=[item(p) for p in peers if valid_host(p.get("host"))],
                   reason="explicitly shared resource; peers with an unverified host are not addressed")
        out["excluded"] = [{"session": p["session"], "name": p.get("name", ""), "why": "peer host unverified"}
                           for p in peers if not valid_host(p.get("host"))]
        return out
    resource_host = request.get("resource_host")
    if not valid_host(origin_host):
        out["reason"] = "origin host not verified"
        drop("origin unverified")
        return out
    if not valid_host(resource_host):
        out["reason"] = "resource host not verified"
        drop("resource host unverified")
        return out
    if resource_host != origin_host:
        out["reason"] = "resource belongs to another host than the requester"
        drop("resource not on requester host")
        return out
    for p in peers:
        h = p.get("host")
        if not valid_host(h):
            out["excluded"].append({"session": p["session"], "name": p.get("name", ""), "why": "peer host unverified"})
        elif h != resource_host:
            out["excluded"].append({"session": p["session"], "name": p.get("name", ""), "why": "peer on another host"})
        else:
            out["targets"].append(item(p))
    out["decision"] = SAME_HOST_PEERS
    out["reason"] = "host-local resource: same-host peers only" if out["targets"] else "no verified same-host peer; nothing sent"
    return out


def objection_applies(objector_host, resource_host, scope: str) -> bool:
    """An objection blocks only when it comes from a session that shares the resource. For a host-local resource, a busy or
    objecting session on another (or unverified) host never blocks local recovery."""
    if scope == "SHARED":
        return True
    return valid_host(objector_host) and valid_host(resource_host) and objector_host == resource_host


def docker_scope(endpoint: str, daemon_id, local_daemon_ids=()) -> dict:
    """Locality of a Docker endpoint. `local` is True only with a daemon id: a unix socket with an id is local (basis says a forwarded
    socket cannot be ruled out); a tcp/ssh endpoint is local only if that daemon id is already known to run on this host."""
    ep = endpoint or ""
    verified = bool(daemon_id)
    if ep.startswith(("unix://", "npipe://")):
        local, basis = verified, "unix-socket-forwarding-not-excluded"
    elif ep.startswith(("tcp://", "ssh://", "http://", "https://")):
        local, basis = verified and daemon_id in set(local_daemon_ids), "network-endpoint"
    else:
        local, basis = False, "unknown-endpoint"
    return {"local": local, "daemon_id": daemon_id or None, "verified": verified, "basis": basis}


def docker_resource_host(scope: dict, own_host):
    """The host a Docker resource belongs to: this host only when the daemon is verified local; otherwise unknown (None)."""
    return own_host if scope.get("local") and valid_host(own_host) else None


def same_daemon(a: dict, b: dict):
    """True/False when both daemon ids are known; None (unknown) otherwise. Equal ids are not proof of one host (cloned images)."""
    if a.get("daemon_id") and b.get("daemon_id"):
        return a["daemon_id"] == b["daemon_id"]
    return None


def ack_state(request: dict, acks: list, now: float) -> str:
    """Delivery state of one request. request: {id, created, expires, targets:[{session, host}], delivered}. An ack counts only
    when it names this request id, comes from a targeted session with its targeted host, and is dated inside [created, expires]."""
    targets = {t["session"]: t["host"] for t in request.get("targets", []) if isinstance(t, dict) and "session" in t}
    if not targets:
        return "NOT_DELIVERED"
    lo, hi = request.get("created", 0), request.get("expires", 0)
    good = {a.get("session") for a in acks
            if a.get("request") == request.get("id") and a.get("session") in targets and a.get("host") == targets[a["session"]]
            and isinstance(a.get("at"), (int, float)) and lo <= a["at"] <= hi}
    if set(targets) <= good:
        return "ACKNOWLEDGED"
    delivered = bool(request.get("delivered")) or bool(good)
    if now > hi:
        return "EXPIRED" if delivered else "NOT_DELIVERED"
    return "DELIVERED" if delivered else "CREATED"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("host-id")
    r = sub.add_parser("route")
    r.add_argument("--request", required=True)
    d = sub.add_parser("docker")
    d.add_argument("--context", default=None)
    a = ap.parse_args(argv)
    if a.cmd == "host-id":
        h = host_id()
        print(h or "UNVERIFIED")
        return 0 if h else 1
    if a.cmd == "route":
        doc = json.loads(pathlib.Path(a.request).read_text())
        print(json.dumps(route(doc["request"], host_id(), doc.get("peers", [])), indent=1, sort_keys=True))
        return 0
    ctx = a.context
    if ctx is not None and (not ctx or ctx.startswith("-")):
        print(json.dumps({"local": False, "error": "invalid context name"}))
        return 2
    # DOCKER_HOST overrides the context for every docker command, so it decides the effective endpoint when no context is named.
    override = os.environ.get("DOCKER_HOST") if ctx is None else None
    try:
        if override:
            ep = override
        else:
            r = subprocess.run(["docker", "context", "inspect"] + ([ctx] if ctx else []) +
                               ["--format", "{{.Endpoints.docker.Host}}"], capture_output=True, text=True, timeout=15,
                               stdin=subprocess.DEVNULL)
            ep = r.stdout.strip() if r.returncode == 0 else ""
        i = subprocess.run(["docker"] + (["--context", ctx] if ctx else []) + ["info", "--format", "{{.ID}}"],
                           capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL)
        did = i.stdout.strip() if i.returncode == 0 and i.stdout.strip() not in ("", "<no value>") else None
    except (OSError, subprocess.SubprocessError):
        did, ep = None, ""
    print(json.dumps(docker_scope(ep, did), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
