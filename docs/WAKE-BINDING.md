# Wake binding (SPE-217)

`scripts/wake_binding.py` decides whether a wake for a waiting task may fire, from verified facts only. A wake is bound to the **original** host, repository,
session, task and head SHA, to the route **generation** the job was submitted under, and to the **real producer** (the compute process: pid AND start token),
never to a wrapper, a queue record, a grant or a watcher.

| State | Fires | Meaning |
|---|---|---|
| `RUNNING` | no | the bound producer is alive (and, with a stall window, progressing) |
| `STALLED` | once, as a stall notice | alive but no cpu or output progress for `stall_s`; does not use up the completion wake |
| `EXITED_OK` / `EXITED_FAIL` | once | producer gone, with an exit receipt that names the producer's own pid and start token |
| `EXITED_UNKNOWN` | once, as UNVERIFIED | the BOUND producer observed gone; no bound exit code; never a pass, and it does not use up the completion wake |
| `NOT_VERIFIED` | never | facts about another process (a wrapper, a wrong pid), an unobserved producer, a reused pid (different start token), or a malformed record or observation (missing field, non-integer or bool generation or pid, negative stall window) |
| `STALE` | never | the observation's integer generation differs from the record's (a resubmit through another route, in either direction) |
| `WRONG_TARGET` | never | host, repository (an OSS event reaching a Cloud session), session, task or SHA differs |
| `CONSUMED` | never | this binding already fired this kind of notice (stable full binding: host, repo, session, task, sha, generation, producer pid and start token, plus the notice kind; exclusive-create marker named by a digest, so sessions sharing one directory never consume each other's wake, and concurrent callers fire exactly once) |

A bound exit receipt wins over a liveness reading. Delivery is at-most-once (consumed before the caller acts; no retry here). Receipts and observations are unauthenticated input: the checks are consistency checks, not authentication.

Scope: this is the decision library plus its regression tests. It is **not yet wired** into `campaign-resume.py` or any live waiter, so nothing in a running
session changes by merging it; wiring each waiter is a separate, reviewed step.
