#!/usr/bin/env python3
"""Classify ONE workflow step as light or heavy, from the command it would run (ADR 0017, owner policy 2026-11-26).

Only a genuinely resource-heavy step enters the heavy queue. A light step runs at once, whatever the lanes hold. This tool is the
shared, deterministic answer to "which one is this step?", so that sessions stop hand-typing a class per call:

    classify-step.py [--trust-file PATH] -- COMMAND [ARG...]      prints one JSON object, exit 0 (classified) or 3 (unknown)

weight  light   -> run the step now, directly, outside any lane; never wait behind a queued step for it
        heavy   -> `heavy-run --class <class> ...` (or `--class auto`); the step waits only for a lane
        unknown -> not recognised; read the class table in docs/RESOURCE-ADMISSION.md and declare a class yourself

The failure direction that matters is UNDER-charging (heavy work called light), so light is an allow-list of exact, known-safe shapes:
every other command, flag or wrapper form is `unknown` or heavy, never light. It never guesses and never executes anything. A wrapper
that hides its work (`owner-merge-local-ci.py record`) is classified by the checks the owner's pinned trust file lists for that repo,
and the heaviest check wins. The tool reads nothing else and writes nothing.

Limits: it sees argv only. A tool's own config (a repo's `diff.external`, a `.cargo/config.toml` alias) can name a program the argv does not, so
a hostile checkout is out of scope; and a symlink inside a trusted tool directory is not followed.
"""
import argparse
import configparser
import glob
import json
import os
import re
import sys

LIGHT, PYTHON_GATE, BUILD_CRATE, BUILD_WORKSPACE, CONTAINER = "light", "python-gate", "build-crate", "build-workspace", "container-suite"
ORDER = {LIGHT: 0, PYTHON_GATE: 1, BUILD_CRATE: 2, BUILD_WORKSPACE: 3, CONTAINER: 4}
# Classes a trust-file check may declare for itself (SPE-216). Must equal LOCAL_CHECK_CLASSES in owner-merge-gate.py (a test pins it).
LOCAL_CHECK_CLASSES = (PYTHON_GATE, BUILD_CRATE, BUILD_WORKSPACE, CONTAINER)
SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
LOCAL_DIR = os.path.expanduser("~/.config/coding-agent-environment/local")
DEFAULT_TRUST = os.path.join(LOCAL_DIR, "local-first-ci.json")
WRAPPER_SCRIPT = "owner-merge-local-ci.py"
PINNED_SCRIPTS = {"local-pip-audit.py": (LIGHT, "owner-pinned short dependency audit"),
                  "local-agent-python-check.py": (BUILD_CRATE, "owner-pinned Python journey test suite")}

PASS_THROUGH = {"env", "time", "command", "exec", "nohup"}                 # bare launchers; a flag or value after them is unknown
UV_BOOL_FLAGS = {"--locked", "--frozen", "--no-sync", "--isolated", "--no-project", "--all-extras", "--no-build", "--no-dev", "--no-editable",
                 "--offline", "--quiet", "-q", "--verbose", "-v", "--exact", "--no-cache", "--active", "--all-packages", "--no-env-file",
                 "--reinstall", "--refresh", "--upgrade", "-U", "--native-tls", "--no-config", "--all-groups", "--no-default-groups", "--no-binary"}
UV_KEEP_ENV_FLAGS = {"--locked", "--frozen", "--no-sync"}   # SPE-615: the only uv run flags that leave the project environment as it is
UV_VALUE_FLAGS = {"--with", "--with-editable", "--with-requirements", "--extra", "--group", "--only-group", "--no-group", "--python", "-p",
                  "--project", "--directory", "--env-file", "--no-binary-package", "--no-build-package", "--index", "--index-url",
                  "--default-index", "--resolution", "--prerelease", "--package", "--reinstall-package", "--upgrade-package",
                  "--refresh-package", "--no-install-package", "--config-file", "--cache-dir", "-w", "--index-strategy", "--link-mode",
                  "--keyring-provider", "--python-preference", "--color", "--find-links", "-f", "--constraints", "-c", "--overrides",
                  "--exclude-newer", "--exclude-newer-package", "--config-setting", "-C", "--python-platform", "--python-version"}
