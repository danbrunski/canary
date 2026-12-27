import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { HttpError } from "../../api/core";
import {
  GUESSED,
  UNAVAILABLE_SESSION,
  chargePoint,
  chargeResponse,
  chargeSession,
  scaleResponse,
} from "../../test/chargeAirFixtures";
import { allCalls, callsTo, routeControl, sentTo, sequence } from "../../test/controlRoutes";
import { LOGS, RUNNING } from "../../test/workbenchFixtures";
import type { SessionChoice } from "../../types/workbench";
import * as browser from "../../util/browser";
import { ChargeAirView } from "./ChargeAirView";

vi.mock("../../api/core", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/core")>()),
  controlJson: vi.fn(),
}));

afterEach(() => {
  vi.clearAllMocks();
  vi.restoreAllMocks();
});

const SCALE = "/control/charge-air/scale";
const SESSION = "_capture-tuning-2026-12-27T151142";
const CHOICE: SessionChoice = { sessions: [SESSION], revision: null };
const READ = `/control/analysis/charge-air?session=${SESSION}&min_throttle=50`;

const settle = () => act(() => new Promise<void>((resolve) => setTimeout(resolve, 0)));
async function press(name: string | RegExp) {
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name }));
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}
async function open(choice: SessionChoice = CHOICE) {
  const view = render(<ChargeAirView token="t" choice={choice} />);
  await settle();
  return view;
}
const chart = (name: RegExp) => screen.getByRole("img", { name });
const panel = (name: string) => screen.getByRole("heading", { name }).closest("section")!;

