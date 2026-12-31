#!/usr/bin/env python3
"""owner-config-rollout: apply a reviewed change set to the owner's merge-trust configuration (SPE-593).

The files this edits (the local-first CI trust files and the runner allowlist) are the owner's: a session must not write them and the
host classifier will not let one. This is the same sanctioned shape as hook-rollout.py and install-owner-merge-runner.sh: a reviewed
repository script plus a reviewed change set, a dry-run diff, one explicit apply by the operator, a backup with a receipt, and an
exact rollback.

  plan      print the exact change per file and the sha256 locks `apply` needs; writes nothing
  apply     back up every touched file, then write the validated result; needs --expect-sha NAME=SHA256 for each touched file
  verify    re-plan against the live files: nothing left to change (idempotent) and every file still validates
  rollback  restore the files saved by `apply` from its receipt, byte for byte
  files     report whether each required private file exists, is non-empty and is private; never reads or creates one

Scope is deliberately narrow: only the operations below, exact OWNER/NAME repositories (no wildcard), no way to add a
standing_admin_target, `standing_normal_targets` only as exact refs on a new local-first entry (SPE-599; the normal merge, never --admin), only `local_equivalent_ci: true` as a flag, and nothing that looks like a secret. The result is validated with
the gate's own `load_local_first` and the runner's own allowlist loader before anything is written.
"""
import argparse
import hashlib
import importlib.util
import json
import os
import pathlib
import re
import shutil
import sys
import tempfile
import time

HERE = pathlib.Path(__file__).resolve().parent
FILE_NAMES = {"local_first": "local-first-ci.json", "local_first_es": "local-first-ci-engineering-supervisor.json"}
ENTRY_KEYS = {"checks", "env", "max_age_hours", "pinned_paths", "not_covered", "standing_normal_targets"}   # no standing_admin_targets, no public_ok, no controlled_*
MAX_STANDING_TARGETS = 3
ADD_LIST_KEYS = {"allowlist": {"required_local_checks"}, "local_first": {"not_covered"}, "local_first_es": {"not_covered"}}
REMOVE_LIST_KEYS = {"standing_admin_targets", "standing_normal_targets", "pinned_paths"}   # only as one exact value, from a local-first entry
REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*")
SECRETISH = re.compile(r"(ghp_|gho_|github_pat_|AKIA[0-9A-Z]{8}|-----BEGIN|sk-[A-Za-z0-9]{16}|xox[baprs]-|(?i:(password|passwd|secret|token|apikey|api_key)\s*[=:]\s*\S))")


class RolloutError(Exception):
    pass


