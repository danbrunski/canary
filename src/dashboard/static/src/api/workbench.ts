// Engine Tuning workbench routes, one function per route (R08.4). These used
// to be split between lib/workbenchApi.ts and inline `controlJson` calls in
// CalibrationPage, the ROM Maps page (since merged into the ROM Editor) and
// AnalysisPage.

import type {
  CalibrationResponse,
  CellResidency,
  DeliveryErrorResponse,
  DynoRequest,
  DynoResponse,
  FlashRecordRequest,
  FrameResponse,
  LogsResponse,
  MemoryChannelsResponse,
  PullComparisonResponse,
  Regime,
  RomTraceContext,
  SessionChoice,
  TimingResponse,
  TrimSurfaceResponse,
  VerifyMemoryRequest,
  VerifyMemoryResponse,
} from "../types/workbench";
import type {
  RomEditPreview,
  RomEditExportResponse,
  RomEditPreviewRequest,
  RomSimRequest,
  RomSimResult,
  RomSimRun,
  RomSimRunAnnotation,
  RomSimRunList,
  RomSimRunNaming,
  RomTypicalValues,
} from "../types/romEditor";
import type {
  RomBackupState,
  RomCompareResponse,
  RomDescription,
  RomLibraryEntry,
  RomLibraryResponse,
  RomTablesResponse,
  RomUploadResponse,
} from "../types/romLibrary";
import { controlBlob, controlJson, jsonBody, queryString, requireFields } from "./core";
import type {
  ChargeAirResponse,
  ChargeAirScaleRequest,
  ChargeAirScaleResponse,
} from "../types/chargeAir";

function choiceParams(choice: SessionChoice) {
  return { sessions: choice.sessions.join(","), revision: choice.revision };
}

/** `GET /control/logs` — the capture browser (W04.1). */
export async function getLogs(token: string, includeSessions: boolean, signal?: AbortSignal) {
  const path = `/control/logs${queryString({ include_sessions: includeSessions })}`;
  const body = await controlJson<LogsResponse>(path, token, { signal });
  return requireFields(path, body, ["logs"]);
}

/** `GET /control/sessions/{id}/frame` — one log as a wide frame (W04.3). */
export function getFrame(
  token: string,
  sessionId: string,
  params: { specs: string[]; grid: string; regime: Regime; offset: number },
  signal?: AbortSignal,
) {
  return controlJson<FrameResponse>(
    `/control/sessions/${encodeURIComponent(sessionId)}/frame${queryString({
      specs: params.specs.join(","),
      grid: params.grid,
      regime: params.regime,
      offset: params.offset,
    })}`,
    token,
    { signal },
  );
}

export function getDeliveryError(
  token: string,
  choice: SessionChoice,
  measured: string,
  minLoad: number | null,
  signal?: AbortSignal,
) {
  return controlJson<DeliveryErrorResponse>(
    `/analysis/delivery-error${queryString({ ...choiceParams(choice), measured, min_load: minLoad })}`,
    token,
    { signal },
  );
}

export function getTrimSurface(token: string, choice: SessionChoice, signal?: AbortSignal) {
  return controlJson<TrimSurfaceResponse>(
    `/analysis/trim-surface${queryString(choiceParams(choice))}`,
    token,
    { signal },
  );
}

export function getTiming(token: string, choice: SessionChoice, signal?: AbortSignal) {
  return controlJson<TimingResponse>(
    `/analysis/timing${queryString(choiceParams(choice))}`,
    token,
    {
      signal,
    },
  );
}

export function getPullComparison(
  token: string,
  revisionA: string,
  revisionB: string,
  floorChannel: string | null,
  signal?: AbortSignal,
) {
  return controlJson<PullComparisonResponse>(
    `/analysis/pull-comparison${queryString({
      revision_a: revisionA,
      revision_b: revisionB,
      floor_channel: floorChannel,
    })}`,
    token,
    { signal },
  );
}

/** `GET /analysis/dyno` — wheel power and torque per session and gear (H07.9).
 *  `request` is what the operator states about the runs; nothing in it is
 *  defaulted, and a run missing any of it is refused by name. */
