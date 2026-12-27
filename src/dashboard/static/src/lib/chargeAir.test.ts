import { describe, expect, it } from "vitest";

import {
  chargePoint,
  chargeResponse,
  chargeScale,
  chargeSession,
  GUESSED,
  UNAVAILABLE_SESSION,
} from "../test/chargeAirFixtures";
import {
  BOOST_AXES,
  CSV_COLUMNS,
  TEMP_AXES,
  boostSpread,
  chargeAirCsv,
  emptyPointsSentence,
  fitLine,
  pointsAtThrottle,
  pointsWithoutAirflow,
  pullChoices,
  pullPoints,
  readScaleForm,
  scaleNotice,
  sessionLabel,
  strongestPull,
  temperatureNotice,
} from "./chargeAir";

const axis = (id: string) => BOOST_AXES.find((a) => a.id === id)!;

describe("chart measures", () => {
  it("leaves the lead-in and lift of a pull out of the scatter charts, and any point of unknown throttle", () => {
    const session = chargeSession({
      points: [
        chargePoint({ t_s: 1, throttle_pct: 12, maf_g_s: null }),
        chargePoint({ t_s: 2, throttle_pct: 50 }),
        chargePoint({ t_s: 3, throttle_pct: 82, maf_g_s: null }),
        chargePoint({ t_s: 4, throttle_pct: null }),
      ],
    });
    expect(pointsAtThrottle(session, 50).map((p) => p.t_s)).toEqual([2, 3]);
    expect(pointsAtThrottle(session, 0)).toHaveLength(4);
    expect(pointsWithoutAirflow([session], 50)).toBe(1);
  });

  it("converts boost to psi and temperatures to Fahrenheit, a rise without the 32", () => {
    expect(axis("boost").value(chargePoint({ boost_kpa: 33.5 }))).toBeCloseTo(4.859, 3);
    expect(TEMP_AXES[0].value(chargePoint({ charge_temp_c: 25 }))).toBeCloseTo(77, 6);
    expect(TEMP_AXES[1].value(chargePoint({ charge_temp_c: 25, inlet_temp_c: 10 }))).toBeCloseTo(
      27,
      6,
    );
  });

  it("keeps a missing reading missing, never zero", () => {
    expect(axis("boost").value(chargePoint({ boost_kpa: null }))).toBeNull();
    expect(axis("volts").value(chargePoint({ volts: null }))).toBeNull();
    expect(TEMP_AXES[1].value(chargePoint({ inlet_temp_c: null }))).toBeNull();
  });
});

describe("the scale notices", () => {
  it("scales a guessed line's shown boost by the slope range over the slope in use", () => {
    const spread = boostSpread(chargeScale(GUESSED))!;
    expect(spread.low).toBeCloseTo(0.85, 2);
    expect(spread.high).toBeCloseTo(1.07, 2);
    const notice = scaleNotice(chargeScale(GUESSED), 5)!;
    expect(notice.level).toBe("warning");
    expect(notice.text).toContain("by −15 % to +7 %: 5.0 psi shown may be 4.3 to 5.4 psi.");
    expect(notice.text).toContain("56 to 70.5 kPa per volt (65.88 used)");
  });

  it("warns without a plus or minus when a guess states no range", () => {
    const notice = scaleNotice(chargeScale({ status: "provisional" }), 5)!;
    expect(notice.level).toBe("warning");
    expect(notice.text).toContain("is not stated");
    expect(notice.text).not.toContain("%");
  });

  it("is a quiet note for the maker's curve, and gone once calibrated", () => {
    expect(scaleNotice(chargeScale(), 5)).toEqual({
      level: "note",
      text: "Pressure scale: the sensor maker's published curve for this sensor. Not yet checked against a gauge under boost.",
    });
    expect(scaleNotice(chargeScale({ status: "calibrated" }), 5)).toBeNull();
  });

  it("takes the temperature notice from the temperature status, not the pressure one", () => {
    const calibrated = chargeScale({ status: "calibrated" });
    expect(temperatureNotice(calibrated)?.level).toBe("warning");
    expect(temperatureNotice(chargeScale({ temperature_status: "manufacturer" }))?.level).toBe(
      "note",
    );
    expect(
      temperatureNotice(chargeScale({ ...GUESSED, temperature_status: "calibrated" })),
    ).toBeNull();
  });
});

describe("sessions and pulls", () => {
  it("names a drive by its start and calibration, not its capture directory", () => {
    expect(sessionLabel(chargeSession())).toBe("2026-12-27 15:11 UTC, tune ZS44A-20261226-4");
    expect(sessionLabel(chargeSession({ started_at: null, revision: null }))).toBe(
      "_capture-tuning-2026-12-27T151142, tune unknown",
    );
  });

  it("takes a pull's points with 2 s either side", () => {
    const [choice] = pullChoices([chargeSession()]);
    expect(choice.label).toContain("at 508 s · 7.4 s long · to 5100 rpm · peak 5.0 psi");
    expect(pullPoints(choice).map((p) => p.t_s)).toEqual([507.0, 512.4, 512.5, 515.9]);
  });

  it("opens on the pull with the most boost", () => {
    const session = chargeSession({
      pulls: [
        { start_s: 10, duration_s: 2, peak_rpm: 3000, peak_boost_kpa: 12 },
        { start_s: 50, duration_s: 2, peak_rpm: 5000, peak_boost_kpa: 30 },
        { start_s: 90, duration_s: 2, peak_rpm: null, peak_boost_kpa: null },
      ],
    });
    expect(strongestPull(pullChoices([session]))?.pull.start_s).toBe(50);
    expect(strongestPull([])).toBeNull();
  });

  it("says why a read session has no points", () => {
    const empty = chargeSession({
      points: [],
      counts: {
        rows: 100,
        kept: 0,
        below_throttle: 90,
        no_throttle: 0,
        engine_off: 0,
        no_baro: 10,
      },
    });
    expect(emptyPointsSentence(empty, 60)).toBe(
      "No points to show: of 100 sensor rows, 90 were below 60 % throttle, 10 had no ambient pressure reading.",
    );
  });
});

