"""Shared pytest fixtures.

Session-wide guards that keep tests independent of each other.
"""

from __future__ import annotations

import gc
import logging
import os
import sys
import zlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from _pytest.mark.expression import Expression

from src.config import CanaryConfig
from src.paths import REPO_ROOT
from tests import repo_guard
from tests.repo_guard import GUARD, RepoTreeGuard

# Nothing collected is garbage: pytest_collection_finish turns this back on.
gc.disable()

#: Tests measured slower than the push gate can afford (scripts/mark_slow_tests.py
#: writes both lists from a ``--durations`` run), by the marker they get here.
#: ``slow`` is run by hand (and by nightly-slow.yml when CI is on); ``after_push``
#: by scripts/after_push.sh after each push (operator, 2026-12-29).
_MEASURED_LISTS = {
    "slow": Path(__file__).with_name("slow_tests.txt"),
    "after_push": Path(__file__).with_name("after_push_tests.txt"),
}

#: A file of test ids that lose their ``after_push`` marker for this run, so the push
#: gate runs them. It is how the gate holds the next push until a test that failed
#: after the last one passes (scripts/ci_gate.sh sets it). An id that no longer
#: exists matches nothing, so deleting or renaming a test cannot wedge the gate.
GATE_ALSO_ENV = "CANARY_GATE_ALSO"


def _listed_tests(path: Path) -> frozenset[str]:
    """The entries of a generated list, ``<entry> <seconds>``: a test id, which may hold
    spaces, or a file's path for every test in it."""
    if not path.exists():
        return frozenset()
    return frozenset(
        line.rsplit(" ", 1)[0]
        for line in path.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    )


def _gate_also() -> frozenset[str]:
    path = os.environ.get(GATE_ALSO_ENV)
    if not path or not Path(path).exists():
        return frozenset()
    return frozenset(line for line in Path(path).read_text().splitlines() if line)


#: ``CANARY_TEST_SHARD=<index>/<count>`` keeps one share of the collected tests,
#: chosen by a stable hash of each test's node id, so CI can split the suite
#: across parallel jobs (operator, 2026-10-04). Unset, nothing is deselected.
SHARD_ENV = "CANARY_TEST_SHARD"


def parse_shard(value: str) -> tuple[int, int]:
    """``"i/n"`` -> ``(i, n)``; refuses anything but ``0 <= i < n``."""
    try:
        index_text, count_text = value.split("/")
        index, count = int(index_text), int(count_text)
    except ValueError as exc:
        raise pytest.UsageError(f"{SHARD_ENV}={value!r}: expected '<index>/<count>'") from exc
    if count < 1 or not 0 <= index < count:
        raise pytest.UsageError(f"{SHARD_ENV}={value!r}: need 0 <= index < count")
    return index, count


def in_shard(nodeid: str, index: int, count: int) -> bool:
    return zlib.crc32(nodeid.encode()) % count == index


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    listed = {marker: _listed_tests(path) for marker, path in _MEASURED_LISTS.items()}
    also = _gate_also()
    for item in items:
        names = {item.nodeid, item.nodeid.split("::")[0]}
        if names & listed["slow"]:
            item.add_marker("slow")
        elif names & listed["after_push"] and item.nodeid not in also:
            item.add_marker("after_push")
    shard = os.environ.get(SHARD_ENV)
    if shard:
        index, count = parse_shard(shard)
        keep = [item for item in items if in_shard(item.nodeid, index, count)]
        dropped = [item for item in items if not in_shard(item.nodeid, index, count)]
        if dropped:
            config.hook.pytest_deselected(items=dropped)
        items[:] = keep


def pytest_collection_finish(session: pytest.Session) -> None:
    """Turn the garbage collector on, for what the tests themselves make.

    The items and modules of ~15,000 tests live to the end of the run, so it is off
    while they load (see the imports) and never scans them after.
    """
    gc.collect()
    gc.freeze()
    gc.enable()


#: ``-n auto`` for a run that selects the ``ml_training`` tier spawns at most
#: this many workers (T01.18). One bake-off test alone peaks at 1.76 GB RSS
#: (``test_sequence_bakeoff.py::test_main_writes_json``, ``/usr/bin/time -v``,
#: 2026-10-05), so twelve torch workers on this 15 GB laptop exhausted RAM and
#: all 8 GB of swap beside another session's suite on 2026-10-04: the kernel's
#: OOM killer took two ~1 GB torch workers (journal, 15:25:33 and 15:26:14
#: MDT) and xdist reported "worker 'gw8' crashed". Four is what the tier has
#: been run at by hand (R07: 122 passed at ``-n 4``). An explicit ``-n N`` or
#: ``PYTEST_XDIST_AUTO_NUM_WORKERS`` still wins.
ML_TRAINING_MAX_WORKERS = 4


