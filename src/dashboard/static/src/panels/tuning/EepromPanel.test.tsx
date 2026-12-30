import { render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { HttpError } from "../../api/core";
import {
  callsTo,
  click,
  resetControlRoutesAfterEach,
  routeControl,
  select,
  sequence,
  type RouteTable,
} from "../../test/controlRoutes";
import {
  COMPARISON,
  COPY_NEW,
  COPY_OLD,
  DECODED,
  NO_RECIPE,
  eepromOverview,
  eepromRead,
} from "../../test/eepromFixtures";
import { readyStatus } from "../../test/romLibraryFixtures";
import type { StatusResponse } from "../../types";
import { EepromPanel } from "./EepromPanel";

vi.mock("../../api/core", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/core")>()),
  controlJson: vi.fn(),
}));

resetControlRoutesAfterEach();

const PATH = "/control/ecu/eeprom";
const COMPARE = `${PATH}/compare?a=${COPY_OLD.id}&b=${COPY_NEW.id}`;

function show(routes: RouteTable, status: StatusResponse | null = readyStatus()) {
  routeControl(routes);
  render(<EepromPanel token="t" status={status} />);
}

const button = (name: string | RegExp) => screen.findByRole("button", { name });
const readButton = () => screen.getByRole("button", { name: "Read the EEPROM" });

