#!/usr/bin/env python3
"""Structurally validated owner pull-request merge runner (SPE-118, Option A).

  owner-merge-runner.py --repo OWNER/NAME --pr N --expect-head SHA40 --review-evidence PATH [--dry-run]

The allowlist (~/.claude/owner-merge-runner-allowlist.json) and the audit log
(~/.claude/audit/owner-merge-runner.jsonl) are fixed paths with no CLI override; only the module API
(used by tests) can pass others. The allowlist must be owned by the current user, not a symlink, not
group/world-writable, and outside any git worktree.

Structured arguments only. Every input is validated by a strict regex before use, gh is started with
fixed argv lists (shell=False), and the single mutating call is exactly:

  gh pr merge N --repo OWNER/NAME --merge --match-head-commit SHA

Never --admin, --squash, --rebase, --auto or --delete-branch. A refusal, denial or error is recorded and
the runner exits nonzero; it never retries, never tries another route, and never touches settings.
The review evidence file is produced by an independent review; the runner only reads it.

Exit codes: 0 success (or validated dry run), 2 refused by a guard, 3 denied by gh, 4 error,
5 unverified (merge ran but the read-back did not show MERGED), 6 final audit record not written
(the outcome is on stderr), 7 the PR is MERGED but its base differs from the reviewed base
(INCIDENT: POSSIBLE MERGE TO UNREVIEWED BASE; treat as a security incident), 8 unexpected internal
error (audited, fail closed; if a merge had been attempted the record says it may have executed), 64 usage error.
"""
import argparse
import calendar
import hashlib
import unicodedata
import urllib.parse
import hmac
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time

EXIT_OK, EXIT_REFUSED, EXIT_DENIED, EXIT_ERROR, EXIT_UNVERIFIED, EXIT_AUDIT, EXIT_BASE_MISMATCH, EXIT_INTERNAL, \
    EXIT_USAGE = 0, 2, 3, 4, 5, 6, 7, 8, 64
INCIDENT = "POSSIBLE MERGE TO UNREVIEWED BASE"

REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/(?!\.{1,2}\Z)[A-Za-z0-9._-]{1,100}")
PR_RE = re.compile(r"[1-9][0-9]{0,8}")
SHA_RE = re.compile(r"[0-9a-f]{40}")
MAC_RE = re.compile(r"[0-9a-f]{64}")
HTTP_TOKEN_RE = re.compile(r"HTTP ([^\s:)]*)")
STATUS_RE = re.compile(r"[0-9]{3}")
BRANCH_RE = re.compile(r"[A-Za-z0-9._/-]{1,200}")
READ_PATHS = (re.compile(r"repos/([A-Za-z0-9-]+/[A-Za-z0-9._-]+)/rules/branches/([A-Za-z0-9._/-]{1,200})\?per_page=100"),
              re.compile(r"repos/([A-Za-z0-9-]+/[A-Za-z0-9._-]+)/branches/([A-Za-z0-9._/-]{1,200})/protection"),
              re.compile(r"repos/([A-Za-z0-9-]+/[A-Za-z0-9._-]+)/rulesets/([1-9][0-9]{0,11})"))
JOB_URL_RE = re.compile(r"https://github\.com/([A-Za-z0-9-]+/[A-Za-z0-9._-]+)/actions/runs/[0-9]{1,15}/job/([0-9]{1,15})")
CHECK_RUNS_RE = re.compile(r"repos/([A-Za-z0-9-]+/[A-Za-z0-9._-]+)/commits/([0-9a-f]{40})/check-runs\?check_name=([A-Za-z0-9%._~-]{1,300})&per_page=100")
JOB_PATH_RE = re.compile(r"repos/([A-Za-z0-9-]+/[A-Za-z0-9._-]+)/actions/jobs/([0-9]{1,15})")
# SPE-159: read paths for the path-filtered-skip proof (see path_filtered_skips). Anchored; one run and its jobs only.
RUN_PATH_RE = re.compile(r"repos/([A-Za-z0-9-]+/[A-Za-z0-9._-]+)/actions/runs/([0-9]{1,15})")
RUN_JOBS_RE = re.compile(r"repos/([A-Za-z0-9-]+/[A-Za-z0-9._-]+)/actions/runs/([0-9]{1,15})/jobs\?per_page=100")
JOB_RUN_URL_RE = re.compile(r"https://github\.com/([A-Za-z0-9-]+/[A-Za-z0-9._-]+)/actions/runs/([0-9]{1,15})/job/([0-9]{1,15})")
WORKFLOW_PATH_RE = re.compile(r"(\.github/workflows/[A-Za-z0-9._-]+\.ya?ml)(@[A-Za-z0-9._/-]{1,200})?")
TRUSTED_RUN_EVENTS = {"pull_request", "workflow_dispatch", "push"}
# A required check may be exempted only if it never executed (see unavailable_checks); these are the verdicts a
# never-started hosted job shows. SKIPPED, TIMED_OUT, NEUTRAL, ACTION_REQUIRED and every other verdict stay blockers.
NOT_EXECUTED_VERDICTS = {"FAILURE", "STARTUP_FAILURE", "CANCELLED"}
# SPE-592 (FOUNDER-20261228-MERGE-GATE-REFORM item 2): in a private repository an analysis that never produced a result is
# NOT_VERIFIED and does not block. Same constants and rule as owner-merge-gate.py (the parity test pins both).
SONAR_CHECK_NAME = "SonarCloud Code Analysis"
SONAR_UNAVAILABLE_CONCLUSIONS = frozenset({"CANCELLED", "TIMED_OUT", "STALE"})
# SPE-259: the never-started proof also needs GitHub's own billing annotation (same text as owner-merge-gate.py BILLING_TEXT).
ANNOTATIONS_RE = re.compile(r"repos/([A-Za-z0-9-]+/[A-Za-z0-9._-]+)/check-runs/([0-9]{1,15})/annotations\?per_page=100")
BILLING_TEXT = "recent account payments have failed or your spending limit needs to be increased"
SIBLING_CANCEL_RE = re.compile(r'The strategy configuration was canceled because "([^"]+)" failed')
# A hosted job name that carries an OS label is covered by a local run only on that platform (sys.platform prefix).
HOSTED_PLATFORMS = (("macos", "darwin"), ("ubuntu", "linux"), ("linux", "linux"), ("windows", "win32"))
LOCAL_CI_KEYS = {"classification", "head", "run_at", "checks"}
LOCAL_CI_CHECK_KEYS = {"name", "exit_code", "tests"}
# SPE-259 hosted_equivalents: a local check may also state the platform it genuinely ran on (the recorder proves it with a nonce
# probe, owner-merge-local-ci.py). Evidence without it is treated as run on the evidence host's own platform.
LOCAL_CI_OPTIONAL_CHECK_KEYS = {"platform", "arch"}
EXEC_PLATFORMS = ("darwin", "linux", "win32")
# The CPU architecture a check proved (owner-merge-local-ci.py four-token probe). Pinned equal to owner-merge-gate.py by tests.
EXEC_ARCHS = ("x86_64", "aarch64")
# Architecture hints a hosted job name may carry (whole tokens, so "alarm" never counts). x86 and x64 both mean x86_64.
HOSTED_ARCH_TOKENS = {"arm": "aarch64", "arm64": "aarch64", "aarch64": "aarch64", "x64": "x86_64", "x86": "x86_64", "amd64": "x86_64"}
PLAN_LIMIT_RE = re.compile(r"Upgrade to GitHub Pro or make this repository public")
CAPABILITIES = {"server-enforced", "private-free-app-level"}
TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
REVIEWER_KINDS = {"human", "independent-agent"}
MAX_EVIDENCE_AGE_HOURS = 168
MIN_KEY_BYTES = 32
LOGIN_RE = re.compile(r"(app/)?[A-Za-z0-9][A-Za-z0-9-]{0,38}(\[bot\])?")

PR_FIELDS = ("state,isDraft,author,baseRefName,headRefName,headRefOid,isCrossRepository,mergeable,"
             "mergeStateStatus,reviewDecision,reviews,statusCheckRollup,files,commits,title")
READBACK_FIELDS = "state,mergeCommit,baseRefName"

BOT_LOGINS = {"dependabot", "renovate"}
BOT_BRANCH = re.compile(r"(dependabot|renovate)/")
# Pinned equal to the gate's DEP_FILES by tests/test-owner-merge-runner.py: the runner must not classify a bot PR as class B
# on weaker evidence than the gate does (ADR-0024, PR 1).
DEP_FILES = re.compile(
    r"(^|.*/)(package\.json|package-lock\.json|npm-shrinkwrap\.json|pnpm-lock\.yaml|yarn\.lock|poetry\.lock|uv\.lock|"
    r"pyproject\.toml|requirements[\w.-]*\.txt|Pipfile(\.lock)?|Cargo\.(toml|lock)|go\.(mod|sum)|Gemfile(\.lock)?|"
    r"composer\.(json|lock)|pom\.xml|build\.gradle(\.kts)?|gradle\.lockfile|mise\.toml|\.pre-commit-config\.yaml|Dockerfile)")
DECISIVE = {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}
SECRET_RE = re.compile(
    r"gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}"
    r"|(?i:\bauthorization)\s*[=:][^\r\n]*"  # the whole header value, scheme included
    r"|(?i:\b(?:bearer|basic)\s+)[^\s\"']+"
    r"|(?i:\b(?:token|password|passwd|secret|api[_-]?key|apikey|access[_-]?token)\b)\s*[=:]\s*"
    r"(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\r\n]*)")  # quoted value (spaces included) or to end of line
DENIAL_RE = re.compile(r"permission|denied|forbidden|not authori[sz]ed|HTTP 40[13]|must have|"
                       r"protected branch|required status|review is required|not allowed", re.I)
DEFAULT_AUDIT = os.path.join(os.path.expanduser("~"), ".claude", "audit", "owner-merge-runner.jsonl")
DEFAULT_ALLOWLIST = os.path.join(os.path.expanduser("~"), ".claude", "owner-merge-runner-allowlist.json")
TRUSTED_ASSOC = {"OWNER", "MEMBER", "COLLABORATOR"}


class Refused(Exception):
    """A guard refused; carries every reason found."""

    def __init__(self, reasons):
        super().__init__("; ".join(reasons))
        self.reasons = list(reasons)


def scrub(text):
    return SECRET_RE.sub("[redacted]", str(text))[:300]


def gh_error(err, stage):
    """The only thing ever stored about a gh failure: our own stage name, a parsed three-digit HTTP status
    and a fixed category. No stderr text, excerpt or digest of it is kept anywhere."""
    status = http_status(str(err))
    category = ("denied" if status in ("401", "403") else "not-found" if status == "404"
                else "error" if status else "unreadable")
    return f"gh failure stage={stage} status={status or 'unknown'} category={category}"


MERGE_METHOD_FLAGS = {"merge": "--merge", "squash": "--squash"}  # the one place a merge method becomes a flag


# --- Squash method selection and message (SPE-213, pure; not wired into any merge yet) -------------------------------------
JIRA_KEY_RE = re.compile(r"[A-Z][A-Z0-9]{1,9}-[1-9][0-9]{0,6}")
SQUASH_BRANCH_RE = re.compile(r"[A-Za-z0-9._-]+/(" + JIRA_KEY_RE.pattern + r")/[a-z]+/[a-z0-9_]+")
SQUASH_TITLE_RE = re.compile(r"\[(" + JIRA_KEY_RE.pattern + r")\] ([^\x00-\x7f]{1,12}) \(([a-z0-9._-]{1,40})\): (\S(?:.{0,97}\S)?)")
HISTORY_HEAD_PREFIXES = ("fwdport/", "lineint/", "promote/")  # release-line.py heads: a squash would drop their provenance trailers
BOT_HEAD_RE = re.compile(r"(dependabot|renovate)/")
UNSAFE_TITLE_RE = re.compile(r"[\x00-\x1f\x7f-\x9f`$\\\"'\u061c\u200b\u200c\u200e\u200f\u2028-\u202e\u2060-\u206f\ufeff]")  # U+200D is allowed only inside the gitmoji, see parse_squash_title


