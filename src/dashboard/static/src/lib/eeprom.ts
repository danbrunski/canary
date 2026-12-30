// The ECM's EEPROM in plain words (W14), for the ROM Library: why a read can't start, what a
// check found, what a record holds, and the copy saved ahead of a ROM backup.

import { getEeprom, startEepromRead } from "../api/eeprom";
import { getRomBackup } from "../api/workbench";
import type { StatusResponse } from "../types";
import type {
  EepromCheck,
  EepromDecoded,
  EepromPrecondition,
  EepromRecord,
  EepromValues,
} from "../types/eeprom";
import { sentence } from "./ramTables";
import { VEHICLE_FIX, refusalText } from "./romLibrary";

const REFUSALS: Record<string, string> = {
  obd_source: "CANary is using the ELM327 adapter, which can't be paused for the read.",
  engine_watch:
    "CANary can't see the engine speed right now, so it would not notice the engine starting.",
  passive: "Passive mode is on. Turn it off first.",
  foreign_tester:
    "Another scan tool is using the ECM, or was a moment ago. Disconnect it and wait two minutes.",
  ecm_session:
    "CANary is busy with the ECM, for example with a ROM backup or a flash. Wait for it to end.",
  capture: "A capture is recording. Stop it first.",
};

/** One thing in the way of a read, in plain words. */
function plainRefusal(check: EepromPrecondition, status: StatusResponse | null): string {
  if (check.id === "vehicle_state") {
    const state = status?.vehicle_state?.state;
    return (state && VEHICLE_FIX[state]) || "Turn the key to on, with the engine off.";
  }
  // A recipe that is there and broken says what is wrong with it.
  if (check.id === "recipe" && check.detail.startsWith("CANary does not know"))
    return "CANary does not know how to read this vehicle's EEPROM.";
  return REFUSALS[check.id] ?? sentence(check.detail);
}

/** Everything in the way of a read now; empty when one can start. */
export function eepromRefusals(
  checks: EepromPrecondition[] | null | undefined,
  status: StatusResponse | null,
): string[] {
  return (checks ?? []).filter((check) => !check.ok).map((check) => plainRefusal(check, status));
}

export const PHASE_TEXT: Record<string, string> = {
  starting: "Starting",
  reading: "Reading",
  "reading again": "Reading a second time to check",
  checking: "Checking",
  storing: "Saving the copy",
};

const CHECKS: Record<string, Record<EepromCheck["status"], string>> = {
  stored_twice: {
    pass: "Values the ECM stores twice agree.",
    fail: "Values the ECM stores twice do not agree.",
    not_asked: "Values the ECM stores twice were not compared.",
  },
  monitor_counters: {
    pass: "The counters match what the ECM reports.",
    fail: "The counters do not match what the ECM reports.",
    not_asked: "The counters were not checked against what the ECM reports.",
  },
  vin: {
    pass: "The VIN inside matches the one the ECM reports.",
    fail: "The VIN inside does not match the one the ECM reports.",
    not_asked: "The VIN inside was not checked against the one the ECM reports.",
  },
};

export function checkText(check: EepromCheck): string {
  return CHECKS[check.id]?.[check.status] ?? sentence(check.detail);
}

/** A record stored a second time, or as its complement: of no interest by itself. */
export function isSecondCopy(record: EepromRecord): boolean {
  return record.name?.includes("every bit flipped") ?? false;
}

export function recordName(record: EepromRecord): string {
  if (record.name === null) return `Record ${record.records}`;
  return record.name.replace(/ \(0x[0-9A-Fa-f]+\)/, "");
}

const number = (value: number) => value.toLocaleString("en-US", { maximumFractionDigits: 2 });
const hex = (word: number) => `0x${word.toString(16).toUpperCase().padStart(4, "0")}`;