def load_module(name, rel):
    spec = importlib.util.spec_from_file_location(name, HERE / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read_json(path):
    try:
        raw = pathlib.Path(path).read_bytes()
        return raw, json.loads(raw)
    except (OSError, ValueError) as exc:
        raise RolloutError(f"cannot read {path}: {exc}")


def canonical(obj):
    return (json.dumps(obj, indent=1, ensure_ascii=False) + "\n").encode("utf-8")


CONTROL = re.compile(r"[\x00-\x1f\x7f\u2028\u2029\u202a-\u202e\u2066-\u2069]")   # nothing that could disguise what the plan prints


def check_text(value, where):
    """No secret-looking string and no control or bidi character may enter a trust file."""
    if isinstance(value, str):
        if CONTROL.search(value):
            raise RolloutError(f"{where}: a value contains a control character; refused")
        if SECRETISH.search(value):
            raise RolloutError(f"{where}: a value looks like a secret; refused")
    elif isinstance(value, list):
        for v in value:
            check_text(v, where)
    elif isinstance(value, dict):
        for k, v in value.items():
            check_text(k, where)
            check_text(v, where)


def find_repo(repos, repo):
    hits = [k for k in repos if k.lower() == repo.lower()]
    return hits[0] if hits else None


def need_str(op, key):
    if not isinstance(op.get(key), str) or not op[key]:
        raise RolloutError(f"operation {op.get('op')!r} needs a string {key!r}")
    return op[key]


def check_repo_name(repo):
    if not REPO_RE.fullmatch(repo) or "*" in repo or "?" in repo:
        raise RolloutError(f"repository {repo!r} must be an exact OWNER/NAME (no wildcard)")


def apply_op(state, op):
    """Apply one operation to the in-memory documents. Returns a one-line description, or None when it changed nothing."""
    kind = need_str(op, "op")
    name = need_str(op, "file")
    if name not in state:
        raise RolloutError(f"operation {kind!r}: unknown file alias {name!r}")
    doc = state[name]["doc"]
    repo = need_str(op, "repo")
    check_repo_name(repo)
    repos = doc.get("repos")
    if not isinstance(repos, dict):
        raise RolloutError(f"{name}: no repos object")
    key = find_repo(repos, repo)
    if kind == "add_repo":
        entry = op.get("entry")
        if name == "allowlist" or not isinstance(entry, dict) or set(entry) - ENTRY_KEYS:
            raise RolloutError(f"add_repo {repo}: entry keys must be within {sorted(ENTRY_KEYS)} (no public_ok, no controlled_*)")
        check_text(entry, f"add_repo {repo}")
        targets = entry.get("standing_normal_targets")
        if "standing_normal_targets" in entry:
            gate = load_module("owner_merge_gate_for_targets", "owner-merge-gate.py")   # the gate's own ref rules, so nothing valid here is refused there
            if (name != "local_first" or not isinstance(targets, list) or not 0 < len(targets) <= MAX_STANDING_TARGETS
                    or len(set(targets)) != len(targets)
                    or not all(isinstance(t, str) and gate.VERSION_REF_RE.fullmatch(t) and ".." not in t and not t.endswith("/")
                               and not gate.bad_ref_parts(t) for t in targets)):
                raise RolloutError(f"add_repo {repo}: standing_normal_targets must be 1-{MAX_STANDING_TARGETS} unique exact git refs "
                                   "(the gate's ref rules, no glob) and only in the local_first file")
        if key is not None:
            if repos[key] == entry:
                return None
            raise RolloutError(f"add_repo {repo}: a different entry already exists; refusing to overwrite")
        repos[repo] = entry
        return f"add repo entry {repo}: " + json.dumps(entry, ensure_ascii=True, sort_keys=True)
    if key is None:
        raise RolloutError(f"{kind} {repo}: the repository has no entry in {name}")
    entry = repos[key]
    if not isinstance(entry, dict):
        raise RolloutError(f"{name}: entry for {repo} is malformed")
    if kind == "add_check":
        check = op.get("check")
        if name == "allowlist" or not isinstance(check, dict) or set(check) != {"name", "argv"}:
            raise RolloutError(f"add_check {repo}: check must be exactly {{name, argv}} in a local-first file")
        check_text(check, f"add_check {repo}")
        existing = [c for c in entry.get("checks", []) if isinstance(c, dict) and c.get("name") == check["name"]]
        if existing:
            if existing[0].get("argv") == check["argv"]:
                return None
            raise RolloutError(f"add_check {repo}: check {check['name']!r} exists with a different argv; refusing to change it")
        entry.setdefault("checks", []).append(check)
        return f"add check to {repo}: " + json.dumps(check, ensure_ascii=True)
    if kind == "replace_check":
        # The one way to change an existing check: same name, and only from the exact argv the owner reviewed (SPE-596).
        check, old_argv = op.get("check"), op.get("old_argv")
        if name == "allowlist" or not isinstance(check, dict) or set(check) != {"name", "argv"} \
                or not isinstance(old_argv, list) or not old_argv or not all(isinstance(a, str) for a in old_argv):
            raise RolloutError(f"replace_check {repo}: needs a local-first file, a check {{name, argv}} and the exact old_argv")
        check_text(check, f"replace_check {repo}")
        check_text(old_argv, f"replace_check {repo}")
        existing = [c for c in entry.get("checks", []) if isinstance(c, dict) and c.get("name") == check["name"]]
        if not existing:
            raise RolloutError(f"replace_check {repo}: no check named {check['name']!r}")
        if existing[0].get("argv") == check["argv"]:
            return None
        if existing[0].get("argv") != old_argv:
            raise RolloutError(f"replace_check {repo}: check {check['name']!r} no longer has the argv this change was reviewed against; refusing")
        existing[0]["argv"] = check["argv"]
        return f"replace check in {repo}: " + json.dumps({"name": check["name"], "old_argv": old_argv, "argv": check["argv"]}, ensure_ascii=True)
    if kind in ("add_list_items", "remove_list_item"):
        lkey = need_str(op, "key")
        if kind == "add_list_items":
            if lkey not in ADD_LIST_KEYS.get(name, set()):
                raise RolloutError(f"add_list_items: key {lkey!r} is not allowed in {name}")
            values = op.get("values")
            if not isinstance(values, list) or not values or not all(isinstance(v, str) and v.strip() == v and v for v in values):
                raise RolloutError("add_list_items needs a non-empty list of strings")
            check_text(values, f"add_list_items {repo}")
            current = entry.setdefault(lkey, [])
            if not isinstance(current, list):
                raise RolloutError(f"{repo}.{lkey} is not a list")
            fresh = [v for v in values if v not in current]
            if not fresh:
                return None
            current.extend(fresh)
            return f"add {fresh} to {repo}.{lkey}"
        if lkey not in REMOVE_LIST_KEYS or name == "allowlist":
            raise RolloutError(f"remove_list_item: only {sorted(REMOVE_LIST_KEYS)} may be removed, from a local-first file")
        value = need_str(op, "value")
        check_text(value, f"remove_list_item {repo}")
        if "*" in value or "?" in value:
            raise RolloutError("remove_list_item: the value must be one exact entry (no glob), so a removal is never broader than reviewed")
        current = entry.get(lkey)
        if not isinstance(current, list) or value not in current:
            return None
        current.remove(value)
        if not current:
            del entry[lkey]
        return f"remove {value!r} from {repo}.{lkey}"
    if kind == "set_flag":
        if name != "allowlist" or op.get("key") != "local_equivalent_ci" or op.get("value") is not True:
            raise RolloutError("set_flag: only allowlist local_equivalent_ci=true is allowed")
        if entry.get("local_equivalent_ci") is True:
            return None
        entry["local_equivalent_ci"] = True
        return f"set {repo}.local_equivalent_ci = true"
    raise RolloutError(f"unknown operation {kind!r}")


def locations(args):
    base = pathlib.Path(os.path.expanduser(args.local_dir))
    paths = {n: base / f for n, f in FILE_NAMES.items()}
    paths["allowlist"] = pathlib.Path(os.path.expanduser(args.allowlist))
    return paths


def load_changes(path):
    _, changes = read_json(path)
    if not isinstance(changes, dict) or changes.get("schema") != 1 or not isinstance(changes.get("ops"), list) or not changes["ops"] \
            or not isinstance(changes.get("decision"), str) or not changes["decision"]:
        raise RolloutError("change set must be {schema: 1, decision: <record id>, ops: [..]}")
    return changes


def plan_changes(changes, paths):
    """(per-file result, descriptions). Nothing is written. Raises RolloutError on anything invalid."""
    touched = {op.get("file") for op in changes["ops"] if isinstance(op, dict)}
    state = {}
    for name in sorted(n for n in touched if n in paths):
        raw, doc = read_json(paths[name])
        state[name] = {"raw": raw, "doc": doc, "before_sha": sha(raw)}
    for op in changes["ops"]:
        if not isinstance(op, dict):
            raise RolloutError("every operation must be an object")
    lines = []
    for op in changes["ops"]:
        desc = apply_op(state, op)
        lines.append((op["file"], desc or "no change (already applied)"))
    result = {}
    for name, st in state.items():
        out = canonical(st["doc"])
        # An unchanged file keeps its exact bytes: only rewrite when the parsed content differs.
        st["out"] = st["raw"] if json.loads(st["raw"]) == st["doc"] else out
        st["after_sha"] = sha(st["out"])
        result[name] = st
    validate(result, changes)
    return result, lines


def validate(result, changes):
    """The real loaders judge the result before anything is written."""
    gate = load_module("owner_merge_gate_for_rollout", "owner-merge-gate.py")
    runner = load_module("owner_merge_runner_for_rollout", "owner-merge-runner.py")
    for name, st in result.items():
        if name in FILE_NAMES:
            try:
                gate.load_local_first(json.loads(st["out"]))
            except ValueError as exc:
                raise RolloutError(f"{name} would not validate: {exc}")
    if "allowlist" in result:
        with tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir())) as tmp:   # the loader refuses symlinked ancestors
            os.chmod(tmp, 0o700)
            probe = pathlib.Path(tmp) / "allowlist.json"
            probe.write_bytes(result["allowlist"]["out"])
            os.chmod(probe, 0o600)
            try:
                allow = runner.load_allowlist(str(probe))
                for repo in sorted({op["repo"] for op in changes["ops"] if op.get("file") == "allowlist"}):
                    runner.repo_config(allow, repo)
            except runner.Refused as exc:
                raise RolloutError(f"allowlist would not validate: {'; '.join(exc.reasons)}")


