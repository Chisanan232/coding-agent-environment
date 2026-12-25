#!/usr/bin/env python3
"""CHARACTERISATION (SPE-217 follow-up): how scripts/memory-admission.py counts quiet cargo children of an editor server.

Observed on this M3 host on 2026-12-25 (aggregate process metadata only, no command lines): 141 `cargo` and 1 `rustc` processes, all sleeping at 0.0 % CPU,
every one a child of a single `rust-analyzer`, made `check --weight heavy` REFUSE with "142 heavy build workload(s) running" against a cap of one heavy task.

This test reproduces that count from synthetic `ps` rows and PINS THE CURRENT BEHAVIOUR: a heavy-named process counts as an idle orphan only when its
parent is init (ppid 1); the same sleeping, hours-old, zero-CPU process under any other parent is an ACTIVE workload, and each such child with no heavy-named
ancestor is its own workload. It changes nothing in the gate. Whether quiet editor-parented children should count is a gate-policy question for the
owner and an independent review; if that policy changes, THESE assertions are the ones to update. Pure text in, counts out: no process is read or touched."""
import importlib.util
import pathlib
import sys
import unittest

sys.dont_write_bytecode = True
ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("ma_editor_children", ROOT / "scripts/memory-admission.py")
ma = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ma)


def row(pid, ppid, comm, state="Ss", etime="1:34:00", cputime="0:00.01", pcpu="0.0", rss=80000):
    return f"{pid} {ppid} {state} {etime} {cputime} {pcpu} {rss} {comm}"


def ps(*rows):
    return "\n".join(rows) + "\n"


class EditorChildren(unittest.TestCase):
    def editor_tree(self, n, parent=1):
        rows = [row(100, parent, "/Applications/Editor/rust-analyzer", state="S", etime="3:00:00", cputime="1:00.00")]
        rows += [row(1000 + i, 100, "/usr/bin/cargo") for i in range(n)]
        return ps(*rows)

    def test_quiet_children_of_an_editor_server_are_each_an_active_workload(self):
        active, idle, cpus, active_pids, workloads = ma.classify_heavy(self.editor_tree(5))
        self.assertEqual(active, {"cargo": 5}); self.assertEqual(idle, [])                     # none is an idle orphan: the parent is not init
        self.assertEqual(len(workloads), 5); self.assertTrue(all(not w["idle"] for w in workloads))
        self.assertTrue(all(w["root_comm"] == "cargo" and w["procs"] == 1 for w in workloads))  # five separate workloads, not one editor
        self.assertEqual(sorted(active_pids), [1000 + i for i in range(5)])

    def test_the_same_processes_orphaned_to_init_are_idle_not_active(self):
        rows = [row(2000 + i, 1, "/usr/bin/cargo") for i in range(5)]
        active, idle, cpus, active_pids, workloads = ma.classify_heavy(ps(*rows))
        self.assertEqual(active, {}); self.assertEqual(len(idle), 5); self.assertTrue(all(w["idle"] for w in workloads))   # only the ppid == 1 case is discounted

    def test_one_real_build_tree_is_one_workload_whatever_its_size(self):
        rows = [row(10, 1, "/usr/bin/cargo", state="R", etime="0:30", cputime="0:20.00", pcpu="85.0")] + [row(11 + i, 10, "/usr/bin/rustc", state="R", pcpu="40.0", cputime="0:10.00") for i in range(4)]
        active, idle, cpus, active_pids, workloads = ma.classify_heavy(ps(*rows))
        self.assertEqual(len(workloads), 1); self.assertEqual(workloads[0]["procs"], 5)           # a real tree under one heavy root is one workload

    def test_the_count_scales_with_sleepers_and_exceeds_the_one_task_cap(self):
        for n in (1, 2, 142):
            active, *_ = ma.classify_heavy(self.editor_tree(n))
            self.assertEqual(active.get("cargo", 0), n)
        self.assertEqual(ma.HEAVY_LANE_CAP, 1)                                                       # so 2 or more sleepers already exceed the cap


if __name__ == "__main__":
    unittest.main()