/** What a record holds, as text; null for a private one, whose value is never sent. */
export function recordValue(record: EepromRecord, values: EepromValues): string | null {
  const { raw, value, fields } = values;
  if (record.private || raw === null) return null;
  if (fields.length > 0)
    return fields
      .map((field) => {
        const unit = field.unit ? ` ${field.unit}` : "";
        return `${field.name}: ${field.values.map(number).join(", ")}${unit}`;
      })
      .join("; ");
  // Bits, not a quantity: shown as the word itself.
  const bits = record.name === null || record.group === "fault_recording" || isSecondCopy(record);
  if (value === null || bits) return raw.map(hex).join(" ");
  return record.unit ? `${number(value)} ${record.unit}` : number(value);
}

const MONITORS: [label: string, ran: string, could: string][] = [
  ["Catalytic converter, bank 1", "CATCOMP1", "CATCOND1"],
  ["Catalytic converter, bank 2", "CATCOMP2", "CATCOND2"],
  ["Oxygen sensors, bank 1", "O2SCOMP1", "O2SCOND1"],
  ["Oxygen sensors, bank 2", "O2SCOMP2", "O2SCOND2"],
  ["EGR or valve timing", "EGRCOMP", "EGRCOND"],
  ["Secondary air", "AIRCOMP", "AIRCOND"],
  ["Fuel vapor (EVAP)", "EVAPCOMP", "EVAPCOND"],
];

/** The counters the ECM's own answer identified. Which record holds which is not known, so a
 *  counter has a value only when the copy's check found the ECM's number among the records.
 *  A counter at 0 is never found. */
export function namedCounters(decoded: EepromDecoded) {
  const found = decoded.copy.checks.find((check) => check.id === "monitor_counters")?.found ?? {};
  const valueOf = (counter: string): number | null => {
    const at = found[counter]?.[0];
    return decoded.records.find((row) => row.records === at)?.raw?.[0] ?? null;
  };
  return {
    ignitionCycles: valueOf("IGNCNTR"),
    conditionsMet: valueOf("OBDCOND"),
    monitors: MONITORS.map(([label, ran, could]) => ({
      label,
      ran: valueOf(ran),
      could: valueOf(could),
    })).filter((monitor) => monitor.ran !== null || monitor.could !== null),
  };
}

/** How often the EEPROM read, about 7 seconds long, and then the backup's readiness are
 *  looked for, and how many times before giving up. */
const WAIT_MS = 500;
const WAIT_TRIES = 60;
const pause = () => new Promise((resolve) => setTimeout(resolve, WAIT_MS));

/** How saving a copy ahead of a ROM backup ended. */
export type SavedCopy = { saved: true } | { saved: false; why: string };

/** Read the EEPROM and wait for the result. Never throws: a backup goes ahead without a copy. */
async function readCopy(token: string): Promise<SavedCopy & { read: boolean }> {
  let read = false;
  try {
    let job = (await getEeprom(token)).read;
    const recipe = job?.preconditions?.find((check) => check.id === "recipe");
    if (recipe && !recipe.ok) return { saved: false, why: plainRefusal(recipe, null), read };
    if (job?.state !== "running") job = await startEepromRead(token);
    read = true;
    for (let tries = 0; job?.state === "running" && tries < WAIT_TRIES; tries += 1) {
      await pause();
      job = (await getEeprom(token)).read;
    }
    if (job?.state === "done") return { saved: true, read };
    if (job?.state === "running") return { saved: false, why: "The read did not end.", read };
    return { saved: false, why: sentence(job?.reason ?? "The read failed."), read };
  } catch (err) {
    return { saved: false, why: sentence(refusalText(err)), read };
  }
}

/** Polling starts again after an EEPROM read, and until it has the daemon can't see the key
 *  and engine. Wait for that, so the backup that follows is not refused for it. */
async function backupReady(token: string): Promise<void> {
  try {
    for (let tries = 0; tries < WAIT_TRIES; tries += 1) {
      if ((await getRomBackup(token)).can_start !== false) return;
      await pause();
    }
  } catch {
    // The start that follows says what is wrong.
  }
}

/** The copy a ROM backup saves first (W14.B1): read, then leave the ECM ready for the backup. */
export async function saveCopyBeforeBackup(token: string): Promise<SavedCopy> {
  const { read, ...result } = await readCopy(token);
  if (read) await backupReady(token);
  return result;
}