CARGO_LIGHT = {"fmt", "metadata", "tree", "locate-project", "audit", "deny", "search", "version", "--version", "-V", "help"}
CARGO_HEAVY = {"build", "b", "test", "t", "nextest", "clippy", "check", "c", "bench", "doc", "run", "r", "llvm-cov", "tarpaulin", "miri", "install"}
DOCKER_LIGHT = {"ps", "inspect", "version", "info", "logs", "images", "ls", "stats", "port"}   # only as the FIRST argument, no global flag before
DOCKER_BINARIES = {"docker", "podman", "nerdctl", "docker-compose", "podman-compose"}
NATIVE_GATE = {"pytest", "py.test", "mypy", "pyright", "tox", "nox", "pip-audit", "pip_audit", "coverage", "tsc", "vitest", "jest", "mvn", "gradle", "gradlew"}
NODE_HEAVY = {"test", "build", "ci", "install", "i", "e2e", "typecheck", "compile", "vitest", "jest", "tsc"}
# Playwright is left out on purpose: its browser processes are not measured (docs/RESOURCE-ADMISSION.md), so it stays "declare the class yourself".
NPX_TOOLS = {"vitest", "jest", "tsc"}   # `npx|npm exec TOOL ...` with the tool as the FIRST argument; any flag before it (--package=evil) can change what runs
GO_HEAVY = {"build", "test", "vet", "install"}
MAKE_HEAVY = {"test", "build", "all", "check", "ci", "docker"}
GIT_LIGHT = {"status", "diff", "log", "show", "rev-parse", "ls-files", "describe", "blame", "cat-file", "rev-list", "for-each-ref"}
# git accepts unambiguous abbreviations of long options (`--upload-p=PROG` runs PROG), so a deny-list cannot work: only these exact
# read-only flags (and the `--name=value` forms below) keep a git step light; any other `-`/`--` token makes it unknown.
GIT_SAFE_FLAGS = {"--stat", "--numstat", "--shortstat", "--name-only", "--name-status", "--check", "--cached", "--staged", "--oneline", "--graph",
                  "--decorate", "--no-color", "--abbrev-commit", "--patch", "-p", "--no-patch", "-s", "-n", "-w", "--quiet", "--exit-code", "--all",
                  "--first-parent", "--merges", "--no-merges", "--reverse", "--follow", "--no-pager", "--short", "--branch", "-b", "--porcelain",
                  "--ignored", "-uno", "-unormal", "-uall", "--show-toplevel", "--git-dir", "--abbrev-ref", "--verify", "--is-inside-work-tree",
                  "--no-ext-diff", "--no-textconv", "--", "--tags", "--long", "--always", "--dirty"}
GIT_SAFE_VALUE_PREFIXES = ("--format=", "--pretty=", "--max-count=", "--since=", "--until=", "--author=", "--grep=", "--diff-filter=", "--abbrev=",
                           "--porcelain=", "--git-dir=", "-U", "--unified=", "--relative=")
GIT_GLOBAL_WITH_VALUE = {"-C", "--git-dir", "--work-tree", "--namespace"}
TRUSTED_BIN_DIRS = {"/usr/bin", "/bin", "/usr/local/bin", "/opt/homebrew/bin", os.path.expanduser("~/.cargo/bin"), os.path.expanduser("~/.local/bin")}
RECORDER_FLAGS = {"--repo", "--pr", "--base", "--worktree", "--expect-head", "--evidence-host"}   # `--config` (another trust file) is not allowed
GH_LIGHT = {"pr": {"view", "list", "checks", "diff", "status"}, "issue": {"view", "list", "status"}, "run": {"view", "list"},
            "repo": {"view"}, "release": {"view", "list"}, "workflow": {"view", "list"}, "auth": {"status"}, "label": {"list"},
            "gist": {"view"}, "search": None, "status": None, "api": None}          # None = any arguments; never checkout/create/clone/extension/alias
# Read/inspect/format/lint tools that do no build and start no program, minus the flags that make them execute one.
LIGHT_BINARIES = {"jq": (), "yq": (), "grep": (), "rg": ("--pre", "--pre-glob", "--hostname-bin"), "ls": (), "cat": (), "head": (), "tail": (), "uniq": (), "wc": (), "diff": (),
                  "echo": (), "printf": (), "test": (), "true": (), "false": (), "sleep": (), "mkdir": (), "cp": (), "mv": (), "touch": (),
                  "stat": (), "date": (), "basename": (), "dirname": (), "tr": (), "cut": (), "ruff": (), "black": (), "isort": (),
                  "shellcheck": (), "yamllint": (), "codespell": (), "gitleaks": (), "actionlint": ("-shellcheck", "-pyflakes"),
                  "markdownlint": ("--rules", "-r", "--custom-rules", "--config", "-c"), "shasum": (), "sha256sum": (), "readlink": (), "realpath": (),
                  "wait": (), "tee": ()}
MODULE_LIGHT = {"json.tool", "ruff", "black", "isort"}
HELP_FLAGS = ("--help", "-h", "--version", "-V")


def _is_assignment(token):
    return "=" in token and not token.startswith("-") and token.split("=", 1)[0].replace("_", "").isalnum()


def _result(klass, reason, cargo=None):
    out = {"weight": "light" if klass == LIGHT else "heavy", "class": klass, "reason": reason}
    if cargo is False or klass == PYTHON_GATE:
        out["cargo"] = False      # a pinned pure-Python tool run: heavy-run declares --no-cargo-target (no Cargo-target exclusion)
    return out


def _unknown(reason):
    return {"weight": "unknown", "class": None, "reason": reason}


def _under(path, directory):
    """True when `path` resolves to a file directly inside `directory` (a same-named script elsewhere is not the pinned one)."""
    return os.path.dirname(os.path.realpath(path)) == os.path.realpath(directory)