def _gitmoji_ok(g):
    """A gitmoji is symbols (emoji, regional indicators, skin tones) with optional variation selectors and joiners between two
    symbols. Letters, marks on their own, whitespace, format and private-use characters are not a gitmoji."""
    if not 1 <= len(g) <= 12 or g[0] in "\u200d" or g[-1] == "\u200d" or "\u200d\u200d" in g:
        return False
    for i, ch in enumerate(g):
        cat = unicodedata.category(ch)
        if ch == "\u200d":
            if unicodedata.category(g[i - 1]) not in ("So", "Sk", "Mn") or i + 1 >= len(g) or unicodedata.category(g[i + 1]) not in ("So", "Sk"):
                return False
        elif ch in "\ufe0e\ufe0f":
            if i == 0 or unicodedata.category(g[i - 1]) not in ("So", "Sk"):
                return False
        elif cat not in ("So", "Sk"):
            return False
    return True


def parse_squash_title(title):
    """(key, gitmoji, scope, summary) of a safe '[KEY] <gitmoji> (<scope>): <summary>' title, else None."""
    if UNSAFE_TITLE_RE.search(title) or len(title) > 120:
        return None
    t = SQUASH_TITLE_RE.fullmatch(title)
    if not t or not _gitmoji_ok(t.group(2)) or "\u200d" in t.group(4):
        return None
    return t.group(1), t.group(2), t.group(3), t.group(4)


def merge_plan(cfg, head_ref, title, default_branch, version_branches=(), history_prefixes=HISTORY_HEAD_PREFIXES):
    """(method, jira_key, reasons) for one PR. Only a repo that opted in with merge_method=squash is ever planned a squash,
    and then only an ordinary ticketed PR; history-preserving PRs keep --merge; an ordinary PR without a consistent verified
    Jira key is refused rather than merged some other way."""
    if cfg.get("merge_method", "merge") != "squash":
        return "merge", None, []
    # The base is deliberately not an input: an ordinary ticketed PR is squashed into the default branch and into a version
    # branch alike; what keeps history is the kind of head, not where it lands. history_prefixes lets a caller pass the release-line
    # registry's configured prefixes; the default is the three heads release-line.py creates.
    if (head_ref.startswith(tuple(history_prefixes)) or BOT_HEAD_RE.match(head_ref) or head_ref == default_branch
            or head_ref in version_branches):
        return "merge", None, []
    reasons = []
    if UNSAFE_TITLE_RE.search(title) or len(title) > 120:
        return "refuse", None, ["SQUASH_TITLE_UNSAFE: the PR title has control characters, quotes, backticks, $ or is too long"]
    b, t = SQUASH_BRANCH_RE.fullmatch(head_ref), parse_squash_title(title)
    if not b or not t:
        return "refuse", None, ["SQUASH_KEY_MISSING: branch must be <phase>/<KEY>/<type>/<summary> and title '[KEY] <gitmoji> (<scope>): <summary>'"]
    key = b.group(1)
    if t[0] != key:
        reasons.append("SQUASH_KEY_MISMATCH: the branch and the title name different Jira keys")
    if key.split("-")[0] not in (cfg.get("jira_projects") or []):
        reasons.append("SQUASH_KEY_MISMATCH: the Jira project is not one this repo allows")
    return ("refuse", None, reasons) if reasons else ("squash", key, [])


def squash_message(key, title, pr, head, base):
    """(subject, body) for the squash commit: the reviewed title plus the trailers verify checks. Built only from validated parts."""
    t = parse_squash_title(title)
    if not t or t[0] != key:
        raise ValueError("title does not carry the verified key in a safe form")
    subject = f"{t[1]} ({t[2]}): {t[3]} [{key}] (#{pr})"
    return subject, f"Jira: {key}\nPR: #{pr}\nReviewed-Head: {head}\nBase: {base}\n"


def merge_argv(repo, pr, sha, method="merge"):
    """The merge-commit shape: one of the only two mutating commands this program can run."""
    if method != "merge":
        raise KeyError(method)  # a squash is built only by squash_merge_argv, which carries its subject and body
    return ["pr", "merge", pr, "--repo", repo, MERGE_METHOD_FLAGS[method], "--match-head-commit", sha]


def squash_merge_argv(repo, pr, sha, subject, body):
    """The squash shape: the subject and body are built by squash_message from validated parts and re-checked by check_argv."""
    return ["pr", "merge", pr, "--repo", repo, "--squash", "--subject", subject, "--body", body, "--match-head-commit", sha]


def repo_meta_argv(repo):
    return ["api", f"repos/{repo}", "--jq", "{default_branch,allow_squash_merge}"]


def repo_private_argv(repo):
    return ["api", f"repos/{repo}", "--jq", ".private"]


def squash_argv_ok(a):
    """True only for exactly what squash_message would have built for this PR, repo and head."""
    if len(a) != 12 or a != squash_merge_argv(a[4], a[2], a[11], a[7], a[9]):
        return False
    pr, sha, subject, body = a[2], a[11], a[7], a[9]
    m = re.fullmatch(r"(.+) \[(" + JIRA_KEY_RE.pattern + r")\] \(#" + re.escape(pr) + r"\)", subject)
    t = re.fullmatch(r"([^\x00-\x7f]{1,12}) \(([a-z0-9._-]{1,40})\): (\S(?:.{0,97}\S)?)", m.group(1)) if m else None
    if not t or not _gitmoji_ok(t.group(1)) or "\u200d" in t.group(3) or UNSAFE_TITLE_RE.search(subject):
        return False
    lines = body.split("\n")
    return (len(lines) == 5 and lines[4] == "" and lines[0] == f"Jira: {m.group(2)}" and lines[1] == f"PR: #{pr}"
            and lines[2] == f"Reviewed-Head: {sha}" and lines[3].startswith("Base: ")
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}", lines[3][6:]) is not None and ".." not in lines[3])


def pr_view_argv(repo, pr, fields):
    return ["pr", "view", pr, "--repo", repo, "--json", fields]


def rules_argv(repo, base):
    return ["api", f"repos/{repo}/rules/branches/{base}?per_page=100"]


def protection_argv(repo, base):
    return ["api", f"repos/{repo}/branches/{base}/protection"]


def ruleset_argv(repo, rid):
    return ["api", f"repos/{repo}/rulesets/{rid}"]


def check_argv(argv):
    """Fail closed: only the fixed read shapes and the single fixed merge shape may reach gh."""
    a = list(argv)
    if a == ["api", "user"]:
        return "user"
    if len(a) == 7 and a[:2] == ["pr", "view"] and a[3] == "--repo" and a[5] == "--json" \
            and a[6] in (PR_FIELDS, READBACK_FIELDS) \
            and PR_RE.fullmatch(a[2]) and REPO_RE.fullmatch(a[4]):
        return "view"
    if len(a) == 2 and a[0] == "api":
        for rx in READ_PATHS:
            m = rx.fullmatch(a[1])
            if m and REPO_RE.fullmatch(m.group(1)) and ".." not in m.group(2):
                return "protection"
    if len(a) == 2 and a[0] == "api":
        m = JOB_PATH_RE.fullmatch(a[1])
        if m and REPO_RE.fullmatch(m.group(1)):
            return "job"
    if len(a) == 2 and a[0] == "api":
        m = ANNOTATIONS_RE.fullmatch(a[1])
        if m and REPO_RE.fullmatch(m.group(1)):
            return "annotations"
    if len(a) == 2 and a[0] == "api":
        m = CHECK_RUNS_RE.fullmatch(a[1])
        if m and REPO_RE.fullmatch(m.group(1)):
            return "check-runs"
    if len(a) == 2 and a[0] == "api":
        for rx, kind in ((RUN_PATH_RE, "run"), (RUN_JOBS_RE, "run-jobs")):
            m = rx.fullmatch(a[1])
            if m and REPO_RE.fullmatch(m.group(1)):
                return kind
    if len(a) == 8 and a == merge_argv(a[4], a[2], a[7]) and PR_RE.fullmatch(a[2]) \
            and REPO_RE.fullmatch(a[4]) and SHA_RE.fullmatch(a[7]):
        return "merge"
    if len(a) == 4 and a[0] == "api" and REPO_RE.fullmatch(a[1].removeprefix("repos/")) and a == repo_meta_argv(a[1].removeprefix("repos/")):
        return "repo-meta"
    if len(a) == 4 and a[0] == "api" and REPO_RE.fullmatch(a[1].removeprefix("repos/")) and a == repo_private_argv(a[1].removeprefix("repos/")):
        return "repo-private"
    if len(a) == 12 and PR_RE.fullmatch(a[2]) and REPO_RE.fullmatch(a[4]) and SHA_RE.fullmatch(a[11]) and squash_argv_ok(a):
        return "merge"
    raise RuntimeError("refused gh argv outside the fixed shapes")


class SubprocessGh:
    """Runs gh with a fixed argv list and no shell. The path is resolved once by locate_gh."""

    def __init__(self, path):
        self.path = path

    def __call__(self, argv):
        env = dict(os.environ, GH_PROMPT_DISABLED="1", NO_COLOR="1")
        r = subprocess.run([self.path, *argv], capture_output=True, text=True, timeout=120,
                           shell=False, stdin=subprocess.DEVNULL, env=env)
        return r.returncode, r.stdout, r.stderr


def locate_gh():
    path = shutil.which("gh")
    if not path or not os.path.isabs(path) or not os.access(path, os.X_OK):
        raise RuntimeError("gh not found as an absolute executable path")
    return SubprocessGh(path)


class Runner:
    """Wraps an injected `gh(argv) -> (rc, stdout, stderr)` and enforces check_argv on every call."""

    def __init__(self, gh):
        self.gh = gh

    def call(self, argv):
        check_argv(argv)
        return self.gh(list(argv))

    def json(self, argv):
        rc, out, err = self.call(argv)
        if rc != 0:
            raise RuntimeError(gh_error(err, "pr-view"))
        try:
            data = json.loads(out)
        except ValueError:
            raise RuntimeError("gh returned unparseable JSON")
        if not isinstance(data, dict):
            raise RuntimeError("gh returned unexpected JSON shape")
        return data


def norm_bot(login):
    login = (login or "").lower()
    if login.startswith("app/"):
        login = login[4:]
    return login[:-5] if login.endswith("[bot]") else login


def bot_provenance(p, branch, cross):
    """Reasons a PR from an allowlisted bot login is NOT verified dependency-bot provenance (mirrors the gate's bot_provenance;
    any failure makes the PR class C). Anything missing or malformed counts as a failure."""
    bad = []
    author = p.get("author")
    if not isinstance(author, dict) or author.get("is_bot") is not True:
        bad.append("author is not flagged as a bot account")
    if not BOT_BRANCH.match(branch):
        bad.append("branch is not a bot branch")
    if cross:
        bad.append("head is in another repository")
    commits = p.get("commits")
    if not isinstance(commits, list) or not commits:
        bad.append("no commit authorship to verify")
    else:
        if len(commits) >= 100:
            bad.append("commit list may be truncated")
        for c in commits:
            authors = c.get("authors") if isinstance(c, dict) else None
            if not isinstance(authors, list) or any(
                    not isinstance(a, dict) or not isinstance(a.get("login"), str) or norm_bot(a["login"]) not in BOT_LOGINS
                    for a in authors):
                bad.append("a commit on the bot branch was authored by a non-bot or is unreadable")
                break
    files = p.get("files")
    if not isinstance(files, list) or not files or len(files) >= 100:
        bad.append("changed files unknown or truncated")
    elif any(not isinstance(f, dict) or not isinstance(f.get("path"), str) or not DEP_FILES.fullmatch(f["path"]) for f in files):
        bad.append("changes outside dependency manifests")
    return bad


