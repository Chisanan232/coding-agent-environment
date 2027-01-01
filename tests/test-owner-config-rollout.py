#!/usr/bin/env python3
"""SPE-593: owner-config-rollout plans, applies, verifies and rolls back owner trust-config changes, and refuses anything wider."""
import contextlib
import copy
import importlib.util
import io
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("ocr", ROOT / "scripts/owner-config-rollout.py")
ocr = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ocr)
SHIPPED = ROOT / "profiles/owner-config/20261228-merge-gate-reform.json"

ES_TARGETS = ["mvp-1.0/HORO-2550/fix/management_report_pipeline", "mvp-1.0/HORO-2549/feat/jira_cohort_upgrade"]


def local_first():
    chk = lambda n: {"name": n, "argv": ["python3", "-c", "pass"]}
    return {"schema": 1, "repos": {
        "horonomy/fornax-cloud": {"checks": [chk("frontend-lint")], "max_age_hours": 24, "pinned_paths": [".github/workflows/**"], "not_covered": ["x"]},
        "horonomy/fornax-core": {"checks": [chk("fmt")], "max_age_hours": 24, "pinned_paths": ["Cargo.toml"], "not_covered": ["x"], "public_ok": True},
    }}


def supervisor():
    return {"schema": 1, "repos": {"Chisanan232/engineering-supervisor": {
        "checks": [{"name": "pytest", "argv": ["python3", "-c", "pass"]}], "max_age_hours": 24, "pinned_paths": [".gitleaksignore"],
        "not_covered": ["x"], "standing_admin_targets": list(ES_TARGETS)}}}


def allowlist():
    return {"repos": {
        "horonomy/fornax-cloud": {"required_checks": [], "reviewers": ["claude-independent-agent"], "require_server_side_protection": True,
                                  "protection_capability": "private-free-app-level", "local_equivalent_ci": True,
                                  "required_local_checks": ["frontend-lint"], "require_signed_evidence": False},
        "horonomy/fornax-core": {"required_checks": ["rust"], "reviewers": ["claude-independent-agent"], "require_server_side_protection": True,
                                 "accept_bypass_actors": True, "require_signed_evidence": False},
    }}


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        os.chmod(self.root, 0o700)
        self.local = self.root / "local"
        self.local.mkdir(mode=0o700)
        self.allow = self.root / "allowlist.json"
        self.backup = self.root / "backup"
        self.put(self.local / "local-first-ci.json", local_first())
        self.put(self.local / "local-first-ci-engineering-supervisor.json", supervisor())
        self.put(self.allow, allowlist())

    def put(self, path, doc):
        path.write_bytes(ocr.canonical(doc))
        os.chmod(path, 0o600)

    def changes(self, *ops, **extra):
        path = self.root / "changes.json"
        path.write_text(json.dumps({"schema": 1, "decision": "TEST-DECISION", "ops": list(ops), **extra}))
        return str(path)

    def run_cmd(self, command, changes=None, *extra):
        argv = ["--changes", changes or str(SHIPPED), "--local-dir", str(self.local), "--allowlist", str(self.allow),
                "--backup-dir", str(self.backup), *extra, command]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = ocr.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def snapshot(self):
        return {p.name: p.read_bytes() for p in [*self.local.glob("*.json"), self.allow]}

    def locks(self, out):
        line = [l for l in out.splitlines() if l.startswith("lock: ")][0]
        return line[len("lock: "):].split()   # flag/value pairs: --expect-sha N=S --expect-after N=A ...


