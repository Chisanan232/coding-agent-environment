# Wake binding (SPE-217)

`scripts/wake_binding.py` decides whether a wake for a waiting task may fire, from verified facts only. A wake is bound to the **original** host, repository,
session, task and head SHA, to the route **generation** the job was submitted under, and to the **real producer** (the compute process: pid AND start token),
never to a wrapper, a queue record, a grant or a watcher.

| State | Fires | Meaning |
|---|---|---|
| `RUNNING` | no | producer alive (and, with a stall window, progressing) |
| `STALLED` | once, as a stall notice | alive but no cpu or output progress for `stall_s`; does not use up the completion wake |
| `EXITED_OK` / `EXITED_FAIL` | once | producer gone, with an exit receipt that names the producer's own pid and start token |
| `EXITED_UNKNOWN` | once, as UNVERIFIED | producer gone; no bound exit code (a queue release of the holder is not an exit code); never a pass |
| `NOT_VERIFIED` | never | only wrapper or queue facts, an unobserved producer, a reused pid (different start token), or no producer identity |
| `STALE` | never | the job was resubmitted (route change): the old generation's wake is ignored |
| `WRONG_TARGET` | never | host, repository (an OSS event reaching a Cloud session), session, task or SHA differs |
| `CONSUMED` | never | this wake already fired (exclusive-create marker; concurrent callers fire exactly once) |

Scope: this is the decision library plus its regression tests. It is **not yet wired** into `campaign-resume.py` or any live waiter, so nothing in a running
session changes by merging it; wiring each waiter is a separate, reviewed step.
