"""The shell gates share one rule for "documentation only" and one pytest tier (R30.10).

``scripts/lib/doc_only.sh`` is sourced by ``git-hooks/pre-commit``,
``git-hooks/pre-push`` and ``push.sh``: before R30.10 it was a case-glob in the
first and a looser regex in the other two. ``scripts/lib/gate_tier.sh`` holds
the pytest ``-m`` selection ``ci_gate.sh`` and ``check.sh`` use, and it must
equal the one ``.github/workflows/ci.yml`` spells (the file stays while GitHub
CI is off) and extend ``pyproject``'s default ``addopts`` by exactly ``slow``.
"""

from __future__ import annotations

import re
import shlex
import subprocess
import tomllib
from pathlib import Path

import pytest

from src.paths import REPO_ROOT

DOC_ONLY = REPO_ROOT / "scripts" / "lib" / "doc_only.sh"
GATE_TIER = REPO_ROOT / "scripts" / "lib" / "gate_tier.sh"

# The record of the rule. (path, is documentation). The "was" column in the
# comments is the old behaviour where it differed: G = pre-commit case-glob,
# R = the regex in pre-push / push.sh.
DOC_TABLE: list[tuple[str, bool]] = [
    ("README.md", True),
    ("README", True),
    ("README.rst", True),
    ("CHANGELOG", True),
    ("CHANGELOG.txt", True),
    ("LICENSE", True),
    ("LICENSE.txt", True),
    ("docs/architecture.md", True),
    ("docs/roadmap/tasks/archive/R30-scripts-tools-tests-gates.md", True),
    ("docs/diagram.png", True),
    ("docs/tool.py", True),  # anything under docs/ is documentation (G and R agree)
    ("src/notes.md", True),  # *.md at any depth (G and R agree)
    (".claude/commands/overnight.md", True),
    ("src/dashboard/static/README.md", True),
    ("src/dashboard/static/docs.mdx", True),
    ("src/main.py", False),
    ("scripts/ci_gate.sh", False),
    ("scripts/lib/doc_only.sh", False),
    ("src/dashboard/static/src/App.ts", False),
    ("src/dashboard/static/src/App.test.tsx", False),
    ("data/dids.yaml", False),
    ("data/platforms/nissan-xterra/platform.yaml", False),
    (".claude/settings.json", False),
    (".claude/hooks/guard.sh", False),
    ("pyproject.toml", False),
    ("tests/test_shell_gates.py", False),
    (".github/workflows/ci.yml", False),
    ("mdx", False),
    ("foo.markdown", False),
    ("Makefile", False),
    # Differences from before: the strictest rule wins, so no code change is
    # newly treated as documentation. R counted these as documentation:
    ("README-notes.py", False),  # R: ^README prefix
    ("READMEfoo", False),  # R: ^README prefix
    ("LICENSE-MIT", False),  # R: ^LICENSE prefix
    ("CHANGELOGS/x.py", False),  # R: ^CHANGELOG prefix
    ("README/tool.py", False),  # R: ^README prefix
    # ... and G counted this one (`README.*`, with `*` matching `/`):
    ("README.d/tool.py", False),
    # A top-level name only: the same name in a subdirectory is code, unless .md.
    ("src/LICENSE", False),
    ("scripts/README", False),
]


def _bash(script: str, cwd: Path = REPO_ROOT) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", script], cwd=cwd, capture_output=True, text=True, check=False
    )


@pytest.mark.parametrize(("path", "is_doc"), DOC_TABLE, ids=[p for p, _ in DOC_TABLE])
def test_is_documentation_path(path: str, is_doc: bool) -> None:
    proc = _bash(f"source {shlex.quote(str(DOC_ONLY))}; is_documentation_path {shlex.quote(path)}")
    assert proc.returncode == (0 if is_doc else 1), proc.stderr


def test_documentation_only_paths_needs_every_path_to_be_documentation() -> None:
    src = f"source {shlex.quote(str(DOC_ONLY))}; documentation_only_paths"
    assert _bash(f"{src} README.md docs/a.md").returncode == 0
    assert _bash(f"{src} README.md src/main.py docs/a.md").returncode == 1
    assert _bash(f"{src} 'docs/a b.md' 'weird\nname.md'").returncode == 0
    assert _bash(src).returncode == 0  # nothing to gate


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def _commit(repo: Path, files: dict[str, str]) -> str:
    for rel, text in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "x")
    return _git(repo, "rev-parse", "HEAD")


