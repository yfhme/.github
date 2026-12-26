#!/usr/bin/env python3
"""Report where a repo has drifted from the estate's shared standards.

Usage: check-standards.py ESTATE_DIR REPO [REPO ...]

ESTATE_DIR holds the repos checked out side by side, as for check-references.py, and must
include `github` (yfhme/.github), which every other repo is compared with. Findings:

  files     A file of the standard set is missing, or one that must be the same everywhere
            (.editorconfig, commitlint.config.js, the .yamllint rules, ruff's line length and
            rule selection, pyright's mode) is not.
  hooks     A standard pre-commit hook is missing, or a linter CI runs has no local hook.
  versions  A hook's version differs from the one lint.yml installs, or, for commitlint,
            which CI does not run, from the one .github pins.
  coverage  A repo tracks a kind of file whose linter its lint workflow leaves off.
  pins      An action is not pinned to a commit SHA. Our own workflows stay on @main.
  junk      Compiled Python is tracked.

Deliberate differences are the constants below; the reasons are in homelab's
docs/decisions.md, Linting. Exits 1 when anything is found. It reports weekly and is not a
commit gate: hook and CI versions differ for a while each month as Renovate's PRs merge.
"""

import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

SHARED = "github"
SAME_EVERYWHERE = (".editorconfig", "commitlint.config.js")
STANDARD_FILES = (*SAME_EVERYWHERE, "renovate.json", ".pre-commit-config.yaml", ".yamllint")
STANDARD_HOOKS = ("yamllint", "shellcheck", "actionlint", "commitlint", "gitleaks")

OWN_YAMLLINT = {"homeassistant-config"}  # a stricter ruleset of its own
PYRIGHT_IN_TESTS = {"home-server"}  # needs the venv, so it runs in the test job
CALLER_WORKFLOW = {SHARED: "lint-self.yml"}  # lint.yml there is the reusable workflow

# lint.yml input -> hook id, for the linters a repo opts in to.
OPT_IN_HOOKS = {
    "ansible-lint": "ansible-lint",
    "hadolint": "hadolint",
    "j2lint": "j2lint",
    "pyright": "pyright",
    "ruff": "ruff-check",
}
# Hook repo -> the variable in lint.yml that holds the same tool's version.
VERSION_VARS = {
    "adrienverge/yamllint": "YAMLLINT_VERSION",
    "aristanetworks/j2lint": "J2LINT_VERSION",
    "astral-sh/ruff-pre-commit": "RUFF_VERSION",
    "gitleaks/gitleaks": "GITLEAKS_VERSION",
    "RobertCraigie/pyright-python": "PYRIGHT_VERSION",
    "rhysd/actionlint": "ACTIONLINT_VERSION",
}
COMMITLINT_REPO = "alessandrojcm/commitlint-pre-commit-hook"

# Read by pattern, not with a YAML parser, so the check needs only the standard library.
HOOK_REPO_RE = re.compile(r"repo: https://github\.com/(\S+)\s+rev: (\S+)")
HOOK_ID_RE = re.compile(r"^\s*- id: (\S+)", re.M)
CONVENTIONAL_RE = re.compile(r"@commitlint/config-conventional(?:@([\d.]+))?")
INPUT_RE = re.compile(r"^\s+([\w-]+): true\s*$", re.M)
VERSION_RE = re.compile(r"^\s+(\w+_VERSION): v?(\S+)", re.M)
USES_RE = re.compile(r"^\s*(?:- )?uses: ([^\s@]+)@(\S+)")
SHA_RE = re.compile(r"[0-9a-f]{40}")
# The same test lint.yml uses to find extensionless shell scripts.
SHELL_SHEBANG_RE = re.compile(rb"#! */[^ ]*/(env +)?(ba|da|k)?sh(\s|$)")


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def tracked_files(repo: Path) -> list[str]:
    out = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "-z"], capture_output=True, text=True, check=True
    ).stdout
    return [p for p in out.split("\0") if p]


def is_shell(path: Path) -> bool:
    if path.suffix or not path.is_file():
        return path.suffix in {".sh", ".bash"}
    with path.open("rb") as fh:
        return bool(SHELL_SHEBANG_RE.match(fh.readline(200)))


def yamllint_rules(text: str) -> list[str]:
    """The config without comments, blank lines and the per-repo `ignore:` block."""
    rules = []
    ignoring = False
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith(" "):
            ignoring = line.startswith("ignore:")
        if not ignoring:
            rules.append(line.rstrip())
    return rules


def ruff_rules(repo: Path) -> tuple[object, object] | None:
    config = tomllib.loads(read(repo / "ruff.toml"))
    if not config:
        config = tomllib.loads(read(repo / "pyproject.toml")).get("tool", {}).get("ruff", {})
    if not config:
        return None
    return config.get("line-length"), config.get("lint", {}).get("select")