describe("chargeAirCsv", () => {
  const csv = chargeAirCsv(
    chargeResponse([
      chargeSession({ points: [chargePoint(), chargePoint({ boost_kpa: null, volts: 2 })] }),
      UNAVAILABLE_SESSION,
    ]),
  );
  const lines = csv.trimEnd().split("\n");
  const notes = lines.filter((l) => l.startsWith("#"));
  const [header, ...rows] = lines.filter((l) => !l.startsWith("#"));
  const cell = (row: string, column: string) => row.split(",")[CSV_COLUMNS.indexOf(column)];

  it("states the scale and both statuses, one cell per note", () => {
    expect(notes.join(" ")).toContain(
      "absolute kPa = 68.235 × V − 17.294; with V = 5 × sensor ratio",
    );
    expect(notes.join(" ")).toContain(
      "Pressure scale status: manufacturer. Temperature scale status: provisional.",
    );
    expect(notes.join(" ")).toContain("Not yet checked against a gauge under boost");
    expect(notes.join(" ")).toContain("PROVISIONAL: temperature");
    for (const note of notes) expect(note).not.toContain(",");
  });

  it("carries the raw readings beside the scaled values, with the slope and offset", () => {
    expect(header).toBe(CSV_COLUMNS.join(","));
    expect(rows).toHaveLength(2);
    expect(cell(rows[0], "session")).toBe("_capture-tuning-2026-12-27T151142");
    expect(cell(rows[0], "sensor_volts_measured")).toBe("1.943");
    expect(cell(rows[0], "sensor_ratio")).toBe("0.3886");
    expect(cell(rows[0], "sensor_volts_at_5v_supply")).toBe("1.943");
    expect(cell(rows[0], "temperature_sensor_ohms")).toBe("2050");
    expect(cell(rows[0], "boost_kpa")).toBe("33.5");
    expect(cell(rows[0], "boost_psi")).toBe("4.859");
    expect(cell(rows[0], "charge_temp_f")).toBe("77.2");
    expect(cell(rows[0], "slope_kpa_per_v")).toBe("68.235");
    expect(cell(rows[0], "offset_kpa")).toBe("-17.294");
    expect(cell(rows[0], "scale_status")).toBe("manufacturer");
    expect(cell(rows[0], "temperature_scale_status")).toBe("provisional");
  });

  it("leaves a missing reading empty", () => {
    expect(cell(rows[1], "boost_kpa")).toBe("");
    expect(cell(rows[1], "boost_psi")).toBe("");
    expect(cell(rows[1], "sensor_volts_measured")).toBe("2");
  });
});

describe("the scale form", () => {
  const line = { mode: "line", status: "provisional", note: "  " } as const;

  it("sends a slope and offset", () => {
    expect(readScaleForm({ ...line, slope: "62.5", offset: "-11" })).toMatchObject({
      ok: true,
      request: { slope_kpa_per_v: 62.5, offset_kpa: -11, status: "provisional", note: null },
    });
  });

  it.each([
    ["", "-11", "Enter the slope"],
    ["62", "", "Enter the offset"],
    ["abc", "0", "Enter the slope"],
    ["Infinity", "0", "Enter the slope"],
    ["19", "0", "outside 20 to 150"],
    ["151", "0", "outside 20 to 150"],
  ])("refuses slope %j offset %j", (slope, offset, message) => {
    const reading = readScaleForm({ ...line, slope, offset });
    expect(reading.ok).toBe(false);
    expect(!reading.ok && reading.message).toContain(message);
  });

  it("fits a least-squares line to measured points and sends the points", () => {
    expect(
      fitLine([
        { volts: 1, kpa: 50 },
        { volts: 2, kpa: 110 },
      ]),
    ).toEqual({
      slope: 60,
      offset: -10,
    });
    const reading = readScaleForm({
      mode: "points",
      status: "calibrated",
      note: "gauge",
      points: [
        { volts: "1", kpa: "50" },
        { volts: "", kpa: "" },
        { volts: "2", kpa: "110" },
      ],
    });
    expect(reading).toMatchObject({
      ok: true,
      request: {
        status: "calibrated",
        note: "gauge",
        points: [
          { volts: 1, kpa: 50 },
          { volts: 2, kpa: 110 },
        ],
      },
    });
  });

  it.each([
    [[{ volts: "1", kpa: "50" }], "at least two"],
    [
      [
        { volts: "1", kpa: "50" },
        { volts: "1", kpa: "80" },
      ],
      "different voltages",
    ],
    [
      [
        { volts: "1", kpa: "50" },
        { volts: "2", kpa: "" },
      ],
      "Point 2 needs both",
    ],
    [
      [
        { volts: "1", kpa: "50" },
        { volts: "2", kpa: "55" },
      ],
      "outside 20 to 150",
    ],
  ])("refuses the points %j", (points, message) => {
    const reading = readScaleForm({ mode: "points", status: "provisional", note: "", points });
    expect(!reading.ok && reading.message).toContain(message);
  });
});
