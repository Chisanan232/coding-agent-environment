#!/usr/bin/env python3
"""Memory-aware admission precondition for heavy work (SPE-117). Advisory, additive to SPE-109.

  memory-admission.py check  --weight {heavy,light} [--json] [--window SECONDS] [--state FILE] [--memory-only]
  memory-admission.py status [--json] [--window SECONDS]

Exit 0 admits, 77 refuses (same convention as disk-admission.py). `check` runs the EXISTING disk gate
(`disk-admission.py check`, which also owns reservations and heavy-lane caps) AND this memory assessment; both must admit.
It does not change the disk gate, reserves nothing, kills nothing and deletes nothing.

Why not "swap used": macOS keeps swap files allocated long after the pages stopped being touched, and creates none right
after a reboot, so used or free swap says little about CURRENT pressure. This tool uses the kernel pressure level, the
sustained swap I/O rate over a measured window, the compressor's share of RAM, the load per core, other running heavy
processes, and (only to judge whether swap CAN grow) free disk. Thresholds below are PROPOSED values derived from
measurements on this workstation (calm: level 1, 0 MiB/s; stressed but not thrashing: level 2, ~3-6 MiB/s, compressor 56% of RAM,
load/core 8); they need owner approval before any gate adopts them, and they are constants so they stay reviewable.
Heavy admission has hysteresis: after a refusal it stays refused until EXIT_SAMPLES consecutive checks, at least
MIN_SPACING seconds apart, all satisfy the stricter EXIT thresholds. Unknown or corrupt data fails closed for heavy work.
"""
import argparse
import contextlib
import fcntl
import json
import math
import os
import pathlib
import re
import stat
import subprocess
import sys
import tempfile
import time

GIB = 1024 ** 3
MIB = 1024 ** 2
HERE = pathlib.Path(__file__).resolve().parent

# ---- proposed thresholds (see module docstring) --------------------------------------------------------------------
PRESSURE_NORMAL, PRESSURE_WARN, PRESSURE_CRITICAL = 1, 2, 4          # kern.memorystatus_vm_pressure_level
ENTER = {"swap_io_mib_s_heavy": 16.0, "swap_io_mib_s_light": 128.0,   # swapins + swapouts over the window
         "compressor_ratio_heavy": 0.35, "compressor_ratio_light": 0.50,  # compressor bytes / physical RAM
         "load_per_core_heavy": 4.0}
# The 2026-12-26 M3 panic was a watchdog timeout with the compressor at "100% of segments limit" while only 38% of the page limit was used.
# vm.compressor.segment.total / .limit are readable without root; a heavy job is refused before that fraction gets near the limit. The
# thresholds are a judgement (the panic gives only the 100% point), not a measured knee; a gauge the host does not expose is no signal.
SEGMENT_ENTER = {"heavy": 0.50, "light": 0.80}
EXIT = {"swap_io_mib_s": 4.0, "compressor_ratio": 0.25, "load_per_core": 2.0}
EXIT_SAMPLES = 3          # consecutive good checks needed to leave a heavy refusal
# SPE-177. P1: only memory reasons latch the gate; a lane reason (lanes full, a second lane needing a quiet host) still refuses each
# check but no longer arms the stricter EXIT thresholds for the first lane (ADR 0017: lane 1 keeps the ENTER thresholds).
# P2: a latch whose only failing EXIT predicate is a compressor below ENTER (compressed pages are a stock nothing evicts at pressure
# level 1) is released after P2_SAMPLES good checks P2_SPACING s apart with normal pressure, swap I/O <= P2_SWAP_IO and a compressor that
# did not rise over the run. Neither changes a threshold value; the second lane's bounds (exit_ok, concurrent_lane_reasons) are unchanged.
LATCH_ONLY_ON_MEMORY_REASONS = False   # P1 ships off: it reverses a pinned cap-one behaviour (hysteresis after a tree ends); enable on its own decision
CONSERVATIVE_RECOVERY = True
P2_SAMPLES, P2_SPACING, P2_SWAP_IO, P2_RISE, P2_STALE = 10, 60, 1.0, 0.005, 5
# SPE-177 P3 (HORO-2679). A compressor between ENTER (35%) and STOCK_CEILING is a stock of compressed pages held by long-lived
# processes (a leaking daemon, idle language servers), not thrashing: at pressure level 1 with near-zero swap I/O, load within EXIT and a
# compressor that stayed flat over the P2 run it is released by the same ten calm checks as P2, and then admits below the ceiling while
# every one of those calm conditions keeps holding. The measured stressed host was level 2, 3-6 MiB/s swap I/O and compressor 56%, which
# stays above the ceiling. STOCK_RELEASE=False restores the pre-P3 behaviour exactly. ENTER and EXIT values are unchanged.
STOCK_RELEASE = True
STOCK_CEILING = 0.45
MIN_SPACING = 30          # seconds between checks that count toward EXIT_SAMPLES
SWAP_FULL_FRACTION = 0.90
SWAP_LOW_FREE = 4 * GIB
SWAP_GROWTH_DISK_FLOOR = 100 * GIB   # same figure as the SPE-109 heavy floor: below it swap cannot be trusted to grow
HEAVY_COMMS = frozenset({"cargo", "rustc", "rust-lld", "cc1", "cc1plus", "clang", "clang++", "ld", "xcodebuild",
                         "swift-build", "swift-frontend", "gradle", "buildkitd"})
# A heavy-named process is a running lane only with evidence of work or ownership. An orphan (parent is launchd) that is
# not runnable, has used almost no CPU recently and has been around a while is a leftover: reported, never counted.
IDLE_MIN_AGE = 900          # seconds
IDLE_PCPU = 1.0             # ps %cpu, a decaying recent average
MAX_IDLE_REPORT = 5
CWD_LOOKUP_TIMEOUT = 4      # seconds per lsof call
CWD_LOOKUP_BUDGET = 8       # seconds for all cwd lookups of one sample
# SPE-217 (founder decision 2026-12-25): a heavy-named tree owned by an editor analysis server (rust-analyzer) that is positively idle is not a running
# lane. Only that one shape: every member of the tree sleeping, at least IDLE_MIN_AGE old, at most IDLE_PCPU recent CPU, every field parsed, and an
# ancestor whose process name is exactly `rust-analyzer`. It is re-proved across the two samples exactly like an idle orphan (CPU spent in the window, absent
# from the first sample, or active a moment ago makes it a lane at once), an unparsed or unknown row stays active, and the resident memory of every member stays
# in the workload record. No threshold, latch or lane cap changes. False restores the previous accounting exactly.
EDITOR_IDLE_DISCOUNT = True
EDITOR_ANALYSIS_COMMS = frozenset({"rust-analyzer"})
IDLE_STATES = frozenset({"S", "I", "Z"})   # first letter of the ps state; R and U are work, T (stopped) is a deliberate pause that can resume
DEFAULT_STATE = pathlib.Path.home() / ".cache/coding-agent-environment/memory-admission/state.json"
REFUSE_RC = 77
VALID_LEVELS = frozenset({1, 2, 4})   # the only values the kernel reports
SYSCTL, PS, VM_STAT = "/usr/sbin/sysctl", "/bin/ps", "/usr/bin/vm_stat"   # absolute: PATH is not trusted
LSOF = "/usr/sbin/lsof"
PS_FIELDS = "pid=,ppid=,state=,etime=,time=,pcpu=,rss=,comm="   # comm last (it may contain spaces); never args/command: command lines can carry secrets
MAX_STATE_BYTES = 64 * 1024

# ---- adaptive heavy-work admission (shadow-first; ADR 0017 revision 3) --------------------------------------------------------
# The adaptive policy is computed and logged beside the existing verdict on every heavy check. It DECIDES only when the owner sets
# ADMISSION_ENFORCE to "adaptive" here (a reviewed commit) or exports CAE_MEMORY_ADMISSION_ENFORCE=adaptive in the owner's own
# environment. An agent never sets either. Rollback: revert the commit that flips the constant, unset the variable, or set
# MODE_ENTER back to values that never trigger. Hard protections below are not in any table and no mode or variable relaxes them.
ADMISSION_ENFORCE = "old"                      # "old" = the swap I/O / pressure-1 rules decide; "adaptive" = the modes decide
ENFORCE_ENV = "CAE_MEMORY_ADMISSION_ENFORCE"
MODES = ("normal", "constrained", "high-pressure", "critical")
# Calibrated on a 16 GiB, 12-core laptop (docs/RESOURCE-ADMISSION.md "Host calibration"): idle there is pressure 1-2, swap I/O
# 57-223 MiB/s, compressor 6-7%, load/core 0.2-0.35, so none of those alone may refuse. Swap I/O only picks CONSTRAINED (hints,
# one task); it never refuses and swap USED is not read at all for admission.
MODE_ENTER = {"constrained": {"swap_io_mib_s": 16.0, "compressor_ratio": 0.20, "load_per_core": 1.0},
              "high-pressure": {"compressor_ratio": 0.30, "load_per_core": 2.0},   # each needs pressure >= 2
              "critical": {"load_per_core": 3.0}}                                  # early guard: load > 3x cores while pressure >= 2
