#!/usr/bin/env python3
"""Tests for scripts/build-entry-inventory.py (SPE-217): the inventory agrees with external_default's own decisions and never executes anything."""
import contextlib
import importlib.util
import io
import json
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


inv = load("build_entry_inventory_t", "scripts/build-entry-inventory.py")
ed = load("external_default_t", "scripts/external_default.py")


class Inventory(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = {row["entry"]: row for row in inv.rows()}

    def row(self, prefix):
        found = [r for name, r in self.rows.items() if name.startswith(prefix)]
        self.assertEqual(len(found), 1, prefix)
        return found[0]

    def test_default_routing_status_comes_from_external_defaults_own_decision(self):
        selected = {"cargo build/test/clippy", "cargo, workspace-wide", "cargo behind", "shell script of plain"}
        explicit = {"cargo with RUSTFLAGS", "shell script with $VAR", "python wrapper", "git push"}
        for prefix in selected:
            self.assertEqual(self.row(prefix)["status"], "SELECTED", prefix)
        for prefix in explicit:
            row = self.row(prefix)
            self.assertEqual(row["status"], "EXPLICIT_ROUTE", prefix)
            self.assertTrue(row["why"] and row["explicit_route"], prefix)
        self.assertEqual(self.row("cargo with its own")["status"], "NOT_ROUTED")
        self.assertEqual(self.row("la-cargo")["status"], "SELECTED_BY_LA_CARGO")

    def test_charges_follow_internal_charge_including_excess_above_the_class_default(self):
        self.assertEqual((self.row("cargo build/test")["internal_gib_unrouted"], self.row("cargo build/test")["internal_gib_routed"]), (10, 2))
        self.assertEqual((self.row("cargo, workspace")["internal_gib_unrouted"], self.row("cargo, workspace")["internal_gib_routed"]), (40, 6))
        self.assertEqual((self.row("Cargo job declaring")["internal_gib_unrouted"], self.row("Cargo job declaring")["internal_gib_routed"]), (20, 12))

    def test_a_refused_shape_shows_no_routed_charge(self):
        refused = self.row("cargo with its own")
        self.assertEqual((refused["status"], refused["internal_gib_routed"]), ("NOT_ROUTED", None))
        for row in self.rows.values():
            if row["status"] in ("SELECTED", "SELECTED_BY_LA_CARGO", "EXPLICIT_ROUTE"):
                self.assertIsNotNone(row["internal_gib_routed"], row["entry"])
            else:
                self.assertIsNone(row["internal_gib_routed"], row["entry"])

    def test_explicit_routes_name_every_heavy_run_flag(self):
        for prefix in ("cargo with RUSTFLAGS", "shell script with $VAR", "python wrapper", "git push"):
            self.assertIn("--cargo-target-dir T", self.row(prefix)["explicit_route"], prefix)

    def test_shapes_that_cannot_be_routed_are_listed_with_a_reason_not_omitted(self):
        for prefix in ("Node / pnpm", "Python venv", "Docker image"):
            row = self.row(prefix)
            self.assertEqual(row["status"], "NOT_SUPPORTED", prefix)
            self.assertIsNone(row["internal_gib_routed"], prefix)
            self.assertIn("NOT_SUPPORTED", row["note"], prefix)

    def test_the_recorder_and_pre_push_entries_name_their_supported_route(self):
        recorder = self.row("python wrapper")["explicit_route"]
        for needle in ("hdd_route.py reserve", "--cargo-target-dir", "head12"):
            self.assertIn(needle, recorder)
        self.assertIn("--external-proof", self.row("git push")["explicit_route"])

    def test_the_tool_executes_nothing_and_writes_only_throwaway_fixtures(self):
        source = (ROOT / "scripts/build-entry-inventory.py").read_text()
        self.assertIsNone(re.search(r"\bsubprocess\b|os\.system|os\.exec|os\.remove|os\.unlink|shutil\.rmtree", source))

    def test_json_output_is_valid_and_complete(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(inv.main(["--json"]), 0)
        data = json.loads(out.getvalue())
        self.assertEqual(len(data), len(self.rows))
        self.assertTrue(all({"entry", "class", "status", "internal_gib_routed", "note"} <= set(r) for r in data))


if __name__ == "__main__":
    unittest.main()
