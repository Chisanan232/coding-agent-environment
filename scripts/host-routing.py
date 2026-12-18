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

`local_peers` finds same-host peer sessions from `claude agents --json`, accepting one only when its process and its private
socket are provably this user's on this machine; anything else gets host None. A failed or unparseable listing is UNVERIFIED,
never an empty "no peers" answer. `caller_is` checks a claimed session identity against the process tree. The sockets are only
stat'ed, never connected to, and the environment, command lines and tokens are never read into output.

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
import shutil
import stat
import subprocess
import sys
import time

HOST_LOCAL_KINDS = frozenset({"disk", "ram", "swap", "process", "worktree", "docker", "admission", "cache", "port", "tmux"})
SHARED_KINDS = frozenset({"repository", "remote_service", "deployment_target", "cloud_resource", "shared_infrastructure"})

SAME_HOST_PEERS = "SAME_HOST_PEERS"
CROSS_HOST_ALLOWED = "CROSS_HOST_ALLOWED"
REFUSE_UNVERIFIED = "REFUSE_UNVERIFIED"
REFUSE_UNKNOWN_KIND = "REFUSE_UNKNOWN_KIND"

HOST_ID_RE = re.compile(r"[0-9a-f]{16}")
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
        return v if v and re.fullmatch(r"[0-9a-fA-F]{32}", v) and len(set(v.lower())) > 1 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def valid_host(h) -> bool:
    return isinstance(h, str) and bool(HOST_ID_RE.fullmatch(h))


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
    if not isinstance(request, dict) or not isinstance(peers, list) or not all(isinstance(p, dict) for p in peers):
        out["reason"] = "malformed request or peers"
        return out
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


DEFAULT_SOCKETS = ("/var/run/docker.sock", ".docker/run/docker.sock", ".docker/desktop/docker.sock")


def docker_scope(endpoint: str, daemon_id, local_daemon_ids=(), home: str | None = None) -> dict:
    """Locality of a Docker endpoint. `local` is True only with a daemon id AND an endpoint that is provably this host: a unix
    socket at a default path (a forward such as `ssh -L` or colima to another machine uses another path; this is a path check,
    not proof, so `basis` records it) or a network endpoint whose daemon id is already known to run on this host."""
    ep = endpoint or ""
    verified = bool(daemon_id)
    home = home if home is not None else os.path.expanduser("~")
    if ep.startswith("unix://"):
        path = ep[len("unix://"):]
        default = path == DEFAULT_SOCKETS[0] or any(path == os.path.join(home, d) for d in DEFAULT_SOCKETS[1:])
        local, basis = verified and default, ("default-socket-path" if default else "nonstandard-socket-path-not-local")
    elif ep.startswith("npipe://"):
        local, basis = False, "npipe-unverified"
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


