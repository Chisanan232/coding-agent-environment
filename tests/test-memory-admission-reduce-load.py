#!/usr/bin/env python3
"""Reduce-load diagnostic of the memory gate (SPE-217): executable names and resident sizes from the one `ps` read the gate already does, never
command-line arguments or user-identity columns; the raw `comm` is an executable path and only a sanitised basename is exported (host-derived, so still host-specific); limited visibility is reported as limited, never as low usage; the verdict, reasons and state are unchanged by it.
Pure fixtures: no process is read, signalled or started, and nothing is written or deleted."""
import importlib.util
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("ma", ROOT + "/scripts/memory-admission.py")
ma = importlib.util.module_from_spec(spec)
sys.modules["ma"] = ma
spec.loader.exec_module(ma)
GIB = 2**30
PAGE = 16384
RAM = 128 * GIB


def row(pid, rss_kib, comm, ppid=1, state="S", cpu="0.0"):
    return f"{pid} {ppid} {state} 1:00:00 0:01.00 {cpu} {rss_kib} {comm}"


def ps(*rows):
    return "\n".join(rows) + "\n"


def vm_for(resident_gib, compressor_gib=50):
    pages = int(resident_gib * GIB / PAGE)
    return {"page_size": PAGE, "active": pages // 2, "inactive": pages // 4, "wired": pages - pages // 2 - pages // 4,
            "compressor": int(compressor_gib * GIB / PAGE), "swapins": 0, "swapouts": 0}


FULL = ps(row(10, 20 * 2**20, "/Applications/Big Editor.app/Contents/MacOS/Big Editor"),
          row(11, 6 * 2**20, "/usr/bin/python3"), row(12, 5 * 2**20, "/usr/bin/python3"),
          row(13, 3 * 2**20, "/usr/libexec/syspolicyd"), row(14, 1 * 2**20, "/usr/bin/zsh"), row(15, 2**19, "/sbin/launchd"),
          row(16, 2**18, "/usr/sbin/distnoted"))


class Summary(unittest.TestCase):
    def test_names_are_grouped_and_ranked_by_resident_size(self):
        s = ma.summarize_consumers(FULL, vm_for(30))
        self.assertEqual([x["name"] for x in s["top"]], ["Big Editor", "python3", "syspolicyd", "zsh", "launchd"])
        self.assertEqual((s["top"][1]["procs"], s["top"][1]["rss"]), (2, 11 * GIB))
        self.assertEqual(s["rows"], 7)

    def test_full_visibility_when_the_view_covers_host_resident_memory(self):
        s = ma.summarize_consumers(FULL, vm_for(30))
        self.assertEqual(s["visibility"], "full"); self.assertGreaterEqual(s["visible_share"], 0.5)

    def test_limited_visibility_when_most_host_memory_is_not_in_the_view(self):
        s = ma.summarize_consumers(FULL, vm_for(100))                      # the view shows ~36 GiB of ~100 GiB
        self.assertEqual(s["visibility"], "limited"); self.assertLess(s["visible_share"], 0.5)

    def test_any_unreadable_row_makes_the_view_limited_even_with_a_high_share(self):
        s = ma.summarize_consumers(FULL + "12 x y z\n", vm_for(30))
        self.assertGreaterEqual(s["visible_share"], 0.5); self.assertEqual((s["visibility"], s["unparsed"]), ("limited", 1))
        self.assertIn("1 process row(s) could not be read", ma.consumer_note(s))

    def test_visibility_is_unknown_without_a_vm_reading_never_assumed_full(self):
        for vm in (None, {}, {"page_size": PAGE}, {"page_size": PAGE, "active": 1, "wired": 1}):
            self.assertEqual(ma.summarize_consumers(FULL, vm)["visibility"], "unknown")

    def test_unreadable_or_empty_lists_are_none_not_zero(self):
        for text in (None, "", "   \n"):
            self.assertIsNone(ma.summarize_consumers(text, vm_for(30)))

    def test_unparsed_rows_are_counted_and_never_added_to_the_total(self):
        clean = ma.summarize_consumers(FULL, vm_for(30))
        s = ma.summarize_consumers(FULL + "garbage line\n12 x y z\n", vm_for(30))
        self.assertEqual((s["rows"], s["unparsed"]), (7, 2)); self.assertEqual(s["visible_rss"], clean["visible_rss"])

    def test_only_the_executable_name_is_kept_and_it_is_sanitised(self):
        text = ps(row(1, 1024, "/Users/someone/private project/bin/tool --token=abc"), row(2, 1024, "/tmp/x/we\u00efrd\x1b[31m name"))
        names = [x["name"] for x in ma.summarize_consumers(text, None)["top"]]
        for n in names:
            self.assertNotIn("/", n); self.assertTrue(all(c.isalnum() or c in " ._+-" for c in n), n); self.assertLessEqual(len(n), 40)
        self.assertEqual(ma._safe_name("/a/b/"), "unnamed")

    def test_the_ps_field_list_has_no_arguments(self):
        self.assertTrue(ma.PS_FIELDS.endswith("comm=")); self.assertNotIn("args", ma.PS_FIELDS); self.assertNotIn("command", ma.PS_FIELDS)


