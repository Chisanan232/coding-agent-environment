#!/usr/bin/env python3
"""Wake binding (SPE-217): decide whether a wake for a waiting task may fire, from verified facts only.

A wake is bound to the ORIGINAL host, repository, session, task and head SHA, to the route generation the job was submitted under, and to the real producer
(the compute process, identified by pid AND start token), never to a wrapper, a queue record, a grant or a watcher. `evaluate` is pure: it takes the
bound record and one observation and returns a verdict. It fires at most once per wake id (`consume`), and a wake for an older route generation
(after a cancel and resubmit through a different route), another host, another repository (an OSS event reaching a Cloud session), another session, another task or another SHA never fires.

States (verdict["state"]):
  RUNNING          producer alive and (if `stall_s` is set) made progress inside the window: nothing to deliver
  STALLED          producer alive but NO progress (cpu seconds and output bytes unchanged) for `stall_s`: fires once as a stall notice, not as completion
  EXITED_OK        producer gone, with exit evidence bound to its start token and exit code 0: fires (completion)
  EXITED_FAIL      producer gone, bound evidence, non-zero exit code: fires (failure)
  EXITED_UNKNOWN   producer gone but only absence is known (no exit code): fires as UNVERIFIED, never as pass
  NOT_VERIFIED     only wrapper or queue-record facts exist, the pid was reused (start token differs), or no producer identity: never fires
  STALE            record generation is older than the observation's current generation: never fires
  WRONG_TARGET     host, repository, session, task or SHA differs from the bound values: never fires
  CONSUMED         this wake id already fired: never fires again
Exit evidence is accepted only from a receipt that names the producer's own pid and start token (`exit.pid`, `exit.start_token`) or from a queue release
whose holder pid and start token equal the producer's and whose evidence says the holder exited. A wrapper's status is never exit evidence.
"""
import argparse
import json
import os
import sys
import time

FIRES = {"STALLED", "EXITED_OK", "EXITED_FAIL", "EXITED_UNKNOWN"}
BOUND = ("host", "repo", "session", "task", "sha")


def new_wake(host, repo, session, task, sha, producer_pid, producer_start, wrapper_pid=None, generation=1, route=None, stall_s=0, wake_id=None):
    """The bound record. `route` is free-form (for example the external target); `generation` increases on every cancel and resubmit."""
    return {"schema": 1, "id": wake_id or "%s-%s-g%d" % (task, str(sha)[:12], generation), "host": host, "repo": repo, "session": session, "task": task, "sha": sha,
            "generation": generation, "route": route, "stall_s": int(stall_s),
            "producer": {"pid": producer_pid, "start_token": producer_start}, "wrapper_pid": wrapper_pid}


def exit_evidence(record, observation):
    """(code or None, source) from evidence bound to the producer, else (None, None). A wrapper's status is not evidence."""
    producer = record["producer"]
    receipt = observation.get("exit")
    if isinstance(receipt, dict) and receipt.get("pid") == producer["pid"] and receipt.get("start_token") == producer["start_token"] \
            and isinstance(receipt.get("code"), int) and not isinstance(receipt.get("code"), bool):
        return receipt["code"], "exit-receipt"
    release = observation.get("queue_release")
    if isinstance(release, dict) and release.get("holder_pid") == producer["pid"] and release.get("holder_start_token") == producer["start_token"] \
            and release.get("evidence") in ("holder-exited", "exited") and release.get("holder_alive") is False:
        return None, "queue-release-holder-exited"
    return None, None


def fire_key(record, state):
    """Completion and stall notices are separate deliveries: a stall notice must not use up the wake that reports the eventual exit."""
    return record["id"] + (".stall" if state == "STALLED" else "")


def evaluate(record, observation, now=None, consumed=()):
    """Pure verdict: {"state", "fire", "reason", "exit_code"}. `consumed` holds fire keys already delivered."""
    raw = _evaluate(record, observation)
    if raw["fire"] and fire_key(record, raw["state"]) in set(consumed):
        return dict(raw, state="CONSUMED", fire=False, reason="this wake already fired")
    return raw


def _evaluate(record, observation):
    def verdict(state, reason, code=None):
        return {"state": state, "fire": state in FIRES, "reason": reason, "exit_code": code, "wake": record.get("id")}

    for key in BOUND:
        if observation.get(key) != record.get(key):
            return verdict("WRONG_TARGET", "%s differs from the bound value" % key)
    if int(observation.get("generation", record["generation"])) > record["generation"]:
        return verdict("STALE", "the job was resubmitted (generation %s > %s); this wake belongs to the old route" % (observation["generation"], record["generation"]))
    producer, seen = record["producer"], observation.get("producer") or {}
    if not isinstance(producer.get("pid"), int) or not producer.get("start_token"):
        return verdict("NOT_VERIFIED", "no producer identity (pid and start token) is bound to this wake")
    if seen.get("pid") == producer["pid"] and seen.get("alive") is True:
        if seen.get("start_token") != producer["start_token"]:
            return verdict("NOT_VERIFIED", "the pid is alive with a different start token: reused, not our producer")
        window = record["stall_s"]
        progress = observation.get("progress") or {}
        if window and isinstance(progress.get("idle_s"), (int, float)) and progress["idle_s"] >= window:
            return verdict("STALLED", "alive but no cpu or output progress for %ds (window %ds)" % (progress["idle_s"], window))
        return verdict("RUNNING", "the producer is alive")
    if seen.get("alive") is not False:
        return verdict("NOT_VERIFIED", "the producer's liveness was not observed (a wrapper or watcher status is not evidence)")
    code, source = exit_evidence(record, observation)
    if source == "exit-receipt":
        return verdict("EXITED_OK" if code == 0 else "EXITED_FAIL", "exit receipt bound to the producer", code)
    if source == "queue-release-holder-exited":
        return verdict("EXITED_UNKNOWN", "queue release says the holder exited, but no exit code is bound: unverified, not a pass")
    return verdict("EXITED_UNKNOWN", "the producer is gone; no exit code is bound: unverified, not a pass")


def consume(directory, wake_id):
    """True the first time `wake_id` is consumed, False afterwards (exclusive create of a marker; markers are never removed)."""
    if not wake_id or any(c in wake_id for c in "/\\\0") or wake_id.startswith("."):
        raise ValueError("malformed wake id")
    os.makedirs(directory, mode=0o700, exist_ok=True)
    try:
        fd = os.open(os.path.join(directory, wake_id + ".consumed"), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w") as handle:
        handle.write(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + "\n")
    return True


def is_consumed(directory, wake_id):
    return os.path.lexists(os.path.join(directory, wake_id + ".consumed"))


def deliver(record, observation, directory, now=None):
    """evaluate + consume in one step: the verdict, with fire downgraded to False when this wake (or its stall notice) already fired, including in a concurrent caller."""
    raw = _evaluate(record, observation)
    if raw["fire"] and not consume(directory, fire_key(record, raw["state"])):
        return dict(raw, state="CONSUMED", fire=False, reason="this wake already fired")
    return raw


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--record", required=True, help="JSON file written from new_wake")
    ap.add_argument("--observation", required=True, help="JSON file with the observed facts")
    ap.add_argument("--consume-dir", help="when given, a firing verdict consumes the wake id there")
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