def validate_args(repo, pr, head):
    bad = []
    if not isinstance(repo, str) or not REPO_RE.fullmatch(repo):
        bad.append("--repo is not OWNER/NAME")
    if not isinstance(pr, str) or not PR_RE.fullmatch(pr):
        bad.append("--pr is not a positive integer")
    if not isinstance(head, str) or not SHA_RE.fullmatch(head):
        bad.append("--expect-head is not 40 lowercase hex")
    if bad:
        raise Refused(bad)


def in_git_worktree(path):
    d = os.path.dirname(os.path.realpath(path))
    while True:
        if os.path.lexists(os.path.join(d, ".git")):
            return True
        parent = os.path.dirname(d)
        if parent == d:
            return False
        d = parent


def dir_chain_problems(directory):
    """Every ancestor up to / must be a non-symlink owned by root or us and not group/world-writable
    (a sticky root-owned directory such as /tmp is the only writable exception)."""
    bad = []
    cur = os.path.abspath(directory)
    if os.path.realpath(cur) != cur:
        bad.append("path contains a symlink")
    while True:
        try:
            st = os.lstat(cur)
        except OSError:
            return bad + [f"ancestor {cur} is not readable"]
        if stat.S_ISLNK(st.st_mode):
            bad.append(f"ancestor {cur} is a symlink")
        if st.st_uid not in (0, os.geteuid()):
            bad.append(f"ancestor {cur} is not owned by root or the current user")
        if st.st_mode & 0o022 and not (st.st_mode & stat.S_ISVTX and st.st_uid == 0):
            bad.append(f"ancestor {cur} is group/world-writable")
        parent = os.path.dirname(cur)
        if parent == cur:
            return bad
        cur = parent


def read_trusted_file(path, label, loose_mask, limit=65536):
    """Walk the ancestors, open with O_NOFOLLOW, fstat the descriptor and read from that descriptor.

    loose_mask is the permission bits that must be clear (0o022 for the allowlist, 0o077 for a key file).
    Returns bytes. Never includes file content in an error."""
    path = os.path.abspath(path)
    bad = dir_chain_problems(os.path.dirname(path))
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)  # a FIFO must not hang the open
    except OSError:
        try:
            link = stat.S_ISLNK(os.lstat(path).st_mode)
        except OSError:
            link = False
        raise Refused(bad + ([f"{label} is not a regular non-symlink file"] if link
                             else [f"{label} file missing or unparseable"]))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            bad.append(f"{label} is not a regular non-symlink file")
        if st.st_uid != os.geteuid():
            bad.append(f"{label} is not owned by the current user")
        if st.st_mode & loose_mask:
            bad.append(f"{label} is group/world-writable" if loose_mask == 0o022
                       else f"{label} is readable or writable by group or others")
        if in_git_worktree(path):
            bad.append(f"{label} lives inside a git worktree")
        if bad:
            raise Refused(bad)
        with os.fdopen(fd, "rb") as f:
            fd = None
            return f.read(limit + 1)
    finally:
        if fd is not None:
            os.close(fd)


def load_allowlist(path):
    """Return {"repos": {lowercased OWNER/NAME: raw config}, "evidence_key_file": str|None}."""
    try:
        text = read_trusted_file(path, "allowlist", 0o022).decode("utf-8")
        data = json.loads(text)
    except (UnicodeDecodeError, ValueError):
        raise Refused(["allowlist file missing or unparseable"])
    repos = data.get("repos") if isinstance(data, dict) else None
    key_file = data.get("evidence_key_file") if isinstance(data, dict) else None
    if not isinstance(repos, dict) or not repos or not all(isinstance(k, str) and REPO_RE.fullmatch(k) for k in repos):
        raise Refused(["allowlist must map at least one valid OWNER/NAME to a config"])
    if set(data) - {"repos", "evidence_key_file"}:
        raise Refused(["allowlist has an unknown top-level key"])
    if key_file is not None and (not isinstance(key_file, str) or not os.path.isabs(key_file) or "\0" in key_file):
        raise Refused(["allowlist evidence_key_file must be an absolute path string"])
    return {"repos": {k.lower(): v for k, v in repos.items()}, "evidence_key_file": key_file}


REPO_KEYS = {"required_checks", "reviewers", "require_server_side_protection", "accept_bypass_actors",
             "max_evidence_age_hours", "require_signed_evidence", "local_equivalent_ci",
             "independent_github_reviewers", "protection_capability", "required_local_checks",
             "local_gate_only", "merge_method", "jira_projects", "hosted_equivalents"}


def valid_hosted_equivalents(eq, local_equivalent_ci, required_local):
    """SPE-259: owner-approved map of an exact hosted check name to the local checks (and execution platform) that stand in for it
    when GitHub could not run the job. Per repository only; nothing is enrolled by default. Each mapped check must also be in
    required_local_checks so the evidence loader already proves it present and passing, and a hosted name that carries an OS label
    can only be mapped to that label's platform (a macOS result is never mapped to an ubuntu job)."""
    if not isinstance(eq, dict):
        return False
    if not eq:
        return True
    if local_equivalent_ci is not True or not required_local:
        return False
    for name, spec in eq.items():
        if not (isinstance(name, str) and name.strip() and name == name.strip() and isinstance(spec, dict)
                and {"checks", "platform"} <= set(spec) <= {"checks", "platform", "arch"} and spec["platform"] in EXEC_PLATFORMS
                and spec.get("arch", EXEC_ARCHS[0]) in EXEC_ARCHS):
            return False
        checks = spec["checks"]
        if not (isinstance(checks, list) and checks
                and all(isinstance(c, str) and c.strip() and c == c.strip() and c in required_local for c in checks)
                and len(set(checks)) == len(checks)):
            return False
        if hosted_label_platforms(name) - {spec["platform"]}:
            return False
        if "arch" in spec and hosted_label_archs(name) - {spec["arch"]}:   # a name saying arm64 or x64 cannot map to the other CPU
            return False
    return True


def repo_config(allow, repo):
    """Validated per-repo config. Defaults: protection required, bypass actors not accepted, 24h evidence age,
    signed evidence required exactly when a key file is configured."""
    cfg = allow["repos"].get(repo.lower())
    if cfg is None:
        raise Refused(["repo is not on the allowlist"])
    key_file = allow["evidence_key_file"]
    ok = isinstance(cfg, dict) and set(cfg) <= REPO_KEYS
    # required_checks may be [] only when required_local_checks is non-empty: the local gate then replaces the hosted one.
    # Keep this ahead of, and consistent with, the required_local_checks entry validation below; do not reorder.
    local_gate = ok and isinstance(cfg.get("required_local_checks"), list) and bool(cfg["required_local_checks"])
    for key in ("required_checks", "reviewers"):
        v = cfg.get(key) if ok else None
        ok = ok and isinstance(v, list) and (bool(v) or (key == "required_checks" and local_gate)) \
            and all(isinstance(x, str) and x.strip() and x == x.strip() for x in v)
    prot = cfg.get("require_server_side_protection", True) if ok else True
    # With no hosted checks and no server-side protection the only gate left would be agent-written local evidence.
    ok = ok and not (not cfg["required_checks"] and not prot)
    bypass = cfg.get("accept_bypass_actors", False) if ok else False
    signed = cfg.get("require_signed_evidence", key_file is not None) if ok else True
    age = cfg.get("max_evidence_age_hours", 24) if ok else 24
    lci = cfg.get("local_equivalent_ci", False) if ok else False
    ind = cfg.get("independent_github_reviewers", []) if ok else []
    cap = cfg.get("protection_capability", "server-enforced") if ok else "server-enforced"
    ok = ok and cap in CAPABILITIES and not (cap == "private-free-app-level" and not prot)
    ok = ok and all(isinstance(x, bool) for x in (prot, bypass, signed, lci))
    gate_only = cfg.get("local_gate_only", False) if ok else False
    ok = ok and type(gate_only) is bool
    # local_gate_only drops the hosted-check requirement on the base, so every other guard must be present and strict.
    ok = ok and (not gate_only or (cfg["required_checks"] == [] and local_gate and prot is True
                                   and cap == "server-enforced" and lci is True))
    method = cfg.get("merge_method", "merge") if ok else "merge"
    projects = cfg.get("jira_projects", []) if ok else []
    ok = ok and method in ("merge", "squash") and isinstance(projects, list) \
        and all(isinstance(x, str) and re.fullmatch(r"[A-Z][A-Z0-9]{1,9}", x) for x in projects) and len(set(projects)) == len(projects) \
        and (bool(projects) if method == "squash" else not projects)  # squash needs the projects it may squash for; merge takes none
    rlc = cfg.get("required_local_checks", []) if ok else []
    ok = ok and isinstance(rlc, list) and all(isinstance(x, str) and x.strip() and x == x.strip() for x in rlc) \
        and len(set(rlc)) == len(rlc)
    ok = ok and isinstance(ind, list) and all(isinstance(x, str) and LOGIN_RE.fullmatch(x) for x in ind)
    equivalents = cfg.get("hosted_equivalents", {}) if ok else {}
    ok = ok and valid_hosted_equivalents(equivalents, lci, rlc)
    ok = ok and isinstance(age, int) and not isinstance(age, bool) and 1 <= age <= MAX_EVIDENCE_AGE_HOURS
    ok = ok and not (signed and key_file is None)
    # A platform claim in unsigned evidence could be written by anyone who can write the file; the recorder's probe protects only
    # evidence the recorder produced, so a mapping needs the signature that binds the file to the key holder.
    ok = ok and not (equivalents and not signed)
    if not ok:
        raise Refused(["allowlist config for repo is invalid (needs a non-empty reviewers list and a non-empty required_checks list (which may be empty only when "
                       "required_local_checks is non-empty and require_server_side_protection is not false; local_gate_only is valid only with "
                       "required_checks [], required_local_checks, require_server_side_protection true, "
                       "protection_capability server-enforced and local_equivalent_ci true); "
                       "booleans must be booleans; max_evidence_age_hours 1-%d; require_signed_evidence needs an "
                       "evidence_key_file; hosted_equivalents needs require_signed_evidence)" % MAX_EVIDENCE_AGE_HOURS])
    return {"required_checks": list(cfg["required_checks"]), "reviewers": list(cfg["reviewers"]),
            "require_server_side_protection": prot, "accept_bypass_actors": bypass,
            "max_evidence_age_hours": age, "require_signed_evidence": signed, "local_equivalent_ci": lci,
            "independent_github_reviewers": [x.lower() for x in ind], "protection_capability": cap,
            "required_local_checks": list(rlc), "local_gate_only": gate_only,
            "hosted_equivalents": {k: {"checks": list(v["checks"]), "platform": v["platform"], **({"arch": v["arch"]} if "arch" in v else {})}
                                 for k, v in equivalents.items()},
            "merge_method": method, "jira_projects": list(projects)}


def canonical_evidence(ev):
    body = {k: v for k, v in ev.items() if k != "hmac"}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def evidence_mac(key, ev):
    return hmac.new(key, canonical_evidence(ev), hashlib.sha256).hexdigest()


def load_key(path):
    key = read_trusted_file(path, "evidence key file", 0o077).rstrip(b"\r\n \t")
    if len(key) < MIN_KEY_BYTES or len(key) > 4096:
        raise Refused(["evidence key file has an unusable length"])
    return key