class Note(unittest.TestCase):
    def test_full_view_lists_candidates_and_says_they_are_not_proof(self):
        s = ma.summarize_consumers(FULL, vm_for(30)); n = ma.consumer_note(s, 50 * GIB)
        self.assertIn("reduce-load candidates by resident size (executable names only; summed process rss", n); self.assertIn("coverage estimate, not proof the list is complete", n)
        self.assertIn("Big Editor x1 20.0 GiB", n); self.assertIn("Candidates, not proof", n); self.assertIn("compressor holds 50.0 GiB", n); self.assertNotIn("LIMITED", n)

    def test_limited_view_never_reads_as_low_usage(self):
        s = ma.summarize_consumers(FULL, vm_for(100)); n = ma.consumer_note(s, 50 * GIB)
        self.assertIn("LIMITED", n); self.assertIn("lower bound", n); self.assertIn("do NOT mean memory use is low", n); self.assertIn("Missing evidence", n)
        self.assertNotIn("Candidates", n)

    def test_unknown_visibility_is_treated_as_limited(self):
        n = ma.consumer_note(ma.summarize_consumers(FULL, None), None)
        self.assertIn("LIMITED", n); self.assertIn("could not be read", n)

    def test_no_process_list_is_unknown_holders_not_zero_usage(self):
        for c in (None, {"rows": 0}):
            n = ma.consumer_note(c); self.assertIn("unavailable", n); self.assertIn("says nothing about how much memory is in use", n)


def measurement(compressor=0.39, pressure=2, consumers="unset", workloads=None):
    m = {"pressure_level": pressure, "ram": RAM, "disk_free": 200 * GIB, "heavy_procs": {}, "swap": {"total": 5 * GIB, "used": 3 * GIB, "free": 2 * GIB},
         "idle_procs": [], "heavy_workloads": workloads or [], "swap_io_mib_s": 0.0, "compressor_ratio": compressor, "load_per_core": 0.5,
         "owned": {}, "lane_cap": 1, "sched_lag_ms": None}
    if consumers != "unset":
        m["consumers"] = consumers
    return m


