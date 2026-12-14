#!/usr/bin/env python3
"""Resource lifecycle (SPE-130): synthetic disposable fixtures only; the real machine's storage is never read.

Negative controls: active, unique-evidence, credential-bearing, symlink-escaping, foreign-owned, protected and
unverifiable resources are never classified A and never removed, and a resource that becomes active or changes
identity between manifest and apply is skipped.
"""
import contextlib
import importlib.util
import io
import json
import shutil
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts/resource-lifecycle.py"
spec = importlib.util.spec_from_file_location("resource_lifecycle", SCRIPT)
rl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rl)

SELF = "11111111-1111-1111-1111-111111111111"
OTHER = "22222222-2222-2222-2222-222222222222"


def receipt(root, session=SELF, **extra):
    (Path(root) / rl.OWNER_RECEIPT).write_text(json.dumps({"session_id": session, "reproducible": True, **extra}))


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.handles = (set(), True)
        self.patch(rl, "open_paths", lambda *a, **k: self.handles)
        self.patch(rl.os, "getloadavg", lambda: (0.0, 0.0, 0.0))   # tests never depend on the host's real load
        self.sessions = self.root / "sessions"
        self.sessions.mkdir()

    def patch(self, obj, name, value):
        old = getattr(obj, name)
        setattr(obj, name, value)
        self.addCleanup(setattr, obj, name, old)

    def make(self, name, kind_files=("CACHEDIR.TAG",), data=b"x" * 5000):
        d = self.root / name
        d.mkdir(parents=True)
        for f in kind_files:
            (d / f).write_text("c")
        (d / "blob").write_bytes(data)
        return d

    def classify(self, path, kind="cargo_target", session=SELF):
        ctx = rl.make_ctx(session, self.sessions)
        rec = rl.measure(path, kind, ctx)
        return rl.classify(rec, ctx), rec

    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            try:
                code = rl.main(list(argv))
            except SystemExit as exit_:
                code = exit_.code
        return code, out.getvalue()


class ClassificationTests(Fixture):
    def test_owned_reproducible_idle_target_is_class_a(self):
        d = self.make("t")
        receipt(d, private=True)
        (cls, why), rec = self.classify(d)
        self.assertEqual((cls, why), ("A", ["owned-reproducible-idle"]))
        self.assertIsInstance(rec["allocated_bytes"], int)
        self.assertIsInstance(rec["logical_bytes"], int)

    def test_cargo_target_without_a_private_claim_is_never_a(self):
        d = self.make("t")
        receipt(d)                                  # owned, but not claimed private to the owner
        cls, why = self.classify(d)[0]
        self.assertEqual(cls, "B")
        self.assertIn("owned-but-not-claimed-private-needs-ask", why)

    def test_the_shared_target_is_never_a_even_with_a_private_claim(self):
        shared = rl.HOME / ".cargo/shared-target"
        ctx = rl.make_ctx(SELF, self.sessions)
        rec = {"path": str(shared), "kind": "cargo_target", "markers": [], "scan_complete": True,
               "receipt": {"session_id": SELF, "reproducible": True, "private": True}}
        self.assertNotEqual(rl.classify(rec, ctx)[0], "A")

    def test_unowned_target_is_class_b_not_a(self):
        d = self.make("t")
        self.assertEqual(self.classify(d)[0][0], "B")

    def test_another_sessions_receipt_does_not_make_it_a(self):
        d = self.make("t")
        receipt(d, session=OTHER)
        self.assertEqual(self.classify(d)[0][0], "B")

    def test_open_handle_or_cwd_is_class_c_even_when_owned(self):
        d = self.make("t")
        receipt(d)
        self.handles = ({str(d / "blob")}, True)
        cls, why = self.classify(d)[0]
        self.assertEqual(cls, "C")
        self.assertIn("active:open-handle-or-cwd", why)

    def test_unknown_handles_fail_closed(self):
        d = self.make("t")
        receipt(d)
        self.handles = (set(), False)
        cls, why = self.classify(d)[0]
        self.assertEqual(cls, "C")
        self.assertIn("open-handles-unknown", why)

    def test_credential_name_blocks_even_with_a_waiver(self):
        d = self.make("s", kind_files=(".env",))
        receipt(d, evidence_free=True)
        cls, why = self.classify(d, kind="tmp_tree")[0]
        self.assertEqual(cls, "C")
        self.assertIn("marker:credential-name", why)

    def test_evidence_name_blocks_unless_the_owner_waives_it(self):
        d = self.make("s", kind_files=("qa-evidence.json",))
        receipt(d)
        self.assertEqual(self.classify(d, kind="tmp_tree")[0][0], "C")
        receipt(d, evidence_free=True)
        self.assertEqual(self.classify(d, kind="tmp_tree")[0][0], "A")

    def test_keep_marker_is_never_waivable(self):
        d = self.make("s", kind_files=(rl.KEEP_MARKER,))
        receipt(d, evidence_free=True)
        self.assertEqual(self.classify(d, kind="tmp_tree")[0][0], "C")

    def test_escaping_symlink_blocks(self):
        outside = self.root / "outside"
        outside.mkdir()
        d = self.make("t")
        receipt(d)
        (d / "link").symlink_to(outside)
        cls, why = self.classify(d)[0]
        self.assertEqual(cls, "C")
        self.assertIn("marker:escaping-symlink", why)

    def test_symlink_root_is_class_c(self):
        real = self.make("real")
        link = self.root / "link"
        link.symlink_to(real)
        self.assertIn("root-is-symlink", self.classify(link)[0][1])

    def test_protected_root_is_class_c(self):
        ctx = rl.make_ctx(SELF, self.sessions)
        rec = {"path": str(Path.home()), "kind": "cargo_target", "markers": [], "scan_complete": True, "receipt": None}
        self.assertIn("protected-root", rl.classify(rec, ctx)[1])

    def test_unmeasured_scan_fails_closed(self):
        ctx = rl.make_ctx(SELF, self.sessions)
        d = self.make("t")
        rec = rl.measure(d, "cargo_target", ctx)
        rec["scan_complete"] = False
        self.assertEqual(rl.classify(rec, ctx)[0], "C")

    def test_unknown_kind_is_class_c(self):
        d = self.make("u")
        receipt(d)
        self.assertEqual(self.classify(d, kind="unknown")[0][0], "C")

    def test_live_session_scratch_is_c_and_dead_session_scratch_is_b(self):
        live_id = "33333333-3333-3333-3333-333333333333"
        started = int((time.time() - rl.etime_seconds(os.getpid())) * 1000)
        (self.sessions / "a.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": live_id, "startedAt": started}))
        proj = self.root / "claude-1/proj"
        live_dir, dead_dir = proj / live_id, proj / OTHER
        live_dir.mkdir(parents=True)
        dead_dir.mkdir(parents=True)
        self.patch(rl, "session_from_path", lambda p: Path(p).name)
        self.assertEqual(self.classify(live_dir, kind="session_scratch")[0][0], "C")
        cls, why = self.classify(dead_dir, kind="session_scratch")[0]
        self.assertEqual(cls, "B")
        self.assertIn("may-hold-unique-evidence", why)

    def test_reused_pid_does_not_count_as_a_live_session(self):
        started = int((time.time() - 10 ** 6) * 1000)
        (self.sessions / "a.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": OTHER, "startedAt": started}))
        self.assertEqual(rl.live_sessions(self.sessions), {})

    def test_worktree_states(self):
        env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")
        def git(*a, cwd):
            subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, env=env)
        remote = self.root / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True, env=env)
        main = self.root / "main"
        git("init", "-q", "-b", "main", str(main), cwd=self.root)
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x", cwd=main)
        git("remote", "add", "origin", str(remote), cwd=main)
        git("push", "-q", "-u", "origin", "main", cwd=main)
        wt = self.root / "wt"
        git("worktree", "add", "-q", "-b", "topic", str(wt), cwd=main)
        self.assertEqual(rl.worktree_state(wt), "unpushed")           # no upstream yet
        git("push", "-q", "-u", "origin", "topic", cwd=wt)
        self.assertEqual(rl.worktree_state(wt), "clean-reconciled")
        (wt / "f").write_text("dirty")
        self.assertEqual(rl.worktree_state(wt), "dirty")
        cls, why = self.classify(wt, kind="worktree")[0]
        self.assertEqual(cls, "C")
        (wt / "f").unlink()
        self.assertEqual(self.classify(wt, kind="worktree")[0][0], "B")