class Shipped(Base):
    """The change set that ships in the repository, run against a copy of the current shape of the owner's files."""

    def test_plan_lists_every_listed_change_and_writes_nothing(self):
        before = self.snapshot()
        rc, out, _ = self.run_cmd("plan")
        self.assertEqual(rc, 0, out)
        for needle in ("add repo entry Lightning-Dust-Mite/agentic-preview-cloud: {", "add check to horonomy/fornax-cloud: {\"name\": \"backend\"",
                       "add check to horonomy/fornax-cloud: {\"name\": \"rust\"", "add check to horonomy/fornax-core: {\"name\": \"rust\"",
                       "set horonomy/fornax-core.local_equivalent_ci = true", "required_local_checks",
                       "remove 'mvp-1.0/HORO-2549/feat/jira_cohort_upgrade' from Chisanan232/engineering-supervisor.standing_admin_targets"):
            self.assertIn(needle, out)
        self.assertEqual(self.snapshot(), before)                    # a plan never writes

    def test_apply_makes_exactly_the_listed_changes_with_backup_and_receipt(self):
        before = self.snapshot()
        _, out, _ = self.run_cmd("plan")
        rc, out, err = self.run_cmd("apply", None, *sum([["--expect-sha", l] for l in ()], []))
        self.assertEqual(rc, 2, err)                                  # no locks: refused
        rc, out, err = self.run_cmd("apply", None, *self.locks(self.run_cmd("plan")[1]))
        self.assertEqual(rc, 0, err)
        lf = json.loads((self.local / "local-first-ci.json").read_text())["repos"]
        self.assertIn("Lightning-Dust-Mite/agentic-preview-cloud", lf)
        self.assertEqual([c["name"] for c in lf["horonomy/fornax-cloud"]["checks"]], ["frontend-lint", "backend", "rust"])
        self.assertEqual([c["name"] for c in lf["horonomy/fornax-core"]["checks"]], ["fmt", "rust"])
        es = json.loads((self.local / "local-first-ci-engineering-supervisor.json").read_text())["repos"]["Chisanan232/engineering-supervisor"]
        self.assertEqual(es["standing_admin_targets"], ES_TARGETS[:1])      # HORO-2550 kept
        al = json.loads(self.allow.read_text())["repos"]
        self.assertTrue(al["horonomy/fornax-core"]["local_equivalent_ci"])
        self.assertNotIn("required_local_checks", al["horonomy/fornax-core"])   # same-named local passes only; no by-set exemption
        self.assertEqual(al["horonomy/fornax-cloud"]["required_local_checks"], ["frontend-lint", "backend", "rust"])
        self.assertEqual(lf["horonomy/fornax-core"]["public_ok"], True)     # unrelated keys untouched
        for p in [*self.local.glob("*.json"), self.allow, *self.backup.iterdir()]:
            self.assertEqual(stat.S_IMODE(p.stat().st_mode) & 0o077, 0, p)   # private
        self.assertEqual(len(list(self.backup.glob("*.pre-owner-config.*"))), 3)
        self.assertEqual(len(list(self.backup.glob("owner-config.receipt.*.json"))), 1)
        self.assertNotEqual(self.snapshot(), before)

    def apply_all(self):
        return self.run_cmd("apply", None, *self.locks(self.run_cmd("plan")[1]))

    def test_apply_is_idempotent_and_verify_reports_it(self):
        self.assertEqual(self.apply_all()[0], 0)
        after = self.snapshot()
        rc, out, _ = self.run_cmd("apply")
        self.assertEqual((rc, "nothing to apply" in out), (0, True))
        self.assertEqual(self.snapshot(), after)                     # byte-stable
        rc, out, _ = self.run_cmd("verify")
        self.assertEqual(rc, 0, out)
        self.assertIn("verify OK", out)

    def test_apply_is_bound_to_the_approved_result_not_only_the_starting_file(self):
        before = self.snapshot()
        args = self.locks(self.run_cmd("plan")[1])
        for i in range(3, len(args), 4):                              # corrupt every after-sha lock
            n, _, d = args[i].partition("=")
            args[i] = n + "=" + ("0" if d[0] != "0" else "1") + d[1:]
        rc, _, err = self.run_cmd("apply", None, *args)
        self.assertEqual(rc, 2)
        self.assertIn("--expect-after", err)
        self.assertEqual(self.snapshot(), before)

    def test_the_plan_shows_the_commands_and_scope_that_will_be_trusted(self):
        _, out, _ = self.run_cmd("plan")
        self.assertIn('"docker", "build", "--tag", "preview-control:check", "."', out)       # complete, escaped entry
        self.assertIn('"pinned_paths": [', out)
        self.assertIn('"max_age_hours": 24', out)
        self.assertIn("cargo build --workspace && cargo test --workspace", out)
        self.assertIn('"npm-shrinkwrap.json"', out)

    def test_rollback_ignores_receipt_paths_and_refuses_foreign_or_linked_backups(self):
        self.assertEqual(self.apply_all()[0], 0)
        receipt = next(self.backup.glob("owner-config.receipt.*.json"))
        original = json.loads(receipt.read_text())
        victim = self.root / "victim.txt"
        victim.write_text("keep")
        forged = json.loads(json.dumps(original))
        forged["files"]["allowlist"]["path"] = str(victim)
        receipt.write_text(json.dumps(forged))
        rc, _, err = self.run_cmd("rollback", None, "--receipt", str(receipt))
        self.assertEqual(rc, 2)
        self.assertIn("not this tool's", err)
        self.assertEqual(victim.read_text(), "keep")
        outside = self.root / "outside-backup.json"                 # a backup outside --backup-dir
        outside.write_bytes(pathlib.Path(original["files"]["allowlist"]["backup"]).read_bytes())
        forged = json.loads(json.dumps(original))
        forged["files"]["allowlist"]["backup"] = str(outside)
        receipt.write_text(json.dumps(forged))
        rc, _, err = self.run_cmd("rollback", None, "--receipt", str(receipt))
        self.assertEqual(rc, 2)
        self.assertIn("inside", err)
        link = self.backup / "linked.json"                          # a symlinked backup inside it
        link.symlink_to(outside)
        forged["files"]["allowlist"]["backup"] = str(link)
        receipt.write_text(json.dumps(forged))
        rc, _, err = self.run_cmd("rollback", None, "--receipt", str(receipt))
        self.assertEqual(rc, 2)

    def test_verify_fails_before_apply(self):
        rc, out, _ = self.run_cmd("verify")
        self.assertEqual(rc, 1)
        self.assertIn("still to apply", out)

    def test_rollback_restores_every_file_byte_for_byte(self):
        before = self.snapshot()
        self.assertEqual(self.apply_all()[0], 0)
        receipt = next(self.backup.glob("owner-config.receipt.*.json"))
        rc, out, err = self.run_cmd("rollback", None, "--receipt", str(receipt))
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.snapshot(), before)

    def test_rollback_refuses_when_a_file_changed_after_the_apply(self):
        self.assertEqual(self.apply_all()[0], 0)
        receipt = next(self.backup.glob("owner-config.receipt.*.json"))
        doc = json.loads(self.allow.read_text())
        doc["repos"]["horonomy/fornax-core"]["reviewers"].append("someone-else")
        self.put(self.allow, doc)
        edited = self.allow.read_bytes()
        rc, _, err = self.run_cmd("rollback", None, "--receipt", str(receipt))
        self.assertEqual(rc, 2)
        self.assertIn("changed after the apply", err)
        self.assertEqual(self.allow.read_bytes(), edited)

    def test_apply_refuses_a_wrong_or_stale_lock_and_writes_nothing(self):
        before = self.snapshot()
        toks = self.locks(self.run_cmd("plan")[1])
        args = list(toks)
        for i in range(1, len(args), 4):                              # corrupt every before-sha lock
            n, _, d = args[i].partition("=")
            args[i] = n + "=" + ("0" if d[0] != "0" else "1") + d[1:]
        rc, _, err = self.run_cmd("apply", None, *args)
        self.assertEqual(rc, 2)
        self.assertIn("--expect-sha", err)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.backup.exists() and any(self.backup.iterdir()))

    def test_the_shipped_change_set_never_adds_admin_wildcards_or_secrets(self):
        ops = json.loads(SHIPPED.read_text())["ops"]
        text = json.dumps(ops)
        self.assertNotIn("standing_admin_targets", json.dumps([o for o in ops if o["op"] != "remove_list_item"]))
        self.assertNotIn("public_ok", text)
        for op in ops:
            self.assertNotIn("*", op["repo"])
        self.assertIsNone(ocr.SECRETISH.search(text))


