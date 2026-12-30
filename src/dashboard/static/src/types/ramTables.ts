// The tuning tables the ECM runs from RAM (W11.C6, W12): the shapes of
// `/control/ecu/ram-tables`, built by `src/control/ram_table_job.py`.

import type { RamTableNews } from "./live";

/** One cell the ECM runs with a value other than the flashed one. */
export interface RamLiveCell {
  /** The map's table id (`fuel_targets`). */
  table: string;
  row: number;
  col: number;
  /** Raw counts. */
  flashed: number;
  live: number;
  /** In `unit`; null for a table whose decode is not known. */
  flashed_value: number | null;
  live_value: number | null;
  unit: string | null;
}

/** One cell a preview would change. */
export interface RamPlannedCell {
  table: string;
  row: number;
  col: number;
  flashed: number;
  live: number;
  target: number;
  live_value: number | null;
  target_value: number | null;
  unit: string | null;
}

/** What the ECM was last read to hold. */
export interface RamTablesRead {
  read_at: string;
  live_id: string;
  flashed_id: string;
  runs_flashed_table: boolean;
  restart_reloads_flashed: boolean;
  /** The library image last sent as the live tables; null when CANary did not send them. */
  image_sha256: string | null;
  /** The library image the flashed tables are from; null when none is known to be. */
  flashed_image_sha256: string | null;
  changes: RamLiveCell[];
  /** Why `changes` could not be worked out, when it could not. */
  not_understood: string | null;
}

export interface RamTablesResult {
  operation: "read" | "apply" | "reload";
  /** `unknown`: what the ECM holds could not be confirmed. */
  outcome: "read" | "applied" | "restored" | "unknown" | "refused" | "failed";
  detail: string;
  started_at: string;
  finished_at: string;
  warnings?: string[];
}

/** Loading the approved change again after an ECM restart. */
export interface RamTablesReload {
  status: RamTableNews["status"];
  detail: string;
  approved_table_id: string | null;
  approved_image_sha256: string | null;
  approved_at: string | null;
}

/** `GET /control/ecu/ram-tables`. */
export interface RamTablesState {
  running: RamTablesResult["operation"] | null;
  /** Null until read, and again whenever the ECM stops or a change is running. */
  tables: RamTablesRead | null;
  last: RamTablesResult | null;
  /** Whether the ECM runs CANary's own ROM, the only one that takes a tune without a
   *  flash; null until it has said what it runs. */
  canary_rom: boolean | null;
  /** The ECM runs CANary's ROM from another version of CANary: no tune can be tried on it
   *  until the ROM is made again and flashed. */
  other_receiver: boolean;
  /** Null where nothing watches for an ECM restart. */
  reload: RamTablesReload | null;
}

/** `POST /control/ecu/ram-tables/preview`: sends nothing to the ECM. */
export interface RamTablesPreview {
  /** What the ECM ran when this was worked out. */
  live_id: string;
  /** Restated by the change, so what was looked at is what is sent. */
  target_id: string;
  /** Null: the flashed tables. */
  image_sha256: string | null;
  restores_flashed: boolean;
  cells: number;
  cells_by_table: Record<string, number>;
  changes: RamPlannedCell[];
  warnings: string[];
}
