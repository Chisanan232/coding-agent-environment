#!/usr/bin/env python3
"""Bounded, read-only footprint walker for per-entry resource measurement (SPE-216).

Counts bytes *born* (st_birthtime inside the run window) under one directory, so a run's footprint is
attributed to its own exclusive resource instead of being inferred from overlapping host-wide free-space
deltas. Metadata reads only; every walk is bounded by an entry budget and a time budget, and a budget hit is
reported as `truncated`, which forces attribution `unknown`. Nothing here writes, deletes or follows symlinks.

  footprint-probe.py --path DIR --since EPOCH_OR_ISO [--until EPOCH_OR_ISO] [--max-entries N] [--max-seconds S]

The root must already be a realpath: a root that is, or passes through, a symlink is refused (`root_error`), and on macOS /tmp,
/var and /etc are symlinks, so callers pass os.path.realpath(dir). A directory on another device than the root (a mount point) is
not entered and counts as an error, so the walk is never `exclusive` over a tree it did not fully cover.
"""
import argparse
import json
import os
import stat
import sys
import time
from datetime import datetime, timezone

BLOCK = 512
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


def _finite_time(text):
    value = parse_time(text)
    if value != value or value in (float("inf"), float("-inf")):
        raise ValueError("not a finite time: %r" % (text,))
    return value


def walk(root, since, until=None, max_entries=DEFAULT_MAX_ENTRIES, max_seconds=DEFAULT_MAX_SECONDS, clock=time.monotonic):
    """Return born/rewritten bytes under `root` for the window [since, until]; never raises for a vanishing file.

    born_bytes      files whose birthtime is inside the window (counted once per inode)
    rewritten_bytes files born earlier but modified inside it (reported, never added to born)
    Every directory is listed (a new file deep in an old chain changes only its own parent's mtime, so pruning by
    ancestor mtime would silently miss it); a file is stat'd only inside a directory modified in the window, because
    creating a file always touches its directory. In-place rewrites do not touch the directory mtime, so
    rewritten_bytes is a lower bound, and born_bytes assumes honest directory mtimes (a tar/rsync extraction or
    `touch -d` on a directory can hide new files there). A budget hit or any read error is reported, never hidden.
    """
    until = float("inf") if until is None else until
    started = clock()
    result = {"born_bytes": 0, "rewritten_bytes": 0, "entries": 0, "seconds": 0.0, "truncated": False,
              "has_birthtime": hasattr(os.stat_result, "st_birthtime"), "errors": 0, "root_error": None, "method": "birthtime-mtime-pruned"}
    seen_links = set()

    def over_budget():
        if result["entries"] >= max_entries or clock() - started >= max_seconds:
            result["truncated"] = True
        return result["truncated"]

    try:
        # lstat resolves a symlink when the path ends in a separator, so refuse any root whose real path differs.
        if os.path.realpath(root) != os.path.abspath(root):
            raise OSError("root is or passes through a symlink")
        root_info = os.stat(root, follow_symlinks=False)
        if not stat.S_ISDIR(root_info.st_mode):
            raise OSError("root is not a plain directory")
        root_mtime = root_info.st_mtime
        root_dev = root_info.st_dev
    except OSError as exc:
        result["errors"] += 1
        result["root_error"] = str(exc) or exc.__class__.__name__
        result["seconds"] = round(clock() - started, 3)
        return result
    stack = [(root, root_mtime)]
    while stack and not over_budget():
        path, dir_mtime = stack.pop()
        touched = dir_mtime >= since
        try:
            scan = os.scandir(path)
        except OSError:
            result["errors"] += 1
            continue
        try:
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
                            if info.st_dev != root_dev:
                                result["errors"] += 1  # a mount point: its contents are not this root's footprint, and are not covered
                                result["device_boundary"] = result.get("device_boundary", 0) + 1
                                continue
                            stack.append((entry.path, info.st_mtime))
                            continue
                        if not touched:
                            continue
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        result["errors"] += 1
                        continue
                    birth = getattr(info, "st_birthtime", None)
                    if not birth:  # absent, or 0 on filesystems that do not record it: birth time is unknown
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
        except OSError:
            result["errors"] += 1  # the directory vanished or became unreadable mid-listing: an incomplete walk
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
    # A missing key is unproven, never a pass: a partial or hand-built walk result cannot be `exclusive`.
    if walk_result is None or type(walk_result.get("errors")) is not int or walk_result["errors"]:
        return "unknown", "walk-error"
    if walk_result.get("truncated", True):
        return "unknown", "truncated"
    if not walk_result.get("has_birthtime", False):
        return "unknown", "no-birthtime"
    if clashing:
        return "unknown", "clashing-holder"
    if keyless:
        return "unknown", "keyless-holder"
    return "exclusive", "ok"


def main(argv=None):
    """Print the walk as JSON. Exit 0 only for a complete walk; 3 when it was truncated, hit read errors or the platform has no birthtime."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--path", required=True)
    parser.add_argument("--since", required=True)
    parser.add_argument("--until")
    parser.add_argument("--max-entries", type=int, default=DEFAULT_MAX_ENTRIES)
    parser.add_argument("--max-seconds", type=float, default=DEFAULT_MAX_SECONDS)
    args = parser.parse_args(argv)
    if args.max_entries < 1 or not 0 < args.max_seconds < float("inf"):
        parser.error("budgets must be positive and finite")
    try:
        since = _finite_time(args.since)
        until = _finite_time(args.until) if args.until is not None else None
    except ValueError as exc:
        parser.error(str(exc))
    if until is not None and until < since:
        parser.error("--until precedes --since")
    result = walk(args.path, since, until, args.max_entries, args.max_seconds)
    print(json.dumps(result, sort_keys=True))
    return 3 if result["truncated"] or result["errors"] or not result["has_birthtime"] else 0


if __name__ == "__main__":
    sys.exit(main())