class GitFixture(Fixture):
    """SPE-217: a removed worktree must also drop its own registration, and the class B ask says whether it is merged."""

    def repo(self):
        env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")
        def git(*a, cwd):
            return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=cwd, check=True,
                                  capture_output=True, text=True, env=env)
        remote = self.root / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True, env=env)
        main = self.root / "main"
        git("init", "-q", "-b", "main", str(main), cwd=self.root)
        git("commit", "-q", "--allow-empty", "-m", "x", cwd=main)
        git("remote", "add", "origin", str(remote), cwd=main)
        git("push", "-q", "-u", "origin", "main", cwd=main)
        git("remote", "set-head", "origin", "main", cwd=main)
        return git, main

    def worktree(self, git, main, name, commit=False):
        wt = self.root / name
        git("worktree", "add", "-q", "-b", name, str(wt), cwd=main)
        if commit:
            git("commit", "-q", "--allow-empty", "-m", "topic work", cwd=wt)
        git("push", "-q", "-u", "origin", name, cwd=wt)
        return wt



class WorktreeHousekeeping(GitFixture):
    """SPE-217: a removed worktree must also drop its own registration, and the class B ask says whether it is merged."""

    def inventory_manifest(self, names):
        spec = [["worktree", [str(self.root / n) for n in names]]]
        consumers = self.root / "consumers.json"
        consumers.write_text(json.dumps(spec))
        self.patch(rl, "default_consumers", lambda tmp=None: spec)   # apply re-derives the same configured scope
        out = self.root / "state"
        code, _ = self.run_cli("inventory", "--self-session", SELF, "--consumers", str(consumers), "--out", str(out),
                               "--sessions-dir", str(self.sessions))
        self.assertEqual(code, 0)
        return next(out.glob("manifest-B-*.json")), out

    def test_branch_merged_distinguishes_merged_unmerged_and_unknown(self):
        git, main = self.repo()
        merged = self.worktree(git, main, "merged")
        live = self.worktree(git, main, "live", commit=True)
        self.assertEqual(rl.branch_merged(merged), "merged")
        self.assertEqual(rl.branch_merged(live), "not-merged")
        local_only = self.root / "local"
        git("worktree", "add", "-q", "-b", "local", str(local_only), cwd=main)
        self.assertEqual(rl.branch_merged(local_only), "unknown")     # no upstream: nothing to compare with

    def test_class_b_reason_names_the_merge_evidence_without_widening_the_class(self):
        git, main = self.repo()
        merged = self.worktree(git, main, "merged")
        live = self.worktree(git, main, "live", commit=True)
        (cls, why), _ = self.classify(merged, kind="worktree")
        self.assertEqual(cls, "B")
        self.assertIn("branch-merged-into-default", why)
        (cls, why), _ = self.classify(live, kind="worktree")
        self.assertEqual(cls, "B")
        self.assertIn("branch-merge-unverified", why)
        self.assertNotIn("branch-merged-into-default", why)

    def test_removal_unregisters_only_that_worktree(self):
        git, main = self.repo()
        gone = self.worktree(git, main, "gone")
        other = self.worktree(git, main, "other")
        admin = rl.worktree_admin_dir(gone)
        self.assertIsNotNone(admin)
        fingerprint = rl.fingerprint(gone)
        rl.safe_remove(gone, fingerprint)
        self.assertTrue(rl.unregister_worktree(admin, gone))
        listed = git("worktree", "list", "--porcelain", cwd=main).stdout
        self.assertNotIn(str(gone), listed)
        self.assertIn(str(other), listed)
        self.assertTrue(rl.worktree_admin_dir(other).is_dir())

    def test_apply_removes_the_worktree_and_its_registration_end_to_end(self):
        git, main = self.repo()
        wt = self.worktree(git, main, "wt")
        manifest, out = self.inventory_manifest(("wt",))
        entry = json.loads(manifest.read_text())["entries"][0]
        self.assertIn("branch-merged-into-default", entry["reasons"])
        code, _ = self.run_cli("apply", "--manifest", str(manifest), "--self-session", SELF, "--out", str(out), "--ids", entry["id"])
        self.assertEqual(code, 0)
        self.assertFalse(wt.exists())
        self.assertNotIn(str(wt), git("worktree", "list", "--porcelain", cwd=main).stdout)
        audit = [json.loads(l) for l in (out / "gc-audit.jsonl").read_text().splitlines()]
        self.assertEqual((audit[0]["action"], audit[0]["unregistered"]), ("removed", True))

    def test_a_locked_worktree_is_class_c_and_never_unregistered(self):
        git, main = self.repo()
        wt = self.worktree(git, main, "wt")
        git("worktree", "lock", str(wt), cwd=main)
        (cls, why), _ = self.classify(wt, kind="worktree")
        self.assertEqual(cls, "C")
        self.assertIn("worktree-locked", why)
        admin = rl.worktree_admin_dir(wt)
        shutil.rmtree(wt)
        self.assertFalse(rl.unregister_worktree(admin, wt))
        self.assertTrue(admin.is_dir())

    def test_a_relative_gitdir_resolves_against_the_worktree_not_the_cwd(self):
        git, main = self.repo()
        wt = self.worktree(git, main, "wt")
        admin = rl.worktree_admin_dir(wt)
        (wt / ".git").write_text("gitdir: %s\n" % os.path.relpath(admin, wt))
        (admin / "gitdir").write_text("%s\n" % os.path.relpath(wt / ".git", admin))
        old = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, old)
        self.assertEqual(rl.worktree_admin_dir(wt), admin)

    def test_an_unregister_failure_does_not_turn_a_removal_into_a_failure(self):
        git, main = self.repo()
        wt = self.worktree(git, main, "wt")
        manifest, out = self.inventory_manifest(("wt",))
        entry = json.loads(manifest.read_text())["entries"][0]
        def boom(*a):
            raise PermissionError("no")
        self.patch(rl, "unregister_worktree", boom)
        self.run_cli("apply", "--manifest", str(manifest), "--self-session", SELF, "--out", str(out), "--ids", entry["id"])
        self.assertFalse(wt.exists())
        audit = [json.loads(l) for l in (out / "gc-audit.jsonl").read_text().splitlines()]
        self.assertEqual((audit[0]["action"], audit[0]["unregistered"]), ("removed", "failed:PermissionError"))

    def test_a_corrupt_git_file_is_unknown_not_an_inventory_abort(self):
        git, main = self.repo()
        wt = self.worktree(git, main, "wt")
        (wt / ".git").write_bytes(b"gitdir: \xff\xfe\n")
        self.assertIsNone(rl.worktree_admin_dir(wt))

    def test_a_stale_registration_of_another_session_is_left_alone(self):
        git, main = self.repo()
        gone = self.worktree(git, main, "gone")
        stale = self.worktree(git, main, "stale")
        stale_admin = rl.worktree_admin_dir(stale)
        shutil.rmtree(stale)                      # someone else's directory vanished: not ours to prune
        admin = rl.worktree_admin_dir(gone)
        rl.safe_remove(gone, rl.fingerprint(gone))
        self.assertTrue(rl.unregister_worktree(admin, gone))
        self.assertTrue(stale_admin.is_dir())

    def test_unregister_refuses_while_the_directory_exists_or_the_link_is_not_two_way(self):
        git, main = self.repo()
        wt = self.worktree(git, main, "wt")
        admin = rl.worktree_admin_dir(wt)
        self.assertFalse(rl.unregister_worktree(admin, wt))           # directory still there
        self.assertTrue(admin.is_dir())
        (wt / ".git").write_text("gitdir: %s\n" % (self.root / "elsewhere"))
        self.assertIsNone(rl.worktree_admin_dir(wt))
        plain = self.make("plain")
        self.assertIsNone(rl.worktree_admin_dir(plain))
        self.assertFalse(rl.unregister_worktree(plain, self.root / "missing"))   # not a worktrees/ admin directory