# Responsiveness probe: scheduler overshoot (ms) of short sleeps. Escalate-only: a slow probe can raise the mode, a fast one never lowers it or
# overrides a pressure/load signal; an unavailable probe contributes nothing. Thresholds are proposals pending owner approval (ADR 0017 rev 16).
LAG_PROBE_SAMPLES, LAG_PROBE_SLEEP = 12, 0.01
LAG_MS = {"constrained": 50.0, "high-pressure": 250.0, "critical": 1000.0}
L4_MIN_SAMPLES = 3         # level 4 is sustained after this many consecutive samples ...
L4_MIN_SECONDS = 15.0      # ... or when it has lasted this long (cadence-independent)
L4_STALE = 60.0            # an older level-4 sighting does not join a new run
SWAP_BACKSTOP_MIB_MIN = 1024.0   # smoothed swap-used growth, reported only
SWAP_HIST_KEEP, SWAP_HIST_SPAN, SWAP_HIST_MIN_SPAN = 8, 600.0, 60.0
HINT_NODE_OLD_SPACE_MB = 2048
HINT_MAX_VITEST_WORKERS = 4
LOCK_WAIT = 10.0


# ---- parsing ---------------------------------------------------------------------------------------------------------
def parse_swapusage(text):
    """'total = 69632.00M  used = 69001.25M  free = 630.75M  (encrypted)' -> bytes, or None when unparseable."""
    units = {"K": 1024, "M": MIB, "G": GIB}
    out = {}
    for key in ("total", "used", "free"):
        m = re.search(rf"{key}\s*=\s*([\d.]+)\s*([KMG])", text or "")
        if not m:
            return None
        try:
            out[key] = int(float(m.group(1)) * units[m.group(2)])
        except ValueError:
            return None
    return out


def parse_vm_stat(text):
    """Counters in pages plus the page size, or None when the header or a needed counter is missing."""
    m = re.search(r"page size of (\d+) bytes", text or "")
    if not m:
        return None
    out = {"page_size": int(m.group(1))}
    wanted = {"Pages free": "free", "Pages active": "active", "Pages inactive": "inactive", "Pages wired down": "wired",
              "Pages occupied by compressor": "compressor", "Swapins": "swapins", "Swapouts": "swapouts",
              "Decompressions": "decompressions", "Compressions": "compressions"}
    for line in text.splitlines():
        name, _, rest = line.partition(":")
        if name.strip().strip('"') in wanted:
            digits = re.sub(r"[^\d]", "", rest)
            if digits:
                out[wanted[name.strip().strip('"')]] = int(digits)
    needed = {"compressor", "swapins", "swapouts"}
    return out if needed <= out.keys() else None


CONSUMER_TOP = 5
CONSUMER_VISIBILITY_MIN = 0.5   # diagnostic heuristic only: below this share of host-resident memory the process view is "limited"; never an admission threshold
_SAFE_NAME = re.compile(r"[^A-Za-z0-9 ._+-]")


def _safe_name(comm):
    """Executable name only: the last path component of ps `comm`, reduced to a conservative character set. No arguments are ever read."""
    base = os.path.basename((comm or "").strip())
    base = re.split(r"\s-", base, maxsplit=1)[0]   # anything that looks like an option after the name is dropped, never shown
    return _SAFE_NAME.sub("_", base).strip()[:40] or "unnamed"


def summarize_consumers(ps_text, vm, top=CONSUMER_TOP):
    """Largest resident consumers by executable name, from the same `ps -axo PS_FIELDS` text the gate already reads (no new access; the requested columns exclude
    command-line arguments and user-identity columns; `comm` is the executable path, of which only a sanitised basename is kept, so no path component is
    exported; the name is host-derived and can still carry host-specific naming). None when the list is unreadable. `visibility` compares the resident memory this view can see with the host's resident pages
    (active + inactive + wired); it is "limited" below CONSUMER_VISIBILITY_MIN and "unknown" without a vm reading, and then the names are only a
    lower bound: low visibility is never low usage. ps rss never includes compressed memory, so even a full view cannot attribute the compressor."""
    if ps_text is None or not ps_text.strip():
        return None
    rows, unparsed, by_name = 0, 0, {}
    for line in ps_text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 7)
        if len(parts) == 8 and parts[0].isdigit() and parts[1].isdigit() and parts[6].isdigit():
            rows += 1
            name = _safe_name(parts[7])
            count, rss = by_name.get(name, (0, 0))
            by_name[name] = (count + 1, rss + int(parts[6]) * 1024)   # ps reports KiB
        else:
            unparsed += 1
    visible = sum(rss for _, rss in by_name.values())
    host = None
    if vm and all(k in vm for k in ("active", "inactive", "wired", "page_size")):
        host = (vm["active"] + vm["inactive"] + vm["wired"]) * vm["page_size"]
    if not host:
        visibility, share = "unknown", None
    else:
        share = visible / host
        visibility = "limited" if share < CONSUMER_VISIBILITY_MIN or unparsed else "full"   # a row that could not be read is a process the view missed
    ranked = sorted(by_name.items(), key=lambda kv: (-kv[1][1], kv[0]))[:top]
    return {"rows": rows, "unparsed": unparsed, "visible_rss": visible, "host_resident": host, "visible_share": share, "visibility": visibility,
            "top": [{"name": n, "procs": c, "rss": r} for n, (c, r) in ranked]}


def consumer_note(c, compressor_bytes=None):
    """The reduce-load hint printed next to a pressure or compressor refusal. Pure text; it signals nothing."""
    if not c or not c.get("rows"):
        return ("reduce-load hint unavailable: the process list was empty or unreadable, so the holders of host memory are unknown "
                "(that says nothing about how much memory is in use)")
    names = "; ".join(f"{x['name']} x{x['procs']} {x['rss'] / GIB:.1f} GiB" for x in c["top"])
    comp = f" The compressor holds {compressor_bytes / GIB:.1f} GiB, which ps does not attribute to a process." if compressor_bytes else ""
    if c["visibility"] == "full":
        return (f"reduce-load candidates by resident size (executable names only; summed process rss {c['visible_rss'] / GIB:.1f} GiB against "
                f"{c['host_resident'] / GIB:.1f} GiB host-resident pages; rss counts shared pages once per process, so this is a coverage estimate, "
                f"not proof the list is complete): {names}.{comp} Candidates, not proof; nothing is signalled")
    seen = f"{c['visible_rss'] / GIB:.1f} GiB" + (f" of {c['host_resident'] / GIB:.1f} GiB host-resident" if c["host_resident"] else "")
    if c["visibility"] == "unknown":
        why = "the host-resident total could not be read"
    elif c["unparsed"]:
        why = f"{c['unparsed']} process row(s) could not be read"
    else:
        why = f"only {c['visible_share']:.0%} of host-resident memory is visible"
    return (f"process view is LIMITED ({why}; {c['rows']} rows read, {c['unparsed']} unparsed): the names below are a lower bound and do NOT mean "
            f"memory use is low; visible {seen}: {names}.{comp} Missing evidence: a process list that covers the host-resident memory, "
            "or the host's own per-process memory report; nothing is signalled")


def _run(cmd, run=subprocess.run, timeout=20):
    try:
        r = run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def parse_clock(text):
    """ps elapsed/cpu time: [[dd-]hh:]mm:ss[.ss] -> seconds, or None when it is not that shape."""
    m = re.fullmatch(r"(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+(?:\.\d+)?)", text or "")
    if not m:
        return None
    d, h, mi, sec = m.groups()
    return ((int(d or 0) * 24 + int(h or 0)) * 60 + int(mi)) * 60 + float(sec)


def parse_pcpu(text):
    """ps %cpu as a finite, non-negative float, else None (nan, inf and negatives are not readings)."""
    try:
        value = float(text)
    except ValueError:
        return None
    return value if math.isfinite(value) and value >= 0 else None


def classify_heavy(ps_text):
    """(active, idle, cpu_by_pid, active_pids, workloads) from `ps -axo PS_FIELDS`; five Nones when the list is unreadable.
    Anything that cannot be fully parsed counts as active: an unknown process is never treated as an abandoned one.
    cpu_by_pid holds the CPU seconds of every heavy-named process, so a later sample can tell whether any of them worked in
    between. A workload is a heavy-named process with no heavy-named ancestor plus its whole process subtree (test binaries
    and shells included); it is idle only when its root is an idle orphan and every member is idle."""
    unknown = (None, None, None, None, None)
    if ps_text is None or not ps_text.strip():
        return unknown
    active, idle, cpus, active_pids = {}, [], {}, []
    rows, loose = {}, []   # pid -> row for every parsed line; heavy lines that could not be parsed
    for line in ps_text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 7)
        parsed = None
        if len(parts) == 8 and parts[0].isdigit() and parts[1].isdigit():
            base = os.path.basename(parts[7].strip())
            rss = int(parts[6]) * 1024 if parts[6].isdigit() else None   # ps reports KiB
            parsed = (int(parts[0]), int(parts[1]), parts[2], parse_clock(parts[3]), parse_clock(parts[4]), parts[5], rss)
        else:
            base = os.path.basename(line.split()[-1])
            if base not in HEAVY_COMMS:
                return unknown   # a row that cannot be read might be a heavy process: the list is unknown
        if base not in HEAVY_COMMS:
            if parsed and (parsed[3] is None or parsed[4] is None or parse_pcpu(parsed[5]) is None or parsed[6] is None):
                return unknown   # fields that cannot be read: the row is not trusted, the list is unknown
            rows.setdefault(parsed[0], {"ppid": parsed[1], "heavy": False, "rss": parsed[6], "cpu": parsed[4],
                                        "quiet": _quiet(parsed), "comm": base})
            continue
        orphan = False
        if parsed:
            pid, ppid, state, age, cpu, pcpu, rss = parsed
            if cpu is not None:
                cpus[pid] = cpu
            quiet = _quiet(parsed)
            orphan = ppid == 1 and quiet
            rows.setdefault(pid, {"ppid": ppid, "heavy": True, "rss": rss, "cpu": cpu, "quiet": quiet, "comm": base})
        else:
            loose.append(base)
        if orphan:
            idle.append({"pid": pid, "comm": base, "ppid": ppid, "age_s": int(age), "cpu_s": cpu, "cwd": None})
        else:
            active[base] = active.get(base, 0) + 1
            if parsed:
                active_pids.append(parsed[0])
    return active, idle, cpus, active_pids, _workloads(rows, loose)