def peel(argv):
    """Strip transparent launchers down to the real command. Returns (tokens, notes); notes say which wrappers were crossed.
    An env assignment, a flag after a bare launcher, an unknown uv flag or a `rtk`/`timeout` form this does not model makes the
    result `["<?>"]`: the caller reports unknown rather than misreading a value as the command."""
    tokens, notes = [t for t in argv if isinstance(t, str)], set()
    while tokens:
        base = os.path.basename(tokens[0])
        if "/" in tokens[0] and not _is_assignment(tokens[0]) and os.path.dirname(tokens[0]) not in TRUSTED_BIN_DIRS:
            return tokens, notes                  # a launcher/tool at a repo-local path is not the system one: _classify_core says unknown
        if _is_assignment(tokens[0]):
            notes.add("env")
            tokens = tokens[1:]
        elif base == "rtk" and len(tokens) > 1 and tokens[1] in ("test", "err"):
            tokens = tokens[2:]                       # `rtk test CMD` / `rtk err CMD` run CMD; this `test` is not coreutils test
        elif base == "rtk":
            tokens = tokens[1:]
            if tokens and tokens[0] in ("proxy", "gain", "discover", "summary", "init", "config"):
                return ["<?>"], notes
        elif base in PASS_THROUGH:
            tokens = tokens[1:]
            if tokens and tokens[0].startswith("-"):
                return ["<?>"], notes
        elif base == "timeout":
            rest = tokens[1:]
            if not rest or rest[0].startswith("-") or not rest[0].rstrip("smhd").replace(".", "").isdigit():
                return ["<?>"], notes
            tokens = rest[1:]
        elif base == "uv" and len(tokens) > 1 and tokens[1] == "run":
            rest, i = tokens[2:], 0
            while i < len(rest) and rest[i].startswith("-"):
                flag = rest[i].split("=", 1)[0]
                if flag == "--no-sync":
                    notes.add("uv-nosync")
                if flag not in UV_KEEP_ENV_FLAGS:
                    notes.add("uv-env")               # --with, --extra, --python, --no-project ...: the environment is not the project's own
                if flag in UV_VALUE_FLAGS:
                    i += 1 if "=" in rest[i] else 2
                elif flag in UV_BOOL_FLAGS:
                    i += 1
                else:
                    return ["<?>"], notes
            notes.add("uv")
            tokens = rest[i:]
        elif base.startswith("python") and len(tokens) > 2 and tokens[1] == "-m" and ("/" not in tokens[0] or os.path.dirname(tokens[0]) in TRUSTED_BIN_DIRS):
            notes.add("module")
            return ["<module>", tokens[2]] + tokens[3:], notes
        else:
            break
    return tokens, notes


def _packages(args):
    """Package selectors before `--` (after it the flags belong to the test binary): list of values."""
    own, values, i = (args[:args.index("--")] if "--" in args else args), [], 0
    while i < len(own):
        if own[i] in ("-p", "--package") and i + 1 < len(own):
            values.append(own[i + 1])
            i += 2
            continue
        if own[i].startswith("--package="):
            values.append(own[i].split("=", 1)[1])
        i += 1
    return values


def _cargo(args):
    lead = [a for a in args if not a.startswith("+")][:1]      # the subcommand must come first (after an optional +toolchain)
    sub = lead[0] if lead else ""
    if sub.startswith("-") and sub not in ("--version", "-V"):
        return _unknown("a cargo flag before the subcommand can swallow it (`cargo --config version build`)")
    if sub in CARGO_LIGHT:
        return _result(LIGHT, f"cargo {sub} does not compile the workspace")
    if sub not in CARGO_HEAVY:
        return _unknown(f"cargo {sub or '(none)'} is not in the table")
    if "--workspace" in args or "--all" in args:
        return _result(BUILD_WORKSPACE, f"cargo {sub} --workspace compiles every member")
    packages = _packages(args)
    if len(packages) == 1 and not any(ch in packages[0] for ch in "*?["):
        return _result(BUILD_CRATE, f"cargo {sub} is scoped to one package")
    if packages:
        return _result(BUILD_WORKSPACE, f"cargo {sub} names several or glob packages; charged as the workspace")
    return _result(BUILD_WORKSPACE, f"cargo {sub} without a package selector builds the whole workspace")


def _trusted_checks(repo, trust_file):
    try:
        with open(trust_file) as handle:
            checks = json.load(handle)["repos"][repo]["checks"]
        out = []
        for c in checks:
            if not (isinstance(c, dict) and isinstance(c.get("argv"), list)):
                continue
            declared = c.get("class")
            if "class" in c and declared not in LOCAL_CHECK_CLASSES:
                return None       # an unknown declared class refuses the whole recorder step rather than being ignored
            out.append((c["argv"], declared))
        return out
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _with_declared(own, declared):
    """A trust-file check's own classification, raised (never lowered) to the class the owner declared for it. An unrecognised check
    (a `python3 -c` wrapper) takes the declared class; a recognised one keeps the heavier of the two. No declaration changes nothing."""
    if declared is None:
        return own
    if own["weight"] != "unknown" and ORDER[own["class"]] >= ORDER[declared]:
        return own
    return _result(declared, f"trust-file declared class {declared}" + ("" if own["weight"] == "unknown" else f" (above its own {own['class']})"))


