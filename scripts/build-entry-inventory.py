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


OFFLINE = "offline example only: no run of this shape was observed here"


def shapes(scratch):
    """(name, class or None, declared GiB or None, representative argv or None, explicit route, note, evidence). `scratch` holds throwaway script fixtures (never executed).
    The class is the one docs/RESOURCE-ADMISSION.md assigns to the shape (a `--workspace` or selector-less cargo step is build-workspace, a `-p crate` step is
    build-crate). A shape with no recognised class is None: it is never defaulted to `light`, and no charge is claimed for it."""
    def script(name, text):
        path = os.path.join(scratch, name)
        with open(path, "w") as handle:
            handle.write(text)
        return path
    plain = script("plain.sh", "cargo test --workspace\ncargo clippy --workspace\n")
    withvar = script("withvar.sh", 'T="$CARGO_TARGET_DIR"\ncargo test -p "$1"\n')
    return [
        ("cargo build/test/clippy/doc/nextest -p crate (direct)", "build-crate", None, ["cargo", "test", "-p", "demo"], None, "", OFFLINE),
        ("cargo test/clippy --workspace (direct)", "build-workspace", None, ["cargo", "clippy", "--workspace"], None, "", OFFLINE),
        ("cargo behind env/time/nohup/rtk", "build-crate", None, ["rtk", "cargo", "doc", "-p", "demo", "--no-deps"], None, "", OFFLINE),
        ("cargo with RUSTFLAGS/RUSTDOCFLAGS/CARGO_* assignment", "build-crate", None, ["env", "RUSTDOCFLAGS=-D warnings", "cargo", "doc", "-p", "demo"],
         "hdd_route.py reserve + heavy-run --class build-crate --external-proof P --external-enrolment E --cargo-target-dir T (the exported CARGO_TARGET_DIR is honoured by cargo)",
         "default routing refuses a compiler or cargo environment assignment", OFFLINE),
        ("cargo with its own --target-dir/CARGO_TARGET_DIR", "build-crate", None, ["cargo", "build", "-p", "demo", "--target-dir", "/x"], None,
         "refused by design: the command picks its own target, so routing cannot know where it writes", OFFLINE),
        ("shell script of plain cargo lines (workspace-wide)", "build-workspace", None, ["bash", plain], None,
         "a script whose text builds or tests with --workspace may not be declared build-crate", OFFLINE),
        ("shell script with $VAR, pipes or redirects", "build-crate", None, ["bash", withvar],
         "hdd_route.py reserve + heavy-run --class build-crate --external-proof P --external-enrolment E --cargo-target-dir T",
         "default routing refuses a word the shell could expand; the explicit route works when the script builds into the exported target", OFFLINE),
        ("python wrapper: owner-merge-local-ci.py record", "build-crate", None, ["python3", "owner-merge-local-ci.py", "record"],
         "hdd_route.py reserve --target <targets>/<owner>_<repo>-pr<N>-<head12>/target + heavy-run --class build-crate --external-proof P --external-enrolment E --cargo-target-dir T + record --cargo-target-dir (needs a checkout that has #445/#448)",
         "the recorder forces <worktree>/target unless --cargo-target-dir is given; evidence needs a per-repo/PR/head directory; the wrapper must declare the class explicitly: its class is the heaviest pinned check of the repo (build-crate for LocalAgent #188; a repo with workspace or container checks needs build-workspace or container-suite)",
         "owner-reported for the LocalAgent #188 wrapper (--class build-crate was required); not re-run here"),
        ("git push with a lefthook pre-push cargo doc (resource-lock wrapper)", "build-workspace", None, ["git", "push", "origin", "HEAD"],
         "hdd_route.py reserve + heavy-run --class build-workspace --external-proof P --external-enrolment E --cargo-target-dir T (git, lefthook and the wrapper pass the exported CARGO_TARGET_DIR through to cargo)",
         "git itself is light; the class is the caller-declared class of the hook's cargo step", "reported working by the AASM session for two pushes; not re-verified here"),
        ("la-cargo (Local Agent)", "build-crate", None, None, "la-cargo routes eligible builds itself (opt out with LA_CARGO_EXTERNAL=off)", "uses the same shared adapter", OFFLINE),
        ("Cargo job declaring more than the class default", "build-crate", 20, ["cargo", "test", "-p", "demo"], None,
         "the part of an explicit estimate above the class default stays internal", OFFLINE),
        ("Node / pnpm / npm install or cache (node_modules, .next, dist, store)", None, None, None, None,
         "NOT_SUPPORTED: only Cargo target output is routable today, and an install or cache step has no recognised class (npm/pnpm test or build is a documented build-crate native gate, not an install); "
         "the caller declares its class, it is never defaulted to light, and no charge is claimed here", OFFLINE),
        ("Python venv / pip / uv cache", None, None, None, None,
         "NOT_SUPPORTED: same reason; an unrecognised step is declared by the caller, never defaulted to light; reclaim is the separate lifecycle tooling", OFFLINE),
        ("Docker image/layer/volume use", "container-suite", None, None, None, "NOT_SUPPORTED: Docker data lives in its VM disk; never routed or pruned here", OFFLINE),
    ]


def rows():
    ed, da = load("external_default_inv", "external_default.py"), load("disk_admission_inv", "disk-admission.py")
    scratch = tempfile.mkdtemp(prefix="build-entry-inventory-")
    out = []
    for name, cls, declared, argv, explicit, note, evidence in shapes(scratch):
        classified = cls is not None
        default_gib = int(da.WORKLOAD_CLASSES[cls].get("disk_gib", 0)) if classified else None
        declared_gib = declared if declared is not None else default_gib
        cargo_class = classified and cls in ed.OFFERED_RESIDUAL_GIB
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
                    "internal_gib_unrouted": declared_gib, "internal_gib_routed": routed, "note": note, "evidence": evidence})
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
        charge = ("%s -> %s GiB internal" % (row["internal_gib_unrouted"], "%g" % row["internal_gib_routed"] if row["internal_gib_routed"] is not None else "unchanged")
                  if row["class"] is not None else "no recognised class: no charge claimed")
        print("%-22s %-14s %s | %s" % (row["status"], row["class"] or "undeclared", row["entry"], charge))
        for label, key in (("default", "why"), ("explicit", "explicit_route"), ("note", "note"), ("evidence", "evidence")):
            if row[key]:
                print("%24s%s: %s" % ("", label, row[key]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
