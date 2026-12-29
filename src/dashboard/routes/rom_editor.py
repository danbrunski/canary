"""The ROM Editor's routes: preview an edit, simulate it (W09.2), export it.

Four routes, all under the ROM library's registration (``app.state.rom_library``,
so they register after it) and all requiring the control token. Each is a body of
:mod:`src.analysis.rom_editor`; the route adds a status code and nothing else:

* ``POST /control/rom/library/{sha}/edits/preview`` -- the E08.1 edit spec the
  page's edits make, the candidate's provenance and the edited tables' after
  values. The order of work of ``GET .../tables``, so it runs in the thread
  pool, with no child and no capture deferral.
* ``POST /control/rom/library/{sha}/simulate`` -- a stated grid, paired Monte
  Carlo draws and per-cell aggregation. Heavy, so it is the workbench child's
  job kind ``rom_sim`` (:func:`src.control.workbench_jobs.run_off_loop`):
  refused while a capture is recording, busy while another child runs.
* ``POST /control/rom/library/{sha}/edits/export`` -- the edits applied with
  the checksum words rewritten, stored as a library entry whose source record
  carries the provenance (:func:`src.analysis.rom_editor.export_edits`). It
  downloads through ``GET .../download``, as any entry does. Refused (400
  ``export_refused``) when the calibration is not the map's, the parent's
  checksum fails or an edited table is only inferred; runs in the thread
  pool, like the preview.
* ``GET /control/rom/editor/typical-values`` -- the vehicle's declared typical
  values for the Simulate form's "Fill typical values" button (W09.11), each with
  its source (``?sha=``: the vehicle whose map reads that image); ``409
  typical_values_undeclared`` / ``typical_values_invalid`` when the vehicle
  declares none or the file is broken. A read of one small file: it runs in
  the thread pool and changes no request field (the 23-field ``SimRequest`` has no
  defaults, and the page only fills its form with these).

A refusal inside the child is **data**, not an exception: the simulator's
refusal classes take ``(reason, message)`` and do not survive pickling, so
:func:`src.analysis.rom_editor.run_job` returns them as
``{"refused": {"kind", "reason", "message"}}`` and this route answers 400
``sim_refused``. Left to raise, the same refusal would reach here as a broken
pool and answer 503. The preview goes through the same ``run_job`` in the
thread pool, so one converter serves both routes and every class in
:data:`src.analysis.rom_editor.REFUSALS` is a 400 ``edit_refused``, never a 500.

Every route reads an image with the profile ``RomLibrary.map_for`` picks for
it: the active vehicle on a Pi, the one whose map names its calibration on a
desk or a companion (``daemon.rom_map_lookup``). Map, flash history, simulator
kit and typical values all come from that one profile.

Order of checks on simulate: 404 / 409-no-map, then the base (an unrecorded one
is a 400 before anything is deferred or spawned: it is a fact about the request,
not about the load), then the capture deferral, then the child.

Preview persists nothing and a candidate never leaves the simulator: what a
caller keeps is the edit spec YAML. Export is the one route that stores an
edited image, and only into the library. Nothing here reaches the ECU.

Saved runs (W09.7, operator decision 2026-12-10). A simulate that reached the
simulator is saved under ``daemon.sim_runs_dir`` (:mod:`src.control.sim_runs`):
``ok``, ``refused`` (400 ``sim_refused``, the child's or the base check's) and
``failed`` (503 ``analysis_unavailable``). A request that never ran (404, 409
deferral or busy, 422) is not a run. The response carries ``run_id``; a refusal's
detail does too. A save that fails does not fail the simulate: the body says
``run_save_error`` instead.

* ``GET /control/rom/sim/runs`` -- newest first by created time, ``?sha=`` to
  one base ROM, with ``current_contract_sha256`` to compare each run's against.
* ``GET /control/rom/sim/runs/{run_id}`` -- one run: header, request, ``response``.
* ``POST /control/rom/sim/runs/{run_id}/annotation`` -- the run's label and note,
  the only part of a run that changes.
"""

from __future__ import annotations

import functools
import logging
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from starlette.concurrency import run_in_threadpool

from src.analysis import rom_editor
from src.analysis.rom_editor import SimRequest
from src.analysis.rom_map import ROM_MAP_FILE
from src.analysis.sim_contract import SimulationRefusalError
from src.control.rom_library import RomLibrary, RomMapLookupError, RomNotFoundError, valid_sha
from src.control.sim_runs import (
    RunStatus,
    SimRunInvalidError,
    SimRunList,
    SimRunNotFoundError,
    SimRunStore,
)
from src.control.workbench_jobs import WorkbenchRefusedError, capture_deferral, run_off_loop
from src.dashboard.app_context import AppContext, mount_router
from src.dashboard.status_errors import register_status_error_handler
from src.strict_model import FrozenStrictModel

