#!/usr/bin/env python3
"""Read-only gate for autonomous owner pull-request merges (SPE-115).

  owner-merge-gate.py check  --repo OWNER/REPO --pr N --owners a,b[,c] [--ci-unavailable] [--settings settings.json]
  (check and queue also take [--version-policy FILE]: founder-approved version integration branches, see docs/OWNER-MERGE-WORKFLOW.md)
  owner-merge-gate.py verify --repo OWNER/REPO --pr N --head SHA
  owner-merge-gate.py queue  --repo OWNER/REPO --prs 5,6 --owners a,b      (print-only plan)
  owner-merge-gate.py evidence-line --head SHA --reviewer ROLE-ID [--harness claude|codex|human --session RUN-ID]   (prints the record line; ROLE-ID is a stable reviewer role such as claude-independent-agent, never a run id)
  (controlled script reviews also pass --base-sha, --recipe-sha256, --scope project-scripts and --authorization standing-project-work)
  owner-merge-gate.py maintenance-evidence-line --head SHA --base-sha SHA --reviewer ROLE-ID --harness claude|codex --session RUN-ID --compatibility TEXT ... (ADR-0024; the record a dependency-maintenance review posts; NOT in effect until the runner supports it)
  owner-merge-gate.py evidence-json --repo R --pr N --head SHA --reviewer ID [--from-review-comment]   (prints the JSON file the owner-merge-runner reads)

`check` evaluates the exact PR head and prints one JSON verdict (PASS, REFUSE or WAIT) plus the
merge command to run, and a `decision` (ALLOW, ASK or DENY across five separate dimensions; see
docs/OWNER-MERGE-OPERATOR-GUIDE.md). It never merges, comments, approves or posts a status: the merge stays a
separate, visible `gh pr merge` that the host classifier and the repository judge on their own.
`verify` is the read-only post-merge check (merge commit exists, has the reviewed head as a parent
and is on the base branch).

Review evidence (self-attested by the authenticated identity) is a PR comment written by the authenticated user, one line:
  OWNER-MERGE-REVIEW head=<40-hex> verdict=PASS blocking=0 reviewer=<independent reviewer id>
It pins the reviewed head, so any later push invalidates it. It records an independent review; it is
never a GitHub approval and the gate never presents it as one. External-CI-unavailable exception:
  OWNER-MERGE-CI-UNAVAILABLE head=<40-hex> cause=<billing|quota|outage> local_equivalent=PASS
and only together with --ci-unavailable and only when no check genuinely failed. With cause=billing, a failed or cancelled
GitHub Actions job is not 'genuinely failed' when it executed zero steps and its check-run annotation carries GitHub's billing text
(or it is a matrix job cancelled because such a billing-blocked sibling failed); everything else (a job that ran a step, a non-Actions
check, an unknown annotation, any API error) still refuses. Waived jobs are listed in facts.ci_unavailable_checks and are never a CI pass.
No-hosted-CI exception (a repository that defines no CI workflow at all, founder-approved per PR; not a CI pass):
  OWNER-MERGE-CI-EXCEPTION head=<40-hex> basis=no-hosted-ci local_equivalent=PASS
and only together with --ci-exception, only when the head has zero checks, only when the repository's .github/workflows
directory does not exist (404; any other answer counts as 'has workflows'), and only with a clean review record. It records
that the local validation evidence stands in for CI; the comment must state that evidence.
Local-first basis (a private repository whose own head commit carries a GitHub skip directive, so no hosted CI exists for it; not a CI pass):
  OWNER-MERGE-LOCAL-CI {json}   (written by scripts/owner-merge-local-ci.py, posted unedited by the authenticated user)
only together with --ci-exception, only for a repository in the owner's trust file (VERSION-style, outside every product repo,
default ~/.config/coding-agent-environment/local/local-first-ci.json, see docs/OWNER-MERGE-WORKFLOW.md), only when the rollup is
empty and GitHub reports no Actions run for the head, and only when every owner-fixed command ran at this exact head and base and
exited 0. Hosted checks are reported NOT_RUN, never as a pass.
"""
import argparse
import base64
import calendar
import fnmatch
import hashlib
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import time
from decimal import Decimal

REVIEW_RE = re.compile(r"^OWNER-MERGE-REVIEW head=([0-9a-f]{40}) verdict=(\w+) blocking=(\d+) reviewer=(\S+)\s*$", re.M)
CONTROLLED_REVIEW_RE = re.compile(
    r"^OWNER-MERGE-REVIEW head=([0-9a-f]{40}) verdict=(\w+) blocking=(\d+) reviewer=(\S+) "
    r"base_sha=([0-9a-f]{40}) recipe_sha256=([0-9a-f]{64}) scope=project-scripts "
    r"authorization=standing-project-work$")
# Reviewer ids that name the author or the coordinator, never an independent reviewer (the authenticated login is added at each use).
NOT_INDEPENDENT_IDS = ("self", "author", "coordinator")
# `reviewer=` names a stable reviewer ROLE (the id the runner allowlist lists), never a particular run. Which subagent or session actually
# did the review is provenance and goes on its own OWNER-MERGE-PROVENANCE line (SPE-152). The canonical role per harness:
REVIEWER_ROLES = {"claude": "claude-independent-agent", "codex": "codex-independent"}
PROVENANCE_HARNESSES = ("claude", "codex", "human")
PROVENANCE_RE = re.compile(r"^OWNER-MERGE-PROVENANCE head=([0-9a-f]{40}) reviewer=(\S+) harness=(claude|codex|human) session=([A-Za-z0-9._:-]{3,64})\s*$", re.M)
# An id that embeds a subagent word or a run/session-looking hex suffix or a UUID names one run, not a role.
EPHEMERAL_ID_RE = re.compile(r"(?i)sub-?agent|(?:^|[-_.:])(?:agent|task|run|session|job|worker)[-_.:]?[0-9a-f]{6,}(?:$|[-_.:])|[-_.:][0-9a-f]{8,}$|[0-9a-f]{8}-[0-9a-f]{4}-")


def reviewer_id_problem(reviewer):
    """A reason string when `reviewer` looks like one run's identifier rather than a stable reviewer role id, else None."""
    if EPHEMERAL_ID_RE.search(reviewer or ""):
        return ("REVIEWER_ID_NOT_A_ROLE: reviewer id names one run or subagent; use the stable role id (%s) and record the run on an "
                "OWNER-MERGE-PROVENANCE line (--harness/--session)" % ", ".join(REVIEWER_ROLES.values()))
    return None


def provenance_problem(reviewer, harness, session):
    """A reason string when a provenance triple is malformed or contradicts the canonical role of its harness, else None."""
    if harness not in PROVENANCE_HARNESSES or not re.fullmatch(r"[A-Za-z0-9._:-]{3,64}", session or ""):
        return "REVIEW_PROVENANCE_MISMATCH: harness must be claude, codex or human and session a plain 3-64 character token"
    if reviewer in REVIEWER_ROLES.values() and reviewer != REVIEWER_ROLES.get(harness):
        return "REVIEW_PROVENANCE_MISMATCH: reviewer role %s does not match harness %s" % (reviewer, harness)
    return None


def review_provenance(texts, head, reviewer):
    """(facts, reasons) from the viewer's OWNER-MERGE-PROVENANCE lines for this head. Optional: none means no provenance recorded."""
    found = [m for t in texts for m in PROVENANCE_RE.findall(t) if m[0] == head]
    if not found:
        return None, []
    _, role, harness, session = found[-1]
    if role != reviewer:
        return None, ["REVIEW_PROVENANCE_MISMATCH: the provenance line names a different reviewer id than the review record"]
    problem = provenance_problem(role, harness, session)
    return ({"harness": harness, "session": session}, []) if problem is None else (None, [problem])


def apply_reviewer_provenance(texts, head, facts, reasons):
    """Shared by both review branches of evaluate: the role-id and provenance checks on facts['reviewer']."""
    reviewer = facts.get("reviewer")
    if not reviewer:
        return
    problem = reviewer_id_problem(reviewer)
    if problem:
        reasons.append(problem)
    prov, bad = review_provenance(texts, head, reviewer)
    reasons.extend(bad)
    if prov:
        facts["review_provenance"] = prov


def runner_reviewer_reasons(home, repo, facts):
    """allowlist_reviewer_reasons, but only where the owner-merge-runner would be the executor (installed, repo enrolled, no standing admin
    merge): the direct `gh pr merge` path never consults the runner's reviewer list, so it must not start refusing."""
    installed, repos = runner_available(home)
    if facts.get("standing_normal_merge"):
        if installed and repo.lower() in repos:
            return ["STANDING_NORMAL_RUNNER_UNSUPPORTED: this local-validation basis is not supported by the enrolled runner; use hosted CI"]
        return []
    if facts.get("standing_admin_merge") or not installed or repo.lower() not in repos:
        return []
    return (allowlist_reviewer_reasons(home, repo, facts) + allowlist_ci_reasons(home, repo, facts)
            + allowlist_skipped_reasons(home, repo, facts))


def sonar_unavailable_name(checks, private, required):
    """SONAR_CHECK_NAME when a private repository shows it only as completed CheckRuns that were cancelled, timed out or stale
    and it is not a required check; it is then NOT_VERIFIED and does not count as a failure (never a pass). Else None."""
    if private is not True or required is None or SONAR_CHECK_NAME in required:
        return None
    entries = [c for c in checks if (c.get("name") or c.get("context")) == SONAR_CHECK_NAME]
    if entries and all(c.get("__typename") == "CheckRun" and c.get("status") == "COMPLETED"
                       and str(c.get("conclusion") or "").upper() in SONAR_UNAVAILABLE_CONCLUSIONS for c in entries):
        return SONAR_CHECK_NAME
    return None


def rollup_without_unavailable_sonar(raw, private, repo):
    """(checks, name): the rollup with an unavailable SonarCloud analysis taken out (SPE-592/594), and its name or None. Every
    decision that asks whether the rollup is empty or all green uses this list, so the Sonar row can never make a zero-check path
    unreachable or a billing waiver refuse."""
    name = sonar_unavailable_name(raw, private, runner_required_checks(os.path.expanduser("~"), repo))
    return [c for c in raw if (c.get("name") or c.get("context")) != name], name


def runner_required_checks(home, repo):
    """required_checks of this repository's runner allowlist entry. An absent allowlist file or a repository that is not
    enrolled gives an empty set (GitHub's own protection decides there). An allowlist that exists but cannot be read or has a
    malformed entry gives None: "cannot tell" never relaxes anything."""
    try:
        with open(os.path.join(home, ALLOWLIST_REL)) as fh:
            doc = json.load(fh)
    except FileNotFoundError:
        return set()
    except (OSError, ValueError):
        return None
    try:
        cfg = {k.lower(): v for k, v in doc["repos"].items()}.get(repo.lower())
        if cfg is None:
            return set()
        names = cfg["required_checks"]
        if not isinstance(names, list):
            return None
        return {str(n) for n in names}
    except (KeyError, TypeError, AttributeError):
        return None


def posted_local_ci_passes(texts, head):
    """Names of commands that exited 0 in a posted OWNER-MERGE-LOCAL-CI record for exactly this head. Advisory (the gate's own
    record validation and the runner's evidence check stay authoritative): it can only be used to add a refusal."""
    names = set()
    for text in texts:
        for raw in LOCAL_RE.findall(text):
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            if isinstance(rec, dict) and rec.get("head") == head and isinstance(rec.get("commands"), list):
                names |= {c["name"] for c in rec["commands"] if isinstance(c, dict) and isinstance(c.get("name"), str) and c.get("exit_code") == 0}
    return sorted(names)


def skipped_check_names(checks):
    """Names whose every entry is SKIPPED. A name that also has a SUCCESS entry is the shape of a path-filtered skip, which the runner
    judges itself (SPE-159), so it is left out and never refused here."""
    seen = {}
    for c in checks:
        name = c.get("name") or c.get("context")
        if name:
            seen.setdefault(str(name), set()).add((c.get("conclusion") or c.get("state") or "").upper())
    return sorted(n for n, v in seen.items() if "SKIPPED" in v and "SUCCESS" not in v)


def allowlist_skipped_reasons(home, repo, facts):
    """SPE-590: the gate counts a SKIPPED check as green, but the runner never does unless the repository enrolled
    local_equivalent_ci (then it needs a same-named local pass, proven at run time). Name the one missing proof here instead of
    printing PASS and letting the runner refuse afterwards."""
    skipped = {str(n).lower() for n in facts.get("skipped_checks") or ()}
    if not skipped:
        return []
    try:
        with open(os.path.join(home, ALLOWLIST_REL)) as fh:
            cfg = {k.lower(): v for k, v in json.load(fh)["repos"].items()}.get(repo.lower())
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []
    if not isinstance(cfg, dict):
        return []
    hit = sorted(n for n in cfg.get("required_checks") or () if str(n).lower() in skipped)
    if not hit:
        return []
    if cfg.get("local_equivalent_ci"):
        # SPE-595: enrolled, so the runner may cover a skipped required check, but only with a same-named command that passed in a
        # recorded local run of this head. Say so up front when the posted record has none (e.g. it predates the trust entry naming it).
        passed = {str(n).lower() for n in facts.get("local_ci_passed") or ()}
        missing = [n for n in hit if n.lower() not in passed]
        if not missing:
            return []
        return ["RUNNER_SKIPPED_REQUIRED_CHECK_NO_LOCAL_PASS: required check(s) %s are SKIPPED on this head and no passing command of exactly that "
                "name is in a posted OWNER-MERGE-LOCAL-CI record for it; the one missing proof is a fresh record (owner-merge-local-ci.py record) "
                "made after the trust entry names the check; a skipped check is not a pass" % ", ".join(missing)]
    return ["RUNNER_SKIPPED_REQUIRED_CHECK_UNCOVERED: required check(s) %s are SKIPPED on this head and the runner never counts a skipped check; "
            "the one missing proof is the owner enrolling local_equivalent_ci (with a same-named signed local pass) in this repository's "
            "runner allowlist entry; a skipped check is not a pass" % ", ".join(hit)]


def allowlist_ci_reasons(home, repo, facts):
    """SPE-259: reasons when the gate waived billing-blocked hosted jobs but the runner for this repo would refuse them, so the
    incompatibility surfaces before a merge command is printed. The runner exempts a hosted job only when the repository enrolled
    local_equivalent_ci; with required_local_checks it also needs no hosted check name in the local evidence (same hosted-side proof as
    the gate: exact head, zero steps, no runner, GitHub's billing annotation)."""
    waived = facts.get("ci_unavailable_checks")
    if not waived:
        return []
    try:
        with open(os.path.join(home, ALLOWLIST_REL)) as fh:
            cfg = {k.lower(): v for k, v in json.load(fh)["repos"].items()}.get(repo.lower())
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []
    if not isinstance(cfg, dict) or cfg.get("local_equivalent_ci"):
        return []
    names = ", ".join(sorted(str(w.get("name")) for w in waived if isinstance(w, dict)))[:200]
    return ["RUNNER_CI_POLICY_INCOMPATIBLE: the gate waived billing-blocked hosted checks (%s) but this repository's runner allowlist has no "
            "local_equivalent_ci, so the runner would refuse the merge; enroll local_equivalent_ci with required_local_checks or wait for hosted CI" % names]


def allowlist_reviewer_reasons(home, repo, facts):
    """Reasons when the runner allowlist lists this repo but not the recorded reviewer id, so the failure surfaces before the runner is run."""
    reviewer = facts.get("reviewer")
    try:
        with open(os.path.join(home, ALLOWLIST_REL)) as fh:
            cfg = {k.lower(): v for k, v in json.load(fh)["repos"].items()}.get(repo.lower())
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []
    listed = cfg.get("reviewers") if isinstance(cfg, dict) else None
    if not reviewer or not isinstance(listed, list) or reviewer in listed:
        return []
    return ["REVIEWER_NOT_ALLOWLISTED: reviewer id %s is not in this repository's runner allowlist (%s); record the review again with a listed role id"
            % (reviewer, ", ".join(str(x) for x in listed))]
REVIEW_LINE_RE = re.compile(r"^OWNER-MERGE-REVIEW\b[^\r\n]*$", re.M)
CI_RE = re.compile(r"^OWNER-MERGE-CI-UNAVAILABLE head=([0-9a-f]{40}) cause=(billing|quota|outage) local_equivalent=(\w+)\s*$", re.M)
NOCI_RE = re.compile(r"^OWNER-MERGE-CI-EXCEPTION head=([0-9a-f]{40}) basis=no-hosted-ci local_equivalent=(\w+)\s*$", re.M)
LOCAL_RE = re.compile(r"^OWNER-MERGE-LOCAL-CI (.*?)\s*$", re.M)
# GitHub's documented spellings for "do not run workflows on this commit": one of five bracketed phrases anywhere in the message, or a
# `skip-checks: true` / `skip-checks:true` as the final line after a blank line. Matched case-sensitively and exactly; when unsure the gate treats it as no directive.
SKIP_RE = re.compile(r"\[(?:skip ci|ci skip|no ci|skip actions|actions skip)\]")


def has_skip_directive(message):
    lines = message.rstrip().split("\n")
    trailer = len(lines) >= 3 and lines[-1] in ("skip-checks: true", "skip-checks:true") and lines[-2].strip() == "" and any(x.strip() for x in lines[:-2])
    return bool(SKIP_RE.search(message)) or trailer


SHA_RE = re.compile(r"[0-9a-f]{40}")
STAMP_RE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
OWNER_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/(?!\.{1,2}$)[A-Za-z0-9._-]{1,100}")
FAIL = {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "ERROR", "STALE"}
# SPE-592: same name and conclusions as owner-merge-runner.py (the parity test pins both).
SONAR_CHECK_NAME = "SonarCloud Code Analysis"
SONAR_UNAVAILABLE_CONCLUSIONS = frozenset({"CANCELLED", "TIMED_OUT", "STALE"})
OK = {"SUCCESS", "NEUTRAL", "SKIPPED"}
DEPLOY_BASES = re.compile(r"(^|/)(prod|production|release|releases|gh-pages|deploy)([-/].*)?$", re.I)

# Environment and release names that must never become an approved integration base, even when an owner lists them.
# Environment words: a path segment that merely starts with one is refused (stagingeu, betafix, stg2, qa2, livefix), as
# is any such word as a whole token anywhere in the name (mvp-staging, x-beta, mvp-qa, prod). Deliberately over-broad and fail-closed; an owner renames a legitimate branch instead of listing it.
POLICY_FORBIDDEN = re.compile(
    r"(^|/)(staged?|staging|stg|beta|alpha|canary|hotfix|uat|preprod|qa|live)"
    r"|(^|[-/._])(staged?|staging|stg|beta|alpha|canary|hotfix|uat|preprod|qa|live|prd|prod|production|release|releases|deploy|"
    r"sandbox)([-/._0-9]|$)", re.I)
POLICY_MAX_BYTES = 65536


class _JSONInteger(Decimal):
    """Exact integer token; kept distinct from a JSON fractional/exponent token."""


class _JSONFloat(Decimal):
    """Exact fractional/exponent token, without binary-float precision loss."""


