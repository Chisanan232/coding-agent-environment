#!/usr/bin/env python3
"""OFFLINE REPLAY (SPE-217 follow-up, decision-ready; changes nothing deployed): the two different refusals seen on 2026-12-25 08:17Z, replayed on synthetic
inputs through the REAL gate code (classify_heavy -> derive -> decide) and compared with a conservative, offline-only candidate.

The two refusals
  1. "N heavy build workload(s) running ... heavy lanes full": 100+ sleeping, 0 % CPU `cargo` processes under ONE editor server (rust-analyzer) are
     each an ACTIVE workload, because only a heavy process whose parent is init counts as idle (production `_workloads`: `idle = root ppid == 1 and all quiet`).
  2. "memory-hysteresis ... latched, 0/3 good checks, exit blocked by compressor": the compressor sat at 27 % of RAM, above the EXIT bound of 25 %.
Why they interact (shown below): in `decide`, ANY refusal reason (a lane reason included, because LATCH_ONLY_ON_MEMORY_REASONS is False) re-arms the latch and
clears ok_streak and the conservative-recovery history on EVERY check, and `conservative_ok` is False while a lane reason exists. So while the miscount persists the
latch can never recover, even though the compressor alone would be released by the existing P2 run (10 calm checks 60 s apart, compressor flat within 0.5 points).

The fix (production, founder decision 2026-12-25): a workload whose ancestors include a process named exactly `rust-analyzer`, every member quiet (sleeping, >= 15 min old, <= 1 % CPU,
fully parsed), is idle exactly like an orphan, re-proved across the two samples in `derive`. "legacy" below is a verbatim copy of the previous `_workloads` (idle only when ppid == 1) used
as the shadow reference; "current"/"candidate" gate names are kept in the helper API: "current" = legacy accounting, "candidate" = the production accounting now in the script.
Pressure, swap I/O, swap-full, compressor and load predicates are untouched and are asserted identical between the two accountings on a parameter grid.

No process is read or signalled; no file outside a temp dir is touched; nothing here is imported by any deployed script."""
import importlib.util
import itertools
import pathlib
import sys
import unittest
from unittest import mock

sys.dont_write_bytecode = True
ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("ma_replay", ROOT / "scripts/memory-admission.py")
ma = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ma)
GIB = 2 ** 30
RAM = 64 * GIB
PAGE = 16384
T0 = 1_800_000_000.0


def legacy_workloads(rows, loose):
    """verbatim previous production `_workloads`: a workload is idle only when its root's parent is init and every member is quiet (shadow reference)."""
    children = {}
    for pid, r in rows.items():
        children.setdefault(r["ppid"], []).append(pid)
    out = []
    for pid in sorted(rows):
        if not rows[pid]["heavy"]:
            continue
        seen, up, nested = {pid}, rows[pid]["ppid"], False
        while up in rows and up not in seen:
            if rows[up]["heavy"]:
                nested = True
                break
            seen.add(up)
            up = rows[up]["ppid"]
        if nested:
            continue
        members, stack = [], [pid]
        while stack:
            cur = stack.pop()
            if cur in members:
                continue
            members.append(cur)
            stack.extend(children.get(cur, []))
        root = rows[pid]
        out.append({"root_pid": pid, "root_comm": root["comm"], "procs": len(members), "ancestors": sorted(seen - {pid}),
                    "rss_bytes": sum(rows[m]["rss"] or 0 for m in members), "cpu_s": sum(rows[m]["cpu"] or 0.0 for m in members),
                    "idle": root["ppid"] == 1 and all(rows[m]["quiet"] for m in members),
                    "member_cpu": {m: rows[m]["cpu"] for m in members}})
    for base in loose:
        out.append({"root_pid": None, "root_comm": base, "procs": 1, "ancestors": [], "rss_bytes": 0, "cpu_s": 0.0, "idle": False, "member_cpu": {}})
    return out


def row(pid, ppid, comm, state="Ss", etime="1:34:00", cputime="0:00.01", pcpu="0.0", rss=80000):
    return f"{pid} {ppid} {state} {etime} {cputime} {pcpu} {rss} {comm}"