export function getDyno(
  token: string,
  choice: SessionChoice,
  request: DynoRequest,
  signal?: AbortSignal,
) {
  return controlJson<DynoResponse>(
    `/analysis/dyno${queryString({
      ...choiceParams(choice),
      road: request.road,
      payload_kg: request.payload_kg,
      induction: request.induction,
      ambient_temp_c: request.ambient_temp_c,
      allow_single_direction: request.allow_single_direction || null,
      tire_pressure_front_kpa: request.tire_pressure_front_kpa,
      tire_pressure_rear_kpa: request.tire_pressure_rear_kpa,
    })}`,
    token,
    { signal },
  );
}

/** `GET /control/analysis/charge-air` — boost and charge temperature per named
 *  session (M02.5). The route takes sessions by name only, one `session` each;
 *  `minThrottle` 0 keeps every point. */
export async function getChargeAir(
  token: string,
  sessions: readonly string[],
  minThrottle: number,
  signal?: AbortSignal,
) {
  const params = new URLSearchParams(sessions.map((session) => ["session", session]));
  params.set("min_throttle", String(minThrottle));
  const path = `/control/analysis/charge-air?${params.toString()}`;
  const body = await controlJson<ChargeAirResponse>(path, token, { signal });
  return requireFields(path, body, ["scale", "sessions"]);
}

const CHARGE_AIR_SCALE = "/control/charge-air/scale";

async function chargeAirScale(token: string, init: RequestInit) {
  const body = await controlJson<ChargeAirScaleResponse>(CHARGE_AIR_SCALE, token, init);
  return requireFields(CHARGE_AIR_SCALE, body, ["scale", "profile_scale"]);
}

/** `GET /control/charge-air/scale` — the sensor scale in use. A profile with
 *  no charge-air sensor is a 404 whose reason says so. */
export function getChargeAirScale(token: string, signal?: AbortSignal) {
  return chargeAirScale(token, { signal });
}

/** `PUT /control/charge-air/scale` — save the operator's scale over the
 *  built-in one. */
export function putChargeAirScale(token: string, request: ChargeAirScaleRequest) {
  return chargeAirScale(token, { method: "PUT", body: jsonBody(request) });
}

/** `DELETE /control/charge-air/scale` — back to the profile's scale. */
export function deleteChargeAirScale(token: string) {
  return chargeAirScale(token, { method: "DELETE" });
}

/** `GET /control/calibration` — running revision and flash history. */
export async function getCalibration(token: string, signal?: AbortSignal) {
  const body = await controlJson<CalibrationResponse>("/control/calibration", token, { signal });
  return requireFields("/control/calibration", body, ["history"]);
}

/** `POST /control/calibration` — record a flash in the registry. */
export function recordFlash(token: string, flash: FlashRecordRequest) {
  return controlJson<unknown>("/control/calibration", token, {
    method: "POST",
    body: jsonBody(flash),
  });
}

/** `GET /control/memory-channels` — RAM channels and their evidence state. */
export async function getMemoryChannels(token: string, signal?: AbortSignal) {
  const path = "/control/memory-channels";
  const body = await controlJson<MemoryChannelsResponse>(path, token, { signal });
  return requireFields(path, body, ["channels"]);
}

/** `POST /control/memory-channels/verify` — re-read and check each address. */
export function verifyMemoryChannels(token: string, request: VerifyMemoryRequest) {
  return controlJson<VerifyMemoryResponse>("/control/memory-channels/verify", token, {
    method: "POST",
    body: jsonBody(request),
  });
}

/** `GET /control/sessions/{id}/cell-residency` — which cells a log visited (W05.6). */
export function getCellResidency(
  token: string,
  sessionId: string,
  table: string,
  signal?: AbortSignal,
) {
  return controlJson<CellResidency>(
    `/control/sessions/${encodeURIComponent(sessionId)}/cell-residency${queryString({ table })}`,
    token,
    { signal },
  );
}

// ROM library (W08.3–W08.5) and ECU backup (W08.7). Shapes: types/romLibrary.

function librarySha(sha: string) {
  return `/control/rom/library/${encodeURIComponent(sha)}`;
}

/** `GET /control/rom/library` — stored images, newest first. */
export function getRomLibrary(token: string, signal?: AbortSignal) {
  return controlJson<RomLibraryResponse>("/control/rom/library", token, { signal });
}