def _no_duplicate_keys(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("owner config file has a duplicate JSON key")
    return dict(pairs)


VERSION_POLICY_DEFAULT = "~/.config/coding-agent-environment/local/version-branches.json"
VERSION_REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")


def bad_ref_parts(name, prefix=False):
    """True when a path component could not be part of a valid git ref (empty, leading dot, trailing dot, `.lock`).
    A prefix may end with one slash."""
    parts = name.split("/")
    if prefix and parts[-1] == "":
        parts = parts[:-1]
    return any(p == "" or p.startswith(".") or p.endswith(".") or p.endswith(".lock") for p in parts)


def load_version_policy(obj):
    """Validate the owner-governed approved-version-branch policy and return {repo.lower(): {branches, prefixes}}.

    Development-Ahead / Sequential Release: `main` is the protected cumulative release baseline, but a founder-approved
    version integration branch may receive eligible feature PRs before that version ships. The list is explicit and lives
    outside every product repository, so a PR cannot authorize its own base. A deployment/release branch can never be listed."""
    if not isinstance(obj, dict) or type(obj.get("schema")) is not int or obj["schema"] != 1 or not isinstance(obj.get("repos"), dict):
        raise ValueError("version policy must be an object with schema 1 and a repos object")
    out = {}
    for repo, entry in obj["repos"].items():
        if not isinstance(repo, str) or not REPO_RE.fullmatch(repo) or not isinstance(entry, dict):
            raise ValueError(f"version policy repo {repo!r} is malformed")
        branches, prefixes = set(), []
        if not isinstance(entry.get("branches"), list):
            raise ValueError(f"version policy branches for {repo} must be a list")
        for b in entry["branches"]:
            name = b.get("branch") if isinstance(b, dict) else None
            if not isinstance(name, str) or not VERSION_REF_RE.fullmatch(name) or ".." in name or bad_ref_parts(name) or name.endswith("/"):
                raise ValueError(f"version policy branch {name!r} for {repo} is malformed")
            if DEPLOY_BASES.search(name) or POLICY_FORBIDDEN.search(name):
                raise ValueError(f"version policy branch {name!r} for {repo} is a deployment/release base and cannot be approved")
            branches.add(name)
        pres = entry.get("future_head_prefixes", [])
        if not isinstance(pres, list):
            raise ValueError(f"version policy future_head_prefixes for {repo} must be a list")
        for pre in pres:
            if not isinstance(pre, str) or not VERSION_REF_RE.fullmatch(pre) or ".." in pre or bad_ref_parts(pre, prefix=True):
                raise ValueError(f"version policy prefix {pre!r} for {repo} is malformed")
            prefixes.append(pre)
        if repo.lower() in out:
            raise ValueError(f"version policy lists {repo} more than once (repository names are case-insensitive)")
        out[repo.lower()] = {"branches": branches, "prefixes": tuple(x.lower() for x in prefixes)}
    return out


def read_owner_file(path, required, validator, label, root=None):
    """Load an owner-authored config file and return validator(parsed JSON). A missing default file means None (old behaviour);
    an explicit path must load.

    The file is a trust anchor (which bases are mergeable, which commands stand in for CI), so it is accepted only from the fixed
    owner-config directory: the real path must sit under `root`, the file and every directory from `root` down must be owned by the
    caller and not group/world-writable, and it is opened without following a symlink and judged on the open descriptor."""
    import stat
    root = os.path.realpath(os.path.expanduser(root or os.path.dirname(VERSION_POLICY_DEFAULT)))
    full = os.path.expanduser(path)
    if os.path.islink(full):
        raise ValueError(f"{label} must be the file itself, not a symlink")
    real = os.path.realpath(full)
    if os.path.commonpath([root, real]) != root:
        raise ValueError(f"{label} must live under {root}")
    try:
        fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        if required:
            raise
        return None
    with os.fdopen(fd) as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o022:
            raise ValueError(f"{label} file must be a regular file owned by the caller and not group/world-writable")
        d = os.path.dirname(real)
        while True:
            ds = os.stat(d)
            if ds.st_uid != os.getuid() or ds.st_mode & 0o022:
                raise ValueError(f"{label} directory {d} must be owned by the caller and not group/world-writable")
            if d == root:
                break
            d = os.path.dirname(d)
        if st.st_size > POLICY_MAX_BYTES:
            raise ValueError(f"{label} file is larger than {POLICY_MAX_BYTES} bytes")
        return validator(json.loads(f.read(POLICY_MAX_BYTES + 1), object_pairs_hook=_no_duplicate_keys))


def read_version_policy(path, required, root=None):
    return read_owner_file(path, required, load_version_policy, "version policy", root)


LOCAL_FIRST_DEFAULT = "~/.config/coding-agent-environment/local/local-first-ci.json"
LOCAL_EVIDENCE_DIRS = {"claude": "~/.claude/owner-merge-evidence", "codex": "~/.codex/owner-merge-evidence"}


def local_ci_evidence_filename(tag, head, name=None):
    tail = ".record.json" if name is None else "-" + log_slug(name) + ".log"
    return f"local-ci-{tag}-{head[:12]}{tail}"


def verify_standing_local_record(record):
    tag = f"{record['repo'].replace('/', '__')}-{record['pr']}"
    head = record["head"]

    def read_at(directory, name, limit, *, digest=False):
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        with os.fdopen(os.open(name, flags, dir_fd=directory), "rb") as stream:
            before = os.fstat(stream.fileno())
            if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                    or before.st_mode & 0o077 or before.st_nlink != 1 or before.st_size > limit):
                raise ValueError("untrusted recorder evidence file")
            if digest:
                h = hashlib.sha256()
                remaining = limit + 1
                while chunk := stream.read(min(remaining, 1024 * 1024)):
                    h.update(chunk)
                    remaining -= len(chunk)
                data = h.hexdigest()
                if not remaining:
                    raise ValueError("recorder log is oversized")
            else:
                data = stream.read(limit + 1)
                if len(data) > limit:
                    raise ValueError("recorder record is oversized")
            after = os.fstat(stream.fileno())
            if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                    after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                raise ValueError("recorder evidence changed while reading")
            return data

    for path in LOCAL_EVIDENCE_DIRS.values():
        try:
            fd = os.open(os.path.expanduser(path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                directory = os.fstat(fd)
                if directory.st_uid != os.getuid() or directory.st_mode & 0o077:
                    continue
                raw = read_at(fd, local_ci_evidence_filename(tag, head), POLICY_MAX_BYTES)
                from_disk = json.loads(raw, object_pairs_hook=_no_dup)
                if from_disk != record:
                    continue
                if all(read_at(fd, local_ci_evidence_filename(tag, head, cmd["name"]), 1 << 28, digest=True)
                       == cmd["log_sha256"] for cmd in record["commands"]):
                    return True
            finally:
                os.close(fd)
        except (OSError, ValueError):
            continue
    return False


def log_slug(name):
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)


# SPE-259: the execution platform an owner-declared check proves (recorder nonce probe, owner-merge-local-ci.py). A check that declares
# one must start with an absolute path, so the probe cannot come from a repository-controlled script.
EXEC_PLATFORMS = ("darwin", "linux", "win32")
# A platform alone does not say which CPU ran it (an aarch64 Linux container is not an x86_64 hosted runner), so a check may also declare
# the CPU architecture its probe proves; it needs a platform, and the recorder verifies it the same way.
EXEC_ARCHS = ("x86_64", "aarch64")
LOCAL_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,63}")
# Scheduling-only: the workload class a check may declare for itself so heavy-run/classify-step can charge the recorder (SPE-216). It is
# validated here but not stored: classify-step.py reads it from the file, and it is not part of the recipe hash (what runs is unchanged); it may only raise what classify-step already derives. Pinned equal to
# classify-step.py's LOCAL_CHECK_CLASSES by tests/test-python-gate.py.
LOCAL_CHECK_CLASSES = ("python-gate", "build-crate", "build-workspace", "container-suite")
ENV_KEY_RE = re.compile(r"[A-Z_][A-Z0-9_]{0,63}")
# Known variables that redirect what git, an interpreter, a build tool or the dynamic loader runs, and the names the recorder passes
# itself; an owner cannot fix these. A denylist of known redirect keys, not a proof that no other variable can matter.
ENV_FORBIDDEN = re.compile(r"(GIT_|PYTHON|NODE|LD_|DYLD_|PERL|RUBY|PIP_|UV_|PYTEST_|NPM_|BUNDLE_|GEM_|CARGO_|RUSTC|RUSTFLAGS|LC_|"
                           r"VIRTUAL_ENV|JAVA_TOOL_OPTIONS|_JAVA_OPTIONS|JDK_JAVA_OPTIONS|CLASSPATH|"
                           r"(?:BASH_ENV|ENV|PATH|HOME|USER|LOGNAME|LANG|TMPDIR|TERM|TZ)$)")


def load_local_first(obj):
    """Validate the owner-authored local-first CI trust file and return {repo.lower(): entry}.

    The agent must not write this file (same OS user, so the rule and the owner's review are the only barrier): the commands listed here are what stands in for a hosted CI run, so whoever can edit them can
    weaken the gate. Each repo lists the exact checks (name + argv) the recorder must run, how old a record may be, paths whose
    change is never covered (they could rewrite what a command runs) and what the local run does not cover."""
    if not isinstance(obj, dict) or type(obj.get("schema")) is not int or obj["schema"] != 1 or not isinstance(obj.get("repos"), dict):
        raise ValueError("local-first config must be an object with schema 1 and a repos object")
    out = {}
    for repo, entry in obj["repos"].items():
        if not isinstance(repo, str) or not REPO_RE.fullmatch(repo) or not isinstance(entry, dict) \
                or set(entry) - {"checks", "max_age_hours", "pinned_paths", "not_covered", "env", "controlled_script_paths",
                                 "controlled_package_scripts", "standing_admin_targets", "standing_normal_targets", "public_ok"}:
            raise ValueError(f"local-first config repo {repo!r} is malformed")
        checks, names, platforms, archs = [], set(), {}, {}
        if not isinstance(entry.get("checks"), list) or not entry["checks"]:
            raise ValueError(f"local-first checks for {repo} must be a non-empty list")
        for c in entry["checks"]:
            ok = isinstance(c, dict) and {"name", "argv"} <= set(c) <= {"name", "argv", "class", "platform", "arch"} and isinstance(c["name"], str) and LOCAL_NAME_RE.fullmatch(c["name"]) \
                and isinstance(c["argv"], list) and c["argv"] and all(isinstance(a, str) and 0 < len(a) <= 500 for a in c["argv"]) \
                and c.get("class", LOCAL_CHECK_CLASSES[0]) in LOCAL_CHECK_CLASSES \
                and c.get("platform", EXEC_PLATFORMS[0]) in EXEC_PLATFORMS and ("platform" not in c or os.path.isabs(c["argv"][0])) \
                and c.get("arch", EXEC_ARCHS[0]) in EXEC_ARCHS and ("arch" not in c or "platform" in c)
            if not ok or log_slug(c["name"]) in names:   # two names with one log file would overwrite each other's evidence
                raise ValueError(f"local-first check for {repo} is malformed or repeated")
            names.add(log_slug(c["name"]))
            checks.append((c["name"], tuple(c["argv"])))
            if "platform" in c:
                platforms[c["name"]] = c["platform"]
            if "arch" in c:
                archs[c["name"]] = c["arch"]
        hours = entry.get("max_age_hours", 24)
        if type(hours) is not int or not 1 <= hours <= 168:
            raise ValueError(f"local-first max_age_hours for {repo} must be an integer from 1 to 168")
        lists = {}
        for key in ("pinned_paths", "not_covered"):
            lists[key] = entry.get(key, [])
            if not isinstance(lists[key], list) or not all(isinstance(x, str) and x for x in lists[key]):
                raise ValueError(f"local-first {key} for {repo} must be a list of non-empty strings")
        controlled = entry.get("controlled_script_paths", [])
        if (not isinstance(controlled, list) or not all(isinstance(x, str) and x for x in controlled)
                or any(not x.startswith("scripts/") or x.startswith("/") or "\\" in x
                       or any(part == ".." for part in x.split("/")) for x in controlled)):
            raise ValueError(f"local-first controlled_script_paths for {repo} must contain only safe scripts/ globs")
        env = entry.get("env", {})
        if not isinstance(env, dict) or not all(isinstance(k, str) and ENV_KEY_RE.fullmatch(k) and not ENV_FORBIDDEN.match(k)
                                                and isinstance(v, str) and len(v) <= 500 for k, v in env.items()):
            raise ValueError(f"local-first env for {repo} must map plain variable names to strings and may not redirect an interpreter or loader")
        if repo.lower() in out:
            raise ValueError(f"local-first config lists {repo} more than once (repository names are case-insensitive)")
        out[repo.lower()] = {"checks": checks, "max_age_hours": hours, "pinned_paths": tuple(lists["pinned_paths"]),
                             "not_covered": list(lists["not_covered"]), "env": dict(env)}
        if platforms:
            out[repo.lower()]["platforms"] = platforms
        if archs:
            out[repo.lower()]["archs"] = archs
        if "controlled_script_paths" in entry:
            out[repo.lower()]["controlled_script_paths"] = tuple(controlled)
        package_scripts = entry.get("controlled_package_scripts", {})
        if not isinstance(package_scripts, dict):
            raise ValueError(f"local-first controlled_package_scripts for {repo} must map exact package.json paths to ['test']")
        normalized_package_scripts = {}
        for path, keys in package_scripts.items():
            valid_path = (isinstance(path, str) and 0 < len(path) <= 1024 and path == path.strip()
                          and not path.startswith("/") and "\\" not in path
                          and not any(char in path for char in "*?[]!")
                          and all(part not in ("", ".", "..") for part in path.split("/"))
                          and (path == "package.json" or path.endswith("/package.json")))
            if not valid_path or type(keys) is not list or keys != ["test"]:
                raise ValueError(f"local-first controlled_package_scripts for {repo} must map exact package.json paths to ['test']")
            normalized_package_scripts[path] = ("test",)
        if "controlled_package_scripts" in entry:
            out[repo.lower()]["controlled_package_scripts"] = normalized_package_scripts
        standing_targets = entry.get("standing_admin_targets", [])
        if (not isinstance(standing_targets, list)
                or not all(isinstance(ref, str) and VERSION_REF_RE.fullmatch(ref) and ".." not in ref
                           and not bad_ref_parts(ref) and not ref.endswith("/") for ref in standing_targets)
                or len(standing_targets) != len(set(standing_targets))):
            raise ValueError(f"local-first standing_admin_targets for {repo} must be unique exact git refs")
        if "standing_admin_targets" in entry:
            out[repo.lower()]["standing_admin_targets"] = tuple(standing_targets)
        normal_targets = entry.get("standing_normal_targets", [])
        if (not isinstance(normal_targets, list)
                or not all(isinstance(ref, str) and VERSION_REF_RE.fullmatch(ref) and ".." not in ref
                           and not bad_ref_parts(ref) and not ref.endswith("/") for ref in normal_targets)
                or len(normal_targets) != len(set(normal_targets))):
            raise ValueError(f"local-first standing_normal_targets for {repo} must be unique exact git refs")
        if "standing_normal_targets" in entry:
            out[repo.lower()]["standing_normal_targets"] = tuple(normal_targets)
        # Owner opt-in, per repo: lets the local-first basis apply to a PUBLIC repository (default: private only). It never
        # widens the standing admin-merge path, which keeps its own private-only check.
        if "public_ok" in entry:
            if type(entry["public_ok"]) is not bool:
                raise ValueError(f"local-first public_ok for {repo} must be a boolean")
            out[repo.lower()]["public_ok"] = entry["public_ok"]
    return out


