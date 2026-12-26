#!/usr/bin/env python3
"""Wake binding (SPE-217): decide whether a wake for a waiting task may fire, from verified facts only.

A wake is bound to the ORIGINAL host, repository, session, task and head SHA, to the route generation the job was submitted under, and to the real
producer (the compute process, identified by pid AND start token), never to a wrapper, a queue record, a grant or a watcher. `evaluate` is pure: it takes the
bound record and one observation and returns a verdict. Every bound field must be present and equal in both (a missing field never matches), the observation
must carry the SAME integer generation as the record, and the producer facts must be about the bound producer. A wake fires at most once per STABLE FULL BINDING
(`binding_key`: host, repo, session, task, sha, generation, producer pid and start token), so two sessions or producers can never consume each other's wake even
in one shared marker directory.

States (verdict["state"]):
  RUNNING          bound producer alive (and, with a stall window, progressing): nothing to deliver
  STALLED          bound producer alive but NO progress for `stall_s`: fires once as a stall notice, not as completion
  EXITED_OK        bound exit receipt (names the producer's own pid and start token) with code 0: fires (completion)
  EXITED_FAIL      bound exit receipt with a non-zero code: fires (failure)
  EXITED_UNKNOWN   the BOUND producer is observed gone but no exit code is bound: fires once as UNVERIFIED, never as a pass, and does not use up the completion wake
  NOT_VERIFIED     facts about another process (a wrapper, a wrong pid), an unobserved producer, a reused pid, a malformed record or observation: never fires
  STALE            the observation's generation differs from the record's (a resubmit through another route): never fires
  WRONG_TARGET     host, repository, session, task or SHA differs or is missing: never fires
  CONSUMED         this binding already fired this kind of notice: never fires again
A bound exit receipt wins over any liveness reading (the producer provably exited; a reused pid does not hide it). Delivery is at-most-once: a firing verdict is
consumed BEFORE the caller acts, so a failed delivery is not retried by this library. Receipts and observations are unauthenticated input: the library trusts
whoever builds them, and the bound-field checks above are consistency checks, not authentication.
"""
import argparse
import hashlib
import json
import os
import sys
import time

FIRES = {"STALLED", "EXITED_OK", "EXITED_FAIL", "EXITED_UNKNOWN"}
BOUND = ("host", "repo", "session", "task", "sha")


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def new_wake(host, repo, session, task, sha, producer_pid, producer_start, wrapper_pid=None, generation=1, route=None, stall_s=0, wake_id=None):
    """The bound record. `route` is free-form (for example the external target); `generation` increases on every cancel and resubmit."""
    return {"schema": 1, "id": wake_id or "%s-%s-g%s" % (task, str(sha)[:12], generation), "host": host, "repo": repo, "session": session, "task": task,
            "sha": sha, "generation": generation, "route": route, "stall_s": stall_s,
            "producer": {"pid": producer_pid, "start_token": producer_start}, "wrapper_pid": wrapper_pid}


def record_problem(record):
    """Why the record cannot bind a wake, or None."""
    if not isinstance(record, dict):
        return "the record is not an object"
    for key in BOUND:
        if not isinstance(record.get(key), str) or not record[key]:
            return "the record has no %s" % key
    if not is_int(record.get("generation")) or record["generation"] < 1:
        return "the record has no valid generation"
    if not is_int(record.get("stall_s")) or record["stall_s"] < 0:
        return "the record has no valid stall window"
    producer = record.get("producer")
    if not isinstance(producer, dict) or not is_int(producer.get("pid")) or producer["pid"] <= 0 or not isinstance(producer.get("start_token"), str) \
            or not producer["start_token"]:
        return "no producer identity (positive pid and start token) is bound to this wake"
    return None


def binding_key(record, kind):
    """Marker name for one kind of notice ('completion', 'stall', 'unknown') of one stable full binding: a hex digest, safe as a file name and independent of any
    caller-chosen id, so independent sessions or producers never collide even in a shared directory."""
    producer = record["producer"]
    material = json.dumps([record[k] for k in BOUND] + [record["generation"], producer["pid"], producer["start_token"], kind], separators=(",", ":"))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:40]


def kind_of(state):
    return {"STALLED": "stall", "EXITED_UNKNOWN": "unknown"}.get(state, "completion")


def bound_receipt(record, observation):
    """The exit code (an int) when the observation carries an exit receipt naming the producer's own pid and start token, else None."""
    producer, receipt = record["producer"], observation.get("exit")
    if isinstance(receipt, dict) and receipt.get("pid") == producer["pid"] and receipt.get("start_token") == producer["start_token"] and is_int(receipt.get("code")):
        return receipt["code"]
    return None


