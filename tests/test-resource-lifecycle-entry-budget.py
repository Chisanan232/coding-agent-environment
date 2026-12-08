#!/usr/bin/env python3
"""SPE-217 slice 2: one entry gets a bounded share of the global budget; fakes only, no real lsof/du/sleep."""
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parent.parent / "scripts/resource-lifecycle.py"
spec = importlib.util.spec_from_file_location("resource_lifecycle", SCRIPT)
rl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rl)

SELF = "11111111-1111-1111-1111-111111111111"


class Clock:
    t = 0.0

    def __call__(self):
        return self.t


class EntryBudgetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.clock = Clock()
        for obj, name, value in ((rl, "_now", self.clock), (rl, "open_paths", lambda *a, **k: (set(), True)),
                                 (rl.os, "getloadavg", lambda: (0.0, 0.0, 0.0))):
            p = mock.patch.object(obj, name, value)
            p.start()
            self.addCleanup(p.stop)
        (self.root / "sessions").mkdir()
        self.dirs = []
        for n in ("monster", "small1", "small2"):
            d = self.root / n
            d.mkdir()
            (d / "CACHEDIR.TAG").write_text("c")
            self.dirs.append(str(d))
        self.consumers = self.root / "c.json"
        self.consumers.write_text(json.dumps([["cargo_target", self.dirs]]))
        # du: the monster burns whatever timeout it is given (and fails); small trees take 1 s and measure 5 KiB
        self.du_timeouts = {}

        def fake_du(path, apparent=False, timeout=rl.DU_TIMEOUT):
            if timeout <= 0:
                return None
            self.du_timeouts.setdefault(Path(path).name, []).append(timeout)
            if Path(path).name == "monster":
                self.clock.t += timeout
                return None
            self.clock.t += 1
            return 5
        p = mock.patch.object(rl, "du_kb", fake_du)
        p.start()
        self.addCleanup(p.stop)

    def inventory(self, max_seconds):
        out = self.root / "state"
        code = rl.main(["inventory", "--self-session", SELF, "--consumers", str(self.consumers), "--out", str(out),
                        "--sessions-dir", str(self.root / "sessions"), "--max-seconds", str(max_seconds)])
        self.assertEqual(code, 0)
        report = json.loads(next(out.glob("inventory-*.json")).read_text())
        manifests = [json.loads(m.read_text()) for m in out.glob("manifest-*.json")]
        return report, manifests

    def test_monster_is_skipped_and_the_rest_are_measured(self):
        report, _ = self.inventory(90)
        self.assertFalse(report["partial"])
        self.assertEqual(sorted(Path(r["path"]).name for r in report["resources"]), ["small1", "small2"])
        self.assertEqual(report["unmeasured_count"], 1)
        rec = report["unmeasured"][0]
        self.assertEqual((Path(rec["path"]).name, rec["class"], rec["reasons"]), ("monster", "C", ["entry-budget"]))
        self.assertIsNone(rec["allocated_bytes"])
        self.assertEqual(report["schema"], 1)

    def test_monster_du_is_capped_to_its_share(self):
        self.inventory(90)
        self.assertTrue(all(t <= 15 for t in self.du_timeouts["monster"]), self.du_timeouts)

    def test_unmeasured_entry_is_never_ab_nor_in_any_manifest(self):
        # even an owner-claimed private target that could not be measured stays out of A/B and of every manifest
        (Path(self.dirs[0]) / rl.OWNER_RECEIPT).write_text(json.dumps({"session_id": SELF, "reproducible": True, "private": True}))
        report, manifests = self.inventory(90)
        self.assertEqual(len(manifests), 3)
        for m in manifests:
            self.assertNotIn(self.dirs[0], [e["path"] for e in m["entries"]])
        self.assertNotIn(self.dirs[0], [r["path"] for r in report["resources"]])
        self.assertTrue(all(u["class"] == "C" for u in report["unmeasured"]))

    def test_global_deadline_still_gives_partial_and_names_the_entry(self):
        real = rl.measure

        def measure_then_expire(path, kind, ctx):
            rec = real(path, kind, ctx)
            if Path(path).name == "small1":
                rec["allocated_bytes"] = None
                self.clock.t += 1000
            return rec
        with mock.patch.object(rl, "measure", measure_then_expire):
            report, _ = self.inventory(90)
        self.assertTrue(report["partial"])
        self.assertEqual(report["partial_reason"], "measure")
        self.assertEqual(report["partial_entry"], self.dirs[1])
        self.assertEqual([Path(u["path"]).name for u in report["unmeasured"]], ["monster"])

    def test_a_du_that_fails_fast_is_not_mislabelled_as_an_entry_budget_skip(self):
        def failing_du(path, apparent=False, timeout=rl.DU_TIMEOUT):
            return None if Path(path).name == "small1" else 5          # fails at once: the clock does not move

        with mock.patch.object(rl, "du_kb", failing_du):
            report, _ = self.inventory(90)
        self.assertEqual(report["unmeasured_count"], 0)
        self.assertIn("small1", [Path(r["path"]).name for r in report["resources"]])

    def test_calm_case_has_nothing_unmeasured(self):
        with mock.patch.object(rl, "du_kb", lambda *a, **k: 5):
            report, _ = self.inventory(900)
        self.assertFalse(report["partial"])
        self.assertEqual((report["unmeasured_count"], report["unmeasured"]), (0, []))
        self.assertEqual(len(report["resources"]), 3)

    def test_budget_formula(self):
        self.assertEqual(rl.entry_budget(900, 900), 112.5)
        self.assertEqual(rl.entry_budget(90, 90), 15)        # floor
        self.assertEqual(rl.entry_budget(900, 20), 20)       # never more than what is left
        self.assertEqual(rl.entry_budget(5, 5), 5)           # tiny budget: whatever is left
        self.assertEqual(rl.entry_budget(0, 0), 0)
        self.assertEqual(rl.entry_budget(-3, -3), 0)


if __name__ == "__main__":
    unittest.main()
