// The charge-air (TMAP) routes' shapes, as
// docs/roadmap/tasks/M02-charge-air-tmap.md states the contract.

/** `provisional` is a guess, `manufacturer` the sensor maker's curve for this
 *  exact part (not checked under boost), `calibrated` checked against a
 *  reference under boost. */
export type ChargeAirScaleStatus = "provisional" | "manufacturer" | "calibrated";

/** One engine-off read the built-in offset was set from. */
export interface ChargeAirCalibrationPoint {
  at: string;
  ratio: number;
  kpa: number;
  reference: string;
}

/** absolute kPa = slope_kpa_per_v * port volts + offset_kpa. */
export interface ChargeAirScale {
  slope_kpa_per_v: number;
  offset_kpa: number;
  /** How far the pressure line is trusted. */
  status: ChargeAirScaleStatus;
  /** How far the temperature curve is trusted: its own, unchanged by an
   *  override of the pressure line. */
  temperature_status: ChargeAirScaleStatus;
  slope_range_kpa_per_v: [number, number] | null;
  /** The vehicle profile's tracked file, or the operator's saved override. */
  source: "profile" | "override";
  device: string | null;
  evidence: string | null;
  updated_at: string | null;
  note: string | null;
  calibration_points: ChargeAirCalibrationPoint[] | null;
}

/** `GET`/`PUT`/`DELETE /control/charge-air/scale`. */
export interface ChargeAirScaleResponse {
  scale: ChargeAirScale;
  profile_scale: {
    slope_kpa_per_v: number;
    offset_kpa: number;
    status: ChargeAirScaleStatus;
  };
}

export interface ChargeAirMeasuredPoint {
  volts: number;
  kpa: number;
}

/** The `PUT` body: a line, or measured points the daemon fits one to. */
export type ChargeAirScaleRequest = { status: ChargeAirScaleStatus; note: string | null } & (
  { slope_kpa_per_v: number; offset_kpa: number } | { points: ChargeAirMeasuredPoint[] }
);

/** One instant of the port. A missed join is null, never a held value. */
export interface ChargeAirPoint {
  t_s: number;
  rpm: number | null;
  volts: number | null;
  ratio: number | null;
  ohms: number | null;
  map_kpa: number | null;
  boost_kpa: number | null;
  pressure_ratio: number | null;
  charge_temp_c: number | null;
  inlet_temp_c: number | null;
  maf_g_s: number | null;
  throttle_pct: number | null;
  timing_deg: number | null;
  steady: boolean;
}

/** A stretch at or above the throttle limit lasting 1.5 s or more. */
export interface ChargeAirPull {
  start_s: number;
  duration_s: number;
  peak_rpm: number | null;
  peak_boost_kpa: number | null;
}

export interface ChargeAirSession {
  session: string;
  revision: string | null;
  started_at: string | null;
  available: boolean;
  unavailable_reason: string | null;
  baro_kpa: number | null;
  points: ChargeAirPoint[];
  pulls: ChargeAirPull[];
  counts: {
    rows: number;
    kept: number;
    below_throttle: number;
    no_throttle: number;
    engine_off: number;
    no_baro: number;
  } | null;
}

/** `GET /control/analysis/charge-air`. */
export interface ChargeAirResponse {
  scale: ChargeAirScale;
  sessions: ChargeAirSession[];
}
