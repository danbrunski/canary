// The ECM's RAM tables (`src/dashboard/routes/ram_tables.py`, W11/W12). Only what
// CANary does after an ECM restart is read here; the change itself has no panel yet.

import { controlJson } from "./core";

/** `src/control/ram_table_keeper.py` `Status`. */
export type RamReloadStatus =
  "nothing_approved" | "loaded" | "ecm_off" | "waiting" | "not_reloaded" | "read_again";

export interface RamTableState {
  /** `null` on a daemon with no live vehicle source. */
  reload: { status: RamReloadStatus; detail: string; approved_table_id: string | null } | null;
}

export function getRamTables(token: string, signal?: AbortSignal): Promise<RamTableState> {
  return controlJson("/control/ecu/ram-tables", token, { signal });
}
