// The pure side of the Charge air tab (M02.5, M02.6): what each axis plots, how
// far a provisional sensor scale could move the shown boost, the CSV, and the
// scale form's checks. No React, so it is testable as numbers.
//
// Every string here can end up in a screenshot or a spreadsheet read by someone
// who does not know this project (the supercharger's makers), so titles carry
// their units and no internal names.

import { toCsv } from "../util/csv";
import { kpaToPsi } from "../util/pressure";
import type {
  ChargeAirMeasuredPoint,
  ChargeAirPoint,
  ChargeAirPull,
  ChargeAirResponse,
  ChargeAirScale,
  ChargeAirScaleRequest,
  ChargeAirScaleStatus,
  ChargeAirSession,
} from "../types/chargeAir";

export function celsiusToF(celsius: number): number {
  return (celsius * 9) / 5 + 32;
}

/** A converted value, or null where there is none: a gap, never zero. */
function mapped(
  value: number | null | undefined,
  convert: (v: number) => number = (v) => v,
): number | null {
  return value === null || value === undefined || !Number.isFinite(value) ? null : convert(value);
}

export interface Measure<Id extends string> {
  id: Id;
  /** The switch's button text. */
  label: string;
  /** The axis title, with its unit. */
  axis: string;
  value: (point: ChargeAirPoint) => number | null;
}

export type BoostAxis = "boost" | "ratio" | "absolute" | "volts";

export const BOOST_AXES: ReadonlyArray<Measure<BoostAxis>> = [
  {
    id: "boost",
    label: "Boost (psi)",
    axis: "Boost above ambient pressure (psi)",
    value: (p) => mapped(p.boost_kpa, kpaToPsi),
  },
  {
    id: "ratio",
    label: "Pressure ratio",
    axis: "Pressure ratio (manifold ÷ ambient, absolute)",
    value: (p) => mapped(p.pressure_ratio),
  },
  {
    id: "absolute",
    label: "Absolute (kPa)",
    axis: "Absolute pressure after intercooler (kPa)",
    value: (p) => mapped(p.map_kpa),
  },
  {
    id: "volts",
    label: "Sensor volts",
    axis: "Pressure sensor signal, unscaled (V)",
    value: (p) => mapped(p.volts),
  },
];

/** What chart 1 plots along the bottom. Pressure ratio against airflow is how
 *  a supercharger maker draws a blower map. */
export type BoostXAxis = "rpm" | "airflow";

export const BOOST_X_AXES: ReadonlyArray<Measure<BoostXAxis> & { against: string }> = [
  {
    id: "rpm",
    label: "Engine speed (rpm)",
    axis: "Engine speed (rpm)",
    against: "engine speed",
    value: (p) => mapped(p.rpm),
  },
  {
    id: "airflow",
    label: "Airflow (g/s, MAF)",
    axis: "Engine airflow, mass air flow sensor (g/s)",
    against: "airflow",
    value: (p) => mapped(p.maf_g_s),
  },
];

/** Points with no airflow reading, which the airflow view leaves out. */
/** The points a scatter chart shows. The daemon also sends 2 s either side of
 *  each pull, for the time chart: those are the pedal going down and coming up,
 *  and against engine speed they only stretch the scale. */
export function pointsAtThrottle(session: ChargeAirSession, minThrottle: number): ChargeAirPoint[] {
  if (minThrottle <= 0) return session.points;
  return session.points.filter((p) => p.throttle_pct !== null && p.throttle_pct >= minThrottle);
}

export function pointsWithoutAirflow(
  sessions: readonly ChargeAirSession[],
  minThrottle: number,
): number {
  return sessions.reduce(
    (total, session) =>
      total + pointsAtThrottle(session, minThrottle).filter((p) => p.maf_g_s === null).length,
    0,
  );
}

export type TempAxis = "temp" | "rise";

export const TEMP_AXES: ReadonlyArray<Measure<TempAxis>> = [
  {
    id: "temp",
    label: "Charge temperature (°F)",
    axis: "Charge air temperature after intercooler (°F)",
    value: (p) => mapped(p.charge_temp_c, celsiusToF),
  },
  {
    id: "rise",
    label: "Rise over inlet (°F)",
    axis: "Charge temperature rise over inlet air (°F)",
    // A difference of temperatures: no +32.
    value: (p) =>
      p.charge_temp_c === null || p.inlet_temp_c === null
        ? null
        : ((p.charge_temp_c - p.inlet_temp_c) * 9) / 5,
  },
];

// ---------------------------------------------------------------- scale words

export interface BoostSpread {
  /** What the shown boost is multiplied by at the low and high end of the
   *  sensor's possible slope. */
  low: number;
  high: number;
}

/** Boost is measured from the engine-off reading the offset is set at, so it
 *  scales with the slope: the range's ends over the slope in use. Null when the
 *  scale states no range. */