def pyright_mode(repo: Path) -> object:
    text = read(repo / "pyrightconfig.json")
    if text:
        return json.loads(text).get("typeCheckingMode")
    tools = tomllib.loads(read(repo / "pyproject.toml")).get("tool", {})
    return tools.get("pyright", {}).get("typeCheckingMode")


def check(root: Path, name: str) -> list[str]:
    repo, shared = root / name, root / SHARED
    files = tracked_files(repo)
    found: list[str] = []

    def report(kind: str, where: str, what: str) -> None:
        found.append(f"{name}/{where}: {kind}: {what}")

    # files
    caller = f".github/workflows/{CALLER_WORKFLOW.get(name, 'lint.yml')}"
    for rel in (*STANDARD_FILES, caller):
        if rel not in files:
            report("files", rel, "missing from the standard set")
    for rel in SAME_EVERYWHERE:
        if rel in files and read(repo / rel) != read(shared / rel):
            report("files", rel, "differs from .github's copy")
    if ".yamllint" in files and name not in OWN_YAMLLINT:
        central = read(shared / "linters/.yamllint")
        if yamllint_rules(read(repo / ".yamllint")) != yamllint_rules(central):
            report("files", ".yamllint", "rules differ from .github's linters/.yamllint")

    # hooks
    config = read(repo / ".pre-commit-config.yaml")
    inputs = set(INPUT_RE.findall(read(repo / caller)))
    hooks = set(HOOK_ID_RE.findall(config))
    wanted = {*STANDARD_HOOKS, *(OPT_IN_HOOKS[i] for i in inputs if i in OPT_IN_HOOKS)}
    for hook in sorted(wanted - hooks):
        report("hooks", ".pre-commit-config.yaml", f"no {hook} hook")

    # versions
    ci = dict(VERSION_RE.findall(read(shared / ".github/workflows/lint.yml")))
    shared_config = read(shared / ".pre-commit-config.yaml")
    shared_revs = dict(HOOK_REPO_RE.findall(shared_config))
    for hook_repo, rev in HOOK_REPO_RE.findall(config):
        if hook_repo in VERSION_VARS:
            want, source = ci.get(VERSION_VARS[hook_repo]), "lint.yml"
        elif hook_repo == COMMITLINT_REPO:
            want, source = shared_revs.get(hook_repo, "").removeprefix("v"), ".github"
        else:
            continue
        if rev.removeprefix("v") != want:
            what = f"{hook_repo} is {rev}, {source} has {want}"
            report("versions", ".pre-commit-config.yaml", what)
    preset, shared_preset = (CONVENTIONAL_RE.search(c) for c in (config, shared_config))
    if preset and shared_preset and preset[1] != shared_preset[1]:
        what = f"config-conventional is {preset[1] or 'unpinned'}, .github has {shared_preset[1]}"
        report("versions", ".pre-commit-config.yaml", what)

    # coverage
    needs = set()
    if any(is_shell(repo / f) for f in files):
        needs.add("shellcheck")
    if any(f.endswith((".j2", ".jinja", ".jinja2")) for f in files):
        needs.add("j2lint")
    if any(f.startswith("ansible/") and f.endswith((".yml", ".yaml")) for f in files):
        needs.add("ansible-lint")
    if any(f.endswith(".py") for f in files):
        needs |= {"ruff"} if name in PYRIGHT_IN_TESTS else {"ruff", "pyright"}
        if ruff_rules(repo) != ruff_rules(root / "homelab"):
            report("files", "ruff.toml", "missing, or line length or rules differ from homelab's")
        if pyright_mode(repo) != "standard":
            report("files", "pyrightconfig.json", 'typeCheckingMode is not "standard"')
    for linter in sorted(needs - inputs):
        report("coverage", caller, f"{linter} is off, but the repo has files for it")

    # pins
    for rel in files:
        if not re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", rel):
            continue
        for n, line in enumerate(read(repo / rel).splitlines(), 1):
            m = USES_RE.match(line)
            if m and not m[1].startswith("yfhme/") and not SHA_RE.fullmatch(m[2]):
                report("pins", f"{rel}:{n}", f"{m[1]}@{m[2]} is not pinned to a commit SHA")

    # junk
    for rel in files:
        if rel.endswith(".pyc"):
            report("junk", rel, "compiled Python is tracked")
    return found


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("usage: check-standards.py ESTATE_DIR REPO [REPO ...]", file=sys.stderr)
        return 2
    root = Path(argv[0])
    # homelab's ruff rules and .github's files are what the others are compared with.
    unknown = [r for r in (SHARED, "homelab", *argv[1:]) if not (root / r / ".git").exists()]
    if unknown:
        print(f"not a repo in {argv[0]}: {', '.join(unknown)}", file=sys.stderr)
        return 2
    findings = [f for repo in argv[1:] for f in check(root, repo)]
    if findings:
        print("\n".join(findings))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(f"### {len(findings)} standards finding(s)\n\n")
            fh.writelines(f"- {f}\n" for f in findings)
    print(f"{len(findings)} finding(s)", file=sys.stderr)
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