def local_first_recipe_sha256(entry):
    recipe = {"checks": [{"name": name, "argv": list(argv)} for name, argv in entry["checks"]],
              "env": dict(entry.get("env") or {})}
    if entry.get("platforms"):   # only when declared, so a recipe without platforms keeps its earlier digest
        recipe["platforms"] = dict(entry["platforms"])
    if entry.get("archs"):   # likewise only when declared
        recipe["archs"] = dict(entry["archs"])
    raw = json.dumps(recipe, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    return hashlib.sha256(raw).hexdigest()


def _matches_any(path, patterns):
    path = path.casefold()
    return any(fnmatch.fnmatchcase(path, pattern.casefold()) for pattern in patterns)


def _tree_blobs(run, repo, commit):
    tree_sha = run("api", f"repos/{repo}/git/commits/{commit}", "--jq", ".tree.sha").strip()
    if not re.fullmatch(r"[0-9a-f]{40}", tree_sha):
        raise ValueError("commit tree identity is malformed")
    tree = _json(run, "api", f"repos/{repo}/git/trees/{tree_sha}?recursive=1", "--jq",
                 "{truncated,tree:[.tree[]|{path,mode,type,sha,size}]}")
    if not isinstance(tree, dict) or tree.get("truncated") is not False or not isinstance(tree.get("tree"), list):
        raise ValueError("commit tree is incomplete")
    blobs = {}
    for item in tree["tree"]:
        if not isinstance(item, dict) or set(item) != {"path", "mode", "type", "sha", "size"}:
            raise ValueError("commit tree entry is incomplete")
        path, mode, kind, sha, size = (item.get(key) for key in ("path", "mode", "type", "sha", "size"))
        if (not isinstance(path, str) or not path or path.startswith("/") or "\\" in path or "\x00" in path
                or any(part in ("", ".", "..") for part in path.split("/"))
                or not isinstance(mode, str) or not re.fullmatch(r"[0-7]{6}", mode)
                or kind not in ("blob", "tree", "commit") or not isinstance(sha, str)
                or not re.fullmatch(r"[0-9a-f]{40}", sha) or path in blobs
                or (kind == "blob" and (type(size) is not int or size < 0))
                or (kind != "blob" and size is not None)):
            raise ValueError("commit tree entry is malformed or ambiguous")
        if kind != "tree":
            blobs[path] = (kind, mode, sha, size)
    return blobs


def _strict_manifest_json(raw):
    def reject_constant(value):
        raise ValueError(f"non-standard JSON number: {value}")
    def parse_float(value):
        parsed = _JSONFloat(value)
        if not parsed.is_finite():
            raise ValueError("non-finite JSON number")
        return parsed
    return json.loads(raw.decode("utf-8", errors="strict"), object_pairs_hook=_no_duplicate_keys,
                      parse_constant=reject_constant, parse_int=_JSONInteger, parse_float=parse_float)


def _typed_json_equal(left, right):
    if type(left) is not type(right):
        return False
    if isinstance(left, Decimal):
        return left == right and (not left.is_zero() or left.as_tuple().sign == right.as_tuple().sign)
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_typed_json_equal(left[key], right[key]) for key in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(_typed_json_equal(a, b) for a, b in zip(left, right))
    return left == right


def _read_bounded_blob(run, repo, sha, expected_size):
    if (not re.fullmatch(r"[0-9a-f]{40}", sha) or type(expected_size) is not int
            or not 0 <= expected_size <= POLICY_MAX_BYTES):
        raise ValueError("blob identity is malformed")
    endpoint = f"repos/{repo}/git/blobs/{sha}"
    encoded = run("api", endpoint, "--jq", ".content")
    max_compact = ((POLICY_MAX_BYTES + 2) // 3) * 4
    if not isinstance(encoded, str) or len(encoded) > max_compact + (max_compact + 59) // 60 + 2:
        raise ValueError("manifest blob content exceeds the bounded read size")
    if encoded.endswith("\n\n"):
        encoded = encoded[:-2]  # wrapped-content terminator plus jq formatter terminator
    elif encoded.endswith("\n"):
        encoded = encoded[:-1]  # jq formatter terminator when content is not line-wrapped at EOF
    if "\r" in encoded:
        raise ValueError("manifest blob base64 wrapping is malformed")
    lines = encoded.split("\n")
    if (not lines or any(not line or len(line) > 60 for line in lines)
            or any(len(line) != 60 for line in lines[:-1])
            or not all(re.fullmatch(r"[A-Za-z0-9+/]*={0,2}", line) for line in lines)):
        raise ValueError("manifest blob base64 wrapping is malformed")
    raw = base64.b64decode("".join(lines), validate=True)
    git_oid = hashlib.sha1(b"blob " + str(len(raw)).encode("ascii") + b"\0" + raw).hexdigest()
    if len(raw) != expected_size or git_oid != sha:
        raise ValueError("manifest blob bytes do not match the immutable tree identity")
    return raw


def _verify_package_script_changes(run, repo, listed, before, after, package_pins):
    statuses = {item["filename"]: item["status"] for item in listed}
    for path in package_pins:
        if path not in statuses:
            continue
        old, new = before.get(path), after.get(path)
        if (statuses[path] != "modified" or old is None or new is None or old[0] != "blob" or new[0] != "blob"
                or old[1] not in ("100644", "100755") or new[1] != old[1]):
            raise ValueError("controlled package manifest is not a regular unchanged-mode modified blob")
        if old[2] == new[2]:
            raise ValueError("controlled package manifest blob did not change")
        if (type(old[3]) is not int or type(new[3]) is not int
                or not 0 <= old[3] <= POLICY_MAX_BYTES or not 0 <= new[3] <= POLICY_MAX_BYTES):
            raise ValueError("controlled package manifest tree size is missing, invalid or oversized")
        before_json = _strict_manifest_json(_read_bounded_blob(run, repo, old[2], old[3]))
        after_json = _strict_manifest_json(_read_bounded_blob(run, repo, new[2], new[3]))
        if not isinstance(before_json, dict) or not isinstance(after_json, dict):
            raise ValueError("controlled package manifest must contain JSON objects")
        scripts_before, scripts_after = before_json.get("scripts"), after_json.get("scripts")
        if (not isinstance(scripts_before, dict) or not isinstance(scripts_after, dict)
                or not isinstance(scripts_before.get("test"), str) or not scripts_before["test"].strip()
                or not isinstance(scripts_after.get("test"), str) or not scripts_after["test"].strip()
                or scripts_before["test"] == scripts_after["test"]):
            raise ValueError("controlled package manifest must change an existing non-empty scripts.test string")
        scripts_before["test"] = scripts_after["test"] = object()
        if not _typed_json_equal(before_json, after_json):
            raise ValueError("controlled package manifest changes content outside scripts.test")


def _verify_controlled_inventory(run, repo, head, files, listed, merge_base, *, controlled_pins, package_pins=()):
    if not re.fullmatch(r"[0-9a-f]{40}", merge_base):
        raise ValueError("merge base is unavailable")
    if not isinstance(files, list) or not isinstance(listed, list) or not files or len(files) >= 100 or len(listed) != len(files):
        raise ValueError("pull request file inventory is incomplete")
    names, statuses = {}, {}
    for remote in listed:
        if (not isinstance(remote, dict) or not isinstance(remote.get("filename"), str)
                or remote["filename"] in statuses or remote.get("status") not in ("added", "modified", "removed")
                or remote.get("previous_filename") is not None):
            raise ValueError("pull request file inventory is malformed, renamed or ambiguous")
        statuses[remote["filename"]] = remote["status"]
    for file in files:
        if not isinstance(file, dict) or not isinstance(file.get("path"), str) or file["path"] in names:
            raise ValueError("pull request file inventory is malformed, renamed or ambiguous")
        names[file["path"]] = True
    if set(names) != set(statuses):
        raise ValueError("pull request file inventory listings disagree")
    before = _tree_blobs(run, repo, merge_base)
    after = _tree_blobs(run, repo, head)
    changed = {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
    if changed != set(names):
        raise ValueError("pull request file inventory does not match the commit trees")
    for path, status in statuses.items():
        old, new = before.get(path), after.get(path)
        if status == "added":
            valid = old is None and new is not None
        elif status == "removed":
            valid = old is not None and new is None
        else:
            valid = old is not None and new is not None and old != new
        if not valid or any(item is not None and item[0] != "blob" for item in (old, new)):
            raise ValueError("pull request file status does not match its blob change")
        if path in controlled_pins and new is not None and new[1] not in ("100644", "100755"):
            raise ValueError("changed controlled script is not a regular source blob")
        if path in package_pins and (status != "modified" or old is None or new is None or old[1] not in ("100644", "100755")
                                     or new[1] != old[1]):
            raise ValueError("controlled package manifest must be a regular unchanged-mode modified blob")
    if package_pins:
        _verify_package_script_changes(run, repo, listed, before, after, package_pins)
    return names


def _controlled_pin_candidate(files, cfg):
    controlled = cfg.get("controlled_script_paths", ())
    package_paths = cfg.get("controlled_package_scripts", {})
    if (not controlled and not package_paths) or not isinstance(files, list):
        return False
    return any(isinstance(item, dict) and isinstance(item.get("path"), str)
               and _matches_any(item["path"], cfg["pinned_paths"])
               and (_matches_any(item["path"], controlled) or item["path"] in package_paths) for item in files)


# One entry per refusal reason so callers and tests can match on a stable code.
PR_FIELDS = ("number,state,isDraft,title,baseRefName,headRefName,headRefOid,baseRefOid,author,mergeable,mergeStateStatus,"
             "reviewDecision,reviews,comments,statusCheckRollup,isCrossRepository,mergeCommit,files,commits")
THREADS = ("query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){pullRequest(number:$n)"
           "{reviewThreads(first:100){pageInfo{hasNextPage} nodes{isResolved isOutdated}}}}}")


_RO = r"repos/[A-Za-z0-9][A-Za-z0-9-]{0,38}/(?!\.{1,2}/)[A-Za-z0-9._-]{1,100}"
_REF = r"(?!.*(?:^|/)\.\.(?:/|$))[A-Za-z0-9._/-]{1,200}"
API_READS = [re.compile(x) for x in (
    _RO + rf"/compare/{_REF}\.\.\.{_REF}", _RO + r"/commits/[0-9a-f]{40}", _RO + r"/pulls/\d{1,9}/files",
    _RO + rf"/branches/{_REF}",  # SPE-213: the tip of a stacked PR's base branch
    _RO + r"/contents/(\.github/CODEOWNERS|CODEOWNERS|docs/CODEOWNERS)", _RO + r"/contents/\.github/workflows\?ref=(?!.*\.\.)[A-Za-z0-9][A-Za-z0-9._/-]{0,199}",
    # The billing waiver (--ci-unavailable) reads one check run, its job and its annotations by numeric id.
    _RO + r"/check-runs/\d{1,15}", _RO + r"/actions/jobs/\d{1,15}", _RO + r"/check-runs/\d{1,15}/annotations\?per_page=100",
    # The local-first basis asks GitHub whether any Actions run exists for the head (a count only).
    _RO + r"/actions/runs/\d{1,15}",
    _RO + r"/actions/runs\?head_sha=[0-9a-f]{40}&per_page=1", _RO + r"/pulls/\d{1,9}/files\?per_page=100",
    _RO + r"/git/commits/[0-9a-f]{40}", _RO + r"/git/trees/[0-9a-f]{40}\?recursive=1",
    _RO + r"/git/blobs/[0-9a-f]{40}",
    # FORNX-503: the PR's issue comments, a second source for the viewer's own OWNER-MERGE-* records (first page only).
    _RO + r"/issues/\d{1,9}/comments\?per_page=100",
    r"orgs/[A-Za-z0-9][A-Za-z0-9-]{0,38}/memberships/[A-Za-z0-9][A-Za-z0-9-]{0,38}")]
SAFE_FLAGS = {"--json", "--jq", "--repo"}
GRAPHQL_VARS = {"query", "o", "r", "n"}


def read_only(args):
    """Fail closed: the gate may only read. Anything else raises before gh is started.

    An exact allowlist, not a blacklist: besides the verb, the only flags are --json/--jq/--repo
    (plus -f/-F query variables for one GraphQL read). Attached short forms (-XPOST), headers,
    --hostname, --input, --paginate and every other flag are refused.
    """
    args = [str(x) for x in args]
    verb = tuple(args[:2])
    if verb == ("pr", "list"):  # SPE-213: exactly one fixed read, merged PRs by head branch, for the stacked-parent check
        if len(args) == 10 and args[2] == "--repo" and REPO_RE.fullmatch(args[3]) and args[4:6] == ["--state", "merged"] \
                and args[6] == "--head" and re.fullmatch(_REF, args[7]) and args[8] == "--json" \
                and args[9] == "number,mergeCommit,baseRefName,headRefOid":
            return
        raise RuntimeError("refused non-read-only gh call: pr list")
    ok_api = verb[0] == "api" and len(args) > 1 and (verb[1] in ("user", "graphql") or any(r.fullmatch(verb[1]) for r in API_READS))
    if verb not in (("repo", "view"), ("pr", "view")) and not ok_api:
        raise RuntimeError(f"refused non-read-only gh call: {' '.join(verb)}")
    if any(seg == ".." for a in args[:2] for seg in a.split("/")) or any(seg == ".." for seg in args[1].split("/")):
        raise RuntimeError("refused path traversal segment")
    if "mutation" in " ".join(args).lower():
        raise RuntimeError("refused gh call containing a mutation")
    i = 2
    while i < len(args):
        arg = args[i]
        if arg.startswith("-"):
            if verb == ("api", "graphql") and arg in ("-f", "-F") and i + 1 < len(args):
                key, _, val = args[i + 1].partition("=")
                if key not in GRAPHQL_VARS or val.startswith("@") or (key == "query" and not val.lstrip().startswith("query")):
                    raise RuntimeError("refused graphql variable")
                i += 2
                continue
            if arg not in SAFE_FLAGS:
                raise RuntimeError(f"refused gh flag {arg.split('=')[0]}")
            if arg == "--jq" and i + 1 < len(args) and re.search(r"\benv\b|\$ENV|\binput|\bdebug|@sh|\bgetpath|\$__", args[i + 1]):
                raise RuntimeError("refused jq expression that can read the environment or input")
            i += 2 if i + 1 < len(args) else 1
            continue
        i += 1


def gh(*args):
    read_only(args)
    r = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=120)
    if r.returncode:
        raise RuntimeError(f"gh {args[0]} {args[1]} failed: {r.stderr.strip()[:200]}")
    return r.stdout


# SPE-116 PR classes. A = owner-authored, B = verified dependency bot, C = any other author.
BOT_LOGINS = {"dependabot", "renovate"}
BOT_BRANCH = re.compile(r"(dependabot|renovate)/")
MERGE_PERMS = {"ADMIN", "MAINTAIN", "WRITE"}
DEP_FILES = re.compile(
    r"(^|.*/)(package\.json|package-lock\.json|npm-shrinkwrap\.json|pnpm-lock\.yaml|yarn\.lock|poetry\.lock|uv\.lock|"
    r"pyproject\.toml|requirements[\w.-]*\.txt|Pipfile(\.lock)?|Cargo\.(toml|lock)|go\.(mod|sum)|Gemfile(\.lock)?|"
    r"composer\.(json|lock)|pom\.xml|build\.gradle(\.kts)?|gradle\.lockfile|mise\.toml|\.pre-commit-config\.yaml|Dockerfile)")
CODEOWNERS_PATHS = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")


def norm_bot(login):
    login = (login or "").lower()
    if login.startswith("app/"):
        login = login[4:]
    return login[:-5] if login.endswith("[bot]") else login


def _co_regex(pat):
    """Subset of CODEOWNERS globbing; None means unsupported syntax, which fails closed."""
    if not pat or any(c in pat for c in "[]!\\?#") or " " in pat:
        return None
    anchored = pat.startswith("/") or "/" in pat.rstrip("/")
    dir_only = pat.endswith("/")
    body = pat.strip("/")
    out, i = "", 0
    last = body.rsplit("/", 1)[-1]
    if "*" in last and last not in ("*", "**") and not re.fullmatch(r"\*\.[A-Za-z0-9_.-]+", last):
        return None  # e.g. /docs*: the exact CODEOWNERS semantics are unclear, so fail closed
    while i < len(body):
        if body.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif body.startswith("**", i):
            out, i = out + ".*", i + 2
        elif body[i] == "*":
            out, i = out + "[^/]*", i + 1
        else:
            out, i = out + re.escape(body[i]), i + 1
    return re.compile(("" if anchored else "(?:.*/)?") + out + ("/.*" if dir_only else ("" if "*" in last else "(?:/.*)?")))


def codeowners_cover(text, files, me):
    """True only if the last matching rule for every file lists @me (teams never count)."""
    rules = []
    for line in text.splitlines():
        line = re.split(r"\s#", line)[0].strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        rx = _co_regex(parts[0])
        if rx is None:
            return False
        rules.append((rx, [o.lower() for o in parts[1:]]))
    for f in files:
        owners = None
        for rx, o in rules:
            if rx.fullmatch(f):
                owners = o
        if owners is None or f"@{me.lower()}" not in owners:
            return False
    return True


def bot_provenance(p, bots):
    """Reasons a PR from an allowlisted bot identity is NOT verified dependency-bot provenance."""
    bad = []
    if not BOT_BRANCH.match(p["headRefName"]):
        bad.append("branch is not a bot branch")
    if p["isCrossRepository"]:
        bad.append("head is in another repository")
    commits = p.get("commits") or []
    if len(commits) >= 100:
        bad.append("commit list may be truncated")
    if not commits:
        bad.append("no commit authorship to verify")
    for c in commits:
        for a in c.get("authors") or []:
            if norm_bot(a.get("login")) not in bots:
                bad.append("a commit on the bot branch was authored by a non-bot")
                break
    files = p.get("files") or []
    if not files or len(files) >= 100:
        bad.append("changed files unknown or truncated")
    out_of_scope = [f["path"] for f in files if not DEP_FILES.fullmatch(f["path"])]
    if out_of_scope:
        bad.append(f"changes outside dependency manifests: {out_of_scope[:3]}")
    return bad


# --- ADR-0024 maintenance exception (PR 3, gate side only) -------------------------------------------------------------------
# An approval exception is not a CI, review or merge-governance exception. It can only remove AWAITING_BOT_APPROVAL for a class B
# PR, and only when a complete, affirmative maintenance record for the exact head and base is present; every other gate stands.
# Not in effect: the runner (PR 4) still demands the owner's formal approval, so with RUNNER_SUPPORTS_MAINTENANCE False the gate only
# reports facts.maintenance_exception_eligible and leaves verdict, WAIT, approve_command and exit code unchanged. The flag is flipped
# together with the runner change, after the owner reinstalls the runner.
RUNNER_SUPPORTS_MAINTENANCE = False
MAINT_LOCKFILES = re.compile(
    r"(^|.*/)(package-lock\.json|npm-shrinkwrap\.json|pnpm-lock\.yaml|yarn\.lock|poetry\.lock|uv\.lock|Pipfile\.lock|Cargo\.lock|"
    r"Gemfile\.lock|composer\.lock|go\.sum|gradle\.lockfile)")
MAINT_PACKAGE_JSON = re.compile(r"(^|.*/)package\.json")
# Deliberately absent from the allowlist: go.mod (replace), requirements*.txt (-e git+, --index-url), pyproject.toml, Cargo.toml,
# pom.xml, build.gradle*, Gemfile, composer.json, mise.toml, .pre-commit-config.yaml and Dockerfile. They keep the owner-approval route.
MAINT_DEP_SECTIONS = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")
MAINT_MAX_COMMITS = 10
MAINT_MAX_EVIDENCE_BYTES = 16 * 1024
MAINT_MAX_MESSAGE_BYTES = 16 * 1024
# The only committer that proves a bot-attributed commit was made through GitHub's own API on the bot's behalf. A commit signed by anyone
# else (a human, or a custom author on a commit the signer made) is not bot authentication, whatever its author fields say.
MAINT_COMMITTERS = {"dependabot": "web-flow", "renovate": "web-flow"}
MAINT_VERSION_SPEC = re.compile(r"(?:[\^~]|>=|<=|>|<|=)?v?\d+(?:\.(?:\d+|[xX*])){0,2}(?:-[0-9A-Za-z.]+)?(?:\+[0-9A-Za-z.]+)?")
# Approval and governance machinery, bot configuration and CI definitions: never inside a maintenance exception. For class A the
# list is an advisory fact only; for the exception it forces the owner-approval route.
NON_EXEMPT_PATHS = re.compile(
    r"(?i)(?:.*/)?(?:\.github/.*|\.claude/.*|docs/adr/.*|docs/OWNER-MERGE[^/]*|CODEOWNERS|renovate\.json5?|\.renovaterc(?:\.json5?)?|"
    r"dependabot\.ya?ml|owner-merge-[^/]*|pr-merge-policy[^/]*|full-test-gate\.sh|precommit-gate\.sh|CLAUDE\.md)")
MAINT_DIMENSIONS = ("compatibility", "regressions", "security", "architecture", "integration")
MAINT_REVIEW_RE = re.compile(
    r"^OWNER-MERGE-MAINTENANCE-REVIEW head=([0-9a-f]{40}) base_sha=([0-9a-f]{40}) reviewer=(\S+) compatibility=(\w+) regressions=(\w+) "
    r"security=(\w+) architecture=(\w+) integration=(\w+) scope=dependency-maintenance decision_required=(\w+)\s*$", re.M)
MAINT_EVIDENCE_RE = re.compile(r"^OWNER-MERGE-MAINTENANCE-EVIDENCE head=([0-9a-f]{40}) (\{.*\})\s*$", re.M)
GENERIC_EVIDENCE_WORDS = frozenset("no nothing none findings finding issues issue concerns problems blocking found detected identified reported report to "
                                   "lgtm looks look good ok okay pass passed passes green tests test ci all is are the na n a change changes".split())


def non_exempt_paths(files):
    return sorted({f["path"] for f in files if isinstance(f, dict) and isinstance(f.get("path"), str) and NON_EXEMPT_PATHS.fullmatch(f["path"])})


def evidence_text_problem(text):
    """Why a dimension's evidence string is not an affirmative, specific conclusion, else None. Structure only: the content is judgment."""
    if not isinstance(text, str) or len(text.strip()) < 40 or len(text.split()) < 6:
        return "shorter than 40 characters or 6 words"
    words = re.findall(r"[a-z0-9]+", text.lower())
    if len(set(words)) < 5 or len([w for w in set(words) if w not in GENERIC_EVIDENCE_WORDS]) < 3:
        return "generic phrase without specific content"
    return None


def maintenance_review(texts, head):
    """(record, problems) from the viewer's maintenance lines for this head. (None, []) when none names this head: the exception is not claimed."""
    lines = {m for t in texts for m in MAINT_REVIEW_RE.findall(t) if m[0] == head}
    blobs = {m[1] for t in texts for m in MAINT_EVIDENCE_RE.findall(t) if m[0] == head}
    if not lines and not blobs:
        return None, []
    if len(lines) != 1 or len(blobs) != 1:
        return None, ["MAINTENANCE_RECORD_MISSING_OR_AMBIGUOUS: exactly one maintenance review line and one evidence line must name this head"]
    _, base_sha, reviewer, *states = next(iter(lines))
    raw_evidence = next(iter(blobs))
    if len(raw_evidence.encode("utf-8", "replace")) > MAINT_MAX_EVIDENCE_BYTES:
        return None, [f"the evidence line is larger than {MAINT_MAX_EVIDENCE_BYTES} bytes"]
    problems = [f"{name}={value} is not PASS" for name, value in zip(MAINT_DIMENSIONS, states[:5]) if value != "PASS"]
    if states[5] != "none":
        problems.append("a decision is required")
    try:
        evidence = json.loads(raw_evidence, object_pairs_hook=_no_dup)
    except ValueError:
        evidence = None
    if not isinstance(evidence, dict) or set(evidence) != set(MAINT_DIMENSIONS):
        problems.append("the evidence line must be a JSON object with exactly the five dimensions")
    else:
        for name in MAINT_DIMENSIONS:
            why = evidence_text_problem(evidence[name])
            if why:
                problems.append(f"{name} evidence is not affirmative ({why})")
        if len({str(v).strip().lower() for v in evidence.values()}) < len(MAINT_DIMENSIONS):
            problems.append("dimension evidence is copied between dimensions")
    return {"base_sha": base_sha, "reviewer": reviewer, "evidence": evidence if isinstance(evidence, dict) else {}}, problems


def maintenance_evidence_lines(head, base_sha, reviewer, harness, session, evidence):
    """The record a maintenance review posts: generic review line, mandatory provenance, maintenance line, evidence line."""
    if not re.fullmatch(r"[0-9a-f]{40}", base_sha or ""):
        raise ValueError("--base-sha must be a full 40-hex sha")
    if reviewer not in REVIEWER_ROLES.values() or harness not in ("claude", "codex"):
        raise ValueError("a maintenance review needs a canonical agent reviewer role (%s) and its --harness/--session" % ", ".join(REVIEWER_ROLES.values()))
    if not isinstance(evidence, dict) or set(evidence) != set(MAINT_DIMENSIONS):
        raise ValueError("evidence must name exactly: " + ", ".join(MAINT_DIMENSIONS))
    for name in MAINT_DIMENSIONS:
        why = evidence_text_problem(evidence[name])
        if why:
            raise ValueError(f"{name} evidence is not affirmative ({why})")
    if len({v.strip().lower() for v in evidence.values()}) < len(MAINT_DIMENSIONS):
        raise ValueError("dimension evidence is copied between dimensions")
    generic = evidence_line(head, reviewer, harness=harness, session=session)
    states = " ".join(f"{name}=PASS" for name in MAINT_DIMENSIONS)
    return "\n".join([generic, f"OWNER-MERGE-MAINTENANCE-REVIEW head={head} base_sha={base_sha} reviewer={reviewer} {states} "
                      "scope=dependency-maintenance decision_required=none",
                      f"OWNER-MERGE-MAINTENANCE-EVIDENCE head={head} " + json.dumps({k: evidence[k] for k in MAINT_DIMENSIONS})])


def _maintenance_manifest_problem(before, after):
    """Why a package.json change is more than dependency version strings, else None (stricter than 'scripts unchanged')."""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return "package.json is not a JSON object"
    for key in (set(before) | set(after)) - set(MAINT_DEP_SECTIONS):
        if key not in before or key not in after or not _typed_json_equal(before[key], after[key]):
            return f"package.json changes {key!r}, which is outside the dependency version maps"
    for section in MAINT_DEP_SECTIONS:
        old, new = before.get(section), after.get(section)
        if old is None and new is None:
            continue
        if not isinstance(old, dict) or not isinstance(new, dict) or set(old) != set(new):
            return f"package.json adds, removes or retypes entries of {section}"
        for name, spec in new.items():
            if (not isinstance(spec, str) or not isinstance(old[name], str)
                    or not MAINT_VERSION_SPEC.fullmatch(spec) or not MAINT_VERSION_SPEC.fullmatch(old[name])):
                return f"package.json {section}.{name} is not a plain registry version range"
    return None


def maintenance_inventory_problems(run, repo, pr, p, head, base_oid):
    """Reasons the changed files are not a lockfile / version-only manifest bump. Reads the PR file list, both trees and package.json blobs."""
    files = p.get("files")
    if (not isinstance(files, list) or not files or len(files) >= 100
            or any(not isinstance(f, dict) or not isinstance(f.get("path"), str) for f in files)):
        return ["changed files unknown or truncated"]
    paths = [f["path"] for f in files]
    login = norm_bot((p.get("author") or {}).get("login"))
    out = [f"{x} is outside the maintenance allowlist" for x in paths if not (MAINT_LOCKFILES.fullmatch(x) or MAINT_PACKAGE_JSON.fullmatch(x))]
    out += [f"{x} is a non-exempt path" for x in non_exempt_paths(files)]
    if login == "renovate" and any(MAINT_PACKAGE_JSON.fullmatch(x) for x in paths):
        out.append("renovate has no update-type metadata source: lockfile-only updates are the only eligible shape")
    if out:
        return out
    try:
        listed = _json(run, "api", f"repos/{repo}/pulls/{pr}/files?per_page=100", "--jq", "[.[] | {filename, previous_filename, status}]")
        merge_base = run("api", f"repos/{repo}/compare/{base_oid}...{head}", "--jq", ".merge_base_commit.sha").strip()
        if merge_base != base_oid:
            return ["the merge base is not the reviewed base commit"]
        if (not isinstance(listed, list) or len(listed) != len(paths)
                or any(not isinstance(x, dict) or x.get("status") != "modified" or x.get("previous_filename") for x in listed)
                or {x.get("filename") for x in listed} != set(paths) or len(set(paths)) != len(paths)):
            return ["a changed file is added, removed, renamed or inconsistently listed"]
        before, after = _tree_blobs(run, repo, merge_base), _tree_blobs(run, repo, head)
        if {x for x in before.keys() | after.keys() if before.get(x) != after.get(x)} != set(paths):
            return ["the file list does not match the commit trees"]
        for path in paths:
            old, new = before.get(path), after.get(path)
            if (old is None or new is None or old[0] != "blob" or new[0] != "blob" or old[1] not in ("100644", "100755") or new[1] != old[1]
                    or type(old[3]) is not int or type(new[3]) is not int):
                return [f"{path} is not a regular modified file"]
            if MAINT_PACKAGE_JSON.fullmatch(path):
                why = _maintenance_manifest_problem(_strict_manifest_json(_read_bounded_blob(run, repo, old[2], old[3])),
                                                    _strict_manifest_json(_read_bounded_blob(run, repo, new[2], new[3])))
                if why:
                    return [why]
    except (ValueError, RuntimeError, KeyError, TypeError) as ex:
        return [f"file scope could not be proven ({type(ex).__name__})"]
    return []


def maintenance_commit_problems(run, repo, p, bots):
    """(reasons, commit messages). Every commit must be authored by the one bot AND committed (and so signed) by GitHub's own API identity:
    `verified` attests only the signer, and author fields are caller-controlled, so the committer is what binds the commit to the bot flow."""
    commits = p.get("commits")
    login = norm_bot((p.get("author") or {}).get("login"))
    if not isinstance(commits, list) or not 0 < len(commits) <= MAINT_MAX_COMMITS:
        return [f"commit list is empty or longer than {MAINT_MAX_COMMITS}"], []
    messages = []
    for c in commits:
        oid = c.get("oid") if isinstance(c, dict) else None
        if not isinstance(oid, str) or not re.fullmatch(r"[0-9a-f]{40}", oid):
            return ["a commit has no readable id"], []
        try:
            info = _json(run, "api", f"repos/{repo}/commits/{oid}", "--jq",
                         "{verified: .commit.verification.verified, type: .author.type, login: .author.login, "
                         "committer: .committer.login, message: .commit.message}")
        except (ValueError, RuntimeError):
            return ["a commit could not be read"], []
        if (not isinstance(info, dict) or info.get("verified") is not True or info.get("type") != "Bot"
                or norm_bot(info.get("login")) != login or login not in bots or not isinstance(info.get("message"), str)):
            return ["a commit is not verified-signed by the bot account (type Bot)"], []
        if not isinstance(info.get("committer"), str) or info["committer"].lower() != MAINT_COMMITTERS.get(login):
            return ["a commit was not committed through GitHub's own API identity (committer missing or not web-flow); a signer other than "
                    "the bot flow does not authenticate the bot author"], []
        if len(info["message"].encode("utf-8", "replace")) > MAINT_MAX_MESSAGE_BYTES:
            return [f"a commit message is larger than {MAINT_MAX_MESSAGE_BYTES} bytes"], []
        messages.append(info["message"])
    if login == "dependabot":
        text = "\n".join(messages)
        kinds = re.findall(r"^\s*(?:- )?update-type:\s*(\S+)\s*$", text, re.M)
        names = re.findall(r"^\s*(?:- )?dependency-name:\s*\S+", text, re.M)
        if not kinds or len(kinds) != len(names) or any(k not in ("version-update:semver-patch", "version-update:semver-minor") for k in kinds):
            return ["the update type is not provably patch or minor (major, prerelease or missing Dependabot metadata)"], []
    return [], messages


def maintenance_citation_problems(evidence, messages, files, head, base_oid):
    """Each dimension's sentence must name something from this PR (a dependency name or version from the signed commit metadata, a changed
    path or file name, or the head/base short sha), so one sentence cannot be reused across PRs. Presence is checked, not truth."""
    tokens = set(re.findall(r"^\s*(?:- )?dependency-(?:name|version):\s*(\S+)", "\n".join(messages), re.M))
    for f in files:
        tokens.add(f["path"])
        tokens.add(f["path"].rsplit("/", 1)[-1])
    tokens = [t.lower() for t in tokens if len(t) >= 3]

    def cites(text):
        low = text.lower()
        if any(re.search(r"(?<![\w.@/-])" + re.escape(t) + r"(?![\w-]|\.\d)", low) for t in tokens):
            return True
        return any((head.startswith(h) or base_oid.startswith(h)) for h in re.findall(r"\b[0-9a-f]{7,40}\b", low))
    return [f"{name} evidence cites nothing from this PR (a dependency name or version, a changed path, or the head/base short sha)"
            for name in MAINT_DIMENSIONS if not cites(str(evidence.get(name, "")))]


def _json(run, *args):
    return json.loads(run(*args))


# FORNX-503: `gh pr view --json comments` (GraphQL pullRequest.comments) was measured returning no comments at all for
# every PR of horonomy/fornax-core while the REST issue-comments list held them, so the viewer's review record was
# invisible and the gate refused with NO_REVIEW_EVIDENCE. The gate now reads the REST list as well and uses the union.
REST_COMMENTS_JQ = '[.[]|{author:{login:(.user.login // "")},body:(.body // ""),createdAt:.created_at}]'
# SPE-186b: on some repositories (measured on horonomy/local-agent, which reports Issues enabled; cause unknown) GraphQL pullRequest.comments is empty,
# while the PR timeline's IssueComment items list the same comments with their integrity flags. A fixed query: only the
# validated owner, name and number vary, as -F variables, exactly like THREADS. filteredCount, not totalCount: totalCount counts
# every timeline item regardless of itemTypes (measured live: totalCount 4 for 2 issue comments).
TIMELINE_COMMENTS = ("query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){pullRequest(number:$n)"
                     "{timelineItems(first:100,itemTypes:[ISSUE_COMMENT]){filteredCount pageInfo{hasNextPage}"
                     " nodes{... on IssueComment{databaseId createdAt includesCreatedEdit isMinimized author{login} body}}}}}}")


def _timeline_comments(run, repo, pr):
    """The PR timeline's issue comments in the pr-view shape, or raise ValueError/RuntimeError. Fails closed on any doubt:
    a truncated page, a count that does not match the nodes, or a node whose flags are not real booleans."""
    if not REPO_RE.fullmatch(str(repo)) or not re.fullmatch(r"[1-9][0-9]{0,8}", str(pr)):
        raise ValueError("invalid repository or pull request number")
    o, r_ = repo.split("/")
    data = json.loads(run("api", "graphql", "-f", f"query={TIMELINE_COMMENTS}", "-F", f"o={o}", "-F", f"r={r_}", "-F", f"n={pr}"))
    items = data["data"]["repository"]["pullRequest"]["timelineItems"]
    nodes = items["nodes"]
    if not isinstance(nodes, list) or items["pageInfo"]["hasNextPage"] is not False or type(items["filteredCount"]) is not int:
        raise ValueError("unexpected shape or more than one page")
    if len(nodes) >= 100 or items["filteredCount"] != len(nodes):
        raise ValueError("truncated or inconsistent timeline")
    out = []
    for n in nodes:
        author = n.get("author") if isinstance(n, dict) else None
        if (not isinstance(n, dict) or type(n.get("databaseId")) is not int or not isinstance(n.get("body"), str)
                or not isinstance(n.get("createdAt"), str) or not (author is None or isinstance(author, dict))
                or not isinstance((author or {}).get("login", ""), str)
                or type(n.get("includesCreatedEdit")) is not bool or type(n.get("isMinimized")) is not bool):
            raise ValueError("a timeline node is not an issue comment of the expected shape")
        out.append({"author": {"login": (author or {}).get("login") or ""}, "body": n["body"], "createdAt": n["createdAt"],
                    "includesCreatedEdit": n["includesCreatedEdit"], "isMinimized": n["isMinimized"]})
    return out


def merged_comments(run, repo, pr, graphql_comments, facts=None):
    """(comments, rest_count, error): GraphQL comments unioned with the REST issue comments, REST order first.

    Comments are the same kind of record from the same author on both paths, so the union adds no new trust: callers still
    keep only the authenticated viewer's comments, outside code fences, bound to the exact head. Each GraphQL entry replaces
    its REST twin (same login, body, createdAt) one-to-one; unmatched entries from either side are kept. If the REST list
    cannot be read or has an unexpected shape, `error` is set and the caller must refuse (fail closed) instead of silently
    trusting GraphQL alone.

    SPE-186b: when a REST comment is still without a pr-view twin, the PR timeline's issue comments are read once and may
    replace such a remaining REST comment one-to-one by the same key, carrying their flags. They never replace a pr-view
    entry and are never appended (REST stays the list of what exists), so agreeing sources cannot duplicate a comment. If the
    timeline read fails, is truncated or has an unexpected shape, it is ignored entirely (REST-only stays flagless, so the
    local-first basis stays refused) and `facts["comment_timeline"]` says why; on success it holds the node and fill counts.
    """
    graphql_comments = list(graphql_comments or [])
    try:
        rest = json.loads(run("api", f"repos/{repo}/issues/{pr}/comments?per_page=100", "--jq", REST_COMMENTS_JQ))
        if not isinstance(rest, list) or not all(isinstance(c, dict) for c in rest):
            raise ValueError("unexpected shape")
    except Exception as e:
        return graphql_comments, None, f"{type(e).__name__}: {str(e)[:120]}"
    # A GraphQL entry replaces its REST twin in place: only GraphQL carries includesCreatedEdit/isMinimized, which the
    # local-first basis requires, so a REST-only record can never satisfy that basis (those flags stay absent).
    # Matching is one-to-one, so two genuinely identical comments in one source stay two (the controlled-review ambiguity
    # check counts them).
    def key(c):
        return (((c.get("author") or {}).get("login") or "").lower(), c.get("body") or "", c.get("createdAt"))

    out = list(rest)
    free = {}
    for i, c in enumerate(out):
        free.setdefault(key(c), []).append(i)
    for c in graphql_comments:
        slots = free.get(key(c))
        if slots:
            out[slots.pop(0)] = c
        else:
            out.append(c)
    if any(free.values()):
        notes = {}
        try:
            timeline = _timeline_comments(run, repo, pr)
        except Exception as e:
            notes["ignored"] = f"{type(e).__name__}: {str(e)[:120]}"
        else:
            filled = 0
            for c in timeline:
                slots = free.get(key(c))
                if slots:
                    out[slots.pop(0)] = c
                    filled += 1
            notes.update(nodes=len(timeline), filled=filled)
        if facts is not None:
            facts["comment_timeline"] = notes
    # Latest-wins consumers (the reviewer-independence check, the newest local-first record) read the end of the list, so a
    # GraphQL-only entry appended after an edit race must not outrank a newer REST entry: order by creation time, with the
    # REST-first order as the stable tiebreak (and for entries that carry no time).
    out.sort(key=lambda c: c.get("createdAt") or "")
    return out, len(rest), None


def has_workflows(run, repo, ref):
    """True unless GitHub says, for this exact ref (the base branch or the head commit), that the repository has no
    `.github/workflows` directory (HTTP 404 in the error text gh reports, after its own `failed:` prefix so that a repository
    name cannot imitate it). Every other outcome counts as 'has workflows' (fail closed): a successful answer, empty output,
    a rate limit, a 5xx, an unreadable reply. The no-hosted-CI exception must never cover a repository whose CI merely has
    not reported yet. It speaks for GitHub Actions only: an external CI app is invisible here."""
    try:
        run("api", f"repos/{repo}/contents/.github/workflows?ref={ref}", "--jq", "length")
    except RuntimeError as error:
        detail = str(error).partition(" failed: ")[2]
        return not re.search(r"\bHTTP 404\b", detail)
    return True


def no_hosted_ci(run, repo, base, head, files, cross_repository=False):
    """True only when no workflow exists at the base or at the reviewed head and the PR changes none (a PR that adds a
    workflow which has not run yet must not use the exception). Unknown or truncated file lists refuse."""
    if cross_repository or not files or len(files) >= 100:   # a fork's head commit is not readable through the base repository
        return False
    if any(".github/workflows" in str(f.get("path", "")).casefold() for f in files):
        return False
    return not has_workflows(run, repo, base) and not has_workflows(run, repo, head)


BILLING_TEXT = "recent account payments have failed or your spending limit needs to be increased"
SIBLING_CANCEL_RE = re.compile(r'The strategy configuration was canceled because "([^"]+)" failed')
WAIVABLE_CONCLUSIONS = {"FAILURE", "CANCELLED"}



# A GitHub Actions run still queued two hours after its own last transition has
# a concrete scheduler delay. Running jobs and approval/environment waits stay pending.
HOSTED_QUEUE_STALL_SECONDS = 2 * 3600


def queued_actions_stall(run, repo, head, checks, now):
    url_re = re.compile(r"https://github\.com/" + re.escape(repo) + r"/actions/runs/([0-9]{1,15})/job/([0-9]{1,15})", re.I)
    if not checks or len(checks) >= 100:
        return []
    stalled, runs, jobs = [], {}, set()
    try:
        for check in checks:
            if check.get("status") == "COMPLETED" and (check.get("conclusion") or "").upper() in OK:
                continue
            match = url_re.fullmatch(check.get("detailsUrl") or "")
            if check.get("__typename") != "CheckRun" or check.get("status") != "QUEUED" or not match:
                return []
            run_id, job_id = match.groups()
            if job_id in jobs:
                return []
            jobs.add(job_id)
            if run_id not in runs:
                record = _json(run, "api", f"repos/{repo}/actions/runs/{run_id}")
                changed = _stamp(record["updated_at"])
                if (str(record["id"]) != run_id or record["head_sha"] != head or record["status"] != "queued"
                        or record["conclusion"] is not None or now - changed < HOSTED_QUEUE_STALL_SECONDS
                        or _stamp(record["created_at"]) > changed):
                    return []
                runs[run_id] = record["updated_at"]
            record = _json(run, "api", f"repos/{repo}/check-runs/{job_id}")
            job = _json(run, "api", f"repos/{repo}/actions/jobs/{job_id}")
            if (str(record["id"]) != job_id or record["head_sha"] != head
                    or record["app"]["slug"] != "github-actions" or record["name"] != check.get("name")
                    or record["status"] != "queued" or record["conclusion"] is not None
                    or str(job["id"]) != job_id or str(job["run_id"]) != run_id or job["head_sha"] != head
                    or job["status"] != "queued" or job["conclusion"] is not None or job["steps"] != []
                    or job["started_at"] is not None or job["completed_at"] is not None):
                return []
            stalled.append({"run_id": run_id, "job_id": job_id, "last_run_update": runs[run_id]})
    except (KeyError, TypeError, ValueError, RuntimeError, OSError, subprocess.SubprocessError):
        return []
    return stalled


def _norm_job(name):
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def _billing_job_facts(run, repo, head, name, run_id, job_id):
    """Read-only look at one GitHub Actions job. Returns (billing_annotated, canceled_because_of, zero_steps).
    Any unexpected shape, truncation or API error raises: the caller treats that as 'not waivable'."""
    check = _json(run, "api", f"repos/{repo}/check-runs/{job_id}")
    if not isinstance(check, dict) or str(check.get("id")) != job_id or check.get("head_sha") != head \
            or (check.get("app") or {}).get("slug") != "github-actions" or check.get("name") != name:
        raise ValueError("check run is not this head's GitHub Actions job")
    job = _json(run, "api", f"repos/{repo}/actions/jobs/{job_id}")
    if not isinstance(job, dict) or str(job.get("id")) != job_id or str(job.get("run_id")) != run_id \
            or job.get("head_sha") != head or not isinstance(job.get("steps"), list):
        raise ValueError("job record does not match the check run or the steps are unknown")
    zero_steps = all(isinstance(s, dict) and s.get("conclusion") == "skipped" for s in job["steps"])
    notes = _json(run, "api", f"repos/{repo}/check-runs/{job_id}/annotations?per_page=100")
    if not isinstance(notes, list) or not notes or len(notes) >= 100 or not all(isinstance(n, dict) for n in notes):
        raise ValueError("annotations missing, malformed or possibly truncated")
    messages = [str(n.get("message") or "") for n in notes]
    billing = any(BILLING_TEXT in m.lower() for m in messages)
    sibling = None
    if not billing:
        found = {m.group(1) for t in messages for m in [SIBLING_CANCEL_RE.search(t)] if m}
        if len(found) == 1:
            sibling = found.pop()
    return billing, sibling, zero_steps


def billing_waiver(run, repo, head, checks):
    """Waive failed checks only when each is a GitHub Actions job that executed zero steps and is either annotated with
    GitHub's billing text or is a matrix job cancelled because one billing-blocked sibling of the same workflow run failed.
    Returns (waived entries, []) when every failed check qualifies, otherwise (None, reasons). Never presents any of them as passing."""
    url_re = re.compile(r"https://github\.com/" + re.escape(repo) + r"/actions/runs/(\d+)/job/(\d+)", re.I)
    failed = [c for c in checks if (c.get("conclusion") or c.get("state") or "").upper() in FAIL]
    info, bad = [], []
    for c in failed:
        name = c.get("name") or ""
        m = url_re.fullmatch(c.get("detailsUrl") or "")
        conclusion = (c.get("conclusion") or "").upper()
        if c.get("__typename") != "CheckRun" or not m or not name or conclusion not in WAIVABLE_CONCLUSIONS \
                or c.get("status") != "COMPLETED":
            bad.append(f"{name or '?'}: not a completed failed/cancelled GitHub Actions job")
            continue
        try:
            billing, sibling, zero = _billing_job_facts(run, repo, head, name, m.group(1), m.group(2))
        except Exception as ex:  # fail closed on any API or parsing problem
            bad.append(f"{name}: evidence unreadable ({type(ex).__name__})")
            continue
        if not zero:
            bad.append(f"{name}: the job executed steps")
        elif not billing and not (sibling and conclusion == "CANCELLED"):
            bad.append(f"{name}: no recognised billing annotation")
        else:
            info.append({"name": name, "conclusion": conclusion, "run_id": m.group(1), "job_id": m.group(2),
                         "billing": billing, "sibling": sibling})
    for e in info:
        if e["billing"]:
            e["reason"] = "billing-annotated job, zero steps executed"
            continue
        direct = [d for d in info if d["billing"] and d["run_id"] == e["run_id"] and _norm_job(d["name"]) == _norm_job(e["sibling"])]
        if len(direct) == 1:
            e["reason"] = f"matrix sibling cancelled because billing-blocked job {direct[0]['name']!r} failed, zero steps executed"
        else:
            bad.append(f"{e['name']}: cancelled sibling not tied to exactly one billing-blocked job of the same run")
    if bad or not info or len(info) != len(failed):
        return None, bad or ["no failed checks to waive"]
    return [{"name": e["name"], "conclusion": e["conclusion"], "job_id": e["job_id"], "reason": e["reason"]} for e in info], []


def _stamp(text):
    if not isinstance(text, str) or not STAMP_RE.fullmatch(text):
        raise ValueError("bad timestamp")
    return calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ"))


def _no_dup(pairs):
    return _no_duplicate_keys(pairs)


def _int(x):
    return type(x) is int


# What the recorder derives from the PR so a detached local run sees what hosted CI would (head ref, title, merge-base).
LOCAL_CONTEXT_KEYS = {"PULL_BRANCH", "PR_TITLE", "GIT_BASE"}
# The Jira GitHub app appends a link to any comment that names an issue key, which makes the comment "edited" and so untrusted below. The
# posted record therefore carries the PR branch and title with the key's hyphen masked (HORO-2539 -> HORO_2539); the checks themselves still run with
# the true values, and the gate compares the record with the same mask applied to the live PR. Only the key shape is lossy.
ISSUE_KEY_RE = re.compile(r"\b([A-Z][A-Z0-9]+)-([0-9]+)\b")


def mask_issue_keys(text):
    return ISSUE_KEY_RE.sub(r"\1_\2", text) if isinstance(text, str) else text


def masked_local_context(branch, title, base_sha):
    return {"PULL_BRANCH": mask_issue_keys(branch), "PR_TITLE": mask_issue_keys(title), "GIT_BASE": base_sha}


def parse_local_record(rec):
    """Strictly validate one OWNER-MERGE-LOCAL-CI record and return its commands' finish times; raises ValueError on any deviation."""
    top = {"schema", "repo", "pr", "base", "base_sha", "head", "env", "context", "commands"}
    ok = isinstance(rec, dict) and set(rec) == top and rec["schema"] == 1 and _int(rec["schema"]) and isinstance(rec["repo"], str) \
        and _int(rec["pr"]) and isinstance(rec["base"], str) and isinstance(rec["base_sha"], str) and SHA_RE.fullmatch(rec["base_sha"]) \
        and isinstance(rec["head"], str) and SHA_RE.fullmatch(rec["head"]) and isinstance(rec["commands"], list) and rec["commands"] \
        and isinstance(rec["env"], dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in rec["env"].items()) \
        and isinstance(rec["context"], dict) and set(rec["context"]) == LOCAL_CONTEXT_KEYS and all(isinstance(v, str) for v in rec["context"].values())
    if not ok:
        raise ValueError("record shape")
    finished = []
    for c in rec["commands"]:
        keys = {"name", "argv", "exit_code", "started_at", "finished_at", "log_sha256"}
        if isinstance(c, dict) and "platform" in c:
            keys = keys | {"platform"}
            if "arch" in c:
                keys = keys | {"arch"}
        if not isinstance(c, dict) or set(c) != keys or c.get("platform", EXEC_PLATFORMS[0]) not in EXEC_PLATFORMS or c.get("arch", EXEC_ARCHS[0]) not in EXEC_ARCHS or not isinstance(c["name"], str) or not isinstance(c["argv"], list) \
                or not all(isinstance(a, str) for a in c["argv"]) or not _int(c["exit_code"]) \
                or not isinstance(c["log_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", c["log_sha256"]):
            raise ValueError("command shape")
        start, end = _stamp(c["started_at"]), _stamp(c["finished_at"])
        if end < start:
            raise ValueError("command ends before it starts")
        finished.append(end)
    return finished


def local_first_basis(run, repo, pr, base, head, p, meta, me, texts_meta, raw_bodies, cfg, now,
                      standing_admin_reason=None, standing_normal_reason=None):
    """Third CI basis. Returns (reasons, wait, facts). Only called for an empty rollup, --ci-exception and a repo in the owner's
    trust file. Every uncertainty refuses; a pass is never a CI pass (hosted checks stay NOT_RUN)."""
    reasons, wait, facts = [], [], {}
    if meta.get("isPrivate") is not True:
        if not (cfg.get("public_ok") is True and meta.get("isPrivate") is False):
            return ["NOT_PRIVATE: the local-first basis exists only for private repositories"], wait, facts
        facts["public_repo_local_first"] = True
    files = p.get("files")
    # `pr view --json files` lists only the new path of a rename, so a workflow moved out of its directory is read from the REST list too.
    listed = _json(run, "api", f"repos/{repo}/pulls/{pr}/files?per_page=100", "--jq", "[.[] | {filename, previous_filename, status}]") \
        if isinstance(files, list) and files and len(files) < 100 else []
    view_paths = [f.get("path") for f in files] if isinstance(files, list) and all(isinstance(f, dict) for f in files) else []
    remote_paths = [f.get("filename") for f in listed] if isinstance(listed, list) and all(isinstance(f, dict) for f in listed) else []
    consistent = (isinstance(listed, list) and isinstance(files, list) and len(listed) == len(files)
                  and all(isinstance(path, str) and path for path in view_paths + remote_paths)
                  and len(set(view_paths)) == len(view_paths) and len(set(remote_paths)) == len(remote_paths)
                  and set(view_paths) == set(remote_paths))
    renamed = not consistent or any(f.get("status") == "renamed" or f.get("previous_filename") for f in listed)
    workflow_changed = any(".github/workflows" in str(path).casefold() for path in view_paths)
    pinned_changed = [path for path in view_paths if _matches_any(path, cfg["pinned_paths"])] if consistent else []
    controls = cfg.get("controlled_script_paths", ())
    package_controls = cfg.get("controlled_package_scripts", {})
    pin_outside_control = any(not _matches_any(path, controls) and path not in package_controls for path in pinned_changed)
    scope_invalid = (p.get("isCrossRepository") or not files or not isinstance(files, list) or len(files) >= 100
                     or not consistent or renamed or workflow_changed or pin_outside_control)
    controlled_scope = bool(pinned_changed and (controls or package_controls)) and not scope_invalid
    controlled_merge_base = None
    if controlled_scope:
        base_sha = p.get("baseRefOid")
        facts["controlled_script_review"] = {"base_sha": base_sha,
            "recipe_sha256": local_first_recipe_sha256(cfg), "scope": "project-scripts",
            "authorization": "standing-project-work"}
        try:
            if not isinstance(base_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", base_sha):
                raise ValueError("base commit identity is unavailable")
            controlled_merge_base = run("api", f"repos/{repo}/compare/{base_sha}...{head}", "--jq", ".merge_base_commit.sha").strip()
            _verify_controlled_inventory(run, repo, head, files, listed, controlled_merge_base,
                                         controlled_pins=[path for path in pinned_changed if _matches_any(path, controls)],
                                         package_pins=[path for path in pinned_changed if path in package_controls])
        except Exception:
            scope_invalid = True
    if scope_invalid:
        reasons.append("LOCAL_FIRST_SCOPE: the file list is unknown, truncated or inconsistent, or the PR renames a file or changes a workflow or an owner-pinned path")
    standing_reason = standing_admin_reason or standing_normal_reason
    if standing_reason is None:
        if int(run("api", f"repos/{repo}/actions/runs?head_sha={head}&per_page=1", "--jq", ".total_count").strip()):
            wait.append("CI_PENDING: GitHub Actions has a run for this head; the hosted result decides, not the local-first basis")
        elif not has_skip_directive(run("api", f"repos/{repo}/commits/{head}", "--jq", ".commit.message")):
            wait.append("CI_PENDING: the empty rollup is not explained by a skip directive in the head commit; hosted CI may not have started")
    items = []   # in comment order: ("rec", record, comment) or ("bad", None, comment)
    for c, text in texts_meta:
        for m in LOCAL_RE.finditer(re.sub(r"~~~.*?~~~", "", text, flags=re.S)):
            raw = m.group(1)
            try:
                rec = json.loads(raw, object_pairs_hook=_no_dup)
            except ValueError:
                rec = None
                if head in raw:
                    items.append(("bad", None, c))
                continue
            if isinstance(rec, dict) and rec.get("head") == head:
                items.append(("rec", rec, c))
            elif head in raw:
                items.append(("bad", None, c))
    # A failing run at this head stands wherever it appears in a comment body (fenced, quoted, indented, in a minimized comment), and
    # however its exit code is spelled: anything other than the integer 0 is a failure, and a later pass never overrides it. A line at
    # this head that cannot be read (bad JSON, duplicate keys, oversized) is treated as a failure too. An edit replaces a comment's body,
    # so text removed by an edit is not visible here; that is a residual risk, not something this scan can see.
    for body in raw_bodies:
        for line in body.splitlines():
            line = line.lstrip(" \t>")
            if not line.startswith("OWNER-MERGE-LOCAL-CI "):
                continue
            raw = line[len("OWNER-MERGE-LOCAL-CI "):].strip()
            try:
                if len(raw) > POLICY_MAX_BYTES:
                    raise ValueError("oversized")
                rec = json.loads(raw, object_pairs_hook=_no_dup)
            except ValueError:
                if head in raw:
                    return reasons + ["LOCAL_CI_FAILED: a record line at this head cannot be read; treated as a failed run"], wait, facts
                continue
            cmds = rec.get("commands") if isinstance(rec, dict) and rec.get("head") == head else None
            if isinstance(cmds, list) and any(isinstance(x, dict) and not (_int(x.get("exit_code")) and x["exit_code"] == 0) for x in cmds):
                return reasons + ["LOCAL_CI_FAILED: a recorded local run at this head did not exit 0; fix it and record a new run"], wait, facts
    trusted = [i for i in items if i[2].get("includesCreatedEdit") is False and i[2].get("isMinimized") is False]
    if not trusted:
        return reasons + ["LOCAL_CI_MISSING: no unedited, visible OWNER-MERGE-LOCAL-CI record for this head by the authenticated user"], wait, facts
    kind, rec, comment = trusted[-1]
    try:
        if kind == "bad":
            raise ValueError("unparsable")
        finished = parse_local_record(rec)
        created = _stamp(comment.get("createdAt"))
    except ValueError:
        return reasons + ["LOCAL_CI_MALFORMED: the latest record for this head is not exactly the recorder's schema"], wait, facts
    mismatch = rec["repo"].lower() != repo.lower() or rec["pr"] != pr or rec["base"] != base or rec["head"] != head
    if not mismatch:
        expected_merge_base = controlled_merge_base if controlled_scope else run(
            "api", f"repos/{repo}/compare/{base}...{head}", "--jq", ".merge_base_commit.sha").strip()
        mismatch = rec["base_sha"] != expected_merge_base
    if mismatch or max(finished) > now + 60 or max(finished) > created:
        return reasons + ["LOCAL_CI_MISMATCH: the record is for another repo, PR, base, base commit or head, or claims to finish after it was posted"], wait, facts
    if [(c["name"], tuple(c["argv"])) for c in rec["commands"]] != cfg["checks"] or rec["env"] != cfg["env"] \
            or {c["name"]: c["platform"] for c in rec["commands"] if "platform" in c} != cfg.get("platforms", {}) \
            or {c["name"]: c["arch"] for c in rec["commands"] if "arch" in c} != cfg.get("archs", {}):
        return reasons + ["LOCAL_CI_COMMANDS_MISMATCH: the recorded commands or environment are not exactly the owner's configured checks, in order"], wait, facts
    if rec["context"] != masked_local_context(p.get("headRefName"), p.get("title"), rec["base_sha"]):
        return reasons + ["LOCAL_CI_CONTEXT_MISMATCH: the record's PR branch, title or base differ from the PR now; rerun the local checks"], wait, facts
    age_anchor = min(_stamp(c["started_at"]) for c in rec["commands"]) if standing_reason else max(finished)
    if now - age_anchor > cfg["max_age_hours"] * 3600:
        return reasons + [f"LOCAL_CI_STALE: the record is older than {cfg['max_age_hours']} hours; rerun the local checks"], wait, facts
    if controlled_scope and not scope_invalid:
        try:
            current = _json(run, "pr", "view", str(pr), "--repo", repo,
                            "--json", "baseRefName,baseRefOid,headRefOid")
            stable = (current.get("baseRefName") == base and current.get("baseRefOid") == base_sha
                      and current.get("headRefOid") == head)
        except Exception:
            stable = False
        if not stable:
            reasons.append("CONTROLLED_SCOPE_CHANGED: the PR base or head changed or became unverifiable during gate evaluation; re-read and review the current commits")
    if not reasons and not wait and standing_reason is not None and not verify_standing_local_record(rec):
        reasons.append("LOCAL_CI_LOGS_UNVERIFIED: the posted record or its logs do not match the private recorder evidence")
    if not reasons and not wait:
        hosted = {"billing-never-started": "BILLING_BLOCKED_NOT_RUN",
                  "github-actions-queue-stall": "QUEUED_NEVER_STARTED"}.get(standing_reason, "NOT_RUN")
        facts.update(ci_exception="local-first",
                     hosted_checks=hosted,
                     ci_verdict="NOT_A_CI_PASS: LOCAL_EQUIVALENT_PASS; hosted results are recorded separately",
                     local_ci_digest=hashlib.sha256(json.dumps(rec, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
                     not_covered=cfg["not_covered"])
        if standing_admin_reason is not None:
            facts.update(standing_admin_merge=True, standing_admin_reason=standing_admin_reason)
        elif standing_normal_reason is not None:
            facts.update(standing_normal_merge=True, standing_normal_reason=standing_normal_reason)
    return reasons, wait, facts


def evaluate(run, repo, pr, owners, ci_unavailable=False, bots=None, version_policy=None, ci_exception=False, local_first=None, now=None):
    """Return (verdict, reasons, facts). `run` executes gh and returns stdout (injected in tests)."""
    bots = {norm_bot(b) for b in (bots or BOT_LOGINS)}
    reasons, wait = [], []
    owner = repo.split("/")[0].lower()
    if not REPO_RE.fullmatch(repo) or owner not in {o.lower() for o in owners}:
        return "REFUSE", [f"UNAUTHORIZED_REPO: {repo} is not owned by a trusted owner"], {}
    meta = _json(run, "repo", "view", repo, "--json", "nameWithOwner,defaultBranchRef,isFork,isPrivate,viewerPermission,owner")
    if meta["nameWithOwner"].lower() != repo.lower() or meta["owner"]["login"].lower() not in {o.lower() for o in owners}:
        reasons.append("NOT_CANONICAL_REPO: repository identity does not match the target")
    if meta.get("isFork"):
        reasons.append("FORK_REPO: target is a fork, not the canonical repository")
    me = run("api", "user", "--jq", ".login").strip()
    perm = meta.get("viewerPermission")
    p = _json(run, "pr", "view", str(pr), "--repo", repo, "--json", PR_FIELDS)
    head, base = p["headRefOid"], p["baseRefName"]
    facts = {"repo": repo, "pr": pr, "head": head, "base": base, "viewer": me}
    author = p.get("author") or {}
    login, is_bot = author.get("login") or "", bool(author.get("is_bot"))
    if not login or login.lower() in ("ghost", "unknown"):
        klass = "UNVERIFIED"
        reasons.append("UNVERIFIED_AUTHOR: PR author cannot be verified; fail closed and request owner review")
    elif not is_bot and login.lower() == me.lower():
        klass = "A"
    elif is_bot and norm_bot(login) in bots:
        bad = bot_provenance(p, bots)
        klass = "C" if bad else "B"
        if bad:
            facts["bot_provenance_failed"] = bad
    else:
        klass = "C"
    facts["class"] = klass
    if klass in ("A", "B"):
        touched = non_exempt_paths(p.get("files") or [])  # advisory for A (changes no verdict); forces the owner route for the exception
        if touched:
            facts["non_exempt_paths_touched"] = touched
    org_admin_verified = False
    if klass == "A":
        if perm != "ADMIN":
            co = ""
            if perm in ("WRITE", "MAINTAIN") and 0 < len(p.get("files") or []) < 30 \
                    and not any(f["path"] in CODEOWNERS_PATHS for f in p["files"]):
                renamed = run("api", f"repos/{repo}/pulls/{pr}/files", "--jq",
                              "[.[] | select(.previous_filename != null or .status == \"renamed\")] | length").strip()
                if renamed == "0":
                    for path in CODEOWNERS_PATHS:
                        try:
                            co = base64.b64decode(run("api", f"repos/{repo}/contents/{path}", "--jq", ".content")).decode()
                            break
                        except RuntimeError as ex:
                            if "404" not in str(ex) and "Not Found" not in str(ex):
                                raise  # only a missing file may fall through to a lower-precedence one
            if co and codeowners_cover(co, [f["path"] for f in p["files"]], me):
                facts["authority"] = "verified code owner with write permission"
            else:
                reasons.append(f"NOT_REPO_ADMIN: viewer permission {perm}, and not a verified code owner of every changed file")
        else:
            facts["authority"] = "repository administrator"
            if owner != me.lower():  # an org is trusted only if the authenticated user administers it
                role = run("api", f"orgs/{owner}/memberships/{me}", "--jq", ".role + \" \" + .state").strip()
                org_admin_verified = role == "admin active"
                if role != "admin active":
                    reasons.append(f"OWNER_NOT_ADMINISTERED_BY_VIEWER: {owner!r} is neither the authenticated account nor an org it administers")
    elif klass in ("B", "C"):
        if perm not in MERGE_PERMS:
            reasons.append(f"NO_MERGE_PERMISSION: viewer permission {perm}")
        # The approval that counts must be the owner's personally, not just any collaborator's with write access.
        if owner != me.lower():
            role = run("api", f"orgs/{owner}/memberships/{me}", "--jq", ".role + \" \" + .state").strip()
            if role != "admin active":
                reasons.append(f"OWNER_IDENTITY_NOT_VERIFIED: {me!r} is neither the repository owner account nor an administrator of org {owner!r}")
    graphql_n = len(p["comments"])
    # comment_source_discrepancy compares pr-view (GraphQL pullRequest.comments) with REST only; {"graphql": 0, ...} is the
    # expected shape on such a repository (empty GraphQL PR comments, cause unknown), where comment_timeline then records the timeline fill.
    comments, rest_n, comments_error = merged_comments(run, repo, pr, p["comments"], facts=facts)
    if comments_error:
        reasons.append(f"COMMENTS_UNREADABLE: the REST issue comments could not be read ({comments_error}); review and CI records cannot be proven")
    elif rest_n != graphql_n:
        facts["comment_source_discrepancy"] = {"graphql": graphql_n, "rest": rest_n}
    if graphql_n >= 100 or (rest_n or 0) >= 100 or len(p["reviews"]) >= 100:
        reasons.append("EVIDENCE_TRUNCATED: 100 or more comments or reviews; later records may be hidden")
    if p["state"] != "OPEN":
        reasons.append(f"NOT_OPEN: state {p['state']}")
    if p["isDraft"]:
        reasons.append("DRAFT")
    if p["isCrossRepository"]:
        reasons.append("CROSS_REPOSITORY_HEAD: head lives in another repository")
    default_branch = meta["defaultBranchRef"]["name"]
    facts["_squash"] = {"head_ref": p.get("headRefName") or "", "title": p.get("title") or "", "default_branch": default_branch}  # squash planning (SPE-213); never printed
    pol = (version_policy or {}).get(repo.lower())
    head_ref = p.get("headRefName") or ""
    future_version_into_main = bool(pol and base == default_branch
                                    and (head_ref.lower() in {b.lower() for b in pol["branches"]}
                                         or head_ref.lower().startswith(pol["prefixes"])))
    if future_version_into_main:
        reasons.append(f"FUTURE_VERSION_INTO_MAIN: head {head_ref!r} is future-version work; it reaches {base!r} only through a "
                       "release step, never through this gate")
    base_rejected = bool(DEPLOY_BASES.search(base)
                         or (base != default_branch and not (pol and base in pol["branches"]))
                         or (base != default_branch and POLICY_FORBIDDEN.search(base)))
    base_policy_allowed = not base_rejected and not future_version_into_main
    if base_rejected:
        reasons.append(f"BASE_NOT_DEFAULT_OR_DEPLOY: base {base!r}; deployment, release and non-default bases need their own authorization")
    elif base != default_branch:
        facts["base_policy"] = "approved version integration branch"
    if p["mergeable"] == "CONFLICTING" or p["mergeStateStatus"] == "DIRTY":
        reasons.append("CONFLICTS")
    elif p["mergeable"] == "UNKNOWN":
        wait.append("MERGEABILITY_UNKNOWN: GitHub has not computed mergeability yet")
    behind = int(run("api", f"repos/{repo}/compare/{base}...{head}", "--jq", ".behind_by").strip() or 0)
    if behind:
        reasons.append(f"STALE_BRANCH: head is {behind} commit(s) behind {base}; rebase or merge the base and revalidate")
    mss = p["mergeStateStatus"]
    unstable_reason = None
    if mss == "BLOCKED" and p["reviewDecision"] != "REVIEW_REQUIRED":
        reasons.append("BLOCKED_BY_REPOSITORY_RULES: mergeStateStatus BLOCKED (branch protection or ruleset)")
    elif mss == "UNKNOWN":
        wait.append("MERGE_STATE_UNKNOWN: GitHub has not computed the merge state yet")
    elif mss not in ("CLEAN", "HAS_HOOKS", "BLOCKED", "DIRTY", "BEHIND"):
        reasons.append(f"MERGE_STATE_NOT_CLEAN: mergeStateStatus {mss!r} (unstable or unrecognized state fails closed)")
        unstable_reason = reasons[-1] if mss == "UNSTABLE" else None
    if p["reviewDecision"] == "CHANGES_REQUESTED":
        reasons.append("CHANGES_REQUESTED")
    # A genuine GitHub approval counts only when it is for the exact current head (no commit id = not provable).
    approved_by = set()
    for r in p["reviews"]:
        who = r["author"]["login"].lower()
        if r["state"] == "APPROVED" and (r.get("commit") or {}).get("oid") == head:
            approved_by.add(who)
        elif r["state"] in ("CHANGES_REQUESTED", "DISMISSED", "APPROVED"):
            approved_by.discard(who)
    owner_approved = me.lower() in approved_by
    if klass == "C":
        facts["admin_merge"] = "never for third-party PRs"
        if not owner_approved:
            stale = any(r["state"] == "APPROVED" and r["author"]["login"].lower() == me.lower() for r in p["reviews"])
            reasons.append("OWNER_APPROVAL_STALE: the owner's approval is for a different head or was withdrawn" if stale else
                           "THIRD_PARTY_NEEDS_OWNER_APPROVAL: a genuine GitHub approval by the owner on this exact head is required; agent comments never substitute")
    if p["reviewDecision"] == "REVIEW_REQUIRED" and (klass in ("A", "UNVERIFIED") or (klass in ("B", "C") and owner_approved)):
        reasons.append("FORMAL_APPROVAL_REQUIRED: the repository requires a formal approving review; the gate never substitutes for it")
    if klass == "B" and not owner_approved:
        wait.append("AWAITING_BOT_APPROVAL: all other gates passed or pending; the owner must submit the real GitHub APPROVE (approve_command), then re-run check")
        facts["needs_approval"] = True
        facts["approve_actor"] = "owner personally; the agent never submits or simulates this approval"
        facts["approve_command"] = (f"gh pr review {pr} --repo {repo} --approve --body "
                                    f"\"Dependency review recorded for head {head[:12]} in the OWNER-MERGE-REVIEW comment.\"")
    latest = {}
    for r in p["reviews"]:
        if r["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            at = (r.get("commit") or {}).get("oid")
            latest[r["author"]["login"]] = r["state"] + ("" if at in (None, head) or r["state"] != "APPROVED" else "@stale")
    if "CHANGES_REQUESTED" in latest.values():
        reasons.append("CHANGES_REQUESTED: an outstanding REQUEST_CHANGES review")
    o, r_ = repo.split("/")
    threads = _json(run, "api", "graphql", "-f", f"query={THREADS}", "-F", f"o={o}", "-F", f"r={r_}", "-F", f"n={pr}")
    rt = threads["data"]["repository"]["pullRequest"]["reviewThreads"]
    if rt["pageInfo"]["hasNextPage"]:
        reasons.append("REVIEW_THREADS_TRUNCATED: more than 100 review threads, cannot prove none is unresolved")
    unresolved = [t for t in rt["nodes"] if not t["isResolved"]]
    if unresolved:
        reasons.append(f"UNRESOLVED_REVIEW_THREADS: {len(unresolved)}")
    mine = [c for c in comments if (c.get("author") or {}).get("login", "").lower() == me.lower()]
    texts = [re.sub(r"```.*?```", "", (c["body"] or ""), flags=re.S) for c in mine]
    configured_local = (local_first or {}).get(repo.lower())
    standing_admin_eligible = bool(
        ci_exception and configured_local and base in configured_local.get("standing_admin_targets", ())
        and base_policy_allowed and meta.get("isPrivate") is True and perm == "ADMIN" and klass == "A"
        and owner == me.lower() and (meta.get("owner") or {}).get("login", "").lower() == me.lower()
    )
    standing_normal_eligible = bool(
        ci_exception and configured_local and base in configured_local.get("standing_normal_targets", ())
        and base_policy_allowed and meta.get("isPrivate") is True and perm == "ADMIN" and klass == "A"
        and owner != me.lower() and org_admin_verified
    )
    raw_checks = p.get("statusCheckRollup") or []
    # SPE-594: an unavailable SonarCloud analysis (private repo, SPE-592) is not a check at all for every later decision: not a
    # failure, not a waiver candidate, and not a reason the rollup is "not empty". It is reported as NOT_VERIFIED below.
    hosted_checks, sonar_nv = rollup_without_unavailable_sonar(raw_checks, meta.get("isPrivate"), repo)
    hosted_green = (
        all((c.get("conclusion") or c.get("state") or "").upper() in OK
            and c.get("status") in (None, "COMPLETED") for c in hosted_checks)
        and any((c.get("conclusion") or c.get("state") or "").upper() == "SUCCESS" for c in hosted_checks)
    )
    controlled_review_required = (
        ci_exception and configured_local and (not hosted_checks or (standing_admin_eligible or standing_normal_eligible) and not hosted_green)
        and _controlled_pin_candidate(p.get("files"), configured_local)
    )
    if controlled_review_required:
        recipe_sha = local_first_recipe_sha256(configured_local)
        facts["controlled_script_review"] = {"base_sha": p.get("baseRefOid"), "recipe_sha256": recipe_sha,
            "scope": "project-scripts", "authorization": "standing-project-work"}
        lines = [line for text in texts for line in REVIEW_LINE_RE.findall(text)]
        current_lines = [line for line in lines if re.match(r"^OWNER-MERGE-REVIEW\s+head=" + re.escape(head) + r"(?:\s|$)", line)]
        legacy = [match for line in current_lines if (match := REVIEW_RE.fullmatch(line))]
        parsed = [match for line in current_lines if (match := CONTROLLED_REVIEW_RE.fullmatch(line))]
        applicable = [match for match in parsed if match.group(5) == p.get("baseRefOid") and match.group(6) == recipe_sha]
        malformed = [line for line in current_lines if not REVIEW_RE.fullmatch(line) and not CONTROLLED_REVIEW_RE.fullmatch(line)]
        if (any(match.group(2) != "PASS" or match.group(3) != "0" for match in legacy + applicable)):
            reasons.append("REVIEW_NOT_CLEAN: recorded review has blocking findings or a non-PASS verdict")
        elif malformed:
            reasons.append("CONTROLLED_REVIEW_INVALID: the controlled review record is malformed or has unsupported authority")
        elif len(applicable) > 1:
            reasons.append("CONTROLLED_REVIEW_AMBIGUOUS: multiple review records bind this head, base and recipe")
        elif not current_lines:
            if lines:
                reasons.append("CONTROLLED_REVIEW_STALE: no review record binds the current head")
            else:
                reasons.append("CONTROLLED_REVIEW_REQUIRED: an independent controlled-scope review is missing")
        elif not applicable:
            if parsed:
                reasons.append("CONTROLLED_REVIEW_STALE: the review binds a different base commit or check recipe")
            else:
                reasons.append("CONTROLLED_REVIEW_REQUIRED: the legacy head-only review does not bind the current base and recipe")
        else:
            match = applicable[0]
            if match.group(4).lower() in (me.lower(), *NOT_INDEPENDENT_IDS):
                reasons.append("REVIEW_NOT_INDEPENDENT: reviewer id is the author or coordinator")
            else:
                facts["reviewer"] = match.group(4)
                facts["review_kind"] = "controlled project-script review, self-attested by the authenticated identity (not a GitHub approval)"
                apply_reviewer_provenance(texts, head, facts, reasons)
    else:
        found = [m for t in texts for m in REVIEW_RE.findall(t)]
        at_head = [m for m in found if m[0] == head]
        if not found:
            reasons.append("NO_REVIEW_EVIDENCE: no OWNER-MERGE-REVIEW record by the authenticated user")
        elif not at_head:
            reasons.append("REVIEW_STALE: the recorded review is for a different head; the PR changed after review")
        else:
            bad = [m for m in at_head if m[1] != "PASS" or m[2] != "0"]
            if bad:
                reasons.append("REVIEW_NOT_CLEAN: recorded review has blocking findings or a non-PASS verdict")
            facts["reviewer"] = at_head[-1][3]
            stamps = [c.get("createdAt") for c, t in zip(mine, texts) if any(m[0] == head for m in REVIEW_RE.findall(t))]
            if stamps and stamps[-1]:
                facts["review_comment_at"] = stamps[-1]   # the review was complete no later than this comment
            facts["review_kind"] = "recorded technical review, self-attested by the authenticated identity (not a GitHub approval)"
            if at_head[-1][3].lower() in (me.lower(), *NOT_INDEPENDENT_IDS):
                reasons.append("REVIEW_NOT_INDEPENDENT: reviewer id is the author or coordinator")
            apply_reviewer_provenance(texts, head, facts, reasons)
    checks = hosted_checks
    skipped = skipped_check_names(checks)
    if skipped:   # only present when a check was skipped, so every verdict without one keeps exactly its old facts
        facts["skipped_checks"] = skipped
        facts["local_ci_passed"] = posted_local_ci_passes(texts, head)
    if sonar_nv:
        facts["not_verified_checks"] = [sonar_nv]
        # GitHub reports UNSTABLE for a non-required check that did not pass; the runner covers it the same way (unstable_is_covered).
        if unstable_reason in reasons and all((c.get("conclusion") or c.get("state") or "").upper() in OK for c in checks):
            reasons.remove(unstable_reason)
    failed = [c.get("name") or c.get("context") for c in checks
              if (c.get("conclusion") or c.get("state") or "").upper() in FAIL]
    pending = [c.get("name") or c.get("context") for c in checks
               if c.get("status") not in (None, "COMPLETED") or (c.get("state") or "").upper() in ("PENDING", "EXPECTED")]
    waived = None
    standing_billing_waived = None
    record_missing = False
    if failed and ci_unavailable and not standing_admin_eligible and not standing_normal_eligible:
        recs = [m for t in texts for m in CI_RE.findall(t) if m[0] == head and m[2] == "PASS"]
        if recs and recs[-1][1] == "billing":  # quota and outage keep the old behaviour: a failed check still refuses
            waived, why = billing_waiver(run, repo, head, checks)
            if waived is None:
                facts["ci_unavailable_refused"] = why[:10]
        elif not any(CI_RE.search(t) for t in texts):
            # SPE-606: wording only. The verdict is REFUSE either way; when no CI-UNAVAILABLE comment exists at all and every failed job
            # would qualify, say the record is missing instead of presenting billing-blocked jobs as an executed failure. Anything else keeps CI_FAILED.
            would_waive, _ = billing_waiver(run, repo, head, checks)
            record_missing = would_waive is not None
    if failed and standing_admin_eligible:
        standing_billing_waived, why = billing_waiver(run, repo, head, checks)
        if standing_billing_waived is None:
            facts["standing_admin_billing_refused"] = why[:10]
    elif failed and standing_normal_eligible:
        standing_billing_waived, why = billing_waiver(run, repo, head, checks)
        if standing_billing_waived is None:
            facts["standing_normal_billing_refused"] = why[:10]
    if failed and waived is None and standing_billing_waived is None and record_missing:
        reasons.append(f"CI_UNAVAILABLE_RECORD_MISSING: {sorted(set(failed))[:5]} never ran a step (GitHub billing annotation), but this head has "
                       "no OWNER-MERGE-CI-UNAVAILABLE cause=billing local_equivalent=PASS comment; post it after the local-equivalent run passes")
    elif failed and waived is None and standing_billing_waived is None:
        reasons.append(f"CI_FAILED: {sorted(set(failed))[:5]}")
    elif pending:
        now_value = time.time() if now is None else now
        stalled = queued_actions_stall(run, repo, head, checks, now_value) if standing_admin_eligible and not failed else []
        if stalled:
            lf_reasons, lf_wait, lf_facts = local_first_basis(
                run, repo, pr, base, head, p, meta, me, list(zip(mine, texts)), [c["body"] or "" for c in mine],
                configured_local, now_value, standing_admin_reason="github-actions-queue-stall")
            reasons.extend(lf_reasons)
            wait.extend(lf_wait)
            facts.update(lf_facts)
            facts["standing_admin_stalled_checks"] = stalled
        else:
            wait.append(f"CI_PENDING: {sorted(set(pending))[:5]}")
    elif waived is not None:
        done = [c for c in checks if (c.get("conclusion") or c.get("state") or "").upper() not in FAIL]
        if all((c.get("conclusion") or c.get("state") or "").upper() in OK for c in done):
            facts["ci_exception"] = "billing"
            facts["ci_unavailable_checks"] = waived
            if unstable_reason in reasons:
                # GitHub reports UNSTABLE while a non-required check has failed. Here every failed check is one the billing
                # waiver covers and nothing is pending, so the state is explained; BLOCKED, DIRTY, BEHIND and others still refuse.
                reasons.remove(unstable_reason)
                facts["merge_state"] = "UNSTABLE, explained by the billing-waived checks (not a CI pass)"
            facts["ci_verdict"] = ("NOT_A_CI_PASS: these Actions jobs were blocked by billing and never ran; the recorded "
                                   "local-equivalent evidence stands in for them, they are not green")
        else:
            reasons.append("NO_CI_EVIDENCE: a non-failed check is not in a successful state alongside the billing-blocked jobs")
    elif standing_billing_waived is not None:
        done = [c for c in checks if (c.get("conclusion") or c.get("state") or "").upper() not in FAIL]
        if all((c.get("conclusion") or c.get("state") or "").upper() in OK for c in done):
            lf_reasons, lf_wait, lf_facts = local_first_basis(
                run, repo, pr, base, head, p, meta, me, list(zip(mine, texts)), [c["body"] or "" for c in mine],
                configured_local, time.time() if now is None else now,
                **({"standing_admin_reason": "billing-never-started"} if standing_admin_eligible else
                   {"standing_normal_reason": "billing-never-started"}))
            reasons.extend(lf_reasons)
            wait.extend(lf_wait)
            facts.update(lf_facts)
            facts["standing_admin_billing_checks" if standing_admin_eligible else "standing_normal_billing_checks"] = standing_billing_waived
            if (facts.get("standing_admin_merge") or facts.get("standing_normal_merge")) and unstable_reason in reasons:
                reasons.remove(unstable_reason)
                facts["merge_state"] = "UNSTABLE, explained by billing-blocked zero-step Actions jobs (not a CI pass)"
        else:
            reasons.append("NO_CI_EVIDENCE: a non-failed check is not in a successful state alongside the billing-blocked jobs")
    elif not checks or not all((c.get("conclusion") or c.get("state") or "").upper() in OK for c in checks) \
            or not any((c.get("conclusion") or c.get("state") or "").upper() == "SUCCESS" for c in checks):
        ci = [m for t in texts for m in CI_RE.findall(t) if m[0] == head and m[2] == "PASS"]
        noci = [m for t in texts for m in NOCI_RE.findall(t) if m[0] == head and m[1] == "PASS"]
        if ci_unavailable and ci and not checks and not standing_admin_eligible and not standing_normal_eligible:
            facts["ci_exception"] = ci[-1][1]
        elif standing_normal_eligible and not checks \
                and no_hosted_ci(run, repo, base, head, p.get("files") or [], bool(p.get("isCrossRepository"))) \
                and run("api", f"repos/{repo}/actions/runs?head_sha={head}&per_page=1", "--jq", ".total_count").strip() == "0":
            lf_reasons, lf_wait, lf_facts = local_first_basis(
                run, repo, pr, base, head, p, meta, me, list(zip(mine, texts)), [c["body"] or "" for c in mine],
                configured_local, time.time() if now is None else now, standing_normal_reason="no-hosted-ci")
            reasons.extend(lf_reasons)
            wait.extend(lf_wait)
            facts.update(lf_facts)
        elif standing_admin_eligible and not checks \
                and no_hosted_ci(run, repo, base, head, p.get("files") or [], bool(p.get("isCrossRepository"))) \
                and run("api", f"repos/{repo}/actions/runs?head_sha={head}&per_page=1", "--jq", ".total_count").strip() == "0":
            lf_reasons, lf_wait, lf_facts = local_first_basis(
                run, repo, pr, base, head, p, meta, me, list(zip(mine, texts)), [c["body"] or "" for c in mine],
                configured_local, time.time() if now is None else now, standing_admin_reason="no-hosted-ci")
            reasons.extend(lf_reasons)
            wait.extend(lf_wait)
            facts.update(lf_facts)
        elif ci_exception and noci and not checks and not standing_admin_eligible and not standing_normal_eligible and no_hosted_ci(run, repo, base, head, p.get("files") or [], bool(p.get("isCrossRepository"))):
            facts["ci_exception"] = "no-hosted-ci"
        elif ci_exception and not checks and not standing_normal_eligible and (local_first or {}).get(repo.lower()):
            lf_reasons, lf_wait, lf_facts = local_first_basis(run, repo, pr, base, head, p, meta, me, list(zip(mine, texts)), [c["body"] or "" for c in mine],
                                                              local_first[repo.lower()], time.time() if now is None else now)
            reasons.extend(lf_reasons)
            wait.extend(lf_wait)
            facts.update(lf_facts)
        else:
            reasons.append("NO_CI_EVIDENCE: no completed checks on this head and no qualified CI_UNAVAILABLE_EXTERNAL record")
    facts["checks"] = len(checks)
    facts["formal_github_approval"] = "APPROVED" in latest.values()  # any reviewer; see owner_approved for the one that counts
    facts["owner_approved"] = owner_approved
    if facts.get("standing_admin_merge") or facts.get("standing_normal_merge"):
        try:
            current = _json(run, "pr", "view", str(pr), "--repo", repo,
                            "--json", "baseRefName,baseRefOid,headRefOid,mergeStateStatus,reviewDecision,statusCheckRollup")
            stable = all(current.get(field) == p.get(field) for field in (
                "baseRefName", "baseRefOid", "headRefOid", "mergeStateStatus", "reviewDecision", "statusCheckRollup"))
            if stable and facts.get("standing_admin_reason") == "github-actions-queue-stall":
                stable = queued_actions_stall(run, repo, head, checks, now_value) == stalled
        except Exception:
            stable = False
        if not stable:
            wait.append("CONTROLLED_SCOPE_CHANGED: the standing local-validation target head or base changed or became unverifiable during gate evaluation")
    if klass == "B" and not owner_approved and not reasons and wait and all(w.startswith("AWAITING_BOT_APPROVAL") for w in wait):
        apply_maintenance_exception(run, repo, pr, p, head, base, facts, texts, bots, hosted_green, wait)
    if reasons or [w for w in wait if not w.startswith("AWAITING_BOT_APPROVAL")]:
        facts.pop("approve_command", None)  # approve only after every other gate has passed
        facts.pop("needs_approval", None)
        facts.pop("approve_actor", None)
    if reasons:
        return "REFUSE", reasons + wait, facts
    if wait:
        return "WAIT", wait, facts
    return "PASS", [], facts


def apply_maintenance_exception(run, repo, pr, p, head, base, facts, texts, bots, hosted_green, wait):
    """ADR-0024: replace AWAITING_BOT_APPROVAL by approval_basis=maintenance-exception when every condition holds, else leave the WAIT
    (the owner-approval route) and record why in facts. A PR with no maintenance record is not touched and costs no extra gh call."""
    record, unmet = maintenance_review(texts, head)
    if record is None and not unmet:
        return
    unmet = list(unmet)
    if p["reviewDecision"] == "REVIEW_REQUIRED":
        unmet.append("GitHub requires a formal review (REVIEW_REQUIRED): protection is never bypassed")
    if p["mergeStateStatus"] not in ("CLEAN", "HAS_HOOKS") or p["mergeable"] != "MERGEABLE":
        unmet.append(f"merge state is {p['mergeStateStatus']}/{p['mergeable']}, not clean and mergeable")
    if not hosted_green or facts.get("ci_exception"):
        unmet.append("genuine green hosted CI is required; an approval exception is not a CI exception")
    login = norm_bot((p.get("author") or {}).get("login"))  # class B already proved a flagged, allowlisted bot author
    base_oid = p.get("baseRefOid")
    if record is not None:
        reviewer = record["reviewer"]
        if record["base_sha"] != base_oid:
            unmet.append("the maintenance review is bound to a different base commit")
        if reviewer not in REVIEWER_ROLES.values():  # a canonical role never names the viewer, the bot or the author (older checks also refuse those)
            unmet.append("the maintenance reviewer is not a canonical independent agent role")
        if reviewer != facts.get("reviewer"):
            unmet.append("the maintenance reviewer differs from the OWNER-MERGE-REVIEW reviewer")
        if not facts.get("review_provenance"):
            unmet.append("an OWNER-MERGE-PROVENANCE line is mandatory for the exception")
    if not unmet and isinstance(base_oid, str) and re.fullmatch(r"[0-9a-f]{40}", base_oid):
        try:
            if run("api", f"repos/{repo}/branches/{base}", "--jq", ".commit.sha").strip() != base_oid:
                unmet.append("the base branch moved after this evaluation began")
        except RuntimeError:
            unmet.append("the base branch tip could not be read")
        if not unmet:
            unmet += maintenance_inventory_problems(run, repo, pr, p, head, base_oid)
        if not unmet:
            why, messages = maintenance_commit_problems(run, repo, p, bots)
            unmet += why
            if not unmet:
                unmet += maintenance_citation_problems(record["evidence"], messages, p["files"], head, base_oid)
    elif not unmet:
        unmet.append("base commit identity is unavailable")
    if unmet:
        facts["maintenance_exception_refused"] = unmet[:8]
        return
    summary = {"bot": login, "base_sha": base_oid, "files": [f["path"] for f in p["files"]], "commits": len(p["commits"])}
    if not RUNNER_SUPPORTS_MAINTENANCE:
        # Not in effect (ADR-0024 PR 4 pending): report eligibility only. The verdict, the WAIT, approve_command and the exit code are
        # exactly what they were before the exception existed.
        facts["maintenance_exception_eligible"] = {**summary, "effective": False}
        return
    wait[:] = [w for w in wait if not w.startswith("AWAITING_BOT_APPROVAL")]
    for key in ("approve_command", "needs_approval", "approve_actor"):
        facts.pop(key, None)
    facts["approval_basis"] = "maintenance-exception"
    facts["review_kind"] = ("independent maintenance review with affirmative per-dimension evidence, self-attested by the authenticated "
                            "identity (not a GitHub approval; the gate checks structure and bindings, the judgment is the reviewer's)")
    facts["maintenance_exception"] = {**summary, "effective": True}


def maintenance_executor_reasons(home, repo, facts):
    """Once the flag is on (PR 4) the exception may only run through the installed, enrolled runner that re-checks it. With the flag off no
    PR ever carries the basis, so this returns nothing."""
    if facts.get("approval_basis") != "maintenance-exception":
        return []
    installed, repos = runner_available(home)
    if facts.get("standing_admin_merge") or not installed or repo.lower() not in repos:
        return ["MAINTENANCE_EXCEPTION_REQUIRES_RUNNER: the exception may only run through the installed, enrolled owner-merge-runner"]
    return []


def verify_merge_commit(run, repo, pr, head):
    if not REPO_RE.fullmatch(repo) or not re.fullmatch(r"[0-9a-f]{40}", head):
        return {"verdict": "ERROR", "reasons": ["BAD_REPO_OR_HEAD"]}
    p = _json(run, "pr", "view", str(pr), "--repo", repo, "--json", "state,mergeCommit,baseRefName")
    out, ok = {"repo": repo, "pr": pr, "reviewed_head": head}, True
    if p["state"] != "MERGED" or not p.get("mergeCommit"):
        return {**out, "verdict": "NOT_MERGED", "state": p["state"]}
    mc = p["mergeCommit"]["oid"]
    parents = _json(run, "api", f"repos/{repo}/commits/{mc}", "--jq", "[.parents[].sha]")
    on_base = run("api", f"repos/{repo}/compare/{mc}...{p['baseRefName']}", "--jq", ".status").strip()
    out.update(merge_commit=mc, head_is_parent=head in parents, merge_commit_on_base=on_base in ("identical", "ahead"))
    ok = out["head_is_parent"] and out["merge_commit_on_base"] and len(parents) == 2
    out["merge_commit_has_two_parents"] = len(parents) == 2
    out["verdict"] = "VERIFIED" if ok else "MISMATCH"
    return out


MERGE_METHOD_FLAGS = {"merge": "--merge"}  # same single source of truth as the runner's merge_argv



# --- Squash-merge verification (SPE-213) -------------------------------------------------------------------------------------
# After a squash the reviewed head is no longer a parent of the result, so the merge-commit test cannot apply. A squash is
# accepted only when (1) the squash commit has exactly one parent and is on the base, (2) its message records the Jira key, PR number,
# reviewed head and base, and (3) its tree is exactly the tree that reviewed head produces on that parent. Tree equality is
# exact (modes, deletions, renames, binaries); patch-id is not used because it ignores line positions and breaks when the base moved.
JIRA_KEY_RE = re.compile(r"[A-Z][A-Z0-9]{1,9}-[1-9][0-9]{0,6}")
BASE_REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
TRAILER_RE = re.compile(r"^(Jira|PR|Reviewed-Head|Base): (.+)$", re.M)


def check_squash_message(message, pr, head, base):
    """Reasons the squash commit message does not record this PR, head and base (empty list = ok), and the Jira key found."""
    subject = message.split("\n", 1)[0]
    trailers = {}
    for k, v in TRAILER_RE.findall(message):
        trailers.setdefault(k, []).append(v.strip())
    reasons, key = [], None
    for name in ("Jira", "PR", "Reviewed-Head", "Base"):
        if len(trailers.get(name, [])) != 1:
            reasons.append(f"SQUASH_TRAILER_{name.upper().replace('-', '_')}: need exactly one '{name}:' trailer")
    if reasons:
        return reasons, None
    key = trailers["Jira"][0]
    if not JIRA_KEY_RE.fullmatch(key):
        reasons.append("SQUASH_TRAILER_JIRA: not a Jira key")
    elif f"[{key}]" not in subject:
        reasons.append("SQUASH_SUBJECT_JIRA: the subject does not carry the same [KEY] as the Jira trailer")
    if trailers["PR"][0] != f"#{pr}":
        reasons.append("SQUASH_TRAILER_PR: PR trailer differs from the PR")
    if trailers["Reviewed-Head"][0] != head:
        reasons.append("SQUASH_TRAILER_HEAD: Reviewed-Head trailer differs from the reviewed head")
    if trailers["Base"][0] != base:
        reasons.append("SQUASH_TRAILER_BASE: Base trailer differs from the PR base")
    return reasons, key


def trial_merge_tree(git, clone, parent, head):
    """Tree git itself produces by merging `head` onto `parent` (no working tree, no refs). None when the merge is not clean."""
    rc, out = git(["-C", clone, "merge-tree", "--write-tree", parent, head])
    first = out.strip().splitlines()[0] if out.strip() else ""
    return first if rc == 0 and SHA_RE.fullmatch(first) else None


def _local_git(args):
    p = subprocess.run(["git", *args], capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL)
    return p.returncode, p.stdout


def verify_squash(run, repo, pr, head, clone=None, git=_local_git):
    if not REPO_RE.fullmatch(repo) or not SHA_RE.fullmatch(head):
        return {"verdict": "ERROR", "reasons": ["BAD_REPO_OR_HEAD"]}
    p = _json(run, "pr", "view", str(pr), "--repo", repo, "--json", "state,mergeCommit,baseRefName,headRefOid")
    out = {"repo": repo, "pr": pr, "method": "squash", "reviewed_head": head}
    if p["state"] != "MERGED" or not p.get("mergeCommit"):
        return {**out, "verdict": "NOT_MERGED", "state": p["state"]}
    squash, base = p["mergeCommit"]["oid"], p["baseRefName"]
    out.update(base=base, squash_commit=squash)
    if not BASE_REF_RE.fullmatch(base) or ".." in base:  # the ref goes into an API path and a git argv: never an option or a path trick
        return {**out, "verdict": "ERROR", "reasons": ["BAD_BASE_REF"]}
    reasons = []
    if p.get("headRefOid") != head:
        reasons.append("HEAD_DIFFERS: the PR's final head is not the reviewed head")
    c = _json(run, "api", f"repos/{repo}/commits/{squash}", "--jq",
              "{parents:[.parents[].sha],tree:.commit.tree.sha,message:.commit.message}")
    parents = c["parents"]
    if len(parents) != 1:
        reasons.append(f"SQUASH_PARENTS: expected one parent, found {len(parents)}")
    on_base = run("api", f"repos/{repo}/compare/{squash}...{base}", "--jq", ".status").strip()
    if on_base not in ("identical", "ahead"):
        reasons.append("SQUASH_NOT_ON_BASE")
    msg_reasons, key = check_squash_message(c["message"], pr, head, base)
    reasons += msg_reasons
    out["jira"] = key
    if len(parents) == 1:
        parent = parents[0]
        out["base_parent"] = parent
        rel = run("api", f"repos/{repo}/compare/{parent}...{head}", "--jq", ".status").strip()
        if rel in ("ahead", "identical"):  # parent is an ancestor of the reviewed head: no merge engine needed
            head_tree = run("api", f"repos/{repo}/commits/{head}", "--jq", ".commit.tree.sha").strip()
            out["content_check"] = "tier-a"
            if head_tree != c["tree"]:
                reasons.append("CONTENT_DIFFERS: squash tree differs from the reviewed head's tree")
        elif clone is None:
            out["content_check"] = "unproven"
            out["verdict"] = "CONTENT_UNPROVEN"
            out["reasons"] = reasons + ["base moved after review: pass --clone PATH to prove content with a trial merge"]
            return out
        else:
            out["content_check"] = "tier-b"
            rc1, _ = git(["-C", clone, "fetch", "--quiet", "origin", base, f"refs/pull/{pr}/head"])
            trial = trial_merge_tree(git, clone, parent, head) if rc1 == 0 else None
            if trial is None:
                reasons.append("TRIAL_MERGE_FAILED: the reviewed head does not merge cleanly onto the squash parent")
            elif trial != c["tree"]:
                reasons.append("CONTENT_DIFFERS: squash tree differs from a trial merge of the reviewed head")
    out["reasons"] = reasons
    out["verdict"] = "MISMATCH" if reasons else "VERIFIED"
    return out


def verify(run, repo, pr, head, method="merge", clone=None):
    if method == "squash":
        return verify_squash(run, repo, pr, head, clone)
    if method != "merge":
        return {"verdict": "ERROR", "reasons": ["BAD_METHOD"]}
    return verify_merge_commit(run, repo, pr, head)


def merge_command(facts):
    flag = MERGE_METHOD_FLAGS[facts.get("merge_method", "merge")]
    command = f"gh pr merge {facts['pr']} --repo {facts['repo']} {flag} --match-head-commit {facts['head']}"
    return command + (" --admin" if facts.get("standing_admin_merge") else "")


# --- Canonical executor (SPE-118): one trusted way to run an eligible merge ------------------------------------------------
# The runner (scripts/owner-merge-runner.py, installed at ~/.claude/bin/owner-merge-runner) re-validates the PR itself and is the
# only command the single Trusted ALLOW rule names. check offers it when it is installed, the repo is in the owner's runner
# allowlist and the host allows exactly that command; otherwise it offers the direct pinned command, which the host ASKs for.
# A runner refusal is binding: no direct-merge fallback is ever printed alongside it.
RUNNER_REL = os.path.join(".claude", "bin", "owner-merge-runner")
ALLOWLIST_REL = os.path.join(".claude", "owner-merge-runner-allowlist.json")
EVIDENCE_REL = os.path.join(".claude", "owner-merge-evidence")


def evidence_path(facts, home):
    return os.path.join(home, EVIDENCE_REL, f"{facts['repo'].replace('/', '__')}-{facts['pr']}-{facts['head'][:12]}.json")


def runner_command(facts, home):
    return (f"{os.path.join(home, RUNNER_REL)} --repo {facts['repo']} --pr {facts['pr']} --expect-head {facts['head']} "
            f"--review-evidence {evidence_path(facts, home)}")


def runner_available(home):
    """(installed, allowlisted repo names lower-cased). Reads only the allowlist's repo keys; any problem means not available."""
    runner = os.path.join(home, RUNNER_REL)
    installed = os.path.isfile(runner) and not os.path.islink(runner) and os.access(runner, os.X_OK)
    try:
        with open(os.path.join(home, ALLOWLIST_REL)) as fh:
            repos = {k.lower() for k in json.load(fh)["repos"]}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        repos = set()
    return installed, repos


def select_executor(settings, facts, home, installed, repos):
    """Pure: the command to run for a PASS and the host permission that judges it. Runner only when it is host-allowed."""
    if facts.get("standing_admin_merge"):
        command = merge_command(facts)
        return {"executor": "direct-gh", "command": command, "host": host_permission(settings, command),
                "admin_rule": "--admin comes from standing_admin_targets: the base %s is listed there in this repository's local-first trust "
                              "entry (reason %s). A plain command needs the owner to remove that base from standing_admin_targets; "
                              "missing CI evidence is a separate refusal (NO_CI_EVIDENCE) and stays one."
                              % (facts.get("base"), facts.get("standing_admin_reason"))}
    if facts.get("standing_normal_merge"):
        command = merge_command(facts)
        return {"executor": "direct-gh", "command": command, "host": host_permission(settings, command),
                "normal_rule": "standing_normal_targets authorizes only this exact base and uses the ordinary merge command; GitHub protections and required reviews still apply"}
    if installed and facts["repo"].lower() in repos:
        command = runner_command(facts, home)
        host = host_permission(settings, command, rtk_twin=False)
        # The twin is never an authorization, but an explicit deny aimed at it still turns the runner off (the baseline rtk asks are not a signal).
        if host == "allow" and host_permission(settings, command) != "deny":
            return {"executor": "owner-merge-runner", "command": command, "host": host, "evidence_path": evidence_path(facts, home)}
    command = merge_command(facts)
    return {"executor": "direct-gh", "command": command, "host": host_permission(settings, command)}



# --- Squash repositories (SPE-213) -------------------------------------------------------------------------------------------
# A repo opts in by merge_method=squash in the owner's runner allowlist. For such a repo the gate (a) refuses an ordinary PR whose
# branch/title cannot be squashed (the runner would refuse it too, so say it early), (b) refuses to print a direct `gh pr merge`
# for an ordinary PR, because only the runner builds a squash and the agent never picks the method, (c) holds a stacked child
# whose parent was squash merged until it is retargeted and refreshed, and (d) prints the verify command with the right method.
_RUNNER_MOD = None


def _runner_module():
    global _RUNNER_MOD
    if _RUNNER_MOD is None:
        spec = importlib.util.spec_from_file_location("owner_merge_runner_for_gate", os.path.join(os.path.dirname(os.path.abspath(__file__)), "owner-merge-runner.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _RUNNER_MOD = mod
    return _RUNNER_MOD


def repo_merge_config(home, repo):
    """(method, projects) from the allowlist. ('merge', []) when the file, the repo or the key is absent or the file does not parse
    (the runner fails closed on its own then). ('invalid', []) when the repo IS listed but its squash keys are malformed, so the gate
    never prints a direct merge for an owner who meant squash."""
    try:
        with open(os.path.join(home, ALLOWLIST_REL)) as fh:
            repos = {k.lower(): v for k, v in json.load(fh)["repos"].items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return "merge", []
    cfg = repos.get(repo.lower())
    if cfg is None:
        return "merge", []
    if not isinstance(cfg, dict):
        return "invalid", []
    method, projects = cfg.get("merge_method", "merge"), cfg.get("jira_projects", [])
    if method not in ("merge", "squash") or not isinstance(projects, list) \
            or (method == "squash" and not projects) or (method == "merge" and projects):
        return "invalid", []
    return method, projects


def _stacked_on_squashed_parent(run, repo, base, default_branch):
    """The merged parent PR number when `base` is still the head branch of a squash-merged parent, else None. Bounded so a reused or
    long-lived branch name cannot hold PRs forever: the parent must have merged into the default branch as a single-parent commit
    (a squash) and the base branch must still sit exactly on that parent's final head."""
    if not BASE_REF_RE.fullmatch(base) or ".." in base:
        return "?"
    parents = _json(run, "pr", "list", "--repo", repo, "--state", "merged", "--head", base, "--json", "number,mergeCommit,baseRefName,headRefOid")
    for parent in parents:
        if parent.get("baseRefName") != default_branch or not parent.get("mergeCommit"):
            continue
        nparents = _json(run, "api", f"repos/{repo}/commits/{parent['mergeCommit']['oid']}", "--jq", "[.parents[].sha]|length")
        if nparents != 1:
            continue
        try:
            tip = run("api", f"repos/{repo}/branches/{base}", "--jq", ".commit.sha").strip()
        except RuntimeError as e:
            if "404" in str(e) or "Not Found" in str(e):  # branch gone: GitHub retargets the child itself
                continue
            raise  # any other failure (rate limit, network) must not read as "no hold"
        if tip == parent.get("headRefOid"):
            return parent["number"]
    return None


def squash_gate(run, home, repo, facts, executor):
    """(refuse_reasons, wait_reasons) for a squash repo; ([], []) for every other repo, with no extra gh call."""
    method, projects = repo_merge_config(home, repo)
    if method == "invalid":
        return ["SQUASH_CONFIG_INVALID: this repo's merge_method/jira_projects in the owner's allowlist are malformed; the owner must fix them"], []
    if method != "squash":
        return [], []
    sq = facts.get("_squash") or {}
    plan, key, why = _runner_module().merge_plan({"merge_method": "squash", "jira_projects": projects}, sq.get("head_ref", ""),
                                                 sq.get("title", ""), sq.get("default_branch", ""))
    refuse = list(why)
    if plan == "squash" and executor != "owner-merge-runner":
        refuse.append("SQUASH_REQUIRES_RUNNER: this repo squashes only through the owner-merge-runner; install it, add the repo to its allowlist and allow it")
    wait = []
    if plan == "squash" and facts.get("base") and facts["base"] != sq.get("default_branch"):
        parent = _stacked_on_squashed_parent(run, repo, facts["base"], sq.get("default_branch", ""))
        if parent == "?":
            wait.append("STACK_PARENT_SQUASHED: the base branch name is not safe to look up; retarget this PR to the default branch")
        elif parent:
            wait.append(f"STACK_PARENT_SQUASHED: parent PR #{parent} (head {facts['base']}) was squash merged and the base branch still sits on its "
                        f"final head; retarget this PR to {sq.get('default_branch')}, merge it in (no force-push), then re-review and re-run CI")
    return refuse, wait


def apply_squash(run, home, repo, verdict, reasons, facts, sel):
    """Fold the squash gate into a PASS: (verdict, reasons, sel). Shared by check and queue so neither prints a command the other refuses."""
    if verdict != "PASS" or sel is None:
        return verdict, reasons, sel
    refuse, wait = squash_gate(run, home, repo, facts, sel["executor"])
    if refuse:
        return "REFUSE", reasons + refuse + wait, None
    if wait:
        return "WAIT", reasons + wait, None
    return verdict, reasons, sel


# --- Three-outcome decision (SPE-118): ALLOW / ASK / DENY -----------------------------------------------------------------
# The gate verdict (PASS/WAIT/REFUSE) is only the engineering and GitHub dimensions. A decision also needs the host tool
# permission, and a PASS in one dimension is never a PASS in all. DENY is reserved for constraints nobody here may waive;
# everything a human, the author or the agent can resolve is ASK, so a missing approval is a request, not a dead end.
# (outcome, resolver, dimension) per reason code; resolver says who clears it.
DENY, ASK = "DENY", "ASK"
REASON_TABLE = {
    # Squash repositories (SPE-213): all are fixable by the author or the owner, none is a hard deny.
    "SQUASH_KEY_MISSING": (ASK, "author_fixes_title", "ENGINEERING_GATE"),
    "SQUASH_KEY_MISMATCH": (ASK, "author_fixes_title", "ENGINEERING_GATE"),
    "SQUASH_TITLE_UNSAFE": (ASK, "author_fixes_title", "ENGINEERING_GATE"),
    "SQUASH_REQUIRES_RUNNER": (ASK, "owner_installs_runner", "ENGINEERING_GATE"),
    "SQUASH_CONFIG_INVALID": (ASK, "owner_fixes_allowlist", "ENGINEERING_GATE"),
    "STACK_PARENT_SQUASHED": (ASK, "author_retargets_child", "GITHUB_MERGE_ELIGIBILITY"),
    # Post-merge squash verification (SPE-213): a mismatch is an incident to investigate, never a waivable gate.
    "CONTENT_DIFFERS": (DENY, "none", "ENGINEERING_GATE"),
    "HEAD_DIFFERS": (DENY, "none", "ENGINEERING_GATE"),
    "SQUASH_NOT_ON_BASE": (DENY, "none", "ENGINEERING_GATE"),
    "SQUASH_PARENTS": (DENY, "none", "ENGINEERING_GATE"),
    "SQUASH_SUBJECT_JIRA": (DENY, "none", "ENGINEERING_GATE"),
    "SQUASH_TRAILER_BASE": (DENY, "none", "ENGINEERING_GATE"),
    "SQUASH_TRAILER_HEAD": (DENY, "none", "ENGINEERING_GATE"),
    "SQUASH_TRAILER_JIRA": (DENY, "none", "ENGINEERING_GATE"),
    "SQUASH_TRAILER_PR": (DENY, "none", "ENGINEERING_GATE"),
    "TRIAL_MERGE_FAILED": (DENY, "none", "ENGINEERING_GATE"),
    "UNAUTHORIZED_REPO": (DENY, "none", "GITHUB_MERGE_ELIGIBILITY"), "NOT_CANONICAL_REPO": (DENY, "none", "GITHUB_MERGE_ELIGIBILITY"),
    "FORK_REPO": (DENY, "none", "GITHUB_MERGE_ELIGIBILITY"), "CROSS_REPOSITORY_HEAD": (DENY, "none", "GITHUB_MERGE_ELIGIBILITY"),
    "NOT_OPEN": (DENY, "none", "GITHUB_MERGE_ELIGIBILITY"), "BLOCKED_BY_REPOSITORY_RULES": (DENY, "none", "GITHUB_MERGE_ELIGIBILITY"),
    "NOT_REPO_ADMIN": (DENY, "none", "GITHUB_MERGE_ELIGIBILITY"), "NO_MERGE_PERMISSION": (DENY, "none", "GITHUB_MERGE_ELIGIBILITY"),
    "OWNER_NOT_ADMINISTERED_BY_VIEWER": (DENY, "none", "GITHUB_MERGE_ELIGIBILITY"),
    "OWNER_IDENTITY_NOT_VERIFIED": (DENY, "none", "GITHUB_MERGE_ELIGIBILITY"),
    "CI_FAILED": (DENY, "author_fixes_ci", "ENGINEERING_GATE"),  # a genuinely failed check is not waivable here; remediate
    "CI_UNAVAILABLE_RECORD_MISSING": (ASK, "agent_posts_ci_unavailable_record", "ENGINEERING_GATE"),
    "DRAFT": (ASK, "author_marks_ready", "GITHUB_MERGE_ELIGIBILITY"), "CONFLICTS": (ASK, "author_resolves_conflicts", "GITHUB_MERGE_ELIGIBILITY"),
    "STALE_BRANCH": (ASK, "agent_revalidates", "GITHUB_MERGE_ELIGIBILITY"),
    "MERGE_STATE_NOT_CLEAN": (ASK, "agent_revalidates", "GITHUB_MERGE_ELIGIBILITY"),
    "BASE_NOT_DEFAULT_OR_DEPLOY": (ASK, "founder_authorizes_target", "GITHUB_MERGE_ELIGIBILITY"),
    "FUTURE_VERSION_INTO_MAIN": (ASK, "founder_authorizes_release", "GITHUB_MERGE_ELIGIBILITY"),
    "MERGEABILITY_UNKNOWN": (ASK, "agent_revalidates", "GITHUB_MERGE_ELIGIBILITY"),
    "MERGE_STATE_UNKNOWN": (ASK, "agent_revalidates", "GITHUB_MERGE_ELIGIBILITY"),
    "THIRD_PARTY_NEEDS_OWNER_APPROVAL": (ASK, "owner_github_approval", "GITHUB_APPROVAL_REQUIREMENT"),
    "OWNER_APPROVAL_STALE": (ASK, "owner_github_approval", "GITHUB_APPROVAL_REQUIREMENT"),
    "AWAITING_BOT_APPROVAL": (ASK, "owner_github_approval", "GITHUB_APPROVAL_REQUIREMENT"),
    "FORMAL_APPROVAL_REQUIRED": (ASK, "owner_github_approval", "GITHUB_APPROVAL_REQUIREMENT"),
    "MAINTENANCE_EXCEPTION_REQUIRES_RUNNER": (ASK, "owner_github_approval", "GITHUB_APPROVAL_REQUIREMENT"),
    "UNVERIFIED_AUTHOR": (ASK, "owner_review", "GITHUB_APPROVAL_REQUIREMENT"),
    "CHANGES_REQUESTED": (ASK, "author_addresses_review", "GITHUB_APPROVAL_REQUIREMENT"),
    "NO_REVIEW_EVIDENCE": (ASK, "agent_runs_independent_review", "ENGINEERING_GATE"),
    "REVIEW_STALE": (ASK, "agent_runs_independent_review", "ENGINEERING_GATE"),
    "REVIEW_NOT_INDEPENDENT": (ASK, "agent_runs_independent_review", "ENGINEERING_GATE"),
    "REVIEWER_ID_NOT_A_ROLE": (ASK, "agent_reissues_review_with_role_id", "ENGINEERING_GATE"),
    "REVIEW_PROVENANCE_MISMATCH": (ASK, "agent_reissues_review_with_role_id", "ENGINEERING_GATE"),
    "REVIEWER_NOT_ALLOWLISTED": (ASK, "agent_reissues_review_with_role_id", "ENGINEERING_GATE"),
    "RUNNER_CI_POLICY_INCOMPATIBLE": (ASK, "owner_enrolls_local_equivalent_ci", "ENGINEERING_GATE"),
    "CONTROLLED_REVIEW_REQUIRED": (ASK, "agent_runs_independent_review", "ENGINEERING_GATE"),
    "CONTROLLED_REVIEW_STALE": (ASK, "agent_runs_independent_review", "ENGINEERING_GATE"),
    "CONTROLLED_REVIEW_INVALID": (ASK, "agent_runs_independent_review", "ENGINEERING_GATE"),
    "CONTROLLED_REVIEW_AMBIGUOUS": (ASK, "agent_runs_independent_review", "ENGINEERING_GATE"),
    "CONTROLLED_SCOPE_CHANGED": (ASK, "agent_revalidates", "ENGINEERING_GATE"),
    "REVIEW_NOT_CLEAN": (ASK, "author_fixes_findings", "ENGINEERING_GATE"),
    "UNRESOLVED_REVIEW_THREADS": (ASK, "author_resolves_threads", "ENGINEERING_GATE"),
    "REVIEW_THREADS_TRUNCATED": (ASK, "owner_review", "ENGINEERING_GATE"),
    "EVIDENCE_TRUNCATED": (ASK, "owner_review", "ENGINEERING_GATE"),
    "COMMENTS_UNREADABLE": (ASK, "agent_revalidates", "ENGINEERING_GATE"),
    "CI_PENDING": (ASK, "agent_revalidates", "ENGINEERING_GATE"),
    "NO_CI_EVIDENCE": (ASK, "founder_risk_decision", "ENGINEERING_GATE"),
    "RUNNER_SKIPPED_REQUIRED_CHECK_UNCOVERED": (ASK, "owner_enrolls_local_equivalent_ci", "ENGINEERING_GATE"),
    "RUNNER_SKIPPED_REQUIRED_CHECK_NO_LOCAL_PASS": (ASK, "agent_records_local_ci", "ENGINEERING_GATE"),
    "NOT_PRIVATE": (DENY, "none", "GITHUB_MERGE_ELIGIBILITY"),
    "LOCAL_CI_FAILED": (DENY, "author_fixes_ci", "ENGINEERING_GATE"),  # a local run that executed and failed is never overridden by a later pass
    "LOCAL_CI_LOGS_UNVERIFIED": (ASK, "agent_reruns_local_ci", "ENGINEERING_GATE"),
    "LOCAL_CI_MISSING": (ASK, "agent_reruns_local_ci", "ENGINEERING_GATE"), "LOCAL_CI_STALE": (ASK, "agent_reruns_local_ci", "ENGINEERING_GATE"),
    "LOCAL_CI_MISMATCH": (ASK, "agent_reruns_local_ci", "ENGINEERING_GATE"), "LOCAL_CI_MALFORMED": (ASK, "agent_reruns_local_ci", "ENGINEERING_GATE"),
    "LOCAL_CI_COMMANDS_MISMATCH": (ASK, "agent_reruns_local_ci", "ENGINEERING_GATE"),
    "LOCAL_CI_CONTEXT_MISMATCH": (ASK, "agent_reruns_local_ci", "ENGINEERING_GATE"),
    "LOCAL_FIRST_SCOPE": (ASK, "founder_risk_decision", "ENGINEERING_GATE"),
}
SEVERITY = {"ALLOW": 0, ASK: 1, DENY: 2}
HOST_OUTCOME = {"allow": "ALLOW", "ask": ASK, "deny": DENY, "classifier": ASK, "not_evaluated": ASK}
_HOST_RANK = {"deny": 3, "ask": 2, "classifier": 1, "allow": 0}


def host_permission(settings_paths, command, rtk_twin=True):
    """HOST_TOOL_PERMISSION for the exact pinned command, from the permission rules of one or more settings files.

    Pass every layer you have (user, project, local, managed): rules are pooled and deny > ask > allow, and both the plain and the
    rtk-rewritten spelling are judged (the live hook rewrites commands). Only the layers passed are read, so `allow` means "allowed by
    these files", not "allowed by the host". Anything unparseable fails closed to `ask`: a non-string rule, a malformed `Bash(`
    rule, or a bare `Bash` in ask. A bare `Bash` deny is a deny. No rule at all means the Auto Mode classifier decides, which is not
    an authorization, so it is `classifier`. Nothing from the files is printed.
    """
    if not settings_paths:
        return "not_evaluated"
    if isinstance(settings_paths, str):
        settings_paths = [settings_paths]
    import importlib.util
    import pathlib
    spec = importlib.util.spec_from_file_location("permission_rollout", pathlib.Path(__file__).resolve().with_name("permission-rollout.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    pooled, broken = {"deny": [], "ask": [], "allow": []}, False
    for path in settings_paths:
        perms = (json.load(open(path)).get("permissions") or {})
        for bucket in pooled:
            for r in perms.get(bucket, []):
                if not isinstance(r, str) or (r.startswith("Bash(") and not r.endswith(")")):
                    broken = True
                elif r == "Bash" and bucket == "deny":
                    return "deny"
                elif r == "Bash" and bucket == "ask":
                    broken = True
                else:
                    pooled[bucket].append(r)
    # rtk_twin=False judges only the literal spelling: the rewrite hook only touches commands rtk knows (gh, git, ...), never an absolute-path program
    spellings = (command, "rtk " + command) if rtk_twin else (command,)
    result = max((mod.static_decision(c, pooled) for c in spellings), key=lambda d: _HOST_RANK[d])
    return "ask" if broken and _HOST_RANK[result] < _HOST_RANK["ask"] else result


def decide(verdict, reasons, facts, host="not_evaluated", command=None):
    """Combine the dimensions into ALLOW / ASK / DENY. Pure: no I/O, so every cell of the matrix is testable."""
    dims = {"PR_OWNER_CLASS": facts.get("class", "UNKNOWN"), "ENGINEERING_GATE": "PASS", "GITHUB_APPROVAL_REQUIREMENT": "SATISFIED",
            "GITHUB_MERGE_ELIGIBILITY": "ELIGIBLE", "HOST_TOOL_PERMISSION": host}
    if facts.get("class") == "A" or facts.get("approval_basis") == "maintenance-exception":
        dims["GITHUB_APPROVAL_REQUIREMENT"] = "NOT_REQUIRED"
    outcome, asks, denies = "ALLOW", [], []
    if verdict == "ERROR":
        return {"outcome": DENY, "dimensions": dims, "asks": [], "denies": ["ERROR: the gate could not evaluate; fail closed"]}
    for text in reasons:
        code = text.split(":", 1)[0].strip()
        o, resolver, dim = REASON_TABLE.get(code, (ASK, "owner_review", "ENGINEERING_GATE"))  # an unknown reason is never ALLOW
        state = "BLOCKED" if o == DENY else "PENDING"
        if dim == "ENGINEERING_GATE":
            state = "FAIL" if o == DENY else "PENDING"
        elif dim == "GITHUB_APPROVAL_REQUIREMENT":
            state = "OWNER_APPROVAL_MISSING" if resolver == "owner_github_approval" else "PENDING"
        if dims[dim] in ("PASS", "SATISFIED", "NOT_REQUIRED", "ELIGIBLE") or state in ("BLOCKED", "FAIL"):
            dims[dim] = state  # a hard state is never softened by a later, milder reason
        (denies if o == DENY else asks).append({"reason": text, "resolver": resolver})
        if SEVERITY[o] > SEVERITY[outcome]:
            outcome = o
    if outcome == "ALLOW":  # every engineering/GitHub dimension passed; the host tool permission is the last, separate gate
        outcome = HOST_OUTCOME[host]
        if outcome == ASK:
            asks.append({"reason": f"HOST_TOOL_PERMISSION {host}: the host does not allow this merge to run without a prompt",
                         "resolver": "host_prompt"})
        elif outcome == DENY:
            denies.append({"reason": "HOST_TOOL_PERMISSION deny: a host rule denies this merge", "resolver": "none"})
    out = {"outcome": outcome, "dimensions": dims, "asks": asks, "denies": denies}
    if outcome in ("ALLOW", ASK) and verdict == "PASS":  # an approved ASK covers this one operation at this one head, nothing wider
        out["approval_scope"] = "exactly the pinned operation: " + (command or merge_command(facts))
    return out


def host_denied(repo, pr, head, message, home=None):
    """Print-only record of a host refusal. A denial stands: no alternate route is ever offered. In a squash repo the operation
    that was denied is the runner's, so that is what is printed; a direct merge command would be the wrong method there."""
    if not REPO_RE.fullmatch(repo) or not re.fullmatch(r"[0-9a-f]{40}", head):
        raise ValueError("bad repo or head")
    home = home or os.path.expanduser("~")
    text = re.sub(r"[\r\n]+", " ", message)[:300]
    facts = {"pr": pr, "repo": repo, "head": head}
    blocked = runner_command(facts, home) if repo_merge_config(home, repo)[0] in ("squash", "invalid") else merge_command(facts)
    return {"status": "HARNESS_PERMISSION_BLOCK", "action": "stop", "alternate_route_allowed": False,
            "blocked_operation": blocked,
            "host_message": text,
            "owner_action": "Run the blocked_operation yourself (prefix ! in the session), or approve it from /permissions > Recently denied. Then run verify."}


def evidence_line(head, reviewer, verdict="PASS", blocking=0, *, base_sha=None, recipe_sha256=None,
                  scope=None, authorization=None, harness=None, session=None):
    """The record line (and, with harness and session, a second OWNER-MERGE-PROVENANCE line). `reviewer` is the stable role id."""
    if not re.fullmatch(r"[0-9a-f]{40}", head) or not re.fullmatch(r"[A-Za-z0-9._:-]{3,64}", reviewer):
        raise ValueError("head must be a full 40-hex sha and reviewer a plain identifier")
    if reviewer_id_problem(reviewer):
        raise ValueError(reviewer_id_problem(reviewer))
    if (harness is None) != (session is None):
        raise ValueError("--harness and --session go together")
    provenance = ""
    if harness is not None:
        if provenance_problem(reviewer, harness, session):
            raise ValueError(provenance_problem(reviewer, harness, session))
        provenance = f"\nOWNER-MERGE-PROVENANCE head={head} reviewer={reviewer} harness={harness} session={session}"
    if verdict not in ("PASS", "FAIL") or blocking < 0:
        raise ValueError("verdict must be PASS or FAIL and blocking >= 0")
    line = f"OWNER-MERGE-REVIEW head={head} verdict={verdict} blocking={blocking} reviewer={reviewer}"
    extension = (base_sha, recipe_sha256, scope, authorization)
    if all(value is None for value in extension):
        return line + provenance
    if (not re.fullmatch(r"[0-9a-f]{40}", str(base_sha or ""))
            or not re.fullmatch(r"[0-9a-f]{64}", str(recipe_sha256 or ""))
            or scope != "project-scripts" or authorization != "standing-project-work"):
        raise ValueError("controlled review requires a full base sha, recipe digest, project-scripts scope and standing-project-work authorization")
    return (f"{line} base_sha={base_sha} recipe_sha256={recipe_sha256} "
            f"scope=project-scripts authorization=standing-project-work" + provenance)


def evidence_json(repo, pr, base, head, reviewer, kind="independent-agent", now=None, reviewed_at=None, harness=None, session=None):
    """The review-evidence record the validating runner reads (see owner-merge-runner.py load_evidence). Print-only; unsigned.

    It records that an independent review of this exact head passed. It is never a GitHub approval, and the runner (not this
    record) enforces the head pin, the checks and the class rules. `reviewed_at` is when the review completed (the `check` output's
    `evidence_reviewed_at`, the review comment's time); it defaults to now and must not lie in the future.
    """
    import time
    if not REPO_RE.fullmatch(repo) or not re.fullmatch(r"[1-9][0-9]{0,8}", str(pr)) or not re.fullmatch(r"[0-9a-f]{40}", head) \
            or not re.fullmatch(r"[A-Za-z0-9._/-]{1,200}", base) or not re.fullmatch(r"[A-Za-z0-9._:-]{3,64}", reviewer) \
            or kind not in ("human", "independent-agent"):
        raise ValueError("repo, pr, base, head (40-hex), reviewer and kind (human|independent-agent) must be well formed")
    if reviewer_id_problem(reviewer):
        raise ValueError(reviewer_id_problem(reviewer))
    if (harness is None) != (session is None) or (harness is not None and provenance_problem(reviewer, harness, session)):
        raise ValueError("--harness and --session go together and must match the reviewer role")
    current = time.time() if now is None else now
    if reviewed_at is not None:
        if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", str(reviewed_at)):
            raise ValueError("reviewed_at must be UTC, like 2026-11-14T02:47:00Z")
        import calendar
        if calendar.timegm(time.strptime(reviewed_at, "%Y-%m-%dT%H:%M:%SZ")) > current + 60:
            raise ValueError("reviewed_at is in the future")
    record = {"repo": repo, "pr": int(pr), "base": base, "head": head, "verdict": "PASS", "reviewer": reviewer, "reviewer_kind": kind,
              "reviewed_at": reviewed_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(current))}
    if harness is not None:
        record.update(reviewer_harness=harness, reviewer_session=session)   # provenance only; the runner decides on `reviewer`
    return record


def review_comment(run, repo, pr, head, local_first=None):
    """(createdAt, reviewer) of the review record the gate `check` would accept for this exact head; raises ValueError otherwise.

    Mirrors `check`: every at-head OWNER-MERGE-REVIEW record by the authenticated user must be PASS with blocking=0 (a newer clean
    record never hides an older failing one, and the reverse), the reviewer id may not be the authenticated login, self, author or
    coordinator, and where `check` demands the controlled review format (the repository is in `local_first`, the rollup is empty and
    the PR touches a controlled pinned path) exactly one record must bind the current base commit and recipe digest.
    createdAt is when that review was recorded; it is the comment's creation time, not its last edit, which can only make it earlier.
    The PR must still be at `head`, so a review of an older head is never stamped onto a newer one.
    """
    if not REPO_RE.fullmatch(repo) or not re.fullmatch(r"[1-9][0-9]{0,8}", str(pr)) or not re.fullmatch(r"[0-9a-f]{40}", head):
        raise ValueError("repo, pr and head (40-hex) must be well formed")
    me = run("api", "user", "--jq", ".login").strip().lower()
    p = _json(run, "pr", "view", str(pr), "--repo", repo, "--json", "headRefOid,baseRefOid,statusCheckRollup,files,comments")
    if p["headRefOid"] != head:
        raise ValueError("the PR is no longer at this head; the recorded review does not apply")
    comments, rest_n, comments_error = merged_comments(run, repo, pr, p.get("comments"))
    if comments_error:
        raise ValueError(f"the PR comments could not be read from REST: {comments_error}")
    if (rest_n or 0) >= 100 or len(p.get("comments") or []) >= 100:
        raise ValueError("100 or more comments; the newest record may be hidden, so no completion time is stamped")
    mine = [(c.get("createdAt"), re.sub(r"```.*?```", "", c.get("body") or "", flags=re.S)) for c in comments
            if (c.get("author") or {}).get("login", "").lower() == me]
    entry = (local_first or {}).get(repo.lower())
    try:
        private = _json(run, "repo", "view", repo, "--json", "isPrivate").get("isPrivate")
    except Exception:
        private = None   # cannot tell: the Sonar row keeps counting, exactly as before
    visible, _ = rollup_without_unavailable_sonar(p.get("statusCheckRollup") or [], private, repo)
    controlled = bool(entry and not visible and _controlled_pin_candidate(p.get("files"), entry))
    rejected = (me, *NOT_INDEPENDENT_IDS)
    if controlled:
        recipe = local_first_recipe_sha256(entry)
        lines = [(at, line) for at, text in mine for line in REVIEW_LINE_RE.findall(text)
                 if re.match(r"^OWNER-MERGE-REVIEW\s+head=" + re.escape(head) + r"(?:\s|$)", line)]
        legacy = [(at, REVIEW_RE.fullmatch(l)) for at, l in lines if REVIEW_RE.fullmatch(l)]
        parsed = [(at, CONTROLLED_REVIEW_RE.fullmatch(l)) for at, l in lines if CONTROLLED_REVIEW_RE.fullmatch(l)]
        applicable = [(at, m) for at, m in parsed if m.group(5) == p.get("baseRefOid") and m.group(6) == recipe]
        if any(m.group(2) != "PASS" or m.group(3) != "0" for _, m in legacy + applicable):
            raise ValueError("REVIEW_NOT_CLEAN: a recorded review for this head has blocking findings or a non-PASS verdict")
        if len(legacy) + len(parsed) != len(lines):
            raise ValueError("CONTROLLED_REVIEW_INVALID: a review record for this head is malformed")
        if len(applicable) != 1:
            raise ValueError("CONTROLLED_REVIEW_REQUIRED: exactly one controlled review record must bind this head, the base commit and the check recipe")
        at, m = applicable[0]
        if m.group(4).lower() in rejected:
            raise ValueError("REVIEW_NOT_INDEPENDENT: reviewer id is the author or coordinator")
        if reviewer_id_problem(m.group(4)):
            raise ValueError(reviewer_id_problem(m.group(4)))
        if not at:
            raise ValueError("the review comment has no creation time")
        return at, m.group(4)
    found = [(at, m) for at, text in mine for m in REVIEW_RE.findall(text) if m[0] == head]
    if not found:
        raise ValueError("no OWNER-MERGE-REVIEW comment by the authenticated user for this head")
    if any(m[1] != "PASS" or m[2] != "0" for _, m in found):
        raise ValueError("REVIEW_NOT_CLEAN: a recorded review for this head has blocking findings or a non-PASS verdict")
    at, m = found[-1]
    if m[3].lower() in rejected:
        raise ValueError("REVIEW_NOT_INDEPENDENT: reviewer id is the author or coordinator")
    if reviewer_id_problem(m[3]):
        raise ValueError(reviewer_id_problem(m[3]))
    if not at:
        raise ValueError("the review comment has no creation time")
    return at, m[3]


def review_completed_at(run, repo, pr, head, local_first=None):
    """The createdAt of the review record the gate would accept for this head (see review_comment)."""
    return review_comment(run, repo, pr, head, local_first)[0]


def queue_report(run, repo, prs, owners, ci_unavailable=False, settings=None, version_policy=None, ci_exception=False, local_first=None):
    """Text plan for the owner: gate verdict per PR, in the order given. Print-only."""
    lines, first = [], True
    for n in prs:
        try:
            verdict, reasons, facts = evaluate(run, repo, n, owners, ci_unavailable, version_policy=version_policy, ci_exception=ci_exception, local_first=local_first)
        except Exception as e:
            lines.append(f"#{n} ERROR  {type(e).__name__}: {str(e)[:200]}")
            continue
        if verdict == "PASS":
            early = runner_reviewer_reasons(os.path.expanduser("~"), repo, facts) + maintenance_executor_reasons(os.path.expanduser("~"), repo, facts)
            if early:
                verdict, reasons = "REFUSE", reasons + early
        sel = select_executor(settings, facts, os.path.expanduser("~"), *runner_available(os.path.expanduser("~"))) if verdict == "PASS" else None
        try:
            verdict, reasons, sel = apply_squash(run, os.path.expanduser("~"), repo, verdict, reasons, facts, sel)
        except Exception as e:
            lines.append(f"#{n} ERROR  {type(e).__name__}: {str(e)[:200]}")
            continue
        decision = decide(verdict, reasons, facts, sel["host"] if sel else "not_evaluated", sel and sel["command"])
        lines.append(f"#{n} {verdict} [{facts.get('class', '?')}] decision={decision['outcome']}" + (f"  {'; '.join(reasons)}" if reasons else ""))
        if verdict == "WAIT" and facts.get("approve_command"):
            lines.append("  owner action (the agent must not run this), then re-run check: " + facts["approve_command"])
        if verdict == "PASS" and decision["outcome"] == DENY:
            lines.append("  not runnable: " + "; ".join(d["reason"] for d in decision["denies"]))
        elif verdict == "PASS":
            head = "  run: " if first else "  after the previous merge, re-run check (this branch will then be behind): "
            lines.append(head + sel["command"])
            if sel.get("evidence_path"):
                lines.append("  (write the review-evidence file named above only after an independent review PASS at this exact head)")
            first = False
    return "\n".join(lines)


def read_local_first(a):
    """The trust file is read only when the owner passed --ci-exception; an explicit path or an unreadable file is an error, not a skip."""
    if not a.ci_exception:
        return None
    return read_owner_file(a.local_first_config or LOCAL_FIRST_DEFAULT, bool(a.local_first_config), load_local_first,
                           "local-first CI config", os.path.dirname(os.path.expanduser(LOCAL_FIRST_DEFAULT)))


def main(argv=None, run=None):
    run = run or gh
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("check", "verify"):
        sp = sub.add_parser(name)
        sp.add_argument("--repo", required=True)
        sp.add_argument("--pr", type=int, required=True)
    sub.choices["check"].add_argument("--owners", required=True)
    sub.choices["check"].add_argument("--ci-unavailable", action="store_true")
    sub.choices["check"].add_argument("--ci-exception", action="store_true",
                                      help="accept an OWNER-MERGE-CI-EXCEPTION record for a repository with no hosted CI workflows")
    SETTINGS_HELP = "settings.json whose permission rules are read (never printed) to judge HOST_TOOL_PERMISSION; repeat for every layer (user, project, local, managed)"
    sub.choices["check"].add_argument("--settings", action="append", help=SETTINGS_HELP)
    POLICY_HELP = ("approved version-branch policy (JSON, schema 1, owner-governed, outside every product repo); "
                   f"default {VERSION_POLICY_DEFAULT} when it exists")
    sub.choices["check"].add_argument("--version-policy", help=POLICY_HELP)
    LOCAL_HELP = f"owner trust file for the local-first CI basis (JSON, schema 1; only read with --ci-exception); default {LOCAL_FIRST_DEFAULT} when it exists"
    sub.choices["check"].add_argument("--local-first-config", help=LOCAL_HELP)
    sub.choices["verify"].add_argument("--head", required=True)
    sub.choices["verify"].add_argument("--method", choices=("merge", "squash"), default="merge")
    sub.choices["verify"].add_argument("--clone", help="local clone used only to prove content by a trial merge when the base moved after review (squash)")
    q = sub.add_parser("queue")
    q.add_argument("--repo", required=True)
    q.add_argument("--prs", required=True, help="comma-separated PR numbers, in the order to consider")
    q.add_argument("--owners", required=True)
    q.add_argument("--ci-unavailable", action="store_true")
    q.add_argument("--ci-exception", action="store_true")
    q.add_argument("--settings", action="append", help=SETTINGS_HELP)
    q.add_argument("--version-policy", help=POLICY_HELP)
    q.add_argument("--local-first-config", help=LOCAL_HELP)
    d = sub.add_parser("host-denied")
    d.add_argument("--repo", required=True)
    d.add_argument("--pr", type=int, required=True)
    d.add_argument("--head", required=True)
    d.add_argument("--message", default="")
    e = sub.add_parser("evidence-line")
    e.add_argument("--head", required=True)
    e.add_argument("--reviewer", required=True)
    e.add_argument("--verdict", default="PASS")
    e.add_argument("--blocking", type=int, default=0)
    e.add_argument("--base-sha")
    e.add_argument("--recipe-sha256")
    e.add_argument("--scope", choices=("project-scripts",))
    e.add_argument("--authorization", choices=("standing-project-work",))
    e.add_argument("--harness", choices=PROVENANCE_HARNESSES, help="which harness ran the review (writes an OWNER-MERGE-PROVENANCE line)")
    e.add_argument("--session", help="the subagent or session id of this review run; provenance only, never put it in --reviewer")
    me_ = sub.add_parser("maintenance-evidence-line")
    me_.add_argument("--head", required=True)
    me_.add_argument("--base-sha", required=True)
    me_.add_argument("--reviewer", required=True)
    me_.add_argument("--harness", choices=("claude", "codex"), required=True)
    me_.add_argument("--session", required=True)
    for dimension in MAINT_DIMENSIONS:
        me_.add_argument(f"--{dimension}", required=True, help=f"one specific, affirmative sentence of evidence on {dimension}")
    ce = sub.add_parser("ci-exception-line")
    ce.add_argument("--head", required=True)
    ej = sub.add_parser("evidence-json")
    ej.add_argument("--repo", required=True)
    ej.add_argument("--pr", required=True)
    ej.add_argument("--base", default="main")
    ej.add_argument("--head", required=True)
    ej.add_argument("--reviewer", required=True)
    ej.add_argument("--kind", default="independent-agent")
    ej.add_argument("--harness", choices=PROVENANCE_HARNESSES)
    ej.add_argument("--session")
    ej.add_argument("--reviewed-at", help="review completion time, UTC; default now")
    ej.add_argument("--from-review-comment", action="store_true",
                    help="take reviewed_at from the authenticated user's OWNER-MERGE-REVIEW comment for this head (refuses without one)")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "evidence-json":
            at = a.reviewed_at
            if a.from_review_comment:
                if at:
                    raise ValueError("--from-review-comment and --reviewed-at are alternatives")
                lf = read_owner_file(LOCAL_FIRST_DEFAULT, False, load_local_first, "local-first CI config",
                                     os.path.dirname(os.path.expanduser(LOCAL_FIRST_DEFAULT)))
                at = review_completed_at(run, a.repo, a.pr, a.head, lf)
            print(json.dumps(evidence_json(a.repo, a.pr, a.base, a.head, a.reviewer, a.kind, reviewed_at=at, harness=a.harness, session=a.session), indent=1))
            return 0
        if a.cmd == "evidence-line":
            print(evidence_line(a.head, a.reviewer, a.verdict, a.blocking, base_sha=a.base_sha,
                                recipe_sha256=a.recipe_sha256, scope=a.scope, authorization=a.authorization,
                                harness=a.harness, session=a.session))
            return 0
        if a.cmd == "maintenance-evidence-line":
            print(maintenance_evidence_lines(a.head, a.base_sha, a.reviewer, a.harness, a.session,
                                             {name: getattr(a, name) for name in MAINT_DIMENSIONS}))
            return 0
        if a.cmd == "ci-exception-line":
            if not re.fullmatch(r"[0-9a-f]{40}", a.head):
                raise ValueError("bad head")
            print(f"OWNER-MERGE-CI-EXCEPTION head={a.head} basis=no-hosted-ci local_equivalent=PASS")
            return 0
        if a.cmd == "host-denied":
            print(json.dumps(host_denied(a.repo, a.pr, a.head, a.message), indent=1))
            return 1
        if a.cmd == "queue":
            owners = [o.strip() for o in a.owners.split(",") if o.strip()]
            if not owners or not all(OWNER_RE.fullmatch(o) for o in owners):
                print(json.dumps({"verdict": "REFUSE", "reasons": ["BAD_OWNERS"]}))
                return 1
            policy = read_version_policy(a.version_policy or VERSION_POLICY_DEFAULT, bool(a.version_policy))
            text = queue_report(run, a.repo, [int(x) for x in a.prs.split(",")], owners, a.ci_unavailable, a.settings, policy, a.ci_exception,
                                read_local_first(a))
            print(text)
            return 0 if all(re.match(r"#\d+ PASS ", l) for l in text.splitlines() if l.startswith("#")) else 1
        if a.cmd == "check":
            owners = [o.strip() for o in a.owners.split(",") if o.strip()]
            if not owners or not all(OWNER_RE.fullmatch(o) for o in owners):
                print(json.dumps({"verdict": "REFUSE", "reasons": ["BAD_OWNERS"]}))
                return 1
            policy = read_version_policy(a.version_policy or VERSION_POLICY_DEFAULT, bool(a.version_policy))
            verdict, reasons, facts = evaluate(run, a.repo, a.pr, owners, a.ci_unavailable, version_policy=policy, ci_exception=a.ci_exception,
                                               local_first=read_local_first(a))
            if verdict == "PASS":
                early = runner_reviewer_reasons(os.path.expanduser("~"), a.repo, facts) + maintenance_executor_reasons(os.path.expanduser("~"), a.repo, facts)
                if early:
                    verdict, reasons = "REFUSE", reasons + early
            out = {"verdict": verdict, "reasons": reasons, **{k: v for k, v in facts.items() if k != "_squash"}}
            sel = None
            if verdict == "PASS":
                sel = select_executor(a.settings, facts, os.path.expanduser("~"), *runner_available(os.path.expanduser("~")))
                verdict, reasons, sel = apply_squash(run, os.path.expanduser("~"), a.repo, verdict, reasons, facts, sel)
                out.update(verdict=verdict, reasons=reasons)
            if verdict == "PASS" and repo_merge_config(os.path.expanduser("~"), a.repo)[0] == "squash":
                out["merge_method"] = "squash"
                out["verify_command"] = f"owner-merge-gate.py verify --repo {a.repo} --pr {a.pr} --head {facts['head']} --method squash --clone <local clone, needed only if the base moved>"
            host = sel["host"] if sel else "not_evaluated"
            out["decision"] = decide(verdict, reasons, facts, host, sel and sel["command"])
            if sel and out["decision"]["outcome"] != DENY:  # a host deny leaves nothing to run
                out["merge_command"], out["executor"] = sel["command"], sel["executor"]
                if sel.get("evidence_path"):
                    out["evidence_path"] = sel["evidence_path"]
                    out["evidence_note"] = ("write this file only after an independent review PASS at this exact head "
                                            "(owner-merge-gate.py evidence-json --from-review-comment); the runner refuses without it")
                    if facts.get("review_comment_at"):
                        out["evidence_reviewed_at"] = facts["review_comment_at"]
            print(json.dumps(out, indent=1))
            if out["decision"]["outcome"] == DENY and verdict == "PASS":
                return 1
            return {"PASS": 0, "REFUSE": 1, "WAIT": 2}[verdict]
        out = verify(run, a.repo, a.pr, a.head, a.method, a.clone)
        print(json.dumps(out, indent=1))
        return 0 if out["verdict"] == "VERIFIED" else 1
    except Exception as e:  # any failure is an ERROR (exit 3), never read as a REFUSE or a WAIT
        print(json.dumps({"verdict": "ERROR", "reasons": [f"{type(e).__name__}: {str(e)[:300]}"],
                          "decision": {"outcome": DENY, "denies": ["ERROR: the gate could not evaluate; fail closed"]}}))
        return 3


if __name__ == "__main__":
    sys.exit(main())