class Decide(unittest.TestCase):
    NOW = 1_800_000_000.0

    def run_decide(self, m, weight="heavy"):
        return ma.decide(weight, m, {"latched": True, "ok_streak": 0, "last_ok": 0.0, "levels": [2, 2]}, self.NOW)

    def test_the_hint_appears_on_a_compressor_or_pressure_refusal(self):
        v, _ = self.run_decide(measurement(consumers=ma.summarize_consumers(FULL, vm_for(30))))
        self.assertFalse(v["admit"]); self.assertTrue(any(w.startswith("reduce-load candidates") for w in v["warnings"]), v["warnings"])

    def test_limited_view_is_reported_limited_in_the_verdict(self):
        v, _ = self.run_decide(measurement(consumers=ma.summarize_consumers(FULL, vm_for(100))))
        self.assertTrue(any("process view is LIMITED" in w and "do NOT mean memory use is low" in w for w in v["warnings"]), v["warnings"])

    def test_verdict_reasons_and_state_are_identical_with_and_without_the_hint(self):
        base = measurement()
        with_hint = measurement(consumers=ma.summarize_consumers(FULL, vm_for(30)))
        v0, s0 = self.run_decide(base); v1, s1 = self.run_decide(with_hint)
        self.assertEqual((v0["admit"], v0["reasons"]), (v1["admit"], v1["reasons"])); self.assertEqual(s0, s1)
        self.assertEqual([w for w in v1["warnings"] if not w.startswith(("reduce-load", "process view"))], v0["warnings"])

    def test_no_hint_when_nothing_is_refused_for_memory_or_for_light_checks(self):
        calm = measurement(compressor=0.10, pressure=1, consumers=ma.summarize_consumers(FULL, vm_for(30)))
        v, _ = ma.decide("heavy", calm, None, self.NOW)
        self.assertTrue(v["admit"]); self.assertFalse(any("reduce-load" in w or "process view" in w for w in v["warnings"]))
        v, _ = self.run_decide(measurement(consumers=ma.summarize_consumers(FULL, vm_for(30))), weight="light")
        self.assertFalse(any("reduce-load" in w for w in v["warnings"]))

    def test_an_unreadable_list_says_holders_are_unknown_not_that_usage_is_low(self):
        v, _ = self.run_decide(measurement(consumers=None))
        self.assertTrue(any("unavailable" in w and "says nothing about how much memory is in use" in w for w in v["warnings"]), v["warnings"])

    def test_the_warning_carries_no_path_argument_or_user_text(self):
        hostile = ps(row(1, 20 * 2**20, "/Users/someone/secret dir/tool --api-key=XYZ"), row(2, 2**20, "/usr/bin/python3"))
        v, _ = self.run_decide(measurement(consumers=ma.summarize_consumers(hostile, vm_for(25))))
        text = " ".join(v["warnings"])
        for bad in ("/Users", "secret", "XYZ", "--api"):
            self.assertNotIn(bad, text)


class Sample(unittest.TestCase):
    def test_take_sample_reads_ps_once_and_derive_carries_the_summary(self):
        calls = []
        vm_text = ("Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free: 1.\nPages active: 100000.\nPages inactive: 50000.\nPages wired down: 50000.\n"
                   "Pages occupied by compressor: 3000000.\nSwapins: 0.\nSwapouts: 0.\n")

        class R:
            def __init__(self, out): self.stdout, self.returncode = out, 0

        def fake_run(cmd, **kw):
            calls.append(os.path.basename(cmd[0]))
            name = os.path.basename(cmd[0])
            if name == "ps": return R(FULL)
            if name == "vm_stat": return R(vm_text)
            if name == "sysctl": return R({"hw.memsize": str(RAM), "kern.memorystatus_vm_pressure_level": "2", "vm.swapusage": "total = 5120.00M  used = 3805.69M  free = 1314.31M  (encrypted)"}.get(cmd[-1], "0"))
            return R("")
        s = ma.take_sample(run=fake_run, load_fn=lambda: (1.0, 1.0, 1.0), cpu_fn=lambda: 16, disk_free_fn=lambda: 200 * GIB)
        self.assertEqual(calls.count("ps"), 1)                              # still one process-list read: no new access
        self.assertEqual(s["consumers"]["top"][0]["name"], "Big Editor")
        d = ma.derive(s, s); self.assertEqual(d["consumers"], s["consumers"])

    def test_the_summary_is_not_part_of_the_logged_memory_record(self):
        self.assertNotIn("consumers", ("pressure_level", "swap_io_mib_s", "compressor_ratio", "load_per_core", "disk_free"))
        src = open(ROOT + "/scripts/memory-admission.py").read()
        self.assertIn('verdict["memory"] = {k: m[k] for k in ("pressure_level", "swap_io_mib_s", "compressor_ratio", "load_per_core", "disk_free")}', src)


if __name__ == "__main__":
    unittest.main()