class TrackedMarkers(GitFixture):
    """SPE-217: a credential- or evidence-looking NAME on a tracked, unmodified, pushed file is not local-only content."""

    def pushed(self, name, files, ignore=()):
        git, main = self.repo()
        wt = self.root / name
        git("worktree", "add", "-q", "-b", name, str(wt), cwd=main)
        for rel, text in files.items():
            (wt / rel).parent.mkdir(parents=True, exist_ok=True)
            (wt / rel).write_text(text)
        if ignore:
            (wt / ".gitignore").write_text("\n".join(ignore) + "\n")
        git("add", "-A", cwd=wt)
        git("commit", "-q", "-m", "files", cwd=wt)
        git("push", "-q", "-u", "origin", name, cwd=wt)
        return git, wt

    def klass(self, wt):
        (cls, why), rec = self.classify(wt, kind="worktree")
        return cls, why, rec

    def test_tracked_credential_and_evidence_names_do_not_block_a_clean_pushed_worktree(self):
        _, wt = self.pushed("a", {"src/credentials.rs": "x", "docs/evidence_log.md": "y", "secrets/readme.md": "z"})
        cls, why, rec = self.klass(wt)
        self.assertEqual(cls, "B", why)
        self.assertNotIn("credential-name", rec["markers"])
        self.assertNotIn("evidence-name", rec["markers"])

    def test_an_ignored_local_file_with_a_credential_name_still_protects(self):
        _, wt = self.pushed("b", {"src/a.rs": "x"}, ignore=[".env.local"])
        (wt / ".env.local").write_text("local only")
        cls, why, rec = self.klass(wt)
        self.assertEqual(rec["worktree_state"], "clean-reconciled")      # git status sees nothing
        self.assertEqual(cls, "C")
        self.assertIn("credential-name", rec["markers"])

    def test_a_skip_worktree_file_whose_content_changed_still_protects(self):
        git, wt = self.pushed("c", {"token.txt": "pushed"})
        git("update-index", "--skip-worktree", "token.txt", cwd=wt)
        (wt / "token.txt").write_text("changed locally, invisible to git status")
        cls, why, rec = self.klass(wt)
        self.assertEqual(rec["worktree_state"], "clean-reconciled")
        self.assertEqual(cls, "C")
        self.assertIn("credential-name", rec["markers"])

    def test_an_assume_unchanged_file_still_protects(self):
        git, wt = self.pushed("d", {"evidence.md": "pushed"})
        git("update-index", "--assume-unchanged", "evidence.md", cwd=wt)
        (wt / "evidence.md").write_text("changed locally")
        cls, _, rec = self.klass(wt)
        self.assertEqual(cls, "C")
        self.assertIn("evidence-name", rec["markers"])

    def test_a_marker_named_directory_with_an_untracked_file_inside_still_protects(self):
        _, wt = self.pushed("e", {"secrets/readme.md": "tracked"}, ignore=["secrets/local.dat"])
        (wt / "secrets" / "local.dat").write_text("ignored, local only")
        cls, _, rec = self.klass(wt)
        self.assertEqual(cls, "C")
        self.assertIn("credential-name", rec["markers"])

    def test_keep_marker_and_unpushed_work_are_never_relaxed(self):
        git, wt = self.pushed("f", {".ca-keep": "", "credentials.rs": "x"})
        main = self.root / "main"
        cls, _, rec = self.klass(wt)
        self.assertEqual(cls, "C")
        self.assertIn("keep-marker", rec["markers"])
        other = self.root / "g"
        git("worktree", "add", "-q", "-b", "g", str(other), cwd=main)
        (other / "credentials.rs").write_text("x")
        git("add", "-A", cwd=other)
        git("commit", "-q", "-m", "unpushed", cwd=other)
        cls, why, rec = self.klass(other)
        self.assertEqual(rec["worktree_state"], "unpushed")
        self.assertEqual(cls, "C")
        self.assertIn("credential-name", rec["markers"])

    def test_a_dirty_worktree_stays_class_c(self):
        _, wt = self.pushed("h", {"credentials.rs": "x"})
        (wt / "credentials.rs").write_text("edited")
        cls, why, _ = self.klass(wt)
        self.assertEqual(cls, "C")
        self.assertIn("worktree-dirty", why)

    def test_a_submodule_with_a_marker_name_is_never_a_tracked_file(self):
        git, main = self.repo()
        sub = self.root / "sub.git"
        subprocess.run(["git", "init", "-q", "-b", "main", str(sub)], check=True, capture_output=True)
        git("commit", "-q", "--allow-empty", "-m", "s", cwd=sub)
        wt = self.root / "j"
        git("worktree", "add", "-q", "-b", "j", str(wt), cwd=main)
        git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "secrets", cwd=wt)
        git("commit", "-q", "-m", "add submodule", cwd=wt)
        git("push", "-q", "-u", "origin", "j", cwd=wt)
        trusted = rl.trusted_tracked_files(wt)
        self.assertNotIn(str(wt / "secrets"), trusted)
        (cls, why), rec = self.classify(wt, kind="worktree")
        self.assertEqual(rec["worktree_state"], "clean-reconciled")
        self.assertEqual(cls, "C")
        self.assertIn("credential-name", rec["markers"])

    def test_a_local_branch_upstream_is_not_proof_of_a_push(self):
        git, main = self.repo()
        wt = self.root / "k"
        git("worktree", "add", "-q", "-b", "k", str(wt), cwd=main)
        (wt / "credentials.rs").write_text("never pushed anywhere")
        git("add", "-A", cwd=wt)
        git("commit", "-q", "-m", "local only", cwd=wt)
        git("branch", "same", cwd=wt)                          # a local branch at the same commit
        git("branch", "--set-upstream-to=same", cwd=wt)        # upstream is local: nothing ahead, nothing pushed
        self.assertFalse(rl.upstream_is_remote(wt))
        cls, _, rec = self.klass(wt)
        self.assertEqual(rec["worktree_state"], "clean-reconciled")      # the existing check is satisfied ...
        self.assertEqual(cls, "C")                                       # ... but the name marker is not relaxed
        self.assertIn("credential-name", rec["markers"])

    def test_a_real_remote_upstream_is_recognised(self):
        git, wt = self.pushed("n", {"a.rs": "x"})
        self.assertTrue(rl.upstream_is_remote(wt))

    def test_a_symlinked_directory_inside_a_marker_directory_still_protects(self):
        git, wt = self.pushed("l", {"secrets/readme.md": "tracked"}, ignore=["secrets/cache"])
        (wt / "elsewhere").mkdir()
        os.symlink(wt / "elsewhere", wt / "secrets" / "cache")
        cls, _, rec = self.klass(wt)
        self.assertEqual(cls, "C")
        self.assertIn("credential-name", rec["markers"])

    def test_an_unreadable_directory_inside_a_marker_directory_fails_closed(self):
        git, wt = self.pushed("m", {"secrets/readme.md": "tracked"}, ignore=["secrets/locked"])
        locked = wt / "secrets" / "locked"
        locked.mkdir()
        (locked / "f").write_text("x")
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        trusted = rl.trusted_tracked_files(wt)
        self.assertFalse(rl.name_markers_all_tracked([str(wt / "secrets")], trusted))

    def test_when_git_cannot_list_files_the_markers_stay(self):
        _, wt = self.pushed("i", {"credentials.rs": "x"})
        self.patch(rl, "trusted_tracked_files", lambda root: None)
        cls, _, rec = self.klass(wt)
        self.assertEqual(cls, "C")
        self.assertIn("credential-name", rec["markers"])