def fresh_ts(value, label, cfg, now):
    """Reasons a timestamp is not acceptable now: malformed, in the future, or older than the repo's age limit."""
    if not isinstance(value, str) or not TS_RE.fullmatch(value):
        return [f"{label} is not YYYY-MM-DDTHH:MM:SSZ"]
    try:
        ts = calendar.timegm(time.strptime(value, "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return [f"{label} is not a valid time"]
    if ts > now + 60:
        return [f"{label} is in the future"]
    if now - ts > cfg["max_evidence_age_hours"] * 3600:
        return [f"{label} is older than max_evidence_age_hours"]
    return []


class LocalChecks(dict):
    """{check name: tests} of validated local_ci evidence; `platforms` and `archs` hold the execution platform and CPU architecture
    a check recorded, if it did."""
    def __init__(self):
        super().__init__()
        self.platforms = {}
        self.archs = {}


def check_local_ci(lc, head, cfg, now):
    """Validate the optional local_ci block of the review evidence (founder LOCAL_EQUIVALENT_CI exception).
    Returns {check name: tests}; raises Refused on any defect. It is pinned to the exact head and as fresh as
    the review itself, and it only ever claims LOCAL_EQUIVALENT_PASS, never CI_PASS."""
    bad = []
    if not isinstance(lc, dict) or set(lc) != LOCAL_CI_KEYS:
        raise Refused(["local_ci evidence is malformed"])
    if lc["classification"] != "LOCAL_EQUIVALENT_PASS":
        bad.append("local_ci classification is not LOCAL_EQUIVALENT_PASS")
    if lc["head"] != head:
        bad.append("local_ci head does not equal the expected head")
    bad += fresh_ts(lc["run_at"], "local_ci run_at", cfg, now)
    out = LocalChecks()
    entries = lc["checks"]
    if not isinstance(entries, list) or not entries:
        raise Refused(bad + ["local_ci checks missing or empty"])
    for e in entries:
        ok = isinstance(e, dict) and LOCAL_CI_CHECK_KEYS <= set(e) <= LOCAL_CI_CHECK_KEYS | LOCAL_CI_OPTIONAL_CHECK_KEYS \
            and isinstance(e["name"], str) and e["name"] and e.get("platform", EXEC_PLATFORMS[0]) in EXEC_PLATFORMS \
            and e.get("arch", EXEC_ARCHS[0]) in EXEC_ARCHS and ("arch" not in e or "platform" in e)
        ok = ok and all(isinstance(e[k], int) and not isinstance(e[k], bool) for k in ("exit_code", "tests"))
        if not ok:
            raise Refused(bad + ["local_ci check entry is malformed"])
        if e["name"] in out:
            bad.append("local_ci lists a check name twice")
        if e["exit_code"] != 0 or e["tests"] < 0:
            bad.append(f"local_ci check {e['name']} did not pass (exit_code must be 0)")
        out[e["name"]] = e["tests"]
        if "platform" in e:
            out.platforms[e["name"]] = e["platform"]
        if "arch" in e:
            out.archs[e["name"]] = e["arch"]
    if bad:
        raise Refused(bad)
    return out


def load_evidence(path, head, repo, pr, base, cfg, key, now):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)  # a FIFO or device must not hang the open or the read
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise Refused(["review evidence is not a regular file"])
            with os.fdopen(fd, "rb") as f:
                fd = None
                raw = f.read(65537)
        finally:
            if fd is not None:
                os.close(fd)
        if len(raw) > 65536:
            raise Refused(["evidence file too large"])
        ev = json.loads(raw.decode("utf-8"))
    except Refused:
        raise
    except (OSError, ValueError):
        raise Refused(["review evidence missing or unparseable"])
    if not isinstance(ev, dict):
        raise Refused(["review evidence is not a JSON object"])
    bad = []
    for k in ("repo", "base", "head", "verdict", "reviewer", "reviewed_at", "reviewer_kind"):
        if not isinstance(ev.get(k), str) or not ev.get(k):
            bad.append(f"evidence field {k} missing or not a string")
    pr_v = ev.get("pr")
    if isinstance(pr_v, bool) or not isinstance(pr_v, (int, str)) or str(pr_v) != pr:
        bad.append("evidence pr missing or mismatched")
    if bad:
        raise Refused(bad)
    if ev["repo"].lower() != repo.lower():
        bad.append("evidence repo mismatch")
    if ev["base"] != base:
        bad.append("evidence base branch does not equal the PR's base branch")
    if ev["head"] != head:
        bad.append("evidence head does not equal the expected head")
    if ev["verdict"] != "PASS":
        bad.append("evidence verdict is not PASS")
    if ev["reviewer"] not in cfg["reviewers"]:
        bad.append("evidence reviewer is not in the allowlisted reviewers for this repo")
    if ev["reviewer_kind"] not in REVIEWER_KINDS:
        bad.append("evidence reviewer_kind is not recognised")
    bad += fresh_ts(ev["reviewed_at"], "evidence reviewed_at", cfg, now)
    if cfg["require_signed_evidence"]:
        mac = ev.get("hmac")
        if key is None or not isinstance(mac, str) or not MAC_RE.fullmatch(mac) \
                or not hmac.compare_digest(mac, evidence_mac(key, ev)):
            bad.append("evidence signature missing or invalid")
    required = cfg.get("required_local_checks") or ()
    if required and "local_ci" not in ev:
        bad.append("required_local_checks is set but the evidence has no local_ci block")
    local = check_local_ci(ev["local_ci"], head, cfg, now) \
        if (cfg["local_equivalent_ci"] or required) and "local_ci" in ev else None
    if required and local is not None:
        absent = [n for n in required if n not in local]
        if absent:
            bad.append("local_ci is missing required local checks: " + ", ".join(absent))
    if bad:
        raise Refused(bad)
    return hashlib.sha256(raw).hexdigest(), local


def require(p, key, kind):
    if key not in p or not isinstance(p[key], kind) or (kind is str and not p[key]):
        raise Refused([f"PR field {key} missing or malformed"])
    return p[key]


def check_entry(c):
    """Return (name, verdict) for a well-formed rollup entry; raise Refused for a malformed one."""
    if not isinstance(c, dict):
        raise Refused(["malformed check entry"])
    if c.get("__typename") == "StatusContext" or ("state" in c and "status" not in c):
        name, verdict = c.get("context"), c.get("state")
    elif c.get("__typename") == "CheckRun" or "status" in c:
        name, status = c.get("name"), c.get("status")
        if not isinstance(status, str) or not status:
            raise Refused(["malformed check entry: no status"])
        verdict = c.get("conclusion") if status == "COMPLETED" else status
    else:
        raise Refused(["malformed check entry: unrecognised shape"])
    if not isinstance(name, str) or not name or not isinstance(verdict, str) or not verdict:
        raise Refused(["malformed check entry: missing name or conclusion/state"])
    return name, verdict


def entry_blocks(name, verdict, required, exempt, skip_ok=frozenset()):
    """The one rule for whether a rollup entry blocks: only SUCCESS, an exempted name, a SKIPPED entry of a
    non-required check, or a SKIPPED entry of a required check in `skip_ok` (path_filtered_skips) does not."""
    return verdict != "SUCCESS" and name not in exempt \
        and not (verdict == "SKIPPED" and (name not in required or name in skip_ok))


def summarize_checks(rollup, required, exempt=frozenset(), skip_ok=frozenset()):
    """Every named required check must be present and SUCCESS; every other entry must also be SUCCESS, except that a
    non-required entry that SKIPPED (a job whose `if:` did not select this event, such as a release job that only runs on
    tag pushes) is not a blocker: it never ran, and it is not one of the allowlisted checks. A required check that
    skipped, and every other non-SUCCESS verdict of any check, still blocks.
    A name in `exempt` (verified never executed, covered by local evidence) may have non-SUCCESS entries.
    A required name in `skip_ok` (a verified path-filtered skip, see path_filtered_skips) may have SKIPPED entries only."""
    seen, bad = {}, []
    for c in rollup:
        name, verdict = check_entry(c)
        seen.setdefault(name, []).append(verdict)
    for name in required:
        if name not in seen:
            bad.append(f"required check {name} is missing")
    for name, verdicts in seen.items():
        for v in verdicts:
            if entry_blocks(name, v, required, exempt, skip_ok):
                bad.append(f"check {name} is {v}")
    return {"total": len(rollup), "required": len(required),
            "path_filtered_skips_ignored": sum(v == "SKIPPED" for n, vs in seen.items() if n in skip_ok and n in required for v in vs),
            "success": sum(v == "SUCCESS" for vs in seen.values() for v in vs), "not_success": len(bad),
            "skipped_ignored": sum(v == "SKIPPED" for n, vs in seen.items() if n not in required and n not in exempt for v in vs)}, bad


def parse_rule_contexts(rules):
    """(context names, ruleset ids) from required_status_checks rules; empty or malformed definitions refuse."""
    names, ids = set(), set()
    for r in rules:
        if not isinstance(r, dict):
            raise Refused(["server-side rules response is malformed"])
        if r.get("type") != "required_status_checks":
            continue
        params = r.get("parameters")
        lst = params.get("required_status_checks") if isinstance(params, dict) else None
        rid = r.get("ruleset_id")
        if not isinstance(lst, list) or not lst or isinstance(rid, bool) or not isinstance(rid, int) or rid <= 0 \
                or not all(isinstance(c, dict) and isinstance(c.get("context"), str) and c["context"] for c in lst):
            raise Refused(["server-side required_status_checks rule is empty or malformed"])
        names.update(c["context"] for c in lst)
        ids.add(rid)
    return names, ids


def parse_protection_contexts(prot):
    if not isinstance(prot, dict):
        raise Refused(["branch protection response is malformed"])
    rsc = prot.get("required_status_checks")
    if rsc is None:
        return set()
    ctx, checks = (rsc.get("contexts", []), rsc.get("checks", [])) if isinstance(rsc, dict) else (None, None)
    if not isinstance(ctx, list) or not isinstance(checks, list) \
            or not all(isinstance(x, str) and x for x in ctx) \
            or not all(isinstance(c, dict) and isinstance(c.get("context"), str) and c["context"] for c in checks):
        raise Refused(["branch protection required_status_checks is malformed"])
    names = set(ctx) | {c["context"] for c in checks}
    if not names:
        raise Refused(["branch protection required_status_checks is empty"])
    return names


def _read_json(runner, argv, what):
    rc, out, err = runner.call(argv)
    if rc != 0:
        return rc, None, err
    try:
        return 0, json.loads(out), err
    except ValueError:
        raise RuntimeError(f"{what} returned unparseable JSON")


def http_status(err):
    """The first `HTTP <token>` in gh's error, only if the whole token is exactly three digits."""
    m = HTTP_TOKEN_RE.search(err)
    return m.group(1) if m and STATUS_RE.fullmatch(m.group(1)) else None


def server_kind(info):
    """What actually backs the merge, as the audit states it."""
    if info.get("server_side") == "local-gate-protected-base":
        return "local-gate-protected-base"
    return info.get("capability", "waived" if info.get("waived") else "server-enforced")


def plan_limited(err):
    """True only for GitHub's own plan-limit refusal (HTTP 403 plus its fixed upgrade sentence); the text is matched
    in memory and never stored."""
    return http_status(err) == "403" and PLAN_LIMIT_RE.search(err) is not None


def check_private_free(runner, repo, base):
    """The honest Private Free contract: server-side protection and rulesets are unavailable on this repository's
    plan, which GitHub itself states for BOTH reads. Returns the capability record, or None when anything else
    happens (a readable or merely unconfigured feature, any other error) so the strict server-side check decides."""
    rc1, _, err1 = runner.call(rules_argv(repo, base))
    rc2, _, err2 = runner.call(protection_argv(repo, base))
    if rc1 != 0 and rc2 != 0 and plan_limited(err1) and plan_limited(err2):
        return {"capability": "private-free-app-level", "server_side": "unavailable-plan-limit"}
    return None


def check_local_gate_base(runner, repo, base):
    """local_gate_only mode: there is no hosted required check, so the base branch itself must be protected. Requires readable
    classic protection (rulesets alone are refused) with enforce_admins on, force-push and deletion off, a required_pull_request_reviews
    object (direct pushes blocked), and no ruleset bypass actor. accept_bypass_actors
    never waives any of this."""
    rc, rules, err = _read_json(runner, rules_argv(repo, base), "gh rules read")
    if rc != 0:
        raise RuntimeError(gh_error(err, "rules-read"))
    if not isinstance(rules, list) or not all(isinstance(r, dict) for r in rules):
        raise Refused(["server-side rules response is malformed"])
    rc, prot, err = _read_json(runner, protection_argv(repo, base), "gh branch protection read")
    if rc != 0:
        if http_status(err) == "404":
            raise Refused(["local_gate_only: the base branch has no branch protection"])
        raise Refused(["local_gate_only: branch protection could not be read"])
    if not isinstance(prot, dict):
        raise Refused(["local_gate_only: branch protection response is malformed"])
    bad = []
    # Without a pull-request requirement a writer could push straight to the base; with enforce_admins on, an
    # object here (even with 0 required approvals) forces every change through a PR.
    prr = prot.get("required_pull_request_reviews")
    pr_ok = isinstance(prr, dict)
    if not pr_ok:
        bad.append("local_gate_only: required_pull_request_reviews is absent or malformed, so direct pushes are not blocked")
    else:
        allow = prr.get("bypass_pull_request_allowances", {})
        # Absent or {} (or empty lists) means nobody may bypass the PR requirement; anything else could push around it.
        if not isinstance(allow, dict) or any(not isinstance(allow.get(k, []), list) or allow.get(k, []) for k in allow):
            bad.append("local_gate_only: bypass_pull_request_allowances names users, teams or apps (or is malformed), "
                       "so they could bypass the pull-request requirement")
            pr_ok = False
    for key, want, what in (("enforce_admins", True, "enforce_admins is not enabled"),
                            ("allow_force_pushes", False, "force pushes are not disabled"),
                            ("allow_deletions", False, "branch deletion is not disabled")):
        sub = prot.get(key)
        if not isinstance(sub, dict) or sub.get("enabled") is not want:
            bad.append(f"local_gate_only: {what} (or the field is missing or malformed)")
    if bad:
        raise Refused(bad)
    # One page only: with 100 or more rules a bypass-bearing ruleset could sit on an unread page.
    if len(rules) >= 100:
        raise Refused(["local_gate_only: 100 or more server-side rules apply to the base; the list may be truncated"])
    # A rule whose ruleset id cannot be read would hide that ruleset's bypass actors, so any such entry refuses.
    if any(type(r.get("ruleset_id")) is not int or r["ruleset_id"] <= 0 for r in rules):
        raise Refused(["local_gate_only: a server-side rule has no valid ruleset_id, so its bypass actors cannot be read"])
    ids = {r["ruleset_id"] for r in rules}
    for rid in sorted(ids):
        rc, detail, _ = _read_json(runner, ruleset_argv(repo, rid), "gh ruleset read")
        actors = detail.get("bypass_actors") if isinstance(detail, dict) else None
        if rc != 0 or not isinstance(actors, list) or not all(isinstance(a, dict) for a in actors):
            raise Refused(["local_gate_only: ruleset bypass actors are unreadable or malformed"])
        if actors:
            raise Refused(["local_gate_only: a ruleset allows bypass actors"])
    return {"contexts": [], "protection": "read", "enforce_admins": True, "bypass": "none", "waivers": [],
            "server_side": "local-gate-protected-base",
            "facts": {"enforce_admins": True, "allow_force_pushes": False, "allow_deletions": False,
                      "pull_request_required": pr_ok,
                      "ruleset_ids": sorted(ids), "bypass_actors": 0}}


def check_server_protection(runner, repo, base, cfg):
    """Require a non-empty server-side set of required status checks that covers every allowlisted
    required check, and refuse when a readable ruleset lists a bypass actor that could apply to us."""
    if cfg.get("local_gate_only"):
        return check_local_gate_base(runner, repo, base)
    rc, rules, err = _read_json(runner, rules_argv(repo, base), "gh rules read")
    if rc != 0:
        raise RuntimeError(gh_error(err, "rules-read"))
    if not isinstance(rules, list):
        raise RuntimeError("gh rules read returned unexpected JSON shape")
    names, ids = parse_rule_contexts(rules)
    rc, prot, err = _read_json(runner, protection_argv(repo, base), "gh branch protection read")
    admins, waivers = "n/a", []
    if rc == 0:
        names |= parse_protection_contexts(prot)
        prot_state = "read"
        ea = prot.get("enforce_admins")
        admins = isinstance(ea, dict) and ea.get("enabled") is True
        if not admins and not cfg["accept_bypass_actors"]:
            raise Refused(["branch protection does not enforce its rules for administrators (enforce_admins); "
                           "set accept_bypass_actors to accept"])
        if not admins:
            admins = "false-accepted"
            waivers.append("enforce_admins_false")
    elif http_status(err) == "404":
        prot_state = "absent"  # only a real HTTP 404 status (the first status token) means no classic protection
    else:
        prot_state = "unreadable"
    if not names:
        if prot_state == "unreadable":
            raise RuntimeError(gh_error(err, "protection-read"))
        raise Refused(["no server-side required status checks on the base branch"])
    if prot_state == "unreadable" and not cfg["accept_bypass_actors"]:
        raise Refused(["branch protection could not be read, so enforce_admins is unverified; "
                       "set accept_bypass_actors to accept"])
    if prot_state == "unreadable":
        admins = "unverified-accepted"
        waivers.append("protection_unreadable")
    missing = [n for n in cfg["required_checks"] if n not in names]
    if missing:
        raise Refused([f"required check {n} is not required server-side" for n in missing])
    risky, unreadable = [], False
    for rid in sorted(ids):
        rc, detail, _ = _read_json(runner, ruleset_argv(repo, rid), "gh ruleset read")
        actors = detail.get("bypass_actors") if isinstance(detail, dict) else None
        if rc != 0 or not isinstance(actors, list) or not all(isinstance(a, dict) for a in actors):
            unreadable = True
            continue
        risky += [str(a.get("actor_type")) for a in actors]  # any listed actor is a bypass; only [] is none
    if unreadable and not cfg["accept_bypass_actors"]:
        raise Refused(["ruleset bypass actors are unreadable or malformed; set accept_bypass_actors to accept"])
    if risky and not cfg["accept_bypass_actors"]:
        raise Refused([f"ruleset allows bypass by {sorted(set(risky))}; set accept_bypass_actors to accept"])
    if risky:
        waivers.append("bypass_actors_present:" + ",".join(sorted(set(risky))))
    if unreadable:
        waivers.append("bypass_unreadable")
    # `bypass` is "none" only when no waiver of any kind was exercised; the waivers list names each one.
    bypass = "none"
    if waivers:
        bypass = "accepted" if risky else ("unreadable-accepted" if unreadable else "protection-waiver-accepted")
    return {"contexts": sorted(names), "protection": prot_state, "enforce_admins": admins,
            "bypass": bypass, "waivers": waivers}


def job_never_ran(runner, repo, job_id, name, head, run_id=None):
    """True only when GitHub reports a completed job for this exact head and name with no steps and no runner, and (when
    given) belonging to the workflow run its details URL names."""
    rc, out, err = runner.call(["api", f"repos/{repo}/actions/jobs/{job_id}"])
    if rc != 0:
        raise RuntimeError(gh_error(err, "job-read"))
    try:
        job = json.loads(out)
    except ValueError:
        raise RuntimeError("gh returned unparseable JSON")
    if not isinstance(job, dict):
        raise RuntimeError("gh returned unexpected JSON shape")
    return (job.get("name") == name and job.get("head_sha") == head and job.get("status") == "completed"
            and job.get("steps") == [] and job.get("runner_id") in (None, 0) and not job.get("runner_name")
            and (run_id is None or job.get("run_id") == int(run_id)))


def actions_runs_of(runner, repo, head, name):
    """The complete check-run listing of this name at this head if every entry belongs to the GitHub Actions app,
    else None. A checks-writing integration could otherwise publish an executed failure under the same name and
    details URL as a never-started job."""
    path = f"repos/{repo}/commits/{head}/check-runs?check_name={urllib.parse.quote(name, safe='')}&per_page=100"
    rc, out, err = runner.call(["api", path])
    if rc != 0:
        raise RuntimeError(gh_error(err, "check-runs-read"))
    try:
        data = json.loads(out)
    except ValueError:
        raise RuntimeError("gh returned unparseable JSON")
    runs = data.get("check_runs") if isinstance(data, dict) else None
    if not isinstance(runs, list) or data.get("total_count") != len(runs) or not runs or len(runs) > 100:
        return None
    if not all(isinstance(r, dict) and r.get("name") == name and r.get("head_sha") == head
               and isinstance(r.get("app"), dict) and r["app"].get("slug") == "github-actions" for r in runs):
        return None
    return runs


def only_actions_runs(runner, repo, head, name):
    """True when actions_runs_of lists only GitHub Actions check runs of this name at this head."""
    return actions_runs_of(runner, repo, head, name) is not None


class Unproven(Exception):
    """A path-filtered-skip proof step failed. Never an error: the skipped required check simply keeps blocking."""


def need(condition):
    if not condition:
        raise Unproven()


def real_id(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def api_object(runner, path, stage):
    rc, out, err = runner.call(["api", path])
    if rc != 0:
        raise RuntimeError(gh_error(err, stage))
    try:
        data = json.loads(out)
    except ValueError:
        raise RuntimeError("gh returned unparseable JSON")
    need(isinstance(data, dict))
    return data


def trusted_run(runner, repo, run_id, head, events):
    """A completed workflow run that is trusted evidence for `head`: a workflow file of this very repository (not a
    fork, not a dynamic run), an allowed event, and exactly the PR head SHA. Returns the run."""
    run = api_object(runner, f"repos/{repo}/actions/runs/{run_id}", "run-read")
    need(run.get("id") == int(run_id) and run.get("head_sha") == head and run.get("status") == "completed")
    need(run.get("event") in events and real_id(run.get("workflow_id")))
    need(isinstance(run.get("path"), str) and WORKFLOW_PATH_RE.fullmatch(run["path"]))
    for key in ("repository", "head_repository"):
        full = (run.get(key) or {}).get("full_name") if isinstance(run.get(key), dict) else None
        need(isinstance(full, str) and full.lower() == repo.lower())
    return run


def steps_executed(job):
    """A job that really ran: steps present, none failed or cancelled, and at least one succeeded."""
    steps = job.get("steps")
    return isinstance(steps, list) and bool(steps) and all(isinstance(s, dict) and s.get("conclusion") in ("success", "skipped")
                                                           for s in steps) \
        and any(s["conclusion"] == "success" for s in steps)


def skip_is_path_filtered(runner, repo, entry, name, head):
    """Prove one SKIPPED required rollup entry is the never-started job of a pull_request run that was gated by a
    sibling job. Returns the skipped job's workflow run."""
    need(entry.get("__typename") == "CheckRun")
    m = JOB_RUN_URL_RE.fullmatch(entry.get("detailsUrl") or "")
    need(m is not None and m.group(1).lower() == repo.lower())
    run_id, job_id = m.group(2), m.group(3)
    job = api_object(runner, f"repos/{repo}/actions/jobs/{job_id}", "job-read")
    need(job.get("id") == int(job_id) and job.get("run_id") == int(run_id) and job.get("name") == name
         and job.get("head_sha") == head and job.get("status") == "completed" and job.get("conclusion") == "skipped"
         and job.get("steps") == [] and job.get("runner_id") in (None, 0) and not job.get("runner_name"))
    run = trusted_run(runner, repo, run_id, head, {"pull_request"})
    need(run.get("conclusion") == "success")
    siblings = api_object(runner, f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100", "run-jobs-read")
    jobs = siblings.get("jobs")
    need(isinstance(jobs, list) and siblings.get("total_count") == len(jobs) and 0 < len(jobs) <= 100)
    need(all(isinstance(j, dict) and j.get("status") == "completed" and j.get("conclusion") in ("success", "skipped")
             and j.get("run_id") == int(run_id) for j in jobs))
    need(any(j.get("id") == job["id"] for j in jobs))
    need(any(j.get("id") != job["id"] and j.get("conclusion") == "success" and steps_executed(j) for j in jobs))
    return run


def passed_in_trusted_run(runner, repo, head, name, skipped_run):
    """True only when this required job really passed on `head` in a trusted run of the SAME workflow as the skip,
    and no other check run of that name at `head` is anything but that success or a skip."""
    runs = actions_runs_of(runner, repo, head, name)
    need(runs is not None)
    passes = 0
    for r in runs:
        need(r.get("status") == "completed" and r.get("conclusion") in ("success", "skipped"))
        if r["conclusion"] == "skipped":
            continue
        need(real_id(r.get("id")))
        job = api_object(runner, f"repos/{repo}/actions/jobs/{r['id']}", "job-read")
        need(job.get("id") == r["id"] and job.get("name") == name and job.get("head_sha") == head
             and job.get("status") == "completed" and job.get("conclusion") == "success" and steps_executed(job)
             and real_id(job.get("run_id")))
        run = trusted_run(runner, repo, job["run_id"], head, TRUSTED_RUN_EVENTS)
        need(run["workflow_id"] == skipped_run["workflow_id"]
             and WORKFLOW_PATH_RE.fullmatch(run["path"]).group(1) == WORKFLOW_PATH_RE.fullmatch(skipped_run["path"]).group(1))
        passes += 1
    need(passes > 0)
    return True


def path_filtered_skips(runner, repo, facts, head, cfg):
    """Required checks whose SKIPPED rollup entries may be ignored (SPE-159, founder decision). A path-filtered
    workflow skips its required job on a docs-only PR; GitHub treats that as green but the rollup keeps the SKIPPED
    entry. A required name qualifies only when ALL hold, and any API error, malformed datum or ambiguity means it
    does not (the skip then blocks exactly as before):
      1. every rollup entry of the name is SKIPPED or SUCCESS (a failure or pending entry is never ignored);
      2. each SKIPPED entry is a CheckRun of this repo whose job is completed/skipped with zero steps and no runner,
         at this head, in a trusted pull_request run that concluded success in which every job is success or skipped
         and at least one other job really executed (the gating `changes`-style job);
      3. the same name has a completed success check run at this head, authored only by the github-actions app
         (every check run of that name at this head is), whose job executed steps and whose workflow run is
         trusted: a workflow file of this repository on the repository itself (no fork), event pull_request,
         workflow_dispatch or push, exact head SHA, and the SAME workflow (workflow_id and file) as the skip.
    It does not prove the skip came from a `paths:` filter rather than another `if:`; it proves the skipped job ran
    green on this exact head in the same workflow, which is the evidence the skip was standing in for."""
    rollup = facts.get("statusCheckRollup")
    if not isinstance(rollup, list):
        return frozenset()
    ok = set()
    for name in cfg["required_checks"]:
        entries = [(c, check_entry(c)[1]) for c in rollup if check_entry(c)[0] == name]
        skipped = [c for c, v in entries if v == "SKIPPED"]
        if not skipped or any(v not in ("SKIPPED", "SUCCESS") for _, v in entries):
            continue
        try:
            runs = [skip_is_path_filtered(runner, repo, c, name, head) for c in skipped]
            need(all(r["workflow_id"] == runs[0]["workflow_id"] for r in runs))
            passed_in_trusted_run(runner, repo, head, name, runs[0])
        except (Unproven, RuntimeError):
            continue
        ok.add(name)
    return frozenset(ok)


HOST_PLATFORM = sys.platform


def hosted_label_platforms(name):
    """Execution platforms (darwin/linux/win32) named by the OS labels of a hosted job name; empty when it names none."""
    low = name.lower()
    return {plat for label, plat in HOSTED_PLATFORMS if label in low}


def hosted_label_archs(name):
    """CPU architectures hinted by whole tokens of a hosted job name (arm64, aarch64, x64, amd64...); empty when it names none."""
    return {HOSTED_ARCH_TOKENS[t] for t in re.split(r"[^a-z0-9]+", name.lower()) if t in HOSTED_ARCH_TOKENS}


def hosted_platform_problem(name, platform=None):
    """A reason when the hosted job name carries an OS label the evidence platform cannot cover, else None. Unless the check's own
    recorded platform is given, the local evidence stands in for a hosted job only on this host's platform."""
    have = HOST_PLATFORM if platform is None else platform
    low = name.lower()
    for label, plat in HOSTED_PLATFORMS:
        if label in low and not have.startswith(plat):   # every label counts: a matrix name naming two platforms needs both covered
            return f"hosted job {name} targets {label}, local evidence is from {have}"
    return None


def billing_cause(runner, repo, job_id):
    """(billing_annotated, canceled_because_of) from the job's check-run annotations. Missing, malformed or possibly
    truncated annotations prove nothing and count as no billing annotation."""
    rc, out, err = runner.call(["api", f"repos/{repo}/check-runs/{job_id}/annotations?per_page=100"])
    if rc != 0:
        raise RuntimeError(gh_error(err, "annotations-read"))
    try:
        notes = json.loads(out)
    except ValueError:
        raise RuntimeError("gh returned unparseable JSON")
    if not isinstance(notes, list) or not notes or len(notes) >= 100 or not all(isinstance(n, dict) for n in notes):
        return False, None
    messages = [str(n.get("message") or "") for n in notes]
    if any(BILLING_TEXT in m.lower() for m in messages):
        return True, None
    found = {m.group(1) for t in messages for m in [SIBLING_CANCEL_RE.search(t)] if m}
    return False, (found.pop() if len(found) == 1 else None)


def recorded_platform(local, name):
    """Platform a local check recorded; a plain mapping (no recorded platforms) counts as run on this host."""
    platforms = getattr(local, "platforms", {})
    if name in platforms:
        return platforms[name]
    h = HOST_PLATFORM
    return "darwin" if h.startswith("darwin") else "win32" if h.startswith("win") else "linux" if h.startswith("linux") else h


def mapped_arch_problem(spec, local):
    """Why the evidence does not carry the CPU architecture a mapping declares, else None. No fall-back to the host's CPU: an
    aarch64 container never stands in for an x86_64 hosted job, and unlabelled evidence proves no architecture."""
    if "arch" not in spec:
        return None
    archs = getattr(local, "archs", {})
    for c in spec["checks"]:
        if archs.get(c) != spec["arch"]:
            have = archs.get(c)
            return (f"architecture mismatch: check {c} recorded " + (f"{have}" if have else "no architecture")
                    + f", the mapping requires {spec['arch']}")
    return None


def local_covers(cfg, local, name, by_set, notes=None):
    """Whether this head's local evidence may stand in for the hosted check `name` (hosted-side proof is separate).
    1. An owner-approved hosted_equivalents entry (SPE-259) decides alone, with no fall-through to the routes below: every mapped
       local check must be present, passing (load_evidence) and must have recorded exactly the required execution platform
       (signed evidence is required for such a repository, see repo_config).
    2. Otherwise the evidence lists a check of the same name, or the repository enrolled required_local_checks. Either way a hosted
       job whose OS label the evidence platform cannot cover is not covered: a macOS run never covers an ubuntu job."""
    spec = cfg.get("hosted_equivalents", {}).get(name)
    if spec is not None:
        # An explicit recorded platform is required: unlike the unmapped routes there is no host fallback, so legacy or
        # unlabelled evidence never counts as proof of the mapped platform.
        platforms = getattr(local, "platforms", {})
        if not all(c in local and platforms.get(c) == spec["platform"] for c in spec["checks"]):
            return False
        problem = mapped_arch_problem(spec, local)
        if problem and notes is not None:
            notes.append(f"hosted check {name}: {problem}")
        return problem is None
    if name in local:
        return not hosted_platform_problem(name, recorded_platform(local, name))
    return by_set and not hosted_platform_problem(name)


def sonar_unavailable(runner, repo, facts, cfg, notes=None):
    """{SONAR_CHECK_NAME} when this private repository's rollup shows that check only as completed CheckRuns that were cancelled,
    timed out or stale, and the check is not required by the allowlist; else empty. A FAILURE (a real quality-gate finding),
    a pending entry, a StatusContext, a required check, a public repository or any API doubt keeps blocking."""
    rollup = facts.get("statusCheckRollup")
    if not isinstance(rollup, list) or SONAR_CHECK_NAME in cfg["required_checks"]:
        return frozenset()
    entries = [c for c in rollup if isinstance(c, dict) and (c.get("name") or c.get("context")) == SONAR_CHECK_NAME]
    if not entries or not all(c.get("__typename") == "CheckRun" and c.get("status") == "COMPLETED"
                              and str(c.get("conclusion") or "").upper() in SONAR_UNAVAILABLE_CONCLUSIONS for c in entries):
        return frozenset()
    rc, out, _ = runner.call(repo_private_argv(repo))
    if rc != 0 or out.strip() != "true":
        return frozenset()
    if notes is not None:
        notes.append(f"NOT_VERIFIED: {SONAR_CHECK_NAME} did not produce a result (private repository); it is not a pass")
    return frozenset({SONAR_CHECK_NAME})


def unavailable_checks(runner, repo, facts, head, cfg, local, notes=None):
    """Checks the LOCAL_EQUIVALENT_CI exception may stand in for (SPE-259, one policy shared with owner-merge-gate.py).
    Hosted side: every non-SUCCESS entry of the check is a GitHub Actions CheckRun of this exact head that GitHub reports
    as never started (completed, zero steps, no runner) AND carries GitHub's billing annotation, or is a matrix job
    cancelled because exactly one billing-blocked job of the same run failed. Local side: the evidence is fresh and
    head-pinned (load_evidence) and either lists the hosted check by name (the owner mapped it explicitly) or the
    repository enrolled required_local_checks, which load_evidence already proved present and passing. A job whose OS
    label this host cannot cover is not exempted by that second route. An executed failure is CI_FAILED and never
    exempted; a required check missing from the rollup is never exempted."""
    if local is None or not cfg["local_equivalent_ci"]:
        return frozenset()
    rollup = facts.get("statusCheckRollup")
    if not isinstance(rollup, list):
        return frozenset()
    by_set = bool(cfg.get("required_local_checks"))
    optional = {check_entry(c)[0] for c in rollup} - set(cfg["required_checks"])
    cause, names = {}, {}
    for name in list(cfg["required_checks"]) + sorted(optional):
        if not local_covers(cfg, local, name, by_set, notes):
            continue
        bad = [(c, verdict) for c in rollup for n, verdict in [check_entry(c)] if n == name and verdict != "SUCCESS"]
        if not bad or not only_actions_runs(runner, repo, head, name):
            continue
        ok = True
        for c, verdict in bad:
            m = JOB_RUN_URL_RE.fullmatch(c.get("detailsUrl") or "") if c.get("__typename") == "CheckRun" else None
            if not (verdict in NOT_EXECUTED_VERDICTS and m is not None and m.group(1).lower() == repo.lower()
                    and job_never_ran(runner, repo, m.group(3), name, head, m.group(2))):
                ok = False
                break
            cause[m.group(3)] = (m.group(2), name, verdict) + billing_cause(runner, repo, m.group(3))
        names[name] = ok
    exempt = set()
    for name, ok in names.items():
        for job_id, (run_id, n, verdict, billing, sibling) in cause.items():
            if n != name or billing:
                continue
            direct = [d for j, d in cause.items() if d[0] == run_id and d[3] and j != job_id
                      and re.sub(r"[^a-z0-9]", "", d[1].lower()) == re.sub(r"[^a-z0-9]", "", str(sibling).lower())]
            ok = ok and verdict == "CANCELLED" and sibling is not None and len(direct) == 1
        if ok:
            exempt.add(name)
    return frozenset(exempt)


def skipped_equivalents(runner, repo, facts, head, cfg, local, notes=None):
    """(path_only, with_billing): required checks a same-named LOCAL equivalent may stand in for although the hosted rollup shows
    a SKIPPED entry (owner rules FOUNDER-1227-FORNX516-B and -VARIANT). A SKIPPED entry is never a success by itself. Any API
    error, malformed datum or ambiguity means the check keeps blocking exactly as before. A name qualifies only when ALL hold:
      1. every SKIPPED entry of the name passes skip_is_path_filtered (a never-started job of a trusted pull_request run at this
         exact head: zero steps, no runner, in a green run whose gating sibling job really executed), all in one workflow;
      2. every other entry of the name is SUCCESS, or a hosted job of this head that never started (zero steps, no runner) and
         carries GitHub's own billing annotation (a sibling-cancel does not count) in a run of the SAME workflow as the skip;
         any other verdict, a missing entry kind, or a non-Actions check run of that name refuses;
      3. the local evidence (load_evidence: fresh, head-pinned, complete, signed where the repository requires it) lists a check
         of exactly the same name that passed, on a platform its OS label allows (no required_local_checks or mapping route).
    The billing entry is optional: a path-proven skip is enough. What the API cannot show is the gating job's outputs; the
    evidence for the skip is the executed sibling plus the green run, and the same-named local pass is what covers the code.
    `path_only` names have no billing entry, `with_billing` names have one."""
    if local is None or not cfg["local_equivalent_ci"]:
        return frozenset(), frozenset()
    rollup = facts.get("statusCheckRollup")
    if not isinstance(rollup, list):
        return frozenset(), frozenset()
    files = facts.get("files")
    if not isinstance(files, list) or len(files) >= 100 or not all(isinstance(f, dict) and isinstance(f.get("path"), str) for f in files) \
            or any(f["path"].startswith(".github/") or f["path"].rsplit("/", 1)[-1] in ("action.yml", "action.yaml")
                   or f.get("changeType") not in ("ADDED", "MODIFIED", "DELETED", "CHANGED") for f in files):
        # Fail closed on the change type: a rename or copy lists only its new path (the old one could have been under .github/),
        # and a missing or unknown type proves nothing.
        # A PR that edits anything under .github/ or any composite action could have made its own skip; an unknown or truncated list proves
        # nothing. Gating scripts outside .github/ are not recognised: the same-named local pass on the exact head is what covers the code.
        return frozenset(), frozenset()
    path_only, with_billing = set(), set()
    for name in cfg["required_checks"]:
        if name in cfg.get("hosted_equivalents", {}):
            continue   # an owner-mapped hosted job is judged by its mapping (platform and architecture pins) only, never by a same-name pass
        if name not in local or hosted_platform_problem(name, recorded_platform(local, name)):
            continue
        entries = [(c, check_entry(c)[1]) for c in rollup if check_entry(c)[0] == name]
        skipped = [c for c, v in entries if v == "SKIPPED"]
        blocked = [c for c, v in entries if v in NOT_EXECUTED_VERDICTS]
        if not skipped or any(v != "SUCCESS" and v != "SKIPPED" and v not in NOT_EXECUTED_VERDICTS for _, v in entries):
            continue
        try:
            listing = actions_runs_of(runner, repo, head, name)
            need(listing is not None)
            blocked_ids = set()
            for c in blocked:
                m = JOB_RUN_URL_RE.fullmatch(c.get("detailsUrl") or "") if c.get("__typename") == "CheckRun" else None
                need(m is not None)
                blocked_ids.add(int(m.group(3)))
            # Every check run of this name at this head is accounted for: completed and skipped or success, or one of the
            # billing-blocked jobs proven below. A failing run missing from the rollup must not hide behind the rest.
            need(all(real_id(r.get("id")) and r.get("status") == "completed"
                     and (r.get("conclusion") in ("skipped", "success") or r["id"] in blocked_ids) for r in listing))
            runs = [skip_is_path_filtered(runner, repo, c, name, head) for c in skipped]
            need(all(r["workflow_id"] == runs[0]["workflow_id"] for r in runs))
            skip_file = WORKFLOW_PATH_RE.fullmatch(runs[0]["path"]).group(1)
            for c in blocked:
                m = JOB_RUN_URL_RE.fullmatch(c.get("detailsUrl") or "") if c.get("__typename") == "CheckRun" else None
                need(m is not None and m.group(1).lower() == repo.lower())
                need(job_never_ran(runner, repo, m.group(3), name, head, m.group(2)))
                need(billing_cause(runner, repo, m.group(3))[0])
                brun = trusted_run(runner, repo, m.group(2), head, TRUSTED_RUN_EVENTS)
                need(brun["workflow_id"] == runs[0]["workflow_id"]
                     and WORKFLOW_PATH_RE.fullmatch(brun["path"]).group(1) == skip_file)
        except (Unproven, RuntimeError):
            continue
        (with_billing if blocked else path_only).add(name)
    return frozenset(path_only), frozenset(with_billing)


def unstable_is_covered(rollup, required, exempt):
    """mergeStateStatus UNSTABLE means only non-required checks are not green. It is acceptable only when something
    was exempted and no rollup entry blocks by the same rule as summarize_checks (so nothing is pending, or an
    executed failure, or a skipped required check)."""
    if not exempt:
        return False
    return not any(entry_blocks(n, v, required, exempt) for n, v in map(check_entry, rollup))


def decide(p, repo, pr, head, me, cfg, exempt=frozenset(), skip_ok=frozenset()):
    """All guards against one PR fact set. Returns (pr_class, checks_summary); raises Refused."""
    bad = []
    state = require(p, "state", str)
    draft = require(p, "isDraft", bool)
    observed = require(p, "headRefOid", str)
    author = require(p, "author", dict).get("login")
    mergeable = require(p, "mergeable", str)
    mss = require(p, "mergeStateStatus", str)
    base = require(p, "baseRefName", str)
    if not BRANCH_RE.fullmatch(base) or ".." in base:
        raise Refused(["PR field baseRefName missing or malformed"])
    branch = require(p, "headRefName", str)
    cross = require(p, "isCrossRepository", bool)
    reviews = require(p, "reviews", list)
    rollup = require(p, "statusCheckRollup", list)
    require(p, "files", list)
    decision = p.get("reviewDecision")
    if "reviewDecision" not in p or not (decision is None or isinstance(decision, str)):
        raise Refused(["PR field reviewDecision missing or malformed"])
    if not isinstance(author, str) or not LOGIN_RE.fullmatch(author):
        raise Refused(["PR author missing or malformed"])
    if state != "OPEN":
        bad.append(f"PR is {state}, not OPEN")
    if draft:
        bad.append("PR is a draft")
    if observed != head:
        bad.append("observed head differs from expected head")
    if mergeable != "MERGEABLE":
        bad.append(f"mergeable is {mergeable}")
    if mss != "CLEAN" and not (mss == "UNSTABLE" and unstable_is_covered(rollup, cfg["required_checks"], exempt)):
        bad.append(f"mergeStateStatus is {mss}")
    latest = {}
    for r in reviews:
        if not isinstance(r, dict) or not isinstance(r.get("author"), dict) or not isinstance(r.get("state"), str) \
                or not isinstance(r["author"].get("login"), str) \
                or not (r.get("commit") is None or isinstance(r.get("commit"), dict)):
            raise Refused(["review entry malformed"])
        who, st = r["author"]["login"], r["state"]
        if st in DECISIVE:
            latest[who.lower()] = (st, (r.get("commit") or {}).get("oid"), r.get("authorAssociation"))
    if decision == "CHANGES_REQUESTED" or any(v[0] == "CHANGES_REQUESTED" for v in latest.values()):
        bad.append("unresolved CHANGES_REQUESTED")
    checks, check_bad = summarize_checks(rollup, cfg["required_checks"], exempt, skip_ok)
    bad += check_bad
    a, me_l = author.lower(), me.lower()
    if a == me_l:
        pr_class = "A"
    elif norm_bot(author) in BOT_LOGINS and not bot_provenance(p, branch, cross):
        pr_class = "B"
        if latest.get(me_l, (None, None))[:2] != ("APPROVED", head):
            bad.append("class B needs an APPROVED review by the authenticated user at the expected head")
    elif norm_bot(author) in BOT_LOGINS or require(p, "author", dict).get("is_bot") is True:
        # Bot-looking author that failed provenance: the gate calls it class C, but the runner never accepts anything it
        # accepted less strictly before (ADR-0024 PR 1), so the authenticated user's own approval at the head stays mandatory,
        # and a bad branch or a fork head stays an outright refusal.
        pr_class = "C"
        if not BOT_BRANCH.match(branch) or cross:
            bad.append("bot PR lacks verified bot branch provenance")
        if latest.get(me_l, (None, None))[:2] != ("APPROVED", head):
            bad.append("bot PR failing provenance needs an APPROVED review by the authenticated user at the expected head")
    else:
        pr_class = "C"
        mine = latest.get(me_l, (None, None))[:2] == ("APPROVED", head)
        trusted = any(who != a and st == "APPROVED" and oid == head and assoc in TRUSTED_ASSOC
                      for who, (st, oid, assoc) in latest.items())
        if cross and not mine:
            bad.append("class C cross-repository PR needs an APPROVED review by the authenticated user at the expected head")
        elif not trusted:
            bad.append("class C needs an APPROVED review at the expected head by a non-author OWNER, MEMBER or COLLABORATOR")
    ind = set(cfg["independent_github_reviewers"])
    if ind and not any(who in ind and who not in (a, me_l) and st == "APPROVED" and oid == head and assoc in TRUSTED_ASSOC
                       for who, (st, oid, assoc) in latest.items()):
        bad.append("needs a GitHub APPROVED review at the expected head from an allowlisted independent reviewer "
                   "who is neither the PR author nor the authenticated user")
    if bad:
        raise Refused(bad)
    return pr_class, checks


def merge_decision(runner, repo, pr, head, base, cfg, facts):
    """('merge',) or ('squash', key, subject, body) for this PR. A repo that has not opted in is always ('merge',) with no extra read.
    A squash needs a consistent Jira key and safe title (merge_plan) and the repository to allow squash merges; otherwise it refuses."""
    if cfg["merge_method"] != "squash":
        return ("merge",)
    meta = runner.json(repo_meta_argv(repo))
    default = meta.get("default_branch")
    if not isinstance(default, str) or not default:
        raise Refused(["SQUASH_REPO_UNREADABLE: the repository's default branch could not be read"])
    method, key, reasons = merge_plan(cfg, facts.get("headRefName") or "", facts.get("title") or "", default)
    if method == "refuse":
        raise Refused(reasons)
    if method == "merge":
        return ("merge",)
    if meta.get("allow_squash_merge") is not True:
        raise Refused(["SQUASH_NOT_ENABLED: the repository does not allow squash merges; the owner enables it once the workflow is verified"])
    subject, body = squash_message(key, facts.get("title") or "", pr, head, base)
    return ("squash", key, subject, body)


def evaluate(runner, repo, pr, head, me, cfg, evidence, key, clock, pin=None):
    """One complete read-and-decide pass. The base branch comes from the first PR read of the first pass and is
    pinned: every later PR read, the protection reads, the evidence and the read-back must agree with it, and the
    evidence file must be byte-identical across passes. Returns (head, class, checks, server-side info, pin)."""
    facts = runner.json(pr_view_argv(repo, pr, PR_FIELDS))
    observed = facts.get("headRefOid") if isinstance(facts.get("headRefOid"), str) else None
    base = facts.get("baseRefName") if isinstance(facts.get("baseRefName"), str) else ""
    if pin is not None and base != pin["base"]:
        raise Refused(["base branch changed since the first read"])
    # With the exception enabled, check verdicts can only be judged after the local evidence is read, so every
    # other fact is validated first; a required check is never skipped by this pre-pass in the real decision below.
    notes = []
    sonar = sonar_unavailable(runner, repo, facts, cfg, notes)   # NOT_VERIFIED analysis (SPE-592); judged before the pre-pass
    pre = (frozenset(cfg["required_checks"]) | {check_entry(c)[0] for c in facts.get("statusCheckRollup") or ()}
           if cfg["local_equivalent_ci"] else frozenset()) | sonar
    # Same pre-pass idea for path-filtered skips: assume every required skip is provable until the real proof runs.
    decide(facts, repo, pr, head, me, cfg, pre, frozenset(cfg["required_checks"]))
    digest, local = load_evidence(evidence, head, repo, pr, base, cfg, key, clock())
    exempt = unavailable_checks(runner, repo, facts, head, cfg, local, notes)
    skip_path, skip_billing = skipped_equivalents(runner, repo, facts, head, cfg, local, notes)
    exempt = exempt | skip_path | skip_billing
    blocking_exempt = exempt | sonar
    skip_ok = path_filtered_skips(runner, repo, facts, head, cfg)
    try:
        pr_class, checks = decide(facts, repo, pr, head, me, cfg, blocking_exempt, skip_ok)
    except Refused as e:
        raise Refused(e.reasons + notes) from None
    if pin is not None and digest != pin["evidence"]:
        raise Refused(["evidence file changed since the first read"])
    info = {"waived": True}
    if cfg["protection_capability"] == "private-free-app-level":
        info = check_private_free(runner, repo, base) or check_server_protection(runner, repo, base, cfg)
    elif cfg["require_server_side_protection"]:
        info = check_server_protection(runner, repo, base, cfg)  # for the pinned base
    after = runner.json(pr_view_argv(repo, pr, PR_FIELDS))
    if after.get("baseRefName") != base or after.get("headRefOid") != head:
        raise Refused(["base branch or head changed while server-side state was being read"])
    after_path, after_billing = skipped_equivalents(runner, repo, after, head, cfg, local)
    exempt_after = unavailable_checks(runner, repo, after, head, cfg, local) | after_path | after_billing
    sonar_after = sonar_unavailable(runner, repo, after, cfg)
    if exempt_after != exempt or sonar_after != sonar:
        raise Refused(["required-check availability changed while server-side state was being read"])
    if path_filtered_skips(runner, repo, after, head, cfg) != skip_ok:
        raise Refused(["path-filtered skip proof changed while server-side state was being read"])
    final_class, _ = decide(after, repo, pr, head, me, cfg, exempt_after | sonar_after, skip_ok)  # every blocking fact in the last read refuses
    if final_class != pr_class:
        raise Refused(["PR class changed while server-side state was being read"])
    req = set(cfg["required_checks"])
    entries = [check_entry(c) for c in after["statusCheckRollup"]]
    checks = dict(checks, ci_class="CI_UNAVAILABLE_EXTERNAL" if exempt else "CI_PASS",
                  local_equivalent=sorted(exempt),  # union, kept for compatibility
                  local_equivalent_required=sorted(exempt & req), local_equivalent_optional=sorted(exempt - req),
                  exempted_entries=sum(v != "SUCCESS" and n in exempt for n, v in entries),
                  path_filtered_skips=sorted(skip_ok), skipped_path_equivalents=sorted(skip_path),
                  skipped_billing_equivalents=sorted(skip_billing),
                  not_verified=sorted(sonar),   # SPE-592: an analysis that never ran; it is reported, never counted as a pass
                  merge_state=after.get("mergeStateStatus"))  # an exempted check is never reported as CI_PASS
    return observed, pr_class, checks, info, {"base": base, "evidence": digest, "plan": merge_decision(runner, repo, pr, head, base, cfg, after)}


class AuditError(OSError):
    pass


def write_all(fd, data):
    view, total = memoryview(data), 0
    while total < len(data):
        n = os.write(fd, view[total:])
        if n <= 0:
            raise AuditError("audit write made no progress")
        total += n
    if total != len(data):
        raise AuditError("audit write length mismatch")


def write_audit(path, record):
    """Append one complete JSONL line, durably. Every failure raises AuditError (an OSError)."""
    path = os.path.abspath(path)
    d = os.path.dirname(path)
    try:
        os.makedirs(d, mode=0o700, exist_ok=True)
        bad = dir_chain_problems(d)
        if bad:
            raise AuditError("audit directory untrusted: " + "; ".join(bad))
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except AuditError:
        raise
    except OSError as e:
        raise AuditError(f"audit open failed: {scrub(e)}")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1 or stat.S_IMODE(st.st_mode) != 0o600:
            raise AuditError("audit file is not a regular, user-owned, single-link 0600 file")
        write_all(fd, (json.dumps(record, sort_keys=True) + "\n").encode("utf-8"))
        os.fsync(fd)
    except AuditError:
        raise
    except OSError as e:
        raise AuditError(f"audit write failed: {scrub(e)}")
    finally:
        os.close(fd)


def run(repo, pr, head, evidence, allowlist, audit, dry_run, gh, clock=time.time):
    """Execute the full guarded flow. Returns (exit_code, record). `gh` is `gh(argv) -> (rc, out, err)`."""
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(clock())), "repo": scrub(repo), "pr": scrub(pr),
           "expected_head": scrub(head), "observed_head": None, "checks": None, "class": None,
           "decision": "REFUSE", "reasons": [], "outcome": "REFUSED", "dry_run": bool(dry_run)}
    code = EXIT_REFUSED
    try:
        validate_args(repo, pr, head)
        runner = Runner(gh)
        rc, out, err = runner.call(["api", "user"])
        try:
            me = json.loads(out).get("login") if rc == 0 else None
        except (ValueError, AttributeError):
            me = None
        if not isinstance(me, str) or not LOGIN_RE.fullmatch(me):
            raise RuntimeError("authenticated gh user unavailable")
        allow = load_allowlist(allowlist)
        cfg = repo_config(allow, repo)
        key = load_key(allow["evidence_key_file"]) if cfg["require_signed_evidence"] else None
        rec["signed_evidence"] = cfg["require_signed_evidence"]
        rec["observed_head"], rec["class"], rec["checks"], rec["server_side"], pin = \
            evaluate(runner, repo, pr, head, me, cfg, evidence, key, clock)
        rec["base"] = pin["base"]
        kind = server_kind(rec["server_side"])
        rec["guarantees"] = {
            "head_pin": "github-enforced (gh pr merge --match-head-commit)",
            "server_side": kind,
            "review": "github-independent-approval" if cfg["independent_github_reviewers"]
                      else "local-evidence-attestation (not a GitHub approval)",
            "ci": rec["checks"]["ci_class"]}
        rec["decision"] = "APPROVE"
        # Full re-evaluation immediately before the one mutating call; any change refuses.
        try:
            observed2, class2, checks2, rec["server_side"], pin2 = evaluate(runner, repo, pr, head, me, cfg, evidence, key, clock, pin)
        except Refused as e:
            raise Refused(["changed before execution: " + x for x in e.reasons])
        if server_kind(rec["server_side"]) != kind:
            raise Refused(["changed before execution: the kind of server-side backing differs between passes"])
        if checks2 != rec["checks"]:
            raise Refused(["changed before execution: check results or CI classification differ"])
        if pin2["plan"] != pin["plan"]:
            raise Refused(["changed before execution: the merge method, title or message differs between passes"])
        plan = pin["plan"]
        rec["merge_method"] = plan[0]
        if plan[0] == "squash":
            rec["jira"] = plan[1]
        if observed2 != head or class2 != rec["class"]:
            rec["observed_head"] = observed2
            raise Refused(["changed before execution: head or PR class differs"])
        if dry_run:
            rec["outcome"], code = "DRY_RUN", EXIT_OK
        else:
            rec["outcome"] = "PENDING"
            try:
                write_audit(audit, dict(rec))  # durable before exec; no audit trail, no merge
            except OSError as e:
                raise Refused(["audit record could not be written, refusing before execution: " + scrub(e)])
            rec["merge_attempted"] = True
            mrc, _, merr = runner.call(merge_argv(repo, pr, head) if plan[0] == "merge" else squash_merge_argv(repo, pr, head, plan[2], plan[3]))
            if mrc != 0:
                rec["reasons"].append(gh_error(merr, "merge"))
                rec["outcome"], code = ("DENIED", EXIT_DENIED) if DENIAL_RE.search(merr) else ("ERROR", EXIT_ERROR)
            else:
                try:
                    back = runner.json(pr_view_argv(repo, pr, READBACK_FIELDS))
                    mc = (back.get("mergeCommit") or {}).get("oid") if isinstance(back.get("mergeCommit"), dict) else None
                except RuntimeError:
                    back, mc = {}, None
                merged = back.get("state") == "MERGED" and isinstance(mc, str) and SHA_RE.fullmatch(mc)
                if merged and back.get("baseRefName") == pin["base"]:
                    rec["outcome"], code = "MERGED", EXIT_OK
                elif merged:
                    rec["incident"] = INCIDENT
                    rec["reasons"].append(f"{INCIDENT}: read-back base differs from the reviewed base")
                    rec["outcome"], code = "UNVERIFIED", EXIT_BASE_MISMATCH
                    sys.stderr.write(f"INCIDENT: {INCIDENT}: PR {scrub(repo)}#{scrub(pr)} is MERGED but its base is not "
                                     f"the reviewed base {scrub(pin['base'])}\n")
                else:
                    rec["reasons"].append("read-back did not show MERGED with a merge commit")
                    rec["outcome"], code = "UNVERIFIED", EXIT_UNVERIFIED
    except Refused as e:
        rec["reasons"] += [scrub(x) for x in e.reasons]
        if rec["decision"] == "APPROVE":
            rec["decision"] = "REFUSE"
    except (RuntimeError, OSError, subprocess.SubprocessError) as e:
        rec["decision"] = "ERROR" if rec["decision"] != "APPROVE" else "APPROVE"
        rec["reasons"].append(scrub(e))
        rec["outcome"], code = "ERROR", EXIT_ERROR
    except Exception as e:  # fail closed: any unexpected error is audited and exits distinctly, never a traceback
        rec["reasons"].append(f"unexpected {type(e).__name__}: " + scrub(e))
        if rec.get("merge_attempted"):
            rec["reasons"].append("the merge command had been started: the PR may already be merged")
        rec["outcome"], code = "ERROR", EXIT_INTERNAL
    try:
        write_audit(audit, rec)
    except OSError as e:
        rec["reasons"].append("final audit record not written")
        sys.stderr.write(f"error: final audit record for outcome {rec['outcome']} was not written: {scrub(e)}\n")
        code = EXIT_AUDIT
    return code, rec


class _Once(argparse.Action):
    """Store a value, but refuse a second occurrence however the option is spelled (`--opt v`, `--opt=v`). argparse otherwise lets the last
    one win, and a prefix allow rule with a `*` can span a second `--repo`; exactly one of each option is the only shape a scoped rule can mean."""

    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            parser.error(f"{self.option_strings[0]} may be given only once")
        setattr(namespace, self.dest, values)


class _OnceFlag(argparse.Action):
    def __init__(self, option_strings, dest, **kw):
        super().__init__(option_strings, dest, nargs=0, default=False, **kw)

    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, False):
            parser.error(f"{self.option_strings[0]} may be given only once")
        setattr(namespace, self.dest, True)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write(f"usage error: {message}\n")
        raise SystemExit(EXIT_USAGE)


def main(argv=None, gh=None, allowlist=None, audit=None, clock=time.time):
    ap = _Parser(description="Guarded owner merge runner (merge commit only).", allow_abbrev=False)
    ap.add_argument("--repo", required=True, action=_Once)
    ap.add_argument("--pr", required=True, action=_Once)
    ap.add_argument("--expect-head", required=True, action=_Once)
    ap.add_argument("--review-evidence", required=True, action=_Once)
    ap.add_argument("--dry-run", action=_OnceFlag)
    a = ap.parse_args(argv)
    if gh is None:
        try:
            gh = locate_gh()
        except RuntimeError as e:
            sys.stderr.write(f"error: {e}\n")
            return EXIT_ERROR
    code, rec = run(a.repo, a.pr, a.expect_head, a.review_evidence,
                    allowlist or DEFAULT_ALLOWLIST, audit or DEFAULT_AUDIT, a.dry_run, gh, clock=clock)
    print(json.dumps({k: rec[k] for k in ("repo", "pr", "class", "decision", "outcome", "reasons")}))
    return code


if __name__ == "__main__":
    sys.exit(main())