export function boostSpread(scale: ChargeAirScale): BoostSpread | null {
  const range = scale.slope_range_kpa_per_v;
  if (!range || !(scale.slope_kpa_per_v > 0)) return null;
  return { low: range[0] / scale.slope_kpa_per_v, high: range[1] / scale.slope_kpa_per_v };
}

function signedPercent(factor: number): string {
  const percent = Math.round((factor - 1) * 100);
  return percent > 0 ? `+${percent} %` : percent < 0 ? `−${-percent} %` : "0 %";
}

/** The boost the notice's worked example uses when nothing is plotted yet. */
export const EXAMPLE_BOOST_PSI = 5;

/** The highest pull boost in the result, in psi, for the notice's example. */
export function peakBoostPsi(sessions: readonly ChargeAirSession[]): number | null {
  let peak: number | null = null;
  for (const session of sessions) {
    for (const pull of session.pulls) {
      const psi = mapped(pull.peak_boost_kpa, kpaToPsi);
      if (psi !== null && (peak === null || psi > peak)) peak = psi;
    }
  }
  return peak;
}

/** What a chart says about a scale: a `warning` for a guess, a quieter `note`
 *  for a published curve nobody has checked yet, nothing once calibrated. */
export interface ScaleNotice {
  level: "warning" | "note";
  text: string;
}

/** The pressure scale's notice. An unrecognised status reads as a guess. */
export function scaleNotice(scale: ChargeAirScale, examplePsi: number | null): ScaleNotice | null {
  if (scale.status === "calibrated") return null;
  if (scale.status === "manufacturer") {
    return {
      level: "note",
      text: "Pressure scale: the sensor maker's published curve for this sensor. Not yet checked against a gauge under boost.",
    };
  }
  const lead =
    "PROVISIONAL SENSOR SCALE: the pressure sensor's volts-to-pressure slope is not confirmed yet.";
  const spread = boostSpread(scale);
  const range = scale.slope_range_kpa_per_v;
  if (!spread || !range) {
    return {
      level: "warning",
      text: `${lead} How far it could move the shown boost is not stated.`,
    };
  }
  const psi = examplePsi !== null && examplePsi > 0 ? examplePsi : EXAMPLE_BOOST_PSI;
  return {
    level: "warning",
    text:
      `${lead} It could be ${range[0]} to ${range[1]} kPa per volt ` +
      `(${scale.slope_kpa_per_v} used). True boost could differ from the shown figure by ` +
      `${signedPercent(spread.low)} to ${signedPercent(spread.high)}: ${psi.toFixed(1)} psi shown may be ` +
      `${(psi * spread.low).toFixed(1)} to ${(psi * spread.high).toFixed(1)} psi.`,
  };
}

/** The temperature curve's notice, from its own status. */
export function temperatureNotice(scale: ChargeAirScale): ScaleNotice | null {
  if (scale.temperature_status === "calibrated") return null;
  if (scale.temperature_status === "manufacturer") {
    return {
      level: "note",
      text: "Temperature scale: the sensor maker's published curve for this sensor. Not yet checked against a reference.",
    };
  }
  return {
    level: "warning",
    text: "PROVISIONAL: temperature comes from an assumed sensor resistance curve that has not been confirmed for this part.",
  };
}

export function scaleSourceLabel(source: ChargeAirScale["source"]): string {
  return source === "override" ? "yours (saved)" : "built-in";
}

/** The voltage the slope is per: the sensor's output at an exact 5 V supply.
 *  The voltage measured at the port differs from it when the supply does. */
export const SUPPLY_V = 5;

export function scaleFormula(scale: ChargeAirScale): string {
  const offset = scale.offset_kpa;
  return (
    `Scale used: absolute kPa = ${scale.slope_kpa_per_v} × V ` +
    `${offset < 0 ? "−" : "+"} ${Math.abs(offset)}, with V = ${SUPPLY_V} × sensor ratio ` +
    `(status: ${scale.status}, ${scaleSourceLabel(scale.source)})`
  );
}

// ---------------------------------------------------------------- sessions

/** A session's name for a reader outside the project: when it started and the
 *  engine calibration it ran, not the capture directory. */
export function sessionLabel(session: ChargeAirSession): string {
  const started = session.started_at;
  const when =
    started && /^\d{4}-\d\d-\d\dT\d\d:\d\d/.test(started)
      ? `${started.slice(0, 10)} ${started.slice(11, 16)}${/(Z|\+00:00)$/.test(started) ? " UTC" : ""}`
      : session.session;
  return `${when}, tune ${session.revision ?? "unknown"}`;
}