class ProcessTests(Fixture):
    def table(self):
        hour = 3600
        return {
            10: dict(ppid=1, age_s=5 * hour, cpu=0.0, rss_kb=100, state='Ss', comm='claude'),       # live foreign session
            20: dict(ppid=10, age_s=50 * hour, cpu=0.0, rss_kb=100, state='Ss', comm='zsh'),
            21: dict(ppid=20, age_s=50 * hour, cpu=30.0, rss_kb=2048, state='RN', comm='zsh'),      # foreign spinning test
            22: dict(ppid=20, age_s=50 * hour, cpu=25.0, rss_kb=2048, state='RN', comm='zsh'),
            30: dict(ppid=1, age_s=200 * hour, cpu=0.0, rss_kb=100, state='Ss+', comm='bash'),
            31: dict(ppid=30, age_s=200 * hour, cpu=40.0, rss_kb=500, state='R+', comm='age'),      # orphaned test process
            40: dict(ppid=1, age_s=2 * hour, cpu=0.0, rss_kb=100, state='Ss', comm='claude'),       # this session
            41: dict(ppid=40, age_s=2 * hour, cpu=0.0, rss_kb=100, state='Ss', comm='zsh'),
            42: dict(ppid=41, age_s=20 * hour, cpu=60.0, rss_kb=900, state='R', comm='cargo'),      # own leftover
            50: dict(ppid=1, age_s=10 * hour, cpu=1.0, rss_kb=100, state='S', comm='quiet'),        # below the CPU threshold
            51: dict(ppid=1, age_s=60, cpu=90.0, rss_kb=100, state='R', comm='fresh'),              # too young to be stale
        }

    def run_procs(self, extra=()):
        self.patch(rl, "process_table", self.table)
        self.patch(rl, "process_cwds", lambda pids: {p: "/work/%d" % p for p in pids})
        self.patch(rl, "live_sessions", lambda d: {"sess-foreign": 10, SELF: 40})
        out = self.root / "pstate"
        code, text = self.run_cli("procs", "--self-session", SELF, "--out", str(out), *extra)
        data = json.loads(next(out.glob("procs-*.json")).read_text())
        return code, text, {tuple(g["pids"]): g for g in data["groups"]}

    def test_groups_are_classified_by_owner_chain(self):
        code, text, groups = self.run_procs()
        self.assertEqual(code, 0)
        self.assertEqual(groups[(21, 22)]["class"], "B")          # another live session's spinning children
        self.assertEqual(groups[(21, 22)]["owner_session"], "sess-foreign")
        self.assertEqual(groups[(31,)]["class"], "C")             # orphaned: unknown owner, never automatic
        self.assertEqual(groups[(31,)]["attribution"], "orphan")
        self.assertEqual(groups[(42,)]["class"], "A")             # descended from this session
        self.assertNotIn((50,), groups)
        self.assertNotIn((51,), groups)

    def test_no_command_line_or_session_name_is_recorded(self):
        code, text, groups = self.run_procs()
        blob = json.dumps(list(groups.values())) + text
        for forbidden in ("argv", "command", "name"):
            self.assertNotIn('"%s"' % forbidden, blob)
        self.assertEqual(oct(next((self.root / "pstate").glob("procs-*.json")).stat().st_mode & 0o777), "0o600")

    def test_nothing_is_signalled(self):
        import signal
        calls = []
        self.patch(rl.os, "kill", lambda *a: calls.append(a))
        self.run_procs()
        self.assertEqual(calls, [])


