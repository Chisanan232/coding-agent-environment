---
name: website-preview
description: Publish, refresh, list and revoke owner-only protected HTTPS previews of a website under development (a local build directory) or of an exact commit/PR, through the SPE-203 Cloudflare Access + Tunnel slots. Use when the owner wants to look at, review or iterate on a website UI/UX or animation in a real browser, including from a phone.
---

# website-preview

Two modes, one set of operations. On the **preview host** (the M3 Max) run `preview` (installed at
`~/.local/share/spe203-pilot/bin/preview`). On **any other authorized Mac** (for example the Intel Mac) run `preview-remote` with
the same subcommands; it publishes over restricted SSH to the preview host (one-time setup below).
Every publish prints JSON containing the authenticated HTTPS `url`. The URL is behind Cloudflare Access (owner-only,
MFA); do not try to bypass or test it with the owner's credentials, and never paste tokens or cookies anywhere.

## Mode A - live development preview (no commit, push or PR needed)

```sh
preview publish-dev --src path/to/build-output --label my-feature --review   # -> p-dev-N slot, 7-day lease
preview refresh p-dev-1                                              # re-snapshot the recorded source after edits
```

- `--src` must be the **build/output directory** (it needs a top-level `index.html`). A repository root (a directory
  containing `.git`) is refused. Only web asset types are copied (html, css, js, mjs, json, svg, images, fonts, audio/video,
  wasm); dotfiles, `node_modules`, source maps, symlinks and everything else are skipped; snapshots are scanned for secrets
  and refused if one is found; limits: 5000 files, 300 MB total, 50 MB per file.
- A snapshot is immutable and replaced atomically on refresh. The previous version is deleted, so a failed refresh keeps the old one.
- From another machine (Intel Mac): `preview-remote publish-dev --src path/to/build-output --label my-feature`. It tars the
  directory (no Git commit, push or PR needed) and sends it over SSH; the same snapshot policy is applied on the host.

## Mode B - immutable candidate preview (draft, normal or merged PR, or a pinned commit)

```sh
preview publish-pin --repo OWNER/REPO --commit FULL_SHA [--pr N] [--build-dir public] [--label L]   # -> p-pin-N slot, 7-day lease
```

- PR readiness is not required: draft, open and merged PRs work; do not change PR state or create PRs to publish.
- Provenance is checked: the commit must be the head of the named PR, or reachable from the repository's default branch.
  The repository must be listed in `approved-repos.json` (owner/engineering approval).
- Content is exported with `git archive` from the exact commit, then passes the same snapshot policy.

## Owner review (persistent, automatic)

When the owner is going to review, test or accept the preview (the normal case for anything you publish for them), publish with `--review`
(or run `preview review SLOT` on an existing slot). The preview host then renews it by itself with rolling 7-day leases (a launchd
sweep every 15 minutes, no agent, no LLM, outside the request path), including while your session is idle, closed or offline, over weekends
and holidays, and after a host restart. The URL and slot stay the same. Rules:

- Always use the project's stable `--label` (for example `horonom-website-dev`); a slot is reused by label and another label's active
  preview is never overwritten (`--slot` onto someone else's live slot is refused).
- `refresh` keeps the review state. A review is capped at 30 days without re-confirmation: any later `--review` publish or `preview review SLOT` re-confirms it.
- End it when the owner accepts, withdraws, or the candidate is retired: `preview review SLOT --end --reason accepted` (stops renewal; the
  lease then lapses naturally). `preview revoke SLOT` removes it immediately. A pinned PR that is closed or merged stops renewing by itself.
- Ordinary (non-review) previews are never renewed: they expire after their lease (7 days by default) and free the slot.
- An automatic revocation (expired lease, damaged state) keeps the content in a private trash for 7 days: `preview restore SLOT` brings it back. An explicit `revoke` deletes it for good.
- `preview verify [SLOT]` (on the preview host) checks the real chain: lease, site job, socket, tunnel ingress and audience, connector, non-empty HTML and every file served by the origin, plus the Access boundary. A 302 alone is not proof a preview works.
- NEVER test expiry, revocation or state handling against the live preview root. Use a scratch `PREVIEW_ROOT` and disposable artifacts (the test suite refuses to run against the live root).
- The lease is separate from the owner's Cloudflare Access login (24 h, MFA); never try to change either to keep a page "available".

## Lifecycle

```sh
preview list [--json]            # active previews, slots, labels, hours left
preview renew SLOT [--days N]    # extend the lease (never beyond 7 days from now)
preview review SLOT [--end [--reason R]]   # start / confirm / end owner-review (auto-renewal)
preview revoke SLOT              # immediate: the slot serves a "no preview" page and the files are deleted
```

Leases expire automatically unless in owner review (swept by launchd every 15 minutes and at load, outside the request path). There are 4 dev and 4 pin slots;
a slot is reused when the label matches. Revoke previews you no longer need.

## Remote Macs (one-time setup, SPE-221)

Run `preview-remote-install.sh` once on the other Mac. It pins the preview host's SSH host key (nothing is trusted on first use),
generates a dedicated key, installs `preview-remote` and hands the public key to the preview host, where an engineer authorizes it with
`preview-enroll LABEL < key.pub`. The authorized key is `restrict`ed to a forced command that accepts only the `preview` verbs above, from
the Tailscale address range only: no shell, no terminal, no port forwarding. `preview-enroll --list` and `--remove LABEL` manage keys.

### Private repositories over SSH

`preview-remote publish-pin` works for private approved repositories. A forced SSH command cannot read the owner's GitHub login
(it lives in the macOS keyring, which needs the GUI security session), so the SSH side only validates and queues the request in
`state/pin-queue` (0700) and the LaunchAgent `run.horonom.spe203.pinworker` (template `preview-static/launchd/`) runs the real pin in the
owner's session with the existing `gh` login. No credential is copied or stored. The call waits up to 15 minutes for the answer.
Verify the whole path with `sh preview-static/e2e-restricted-ssh.sh OWNER/REPO` on the preview host.

## Rules

- Publish only what the owner asked to review. Never publish secrets, `.env`, credentials, customer data or anything outside
  the build output directory.
- If a publish is refused, fix the cause (move the secret, point `--src` at the build output); do not work around the policy.
- Do not add slots, Access apps, DNS records or tunnel routes yourself; those are provisioned by the preview owner.
