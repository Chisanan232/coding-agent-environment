#!/usr/bin/env python3
"""heavy-run prints, before a job queues, how much of its internal charge is an estimate above the class default and which queued entries
share its exclusion key (SPE-217). Observation only: the job is never resized, rerouted or refused by these notes."""
import types
import unittest
import unittest.mock
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GIB = 2 ** 30
loader = SourceFileLoader("heavy_run_notes", str(ROOT / "scripts/heavy-run"))
hr = module_from_spec(spec_from_loader("heavy_run_notes", loader))
loader.exec_module(hr)

SHARED = "cargo-target:/Users/x/.cargo/shared-target"


def fake_admission(entries, keys=(SHARED,), error=None):
    return types.SimpleNamespace(
        WORKLOAD_CLASSES={"build-crate": {"disk_gib": 10}},
        resolve_workload=lambda *a, **k: ({"excl_keys": list(keys)}, error),
        _excl_id_set=lambda entry: set(entry.get("excl_keys") or []),
        _queue_entries=lambda path: (entries, []),
        default_state_path=lambda: "/nonexistent")


def args(route=None):
    return types.SimpleNamespace(workload_class="build-crate", bytes=20 * GIB, no_cargo_target=False, external_route=route)


def routed(declared, internal, residual=2 * GIB):
    return {"plan": {"internal_bytes": internal, "residual_bytes": residual}, "saved": {"bytes": declared}}


class Notes(unittest.TestCase):
    def notes(self, entries, route=None, **kw):
        with unittest.mock.patch.object(hr, "_load_lib", return_value=fake_admission(entries, **kw)):
            return hr.submission_notes(args(route), {}, ["cargo", "build"])

    def test_excess_over_the_class_default_is_shown_against_the_measured_residual(self):
        lines = self.notes([], routed(20 * GIB, 12 * GIB))
        self.assertEqual(len(lines), 1)
        self.assertIn("internal charge 12 GiB = measured residual 2 GiB + 10 GiB of your 20 GiB estimate above the 10 GiB class default", lines[0])
        self.assertIn("nothing is resized", lines[0])

    def test_an_estimate_within_the_class_default_has_no_excess_note(self):
        self.assertEqual(self.notes([], routed(10 * GIB, 2 * GIB)), [])

    def test_a_shared_key_clash_names_the_entry_and_only_active_states(self):
        entries = [{"id": "q1", "label": "head", "state": "QUEUED", "excl_keys": [SHARED]},
                   {"id": "q2", "label": "done", "state": "RELEASED", "excl_keys": [SHARED]},
                   {"id": "q3", "label": "apart", "state": "QUEUED", "excl_keys": ["cargo-target:/elsewhere"]}]
        lines = self.notes(entries)
        self.assertEqual(len(lines), 1)
        self.assertIn("q1 (head, QUEUED)", lines[0])
        self.assertIn("backfill will not overtake", lines[0])

    def test_a_distinct_key_and_a_failing_lookup_produce_no_notes_and_never_raise(self):
        self.assertEqual(self.notes([{"id": "q3", "label": "apart", "state": "QUEUED", "excl_keys": ["cargo-target:/elsewhere"]}]), [])
        with unittest.mock.patch.object(hr, "_load_lib", side_effect=RuntimeError("boom")):
            self.assertEqual(hr.submission_notes(args(), {}, ["cargo"]), [])

    def test_at_most_three_clashes_are_listed(self):
        entries = [{"id": "q%d" % n, "label": "l", "state": "QUEUED", "excl_keys": [SHARED]} for n in range(6)]
        self.assertEqual(len(self.notes(entries)), 3)


if __name__ == "__main__":
    unittest.main()