class Refusals(Base):
    def refused(self, op, needle):
        before = self.snapshot()
        rc, out, err = self.run_cmd("plan", self.changes(op))
        self.assertEqual(rc, 2, (out, err))
        self.assertIn(needle, err)
        self.assertEqual(self.snapshot(), before)

    CHK = {"name": "x", "argv": ["python3", "-c", "pass"]}

    def test_wildcard_or_malformed_repositories_are_refused(self):
        for repo in ("horonomy/*", "*/fornax-core", "horonomy", "../x/y", "a/b/c"):
            self.refused({"op": "add_repo", "file": "local_first", "repo": repo, "entry": {"checks": [self.CHK]}}, "OWNER/NAME")

    def test_an_entry_can_never_carry_public_ok_or_controlled_paths(self):
        for key, value in (("public_ok", True), ("controlled_script_paths", ["x"])):
            self.refused({"op": "add_repo", "file": "local_first", "repo": "horonomy/new-repo", "entry": {"checks": [self.CHK], key: value}}, "entry keys")

    def test_standing_normal_targets_must_be_few_exact_refs_by_the_gates_own_rules(self):
        for bad in (["*"], ["release/*"], ["main", "main"], ["../main"], ["main/"], [], "main", ["a", "b", "c", "d"], ["a//b"], [""],
                    ["a/.b"], ["main."], ["x.lock"], ["a/./b"], ["m" * 201]):
            self.refused({"op": "add_repo", "file": "local_first", "repo": "horonomy/new-repo",
                          "entry": {"checks": [self.CHK], "standing_normal_targets": bad}}, "standing_normal_targets")

    def test_standing_admin_targets_are_never_accepted_and_normal_targets_never_in_the_allowlist(self):
        self.refused({"op": "add_repo", "file": "local_first", "repo": "horonomy/new-repo",
                      "entry": {"checks": [self.CHK], "standing_admin_targets": ["main"]}}, "entry keys")
        self.refused({"op": "add_repo", "file": "allowlist", "repo": "horonomy/new-repo",
                      "entry": {"checks": [self.CHK], "standing_normal_targets": ["main"]}}, "entry keys")

    def test_exact_standing_normal_targets_are_accepted_and_loaded_by_the_gate(self):
        op = {"op": "add_repo", "file": "local_first", "repo": "horonomy/new-repo",
              "entry": {"checks": [self.CHK], "max_age_hours": 24, "standing_normal_targets": ["main", "release/1.0"]}}
        rc, out, err = self.run_cmd("plan", self.changes(op))
        self.assertEqual(rc, 0, (out, err))
        self.assertIn('"standing_normal_targets": ["main", "release/1.0"]', out)
        gate = ocr.load_module("owner_merge_gate_loader_check", "owner-merge-gate.py")
        loaded = gate.load_local_first({"schema": 1, "repos": {"horonomy/new-repo": op["entry"]}})
        self.assertEqual(loaded["horonomy/new-repo"]["standing_normal_targets"], ("main", "release/1.0"))
        self.assertNotIn("standing_admin_targets", loaded["horonomy/new-repo"])

    def test_only_the_narrow_operations_are_accepted(self):
        self.refused({"op": "remove_list_item", "file": "local_first_es", "repo": "Chisanan232/engineering-supervisor", "key": "not_covered",
                      "value": "x"}, "only")
        self.refused({"op": "add_list_items", "file": "local_first", "repo": "horonomy/fornax-core", "key": "standing_admin_targets",
                      "values": ["main"]}, "not allowed")
        self.refused({"op": "set_flag", "file": "allowlist", "repo": "horonomy/fornax-core", "key": "accept_bypass_actors", "value": True}, "only")
        self.refused({"op": "set_flag", "file": "allowlist", "repo": "horonomy/fornax-core", "key": "local_equivalent_ci", "value": False}, "only")
        self.refused({"op": "wipe", "file": "local_first", "repo": "horonomy/fornax-core"}, "unknown operation")
        self.refused({"op": "add_repo", "file": "nowhere", "repo": "horonomy/x", "entry": {"checks": [self.CHK]}}, "unknown file")

    def test_control_and_bidi_characters_are_refused_so_the_plan_cannot_be_disguised(self):
        for bad in ("echo ok\n+ remove something", "echo \u202eok", "tab\there", "nul\x00"):
            self.refused({"op": "add_check", "file": "local_first", "repo": "horonomy/fornax-core",
                          "check": {"name": "sneaky", "argv": ["echo", bad]}}, "control character")

    def test_nothing_that_looks_like_a_secret_is_accepted(self):
        # Built at run time so the repository holds no secret-shaped literal (gitleaks).
        for bad in ("gh" + "p_" + "a1B2" * 9, "-----BEGIN " + "PRIVATE KEY-----", "tok" + "en=abc123def"):
            self.refused({"op": "add_check", "file": "local_first", "repo": "horonomy/fornax-core",
                          "check": {"name": "leak", "argv": ["echo", bad]}}, "looks like a secret")

    def test_existing_entries_and_checks_are_never_overwritten(self):
        self.refused({"op": "add_repo", "file": "local_first", "repo": "horonomy/fornax-core", "entry": {"checks": [self.CHK]}}, "different entry")
        self.refused({"op": "add_check", "file": "local_first", "repo": "horonomy/fornax-core",
                      "check": {"name": "fmt", "argv": ["python3", "-c", "raise SystemExit(0)"]}}, "different argv")
        self.refused({"op": "add_check", "file": "local_first", "repo": "horonomy/not-enrolled", "check": self.CHK}, "no entry")

    def test_a_result_the_real_loaders_reject_is_never_written(self):
        # a check the gate's loader refuses (empty argv) and an allowlist entry the runner's validator refuses (duplicate names)
        self.refused({"op": "add_check", "file": "local_first", "repo": "horonomy/fornax-core", "check": {"name": "bad", "argv": []}}, "would not validate")
        self.refused({"op": "add_list_items", "file": "allowlist", "repo": "horonomy/fornax-core", "key": "required_local_checks",
                      "values": ["dup", "dup"]}, "would not validate")

    def test_files_check_reports_without_reading_or_creating(self):
        missing = self.root / "private.txt"
        spec = [{"path": str(missing), "purpose": "p", "instructions": "restore it"}]
        path = self.changes({"op": "set_flag", "file": "allowlist", "repo": "horonomy/fornax-core", "key": "local_equivalent_ci", "value": True},
                            require_private_files=spec)
        rc, out, _ = self.run_cmd("files", path)
        self.assertEqual(rc, 1)
        self.assertIn("missing", out)
        self.assertFalse(missing.exists())                            # never created
        missing.write_text("SECRET-PATTERN-CONTENT\n")
        os.chmod(missing, 0o644)
        rc, out, _ = self.run_cmd("files", path)
        self.assertEqual(rc, 1)
        self.assertIn("readable by group/others", out)
        self.assertNotIn("SECRET-PATTERN-CONTENT", out)               # contents are never read or printed
        os.chmod(missing, 0o600)
        rc, out, _ = self.run_cmd("files", path)
        self.assertEqual(rc, 0)
        self.assertIn("OK", out)
        self.assertNotIn("SECRET-PATTERN-CONTENT", out)