describe("ChargeAirView", () => {
  it("warns that a guessed scale is provisional, and by how much, before any run", async () => {
    routeControl({ [`GET ${SCALE}`]: scaleResponse(GUESSED) });
    await open();
    const note = screen.getByRole("note", { name: "Scale notice" });
    expect(note).toHaveTextContent("PROVISIONAL SENSOR SCALE");
    expect(note).toHaveTextContent("5.0 psi shown may be 4.3 to 5.4 psi");
    expect(note.querySelectorAll('[data-level="warning"]')).toHaveLength(2);
  });

  it("notes the maker's curve quietly, and warns only about temperature", async () => {
    routeControl({ [`GET ${SCALE}`]: scaleResponse(), [`GET ${READ}`]: chargeResponse() });
    await open();
    await press("Run");
    const note = screen.getByRole("note", { name: "Scale notice" });
    expect(note.querySelector('[data-level="note"]')).toHaveTextContent(
      "Not yet checked against a gauge under boost",
    );
    expect(note.querySelector('[data-level="warning"]')).toHaveTextContent(
      "PROVISIONAL: temperature",
    );
    const boost = chart(/against engine speed/);
    expect(boost).toHaveTextContent("Not yet checked against a gauge");
    expect(boost).not.toHaveTextContent("PROVISIONAL");
    expect(boost.querySelector('[data-part="notice"] text')).toHaveClass("fill-fg-dim");
  });

  it("draws three charts that carry their axis titles and the notice inside the image", async () => {
    routeControl({
      [`GET ${SCALE}`]: scaleResponse(GUESSED),
      [`GET ${READ}`]: chargeResponse([chargeSession()], GUESSED),
    });
    await open();
    await press("Run");

    const boost = chart(/Boost above ambient pressure \(psi\) against engine speed/);
    expect(boost).toHaveTextContent("Engine speed (rpm)");
    expect(boost).toHaveTextContent("PROVISIONAL SENSOR SCALE");
    expect(boost).toHaveTextContent("Scale used: absolute kPa");
    expect(boost).toHaveTextContent("2026-12-27 15:11 UTC");
    // Four of the five points have boost; one of those is unsteady.
    expect(boost.querySelector('[data-steady="true"]')).toHaveAttribute("data-points", "3");
    expect(boost.querySelector('[data-steady="false"]')).toHaveAttribute("data-points", "1");

    const temp = chart(/Charge air temperature after intercooler \(°F\) against airflow/);
    expect(temp).toHaveTextContent("mass air flow sensor (g/s)");
    expect(temp).toHaveTextContent("PROVISIONAL: temperature");

    const pull = chart(/through one pull/);
    for (const title of [
      "Engine speed (rpm)",
      "Boost above ambient pressure (psi)",
      "Charge air temperature (°F)",
      "Ignition timing (degrees before top dead center)",
      "Seconds from start of pull",
      "PROVISIONAL SENSOR SCALE",
    ]) {
      expect(pull).toHaveTextContent(title);
    }
    // The missed join splits the boost line rather than drawing to zero.
    const line = pull.querySelector('[data-line="boost"]')!.getAttribute("d")!;
    expect(line.match(/M/g)).toHaveLength(3);
  });

  it("switches what the charts plot with labelled buttons", async () => {
    routeControl({
      [`GET ${SCALE}`]: scaleResponse(GUESSED),
      [`GET ${READ}`]: chargeResponse([chargeSession()], GUESSED),
    });
    await open();
    await press("Run");

    const axis = screen.getByRole("group", { name: "Boost chart vertical axis" });
    expect(within(axis).getByRole("button", { name: "Boost (psi)" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    for (const [button, title] of [
      ["Pressure ratio", /Pressure ratio .* against engine speed/],
      ["Absolute (kPa)", /Absolute pressure .*\(kPa\) against engine speed/],
      ["Sensor volts", /signal, unscaled \(V\) against engine speed/],
    ] as const) {
      await press(button);
      expect(chart(title)).toBeInTheDocument();
    }
    expect(chart(/unscaled/)).toHaveTextContent("is not applied to these values");

    await press("Rise over inlet (°F)");
    expect(chart(/rise over inlet air \(°F\) against airflow/)).toBeInTheDocument();
  });

  it("plots boost against airflow on request, leaving out and counting points without it", async () => {
    const session = chargeSession({
      points: [
        chargePoint({ t_s: 512.0, maf_g_s: 150 }),
        chargePoint({ t_s: 512.1, maf_g_s: 160 }),
        chargePoint({ t_s: 512.2, maf_g_s: null }),
      ],
    });
    routeControl({ [`GET ${SCALE}`]: scaleResponse(), [`GET ${READ}`]: chargeResponse([session]) });
    await open();
    await press("Run");
    const across = screen.getByRole("group", { name: "Boost chart horizontal axis" });
    const plotted = () =>
      chart(/Boost above ambient pressure/).querySelector('[data-steady="true"]');
    expect(within(across).getByRole("button", { name: "Engine speed (rpm)" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(plotted()).toHaveAttribute("data-points", "3");
    expect(chart(/against engine speed/)).not.toHaveTextContent("no airflow reading");

    await press("Airflow (g/s, MAF)");
    const byAirflow = chart(/Boost above ambient pressure \(psi\) against airflow/);
    expect(byAirflow).toHaveTextContent("Boost by airflow");
    expect(byAirflow).toHaveTextContent("Engine airflow, mass air flow sensor (g/s)");
    expect(byAirflow).not.toHaveTextContent("Engine speed (rpm)");
    expect(byAirflow).toHaveTextContent("1 point has no airflow reading and is not shown.");
    expect(plotted()).toHaveAttribute("data-points", "2");
    expect(screen.getByRole("heading", { name: "Boost by airflow" })).toBeInTheDocument();

    await press("Pressure ratio");
    expect(chart(/Pressure ratio .* against airflow/)).toHaveTextContent(
      "Manifold pressure ratio by airflow",
    );
  });

  it("draws a typical line per drive, hidden on request, hollow where one pull fed it", async () => {
    const steady = (t: number, rpm: number, boost_kpa: number) =>
      [0, 0.1, 0.2].map((dt) => chargePoint({ t_s: t + dt, rpm, boost_kpa }));
    const session = chargeSession({
      points: [...steady(10, 3100, 20), ...steady(20, 3200, 30), ...steady(21, 4600, 34)],
      pulls: [
        { start_s: 10, duration_s: 2, peak_rpm: 3100, peak_boost_kpa: 20 },
        { start_s: 20, duration_s: 2, peak_rpm: 4600, peak_boost_kpa: 34 },
      ],
    });
    routeControl({ [`GET ${SCALE}`]: scaleResponse(), [`GET ${READ}`]: chargeResponse([session]) });
    await open();
    await press("Run");

    const boost = () => chart(/Boost above ambient pressure/);
    expect(screen.getByRole("checkbox", { name: "Typical line per drive" })).toBeChecked();
    expect(boost()).toHaveTextContent("typical value per 500 rpm band");
    // 3000-3500 from two pulls, 4500-5000 from one; nothing between, so no join.
    const markers = [...boost().querySelectorAll("[data-marker]")];
    expect(markers.map((m) => m.getAttribute("data-marker"))).toEqual(["filled", "hollow"]);
    expect(markers[0]).toHaveTextContent("median 3.6, lowest 2.9, highest 4.4; 6 points from 2");
    expect(
      boost().querySelector("[data-typical-line]")!.getAttribute("d")!.match(/M/g),
    ).toHaveLength(2);
    const table = screen.getByRole("table", { name: "Typical values", hidden: true });
    expect(table).toHaveTextContent("3000 to 3500 rpm3.62.94.462");

    fireEvent.click(screen.getByRole("checkbox", { name: "Typical line per drive" }));
    expect(boost().querySelector("[data-typical]")).toBeNull();
    expect(boost()).not.toHaveTextContent("typical value per");
    // The CSV stays points only.
    const download = vi.spyOn(browser, "downloadText").mockImplementation(() => undefined);
    await press(/Download CSV/);
    expect(download.mock.calls[0][0]).not.toContain("median");
  });

  it("keeps lift-off points out of the boost chart, and says how many", async () => {
    const steady = Array.from({ length: 12 }, (_, i) =>
      chargePoint({ t_s: 10 + i / 10, rpm: 3000 + i * 20, boost_kpa: 30 + i / 4, steady: true }),
    );
    const lift = chargePoint({ t_s: 11.3, boost_kpa: -60, steady: false });
    routeControl({
      [`GET ${SCALE}`]: scaleResponse(),
      [`GET ${READ}`]: chargeResponse([chargeSession({ points: [...steady, lift] })]),
    });
    await open();
    await press("Run");
    const boost = chart(/Boost above ambient pressure/);
    expect(boost.querySelector('[data-steady="false"]')).toHaveAttribute("data-points", "0");
    expect(boost).toHaveTextContent("1 faint point lies outside this range and is not drawn");
  });

  it("draws no typical line below 50 % throttle, and says why", async () => {
    const some = `/control/analysis/charge-air?session=${SESSION}&min_throttle=40`;
    routeControl({ [`GET ${SCALE}`]: scaleResponse(), [`GET ${some}`]: chargeResponse() });
    await open();
    fireEvent.change(screen.getByLabelText("Throttle shown"), { target: { value: "40" } });
    await press("Run");
    expect(screen.getByRole("checkbox", { name: "Typical line per drive" })).toBeDisabled();
    expect(screen.getByText(/at part throttle boost follows the pedal/)).toBeInTheDocument();
    expect(chart(/against engine speed/).querySelector("[data-typical]")).toBeNull();
  });

  it("lists the pulls and plots the chosen one", async () => {
    const session = chargeSession({
      pulls: [
        { start_s: 508.0, duration_s: 7.4, peak_rpm: 5100, peak_boost_kpa: 34.8 },
        { start_s: 599.0, duration_s: 1.6, peak_rpm: 2000, peak_boost_kpa: 1 },
      ],
    });
    routeControl({ [`GET ${SCALE}`]: scaleResponse(), [`GET ${READ}`]: chargeResponse([session]) });
    await open();
    await press("Run");
    const picker = screen.getByLabelText("Pull");
    expect(within(picker).getAllByRole("option")).toHaveLength(2);
    const rpm = () => chart(/through one pull/).querySelector('[data-line="rpm"]')!;
    const first = rpm().getAttribute("d");
    fireEvent.change(picker, { target: { value: `${SESSION}@599` } });
    expect(rpm().getAttribute("d")).not.toBe(first);
  });

  it("shows why a session is unavailable or empty", async () => {
    const none = chargeSession({
      session: "2026-12-27T090000",
      points: [],
      pulls: [],
      counts: { rows: 50, kept: 0, below_throttle: 50, no_throttle: 0, engine_off: 0, no_baro: 0 },
    });
    routeControl({
      [`GET ${SCALE}`]: scaleResponse(),
      [`GET ${READ}`]: chargeResponse([UNAVAILABLE_SESSION, none]),
    });
    await open();
    await press("Run");
    expect(screen.getByRole("list", { name: "Unavailable sessions" })).toHaveTextContent(
      "2026-12-20T101010 — before 2026-12-26T01:28:10Z the port was miswired",
    );
    expect(screen.getByText(/50 were below 50 % throttle/)).toBeInTheDocument();
    expect(screen.queryByRole("img")).toBeNull();
    expect(screen.queryByRole("button", { name: /Download CSV/ })).toBeNull();
  });

  it("sends the throttle limit, and lists no pulls with none", async () => {
    const all = `/control/analysis/charge-air?session=${SESSION}&min_throttle=0`;
    routeControl({ [`GET ${SCALE}`]: scaleResponse(), [`GET ${all}`]: chargeResponse() });
    await open();
    fireEvent.change(screen.getByLabelText("Throttle shown"), { target: { value: "0" } });
    await press("Run");
    expect(callsTo(all)).toHaveLength(1);
    expect(screen.getByText(/Choose a throttle limit above zero/)).toBeInTheDocument();
  });

  it("asks for every listed session on a chosen calibration, by name", async () => {
    routeControl(
      {
        [`GET ${SCALE}`]: scaleResponse(),
        "GET /control/logs?include_sessions=true": LOGS,
      },
      { fallback: chargeResponse() },
    );
    await open({ sessions: [], revision: RUNNING.registry_revision! });
    await press("Run");
    const [read] = callsTo((path) => path.startsWith("/control/analysis/charge-air"));
    const names = new URL(read.path, "http://daemon").searchParams.getAll("session");
    expect(names.length).toBeGreaterThan(0);
    expect(names).toEqual(
      LOGS.logs
        .filter((log) => log.revision.revision === RUNNING.registry_revision)
        .map((log) => log.session_id),
    );
  });

  it("downloads the points shown as CSV", async () => {
    const download = vi.spyOn(browser, "downloadText").mockImplementation(() => undefined);
    routeControl({ [`GET ${SCALE}`]: scaleResponse(), [`GET ${READ}`]: chargeResponse() });
    await open();
    await press("Run");
    await press(/Download CSV/);
    const [content, filename] = download.mock.calls[0];
    expect(filename).toBe("charge-air-manufacturer-scale.csv");
    expect(content).toContain(
      "sensor_volts_measured,sensor_ratio,sensor_volts_at_5v_supply,temperature_sensor_ohms",
    );
    expect(content).toContain("# Scale used: absolute kPa = 68.235 × V");
  });

  it("saves a scale, reads it back and reruns the charts with it", async () => {
    const mine = { slope_kpa_per_v: 60, offset_kpa: -8, source: "override" } as const;
    routeControl({
      [`GET ${SCALE}`]: sequence(scaleResponse(), scaleResponse(mine)),
      [`PUT ${SCALE}`]: scaleResponse(mine),
      [`GET ${READ}`]: sequence(chargeResponse(), chargeResponse([chargeSession()], mine)),
    });
    await open();
    await press("Run");
    fireEvent.change(screen.getByLabelText("Slope (kPa per volt)"), { target: { value: "60" } });
    fireEvent.change(screen.getByLabelText("Offset (kPa at 0 V)"), { target: { value: "-8" } });
    fireEvent.change(screen.getByLabelText(/Note/), { target: { value: "gauge" } });
    await press("Save scale");
    await settle();

    expect(sentTo(SCALE, "PUT")).toEqual({
      slope_kpa_per_v: 60,
      offset_kpa: -8,
      status: "provisional",
      note: "gauge",
    });
    expect(callsTo(READ)).toHaveLength(2);
    expect(screen.getByText("Scale saved.")).toBeInTheDocument();
    expect(panel("Sensor scale")).toHaveTextContent("yours (saved)");
    expect(panel("Sensor scale")).toHaveTextContent("Built-inslope 68.235, offset -17.294");
    expect(chart(/against engine speed/)).toHaveTextContent("absolute kPa = 60 × V − 8");
    expect(screen.queryByText(/still use the previous scale/)).toBeNull();
  });

  it("validates before sending and shows the server's refusal", async () => {
    routeControl({
      [`GET ${SCALE}`]: scaleResponse(),
      [`PUT ${SCALE}`]: new HttpError(400, JSON.stringify({ detail: "slope must be 20-150" })),
    });
    await open();
    const slope = screen.getByLabelText("Slope (kPa per volt)");
    fireEvent.change(slope, { target: { value: "5" } });
    await press("Save scale");
    expect(screen.getByRole("alert")).toHaveTextContent("outside 20 to 150");
    expect(callsTo(SCALE, "PUT")).toHaveLength(0);

    fireEvent.change(slope, { target: { value: "60" } });
    await press("Save scale");
    expect(screen.getByText("slope must be 20-150")).toBeInTheDocument();
  });

  it("sends measured points and previews their line", async () => {
    routeControl({
      [`GET ${SCALE}`]: scaleResponse(),
      [`PUT ${SCALE}`]: scaleResponse({ source: "override" }),
    });
    await open();
    await press("Measured points");
    for (const [label, value] of [
      ["Point 1 volts", "1"],
      ["Point 1 absolute kPa", "50"],
      ["Point 2 volts", "2"],
      ["Point 2 absolute kPa", "110"],
    ]) {
      fireEvent.change(screen.getByLabelText(label), { target: { value } });
    }
    expect(screen.getByText(/slope of 60.00 kPa per volt and an offset of -10.00/)).toBeTruthy();
    await press("Save scale");
    expect(sentTo(SCALE, "PUT")).toEqual({
      status: "provisional",
      note: null,
      points: [
        { volts: 1, kpa: 50 },
        { volts: 2, kpa: 110 },
      ],
    });
  });

  it("reverts to the built-in scale only after a confirmation", async () => {
    routeControl({
      [`GET ${SCALE}`]: sequence(scaleResponse({ source: "override" }), scaleResponse()),
      [`DELETE ${SCALE}`]: scaleResponse(),
    });
    await open();
    await press("Revert to built-in scale");
    expect(callsTo(SCALE, "DELETE")).toHaveLength(0);
    await press("Keep it");
    await press("Revert to built-in scale");
    await press("Confirm revert");
    await settle();
    expect(callsTo(SCALE, "DELETE")).toHaveLength(1);
    expect(screen.queryByRole("button", { name: "Revert to built-in scale" })).toBeNull();
    expect(screen.getByText("Reverted to the built-in scale.")).toBeInTheDocument();
  });

  it("shows the daemon's reason when the profile has no sensor, and offers no form", async () => {
    routeControl({
      [`GET ${SCALE}`]: new HttpError(
        404,
        JSON.stringify({ detail: "this profile has no charge_air_sensor.yaml" }),
      ),
    });
    await open();
    expect(screen.getByText("this profile has no charge_air_sensor.yaml")).toBeInTheDocument();
    expect(screen.queryByRole("form")).toBeNull();
  });

  it("offers to discard a saved scale the daemon cannot read", async () => {
    const unreadable = new HttpError(
      409,
      JSON.stringify({ detail: { error: "override_unreadable", message: "cannot be read" } }),
    );
    routeControl({
      [`GET ${SCALE}`]: sequence(unreadable, scaleResponse()),
      [`DELETE ${SCALE}`]: scaleResponse(),
    });
    await open();
    expect(screen.getByText("cannot be read")).toBeInTheDocument();
    await press("Discard the saved scale");
    expect(callsTo(SCALE, "DELETE")).toHaveLength(0);
    await press("Confirm discard");
    await settle();
    expect(callsTo(SCALE, "DELETE")).toHaveLength(1);
    expect(screen.getByRole("heading", { name: "Sensor scale" })).toBeInTheDocument();
  });

  it("offers the three statuses, described, and keeps typed numbers provisional", async () => {
    routeControl({
      [`GET ${SCALE}`]: scaleResponse(),
      [`PUT ${SCALE}`]: scaleResponse({ source: "override" }),
    });
    await open();
    expect(screen.getByRole("radio", { name: /Provisional.*a guess/ })).toBeChecked();
    expect(
      screen.getByRole("radio", { name: /Manufacturer.*the sensor maker's/ }),
    ).not.toBeChecked();
    fireEvent.click(screen.getByRole("radio", { name: /Calibrated.*checked against/ }));
    await press("Save scale");
    expect(sentTo(SCALE, "PUT")).toMatchObject({ status: "calibrated" });
  });

  it("has no notice once both scales are calibrated", async () => {
    const calibrated = { status: "calibrated", temperature_status: "calibrated" } as const;
    routeControl({
      [`GET ${SCALE}`]: scaleResponse(calibrated),
      [`GET ${READ}`]: chargeResponse([chargeSession()], calibrated),
    });
    await open();
    await press("Run");
    expect(screen.queryByRole("note", { name: "Scale notice" })).toBeNull();
    expect(chart(/against engine speed/).querySelector('[data-part="notice"] text')).toBeNull();
    expect(allCalls().every((call) => call.token === "t")).toBe(true);
  });
});
