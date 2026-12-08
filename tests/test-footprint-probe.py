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
import unittest.mock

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

    def test_new_file_deep_under_an_untouched_chain_is_still_found(self):
        deep = self.root
        for part in "abcdef":
            deep = deep / part
        deep.mkdir(parents=True)
        for directory in [self.root / "a", self.root / "a/b", self.root / "a/b/c", self.root / "a/b/c/d", self.root / "a/b/c/d/e"]:
            os.utime(directory, (PAST, PAST))
        os.utime(self.root, (PAST, PAST))
        put(deep / "new.o", 30_000)  # touches only its own directory, not any ancestor
        result = fp.walk(self.root, self.since)
        self.assertGreaterEqual(result["born_bytes"], 30_000)

    def test_old_files_in_an_untouched_directory_are_not_statted(self):
        put(self.root / "old.o", 30_000, PAST)
        os.utime(self.root, (PAST, PAST))
        self.assertEqual(fp.walk(self.root, self.since)["born_bytes"], 0)

    def test_files_in_an_untouched_directory_are_never_statted(self):
        put(self.root / "quiet/old.o", 30_000, PAST)
        os.utime(self.root / "quiet", (PAST, PAST))
        put(self.root / "busy/new.o", 30_000)
        real, statted = os.scandir, []

        class Spy:
            def __init__(self, entry):
                self.entry = entry
                self.path, self.name = entry.path, entry.name

            def is_symlink(self):
                return self.entry.is_symlink()

            def is_dir(self, follow_symlinks=True):
                return self.entry.is_dir(follow_symlinks=follow_symlinks)

            def stat(self, follow_symlinks=True):
                if not self.entry.is_dir(follow_symlinks=False):
                    statted.append(self.path)
                return self.entry.stat(follow_symlinks=follow_symlinks)

        class Scan:
            def __init__(self, inner):
                self.inner = inner

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.inner.close()

            def __iter__(self):
                return (Spy(e) for e in self.inner)

        with unittest.mock.patch.object(fp.os, "scandir", lambda path: Scan(real(path))):
            result = fp.walk(self.root, self.since)
        self.assertEqual(statted, [str(self.root / "busy/new.o")])
        self.assertGreaterEqual(result["born_bytes"], 30_000)

    def test_a_directory_on_another_device_is_not_entered_and_is_an_error(self):
        put(self.root / "mnt/big.o", 30_000)
        put(self.root / "ok/a.o", 10_000)
        mount = str(self.root / "mnt")

        class Info:
            def __init__(self, inner):
                self.inner = inner

            def __getattr__(self, name):
                return self.inner.st_dev + 1 if name == "st_dev" else getattr(self.inner, name)

        real_scandir = os.scandir

        class Scan:
            def __init__(self, inner):
                self.inner = inner

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.inner.close()

            def __iter__(self):
                for entry in self.inner:
                    yield Foreign(entry) if entry.path == mount else entry

        class Foreign:
            def __init__(self, entry):
                self.entry, self.path, self.name = entry, entry.path, entry.name

            def is_symlink(self):
                return False

            def is_dir(self, follow_symlinks=True):
                return True

            def stat(self, follow_symlinks=True):
                return Info(self.entry.stat(follow_symlinks=False))

        with unittest.mock.patch.object(fp.os, "scandir", lambda path: Scan(real_scandir(path))):
            result = fp.walk(self.root, self.since)
        self.assertEqual((result["errors"], result["device_boundary"]), (1, 1))
        self.assertLess(result["born_bytes"], 30_000 + 10_000)
        self.assertGreaterEqual(result["born_bytes"], 10_000)
        self.assertEqual(fp.attribute("cargo-shared", result), ("unknown", "walk-error"))

    def test_vanishing_directory_mid_listing_is_an_error_not_a_crash(self):
        put(self.root / "sub/a", 10)
        real = os.scandir

        class Exploding:
            def __init__(self, inner):
                self.inner = inner

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.inner.close()

            def __iter__(self):
                raise FileNotFoundError("gone")

        def fake(path):
            return Exploding(real(path)) if str(path).endswith("sub") else real(path)

        with unittest.mock.patch.object(fp.os, "scandir", fake):
            result = fp.walk(self.root, self.since)
        self.assertEqual(result["errors"], 1)
        self.assertEqual(fp.attribute("cargo-shared", result), ("unknown", "walk-error"))

    def test_a_symlinked_root_is_refused(self):
        real = Path(self.temp.name).resolve() / "real"
        put(real / "a", 20_000)
        link = Path(self.temp.name).resolve() / "link"
        os.symlink(real, link)
        result = fp.walk(link, self.since)
        self.assertEqual((result["errors"], result["born_bytes"]), (1, 0))
        self.assertIn("symlink", result["root_error"])

    def test_a_symlinked_root_with_a_trailing_slash_is_refused_too(self):
        real = Path(self.temp.name).resolve() / "real2"
        put(real / "a", 20_000)
        link = Path(self.temp.name).resolve() / "link2"
        os.symlink(real, link)
        for spelling in (str(link), str(link) + "/"):
            with self.subTest(spelling=spelling):
                result = fp.walk(spelling, self.since)
                self.assertEqual((result["errors"], result["born_bytes"]), (1, 0))

    def test_a_platform_without_birthtime_reports_it_up_front(self):
        put(self.root / "a", 20_000)
        self.assertTrue(fp.walk(self.root, self.since)["has_birthtime"])
        with unittest.mock.patch.object(fp.os, "stat_result", type("NoBirth", (), {}), create=True):
            self.assertFalse(fp.walk(self.root, self.since)["has_birthtime"])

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
        self.assertTrue(result["root_error"])
        self.assertEqual(fp.attribute("cargo-shared", result), ("unknown", "walk-error"))

    def test_until_excludes_files_born_after_the_window(self):
        put(self.root / "late", 40_000)
        result = fp.walk(self.root, self.since, until=self.since + 1)
        self.assertEqual(result["born_bytes"], 0)


