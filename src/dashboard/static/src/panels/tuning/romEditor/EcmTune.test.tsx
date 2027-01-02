import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { HttpError } from "../../../api/core";
import { useEcmTune } from "../../../hooks/useEcmTune";
import {
  callsTo,
  click,
  resetControlRoutesAfterEach,
  routeControl,
  sentTo,
  type,
  type RouteTable,
} from "../../../test/controlRoutes";
import {
  FLASHED_TUNE,
  OLDER_ROM,
  OTHER_PROGRAM,
  TRIED_TUNE,
  flashState,
} from "../../../test/ecmTuneFixtures";
import { LOADED_STATE, ramPreview, ramState } from "../../../test/ramTablesFixtures";
import { TABLES, readyStatus } from "../../../test/romLibraryFixtures";
import type { EcuFlashState } from "../../../types/ecuFlash";
import type { RamTablesState } from "../../../types/ramTables";
import type { RomEdit } from "../../../types/romEditor";
import type { RomLibraryEntry } from "../../../types/romLibrary";
import { EcmTune } from "./EcmTune";
import { TryView } from "./TryView";

vi.mock("../../../api/core", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../../api/core")>()),
  controlJson: vi.fn(),
}));

const RAM = "/control/ecu/ram-tables";
const FLASH = "/control/ecu/flash";
const LIBRARY = "/control/rom/library";
const ENTRIES = [TRIED_TUNE, FLASHED_TUNE, OTHER_PROGRAM];
const EDIT: RomEdit = {
  table: "fuel_targets",
  slot: 1,
  cells: { kind: "cells", cells: [[0, 5]] },
  op: { kind: "add_raw", value: 2 },
} as unknown as RomEdit;

const actions = {
  onEdit: vi.fn(),
  onMade: vi.fn(),
  onLibraryChanged: vi.fn(async () => ({ status: "ok" }) as const),
};

interface Ecm {
  ram: RamTablesState;
  flash: EcuFlashState;
}

function route(ecm: Ecm, routes: RouteTable = {}) {
  routeControl({
    [`GET ${RAM}`]: () => ecm.ram,
    [`GET ${FLASH}`]: () => ecm.flash,
    ...Object.fromEntries(
      ENTRIES.map((entry) => [`GET ${LIBRARY}/${entry.sha256}/tables`, TABLES]),
    ),
    ...routes,
  });
}

const status = (entry: RomLibraryEntry, overrides = {}) =>
  readyStatus({ ecu_calibration_id: entry.calibration_id, ...overrides });

function Start({ runs, entries }: { runs: RomLibraryEntry; entries: RomLibraryEntry[] }) {
  return (
    <EcmTune
      token="t"
      ecm={useEcmTune("t")}
      status={status(runs, { registry_revision: runs.revision_match.revision })}
      entries={entries}
      {...actions}
    />
  );
}

/** The start screen's card over an ECM that `ecm` describes. */
function start(ecm: Ecm, routes: RouteTable = {}, runs = FLASHED_TUNE, entries = ENTRIES) {
  route(ecm, routes);
  render(<Start runs={runs} entries={entries} />);
}

const onSaved = vi.fn();

interface Opened {
  edits?: RomEdit[];
  label?: string;
  runs?: RomLibraryEntry;
  routes?: RouteTable;
}

/** The Try step with `entry` open. */
function open(
  ecm: Ecm,
  entry: RomLibraryEntry,
  { edits = [], label = "", runs = FLASHED_TUNE, routes = {} }: Opened = {},
) {
  route(ecm, routes);
  render(
    <TryView
      token="t"
      status={status(runs)}
      entry={entry}
      entries={ENTRIES}
      tables={TABLES.tables}
      edits={edits}
      label={label}
      onLabel={vi.fn()}
      onSaved={onSaved}
      onEdit={actions.onEdit}
      onLibraryChanged={actions.onLibraryChanged}
    />,
  );
}

const button = (name: string | RegExp) => screen.findByRole("button", { name });
const group = (name: string) => screen.findByRole("group", { name });