def _quiet(parsed):
    """True when a row shows no sign of work (idle state, old enough, almost no recent CPU, every field readable)."""
    _, _, state, age, cpu, pcpu, rss = parsed
    pcpu_v = parse_pcpu(pcpu)
    return (state[:1] in IDLE_STATES and age is not None and age >= IDLE_MIN_AGE and cpu is not None
            and pcpu_v is not None and pcpu_v <= IDLE_PCPU and rss is not None)


def _workloads(rows, loose):
    children = {}
    for pid, r in rows.items():
        children.setdefault(r["ppid"], []).append(pid)
    out = []
    for pid in sorted(rows):
        if not rows[pid]["heavy"]:
            continue
        seen, up, nested = {pid}, rows[pid]["ppid"], False
        while up in rows and up not in seen:   # topmost heavy-named process owns the tree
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
        all_quiet = all(rows[m]["quiet"] for m in members)
        editor = bool(EDITOR_IDLE_DISCOUNT and root["ppid"] != 1 and any(rows[a]["comm"] in EDITOR_ANALYSIS_COMMS for a in seen - {pid} if a in rows))
        out.append({"root_pid": pid, "root_comm": root["comm"], "procs": len(members), "ancestors": sorted(seen - {pid}),
                    "rss_bytes": sum(rows[m]["rss"] or 0 for m in members),
                    "cpu_s": sum(rows[m]["cpu"] or 0.0 for m in members),
                    "idle": all_quiet and (root["ppid"] == 1 or editor), "editor_idle": editor and all_quiet,
                    "member_cpu": {m: rows[m]["cpu"] for m in members}})
    for base in loose:   # an unparsed heavy line has no tree: one active workload each
        out.append({"root_pid": None, "root_comm": base, "procs": 1, "ancestors": [], "rss_bytes": 0, "cpu_s": 0.0, "idle": False, "member_cpu": {}})
    return out


def lookup_cwd(pid, run, timeout=CWD_LOOKUP_TIMEOUT):
    out = _run([LSOF, "-a", "-d", "cwd", "-p", str(pid), "-Fn"], run, timeout=timeout)
    for line in (out or "").splitlines():
        if line.startswith("n") and len(line) > 1:
            return "".join(c for c in line[1:] if c.isprintable())[:200]
    return None


def fill_cwds(recs, run, budget=CWD_LOOKUP_BUDGET, now=time.monotonic):
    """Best-effort cwd for the first few idle orphans; a stuck lsof can never stall an admission check beyond `budget`."""
    start = now()
    for rec in recs[:MAX_IDLE_REPORT]:
        left = budget - (now() - start)
        if left <= 0:
            break
        rec["cwd"] = lookup_cwd(rec["pid"], run, timeout=min(CWD_LOOKUP_TIMEOUT, left))


def take_sample(run=subprocess.run, now_fn=time.time, load_fn=os.getloadavg, cpu_fn=os.cpu_count, disk_free_fn=None, mono_fn=time.monotonic):
    """One reading of the machine. Every field may be None when it could not be read (fail closed upstream)."""
    def sysctl_int(name):
        t = _run([SYSCTL, "-n", name], run)
        try:
            return int(t.strip())
        except (AttributeError, ValueError):
            return None
    # None = the process list could not be read (unknown), never "no heavy process"; empty output from a successful ps is
    # not "nothing running" either, because a live system always has processes.
    ps_text = _run([PS, "-axo", PS_FIELDS], run)
    heavy, idle, cpus, active_pids, workloads = classify_heavy(ps_text)
    vm = parse_vm_stat(_run([VM_STAT], run))
    consumers = summarize_consumers(ps_text, vm)
    fill_cwds(idle or [], run)
    try:
        load1 = load_fn()[0]
    except OSError:
        load1 = None
    if disk_free_fn is None:
        def disk_free_fn():
            st = os.statvfs("/System/Volumes/Data")
            return st.f_bavail * st.f_frsize
    try:
        disk_free = disk_free_fn()
    except OSError:
        disk_free = None
    seg_total, seg_limit = sysctl_int("vm.compressor.segment.total"), sysctl_int("vm.compressor.segment.limit")
    segment_fraction = seg_total / seg_limit if seg_total is not None and seg_total >= 0 and seg_limit and seg_limit > 0 else None
    return {"time": now_fn(), "mono": mono_fn(), "segment_fraction": segment_fraction, "ram": sysctl_int("hw.memsize"), "pressure_level": sysctl_int("kern.memorystatus_vm_pressure_level"),
            "swap": parse_swapusage(_run([SYSCTL, "-n", "vm.swapusage"], run)), "vm": vm, "consumers": consumers,
            "load1": load1, "cpus": cpu_fn() or None, "disk_free": disk_free, "heavy_procs": heavy, "idle_procs": idle or [], "cpu_by_pid": cpus or {}, "active_pids": active_pids or [], "heavy_workloads": workloads}


def _derive_workloads(s1, s2, before, d):
    """Workloads of the second sample with `idle` re-proven across the window. Every member follows the re-add rules of a lone
    orphan: CPU spent in the window, absent from the first sample, or part of a tree that was active in the first sample makes
    the whole tree active. A root that this turns active is no longer reported as an idle orphan."""
    works = s2.get("heavy_workloads")
    if works is None or d["heavy_procs"] is None:
        return None   # no workload view (unreadable list or a hand-built sample): the name counts in heavy_procs decide
    first = s1.get("heavy_workloads") or []
    first_cpu, first_active = {}, set()
    for w in first:
        first_cpu.update(w.get("member_cpu") or {})
        if not w["idle"]:
            first_active.update((w.get("member_cpu") or {}))
    out = []
    for w in works:
        w = dict(w)
        if w["idle"]:
            for pid, cpu in (w.get("member_cpu") or {}).items():
                prior = first_cpu.get(pid, before.get(pid))
                if prior is None or cpu is None or cpu > prior or pid in first_active:
                    w["idle"] = False
                    break
        if not w["idle"]:
            d["idle_procs"] = [r for r in d["idle_procs"] if r["pid"] != w["root_pid"]]
        out.append(w)
    return out


def derive(s1, s2):
    """Rates and ratios from two samples taken `window` seconds apart. None means unknown."""
    d = {"pressure_level": s2.get("pressure_level"), "ram": s2.get("ram"), "disk_free": s2.get("disk_free"),
         "heavy_procs": s2.get("heavy_procs"), "swap": s2.get("swap")}
    if s1.get("heavy_procs") is None:
        d["heavy_procs"] = None   # a window with an unreadable first process list cannot show an orphan idle, or any lane absent
    # An orphan is idle only if it is proven so across the window: seen in the first sample with no more CPU time than now.
    # Any CPU spent, or no first reading at all (it may have been busy and unparsed), makes it a running lane.
    before = {r["pid"]: r["cpu_s"] for r in s1.get("idle_procs") or []}
    before.update(s1.get("cpu_by_pid") or {})
    was_active = set(s1.get("active_pids") or [])   # counted as a lane a moment ago: a decaying %cpu must not release it at once
    d["idle_procs"] = []
    for rec in s2.get("idle_procs") or []:
        if rec["pid"] not in before or rec["cpu_s"] > before[rec["pid"]] or rec["pid"] in was_active:
            if d["heavy_procs"] is not None:   # None stays None: an unreadable list already fails closed
                d["heavy_procs"] = dict(d["heavy_procs"], **{rec["comm"]: d["heavy_procs"].get(rec["comm"], 0) + 1})
        else:
            d["idle_procs"].append(rec)
    d["heavy_workloads"] = _derive_workloads(s1, s2, before, d)
    d["consumers"] = s2.get("consumers")
    d["segment_fraction"] = s2.get("segment_fraction")
    key = "mono" if s1.get("mono") is not None and s2.get("mono") is not None else "time"   # monotonic: a wall-clock step must not dilute the rate
    dt = (s2.get(key) or 0) - (s1.get(key) or 0)
    v1, v2 = s1.get("vm"), s2.get("vm")
    d["swap_io_mib_s"] = None
    d["compressor_ratio"] = None
    if v1 and v2 and dt > 0:
        pages = (v2["swapins"] - v1["swapins"]) + (v2["swapouts"] - v1["swapouts"])
        if pages >= 0:
            d["swap_io_mib_s"] = pages * v2["page_size"] / MIB / dt
        if s2.get("ram"):
            d["compressor_ratio"] = v2["compressor"] * v2["page_size"] / s2["ram"]
    d["load_per_core"] = (s2["load1"] / s2["cpus"]) if s2.get("load1") is not None and s2.get("cpus") else None
    return d