OLD_BACKEND = ["bash", "-c", "cd backend && uv run --offline ruff format --check . && uv run --offline ruff check . && uv run --offline mypy src tests && uv run --offline pytest -q"]
NEW_BACKEND = ["bash", "-c", "cd backend && uv run --offline ruff format --check . && uv run --offline ruff check . && uv run --offline mypy src tests"]
BACKEND_SET = ROOT / "profiles/owner-config/20261228-fornax-cloud-backend-offline.json"


class ReplaceCheck(Base):
    """SPE-596: the one way to change an existing check is a same-name replace from the exact argv that was reviewed."""

    def setUp(self):
        super().setUp()
        doc = local_first()
        doc["repos"]["horonomy/fornax-cloud"]["checks"].append({"name": "backend", "argv": list(OLD_BACKEND)})
        self.put(self.local / "local-first-ci.json", doc)

    def op(self, **over):
        op = {"op": "replace_check", "file": "local_first", "repo": "horonomy/fornax-cloud", "old_argv": OLD_BACKEND,
              "check": {"name": "backend", "argv": NEW_BACKEND}}
        op.update(over)
        return op

    def backend_argv(self):
        repos = json.loads((self.local / "local-first-ci.json").read_text())["repos"]
        return [c["argv"] for c in repos["horonomy/fornax-cloud"]["checks"] if c["name"] == "backend"][0]

    def test_the_shipped_change_set_replaces_backend_with_the_static_checks_and_lists_pytest_as_uncovered(self):
        rc, out, err = self.run_cmd("plan", str(BACKEND_SET))
        self.assertEqual(rc, 0, err)
        self.assertIn("replace check in horonomy/fornax-cloud", out)
        rc, _, err = self.run_cmd("apply", str(BACKEND_SET), *self.locks(out))
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.backend_argv(), NEW_BACKEND)
        self.assertNotIn("pytest", " ".join(self.backend_argv()))
        entry = json.loads((self.local / "local-first-ci.json").read_text())["repos"]["horonomy/fornax-cloud"]
        self.assertTrue(any("NOT_VERIFIED" in n and "pytest" in n for n in entry["not_covered"]))
        rc, out, _ = self.run_cmd("verify", str(BACKEND_SET))                         # idempotent
        self.assertEqual(rc, 0, out)

    def test_it_refuses_unless_the_check_still_has_exactly_the_reviewed_argv(self):
        before = self.snapshot()
        drifted = self.changes(self.op(old_argv=["bash", "-c", "something else"]))
        rc, _, err = self.run_cmd("plan", drifted)
        self.assertEqual(rc, 2)
        self.assertIn("no longer has the argv", err)
        self.assertEqual(self.snapshot(), before)

    def test_it_only_replaces_an_existing_check_in_a_local_first_file_with_a_well_formed_new_one(self):
        for bad, needle in ((self.op(check={"name": "nope", "argv": NEW_BACKEND}), "no check named"),
                            (self.op(file="allowlist"), "needs a local-first file"),
                            (self.op(check={"name": "backend", "argv": NEW_BACKEND, "class": "x"}), "needs a local-first file"),
                            (self.op(old_argv=[]), "needs a local-first file"),
                            (self.op(check={"name": "backend", "argv": ["echo", "ok\nmore"]}), "control character"),
                            (self.op(repo="horonomy/not-enrolled"), "no entry")):
            rc, _, err = self.run_cmd("plan", self.changes(bad))
            self.assertEqual(rc, 2, bad)
            self.assertIn(needle, err)

    def test_a_replacement_the_gate_loader_rejects_is_never_written(self):
        before = self.snapshot()
        rc, _, err = self.run_cmd("plan", self.changes(self.op(check={"name": "backend", "argv": []})))
        self.assertEqual(rc, 2)
        self.assertEqual(self.snapshot(), before)


