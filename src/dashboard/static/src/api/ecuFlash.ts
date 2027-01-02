// Writing the ECM's flash (`src/dashboard/routes/ecu_flash.py`, docs/headless-api.md).

import type { EcuFlashRequest, EcuFlashState } from "../types/ecuFlash";
import { controlJson, jsonBody } from "./core";

const PATH = "/control/ecu/flash";

/** The current or last flash, and what one started now would be refused for. */
export async function getEcuFlash(token: string, signal?: AbortSignal): Promise<EcuFlashState> {
  const body = await controlJson<Partial<EcuFlashState>>(PATH, token, { signal });
  return {
    status: body.status ?? "unavailable",
    detail: body.detail ?? "",
    image_sha256: body.image_sha256 ?? null,
    rehearsal: body.rehearsal ?? false,
    preconditions: body.preconditions ?? [],
    repair_owed: body.repair_owed ?? null,
    key_off_owed: body.key_off_owed ?? null,
    eeprom_copy: body.eeprom_copy ?? null,
  };
}

/** Start one flash. Only ever behind the operator's own confirmation. */
export function startEcuFlash(token: string, request: EcuFlashRequest) {
  return controlJson<unknown>(PATH, token, { method: "POST", body: jsonBody(request) });
}