def _git(args):
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] in ("-C", "--git-dir", "--work-tree", "--namespace") and i + 1 < len(args):
            i += 2
        elif args[i] == "--no-pager":
            i += 1
        else:
            return _unknown("git global option not in the read-only list")
    sub = args[i] if i < len(args) else ""
    if sub not in GIT_LIGHT:
        return _unknown(f"git {sub or '(none)'} may run hooks or commands")
    for tok in args[i + 1:]:
        if tok.startswith("-") and tok not in GIT_SAFE_FLAGS and not tok.startswith(GIT_SAFE_VALUE_PREFIXES) and not tok[1:].isdigit():
            return _unknown("git option not in the read-only list (git accepts abbreviated long options that execute programs)")
    return _result(LIGHT, f"git {sub} is read-only and runs no hook")


def _denied(tok, denylist):
    """A program-executing option, with one or two dashes (Go flags take both), `=value`, or an attached short value (`-rx.js`)."""
    if not tok.startswith("-"):
        return False
    name = tok.split("=", 1)[0].lstrip("-")
    for entry in denylist:
        bare = entry.lstrip("-")
        if name == bare or (len(entry) == 2 and tok.startswith(entry) and not tok.startswith("--")):
            return True
    return False


def _recorder_repo(args):
    """The repo of an exactly-formed `record --repo X --pr N --base B --worktree W [--expect-head H] [--evidence-host H]`, else None.
    The script's argparse takes abbreviations, `=` forms and the last duplicate, so anything but this exact shape is unknown."""
    if args[:1] != ["record"]:
        return None
    seen, rest = {}, args[1:]
    if len(rest) % 2:
        return None
    for i in range(0, len(rest), 2):
        flag, value = rest[i], rest[i + 1]
        if flag not in RECORDER_FLAGS or flag in seen or value.startswith("-"):
            return None
        seen[flag] = value
    return seen.get("--repo") if {"--repo", "--pr", "--base", "--worktree"} <= set(seen) else None


PATH_WORD = re.compile(r"/?[A-Za-z0-9_][A-Za-z0-9_./-]*")
NODE_SUFFIX = re.compile(r"(::[A-Za-z0-9_\[\].,:=+@%-]+)*")
PYTEST_BOOL = {"-q", "-qq", "-v", "-vv", "-vvv", "-x", "--exitfirst", "-s", "-l", "--showlocals", "-ra", "-rA", "-rf", "-rE", "-rs", "-rx", "-rX",
               "-rp", "-rP", "--no-header", "--no-summary", "--disable-warnings", "--strict-markers", "--strict-config", "--lf", "--last-failed",
               "--ff", "--failed-first", "--nf", "--new-first", "--co", "--collect-only"}
PYTEST_EQ = re.compile(r"--(tb=(auto|long|short|line|native|no)|maxfail=[0-9]{1,4}|durations=[0-9]{1,4}|color=(yes|no|auto))")
PYTEST_COV = re.compile(r"--cov(=[A-Za-z0-9_./-]{1,80})?|--no-cov|--cov-branch|--cov-append|--cov-fail-under=[0-9]{1,3}"
                        r"|--cov-report=(term|term-missing|xml|html|json)(:skip-covered)?")
# xdist is bounded: a literal worker count of 1-4 (the python-gate class declares 2 cpu slots; `-n auto` is the CPU count and stays conservative).
PYTEST_XDIST = re.compile(r"-n[1-2]|--numprocesses=[1-2]|--dist=(load|loadscope|loadfile|loadgroup)")
PYTEST_VALUE = {"-k", "-m"}                         # one expression value each; pytest evaluates it with its own parser, no import
MYPY_BOOL = {"--strict", "--ignore-missing-imports", "--no-error-summary", "--pretty", "--show-error-codes", "--show-column-numbers",
             "--check-untyped-defs", "--disallow-untyped-defs", "--warn-unused-ignores", "--explicit-package-bases", "--namespace-packages"}
MYPY_VALUE = {"-p": "package", "--package": "package", "-m": "module", "--module": "module"}
DOTTED = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*")
MYPY_EQ = re.compile(r"--python-version=3\.[0-9]{1,2}")


def _path_ok(word):
    return bool(PATH_WORD.fullmatch(word)) and ".." not in word.split("/")


def _scan(args, kind):
    """(positionals, ok) for a pytest/mypy argv, from an exact allow-list of flags (no abbreviation, `=` form or attached value is
    guessed). `--`, `-p`/`-c`/`-o`/`--rootdir`/`--pyargs`, a plugin, a config file, an interpreter path, `-n` or `--cov` are not on the list,
    so they are not ok and the caller keeps the existing conservative class."""
    positionals, i = [], 0
    while i < len(args):
        tok = args[i]
        if not tok.startswith("-"):
            positionals.append(tok)
        elif kind == "pytest" and (tok in PYTEST_BOOL or PYTEST_EQ.fullmatch(tok) or re.fullmatch(r"-[qvxsl]+", tok)):
            pass
        elif kind == "pytest" and (PYTEST_COV.fullmatch(tok) or PYTEST_XDIST.fullmatch(tok)):
            pass
        elif kind == "pytest" and tok in ("-n", "--numprocesses") and i + 1 < len(args) and re.fullmatch(r"[1-2]", args[i + 1]):
            i += 1
        elif kind == "pytest" and tok in PYTEST_VALUE and i + 1 < len(args) and not args[i + 1].startswith("-") and len(args[i + 1]) <= 500:
            i += 1
        elif kind == "mypy" and (tok in MYPY_BOOL or MYPY_EQ.fullmatch(tok)):
            pass
        elif kind == "mypy" and tok in MYPY_VALUE and i + 1 < len(args) and DOTTED.fullmatch(args[i + 1]):
            positionals.append(args[i + 1])        # a module/package name stands for its files, like a path
            positionals[-1] = "m:" + positionals[-1]
            i += 1
        else:
            return positionals, False
        i += 1
    return positionals, True


