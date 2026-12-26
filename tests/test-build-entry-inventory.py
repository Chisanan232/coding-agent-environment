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
        selected = {"cargo build/test/clippy", "cargo test/clippy --workspace", "cargo behind", "shell script of plain"}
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
        self.assertEqual((self.row("cargo test/clippy --workspace")["internal_gib_unrouted"], self.row("cargo test/clippy --workspace")["internal_gib_routed"]), (40, 6))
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

    def test_workspace_examples_carry_the_real_workspace_class_and_package_examples_the_crate_class(self):
        for prefix in ("cargo test/clippy --workspace", "shell script of plain", "git push"):
            self.assertEqual(self.row(prefix)["class"], "build-workspace", prefix)
        for prefix in ("cargo build/test", "cargo behind", "cargo with RUSTFLAGS", "cargo with its own", "shell script with $VAR", "python wrapper", "Cargo job declaring"):
            self.assertEqual(self.row(prefix)["class"], "build-crate", prefix)

    def test_unknown_node_and_python_loads_have_no_class_no_charge_and_are_never_light(self):
        for prefix in ("Node / pnpm", "Python venv"):
            row = self.row(prefix)
            self.assertIsNone(row["class"], prefix)
            self.assertNotEqual(row["class"], "light", prefix)
            self.assertIsNone(row["internal_gib_unrouted"], prefix)
            self.assertIsNone(row["internal_gib_routed"], prefix)
            self.assertEqual(row["status"], "NOT_SUPPORTED", prefix)
            self.assertIn("never defaulted to light", row["note"], prefix)
        self.assertNotIn("light", {row["class"] for row in self.rows.values()})

    def test_the_recorder_example_names_the_explicit_build_crate_class_the_localagent_wrapper_needed(self):
        recorder = self.row("python wrapper")
        self.assertIn("--class build-crate", recorder["explicit_route"])
        self.assertIn("#188", recorder["note"])
        self.assertIn("#188", recorder["evidence"])
        for prefix in ("cargo with RUSTFLAGS", "shell script with $VAR"):
            self.assertIn("--class build-crate", self.row(prefix)["explicit_route"], prefix)
        self.assertIn("--class build-workspace", self.row("git push")["explicit_route"])

    def test_every_row_says_whether_it_is_an_offline_example_or_a_report_and_never_claims_observed_use(self):
        for row in self.rows.values():
            self.assertTrue(row["evidence"], row["entry"])
        offline = [row for row in self.rows.values() if row["evidence"].startswith("offline example only")]
        reported = [row for row in self.rows.values() if not row["evidence"].startswith("offline example only")]
        self.assertGreaterEqual(len(offline), 10)
        self.assertEqual({row["entry"].split(":")[0].split(" with")[0] for row in reported}, {"python wrapper", "git push"})
        for row in reported:
            self.assertRegex(row["evidence"], r"not re-(run|verified) here", row["entry"])
        for row in offline:
            self.assertNotIn("observed use", row["evidence"])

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