# ---- read-only accessors for disk-admission's SHADOW resource budget (SPE-150 PR4) -----------------------------------------
# They only re-read what derive() and refusal_reasons() already compute; no threshold, latch or decision here changes.
def budget_view(s1, s2):
    """What the shadow budget needs from a pair of samples: RAM, host used bytes (active + wired + compressed pages; an
    approximation to be calibrated), cores, load, the derived metrics `m`, and the running heavy-build trees (idle orphans
    excluded) with their pids. A value that could not be read is None."""
    m = derive(s1, s2)
    vm_ = s2.get("vm") or {}
    used = None
    if vm_.get("page_size") and all(type(vm_.get(k)) is int for k in ("active", "wired", "compressor")):
        used = (vm_["active"] + vm_["wired"] + vm_["compressor"]) * vm_["page_size"]
    trees = [{"root_pid": w["root_pid"], "root_comm": w["root_comm"], "procs": w["procs"], "rss_bytes": w["rss_bytes"],
              "members": sorted(w.get("member_cpu") or {})} for w in m.get("heavy_workloads") or [] if not w["idle"]]
    return {"m": m, "ram": s2.get("ram"), "used_bytes": used, "cores": s2.get("cpus"), "load1": s2.get("load1"), "workloads": trees}


def budget_band(m, load_per_core):
    """(band, reasons) for the shadow budget. RED: any current ENTER refusal or unreadable input (heavy-lane count reasons are
    left out: the lane count is what the budget replaces, and every admitted job would otherwise make the host RED). AMBER:
    not RED but an EXIT bound is unmet. GREEN: all met. `load_per_core` replaces the measured one (load corrected for admitted
    work); None keeps the sampled value."""
    view = dict(m, heavy_workloads=[], heavy_procs=None if m.get("heavy_procs") is None else {})
    if load_per_core is not None:
        view["load_per_core"] = load_per_core
    refuse, unknown = refusal_reasons("heavy", view)
    if refuse or unknown:
        return "RED", refuse + [f"{u}: fails closed" for u in unknown]
    return ("GREEN" if exit_ok(view) else "AMBER"), []


# ---- decision (pure) -------------------------------------------------------------------------------------------------
def format_age(seconds):
    d, rem = divmod(int(seconds), 86400)
    h, rem = divmod(rem, 3600)
    return f"{d}d{h}h" if d else (f"{h}h{rem // 60}m" if h else f"{rem // 60}m")


def swap_cannot_grow(m):
    sw = m.get("swap")
    if not sw or not sw.get("total") or m.get("disk_free") is None:
        return False
    return sw["used"] / sw["total"] >= SWAP_FULL_FRACTION and sw["free"] < SWAP_LOW_FREE and m["disk_free"] < SWAP_GROWTH_DISK_FLOOR


# The cap when disk-admission.py cannot be loaded (one lane, today's rule). The live cap is read from disk-admission.py's
# heavy_lane_cap() by read_lane_cap() and travels in m["lane_cap"]; it is never configured here. Lane occupancy below is judged
# against it from the workloads actually running, owned or not, instead of from "any heavy process exists".
HEAVY_LANE_CAP = 1


def lane_occupancy(m, owned=None):
    """Reservation-aware lane accounting. Every running (non-idle) heavy workload tree occupies one lane. A tree is OWNED when an
    admitted reservation's pid, or a pid recorded in its workload, is the tree's root, a member or an ancestor of its root (the
    wrapper that exec'd the job); otherwise it is UNMANAGED. Pure and read-only: `owned` is a list of
    {"label","pid","members","mem_bytes","class"} the caller read from the reservations."""
    trees = []
    for w in m.get("heavy_workloads") or []:
        if w["idle"]:
            continue
        pids = ({w["root_pid"]} | set(w.get("member_cpu") or {}) | set(w.get("ancestors") or [])) - {None}
        hit = next((o for o in owned or [] if o["pid"] in pids or pids & set(o.get("members") or [])), None)
        trees.append({"comm": w["root_comm"], "procs": w["procs"], "rss_bytes": w["rss_bytes"],
                      "label": hit["label"] if hit else None, "class": hit.get("class") if hit else None,
                      "est_mem_bytes": hit.get("mem_bytes") if hit else None})
    return {"cap": m.get("lane_cap") or HEAVY_LANE_CAP, "in_use": len(trees), "workloads": trees}


def lane_budget_text(occ):
    """The numbers behind a lane veto: lanes used of the cap, resident memory, and which tree is reserved or unmanaged."""
    parts = []
    for t in occ["workloads"]:
        if t["label"]:
            est = f", est {t['est_mem_bytes'] / GIB:.1f} GiB" if t["est_mem_bytes"] else ", legacy: no estimate"
            parts.append(f"reserved {t['label']} ({t['comm']}, {t['rss_bytes'] / GIB:.1f} GiB resident{est})")
        else:
            parts.append(f"unmanaged {t['comm']} ({t['rss_bytes'] / GIB:.1f} GiB resident, no reservation accounts for it)")
    resident = sum(t["rss_bytes"] for t in occ["workloads"]) / GIB
    return f"lane budget: {occ['in_use']} of {occ['cap']} heavy lane(s) in use, {resident:.1f} GiB resident: " + "; ".join(parts)


def concurrent_lane_reasons(m):
    """A heavy lane beside an already running one needs the stricter EXIT bounds, not just the ENTER thresholds (SPE-160): the
    first lane keeps today's rule, a second must be admitted into a quiet host. Unreadable inputs are reported by the caller.
    Computed directly, never through exit_ok(), which calls refusal_reasons()."""
    r = []
    io, cr, lpc = m.get("swap_io_mib_s"), m.get("compressor_ratio"), m.get("load_per_core")
    if io is not None and io > EXIT["swap_io_mib_s"]:
        r.append(f"a second heavy lane needs swap I/O <= {EXIT['swap_io_mib_s']:g} MiB/s (now {io:.1f})")
    if cr is not None and cr > EXIT["compressor_ratio"]:
        r.append(f"a second heavy lane needs the compressor at <= {EXIT['compressor_ratio']:.0%} of RAM (now {cr:.0%})")
    if lpc is not None and lpc > EXIT["load_per_core"]:
        r.append(f"a second heavy lane needs load per core <= {EXIT['load_per_core']:g} (now {lpc:.1f})")
    if m.get("pressure_level") not in (None, PRESSURE_NORMAL):
        r.append(f"a second heavy lane needs memory pressure level {PRESSURE_NORMAL}")
    return r


def stock_waived(m, stock_ok):
    """P3: a compressor in [ENTER, STOCK_CEILING) is waived only after a P2 release (stock_ok) and only while the host stays calm."""
    cr, io, lpc = m.get("compressor_ratio"), m.get("swap_io_mib_s"), m.get("load_per_core")
    return bool(STOCK_RELEASE and stock_ok and cr is not None and cr < STOCK_CEILING and m.get("pressure_level") == PRESSURE_NORMAL
                and io is not None and io <= P2_SWAP_IO and lpc is not None and lpc <= EXIT["load_per_core"])


def refusal_reasons(weight, m, stock_ok=False):
    """Reasons memory alone would refuse `weight` work right now (ENTER thresholds; P3 may waive the compressor one after a release)."""
    r, unknown = [], []
    lvl = m.get("pressure_level")
    if lvl is None or lvl not in VALID_LEVELS:
        unknown.append("pressure level unreadable or out of range")
    elif lvl >= PRESSURE_CRITICAL:
        r.append(f"memory pressure CRITICAL (level {lvl})")
    elif weight == "heavy" and lvl >= PRESSURE_WARN:
        r.append(f"memory pressure not normal (level {lvl}); heavy work needs level {PRESSURE_NORMAL}")
    io = m.get("swap_io_mib_s")
    lim = ENTER["swap_io_mib_s_" + weight]
    if io is None:
        unknown.append("swap I/O rate unreadable")
    elif io >= lim:
        r.append(f"sustained swap I/O {io:.1f} MiB/s >= {lim:g}")
    cr = m.get("compressor_ratio")
    lim = ENTER["compressor_ratio_" + weight]
    if cr is None:
        unknown.append("compressor size unreadable")
    elif cr >= lim and not (weight == "heavy" and stock_waived(m, stock_ok)):
        r.append(f"compressor holds {cr:.0%} of RAM >= {lim:.0%}")
    sf = m.get("segment_fraction")
    if sf is not None and sf >= SEGMENT_ENTER[weight]:
        r.append(f"compressor segments at {sf:.0%} of the kernel limit >= {SEGMENT_ENTER[weight]:.0%} (the 2026-12-26 panic was at 100%)")
    if weight == "heavy":
        lpc = m.get("load_per_core")
        if lpc is None:
            unknown.append("load unreadable")
        elif lpc >= ENTER["load_per_core_heavy"]:
            r.append(f"load per core {lpc:.1f} >= {ENTER['load_per_core_heavy']:g}")
        procs = m.get("heavy_procs")
        if procs is None:
            unknown.append("process list unreadable")
        elif m.get("heavy_workloads"):   # an empty list with heavy-named processes present falls to the name count below: fail closed
            running = [w for w in m["heavy_workloads"] if not w["idle"]]
            occ = lane_occupancy(m, m.get("owned"))
            if running and occ["in_use"] >= occ["cap"]:
                detail = "; ".join(f"{w['root_comm']}: {w['procs']} procs, {w['rss_bytes'] / GIB:.1f} GiB" for w in running)
                r.append(f"{len(running)} heavy build workload(s) running ({detail}): heavy lanes full "
                         f"({occ['in_use']} of {occ['cap']}) [{lane_budget_text(occ)}]")
            elif running:
                r += concurrent_lane_reasons(m)
        elif procs:
            names = ", ".join(f"{k} x{v}" for k, v in sorted(procs.items()))
            r.append(f"another heavy build/test process is running ({names}): heavy lanes full (unattributed; cap {m.get('lane_cap') or HEAVY_LANE_CAP})")
        if m.get("swap") is None:
            unknown.append("swap usage unreadable")
        if m.get("disk_free") is None:
            unknown.append("free disk unreadable")
        if swap_cannot_grow(m):
            r.append("swap is nearly full and cannot grow (free disk below the heavy floor)")
    return r, unknown