def evaluate(record, observation, now=None, consumed=()):
    """Pure verdict: {"state", "fire", "reason", "exit_code", "wake"}. `consumed` holds binding keys already delivered."""
    raw = _evaluate(record, observation)
    if raw["fire"] and binding_key(record, kind_of(raw["state"])) in set(consumed):
        return dict(raw, state="CONSUMED", fire=False, reason="this binding already fired this notice")
    return raw


def _evaluate(record, observation):
    wake = record.get("id") if isinstance(record, dict) else None

    def verdict(state, reason, code=None):
        return {"state": state, "fire": state in FIRES, "reason": reason, "exit_code": code, "wake": wake}

    problem = record_problem(record)
    if problem:
        return verdict("NOT_VERIFIED", problem)
    if not isinstance(observation, dict):
        return verdict("NOT_VERIFIED", "the observation is not an object")
    for key in BOUND:
        if not isinstance(observation.get(key), str) or not observation[key]:
            return verdict("WRONG_TARGET", "the observation has no %s" % key)
        if observation[key] != record[key]:
            return verdict("WRONG_TARGET", "%s differs from the bound value" % key)
    if not is_int(observation.get("generation")):
        return verdict("NOT_VERIFIED", "the observation carries no integer generation")
    if observation["generation"] != record["generation"]:
        return verdict("STALE", "the observation is generation %s but this wake is generation %s: it belongs to another route" % (observation["generation"], record["generation"]))
    producer = record["producer"]
    seen = observation.get("producer") if isinstance(observation.get("producer"), dict) else {}
    code = bound_receipt(record, observation)
    if code is not None:
        return verdict("EXITED_OK" if code == 0 else "EXITED_FAIL", "exit receipt bound to the producer", code)
    if seen.get("pid") != producer["pid"]:
        return verdict("NOT_VERIFIED", "the producer's own liveness was not observed (a wrapper, another pid or a watcher status is not evidence)")
    if seen.get("alive") is True:
        if seen.get("start_token") != producer["start_token"]:
            return verdict("NOT_VERIFIED", "the pid is alive with a different start token: reused, not our producer")
        progress = observation.get("progress") if isinstance(observation.get("progress"), dict) else {}
        if record["stall_s"] and is_int(progress.get("idle_s")) and progress["idle_s"] >= record["stall_s"]:
            return verdict("STALLED", "alive but no cpu or output progress for %ds (window %ds)" % (progress["idle_s"], record["stall_s"]))
        return verdict("RUNNING", "the producer is alive")
    if seen.get("alive") is False:
        return verdict("EXITED_UNKNOWN", "the bound producer is gone; no exit code is bound: unverified, not a pass")
    return verdict("NOT_VERIFIED", "the producer's liveness was not observed")


def consume(directory, key):
    """True the first time `key` (a hex binding key) is consumed, False afterwards (exclusive create of a marker; markers are never removed)."""
    if not isinstance(key, str) or not key or any(c not in "0123456789abcdef" for c in key):
        raise ValueError("malformed binding key")
    os.makedirs(directory, mode=0o700, exist_ok=True)
    try:
        fd = os.open(os.path.join(directory, key + ".consumed"), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w") as handle:
        handle.write(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + "\n")
    return True


def is_consumed(directory, key):
    return isinstance(key, str) and os.path.lexists(os.path.join(directory, key + ".consumed"))


def deliver(record, observation, directory, now=None):
    """evaluate + consume in one step: a firing verdict is consumed under the stable full binding before it is returned, so concurrent callers (also in other
    processes, also sharing one directory with other sessions) fire exactly once per binding and notice kind."""
    raw = _evaluate(record, observation)
    if raw["fire"] and not consume(directory, binding_key(record, kind_of(raw["state"]))):
        return dict(raw, state="CONSUMED", fire=False, reason="this binding already fired this notice")
    return raw


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--record", required=True, help="JSON file written from new_wake")
    ap.add_argument("--observation", required=True, help="JSON file with the observed facts")
    ap.add_argument("--consume-dir", help="when given, a firing verdict consumes its binding key there")
    args = ap.parse_args(argv)
    with open(args.record) as handle:
        record = json.load(handle)
    with open(args.observation) as handle:
        observation = json.load(handle)
    result = deliver(record, observation, args.consume_dir) if args.consume_dir else evaluate(record, observation)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["state"] in ("RUNNING", "EXITED_OK") else 1


if __name__ == "__main__":
    sys.exit(main())