resetControlRoutesAfterEach();
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("On this ECM (W13.A1)", () => {
  it("names the flashed tune and the temporary one, and opens either", async () => {
    start({ ram: LOADED_STATE, flash: flashState() });
    expect(await group("Flashed tune")).toHaveTextContent("Flashed tune A");
    const temporary = await group("Temporary tune");
    expect(temporary).toHaveTextContent("Two richer");
    expect(temporary).toHaveTextContent("1 cell changed. If the ECM restarts, CANary loads it");
    expect(await screen.findByText(/rpm ×/)).toBeInTheDocument();
    await click(await button("Edit Two richer"));
    expect(actions.onEdit).toHaveBeenCalledWith(TRIED_TUNE.sha256);
  });

  it("drops the temporary tune only after showing what changes back", async () => {
    const ecm = { ram: LOADED_STATE, flash: flashState() };
    start(ecm, {
      [`POST ${RAM}/preview`]: ramPreview({
        live_id: "ram-cfc63167c6f0",
        target_id: "ram-23447a67e535",
        image_sha256: null,
        restores_flashed: true,
      }),
      [`POST ${RAM}`]: () => (ecm.ram = ramState()),
    });
    await click(await button("Drop it…"));
    expect(callsTo(RAM, "POST")).toHaveLength(0);
    await click(
      within(await group("Drop the temporary tune")).getByRole("button", { name: "Drop it" }),
    );
    expect(sentTo(RAM, "POST")).toEqual({
      image_sha256: null,
      confirm_target_id: "ram-23447a67e535",
    });
    await waitFor(() => expect(screen.queryByRole("group", { name: "Temporary tune" })).toBeNull());
  });

  it("keeps the tune that runs: flashes it once its ECM was typed", async () => {
    const ecm = { ram: LOADED_STATE, flash: flashState() };
    start(ecm, {
      [`POST ${FLASH}`]: () =>
        (ecm.flash = flashState({ status: "running", detail: "erasing blocks" })),
    });
    await click(await button("Keep it: flash…"));
    const form = await group("Flash");
    expect(form).toHaveTextContent("Flash “Two richer”");
    expect(form).toHaveTextContent("The way back is “Flashed tune A”.");
    const confirm = within(form).getByRole("button", { name: "Flash it" });
    expect(confirm).toBeDisabled();
    type(within(form).getByRole("textbox"), "1ZS44A00000");
    expect(confirm).toBeDisabled(); // another ECM's
    type(within(form).getByRole("textbox"), "1ZS44ACAN01");
    await click(confirm);
    expect(sentTo(FLASH, "POST")).toEqual({
      image_sha256: TRIED_TUNE.sha256,
      confirm_image_sha256: TRIED_TUNE.sha256,
      confirm_ecu: "1ZS44ACAN01",
      operation: "active_calibration",
      confirm_operation: "active_calibration",
      revision: "Two richer",
    });
    expect(await screen.findByText(/^Flashing\. Leave the key on/)).toBeInTheDocument();
    expect(await button("Keep it: flash…")).toBeDisabled();
    ecm.flash = flashState({ status: "ok", image_sha256: TRIED_TUNE.sha256 });
    expect(
      await screen.findByText("Flashed “Two richer” and checked.", {}, { timeout: 3000 }),
    ).toBeInTheDocument();
  });

  it("says to turn the key off after a flash, until the ECM has been off", async () => {
    const message = "Turn the key off for a minute before you start the engine.";
    const since = "2027-01-01T22:36:11+00:00";
    const flash = flashState({ key_off_owed: { since, message } });
    const ecm = { ram: LOADED_STATE, flash };
    start(ecm);
    // Also on a page opened after the flash, which shows no result of it.
    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(screen.queryByText(/and checked\.$/)).not.toBeInTheDocument();
    ecm.flash = flashState();
    await waitFor(() => expect(screen.queryByText(message)).not.toBeInTheDocument(), {
      timeout: 4000,
    });
  });

  it("does not offer a flash the daemon would refuse", async () => {
    const detail = "the engine is running";
    const flash = flashState({
      preconditions: [{ id: "vehicle_state", ok: false, detail }],
    });
    const tables = { ...LOADED_STATE.tables!, flashed_image_sha256: null };
    start({ ram: { ...LOADED_STATE, tables }, flash });
    await click(await button("Keep it: flash…"));
    const form = await group("Flash");
    expect(within(form).getByRole("list")).toHaveTextContent("The engine is running.");
    expect(form).toHaveTextContent("There is no way back to the tune the ECM has now");
    type(within(form).getByRole("textbox"), "1ZS44ACAN01");
    expect(within(form).getByRole("button", { name: "Flash it" })).toBeDisabled();
  });

  it("finishes a flash that stopped part-way, and starts nothing else meanwhile", async () => {
    const flash = flashState({
      status: "failed",
      detail: "block 8 was not verified",
      repair_owed: { image_sha256: TRIED_TUNE.sha256 },
    });
    start({ ram: LOADED_STATE, flash }, { [`POST ${FLASH}`]: {} });
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Leave the key on");
    expect(await button("Drop it…")).toBeDisabled();
    const finish = within(alert).getByRole("button", { name: "Finish the flash" });
    type(within(alert).getByRole("textbox"), "1ZS44ACAN01");
    expect(finish).toBeDisabled();
    await click(within(alert).getByRole("checkbox"));
    await click(finish);
    expect(sentTo(FLASH, "POST")).toMatchObject({
      image_sha256: TRIED_TUNE.sha256,
      operation: "repair",
      confirm_operation: "repair",
      stationary_attested_by: "the operator, on the dashboard",
    });
  });

  it("offers to load again a temporary tune the ECM lost, or to forget it", async () => {
    const lost = ramState({
      reload: { ...LOADED_STATE.reload!, status: "not_reloaded", detail: "the vehicle has moved" },
    });
    const ecm = { ram: lost, flash: flashState() };
    start(ecm, {
      [`POST ${RAM}/preview`]: ramPreview(),
      [`POST ${RAM}/stop-reloading`]: () => (ecm.ram = ramState()),
    });
    expect(await group("Temporary tune")).toHaveTextContent(
      "Not on the ECM now. The vehicle has moved.",
    );
    await click(await button("Load it again…"));
    expect(sentTo(`${RAM}/preview`)).toEqual({ image_sha256: TRIED_TUNE.sha256 });
    await click(await button("Forget it"));
    await waitFor(() => expect(screen.queryByRole("group", { name: "Temporary tune" })).toBeNull());
  });

  it("reads the ROM from the ECM when its tune is not stored", async () => {
    const tables = { ...ramState().tables!, flashed_image_sha256: null };
    start(
      { ram: ramState({ tables }), flash: flashState() },
      { "GET /control/rom/backup": { state: "idle" } },
    );
    expect(await group("Flashed tune")).toHaveTextContent("Not in the ROM library");
    await click(await button("Read the ROM from the ECM…"));
    expect(await screen.findByRole("heading", { name: "Back up ECU" })).toBeInTheDocument();
  });

  it("makes CANary's ROM with the tables of a tune for another program", async () => {
    const made = { ...TRIED_TUNE, label: "Truck tune (CANary ROM)" };
    start(
      { ram: ramState({ tables: null, canary_rom: false }), flash: flashState() },
      { [`POST ${LIBRARY}/${OTHER_PROGRAM.sha256}/canary-rom`]: made },
      OTHER_PROGRAM,
    );
    expect(await group("Flashed tune")).toHaveTextContent("Truck tune");
    expect(screen.queryByRole("button", { name: "Ask the ECM" })).toBeNull();
    await click(await button("Make a CANary ROM with its tables"));
    await waitFor(() => expect(actions.onMade).toHaveBeenCalledWith(made));
  });

  it("makes the ROM again when the ECM runs one from another version of CANary", async () => {
    const made = { ...TRIED_TUNE, label: "Flashed tune (CANary ROM)" };
    start(
      { ram: ramState({ tables: null, other_receiver: true }), flash: flashState() },
      { [`POST ${LIBRARY}/${OLDER_ROM.sha256}/canary-rom`]: made },
      OLDER_ROM,
      [OLDER_ROM],
    );
    expect(await screen.findByText(/runs a ROM from another version of CANary/)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Ask the ECM" })).toBeNull();
    await click(await button("Make a CANary ROM with its tables"));
    await waitFor(() => expect(actions.onMade).toHaveBeenCalledWith(made));
  });

  it.each([
    ["unknown", "Do not drive: turn the key off", /What the ECM runs is not known\. Do not/],
    ["failed", "the bus went away", /Ask the ECM what it runs before you drive/],
    ["restored", "the change failed", /^Not loaded\. The ECM runs what it ran before/],
  ] as const)("says how a load that ended %s left the ECM", async (outcome, detail, says) => {
    const last = { operation: "apply", outcome, detail, started_at: "", finished_at: "" } as const;
    start({ ram: ramState({ tables: null, last }), flash: flashState() });
    expect(await screen.findByText(says)).toBeInTheDocument();
    expect(await button("Ask the ECM")).toBeEnabled();
  });
});

describe("Try on the ECM (W13.A2)", () => {
  it("stores the pending edits as a tune, shows the change, loads it and opens it", async () => {
    const ecm = { ram: ramState(), flash: flashState() };
    const exported = { entry: TRIED_TUNE, created: true, provenance: {} };
    open(ecm, FLASHED_TUNE, {
      edits: [EDIT],
      label: "Two richer",
      routes: {
        [`POST ${LIBRARY}/${FLASHED_TUNE.sha256}/edits/export`]: exported,
        [`POST ${RAM}/preview`]: ramPreview(),
        [`POST ${RAM}`]: () => (ecm.ram = LOADED_STATE),
      },
    });
    await click(await button("Compare with the ECM"));
    expect(sentTo(`${LIBRARY}/${FLASHED_TUNE.sha256}/edits/export`)).toEqual({
      label: "Two richer",
      edits: [EDIT],
    });
    const changes = await group("Changes on the ECM");
    expect(changes).toHaveTextContent("1 cell would change (Fuel Targets 1).");
    expect(changes).toHaveTextContent("11.54 AFR");
    expect(callsTo(RAM, "POST")).toHaveLength(0);
    expect(onSaved).not.toHaveBeenCalled(); // not before the ECM runs it
    await click(within(changes).getByRole("button", { name: "Load it" }));
    expect(sentTo(RAM, "POST")).toEqual({
      image_sha256: TRIED_TUNE.sha256,
      confirm_target_id: "ram-cfc63167c6f0",
    });
    await waitFor(() => expect(onSaved).toHaveBeenCalledWith(TRIED_TUNE));
  });

  it("keeps the pending edits when the ECM did not take them", async () => {
    const ecm = { ram: ramState(), flash: flashState() };
    const last = { ...LOADED_STATE.last!, outcome: "restored", detail: "no answer" } as const;
    open(ecm, TRIED_TUNE, {
      routes: {
        [`POST ${RAM}/preview`]: ramPreview(),
        [`POST ${RAM}`]: () => (ecm.ram = ramState({ last })),
      },
    });
    await click(await button("Compare with the ECM"));
    await click(await button("Load it"));
    expect(await screen.findByText(/^Not loaded\. The ECM runs what it ran/)).toBeInTheDocument();
    expect(onSaved).not.toHaveBeenCalled();
  });

  it("asks for a name before it stores anything", async () => {
    open({ ram: ramState(), flash: flashState() }, FLASHED_TUNE, { edits: [EDIT] });
    expect(await button("Compare with the ECM")).toBeDisabled();
    expect(screen.getByLabelText(/^Name for this tune/)).toBeInTheDocument();
  });

  it.each([
    [
      "needs_a_flash: the image also changes the torque cap",
      "The image also changes the torque cap.",
    ],
    [
      "combined_lean: together, these changes take 3.10 % of the flashed tune's fuel away at 2,000 rpm and load 127 (21.4 ms). At high load the most allowed is 2 %. What adds up there: MAF curve -1.9 %, K (injector constant) -1.2 %",
      "Together, these changes take 3.10 % of the flashed tune's fuel away at 2,000 rpm and load 127 (21.4 ms). At high load the most allowed is 2 %. What adds up there: MAF curve -1.9 %, K (injector constant) -1.2 %.",
    ],
  ])("shows a refusal in plain words, without its code", async (detail, shown) => {
    open({ ram: ramState(), flash: flashState() }, TRIED_TUNE, {
      routes: { [`POST ${RAM}/preview`]: new HttpError(409, JSON.stringify({ detail })) },
    });
    await click(await button("Compare with the ECM"));
    expect(await screen.findByText(shown)).toBeInTheDocument();
  });

  it("says when there is nothing to try", async () => {
    open({ ram: ramState(), flash: flashState() }, FLASHED_TUNE);
    expect(await screen.findByText(/^This is the flashed tune/)).toBeInTheDocument();
    cleanup();
    open({ ram: LOADED_STATE, flash: flashState() }, TRIED_TUNE);
    expect(await screen.findByText(/^The ECM runs this tune/)).toBeInTheDocument();
  });

  it("says what a CANary ROM does not keep of the tune it was made from", async () => {
    const note = "This ROM has one Timing Main table. Cells that differ: 9.";
    open({ ram: ramState(), flash: flashState() }, { ...TRIED_TUNE, note });
    expect(await screen.findByText(note)).toBeInTheDocument();
  });

  it("turns a tune for another program into CANary's ROM, pending edits included", async () => {
    const saved = { ...OTHER_PROGRAM, sha256: "7".repeat(64) };
    open({ ram: ramState({ canary_rom: false }), flash: flashState() }, OTHER_PROGRAM, {
      edits: [EDIT],
      label: "Two richer",
      routes: {
        [`POST ${LIBRARY}/${OTHER_PROGRAM.sha256}/edits/export`]: {
          entry: saved,
          created: true,
          provenance: {},
        },
        [`POST ${LIBRARY}/${saved.sha256}/canary-rom`]: TRIED_TUNE,
      },
    });
    await click(await button("Make a CANary ROM with these tables"));
    await waitFor(() => expect(onSaved).toHaveBeenCalledWith(TRIED_TUNE));
  });

  it("makes a tune from another version of CANary again before it is tried", async () => {
    open({ ram: ramState(), flash: flashState() }, OLDER_ROM, {
      routes: { [`POST ${LIBRARY}/${OLDER_ROM.sha256}/canary-rom`]: TRIED_TUNE },
    });
    expect(await screen.findByText(/was made by another version of CANary/)).toBeVisible();
    await click(await button("Make a CANary ROM with these tables"));
    await waitFor(() => expect(onSaved).toHaveBeenCalledWith(TRIED_TUNE));
    cleanup();
    open({ ram: ramState({ other_receiver: true }), flash: flashState() }, TRIED_TUNE);
    expect(await screen.findByText(/It needs the current one flashed once/)).toBeVisible();
    expect(await group("Flash")).toHaveTextContent("Replace the ECM's program");
  });

  it("says before a flash when the ECM's EEPROM has no copy, and holds nothing back", async () => {
    const other = { ram: ramState({ tables: null, canary_rom: false }), runs: OTHER_PROGRAM };
    open({ ram: other.ram, flash: flashState({ eeprom_copy: false }) }, TRIED_TUNE, other);
    expect(await group("Flash")).toHaveTextContent(/no copy of this ECM's EEPROM.*does not stop/);
    cleanup();
    open({ ram: other.ram, flash: flashState() }, TRIED_TUNE, other);
    expect(await group("Flash")).not.toHaveTextContent("EEPROM");
  });

  it("puts CANary's ROM on an ECM with another program by a whole flash, asked for as one", async () => {
    open({ ram: ramState({ tables: null, canary_rom: false }), flash: flashState() }, TRIED_TUNE, {
      runs: OTHER_PROGRAM,
      routes: { [`POST ${FLASH}`]: {} },
    });
    const form = await group("Flash");
    expect(form).toHaveTextContent("Replace the ECM's program with CANary's ROM and “Two richer”");
    // Confirmed by the ECM that is there, not by the one it becomes.
    type(within(form).getByRole("textbox"), "1ZS44A00000");
    await click(within(form).getByRole("button", { name: "Flash it" }));
    expect(sentTo(FLASH, "POST")).toMatchObject({
      image_sha256: TRIED_TUNE.sha256,
      confirm_ecu: "1ZS44A00000",
      operation: "whole_image",
      confirm_operation: "whole_image",
    });
  });
});
