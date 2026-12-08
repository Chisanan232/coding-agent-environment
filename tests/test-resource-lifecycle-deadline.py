#!/usr/bin/env python3
"""SPE-217: one deadline bounds inventory (lsof, du, discovery, per-entry loop); fakes only, no real lsof/du/sleep."""
import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parent.parent / "scripts/resource-lifecycle.py"
spec = importlib.util.spec_from_file_location("resource_lifecycle", SCRIPT)
rl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rl)

REAL_OPEN_PATHS = rl.open_paths
SELF = "11111111-1111-1111-1111-111111111111"


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class DeadlineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.clock = Clock()
        for target, value in (("_now", self.clock), ("open_paths", lambda *a, **k: (set(), True))):
            p = mock.patch.object(rl, target, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(rl.os, "getloadavg", lambda: (0.0, 0.0, 0.0))
        p.start()
        self.addCleanup(p.stop)
        (self.root / "sessions").mkdir()
        for n in ("a", "b"):
            d = self.root / n
            d.mkdir()
            (d / "CACHEDIR.TAG").write_text("c")
        self.consumers = self.root / "c.json"
        self.consumers.write_text(json.dumps([["cargo_target", [str(self.root / "a"), str(self.root / "b")]]]))

    def inventory(self, max_seconds):
        out = self.root / "state"
        code = rl.main(["inventory", "--self-session", SELF, "--consumers", str(self.consumers), "--out", str(out),
                        "--sessions-dir", str(self.root / "sessions"), "--max-seconds", str(max_seconds)])
        self.assertEqual(code, 0)
        return json.loads(next(out.glob("inventory-*.json")).read_text())

    def test_calm_host_is_unchanged_and_not_partial(self):
        report = self.inventory(900)
        self.assertFalse(report["partial"])
        self.assertIsNone(report["partial_reason"])
        self.assertEqual(report["schema"], 1)
        self.assertEqual(len(report["resources"]), 2)

    def test_lsof_gets_only_the_remaining_budget_and_never_a_second_attempt_past_it(self):
        seen = []

        def slow_run(cmd, **kw):
            seen.append(kw["timeout"])
            self.clock.t += kw["timeout"]
            raise subprocess.TimeoutExpired(cmd, kw["timeout"])
        with mock.patch.object(rl.subprocess, "run", slow_run):
            paths, known = REAL_OPEN_PATHS(deadline=60.0)
        self.assertEqual(seen, [60.0])   # capped by the budget, and the 300 s retry is skipped
        self.assertEqual((paths, known), (set(), False))

    def test_lsof_is_not_started_after_the_deadline(self):
        self.clock.t = 10
        with mock.patch.object(rl.subprocess, "run", side_effect=AssertionError("lsof started")):
            self.assertEqual(REAL_OPEN_PATHS(deadline=5.0), (set(), False))

    def test_slow_lsof_yields_partial_handles_and_fails_closed(self):
        def lsof_timeout(deadline=None):
            self.clock.t += 61   # the capped lsof burned the whole budget
            return set(), False
        with mock.patch.object(rl, "open_paths", lsof_timeout):
            report = self.inventory(60)
        self.assertTrue(report["partial"])
        self.assertEqual(report["partial_reason"], "handles")
        self.assertFalse(report["handles_known"])
        self.assertEqual(report["resources"], [])

    def test_without_handle_evidence_nothing_is_reclaimable(self):
        # calm clock, lsof returned nothing: every resource, even an owned private target, stays C
        (self.root / "a" / rl.OWNER_RECEIPT).write_text(json.dumps({"session_id": SELF, "reproducible": True, "private": True}))
        with mock.patch.object(rl, "open_paths", lambda *a, **k: (set(), False)):
            report = self.inventory(900)
        self.assertFalse(report["handles_known"])
        self.assertTrue(report["resources"])
        for rec in report["resources"]:
            self.assertEqual(rec["class"], "C")
            self.assertIn("open-handles-unknown", rec["reasons"])

    def test_du_is_capped_by_the_remaining_budget(self):
        timeouts = []

        def fake_run(cmd, **kw):
            timeouts.append(kw["timeout"])
            return mock.Mock(stdout="5\t/x\n")
        self.clock.t = 100
        with mock.patch.object(rl.subprocess, "run", fake_run):
            self.assertEqual(rl.du_kb("/x", timeout=rl._remaining(130.0, rl.DU_TIMEOUT)), 5)
            self.assertEqual(rl.du_kb("/x", timeout=rl._remaining(500.0, rl.DU_TIMEOUT)), 5)
            self.assertIsNone(rl.du_kb("/x", timeout=rl._remaining(90.0, rl.DU_TIMEOUT)))   # nothing left: du not started
        self.assertEqual(timeouts, [30.0, rl.DU_TIMEOUT])

    def test_measure_hands_du_and_the_marker_scan_the_remaining_budget(self):
        seen = {"du": [], "scan": []}
        real_scan = rl.scan_markers

        def fake_run(cmd, **kw):
            seen["du"].append(kw["timeout"])
            return mock.Mock(stdout="5\t/x\n")

        def spy_scan(*a, **kw):
            seen["scan"].append(kw.get("seconds"))
            return real_scan(*a, **kw)
        self.clock.t = 100
        ctx = {"deadline": 130.0, "handles": set(), "handles_known": True, "sessions": [], "self_session": SELF, "sessions_checked": True}
        with mock.patch.object(rl.subprocess, "run", fake_run), mock.patch.object(rl, "scan_markers", spy_scan):
            try:
                rl.measure(str(self.root / "a"), "cargo_target", ctx)
            except KeyError:
                pass                                   # a trimmed ctx may lack keys classify needs; only the budgets matter here
        self.assertTrue(seen["du"] and all(t <= 30.0 for t in seen["du"]), seen)
        self.assertTrue(seen["scan"] and all(t is not None and t <= 30.0 for t in seen["scan"]), seen)

    def test_inventory_gives_open_paths_a_deadline(self):
        got = []
        with mock.patch.object(rl, "open_paths", lambda deadline=None: (got.append(deadline), (set(), True))[1]):
            self.inventory(60)
        self.assertEqual(len(got), 1)
        self.assertIsNotNone(got[0])

    def test_deadline_mid_loop_is_partial_and_names_the_entry(self):
        real = rl.measure

        def measure_then_expire(path, kind, ctx):
            rec = real(path, kind, ctx)
            self.clock.t += 100
            return rec
        with mock.patch.object(rl, "measure", measure_then_expire):
            report = self.inventory(60)
        self.assertTrue(report["partial"])
        self.assertEqual(report["partial_reason"], "measure")
        self.assertEqual(report["partial_entry"], str(self.root / "b"))
        self.assertEqual([r["path"] for r in report["resources"]], [str(self.root / "a")])

    def test_a_measurement_cut_short_by_the_deadline_is_dropped(self):
        real = rl.measure

        def du_cut_short(path, kind, ctx):
            rec = real(path, kind, ctx)
            rec["allocated_bytes"] = None
            self.clock.t += 100
            return rec
        with mock.patch.object(rl, "measure", du_cut_short):
            report = self.inventory(60)
        self.assertEqual(report["partial_reason"], "measure")
        self.assertEqual(report["partial_entry"], str(self.root / "a"))
        self.assertEqual(report["resources"], [])

    def test_slow_discovery_stops_between_patterns(self):
        def tick(pattern):
            self.clock.t += 100
            return []
        with mock.patch.object(rl.glob, "glob", tick):
            found = rl.discover([("cargo_target", ["p1", "p2", "p3"])], deadline=150.0)
        self.assertEqual(found, [])
        self.assertEqual(self.clock.t, 200)   # p3 never globbed
        report = self.inventory(900)
        self.assertFalse(report["partial"])


if __name__ == "__main__":
    unittest.main()
