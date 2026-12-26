#!/usr/bin/env python3
"""SPE-217 follow-up: how scripts/memory-admission.py counts quiet cargo children of an editor server (founder decision 2026-12-25).

Observed on this M3 host on 2026-12-25 (aggregate process metadata only, no command lines): 141 `cargo` and 1 `rustc` processes, all sleeping at 0.0 % CPU,
every one a child of a single `rust-analyzer`, made `check --weight heavy` REFUSE with "142 heavy build workload(s) running" against a cap of one heavy task.

Before the decision, a heavy-named process counted as an idle orphan only when its parent was init (ppid 1), so the same sleeping, hours-old, zero-CPU
processes under any other parent were each an ACTIVE workload. The narrowed rule: a workload whose ancestors include a process named exactly `rust-analyzer`, with every
member sleeping, at least 15 min old, at most 1 % CPU and fully parsed, is idle (and re-proved across two samples like an orphan). Everything else keeps the old accounting.
These tests pin both sides: the editor shape is idle, every other shape (other parents, any non-quiet member, a real build) stays counted. Pure text in, counts out."""
import importlib.util
import pathlib
import sys
import unittest
import unittest.mock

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

    def test_quiet_children_of_rust_analyzer_are_idle_workloads_that_keep_their_memory(self):
        active, idle, cpus, active_pids, workloads = ma.classify_heavy(self.editor_tree(5))
        self.assertEqual(len(workloads), 5); self.assertTrue(all(w["idle"] and w["editor_idle"] for w in workloads))
        self.assertEqual(sum(w["rss_bytes"] for w in workloads), 5 * 80000 * 1024)                        # every byte of resident memory stays in the record
        self.assertEqual(active, {"cargo": 5})                                                             # the by-name process counts are unchanged (informational)

    def test_the_same_shape_under_any_other_parent_is_still_counted(self):
        for parent_comm in ("/usr/bin/bash", "/Applications/Editor/zed", "/Applications/Editor/code-helper", "/usr/bin/rust-analyzer-wrapper"):
            rows = [row(100, 1, parent_comm, state="S", etime="3:00:00", cputime="1:00.00")] + [row(1000 + i, 100, "/usr/bin/cargo") for i in range(3)]
            workloads = ma.classify_heavy(ps(*rows))[4]
            self.assertTrue(all(not w["idle"] and not w["editor_idle"] for w in workloads), parent_comm)

    def test_the_same_processes_orphaned_to_init_are_idle_not_active(self):
        rows = [row(2000 + i, 1, "/usr/bin/cargo") for i in range(5)]
        active, idle, cpus, active_pids, workloads = ma.classify_heavy(ps(*rows))
        self.assertEqual(active, {}); self.assertEqual(len(idle), 5); self.assertTrue(all(w["idle"] for w in workloads))   # only the ppid == 1 case is discounted

    def test_one_real_build_tree_is_one_workload_whatever_its_size(self):
        rows = [row(10, 1, "/usr/bin/cargo", state="R", etime="0:30", cputime="0:20.00", pcpu="85.0")] + [row(11 + i, 10, "/usr/bin/rustc", state="R", pcpu="40.0", cputime="0:10.00") for i in range(4)]
        active, idle, cpus, active_pids, workloads = ma.classify_heavy(ps(*rows))
        self.assertEqual(len(workloads), 1); self.assertEqual(workloads[0]["procs"], 5)           # a real tree under one heavy root is one workload

    def test_the_kill_switch_restores_the_previous_accounting_exactly(self):
        with unittest.mock.patch.object(ma, "EDITOR_IDLE_DISCOUNT", False):
            workloads = ma.classify_heavy(self.editor_tree(5))[4]
        self.assertEqual(len(workloads), 5); self.assertTrue(all(not w["idle"] and not w["editor_idle"] for w in workloads))


if __name__ == "__main__":
    unittest.main()