class Attribute(unittest.TestCase):
    OK = {"truncated": False, "has_birthtime": True, "errors": 0}

    def test_exclusive_only_when_everything_is_proven(self):
        for kind in ("cargo-isolated", "cargo-shared"):
            self.assertEqual(fp.attribute(kind, self.OK), ("exclusive", "ok"))

    def test_each_doubt_forces_unknown_with_a_reason(self):
        cases = [
            (dict(kind="cargo-shared", walk_result={"truncated": True, "errors": 0}), "truncated"),
            (dict(kind="cargo-shared", walk_result={"truncated": False, "has_birthtime": False, "errors": 0}), "no-birthtime"),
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

    def test_missing_walk_keys_default_to_unproven(self):
        cases = [({"has_birthtime": True, "errors": 0}, "truncated"), ({"truncated": False, "errors": 0}, "no-birthtime"),
                 ({"truncated": False, "has_birthtime": True}, "walk-error"), ({}, "walk-error"),
                 ({"truncated": False, "has_birthtime": True, "errors": None}, "walk-error"),
                 ({"truncated": False, "has_birthtime": True, "errors": "0"}, "walk-error")]
        for walk_result, reason in cases:
            with self.subTest(walk_result=walk_result):
                self.assertEqual(fp.attribute("cargo-shared", walk_result), ("unknown", reason))

    def test_a_walk_with_read_errors_is_never_exclusive(self):
        self.assertEqual(fp.attribute("cargo-isolated", {"truncated": False, "has_birthtime": True, "errors": 2}),
                         ("unknown", "walk-error"))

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

    def test_truncated_or_failed_walk_exits_nonzero_but_still_prints(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / "t"
            for index in range(10):
                put(root / f"f{index}", 10)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = fp.main(["--path", str(root), "--since", str(time.time() - 5), "--max-entries", "2"])
            self.assertEqual(code, 3)
            self.assertTrue(json.loads(out.getvalue())["truncated"])
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(fp.main(["--path", str(root / "nope"), "--since", "1"]), 3)
            with contextlib.redirect_stdout(io.StringIO()), unittest.mock.patch.object(fp.os, "stat_result", type("NoBirth", (), {}), create=True):
                self.assertEqual(fp.main(["--path", str(root), "--since", "1"]), 3)

    def test_bad_times_are_usage_errors_not_tracebacks(self):
        for extra in (["--since", "not-a-time"], ["--since", "nan"], ["--since", "inf"], ["--since", "10", "--until", "5"], ["--since", "1", "--until", ""]):
            argv = ["--path", "."] + extra
            with self.subTest(extra=extra), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                fp.main(argv)
            self.assertEqual(caught.exception.code, 2)

    def test_bad_budget_is_a_usage_error(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            fp.main(["--path", ".", "--since", "1", "--max-entries", "0"])


if __name__ == "__main__":
    unittest.main()