def exit_ok(m):
    """True when this reading satisfies the stricter EXIT thresholds (counts toward leaving a heavy refusal)."""
    refuse, unknown = refusal_reasons("heavy", m)
    if refuse or unknown:
        return False
    io, cr, lpc = m.get("swap_io_mib_s"), m.get("compressor_ratio"), m.get("load_per_core")
    return m.get("pressure_level") == PRESSURE_NORMAL and io <= EXIT["swap_io_mib_s"] and cr <= EXIT["compressor_ratio"] and lpc <= EXIT["load_per_core"]


def exit_blockers(m):
    """Which stricter EXIT conditions this reading fails, as short texts. Explains a latch that is not recovering; changes no limit."""
    out = []
    lvl = m.get("pressure_level")
    if lvl != PRESSURE_NORMAL:
        out.append(f"pressure level {lvl}, exit needs {PRESSURE_NORMAL}")
    for key, limit, label, fmt in (("swap_io_mib_s", EXIT["swap_io_mib_s"], "swap I/O", "{:.1f} MiB/s"),
                                   ("compressor_ratio", EXIT["compressor_ratio"], "compressor", "{:.0%}"),
                                   ("load_per_core", EXIT["load_per_core"], "load/core", "{:.1f}")):
        value = m.get(key)
        if value is not None and value > limit:
            out.append(f"{label} {fmt.format(value)} > exit {fmt.format(limit)}")
    return out


def is_lane_reason(text):
    """A refusal about lane occupancy (SPE-160) rather than about memory itself."""
    return "heavy lanes full" in text or text.startswith("a second heavy lane needs")


def conservative_ok(m):
    """P2 reading: calm by every ENTER measure, pressure normal, swap I/O near zero, load within EXIT; the compressor may sit above EXIT
    (and, with P3, up to STOCK_CEILING: the candidate release is judged as if already released)."""
    reasons, unknown = refusal_reasons("heavy", m, stock_ok=True)
    cr, io, lpc = m.get("compressor_ratio"), m.get("swap_io_mib_s"), m.get("load_per_core")
    return (not reasons and not unknown and m.get("pressure_level") == PRESSURE_NORMAL and io is not None and io <= P2_SWAP_IO
            and cr is not None and lpc is not None and lpc <= EXIT["load_per_core"])


def _clock_value(x):
    """A believable epoch seconds value: a real number (not bool), finite, non-negative and below year 33658. Never raises."""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return False
    try:
        return math.isfinite(x) and 0 <= x < 1e12
    except OverflowError:
        return False


def _p2_clean(st, now):
    hist = st.get("p2_hist")
    ok = isinstance(hist, list) and len(hist) <= P2_SAMPLES and all(isinstance(x, float) and 0 <= x <= 1 for x in hist)
    st["p2_hist"] = hist if ok else []
    last = st.get("p2_last", 0.0)
    if not _clock_value(last) or last > now:
        st["p2_hist"], last = [], 0.0
    first = st.get("p2_first", last)
    if not _clock_value(first) or first > last:
        st["p2_hist"], first = [], last      # a run without a believable start cannot count as dwell
    elif st["p2_hist"] and now - last > P2_STALE * P2_SPACING:
        st["p2_hist"] = []      # ten snapshots days apart are not ten minutes of calm
    st["p2_last"], st["p2_first"] = float(last), float(first)


def decide(weight, m, state, now):
    """Pure. Returns (verdict, new_state). state = {'latched': bool, 'ok_streak': int, 'last_ok': float, 'levels': [..]}."""
    st = {"latched": False, "ok_streak": 0, "last_ok": 0.0, "levels": []}
    st.update(state or {})
    st["levels"] = [x for x in (st.get("levels") or []) if type(x) is int and x in VALID_LEVELS]
    if type(st["ok_streak"]) is not int or not 0 <= st["ok_streak"] < EXIT_SAMPLES:
        st["ok_streak"] = 0   # a hand-edited streak can never skip the hysteresis
    lo = st["last_ok"]
    if not isinstance(lo, (int, float)) or isinstance(lo, bool) or not _clock_value(lo) or lo > now:
        st["last_ok"], st["ok_streak"] = 0.0, 0   # clock stepped back or tampered: restart the recovery count
    if st.get("stock_ok") is not True or (m.get("compressor_ratio") or 0) < ENTER["compressor_ratio_heavy"]:
        st["stock_ok"] = False   # P3 release is per episode: a compressor back under ENTER or an edited value ends it
    # A latched gate judges the compressor as if released (only the calm P2 run can then clear it); an unlatched one needs the recorded release.
    reasons, unknown = refusal_reasons(weight, m, stock_ok=st["stock_ok"] or st["latched"])
    warnings = []
    lvl = m.get("pressure_level")
    levels = (st.get("levels") or [])[-4:] + ([lvl] if lvl in VALID_LEVELS else [])
    st["levels"] = levels
    if len(levels) >= 2 and levels[-1] > levels[-2]:
        warnings.append(f"pressure trend rising ({levels[-2]} -> {levels[-1]})")
    if lvl == PRESSURE_WARN and weight == "light":
        warnings.append("memory pressure is at warn level: keep light work light")
    sw = m.get("swap")
    if sw and sw["total"] and sw["used"] / sw["total"] >= SWAP_FULL_FRACTION and not swap_cannot_grow(m) and not reasons:
        warnings.append("swap is mostly used but current swap I/O and pressure are low: historical, not current exhaustion")
    if weight == "heavy":
        quiet_editor = [w for w in m.get("heavy_workloads") or [] if w.get("idle") and w.get("editor_idle")]
        if quiet_editor:
            warnings.append(f"{len(quiet_editor)} sleeping workload(s) under rust-analyzer ({sum(w['rss_bytes'] for w in quiet_editor) / GIB:.1f} GiB resident) "
                            "are not counted as running lanes: every member sleeps, is at least 15 min old and uses at most 1% CPU; their memory still counts in every memory check; "
                            "the first CPU they spend makes them a lane at once; nothing is signalled")
        if any("compressor" in r or "memory pressure" in r for r in reasons) and "consumers" in m:
            comp_bytes = m["compressor_ratio"] * m["ram"] if m.get("compressor_ratio") is not None and m.get("ram") else None
            warnings.append(consumer_note(m["consumers"], comp_bytes))
        for rec in m.get("idle_procs") or []:
            warnings.append(f"idle orphan {rec['comm']} pid {rec['pid']} (age {format_age(rec['age_s'])}, cwd {rec.get('cwd') or 'unknown'}) "
                            "is not counted as a heavy lane; its owner can reclaim it, nothing is signalled")
    if weight == "light":
        verdict = {"admit": not reasons, "reasons": reasons, "warnings": warnings + [f"unknown: {u}" for u in unknown]}
        return dict(verdict, weight=weight), st
    if unknown:
        reasons = reasons + [f"{u}: heavy work fails closed" for u in unknown]
    lane = [r for r in reasons if LATCH_ONLY_ON_MEMORY_REASONS and is_lane_reason(r)]
    if [r for r in reasons if r not in lane]:
        st.update(latched=True, ok_streak=0, p2_hist=[], p2_last=0.0, p2_first=0.0, stock_ok=False)
    elif st["latched"]:
        _p2_clean(st, now)
        if exit_ok(m):
            st["p2_hist"] = []
            if now - st["last_ok"] >= MIN_SPACING or st["ok_streak"] == 0:
                st["ok_streak"] += 1
                st["last_ok"] = now
            if st["ok_streak"] >= EXIT_SAMPLES:
                st.update(latched=False, ok_streak=0)
        else:
            st["ok_streak"] = 0
            if CONSERVATIVE_RECOVERY and conservative_ok(m):      # false whenever a lane reason exists (refusal_reasons is then non-empty)
                if not st["p2_hist"] or now - st["p2_last"] >= P2_SPACING:
                    if not st["p2_hist"]:
                        st["p2_first"] = now
                    st["p2_hist"] = (st["p2_hist"] + [float(m["compressor_ratio"])])[-P2_SAMPLES:]
                    st["p2_last"] = now
                dwell = st["p2_last"] - st["p2_first"]    # real elapsed calm, from recorded times, not from the stored list
                if len(st["p2_hist"]) >= P2_SAMPLES and dwell >= (P2_SAMPLES - 1) * P2_SPACING and max(st["p2_hist"]) - min(st["p2_hist"]) <= P2_RISE:
                    st.update(latched=False, ok_streak=0, p2_hist=[], p2_last=0.0, p2_first=0.0, stock_ok=STOCK_RELEASE)
            else:
                st["p2_hist"] = []
        if st["latched"]:
            why = exit_blockers(m)
            reasons = [f"hysteresis: recovering ({st['ok_streak']}/{EXIT_SAMPLES} good checks >= {MIN_SPACING}s apart)"
                       + (f"; exit blocked by {', '.join(why)}" if why else "")
                       + (f"; conservative recovery {len(st['p2_hist'])}/{P2_SAMPLES}" if CONSERVATIVE_RECOVERY and st["p2_hist"] else "")] + lane
        else:
            reasons = lane
    else:
        reasons = lane
    return {"admit": not reasons, "reasons": reasons, "warnings": warnings, "weight": weight}, st


