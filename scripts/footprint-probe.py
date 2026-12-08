#!/usr/bin/env python3
"""Bounded, read-only footprint walker for per-entry resource measurement (SPE-216).

Counts bytes *born* (st_birthtime inside the run window) under one directory, so a run's footprint is
attributed to its own exclusive resource instead of being inferred from overlapping host-wide free-space
deltas. Metadata reads only; every walk is bounded by an entry budget and a time budget, and a budget hit is
reported as `truncated`, which forces attribution `unknown`. Nothing here writes, deletes or follows symlinks.

  footprint-probe.py --path DIR --since EPOCH_OR_ISO [--until EPOCH_OR_ISO] [--max-entries N] [--max-seconds S]
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone

BLOCK = 512
# Directories at or above this depth are always listed; deeper ones are entered only if their mtime is inside the
# window (a cargo target is wide at the top and deep below, and untouched subtrees are the bulk of its entries).
ALWAYS_LIST_DEPTH = 4
DEFAULT_MAX_ENTRIES = 400_000
DEFAULT_MAX_SECONDS = 5.0

ATTRIBUTIONS = ("exclusive", "shared", "unknown")
EXCLUSIVE_KINDS = ("cargo-isolated", "cargo-shared")


def parse_time(text):
    """Epoch seconds from a number or an ISO-8601 string; naive ISO is read as UTC."""
    try:
        return float(text)
    except (TypeError, ValueError):
        pass
    stamp = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.timestamp()


def walk(root, since, until=None, max_entries=DEFAULT_MAX_ENTRIES, max_seconds=DEFAULT_MAX_SECONDS, clock=time.monotonic):
    """Return born/rewritten bytes under `root` for the window [since, until]; never raises for a vanishing file.

    born_bytes      files whose birthtime is inside the window (counted once per inode)
    rewritten_bytes files born earlier but modified inside it (reported, never added to born)
    A subtree is skipped when its directory mtime predates the window and it is deeper than ALWAYS_LIST_DEPTH;
    a file is stat'd only inside a directory modified in the window. In-place rewrites do not touch the
    directory mtime, so rewritten_bytes is a lower bound.
    """
    until = float("inf") if until is None else until
    started = clock()
    result = {"born_bytes": 0, "rewritten_bytes": 0, "entries": 0, "seconds": 0.0, "truncated": False,
              "has_birthtime": True, "errors": 0, "method": "birthtime-mtime-pruned"}
    seen_links = set()

    def over_budget():
        if result["entries"] >= max_entries or clock() - started >= max_seconds:
            result["truncated"] = True
        return result["truncated"]

    try:
        root_mtime = os.stat(root, follow_symlinks=False).st_mtime
    except OSError:
        result["errors"] += 1
        result["seconds"] = clock() - started
        return result
    stack = [(root, 0, root_mtime)]
    while stack and not over_budget():
        path, depth, dir_mtime = stack.pop()
        touched = dir_mtime >= since
        try:
            scan = os.scandir(path)
        except OSError:
            result["errors"] += 1
            continue
        with scan:
            for entry in scan:
                if over_budget():
                    break
                result["entries"] += 1
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        info = entry.stat(follow_symlinks=False)
                        if depth + 1 <= ALWAYS_LIST_DEPTH or info.st_mtime >= since:
                            stack.append((entry.path, depth + 1, info.st_mtime))
                        continue
                    if not touched:
                        continue
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    result["errors"] += 1
                    continue
                birth = getattr(info, "st_birthtime", None)
                if birth is None:
                    result["has_birthtime"] = False
                    continue
                size = info.st_blocks * BLOCK
                if info.st_nlink > 1:
                    identity = (info.st_dev, info.st_ino)
                    if identity in seen_links:
                        continue
                    seen_links.add(identity)
                if since <= birth <= until:
                    result["born_bytes"] += size
                elif birth < since and since <= info.st_mtime <= until:
                    result["rewritten_bytes"] += size
    result["seconds"] = round(clock() - started, 3)
    return result


def attribute(kind, walk_result=None, clashing=0, keyless=0, error=False):
    """(attribution, reason): `exclusive` only when the walk is complete and no other holder could have written.

    `clashing` counts other admitted holders on the same exclusion key; `keyless` counts holders with no key
    (legacy), which could write anywhere. Both break exclusivity. Anything unproven is `unknown`, never a guess.
    """
    if error:
        return "unknown", "walk-error"
    if kind == "docker":
        return "shared", "shared-daemon"
    if kind not in EXCLUSIVE_KINDS:
        return "unknown", "no-key"
    if walk_result is None:
        return "unknown", "walk-error"
    if walk_result.get("truncated"):
        return "unknown", "truncated"
    if not walk_result.get("has_birthtime", True):
        return "unknown", "no-birthtime"
    if clashing:
        return "unknown", "clashing-holder"
    if keyless:
        return "unknown", "keyless-holder"
    return "exclusive", "ok"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--path", required=True)
    parser.add_argument("--since", required=True)
    parser.add_argument("--until")
    parser.add_argument("--max-entries", type=int, default=DEFAULT_MAX_ENTRIES)
    parser.add_argument("--max-seconds", type=float, default=DEFAULT_MAX_SECONDS)
    args = parser.parse_args(argv)
    if args.max_entries < 1 or args.max_seconds <= 0:
        parser.error("budgets must be positive")
    since = parse_time(args.since)
    until = parse_time(args.until) if args.until else None
    print(json.dumps(walk(args.path, since, until, args.max_entries, args.max_seconds), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