def editor(n, cpu_for=None, extra=()):
    """one editor server (non-heavy, not init) with n sleeping cargo children; cpu_for = {index: (state, cputime, pcpu)} makes a child work."""
    rows = [row(100, 1, "/Applications/Editor/rust-analyzer", state="S", etime="3:00:00", cputime="1:00.00")]
    for i in range(n):
        st, ct, pc = (cpu_for or {}).get(i, ("Ss", "0:00.01", "0.0"))
        rows.append(row(1000 + i, 100, "/usr/bin/cargo", state=st, cputime=ct, pcpu=pc))
    return "\n".join(rows + list(extra)) + "\n"


def real_build():
    return [row(10, 1, "/usr/bin/cargo", state="R", etime="0:30", cputime="0:20.00", pcpu="85.0"), row(11, 10, "/usr/bin/rustc", state="R", etime="0:30", cputime="0:15.00", pcpu="60.0")]


def sample(t, ps_text, comp=0.27, pressure=1, swap_pages=0, swap_used=0.95, load1=8.0, disk_free=137 * GIB, cum=(0, 0)):
    active, idle, cpus, active_pids, works = ma.classify_heavy(ps_text)
    total = 22 * GIB
    return {"time": t, "mono": t, "ram": RAM, "pressure_level": pressure, "swap": {"total": total, "used": int(total * swap_used), "free": int(total * (1 - swap_used))},
            "vm": {"page_size": PAGE, "swapins": cum[0] + swap_pages, "swapouts": cum[1], "compressor": int(comp * RAM / PAGE), "active": 1, "wired": 1},
            "load1": load1, "cpus": 16, "disk_free": disk_free, "heavy_procs": active, "idle_procs": idle, "cpu_by_pid": cpus, "active_pids": active_pids, "heavy_workloads": works}


def check(gate, now, ps1, ps2, state, **kw):
    """one gate check = two samples 2 s apart through the real derive and decide; returns (verdict, new_state)."""
    ctx = mock.patch.object(ma, "_workloads", ma._workloads) if gate == "candidate" else mock.patch.object(ma, "_workloads", legacy_workloads)
    with ctx:
        s1 = sample(now - 2, ps1, **dict(kw, swap_pages=0)); s2 = sample(now, ps2, **kw)
    m = ma.derive(s1, s2); m["lane_cap"] = 1
    return ma.decide("heavy", m, state, now)


def replay(gate, ps, n, comp=lambda i: 0.27, start=None, **kw):
    st = dict(start or {}); out = []
    for i in range(n):
        v, st = check(gate, T0 + 60 * i, ps, ps, st, comp=comp(i), **kw)
        out.append((i, v["admit"], v["reasons"][0] if v["reasons"] else "", st["latched"], len(st.get("p2_hist") or [])))
    return out


LATCHED = {"latched": True, "ok_streak": 0, "last_ok": 0.0, "levels": []}