# ---- adaptive decision (pure; ADR 0017 revision 3) ----------------------------------------------------------------------------
def new_astate():
    return {"mode": "normal", "down_streak": 0, "last_down": 0.0, "l4_count": 0, "l4_first": None, "l4_last": None,
            "seen_t": None, "swap_hist": []}


def _num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def valid_astate(a):
    """True for a well-formed adaptive sub-state; anything else is reported as a problem and reset (that check refuses)."""
    try:
        return (isinstance(a, dict) and a.get("mode") in MODES and type(a.get("down_streak")) is int and 0 <= a["down_streak"] < EXIT_SAMPLES
                and _num(a.get("last_down")) and type(a.get("l4_count")) is int and 0 <= a["l4_count"] <= 10000
                and all(a.get(k) is None or _num(a.get(k)) for k in ("l4_first", "l4_last", "seen_t"))
                and isinstance(a.get("swap_hist"), list) and len(a["swap_hist"]) <= SWAP_HIST_KEEP
                and all(isinstance(e, list) and len(e) == 2 and _num(e[0]) and _num(e[1]) for e in a["swap_hist"]))
    except (KeyError, TypeError, OverflowError):
        return False


def track_level4(a, levels, now):
    """Fold (time, pressure level) readings into the consecutive level-4 run. A single blip is not a sustained level 4."""
    seen = a["seen_t"]
    if seen is not None and seen > now + 1:   # clock stepped back or tampered: restart the run
        a.update(l4_count=0, l4_first=None, l4_last=None, seen_t=None)
        seen = None
    for t, lvl in sorted((x for x in levels if x[0] is not None and x[1] in VALID_LEVELS), key=lambda x: x[0]):
        if seen is not None and t <= seen:
            continue   # already folded in by an earlier check
        seen = t
        if lvl >= PRESSURE_CRITICAL:
            if a["l4_count"] and a["l4_last"] is not None and t - a["l4_last"] <= L4_STALE:
                a["l4_count"] += 1
            else:
                a["l4_count"], a["l4_first"] = 1, t
            a["l4_last"] = t
        else:
            a.update(l4_count=0, l4_first=None, l4_last=None)
    a["seen_t"] = seen
    return a["l4_count"] >= L4_MIN_SAMPLES or (a["l4_count"] >= 2 and a["l4_last"] - a["l4_first"] >= L4_MIN_SECONDS)


def smoothed_swap_growth(a, m, now):
    """Smoothed swap-USED growth in MiB/min (mean of the newest two readings against the oldest two), or None until the history spans
    SWAP_HIST_MIN_SPAN. Reported as a backstop only: idle swap swings +-1.2 GB between adjacent samples and it never admits or refuses."""
    sw = m.get("swap")
    if sw and sw.get("used") is not None and _num(now):
        a["swap_hist"] = ([e for e in a["swap_hist"] if 0 <= now - e[0] <= SWAP_HIST_SPAN] + [[now, sw["used"]]])[-SWAP_HIST_KEEP:]
    h = a["swap_hist"]
    if len(h) < 4 or h[-1][0] - h[0][0] < SWAP_HIST_MIN_SPAN:
        return None
    first, last = h[:2], h[-2:]
    dt = sum(e[0] for e in last) / 2 - sum(e[0] for e in first) / 2
    if dt <= 0:
        return None
    return (sum(e[1] for e in last) / 2 - sum(e[1] for e in first) / 2) / MIB / (dt / 60)


def sched_lag_probe(sleep=time.sleep, clock=time.monotonic, n=LAG_PROBE_SAMPLES):
    """p90 scheduler overshoot in ms of n short sleeps (about n * 10 ms): a direct measure of whether the host is responsive, which swap I/O
    history is not. None if the probe cannot run."""
    try:
        over = []
        for _ in range(n):
            t = clock()
            sleep(LAG_PROBE_SLEEP)
            over.append(max(0.0, (clock() - t - LAG_PROBE_SLEEP) * 1000))
        over.sort()
        return over[min(len(over) - 1, int(len(over) * 0.9))]
    except (OSError, ValueError):
        return None


def classify_mode(m, l4_sustained, l4_count):
    """(target mode, why) from the readable signals alone, before hysteresis. Unreadable signals are skipped here and fail closed in
    adaptive_hard_reasons()."""
    lvl, io, cr, lpc = m.get("pressure_level"), m.get("swap_io_mib_s"), m.get("compressor_ratio"), m.get("load_per_core")
    warn = lvl in VALID_LEVELS and lvl >= PRESSURE_WARN
    lag = m.get("sched_lag_ms")
    lag = lag if _num(lag) else None
    if l4_sustained:
        return "critical", [f"memory pressure level 4 sustained ({l4_count} consecutive samples)"]
    if lag is not None and lag >= LAG_MS["critical"]:
        return "critical", [f"scheduler lag {lag:.0f} ms >= {LAG_MS['critical']:g} ms: host unresponsive"]
    if warn and lpc is not None and lpc > MODE_ENTER["critical"]["load_per_core"]:
        return "critical", [f"load per core {lpc:.1f} > {MODE_ENTER['critical']['load_per_core']:g} while pressure level {lvl}"]
    hp, why = MODE_ENTER["high-pressure"], []
    if warn and cr is not None and cr >= hp["compressor_ratio"]:
        why.append(f"compressor {cr:.0%} >= {hp['compressor_ratio']:.0%} at pressure level {lvl}")
    if warn and lpc is not None and lpc >= hp["load_per_core"]:
        why.append(f"load per core {lpc:.1f} >= {hp['load_per_core']:g} at pressure level {lvl}")
    if lpc is not None and lpc >= ENTER["load_per_core_heavy"]:
        why.append(f"load per core {lpc:.1f} >= {ENTER['load_per_core_heavy']:g} (the old refusal bound, at any pressure level)")
    if lag is not None and lag >= LAG_MS["high-pressure"]:
        why.append(f"scheduler lag {lag:.0f} ms >= {LAG_MS['high-pressure']:g} ms (host sluggish)")
    if l4_count >= 2:
        why.append(f"memory pressure level 4 seen in {l4_count} consecutive samples (not yet sustained)")
    if why:
        return "high-pressure", why
    c, why = MODE_ENTER["constrained"], []
    if warn:
        why.append(f"memory pressure level {lvl}")
    if lag is not None and lag >= LAG_MS["constrained"]:
        why.append(f"scheduler lag {lag:.0f} ms >= {LAG_MS['constrained']:g} ms")
    if l4_count == 1:
        why.append("one level-4 sample (blip, not sustained)")
    if io is not None and io >= c["swap_io_mib_s"]:
        why.append(f"swap I/O {io:.1f} MiB/s (informational: never refuses)")
    if cr is not None and cr >= c["compressor_ratio"]:
        why.append(f"compressor {cr:.0%} >= {c['compressor_ratio']:.0%}")
    if lpc is not None and lpc >= c["load_per_core"]:
        why.append(f"load per core {lpc:.1f} >= {c['load_per_core']:g}")
    return ("constrained", why) if why else ("normal", [])


def adaptive_hard_reasons(m):
    """Hard protections: independent of every mode and never tunable. Unreadable inputs fail closed."""
    r = []
    names = (("pressure_level", "pressure level"), ("swap_io_mib_s", "swap I/O rate"), ("compressor_ratio", "compressor size"),
             ("load_per_core", "load"), ("heavy_procs", "process list"), ("swap", "swap usage"), ("disk_free", "free disk"))
    for key, label in names:
        if m.get(key) is None or (key == "pressure_level" and m[key] not in VALID_LEVELS):
            r.append(f"{label} unreadable or out of range: heavy work fails closed")
    if m.get("disk_free") is not None and m["disk_free"] < SWAP_GROWTH_DISK_FLOOR:
        r.append(f"free disk {m['disk_free'] / GIB:.0f} GiB is below the {SWAP_GROWTH_DISK_FLOOR // GIB} GiB heavy floor")
    if swap_cannot_grow(m):
        r.append("swap is nearly full and cannot grow (free disk below the heavy floor)")
    return r