def _pytest(args):
    """Whole-suite pytest (no positional, or a directory) -> python-gate; every positional an explicit test file or node id -> light;
    any flag or word outside the exact shapes above -> the existing conservative build-crate. Argv shape only: a repo's pytest.ini,
    conftest or PYTEST_ADDOPTS can still name a plugin, which is out of scope like any tool config (the module docstring)."""
    positionals, ok = _scan(args, "pytest")
    if not ok:
        return _result(BUILD_CRATE, "pytest with a flag or word outside the known-safe shapes: charged conservatively")
    kinds = []
    for word in positionals:
        path = word.split("::", 1)[0]
        if not _path_ok(path) or not NODE_SUFFIX.fullmatch(word[len(path):]):
            return _result(BUILD_CRATE, "pytest with a positional that is not a plain path or node id: charged conservatively")
        kinds.append("file" if path.endswith(".py") else "dir" if "::" not in word else "bad")
    if "bad" in kinds:
        return _result(BUILD_CRATE, "pytest node id on a non-.py path: charged conservatively")
    if kinds and all(k == "file" for k in kinds):
        return _result(LIGHT, "pytest on explicit test files or node ids is a short focused run")
    return _result(PYTHON_GATE, "whole-suite pytest (no explicit test file, or a directory): pure-Python gate, Normal tier (queued, takes no Heavy lane)")


# SPE-615: what a project must show, cheaply and read-only, before `uv run pytest` is treated as the pure-Python Normal-tier gate. Anything
# the project declares that this cannot rule out (a container or browser dependency, a plugin named by config or conftest, an unsynced
# environment that `uv run` would build first) keeps the conservative class.
HEAVY_TEST_DEPS = re.compile(r"testcontainers|docker|playwright|selenium|pytest-docker|pyspark|torch|tensorflow|maturin|setuptools-rust", re.I)
HIDDEN_PYTEST_ENV = ("PYTEST_ADDOPTS", "PYTEST_PLUGINS")


def _slurp(path):
    with open(path, encoding="utf-8", errors="replace") as handle:
        return handle.read()


def _config_addopts(root):
    """The `addopts` strings pytest would read from the project's own config files (pytest.ini, pyproject.toml, tox.ini, setup.cfg)."""
    found = []
    for name in ("pytest.ini", "tox.ini", "setup.cfg"):
        path = os.path.join(root, name)
        if os.path.isfile(path):
            parser = configparser.ConfigParser(interpolation=None)
            parser.read(path, encoding="utf-8")
            for section in ("pytest", "tool:pytest"):
                if parser.has_option(section, "addopts"):
                    found.append(parser.get(section, "addopts"))
    path = os.path.join(root, "pyproject.toml")
    if os.path.isfile(path):
        import tomllib
        with open(path, "rb") as handle:
            doc = tomllib.load(handle)
        opts = (doc.get("tool", {}).get("pytest", {}) or {}).get("ini_options", {}) or {}
        addopts = opts.get("addopts")
        if isinstance(addopts, list):
            found.append(" ".join(str(a) for a in addopts))
        elif isinstance(addopts, str):
            found.append(addopts)
        if any(key in opts for key in ("plugins", "pythonpath_plugins")):
            found.append("-p hidden")
        native = (doc.get("tool", {}).get("pytest", {}) or {})   # pytest 9 native [tool.pytest] table
        native = {k: v for k, v in native.items() if k != "ini_options"}
        nat_addopts = native.get("addopts")
        if isinstance(nat_addopts, list):
            found.append(" ".join(str(a) for a in nat_addopts))
        elif isinstance(nat_addopts, str):
            found.append(nat_addopts)
        if any(key in native for key in ("plugins", "pythonpath_plugins", "required_plugins")):
            found.append("-p hidden")
    return found