log = logging.getLogger("src.dashboard.routes.rom_editor")

#: The job kind the simulate route runs in the workbench child.
JOB_KIND = "rom_sim"


class PreviewRequest(FrozenStrictModel):
    """``POST .../edits/preview``: E08.1 ``Edit`` dicts and the spec's label.

    The edits are validated by ``rom_edit_spec.parse_edit_spec``, not here, so
    every refusal keeps E08.1's reason name."""

    label: str
    edits: list[dict[str, Any]]


class AnnotationRequest(FrozenStrictModel):
    """``POST .../annotation``: the run's label and note, replaced as a pair.
    Both are required (``null`` or blank clears one): a partial update would
    leave a caller guessing what became of the other."""

    label: str | None
    note: str | None


def _not_found(sha: str) -> HTTPException:
    return HTTPException(404, f"no ROM library entry {sha!r}")


def _map_unavailable(exc: FileNotFoundError) -> HTTPException:
    # The words GET .../tables answers with, so one handler serves both.
    return HTTPException(409, f"ROM map definition unavailable for this vehicle: {exc}")


def _definition_unavailable(exc: FileNotFoundError) -> HTTPException:
    return HTTPException(409, f"ROM Editor definition unavailable for this vehicle: {exc}")


def _unrecorded_message(revision_match: dict[str, Any]) -> str:
    """Why this base cannot be simulated, in the words ``simulate_edits`` uses,
    plus the library's own reason (an unreadable flash history says why)."""
    why = revision_match.get("reason")
    return (
        f"revision_match is {revision_match.get('status')!r}"
        + (f" ({why})" if why else "")
        + ": only a flashed revision in tune_revisions.yaml can be simulated "
        "(the page still previews the edits)"
    )


def _with_run(body: dict[str, Any], run_id: str | None, why: str | None) -> dict[str, Any]:
    """``body`` with the saved run's id, or why it could not be saved."""
    return {**body, "run_id": run_id} if why is None else {**body, "run_save_error": why}


def _laptop_path(sha: str) -> str:
    """What a deferred simulate carries in ``laptop_path``. The workbench's own
    text tar-streams a session, which this job never reads."""
    return (
        f"GET /control/rom/library/{sha}/download for the image, then run the same edit spec "
        "through the simulator on the laptop (src.analysis.rom_editor.simulate_edits)"
    )