def _selects_only(markexpr: str, marker: str) -> bool:
    """True when ``-m`` keeps tests marked ``marker`` but drops unmarked ones."""
    if not markexpr.strip():
        return False

    def only_marker(name: str, /, **_: str | int | bool | None) -> bool:
        return name == marker

    def unmarked(name: str, /, **_: str | int | bool | None) -> bool:
        return False

    expression = Expression.compile(markexpr)
    return expression.evaluate(only_marker) and not expression.evaluate(unmarked)


def selects_ml_training_tier(markexpr: str) -> bool:
    """True when ``-m`` keeps ``ml_training`` tests but drops unmarked ones.

    That is the torch tier run on its own (``-m ml_training``, ``-m "ml_training
    or slow"``), where every worker trains. A run that keeps everything
    (``-m ""``) spreads the few torch tests among thousands of light ones.
    """
    return _selects_only(markexpr, "ml_training")


def selects_slow_tier(markexpr: str) -> bool:
    """True when ``-m`` keeps ``slow`` tests but drops unmarked ones (``-m slow``).

    Every worker then runs only the heavy tests. ``-m ""`` and the default
    selection spread the ~420 slow tests among ~13,000 light ones, so a worker
    rarely holds two of them at once; those runs keep every core.
    """
    return _selects_only(markexpr, "slow")


#: What one worker of the ``slow`` tier costs, for sizing ``-n auto`` (T01.36).
#: Measured 2026-12-10 on this 15 GB, 12-core laptop beside other sessions
#: (load 17 mean, 28 max), by a sampler summing each worker's process tree from
#: /proc every 2 s:
#:
#: * ``pytest -m slow -n 6``, first 18 minutes (stopped there when free memory
#:   fell to 0.6 GB): the six trees together peaked at 7.1 GB and averaged
#:   4.6 GB, 1.2 GB a worker at the worst moment. The largest xdist worker
#:   process was 1.16 GB, the largest tree 2.26 GB.
#: * ``pytest -m slow`` at the 2 workers this hook then resolved, to the end
#:   (569 tests, 57 min): each worker process reached 1.9 GB, a tree (the
#:   worker plus the scoring and harness subprocesses its test spawns) 2.4 GB,
#:   the two together 4.1 GB at most.
#:
#: A worker's footprint grows with the tests it has run, so fewer workers cost
#: more each (1.2 GB at six, 1.9 GB at two) and 2 GB is the one worst case
#: seen. Twelve workers at 1.2 GB are 14 GB, all of this machine's RAM: the
#: kernel's OOM killer took one worker in each of two by-hand ``pytest -m
#: slow`` runs (journal, 2026-11-12) while another session's gate ran beside
#: them. The budget is divided into ``MemAvailable`` at start, not total RAM,
#: so a second session's gate running beside this one shrinks the pool instead
#: of exhausting the box: 6 workers on a quiet laptop (13 GB free), 4 beside a
#: gate, 2 when the box is already full.
SLOW_TIER_WORKER_MB = 2000
#: Never fewer than this, however little memory is free: the tier is about 420
#: tests at a second or more each, and one worker would be a serial run of it
#: with xdist's overhead on top. Two still fit in the ~3 GB that is left when
#: another session's gate holds most of the box.
SLOW_TIER_MIN_WORKERS = 2


