"""scripts/after_push.sh: the tests the push gate leaves out, run after the push.

The script runs in a scratch repository with a stand-in for pytest, so what is under
test is what it does with the outcome: the verdict, and the list of failures that
holds up the next push (``CANARY_GATE_ALSO`` in ``tests/conftest.py``).
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from src.paths import REPO_ROOT
from tests.conftest import GATE_ALSO_ENV, _gate_also

SCRIPT = REPO_ROOT / "scripts" / "after_push.sh"
FAILURE = "FAILED tests/test_a.py::test_x[VIAS S/V-1] - assert 1 == 2"


class Rig:
    def __init__(self, root: Path) -> None:
        self.repo = root / "repo"
        self.repo.mkdir()
        self.stub = root / "pytest"
        self.calls = root / "calls"
        self.git("init", "-q")
        self.commit("a")
        self.state = self.repo / ".git" / "ci-gate" / "after-push"

    def git(self, *args: str) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        done = subprocess.run(
            ["git", *identity, *args], cwd=self.repo, capture_output=True, text=True, check=True
        )
        return done.stdout.strip()

    def commit(self, text: str) -> str:
        (self.repo / "f.txt").write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", text)
        return self.git("rev-parse", "HEAD")

    def pytest_does(self, parallel: str, serial: str = "exit 9") -> None:
        """``-n0`` is the serial re-run; each branch is a line of shell."""
        self.stub.write_text(
            f'#!/bin/bash\necho "$(cat f.txt) $*" >>{self.calls}\n'
            f'case " $* " in *" -n0 "*) {serial} ;; *) {parallel} ;; esac\n'
        )
        self.stub.chmod(0o755)

    def script(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(SCRIPT), *args],
            cwd=self.repo,
            env={**os.environ, "CANARY_AFTER_PUSH_PYTEST": str(self.stub)},
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )

    def push(self) -> subprocess.CompletedProcess[str]:
        assert self.script("start", "HEAD").returncode == 0
        return self.script("wait")

    @property
    def failing(self) -> list[str]:
        return (self.state / "failing").read_text().splitlines()


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


def test_a_green_run_says_so_and_blocks_nothing(rig: Rig) -> None:
    rig.pytest_does('echo "3 passed"; exit 0')
    done = rig.push()
    assert done.returncode == 0, done.stderr
    assert "green" in done.stdout and "3 passed" in done.stdout
    assert rig.failing == []
    assert "-m after_push" in rig.calls.read_text()


def test_a_test_that_fails_twice_is_red_and_kept_for_the_next_gate(rig: Rig) -> None:
    rig.pytest_does(f'echo "{FAILURE}"; exit 1', f'echo "{FAILURE}"; exit 1')
    done = rig.push()
    assert done.returncode == 1
    assert "red: 1 test(s) failed twice" in done.stdout
    assert rig.failing == ["tests/test_a.py::test_x[VIAS S/V-1]"]
    assert rig.script("status").returncode == 1

    rig.commit("fixed")
    rig.pytest_does("exit 0")
    assert rig.push().returncode == 0
    assert rig.failing == []


def test_a_test_that_passes_alone_is_flaky_not_red(rig: Rig) -> None:
    rig.pytest_does(f'echo "{FAILURE}"; exit 1', "exit 0")
    done = rig.push()
    assert done.returncode == 0
    assert "FLAKY UNDER LOAD" in done.stdout and "VIAS S/V-1" in done.stdout
    assert rig.failing == []


def test_a_run_that_breaks_is_red_and_leaves_the_known_failures_alone(rig: Rig) -> None:
    rig.pytest_does(f'echo "{FAILURE}"; exit 1', f'echo "{FAILURE}"; exit 1')
    rig.push()
    rig.pytest_does("exit 137")
    done = rig.push()
    assert done.returncode == 1 and "did not finish (exit 137)" in done.stdout
    assert rig.failing == ["tests/test_a.py::test_x[VIAS S/V-1]"]


def test_pushes_during_a_run_leave_only_the_newest_queued(rig: Rig, tmp_path: Path) -> None:
    release = tmp_path / "release"
    rig.pytest_does(f"while [[ ! -e {release} ]]; do sleep 0.02; done; exit 0")
    rig.script("start", "HEAD")
    while not rig.calls.exists():
        pass
    for text in ("b", "c"):
        rig.commit(text)
        rig.script("start", "HEAD")
    release.touch()
    assert rig.script("wait").returncode == 0
    assert [line.split()[0] for line in rig.calls.read_text().splitlines()] == ["a", "c"]


def test_a_run_that_was_killed_is_not_mistaken_for_a_verdict(rig: Rig) -> None:
    rig.pytest_does("exit 0")
    rig.push()
    (rig.state / "running").write_text(rig.git("rev-parse", "HEAD"))
    done = rig.script("status")
    assert done.returncode == 1 and "never finished" in done.stderr


def test_the_gate_reads_the_failures_and_survives_a_missing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failing = tmp_path / "failing"
    monkeypatch.setenv(GATE_ALSO_ENV, str(failing))
    assert _gate_also() == frozenset()
    failing.write_text("tests/test_a.py::test_x[VIAS S/V-1]\n")
    assert _gate_also() == {"tests/test_a.py::test_x[VIAS S/V-1]"}
    gate = (REPO_ROOT / "scripts" / "ci_gate.sh").read_text()
    assert f'export {GATE_ALSO_ENV}="$stamp_dir/after-push/failing"' in gate