def register_rom_editor_routes(app: FastAPI, ctx: AppContext) -> None:
    """Register the preview and simulate routes on ``app``.

    ``register_rom_library_routes`` must have run: the images are its."""
    # A refusal any of these routes lets escape answers with its own status and body.
    register_status_error_handler(app)
    library: RomLibrary | None = getattr(app.state, "rom_library", None)
    if library is None:
        raise RuntimeError(
            "register_rom_editor_routes needs app.state.rom_library: "
            "call register_rom_library_routes first"
        )
    config = ctx.config
    router = ctx.router()

    def image_profile(sha: str) -> Path:
        """The profile whose map reads the entry (``RomLibrary.map_for``): its
        map, flash history, simulator kit and typical values are the ones used.
        404 unknown sha, 409 when no profile has a map (as ``GET .../tables``),
        422 when two maps name the calibration. Blocking."""
        if not valid_sha(sha):
            raise _not_found(sha)
        try:
            image = library.image(sha)
        except (RomNotFoundError, FileNotFoundError) as exc:
            raise _not_found(sha) from exc
        try:
            match = library.map_for(image)
        except RomMapLookupError as exc:
            raise HTTPException(422, str(exc)) from exc
        if match.rom_map is None:
            raise _map_unavailable(FileNotFoundError(library.profile_dir / ROM_MAP_FILE))
        return match.profile_dir

    def entry_state(sha: str) -> tuple[Path, dict[str, Any]]:
        """The entry's profile (:func:`image_profile`) and its ``revision_match``
        in that profile's flash history. Blocking."""
        profile = image_profile(sha)
        return profile, library.revision_match(sha, profile)

    def job_params(sha: str, state: tuple[Path, dict[str, Any]], **extra: Any) -> dict[str, Any]:
        """What ``rom_editor.run_job`` needs, as plain data (``_job_key`` hashes
        it, so an identical click in flight is shared)."""
        profile, revision_match = state
        return {
            "image_path": str(library.root / f"{sha}.bin"),
            "sha256": sha,
            "revision_match": revision_match,
            "profile_dir": str(profile),
            **extra,
        }

    def preview(sha: str, body: PreviewRequest) -> dict[str, Any]:
        params = job_params(sha, entry_state(sha), label=body.label, edits=body.edits)
        try:
            result = rom_editor.run_job("rom_preview", params)
        except FileNotFoundError as exc:
            raise _definition_unavailable(exc) from exc
        refused = result.get("refused")
        if refused is not None:
            raise HTTPException(400, {"error": "edit_refused", **refused})
        return result

    def export(sha: str, body: PreviewRequest) -> dict[str, Any]:
        """Blocking: the entry checks, the export, the library write."""
        profile, revision_match = entry_state(sha)
        try:
            exported = rom_editor.export_edits(
                library.image(sha),
                revision_match,
                body.label,
                body.edits,
                profile,
                sha256=sha,
            )
        except ValueError as exc:
            refused = rom_editor.export_refusal(exc)
            if refused is None:
                raise
            raise HTTPException(400, {"error": "export_refused", **refused}) from exc
        entry, created = library.add_image(
            exported.image,
            source="rom_editor_export",
            label=body.label,
            export_meta=exported.provenance,
        )
        return {"entry": entry, "created": created, "provenance": exported.provenance}

    store = SimRunStore(config.daemon.sim_runs_dir)

    def simulate_params(sha: str, body: SimRequest) -> dict[str, Any]:
        """Blocking: the entry checks, the base check, the child's params."""
        state = entry_state(sha)
        revision_match = state[1]
        base = rom_editor.sim_base(revision_match)
        if not base["ok"]:
            raise HTTPException(
                400,
                {
                    "error": "sim_refused",
                    "kind": "simulation",
                    "reason": base["reason"],
                    "message": _unrecorded_message(revision_match),
                },
            )
        return job_params(sha, state, request=body.model_dump(mode="json"))

    def revision_match_of(sha: str) -> dict[str, Any]:
        """The flash-history match the run was made against, for a run saved
        before the child was given params (the base check's refusal). Blocking."""
        return entry_state(sha)[1]

    def save_run(
        sha: str,
        revision_match: dict[str, Any],
        body: SimRequest,
        status: RunStatus,
        response: dict[str, Any],
        label: str | None,
        note: str | None,
    ) -> tuple[str | None, str | None]:
        """``(run_id, None)``, or ``(None, why)``: a run that cannot be saved
        never turns an answer the caller waited for into an error. Blocking."""
        try:
            run_id = store.save(
                base_sha256=sha,
                revision_match=revision_match,
                request=body.model_dump(mode="json"),
                status=status,
                response=response,
                label=label,
                note=note,
            )
        except Exception as exc:  # noqa: BLE001 - reported in the body, never raised
            log.exception("could not save simulation run")
            return None, f"{type(exc).__name__}: {exc}"
        return run_id, None

    def run_list(sha: str | None) -> dict[str, Any]:
        """Blocking: the saved runs and the contract they are compared with."""
        listed: SimRunList = store.list_runs(sha)
        contract: str | None
        why: str | None
        try:
            profile = library.profile_dir if sha is None else image_profile(sha)
            contract, why = rom_editor.current_contract_sha256(profile)
        except HTTPException as exc:
            # The image is no longer in the library (or has no map): its runs
            # are still listed, and the contract is stated as unknown.
            contract, why = None, f"the base image is not readable here ({exc.status_code})"
        return {
            "runs": listed.runs,
            "count": len(listed.runs),
            "unreadable": listed.unreadable,
            "base_sha256": sha,
            "current_contract_sha256": contract,
            "current_contract_unavailable": why,
        }

    @router.get("/control/rom/editor/typical-values")
    async def get_rom_typical_values(sha: str | None = None) -> dict[str, Any]:
        """The vehicle's typical stated values, each with its source, and the
        fillable fields it leaves empty with the reason. Fills nothing by itself.
        With ``sha``, the vehicle whose map reads that image (the one its
        simulation runs on); without, the active vehicle."""
        profile = (
            library.profile_dir if sha is None else await run_in_threadpool(image_profile, sha)
        )
        try:
            return await run_in_threadpool(rom_editor.typical_values, profile)
        except SimulationRefusalError as exc:
            raise HTTPException(409, {"error": exc.reason, "message": exc.message}) from exc

    @router.post("/control/rom/library/{sha}/edits/preview")
    async def post_rom_edit_preview(sha: str, body: PreviewRequest) -> dict[str, Any]:
        """The spec, its YAML and hash, the candidate's provenance (cells old
        -> new, ranges, reach) and the edited tables' after values."""
        return await run_in_threadpool(preview, sha, body)

    @router.post("/control/rom/library/{sha}/edits/export")
    async def post_rom_edit_export(sha: str, body: PreviewRequest) -> dict[str, Any]:
        """The edited, checksummed image as a new library entry: ``entry`` (its
        ``export_meta`` the provenance), ``created`` (false when the library
        already held these bytes) and ``provenance``."""
        return await run_in_threadpool(export, sha, body)

    @router.post("/control/rom/library/{sha}/simulate")
    async def post_rom_simulate(
        sha: str, body: SimRequest, run_label: str | None = None, run_note: str | None = None
    ) -> dict[str, Any]:
        """The edits on a recorded base, over a stated grid. Every field of the
        body is required: nothing is defaulted (422 names what is missing).

        The run is saved (module docstring). ``run_label`` and ``run_note`` are
        optional query parameters, kept with the run, not part of the request."""
        try:
            # Before any work: a label too long must not cost a 15-minute run.
            SimRunStore.check_annotation(run_label, run_note)
        except SimRunInvalidError as exc:
            raise HTTPException(422, {"error": exc.reason, "message": exc.message}) from exc
        try:
            params = await run_in_threadpool(simulate_params, sha, body)
        except HTTPException as exc:
            detail = exc.detail
            if (
                exc.status_code == 400
                and isinstance(detail, dict)
                and detail.get("error") == "sim_refused"
            ):
                match = await run_in_threadpool(revision_match_of, sha)
                run_id, why = await run_in_threadpool(
                    save_run, sha, match, body, "refused", dict(detail), run_label, run_note
                )
                raise HTTPException(400, _with_run(detail, run_id, why)) from exc
            raise
        match = dict(params["revision_match"])
        try:
            try:
                capture_deferral(config)
            except WorkbenchRefusedError as exc:
                raise WorkbenchRefusedError(
                    exc.status, {**exc.detail, "laptop_path": _laptop_path(sha)}
                ) from exc
            result = await run_off_loop(JOB_KIND, params, config)
        except FileNotFoundError as exc:
            raise _definition_unavailable(exc) from exc
        except WorkbenchRefusedError as exc:
            if exc.status == 503 and exc.detail.get("error") == "analysis_unavailable":
                run_id, why = await run_in_threadpool(
                    save_run, sha, match, body, "failed", dict(exc.detail), run_label, run_note
                )
                raise WorkbenchRefusedError(503, _with_run(exc.detail, run_id, why)) from exc
            raise
        refused = result.get("refused")
        if refused is not None:
            refusal = {"error": "sim_refused", **refused}
            run_id, why = await run_in_threadpool(
                save_run, sha, match, body, "refused", refusal, run_label, run_note
            )
            raise HTTPException(400, _with_run(refusal, run_id, why))
        run_id, why = await run_in_threadpool(
            save_run, sha, match, body, "ok", result, run_label, run_note
        )
        return _with_run(result, run_id, why)

    @router.get("/control/rom/sim/runs")
    async def get_rom_sim_runs(sha: str | None = None) -> dict[str, Any]:
        """The saved simulation runs, newest first by created time. ``sha``
        keeps one base ROM's runs. Each row is the run's header (status, reason,
        label, edit summary, contract and commit) without the request or the
        response: ``GET .../runs/{run_id}`` has those."""
        return await run_in_threadpool(run_list, sha)

    @router.get("/control/rom/sim/runs/{run_id}")
    async def get_rom_sim_run(run_id: str) -> dict[str, Any]:
        """One saved run: header, annotation, the request and the stored response."""
        try:
            return await run_in_threadpool(store.get, run_id)
        except SimRunNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @router.post("/control/rom/sim/runs/{run_id}/annotation")
    async def post_rom_sim_run_annotation(run_id: str, body: AnnotationRequest) -> dict[str, Any]:
        """Set the run's label and note (``null`` or blank clears). The run
        itself is immutable; this is the one file that changes."""
        try:
            annotation = await run_in_threadpool(
                functools.partial(store.annotate, run_id, label=body.label, note=body.note)
            )
        except SimRunNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except SimRunInvalidError as exc:
            raise HTTPException(422, {"error": exc.reason, "message": exc.message}) from exc
        return {"run_id": run_id, "annotation": annotation}

    mount_router(app, router)


__all__ = ["JOB_KIND", "AnnotationRequest", "PreviewRequest", "register_rom_editor_routes"]