BUNDLE_SET = ROOT / "profiles/owner-config/20261228-owner-bundle-2.json"
CLOUD = "Lightning-Dust-Mite/agentic-preview-cloud"


class BundleTwo(Base):
    """SPE-597: one owner operation: backend static-only, the postgres test script unpinned for Cloud, the private pattern file checked."""

    def setUp(self):
        super().setUp()
        doc = local_first()
        doc["repos"]["horonomy/fornax-cloud"]["checks"].append({"name": "backend", "argv": list(OLD_BACKEND)})
        doc["repos"][CLOUD] = {"checks": [{"name": "postgres", "argv": ["node", "tests/postgres.js"]}], "max_age_hours": 24,
                               "pinned_paths": [".github/workflows/**", "tests/postgres.js", "Dockerfile"], "not_covered": ["x"]}
        self.put(self.local / "local-first-ci.json", doc)

    def entry(self, name):
        return json.loads((self.local / "local-first-ci.json").read_text())["repos"][name]

    def test_the_bundle_applies_exactly_its_three_changes_in_one_step_and_rolls_back(self):
        before = self.snapshot()
        rc, out, err = self.run_cmd("plan", str(BUNDLE_SET))
        self.assertEqual(rc, 0, err)
        rc, out, err = self.run_cmd("apply", str(BUNDLE_SET), *self.locks(out))
        self.assertEqual(rc, 0, err)
        self.assertEqual([c["argv"] for c in self.entry("horonomy/fornax-cloud")["checks"] if c["name"] == "backend"], [NEW_BACKEND])
        self.assertEqual(self.entry(CLOUD)["pinned_paths"], [".github/workflows/**", "Dockerfile"])     # only that one pin removed
        self.assertEqual(self.entry(CLOUD)["checks"], [{"name": "postgres", "argv": ["node", "tests/postgres.js"]}])
        self.assertTrue(any("tests/postgres.js" in n and "independent review" in n for n in self.entry(CLOUD)["not_covered"]))   # the caveat travels with the entry
        self.assertEqual(self.run_cmd("verify", str(BUNDLE_SET))[0], 0)
        receipt = next(self.backup.glob("owner-config.receipt.*.json"))
        self.assertEqual(self.run_cmd("rollback", None, "--receipt", str(receipt))[0], 0)
        self.assertEqual(self.snapshot(), before)

    def test_only_one_exact_pinned_path_can_be_removed(self):
        before = self.snapshot()
        for value in ("tests/*", "**", "tests/post?res.js"):
            rc, _, err = self.run_cmd("plan", self.changes({"op": "remove_list_item", "file": "local_first", "repo": CLOUD,
                                                            "key": "pinned_paths", "value": value}))
            self.assertEqual(rc, 2, value)
            self.assertIn("exact entry", err)
        rc, _, err = self.run_cmd("plan", self.changes({"op": "remove_list_item", "file": "local_first", "repo": CLOUD,
                                                        "key": "not_covered", "value": "x"}))
        self.assertEqual(rc, 2)                                                                     # still only the two named keys
        rc, _, err = self.run_cmd("plan", self.changes({"op": "remove_list_item", "file": "allowlist", "repo": "horonomy/fornax-core",
                                                        "key": "pinned_paths", "value": "x"}))
        self.assertEqual(rc, 2)
        self.assertEqual(self.snapshot(), before)

    def test_removing_a_pin_that_is_not_there_is_a_no_op(self):
        rc, out, _ = self.run_cmd("plan", self.changes({"op": "remove_list_item", "file": "local_first", "repo": CLOUD,
                                                        "key": "pinned_paths", "value": "never-pinned.js"}))
        self.assertEqual(rc, 0)
        self.assertIn("no change", out)

    def test_the_bundle_checks_the_private_pattern_file_without_reading_it(self):
        spec = json.loads(BUNDLE_SET.read_text())["require_private_files"]
        self.assertTrue(spec[0]["path"].endswith("circinus-sdk-identity-patterns.txt"))
        self.assertIn("install -m 600", spec[0]["instructions"])
        self.assertIn("privately yourself first", spec[0]["instructions"])
        target = self.root / "patterns.txt"
        path = self.changes({"op": "set_flag", "file": "allowlist", "repo": "horonomy/fornax-core", "key": "local_equivalent_ci", "value": True},
                            require_private_files=[{"path": str(target), "purpose": "p", "instructions": spec[0]["instructions"]}])
        self.assertEqual(self.run_cmd("files", path)[0], 1)
        target.write_text("PRIVATE-RULE-CONTENT\n")
        os.chmod(target, 0o600)
        rc, out, _ = self.run_cmd("files", path)
        self.assertEqual(rc, 0)
        self.assertNotIn("PRIVATE-RULE-CONTENT", out)


CODEBAX_SET = ROOT / "profiles/owner-config/20261231-codebax-cloud-local-first.json"
CODEBAX = "Lightning-Dust-Mite/codebax-in-browser-cloud"


