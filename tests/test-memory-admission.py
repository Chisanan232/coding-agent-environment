#!/usr/bin/env python3
"""scripts/memory-admission.py with synthetic samples only (SPE-117). Never reads or changes the real machine's state."""
import importlib.util
import io
import json
import os
import subprocess
import pathlib
import stat
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from contextlib import redirect_stdout

sys.dont_write_bytecode = True
ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("ma", ROOT / "scripts/memory-admission.py")
ma = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ma)

GIB, PAGE = 1024 ** 3, 16384
RAM = 128 * GIB

# Real formats captured from macOS 26 (values synthetic).
VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                                     6406.
Pages active:                                1567550.
Pages inactive:                              1563258.
Pages wired down:                             524300.
Pages occupied by compressor:                4681379.
Decompressions:                            415856000.
Compressions:                              456704000.
Swapins:                                    17446826.
Swapouts:                                   21935261.
"""
SWAP = "total = 69632.00M  used = 69001.25M  free = 630.75M  (encrypted)"


def vm(swapins=0, swapouts=0, compressor_pages=0):
    return {"page_size": PAGE, "free": 1, "swapins": swapins, "swapouts": swapouts, "compressor": compressor_pages}


ZERO_SWAP = {"total": 0, "used": 0, "free": 0}   # a fresh post-reboot machine: no swap files yet


def sample(t, level=1, swapins=0, swapouts=0, compressor=0.0, load=2.0, cpus=16, disk=494 * GIB, swap=ZERO_SWAP, heavy=None, idle=None, cpu_by_pid=None, active_pids=None):
    return {"time": t, "mono": t, "ram": RAM, "pressure_level": level, "swap": swap, "vm": vm(swapins, swapouts, int(compressor * RAM / PAGE)),
            "load1": load, "cpus": cpus, "disk_free": disk, "heavy_procs": {} if heavy is None else heavy,
            "idle_procs": [] if idle is None else idle,
            "cpu_by_pid": {} if cpu_by_pid is None else cpu_by_pid,
            "active_pids": [] if active_pids is None else active_pids}


def metrics(**kw):
    io_mib = kw.pop("io", 0.0)
    pages = int(io_mib * 1024 ** 2 * 10 / PAGE)  # over a 10 s window
    return ma.derive(sample(0, **{k: v for k, v in kw.items() if k not in ("swapins", "swapouts")}),
                     sample(10, swapins=pages, **kw))


def ps_line(pid, ppid, state, etime, cputime, pcpu, comm, rss="1024"):
    return f"{pid:>6} {ppid:>6} {state:<2} {etime:>12} {cputime:>10} {pcpu:>5} {rss:>9} {comm}"


def ps_out(*lines):
    return "\n".join(lines) + "\n"


class Parsing(unittest.TestCase):
    def test_swapusage_and_vm_stat_parse_real_formats(self):
        s = ma.parse_swapusage(SWAP)
        self.assertEqual((s["total"], s["used"]), (69632 * 1024 ** 2, int(69001.25 * 1024 ** 2)))
        v = ma.parse_vm_stat(VM_STAT)
        self.assertEqual((v["page_size"], v["compressor"], v["swapins"], v["swapouts"]), (16384, 4681379, 17446826, 21935261))

    def test_garbage_and_missing_counters_are_none_not_zero(self):
        self.assertIsNone(ma.parse_swapusage("nonsense"))
        self.assertIsNone(ma.parse_swapusage(""))
        self.assertIsNone(ma.parse_swapusage(None))
        self.assertIsNone(ma.parse_vm_stat("Pages free: 1."))
        self.assertIsNone(ma.parse_vm_stat(VM_STAT.replace("Swapins:", "Whatever:")))

    def test_post_reboot_swap_of_zero_parses_and_is_not_an_error(self):
        self.assertEqual(ma.parse_swapusage("total = 0.00M  used = 0.00M  free = 0.00M  (encrypted)")["total"], 0)

    def test_take_sample_counts_heavy_process_names_only(self):
        def run(cmd, **kw):
            self.assertTrue(os.path.isabs(cmd[0]), cmd)   # PATH is never consulted
            out = {"ps": ps_out(ps_line(10, 500, "S", "05:00", "0:01.00", "0.0", "/usr/bin/cargo"), ps_line(11, 10, "S", "05:00", "0:01.00", "0.0", "/bin/zsh"),
                           ps_line(12, 10, "R", "05:00", "0:09.00", "90.0", "/x/y/rustc"), ps_line(13, 10, "S", "05:00", "0:01.00", "0.0", "/x/rustc"),
                           ps_line(14, 10, "S", "05:00", "0:01.00", "0.0", "claude")), "vm_stat": VM_STAT,
                   "sysctl": {"hw.memsize": str(RAM), "kern.memorystatus_vm_pressure_level": "2", "vm.swapusage": SWAP}.get(cmd[-1], "")}[os.path.basename(cmd[0])]
            return type("R", (), {"returncode": 0, "stdout": out})()
        s = ma.take_sample(run=run, now_fn=lambda: 5.0, mono_fn=lambda: 5.0, load_fn=lambda: (1.0, 1.0, 1.0), cpu_fn=lambda: 16, disk_free_fn=lambda: GIB)
        self.assertEqual(s["heavy_procs"], {"cargo": 1, "rustc": 2})
        (w,) = s["heavy_workloads"]   # zsh, both rustc and claude hang under the one cargo
        self.assertEqual((w["root_pid"], w["root_comm"], w["procs"], w["rss_bytes"], w["idle"]), (10, "cargo", 5, 5 * 1024 * 1024, False))
        self.assertEqual((s["pressure_level"], s["ram"]), (2, RAM))

    def test_take_sample_survives_failing_commands(self):
        def run(cmd, **kw):
            raise OSError("nope")
        s = ma.take_sample(run=run, now_fn=lambda: 1.0, load_fn=lambda: (_ for _ in ()).throw(OSError()), cpu_fn=lambda: None, disk_free_fn=lambda: (_ for _ in ()).throw(OSError()))
        self.assertTrue(all(s[k] is None for k in ("ram", "pressure_level", "swap", "vm", "load1", "cpus", "disk_free", "heavy_procs")))


class Derivation(unittest.TestCase):
    def test_swap_io_rate_and_compressor_ratio(self):
        m = metrics(io=20.0, compressor=0.5)
        self.assertAlmostEqual(m["swap_io_mib_s"], 20.0, delta=0.1)
        self.assertAlmostEqual(m["compressor_ratio"], 0.5, delta=0.01)

    def test_counter_going_backwards_or_zero_window_is_unknown_not_zero(self):
        a, b = sample(0, swapins=100), sample(10, swapins=50)
        self.assertIsNone(ma.derive(a, b)["swap_io_mib_s"])
        self.assertIsNone(ma.derive(sample(5), sample(5))["swap_io_mib_s"])


class CompressorSegments(unittest.TestCase):
    """The panic's exhausted resource (kernel compressor segments) is watched; an unreadable gauge is no signal."""

    def test_sample_reads_total_over_limit_and_derive_carries_it(self):
        def run(cmd, **kw):
            name = os.path.basename(cmd[0])
            out = {"sysctl": {"vm.compressor.segment.total": "1258291", "vm.compressor.segment.limit": "2516582"}.get(cmd[-1], ""), "ps": "", "vm_stat": ""}[name]
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
        s = ma.take_sample(run=run, now_fn=lambda: 1.0, load_fn=lambda: (0.0, 0.0, 0.0), cpu_fn=lambda: 4, disk_free_fn=lambda: 10 ** 12)
        self.assertAlmostEqual(s["segment_fraction"], 0.5, places=3)
        self.assertEqual(ma.derive(s, s)["segment_fraction"], s["segment_fraction"])

    def test_unreadable_or_zero_limit_is_none_not_a_refusal(self):
        for total, limit in (("", "5"), ("3", ""), ("3", "0"), ("-3", "5"), ("3", "-5")):
            def run(cmd, total=total, limit=limit, **kw):
                out = {"sysctl": {"vm.compressor.segment.total": total, "vm.compressor.segment.limit": limit}.get(cmd[-1], ""), "ps": "", "vm_stat": ""}[os.path.basename(cmd[0])]
                return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
            s = ma.take_sample(run=run, now_fn=lambda: 1.0, load_fn=lambda: (0.0, 0.0, 0.0), cpu_fn=lambda: 4, disk_free_fn=lambda: 10 ** 12)
            self.assertIsNone(s["segment_fraction"], (total, limit))

    def test_heavy_is_refused_at_half_the_limit_and_light_only_at_eighty_percent(self):
        base = metrics(level=1, io=0.0, compressor=0.10, load=1.0)
        for frac, heavy_refused, light_refused in ((0.49, False, False), (0.50, True, False), (0.79, True, False), (0.80, True, True), (1.0, True, True)):
            m = dict(base, segment_fraction=frac)
            hr = any("segments" in r for r in ma.refusal_reasons("heavy", m)[0])
            lr = any("segments" in r for r in ma.refusal_reasons("light", m)[0])
            self.assertEqual((hr, lr), (heavy_refused, light_refused), frac)

    def test_a_missing_gauge_changes_nothing(self):
        base = metrics(level=1, io=0.0, compressor=0.10, load=1.0)
        self.assertIsNone(base["segment_fraction"])
        self.assertFalse(any("segments" in r for r in ma.refusal_reasons("heavy", base)[0]))


class Decisions(unittest.TestCase):
    def heavy(self, m, state=None, now=1000.0):
        return ma.decide("heavy", m, state, now)

    def test_healthy_post_reboot_machine_admits_both_weights(self):
        m = metrics(swap={"total": 0, "used": 0, "free": 0})
        self.assertTrue(self.heavy(m)[0]["admit"])
        self.assertTrue(ma.decide("light", m, None, 1.0)[0]["admit"])

    def test_historical_swap_used_alone_is_not_exhaustion(self):
        # The pre-reboot shape: swap 99% used, but calm now. The old "swap free < 4 GiB" rule refused this; this tool must not.
        m = metrics(level=1, io=0.5, compressor=0.10, load=3.0, swap={"total": 69632 * 1024 ** 2, "used": int(69000 * 1024 ** 2), "free": 630 * 1024 ** 2})
        v, _ = self.heavy(m)
        self.assertTrue(v["admit"], v)
        self.assertTrue(any("historical" in w for w in v["warnings"]))

    def test_swap_nearly_full_and_cannot_grow_refuses_heavy_but_not_light(self):
        sw = {"total": 69632 * 1024 ** 2, "used": int(69000 * 1024 ** 2), "free": 630 * 1024 ** 2}
        m = metrics(swap=sw, disk=60 * GIB)
        v, _ = self.heavy(m)
        self.assertFalse(v["admit"])
        self.assertTrue(any("cannot grow" in r for r in v["reasons"]))
        self.assertTrue(ma.decide("light", m, None, 1.0)[0]["admit"])
        m_ok = metrics(swap=sw, disk=494 * GIB)  # same swap, plenty of disk: swap can grow
        self.assertTrue(self.heavy(m_ok)[0]["admit"])

    def test_pressure_levels(self):
        self.assertFalse(self.heavy(metrics(level=2))[0]["admit"])      # warn: heavy refused
        self.assertTrue(ma.decide("light", metrics(level=2), None, 1.0)[0]["admit"])
        self.assertTrue(any("warn level" in w for w in ma.decide("light", metrics(level=2), None, 1.0)[0]["warnings"]))
        self.assertFalse(ma.decide("light", metrics(level=4), None, 1.0)[0]["admit"])   # critical: nothing is admitted
        self.assertFalse(self.heavy(metrics(level=4))[0]["admit"])

    def test_sustained_swap_io(self):
        self.assertFalse(self.heavy(metrics(io=20.0))[0]["admit"])
        self.assertTrue(ma.decide("light", metrics(io=20.0), None, 1.0)[0]["admit"])
        self.assertFalse(ma.decide("light", metrics(io=200.0), None, 1.0)[0]["admit"])
        self.assertTrue(self.heavy(metrics(io=2.0))[0]["admit"])

    def test_compressor_share_and_load(self):
        self.assertFalse(self.heavy(metrics(compressor=0.56))[0]["admit"])     # the measured pre-reboot value
        self.assertTrue(ma.decide("light", metrics(compressor=0.40), None, 1.0)[0]["admit"])
        self.assertFalse(ma.decide("light", metrics(compressor=0.56), None, 1.0)[0]["admit"])
        self.assertFalse(self.heavy(metrics(load=129.0))[0]["admit"])          # load average 129 on 16 cores
        self.assertTrue(ma.decide("light", metrics(load=129.0), None, 1.0)[0]["admit"])

    def test_one_heavy_lane_other_build_process_blocks_heavy_only(self):
        m = metrics(heavy={"cargo": 1})
        v, _ = self.heavy(m)
        self.assertFalse(v["admit"])
        self.assertIn("cargo x1", " ".join(v["reasons"]))
        self.assertTrue(ma.decide("light", m, None, 1.0)[0]["admit"])

    def test_unknown_data_fails_closed_for_heavy_and_warns_for_light(self):
        a = sample(0)
        b = sample(10)
        b["pressure_level"] = None
        b["vm"] = None
        m = ma.derive(a, b)
        v, st = self.heavy(m)
        self.assertFalse(v["admit"])
        self.assertTrue(st["latched"])
        lv, _ = ma.decide("light", m, None, 1.0)
        self.assertTrue(lv["admit"])
        self.assertTrue(any(w.startswith("unknown") for w in lv["warnings"]))


    def test_each_unknown_input_alone_fails_closed_for_heavy(self):
        for field in ("pressure_level", "vm", "load1", "cpus"):
            b = sample(10)
            b[field] = None
            v, _ = self.heavy(ma.derive(sample(0), b))
            self.assertFalse(v["admit"], field)
            self.assertTrue(any("fails closed" in r for r in v["reasons"]), field)


