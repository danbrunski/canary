// Which stored tune the ECM runs, and what a flash of one is called (W13).

import type { StatusResponse } from "../types";
import type { RamTablesReload, RamTablesState } from "../types/ramTables";
import type { RomLibraryEntry } from "../types/romLibrary";
import { sentence } from "./ramTables";
import { entryTitle } from "./romLibrary";

const bySha = (entries: RomLibraryEntry[], sha: string | null | undefined) =>
  entries.find((entry) => entry.sha256 === sha);

/** The flashed tune: the image the ECM's own tables agree with, or else the one the tune
 *  history names for it. */
export function flashedTune(
  entries: RomLibraryEntry[],
  state: RamTablesState | null,
  status: StatusResponse | null,
): RomLibraryEntry | undefined {
  if (state?.tables) return bySha(entries, state.tables.flashed_image_sha256);
  const revision = status?.registry_revision;
  if (!revision || status.calibration_matches_registry === false) return undefined;
  return entries.find(
    ({ revision_match: match }) => match.status === "matched" && match.revision === revision,
  );
}

/** The temporary tune: what runs in place of the flashed one, or what was meant to. */
export function temporaryTune(state: RamTablesState | null): {
  loaded: boolean;
  image_sha256: string | null;
} | null {
  if (state?.tables && !state.tables.runs_flashed_table) {
    return { loaded: true, image_sha256: state.tables.image_sha256 };
  }
  const approved = state?.reload?.approved_image_sha256;
  return approved ? { loaded: false, image_sha256: approved } : null;
}

export function afterRestart(reload: RamTablesReload | null): string {
  return reload?.status === "loaded"
    ? "If the ECM restarts, CANary loads it again until the vehicle first moves."
    : "An ECM restart ends it.";
}

export function notLoaded(reload: RamTablesReload | null): string {
  return reload?.status === "ecm_off"
    ? "The ECM is off. CANary loads it again when the ECM starts."
    : `Not on the ECM now. ${sentence(reload?.detail ?? "")}`;
}

/** The name a flash gets in the tune history, which holds each name once. */
export function flashName(
  entry: RomLibraryEntry,
  entries: RomLibraryEntry[],
  now: Date = new Date(),
): string {
  const title = entryTitle(entry).replace(/\.(bin|osirisrom)$/i, "");
  const taken = entries.some(({ revision_match: match }) => match.revision === title);
  return taken ? `${title} (${now.toISOString().slice(0, 16).replace("T", " ")})` : title;
}