class CodebaxCloud(Base):
    """SPE-599: one new local-first entry, standing admin on main only, applied and rolled back in one step."""

    def test_the_entry_is_added_with_main_as_the_only_standing_target_and_rolls_back(self):
        before = self.snapshot()
        rc, out, err = self.run_cmd("plan", str(CODEBAX_SET))
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.snapshot(), before)                                    # plan writes nothing
        rc, out, err = self.run_cmd("apply", str(CODEBAX_SET), *self.locks(out))
        self.assertEqual(rc, 0, err)
        entry = json.loads((self.local / "local-first-ci.json").read_text())["repos"][CODEBAX]
        self.assertNotIn("standing_normal_targets", entry)       # SPE-604: the repository has workflows, so the plain local-first path applies
        self.assertNotIn("standing_admin_targets", entry)
        self.assertEqual([c["name"] for c in entry["checks"]], ["node-major-24", "typecheck", "test"])
        self.assertIn(".github/workflows/**", entry["pinned_paths"])
        self.assertTrue(any("independent review must read" in n for n in entry["not_covered"]))
        self.assertNotIn("public_ok", entry)
        self.assertEqual(self.run_cmd("verify", str(CODEBAX_SET))[0], 0)
        applied = self.snapshot()
        self.run_cmd("apply", str(CODEBAX_SET), *self.locks(out))                 # a second apply changes nothing
        self.assertEqual(self.snapshot(), applied)
        receipt = next(self.backup.glob("owner-config.receipt.*.json"))
        self.assertEqual(self.run_cmd("rollback", None, "--receipt", str(receipt))[0], 0)
        self.assertEqual(self.snapshot(), before)

    def test_pinned_paths_match_root_and_nested_build_files_with_the_gates_own_matcher(self):
        gate = ocr.load_module("owner_merge_gate_pins", "owner-merge-gate.py")
        pins = json.loads(CODEBAX_SET.read_text())["ops"][0]["entry"]["pinned_paths"]
        for path in ("tsconfig.json", "tsconfig.base.json", "package.json", "package-lock.json", "npm-shrinkwrap.json", ".npmrc",
                     ".github/workflows/ci.yml", "packages/core/package.json", "packages/core/tsconfig.json",
                     "packages/core/package-lock.json", "packages/core/npm-shrinkwrap.json", "packages/core/.npmrc",
                     "node_modules/typescript/lib/tsc.js", "packages/core/node_modules/.bin/tsc", "node_modules", "packages/core/node_modules",
                     "vitest.config.ts", "packages/core/eslint.config.js", ".nvmrc"):
            self.assertTrue(gate._matches_any(path, pins), path)
        self.assertFalse(gate._matches_any("packages/core/src/proofKey.ts", pins))

    def test_the_profile_touches_only_the_local_first_file_and_the_one_repo(self):
        ops = json.loads(CODEBAX_SET.read_text())["ops"]
        self.assertEqual([(o["op"], o["file"], o["repo"]) for o in ops], [("add_repo", "local_first", CODEBAX)])
        self.assertIsNone(ocr.SECRETISH.search(json.dumps(ops)))


INFRA_SET = ROOT / "profiles/owner-config/20261231-infra-local-first.json"
INFRA = "Lightning-Dust-Mite/agentic-preview-infra"