def concurrency_hint(mode, cores):
    """What a heavy task should run with. None in normal mode. Never the default worker count (cores - 1) on this shared host."""
    if mode == "normal":
        return None
    cores = cores or 1
    workers = max(1, min(HINT_MAX_VITEST_WORKERS, cores // 3))
    if mode != "constrained":
        workers = min(workers, 2)
    return {"vitest_max_workers": workers, "never_default_workers": True,
            "node_options": f"--max-old-space-size={HINT_NODE_OLD_SPACE_MB}", "nice": "nice -n 10", "taskpolicy": "taskpolicy -b",
            "pnpm_workspace_concurrency": 1, "exclusive": ["playwright and build never run at the same time"], "heavy_tasks_at_once": 1}


def adaptive_decide(m, levels, astate, now, critical=False, cores=None):
    """Pure. (verdict, new astate). `levels` = [(time, pressure level)] of this check's samples; `critical` = the caller declared the
    task critical (required in high-pressure). Modes only add duties (hints, one task at a time); the hard protections are applied
    first and are not tunable. Leaving a mode takes EXIT_SAMPLES good checks MIN_SPACING apart, one mode at a time."""
    a = dict(new_astate())
    a.update(astate or {})
    a["swap_hist"] = [list(e) for e in a["swap_hist"]]
    sustained = track_level4(a, levels, now)
    growth = smoothed_swap_growth(a, m, now)
    target, why = classify_mode(m, sustained, a["l4_count"])
    cur = a["mode"]
    if a["last_down"] > now:
        a["down_streak"], a["last_down"] = 0, 0.0   # clock stepped back or tampered
    if MODES.index(target) >= MODES.index(cur):
        a.update(mode=target, down_streak=0)
    else:
        if a["down_streak"] == 0 or now - a["last_down"] >= MIN_SPACING:
            a["down_streak"] += 1
            a["last_down"] = now
        if a["down_streak"] >= EXIT_SAMPLES:
            a.update(mode=MODES[MODES.index(cur) - 1], down_streak=0)
    mode = a["mode"]
    reasons, warnings = adaptive_hard_reasons(m), []
    if mode != target:
        warnings.append(f"hysteresis: mode {mode}, signals say {target} ({a['down_streak']}/{EXIT_SAMPLES} good checks >= {MIN_SPACING}s apart)")
    if mode == "critical":
        reasons.append("mode critical: " + "; ".join(why or [f"recovering, {a['down_streak']}/{EXIT_SAMPLES} good checks"]))
    else:
        running = [w for w in m.get("heavy_workloads") or [] if not w["idle"]]
        n_running = len(running) if m.get("heavy_workloads") else int(any((m.get("heavy_procs") or {}).values()))
        cap = (m.get("lane_cap") or HEAVY_LANE_CAP) if mode == "normal" else 1
        if n_running >= cap:
            reasons.append(f"{n_running} heavy workload(s) running: {'heavy lanes full' if mode == 'normal' else 'one heavy task at a time in mode ' + mode} (cap {cap})")
        if mode == "high-pressure" and not critical:
            reasons.append("mode high-pressure admits only a task declared critical (check --critical)")
    backstop = growth is not None and growth > SWAP_BACKSTOP_MIB_MIN
    if backstop:
        warnings.append(f"swap-used growth {growth:.0f} MiB/min (smoothed) above {SWAP_BACKSTOP_MIB_MIN:.0f}: backstop report, does not affect admission")
    verdict = {"admit": not reasons, "mode": mode, "target_mode": target, "mode_signals": why, "reasons": reasons, "warnings": warnings,
               "concurrency_hint": concurrency_hint(mode, cores), "swap_growth_mib_min": growth, "backstop": backstop,
               "declared_critical": bool(critical)}
    return verdict, a


def enforce_choice(env=None):
    """'adaptive' only when the owner chose it (constant or own environment); any other value keeps the old rules."""
    value = (os.environ if env is None else env).get(ENFORCE_ENV) or ADMISSION_ENFORCE
    return "adaptive" if value == "adaptive" else "old"


def append_shadow_log(path, record, max_bytes=1024 * 1024):
    """One JSON line per heavy check next to the state file. Best effort: a log failure never changes a verdict."""
    try:
        p = pathlib.Path(path)
        p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if p.exists() and p.stat().st_size > max_bytes:
            os.replace(p, p.with_name(p.name + ".1"))
        fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")
    except OSError:
        pass


# ---- state -----------------------------------------------------------------------------------------------------------
def load_state(path):
    """(state, problem). A missing file is a clean start; unreadable, non-regular or malformed state is reported and latches heavy work."""
    latched = {"latched": True}
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return {}, None
    except OSError as exc:
        return latched, f"state unreadable: {exc.strerror or type(exc).__name__}"
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return latched, "state is not a regular file: treated as latched"
        raw = os.read(fd, MAX_STATE_BYTES + 1)
    except OSError as exc:
        return latched, f"state unreadable: {exc.strerror or type(exc).__name__}"
    finally:
        os.close(fd)
    if len(raw) > MAX_STATE_BYTES:
        return latched, "state corrupt: too large, treated as latched"
    try:
        d = json.loads(raw.decode("utf-8"))
        ok = (isinstance(d, dict) and isinstance(d.get("latched"), bool) and type(d.get("ok_streak")) is int and 0 <= d["ok_streak"] < EXIT_SAMPLES
              and isinstance(d.get("last_ok"), (int, float)) and not isinstance(d.get("last_ok"), bool) and math.isfinite(d["last_ok"])
              and isinstance(d.get("levels", []), list) and len(d.get("levels", [])) <= 8
              and all(type(x) is int and x in VALID_LEVELS for x in d.get("levels", [])))
    except (ValueError, UnicodeDecodeError, OverflowError):  # OverflowError: a JSON integer too large for float() in math.isfinite
        ok = False
    if not ok:
        return latched, "state corrupt: treated as latched"
    side = _load_p2(path)
    if side:
        d = dict(d, **side)      # the sidecar wins; a file written by the previous P2 layout (keys inside) still loads
    return d, None


@contextlib.contextmanager
def state_lock(path, wait=LOCK_WAIT, sleep=time.sleep):
    """Exclusive advisory lock so two concurrent checks cannot overwrite a fresh latch with a stale unlatched state."""
    p = pathlib.Path(path)
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(str(p.parent / (p.name + ".lock")), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        waited = 0.0
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if waited >= wait:
                    raise OSError("state busy: another check holds the lock")
                sleep(0.1)
                waited += 0.1
        yield
    finally:
        os.close(fd)


P2_KEYS = ("p2_hist", "p2_last", "p2_first", "stock_ok")


def p2_path(path):
    """Where the P2 run lives: beside the latch file, never inside it. A checkout without P2 rewrites the latch file with its four keys on
    every check; if the run were stored there, every old caller's check would erase the recovery progress (observed 2026-11-19)."""
    p = pathlib.Path(path)
    return p.with_name(p.name + ".p2")


def _load_p2(path):
    try:
        fd = os.open(str(p2_path(path)), os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError:
        return {}
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return {}
        raw = os.read(fd, 4096 + 1)
        d = json.loads(raw.decode("utf-8")) if len(raw) <= 4096 else {}
    except (OSError, ValueError, UnicodeDecodeError, OverflowError):
        return {}
    finally:
        os.close(fd)
    return {k: d[k] for k in P2_KEYS if k in d} if isinstance(d, dict) else {}


def _write_private(p, payload):
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".state-")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(payload, fh)
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def save_state(path, state):
    _write_private(pathlib.Path(path), {k: state[k] for k in ("latched", "ok_streak", "last_ok", "levels") if k in state})
    if any(k in state for k in P2_KEYS):
        _write_private(p2_path(path), {k: state[k] for k in P2_KEYS if k in state})


def astate_path(path):
    """The adaptive sub-state lives beside the latch file, never inside it: a checkout without this layer rewrites the latch file with
    its own keys on every check (the same lesson as the P2 sidecar), which would erase it."""
    p = pathlib.Path(path)
    return p.with_name(p.name + ".adaptive")


def load_astate(path):
    """(adaptive state, problem). Missing = clean start. Unreadable or malformed = a fresh state plus a problem, which refuses that check."""
    try:
        fd = os.open(str(astate_path(path)), os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return new_astate(), None
    except OSError as exc:
        return new_astate(), f"adaptive state unreadable: {exc.strerror or type(exc).__name__}"
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return new_astate(), "adaptive state is not a regular file"
        raw = os.read(fd, MAX_STATE_BYTES + 1)
        d = json.loads(raw.decode("utf-8")) if len(raw) <= MAX_STATE_BYTES else None
    except (OSError, ValueError, UnicodeDecodeError, OverflowError):
        d = None
    finally:
        os.close(fd)
    return (d, None) if valid_astate(d) else (new_astate(), "adaptive state corrupt: reset")


def save_astate(path, a):
    _write_private(astate_path(path), a)


# ---- disk gate composition -------------------------------------------------------------------------------------------
def disk_gate(weight, run=subprocess.run, job=None):
    """Ask the EXISTING SPE-109 gate. Anything other than rc 0 refuses. Returns (admit, message).

    `job` (ADR 0017 revision 20) is ["--class", NAME, "--", COMMAND...]: the disk gate itself proves the class from the command and
    applies the host profile's disk floor; this gate only forwards it. The swap-growth floor below is deliberately NOT lowered."""
    try:
        r = run([sys.executable, str(HERE / "disk-admission.py"), "check", "--weight", weight, *(job or [])],
                capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"disk gate unavailable: {type(exc).__name__}"
    msg = (r.stdout or r.stderr or "").strip().splitlines()
    return r.returncode == 0, (msg[0] if msg else f"disk gate rc={r.returncode}")[:200]


def read_owned(state_path):
    """Admitted reservations as {"label","pid","members","mem_bytes","class"}, read-only and never raising. They live next to this
    tool's state dir (`<cache>/admission/reservations`); an unreadable or absent directory means none are known, which only makes
    a running tree look unmanaged (the veto at cap 1 is the same either way)."""
    try:
        from importlib.util import module_from_spec, spec_from_file_location
        spec = spec_from_file_location("disk_admission_readonly", HERE / "disk-admission.py")
        disk = module_from_spec(spec)
        spec.loader.exec_module(disk)
        directory = pathlib.Path(state_path).parent.parent / "admission" / "reservations"
        owned = []
        for path in sorted(directory.glob("*.json")):
            try:
                rec = disk._read_reservation(path)
            except (OSError, ValueError):
                continue
            owned.append({"label": rec["label"], "pid": rec["pid"], "class": rec.get("class"), "mem_bytes": rec.get("mem_bytes"),
                          "members": [x["pid"] for x in (rec.get("workload") or {}).get("members", [])]})
        return owned
    except Exception:
        return []


def read_lane_cap():
    """The most heavy lanes any disk tier allows, from disk-admission.py's heavy_lane_cap(); HEAVY_LANE_CAP on any failure. This gate
    cannot see the tier, so it applies the widest cap and leaves the tier's own (lower) cap to the disk gate, which is authoritative.
    A failed load can only make this stricter than the disk gate, never looser."""
    try:
        from importlib.util import module_from_spec, spec_from_file_location
        spec = spec_from_file_location("disk_admission_readonly", HERE / "disk-admission.py")
        disk = module_from_spec(spec)
        spec.loader.exec_module(disk)
        cap = max(disk.heavy_lane_cap(tier) for tier in disk.HEAVY_LANES)
        return cap if type(cap) is int and cap >= 1 else HEAVY_LANE_CAP
    except Exception:
        return HEAVY_LANE_CAP


# ---- CLI -------------------------------------------------------------------------------------------------------------
def assess(weight, window, state_path, memory_only, deps, critical=False, job=None):
    s1 = deps["sample"]()
    deps["sleep"](window)
    s2 = deps["sample"]()
    m = derive(s1, s2)
    if weight == "heavy":
        m["owned"] = deps["owned"](state_path) if deps.get("owned") else read_owned(state_path)
        m["lane_cap"] = deps["lane_cap"]() if deps.get("lane_cap") else read_lane_cap()
        m["sched_lag_ms"] = deps["probe"]() if deps.get("probe") else None
        try:
            with deps["lock"](state_path):
                state, problem = load_state(state_path)
                verdict, new_state = decide(weight, m, state, deps["now"]())
                astate, aproblem = load_astate(state_path)
                shadow, new_astate_ = adaptive_decide(
                    m, [(s1.get("time"), s1.get("pressure_level")), (s2.get("time"), s2.get("pressure_level"))],
                    astate, deps["now"](), critical, s2.get("cpus"))
                for bad in (problem, aproblem):
                    if bad:
                        shadow["admit"] = False
                        shadow["reasons"] = shadow["reasons"] + [bad]
                if problem:
                    verdict["admit"] = False
                    verdict["reasons"] = verdict["reasons"] + [problem]
                try:
                    save_state(state_path, new_state)
                    save_astate(state_path, new_astate_)
                except OSError as exc:   # a refusal that cannot be remembered must not become an admission
                    verdict["admit"] = False
                    verdict["reasons"] = verdict["reasons"] + [f"state unwritable ({exc.strerror or type(exc).__name__}): heavy work fails closed"]
                    shadow["admit"] = False
                    shadow["reasons"] = shadow["reasons"] + ["state unwritable: heavy work fails closed"]
        except OSError as exc:
            verdict, _ = decide(weight, m, {"latched": True}, deps["now"]())
            verdict["admit"] = False
            verdict["reasons"] = verdict["reasons"] + [f"{exc}: heavy work fails closed"]
            shadow = {"admit": False, "mode": None, "target_mode": None, "mode_signals": [], "reasons": [f"{exc}: heavy work fails closed"],
                      "warnings": [], "concurrency_hint": None, "swap_growth_mib_min": None, "declared_critical": bool(critical)}
        verdict["policy"] = enforce_choice(deps.get("env"))
        verdict["old"] = {"admit": verdict["admit"], "reasons": list(verdict["reasons"])}
        if verdict["policy"] == "adaptive":   # the adaptive rules decide; the disk gate below still has the last word
            verdict["admit"], verdict["reasons"] = shadow["admit"], list(shadow["reasons"])
            verdict["warnings"] = verdict.get("warnings", []) + list(shadow["warnings"])
        verdict["adaptive"] = dict(shadow, shadow=verdict["policy"] == "old")
    else:
        verdict, _ = decide(weight, m, None, deps["now"]())
    verdict["idle_orphans"] = [{k: r.get(k) for k in ("pid", "comm", "age_s", "cwd")} for r in m.get("idle_procs") or []]
    verdict["memory"] = {k: m[k] for k in ("pressure_level", "swap_io_mib_s", "compressor_ratio", "load_per_core", "disk_free")}
    verdict["memory"]["sched_lag_ms"] = m.get("sched_lag_ms")
    verdict["memory"]["swap_used_fraction"] = (m["swap"]["used"] / m["swap"]["total"]) if m.get("swap") and m["swap"]["total"] else None
    if not memory_only and weight:
        ok, msg = deps["disk"](weight, job=job) if job else deps["disk"](weight)
        verdict["disk_gate"] = {"admit": ok, "message": msg}
        if not ok:
            verdict["admit"] = False
            verdict["reasons"] = verdict["reasons"] + [f"disk gate: {msg}"]
    if weight == "heavy":   # the record carries the final outcome of whichever rules decided, after the disk gate
        (deps.get("shadow_log") or append_shadow_log)(pathlib.Path(state_path).parent / "shadow.jsonl", {
            "ts": deps["now"](), "policy": verdict["policy"], "admit": verdict["admit"], "old": verdict["old"],
            "adaptive": {k: verdict["adaptive"].get(k) for k in ("admit", "mode", "target_mode", "mode_signals", "reasons", "swap_growth_mib_min", "declared_critical")},
            "disk_gate_admit": (verdict.get("disk_gate") or {}).get("admit"), "memory": verdict["memory"]})
    return verdict


def main(argv=None, deps=None):
    d = {"sample": take_sample, "sleep": time.sleep, "now": time.time, "disk": disk_gate, "lock": state_lock, "probe": sched_lag_probe}
    d.update(deps or {})
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--weight", required=True, choices=("heavy", "light"))
    c.add_argument("--memory-only", action="store_true")
    c.add_argument("--critical", action="store_true", help="declare this task critical (the only heavy task admitted in mode high-pressure)")
    c.add_argument("--class", dest="workload_class", help="heavy only: forwarded to the disk gate with the command after -- (its reduced disk floor needs that proof)")
    c.add_argument("job", nargs=argparse.REMAINDER, help="-- COMMAND [ARG...] for --class")
    s = sub.add_parser("status")
    for p in (c, s):
        p.add_argument("--json", action="store_true")
        p.add_argument("--window", type=float, default=10.0)
        p.add_argument("--state", default=str(DEFAULT_STATE))
    a = ap.parse_args(argv)
    window = min(max(a.window, 1.0), 120.0) if math.isfinite(a.window) else 10.0
    if a.cmd == "status":
        v = assess("light", window, a.state, True, d)  # status never writes heavy state or asks the disk gate
        v.pop("admit")
        v["weight"] = None
    else:
        job = None
        if a.workload_class or a.job:
            if not a.workload_class or a.weight != "heavy" or a.job[:1] != ["--"] or len(a.job) < 2:
                print("REFUSE invalid-request: --class is for --weight heavy and needs -- COMMAND after the options")
                return REFUSE_RC
            job = ["--class", a.workload_class, *a.job]
        v = assess(a.weight, window, a.state, a.memory_only, d, critical=a.critical, job=job)
    if a.json:
        print(json.dumps(v, indent=1))
    else:
        m = v["memory"]
        head = ("ADMIT" if v.get("admit") else "REFUSE") if a.cmd == "check" else "STATUS"
        print(f"{head} {v.get('weight') or ''} | pressure={m['pressure_level']} swapIO={m['swap_io_mib_s'] if m['swap_io_mib_s'] is None else round(m['swap_io_mib_s'], 1)}MiB/s "
              f"compressor={'?' if m['compressor_ratio'] is None else format(m['compressor_ratio'], '.0%')} load/core={'?' if m['load_per_core'] is None else round(m['load_per_core'], 1)}")
        for r in v.get("reasons", []):
            print("  reason:", r)
        for w in v.get("warnings", []):
            print("  note:", w)
        ad = v.get("adaptive")
        if ad:
            print(f"  {'shadow' if ad['shadow'] else 'enforced'} adaptive: {'ADMIT' if ad['admit'] else 'REFUSE'} mode={ad['mode']} (decides: {v['policy']})")
            for r in ad["reasons"] if ad["shadow"] else []:
                print("    adaptive reason:", r)
            if ad.get("concurrency_hint"):
                print("    concurrency_hint:", json.dumps(ad["concurrency_hint"], sort_keys=True))
    return 0 if a.cmd == "status" or v["admit"] else REFUSE_RC


if __name__ == "__main__":
    sys.exit(main())
