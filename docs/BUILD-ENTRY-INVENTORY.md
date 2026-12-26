# Build entry inventory (SPE-217)

`scripts/build-entry-inventory.py` (executes nothing; it writes only throwaway script fixtures under the temp directory) lists every build entry shape, whether DEFAULT external routing selects it (decided by
`external_default.py` itself), the supported EXPLICIT route otherwise, and the internal charge before and after routing.

| Entry | Routing today | Internal charge (routed) |
|---|---|---|
| direct `cargo -p crate` (build, test, clippy, doc, nextest), also behind env/time/nohup/rtk | default, selected | build-crate 10 -> 2 GiB |
| direct `cargo test/clippy --workspace` (or any selector-less cargo step) | default, selected | build-workspace 40 -> 6 GiB |
| shell script of plain cargo lines (a `--workspace` script is build-workspace) | default, selected | by its class |
| cargo with `RUSTFLAGS`/`RUSTDOCFLAGS`/`CARGO_*`, or a script with `$VAR`, pipes, redirects | explicit route: `hdd_route.py reserve` + `heavy-run --external-proof` | same |
| `owner-merge-local-ci.py record` | explicit route with `heavy-run --class build-crate` (LocalAgent #188 needed the explicit class), `record --cargo-target-dir` and a per-repo/PR/head target (#445, #448) | same |
| `git push` with a lefthook pre-push `cargo doc` | explicit route (the exported target passes through git, lefthook and the wrapper); reported working by the AASM session for two pushes (not re-verified here) | build-workspace 40 -> 6 GiB |
| `la-cargo` | routes itself (`LA_CARGO_EXTERNAL=off` opts out) | as its class |
| a Cargo job declaring more than the class default | selected, but the excess stays internal | 20 -> 12 GiB for a 20 GiB build-crate |
| a command with its own `--target-dir`/`CARGO_TARGET_DIR` | not routed, by design | full class charge |
| Node/pnpm/npm installs and caches, Python venv/pip/uv caches | NOT_SUPPORTED: only a Cargo target is reserved and verified today. Their class is UNDECLARED here: the caller declares it from the class table, it is never defaulted to `light`, and the inventory claims no charge for it | none claimed |
| Docker data | NOT_SUPPORTED: never routed or pruned here | unchanged (container-suite) |

Eligibility is limited to rebuildable, non-sensitive output on the enrolled unencrypted volume; floors, lane caps, CPU and memory protection are unchanged. Not verified here:
actual writes and reservation cleanup per entry (heavy-run's own checks do that for a routed job), and any Node/pnpm routing, which does not exist.

**Evidence.** Every row carries an `evidence` field. `offline example only` means the shape was classified by `external_default.py` and the class table from a representative command and was NOT observed running here. A row that cites a session (the AASM pre-push pushes, the LocalAgent #188 recorder wrapper) says it is reported, not re-run here. Nothing in this output is proof that a route was used; the queue, receipts and heavy-run output are the evidence for that.
