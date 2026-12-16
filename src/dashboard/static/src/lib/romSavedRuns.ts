/** Saved simulation runs (W09.7): what the Saved runs list and a re-opened run
 *  say about themselves. Pure; nothing here fetches or recomputes. */
import type { RomEdit, RomSimRun, RomSimRunRow, SimRunContext } from "../types/romEditor";
import type { RomTableValues } from "../types/romLibrary";
import { editsTouchWotColumn, suggestEdges } from "./romSim";
import { fineReference } from "./romSimSize";

/** One stored edit as a line: the table, what it selects and what it does. The
 *  request keeps `scale` / `set_raw` / `add_raw` raw, so this prints them raw. */
export function describeSavedEdit(edit: RomEdit): string {
  const slot = edit.slot === null || edit.slot === undefined ? "" : ` slot ${edit.slot}`;
  let selects = "";
  if (edit.all) selects = "all cells";
  else if (edit.cells) selects = `${edit.cells.length} cell${edit.cells.length === 1 ? "" : "s"}`;
  else if (edit.region) {
    const { rpm, load, units } = edit.region;
    const parts = [
      rpm ? `rpm ${rpm[0]}-${rpm[1]} ${units.rpm ?? ""}`.trim() : null,
      load ? `load ${load[0]}-${load[1]} ${units.load ?? ""}`.trim() : null,
    ].filter((part) => part !== null);
    selects = `region ${parts.join(", ")}`;
  }
  let does = "";
  if (edit.set_raw !== undefined) does = `set raw to ${edit.set_raw}`;
  else if (edit.add_raw !== undefined) does = `add ${edit.add_raw} raw`;
  else if (edit.scale !== undefined)
    does = `scale x${edit.scale} (${edit.rounding ?? "rounding unstated"})`;
  return `${edit.table}${slot}: ${selects}${does ? `, ${does}` : ""}`;
}

/** A saved run's context, as `SimResults` reads it, from what the run stored.
 *  The request and the base's revision are the run's own; `elapsedS` was never
 *  stored, so it is null, not a guess. The edits are the stored edit objects
 *  described by `describeSavedEdit`: the page's own phrasing of a pending edit
 *  (`summary`, `chain`) was never part of the request. */
export function savedRunContext(
  run: Extract<RomSimRun, { status: "ok" }>,
  baseLabel: string,
  baseTables: RomTableValues[],
): SimRunContext {
  return {
    request: run.request,
    edits: run.request.edits.map((edit) => ({
      tableName: edit.table,
      summary: describeSavedEdit(edit),
      chain: null,
    })),
    base: {
      sha256: run.base_sha256,
      label: baseLabel,
      revision: run.revision_match.revision ?? null,
    },
    wotColumnEdited: editsTouchWotColumn(run.request.edits, baseTables),
    elapsedS: null,
    fineReference: fineReference(suggestEdges(baseTables)),
  };
}

/** Whether a run was made under another simulator contract than today's: a
 *  plain note, never a reason to hide the run. `null` when the two are the
 *  same or cannot be compared (a refused run stored none; the current one may
 *  be unknown), with the reason it could not be compared. */
export function contractNote(
  runContract: string | null,
  currentContract: string | null,
): { differs: boolean; text: string } | null {
  if (runContract === null) return null;
  if (currentContract === null) {
    return {
      differs: false,
      text: "The vehicle's current simulator contract could not be read, so this run's cannot be compared with it.",
    };
  }
  if (runContract === currentContract) return null;
  return {
    differs: true,
    text: `Made under simulator contract ${runContract.slice(0, 12)}; the vehicle's contract now is ${currentContract.slice(0, 12)}. The numbers below are what the simulator said then.`,
  };
}

/** The status column: `ok`, or `refused` / `failed` with the reason. */
export function runStatusText(row: Pick<RomSimRunRow, "status" | "reason">): string {
  return row.reason ? `${row.status}: ${row.reason}` : row.status;
}
