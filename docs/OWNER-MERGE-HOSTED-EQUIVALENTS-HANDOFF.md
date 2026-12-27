# Owner handoff: hosted_equivalents for one repository (SPE-259 option A)

Purpose: let a billing-blocked hosted job such as `test (ubuntu-latest)` be covered by local checks that **really ran on Linux**, for one
repository, with signed evidence. Design and runner rules: [OWNER-MERGE-WORKFLOW.md](OWNER-MERGE-WORKFLOW.md). Nothing here is applied by an agent:
steps 1-5 change files that only the owner edits (the runner binary, the evidence key, the trust file, the allowlist). Run on the M3 Max
for repositories whose sessions run there. The Intel Mac is a separate host: repeat the procedure there with its own paths and key.

Use the checkout that holds the merged change (path on the M3 Max):
`/Users/bryant/Bryant-Developments/coding-agent-environment-main-view` (detached; refresh it first with `git -C /Users/bryant/Bryant-Developments/coding-agent-environment-main-view fetch origin && git -C /Users/bryant/Bryant-Developments/coding-agent-environment-main-view checkout --detach origin/main`).

## 1. Install the runner (replaces the file the allow rule names)

```bash
cd /Users/bryant/Bryant-Developments/coding-agent-environment-main-view
scripts/install-owner-merge-runner.sh --update
# expect: installed: /Users/bryant/.claude/bin/owner-merge-runner sha256=<64 hex>
cmp scripts/owner-merge-runner.py /Users/bryant/.claude/bin/owner-merge-runner && echo IDENTICAL
```

## 2. Create the evidence key (never printed, mode 0600, outside any worktree)

```bash
KEY=/Users/bryant/.config/coding-agent-environment/local/owner-merge-evidence.key
mkdir -p /Users/bryant/.config/coding-agent-environment/local
[ -e "$KEY" ] || (umask 077; openssl rand -base64 48 > "$KEY")
stat -f '%Sp %Su' "$KEY"      # expect: -rw------- bryant
```

The key is tamper evidence only (see `owner-merge-evidence-sign.py`): it binds the platform claim to a file written by the recorder run with this key.

## 3. Write the Linux wrapper (owner-held, absolute path, not in any repository)

The recorder runs the wrapper with a fresh `OWNER_MERGE_PLATFORM_NONCE`. The wrapper must print the probe line **from the same Linux image that runs the tests**
(the template starts a second container from the same pinned image tag; use an image digest to make that exact) and must not pass the nonce to the tests. Replace the last line with the repository's reviewed Linux gate command
(Circinus: its `heavy-run` container-suite gate for `ubuntu:24.04`). GitHub's `ubuntu-latest` is x86_64, so the wrapper runs **both** the probe and the tests with `--platform linux/amd64`. That is emulated on the M3 Max (aarch64) and therefore slow, but it is genuine x86_64 execution when the probe inside the container reports it. Never use a native aarch64 container for an x86_64 mapping: the recorder rejects it.

```sh
#!/bin/sh
# /Users/bryant/.config/coding-agent-environment/local/circinus-linux-test.sh   (mode 0700, owned by you)
set -eu
IMG=ubuntu:24.04
PF=linux/amd64
PLAT=$(docker run --rm --platform "$PF" "$IMG" uname -s | tr 'A-Z' 'a-z')
ARCH=$(docker run --rm --platform "$PF" "$IMG" uname -m | sed -e 's/^arm64$/aarch64/' -e 's/^amd64$/x86_64/')
echo "OWNER-MERGE-PLATFORM ${OWNER_MERGE_PLATFORM_NONCE} ${PLAT} ${ARCH}"
unset OWNER_MERGE_PLATFORM_NONCE
exec docker run --rm --platform "$PF" -v "$PWD:/work" -w /work "$IMG" <the repository's Linux test command>
```

Then: `chmod 700 /Users/bryant/.config/coding-agent-environment/local/circinus-linux-test.sh`.

## 4. Add the check to the local-first trust file (`/Users/bryant/.config/coding-agent-environment/local/local-first-ci.json`)

In the `horonomy/circinus` entry's `checks`, append (the program must be an absolute path outside the worktree):

```json
{"name": "linux-test", "argv": ["/Users/bryant/.config/coding-agent-environment/local/circinus-linux-test.sh"], "platform": "linux", "arch": "x86_64"}
```

## 5. Enrol the mapping in the runner allowlist (plan first, then apply; idempotent, backs up the old file)

```bash
cd /Users/bryant/Bryant-Developments/coding-agent-environment-main-view
scripts/owner-merge-enroll-hosted-equivalents.py --repo horonomy/circinus --hosted-name 'test (ubuntu-latest)' \
  --check linux-test --platform linux --arch x86_64 --key-file /Users/bryant/.config/coding-agent-environment/local/owner-merge-evidence.key
# read the plan, then add --apply
```

It sets the single `evidence_key_file`, makes `require_signed_evidence` true for Circinus only (every other repository is pinned to `false`, so nothing else changes), adds the check to
`required_local_checks`, writes the mapping, and re-validates every entry. Backups: `/Users/bryant/.claude/backups/owner-merge-runner-allowlist.<UTC>.json`.

## 6. Verify (no merge happens)

```bash
cd /Users/bryant/Bryant-Developments/coding-agent-environment-main-view
python3 - <<'PY'
import importlib.util
s = importlib.util.spec_from_file_location("r", "scripts/owner-merge-runner.py"); r = importlib.util.module_from_spec(s); s.loader.exec_module(r)
a = r.load_allowlist("/Users/bryant/.claude/owner-merge-runner-allowlist.json")
print(r.repo_config(a, "horonomy/circinus")["hosted_equivalents"])
PY
# then, from the PR worktree: record, evidence (signed with --key-file), and the normal gate check
```

Agents then run `owner-merge-local-ci.py record` and `evidence --key-file /Users/bryant/.config/coding-agent-environment/local/owner-merge-evidence.key` as usual. Under the disk-admission hook the command must be a plain `python3 /Users/bryant/Bryant-Developments/coding-agent-environment-main-view/scripts/owner-merge-local-ci.py evidence ... --key-file <that exact absolute path>` (no environment assignment, wrapper, `~`, `=` form or other mention of the owner-config directory); the hook refuses, best effort, any other command that names the key file or reaches the owner-config directory by name, glob or expansion, including read-only ones, because the key is a secret. The hook matches command text, so a path built from variables or a glob that never spells the directory is not caught (SPE-583): it does not keep the key from a same-user agent, and the signing form lets an agent get its own record signed. A run without the Linux probe is recorded as failed and the mapped job stays a blocker.

## Rollback

Restore the newest backup over `/Users/bryant/.claude/owner-merge-runner-allowlist.json`; remove the `linux-test` entry from the trust file. The previous runner binary is not kept by the installer: reinstall from an earlier commit with `--update` if needed.

**Migration.** A mapping enrolled before the architecture proof exists has no `arch` and still accepts evidence of any architecture. Re-run the enrolment with `--arch x86_64` for `test (ubuntu-latest)` (the script updates the mapping idempotently and refuses to later drop or change a declared `arch`), and also add `"arch": "x86_64"` next to `"platform": "linux"` on the trust-file check, so the recorder demands the four-token probe and records the arch; without it the probe stays three-token, the evidence carries no arch and the migrated mapping refuses with "architecture mismatch". Make sure the owner's wrapper prints the four-token probe, otherwise the check is recorded failed.
