"""Run git and read what it prints: the one place that does (R25.11).

Five modules each carried a private subprocess wrapper (``artifact_lineage``,
``plant_validation_schema``, ``validation.report``, ``control.update_runner``,
``dashboard.version``), with five timeouts and four ways of saying "git said no".
Two things a caller must always decide are made here, once:

* **A failure is a value or an exception, chosen by the caller, never both.**
  :func:`git_output` returns ``None`` for a git that is missing, times out or
  exits non-zero, and raises :class:`GitError` for the same failures when the
  caller passed ``check=True``. :func:`run_git` is the lower step for a caller
  that needs the exit code and stderr (the updater reports them): it never
  raises, and says "did not run" with :data:`TIMED_OUT` and :data:`NOT_RUNNABLE`.
* **Text is decoded with ``errors="replace"``,** so a commit message or file at
  an old revision that is not valid UTF-8 cannot raise from a log read. A caller
  that hashes what git printed asks for bytes (``text=False``): universal
  newline translation would change the hash.
"""

from __future__ import annotations

import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, NamedTuple, overload

#: Exit codes :func:`run_git` reports for a git that did not finish, after the
#: shell's: 124 is ``timeout(1)``'s, 127 is "command not found".
TIMED_OUT = 124
NOT_RUNNABLE = 127

DEFAULT_TIMEOUT_S = 30.0


class GitResult(NamedTuple):
    returncode: int
    stdout: str
    stderr: str


class GitError(RuntimeError):
    """A git command a caller required to succeed did not.

    ``returncode`` is git's exit code, or :data:`TIMED_OUT` / :data:`NOT_RUNNABLE`."""

    def __init__(self, args_: Sequence[str], returncode: int, stderr: str) -> None:
        self.argv = list(args_)
        self.returncode = returncode
        self.stderr = stderr
        super().__init__(f"git {' '.join(self.argv)} exited {returncode}: {stderr.strip()[:300]}")

    def __reduce__(self) -> tuple[Any, ...]:
        # The constructor takes three arguments and the message is one string, so the default
        # pickle (``cls(*self.args)``) could not rebuild it across a process boundary.
        return (type(self), (self.argv, self.returncode, self.stderr))


def _run(
    argv: Sequence[str], *, timeout: float, env: Mapping[str, str] | None, text: bool
) -> tuple[int, str | bytes, str]:
    """``(exit code, stdout, stderr as text)``; the one ``subprocess.run`` in this module."""
    try:
        done = subprocess.run(
            list(argv),
            capture_output=True,
            text=text,
            errors="replace" if text else None,
            timeout=timeout,
            env=None if env is None else dict(env),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return TIMED_OUT, "" if text else b"", f"timed out after {timeout:.0f} s"
    except OSError as exc:
        return NOT_RUNNABLE, "" if text else b"", str(exc)
    err = done.stderr if isinstance(done.stderr, str) else done.stderr.decode(errors="replace")
    return done.returncode, done.stdout, err


def run_git(
    argv: Sequence[str],
    *,
    timeout: float = DEFAULT_TIMEOUT_S,
    env: Mapping[str, str] | None = None,
) -> GitResult:
    """Run ``argv`` (a whole command line, ``git`` included) and return its exit code and
    both streams as text. Never raises: a timeout is :data:`TIMED_OUT` and a command that
    cannot be started is :data:`NOT_RUNNABLE`, each with the reason in ``stderr``."""
    code, out, err = _run(argv, timeout=timeout, env=env, text=True)
    assert isinstance(out, str)
    return GitResult(code, out, err)


def _argv(args: Sequence[str], repo: Path | None) -> list[str]:
    return ["git", *(() if repo is None else ("-C", str(repo))), *args]


@overload
def git_output(
    *args: str,
    repo: Path | None = ...,
    timeout: float = ...,
    check: Literal[False] = ...,
    text: Literal[True] = ...,
) -> str | None: ...


@overload
def git_output(
    *args: str,
    repo: Path | None = ...,
    timeout: float = ...,
    check: Literal[True],
    text: Literal[True] = ...,
) -> str: ...


@overload
def git_output(
    *args: str,
    repo: Path | None = ...,
    timeout: float = ...,
    check: Literal[False] = ...,
    text: Literal[False],
) -> bytes | None: ...


@overload
def git_output(
    *args: str,
    repo: Path | None = ...,
    timeout: float = ...,
    check: Literal[True],
    text: Literal[False],
) -> bytes: ...


def git_output(
    *args: str,
    repo: Path | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    check: bool = False,
    text: bool = True,
) -> str | bytes | None:
    """What ``git [-C repo] <args>`` printed on stdout, unstripped.

    ``None`` when git is missing, times out or exits non-zero; with ``check=True``
    those raise :class:`GitError` instead. ``text=False`` returns the bytes."""
    code, out, err = _run(_argv(args, repo), timeout=timeout, env=None, text=text)
    if code == 0:
        return out
    if check:
        raise GitError(args, code, err)
    return None
