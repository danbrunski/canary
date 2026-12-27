// Fixtures for the Charge air tab, built from the contract in
// docs/roadmap/tasks/M02-charge-air-tmap.md.

import type {
  ChargeAirPoint,
  ChargeAirResponse,
  ChargeAirScale,
  ChargeAirScaleResponse,
  ChargeAirSession,
} from "../types/chargeAir";

/** A guessed pressure line with a stated range for its slope. */
export const GUESSED: Partial<ChargeAirScale> = {
  slope_kpa_per_v: 65.88,
  offset_kpa: -13.46,
  status: "provisional",
  slope_range_kpa_per_v: [56.0, 70.5],
};

export function chargeScale(overrides: Partial<ChargeAirScale> = {}): ChargeAirScale {
  return {
    slope_kpa_per_v: 68.235,
    offset_kpa: -17.294,
    status: "manufacturer",
    temperature_status: "provisional",
    slope_range_kpa_per_v: null,
    source: "profile",
    device: "Bosch 3 bar TMAP",
    evidence: "The maker's published curve for this part.",
    updated_at: null,
    note: null,
    calibration_points: [
      { at: "2026-12-26T01:45Z", ratio: 0.2868, kpa: 81, reference: "PID 0x33" },
    ],
    ...overrides,
  };
}

export function scaleResponse(overrides: Partial<ChargeAirScale> = {}): ChargeAirScaleResponse {
  return {
    scale: chargeScale(overrides),
    profile_scale: { slope_kpa_per_v: 68.235, offset_kpa: -17.294, status: "manufacturer" },
  };
}

export function chargePoint(overrides: Partial<ChargeAirPoint> = {}): ChargeAirPoint {
  return {
    t_s: 512.4,
    rpm: 4387.5,
    volts: 1.943,
    ratio: 0.3886,
    ohms: 2050,
    map_kpa: 114.5,
    boost_kpa: 33.5,
    pressure_ratio: 1.414,
    charge_temp_c: 25.1,
    inlet_temp_c: 10,
    maf_g_s: 162.3,
    throttle_pct: 66.3,
    timing_deg: 13.0,
    steady: true,
    ...overrides,
  };
}

/** A pull from 508 s for 7.4 s: a lead-in point, two in the pull, one at the
 *  lift, and one far outside it. */
export const PULL_POINTS: ChargeAirPoint[] = [
  chargePoint({ t_s: 507.0, rpm: 3000, boost_kpa: 10, steady: false }),
  chargePoint({ t_s: 512.4 }),
  // A missed join: no boost, no temperature at this instant.
  chargePoint({ t_s: 512.5, rpm: 4450, boost_kpa: null, map_kpa: null, charge_temp_c: null }),
  chargePoint({ t_s: 515.9, rpm: 5100, boost_kpa: 34.8, maf_g_s: 180 }),
  chargePoint({ t_s: 600.0, rpm: 2000, boost_kpa: 1, maf_g_s: 60 }),
];

export function chargeSession(overrides: Partial<ChargeAirSession> = {}): ChargeAirSession {
  return {
    session: "_capture-tuning-2026-12-27T151142",
    revision: "ZS44A-20261226-4",
    started_at: "2026-12-27T15:11:42Z",
    available: true,
    unavailable_reason: null,
    baro_kpa: 81.0,
    points: PULL_POINTS,
    pulls: [{ start_s: 508.0, duration_s: 7.4, peak_rpm: 5100, peak_boost_kpa: 34.8 }],
    counts: { rows: 900, kept: 5, below_throttle: 895, no_throttle: 0, engine_off: 0, no_baro: 0 },
    ...overrides,
  };
}

export const UNAVAILABLE_SESSION: ChargeAirSession = chargeSession({
  session: "2026-12-20T101010",
  revision: null,
  available: false,
  unavailable_reason: "before 2026-12-26T01:28:10Z the port was miswired",
  baro_kpa: null,
  points: [],
  pulls: [],
  counts: null,
});

export function chargeResponse(
  sessions: ChargeAirSession[] = [chargeSession()],
  scale: Partial<ChargeAirScale> = {},
): ChargeAirResponse {
  return { scale: chargeScale(scale), sessions };
}