class ExitBlockers(unittest.TestCase):
    """A latch that is not recovering must say which exit condition fails (SPE-175); no limit changes."""

    def test_cold_compressor_between_enter_and_exit_is_named(self):
        m = metrics(level=1, io=0.0, compressor=0.28, load=2.0)
        _, st = ma.decide("heavy", metrics(level=4), None, 0.0)
        for t in (100.0, 140.0, 180.0, 220.0):            # four spaced checks: never recovers while the reading stays there
            v, st = ma.decide("heavy", m, st, t)
        self.assertFalse(v["admit"])
        self.assertEqual(st["ok_streak"], 0)
        self.assertIn("recovering (0/3", v["reasons"][0])
        self.assertIn("compressor 28% > exit 25%", v["reasons"][0])
        self.assertTrue(st["latched"])

    def test_limits_are_unchanged(self):
        self.assertEqual((ma.EXIT["compressor_ratio"], ma.ENTER["compressor_ratio_heavy"]), (0.25, 0.35))

    def test_a_reading_inside_every_exit_limit_names_nothing_and_each_bad_one_is_named(self):
        good = metrics(level=1, io=0.0, compressor=0.05, load=2.0)
        self.assertEqual(ma.exit_blockers(good), [])
        for bad, text in ((metrics(level=2), "pressure level 2"), (metrics(level=1, io=6.0), "swap I/O"),
                          (metrics(level=1, load=40.0), "load/core")):
            self.assertTrue(any(text in x for x in ma.exit_blockers(bad)), (text, ma.exit_blockers(bad)))


class Hysteresis(unittest.TestCase):
    def good(self):
        return metrics(level=1, io=0.0, compressor=0.05, load=2.0)

    def test_recovery_needs_consecutive_spaced_good_checks(self):
        _, st = ma.decide("heavy", metrics(level=4), None, 0.0)
        self.assertTrue(st["latched"])
        v, st = ma.decide("heavy", self.good(), st, 100.0)
        self.assertFalse(v["admit"])
        self.assertIn("recovering (1/3", v["reasons"][0])
        v, st = ma.decide("heavy", self.good(), st, 105.0)       # too close: does not count
        self.assertEqual(st["ok_streak"], 1)
        v, st = ma.decide("heavy", self.good(), st, 140.0)
        v, st = ma.decide("heavy", self.good(), st, 180.0)
        self.assertTrue(v["admit"], v)
        self.assertFalse(st["latched"])

    def test_a_bad_sample_resets_the_streak(self):
        _, st = ma.decide("heavy", metrics(level=4), None, 0.0)
        _, st = ma.decide("heavy", self.good(), st, 100.0)
        _, st = ma.decide("heavy", self.good(), st, 140.0)
        self.assertEqual(st["ok_streak"], 2)
        _, st = ma.decide("heavy", metrics(level=2), st, 180.0)
        self.assertEqual(st["ok_streak"], 0)
        self.assertTrue(st["latched"])

    def test_exit_thresholds_are_stricter_than_enter(self):
        # 8 MiB/s is below the 16 MiB/s entry threshold (admitted when never latched) but above the 4 MiB/s exit threshold.
        m = metrics(io=8.0)
        self.assertTrue(ma.decide("heavy", m, None, 1.0)[0]["admit"])
        _, st = ma.decide("heavy", metrics(level=4), None, 0.0)
        v, st = ma.decide("heavy", m, st, 100.0)
        self.assertFalse(v["admit"])
        self.assertEqual(st["ok_streak"], 0)

    def test_light_work_has_no_latch(self):
        _, st = ma.decide("light", metrics(level=4), None, 0.0)
        self.assertFalse(st["latched"])
        self.assertTrue(ma.decide("light", self.good(), st, 1.0)[0]["admit"])

    def test_pressure_trend_warning(self):
        _, st = ma.decide("light", metrics(level=1), None, 0.0)
        v, _ = ma.decide("light", metrics(level=2), st, 10.0)
        self.assertTrue(any("rising" in w for w in v["warnings"]))


class LatchPolicy(unittest.TestCase):
    """SPE-177: P1 (lane reasons do not latch) and P2 (conservative release of a static-compressor latch). Thresholds are unchanged."""

    def lane_busy(self, compressor=0.26):
        m = metrics(level=1, io=0.0, compressor=compressor, load=2.0)
        m["heavy_procs"], m["heavy_workloads"] = {"cargo": 1}, None
        return m

    def calm(self, compressor=0.26):
        return metrics(level=1, io=0.0, compressor=compressor, load=2.0)

    def test_shipped_defaults_are_p2_on_and_p1_off(self):
        self.assertEqual((ma.CONSERVATIVE_RECOVERY, ma.LATCH_ONLY_ON_MEMORY_REASONS), (True, False))

    def test_by_default_a_lane_reason_still_latches_as_the_cap_one_tests_pin(self):
        _, st = ma.decide("heavy", self.lane_busy(), None, 100.0)
        self.assertTrue(st["latched"])
        v, _ = ma.decide("heavy", self.calm(), st, 160.0)
        self.assertFalse(v["admit"])      # hysteresis after a tree ends, unchanged until P1 is decided

    def test_p1_a_lane_reason_refuses_but_does_not_latch(self):
        with unittest.mock.patch.object(ma, "LATCH_ONLY_ON_MEMORY_REASONS", True):
            v, st = ma.decide("heavy", self.lane_busy(), None, 100.0)
            self.assertFalse(v["admit"])
            self.assertIn("heavy lanes full", v["reasons"][0])
            self.assertFalse(st["latched"])
            v, st = ma.decide("heavy", self.calm(), st, 160.0)    # the tree ended: lane 1 is judged by ENTER thresholds again
            self.assertTrue(v["admit"], v)

    def test_p1_a_fresh_gate_admits_what_a_lane_latched_gate_refused(self):
        self.assertTrue(ma.decide("heavy", self.calm(), None, 1.0)[0]["admit"])
        _, st = ma.decide("heavy", self.lane_busy(), None, 100.0)     # shipped default: latched by a lane reason
        self.assertFalse(ma.decide("heavy", self.calm(), st, 160.0)[0]["admit"])
        with unittest.mock.patch.object(ma, "LATCH_ONLY_ON_MEMORY_REASONS", True):
            _, st = ma.decide("heavy", self.lane_busy(), None, 100.0)
            self.assertTrue(ma.decide("heavy", self.calm(), st, 160.0)[0]["admit"])

    def test_a_memory_reason_still_latches_and_a_pressure_spike_rearms_it(self):
        v, st = ma.decide("heavy", metrics(level=2), None, 100.0)
        self.assertTrue(st["latched"])
        self.assertFalse(v["admit"])

    def test_a_latch_with_only_the_compressor_blocking_releases_after_ten_calm_spaced_checks(self):
        _, st = ma.decide("heavy", metrics(level=4), None, 0.0)
        now = 100.0
        for i in range(ma.P2_SAMPLES):
            v, st = ma.decide("heavy", self.calm(0.262), st, now)
            now += 61
            if i < ma.P2_SAMPLES - 1:
                self.assertFalse(v["admit"], i)
                self.assertIn("conservative recovery", v["reasons"][0])
        self.assertTrue(v["admit"], v)
        self.assertFalse(st["latched"])

    def test_p2_needs_the_spacing(self):
        _, st = ma.decide("heavy", metrics(level=4), None, 0.0)
        for i in range(30):
            v, st = ma.decide("heavy", self.calm(), st, 100.0 + i)     # 30 s of checks do not make ten samples
        self.assertTrue(st["latched"])

    def test_a_rising_compressor_does_not_release(self):
        _, st = ma.decide("heavy", metrics(level=4), None, 0.0)
        now = 100.0
        for i in range(ma.P2_SAMPLES + 2):
            v, st = ma.decide("heavy", self.calm(0.26 + 0.004 * i), st, now)
            now += 61
        self.assertTrue(st["latched"])

    def test_any_blocker_other_than_the_compressor_resets_p2(self):
        _, st = ma.decide("heavy", metrics(level=4), None, 0.0)
        now = 100.0
        for i in range(6):
            _, st = ma.decide("heavy", self.calm(), st, now)
            now += 61
        self.assertEqual(len(st["p2_hist"]), 6)
        _, st = ma.decide("heavy", metrics(level=1, io=2.0, compressor=0.26, load=2.0), st, now)     # swap I/O above the 1 MiB/s bound
        self.assertEqual(st["p2_hist"], [])

    def test_p2_never_releases_at_or_above_the_stock_ceiling(self):
        _, st = ma.decide("heavy", metrics(level=4), None, 0.0)
        now = 100.0
        for _ in range(ma.P2_SAMPLES + 3):
            v, st = ma.decide("heavy", self.calm(ma.STOCK_CEILING + 0.01), st, now)
            now += 61
        self.assertTrue(st["latched"])
        self.assertFalse(v["admit"])

    def release_at(self, compressor):
        """Latch on a pressure spike, then ten calm spaced checks at a flat compressor; returns (verdict, state, next time)."""
        _, st = ma.decide("heavy", metrics(level=4), None, 0.0)
        now = 100.0
        for _ in range(ma.P2_SAMPLES):
            v, st = ma.decide("heavy", self.calm(compressor), st, now)
            now += 61
        return v, st, now

    def test_p3_a_flat_compressor_between_enter_and_the_ceiling_releases_and_then_admits(self):
        v, st, now = self.release_at(0.38)
        self.assertTrue(v["admit"], v)
        self.assertFalse(st["latched"])
        v, st = ma.decide("heavy", self.calm(0.39), st, now)       # next check: still waived while every calm condition holds
        self.assertTrue(v["admit"], v)

    def test_p3_a_fresh_gate_does_not_waive_the_compressor_without_a_release(self):
        v, st = ma.decide("heavy", self.calm(0.38), None, 1.0)
        self.assertFalse(v["admit"])
        self.assertTrue(st["latched"])

    def test_p3_after_a_release_pressure_or_swap_io_or_the_ceiling_refuse_and_relatch(self):
        for bad in (metrics(level=2, io=0.0, compressor=0.38, load=2.0), metrics(level=1, io=3.0, compressor=0.38, load=2.0),
                    self.calm(ma.STOCK_CEILING + 0.02)):
            _, st, now = self.release_at(0.38)
            v, st = ma.decide("heavy", bad, st, now)
            self.assertFalse(v["admit"], bad)
            self.assertTrue(st["latched"])
            self.assertFalse(st["stock_ok"])

    def test_p3_the_release_ends_when_the_compressor_falls_under_enter(self):
        _, st, now = self.release_at(0.38)
        v, st = ma.decide("heavy", self.calm(0.30), st, now)
        self.assertTrue(v["admit"], v)
        self.assertFalse(st["stock_ok"])
        v, _ = ma.decide("heavy", self.calm(0.38), st, now + 61)    # a new rise needs a new calm run
        self.assertFalse(v["admit"])

    def test_p3_off_restores_the_enter_threshold_exactly(self):
        with unittest.mock.patch.object(ma, "STOCK_RELEASE", False):
            v, st, _ = self.release_at(0.38)
            self.assertFalse(v["admit"])
            self.assertTrue(st["latched"])

    def test_p2_does_not_run_while_a_lane_is_busy(self):
        _, st = ma.decide("heavy", metrics(level=4), None, 0.0)
        now = 100.0
        for _ in range(ma.P2_SAMPLES + 3):
            v, st = ma.decide("heavy", self.lane_busy(), st, now)
            now += 61
        self.assertTrue(st["latched"])

    def test_a_released_gate_admits_only_what_a_fresh_gate_admits(self):
        # The safety property: whatever P1/P2 release, the first check afterwards is the ordinary ENTER decision.
        for compressor in (0.26, 0.30, 0.34):
            _, st = ma.decide("heavy", metrics(level=4), None, 0.0)
            now = 100.0
            for _ in range(ma.P2_SAMPLES):
                _, st = ma.decide("heavy", self.calm(compressor), st, now)
                now += 61
            released, _ = ma.decide("heavy", self.calm(compressor), st, now)
            fresh, _ = ma.decide("heavy", self.calm(compressor), None, now)
            self.assertEqual(released["admit"], fresh["admit"], compressor)

    def test_tampered_p2_state_cannot_skip_the_run(self):
        _, st = ma.decide("heavy", metrics(level=4), None, 0.0)
        st["p2_hist"] = [0.26] * 50
        st["p2_last"] = 1e12
        v, st = ma.decide("heavy", self.calm(), st, 100.0)
        self.assertTrue(st["latched"])
        self.assertLessEqual(len(st["p2_hist"]), 1)

    def test_sparse_checks_days_apart_never_release(self):
        _, st = ma.decide("heavy", metrics(level=4), None, 0.0)
        now = 100.0
        for _ in range(ma.P2_SAMPLES + 2):
            _, st = ma.decide("heavy", self.calm(0.30), st, now)
            now += 3 * 86400
        self.assertTrue(st["latched"])

    def test_an_oscillating_compressor_never_releases(self):
        _, st = ma.decide("heavy", metrics(level=4), None, 0.0)
        now = 100.0
        for i in range(ma.P2_SAMPLES + 2):
            _, st = ma.decide("heavy", self.calm(0.26 if i % 2 == 0 else 0.34), st, now)
            now += 61
        for _ in range(2):
            _, st = ma.decide("heavy", self.calm(0.26), st, now)
            now += 61
        self.assertTrue(st["latched"])

    def test_a_second_lane_after_a_release_is_still_judged_by_the_exit_bounds(self):
        m = self.lane_busy(0.30)
        m["heavy_procs"], m["heavy_workloads"] = {"cargo": 1}, None
        reasons, _ = ma.refusal_reasons("heavy", m)
        self.assertTrue(reasons)    # lanes are full or the second lane needs a quiet host: a release never relaxes that
        self.assertFalse(ma.exit_ok(m))

    def test_both_rollback_switches_restore_the_old_behaviour(self):
        with unittest.mock.patch.object(ma, "CONSERVATIVE_RECOVERY", False):
            _, st = ma.decide("heavy", metrics(level=4), None, 0.0)
            now = 100.0
            for _ in range(ma.P2_SAMPLES + 2):
                _, st = ma.decide("heavy", self.calm(), st, now)
                now += 61
            self.assertTrue(st["latched"])

    def test_a_forged_nine_sample_run_cannot_release_in_one_check(self):
        _, st = ma.decide("heavy", metrics(level=4), None, 0.0)
        st.update(p2_hist=[0.26] * 9, p2_last=1000.0 - 60, p2_first=1000.0 - 60)     # nine samples claimed, no elapsed dwell
        v, st = ma.decide("heavy", self.calm(), st, 1000.0)
        self.assertTrue(st["latched"])
        st.update(p2_hist=[0.26] * 9, p2_last=1000.0 - 60, p2_first=2000.0)          # a start after the last sample is not believable
        _, st = ma.decide("heavy", self.calm(), st, 1000.0)
        self.assertTrue(st["latched"])

    def test_absurd_or_negative_p2_times_are_cleared_without_raising(self):
        for bad in (10 ** 400, -1e9, float("nan"), float("inf"), True, "x", None, [1]):
            for key in ("p2_first", "p2_last"):
                _, st = ma.decide("heavy", metrics(level=4), None, 0.0)
                st.update(p2_hist=[0.26] * 10, p2_last=500.0, p2_first=0.0)
                st[key] = bad
                v, st = ma.decide("heavy", self.calm(), st, 1000.0)
                self.assertTrue(st["latched"], (key, bad))
                self.assertLessEqual(len(st["p2_hist"]), 1)

    def test_release_needs_the_recorded_dwell_not_just_ten_samples(self):
        _, st = ma.decide("heavy", metrics(level=4), None, 0.0)
        now = 100.0
        for i in range(ma.P2_SAMPLES):
            v, st = ma.decide("heavy", self.calm(), st, now)
            now += 60
        self.assertTrue(v["admit"])               # 9 spacings of 60 s elapsed between first and last
        _, st = ma.decide("heavy", metrics(level=4), None, 0.0)
        st.update(p2_hist=[0.26] * 9, p2_last=100.0, p2_first=100.0)
        v, st = ma.decide("heavy", self.calm(), st, 160.0)    # tenth sample but only 60 s since the claimed first
        self.assertTrue(st["latched"])

    def test_state_file_round_trips_the_p2_fields_and_old_files_still_load(self):
        with tempfile.TemporaryDirectory() as root:
            path = pathlib.Path(root) / "state.json"
            _, st = ma.decide("heavy", metrics(level=4), None, 0.0)
            _, st = ma.decide("heavy", self.calm(), st, 100.0)
            ma.save_state(path, st)
            loaded, problem = ma.load_state(path)
            self.assertIsNone(problem)
            self.assertEqual(loaded["p2_hist"], st["p2_hist"])
            path.write_text(json.dumps({"latched": True, "ok_streak": 0, "last_ok": 0.0, "levels": [1]}))
            self.assertIsNone(ma.load_state(path)[1])


