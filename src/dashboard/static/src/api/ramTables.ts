// The tuning tables the ECM runs from RAM (`src/dashboard/routes/ram_tables.py`,
// docs/headless-api.md). Every write is volatile: an ECM restart undoes it.

import type { RamTablesPreview, RamTablesState } from "../types/ramTables";
import { controlJson, jsonBody, requireFields } from "./core";

const PATH = "/control/ecu/ram-tables";

/** What the ECM was last read to run, and how the last operation ended. Every field may be
 *  null, so one a daemon does not send reads as null too. */
export async function getRamTables(token: string, signal?: AbortSignal): Promise<RamTablesState> {
  const body = await controlJson<Partial<RamTablesState>>(PATH, token, { signal });
  return {
    running: body.running ?? null,
    tables: body.tables ?? null,
    last: body.last ?? null,
    canary_rom: body.canary_rom ?? null,
    other_receiver: body.other_receiver ?? false,
    reload: body.reload ?? null,
  };
}

/** Start asking the ECM what it runs. Writes nothing. */
export function readRamTables(token: string) {
  return controlJson<RamTablesState>(`${PATH}/read`, token, { method: "POST" });
}

/** What sending a library image's tables would change; `null` is the flashed ones. */
export async function previewRamTables(token: string, imageSha256: string | null) {
  const path = `${PATH}/preview`;
  const body = await controlJson<RamTablesPreview>(path, token, {
    method: "POST",
    body: jsonBody({ image_sha256: imageSha256 }),
  });
  return requireFields(path, body, ["live_id", "target_id", "cells_by_table", "changes"]);
}

/** Start the change `preview` showed. */
export function applyRamTables(token: string, preview: RamTablesPreview) {
  return controlJson<RamTablesState>(PATH, token, {
    method: "POST",
    body: jsonBody({ image_sha256: preview.image_sha256, confirm_target_id: preview.target_id }),
  });
}

/** Stop loading the approved tables again after an ECM restart. Sends nothing to the ECM. */
export function stopReloadingRamTables(token: string) {
  return controlJson<RamTablesState>(`${PATH}/stop-reloading`, token, { method: "POST" });
}