class Replay(unittest.TestCase):
    def test_a_the_current_gate_never_recovers_while_the_miscount_persists(self):
        out = replay("current", editor(142), 30, start=LATCHED)
        self.assertFalse(any(a for _, a, _, _, _ in out)); self.assertTrue(all(p2 == 0 for *_, p2 in out))        # the P2 history is wiped every check
        self.assertIn("heavy build workload(s) running", out[0][2]); self.assertIn("142", out[0][2]); self.assertTrue(all(l for _, _, _, l, _ in out))

    def test_b_static_compressor_alone_recovers_after_ten_calm_checks_nine_minutes(self):
        out = replay("current", "1 1 Ss 5:00:00 0:01.00 0.0 1000 /sbin/launchd\n", 12, start=LATCHED)
        admitted = [i for i, a, *_ in out if a]
        self.assertEqual(admitted[0], 9)                                                                           # the 10th calm check, 540 s after the first
        self.assertTrue(all("exit blocked by compressor" in r and "conservative recovery" in r for i, a, r, *_ in out[1:9]))   # the existing P2 path, named
        self.assertFalse(out[9][3])                                                                                # unlatched at that check

    def test_c_count_correction_alone_does_not_admit_at_once_it_only_starts_the_recovery_clock(self):
        out = replay("candidate", editor(142), 12, start=LATCHED)
        self.assertFalse(any(a for i, a, *_ in out[:9]))                                                           # NOT admitted for nine minutes: compressor 27 % > EXIT 25 %
        self.assertTrue(all("exit blocked by compressor" in r for i, a, r, *_ in out[:9]))
        self.assertTrue(out[9][1] and not out[9][3])                                                               # then admitted via the existing P2 release
        self.assertEqual([p for *_, p in out[:9]], list(range(1, 10))); self.assertEqual(out[9][4], 0)                    # the history now accumulates (1..9) instead of being wiped; the release at check 10 resets it

    def test_d_count_correction_admits_immediately_when_there_is_no_latch_and_the_compressor_is_low(self):
        cur = replay("current", editor(142), 3, comp=lambda i: 0.20); cand = replay("candidate", editor(142), 3, comp=lambda i: 0.20)
        self.assertFalse(any(a for _, a, *_ in cur)); self.assertTrue(all(a for _, a, *_ in cand))
        self.assertTrue(all(l for _, _, _, l, _ in cur))                                                           # the current gate even latches on the count

    def test_e_a_rising_compressor_blocks_the_release_for_both_gates(self):
        rising = lambda i: 0.27 + 0.004 * i                                                                        # +0.4 points per minute: spread > 0.5 over ten checks
        for gate in ("current", "candidate"):
            out = replay(gate, editor(5) if gate == "candidate" else "1 1 Ss 5:00:00 0:01.00 0.0 1000 /sbin/launchd\n", 12, comp=rising, start=LATCHED)
            self.assertFalse(any(a for _, a, *_ in out), gate)

    def test_f_a_compressor_at_or_above_the_stock_ceiling_refuses_for_both_gates(self):
        for gate in ("current", "candidate"):
            out = replay(gate, editor(5), 12, comp=lambda i: 0.50, start=LATCHED)
            self.assertFalse(any(a for _, a, *_ in out), gate)


