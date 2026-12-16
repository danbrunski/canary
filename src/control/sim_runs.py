"""Saved ROM Editor simulation runs (W09.7, operator decision 2026-12-10).

Before a flash the operator simulates the ROM edit. A prediction that vanishes
with the page cannot be scored against the drive after the flash, so every
simulate that reached the simulator is kept, tied to exactly what produced it.

Layout, one directory per run under ``daemon.sim_runs_dir`` (per vehicle)::

    <sim_runs_dir>/<run_id>/
        run.json         immutable header + the request (small: listing reads this)
        response.json    immutable: the response body exactly as the route returned it
        annotation.json  the one mutable part: {label, note, updated_utc}; optional

``run_id`` is ``<UTC YYYYMMDDTHHMMSSZ>-<8 hex>``: unique, and sortable by eye, but
the list orders by the *parsed* ``created_utc``, never by the name (AGENTS.md).

A run is written into a hidden ``.tmp-*`` directory and renamed into place, so a
reader sees a whole run or none. Nothing here rewrites ``run.json`` or
``response.json``: :meth:`SimRunStore.save` refuses an id that exists and the
only mutator, :meth:`SimRunStore.annotate`, touches ``annotation.json`` alone.
The files are made read-only as well, so a stray write fails loudly.

**Statuses.** ``ok`` (a result), ``refused`` (the simulator refused: the body is
the route's ``sim_refused`` detail, ``reason`` names why) and ``failed`` (the
child did not finish: ``analysis_unavailable``). A request that never reached the
simulator (a capture deferral, a busy child, an unknown image) is not a run.

**What is saved is what the response already carries.** ``contract_sha256`` is
read from ``response.provenance`` (an ``ok`` run), so a refused run has none: the
refusal body does not say which contract it was judged under, and this module
does not invent one. ``canary_commit`` is the checkout's ``HEAD`` when the run
was saved, ``None`` when git cannot say.

**What scoring a run against a post-flash drive would need** (not built): the
base (``base_sha256`` and ``revision_match``: which recorded revision it is),
the candidate (``response.candidate``, ``response.spec_sha256``), the stated
environment and learned state (``request``), the per-cell predictions
(``response.cells``), their identity (``response.cells.result_digest``), and the
model that made them (``response.provenance``: contract, plant version, seed,
draws; ``canary_commit``). A later scorer joins a post-flash session to the
cells by the grid's axes and compares each cell's stated quantiles to what the
truck did there.

**Retention: none, by choice.** A run is JSON of a few hundred KB to ~1 MB; a
year of daily simulations is well under a gigabyte on a drive with hundreds.
Nothing deletes a run.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from src.atomic_write import atomic_write_text
from src.git_output import git_output
from src.paths import REPO_ROOT
from src.refusal import ReasonedRefusal

log = logging.getLogger("src.control.sim_runs")

SCHEMA_VERSION = 1

RunStatus = Literal["ok", "refused", "failed"]
RUN_STATUSES: tuple[str, ...] = ("ok", "refused", "failed")

RUN_FILE = "run.json"
RESPONSE_FILE = "response.json"
ANNOTATION_FILE = "annotation.json"

#: ``<UTC compact timestamp>-<8 hex>``. Also what keeps a client-supplied id
#: from naming a path outside the store.
RUN_ID_RE = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{8}$")

LABEL_MAX = 200
NOTE_MAX = 4000


class SimRunNotFoundError(LookupError):
    """No saved run has this id (or the id is not a run id at all)."""


class SimRunExistsError(FileExistsError):
    """A run with this id is already saved. Runs are immutable."""


class SimRunInvalidError(ReasonedRefusal, ValueError):
    """A run, label or note this store will not keep; ``reason`` names why."""


def valid_run_id(run_id: str) -> bool:
    return bool(RUN_ID_RE.match(run_id))


def new_run_id(now: datetime | None = None) -> str:
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    return f"{moment.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(4)}"


def _clean(name: str, value: str | None, limit: int) -> str | None:
    """A label or note as stored: stripped, empty is none, over-long is refused
    (never silently cut: a cut label is not the one the operator wrote)."""
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    if len(text) > limit:
        raise SimRunInvalidError(
            f"{name}_too_long", f"{name} is {len(text)} characters; at most {limit}"
        )
    return text


def edit_summary(request: Mapping[str, Any]) -> str:
    """One line for the run list, from the stored request: the spec label, the
    edit count and the tables the edits name."""
    edits = [e for e in request.get("edits") or [] if isinstance(e, Mapping)]
    tables = list(dict.fromkeys(str(e["table"]) for e in edits if "table" in e))
    count = f"{len(edits)} edit{'' if len(edits) == 1 else 's'}"
    label = request.get("label")
    parts = [str(label)] if label else []
    parts.append(count + (f" ({', '.join(tables)})" if tables else ""))
    return ": ".join(parts)


def _status_reason(status: str, response: Mapping[str, Any]) -> str | None:
    if status == "ok":
        return None
    reason = response.get("reason")
    return str(reason) if reason is not None else None


def _result_digest(response: Mapping[str, Any]) -> str | None:
    cells = response.get("cells")
    digest = cells.get("result_digest") if isinstance(cells, Mapping) else None
    return str(digest) if digest is not None else None


def _contract_sha(response: Mapping[str, Any]) -> str | None:
    provenance = response.get("provenance")
    sha = provenance.get("contract_sha256") if isinstance(provenance, Mapping) else None
    return str(sha) if sha is not None else None


def canary_commit() -> str | None:
    """The checkout's ``HEAD``, or ``None`` when git cannot say."""
    out = git_output("rev-parse", "HEAD", repo=REPO_ROOT, timeout=5)
    return (out.strip() or None) if out is not None else None


