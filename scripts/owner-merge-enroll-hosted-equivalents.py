#!/usr/bin/env python3
"""Owner-run, idempotent enrolment of ONE repository's hosted_equivalents mapping in the runner allowlist (SPE-259).

  owner-merge-enroll-hosted-equivalents.py --repo OWNER/NAME --hosted-name 'test (ubuntu-latest)' --check linux-test \
        [--check ...] --platform linux [--arch x86_64] --key-file /abs/evidence.key [--allowlist PATH]          plan only: prints what would change
  ... --apply                                                                                      back up, write atomically, re-validate

What it changes, and nothing else:
  * the repository's entry: require_signed_evidence true, the mapped checks added to required_local_checks, the hosted_equivalents entry;
  * the top-level evidence_key_file (one key for the whole allowlist). Because a key file makes signed evidence the default for every
    repository, each OTHER repository that does not state require_signed_evidence is pinned to false, so enrolling one repository
    changes no other repository's behaviour.
It refuses a repository that is not on the allowlist or lacks local_equivalent_ci, never creates or prints the key, never touches the
local-first trust file, and re-reads the result through the runner's own validation (every repository entry must still load).
Nothing is applied without --apply; a backup of the previous bytes is written first."""
import argparse
import importlib.util
import json
import os
import pathlib
import sys
import time

_SPEC = importlib.util.spec_from_file_location("omr", pathlib.Path(__file__).resolve().with_name("owner-merge-runner.py"))
omr = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(omr)

DEFAULT_ALLOWLIST = "~/.claude/owner-merge-runner-allowlist.json"
BACKUP_DIR = "~/.claude/backups"


class Refused(Exception):
    pass


def plan(doc, repo, hosted_name, checks, platform, key_file, arch=None):
    """(new document, human-readable list of changes). Raises Refused; never mutates `doc`."""
    new = json.loads(json.dumps(doc))
    repos = new.get("repos") if isinstance(new, dict) else None
    if not isinstance(repos, dict):
        raise Refused("allowlist has no repos object")
    matches = [k for k in repos if isinstance(k, str) and k.lower() == repo.lower()]
    if len(matches) > 1:
        raise Refused(f"{repo} appears under several case variants; the runner reads only one of them")
    key = matches[0] if matches else None
    if key is None:
        raise Refused(f"{repo} is not on the allowlist; enrol it for local_equivalent_ci first")
    entry = repos[key]
    if not isinstance(entry, dict) or entry.get("local_equivalent_ci") is not True:
        raise Refused(f"{repo} has no local_equivalent_ci: true; a mapping only applies to the local-equivalent route")
    changes = []
    current_key = new.get("evidence_key_file")
    if current_key not in (None, key_file):
        raise Refused("the allowlist already names a different evidence_key_file; refusing to replace it")
    if current_key is None:
        new["evidence_key_file"] = key_file
        changes.append(f"set evidence_key_file {key_file}")
        for name, other in repos.items():
            if name != key and isinstance(other, dict) and "require_signed_evidence" not in other:
                other["require_signed_evidence"] = False   # keeps today's behaviour; a key file would otherwise sign-require it
                changes.append(f"pin {name}: require_signed_evidence false (unchanged behaviour)")
    if entry.get("require_signed_evidence") is not True:
        entry["require_signed_evidence"] = True
        changes.append(f"{key}: require_signed_evidence true")
    required = entry.setdefault("required_local_checks", [])
    mapping = entry.setdefault("hosted_equivalents", {})
    if not isinstance(required, list) or not isinstance(mapping, dict):
        raise Refused(f"{key} has a malformed required_local_checks or hosted_equivalents")
    for check in checks:
        if check not in required:
            required.append(check)
            changes.append(f"{key}: required_local_checks += {check}")
    want = {"checks": list(checks), "platform": platform, **({"arch": arch} if arch else {})}
    existing = mapping.get(hosted_name)
    if isinstance(existing, dict) and existing.get("arch") and existing.get("arch") != arch:
        # Dropping or changing a declared architecture silently weakens the evidence requirement.
        raise Refused(f"{key}: the mapping for {hosted_name!r} declares arch {existing.get('arch')!r}; refusing to drop or change it "
                      "(pass the same --arch, or edit the allowlist by hand if the owner really means it)")
    if mapping.get(hosted_name) != want:
        mapping[hosted_name] = want
        changes.append(f"{key}: hosted_equivalents[{hosted_name!r}] = {want}")
    return new, changes