class ConcurrentPolling(unittest.TestCase):
    """The recovery streak and the P2 run advance by wall-clock spacing under the state lock, so many callers cannot speed them up."""

    def setUp(self):
        self.d = pathlib.Path(tempfile.mkdtemp(prefix="ma-conc-"))
        self.addCleanup(__import__("shutil").rmtree, self.d, True)
        self.state = str(self.d / "state.json")
        self.clock = [100.0]

    def one_check(self, compressor=0.05, level=1):
        calls = iter([sample(0.0, level=level, compressor=compressor), sample(10.0, level=level, compressor=compressor)])
        deps = {"sample": lambda: next(calls), "sleep": lambda s: None, "now": lambda: self.clock[0], "disk": lambda w: (True, "ok"),
                "lock": ma.state_lock, "owned": lambda p: None, "lane_cap": lambda: 2}
        ma.assess("heavy", 10.0, self.state, True, deps)

    def burst(self, n=8, **kw):
        threads = [threading.Thread(target=self.one_check, kwargs=kw) for _ in range(n)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

    def current(self):
        state, problem = ma.load_state(self.state)
        self.assertIsNone(problem)       # concurrent writers never leave a torn or partial file
        return state

    def latch(self):
        self.one_check(level=4)
        self.assertTrue(self.current()["latched"])

    def test_eight_callers_at_the_same_instant_count_as_one_good_check(self):
        self.latch()
        self.clock[0] = 200.0
        self.burst()
        self.assertEqual(self.current()["ok_streak"], 1)

    def test_callers_inside_the_spacing_do_not_advance_the_streak(self):
        self.latch()
        for now, expected in ((200.0, 1), (210.0, 1), (229.0, 1), (240.0, 2)):
            self.clock[0] = now
            self.burst(4)
            self.assertEqual(self.current()["ok_streak"], expected, now)

    def test_critical_sections_never_overlap_under_a_burst(self):
        self.latch()
        holders, peak, guard = [0], [0], threading.Lock()
        real_lock = ma.state_lock

        @__import__("contextlib").contextmanager
        def watched(path, *a, **k):
            with real_lock(path, *a, **k):
                with guard:
                    holders[0] += 1
                    peak[0] = max(peak[0], holders[0])
                time.sleep(0.02)
                with guard:
                    holders[0] -= 1
                yield

        def check():
            calls = iter([sample(0.0), sample(10.0)])
            deps = {"sample": lambda: next(calls), "sleep": lambda s: None, "now": lambda: time.time(), "disk": lambda w: (True, "ok"),
                    "lock": watched, "owned": lambda p: None, "lane_cap": lambda: 2}
            ma.assess("heavy", 10.0, self.state, True, deps)
        threads = [threading.Thread(target=check) for _ in range(8)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        self.assertEqual(peak[0], 1)
        self.assertIsNone(ma.load_state(self.state)[1])

    def test_a_burst_never_releases_a_latch_on_one_instant(self):
        self.latch()
        self.clock[0] = 200.0
        self.burst(20)
        self.assertTrue(self.current()["latched"])

    def test_the_p2_run_grows_one_sample_per_spacing_not_per_caller(self):
        self.latch()
        for i in range(4):
            self.clock[0] = 200.0 + 61 * i
            self.burst(6, compressor=0.262)
            self.assertEqual(len(self.current()["p2_hist"]), i + 1)

    def test_worsening_pressure_in_a_burst_relatches_and_clears_the_run(self):
        self.latch()
        for i in range(3):
            self.clock[0] = 200.0 + 61 * i
            self.burst(4, compressor=0.262)
        self.clock[0] = 500.0
        self.burst(3, level=2)
        state = self.current()
        self.assertTrue(state["latched"])
        self.assertEqual((state["ok_streak"], state["p2_hist"]), (0, []))


class P2Sidecar(unittest.TestCase):
    """The P2 run lives in a sidecar so a checkout without P2 (which rewrites the latch file with four keys) cannot erase it."""

    def setUp(self):
        self.d = pathlib.Path(tempfile.mkdtemp(prefix="ma-side-"))
        self.addCleanup(__import__("shutil").rmtree, self.d, True)
        self.state = str(self.d / "state.json")

    def calm(self, c=0.26):
        return metrics(level=1, io=0.0, compressor=c, load=2.0)

    def step(self, st, now):
        v, st = ma.decide("heavy", self.calm(), st, now)
        ma.save_state(self.state, st)
        loaded, problem = ma.load_state(self.state)
        self.assertIsNone(problem)
        return v, loaded

    def old_writer(self):
        """What a checkout without P2 does on every check: rewrite the latch file with exactly its four keys."""
        cur, _ = ma.load_state(self.state)
        pathlib.Path(self.state).write_text(json.dumps({k: cur[k] for k in ("latched", "ok_streak", "last_ok", "levels")}))

    def test_the_latch_file_keeps_its_four_keys_and_the_run_goes_to_the_sidecar(self):
        _, st = ma.decide("heavy", metrics(level=4), None, 0.0)
        _, st = self.step(st, 100.0)
        self.assertEqual(sorted(json.loads(pathlib.Path(self.state).read_text())), ["last_ok", "latched", "levels", "ok_streak"])
        self.assertEqual(sorted(json.loads(ma.p2_path(self.state).read_text())), ["p2_first", "p2_hist", "p2_last", "stock_ok"])

    def test_an_old_checkout_rewriting_the_latch_file_does_not_erase_the_run(self):
        _, st = ma.decide("heavy", metrics(level=4), None, 0.0)
        now = 100.0
        for i in range(ma.P2_SAMPLES):
            if i % 2:
                self.old_writer()                  # an outdated caller checks in between every new-code check
            v, st = self.step(st, now)
            now += 60
        self.assertTrue(v["admit"], v)
        self.assertFalse(st["latched"])

    def test_without_the_sidecar_nothing_can_release(self):
        _, st = ma.decide("heavy", metrics(level=4), None, 0.0)
        ma.save_state(self.state, st)
        now = 100.0
        for _ in range(ma.P2_SAMPLES + 2):
            ma.p2_path(self.state).unlink(missing_ok=True)     # the run is lost every time: P2 only ever sees one sample
            v, st = self.step(ma.load_state(self.state)[0], now)
            now += 60
        self.assertTrue(st["latched"])

    def test_a_corrupt_oversized_or_symlinked_sidecar_is_ignored_and_never_releases(self):
        _, st = ma.decide("heavy", metrics(level=4), None, 0.0)
        ma.save_state(self.state, st)
        for payload in ("{broken", "x" * 5000, json.dumps({"p2_hist": [0.26] * 10, "p2_last": 1e400 if False else 10 ** 400, "p2_first": 0})):
            ma.p2_path(self.state).write_text(payload)
            loaded, problem = ma.load_state(self.state)
            self.assertIsNone(problem)
            v, loaded = ma.decide("heavy", self.calm(), loaded, 1000.0)
            self.assertTrue(loaded["latched"])
        ma.p2_path(self.state).unlink()
        target = self.d / "target.json"
        target.write_text(json.dumps({"p2_hist": [0.26] * 10, "p2_last": 940.0, "p2_first": 400.0}))
        ma.p2_path(self.state).symlink_to(target)
        loaded, problem = ma.load_state(self.state)
        self.assertNotIn("p2_hist", loaded)         # O_NOFOLLOW: a symlinked sidecar is not read

    def test_a_file_written_by_the_previous_layout_still_loads_and_migrates(self):
        pathlib.Path(self.state).write_text(json.dumps({"latched": True, "ok_streak": 0, "last_ok": 0.0, "levels": [1],
                                                        "p2_hist": [0.26], "p2_last": 100.0, "p2_first": 100.0}))
        loaded, problem = ma.load_state(self.state)
        self.assertIsNone(problem)
        self.assertEqual(loaded["p2_hist"], [0.26])
        ma.save_state(self.state, loaded)
        self.assertNotIn("p2_hist", json.loads(pathlib.Path(self.state).read_text()))


class StateFile(unittest.TestCase):
    def setUp(self):
        self.d = pathlib.Path(tempfile.mkdtemp(prefix="ma-test-"))
        self.addCleanup(__import__("shutil").rmtree, self.d, True)
        self.path = self.d / "sub" / "state.json"

    def test_round_trip_is_atomic_and_private(self):
        ma.save_state(self.path, {"latched": True, "ok_streak": 2, "last_ok": 5.0, "levels": [1, 2]})
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.path.parent).st_mode), 0o700)
        st, problem = ma.load_state(self.path)
        self.assertEqual((st["latched"], st["ok_streak"], problem), (True, 2, None))
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["state.json"])

    def test_missing_state_is_a_clean_start(self):
        self.assertEqual(ma.load_state(self.path), ({}, None))

    def test_corrupt_state_latches_heavy_with_a_reason(self):
        self.path.parent.mkdir()
        for bad in ("not json", "[]", json.dumps({"latched": "yes", "ok_streak": 1, "last_ok": 0}), json.dumps({"latched": False, "ok_streak": 99999, "last_ok": 0})):
            self.path.write_text(bad)
            st, problem = ma.load_state(self.path)
            self.assertTrue(st["latched"], bad)
            self.assertIn("corrupt", problem)


    def test_huge_integers_in_any_numeric_field_latch_without_raising(self):
        self.path.parent.mkdir()
        big = "9" * 400
        for body in ('{"latched":false,"ok_streak":0,"last_ok":%s,"levels":[1]}' % big,
                     '{"latched":false,"ok_streak":%s,"last_ok":1.0,"levels":[1]}' % big,
                     '{"latched":false,"ok_streak":0,"last_ok":1.0,"levels":[%s]}' % big,
                     '{"latched":false,"ok_streak":0,"last_ok":-%s,"levels":[1]}' % big):
            self.path.write_text(body)
            st, problem = ma.load_state(self.path)
            self.assertTrue(st["latched"], body)
            self.assertIn("corrupt", problem)

    def test_decide_resets_a_huge_last_ok_instead_of_raising(self):
        _, st = ma.decide("heavy", metrics(level=4), None, 0.0)
        st["last_ok"] = 10 ** 400
        v, st = ma.decide("heavy", metrics(level=1), st, 1000.0)
        self.assertTrue(st["latched"])          # a tampered clock restarts hysteresis: one good check never releases
        self.assertEqual(st["ok_streak"], 1)
        self.assertLess(st["last_ok"], 1e12)


