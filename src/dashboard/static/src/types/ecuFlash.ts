// Writing the ECM's flash (W10, W13): the shapes of `/control/ecu/flash`, built by
// `src/control/ecu_flash_job.py`.

/** Writes the tables, the whole program, or finishes a flash that stopped part-way. */
export type FlashOperation = "active_calibration" | "whole_image" | "repair";

export interface FlashCheck {
  id: string;
  ok: boolean;
  detail: string;
}

/** `GET /control/ecu/flash`. */
export interface EcuFlashState {
  /** `unavailable`: this install cannot flash, and `detail` says why. */
  status: "idle" | "running" | "ok" | "failed" | "unavailable";
  detail: string;
  image_sha256: string | null;
  rehearsal: boolean;
  /** What a flash started now would be refused for. */
  preconditions: FlashCheck[];
  /** What a failed flash left to finish; null when nothing is owed. */
  repair_owed: { image_sha256: string | null } | null;
  /** The ECM was restarted by a flash and has not been seen off since; null when it has. */
  key_off_owed: { since: string; message: string } | null;
  /** Whether a copy of this ECM's EEPROM is kept; null where one can't be read. */
  eeprom_copy: boolean | null;
}

/** `POST /control/ecu/flash`. */
export interface EcuFlashRequest {
  image_sha256: string;
  confirm_image_sha256: string;
  /** The calibration ID the operator typed; the daemon compares it with the ECM's. */
  confirm_ecu: string;
  operation: FlashOperation;
  confirm_operation: FlashOperation;
  /** A repair only: who says the vehicle is parked, as the ECM can't. */
  stationary_attested_by?: string;
  /** Its name in the tune history. */
  revision?: string;
}
