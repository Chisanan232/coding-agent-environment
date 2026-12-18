#!/usr/bin/env python3
"""Host-aware resource routing (SPE-261).

A resource coordination request may only reach sessions that share the affected physical host, unless the resource is
explicitly shared. Session visibility, project name, account, username and CPU architecture never prove that two sessions
share a machine: only a verified host id does, and an unknown host id is never assumed equal to anything.

  host-routing.py host-id                          print this host's non-secret id (hash; the raw hardware id is never shown)
  host-routing.py route --request FILE.json        decide targets for one request (read-only, no message is sent)
  host-routing.py docker --context NAME            effective Docker context, endpoint locality and daemon id (read-only)

Pure decision functions (`route`, `objection_applies`, `ack_state`, `docker_scope`) take all facts as arguments so tests need no
real host, daemon or peer.
"""
import argparse
import hashlib
import json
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
        return p.read_text().strip() if p.is_file() else None
    except (OSError, subprocess.SubprocessError):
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
    """Decide who may be asked. request: {kind, resource_host?, shared?}. peers: [{name, host}] (host None = unverified)."""
    kind = request.get("kind")
    scope = scope_of(kind, bool(request.get("shared")))
    out = {"scope": scope, "decision": REFUSE_UNVERIFIED, "targets": [], "excluded": [], "reason": ""}
    if scope == "UNKNOWN":
        out.update(decision=REFUSE_UNKNOWN_KIND, reason="resource kind is not classified; not routed")
        return out
    if scope == "SHARED":
        out.update(decision=CROSS_HOST_ALLOWED, targets=[p["name"] for p in peers], reason="explicitly shared resource")
        return out
    resource_host = request.get("resource_host")
    if not valid_host(origin_host):
        out["reason"] = "origin host not verified"
        out["excluded"] = [{"name": p["name"], "why": "origin unverified"} for p in peers]
        return out
    if not valid_host(resource_host):
        out["reason"] = "resource host not verified"
        out["excluded"] = [{"name": p["name"], "why": "resource host unverified"} for p in peers]
        return out
    if resource_host != origin_host:
        out["reason"] = "resource belongs to another host than the requester"
        out["excluded"] = [{"name": p["name"], "why": "resource not on requester host"} for p in peers]
        return out
    for p in peers:
        h = p.get("host")
        if not valid_host(h):
            out["excluded"].append({"name": p["name"], "why": "peer host unverified"})
        elif h != resource_host:
            out["excluded"].append({"name": p["name"], "why": "peer on another host"})
        else:
            out["targets"].append(p["name"])
    out["decision"] = SAME_HOST_PEERS
    out["reason"] = "host-local resource: same-host peers only"
    return out


def objection_applies(objector_host, resource_host, scope: str) -> bool:
    """An objection blocks only when it comes from a session that shares the resource. For a host-local resource, a busy or
    objecting session on another (or unverified) host never blocks local recovery."""
    if scope == "SHARED":
        return True
    return valid_host(objector_host) and valid_host(resource_host) and objector_host == resource_host


def docker_scope(endpoint: str, daemon_id, local_daemon_ids=()) -> dict:
    """Locality of a Docker endpoint. A unix socket on this host is local; tcp/ssh endpoints are not assumed local. Two
    contexts are the same daemon only when their daemon ids match, never because of equal names or equal architecture."""
    ep = endpoint or ""
    if ep.startswith("unix://") or ep.startswith("npipe://"):
        local = True
    elif ep.startswith(("tcp://", "ssh://", "http://", "https://")):
        local = bool(daemon_id) and daemon_id in set(local_daemon_ids)
    else:
        local = False
    return {"local": local, "daemon_id": daemon_id or None, "verified": bool(daemon_id)}


def same_daemon(a: dict, b: dict):
    """True/False when both daemon ids are known; None (unknown) otherwise."""
    if a.get("daemon_id") and b.get("daemon_id"):
        return a["daemon_id"] == b["daemon_id"]
    return None


def ack_state(request: dict, acks: list, now: float) -> str:
    """Delivery state of a request. An ack counts only when it comes from the targeted peer on the targeted host."""
    targets = {t["name"]: t["host"] for t in request.get("targets", [])}
    if not targets:
        return "NOT_DELIVERED"
    good = {a["peer"] for a in acks if a.get("peer") in targets and a.get("host") == targets[a["peer"]]}
    if set(targets) <= good:
        return "ACKNOWLEDGED"
    if now > request.get("expires", 0):
        return "NOT_DELIVERED" if not request.get("delivered") else "EXPIRED"
    return "DELIVERED" if request.get("delivered") else "CREATED"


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
    cmd = ["docker"] + (["--context", a.context] if a.context else []) + ["info", "--format", "{{.ID}}"]
    try:
        did = subprocess.run(cmd, capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL).stdout.strip() or None
        ep = subprocess.run(["docker", "context", "inspect"] + ([a.context] if a.context else []) +
                            ["--format", "{{.Endpoints.docker.Host}}"], capture_output=True, text=True, timeout=15,
                            stdin=subprocess.DEVNULL).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        did, ep = None, ""
    print(json.dumps(docker_scope(ep, did), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
