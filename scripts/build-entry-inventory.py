#!/usr/bin/env python3
"""Inventory of build entry points and how each is (or is not) routed to the enrolled external volume (SPE-217). It executes nothing, spawns no process, and writes only throwaway script fixtures under the temp directory.

  build-entry-inventory.py [--json]

Every row names an entry shape, the class admission charges it, whether DEFAULT routing selects it (decided by scripts/external_default.py itself on a
representative command, never by a copy of its rules), the supported EXPLICIT route when default routing does not apply, the internal charge before and after
routing (internal_charge: the class residual plus any explicit estimate above the class default), and the limit. Shapes the current tooling cannot route are listed
as NOT_SUPPORTED with the reason, not silently omitted: only Cargo target output is routable today (hdd_route reserves a Cargo target), so Node/pnpm caches,
Python virtualenvs and Docker layers stay on the internal disk and keep their full class charge. Nothing here changes a floor, a lane cap or a charge.
"""
import argparse
import importlib.util
import json
import os
import pathlib
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def shapes(scratch):
    """(name, class, declared GiB or None, representative argv or None, explicit route, note). `scratch` holds throwaway script fixtures (never executed)."""
    def script(name, text):
        path = os.path.join(scratch, name)
        with open(path, "w") as handle:
            handle.write(text)
        return path
    plain = script("plain.sh", "cargo test --workspace\ncargo clippy --workspace\n")
    withvar = script("withvar.sh", 'T="$CARGO_TARGET_DIR"\ncargo test -p "$1"\n')
    return [
        ("cargo build/test/clippy/doc/nextest (direct)", "build-crate", None, ["cargo", "test", "--workspace"], None, ""),
        ("cargo, workspace-wide build", "build-workspace", None, ["cargo", "build", "--workspace"], None, ""),
        ("cargo behind env/time/nohup/rtk", "build-crate", None, ["rtk", "cargo", "doc", "--no-deps"], None, ""),
        ("cargo with RUSTFLAGS/RUSTDOCFLAGS/CARGO_* assignment", "build-crate", None, ["env", "RUSTDOCFLAGS=-D warnings", "cargo", "doc"],
         "hdd_route.py reserve + heavy-run --external-proof P --external-enrolment E --cargo-target-dir T (the exported CARGO_TARGET_DIR is honoured by cargo)", "default routing refuses a compiler or cargo environment assignment"),
        ("cargo with its own --target-dir/CARGO_TARGET_DIR", "build-crate", None, ["cargo", "build", "--target-dir", "/x"], None,
         "refused by design: the command picks its own target, so routing cannot know where it writes"),
        ("shell script of plain cargo lines", "build-crate", None, ["bash", plain], None, ""),
        ("shell script with $VAR, pipes or redirects", "build-crate", None, ["bash", withvar],
         "hdd_route.py reserve + heavy-run --external-proof P --external-enrolment E --cargo-target-dir T", "default routing refuses a word the shell could expand; the explicit route works when the script builds into the exported target"),
        ("python wrapper: owner-merge-local-ci.py record", "build-crate", None, ["python3", "owner-merge-local-ci.py", "record"],
         "hdd_route.py reserve --target <targets>/<owner>_<repo>-pr<N>-<head12>/target + heavy-run --external-proof P --external-enrolment E --cargo-target-dir T + record --cargo-target-dir (needs a checkout that has #445/#448)",
         "the recorder forces <worktree>/target unless --cargo-target-dir is given; evidence needs a per-repo/PR/head directory"),
        ("git push with a lefthook pre-push cargo doc (resource-lock wrapper)", "build-workspace", None, ["git", "push", "origin", "HEAD"],
         "hdd_route.py reserve + heavy-run --external-proof P --external-enrolment E --cargo-target-dir T (git, lefthook and the wrapper pass the exported CARGO_TARGET_DIR through to cargo)", "reported working by the AASM session for two pushes (not re-verified here)"),
        ("la-cargo (Local Agent)", "build-crate", None, None, "la-cargo routes eligible builds itself (opt out with LA_CARGO_EXTERNAL=off)", "uses the same shared adapter"),
        ("Cargo job declaring more than the class default", "build-crate", 20, ["cargo", "test"], None, "the part of an explicit estimate above the class default stays internal"),
        ("Node / pnpm / npm install, build or cache (node_modules, .next, dist, store)", "light", None, None, None,
         "NOT_SUPPORTED: only Cargo target output is routable today; these keep their full internal charge (rebuildable, but no tooling reserves or verifies them)"),
        ("Python venv / pip / uv cache", "light", None, None, None, "NOT_SUPPORTED: same reason; reclaim is the separate lifecycle tooling"),
        ("Docker image/layer/volume use", "container-suite", None, None, None, "NOT_SUPPORTED: Docker data lives in its VM disk; never routed or pruned here"),
    ]


def rows():
    ed, da = load("external_default_inv", "external_default.py"), load("disk_admission_inv", "disk-admission.py")
    scratch = tempfile.mkdtemp(prefix="build-entry-inventory-")
    out = []
    for name, cls, declared, argv, explicit, note in shapes(scratch):
        default_gib = int(da.WORKLOAD_CLASSES[cls].get("disk_gib", 0))
        declared_gib = declared if declared is not None else default_gib
        cargo_class = cls in ed.OFFERED_RESIDUAL_GIB
        if argv is None:
            default, why = ("not applicable", None)
        else:
            ok, why = ed.target_is_ours(argv)
            default = "SELECTED" if ok and cargo_class else ("not selected" if not ok else "not selected (class has no external residual)")
        status = "SELECTED" if default == "SELECTED" else ("EXPLICIT_ROUTE" if explicit else ("NOT_SUPPORTED" if note.startswith("NOT_SUPPORTED") else "NOT_ROUTED"))
        if "la-cargo" in name:
            status = "SELECTED_BY_LA_CARGO"
        # a routed charge is shown only where routing applies (default selection, la-cargo's own routing, or the explicit route); a refused shape keeps its full charge
        routed = ed.internal_charge(cls, declared_gib * ed.GIB, da) / ed.GIB if cargo_class and status in ("SELECTED", "SELECTED_BY_LA_CARGO", "EXPLICIT_ROUTE") else None
        out.append({"entry": name, "class": cls, "declared_gib": declared_gib, "default_routing": default, "why": why, "status": status, "explicit_route": explicit,
                    "internal_gib_unrouted": declared_gib, "internal_gib_routed": routed, "note": note})
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    data = rows()
    if args.json:
        print(json.dumps(data, indent=1, sort_keys=True))
        return 0
    for row in data:
        charge = "%s -> %s GiB internal" % (row["internal_gib_unrouted"], "%g" % row["internal_gib_routed"] if row["internal_gib_routed"] is not None else "unchanged")
        print("%-22s %-14s %s | %s" % (row["status"], row["class"], row["entry"], charge))
        for label, key in (("default", "why"), ("explicit", "explicit_route"), ("note", "note")):
            if row[key]:
                print("%24s%s: %s" % ("", label, row[key]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