class InfraLocalFirst(Base):
    """SPE-601: one new local-first entry for the PeekFinch infrastructure repository, normal-merge standing target main only."""

    def test_the_entry_is_added_with_two_checks_and_main_only_and_rolls_back(self):
        before = self.snapshot()
        rc, out, err = self.run_cmd("plan", str(INFRA_SET))
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.snapshot(), before)
        rc, out, err = self.run_cmd("apply", str(INFRA_SET), *self.locks(out))
        self.assertEqual(rc, 0, err)
        entry = json.loads((self.local / "local-first-ci.json").read_text())["repos"][INFRA]
        self.assertEqual([c["name"] for c in entry["checks"]], ["check", "unittest"])
        self.assertEqual(entry["checks"][0]["argv"], ["bash", "scripts/check.sh"])
        self.assertEqual(entry["checks"][1]["argv"], ["python3", "-B", "-m", "unittest", "discover", "-s", "tests"])   # exactly check.sh's last line
        self.assertNotIn("standing_normal_targets", entry)       # SPE-604
        self.assertNotIn("standing_admin_targets", entry)
        self.assertTrue(any("must read any diff" in n for n in entry["not_covered"]))
        self.assertEqual(self.run_cmd("verify", str(INFRA_SET))[0], 0)
        receipt = next(self.backup.glob("owner-config.receipt.*.json"))
        self.assertEqual(self.run_cmd("rollback", None, "--receipt", str(receipt))[0], 0)
        self.assertEqual(self.snapshot(), before)

    def test_what_the_check_runs_is_pinned_but_a_test_only_pull_request_is_not(self):
        gate = ocr.load_module("owner_merge_gate_infra_pins", "owner-merge-gate.py")
        pins = json.loads(INFRA_SET.read_text())["ops"][0]["entry"]["pinned_paths"]
        for path in ("scripts/check.sh", ".github/workflows/check.yml", "main.tf", "modules/x/main.tf", "versions.tf", ".terraform.lock.hcl",
                     "tests/closed.tftest.hcl", "tests/stage-device.tftest.hcl", "tests/assigned-delivery.tftest.hcl.in",
                     "tests/fixture.inventory", "tests/fixture.projects",
                     "studio.projects", "studio.inventory", "main_override.tf.json", "modules/x/main.tf.json", "terraform.tfvars", "x.auto.tfvars.json", "tests/a.tftest.json",
                     "unittest.py", "unittest/__init__.py", "tests/__init__.py"):
            self.assertTrue(gate._matches_any(path, pins), path)
        for path in ("tests/test_studio.py", "tests/github.test.mjs", "README.md"):     # PR #68 changes tests/test_studio.py only
            self.assertFalse(gate._matches_any(path, pins), path)

    def test_the_unittest_check_runs_for_a_repository_whose_tests_import_from_its_root(self):
        argv = json.loads(INFRA_SET.read_text())["ops"][0]["entry"]["checks"][1]["argv"]
        with tempfile.TemporaryDirectory() as repo:
            (pathlib.Path(repo) / "scripts").mkdir()
            (pathlib.Path(repo) / "scripts" / "__init__.py").write_text("VALUE = 7\n")
            (pathlib.Path(repo) / "tests").mkdir()
            (pathlib.Path(repo) / "tests" / "test_root_import.py").write_text(
                "import unittest\nfrom scripts import VALUE\n\n\nclass T(unittest.TestCase):\n    def test_it(self):\n        self.assertEqual(VALUE, 7)\n")
            done = subprocess.run(argv, cwd=repo, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Ran 1 test", done.stderr)

    def test_the_profile_touches_only_the_local_first_file_and_the_one_repo(self):
        ops = json.loads(INFRA_SET.read_text())["ops"]
        self.assertEqual([(o["op"], o["file"], o["repo"]) for o in ops], [("add_repo", "local_first", INFRA)])
        self.assertIsNone(ocr.SECRETISH.search(json.dumps(ops)))


ENROL_SET = ROOT / "profiles/owner-config/20270101-fornax-infra-circinus-local-first.json"
ENROLLED = ["horonomy/fornax-infra", "horonomy/eridanus", "horonomy/horologium"]


class FornaxCircinusEnrolment(Base):
    """SPE-607: exactly three new local-first entries; every other repository stays unenrolled."""

    def entries(self):
        return json.loads((self.local / "local-first-ci.json").read_text())["repos"]

    def test_three_entries_are_added_and_roll_back_and_nothing_else_is_enrolled(self):
        before = self.snapshot()
        known = set(self.entries())
        rc, out, err = self.run_cmd("plan", str(ENROL_SET))
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.snapshot(), before)
        rc, out, err = self.run_cmd("apply", str(ENROL_SET), *self.locks(out))
        self.assertEqual(rc, 0, err)
        after = self.entries()
        self.assertEqual(set(after) - known, set(ENROLLED))
        self.assertNotIn("horonomy/some-unenrolled-repo", after)          # negative: an unlisted repository stays refused
        for repo in ENROLLED:
            self.assertNotIn("standing_admin_targets", after[repo])
            self.assertNotIn("standing_normal_targets", after[repo])
        self.assertEqual(self.run_cmd("verify", str(ENROL_SET))[0], 0)
        receipt = next(self.backup.glob("owner-config.receipt.*.json"))
        self.assertEqual(self.run_cmd("rollback", None, "--receipt", str(receipt))[0], 0)
        self.assertEqual(self.snapshot(), before)

    def test_the_change_set_touches_only_local_first_and_the_three_repos_and_carries_no_secret(self):
        ops = json.loads(ENROL_SET.read_text())["ops"]
        self.assertEqual([(o["op"], o["file"], o["repo"]) for o in ops], [("add_repo", "local_first", r) for r in ENROLLED])
        self.assertIsNone(ocr.SECRETISH.search(json.dumps(ops)))

    def test_the_fornax_infra_python_checks_pass_without_scripts_and_run_them_when_present(self):
        gate = ocr.load_module("owner_merge_gate_fornax_pins", "owner-merge-gate.py")
        entry = json.loads(ENROL_SET.read_text())["ops"][0]["entry"]
        checks = {c["name"]: c["argv"] for c in entry["checks"]}
        pins = entry["pinned_paths"]
        for path in (".github/workflows/infra.yml", "docker-compose.yml", "infra/envs/beta/.terraform.lock.hcl", "unittest.py", "scripts/unittest.py"):
            self.assertTrue(gate._matches_any(path, pins), path)
        for path in ("justfile", "scripts/check_wif_trust.py", "scripts/test_check_wif_trust.py", "infra/envs/beta/main.tf"):   # PR #31 touches these
            self.assertFalse(gate._matches_any(path, pins), path)
        with tempfile.TemporaryDirectory() as repo:
            for name in ("scripts-unittest", "wif-trust"):
                self.assertEqual(subprocess.run(checks[name], cwd=repo, capture_output=True, text=True).returncode, 0, name)
            scripts = pathlib.Path(repo) / "scripts"
            scripts.mkdir()
            (scripts / "test_x.py").write_text("import unittest\n\n\nclass T(unittest.TestCase):\n    def test_it(self):\n        self.assertEqual(1, 2)\n")
            (scripts / "check_wif_trust.py").write_text("raise SystemExit(3)\n")
            self.assertNotEqual(subprocess.run(checks["scripts-unittest"], cwd=repo, capture_output=True, text=True).returncode, 0)
            self.assertEqual(subprocess.run(checks["wif-trust"], cwd=repo, capture_output=True, text=True).returncode, 3)


DROP_SET = ROOT / "profiles/owner-config/20261231-drop-standing-normal-targets.json"