def show_plan(result, lines, out=None):
    out = out or sys.stdout
    for name, desc in lines:
        print(f"  [{name}] {desc}", file=out)
    for name, st in sorted(result.items()):
        state = "CHANGES" if st["after_sha"] != st["before_sha"] else "unchanged"
        print(f"{name}: {state}  before={st['before_sha']}  after={st['after_sha']}", file=out)
    print("lock: " + " ".join(f"--expect-sha {n}={st['before_sha']} --expect-after {n}={st['after_sha']}"
                              for n, st in sorted(result.items()) if st["after_sha"] != st["before_sha"]), file=out)


def write_private(path, data):
    path = pathlib.Path(path)
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def cmd_plan(args):
    result, lines = plan_changes(load_changes(args.changes), locations(args))
    show_plan(result, lines)
    return 0


def parse_locks(values):
    locks = {}
    for v in values or ():
        name, _, digest = v.partition("=")
        if not re.fullmatch(r"[0-9a-f]{64}", digest) or not name:
            raise RolloutError("--expect-sha must be NAME=<64 hex>")
        locks[name] = digest
    return locks


def cmd_apply(args):
    changes = load_changes(args.changes)
    paths = locations(args)
    result, lines = plan_changes(changes, paths)
    changing = {n: st for n, st in result.items() if st["after_sha"] != st["before_sha"]}
    if not changing:
        print("nothing to apply: every operation is already in place")
        return 0
    locks, afters = parse_locks(args.expect_sha), parse_locks(args.expect_after)
    for name, st in changing.items():
        if locks.get(name) != st["before_sha"]:
            raise RolloutError(f"{name}: --expect-sha {name}=<sha> must equal the live file's sha256 {st['before_sha']} (run plan)")
        if afters.get(name) != st["after_sha"]:
            raise RolloutError(f"{name}: --expect-after {name}=<sha> must equal the sha256 of the result you approved {st['after_sha']} "
                               "(the change set or the loaders changed since the plan)")
    backup = pathlib.Path(os.path.expanduser(args.backup_dir))
    backup.mkdir(parents=True, exist_ok=True)
    os.chmod(backup, 0o700)
    stamp = str(time.time_ns())
    receipt = {"schema": 1, "decision": changes["decision"], "stamp": stamp, "files": {}}
    for name, st in changing.items():
        saved = backup / f"{paths[name].name}.pre-owner-config.{stamp}"
        write_private(saved, st["raw"])
        receipt["files"][name] = {"path": str(paths[name]), "backup": str(saved), "sha_before": st["before_sha"], "sha_after": st["after_sha"]}
    receipt_path = backup / f"owner-config.receipt.{stamp}.json"
    write_private(receipt_path, canonical(receipt))   # written first: a crash mid-apply is still restorable
    for name, st in changing.items():
        write_private(paths[name], st["out"])
    show_plan(result, lines)
    print(f"applied. receipt: {receipt_path}")
    print(f"rollback: python3 {pathlib.Path(__file__).name} rollback --receipt {receipt_path}")
    return 0