class ApplyTests(Fixture):
    def inventory_manifest(self, kind="cargo_target", cls="A", names=("t",)):
        consumers = self.root / "consumers.json"
        spec = [[kind, [str(self.root / n) for n in names]]]
        consumers.write_text(json.dumps(spec))
        self.patch(rl, "default_consumers", lambda tmp=None: spec)   # apply/verify re-derive the same configured scope
        out = self.root / "state"
        code, _ = self.run_cli("inventory", "--self-session", SELF, "--consumers", str(consumers), "--out", str(out),
                               "--sessions-dir", str(self.sessions))
        self.assertEqual(code, 0)
        return next(out.glob("manifest-%s-*.json" % cls)), out

    def test_nda_targets_are_discovered_per_ticket_child_not_as_one_root(self):
        # One root hid every per-ticket cache behind a sibling's evidence-named directory (SPE-111): a child can only be reclaimed if it is a root.
        home = self.root / "home"
        (home / ".cargo/nda-targets/horo2082-redacted-export-core").mkdir(parents=True)
        (home / ".cargo/nda-targets/horo2082-evidence-drilldown").mkdir(parents=True)
        self.patch(rl, "HOME", home)
        spec = dict(rl.default_consumers(self.root))["cargo_target"]
        found = {hit for kind, hit, _ in rl.discover([("cargo_target", spec)])}
        self.assertIn(str(home / ".cargo/nda-targets/horo2082-redacted-export-core"), found)
        self.assertIn(str(home / ".cargo/nda-targets/horo2082-evidence-drilldown"), found)
        self.assertNotIn(str(home / ".cargo/nda-targets"), found)

    def test_named_per_ticket_targets_outside_the_cargo_globs_are_discovered(self):
        # SPE-111 audit 2026-11-02: these names were not roots, so ~50 GiB of finished qualification/QA targets never reached an inventory.
        home = self.root / "home"
        names = [".cargo/qual-aaasm-6262-30d5325d139a", ".cargo/private-target-qa-2c553741d", ".cargo/pkg-repro-target-c5707fa71b29",
                 "Bryant-Developments/AI-agent-assembly/private-target-6430"]
        for name in names:
            (home / name).mkdir(parents=True)
        self.patch(rl, "HOME", home)
        spec = dict(rl.default_consumers(self.root / "tmp"))["cargo_target"]
        found = {hit for kind, hit, _ in rl.discover([("cargo_target", spec)])}
        for name in names:
            self.assertIn(str(home / name), found, name)
        # the per-ticket temp targets live in /private/tmp whatever TMPDIR is (a session's TMPDIR is a private subdirectory)
        self.assertIn("/private/tmp/*-target", spec)

    def test_layout_dirs_of_a_target_that_is_itself_a_build_dir_are_never_roots_of_their_own(self):
        # nda-targets is also used directly as a CARGO_TARGET_DIR: debug/, a target-triple dir and tmp/ belong to that one target.
        parent = self.root / "nda-targets"
        parent.mkdir()
        (parent / ".rustc_info.json").write_text("{}")
        for layout in ("debug", "aarch64-apple-darwin", "tmp"):
            (parent / layout).mkdir()
            (parent / layout / "blob").write_bytes(b"x" * 5000)
        ticket = parent / "horo2082-redacted-export-core"
        ticket.mkdir()
        (ticket / ".rustc_info.json").write_text("{}")
        (ticket / "blob").write_bytes(b"x" * 5000)
        for layout in ("debug", "aarch64-apple-darwin", "tmp"):
            (cls, why), _ = self.classify(parent / layout)
            self.assertEqual(cls, "C", layout)
            self.assertIn("not-a-target-root", why)
        (cls, why), _ = self.classify(ticket)
        self.assertEqual((cls, why), ("B", ["shared-or-foreign"]))

    def test_inventory_refuses_to_start_on_a_busy_host(self):
        self.patch(rl.os, "getloadavg", lambda: (10_000.0, 0, 0))
        out = self.root / "state"
        code, _ = self.run_cli("inventory", "--self-session", SELF, "--consumers", str(self.root / "none.json"),
                               "--out", str(out))
        self.assertEqual(code, 75)
        self.assertFalse(out.exists())

    def test_inventory_stops_at_its_time_budget_and_marks_the_report_partial(self):
        for n in ("a", "b"):
            self.make(n)
        consumers = self.root / "c.json"
        consumers.write_text(json.dumps([["cargo_target", [str(self.root / "a"), str(self.root / "b")]]]))
        out = self.root / "state"
        code, _ = self.run_cli("inventory", "--self-session", SELF, "--consumers", str(consumers), "--out", str(out),
                               "--sessions-dir", str(self.sessions), "--max-seconds", "-1")
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(next(out.glob("inventory-*.json")).read_text())["partial"])

    def test_scan_over_its_entry_budget_fails_closed(self):
        d = self.make("big")
        for i in range(30):
            (d / ("f%d" % i)).write_text("x")
        markers, complete = rl.scan_markers(d, shallow=False, limit=10)
        self.assertFalse(complete)

    def test_inventory_writes_private_report_and_manifests(self):
        d = self.make("t")
        receipt(d, private=True)
        manifest, out = self.inventory_manifest()
        report = next(out.glob("inventory-*.json"))
        self.assertEqual(oct(report.stat().st_mode & 0o777), "0o600")
        self.assertEqual(oct(out.stat().st_mode & 0o777), "0o700")
        data = json.loads(report.read_text())
        self.assertIn("upper bound", data["note"])
        self.assertIsInstance(data["free_bytes"], int)
        self.assertEqual(len(json.loads(manifest.read_text())["entries"]), 1)

    def test_apply_removes_only_class_a_and_audits_with_measured_delta(self):
        d = self.make("t")
        receipt(d, private=True)
        manifest, out = self.inventory_manifest()
        code, text = self.run_cli("apply", "--manifest", str(manifest), "--self-session", SELF, "--out", str(out))
        self.assertEqual(code, 0)
        self.assertFalse(d.exists())
        audit = [json.loads(l) for l in (out / "gc-audit.jsonl").read_text().splitlines()]
        self.assertEqual(audit[0]["action"], "removed")
        self.assertIn("free_delta_bytes", audit[0])
        self.assertIn("ground truth", text)
        self.assertEqual(oct((out / "gc-audit.jsonl").stat().st_mode & 0o777), "0o600")

    def test_dry_run_removes_nothing(self):
        d = self.make("t")
        receipt(d, private=True)
        manifest, out = self.inventory_manifest()
        self.run_cli("apply", "--manifest", str(manifest), "--self-session", SELF, "--out", str(out), "--dry-run")
        self.assertTrue(d.exists())

    def test_class_b_needs_explicit_ids_and_class_c_is_refused(self):
        d = self.make("t")                       # no receipt -> B
        manifest, out = self.inventory_manifest(cls="B")
        code, _ = self.run_cli("apply", "--manifest", str(manifest), "--self-session", SELF, "--out", str(out))
        self.assertNotEqual(code, 0)
        self.assertTrue(d.exists())
        c_dir = self.make("c")
        receipt(c_dir, private=True)
        self.handles = ({str(c_dir)}, True)
        cmanifest, _ = self.inventory_manifest(cls="C", names=("c",))
        code, _ = self.run_cli("apply", "--manifest", str(cmanifest), "--self-session", SELF, "--out", str(out))
        self.assertNotEqual(code, 0)
        self.assertTrue(c_dir.exists())

    def test_class_b_removes_only_the_named_id(self):
        a, b = self.make("a"), self.make("b")
        manifest, out = self.inventory_manifest(cls="B", names=("a", "b"))
        entry = next(e for e in json.loads(manifest.read_text())["entries"] if e["path"] == str(a))
        self.run_cli("apply", "--manifest", str(manifest), "--self-session", SELF, "--out", str(out), "--ids", entry["id"])
        self.assertFalse(a.exists())
        self.assertTrue(b.exists())

    def test_resource_that_becomes_active_after_the_manifest_is_skipped(self):
        d = self.make("t")
        receipt(d, private=True)
        manifest, out = self.inventory_manifest()
        self.handles = ({str(d)}, True)           # a build starts using it
        self.run_cli("apply", "--manifest", str(manifest), "--self-session", SELF, "--out", str(out))
        self.assertTrue(d.exists())
        self.assertEqual(json.loads((out / "gc-audit.jsonl").read_text().splitlines()[0])["action"], "skipped")

    def test_identity_change_after_the_manifest_is_skipped(self):
        d = self.make("t")
        receipt(d, private=True)
        manifest, out = self.inventory_manifest()
        d2 = self.root / "t_new"
        self.make("t_new")
        receipt(d2, private=True)
        import shutil
        shutil.rmtree(d)
        d2.rename(d)                               # same path, different directory
        self.run_cli("apply", "--manifest", str(manifest), "--self-session", SELF, "--out", str(out))
        self.assertTrue(d.exists())

    def test_symlink_swapped_in_after_the_manifest_never_deletes_the_target(self):
        outside = self.root / "precious"
        outside.mkdir()
        (outside / "data").write_text("keep")
        d = self.make("t")
        receipt(d, private=True)
        manifest, out = self.inventory_manifest()
        import shutil
        shutil.rmtree(d)
        d.symlink_to(outside)
        self.run_cli("apply", "--manifest", str(manifest), "--self-session", SELF, "--out", str(out))
        self.assertEqual((outside / "data").read_text(), "keep")

    def test_removal_never_follows_a_link_inside_the_tree(self):
        outside = self.root / "precious2"
        outside.mkdir()
        (outside / "data").write_text("keep")
        d = self.make("t")
        receipt(d, private=True)
        manifest, out = self.inventory_manifest()
        (d / "late-link").symlink_to(outside)     # appears after the manifest; revalidation sees an escaping link
        self.run_cli("apply", "--manifest", str(manifest), "--self-session", SELF, "--out", str(out))
        self.assertEqual((outside / "data").read_text(), "keep")
        self.assertTrue(d.exists())

    def test_verify_flags_changed_entries(self):
        d = self.make("t")
        receipt(d, private=True)
        manifest, out = self.inventory_manifest()
        self.assertEqual(self.run_cli("verify", "--manifest", str(manifest), "--out", str(out))[0], 0)
        self.handles = ({str(d)}, True)
        self.assertEqual(self.run_cli("verify", "--manifest", str(manifest), "--out", str(out))[0], 1)

    def test_manifest_for_a_different_owner_is_refused(self):
        d = self.make("t")
        receipt(d, private=True)
        manifest, out = self.inventory_manifest()
        code, _ = self.run_cli("apply", "--manifest", str(manifest), "--self-session", OTHER, "--out", str(out))
        self.assertNotEqual(code, 0)
        self.assertTrue(d.exists())

    def test_a_comma_separated_owner_list_matches_either_id(self):
        d = self.make("t")
        receipt(d, session=OTHER, private=True)
        ctx = rl.make_ctx(SELF + "," + OTHER, self.sessions)
        self.assertEqual(rl.classify(rl.measure(d, "cargo_target", ctx), ctx)[0], "A")

    def edited(self, manifest, out, mutate):
        data = json.loads(manifest.read_text())
        mutate(data)
        new = out / "manifest-A-edited.json"
        fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(data, handle)
        return new

    def test_tampered_entry_id_is_refused(self):
        d = self.make("t")
        receipt(d, private=True)
        manifest, out = self.inventory_manifest()
        bad = self.edited(manifest, out, lambda m: m["entries"][0].update(id="000000000000"))
        code, _ = self.run_cli("apply", "--manifest", str(bad), "--self-session", SELF, "--out", str(out))
        self.assertNotEqual(code, 0)
        self.assertTrue(d.exists())

    def test_entry_pointing_outside_the_configured_consumers_is_refused(self):
        d, other = self.make("t"), self.make("other")
        receipt(d, private=True)
        receipt(other, private=True)
        manifest, out = self.inventory_manifest()
        import hashlib
        def retarget(m):
            e = m["entries"][0]
            e["path"] = str(other)
            e["realpath"] = os.path.realpath(other)
            e["id"] = hashlib.sha256(str(other).encode()).hexdigest()[:12]
        bad = self.edited(manifest, out, retarget)
        code, _ = self.run_cli("apply", "--manifest", str(bad), "--self-session", SELF, "--out", str(out))
        self.assertNotEqual(code, 0)
        self.assertTrue(other.exists() and d.exists())

    def test_manifest_outside_the_state_dir_or_with_loose_mode_is_refused(self):
        d = self.make("t")
        receipt(d, private=True)
        manifest, out = self.inventory_manifest()
        copy = self.root / "elsewhere.json"
        copy.write_text(manifest.read_text())
        copy.chmod(0o600)
        self.assertNotEqual(self.run_cli("apply", "--manifest", str(copy), "--self-session", SELF, "--out", str(out))[0], 0)
        manifest.chmod(0o644)
        self.assertNotEqual(self.run_cli("apply", "--manifest", str(manifest), "--self-session", SELF, "--out", str(out))[0], 0)
        self.assertTrue(d.exists())

    def test_class_b_entry_modified_since_the_manifest_is_skipped(self):
        d = self.make("t")
        manifest, out = self.inventory_manifest(cls="B")
        entry_id = json.loads(manifest.read_text())["entries"][0]["id"]
        (d / "late-file").write_text("new work")
        os.utime(d, (time.time() + 5, time.time() + 5))
        self.run_cli("apply", "--manifest", str(manifest), "--self-session", SELF, "--out", str(out), "--ids", entry_id)
        self.assertTrue(d.exists())

    def test_a_root_that_contains_a_protected_root_is_class_c(self):
        ctx = rl.make_ctx(SELF, self.sessions)
        rec = {"path": str(rl.HOME.parent), "kind": "cargo_target", "markers": [], "scan_complete": True, "receipt": None}
        self.assertIn("protected-root", rl.classify(rec, ctx)[1])

    def test_unrecognised_manifest_is_refused(self):
        bad = self.root / "bad.json"
        bad.write_text(json.dumps({"schema": 9}))
        self.assertNotEqual(self.run_cli("verify", "--manifest", str(bad))[0], 0)