class DropStandingNormal(Base):
    """SPE-604: the two enrolled entries lose standing_normal_targets (wrong for a repository that has workflows); nothing else changes."""

    def setUp(self):
        super().setUp()
        doc = local_first()
        for repo, shipped in ((CODEBAX, CODEBAX_SET), (INFRA, INFRA_SET)):
            entry = json.loads(shipped.read_text())["ops"][0]["entry"]
            doc["repos"][repo] = dict(entry, standing_normal_targets=["main"])
        self.put(self.local / "local-first-ci.json", doc)

    def test_the_migration_removes_only_that_key_and_rolls_back(self):
        before = self.snapshot()
        rc, out, err = self.run_cmd("plan", str(DROP_SET))
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.snapshot(), before)
        rc, out, err = self.run_cmd("apply", str(DROP_SET), *self.locks(out))
        self.assertEqual(rc, 0, err)
        repos = json.loads((self.local / "local-first-ci.json").read_text())["repos"]
        for repo, shipped in ((CODEBAX, CODEBAX_SET), (INFRA, INFRA_SET)):
            self.assertEqual(repos[repo], json.loads(shipped.read_text())["ops"][0]["entry"])     # exactly the corrected profile entry
        self.assertEqual(self.run_cmd("verify", str(DROP_SET))[0], 0)
        self.assertEqual(self.run_cmd("verify", str(CODEBAX_SET))[0], 0)
        self.assertEqual(self.run_cmd("verify", str(INFRA_SET))[0], 0)
        receipt = next(self.backup.glob("owner-config.receipt.*.json"))
        self.assertEqual(self.run_cmd("rollback", None, "--receipt", str(receipt))[0], 0)
        self.assertEqual(self.snapshot(), before)

    def test_only_one_exact_value_of_the_two_named_keys_can_be_removed(self):
        ops = json.loads(DROP_SET.read_text())["ops"]
        self.assertEqual({(o["op"], o["file"], o["key"], o["value"]) for o in ops}, {("remove_list_item", "local_first", "standing_normal_targets", "main")})
        self.assertEqual({o["repo"] for o in ops}, {CODEBAX, INFRA})
        before = self.snapshot()
        rc, _, err = self.run_cmd("plan", self.changes({"op": "remove_list_item", "file": "local_first", "repo": INFRA,
                                                        "key": "standing_normal_targets", "value": "ma*"}))
        self.assertEqual(rc, 2)
        rc, _, err = self.run_cmd("plan", self.changes({"op": "remove_list_item", "file": "allowlist", "repo": "horonomy/fornax-core",
                                                        "key": "standing_normal_targets", "value": "main"}))
        self.assertEqual(rc, 2)
        self.assertEqual(self.snapshot(), before)


SUPERVISOR_SET = ROOT / "profiles/owner-config/20270101-engineering-supervisor-local-first.json"
SUPERVISOR_REPO = "Chisanan232/engineering-supervisor"


class SupervisorEnrolment(Base):
    """SPE-609: exactly one new local-first entry, with no standing targets; every other repository stays unenrolled."""

    def entries(self):
        return json.loads((self.local / "local-first-ci.json").read_text())["repos"]

    def test_one_entry_is_added_and_rolls_back_and_an_unlisted_repo_stays_unenrolled(self):
        before = self.snapshot()
        known = set(self.entries())
        rc, out, err = self.run_cmd("plan", str(SUPERVISOR_SET))
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.snapshot(), before)
        rc, out, err = self.run_cmd("apply", str(SUPERVISOR_SET), *self.locks(out))
        self.assertEqual(rc, 0, err)
        after = self.entries()
        self.assertEqual(set(after) - known, {SUPERVISOR_REPO})
        self.assertNotIn("Chisanan232/some-unenrolled-repo", after)        # negative: an unlisted repository stays refused
        self.assertNotIn("standing_admin_targets", after[SUPERVISOR_REPO])
        self.assertNotIn("standing_normal_targets", after[SUPERVISOR_REPO])
        self.assertEqual(self.run_cmd("verify", str(SUPERVISOR_SET))[0], 0)
        receipt = next(self.backup.glob("owner-config.receipt.*.json"))
        self.assertEqual(self.run_cmd("rollback", None, "--receipt", str(receipt))[0], 0)
        self.assertEqual(self.snapshot(), before)

    def test_the_change_set_touches_only_local_first_and_one_repo_and_carries_no_secret(self):
        ops = json.loads(SUPERVISOR_SET.read_text())["ops"]
        self.assertEqual([(o["op"], o["file"], o["repo"]) for o in ops], [("add_repo", "local_first", SUPERVISOR_REPO)])
        self.assertIsNone(ocr.SECRETISH.search(json.dumps(ops)))

    def test_workflow_and_config_paths_are_pinned_but_the_monitoring_core_stack_is_coverable(self):
        gate = ocr.load_module("owner_merge_gate_supervisor_pins", "owner-merge-gate.py")
        pins = json.loads(SUPERVISOR_SET.read_text())["ops"][0]["entry"]["pinned_paths"]
        for path in (".github/workflows/ci.yml", "pyproject.toml", "uv.lock", ".gitleaksignore", "tests/conftest.py", "ruff.toml", ".ruff.toml", "mypy.ini", ".mypy.ini", "sitecustomize.py", "usercustomize.py", "src/sitecustomize.py", "src/pkg/usercustomize.py", "src/sitecustomize/__init__.py", "pytest.toml", ".pytest.toml", ".pytest.ini", "sub/pyproject.toml", "sub/ruff.toml"):
            self.assertTrue(gate._matches_any(path, pins), path)
        for path in ("src/engineering_supervisor/pane_secretary.py", "tests/test_pane_secretary.py", "scripts/secretary_once.py"):   # PR #244 touches these
            self.assertFalse(gate._matches_any(path, pins), path)


if __name__ == "__main__":
    unittest.main()