/** `POST /control/rom/library` — store a plain image or an `.OsirisROM`. The
 *  server detects the format and refuses anything else by name. */
export function uploadRomImage(token: string, file: File, signal?: AbortSignal) {
  return controlJson<RomUploadResponse>(
    `/control/rom/library${queryString({ filename: file.name })}`,
    token,
    {
      method: "POST",
      headers: { "Content-Type": "application/octet-stream" },
      body: file,
      signal,
    },
  );
}

/** `GET /control/rom/library/{sha}` — identity, block statistics, map. */
export function getRomDescription(token: string, sha: string, signal?: AbortSignal) {
  return controlJson<RomDescription>(librarySha(sha), token, { signal });
}

/** `GET /control/rom/library/{sha}/tables` — every table, every slot. */
export function getRomTables(token: string, sha: string, signal?: AbortSignal) {
  return controlJson<RomTablesResponse>(`${librarySha(sha)}/tables`, token, { signal });
}

/** `GET /control/rom/library/{sha}/trace` — the live overlay's inputs for one
 *  image: the vehicle's trace definitions, live providers, and whether this is
 *  the revision running now. A vehicle without a viewer definition is a 409. */
export function getRomTrace(token: string, sha: string, signal?: AbortSignal) {
  return controlJson<RomTraceContext>(`${librarySha(sha)}/trace`, token, { signal });
}

/** `POST /control/rom/library/{sha}/edits/preview` — the edits applied to the
 *  image in memory (W09). Answers the spec, its YAML, the candidate's hash
 *  and the edited tables; never the candidate's bytes. A refusal is a 400
 *  `{error: "edit_refused", reason, message}`. */
export async function previewRomEdits(
  token: string,
  sha: string,
  request: RomEditPreviewRequest,
  signal?: AbortSignal,
) {
  const path = `${librarySha(sha)}/edits/preview`;
  const body = await controlJson<RomEditPreview>(path, token, {
    method: "POST",
    body: jsonBody(request),
    signal,
  });
  // `spec_yaml` and `levers` may be null (an unverified table, a vehicle with
  // no simulator), so they are not required; `export` says why the first is.
  return requireFields(path, body, ["provenance", "tables", "sim_base", "export"]);
}

/** `POST /control/rom/library/{sha}/edits/export` — the edits applied with the
 *  checksum words rewritten, stored as a new library entry (downloaded through
 *  `downloadRomImage`). A refusal is a 400 `{error: "export_refused", reason,
 *  message}`: `calibration_not_mapped`, `parent_checksum_failed`,
 *  `table_not_verified`, or any of the preview's. */
export async function exportRomEdits(token: string, sha: string, request: RomEditPreviewRequest) {
  const path = `${librarySha(sha)}/edits/export`;
  const body = await controlJson<RomEditExportResponse>(path, token, {
    method: "POST",
    body: jsonBody(request),
  });
  return requireFields(path, body, ["entry", "created", "provenance"]);
}

/** CANary's own ROM with this tune's tables, stored in the library. */
export async function makeCanaryRom(token: string, sha: string) {
  const path = `${librarySha(sha)}/canary-rom`;
  const body = await controlJson<RomUploadResponse>(path, token, { method: "POST" });
  return requireFields(path, body, ["sha256", "revision_match"]);
}

/** `POST /control/rom/library/{sha}/simulate` — the edits run against the base
 *  over a stated grid, as one bounded off-loop job (W09). Every request field
 *  is required. A refusal is a 400 `sim_refused`, a recording capture a 409
 *  `analysis_deferred`, another analysis a 409 `analysis_busy`, a child that
 *  died or timed out a 503 `analysis_unavailable`. Can take minutes, so the
 *  caller owns the `signal`. The run is saved on the daemon (W09.7); `naming`
 *  is its optional label and note, kept beside the run, not part of the request. */
export async function simulateRomEdits(
  token: string,
  sha: string,
  request: RomSimRequest,
  signal?: AbortSignal,
  naming?: Partial<RomSimRunNaming>,
) {
  const path = `${librarySha(sha)}/simulate${queryString({
    run_label: naming?.label?.trim(),
    run_note: naming?.note?.trim(),
  })}`;
  const body = await controlJson<RomSimResult>(path, token, {
    method: "POST",
    body: jsonBody(request),
    signal,
  });
  return requireFields(path, body, ["cells", "caveats", "provenance", "design"]);
}

