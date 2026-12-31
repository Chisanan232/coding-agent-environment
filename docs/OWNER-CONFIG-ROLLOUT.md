# Owner config rollout (SPE-593)

Decision record: FOUNDER-20261228-MERGE-GATE-REFORM. The merge-trust configuration (`local-first-ci.json`, `local-first-ci-engineering-supervisor.json`,
`~/.claude/owner-merge-runner-allowlist.json`) is the owner's: a session must not edit it and the host classifier will not let one. This is the
sanctioned way to change it, the same shape as `hook-rollout.py` and `install-owner-merge-runner.sh`: a reviewed script and a reviewed
change set, a dry-run diff, one explicit apply by the operator, a backup with a receipt, and an exact rollback.

```
python3 scripts/owner-config-rollout.py plan                                  # dry run: the exact changes and the sha locks
python3 scripts/owner-config-rollout.py apply --expect-sha NAME=SHA ...        # the single operator step (locks printed by plan)
python3 scripts/owner-config-rollout.py verify                                # idempotent: nothing left to change, every file validates
python3 scripts/owner-config-rollout.py rollback --receipt <receipt.json>     # byte-exact restore of the files `apply` saved
python3 scripts/owner-config-rollout.py files                                 # presence/mode of required private files; never reads or creates them
```

Defaults: change set `profiles/owner-config/20261228-merge-gate-reform.json`, local dir `~/.config/coding-agent-environment/local`,
allowlist `~/.claude/owner-merge-runner-allowlist.json`, backups `~/.claude/backups/owner-config-rollout` (0700; files 0600).

## What it will and will not do

- Operations: `add_repo` (a new local-first entry), `add_check` (a new same-named check; an existing check is never changed by it), `replace_check` (SPE-596: the only way to change one: same name, a local-first file, and only from the exact `old_argv` the change set was reviewed against; idempotent), `add_list_items`
  (`required_local_checks` in the allowlist, `not_covered` in local-first), `remove_list_item` (only `standing_admin_targets`, `standing_normal_targets` or `pinned_paths`, and only one exact value, never a glob; removal only narrows), `set_flag`
  (only allowlist `local_equivalent_ci: true`).
- Refused: wildcard or malformed repositories, an entry carrying `public_ok` or `controlled_*`, any `standing_admin_targets`, or `standing_normal_targets` that is not 1-3 unique exact refs (the gate's own ref rules, SPE-599) on a new local-first entry, never in the allowlist file, overwriting a different
  existing entry or check, unknown operations or keys, any string that looks like a secret.
- The result is validated by the gate's own `load_local_first` and the runner's own `load_allowlist` + `repo_config` before anything is written.
  A file that is already as wanted keeps its exact bytes; `apply` with nothing to do writes nothing.
- `plan` prints the full commands, `pinned_paths` and `max_age_hours` it would trust and, per changed file, the sha256 of the live file and of the result.
  `apply` needs `--expect-sha NAME=<live sha>` and `--expect-after NAME=<result sha>` for every file it will change (printed by `plan`), so it refuses if the file
  changed since the plan or if the result is not the one that was approved. The receipt is written before the files, so a crash mid-apply is still restorable. `rollback` ignores any path in the receipt (it only maps names through this tool's own locations), needs the backups to be regular files you own inside
  `--backup-dir`, re-validates the bytes it restores, and refuses if a file changed after the apply.
- Private files that cannot be regenerated (the Circinus SDK identity pattern file) are only checked with `files`: present, non-empty, mode 0600,
  owned by the caller. Contents are never read, created or printed.