def test_range_is_documentation_only(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    base = _commit(repo, {"a.py": "x = 1\n", "docs/a.md": "a\n"})
    docs = _commit(repo, {"docs/a.md": "b\n", "README.md": "r\n", "src/n.md": "n\n"})
    code = _commit(repo, {"docs/a.md": "c\n", "src/m.py": "y = 2\n"})
    nested = _commit(repo, {"README-notes.py": "z = 3\n"})

    def check(a: str, b: str) -> int:
        return _bash(
            f"source {shlex.quote(str(DOC_ONLY))}; range_is_documentation_only {a} {b}", cwd=repo
        ).returncode

    assert check(base, docs) == 0
    assert check(docs, code) == 1
    assert check(base, code) == 1
    assert check(code, nested) == 1  # the regex took README-* for documentation
    assert check(base, base) == 0  # an empty diff is nothing to gate
    # A sha this clone does not have is not documentation-only: the regex form
    # read git's failure as an empty diff and let the push through.
    assert check("0123456789012345678901234567890123456789", docs) == 1


def test_pre_commit_hook_skips_only_documentation_commits(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "scripts" / "lib").mkdir(parents=True)
    (repo / "scripts" / "lib" / "doc_only.sh").write_text(DOC_ONLY.read_text())
    # A stand-in gate that fails, so "the gate ran" is visible as a non-zero exit.
    (repo / "scripts" / "check.sh").write_text("#!/usr/bin/env bash\necho GATE-RAN\nexit 3\n")
    (repo / "scripts" / "check.sh").chmod(0o755)
    _git(repo, "init", "-q")
    hook = REPO_ROOT / "scripts" / "git-hooks" / "pre-commit"

    def run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(hook)], cwd=repo, capture_output=True, text=True, check=False
        )

    assert run().returncode == 0  # nothing staged
    (repo / "README.md").write_text("r\n")
    _git(repo, "add", "README.md")
    docs = run()
    assert docs.returncode == 0 and "documentation-only" in docs.stdout
    (repo / "README-notes.py").write_text("x = 1\n")
    _git(repo, "add", "README-notes.py")
    code = run()
    assert code.returncode == 3 and "GATE-RAN" in code.stdout


@pytest.mark.parametrize(
    "script",
    ["scripts/git-hooks/pre-commit", "scripts/git-hooks/pre-push", "scripts/push.sh"],
)
def test_the_three_callers_source_the_one_definition(script: str) -> None:
    text = (REPO_ROOT / script).read_text()
    assert "scripts/lib/doc_only.sh" in text
    # No second spelling of the rule left behind.
    assert "grep -qvE" not in text
    assert "is_documentation_path()" not in text


# --- the pytest tier --------------------------------------------------------


def _push_gate_tier() -> str:
    proc = _bash(f'source {shlex.quote(str(GATE_TIER))}; printf %s "$PUSH_GATE_TIER"')
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def _ci_yml_pytest_selections() -> list[str]:
    text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text()
    runs = re.findall(r"^\s*run:\s*pytest\b(.*)$", text, flags=re.MULTILINE)
    return [m.group(1) for r in runs if (m := re.search(r'-m\s+"([^"]*)"', r))]


#: What the push gate leaves for scripts/after_push.sh; CI, when on, runs it itself.
AFTER_PUSH = " and not after_push"


def test_ci_yml_runs_the_push_gate_tier_and_the_after_push_tests() -> None:
    tier = _push_gate_tier()
    assert tier.endswith(AFTER_PUSH)
    assert tier.removesuffix(AFTER_PUSH) in _ci_yml_pytest_selections()


def test_pyproject_addopts_is_the_tier_without_slow_or_after_push() -> None:
    addopts = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())["tool"]["pytest"][
        "ini_options"
    ]["addopts"]
    parts = shlex.split(addopts)
    default_selection = parts[parts.index("-m") + 1]
    assert _push_gate_tier() == f"{default_selection} and not slow{AFTER_PUSH}"


@pytest.mark.parametrize("script", ["scripts/ci_gate.sh", "scripts/check.sh"])
def test_gate_scripts_take_the_tier_from_the_one_definition(script: str) -> None:
    text = (REPO_ROOT / script).read_text()
    assert "lib/gate_tier.sh" in text
    assert "$PUSH_GATE_TIER" in text
    # No literal copy of the selection in any non-comment line.
    code_lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    assert not any("not integration" in ln for ln in code_lines)


def test_check_sh_header_names_what_it_runs() -> None:
    header = "\n".join((REPO_ROOT / "scripts" / "check.sh").read_text().splitlines()[:16])
    assert "--full" in header
    assert "exactly what" not in header


def test_stale_gate_text_is_gone() -> None:
    pre_push = (REPO_ROOT / "scripts" / "git-hooks" / "pre-push").read_text()
    assert "~7 min, then pushes" not in pre_push
    ci_gate = (REPO_ROOT / "scripts" / "ci_gate.sh").read_text()
    assert "e2e run in CI" not in ci_gate