class CandidateSafety(unittest.TestCase):
    def run_cand(self, ps1, ps2=None, comp=0.20, **kw):
        v, st = check("candidate", T0, ps1, ps2 if ps2 is not None else ps1, {}, comp=comp, **kw); return v

    def test_resumed_cpu_across_the_window_makes_the_tree_active(self):
        quiet = editor(3); resumed = editor(3, cpu_for={1: ("Ss", "0:02.50", "0.0")})                              # CPU time advanced between the two samples
        v = self.run_cand(quiet, resumed); self.assertFalse(v["admit"]); self.assertIn("1 heavy build workload(s) running", v["reasons"][0])

    def test_a_running_or_busy_child_is_active(self):
        for st, ct, pc in (("R", "0:05.00", "40.0"), ("Ss", "0:05.00", "12.0"), ("U", "0:00.01", "0.0"), ("D", "0:00.01", "0.0")):
            v = self.run_cand(editor(3, cpu_for={0: (st, ct, pc)})); self.assertFalse(v["admit"], (st, pc)); self.assertIn("1 heavy build workload(s)", v["reasons"][0])

    def test_a_quiet_cargo_with_a_working_descendant_is_one_active_workload(self):
        tree = editor(0, extra=[row(1000, 100, "/usr/bin/cargo"), row(1001, 1000, "/tmp/target/debug/deps/test-abc", state="R", cputime="0:30.00", pcpu="90.0")])
        v = self.run_cand(tree); self.assertFalse(v["admit"]); self.assertIn("1 heavy build workload(s)", v["reasons"][0])

    def test_a_real_active_build_among_many_sleepers_still_fills_the_lane_and_names_one_workload(self):
        tree = editor(141, extra=real_build()); cur = check("current", T0, tree, tree, {}, comp=0.20)[0]; cand = self.run_cand(tree)
        self.assertFalse(cand["admit"]); self.assertIn("1 heavy build workload(s) running", cand["reasons"][0]); self.assertIn("142 heavy build workload(s)", cur["reasons"][0])   # current: 141 sleepers + the real build, each one "workload"

    def test_an_unparsed_heavy_line_stays_an_active_workload_and_an_unreadable_list_is_unknown(self):
        garbled = editor(3) + "this line is not a ps row but ends in cargo\n"
        self.assertFalse(self.run_cand(garbled)["admit"])
        unreadable = editor(3) + "garbage garbage\n"                                                              # a non-heavy unparsable row: the whole list is unknown
        v = self.run_cand(unreadable); self.assertFalse(v["admit"]); self.assertTrue(any("fails closed" in r or "unreadable" in r for r in v["reasons"]))

    def test_a_tree_active_at_the_first_sample_stays_counted_when_it_looks_quiet_at_the_second(self):
        busy = editor(3, cpu_for={1: ("R", "0:05.00", "40.0")})                                                     # working at the first sample
        calm = editor(3, cpu_for={1: ("Ss", "0:05.00", "0.0")})                                                     # same CPU time at the second: no delta, quiet now
        v = self.run_cand(busy, calm); self.assertFalse(v["admit"]); self.assertIn("1 heavy build workload(s) running", v["reasons"][0])

    def test_a_child_absent_from_the_first_sample_is_active(self):
        v = self.run_cand(editor(2), editor(3)); self.assertFalse(v["admit"])                                      # the third child is new: re-proof makes it active

    def test_pressure_swap_and_load_predicates_are_unchanged_and_identical(self):
        grid = itertools.product((1, 2, 4), (0, 3000, 40000), (0.20, 0.30, 0.40, 0.50), (4.0, 40.0), (0.95, 0.50))   # pressure, swap pages/2 s, compressor, load1, swap used
        for pressure, pages, comp, load1, used in grid:
            for gate_ps in ("1 1 Ss 5:00:00 0:01.00 0.0 1000 /sbin/launchd\n",):                                    # no heavy processes at all: the two gates must agree exactly
                a = check("current", T0, gate_ps, gate_ps, {}, comp=comp, pressure=pressure, load1=load1, swap_used=used)
                s1 = sample(T0 - 2, gate_ps, comp=comp, pressure=pressure, load1=load1, swap_used=used); s2 = sample(T0, gate_ps, comp=comp, pressure=pressure, load1=load1, swap_used=used, swap_pages=pages)
                for gate in ("current", "candidate"):
                    with mock.patch.object(ma, "_workloads", ma._workloads if gate == "candidate" else legacy_workloads):
                        m = ma.derive(s1, s2); m["lane_cap"] = 1; v, _ = ma.decide("heavy", m, {}, T0)
                    if gate == "current":
                        ref = (v["admit"], v["reasons"])
                    else:
                        self.assertEqual((v["admit"], v["reasons"]), ref, (pressure, pages, comp, load1, used))

    def test_with_children_the_non_count_refusals_are_the_same_for_both_gates(self):
        for kw in (dict(pressure=2), dict(pressure=4), dict(comp=0.40), dict(load1=70.0), dict(swap_used=0.97, disk_free=60 * GIB)):
            ps = editor(20)
            cur = check("current", T0, ps, ps, {}, **dict(dict(comp=0.20), **kw))[0]; cand = check("candidate", T0, ps, ps, {}, **dict(dict(comp=0.20), **kw))[0]
            non_lane = lambda v: sorted(r for r in v["reasons"] if "heavy lanes full" not in r)
            self.assertFalse(cand["admit"], kw); self.assertEqual(non_lane(cand), non_lane(cur), kw); self.assertTrue(non_lane(cand), kw)

    def test_resident_memory_is_still_reported_not_hidden_by_the_discount(self):
        ps = editor(100); tree = {w["root_comm"] for w in ma.classify_heavy(ps)[4]}
        works = ma.classify_heavy(ps)[4]
        self.assertEqual(len(works), 100); self.assertTrue(all(w["idle"] for w in works)); self.assertEqual(sum(w["rss_bytes"] for w in works), 100 * 80000 * 1024)
        self.assertEqual(tree, {"cargo"})                                                                          # the 7.6 GiB-class resident set stays visible in the workload records

    def test_a_sleeper_waking_after_the_release_latches_again(self):
        st = {}; ps_quiet = editor(30); ps_busy = editor(30, cpu_for={4: ("R", "0:09.00", "50.0")})
        v, st = check("candidate", T0, ps_quiet, ps_quiet, st, comp=0.20); self.assertTrue(v["admit"] and not st["latched"])
        v, st = check("candidate", T0 + 60, ps_busy, ps_busy, st, comp=0.20); self.assertFalse(v["admit"]); self.assertTrue(st["latched"])   # a real build starts: lane full, latched


