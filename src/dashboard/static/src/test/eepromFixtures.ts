// `/control/ecu/eeprom…` answers, as `src/dashboard/routes/eeprom.py` builds them. Every value
// here is made up.

import type {
  EepromComparison,
  EepromCopy,
  EepromDecoded,
  EepromOverview,
  EepromRead,
  EepromRow,
} from "../types/eeprom";

export const COPY_NEW: EepromCopy = {
  id: "20260102T120000Z",
  read_at: "2026-01-02T12:00:00Z",
  calibration_id: "TESTCAL2",
  this_vehicle: true,
  checks: [
    { id: "stored_twice", status: "pass", detail: "all 6 records stored twice agree" },
    {
      id: "monitor_counters",
      status: "pass",
      detail: "all 4 counters the ECM answers above 0 are in records 0x57-0x69",
      found: { OBDCOND: ["0x57"], IGNCNTR: ["0x58"], CATCOMP1: ["0x59"], CATCOND1: ["0x5A"] },
    },
    { id: "vin", status: "pass", detail: "the EEPROM's VIN is the one the ECM answers" },
  ],
};

export const COPY_OLD: EepromCopy = {
  ...COPY_NEW,
  id: "20260101T120000Z",
  read_at: "2026-01-01T12:00:00Z",
  calibration_id: "TESTCAL1",
};

export function eepromRead(overrides: Partial<EepromRead> = {}): EepromRead {
  return {
    state: "idle",
    reason: null,
    phase: null,
    bytes: 0,
    bytes_total: 0,
    copy_id: null,
    preconditions: [{ id: "recipe", ok: true, detail: "a recipe: 4,096 bytes" }],
    can_start: true,
    blocked_by: null,
    ...overrides,
  };
}

export function eepromOverview(
  read: Partial<EepromRead> = {},
  copies: EepromCopy[] = [],
): EepromOverview {
  return { read: eepromRead(read), copies };
}

/** A vehicle whose EEPROM CANary has no recipe for. */
export const NO_RECIPE = eepromOverview({
  preconditions: [
    {
      id: "recipe",
      ok: false,
      detail: "CANary does not know how to read this vehicle's EEPROM: no rom_eeprom.yaml",
    },
  ],
  can_start: false,
});

function row(records: string, overrides: Partial<EepromRow>): EepromRow {
  return {
    records,
    group: "learned",
    name: "A value",
    confidence: "inferred",
    unit: null,
    private: false,
    raw: [1],
    value: 1,
    fields: [],
    ...overrides,
  };
}

export const DECODED: EepromDecoded = {
  copy: COPY_NEW,
  records: [
    row("0x00", {
      name: "Throttle sensor A, closed position",
      confidence: "confirmed",
      unit: "counts",
      raw: [101],
      value: 101,
    }),
    row("0x53-0x54", {
      group: "distance",
      name: "Total distance",
      unit: "km",
      raw: [1, 0],
      value: 4096,
    }),
    ...[57, 58, 59, 60].map((word, at) =>
      row(`0x5${"789A"[at]}`, {
        group: "counters",
        name: "Emissions monitor counter",
        confidence: "confirmed",
        raw: [word],
        value: word,
      }),
    ),
    row("0x08-0x11", {
      group: "fault_recording",
      name: "Engine speed",
      raw: [0x0102],
      value: null,
      fields: [{ name: "Engine speed", unit: "rpm", values: [25, 50] }],
    }),
    row("0xE0-0xE8", {
      group: "identity",
      name: "VIN",
      confidence: "confirmed",
      private: true,
      raw: null,
      value: null,
    }),
    row("0xF7", {
      group: "immobilizer",
      name: "Immobilizer data",
      private: true,
      raw: null,
      value: null,
    }),
    row("0x78", {
      name: "Throttle sensor A, closed position (0x00), stored again with every bit flipped",
      confidence: "confirmed",
      raw: [0xff9a],
      value: 0xff9a,
    }),
  ],
  unknown: [row("0x40", { group: "unknown", name: null, confidence: null, raw: [0x1a2b] })],
  blank: ["0x100-0x2D4"],
};

export const COMPARISON: EepromComparison = {
  a: COPY_OLD,
  b: COPY_NEW,
  same: false,
  changed: [
    {
      records: "0x53-0x54",
      group: "distance",
      name: "Total distance",
      confidence: "inferred",
      unit: "km",
      private: false,
      a: { raw: [1, 0], value: 4096, fields: [] },
      b: { raw: [1, 16], value: 4097, fields: [] },
    },
    {
      records: "0xF7",
      group: "immobilizer",
      name: "Immobilizer data",
      confidence: "inferred",
      unit: null,
      private: true,
      a: { raw: null, value: null, fields: [] },
      b: { raw: null, value: null, fields: [] },
    },
  ],
};