def cmd_verify(args):
    changes = load_changes(args.changes)
    result, lines = plan_changes(changes, locations(args))
    pending = [n for n, st in result.items() if st["after_sha"] != st["before_sha"]]
    show_plan(result, lines)
    if pending:
        print(f"verify FAILED: still to apply for {pending}")
        return 1
    print("verify OK: every operation is in place and every file validates")
    return 0


def cmd_rollback(args):
    paths = locations(args)
    backup_root = pathlib.Path(os.path.expanduser(args.backup_dir)).resolve()
    receipt_path = pathlib.Path(os.path.expanduser(args.receipt))
    if receipt_path.is_symlink() or not receipt_path.is_file() or receipt_path.stat().st_uid != os.getuid():
        raise RolloutError("the receipt must be a regular file you own (not a symlink)")
    _, receipt = read_json(receipt_path)
    if not isinstance(receipt, dict) or receipt.get("schema") != 1 or not isinstance(receipt.get("files"), dict):
        raise RolloutError("not an owner-config receipt")
    plan = []
    for name, rec in receipt["files"].items():
        # The receipt only names a file; where it goes is decided here, never by the receipt.
        if name not in paths or pathlib.Path(rec.get("path", "")) != paths[name]:
            raise RolloutError(f"{name}: the receipt names {rec.get('path')!r}, not this tool's {paths.get(name)}; refusing")
        saved_path = pathlib.Path(rec["backup"])
        if saved_path.is_symlink() or not saved_path.is_file() or saved_path.stat().st_uid != os.getuid() \
                or backup_root not in saved_path.resolve().parents:
            raise RolloutError(f"{name}: the backup must be a regular file you own inside {backup_root}")
        live = paths[name].read_bytes() if paths[name].exists() else b""
        saved = saved_path.read_bytes()
        if sha(saved) != rec["sha_before"]:
            raise RolloutError(f"{name}: the backup no longer matches the receipt; refusing")
        if sha(live) != rec["sha_after"] and sha(live) != rec["sha_before"]:
            raise RolloutError(f"{name}: the live file changed after the apply (sha {sha(live)}); refusing to overwrite it")
        plan.append((name, paths[name], saved))
    restored = {name: {"doc": json.loads(saved), "out": saved} for name, _, saved in plan}
    validate(restored, {"ops": []})   # the bytes about to be restored must still pass the same loaders
    for name, path, saved in plan:
        write_private(path, saved)
        print(f"restored {path} (sha {sha(saved)})")
    return 0


