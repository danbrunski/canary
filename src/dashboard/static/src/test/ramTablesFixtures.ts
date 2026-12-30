// `/control/ecu/ram-tables` as the daemon answered it on the bench ECM on 2026-12-29
// (W13): one fuel cell changed by a temporary tune.

import type { RamTablesPreview, RamTablesRead, RamTablesState } from "../types/ramTables";
import { SHA_K106, SHA_TUNED } from "./romLibraryFixtures";

export const FLASHED_READ: RamTablesRead = {
  read_at: "2026-12-30T04:19:21Z",
  live_id: "ram-23447a67e535",
  flashed_id: "ram-23447a67e535",
  runs_flashed_table: true,
  restart_reloads_flashed: true,
  image_sha256: null,
  flashed_image_sha256: SHA_K106,
  changes: [],
  not_understood: null,
};

export const CHANGED_READ: RamTablesRead = {
  ...FLASHED_READ,
  live_id: "ram-cfc63167c6f0",
  runs_flashed_table: false,
  image_sha256: SHA_TUNED,
  changes: [
    {
      table: "fuel_targets",
      row: 0,
      col: 5,
      flashed: 161,
      live: 163,
      flashed_value: 11.68695652173913,
      live_value: 11.543558282208588,
      unit: "AFR",
    },
  ],
};

export function ramState(overrides: Partial<RamTablesState> = {}): RamTablesState {
  return {
    running: null,
    tables: FLASHED_READ,
    last: null,
    canary_rom: true,
    other_receiver: false,
    reload: {
      status: "nothing_approved",
      detail: "after a restart the ECM stays on its flashed tables",
      approved_table_id: null,
      approved_image_sha256: null,
      approved_at: null,
    },
    ...overrides,
  };
}

/** The state after the change was loaded. */
export const LOADED_STATE = ramState({
  tables: CHANGED_READ,
  last: {
    operation: "apply",
    outcome: "applied",
    detail: "1 cells changed and every live table read back",
    started_at: "2026-12-30T04:19:23.4Z",
    finished_at: "2026-12-30T04:19:23.9Z",
  },
  reload: {
    status: "loaded",
    detail: "the ECM runs the approved tables",
    approved_table_id: "ram-cfc63167c6f0",
    approved_image_sha256: SHA_TUNED,
    approved_at: "2026-12-30T04:18:02Z",
  },
});

/** What previewing the tuned image answers while the ECM runs its flashed tables. */
export function ramPreview(overrides: Partial<RamTablesPreview> = {}): RamTablesPreview {
  return {
    live_id: FLASHED_READ.live_id,
    target_id: CHANGED_READ.live_id,
    image_sha256: SHA_TUNED,
    restores_flashed: false,
    cells: 1,
    cells_by_table: { fuel_targets: 1 },
    changes: [
      {
        table: "fuel_targets",
        row: 0,
        col: 5,
        flashed: 161,
        live: 161,
        target: 163,
        live_value: 11.68695652173913,
        target_value: 11.543558282208588,
        unit: "AFR",
      },
    ],
    warnings: [],
    ...overrides,
  };
}
