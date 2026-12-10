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
preview publish-dev --src path/to/build-output --label my-feature   # -> p-dev-N slot, 1-day lease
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

## Lifecycle

```sh
preview list [--json]            # active previews, slots, labels, hours left
preview renew SLOT [--days N]    # extend the lease (never beyond 7 days from now)
preview revoke SLOT              # immediate: the slot serves a "no preview" page and the files are deleted
```

Leases expire automatically (swept by launchd every 15 minutes, outside the request path). There are 4 dev and 4 pin slots;
a slot is reused when the label matches. Revoke previews you no longer need.

## Remote Macs (one-time setup, SPE-221)

Run `preview-remote-install.sh` once on the other Mac. It pins the preview host's SSH host key (nothing is trusted on first use),
generates a dedicated key, installs `preview-remote` and hands the public key to the preview host, where an engineer authorizes it with
`preview-enroll LABEL < key.pub`. The authorized key is `restrict`ed to a forced command that accepts only the `preview` verbs above, from
the Tailscale address range only: no shell, no terminal, no port forwarding. `preview-enroll --list` and `--remove LABEL` manage keys.

## Rules

- Publish only what the owner asked to review. Never publish secrets, `.env`, credentials, customer data or anything outside
  the build output directory.
- If a publish is refused, fix the cause (move the secret, point `--src` at the build output); do not work around the policy.
- Do not add slots, Access apps, DNS records or tunnel routes yourself; those are provisioned by the preview owner.