class Cli(unittest.TestCase):
    def setUp(self):
        self.d = pathlib.Path(tempfile.mkdtemp(prefix="ma-cli-"))
        self.addCleanup(__import__("shutil").rmtree, self.d, True)
        self.state = str(self.d / "state.json")

    def run_cli(self, argv, level=1, mibs=0.0, disk=(True, "heavy admitted in tier wide")):
        calls = iter([sample(0.0, level=level), sample(10.0, level=level, swapins=int(mibs * 1024 ** 2 * 10 / PAGE))])
        deps = {"sample": lambda: next(calls), "sleep": lambda s: None, "now": lambda: 1000.0, "disk": lambda w: disk}
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = ma.main(argv, deps)
        return rc, buf.getvalue()

    def test_admit_and_refuse_exit_codes(self):
        rc, out = self.run_cli(["check", "--weight", "heavy", "--state", self.state, "--json"])
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(out)["admit"])
        rc, out = self.run_cli(["check", "--weight", "heavy", "--state", self.state, "--json"], level=4)
        self.assertEqual(rc, 77)
        self.assertFalse(json.loads(out)["admit"])

    def test_check_with_huge_state_integers_refuses_and_does_not_raise(self):
        pathlib.Path(self.state).write_text('{"latched":false,"ok_streak":0,"last_ok":%s,"levels":[1]}' % ("9" * 400))
        rc, out = self.run_cli(["check", "--weight", "heavy", "--state", self.state, "--json"])
        self.assertEqual(rc, 77)
        self.assertFalse(json.loads(out)["admit"])

    def test_disk_gate_refusal_wins_even_when_memory_is_healthy(self):
        rc, out = self.run_cli(["check", "--weight", "heavy", "--state", self.state, "--json"], disk=(False, "heavy refused in tier low"))
        d = json.loads(out)
        self.assertEqual(rc, 77)
        self.assertTrue(any(r.startswith("disk gate") for r in d["reasons"]))

    def test_memory_refusal_wins_even_when_disk_is_healthy(self):
        rc, out = self.run_cli(["check", "--weight", "heavy", "--state", self.state, "--json"], level=2)
        self.assertEqual(rc, 77)
        self.assertTrue(json.loads(out)["disk_gate"]["admit"])

    def test_corrupt_state_file_refuses_heavy_through_the_cli(self):
        pathlib.Path(self.state).write_text("garbage")
        rc, out = self.run_cli(["check", "--weight", "heavy", "--state", self.state, "--json"])
        self.assertEqual(rc, 77)
        self.assertTrue(any("corrupt" in r for r in json.loads(out)["reasons"]))

    def test_status_never_refuses_writes_no_state_and_skips_the_disk_gate(self):
        rc, out = self.run_cli(["status", "--state", self.state, "--json"], level=4, disk=(False, "must not be asked"))
        d = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertNotIn("disk_gate", d)
        self.assertFalse(pathlib.Path(self.state).exists())

    def test_light_check_does_not_touch_the_heavy_state(self):
        rc, _ = self.run_cli(["check", "--weight", "light", "--state", self.state, "--json"])
        self.assertEqual(rc, 0)
        self.assertFalse(pathlib.Path(self.state).exists())

    def test_disk_gate_helper_fails_closed(self):
        ok, msg = ma.disk_gate("heavy", run=lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
        self.assertFalse(ok)
        self.assertIn("unavailable", msg)
        ok, _ = ma.disk_gate("heavy", run=lambda *a, **k: type("R", (), {"returncode": 77, "stdout": "heavy refused", "stderr": ""})())
        self.assertFalse(ok)

    def test_window_is_clamped(self):
        seen = []
        calls = iter([sample(0.0), sample(10.0)])
        with redirect_stdout(io.StringIO()):
            ma.main(["status", "--window", "100000", "--json"], {"sample": lambda: next(calls), "sleep": seen.append, "now": lambda: 1.0, "disk": lambda w: (True, "")})
        self.assertEqual(seen, [120.0])


class ReviewHardening(unittest.TestCase):
    """Each case is a concrete failure from the independent review of PR #99."""

    def heavy(self, m, state=None, now=1000.0):
        return ma.decide("heavy", m, state, now)

    def setUp(self):
        self.d = pathlib.Path(tempfile.mkdtemp(prefix="ma-hard-"))
        self.addCleanup(__import__("shutil").rmtree, self.d, True)

    def test_unreadable_process_list_is_unknown_not_no_heavy_process(self):
        def run(cmd, **kw):
            if os.path.basename(cmd[0]) == "ps":
                raise __import__("subprocess").TimeoutExpired(cmd, 20)
            return type("R", (), {"returncode": 0, "stdout": VM_STAT if "vm_stat" in cmd[0] else "1\n"})()
        s = ma.take_sample(run=run, now_fn=lambda: 1.0, mono_fn=lambda: 1.0, load_fn=lambda: (1.0, 1.0, 1.0), cpu_fn=lambda: 16, disk_free_fn=lambda: 494 * GIB)
        self.assertIsNone(s["heavy_procs"])
        m = ma.derive(sample(0), dict(sample(10), heavy_procs=None))
        v, st = self.heavy(m)
        self.assertFalse(v["admit"])
        self.assertTrue(any("process list unreadable" in r for r in v["reasons"]))
        self.assertTrue(ma.decide("light", m, None, 1.0)[0]["admit"])

    def test_empty_ps_output_is_unknown_not_nothing_running(self):
        def run(cmd, **kw):
            out = {"ps": "", "vm_stat": VM_STAT}.get(os.path.basename(cmd[0]), "1\n")
            return type("R", (), {"returncode": 0, "stdout": out})()
        s = ma.take_sample(run=run, now_fn=lambda: 1.0, mono_fn=lambda: 1.0, load_fn=lambda: (1.0, 1.0, 1.0), cpu_fn=lambda: 16, disk_free_fn=lambda: GIB)
        self.assertIsNone(s["heavy_procs"])

    def test_an_out_of_range_pressure_level_is_never_saved_into_state(self):
        _, st = ma.decide("heavy", metrics(level=0), None, 0.0)
        self.assertEqual(st["levels"], [])
        self.assertTrue(st["latched"])

    def test_each_remaining_unknown_input_alone_fails_closed_for_heavy(self):
        for field in ("swap", "disk_free"):
            b = sample(10)
            b[field] = None
            v, _ = self.heavy(ma.derive(sample(0), b))
            self.assertFalse(v["admit"], field)
            self.assertTrue(any("fails closed" in r for r in v["reasons"]), field)

    def test_pressure_level_outside_what_the_kernel_reports_is_unknown(self):
        for bad in (0, -1, 3, 5, 99):
            v, _ = self.heavy(metrics(level=bad))
            self.assertFalse(v["admit"], bad)
        v, _ = ma.decide("light", metrics(level=0), None, 1.0)
        self.assertTrue(v["admit"])
        self.assertTrue(any(w.startswith("unknown") for w in v["warnings"]))

    def test_tampered_streak_cannot_skip_hysteresis(self):
        v, st = self.heavy(metrics(level=1), {"latched": True, "ok_streak": 100, "last_ok": 0.0, "levels": []}, now=1000.0)
        self.assertFalse(v["admit"])
        self.assertTrue(st["latched"])

    def test_future_or_nonfinite_last_ok_restarts_the_count_and_still_recovers(self):
        for bad in (1e18, float("nan"), float("inf"), True, "later"):
            _, st = ma.decide("heavy", metrics(level=4), None, 0.0)
            st.update(ok_streak=2, last_ok=bad)
            v, st = self.heavy(metrics(level=1), st, now=1000.0)
            self.assertFalse(v["admit"], bad)
            self.assertIn("recovering (1/3", v["reasons"][0], bad)
            v, st = self.heavy(metrics(level=1), st, now=1040.0)
            v, st = self.heavy(metrics(level=1), st, now=1080.0)
            self.assertTrue(v["admit"], bad)

    def test_garbage_levels_cannot_crash_decide(self):
        v, st = self.heavy(metrics(level=1), {"latched": False, "ok_streak": 0, "last_ok": 0.0, "levels": [{}, [], "x", 7, True]})
        self.assertTrue(v["admit"])
        self.assertEqual(st["levels"], [1])

    def test_swap_io_rate_uses_the_monotonic_clock_not_the_wall_clock(self):
        pages = int(10 * 1024 ** 3 / PAGE)          # a 10 GiB swap burst
        a = sample(0, swapins=0)
        b = sample(10, swapins=pages)
        b["time"] = 1010.0                          # wall clock stepped forward 1000 s during the window
        rate = ma.derive(a, b)["swap_io_mib_s"]
        self.assertGreater(rate, 900)               # 10240 MiB / 10 s, not diluted to ~10 MiB/s
        self.assertFalse(self.heavy(ma.derive(a, b))[0]["admit"])

    def test_load_state_rejects_every_malformed_shape(self):
        path = self.d / "state.json"
        good = {"latched": False, "ok_streak": 0, "last_ok": 0.0, "levels": [1]}
        bad_variants = [dict(good, levels=[{}, []]), dict(good, levels=[1] * 50), dict(good, levels=[3]), dict(good, ok_streak=100),
                        dict(good, ok_streak=-1), dict(good, ok_streak=True), dict(good, last_ok="x")]
        for v in bad_variants:
            path.write_text(json.dumps(v))
            st, problem = ma.load_state(path)
            self.assertTrue(st["latched"], v)
            self.assertIn("corrupt", problem)
        path.write_text('{"latched": false, "ok_streak": 0, "last_ok": NaN, "levels": []}')
        self.assertTrue(ma.load_state(path)[0]["latched"])
        path.write_text(json.dumps(good))
        self.assertEqual(ma.load_state(path), (good, None))
        path.write_text("x" * (ma.MAX_STATE_BYTES + 5))
        self.assertIn("too large", ma.load_state(path)[1])

    def test_fifo_and_symlink_state_paths_are_refused_without_hanging(self):
        fifo = self.d / "fifo.json"
        os.mkfifo(fifo)
        st, problem = ma.load_state(fifo)
        self.assertTrue(st["latched"])
        self.assertIn("not a regular file", problem)
        target = self.d / "real.json"
        target.write_text(json.dumps({"latched": False, "ok_streak": 0, "last_ok": 0.0, "levels": []}))
        link = self.d / "link.json"
        os.symlink(target, link)
        st, problem = ma.load_state(link)
        self.assertTrue(st["latched"])
        self.assertIn("unreadable", problem)

    def test_a_held_lock_refuses_heavy_instead_of_racing(self):
        path = self.d / "s" / "state.json"
        with ma.state_lock(path):
            with self.assertRaises(OSError) as cm:
                with ma.state_lock(path, wait=0.3, sleep=lambda s: None):
                    pass
            self.assertIn("busy", str(cm.exception))
        calls = iter([sample(0.0), sample(10.0)])
        def busy(p):
            raise OSError("state busy: another check holds the lock")
        deps = {"sample": lambda: next(calls), "sleep": lambda s: None, "now": lambda: 1000.0, "disk": lambda w: (True, "ok"), "lock": busy}
        v = ma.assess("heavy", 1.0, str(path), False, deps)
        self.assertFalse(v["admit"])
        self.assertTrue(any("busy" in r for r in v["reasons"]))

    def test_unwritable_state_refuses_heavy_instead_of_forgetting_the_latch(self):
        from unittest import mock
        calls = iter([sample(0.0), sample(10.0)])
        deps = {"sample": lambda: next(calls), "sleep": lambda s: None, "now": lambda: 1000.0, "disk": lambda w: (True, "ok"), "lock": ma.state_lock}
        with mock.patch.object(ma, "save_state", side_effect=OSError(30, "Read-only file system")):
            v = ma.assess("heavy", 1.0, str(self.d / "state.json"), False, deps)
        self.assertFalse(v["admit"])
        self.assertTrue(any("state unwritable" in r for r in v["reasons"]))

    def test_malformed_numbers_and_nan_window_do_not_crash(self):
        self.assertIsNone(ma.parse_swapusage("total = 1.2.3M  used = 1M  free = 1M"))
        seen = []
        calls = iter([sample(0.0), sample(10.0)])
        with redirect_stdout(io.StringIO()):
            ma.main(["status", "--window", "nan", "--json"], {"sample": lambda: next(calls), "sleep": seen.append, "now": lambda: 1.0, "disk": lambda w: (True, "")})
        self.assertEqual(seen, [10.0])


class IdleOrphan(unittest.TestCase):
    """SPE-134: a heavy lane is live work, not a process name. Idle orphans are reported, never counted."""

    ORPHAN = ps_line(25830, 1, "S", "3-22:10:05", "0:10.00", "0.0", "/Users/x/.rustup/bin/rustc")

    def take(self, ps, lsof="p25830\nn/work/tree\n", calls=None):
        def run(cmd, **kw):
            if calls is not None:
                calls.append(list(cmd))
            name = os.path.basename(cmd[0])
            if name == "lsof" and lsof is None:
                raise OSError("no lsof")
            out = {"ps": ps, "lsof": lsof, "vm_stat": VM_STAT,
                   "sysctl": {"hw.memsize": str(RAM), "kern.memorystatus_vm_pressure_level": "1", "vm.swapusage": SWAP}.get(cmd[-1], "")}[name]
            return type("R", (), {"returncode": 0, "stdout": out})()
        return ma.take_sample(run=run, now_fn=lambda: 5.0, mono_fn=lambda: 5.0, load_fn=lambda: (1.0, 1.0, 1.0), cpu_fn=lambda: 16, disk_free_fn=lambda: GIB)

    def test_idle_orphan_is_reported_with_pid_age_and_cwd_and_not_counted(self):
        s = self.take(ps_out(self.ORPHAN, ps_line(1, 0, "Ss", "9-00:00:00", "1:00.00", "0.0", "/sbin/launchd")))
        self.assertEqual(s["heavy_procs"], {})
        (o,) = s["idle_procs"]
        self.assertEqual((o["pid"], o["comm"], o["ppid"]), (25830, "rustc", 1))
        self.assertEqual(o["age_s"], 3 * 86400 + 22 * 3600 + 10 * 60 + 5)
        self.assertEqual(o["cwd"], "/work/tree")

    def test_a_process_with_a_live_parent_counts_even_when_quiet(self):
        s = self.take(ps_out(ps_line(40, 39, "S", "02:00:00", "0:01.00", "0.0", "/x/rustc")))
        self.assertEqual((s["heavy_procs"], s["idle_procs"]), ({"rustc": 1}, []))

    def test_orphan_that_is_running_busy_young_or_uninterruptible_still_counts(self):
        for line in (ps_line(41, 1, "R", "3-00:00:00", "0:10.00", "0.0", "/x/rustc"),
                     ps_line(42, 1, "S", "3-00:00:00", "0:10.00", "40.0", "/x/rustc"),
                     ps_line(43, 1, "S", "00:30", "0:00.10", "0.0", "/x/rustc"),
                     ps_line(44, 1, "U", "3-00:00:00", "0:10.00", "0.0", "/x/rustc")):
            s = self.take(ps_out(line))
            self.assertEqual(s["heavy_procs"], {"rustc": 1}, line)
            self.assertEqual(s["idle_procs"], [], line)

    def test_unparseable_heavy_line_fails_closed_as_active(self):
        s = self.take(ps_out("garbage that still ends in /x/y/rustc", ps_line(45, 1, "S", "bad", "0:10.00", "0.0", "/x/rustc")))
        self.assertEqual(s["heavy_procs"], {"rustc": 2})

    def test_unreadable_process_list_stays_unknown(self):
        self.assertIsNone(self.take("")["heavy_procs"])

    def test_no_command_line_is_ever_requested(self):
        calls = []
        self.take(ps_out(self.ORPHAN), calls=calls)
        for cmd in calls:
            joined = " ".join(cmd)
            for forbidden in ("args", "command", "-ww", "ucomm", "-Eo"):
                self.assertNotIn(forbidden, joined.replace("comm=", ""), joined)

    def test_cwd_lookup_failure_only_drops_the_cwd(self):
        (o,) = self.take(ps_out(self.ORPHAN), lsof=None)["idle_procs"]
        self.assertEqual((o["pid"], o["cwd"]), (25830, None))

    def test_idle_orphan_alone_does_not_refuse_but_is_reported_with_its_owner_hint(self):
        idle = [{"pid": 25830, "comm": "rustc", "ppid": 1, "age_s": 340000, "cpu_s": 10.0, "cwd": "/work/tree"}]
        m = ma.derive(sample(0, idle=idle), sample(10, idle=idle))
        verdict, _ = ma.decide("heavy", m, None, 1000.0)
        self.assertTrue(verdict["admit"], verdict)
        note = " ".join(verdict["warnings"])
        self.assertIn("25830", note)
        self.assertIn("/work/tree", note)
        self.assertIn("3d", note)

    def test_active_lane_and_real_load_still_refuse_next_to_an_idle_orphan(self):
        idle = [{"pid": 25830, "comm": "rustc", "ppid": 1, "age_s": 340000, "cpu_s": 10.0, "cwd": None}]
        m = ma.derive(sample(0, idle=idle, heavy={"cargo": 1}), sample(10, idle=idle, heavy={"cargo": 1}))
        verdict, _ = ma.decide("heavy", m, None, 1000.0)
        self.assertFalse(verdict["admit"])
        self.assertIn("heavy lanes full (unattributed; cap 1)", " ".join(verdict["reasons"]))
        loaded = ma.derive(sample(0, idle=idle, load=100.0), sample(10, idle=idle, load=100.0))
        self.assertFalse(ma.decide("heavy", loaded, None, 1000.0)[0]["admit"])

    def test_an_orphan_that_used_cpu_during_the_window_is_reclassified_active(self):
        first = [{"pid": 25830, "comm": "rustc", "ppid": 1, "age_s": 340000, "cpu_s": 10.0, "cwd": None}]
        second = [dict(first[0], cpu_s=12.5)]
        m = ma.derive(sample(0, idle=first), sample(10, idle=second))
        self.assertEqual(m["heavy_procs"], {"rustc": 1})
        self.assertEqual(m["idle_procs"], [])

    def test_unreadable_idle_data_does_not_hide_an_unknown_process_list(self):
        m = ma.derive(sample(0), dict(sample(10), heavy_procs=None))
        self.assertFalse(ma.decide("heavy", m, None, 1000.0)[0]["admit"])

    def test_any_cpu_spent_in_the_window_makes_an_orphan_active(self):
        first = [{"pid": 25830, "comm": "rustc", "ppid": 1, "age_s": 3600, "cpu_s": 10.0, "cwd": None}]
        m = ma.derive(sample(0, idle=first), sample(10, idle=[dict(first[0], cpu_s=10.01)]))
        self.assertEqual((m["heavy_procs"], m["idle_procs"]), ({"rustc": 1}, []))

    def test_cpu_seen_only_in_the_first_sample_still_counts(self):
        rec = {"pid": 25830, "comm": "rustc", "ppid": 1, "age_s": 3600, "cpu_s": 12.5, "cwd": None}
        busy_first = sample(0, heavy={"rustc": 1}, cpu_by_pid={25830: 10.0})   # active then (pcpu 2.0), quiet now
        m = ma.derive(busy_first, sample(10, idle=[rec], cpu_by_pid={25830: 12.5}))
        self.assertEqual((m["heavy_procs"], m["idle_procs"]), ({"rustc": 1}, []))
        verdict, _ = ma.decide("heavy", m, None, 1000.0)
        self.assertFalse(verdict["admit"])

    def test_an_orphan_missing_from_the_first_sample_cannot_be_proven_idle(self):
        rec = {"pid": 25830, "comm": "rustc", "ppid": 1, "age_s": 3600, "cpu_s": 10.0, "cwd": None}
        m = ma.derive(sample(0), sample(10, idle=[rec], cpu_by_pid={25830: 10.0}))
        self.assertEqual(m["heavy_procs"], {"rustc": 1})

    def test_unchanged_cpu_in_both_samples_stays_idle(self):
        rec = {"pid": 25830, "comm": "rustc", "ppid": 1, "age_s": 3600, "cpu_s": 10.0, "cwd": None}
        m = ma.derive(sample(0, idle=[rec], cpu_by_pid={25830: 10.0}), sample(10, idle=[rec], cpu_by_pid={25830: 10.0}))
        self.assertEqual((m["heavy_procs"], len(m["idle_procs"])), ({}, 1))

    def test_busy_in_the_first_sample_and_quiet_in_the_second_with_the_same_cpu_stays_active(self):
        rec = {"pid": 25830, "comm": "rustc", "ppid": 1, "age_s": 3600, "cpu_s": 10.0, "cwd": None}
        first = sample(0, heavy={"rustc": 1}, cpu_by_pid={25830: 10.0}, active_pids=[25830])   # %cpu 2.0 then
        m = ma.derive(first, sample(10, idle=[rec], cpu_by_pid={25830: 10.0}))                  # %cpu 0.0 and unchanged CPU time now
        self.assertEqual((m["heavy_procs"], m["idle_procs"]), ({"rustc": 1}, []))

    def test_take_sample_records_which_pids_it_counted_as_active(self):
        s = self.take(ps_out(ps_line(41, 1, "R", "3-00:00:00", "0:10.00", "0.0", "/x/rustc"), self.ORPHAN))
        self.assertEqual(s["active_pids"], [41])

    def test_an_unreadable_first_process_list_is_not_forgotten_by_a_readable_second(self):
        first = dict(sample(0), heavy_procs=None, idle_procs=[], cpu_by_pid={})
        m = ma.derive(first, sample(10))
        self.assertIsNone(m["heavy_procs"])
        verdict, _ = ma.decide("heavy", m, None, 1000.0)
        self.assertFalse(verdict["admit"])
        self.assertIn("process list unreadable", " ".join(verdict["reasons"]))

    def test_a_truncated_or_malformed_process_row_fails_closed(self):
        for bad in ("25830 1 S", "  7    "):
            s = self.take(ps_out(ps_line(10, 500, "S", "05:00", "0:01.00", "0.0", "/bin/zsh"), bad))
            self.assertIsNone(s["heavy_procs"], bad)                  # cannot tell what it was: the list is unknown
        s = self.take(ps_out("abc 1 S 05:00 0:01.00 0.0 /x/rustc"))   # unreadable pid but a heavy name: counted as a lane
        self.assertEqual(s["heavy_procs"], {"rustc": 1})
        ok = self.take(ps_out(ps_line(10, 500, "S", "05:00", "0:01.00", "0.0", "/bin/zsh")))
        self.assertEqual(ok["heavy_procs"], {})                      # positive control: well-formed rows stay readable

    def test_a_row_with_unreadable_fields_is_unknown_even_when_its_name_is_not_heavy(self):
        good = ps_line(10, 500, "S", "05:00", "0:01.00", "0.0", "/bin/zsh")
        for bad in (ps_line(11, 500, "S", "garbage", "0:01.00", "0.0", "/bin/zsh"),
                    ps_line(11, 500, "S", "05:00", "nope", "0.0", "/bin/zsh"),
                    ps_line(11, 500, "S", "05:00", "0:01.00", "x.y", "/bin/zsh"),
                    "abc def S 05:00 0:01.00 0.0 /bin/zsh"):
            self.assertIsNone(self.take(ps_out(good, bad))["heavy_procs"], bad)
        self.assertEqual(self.take(ps_out(good))["heavy_procs"], {})

    def test_non_finite_or_negative_cpu_percent_is_unreadable(self):
        good = ps_line(10, 500, "S", "05:00", "0:01.00", "0.0", "/bin/zsh")
        for pcpu in ("nan", "NaN", "inf", "-inf", "-1.0", "1e999"):
            self.assertIsNone(self.take(ps_out(good, ps_line(11, 500, "S", "05:00", "0:01.00", pcpu, "/bin/zsh")))["heavy_procs"], pcpu)
            orphan = ps_line(25830, 1, "S", "3-22:10:05", "0:10.00", pcpu, "/x/rustc")
            s = self.take(ps_out(good, orphan))
            self.assertEqual((s["heavy_procs"], s["idle_procs"]), ({"rustc": 1}, []), pcpu)   # never idle on a bogus reading

    def test_a_stopped_orphan_counts_as_a_lane(self):
        # SIGSTOP is a deliberate pause: the process holds its memory and disk and can be continued next to a second lane.
        s = self.take(ps_out(ps_line(4242, 1, "T", "01:00:00", "0:05.00", "0.0", "/Users/x/.cargo/bin/cargo")))
        self.assertEqual((s["heavy_procs"], s["idle_procs"]), ({"cargo": 1}, []))

    def test_cwd_lookups_share_one_small_time_budget(self):
        calls = []
        def run(cmd, **kw):
            calls.append(kw.get("timeout"))
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
        recs = [{"pid": n, "comm": "rustc", "ppid": 1, "age_s": 3600, "cpu_s": 1.0, "cwd": None} for n in range(5)]
        clock = iter(range(0, 1000, 4))                             # each lookup "takes" 4 seconds
        ma.fill_cwds(recs, run, budget=8, now=lambda: next(clock))
        self.assertLessEqual(len(calls), 3)
        self.assertTrue(all(c is not None and c <= 5 for c in calls))

    def test_each_cwd_lookup_is_clamped_to_the_remaining_budget(self):
        timeouts = []
        def run(cmd, **kw):
            timeouts.append(kw.get("timeout"))
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
        recs = [{"pid": n, "comm": "rustc", "ppid": 1, "age_s": 3600, "cpu_s": 1.0, "cwd": None} for n in range(5)]
        clock = iter([0, 0, 3, 6, 9, 12])                           # start, then one reading per lookup: three seconds pass each time
        ma.fill_cwds(recs, run, budget=8, now=lambda: next(clock))
        self.assertEqual(timeouts, [4, 4, 2])                         # the third is clamped to what is left of the 8 s


class WorkloadTree(unittest.TestCase):
    """SPE-150: a build is one workload (a process tree), not one lane per heavy-named process."""

    take = IdleOrphan.take
    OLD = ("3-00:00:00", "0:10.00", "0.0")   # etime, cputime, pcpu of a quiet process that has been around a while

    def line(self, pid, ppid, comm, state="S", rss="1048576", times=None):
        return ps_line(pid, ppid, state, *(times or self.OLD), comm, rss)

    def tree(self, root_ppid=500, **kw):
        return [self.line(100, root_ppid, "/x/cargo", **kw), self.line(101, 100, "/x/rustc", **kw), self.line(102, 100, "/x/rustc", **kw),
                self.line(103, 100, "/x/rustc", **kw), self.line(104, 100, "/work/target/debug/deps/app-abc", **kw)]

    def test_cargo_with_rustc_children_and_a_test_binary_is_one_workload_with_summed_rss(self):
        s = self.take(ps_out(*self.tree(state="R")))
        (w,) = s["heavy_workloads"]
        self.assertEqual((w["root_pid"], w["root_comm"], w["procs"], w["rss_bytes"], w["idle"]), (100, "cargo", 5, 5 * GIB, False))
        self.assertEqual(s["heavy_procs"], {"cargo": 1, "rustc": 3})   # name counts are unchanged for compatibility
        m = ma.derive(sample(0), dict(sample(10), heavy_workloads=s["heavy_workloads"]))
        reasons, _ = ma.refusal_reasons("heavy", m)
        self.assertEqual(len([r for r in reasons if "heavy build workload" in r]), 1)
        self.assertIn("1 heavy build workload(s) running (cargo: 5 procs, 5.0 GiB): heavy lanes full (1 of 1)", " ".join(reasons))

    def test_two_separate_trees_are_two_workloads(self):
        other = [self.line(200, 500, "/x/cargo", state="R"), self.line(201, 200, "/x/rustc", state="R")]
        s = self.take(ps_out(*self.tree(state="R"), *other))
        self.assertEqual([(w["root_pid"], w["procs"]) for w in s["heavy_workloads"]], [(100, 5), (200, 2)])

    def test_a_heavy_process_under_a_shell_inside_a_build_belongs_to_the_outer_workload(self):
        s = self.take(ps_out(self.line(100, 500, "/x/cargo", state="R"), self.line(101, 100, "/bin/sh", state="R"), self.line(102, 101, "/usr/bin/cc1", state="R")))
        (w,) = s["heavy_workloads"]
        self.assertEqual((w["root_pid"], w["procs"]), (100, 3))

    def test_idle_orphan_cargo_with_an_idle_rustc_child_is_an_idle_tree_and_does_not_refuse(self):
        s = self.take(ps_out(*self.tree(root_ppid=1)))
        (w,) = s["heavy_workloads"]
        self.assertTrue(w["idle"])
        m = ma.derive(s, s)
        self.assertTrue(m["heavy_workloads"][0]["idle"])
        self.assertEqual([r for r in ma.refusal_reasons("heavy", m)[0] if "workload" in r], [])

    def test_one_member_spending_cpu_makes_the_tree_active(self):
        first = self.take(ps_out(*self.tree(root_ppid=1)))
        busier = self.tree(root_ppid=1)
        busier[2] = self.line(102, 100, "/x/rustc", times=("3-00:00:00", "0:10.50", "0.0"))
        m = ma.derive(first, self.take(ps_out(*busier)))
        self.assertFalse(m["heavy_workloads"][0]["idle"])
        reasons, _ = ma.refusal_reasons("heavy", m)
        self.assertIn("heavy lanes full", " ".join(reasons))

    def test_heavy_processes_that_form_no_workload_still_refuse(self):
        # A ppid cycle or a duplicate pid leaves no workload root; heavy-named processes without a workload must not be admitted.
        cycle = [self.line(100, 101, "/x/cargo", state="R"), self.line(101, 100, "/x/rustc", state="R")]
        dup = [self.line(100, 1, "/usr/bin/zsh", state="R"), self.line(100, 1, "/x/cargo", state="R")]
        for lines in (cycle, dup):
            m = ma.derive(self.take(ps_out(*lines)), self.take(ps_out(*lines)))
            self.assertEqual(m["heavy_workloads"], [])
            reasons, _ = ma.refusal_reasons("heavy", m)
            self.assertIn("heavy lanes full", " ".join(reasons))

    def test_a_non_heavy_member_spending_cpu_makes_the_tree_active(self):
        first = self.take(ps_out(*self.tree(root_ppid=1)))
        busier = self.tree(root_ppid=1)
        busier[4] = self.line(104, 100, "/work/target/debug/deps/app-abc", times=("3-00:00:00", "0:10.50", "0.0"))
        self.assertFalse(ma.derive(first, self.take(ps_out(*busier)))["heavy_workloads"][0]["idle"])

    def test_a_member_missing_from_the_first_sample_makes_the_tree_active(self):
        first = self.take(ps_out(*self.tree(root_ppid=1)[:4]))
        self.assertFalse(ma.derive(first, self.take(ps_out(*self.tree(root_ppid=1))))["heavy_workloads"][0]["idle"])

    def test_a_tree_that_was_active_in_the_first_sample_stays_active_when_quiet_now(self):
        first = self.take(ps_out(*self.tree(root_ppid=1, state="R")))
        self.assertFalse(ma.derive(first, self.take(ps_out(*self.tree(root_ppid=1))))["heavy_workloads"][0]["idle"])

    def test_an_active_member_keeps_the_orphan_root_out_of_the_idle_report(self):
        first = self.take(ps_out(*self.tree(root_ppid=1)))
        busier = self.tree(root_ppid=1)
        busier[1] = self.line(101, 100, "/x/rustc", state="R")
        m = ma.derive(first, self.take(ps_out(*busier)))
        self.assertEqual(m["idle_procs"], [])

    def test_missing_or_garbled_rss_fails_closed(self):
        no_rss = "   100      1 S    3-00:00:00    0:10.00   0.0 /x/cargo"   # the rss column is absent
        self.assertEqual(self.take(ps_out(no_rss, self.line(7, 500, "/bin/zsh")))["heavy_procs"], {"cargo": 1})
        self.assertIsNone(self.take(ps_out(self.line(7, 500, "/bin/zsh", rss="12x"), self.line(8, 500, "/bin/zsh")))["heavy_procs"])
        self.assertIsNone(self.take(ps_out(no_rss.replace("cargo", "zsh")))["heavy_procs"])
        s = self.take(ps_out(self.line(100, 1, "/x/cargo", rss="garbled")))
        self.assertEqual(s["heavy_procs"], {"cargo": 1})
        self.assertFalse(s["heavy_workloads"][0]["idle"])


class BudgetAccessors(unittest.TestCase):
    """Read-only accessors for the shadow budget (SPE-150 PR4): they report, they do not change a decision or a threshold."""

    @staticmethod
    def pair(load=2.0, level=1, io_pages=0, compressor=0.0, workloads=None):
        first = sample(0, load=load, level=level, compressor=compressor)
        second = sample(10, load=load, level=level, swapins=io_pages, compressor=compressor)
        second["vm"] = dict(second["vm"], active=100, wired=50)
        if workloads is not None:
            second["heavy_workloads"] = workloads
            first["heavy_workloads"] = workloads
        return first, second

    def test_view_reports_used_cores_load_and_only_running_trees(self):
        running = {"root_pid": 10, "root_comm": "cargo", "procs": 3, "rss_bytes": 5, "cpu_s": 1.0, "idle": False, "member_cpu": {10: 1.0, 11: 0.5}}
        idle = dict(running, root_pid=20, idle=True, member_cpu={20: 0.0})
        view = ma.budget_view(*self.pair(workloads=[running, idle]))
        self.assertEqual((view["ram"], view["cores"], view["load1"]), (RAM, 16, 2.0))
        self.assertEqual(view["used_bytes"], (100 + 50) * PAGE)
        self.assertEqual([(t["root_pid"], t["members"]) for t in view["workloads"]], [(10, [10, 11])])
        self.assertIn("swap_io_mib_s", view["m"])

    def test_used_bytes_is_unknown_when_a_page_counter_is_missing(self):
        first, second = self.pair()
        second["vm"].pop("wired")
        self.assertIsNone(ma.budget_view(first, second)["used_bytes"])

    def test_band_green_amber_red(self):
        green = ma.derive(*self.pair())
        self.assertEqual(ma.budget_band(green, None), ("GREEN", []))
        # Load per core 2.0 is the EXIT bound: a hair above it is AMBER (still under the 4.0 ENTER refusal), at 4.0 it is RED.
        self.assertEqual(ma.budget_band(green, 2.01)[0], "AMBER")
        self.assertEqual(ma.budget_band(green, 3.99)[0], "AMBER")
        band, reasons = ma.budget_band(green, 4.0)
        self.assertEqual(band, "RED")
        self.assertIn("load per core", reasons[0])
        self.assertEqual(ma.budget_band(ma.derive(*self.pair(level=2)), None)[0], "RED")
        self.assertEqual(ma.budget_band(ma.derive(*self.pair(compressor=0.30)), None)[0], "AMBER")
        self.assertEqual(ma.budget_band(ma.derive(*self.pair(compressor=0.40)), None)[0], "RED")

    def test_the_load_override_replaces_the_sampled_load(self):
        loaded = ma.derive(*self.pair(load=80.0))       # 5.0 per core: a RED reading
        self.assertEqual(ma.budget_band(loaded, None)[0], "RED")
        self.assertEqual(ma.budget_band(loaded, 1.0)[0], "GREEN")

    def test_running_heavy_trees_do_not_make_the_band_red(self):
        running = {"root_pid": 10, "root_comm": "cargo", "procs": 3, "rss_bytes": 5, "cpu_s": 1.0, "idle": False, "member_cpu": {10: 1.0}}
        m = ma.derive(*self.pair(workloads=[running]))
        self.assertTrue(ma.refusal_reasons("heavy", m)[0])           # the existing gate still refuses on the lane count
        self.assertEqual(ma.budget_band(m, None), ("GREEN", []))

    def test_unreadable_input_fails_closed_to_red(self):
        first, second = self.pair()
        second["pressure_level"] = None
        band, reasons = ma.budget_band(ma.derive(first, second), None)
        self.assertEqual(band, "RED")
        self.assertIn("fails closed", reasons[0])
        unreadable_list, ok = self.pair()
        unreadable_list["heavy_procs"] = None      # the process list could not be read: unknown, never "no heavy process"
        self.assertEqual(ma.budget_band(ma.derive(unreadable_list, ok), None)[0], "RED")

    def test_thresholds_and_decisions_are_unchanged(self):
        self.assertEqual((ma.ENTER["load_per_core_heavy"], ma.EXIT["load_per_core"], ma.EXIT_SAMPLES), (4.0, 2.0, 3))
        m = ma.derive(*self.pair())
        before = ma.decide("heavy", m, None, 1000.0)
        ma.budget_view(*self.pair())
        ma.budget_band(m, 9.9)
        self.assertEqual(ma.decide("heavy", m, None, 1000.0), before)


class AdaptiveAdmission(unittest.TestCase):
    """Adaptive modes replaying the measured 16 GiB / 12-core host data (docs/RESOURCE-ADMISSION.md, Host calibration)."""
    HOST = dict(cpus=12, swap={"total": 7 * GIB, "used": 6 * GIB, "free": 1 * GIB}, disk=112 * GIB)

    def check(self, astate=None, now=1000.0, levels=((990.0, 1), (1000.0, 1)), critical=False, lane_cap=2, workloads=None, sched_lag_ms=None, **kw):
        host = dict(self.HOST, **kw)
        m = metrics(level=levels[-1][1] if levels else 1, **host)
        m["sched_lag_ms"] = sched_lag_ms
        m["lane_cap"] = lane_cap
        if workloads is not None:
            m["heavy_workloads"] = workloads
        return ma.adaptive_decide(m, list(levels), astate, now, critical, host["cpus"])

    def run_checks(self, specs, start=1000.0, step=10.0):
        a, out = None, []
        for i, spec in enumerate(specs):
            now = start + i * step
            spec = dict(spec)
            lv = spec.pop("lv", (1, 1))
            v, a = self.check(a, now=now, levels=((now - step / 2, lv[0]), (now, lv[1])), **spec)
            out.append(v)
        return out, a

    def test_idle_level4_blips_admit(self):
        # Stage 1 idle: L1 x20, L2 x7, L4 x2 as single samples that fell to L2 within seconds; swap I/O ~100 MiB/s, load/core 0.3.
        idle = dict(io=101.0, load=3.6, compressor=0.07)
        out, _ = self.run_checks([dict(idle, lv=lv) for lv in ((1, 1), (1, 4), (2, 1), (1, 1), (4, 2), (1, 1), (1, 1))])
        self.assertTrue(all(v["admit"] for v in out), [v["reasons"] for v in out])
        self.assertNotIn("critical", [v["mode"] for v in out])
        self.assertTrue(all(v["concurrency_hint"] for v in out))

    def test_sustained_level4_over_three_samples_refuses(self):
        out, a = self.run_checks([dict(io=10.0, load=3.0, compressor=0.10, lv=(4, 4)), dict(io=10.0, load=3.0, compressor=0.10, lv=(4, 4))])
        self.assertEqual([v["mode"] for v in out], ["high-pressure", "critical"])
        self.assertFalse(out[1]["admit"])
        self.assertIn("sustained", out[1]["reasons"][-1])
        self.assertEqual(a["l4_count"], 4)
        declared, _ = self.run_checks([dict(io=10.0, load=3.0, compressor=0.10, lv=(4, 4), critical=True)] * 2)
        self.assertFalse(declared[1]["admit"], "a declared-critical task is not admitted in mode critical")

    def test_level4_for_fifteen_seconds_is_sustained_whatever_the_cadence(self):
        v, a = self.check(levels=((900.0, 4), (915.0, 4)), now=915.0, load=3.0)
        self.assertEqual(v["mode"], "critical")
        v, _ = self.check(levels=((900.0, 4), (914.0, 4)), now=914.0, load=3.0, critical=True)
        self.assertEqual((v["mode"], v["admit"]), ("high-pressure", True))

    def test_a_stale_level4_sighting_does_not_join_a_new_run(self):
        _, a = self.check(levels=((100.0, 4),), now=100.0)
        v, a = self.check(a, levels=((300.0, 4),), now=300.0)
        self.assertEqual(a["l4_count"], 1)
        v, a = self.check(a, levels=((310.0, 1),), now=310.0)
        self.assertEqual(a["l4_count"], 0)

    def test_load_135_on_12_cores_with_level4_refuses(self):
        # Stage 2 default-workers run: load 135 on 12 cores, L4, compressor 405k->739k pages (4 KiB, 16 GiB host => ~18%).
        v, _ = self.check(levels=((990.0, 2), (1000.0, 4)), load=135.0, compressor=0.18, io=300.0, critical=True)
        self.assertEqual(v["mode"], "critical")
        self.assertFalse(v["admit"])

    def test_load_over_three_times_cores_with_pressure_2_is_the_early_guard(self):
        v, _ = self.check(levels=((990.0, 2), (1000.0, 2)), load=40.0, critical=True)   # 3.3 per core
        self.assertEqual(v["mode"], "critical")
        self.assertFalse(v["admit"])
        v, _ = self.check(levels=((990.0, 1), (1000.0, 1)), load=40.0)   # same load at level 1: the guard needs pressure >= 2
        self.assertEqual(v["mode"], "constrained")
        self.assertTrue(v["admit"])

    def test_high_load_at_pressure_1_still_needs_a_declared_critical_task(self):
        v, _ = self.check(load=60.0)
        self.assertEqual(v["mode"], "high-pressure")
        self.assertFalse(v["admit"])
        self.assertTrue(any("declared critical" in r for r in v["reasons"]))

    def test_swap_io_alone_never_refuses_and_selects_constrained_with_hints(self):
        v, _ = self.check(io=100.0, load=3.0, compressor=0.07)
        self.assertTrue(v["admit"], v["reasons"])
        self.assertEqual(v["mode"], "constrained")
        h = v["concurrency_hint"]
        self.assertEqual((h["vitest_max_workers"], h["node_options"], h["nice"], h["taskpolicy"], h["pnpm_workspace_concurrency"], h["heavy_tasks_at_once"]),
                         (4, "--max-old-space-size=2048", "nice -n 10", "taskpolicy -b", 1, 1))
        self.assertTrue(h["never_default_workers"])
        self.assertTrue(any("playwright" in x for x in h["exclusive"]))
        self.assertEqual(self.check(io=2000.0, load=3.0)[0]["admit"], True)

    def test_hint_workers_follow_cores_and_drop_in_high_pressure(self):
        self.assertEqual(ma.concurrency_hint("constrained", 12)["vitest_max_workers"], 4)
        self.assertEqual(ma.concurrency_hint("constrained", 6)["vitest_max_workers"], 2)
        self.assertEqual(ma.concurrency_hint("constrained", 2)["vitest_max_workers"], 1)
        self.assertEqual(ma.concurrency_hint("constrained", 64)["vitest_max_workers"], 4)
        self.assertEqual(ma.concurrency_hint("high-pressure", 12)["vitest_max_workers"], 2)
        self.assertIsNone(ma.concurrency_hint("normal", 12))

    def test_a_calm_host_is_normal_with_no_hints(self):
        v, _ = self.check(io=0.5, load=3.0, compressor=0.07)
        self.assertEqual((v["mode"], v["admit"], v["concurrency_hint"]), ("normal", True, None))

    def test_free_disk_below_100_gib_refuses_in_every_mode(self):
        for kw in (dict(io=0.1), dict(io=100.0), dict(load=60.0, critical=True)):
            v, _ = self.check(disk=99 * GIB, **kw)
            self.assertFalse(v["admit"], kw)
            self.assertTrue(any("heavy floor" in r for r in v["reasons"]), kw)
        self.assertTrue(self.check(disk=100 * GIB, io=0.1)[0]["admit"])

    def test_swap_that_cannot_grow_refuses_in_every_mode(self):
        full = {"total": 7 * GIB, "used": int(6.8 * GIB), "free": int(0.2 * GIB)}
        v, _ = self.check(swap=full, disk=90 * GIB, io=0.1)
        self.assertTrue(any("cannot grow" in r for r in v["reasons"]))

    def test_each_unreadable_input_fails_closed(self):
        base = metrics(**self.HOST)
        base["lane_cap"] = 2
        for key in ("pressure_level", "swap_io_mib_s", "compressor_ratio", "load_per_core", "heavy_procs", "swap", "disk_free"):
            m = dict(base, **{key: None})
            v, _ = ma.adaptive_decide(m, [(990.0, 1), (1000.0, 1)], None, 1000.0, True, 12)
            self.assertFalse(v["admit"], key)
            self.assertTrue(any("fails closed" in r for r in v["reasons"]), key)
        v, _ = ma.adaptive_decide(dict(base, pressure_level=3), [], None, 1000.0, True, 12)
        self.assertFalse(v["admit"])

    def test_one_task_at_a_time_in_constrained_and_high_pressure(self):
        running = [{"root_pid": 5, "root_comm": "cargo", "procs": 2, "rss_bytes": 1, "cpu_s": 1.0, "idle": False, "member_cpu": {5: 1.0}}]
        v, _ = self.check(io=100.0, workloads=running, lane_cap=2)
        self.assertFalse(v["admit"])
        self.assertIn("one heavy task at a time", v["reasons"][0])
        normal, _ = self.check(io=0.1, workloads=running, lane_cap=2)
        self.assertTrue(normal["admit"], "normal mode keeps the lane cap, which the disk gate still enforces")
        v, _ = self.check(load=60.0, critical=True, workloads=running, lane_cap=2)
        self.assertFalse(v["admit"])
        v, _ = self.check(load=60.0, critical=True, workloads=[], lane_cap=2)
        self.assertTrue(v["admit"])
        idle = [dict(running[0], idle=True)]
        self.assertTrue(self.check(io=100.0, workloads=idle)[0]["admit"])

    def test_normal_mode_lane_cap_is_the_existing_one(self):
        running = [{"root_pid": 5, "root_comm": "cargo", "procs": 2, "rss_bytes": 1, "cpu_s": 1.0, "idle": False, "member_cpu": {5: 1.0}}]
        v, _ = self.check(io=0.1, workloads=running, lane_cap=1)
        self.assertFalse(v["admit"])
        self.assertIn("heavy lanes full", v["reasons"][0])

    def test_hysteresis_leaves_one_mode_at_a_time_after_three_spaced_good_checks(self):
        a = dict(ma.new_astate(), mode="critical")
        calm = dict(io=0.1, load=3.0, compressor=0.05)
        seen, t = [], 1000.0
        for _ in range(9):
            v, a = self.check(a, now=t, **calm)
            seen.append(v["mode"])
            t += 31.0
        self.assertEqual(seen, ["critical", "critical", "high-pressure", "high-pressure", "high-pressure", "constrained", "constrained", "constrained", "normal"])

    def test_checks_closer_than_min_spacing_do_not_count_and_a_bad_check_resets(self):
        a = dict(ma.new_astate(), mode="high-pressure")
        calm = dict(io=0.1, load=3.0, compressor=0.05)
        for dt in (0, 5, 10, 15):
            v, a = self.check(a, now=1000.0 + dt, **calm)
        self.assertEqual((v["mode"], a["down_streak"]), ("high-pressure", 1))
        v, a = self.check(a, now=1100.0, io=100.0, load=3.0)         # a constrained reading is still lower than high-pressure: counts
        self.assertEqual(a["down_streak"], 2)
        v, a = self.check(a, now=1131.0, load=60.0, critical=True)   # high-pressure again: streak resets
        self.assertEqual((v["mode"], a["down_streak"]), ("high-pressure", 0))

    def test_escalation_is_immediate_and_can_skip_modes(self):
        v, a = self.check(ma.new_astate(), levels=((990.0, 2), (1000.0, 2)), load=50.0)
        self.assertEqual(v["mode"], "critical")

    def test_smoothed_swap_growth_is_reported_but_never_decides(self):
        a, v = None, None
        for i in range(6):
            used = int((5.0 + 1.5 * i) * GIB)
            v, a = self.check(a, now=1000.0 + 30 * i, io=0.1, swap={"total": 7 * GIB, "used": used, "free": 7 * GIB - used})
        self.assertTrue(v["backstop"])
        self.assertGreater(v["swap_growth_mib_min"], 1024.0)
        self.assertTrue(v["admit"] and v["mode"] == "normal")
        a = None
        for i, used in enumerate((5.5, 6.7, 5.4, 6.6, 5.5, 6.6)):   # idle +-1.2 GB swings
            v, a = self.check(a, now=1000.0 + 30 * i, io=0.1, swap={"total": 7 * GIB, "used": int(used * GIB), "free": int((7 - used) * GIB)})
        self.assertFalse(v["backstop"])

    def test_the_state_machine_is_a_pure_function_of_its_inputs(self):
        args = dict(levels=((990.0, 4), (1000.0, 4)), io=100.0, load=3.0)
        first = self.check(**args)
        self.assertEqual(first, self.check(**args))

    def test_enforce_choice_defaults_to_old_and_only_adaptive_switches(self):
        self.assertEqual(ma.ADMISSION_ENFORCE, "old")
        self.assertEqual(ma.enforce_choice({}), "old")
        self.assertEqual(ma.enforce_choice({ma.ENFORCE_ENV: "adaptive"}), "adaptive")
        for junk in ("ADAPTIVE", "1", "true", "shadow", " adaptive"):
            self.assertEqual(ma.enforce_choice({ma.ENFORCE_ENV: junk}), "old")


class ResponsivenessProbe(unittest.TestCase):
    """Scheduler-lag signal, plus the symptom reported on the 16 GiB host: swap I/O 198.5 MiB/s with load/core 0.8 and compressor 7%."""

    HOST = AdaptiveAdmission.HOST
    check = AdaptiveAdmission.check

    def test_reported_symptom_admits_one_task_in_adaptive_mode(self):
        v, _ = self.check(io=198.5, load=0.8 * 12, compressor=0.07)
        self.assertEqual((v["mode"], v["admit"]), ("constrained", True), v["reasons"])
        self.assertEqual(v["concurrency_hint"]["heavy_tasks_at_once"], 1)
        busy, _ = self.check(io=198.5, load=0.8 * 12, compressor=0.07, workloads=[{"idle": False}])
        self.assertFalse(busy["admit"])

    def test_lag_raises_but_never_lowers_the_mode(self):
        base = dict(io=198.5, load=9.6, compressor=0.07)
        for lag, mode in ((5.0, "constrained"), (60.0, "constrained"), (300.0, "high-pressure"), (1500.0, "critical")):
            v, _ = self.check(sched_lag_ms=lag, critical=True, **base)
            self.assertEqual(v["mode"], mode, lag)
        v, _ = self.check(sched_lag_ms=1.0, levels=((990.0, 4), (1000.0, 4)), load=3.0)
        self.assertNotEqual(v["mode"], "normal", "a fast probe never overrides a pressure signal")
        v, _ = self.check(sched_lag_ms=None, **base)
        self.assertEqual(v["mode"], "constrained", "an unavailable probe contributes nothing")

    def test_probe_measures_overshoot_and_survives_failure(self):
        ticks = iter(x for i in range(12) for x in (i, i + 0.01 + (0.4 if i == 11 else 0.001)))
        self.assertGreaterEqual(ma.sched_lag_probe(sleep=lambda s: None, clock=lambda: next(ticks)), 0.0)
        def boom(_):
            raise OSError("no")
        self.assertIsNone(ma.sched_lag_probe(sleep=boom))


class AdaptiveWiring(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = str(pathlib.Path(self.tmp.name) / "state.json")
        self.logged = []

    def run_check(self, env=None, disk=(True, "ok"), critical=False, io=100.0, level=1, load=3.0):
        host = dict(cpus=12, swap={"total": 7 * GIB, "used": 6 * GIB, "free": GIB}, disk=112 * GIB)
        pages = int(io * 1024 ** 2 * 10 / PAGE)
        calls = iter([sample(0, level=level, load=load, **host), sample(10, level=level, load=load, swapins=pages, **host)])
        deps = {"sample": lambda: next(calls), "sleep": lambda s: None, "now": lambda: 1000.0, "disk": lambda w: disk, "lane_cap": lambda: 2, "lock": ma.state_lock,
                "owned": lambda p: [], "env": env or {}, "shadow_log": lambda path, rec: self.logged.append((path, rec))}
        return ma.assess("heavy", 10.0, self.state, False, deps, critical)

    def test_default_keeps_the_old_verdict_and_logs_the_adaptive_one_beside_it(self):
        v = self.run_check()
        self.assertEqual(v["policy"], "old")
        self.assertFalse(v["admit"])
        self.assertTrue(any("swap I/O" in r for r in v["reasons"]))
        self.assertTrue(v["adaptive"]["admit"] and v["adaptive"]["shadow"])
        self.assertEqual(v["adaptive"]["mode"], "constrained")
        path, rec = self.logged[0]
        self.assertEqual(path.name, "shadow.jsonl")
        self.assertEqual((rec["policy"], rec["admit"], rec["adaptive"]["admit"], rec["adaptive"]["mode"]), ("old", False, True, "constrained"))
        self.assertEqual(rec["old"]["admit"], False)

    def test_owner_enforcement_lets_the_adaptive_rules_decide(self):
        v = self.run_check(env={ma.ENFORCE_ENV: "adaptive"})
        self.assertEqual(v["policy"], "adaptive")
        self.assertTrue(v["admit"], v["reasons"])
        self.assertFalse(v["adaptive"]["shadow"])
        self.assertFalse(v["old"]["admit"])
        self.assertTrue(v["adaptive"]["concurrency_hint"])

    def test_the_disk_gate_still_has_the_last_word_when_enforcing(self):
        v = self.run_check(env={ma.ENFORCE_ENV: "adaptive"}, disk=(False, "below heavy floor"))
        self.assertFalse(v["admit"])
        self.assertIn("disk gate: below heavy floor", v["reasons"])
        self.assertFalse(self.logged[0][1]["admit"])

    def test_high_pressure_needs_the_critical_declaration_end_to_end(self):
        env = {ma.ENFORCE_ENV: "adaptive"}
        self.assertFalse(self.run_check(env=env, load=60.0, io=1.0)["admit"])
        self.assertTrue(self.run_check(env=env, load=60.0, io=1.0, critical=True)["admit"])

    def test_the_latch_file_keeps_its_four_keys_and_the_adaptive_state_has_its_own_sidecar(self):
        self.run_check()
        latch = json.loads(pathlib.Path(self.state).read_text())
        self.assertEqual(set(latch) - {"p2_hist", "p2_last", "p2_first"}, {"latched", "ok_streak", "last_ok", "levels"})
        side = json.loads(pathlib.Path(ma.astate_path(self.state)).read_text())
        self.assertTrue(ma.valid_astate(side))
        self.assertEqual(side["mode"], "constrained")

    def test_a_corrupt_adaptive_sidecar_refuses_that_check_then_resets(self):
        self.run_check()
        pathlib.Path(ma.astate_path(self.state)).write_text('{"mode": "turbo"}')
        v = self.run_check()
        self.assertFalse(v["adaptive"]["admit"])
        self.assertTrue(any("adaptive state corrupt" in r for r in v["adaptive"]["reasons"]))
        self.assertTrue(self.run_check()["adaptive"]["admit"])

    def test_light_work_is_untouched(self):
        calls = iter([sample(0), sample(10)])
        deps = {"sample": lambda: next(calls), "sleep": lambda s: None, "now": lambda: 1.0, "disk": lambda w: (True, "ok")}
        v = ma.assess("light", 10.0, self.state, True, deps)
        self.assertNotIn("adaptive", v)
        self.assertFalse(pathlib.Path(ma.astate_path(self.state)).exists())

    def test_the_shadow_log_is_written_privately_and_rotates(self):
        path = pathlib.Path(self.tmp.name) / "log" / "shadow.jsonl"
        ma.append_shadow_log(path, {"a": 1})
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        ma.append_shadow_log(path, {"b": 2}, max_bytes=1)
        self.assertEqual(json.loads(path.read_text()), {"b": 2})
        self.assertTrue(path.with_name("shadow.jsonl.1").exists())
        ma.append_shadow_log(pathlib.Path("/nonexistent-root-dir/x/shadow.jsonl"), {"c": 3})   # never raises


if __name__ == "__main__":
    unittest.main()
