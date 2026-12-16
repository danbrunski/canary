"""W09.7: saved ROM Editor simulation runs (``src.control.sim_runs``).

The store is plain files under one directory; every test uses ``tmp_path``.
"""

from __future__ import annotations

import json
import os
import pickle
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from src.control import sim_runs
from src.control.sim_runs import (
    SimRunExistsError,
    SimRunInvalidError,
    SimRunNotFoundError,
    SimRunStore,
)

BASE = "a" * 64
OTHER = "b" * 64
T0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
MATCH = {"status": "matched", "revision": "ZS44A-20261111-2"}
REQUEST = {
    "label": "K +5 %",
    "edits": [{"table": "k_constant", "slot": 1, "all": True, "scale": 1.05}],
    "seed": 20261015,
    "draws": 6,
}
RESPONSE: dict[str, Any] = {
    "tool": "rom_editor",
    "provenance": {"contract_sha256": "c" * 64, "seed": 20261015},
    "cells": {"result_digest": "d" * 64, "cells": []},
}
REFUSAL = {
    "error": "sim_refused",
    "kind": "simulation",
    "reason": "draws_too_many",
    "message": "3000 draws; at most 2000",
}


def save(store: SimRunStore, **over: Any) -> str:
    args: dict[str, Any] = {
        "base_sha256": BASE,
        "revision_match": MATCH,
        "request": REQUEST,
        "status": "ok",
        "response": RESPONSE,
        "now": T0,
        "commit": "f" * 40,
    }
    return store.save(**{**args, **over})


def files(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()
    }


def test_a_saved_run_is_the_response_the_request_and_what_made_it(tmp_path: Path) -> None:
    store = SimRunStore(tmp_path / "runs")
    run_id = save(store, label="candidate for flash 20261215", note="after KS1")
    assert sim_runs.valid_run_id(run_id) and run_id.startswith("20261210T120000Z-")
    run = store.get(run_id)
    assert run["response"] == RESPONSE
    assert run["request"] == REQUEST
    assert run["base_sha256"] == BASE and run["revision_match"] == MATCH
    assert run["created_utc"] == "2026-12-10T12:00:00.000000Z"
    assert run["canary_commit"] == "f" * 40
    assert run["contract_sha256"] == "c" * 64  # read from the response, not passed in
    assert run["result_digest"] == "d" * 64
    assert (run["status"], run["reason"]) == ("ok", None)
    assert run["annotation"]["label"] == "candidate for flash 20261215"
    assert run["annotation"]["note"] == "after KS1"
    assert run["schema_version"] == sim_runs.SCHEMA_VERSION