class Narrowness(unittest.TestCase):
    def test_the_exclusion_applies_only_under_rust_analyzer_not_other_parents(self):
        for parent in ("/usr/bin/bash", "/Applications/Editor/zed", "/Applications/Editor/rust-analyzer-wrapper", "/usr/bin/python3"):
            ps = "\n".join([row(100, 1, parent, state="S", etime="3:00:00", cputime="1:00.00")] + [row(1000 + i, 100, "/usr/bin/cargo") for i in range(50)]) + "\n"
            v, _ = check("candidate", T0, ps, ps, {}, comp=0.20); self.assertFalse(v["admit"], parent); self.assertIn("50 heavy build workload(s) running", v["reasons"][0])

    def test_shadow_comparison_on_a_mixed_host_counts_only_the_real_work_and_keeps_every_byte(self):
        ps = editor(100, extra=real_build() + [row(300, 1, "/usr/bin/bash", state="S", etime="2:00:00"), row(301, 300, "/usr/bin/cargo")])
        legacy = mock.patch.object(ma, "_workloads", legacy_workloads)
        with legacy:
            old = ma.classify_heavy(ps)[4]
        new = ma.classify_heavy(ps)[4]
        old_running = [w for w in old if not w["idle"]]; new_running = [w for w in new if not w["idle"]]
        self.assertEqual(len(old_running), 100 + 1 + 1); self.assertEqual(len(new_running), 1 + 1)               # 100 sleepers dropped; the real build and the bash-parented cargo stay
        self.assertEqual(sum(w["rss_bytes"] for w in old), sum(w["rss_bytes"] for w in new))                      # shadow: every resident byte is still reported
        self.assertEqual({w["root_pid"] for w in new_running}, {10, 301})

    def test_the_first_cpu_a_sleeper_spends_makes_it_a_lane_immediately(self):
        quiet = editor(40); woke = editor(40, cpu_for={7: ("Ss", "0:00.80", "0.0")})                             # state and %CPU still quiet, but CPU time advanced in the window
        v, _ = check("candidate", T0, quiet, woke, {}, comp=0.20); self.assertFalse(v["admit"]); self.assertIn("1 heavy build workload(s) running", v["reasons"][0])

    def test_the_warning_names_the_excluded_trees_and_their_memory(self):
        ps = editor(30); v, _ = check("candidate", T0, ps, ps, {}, comp=0.20)
        self.assertTrue(v["admit"]); self.assertTrue(any("30 sleeping workload(s) under rust-analyzer" in w and "GiB resident" in w and "nothing is signalled" in w for w in v["warnings"]))

    def test_the_kill_switch_restores_the_previous_accounting_exactly(self):
        ps = editor(30)
        with mock.patch.object(ma, "EDITOR_IDLE_DISCOUNT", False):
            v, _ = check("candidate", T0, ps, ps, {}, comp=0.20)
        old, _ = check("current", T0, ps, ps, {}, comp=0.20); self.assertEqual((v["admit"], v["reasons"]), (old["admit"], old["reasons"])); self.assertFalse(v["admit"])


def table():
    rows = []
    for name, gate, ps, comp, start in (("A  current gate, 142 sleepers, latched, compressor 27%", "current", editor(142), 0.27, LATCHED),
                                         ("B  static compressor only (no sleepers), latched", "current", "1 1 Ss 5:00:00 0:01.00 0.0 1000 /sbin/launchd\n", 0.27, LATCHED),
                                         ("C  candidate count fix, 142 sleepers, latched, compressor 27%", "candidate", editor(142), 0.27, LATCHED),
                                         ("D  current gate, 142 sleepers, NOT latched, compressor 20%", "current", editor(142), 0.20, None),
                                         ("E  candidate count fix, 142 sleepers, NOT latched, compressor 20%", "candidate", editor(142), 0.20, None)):
        out = replay(gate, ps, 12, comp=lambda i, c=comp: c, start=start)
        first = next((i for i, a, *_ in out if a), None)
        rows.append((name, "never within 12 checks (11 min)" if first is None else f"check {first + 1} (t+{first} min)", out[0][2][:70]))
    return rows


if __name__ == "__main__":
    if "--table" in sys.argv:
        for r in table():
            print(" | ".join(r))
    else:
        unittest.main()
