// Reading the ECM's EEPROM (W14): the shapes of `/control/ecu/eeprom…`, built by
// `src/dashboard/routes/eeprom.py` (docs/headless-api.md, "ECU EEPROM").

export interface EepromPrecondition {
  id: string;
  ok: boolean;
  detail: string;
}

/** The read job. */
export interface EepromRead {
  state: "idle" | "refused" | "running" | "done" | "failed";
  reason: string | null;
  phase: string | null;
  /** Both reads of the chip together. */
  bytes: number;
  bytes_total: number;
  copy_id: string | null;
  /** Null while a read runs. */
  preconditions: EepromPrecondition[] | null;
  can_start: boolean;
  blocked_by: string | null;
}

export interface EepromCheck {
  id: string;
  status: "pass" | "fail" | "not_asked";
  detail: string;
  /** `monitor_counters` only: the records holding each counter's value. */
  found?: Record<string, string[]>;
}

export interface EepromCopy {
  id: string;
  read_at: string;
  calibration_id: string | null;
  /** Whether the VIN inside is the profile's; null when either is missing. */
  this_vehicle: boolean | null;
  checks: EepromCheck[];
}

/** `GET /control/ecu/eeprom`. */
export interface EepromOverview {
  read: EepromRead | null;
  /** Newest first. */
  copies: EepromCopy[];
}

export interface EepromValues {
  /** The 16-bit words; null for a private record. */
  raw: number[] | null;
  value: number | null;
  /** Each quantity's values, one per sample, newest first. */
  fields: { name: string; unit: string | null; values: number[] }[];
}

/** What a row of records is, without its value. */
export interface EepromRecord {
  /** `0x57` or `0x08-0x11`. */
  records: string;
  group: string;
  /** Null for a record nothing has identified, as `confidence` then is. */
  name: string | null;
  confidence: "confirmed" | "inferred" | null;
  unit: string | null;
  /** Named, and its value is never sent. */
  private: boolean;
}

export type EepromRow = EepromRecord & EepromValues;

/** `GET /control/ecu/eeprom/{id}`. */
export interface EepromDecoded {
  copy: EepromCopy;
  records: EepromRow[];
  unknown: EepromRow[];
  /** Runs of other records that are erased. */
  blank: string[];
}

export type EepromChange = EepromRecord & { a: EepromValues; b: EepromValues };

/** `GET /control/ecu/eeprom/compare`. */
export interface EepromComparison {
  a: EepromCopy;
  b: EepromCopy;
  same: boolean;
  changed: EepromChange[];
}
