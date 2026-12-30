// What the ROM Editor says about a temporary tune: cells, results and refusals (W13).

import type { RamLiveCell, RamPlannedCell, RamTablesResult } from "../types/ramTables";
import type { RomTableAxis, RomTableValues } from "../types/romLibrary";
import type { NoticeState } from "../styles";
import { treeLabel } from "./romEditor";
import { axisBreakpoints, formatCell, refusalText } from "./romLibrary";

/** One changed cell as the page lists it. */
export interface CellRow {
  key: string;
  table: string;
  place: string;
  from: string;
  to: string;
}

/** `needs_a_flash: the image also changes…` without its code, as a sentence. */
export function sentence(text: string): string {
  const said = text.replace(/^[a-z_]+: /, "").trim();
  const whole = said.charAt(0).toUpperCase() + said.slice(1);
  return !whole || /[.!?]$/.test(whole) ? whole : `${whole}.`;
}

export function ramRefusal(err: unknown): string {
  return sentence(refusalText(err));
}

/** The copy of a table the ECM runs: the editor's slot, or the only one. */
export function findTable(tables: RomTableValues[], id: string): RomTableValues | undefined {
  return tables.find((it) => it.id === id && (it.slot === null || it.slot === it.sim_slot));
}

export function tableName(tables: RomTableValues[], id: string): string {
  const table = findTable(tables, id);
  return table ? treeLabel(table) : id;
}

function breakpoint(axis: RomTableAxis | null | undefined, index: number): string | null {
  if (!axis) return null;
  const { values, unit } = axisBreakpoints(axis);
  const value = values[index];
  return value == null ? null : `${formatCell(value)}${unit ? ` ${unit}` : ""}`;
}

/** `2,400 rpm × 4.20 ms`, or the row and column where an axis is not known. A table of
 *  one cell has no place to name. */
export function cellPlace(table: RomTableValues | undefined, row: number, col: number): string {
  if (table?.rows === 1 && table.cols === 1) return "—";
  const across = breakpoint(table?.axes.rows, row);
  const along = breakpoint(table?.axes.cols, col);
  return across && along ? `${across} × ${along}` : `row ${row + 1}, column ${col + 1}`;
}

function shown(value: number | null, raw: number, unit: string | null): string {
  return value === null
    ? `${formatCell(raw)} raw`
    : `${formatCell(value)}${unit ? ` ${unit}` : ""}`;
}

export function liveRows(cells: RamLiveCell[], tables: RomTableValues[]): CellRow[] {
  return cells.map((it) => ({
    ...placed(it, tables),
    from: shown(it.flashed_value, it.flashed, it.unit),
    to: shown(it.live_value, it.live, it.unit),
  }));
}

export function plannedRows(cells: RamPlannedCell[], tables: RomTableValues[]): CellRow[] {
  return cells.map((it) => ({
    ...placed(it, tables),
    from: shown(it.live_value, it.live, it.unit),
    to: shown(it.target_value, it.target, it.unit),
  }));
}

function placed(it: { table: string; row: number; col: number }, tables: RomTableValues[]) {
  const table = findTable(tables, it.table);
  return {
    key: `${it.table}:${it.row}:${it.col}`,
    table: table ? treeLabel(table) : it.table,
    place: cellPlace(table, it.row, it.col),
  };
}

export const countCells = (n: number) => `${n.toLocaleString()} ${n === 1 ? "cell" : "cells"}`;

/** How the last operation ended, or null when it only read. */
export function resultNotice(last: RamTablesResult | null): NoticeState | null {
  if (last === null) return null;
  const why = sentence(last.detail);
  switch (last.outcome) {
    case "read":
      return null;
    case "applied":
      return {
        kind: "ok",
        text:
          last.operation === "reload"
            ? "The ECM restarted, and CANary loaded your temporary tune again."
            : "Loaded, and read back from the ECM.",
      };
    case "restored":
      return { kind: "error", text: `Not loaded. The ECM runs what it ran before. ${why}` };
    case "unknown": // `detail` says not to drive, and how to get the flashed tables back
      return { kind: "error", text: `What the ECM runs is not known. ${why}` };
    case "failed":
      if (last.operation !== "read") {
        return {
          kind: "error",
          text: `The change did not finish. Ask the ECM what it runs before you drive. ${why}`,
        };
      }
  }
  return {
    kind: "error",
    text: `${last.operation === "read" ? "Not read." : "Not loaded."} ${why}`,
  };
}
