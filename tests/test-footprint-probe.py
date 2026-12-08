#!/usr/bin/env python3
"""Footprint walker and attribution (SPE-216 slice 1): bounded, read-only, attribution never guessed."""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import contextlib
import io
import json
import os
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = spec_from_file_location("footprint_probe", ROOT / "scripts/footprint-probe.py")
fp = module_from_spec(spec)
spec.loader.exec_module(fp)

PAST = time.time() - 10_000


def put(path, size, mtime=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


class Walk(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / "target"
        self.root.mkdir()
        self.since = time.time() - 5

    def test_new_file_is_born_and_counted_in_blocks(self):
        put(self.root / "debug/a.rlib", 100_000)
        result = fp.walk(self.root, self.since)
        self.assertGreaterEqual(result["born_bytes"], 100_000)
        self.assertEqual(result["born_bytes"] % 512, 0)
        self.assertFalse(result["truncated"])

    def test_file_born_before_window_is_not_counted(self):
        put(self.root / "old.rlib", 50_000)
        result = fp.walk(self.root, time.time() + 60)
        self.assertEqual(result["born_bytes"], 0)

    def test_rewritten_is_reported_apart_from_born(self):
        put(self.root / "old.rlib", 50_000)
        future = time.time() + 120
        os.utime(self.root / "old.rlib", (future, future))
        os.utime(self.root, (future, future))  # a sibling was created, so the directory mtime moved
        result = fp.walk(self.root, time.time() + 60, until=future + 10)
        self.assertEqual(result["born_bytes"], 0)
        self.assertGreaterEqual(result["rewritten_bytes"], 50_000)

    def test_in_place_rewrite_in_untouched_directory_is_a_documented_lower_bound(self):
        put(self.root / "old.rlib", 50_000)
        future = time.time() + 120
        os.utime(self.root, (PAST, PAST))
        os.utime(self.root / "old.rlib", (future, future))
        result = fp.walk(self.root, time.time() + 60, until=future + 10)
        self.assertEqual(result["rewritten_bytes"], 0)

    def test_hardlinks_count_once(self):
        put(self.root / "deps/a.rlib", 80_000)
        os.link(self.root / "deps/a.rlib", self.root / "a.rlib")
        result = fp.walk(self.root, self.since)
        self.assertLess(result["born_bytes"], 160_000)
        self.assertGreaterEqual(result["born_bytes"], 80_000)

    def test_symlinks_are_not_followed(self):
        outside = Path(self.temp.name).resolve() / "outside"
        put(outside / "big", 200_000)
        os.symlink(outside, self.root / "link")
        os.symlink(outside / "big", self.root / "linkfile")
        self.assertEqual(fp.walk(self.root, self.since)["born_bytes"], 0)

    def test_deep_untouched_subtree_is_pruned(self):
        deep = self.root
        for part in "abcdef":
            deep = deep / part
        put(deep / "old.o", 30_000, PAST)
        for directory in [deep, *deep.parents]:
            if directory == self.root.parent:
                break
            os.utime(directory, (PAST, PAST))
        result = fp.walk(self.root, self.since)
        self.assertEqual(result["born_bytes"], 0)
        self.assertLess(result["entries"], 10)

    def test_entry_budget_sets_truncated(self):
        for index in range(30):
            put(self.root / f"f{index}", 10)
        result = fp.walk(self.root, self.since, max_entries=5)
        self.assertTrue(result["truncated"])
        self.assertLessEqual(result["entries"], 5)

    def test_time_budget_sets_truncated(self):
        for index in range(10):
            put(self.root / f"f{index}", 10)
        ticks = iter(range(0, 1000))
        result = fp.walk(self.root, self.since, max_seconds=3, clock=lambda: next(ticks))
        self.assertTrue(result["truncated"])

    def test_missing_root_reports_error_without_raising(self):
        result = fp.walk(self.root / "nope", self.since)
        self.assertEqual(result["errors"], 1)
        self.assertEqual(result["born_bytes"], 0)

    def test_until_excludes_files_born_after_the_window(self):
        put(self.root / "late", 40_000)
        result = fp.walk(self.root, self.since, until=self.since + 1)
        self.assertEqual(result["born_bytes"], 0)


class Attribute(unittest.TestCase):
    OK = {"truncated": False, "has_birthtime": True}

    def test_exclusive_only_when_everything_is_proven(self):
        for kind in ("cargo-isolated", "cargo-shared"):
            self.assertEqual(fp.attribute(kind, self.OK), ("exclusive", "ok"))

    def test_each_doubt_forces_unknown_with_a_reason(self):
        cases = [
            (dict(kind="cargo-shared", walk_result={"truncated": True}), "truncated"),
            (dict(kind="cargo-shared", walk_result={"truncated": False, "has_birthtime": False}), "no-birthtime"),
            (dict(kind="cargo-shared", walk_result=self.OK, clashing=1), "clashing-holder"),
            (dict(kind="cargo-shared", walk_result=self.OK, keyless=2), "keyless-holder"),
            (dict(kind="cargo-shared", walk_result=self.OK, error=True), "walk-error"),
            (dict(kind="cargo-shared", walk_result=None), "walk-error"),
            (dict(kind="none", walk_result=self.OK), "no-key"),
            (dict(kind="unheard-of", walk_result=self.OK), "no-key"),
        ]
        for kwargs, reason in cases:
            with self.subTest(reason=reason, kwargs=kwargs):
                self.assertEqual(fp.attribute(**kwargs), ("unknown", reason))

    def test_docker_is_shared_and_never_exclusive(self):
        self.assertEqual(fp.attribute("docker", self.OK), ("shared", "shared-daemon"))
        self.assertEqual(fp.attribute("docker", None), ("shared", "shared-daemon"))

    def test_attribution_values_are_closed(self):
        for kind in ("cargo-isolated", "cargo-shared", "docker", "none", "x"):
            self.assertIn(fp.attribute(kind, self.OK)[0], fp.ATTRIBUTIONS)


class Cli(unittest.TestCase):
    def test_cli_prints_json_and_is_read_only(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / "t"
            put(root / "a", 20_000)
            before = sorted(p.name for p in root.iterdir())
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(fp.main(["--path", str(root), "--since", str(time.time() - 5)]), 0)
            data = json.loads(out.getvalue())
            self.assertGreaterEqual(data["born_bytes"], 20_000)
            self.assertEqual(before, sorted(p.name for p in root.iterdir()))

    def test_parse_time_accepts_epoch_and_iso(self):
        self.assertEqual(fp.parse_time("100"), 100.0)
        self.assertEqual(fp.parse_time("1970-01-01T00:01:40Z"), 100.0)
        self.assertEqual(fp.parse_time("1970-01-01T00:01:40"), 100.0)

    def test_bad_budget_is_a_usage_error(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            fp.main(["--path", ".", "--since", "1", "--max-entries", "0"])


if __name__ == "__main__":
    unittest.main()