def _project_ready(root, check_sync=True):
    """(ok, why): the project at `root` has a synced uv environment and nothing in its own pytest setup that the argv allow-list would refuse."""
    try:
        if not (os.path.isfile(os.path.join(root, "uv.lock")) and os.path.isfile(os.path.join(root, ".venv", "pyvenv.cfg"))):
            return False, "no synced .venv next to uv.lock: uv run may sync or build the environment first"
        if check_sync:
            # uv run (also with --locked/--frozen) installs what the lock says first; only a lock and pyproject no newer than the installed
            # packages prove that is a no-op. `--no-sync` never installs.
            site = [p for p in glob.glob(os.path.join(root, ".venv", "lib", "python*", "site-packages"))]
            newest = max((os.path.getmtime(p) for p in site), default=0.0)
            if not newest or any(os.path.getmtime(os.path.join(root, n)) > newest for n in ("uv.lock", "pyproject.toml") if os.path.isfile(os.path.join(root, n))):
                return False, "uv.lock or pyproject.toml is newer than the installed packages: uv run would sync (and may build) first"
        if any(os.environ.get(name) for name in HIDDEN_PYTEST_ENV):
            return False, "PYTEST_ADDOPTS or PYTEST_PLUGINS is set in the environment"
        for name in ("pyproject.toml", "uv.lock"):
            path = os.path.join(root, name)
            if os.path.isfile(path) and HEAVY_TEST_DEPS.search(_slurp(path)):
                return False, "the project depends on a container, browser, ML or native-build package"
        for conftest in (os.path.join(root, "conftest.py"), os.path.join(root, "tests", "conftest.py")):
            if os.path.isfile(conftest) and "pytest_plugins" in _slurp(conftest):
                return False, "a conftest names pytest_plugins"
        import shlex
        for addopts in _config_addopts(root):
            positionals, ok = _scan(shlex.split(addopts), "pytest")
            if not ok or positionals:
                return False, "the project's pytest addopts use a flag outside the known-safe shapes"
    except (OSError, ValueError, ImportError, UnicodeError, KeyError, TypeError, configparser.Error) as exc:
        return False, "the project's test setup could not be read (%s)" % type(exc).__name__
    return True, "synced uv environment, no hidden plugin or heavy dependency"


def _mypy(args):
    positionals, ok = _scan(args, "mypy")
    if not ok or not positionals or not all(w.startswith("m:") or _path_ok(w) for w in positionals):
        return _result(BUILD_CRATE, "mypy with a flag or word outside the known-safe shapes: charged conservatively")
    return _result(LIGHT, "mypy on named paths with plain flags is a short type check")


def _classify_core(tokens, notes, trust_file, depth):
    base, args = os.path.basename(tokens[0]), tokens[1:]
    if "/" in tokens[0] and tokens[0] != "<module>" and os.path.dirname(tokens[0]) not in TRUSTED_BIN_DIRS:
        return _unknown(f"{tokens[0]} is a path outside the system tool directories; a repo-local script can share a tool's name")
    if base == "<module>":
        name = args[0]
        if name == "pytest":
            return _pytest(args[1:])
        if name == "mypy":
            return _mypy(args[1:])
        if name in NATIVE_GATE:
            return _result(BUILD_CRATE, f"python -m {name} is a native test/type gate")
        return _result(LIGHT, f"python -m {name} is a formatter") if name in MODULE_LIGHT else _unknown(f"python -m {name} is not in the table")
    script = args[0] if base.startswith("python") and args and not args[0].startswith("-") else ""
    if script and os.path.basename(script) == WRAPPER_SCRIPT and _under(script, SCRIPT_DIR):
        if depth:
            return _unknown("nested trust-file wrapper")
        repo = _recorder_repo(args[1:])
        checks = _trusted_checks(repo, trust_file) if repo else None
        if not checks:
            return _unknown("owner-merge-local-ci.py: not the exact `record --repo ... --pr ... --base ... --worktree ...` form, or no pinned checks for that repo; declare the class yourself")
        parts = [_with_declared(classify(argv, trust_file, depth + 1), declared) for argv, declared in checks]
        if any(p["weight"] == "unknown" for p in parts):
            return _unknown("a pinned check is not recognised: " + "; ".join(p["reason"] for p in parts if p["weight"] == "unknown")[:200])
        top = max(parts, key=lambda p: ORDER[p["class"]])
        return _result(top["class"], f"heaviest of {len(parts)} pinned checks: {top['reason']}")
    if script and os.path.basename(script) in PINNED_SCRIPTS and _under(script, LOCAL_DIR) and len(args) == 1:
        return _result(*PINNED_SCRIPTS[os.path.basename(script)])
    recognised = base in LIGHT_BINARIES or base in ("cargo", "uv", "claude", "pytest", "mypy", "npm", "pnpm", "yarn", "go", "git", "gh")
    if len(args) == 1 and args[0] in HELP_FLAGS and (recognised or depth) and base not in DOCKER_BINARIES | {"mvn", "gradle", "gradlew"}:
        return _result(LIGHT, f"{base} with only a help/version flag prints and exits")
    if base in DOCKER_BINARIES:
        if args and args[0] in DOCKER_LIGHT:
            return _result(LIGHT, f"{base} {args[0]} only inspects")
        return _result(CONTAINER, f"{base} runs containers (docker-exclusive)")
    if base in ("cargo", "cargo-nextest"):
        return _cargo(args if base == "cargo" else ["nextest"] + args)
    if base in ("pytest", "py.test"):
        return _pytest(args)
    if base == "mypy":
        return _mypy(args)
    if base in NATIVE_GATE:
        return _result(BUILD_CRATE, f"{base} is a native test/type gate (no docker, no cargo target)")
    if base == "npx":
        return _result(BUILD_CRATE, f"npx {args[0]} is a native test/type gate") if args and args[0] in NPX_TOOLS else _unknown("npx runs a package this table does not name first")
    if base in ("npm", "pnpm", "yarn", "bun"):
        lead = args[:next((i for i, t in enumerate(args) if not t.startswith("-")), len(args))]
        if any("=" in t for t in lead):   # `npm --package=evil exec vitest`: a glued flag before the subcommand can change which package runs
            return _unknown(f"{base} has a --name=value flag before its subcommand")
    if base in ("npm", "pnpm", "yarn", "bun") and args[:1] in (["exec"], ["dlx"], ["x"]):
        rest = args[1:][1:] if args[1:2] == ["--"] else args[1:]
        return _result(BUILD_CRATE, f"{base} {args[0]} {rest[0]} is a native test/type gate") if rest and rest[0] in NPX_TOOLS else _unknown(f"{base} {args[0]} runs a package this table does not name first")
    if base in ("npm", "pnpm", "yarn", "bun"):
        sub = next((a for a in args if not a.startswith("-") and a not in ("run", "exec")), "")
        return _result(BUILD_CRATE, f"{base} {sub} is a native build/test") if sub in NODE_HEAVY else _unknown(f"{base} {sub or '(none)'} is not in the table")
    if base == "go":
        sub = args[0] if args else ""
        return _result(BUILD_CRATE, f"go {sub} is a native build/test") if sub in GO_HEAVY else _unknown(f"go {sub or '(none)'} is not in the table")
    if base == "uv" and args[:1] == ["build"]:
        return _result(BUILD_CRATE, "uv build compiles a wheel")
    if base == "make":
        sub = next((a for a in args if not a.startswith("-")), "")
        return _result(BUILD_CRATE, f"make {sub} is a native build/test") if sub in MAKE_HEAVY else _unknown(f"make {sub or '(default)'} is not in the table")
    if base == "git":
        return _git(args)
    if base == "gh":
        words = [a for a in args[:2] if not a.startswith("-")]     # a flag before the subcommand can swallow it (`gh pr -R view checkout`)
        if len(words) < len(args[:2]):
            return _unknown("gh flag before the subcommand")
        allowed = GH_LIGHT.get(words[0] if words else "", False)
        ok = allowed is None or (allowed and len(words) > 1 and words[1] in allowed)
        return _result(LIGHT, f"gh {' '.join(words[:2])} is a GitHub read call") if ok else _unknown(f"gh {' '.join(words[:2]) or '(none)'} is not a known read form")
    if base in LIGHT_BINARIES:
        if any(_denied(a, LIGHT_BINARIES[base]) for a in args):
            return _unknown(f"{base} option that executes a program")
        return _result(LIGHT, f"{base} is a short read/inspect/format/lint command")
    if base == "uvx":
        return _uvx(args, trust_file, depth)
    if base in SHELLS and len(args) == 2 and args[0] == "-c":
        return _shell_chain(args[1], trust_file, depth)
    return _unknown(f"{base} is not recognised (scripts and pre-commit hide their work; `bash -c` is read only in the cd/export/command/log-redirect shape)")


