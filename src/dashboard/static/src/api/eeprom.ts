// Reading the ECM's EEPROM (`src/dashboard/routes/eeprom.py`, docs/headless-api.md). There is
// no call here that changes it: the daemon has none.

import type { EepromComparison, EepromDecoded, EepromOverview, EepromRead } from "../types/eeprom";
import { controlJson, jsonBody, queryString } from "./core";

const PATH = "/control/ecu/eeprom";

/** The read's state, whether one can start, and the kept copies. */
export async function getEeprom(token: string, signal?: AbortSignal): Promise<EepromOverview> {
  const body = await controlJson<Partial<EepromOverview>>(PATH, token, { signal });
  return { read: body.read ?? null, copies: body.copies ?? [] };
}

/** Start a read; a 409 names what is in the way. */
export function startEepromRead(token: string) {
  return controlJson<EepromRead>(`${PATH}/read`, token, { method: "POST", body: jsonBody({}) });
}

export function getEepromCopy(token: string, id: string, signal?: AbortSignal) {
  return controlJson<EepromDecoded>(`${PATH}/${encodeURIComponent(id)}`, token, { signal });
}

export function compareEepromCopies(token: string, a: string, b: string, signal?: AbortSignal) {
  return controlJson<EepromComparison>(`${PATH}/compare${queryString({ a, b })}`, token, {
    signal,
  });
}
