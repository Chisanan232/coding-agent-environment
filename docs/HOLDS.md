# Holds: source, scope, owner, expiry, resume condition (SPE-217)

A real blocker is a hold with a recorded **source** (who or what raised it, with time), **scope** (what it covers), **owner** (who can release it), an **expiry** and a
**resume condition**. `scripts/hold-registry.py` keeps them in an append-only ledger (`~/.cache/coding-agent-environment/holds/ledger.jsonl`, 0600):

| Kind | Typical source | Expiry |
|---|---|---|
| `owner_stop` | the owner's own instruction | none, and it cannot carry one: only `--no-expiry --owner-stop`; kept until the owner releases it |
| `one_shot` | a one-attempt limit (a retry budget, a single rerun) | required, at most 30 days |
| `resource` | a measured wait (disk floor, memory pressure) | required; rechecked when it lapses |
| `review_gate` | an unmet independent-review or CI requirement | required |
| `host_denial` | a recorded host ASK/DENY/classifier refusal | required; never bypassed by this tool |
| `policy` | a standing policy limit | required |

`check --scope X` exits 1 while an ACTIVE hold covers the scope (scopes are normalised: trailing slashes and spaces are ignored, an absolute path is allowed, case is not folded, `..`, `.` and empty segments are refused) and also when the ledger has a damaged line (it fails CLOSED until the owner repairs it; an unreadable ledger counts as damaged, an absent one is empty; there is no repair command, the owner fixes or moves the file); an expired or released hold never blocks, so a transient hold is rechecked instead of inherited.
The first add of an id wins and adds are serialised by a lock, so a later add can neither replace a hold nor clear its release. Releasing appends an event (with the reason and who released it) and deletes nothing; an `owner_stop` or `host_denial` hold can be released only from a terminal, so a tool call without one cannot lift the owner's stop or a host refusal. The terminal check protects against accidents and unattended tool calls only: it is not authentication, `--by` is recorded as an unverified claim (`by_claimed`), and a same-user process can still append to the ledger. A stronger proof (an OS user-presence prompt or a signed release) needs an owner design and is not claimed here. The registry records and reports; it grants no permission, changes no policy and never overrides an owner stop or a host
denial. A session that finds a stale ban in an instruction it was given should record what it actually is (kind, source, expiry, resume condition) rather than carry it
silently: a blanket ban without an expiry is valid only as the owner's explicit stop.

Verified for the shared prompt sources in this repository (`.claude`, `codex`, `docs`, `profiles`, `README.md`): no standing "relay only" or no-agents ban is written there,
so there was nothing to remove; such bans existed only as session instructions.