SHELL_ENV_OK = {"PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "RUSTUP_TOOLCHAIN", "RUST_BACKTRACE", "CI", "CARGO_TARGET_DIR"}
SHELLS = {"bash", "sh", "zsh"}


def _redirect_ok(path):
    """A log-file redirect target: absolute, literal, inside the account's home (the caller's own files), no `..`."""
    return (os.path.isabs(path) and "$" not in path and ".." not in path.split("/")
            and os.path.realpath(path).startswith(os.path.expanduser("~") + os.sep))


def _shell_chain(script, trust_file, depth):
    """`bash -c SCRIPT` for the one shape agents write around a gate: `cd DIR && export NAME=literal; CMD ARGS > LOG 2>&1; echo "exit=$?"
    >> LOG`. Segments split on `&&` and `;`; each is a `cd`, an allow-listed `export`, the exit-code echo, or one command classified on
    its own. Anything else (pipes, substitutions, subshells, background `&`, here-docs, globs, a variable in any word) is unknown, and
    the result is the heaviest segment. Argv only: the script file is not read, and a hostile checkout stays out of scope as documented."""
    import shlex
    if depth or len(script) > 4096 or any(c in script for c in "`\n\r|(){}<*[~\\#"):
        return _unknown("bash -c script uses a construct this classifier does not model")
    lexer = shlex.shlex(script, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""                   # shlex would end the line at a mid-word `#`; bash does not
    try:
        words = list(lexer)
    except ValueError:
        return _unknown("bash -c script does not parse")
    segments, current = [], []
    for word in words:
        if word in ("&&", ";"):
            segments.append(current)
            current = []
        elif set(word) <= set("&;<>|") and word not in (">", ">>", ">&"):
            return _unknown(f"bash -c shell operator {word!r} is not modelled")
        else:
            current.append(word)
    segments.append(current)
    parts = []
    for seg in segments:
        i = 0
        while i < len(seg):                      # strip log redirects: `> F`, `>> F`, `2 >& 1`
            if seg[i] in (">", ">>") and i + 1 < len(seg) and _redirect_ok(seg[i + 1]):
                del seg[i:i + 2]
            elif seg[i:i + 3] == ["2", ">&", "1"]:
                del seg[i:i + 3]
            else:
                i += 1
        if any(w in (">", ">>", ">&") for w in seg):
            return _unknown("bash -c redirect to a path outside the account's home or in an unmodelled form")
        if not seg:
            return _unknown("empty bash -c segment")
        if seg[0] == "cd" and len(seg) == 2 and "$" not in seg[1] and os.path.isabs(seg[1]):
            continue
        if seg[0] == "export" and len(seg) == 2 and "=" in seg[1]:
            name, value = seg[1].split("=", 1)
            if name in SHELL_ENV_OK and "$" not in value:
                continue
            return _unknown(f"export {name} is not in the allowed list")
        if seg == ["echo", "exit=$?"]:
            continue
        if any("$" in w for w in seg):
            return _unknown("a shell variable in a bash -c word")
        parts.append(classify(seg, trust_file, depth + 1))
    if not parts:
        return _unknown("bash -c script runs nothing recognisable")
    bad = [p for p in parts if p["weight"] == "unknown"]
    if bad:
        return _unknown("bash -c segment: " + bad[0]["reason"])
    heavy = [p for p in parts if p["weight"] == "heavy"] or parts
    top = dict(max(heavy, key=lambda p: ORDER.get(p["class"], 0) if p["class"] else -1))
    if any(p["weight"] == "heavy" and p.get("cargo") is not False for p in parts):
        top.pop("cargo", None)       # one segment may use cargo: keep the exclusion
    return top


PINNED = re.compile(r"[A-Za-z0-9_.-]+==[0-9][A-Za-z0-9.+!-]*")
PURE_PYTHON_TOOLS = {"pytest", "py.test", "mypy", "pyright"}


def _uvx(args, trust_file, depth):
    """`uvx [--python V|ABSPATH] --from NAME==VER [--with NAME==VER]... NAME ARGS`: a pinned tool run. `--from` is required and must name the
    tool, so `uvx cat` never means /bin/cat and an unpinned package never runs. `--python` is a version or an absolute path in a system
    tool directory. A pinned pytest/mypy/pyright takes no Cargo-target exclusion (the pinned environment holds no Rust build); any other
    tool is classified as itself and keeps it."""
    i, source, extra = 0, None, False
    while i < len(args) and args[i].startswith("-"):
        flag = args[i]
        value = args[i + 1] if i + 1 < len(args) else ""
        if flag in ("--python", "-p") and (re.fullmatch(r"3(\.[0-9]+){0,2}", value) or (
                os.path.isabs(value) and os.path.dirname(value) in TRUSTED_BIN_DIRS | {"/opt/homebrew/opt/python@3.14/bin"})):
            i += 2
        elif flag == "--from" and PINNED.fullmatch(value):
            source, i = value.split("==")[0], i + 2
        elif flag == "--with" and PINNED.fullmatch(value):
            extra, i = True, i + 2
        else:
            return _unknown(f"uvx flag {flag} is not a pinned form")
    if i >= len(args) or source is None:
        return _unknown("uvx needs --from NAME==VERSION (an unpinned package would run unreviewed code)")
    if args[i] != source:
        return _unknown("uvx tool differs from its --from package")
    inner = classify(args[i:], trust_file, depth + 1)
    if extra and inner["class"] in (LIGHT, PYTHON_GATE):
        # An extra pinned package with no host wheel builds from source (possibly Rust) before the tool runs, which light would skip
        # admission for and python-gate would undercharge: stay on the conservative class.
        return _result(BUILD_CRATE, f"uvx with --with: the extra package may build from source; {inner['reason']}")
    if inner["weight"] == "heavy" and inner["class"] == BUILD_CRATE and args[i] in PURE_PYTHON_TOOLS:
        inner = dict(inner, cargo=False, reason=inner["reason"] + "; pinned uvx environment")
    return inner


def classify(argv, trust_file=DEFAULT_TRUST, depth=0):
    tokens, notes = peel(argv)
    if not tokens:
        return _unknown("empty command")
    if tokens == ["<?>"]:
        return _unknown("a wrapper form this classifier does not model (flag after a launcher, unknown uv flag, rtk/timeout form)")
    out = _classify_core(tokens, notes, trust_file, depth)
    gate_tool = any(os.path.basename(t) in ("pytest", "py.test", "mypy") for t in tokens)
    if gate_tool and out["class"] in (LIGHT, PYTHON_GATE) and notes & {"env", "uv"}:
        if "env" in notes or "uv-env" in notes or os.path.basename(tokens[0]) != "pytest":
            return _result(BUILD_CRATE, "an env assignment or `uv run` with an environment flag precedes pytest/mypy: it can name a plugin or sync/build the project first")
        ready, why = _project_ready(os.getcwd(), check_sync="uv-nosync" not in notes)
        if not ready:
            return _result(BUILD_CRATE, "`uv run pytest` is charged conservatively: " + why)
    if out["weight"] == "light" and "env" in notes:
        return _unknown("an environment assignment precedes the command: it can name a program to run")
    if out["weight"] == "light" and "uv" in notes and not gate_tool:   # a pytest gate already passed _project_ready above
        return _result(BUILD_CRATE, "uv run may sync or build the project environment first")
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(prog="classify-step", description=__doc__.split("\n")[0])
    parser.add_argument("--trust-file", default=DEFAULT_TRUST)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    out = classify(command, args.trust_file)
    out["argv0"] = os.path.basename(command[0]) if command else None
    print(json.dumps(out, sort_keys=True))
    return 3 if out["weight"] == "unknown" else 0


if __name__ == "__main__":
    sys.exit(main())
