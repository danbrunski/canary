"""R30.12: the measured test lists still name tests that exist.

``tests/conftest.py`` marks every id in ``slow_tests.txt`` and
``after_push_tests.txt`` by exact node id, so a renamed or deleted test silently
stops being marked and rejoins the push gate. Static check (AST, no collection):
each id's file exists and defines the function (inside the named class, when there
is one), and each list is sorted and free of duplicates, as
``scripts/mark_slow_tests.py`` writes it.
Regenerate with ``scripts/mark_slow_tests.py`` after a rename; never hand-edit.
"""

from __future__ import annotations

import ast
from functools import cache

import pytest

from scripts.mark_slow_tests import ALWAYS_GATED, LISTS, Report
from src.paths import REPO_ROOT

REGENERATE = "regenerate the list with scripts/mark_slow_tests.py"


def _ids(marker: str) -> list[str]:
    return [
        line.rsplit(" ", 1)[0]
        for line in LISTS[marker].path.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]


@cache
def _definitions(relpath: str) -> dict[tuple[str, ...], ast.AST]:
    """``("test_x",)`` and ``("TestC", "test_y")`` for one test file."""
    found: dict[tuple[str, ...], ast.AST] = {}

    def walk(body: list[ast.stmt], prefix: tuple[str, ...]) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found[(*prefix, node.name)] = node
            elif isinstance(node, ast.ClassDef):
                found[(*prefix, node.name)] = node
                walk(node.body, (*prefix, node.name))

    walk(ast.parse((REPO_ROOT / relpath).read_text()).body, ())
    return found


@pytest.mark.parametrize("marker", sorted(LISTS))
def test_listed_ids_are_sorted_and_unique(marker: str) -> None:
    ids = _ids(marker)
    assert ids, f"{marker} is empty"
    assert ids == sorted(ids), f"{marker} is not sorted; {REGENERATE}"
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    assert not duplicates, f"duplicate ids {duplicates}; {REGENERATE}"


def stale_ids(ids: list[str]) -> list[str]:
    """Each id whose file or function (in its class, if named) does not exist."""
    stale: list[str] = []
    for node_id in ids:
        relpath, _, rest = node_id.partition("::")
        if not (REPO_ROOT / relpath).is_file():
            stale.append(f"{node_id}: no such file")
            continue
        if not rest:
            continue  # the whole file
        qualified = tuple(rest.split("[", 1)[0].split("::"))
        if qualified not in _definitions(relpath):
            stale.append(f"{node_id}: no {'::'.join(qualified)} in {relpath}")
    return stale


@pytest.mark.parametrize("marker", sorted(LISTS))
def test_every_listed_id_names_an_existing_test(marker: str) -> None:
    stale = stale_ids(_ids(marker))
    assert not stale, f"{len(stale)} stale ids ({REGENERATE}):\n" + "\n".join(stale[:20])


def test_a_renamed_or_deleted_test_is_reported_stale() -> None:
    here = "tests/test_slow_tests_list.py"
    assert stale_ids([f"{here}::test_a_renamed_or_deleted_test_is_reported_stale"]) == []
    assert len(stale_ids([f"{here}::test_renamed_away", "tests/no_such_file.py::test_x"])) == 2
    assert stale_ids([f"{here}::test_listed_ids_are_sorted_and_unique[param]"]) == []


def test_flash_and_rom_backup_tests_always_hold_up_the_push() -> None:
    assert not [i for i in _ids("after_push") if ALWAYS_GATED.search(i)]
    report = Report.read(
        "9.00s setup    tests/test_ecu_flash_job.py::test_a\n"
        "0.50s call     tests/test_b.py::test_b\n"
    )
    assert LISTS["after_push"].select(report) == [("tests/test_b.py::test_b", 0.5)]


def test_a_report_sums_the_phases_and_keeps_an_id_with_spaces() -> None:
    report = """
0.40s call     tests/test_a.py::test_x[VIAS S/V-1]
0.20s setup    tests/test_a.py::test_x[VIAS S/V-1]
(3 durations < 0.005s hidden.)
"""
    [(node, seconds)] = LISTS["after_push"].select(Report.read(report))
    assert node == "tests/test_a.py::test_x[VIAS S/V-1]"
    assert seconds == pytest.approx(0.6)


def test_a_shared_setup_lists_the_whole_file_and_reports_combine_at_their_slowest() -> None:
    first = "3.00s setup    tests/test_a.py::test_x\n0.10s call     tests/test_b.py::test_y\n"
    second = "0.70s call     tests/test_b.py::test_y\n0.60s call     tests/test_a.py::test_z\n"
    assert LISTS["after_push"].select(Report.read(first, second)) == [
        ("tests/test_a.py", 3.0),
        ("tests/test_b.py::test_y", 0.7),
    ]
