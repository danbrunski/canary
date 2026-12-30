"""scripts/queue_pi_update.sh: ask the Pi to update when parked; remind after a push.

A push may only remind: it never updates a vehicle by itself. Whatever the Pi does
the script exits 0, and it says in words when nothing was queued.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from src.paths import REPO_ROOT

SCRIPT = REPO_ROOT / "scripts" / "queue_pi_update.sh"
HISTORY = "data/a-truck/tune_revisions.yaml"


class Pi:
    def __init__(self) -> None:
        self.answer = 202
        self.requests: list[tuple[str, str | None, dict[str, object]]] = []
        pi = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                pi.requests.append((self.path, self.headers["Authorization"], body))
                self.send_response(pi.answer)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None: ...

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.host = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def pi() -> Iterator[Pi]:
    server = Pi()
    yield server
    server.server.shutdown()
    server.server.server_close()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q")
    _commit(path, "README.md", "one")
    return path


def _git(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    done = subprocess.run(
        ["git", *identity, *args], cwd=repo, capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


def _commit(repo: Path, name: str, text: str) -> None:
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", text)


def _run(repo: Path, tmp_path: Path, env_file: str, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CANARY_")}
    (tmp_path / "env").write_text(env_file)
    done = subprocess.run(
        ["bash", str(SCRIPT), *args],
        cwd=repo,
        env={**env, "CANARY_ENV_FILE": str(tmp_path / "env")},
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, "it never fails the push"
    return done.stdout + done.stderr


def test_it_queues_the_update(pi: Pi, repo: Path, tmp_path: Path) -> None:
    env = f"export CANARY_HOST={pi.host}\nexport CANARY_CONTROL_TOKEN=s3cret\n"
    said = _run(repo, tmp_path, env)
    assert pi.requests == [
        ("/control/update", "Bearer s3cret", {"action": "update", "when": "parked"})
    ]
    assert "queue_pi_update: queued" in said and "s3cret" not in said


def test_a_push_reminds_about_a_flash_record_and_asks_the_pi_nothing(
    pi: Pi, repo: Path, tmp_path: Path
) -> None:
    env = f"CANARY_HOST={pi.host}\nCANARY_CONTROL_TOKEN=s3cret\n"
    _commit(repo, "src/a.py", "x = 1")
    assert _run(repo, tmp_path, env, "--remind-if-flash", "HEAD~1", "HEAD") == ""
    _commit(repo, HISTORY, "revisions: [new]")
    said = _run(repo, tmp_path, env, "--remind-if-flash", "HEAD~1", "HEAD")
    assert "scripts/queue_pi_update.sh" in said
    assert pi.requests == []


def test_a_refusal_an_unreachable_pi_and_no_settings_are_said(
    pi: Pi, repo: Path, tmp_path: Path
) -> None:
    pi.answer = 401
    env = f"CANARY_HOST={pi.host}\nCANARY_CONTROL_TOKEN=s3cret\n"
    assert "NOT QUEUED" in (said := _run(repo, tmp_path, env)) and "401" in said
    nobody = "CANARY_HOST=http://127.0.0.1:9\nCANARY_CONTROL_TOKEN=s3cret\n"
    assert "NOT QUEUED" in _run(repo, tmp_path, nobody)
    assert "NOT QUEUED" in _run(repo, tmp_path, "")


def test_push_sh_runs_it_on_the_range_it_pushed() -> None:
    text = (REPO_ROOT / "scripts" / "push.sh").read_text()
    before, pushed, after = (
        text.index('before="$(git rev-parse origin/main)"'),
        text.index('git push origin "$head:refs/heads/main"'),
        text.index('scripts/queue_pi_update.sh --remind-if-flash "$before" "$head"'),
    )
    assert before < pushed < after
