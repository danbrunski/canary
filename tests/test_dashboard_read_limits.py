"""R28.3: the dashboard's analysis-read timeout is the server's, plus a margin.

``usePolling`` gives every read a 30 s limit. A whole-session analysis runs in
the daemon's bounded single-flight child and may take minutes, so the routes
that do are declared in ``src/api/readLimit.ts`` (``ANALYSIS_ROUTES``) and carry
a limit past the server's own (``SERVER_ANALYSIS_TIMEOUT_S``): a client that
gave up first would show "the daemon did not answer" for a healthy analysis and
pile a retry onto the child. The TypeScript side tests that each api function
declares its class (``readLimit.test.ts``); this file ties the table to the
daemon, which only Python can see:

* the constant equals ``DIGEST_TIMEOUT_SECONDS``, the limit ``run_off_loop``
  passes the child;
* every declared route is a real route, so a rename cannot leave a dead entry;
* every GET in ``workbench.py`` and ``analysis_reads.py`` is either declared or
  listed below as a read that is not an analysis, with the reason, so a new
  analysis route fails here until someone classifies it.
"""

from __future__ import annotations

import re

from src.control.trip_end import DIGEST_TIMEOUT_SECONDS
from src.paths import REPO_ROOT

READ_LIMIT_TS = REPO_ROOT / "src/dashboard/static/src/api/readLimit.ts"
ROUTES = REPO_ROOT / "src/dashboard/routes"

#: GETs in the two analysis route modules that do not run an analysis.
NOT_ANALYSIS = {
    "/control/logs": "a listing of captures and sessions, no child, no compute",
    "/analysis/llm-assist/cards": "stored cards resolved against the ledger",
}


def _normal(path: str) -> str:
    return re.sub(r"\{[^}]*\}", "{id}", path)


def _declared() -> list[str]:
    text = READ_LIMIT_TS.read_text()
    block = text.split("export const ANALYSIS_ROUTES = [", 1)[1].split("] as const", 1)[0]
    return re.findall(r'"([^"]+)"', block)


def _gets(*files: str) -> set[str]:
    found: set[str] = set()
    for name in files:
        text = (ROUTES / name).read_text()
        found |= {_normal(p) for p in re.findall(r'@(?:router|app)\.get\(\s*"([^"]+)"', text)}
    return found


def _all_gets() -> set[str]:
    return _gets(*(str(p.relative_to(ROUTES)) for p in ROUTES.rglob("*.py")))


def test_the_analysis_limit_is_the_servers_plus_a_margin() -> None:
    text = READ_LIMIT_TS.read_text()
    server = re.search(r"SERVER_ANALYSIS_TIMEOUT_S = (\d+);", text)
    margin = re.search(r"ANALYSIS_MARGIN_MS = ([\d_]+);", text)
    assert server and margin
    assert float(server.group(1)) == DIGEST_TIMEOUT_SECONDS
    assert int(margin.group(1).replace("_", "")) > 0


def test_every_declared_analysis_route_is_a_real_route() -> None:
    real = _all_gets()
    declared = _declared()
    assert declared, "ANALYSIS_ROUTES was not found in readLimit.ts"
    assert [route for route in declared if _normal(route) not in real] == []


def test_every_get_in_the_analysis_modules_is_declared_or_listed_as_not_one() -> None:
    declared = {_normal(route) for route in _declared()}
    gets = _gets("workbench.py", "analysis_reads.py")
    unclassified = sorted(gets - declared - set(NOT_ANALYSIS))
    assert unclassified == [], (
        "a GET route in workbench.py/analysis_reads.py is neither in ANALYSIS_ROUTES "
        "(src/dashboard/static/src/api/readLimit.ts) nor in NOT_ANALYSIS: the dashboard "
        "would give it the 30 s default and abandon a slow, healthy analysis"
    )
    assert [r for r in NOT_ANALYSIS if r not in gets] == [], "stale NOT_ANALYSIS entry"
