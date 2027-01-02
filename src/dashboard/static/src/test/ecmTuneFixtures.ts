// The bench ECM's state for the ROM Editor's workflow (W13): what it runs, and
// `/control/ecu/flash` with nothing in the way of a flash.

import type { EcuFlashState } from "../types/ecuFlash";
import type { RomLibraryEntry } from "../types/romLibrary";
import { ENTRY_K106, ENTRY_TUNED, ENTRY_UNRECORDED } from "./romLibraryFixtures";

/** CANary's own ROM: the flashed tune, and one made from it. */
export const FLASHED_TUNE: RomLibraryEntry = {
  ...ENTRY_K106,
  label: "Flashed tune A",
  calibration_id: "1ZS44ACAN01",
  canary_rom: true,
};
export const TRIED_TUNE: RomLibraryEntry = {
  ...ENTRY_TUNED,
  label: "Two richer",
  calibration_id: "1ZS44ACAN01",
  canary_rom: true,
  revision_match: { revision: null, status: "unrecognised" },
};
/** CANary's own ROM, from another version of CANary. */
export const OLDER_ROM: RomLibraryEntry = {
  ...FLASHED_TUNE,
  other_receiver: true,
  revision_match: { revision: "ZS44A-20261229-1", status: "matched" },
};

/** A tune for UpRev's program, the way the truck starts out. */
export const OTHER_PROGRAM: RomLibraryEntry = {
  ...ENTRY_UNRECORDED,
  label: "Truck tune",
  canary_rom: false,
  revision_match: { revision: "ZS44A-20261229-1", status: "matched" },
};

export function flashState(overrides: Partial<EcuFlashState> = {}): EcuFlashState {
  return {
    status: "idle",
    detail: "no flash has run",
    image_sha256: null,
    rehearsal: false,
    preconditions: [
      { id: "vehicle_state", ok: true, detail: "ignition_only (key on, engine off)" },
    ],
    repair_owed: null,
    key_off_owed: null,
    eeprom_copy: true,
    ...overrides,
  };
}