def _dump(value: Any) -> str:
    return json.dumps(value, indent=2, sort_keys=False, allow_nan=False) + "\n"


def _read_only(path: Path) -> None:
    path.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)


@dataclass(frozen=True)
class SimRunList:
    """``runs`` newest first by parsed ``created_utc``; ``unreadable`` the run
    directories whose header could not be read (named, never silently dropped)."""

    runs: list[dict[str, Any]]
    unreadable: list[dict[str, str]]


class SimRunStore:
    """The saved runs under one directory. Thread-safe by construction: a run
    is published by one rename and the annotation by another."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    # -- write ---------------------------------------------------------------

    def save(
        self,
        *,
        base_sha256: str,
        revision_match: Mapping[str, Any],
        request: Mapping[str, Any],
        status: RunStatus,
        response: Mapping[str, Any],
        label: str | None = None,
        note: str | None = None,
        run_id: str | None = None,
        now: datetime | None = None,
        commit: str | None = None,
    ) -> str:
        """Save one run and return its id. Atomic: the directory appears whole.

        ``response`` is stored exactly as given. ``commit`` defaults to the
        checkout's ``HEAD`` (:func:`canary_commit`); pass it only in a test.
        Raises :class:`SimRunExistsError` for an id already saved and
        :class:`SimRunInvalidError` for an unknown status or a bad label/note."""
        if status not in RUN_STATUSES:
            raise SimRunInvalidError(
                "status_unknown", f"status {status!r} is not one of {list(RUN_STATUSES)}"
            )
        label_text = _clean("label", label, LABEL_MAX)
        note_text = _clean("note", note, NOTE_MAX)
        moment = (now or datetime.now(UTC)).astimezone(UTC)
        rid = run_id or new_run_id(moment)
        if not valid_run_id(rid):
            raise SimRunInvalidError("run_id_invalid", f"{rid!r} is not a run id")
        final = self.root / rid
        if final.exists():
            raise SimRunExistsError(f"sim run {rid} is already saved")
        header = {
            "schema_version": SCHEMA_VERSION,
            "run_id": rid,
            "created_utc": moment.isoformat(timespec="microseconds").replace("+00:00", "Z"),
            "canary_commit": canary_commit() if commit is None else commit,
            "contract_sha256": _contract_sha(response),
            "status": status,
            "reason": _status_reason(status, response),
            "result_digest": _result_digest(response),
            "base_sha256": base_sha256,
            "revision_match": dict(revision_match),
            "request": dict(request),
        }
        body = _dump(header)
        full = _dump(response)
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.root / f".tmp-{rid}-{secrets.token_hex(3)}"
        tmp.mkdir()
        try:
            (tmp / RESPONSE_FILE).write_text(full)
            (tmp / RUN_FILE).write_text(body)
            if label_text is not None or note_text is not None:
                (tmp / ANNOTATION_FILE).write_text(
                    _dump(_annotation(label_text, note_text, moment))
                )
            for name in (RESPONSE_FILE, RUN_FILE):
                _read_only(tmp / name)
            # ``rename`` onto an existing non-empty directory fails, so a
            # concurrent save of the same id cannot overwrite this one.
            os.rename(tmp, final)
        except OSError as exc:
            shutil.rmtree(tmp, ignore_errors=True)
            if final.exists():
                raise SimRunExistsError(f"sim run {rid} is already saved") from exc
            raise
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        return rid

    @staticmethod
    def check_annotation(label: str | None, note: str | None) -> None:
        """Raise :class:`SimRunInvalidError` when the label or note would be
        refused, so a caller can say so before it spends a run on them."""
        _clean("label", label, LABEL_MAX)
        _clean("note", note, NOTE_MAX)

    def annotate(
        self,
        run_id: str,
        *,
        label: str | None,
        note: str | None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Set (replace) the run's label and note; ``None`` or blank clears one.
        The only thing in a run that changes. Returns the annotation."""
        directory = self._dir(run_id)
        annotation = _annotation(
            _clean("label", label, LABEL_MAX),
            _clean("note", note, NOTE_MAX),
            (now or datetime.now(UTC)).astimezone(UTC),
        )
        atomic_write_text(directory / ANNOTATION_FILE, _dump(annotation))
        return annotation

    # -- read ----------------------------------------------------------------

    def _dir(self, run_id: str) -> Path:
        if not valid_run_id(run_id) or not (self.root / run_id / RUN_FILE).is_file():
            raise SimRunNotFoundError(f"no saved simulation run {run_id!r}")
        return self.root / run_id

    def header(self, run_id: str) -> dict[str, Any]:
        """The run's header and request, with its annotation. No response."""
        directory = self._dir(run_id)
        header: dict[str, Any] = json.loads((directory / RUN_FILE).read_text())
        header["annotation"] = _read_annotation(directory)
        return header

    def get(self, run_id: str) -> dict[str, Any]:
        """The whole run: :meth:`header` plus ``response``."""
        directory = self._dir(run_id)
        run = self.header(run_id)
        run["response"] = json.loads((directory / RESPONSE_FILE).read_text())
        return run

    def list_runs(self, base_sha256: str | None = None) -> SimRunList:
        """Every saved run's row, newest first by the parsed ``created_utc``."""
        runs: list[dict[str, Any]] = []
        unreadable: list[dict[str, str]] = []
        if self.root.is_dir():
            for entry in self.root.iterdir():
                if not valid_run_id(entry.name) or not entry.is_dir():
                    continue
                try:
                    header = self.header(entry.name)
                    created = _parse_utc(header["created_utc"])
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    unreadable.append(
                        {"run_id": entry.name, "error": f"{type(exc).__name__}: {exc}"}
                    )
                    continue
                if base_sha256 is not None and header.get("base_sha256") != base_sha256:
                    continue
                runs.append({**header, "_created": created})
        runs.sort(key=lambda r: (r["_created"], r["run_id"]), reverse=True)
        for run in runs:
            del run["_created"]
            # The row is the header without the request and the base's match
            # (``get`` has both): a list of a hundred runs stays small.
            run["edit_summary"] = edit_summary(run.pop("request", None) or {})
            run.pop("revision_match", None)
        unreadable.sort(key=lambda u: u["run_id"])
        return SimRunList(runs, unreadable)


def _parse_utc(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(UTC)


def _annotation(label: str | None, note: str | None, moment: datetime) -> dict[str, Any]:
    return {
        "label": label,
        "note": note,
        "updated_utc": moment.isoformat(timespec="microseconds").replace("+00:00", "Z"),
    }


def _read_annotation(directory: Path) -> dict[str, Any]:
    path = directory / ANNOTATION_FILE
    if not path.is_file():
        return {"label": None, "note": None, "updated_utc": None}
    data = json.loads(path.read_text())
    return {k: data.get(k) for k in ("label", "note", "updated_utc")}


__all__ = [
    "ANNOTATION_FILE",
    "LABEL_MAX",
    "NOTE_MAX",
    "RESPONSE_FILE",
    "RUN_FILE",
    "RUN_ID_RE",
    "RUN_STATUSES",
    "SCHEMA_VERSION",
    "RunStatus",
    "SimRunExistsError",
    "SimRunInvalidError",
    "SimRunList",
    "SimRunNotFoundError",
    "SimRunStore",
    "canary_commit",
    "edit_summary",
    "new_run_id",
    "valid_run_id",
]