def validate(path):
    """Every repository entry must load through the runner's own validation (also checks the key file's trust)."""
    allow = omr.load_allowlist(path)
    if allow["evidence_key_file"] is not None:
        omr.load_key(allow["evidence_key_file"])
    for repo in allow["repos"]:
        omr.repo_config(allow, repo)


def validate_document(directory, new):
    """Run the runner's own validation on `new` before anything is written, from a private temp file beside the allowlist."""
    tmp = os.path.join(directory, f".allowlist-check.{os.getpid()}.json")
    write_atomic(tmp, json.dumps(new))
    try:
        validate(tmp)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def write_atomic(path, text):
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.lexists(tmp):
            os.unlink(tmp)
        raise


def main(argv=None, out=sys.stdout):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0], allow_abbrev=False)
    p.add_argument("--repo", required=True)
    p.add_argument("--hosted-name", required=True)
    p.add_argument("--check", action="append", required=True, dest="checks")
    p.add_argument("--platform", required=True, choices=omr.EXEC_PLATFORMS)
    p.add_argument("--arch", choices=omr.EXEC_ARCHS, help="CPU architecture the mapped checks must prove (omit to leave the mapping architecture-agnostic)")
    p.add_argument("--key-file", required=True)
    p.add_argument("--allowlist", default=DEFAULT_ALLOWLIST)
    p.add_argument("--backup-dir", default=BACKUP_DIR)
    p.add_argument("--apply", action="store_true")
    a = p.parse_args(argv)
    path = os.path.abspath(os.path.expanduser(a.allowlist))
    try:
        if not omr.REPO_RE.fullmatch(a.repo) or not os.path.isabs(a.key_file):
            raise Refused("--repo must be OWNER/NAME and --key-file an absolute path")
        omr.load_key(a.key_file)   # exists, user-owned, private, outside a worktree, usable length; never printed
        raw = omr.read_trusted_file(path, "allowlist", 0o022)
        doc = json.loads(raw.decode("utf-8"))
        new, changes = plan(doc, a.repo, a.hosted_name, a.checks, a.platform, a.key_file, a.arch)
        if not omr.valid_hosted_equivalents(new["repos"][next(k for k in new["repos"] if k.lower() == a.repo.lower())]["hosted_equivalents"],
                                             True, new["repos"][next(k for k in new["repos"] if k.lower() == a.repo.lower())]["required_local_checks"]):
            raise Refused("the resulting hosted_equivalents entry is not valid (OS label vs platform, architecture hint vs arch, or mapped check not required locally)")
        if not changes:
            print("already enrolled: no change", file=out)
            validate(path)
            return 0
        validate_document(os.path.dirname(path), new)   # the plan itself must produce an allowlist the runner accepts
        for line in changes:
            print(("apply: " if a.apply else "plan:  ") + line, file=out)
        if not a.apply:
            print("plan only; re-run with --apply to write", file=out)
            return 0
        backups = os.path.expanduser(a.backup_dir)
        os.makedirs(backups, mode=0o700, exist_ok=True)
        os.chmod(backups, 0o700)
        backup = os.path.join(backups, f"owner-merge-runner-allowlist.{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.{time.time_ns() % 10**6:06d}.json")
        fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
        with open(path, "rb") as again:   # lost-update guard: someone edited it since the plan was read
            if again.read() != raw:
                raise Refused("the allowlist changed while planning; nothing was written, re-run")
        write_atomic(path, json.dumps(new, indent=2, sort_keys=False) + "\n")
        try:
            validate(path)
        except Exception as e:   # any failure to re-validate restores the exact previous bytes
            write_atomic(path, raw.decode("utf-8"))
            detail = "; ".join(e.args[0]) if isinstance(e, omr.Refused) else type(e).__name__
            raise Refused("the written allowlist failed validation and was rolled back: " + detail[:200])
        print(f"applied; backup {backup}", file=out)
        return 0
    except omr.Refused as e:
        print("REFUSED: " + "; ".join(e.args[0])[:300], file=sys.stderr)
        return 1
    except (Refused, OSError, ValueError, TypeError, AttributeError, KeyError) as e:
        print(f"REFUSED: {e}"[:300], file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