class ReviewRegressionTests(Fixture):
    """Independent security review of PR #138: each defect has a test that fails on the reviewed head."""
    inventory_manifest = ApplyTests.inventory_manifest

    def test_handle_under_a_symlinked_prefix_is_still_seen(self):
        real = self.root / "real"
        d = real / "t"
        d.mkdir(parents=True)
        (d / "CACHEDIR.TAG").write_text("c")
        receipt(d, private=True)
        (self.root / "via").symlink_to(real)                     # like /tmp -> /private/tmp
        self.handles = ({str(d / "CACHEDIR.TAG")}, True)         # lsof prints the real path
        cls, why = self.classify(self.root / "via" / "t")[0]
        self.assertEqual(cls, "C")
        self.assertIn("active:open-handle-or-cwd", why)

    def test_protected_root_is_matched_case_insensitively(self):
        self.patch(rl, "PROTECTED_ROOTS", (str(self.root / "prot"),))
        ctx = rl.make_ctx(SELF, self.sessions)
        rec = {"path": str(self.root / "PROT"), "kind": "cargo_target", "markers": [], "scan_complete": True, "receipt": None}
        self.assertIn("protected-root", rl.classify(rec, ctx)[1])
        rec["path"] = str(self.root)                              # a root that contains a protected root
        (self.root / "prot").mkdir()
        self.assertIn("protected-root", rl.classify(rec, ctx)[1])

    def test_removal_refuses_a_parent_swapped_for_a_symlink(self):
        parent = self.root / "par"
        (parent / "t").mkdir(parents=True)
        fp = rl.fingerprint(parent / "t")
        victim = self.root / "victim"
        (victim / "t").mkdir(parents=True)
        (victim / "t" / "PRECIOUS").write_text("keep")
        (parent / "t").rmdir()
        parent.rmdir()
        parent.symlink_to(victim)
        with self.assertRaises((SystemExit, OSError)):
            rl.safe_remove(str(parent / "t"), fp)
        self.assertTrue((victim / "t" / "PRECIOUS").exists())

    def test_removal_refuses_a_leaf_swapped_for_another_directory(self):
        d = self.make("t")
        fp = rl.fingerprint(d)
        other = self.root / "other"
        other.mkdir()
        (other / "PRECIOUS").write_text("keep")
        rl.shutil.rmtree(d)
        other.rename(d)
        with self.assertRaises((SystemExit, OSError)):
            rl.safe_remove(str(d), fp)
        self.assertTrue((d / "PRECIOUS").exists())

    def test_a_handle_that_appears_just_before_deletion_stops_it(self):
        d = self.make("t")
        receipt(d, private=True)
        manifest, out = self.inventory_manifest()
        calls = {"n": 0}

        def late():
            calls["n"] += 1
            return ({str(d / "blob")}, True) if calls["n"] >= 2 else (set(), True)
        self.patch(rl, "open_paths", late)
        self.run_cli("apply", "--manifest", str(manifest), "--self-session", SELF, "--out", str(out))
        self.assertTrue(d.exists())
        audit = [json.loads(l) for l in (out / "gc-audit.jsonl").read_text().splitlines()]
        self.assertEqual(audit[-1]["action"], "skipped")

    def test_unknown_session_liveness_fails_closed(self):
        self.patch(rl, "session_from_path", lambda p: OTHER)
        d = self.make("s")
        ctx = rl.make_ctx(SELF, self.root / "no-such-sessions-dir")
        rec = rl.measure(d, "session_scratch", ctx)
        cls, why = rl.classify(rec, ctx)
        self.assertEqual(cls, "C")
        self.assertIn("session-liveness-unknown", why)
        (self.sessions / "bad.json").write_text(json.dumps({"pid": 1, "sessionId": OTHER, "startedAt": "garbage"}))
        ctx = rl.make_ctx(SELF, self.sessions)
        self.assertIn("session-liveness-unknown", rl.classify(rl.measure(d, "session_scratch", ctx), ctx)[1])

    def test_unattributable_scratch_is_class_c_and_uppercase_session_ids_parse(self):
        self.assertEqual(rl.session_from_path("/private/tmp/claude-501/p/" + OTHER.upper() + "/x"), OTHER.upper())
        d = self.make("s")
        cls, why = self.classify(d, kind="session_scratch")[0]
        self.assertEqual(cls, "C")
        self.assertIn("owner-unattributed", why)

    def test_session_ids_compare_case_insensitively_and_a_mismatched_start_is_unknown(self):
        started = int((time.time() - rl.etime_seconds(os.getpid())) * 1000)
        (self.sessions / "a.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": OTHER, "startedAt": started}))
        d = self.make("s")
        self.patch(rl, "session_from_path", lambda p: OTHER.upper())
        ctx = rl.make_ctx(SELF, self.sessions)
        self.assertEqual(rl.classify(rl.measure(d, "session_scratch", ctx), ctx)[0], "C")   # live, only the case differs
        (self.sessions / "a.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": OTHER, "startedAt": started - 10_000_000}))
        ctx = rl.make_ctx(SELF, self.sessions)
        self.assertIn(OTHER, ctx["uncertain_sessions"])          # alive pid, wrong start: liveness cannot be established
        self.assertIn("session-liveness-unknown", rl.classify(rl.measure(d, "session_scratch", ctx), ctx)[1])

    def test_credentials_deep_inside_a_worktree_are_found(self):
        d = self.make("wt")
        deep = d / "apps/web/config/more"
        deep.mkdir(parents=True)
        (deep / ".env.local").write_text("k=v")
        (d / "node_modules/x").mkdir(parents=True)
        ctx = rl.make_ctx(SELF, self.sessions)
        self.assertIn("credential-name", rl.measure(d, "worktree", ctx)["markers"])

    def test_a_failing_git_status_is_unknown_not_clean(self):
        env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")
        repo = self.root / "r"
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, env=env)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x"],
                       cwd=repo, check=True, env=env, capture_output=True)
        (repo / ".git/index").write_bytes(b"corrupt")
        self.assertEqual(rl.worktree_state(repo), "unknown")

    def test_status_takes_no_optional_locks(self):
        seen = []
        real_run = rl.subprocess.run
        self.patch(rl.subprocess, "run", lambda cmd, *a, **k: (seen.append(cmd), real_run(cmd, *a, **k))[1])
        rl.worktree_state(self.make("plain"))
        self.assertTrue(any("--no-optional-locks" in c for c in seen if c and c[0] == "git"))

    def test_a_forged_receipt_is_ignored(self):
        d = self.make("t")
        receipt(d, private=True)
        os.chmod(d / rl.OWNER_RECEIPT, 0o666)                    # anyone could have written it
        self.assertEqual(self.classify(d)[0][0], "B")
        os.chmod(d / rl.OWNER_RECEIPT, 0o600)
        self.assertEqual(self.classify(d)[0][0], "A")
        (d / rl.OWNER_RECEIPT).unlink()
        elsewhere = self.root / "elsewhere.json"
        elsewhere.write_text(json.dumps({"session_id": SELF, "reproducible": True, "private": True}))
        (d / rl.OWNER_RECEIPT).symlink_to(elsewhere)
        self.assertIn(self.classify(d)[0][0], ("B", "C"))         # never A: a linked receipt is not read at all
        self.assertIsNone(rl.read_receipt(d))