/** `GET /control/rom/sim/runs?sha=` — the saved simulation runs of base image
 *  `sha`, newest first by created time, with the vehicle's current contract sha
 *  to compare each run's with (W09.7). */
export async function getRomSimRuns(token: string, sha: string, signal?: AbortSignal) {
  const path = `/control/rom/sim/runs${queryString({ sha })}`;
  const body = await controlJson<RomSimRunList>(path, token, { signal });
  return requireFields(path, body, ["runs", "unreadable"]);
}

/** `GET /control/rom/sim/runs/{run_id}` — one saved run, its stored response
 *  included: no recompute. */
export async function getRomSimRun(token: string, runId: string, signal?: AbortSignal) {
  const path = `/control/rom/sim/runs/${encodeURIComponent(runId)}`;
  const body = await controlJson<RomSimRun>(path, token, { signal });
  return requireFields(path, body, ["run_id", "status", "request", "response"]);
}

/** `POST /control/rom/sim/runs/{run_id}/annotation` — the run's label and note,
 *  replaced as a pair (blank clears). The only part of a saved run that changes. */
export function setRomSimRunAnnotation(
  token: string,
  runId: string,
  annotation: { label: string | null; note: string | null },
) {
  return controlJson<{ run_id: string; annotation: RomSimRunAnnotation }>(
    `/control/rom/sim/runs/${encodeURIComponent(runId)}/annotation`,
    token,
    { method: "POST", body: jsonBody(annotation) },
  );
}

/** `GET /control/rom/editor/typical-values?sha=` — the declared typical values
 *  of the vehicle whose map reads image `sha` (the one its simulation runs on),
 *  for the Simulate form's stated environment and learned state, each with its
 *  source (W09.11). Fills nothing by itself. A vehicle that declares none is a
 *  409 `typical_values_undeclared`, a broken file a 409
 *  `typical_values_invalid`. */
export async function getRomTypicalValues(token: string, sha: string, signal?: AbortSignal) {
  const path = `/control/rom/editor/typical-values${queryString({ sha })}`;
  const body = await controlJson<RomTypicalValues>(path, token, { signal });
  return requireFields(path, body, ["profile", "file_sha256", "values", "left_empty"]);
}

/** `PATCH /control/rom/library/{sha}` — the label is the only mutable field;
 *  null clears it. */
export function renameRomImage(token: string, sha: string, label: string | null) {
  return controlJson<RomLibraryEntry>(librarySha(sha), token, {
    method: "PATCH",
    body: jsonBody({ label }),
  });
}

/** `DELETE /control/rom/library/{sha}`. */
export function deleteRomImage(token: string, sha: string) {
  return controlJson<unknown>(librarySha(sha), token, { method: "DELETE" });
}

/** `GET /control/rom/library/{sha}/download` — the plain image. */
export function downloadRomImage(token: string, sha: string) {
  return controlBlob(`${librarySha(sha)}/download`, token, {
    headers: { Accept: "application/octet-stream" },
  });
}

/** `GET /control/rom/compare?a=&b=` — changed ranges from `a` to `b`. */
export function compareRomImages(token: string, a: string, b: string, signal?: AbortSignal) {
  return controlJson<RomCompareResponse>(`/control/rom/compare${queryString({ a, b })}`, token, {
    signal,
  });
}

/** `GET /control/rom/backup` — the ECU backup job's state. */
export function getRomBackup(token: string, signal?: AbortSignal) {
  return controlJson<RomBackupState>("/control/rom/backup", token, { signal });
}

/** `POST /control/rom/backup` — start reading the ECU's flash. */
export function startRomBackup(token: string) {
  return controlJson<RomBackupState>("/control/rom/backup", token, {
    method: "POST",
    body: jsonBody({}),
  });
}

/** `POST /control/rom/backup/cancel`. */
export function cancelRomBackup(token: string) {
  return controlJson<RomBackupState>("/control/rom/backup/cancel", token, {
    method: "POST",
    body: jsonBody({}),
  });
}