/** Why a session that was read has no points, in the words of its counts. */
export function emptyPointsSentence(session: ChargeAirSession, minThrottle: number): string {
  const counts = session.counts;
  if (!counts) return "No points to show.";
  if (counts.rows === 0) return "No sensor rows were recorded.";
  const parts = [
    counts.below_throttle > 0
      ? `${counts.below_throttle} were below ${minThrottle} % throttle`
      : null,
    counts.no_throttle > 0 ? `${counts.no_throttle} had no throttle reading` : null,
    counts.engine_off > 0 ? `${counts.engine_off} were with the engine off` : null,
    counts.no_baro > 0 ? `${counts.no_baro} had no ambient pressure reading` : null,
  ].filter(Boolean);
  return `No points to show: of ${counts.rows} sensor rows, ${parts.join(", ") || "none were kept"}.`;
}

// ---------------------------------------------------------------- pulls

/** Lead-in and lift kept either side of a pull, seconds. */
export const PULL_MARGIN_S = 2;

export interface PullChoice {
  key: string;
  session: ChargeAirSession;
  pull: ChargeAirPull;
  label: string;
}

export function pullChoices(sessions: readonly ChargeAirSession[]): PullChoice[] {
  return sessions.flatMap((session) =>
    session.pulls.map((pull) => {
      const psi = mapped(pull.peak_boost_kpa, kpaToPsi);
      return {
        key: `${session.session}@${pull.start_s}`,
        session,
        pull,
        label: [
          sessionLabel(session),
          `at ${pull.start_s.toFixed(0)} s`,
          `${pull.duration_s.toFixed(1)} s long`,
          pull.peak_rpm === null ? "peak rpm unknown" : `to ${pull.peak_rpm.toFixed(0)} rpm`,
          psi === null ? "peak boost unknown" : `peak ${psi.toFixed(1)} psi`,
        ].join(" · "),
      };
    }),
  );
}

/** The pull with the most boost: the one the time chart opens on. */
export function strongestPull(choices: readonly PullChoice[]): PullChoice | null {
  let best: PullChoice | null = null;
  for (const choice of choices) {
    const value = choice.pull.peak_boost_kpa ?? -Infinity;
    if (best === null || value > (best.pull.peak_boost_kpa ?? -Infinity)) best = choice;
  }
  return best;
}

export function pullPoints(choice: PullChoice): ChargeAirPoint[] {
  const from = choice.pull.start_s - PULL_MARGIN_S;
  const to = choice.pull.start_s + choice.pull.duration_s + PULL_MARGIN_S;
  return choice.session.points.filter((p) => p.t_s >= from && p.t_s <= to);
}

// ---------------------------------------------------------------- CSV

export const CSV_COLUMNS = [
  "session",
  "tune_revision",
  "session_start",
  "seconds_into_session",
  "engine_rpm",
  "sensor_volts_measured",
  "sensor_ratio",
  "sensor_volts_at_5v_supply",
  "temperature_sensor_ohms",
  "absolute_pressure_kpa",
  "boost_kpa",
  "boost_psi",
  "pressure_ratio",
  "ambient_pressure_kpa",
  "charge_temp_c",
  "charge_temp_f",
  "inlet_temp_c",
  "maf_g_per_s",
  "throttle_percent",
  "ignition_timing_deg_btdc",
  "steady",
  "slope_kpa_per_v",
  "offset_kpa",
  "scale_status",
  "temperature_scale_status",
];

function fixed(value: number | null, digits: number): number | null {
  return value === null ? null : Number(value.toFixed(digits));
}

/** A `#` line a spreadsheet keeps in one cell and a script can skip: no
 *  commas or quotes to split or wrap it. */
function comment(text: string): string {
  return `# ${text.replace(/,/g, ";").replace(/["\n]/g, " ")}\n`;
}

/** The points shown, raw sensor readings beside the scaled values, so a reader
 *  can apply their own curve; the header block says what the scale is. */