describe("ECM EEPROM panel (W14.B)", () => {
  it("says there is no copy yet", async () => {
    show({ [`GET ${PATH}`]: eepromOverview() });
    expect(await screen.findByText("No copy of the EEPROM has been saved yet.")).toBeVisible();
    expect(readButton()).toBeEnabled();
    expect(screen.queryByText(/Can't read it now/)).not.toBeInTheDocument();
  });

  it("says in plain words why a read can't start", async () => {
    const engine = readyStatus({
      vehicle_state: { ...readyStatus().vehicle_state!, state: "engine_running", rpm: 800 },
    });
    show(
      {
        [`GET ${PATH}`]: eepromOverview({
          can_start: false,
          preconditions: [
            { id: "recipe", ok: true, detail: "" },
            { id: "vehicle_state", ok: false, detail: "vehicle_state is engine_running" },
            { id: "ecm_session", ok: false, detail: "the ECM session is held by rom-backup" },
          ],
        }),
      },
      engine,
    );
    const why = within(await screen.findByRole("list", { name: "Why it can't be read" }));
    expect(why.getByText(/The engine is running/)).toBeInTheDocument();
    expect(why.getByText(/CANary is busy with the ECM/)).toBeInTheDocument();
    expect(screen.queryByText(/vehicle_state|rom-backup/)).not.toBeInTheDocument();
    expect(readButton()).toBeDisabled();
  });

  it("says a vehicle without a recipe can't be read", async () => {
    show({ [`GET ${PATH}`]: NO_RECIPE });
    expect(
      await screen.findByText("CANary does not know how to read this vehicle's EEPROM."),
    ).toBeInTheDocument();
    expect(readButton()).toBeDisabled();
  });

  it("shows a failed request for the copies as a failure, not as no copies", async () => {
    show({ [`GET ${PATH}`]: new Error("pi went away") });
    expect(await screen.findByText("pi went away")).toBeInTheDocument();
    expect(screen.queryByText(/No copy of the EEPROM/)).not.toBeInTheDocument();
    expect(readButton()).toBeDisabled();
  });

  it("follows a read and opens the copy it saved", async () => {
    const running = {
      state: "running",
      phase: "reading again",
      bytes: 6144,
      bytes_total: 8192,
      preconditions: null,
      can_start: false,
    } as const;
    show({
      [`GET ${PATH}`]: sequence(
        eepromOverview(),
        eepromOverview(running),
        eepromOverview({ state: "done", copy_id: COPY_NEW.id }, [COPY_NEW]),
      ),
      [`POST ${PATH}/read`]: eepromRead({ state: "running" }),
      [`GET ${PATH}/${COPY_NEW.id}`]: DECODED,
    });
    await screen.findByText(/No copy of the EEPROM/);
    await click(readButton());
    expect(screen.getByText(/Reading a second time to check/)).toBeInTheDocument();
    expect(screen.getByRole("progressbar", { name: "EEPROM read" })).toHaveAttribute(
      "aria-valuenow",
      "75",
    );
    expect(readButton()).toBeDisabled();
    expect(
      await screen.findByText("The last read saved a copy.", {}, { timeout: 3000 }),
    ).toBeInTheDocument();
    expect(await screen.findByRole("group", { name: "Distance" })).toBeInTheDocument();
    expect(callsTo(`${PATH}/read`, "POST")).toHaveLength(1);
  });

  it("says a read was not started, and why", async () => {
    show({
      [`GET ${PATH}`]: eepromOverview(),
      [`POST ${PATH}/read`]: new HttpError(
        409,
        JSON.stringify({ detail: "an EEPROM read is running" }),
      ),
    });
    await screen.findByText(/No copy of the EEPROM/);
    await click(readButton());
    expect(screen.getByText("Not started. An EEPROM read is running.")).toBeInTheDocument();
  });

  it("says a failed read saved nothing", async () => {
    const reason = "the two reads differ in 3 bytes; nothing was kept";
    show({ [`GET ${PATH}`]: eepromOverview({ state: "failed", reason }) });
    expect(
      await screen.findByText(/The read failed, so no copy was saved. The two reads differ/),
    ).toBeInTheDocument();
  });

  it("shows a copy in words, private values only as present", async () => {
    show({
      [`GET ${PATH}`]: eepromOverview({}, [COPY_NEW]),
      [`GET ${PATH}/${COPY_NEW.id}`]: DECODED,
    });
    await click(await button(/^Show the copy from/));

    const distance = await screen.findByRole("group", { name: "Distance" });
    expect(distance).toHaveTextContent("Total distance4,096 kmInferred");
    const counters = screen.getByRole("group", { name: "Counters" });
    expect(counters).toHaveTextContent("Ignition cycles: 58Confirmed");
    expect(
      within(counters).getByRole("row", { name: "Catalytic converter, bank 1 59 60" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("group", { name: "Learned throttle, pedal and idle values" }),
    ).toHaveTextContent("Throttle sensor A, closed position101 countsConfirmed");
    const hidden = screen.getByRole("group", { name: "Private" });
    expect(hidden).toHaveTextContent("VIN: in the copy, never shown here.");
    expect(hidden).toHaveTextContent("Immobilizer data: in the copy, never shown here.Inferred");
    expect(screen.getByText("Record 0x40")).toBeInTheDocument();
    expect(screen.getByText("0x1A2B")).toBeInTheDocument();
    expect(screen.getByText("Not identified")).toBeInTheDocument();
    expect(screen.getByRole("table", { name: "Fault recording samples" })).toHaveTextContent(
      "Engine speed, rpmInferred2550",
    );
    expect(screen.getByText("Second copies the ECM keeps (1)")).toBeInTheDocument();
    expect(screen.getByRole("list", { name: "Checks" })).toHaveTextContent(
      "The VIN inside matches the one the ECM reports.",
    );
  });

  it("does not guess which counter is which, nor read an empty fault recording", async () => {
    const unchecked = {
      ...DECODED,
      copy: {
        ...COPY_NEW,
        checks: [{ id: "monitor_counters", status: "not_asked", detail: "it was not asked" }],
      },
      records: DECODED.records.map((row) =>
        row.group === "fault_recording" ? { ...row, raw: [0xffff] } : row,
      ),
    };
    show({
      [`GET ${PATH}`]: eepromOverview({}, [COPY_NEW]),
      [`GET ${PATH}/${COPY_NEW.id}`]: unchecked,
    });
    await click(await button(/^Show the copy from/));
    expect(await screen.findByText(/Which counter is which is not known/)).toBeInTheDocument();
    expect(screen.queryByText(/Ignition cycles:/)).not.toBeInTheDocument();
    expect(screen.getByText(/Nothing is recorded/)).toBeInTheDocument();
  });

  it("compares the two newest copies, listing only what differs", async () => {
    show({
      [`GET ${PATH}`]: eepromOverview({}, [COPY_NEW, COPY_OLD]),
      [`GET ${COMPARE}`]: COMPARISON,
    });
    await click(await button("Compare copies"));
    const differs = within(await screen.findByRole("list", { name: "Differences" }));
    const [distance, immobilizer] = differs.getAllByRole("listitem");
    expect(distance).toHaveTextContent("Total distanceInferredBefore4,096 kmAfter4,097 km");
    expect(immobilizer).toHaveTextContent("It changed. The value is never shown.");
    expect(screen.getByText(/2 entries differ/)).toBeInTheDocument();
  });

  it("says when two copies are the same, and asks for two different ones", async () => {
    show({
      [`GET ${PATH}`]: eepromOverview({}, [COPY_NEW, COPY_OLD]),
      [`GET ${COMPARE}`]: { ...COMPARISON, same: true, changed: [] },
    });
    await click(await button("Compare copies"));
    expect(await screen.findByText("The two copies are the same.")).toBeInTheDocument();
    select(screen.getByRole("combobox", { name: "Before" }), COPY_NEW.id);
    expect(screen.getByText("Choose two different copies.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Compare copies" })).toBeDisabled();
  });

  it("never says anything about writing the EEPROM", async () => {
    show({
      [`GET ${PATH}`]: eepromOverview({}, [COPY_NEW]),
      [`GET ${PATH}/${COPY_NEW.id}`]: DECODED,
    });
    await click(await button(/^Show the copy from/));
    await screen.findByRole("group", { name: "Distance" });
    expect(document.body.textContent).not.toMatch(/\b(write|writes|written|restore|erase)\b/i);
  });
});