def cmd_files(args):
    changes = load_changes(args.changes)
    missing = 0
    for item in changes.get("require_private_files", []):
        path = pathlib.Path(os.path.expanduser(item["path"]))
        problems = []
        try:
            st = path.stat()
            if st.st_size == 0:
                problems.append("empty")
            if st.st_mode & 0o077:
                problems.append("readable by group/others (chmod 600)")
            if st.st_uid != os.getuid():
                problems.append("not owned by you")
        except OSError:
            problems.append("missing")
        status = "OK" if not problems else "NOT OK: " + ", ".join(problems)
        print(f"{path}: {status}")
        if problems:
            missing += 1
            print(f"  purpose: {item.get('purpose', '')}")
            print(f"  fix: {item.get('instructions', '')}")
    return 1 if missing else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--changes", default=str(HERE.parent / "profiles/owner-config/20261228-merge-gate-reform.json"))
    ap.add_argument("--local-dir", default="~/.config/coding-agent-environment/local")
    ap.add_argument("--allowlist", default="~/.claude/owner-merge-runner-allowlist.json")
    ap.add_argument("--backup-dir", default="~/.claude/backups/owner-config-rollout")
    ap.add_argument("--receipt")
    ap.add_argument("--expect-sha", action="append")
    ap.add_argument("--expect-after", action="append")
    ap.add_argument("command", choices=("plan", "apply", "verify", "rollback", "files"))
    args = ap.parse_args(argv)
    try:
        if args.command == "rollback" and not args.receipt:
            raise RolloutError("rollback needs --receipt")
        return {"plan": cmd_plan, "apply": cmd_apply, "verify": cmd_verify, "rollback": cmd_rollback, "files": cmd_files}[args.command](args)
    except RolloutError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