export function chargeAirCsv(result: ChargeAirResponse): string {
  const { scale } = result;
  const header = [
    "Supercharger boost and charge air temperature, measured after the intercooler",
    scaleFormula(scale),
    `Pressure scale status: ${scale.status}. Temperature scale status: ${scale.temperature_status}.`,
    scaleNotice(scale, peakBoostPsi(result.sessions))?.text ?? null,
    temperatureNotice(scale)?.text ?? null,
    "Raw readings (sensor_volts_measured; sensor_ratio; temperature_sensor_ohms) do not depend on the scale.",
    "sensor_ratio is sensor output over supply. The scale applies to sensor_volts_at_5v_supply = 5 × sensor_ratio.",
    "An empty cell means no reading at that instant (not zero). Lines starting with # are notes.",
  ]
    .filter((line): line is string => line !== null)
    .map(comment)
    .join("");
  const rows = result.sessions
    .filter((session) => session.available)
    .flatMap((session) =>
      session.points.map((p) => [
        session.session,
        session.revision,
        session.started_at,
        p.t_s,
        p.rpm ?? null,
        p.volts ?? null,
        p.ratio ?? null,
        fixed(
          mapped(p.ratio, (r) => SUPPLY_V * r),
          4,
        ),
        p.ohms ?? null,
        p.map_kpa ?? null,
        p.boost_kpa ?? null,
        fixed(mapped(p.boost_kpa, kpaToPsi), 3),
        p.pressure_ratio ?? null,
        session.baro_kpa,
        p.charge_temp_c ?? null,
        fixed(mapped(p.charge_temp_c, celsiusToF), 1),
        p.inlet_temp_c ?? null,
        p.maf_g_s ?? null,
        p.throttle_pct ?? null,
        p.timing_deg ?? null,
        p.steady,
        scale.slope_kpa_per_v,
        scale.offset_kpa,
        scale.status,
        scale.temperature_status,
      ]),
    );
  return header + toCsv(CSV_COLUMNS, rows);
}

// ---------------------------------------------------------------- scale form

/** The daemon's own limits (M02.2); it is the authority, this only says so
 *  before the request is made. */
export const SLOPE_RANGE_KPA_PER_V = { min: 20, max: 150 } as const;

export interface MeasuredRow {
  volts: string;
  kpa: string;
}

export type ScaleFormValues = { status: ChargeAirScaleStatus; note: string } & (
  { mode: "line"; slope: string; offset: string } | { mode: "points"; points: MeasuredRow[] }
);

export type ScaleReading =
  | { ok: true; request: ChargeAirScaleRequest; fit: { slope: number; offset: number } }
  | { ok: false; message: string };

/** A typed number; blank or not a number is null (`Number("")` is 0). */
function typed(text: string): number | null {
  const trimmed = text.trim();
  if (!trimmed) return null;
  const value = Number(trimmed);
  return Number.isFinite(value) ? value : null;
}

/** The least-squares line through measured points, or null when they all share
 *  one voltage. */
export function fitLine(
  points: readonly ChargeAirMeasuredPoint[],
): { slope: number; offset: number } | null {
  const n = points.length;
  if (n < 2) return null;
  const meanV = points.reduce((sum, p) => sum + p.volts, 0) / n;
  const meanP = points.reduce((sum, p) => sum + p.kpa, 0) / n;
  const spread = points.reduce((sum, p) => sum + (p.volts - meanV) ** 2, 0);
  if (!(spread > 1e-12)) return null;
  const slope = points.reduce((sum, p) => sum + (p.volts - meanV) * (p.kpa - meanP), 0) / spread;
  return { slope, offset: meanP - slope * meanV };
}

function slopeRefusal(slope: number): string | null {
  const { min, max } = SLOPE_RANGE_KPA_PER_V;
  return slope < min || slope > max
    ? `A slope of ${slope.toFixed(1)} kPa per volt is outside ${min} to ${max}.`
    : null;
}

export function readScaleForm(values: ScaleFormValues): ScaleReading {
  const common = { status: values.status, note: values.note.trim() || null };
  if (values.mode === "line") {
    const slope = typed(values.slope);
    const offset = typed(values.offset);
    if (slope === null) return { ok: false, message: "Enter the slope as a number." };
    if (offset === null) return { ok: false, message: "Enter the offset as a number." };
    const refusal = slopeRefusal(slope);
    if (refusal) return { ok: false, message: refusal };
    return {
      ok: true,
      request: { ...common, slope_kpa_per_v: slope, offset_kpa: offset },
      fit: { slope, offset },
    };
  }
  const points: ChargeAirMeasuredPoint[] = [];
  for (const [index, row] of values.points.entries()) {
    if (!row.volts.trim() && !row.kpa.trim()) continue;
    const volts = typed(row.volts);
    const kpa = typed(row.kpa);
    if (volts === null || kpa === null) {
      return { ok: false, message: `Point ${index + 1} needs both volts and kPa as numbers.` };
    }
    points.push({ volts, kpa });
  }
  if (points.length < 2) return { ok: false, message: "Enter at least two measured points." };
  const fit = fitLine(points);
  if (!fit) {
    return { ok: false, message: "The points must be at two or more different voltages." };
  }
  const refusal = slopeRefusal(fit.slope);
  if (refusal) return { ok: false, message: `These points do not make a usable line. ${refusal}` };
  return { ok: true, request: { ...common, points }, fit };
}

/** Whether a result was computed with the scale now in use. */
export function sameScale(a: ChargeAirScale, b: ChargeAirScale): boolean {
  return (
    a.slope_kpa_per_v === b.slope_kpa_per_v &&
    a.offset_kpa === b.offset_kpa &&
    a.status === b.status &&
    a.temperature_status === b.temperature_status
  );
}
