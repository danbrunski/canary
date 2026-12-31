"""``src.git_output``: the one way CANary runs git (R25.11).

Five modules each wrote their own subprocess wrapper; this file pins the contract
they now share. A real repository in ``tmp_path`` stands in for a checkout, so the
exit codes and the bytes are git's own.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from src.git_output import (
    NOT_RUNNABLE,
    TIMED_OUT,
    GitError,
    git_output,
    run_git,
)

ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    (root / "crlf.txt").write_bytes(b"a\r\nb\r\n")
    (root / "text.txt").write_text("hello\n")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "first"], check=True)
    return root


def test_a_successful_read_is_the_unstripped_stdout(repo: Path) -> None:
    assert git_output("show", "HEAD:text.txt", repo=repo) == "hello\n"
    assert git_output("log", "-1", "--format=%s", repo=repo) == "first\n"


def test_a_failing_command_is_none_unless_the_caller_requires_it(repo: Path) -> None:
    assert git_output("show", "HEAD:no-such-file", repo=repo) is None
    with pytest.raises(GitError) as raised:
        git_output("show", "HEAD:no-such-file", repo=repo, check=True)
    assert raised.value.returncode == 128
    assert "no-such-file" in str(raised.value)


def test_bytes_are_returned_as_stored_so_a_caller_can_hash_them(repo: Path) -> None:
    """Text mode translates ``\\r\\n``; a caller verifying a sha256 of a committed file must
    not get that (``plant_validation_schema.verify_prediction_of_record`` is one)."""
    assert git_output("show", "HEAD:crlf.txt", repo=repo, text=False) == b"a\r\nb\r\n"
    assert git_output("show", "HEAD:no-such-file", repo=repo, text=False) is None
    with pytest.raises(GitError):
        git_output("show", "HEAD:no-such-file", repo=repo, check=True, text=False)


def test_a_missing_repository_is_a_failure_not_a_traceback(tmp_path: Path) -> None:
    assert git_output("rev-parse", "HEAD", repo=tmp_path / "absent") is None
    with pytest.raises(GitError):
        git_output("rev-parse", "HEAD", repo=tmp_path / "absent", check=True)


def test_a_command_that_cannot_start_or_never_ends_is_reported_by_code() -> None:
    assert run_git(["definitely-not-a-command-here"]).returncode == NOT_RUNNABLE
    slow = run_git(["sleep", "5"], timeout=0.2)
    assert slow.returncode == TIMED_OUT and "timed out" in slow.stderr


def test_run_git_returns_both_streams_and_the_exit_code(repo: Path) -> None:
    ok = run_git(["git", "-C", str(repo), "log", "-1", "--format=%s"])
    assert (ok.returncode, ok.stdout, ok.stderr) == (0, "first\n", "")
    bad = run_git(["git", "-C", str(repo), "show", "HEAD:no-such-file"])
    assert bad.returncode == 128 and "no-such-file" in bad.stderr


def test_a_non_utf8_log_does_not_raise(repo: Path) -> None:
    (repo / "latin1.txt").write_bytes("caf\xe9\n".encode("latin-1"))
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "latin1"], check=True)
    shown = git_output("show", "HEAD:latin1.txt", repo=repo)
    assert shown is not None and shown.startswith("caf")


def test_the_caller_that_needs_the_exit_code_gets_the_same_values_through_run_git() -> None:
    """``SystemCommands.git`` (the updater) reports a timeout as 124 and an OSError as 127,
    with the reason in stderr: the values that moved here unchanged."""
    assert (TIMED_OUT, NOT_RUNNABLE) == (124, 127)
    assert run_git(["git", "--no-such-flag-xyz"]).returncode != 0


def test_an_error_crosses_a_process_boundary_with_its_fields() -> None:
    """A refusal raised in a spawn child must unpickle in the parent (the repo's
    ``test_exceptions_pickle`` holds every ``src`` exception to it)."""
    import pickle

    error = GitError(["show", "HEAD:x"], 128, "fatal: bad object\n")
    back = pickle.loads(pickle.dumps(error))
    assert (back.argv, back.returncode, back.stderr) == (
        ["show", "HEAD:x"],
        128,
        "fatal: bad object\n",
    )
    assert str(back) == str(error)
