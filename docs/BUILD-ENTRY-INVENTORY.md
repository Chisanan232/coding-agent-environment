# Build entry inventory (SPE-217)

`scripts/build-entry-inventory.py` (executes nothing; it writes only throwaway script fixtures under the temp directory) lists every build entry shape, whether DEFAULT external routing selects it (decided by
`external_default.py` itself), the supported EXPLICIT route otherwise, and the internal charge before and after routing.

| Entry | Routing today | Internal charge (routed) |
|---|---|---|
| direct `cargo` (build, test, clippy, doc, nextest), also behind env/time/nohup/rtk | default, selected | build-crate 10 -> 2 GiB; build-workspace 40 -> 6 GiB |
| shell script of plain cargo lines | default, selected | same |
| cargo with `RUSTFLAGS`/`RUSTDOCFLAGS`/`CARGO_*`, or a script with `$VAR`, pipes, redirects | explicit route: `hdd_route.py reserve` + `heavy-run --external-proof` | same |
| `owner-merge-local-ci.py record` | explicit route with `record --cargo-target-dir` and a per-repo/PR/head target (#445, #448) | same |
| `git push` with a lefthook pre-push `cargo doc` | explicit route (the exported target passes through git, lefthook and the wrapper); reported working by the AASM session for two pushes (not re-verified here) | build-workspace 40 -> 6 GiB |
| `la-cargo` | routes itself (`LA_CARGO_EXTERNAL=off` opts out) | as its class |
| a Cargo job declaring more than the class default | selected, but the excess stays internal | 20 -> 12 GiB for a 20 GiB build-crate |
| a command with its own `--target-dir`/`CARGO_TARGET_DIR` | not routed, by design | full class charge |
| Node/pnpm/npm installs and caches, Python venv/pip/uv caches, Docker data | NOT_SUPPORTED: only a Cargo target is reserved and verified today; they keep their full internal charge | unchanged |

Eligibility is limited to rebuildable, non-sensitive output on the enrolled unencrypted volume; floors, lane caps, CPU and memory protection are unchanged. Not verified here:
actual writes and reservation cleanup per entry (heavy-run's own checks do that for a routed job), and any Node/pnpm routing, which does not exist.
