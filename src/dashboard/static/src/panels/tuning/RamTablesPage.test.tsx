import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { HttpError } from "../../api/core";
import {
  callsTo,
  click,
  resetControlRoutesAfterEach,
  routeControl,
  select,
  sentTo,
  type RouteTable,
} from "../../test/controlRoutes";
import { LOADED_STATE, ramPreview, ramState } from "../../test/ramTablesFixtures";
import {
  ENTRY_K106,
  ENTRY_TUNED,
  SHA_K106,
  SHA_TUNED,
  TABLES,
  readyStatus,
} from "../../test/romLibraryFixtures";
import type { RamTablesState } from "../../types/ramTables";
import { RamTablesPage } from "./RamTablesPage";

vi.mock("../../api/core", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/core")>()),
  controlJson: vi.fn(),
}));

const PATH = "/control/ecu/ram-tables";
const OTHER = { ...ENTRY_K106, calibration_id: "1ZS02C00000" };

/** The page over a daemon whose state is `state()`; the ECM runs the tuned image's program. */
function open(state: () => RamTablesState, routes: RouteTable = {}) {
  routeControl({
    [`GET ${PATH}`]: state,
    "GET /control/rom/library": { entries: [ENTRY_TUNED, OTHER] },
    [`GET /control/rom/library/${SHA_TUNED}/tables`]: TABLES,
    ...routes,
  });
  const onNavigate = vi.fn();
  render(
    <RamTablesPage
      token="t"
      status={readyStatus({ ecu_calibration_id: "1ZS44A00000" })}
      onNavigate={onNavigate}
    />,
  );
  return { onNavigate };
}

const button = (name: string | RegExp) => screen.getByRole("button", { name });

resetControlRoutesAfterEach();
afterEach(cleanup);

describe("RAM Tables page (W11.C6)", () => {
  it("previews an image, loads exactly what was previewed, and shows it running", async () => {
    let state = ramState();
    open(() => state, {
      [`POST ${PATH}/preview`]: ramPreview(),
      [`POST ${PATH}`]: () => (state = LOADED_STATE),
    });
    expect(await screen.findByText("Its flashed tables.")).toBeInTheDocument();
    expect(button(/^Go back to the flashed tables/)).toBeDisabled();

    select(await screen.findByLabelText("Tables from"), SHA_TUNED);
    await click(button("Preview changes"));
    const preview = await screen.findByRole("group", { name: "Preview" });
    expect(preview).toHaveTextContent("1 cell would change (Fuel Targets 1).");
    expect(await within(preview).findByText(/rpm ×/)).toBeInTheDocument();
    expect(preview).toHaveTextContent("11.69 AFR");
    expect(preview).toHaveTextContent("11.54 AFR");
    expect(callsTo(PATH, "POST")).toHaveLength(0); // looking sends nothing

    await click(within(preview).getByRole("button", { name: "Load 1 cell" }));
    expect(sentTo(PATH, "POST")).toEqual({
      image_sha256: SHA_TUNED,
      confirm_target_id: "ram-cfc63167c6f0",
    });
    expect(await screen.findByText("Running tune: 1 cell changed from flash.")).toBeInTheDocument();
    expect(screen.getByText("Loaded, and read back from the ECM.")).toBeInTheDocument();
    expect(screen.queryByRole("group", { name: "Preview" })).toBeNull();
  });

  it("goes back to the flashed tables through the same preview", async () => {
    let state = LOADED_STATE;
    open(() => state, {
      [`POST ${PATH}/preview`]: ramPreview({
        live_id: "ram-cfc63167c6f0",
        target_id: "ram-23447a67e535",
        image_sha256: null,
        restores_flashed: true,
      }),
      [`POST ${PATH}`]: () => (state = ramState()),
    });
    await screen.findByText(/CANary loads these again/);
    await click(button(/^Go back to the flashed tables/));
    expect(sentTo(`${PATH}/preview`)).toEqual({ image_sha256: null });
    await click(await screen.findByRole("button", { name: "Go back to flashed" }));
    expect(sentTo(PATH, "POST")).toEqual({
      image_sha256: null,
      confirm_target_id: "ram-23447a67e535",
    });
    expect(await screen.findByText("Its flashed tables.")).toBeInTheDocument();
  });

  it("drops a preview once the ECM runs something else", async () => {
    let state = ramState();
    open(() => state, {
      [`POST ${PATH}/preview`]: ramPreview(),
      [`POST ${PATH}/read`]: () => (state = LOADED_STATE),
    });
    select(await screen.findByLabelText("Tables from"), SHA_TUNED);
    await click(button("Preview changes"));
    await screen.findByRole("group", { name: "Preview" });
    await click(button("Read from the ECM"));
    await waitFor(() => expect(screen.queryByRole("group", { name: "Preview" })).toBeNull());
  });

  it("shows a refusal in plain words, without its code", async () => {
    open(() => ramState(), {
      [`POST ${PATH}/preview`]: new HttpError(
        409,
        JSON.stringify({ detail: "needs_a_flash: the image also changes the torque cap" }),
      ),
    });
    select(await screen.findByLabelText("Tables from"), SHA_TUNED);
    await click(button("Preview changes"));
    expect(await screen.findByText("The image also changes the torque cap.")).toBeInTheDocument();
    expect(screen.queryByRole("group", { name: "Preview" })).toBeNull();
  });

  it("offers nothing to load until the ECM was read, and only its own program's images", async () => {
    const { onNavigate } = open(() => ramState({ tables: null }));
    expect(await screen.findByText("Read the tables from the ECM first.")).toBeInTheDocument();
    const choice = await screen.findByLabelText("Tables from");
    await within(choice).findByRole("option", { name: "Running tune" });
    expect(choice.querySelector(`option[value="${SHA_K106}"]`)).toBeNull();
    expect(screen.getByText(/1 image is not listed/)).toBeInTheDocument();
    select(choice, SHA_TUNED);
    expect(button("Preview changes")).toBeDisabled();
    await click(button("Open the ROM Editor"));
    expect(onNavigate).toHaveBeenCalledWith("tuning-rom-editor");
  });

  it.each([
    [
      "apply",
      "unknown",
      "Do not drive: turn the key off",
      /What the ECM runs is not known\. Do not/,
    ],
    ["apply", "failed", "the bus went away", /Read the ECM's tables before you drive/],
    ["apply", "restored", "the change failed", /^Not loaded\. The ECM runs what it ran before/],
    ["read", "failed", "no answer", "Not read. No answer."],
  ] as const)(
    "says how a %s that ended %s left the ECM",
    async (operation, outcome, detail, says) => {
      const last = { operation, outcome, detail, started_at: "", finished_at: "" };
      open(() => ramState({ tables: null, last }));
      expect(await screen.findByText(says)).toBeInTheDocument();
    },
  );

  it("stops reloading when told to", async () => {
    let state = LOADED_STATE;
    open(() => state, {
      [`POST ${PATH}/stop-reloading`]: () =>
        (state = { ...LOADED_STATE, reload: ramState().reload }),
    });
    await click(await screen.findByRole("button", { name: "Stop reloading after a restart" }));
    expect(await screen.findByText(/An ECM restart loads the flashed tables/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Stop reloading/ })).toBeNull();
  });
});