def available_memory_mb() -> int | None:
    """``MemAvailable`` in MB from ``/proc/meminfo``, or ``None`` where it is not
    readable (no cap is better than a wrong one)."""
    try:
        with open("/proc/meminfo", encoding="ascii") as meminfo:
            for line in meminfo:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def slow_tier_workers(available_mb: int | None, cores: int) -> int:
    """The ``-n auto`` size for the ``slow`` tier: every core the free memory can
    feed at :data:`SLOW_TIER_WORKER_MB` each, never below
    :data:`SLOW_TIER_MIN_WORKERS` (nor above ``cores``)."""
    if available_mb is None:
        return cores
    fits = max(SLOW_TIER_MIN_WORKERS, available_mb // SLOW_TIER_WORKER_MB)
    return max(1, min(cores, fits))


def pytest_xdist_auto_num_workers(config: pytest.Config) -> int | None:
    if os.environ.get("PYTEST_XDIST_AUTO_NUM_WORKERS"):
        return None
    markexpr = config.option.markexpr
    workers = len(os.sched_getaffinity(0))
    capped = False
    if selects_ml_training_tier(markexpr):
        workers = min(workers, ML_TRAINING_MAX_WORKERS)
        capped = True
    if selects_slow_tier(markexpr):
        workers = min(workers, slow_tier_workers(available_memory_mb(), workers))
        capped = True
    return workers if capped else None


#: The native thread pools an xdist worker sizes from these. torch's OpenMP
#: pool and OpenBLAS each default to every core, so eight workers on eight
#: cores ran up to 64 compute threads, and OpenMP's idle threads spin rather
#: than sleep. A torch test that takes 2.0 s alone took 34 s in the push gate,
#: a 0.17 s one took 24 s, and the spinning slowed every test sharing their
#: cores: the gate's pytest ran 108 s at the default pools and 81 s at one
#: thread per worker (2026-10-23, 8 cores, cold bytecode both times).
NATIVE_THREAD_VARIABLES = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS")


def worker_thread_budget(cores: int, workers: int) -> int:
    """Threads each of ``workers`` parallel processes may run on ``cores``."""
    return max(1, cores // max(1, workers))


def _limit_native_threads() -> None:
    """Give each xdist worker its share of the cores, before numpy or torch loads.

    Both read the variables once, when their library loads, and nothing this
    conftest imports loads either (``tests/test_worker_threads.py`` holds that).
    A serial run is one process and keeps every core; a variable already set
    wins.
    """
    workers = os.environ.get("PYTEST_XDIST_WORKER_COUNT")
    if workers is None:
        return
    budget = str(worker_thread_budget(len(os.sched_getaffinity(0)), int(workers)))
    for name in NATIVE_THREAD_VARIABLES:
        os.environ.setdefault(name, budget)


_REPO_BASELINE = pytest.StashKey[repo_guard.RunBaseline]()
#: Refusals the xdist workers reported that no test was charged with.
_WORKER_REFUSALS: list[str] = []


def _is_xdist_worker(config: pytest.Config) -> bool:
    return hasattr(config, "workerinput")


def pytest_configure(config: pytest.Config) -> None:
    _limit_native_threads()
    GUARD.install()


def pytest_sessionstart(session: pytest.Session) -> None:
    if not _is_xdist_worker(session.config):
        session.config.stash[_REPO_BASELINE] = repo_guard.baseline()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item: pytest.Item, nextitem: pytest.Item | None) -> Iterator[None]:
    GUARD.current_test = item.nodeid
    try:
        yield
    finally:
        GUARD.current_test = None


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: Any, error: Any) -> None:
    """xdist: collect a worker's uncharged refusals (see ``pytest_sessionfinish``)."""
    _WORKER_REFUSALS.extend(getattr(node, "workeroutput", {}).get("repo_guard_refusals", []))


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Fail the run on a repo-tree write no single test was charged with.

    - Refusals outside a test phase (collection, a module fixture's teardown
      after the last test's check). A worker cannot fail the run itself, so
      it hands them to the controller through ``workeroutput``.
    - On the controller, files under ``data/``/``models/`` that changed during
      the run and can only have been changed by it (a child process or a
      native writer the audit hook cannot see). Changes that may be another
      session's are listed as warnings; see ``repo_guard._attributable``.
    """
    refusals = [
        f"refused ({nodeid or 'outside any test'}): {what}"
        for nodeid, refused in GUARD.violations.items()
        for what in refused
    ]
    if _is_xdist_worker(session.config):
        session.config.workeroutput["repo_guard_refusals"] = refusals  # type: ignore[attr-defined]
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    problems = refusals + _WORKER_REFUSALS
    for nodeid, allowed in GUARD.allowed.items():
        if reporter is not None:
            reason = GUARD.allowance_for(nodeid)
            for what in allowed:
                reporter.write_line(f"R07.2 allowance [{reason}] {nodeid}: {what}")
    start = session.config.stash.get(_REPO_BASELINE, None)
    warnings: list[str] = []
    if start is not None:
        failures, warnings = repo_guard.classify_changes(start)
        problems += [f"changed during the run: {change}" for change in failures]
    if reporter is not None and warnings:
        reporter.write_sep("-", "R07.2: changed during the run, possibly by another session")
        for change in warnings:
            reporter.write_line(change)
    if not problems:
        return
    if reporter is not None:
        reporter.write_sep("=", "R07.2: the test run wrote into the repo tree", red=True)
        for problem in problems:
            reporter.write_line(problem)
    if session.exitstatus == pytest.ExitCode.OK:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


#: Top-level packages whose loggers belong to this repo (see the fixture below).
_REPO_LOGGER_ROOTS = frozenset({"src", "scripts", "tools", "tests", "__main__"})


@pytest.fixture(autouse=True)
def _restore_root_logger_state() -> Iterator[None]:
    """Snapshot and restore the root logger after every test.

    ``src.log.configure_logging`` mutates the root logger globally (level +
    handlers) with no teardown of its own — that is correct for real daemon /
    CLI startup, but several tests exercise script ``main()`` entry points
    in-process, so a permissive ``INFO`` root level would otherwise leak into
    whatever test runs next. Under ``pytest-xdist`` the victim varies by
    shard, which made it surface as a flaky CI-only failure in
    ``test_model_manager.py`` (a ``caplog.at_level`` block silently capturing a
    ``model swapped`` line emitted by setup *before* the block).

    Restoring here at the source keeps that class of pollution from ever
    crossing a test boundary, rather than papering over one victim.

    Named loggers too (T01): ``scripts/evaluate_plausibility.py`` and
    ``evaluate_committee_coverage.py`` set ``src.plausibility.evaluator`` to
    ERROR in ``main()``, so after ``tests/test_plausibility.py`` ran in a
    worker, the slow ``test_detector_evaluation_golden[full]`` saw 1 of its 74
    pinned log lines (2026-11-13). Every logger's level, ``propagate`` and
    ``disabled`` go back to what they were; one of this repo's loggers first
    created during the test goes back to the defaults. A third-party logger
    first created during the test is left as its library configured it on
    import.
    """
    root = logging.getLogger()
    level = root.level
    handlers = list(root.handlers)
    manager = logging.Logger.manager
    named = {
        name: (logger.level, logger.propagate, logger.disabled)
        for name, logger in manager.loggerDict.items()
        if isinstance(logger, logging.Logger)
    }
    try:
        yield
    finally:
        root.setLevel(level)
        root.handlers[:] = handlers
        for name, logger in list(manager.loggerDict.items()):
            if not isinstance(logger, logging.Logger):
                continue
            if name in named:
                was_level, was_propagate, was_disabled = named[name]
            elif name.split(".", 1)[0] in _REPO_LOGGER_ROOTS:
                was_level, was_propagate, was_disabled = logging.NOTSET, True, False
            else:
                continue
            if logger.level != was_level:
                logger.setLevel(was_level)
            logger.propagate = was_propagate
            logger.disabled = was_disabled


@pytest.fixture(autouse=True)
def _restore_thread_switch_interval() -> Iterator[None]:
    """``src.main.main`` shortens it for the process it owns (H10.5); a test that
    calls it must not leave the rest of its worker running that way."""
    before = sys.getswitchinterval()
    yield
    sys.setswitchinterval(before)


@pytest.fixture(autouse=True)
def _refuse_writes_into_the_repo_tree(request: pytest.FixtureRequest) -> Iterator[None]:
    """No test may write into ``<repo>/data`` or ``<repo>/models`` (R07.2).

    The audit hook installed in :func:`pytest_configure` refuses the write as
    it happens; this fails the test that attempted it, even when the code under
    test caught the ``PermissionError``. The real training ledger
    (``data/control/training_runs.jsonl``, 4,252 test-grown rows by 2026-09-20)
    is one case of it. Point the path at ``tmp_path``: ``tests/configs.py``
    ``isolated_config`` for daemon configs, ``retrain_argv`` for
    ``scripts/retrain.py``.
    """
    yield
    refused = GUARD.violations.pop(request.node.nodeid, None)
    if refused:
        pytest.fail(
            "test wrote into the repo tree (R07.2):\n  " + "\n  ".join(refused),
            pytrace=False,
        )


@pytest.fixture(autouse=True)
def _reset_collection_process_state() -> Iterator[None]:
    """Every test starts and ends with collection's process-globals at start-up (R07.4).

    The passive gate, the active capture profile, ECM session claims, the
    bus-budget override, the capture ledger and generation, remembered
    discovery results all live in module globals. Twelve
    files reset a different subset by hand, so what a test saw depended on
    which test its xdist worker ran before it.
    """
    from src.collection.process_state import reset_process_state_for_tests

    reset_process_state_for_tests()
    yield
    reset_process_state_for_tests()


@pytest.fixture
def daemon_config(tmp_path: Path) -> CanaryConfig:
    """A config ``run_daemon`` can start on: detectors off, in-process feature
    build, fast model polling, every writable path under ``tmp_path``.

    The shape of ``tests/test_daemon.py``'s ``config`` fixture, which two other
    files used to import (pulling in all 2,800 lines of it) -- but isolated:
    that fixture left ``trip_state`` pointing at ``data/control`` (R07.2).
    """
    from tests.configs import daemon_test_config

    return daemon_test_config(tmp_path)


@pytest.fixture
def example_config() -> CanaryConfig:
    """``canary.example.yaml`` as a single-vehicle config (profiles off): the one
    loader (``tests.configs.example_config``) behind the 20 per-file copies of a
    function that only loaded it (R30.8). Fresh per test, so a test may mutate it."""
    from tests.configs import example_config as load_example_config

    return load_example_config()


@pytest.fixture
def repo_root() -> Path:
    """The checkout root (``src.paths.REPO_ROOT``), for a test that reads a repo
    file and would otherwise recompute it from ``Path(__file__)`` (R30.8)."""
    return REPO_ROOT


@pytest.fixture
def repo_write_guard() -> RepoTreeGuard:
    """The repo-tree write guard, for tests that pin the guard itself."""
    return GUARD


@pytest.fixture
def no_trip_end_digest_child(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Stand in for the trip-end digest ``run_daemon`` computes at shutdown.

    ``run_daemon``'s shutdown fallback digests the active session in a fresh
    ``spawn`` child (a new interpreter importing pandas and the analysis
    stack). Under a parallel run beside other load that child alone outlived
    the 5 s these tests gave the whole shutdown: every ``tests/test_daemon.py``
    failure captured for T01 (2026-09-23, load average 12-20 on 12 cores) was
    ``wait_for(daemon_task)`` expiring inside ``compute_digest_off_loop``. The
    digest and its child are tested where they live
    (``tests/test_trip_end_digest.py``); a test of the daemon's wiring only
    needs to know the hook was called. Returns the sessions it was called with.

    Opt in per module with ``pytestmark = pytest.mark.usefixtures(...)`` —
    every module that starts ``run_daemon`` does.
    """
    from src.daemon import runtime

    calls: list[Path] = []

    async def _record(session_dir: Path, _config: Any, **_kwargs: Any) -> None:
        calls.append(session_dir)

    monkeypatch.setattr(runtime, "handle_trip_end_off_loop", _record)
    return calls


@pytest.fixture
def step_free_wall_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``time.time()`` a wall clock that cannot step, for this test only.

    This WSL2 host steps ``CLOCK_REALTIME``. On 2026-09-24, beside one busy
    loop per core, it stepped forward +2.93 s every 32.25 s, five times in
    150 s, and every process on the host saw each step at the same monotonic
    instant. The ``time.time()`` read sat between two ``time.monotonic()`` reads
    less than 0.3 ms apart, so a lost GIL or a descheduled thread does not
    explain the steps. ``src.validation.harness.run_scenario_clean`` rightly
    marks any run with a step invalid and reruns it, three attempts at most.
    A 17-30 s run beside a 32 s step period can lose all three, and
    ``test_fuel_map_persists_tuples_and_known_answers_hold`` then failed
    ``evidence["valid"]`` (T01.9). Its claims are about the writer, the pairing
    and the accounting, not the host clock.

    The replacement is the real wall time at fixture setup, advanced by
    ``time.monotonic()``: one clock for every ``time.time()`` read in the
    process, collector thread included. Records are stamped from
    ``time.time()``; live inference judges their freshness against its own
    ``datetime.now()`` (``src.daemon.inference._utc_now``), so that reads the
    same clock, or a host step would age every channel by 2.93 s. Other
    ``datetime.now()`` reads (session names, metadata stamps, the writer's
    flush timer) still see the host clock; none of them is paired with a row.
    What the harness does with a real step is tested by injecting one
    (``tests/test_sustained_validation.py``).
    """
    import time
    from datetime import UTC, datetime

    from src.daemon import inference

    anchor_wall = time.time()
    anchor_monotonic = time.monotonic()
    monotonic = time.monotonic

    def _step_free_time() -> float:
        return anchor_wall + (monotonic() - anchor_monotonic)

    def _step_free_utc_now() -> datetime:
        return datetime.fromtimestamp(_step_free_time(), UTC)

    monkeypatch.setattr(time, "time", _step_free_time)
    monkeypatch.setattr(inference, "_utc_now", _step_free_utc_now)