def _num(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and x == x


def ack_state(request: dict, acks: list, now: float) -> str:
    """Delivery state of one request. request: {id, created, expires, targets:[{session, host}], delivered}. Fails closed: an
    incomplete request, a malformed target or a missing window gives NOT_DELIVERED. An ack counts only when it names this request
    id, comes from a targeted session with its (valid) targeted host, and is dated inside [created, min(expires, now)]."""
    if not isinstance(request, dict) or not isinstance(acks, list):
        return "NOT_DELIVERED"
    rid, lo, hi = request.get("id"), request.get("created"), request.get("expires")
    raw = request.get("targets")
    if not (isinstance(rid, str) and rid and _num(lo) and _num(hi) and lo < hi and _num(now) and isinstance(raw, list) and raw):
        return "NOT_DELIVERED"
    targets = {}
    for t in raw:
        if not (isinstance(t, dict) and isinstance(t.get("session"), str) and t["session"] and valid_host(t.get("host"))):
            return "NOT_DELIVERED"
        targets[t["session"]] = t["host"]
    good = set()
    for a in acks:
        if (isinstance(a, dict) and a.get("request") == rid and a.get("session") in targets and valid_host(a.get("host"))
                and a["host"] == targets[a["session"]] and _num(a.get("at")) and lo <= a["at"] <= min(hi, now)):
            good.add(a["session"])
    if set(targets) <= good:
        return "ACKNOWLEDGED"
    delivered = request.get("delivered") is True or bool(good)
    if now > hi:
        return "EXPIRED" if delivered else "NOT_DELIVERED"
    return "DELIVERED" if delivered else "CREATED"

SOCK_DIR = "/tmp/cc-socks"
START_TOLERANCE_S = 10  # ps start time has 1 s granularity and the session records startedAt a moment after exec
MAX_CHAIN = 64
OK, UNVERIFIED = "OK", "UNVERIFIED"


def _etime_seconds(text: str) -> int | None:
    """ps etime `[[dd-]hh:]mm:ss` to seconds. Elapsed time is timezone- and DST-independent, unlike lstart."""
    m = re.fullmatch(r"(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+)", text.strip())
    if not m:
        return None
    d, h, mi, se = (int(x or 0) for x in m.groups())
    return ((d * 24 + h) * 60 + mi) * 60 + se


def _claude_bin() -> str | None:
    """Absolute path of the claude CLI: HOST_ROUTING_CLAUDE_BIN if set (must be an absolute executable), else PATH lookup."""
    cfg = os.environ.get("HOST_ROUTING_CLAUDE_BIN")
    cand = cfg if cfg else shutil.which("claude")
    return cand if cand and os.path.isabs(cand) and os.access(cand, os.X_OK) else None


def _valid_pid(pid) -> bool:
    return isinstance(pid, int) and not isinstance(pid, bool) and pid > 0


class Probe:
    """Every process/file/env fact `local_peers` and `caller_is` need, so tests can substitute them.

    Trust assumption: all checks are same-uid. A same-uid process could create a 0600 socket or fake a listing, so a socket that
    exists does not prove it belongs to that pid; this only separates this user's local sessions from other hosts and users."""

    def agents_json(self) -> str | None:
        exe = _claude_bin()
        if exe is None:
            return None
        try:
            r = subprocess.run([exe, "agents", "--json"], capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            return None
        return r.stdout if r.returncode == 0 else None

    def uid(self) -> int:
        return os.geteuid()

    def _ps(self, pid: int):
        """(uid, stat, elapsed_seconds, ppid) from one ps call, or None."""
        if not _valid_pid(pid):
            return None
        try:
            out = subprocess.run(["ps", "-o", "uid=,stat=,etime=,ppid=", "-p", str(pid)], capture_output=True, text=True,
                                 timeout=5, stdin=subprocess.DEVNULL, env={"LC_ALL": "C", "PATH": "/bin:/usr/bin"}).stdout.split()
            if len(out) != 4:
                return None
            el = _etime_seconds(out[2])
            return (int(out[0]), out[1], el, int(out[3])) if el is not None else None
        except (OSError, ValueError, subprocess.SubprocessError):
            return None

    def alive(self, pid: int) -> bool:
        """Exists, is owned by this uid (not inferred from EPERM) and is not a zombie."""
        info = self._ps(pid)
        return info is not None and info[0] == self.uid() and not info[1].startswith("Z")

    def now(self) -> float:
        return time.time()

    def start_time(self, pid: int) -> float | None:
        """Process start as epoch seconds, from elapsed time (no timezone involved), or None."""
        info = self._ps(pid)
        return self.now() - info[2] if info else None

    def parent(self, pid: int) -> int | None:
        info = self._ps(pid)
        return info[3] if info else None

    def lstat(self, path: str):
        try:
            return os.lstat(path)
        except OSError:
            return None

    def own_pid(self) -> int:
        return os.getpid()

    def session_env(self) -> str | None:
        return os.environ.get("CLAUDE_CODE_SESSION_ID")


def _private_socket(probe, pid: int) -> bool:
    uid = probe.uid()
    d = probe.lstat(SOCK_DIR)
    if d is None or not stat.S_ISDIR(d.st_mode) or d.st_uid != uid or stat.S_IMODE(d.st_mode) != 0o700:
        return False
    sk = probe.lstat(f"{SOCK_DIR}/{pid}.sock")
    return sk is not None and stat.S_ISSOCK(sk.st_mode) and sk.st_uid == uid and stat.S_IMODE(sk.st_mode) == 0o600


def _same_host_session(probe, s: dict) -> bool:
    pid, started = s.get("pid"), s.get("startedAt")
    if not _valid_pid(pid) or not _num(started) or not probe.alive(pid):
        return False
    t = probe.start_time(pid)
    if t is None or abs(t - started / 1000.0) > START_TOLERANCE_S:
        return False
    return _private_socket(probe, pid)


def local_peers(probe: Probe | None = None, own_host=None) -> dict:
    """Sessions from `claude agents --json` with host = this host only when proven same-host, else None (route() drops them).
    Returns {status, reason, peers:[{session, name, host, pid, kind, state}]}. status UNVERIFIED (peers empty) when the listing
    failed or is unparseable: that means "unknown", never "no peers". Peers are keyed by sessionId; names may repeat."""
    probe = probe or Probe()
    out = {"status": UNVERIFIED, "reason": "", "peers": []}
    raw = probe.agents_json()
    if raw is None:
        out["reason"] = "claude agents failed or timed out"
        return out
    try:
        doc = json.loads(raw)
    except ValueError:
        doc = None
    if not isinstance(doc, list) or not all(isinstance(s, dict) for s in doc):
        out["reason"] = "claude agents output unparseable"
        return out
    ids = [s.get("sessionId") for s in doc]
    if any(not isinstance(i, str) or not i for i in ids) or len(set(ids)) != len(ids):
        out["reason"] = "sessions need unique non-empty sessionId"
        return out
    pids = [s.get("pid") for s in doc if _valid_pid(s.get("pid"))]
    if len(set(pids)) != len(pids):
        out["reason"] = "duplicate pids across sessions"
        return out
    me = own_host if own_host is not None else host_id()
    for s in doc:
        same = _same_host_session(probe, s)
        out["peers"].append({"session": s["sessionId"], "name": s.get("name") if isinstance(s.get("name"), str) else "",
                             "host": me if same and valid_host(me) else None, "pid": s["pid"] if same else None,
                             "started_at": s["startedAt"] if same else None,
                             "kind": s["kind"] if isinstance(s.get("kind"), str) else None,
                             "state": s["status"] if isinstance(s.get("status"), str) else None})
    out["status"], out["reason"] = OK, "listing parsed; host set only for proven same-host sessions"
    return out


def caller_is(session_id: str, probe: Probe | None = None) -> bool:
    """True only when the caller's session env id equals `session_id` AND the caller's parent-process chain reaches that
    session's verified local pid. The same-host proof is always recomputed here (a caller cannot supply peers), and is repeated
    after the chain walk so a pid reused meanwhile is rejected. Fails closed on an unverified listing, an unproven session or a
    broken chain. Same-uid trust assumption: see Probe."""
    probe = probe or Probe()
    if not isinstance(session_id, str) or not session_id or probe.session_env() != session_id:
        return False
    listing = local_peers(probe)
    if listing.get("status") != OK:
        return False
    target = next((p for p in listing["peers"] if p["session"] == session_id and p.get("host") and p.get("pid")), None)
    if target is None:
        return False
    pid, seen, reached = probe.own_pid(), set(), False
    for _ in range(MAX_CHAIN):
        if pid == target["pid"]:
            reached = True
            break
        if not _valid_pid(pid) or pid <= 1 or pid in seen:
            return False
        seen.add(pid)
        pid = probe.parent(pid)
    return reached and _same_host_session(probe, {"pid": target["pid"], "startedAt": target["started_at"]})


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
        try:
            doc = json.loads(pathlib.Path(a.request).read_text())
            req, peers = doc.get("request"), doc.get("peers", [])
        except (OSError, ValueError, AttributeError):
            req, peers = None, None
        print(json.dumps(route(req, host_id(), peers), indent=1, sort_keys=True))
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