class IncrementalScopeTests(Fixture):
    """SPE-162: whole `<target>/<profile>/incremental` directories, class B, never the target, deps or a busy build."""

    def target(self, name="tgt", locks=(".cargo-lock", ".cargo-build-lock")):
        t = self.root / name
        inc = t / "debug/incremental"
        (inc / "crate-abc/s-1").mkdir(parents=True)
        (inc / "crate-abc/s-1/work-product.o").write_bytes(b"x" * 5000)
        (t / "debug/deps").mkdir()
        (t / "debug/deps/libkeep.rlib").write_bytes(b"y" * 100)
        (t / "CACHEDIR.TAG").write_text("c")
        for lock in locks:
            (t / "debug" / lock).write_text("")
        return t, inc

    def manifest(self, inc):
        spec = [["cargo_incremental", [str(inc)]]]
        consumers = self.root / "consumers.json"
        consumers.write_text(json.dumps(spec))
        self.patch(rl, "default_consumers", lambda tmp=None: spec)
        out = self.root / "state"
        code, _ = self.run_cli("inventory", "--self-session", SELF, "--consumers", str(consumers), "--out", str(out),
                               "--sessions-dir", str(self.sessions))
        self.assertEqual(code, 0)
        return next(out.glob("manifest-B-*.json")), out

    def hold(self, path):
        import fcntl
        fd = os.open(path, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)

    def test_an_idle_incremental_directory_is_class_b(self):
        _, inc = self.target()
        cls, why = self.classify(inc, "cargo_incremental")[0]
        self.assertEqual(cls, "B")
        self.assertIn("shared-or-foreign", why)

    def generated(self, inc, names=("agent_id_bound_to_token_test", "credential_store_test", "evidence_ledger_tests",
                                    "secret_scan")):
        """rustc layout: <crate>-<13 base36>/ with s-<a>-<b>-<c> session dirs and s-<a>-<b>.lock files (SPE-176)."""
        shutil.rmtree(inc / "crate-abc", ignore_errors=True)    # the plain fixture's non-generated crate dir
        for i, n in enumerate(names):
            c = inc / ("%s-%013d" % (n, i)).replace("-0", "-a", 1)
            (c / "s-hn0w0a1hoy-0kzvtw0-58velkjf4a000dk65birnb0gs").mkdir(parents=True)
            (c / "s-hn0w0a1hoy-0kzvtw0.lock").write_text("")

    def test_rustc_generated_crate_names_are_not_credential_or_evidence_markers(self):
        _, inc = self.target()
        self.generated(inc)
        cls, why = self.classify(inc, "cargo_incremental")[0]
        self.assertEqual((cls, why), ("B", ["shared-or-foreign"]))

    def test_a_stray_credential_file_in_a_generated_tree_is_still_class_c(self):
        for stray in ("credentials.json", ".env", "server.pem", "id_rsa", "evidence-ledger.json"):
            with self.subTest(stray=stray):
                _, inc = self.target(name="tgt-" + stray.replace(".", "_"))
                self.generated(inc)
                (inc / stray).write_text("")
                self.assertEqual(self.classify(inc, "cargo_incremental")[0][0], "C")

    def test_a_stray_file_inside_a_crate_dir_is_still_class_c(self):
        _, inc = self.target()
        self.generated(inc)
        crate = next(p for p in inc.iterdir() if "token" in p.name)
        (crate / "credentials.json").write_text("")
        cls, why = self.classify(inc, "cargo_incremental")[0]
        self.assertEqual(cls, "C")
        self.assertIn("marker:credential-name", why)

    def test_a_non_generated_directory_keeps_the_name_markers(self):
        _, inc = self.target()
        self.generated(inc)
        (inc / "my_secret_notes").mkdir()
        cls, why = self.classify(inc, "cargo_incremental")[0]
        self.assertEqual(cls, "C")
        self.assertIn("marker:credential-name", why)

    def test_a_symlink_in_a_generated_tree_is_still_class_c(self):
        _, inc = self.target()
        self.generated(inc)
        outside = self.root / "outside"
        outside.mkdir()
        os.symlink(outside, inc / "token_link-0000000000000")
        cls, why = self.classify(inc, "cargo_incremental")[0]
        self.assertEqual(cls, "C")
        self.assertIn("marker:escaping-symlink", why)

    def test_keep_marker_inside_a_generated_tree_is_still_class_c(self):
        _, inc = self.target()
        self.generated(inc)
        (inc / ".ca-keep").write_text("")
        self.assertIn("marker:keep-marker", self.classify(inc, "cargo_incremental")[0][1])

    def test_generated_names_do_not_relax_the_shared_cargo_target_kind(self):
        t = self.root / "plain-target"
        (t / "debug").mkdir(parents=True)
        (t / "debug/credentials.json").write_text("")
        cls, why = self.classify(t, "cargo_target")[0]
        self.assertEqual(cls, "C")
        self.assertIn("marker:credential-name", why)

    def test_generated_incremental_tree_still_blocked_by_open_handle(self):
        _, inc = self.target()
        self.generated(inc)
        self.handles = ({str(inc / "credential_store_test-a000000000001")}, True)
        self.assertEqual(self.classify(inc, "cargo_incremental")[0][0], "C")

    tree_ids = iter(range(1000))

    def tree(self, **kw):
        _, inc = self.target(name="tgt-%d" % next(self.tree_ids))
        self.generated(inc)
        self.assertTrue(rl.is_generated_incremental_tree(inc))
        self.assertTrue(rl.is_generated_incremental_tree(inc, **kw))
        return inc, next(p for p in sorted(inc.iterdir()) if "token" in p.name)

    def test_tree_check_rejects_each_structural_deviation(self):
        sess = "s-hn0w0a1hoy-0kzvtw0-58velkjf4a000dk65birnb0gs"
        outside = self.root / "outside"
        outside.mkdir()

        def symlinked_session(c):
            shutil.rmtree(c / sess)
            os.symlink(outside, c / sess)

        def fifo(c):
            os.mkfifo(c / sess / "dep-graph.bin")

        def deeper(c):
            (c / sess / "sub").mkdir()

        def unknown(c):
            (c / sess / "credentials.json").write_text("")

        def symlinked_file(c):
            os.symlink(outside, c / sess / "dep-graph.bin")

        def oversize_lock(c):
            (c / "s-hn0w0a1hoy-0kzvtw0.lock").write_bytes(b"x" * 4097)

        def lock_is_symlink(c):
            (c / "s-hn0w0a1hoy-0kzvtw0.lock").unlink()
            os.symlink(outside, c / "s-hn0w0a1hoy-0kzvtw0.lock")

        def empty_crate(c):
            (c.parent / "empty_crate-0000000000000").mkdir()

        def unreadable(c):
            c.chmod(0)
            self.addCleanup(c.chmod, 0o700)

        for fn in (symlinked_session, fifo, deeper, unknown, symlinked_file, oversize_lock, lock_is_symlink, empty_crate,
                   unreadable):
            with self.subTest(case=fn.__name__):
                inc, crate = self.tree()
                fn(crate)
                self.assertFalse(rl.is_generated_incremental_tree(inc))

    def test_tree_check_accepts_known_session_files_and_lock_only_crates(self):
        inc, crate = self.tree()
        for name in ("dep-graph.bin", "query-cache.bin", "work-products.bin", "metadata.rmeta", "a" * 25 + ".o"):
            (crate / "s-hn0w0a1hoy-0kzvtw0-58velkjf4a000dk65birnb0gs" / name).write_text("x")
        lock_only = inc / "lock_only-0000000000001"
        lock_only.mkdir()
        (lock_only / "s-hn0w0a1hoy-0kzvtw1.lock").write_text("")
        self.assertTrue(rl.is_generated_incremental_tree(inc))

    def test_tree_check_fails_closed_on_entry_budget(self):
        inc, _ = self.tree()
        self.assertFalse(rl.is_generated_incremental_tree(inc, limit=3))

    SESS = "s-hn0w0a1hoy-0kzvtw0-58velkjf4a000dk65birnb0gs"

    def test_tree_check_lock_and_object_boundaries(self):
        cases = (("lock 0 bytes", "s-hn0w0a1hoy-0kzvtw0.lock", b"", True),
                 ("lock 1 byte", "s-hn0w0a1hoy-0kzvtw0.lock", b"x", False))
        for label, name, data, ok in cases:
            with self.subTest(case=label):
                inc, crate = self.tree()
                (crate / name).write_bytes(data)
                self.assertEqual(rl.is_generated_incremental_tree(inc), ok)
        for label, name, ok in (("o 25", "a" * 25 + ".o", True), ("o 24", "a" * 24 + ".o", False),
                                ("o 26", "a" * 26 + ".o", False), ("o upper", "A" * 25 + ".o", False),
                                ("empty o", "", False)):
            with self.subTest(case=label):
                inc, crate = self.tree()
                (crate / self.SESS / (name or "a" * 25 + ".o")).write_bytes(b"" if not name else b"x")
                self.assertEqual(rl.is_generated_incremental_tree(inc), ok)

    def test_tree_check_rejects_uppercase_and_unexpected_suffix_names(self):
        for label, rename in (("upper crate", lambda c: c.rename(c.parent / c.name.upper())),
                              ("other suffix", lambda c: (c / self.SESS).rename(c / (self.SESS + "-old"))),
                              ("upper session", lambda c: (c / self.SESS).rename(c / self.SESS.upper()))):
            with self.subTest(case=label):
                inc, crate = self.tree()
                rename(crate)
                self.assertFalse(rl.is_generated_incremental_tree(inc))

    def test_tree_check_accepts_rustcs_working_session_suffix(self):
        inc, crate = self.tree()
        (crate / self.SESS).rename(crate / (self.SESS + "-working"))   # 22 such dirs exist in the real tree
        self.assertTrue(rl.is_generated_incremental_tree(inc))

    def test_tree_check_deadline_is_the_only_reason_a_valid_tree_fails(self):
        def valid(shape):
            _, inc = self.target(name="tgt-dl-%d" % next(self.tree_ids))
            shutil.rmtree(inc / "crate-abc")
            if shape == "outer":
                for i in range(100):
                    c = inc / ("c%03d-%013d" % (i, i))
                    c.mkdir()
                    (c / "s-hn0w0a1hoy-0kzvtw0.lock").write_text("")
            else:
                c = inc / "one-0000000000000"
                c.mkdir()
                if shape == "inner":
                    for i in range(100):
                        (c / ("s-hn0w0a1hoy-%07d.lock" % i)).write_text("")
                else:
                    (c / self.SESS).mkdir()
                    for i in range(100):
                        (c / self.SESS / ("%025d.o" % i)).write_text("x")
            return inc

        for shape in ("outer", "inner", "session"):
            with self.subTest(shape=shape):
                inc = valid(shape)
                self.assertTrue(rl.is_generated_incremental_tree(inc, seconds=100, clock=lambda: 0))
                self.assertFalse(rl.is_generated_incremental_tree(inc, seconds=-1, clock=lambda: 0))

    def test_never_class_a_even_with_a_private_receipt(self):
        _, inc = self.target()
        receipt(inc, private=True)
        self.assertEqual(self.classify(inc, "cargo_incremental")[0][0], "B")

    def test_held_build_lock_is_class_c(self):
        t, inc = self.target()
        self.hold(t / "debug/.cargo-lock")
        cls, why = self.classify(inc, "cargo_incremental")[0]
        self.assertEqual(cls, "C")
        self.assertIn("active:build-lock-held", why)

    def test_missing_build_lock_fails_closed(self):
        _, inc = self.target(locks=())
        cls, why = self.classify(inc, "cargo_incremental")[0]
        self.assertEqual(cls, "C")
        self.assertIn("build-lock-unverifiable", why)

    def test_open_handle_inside_is_class_c(self):
        _, inc = self.target()
        self.handles = ({str(inc / "crate-abc/s-1/work-product.o")}, True)
        self.assertEqual(self.classify(inc, "cargo_incremental")[0][0], "C")

    def test_keep_marker_on_the_target_is_class_c(self):
        t, inc = self.target()
        (t / ".ca-keep").write_text("")
        cls, why = self.classify(inc, "cargo_incremental")[0]
        self.assertEqual(cls, "C")
        self.assertIn("marker:keep-marker", why)

    def test_directory_that_is_not_below_a_cargo_target_is_class_c(self):
        d = self.root / "elsewhere/debug/incremental"
        d.mkdir(parents=True)
        (d.parent / ".cargo-lock").write_text("")
        cls, why = self.classify(d, "cargo_incremental")[0]
        self.assertEqual(cls, "C")
        self.assertIn("not-a-cargo-incremental-dir", why)

    def test_a_directory_not_named_incremental_is_class_c(self):
        t, _ = self.target()
        cls, why = self.classify(t / "debug/deps", "cargo_incremental")[0]
        self.assertEqual(cls, "C")
        self.assertIn("not-a-cargo-incremental-dir", why)

    def test_default_consumers_find_the_shared_and_isolated_incremental_dirs(self):
        home = self.root / "home"
        wanted = [".cargo/shared-target/debug/incremental", ".cargo/shared-target/release/incremental",
                  ".cargo/nda-targets/t1/debug/incremental", ".cargo/isolated-targets/x/debug/incremental"]
        for name in wanted:
            (home / name).mkdir(parents=True)
        (home / ".cargo/shared-target/debug/deps").mkdir()
        self.patch(rl, "HOME", home)
        spec = dict(rl.default_consumers(self.root / "tmp"))["cargo_incremental"]
        found = {hit for kind, hit, _ in rl.discover([("cargo_incremental", spec)]) if hit.startswith(str(home))}
        self.assertEqual(found, {str(home / n) for n in wanted})

    def test_apply_needs_explicit_ids_and_removes_only_the_named_directory(self):
        t, inc = self.target()
        manifest, out = self.manifest(inc)
        code, _ = self.run_cli("apply", "--manifest", str(manifest), "--self-session", SELF, "--out", str(out))
        self.assertNotEqual(code, 0)
        self.assertTrue(inc.exists())
        entry = json.loads(manifest.read_text())["entries"][0]
        self.run_cli("apply", "--manifest", str(manifest), "--self-session", SELF, "--out", str(out), "--ids", entry["id"])
        self.assertFalse(inc.exists())
        self.assertTrue((t / "debug/deps/libkeep.rlib").exists())
        self.assertTrue((t / "debug/.cargo-lock").exists())

    def test_apply_skips_when_a_build_starts_after_the_manifest(self):
        t, inc = self.target()
        manifest, out = self.manifest(inc)
        entry = json.loads(manifest.read_text())["entries"][0]
        self.hold(t / "debug/.cargo-build-lock")
        self.run_cli("apply", "--manifest", str(manifest), "--self-session", SELF, "--out", str(out), "--ids", entry["id"])
        self.assertTrue((inc / "crate-abc/s-1/work-product.o").exists())

    def test_apply_dry_run_removes_nothing(self):
        _, inc = self.target()
        manifest, out = self.manifest(inc)
        entry = json.loads(manifest.read_text())["entries"][0]
        self.run_cli("apply", "--manifest", str(manifest), "--self-session", SELF, "--out", str(out), "--ids", entry["id"], "--dry-run")
        self.assertTrue(inc.exists())

    def test_locks_are_released_after_apply(self):
        import fcntl
        t, inc = self.target()
        manifest, out = self.manifest(inc)
        entry = json.loads(manifest.read_text())["entries"][0]
        self.run_cli("apply", "--manifest", str(manifest), "--self-session", SELF, "--out", str(out), "--ids", entry["id"])
        fd = os.open(t / "debug/.cargo-lock", os.O_RDONLY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_symlinked_ancestor_is_class_c(self):
        t, inc = self.target("real-target")
        link = self.root / "linked-target"
        link.symlink_to(t)
        cls, why = self.classify(link / "debug/incremental", "cargo_incremental")[0]
        self.assertEqual(cls, "C")
        self.assertIn("symlinked-ancestor", why)

    def test_lock_file_that_is_a_symlink_is_not_followed(self):
        t, inc = self.target(locks=())
        real_lock = self.root / "elsewhere-lock"
        real_lock.write_text("")
        (t / "debug/.cargo-lock").symlink_to(real_lock)
        self.assertEqual(self.classify(inc, "cargo_incremental")[0][0], "C")     # fails closed, the link is never opened

    def test_apply_itself_takes_the_lock_even_if_revalidation_missed_the_build(self):
        t, inc = self.target()
        manifest, out = self.manifest(inc)
        entry = json.loads(manifest.read_text())["entries"][0]
        self.patch(rl, "incremental_blockers", lambda root: [])      # a build that starts after revalidation
        self.hold(t / "debug/.cargo-lock")
        self.run_cli("apply", "--manifest", str(manifest), "--self-session", SELF, "--out", str(out), "--ids", entry["id"])
        self.assertTrue((inc / "crate-abc/s-1/work-product.o").exists())

    def test_keep_marker_on_the_profile_directory_is_class_c(self):
        t, inc = self.target()
        (t / "debug/.ca-keep").write_text("")
        cls, why = self.classify(inc, "cargo_incremental")[0]
        self.assertEqual(cls, "C")
        self.assertIn("marker:keep-marker", why)

    def test_a_target_owned_by_someone_else_is_class_c(self):
        t, inc = self.target()
        self.patch(rl.os, "getuid", lambda: os.stat(t).st_uid + 1)
        self.assertIn("target-not-owned", rl.incremental_blockers(str(inc)))

    def test_lock_misses_do_not_leak_descriptors(self):
        t, inc = self.target()
        self.hold(t / "debug/.cargo-lock")
        before = len(os.listdir("/dev/fd"))
        for _ in range(20):
            rl.take_build_locks(str(t / "debug"))
        self.assertLessEqual(len(os.listdir("/dev/fd")), before + 1)

    def test_a_large_incremental_tree_is_not_failed_closed_by_the_marker_scan(self):
        _, inc = self.target()
        for i in range(30):
            (inc / ("crate-%d/s-1" % i)).mkdir(parents=True)
        cls, why = self.classify(inc, "cargo_incremental")[0]
        self.assertEqual(cls, "B", why)


if __name__ == "__main__":
    unittest.main()