def test_the_layout_on_disk(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    run_id = save(SimRunStore(root), label="x")
    assert sorted(files(root)) == [
        f"{run_id}/annotation.json",
        f"{run_id}/response.json",
        f"{run_id}/run.json",
    ]
    header = json.loads((root / run_id / "run.json").read_text())
    assert "response" not in header and header["request"] == REQUEST


def test_the_commit_defaults_to_the_checkouts_head(tmp_path: Path) -> None:
    store = SimRunStore(tmp_path)
    run_id = store.save(
        base_sha256=BASE, revision_match=MATCH, request=REQUEST, status="ok", response=RESPONSE
    )
    commit = store.get(run_id)["canary_commit"]
    assert commit is None or len(commit) == 40


def test_the_write_is_atomic_a_failed_save_leaves_no_run_and_no_litter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "runs"
    store = SimRunStore(root)

    def boom(src: Any, dst: Any) -> None:
        raise OSError("disk went away")

    monkeypatch.setattr(os, "rename", boom)
    with pytest.raises(OSError, match="disk went away"):
        save(store)
    monkeypatch.undo()
    assert list(root.iterdir()) == []  # the hidden temp directory is gone
    assert store.list_runs().runs == []


def test_a_run_appears_whole_or_not_at_all_a_temp_directory_is_not_a_run(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    store = SimRunStore(root)
    run_id = save(store)
    (root / f".tmp-{run_id}-abc").mkdir()
    (root / f".tmp-{run_id}-abc" / "run.json").write_text("{")
    listed = store.list_runs()
    assert [r["run_id"] for r in listed.runs] == [run_id] and listed.unreadable == []


def test_a_run_is_immutable_the_same_id_is_refused_and_the_files_are_read_only(
    tmp_path: Path,
) -> None:
    root = tmp_path / "runs"
    store = SimRunStore(root)
    run_id = save(store, run_id="20261210T120000Z-00000001")
    before = files(root)
    with pytest.raises(SimRunExistsError):
        save(store, run_id=run_id, response={"other": 1}, status="failed")
    assert files(root) == before
    for name in ("run.json", "response.json"):
        mode = (root / run_id / name).stat().st_mode
        assert not mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)


def test_annotating_changes_only_annotation_json(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    store = SimRunStore(root)
    run_id = save(store, label="first")
    before = files(root)
    later = T0 + timedelta(hours=1)
    annotation = store.annotate(run_id, label="second", note="why", now=later)
    after = files(root)
    assert annotation == {
        "label": "second",
        "note": "why",
        "updated_utc": "2026-12-10T13:00:00.000000Z",
    }
    changed = {k for k in after if before.get(k) != after[k]}
    assert changed == {f"{run_id}/annotation.json"}
    run = store.get(run_id)
    assert run["annotation"]["label"] == "second"
    assert run["response"] == RESPONSE and run["created_utc"] == "2026-12-10T12:00:00.000000Z"


def test_annotating_a_run_without_one_creates_it_and_blank_clears(tmp_path: Path) -> None:
    store = SimRunStore(tmp_path)
    run_id = save(store)
    assert store.get(run_id)["annotation"] == {"label": None, "note": None, "updated_utc": None}
    store.annotate(run_id, label="  keep  ", note="n")
    assert store.get(run_id)["annotation"]["label"] == "keep"
    store.annotate(run_id, label="", note=None)
    got = store.get(run_id)["annotation"]
    assert (got["label"], got["note"]) == (None, None)


def test_a_label_or_note_too_long_is_refused_by_name_never_cut(tmp_path: Path) -> None:
    store = SimRunStore(tmp_path)
    with pytest.raises(SimRunInvalidError) as long_label:
        save(store, label="x" * (sim_runs.LABEL_MAX + 1))
    assert long_label.value.reason == "label_too_long"
    run_id = save(store)
    with pytest.raises(SimRunInvalidError) as long_note:
        store.annotate(run_id, label=None, note="x" * (sim_runs.NOTE_MAX + 1))
    assert long_note.value.reason == "note_too_long"
    assert store.get(run_id)["annotation"]["note"] is None
    assert list(tmp_path.glob(".tmp-*")) == []


def test_the_invalid_error_survives_pickling() -> None:
    err = pickle.loads(pickle.dumps(SimRunInvalidError("label_too_long", "too long")))
    assert (err.reason, err.message) == ("label_too_long", "too long")


def test_a_refused_run_is_saved_with_its_reason_and_no_invented_contract(tmp_path: Path) -> None:
    store = SimRunStore(tmp_path)
    run_id = save(store, status="refused", response=REFUSAL)
    run = store.get(run_id)
    assert (run["status"], run["reason"]) == ("refused", "draws_too_many")
    assert run["response"] == REFUSAL
    # The refusal does not say which contract it was judged under: none is stored.
    assert run["contract_sha256"] is None and run["result_digest"] is None


def test_a_failed_run_is_saved_with_its_reason(tmp_path: Path) -> None:
    detail = {"error": "analysis_unavailable", "reason": "child_timed_out", "message": "900 s"}
    store = SimRunStore(tmp_path)
    run = store.get(save(store, status="failed", response=detail))
    assert (run["status"], run["reason"]) == ("failed", "child_timed_out")


def test_an_unknown_status_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SimRunInvalidError) as err:
        save(SimRunStore(tmp_path), status="done")
    assert err.value.reason == "status_unknown"


def test_the_list_is_newest_first_by_parsed_created_time_never_by_directory_name(
    tmp_path: Path,
) -> None:
    """Run ids sort by name, and the name is chosen here to disagree with time:
    the id with the lexically *smaller* stamp is the newer run."""
    store = SimRunStore(tmp_path)
    older = save(store, run_id="20261210T130000Z-aaaaaaaa", now=T0)
    newer = save(store, run_id="20261201T000000Z-bbbbbbbb", now=T0 + timedelta(days=1))
    newest = save(store, run_id="20260101T000000Z-cccccccc", now=T0 + timedelta(days=2))
    assert sorted([older, newer, newest], reverse=True) != [newest, newer, older]
    assert [r["run_id"] for r in store.list_runs().runs] == [newest, newer, older]


def test_the_list_filters_by_base_sha_and_rows_are_compact(tmp_path: Path) -> None:
    store = SimRunStore(tmp_path)
    mine = save(store, label="mine")
    save(store, base_sha256=OTHER, now=T0 + timedelta(minutes=1))
    rows = store.list_runs(BASE).runs
    assert [r["run_id"] for r in rows] == [mine]
    row = rows[0]
    assert "request" not in row and "response" not in row and "revision_match" not in row
    assert row["edit_summary"] == "K +5 %: 1 edit (k_constant)"
    assert row["annotation"]["label"] == "mine"
    assert {r["base_sha256"] for r in store.list_runs().runs} == {BASE, OTHER}
    assert store.list_runs("c" * 64).runs == []


def test_an_empty_or_missing_store_lists_nothing(tmp_path: Path) -> None:
    assert SimRunStore(tmp_path / "never_written").list_runs().runs == []
    assert SimRunStore(tmp_path).list_runs().unreadable == []


def test_an_unreadable_run_is_named_not_dropped(tmp_path: Path) -> None:
    store = SimRunStore(tmp_path)
    good = save(store)
    bad = tmp_path / "20261209T000000Z-deadbeef"
    bad.mkdir()
    (bad / "run.json").write_text("{not json")
    listed = store.list_runs()
    assert [r["run_id"] for r in listed.runs] == [good]
    assert [u["run_id"] for u in listed.unreadable] == [bad.name]


@pytest.mark.parametrize("bad", ["", "..", "../x", "20261210T120000Z-ABCDEFGH", "nope", "a/b"])
def test_an_id_that_is_not_a_run_id_never_reaches_the_filesystem(tmp_path: Path, bad: str) -> None:
    store = SimRunStore(tmp_path)
    with pytest.raises(SimRunNotFoundError):
        store.get(bad)
    with pytest.raises(SimRunNotFoundError):
        store.annotate(bad, label="x", note=None)
    with pytest.raises(SimRunInvalidError):
        save(store, run_id=bad or "x")


def test_an_unknown_run_is_not_found(tmp_path: Path) -> None:
    with pytest.raises(SimRunNotFoundError):
        SimRunStore(tmp_path).get("20261210T120000Z-00000000")


def test_ids_are_unique_within_one_second(tmp_path: Path) -> None:
    store = SimRunStore(tmp_path)
    ids = {save(store) for _ in range(20)}
    assert len(ids) == 20
