import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { getRomSimRun, getRomSimRuns, setRomSimRunAnnotation } from "../../../api/workbench";
import {
  BASE_SHA,
  buildRequest,
  buildSimResult,
  tablesWithAxes,
} from "../../../test/romSimFixtures";
import type { RomSimRun, RomSimRunList, RomSimRunRow } from "../../../types/romEditor";
import { SavedRuns } from "./SavedRuns";

vi.mock("../../../api/workbench", () => ({
  getRomSimRuns: vi.fn(),
  getRomSimRun: vi.fn(),
  setRomSimRunAnnotation: vi.fn(),
}));

const CURRENT = "a".repeat(64);
const OLD_CONTRACT = "b".repeat(64);
const TABLES = tablesWithAxes().tables;

function row(over: Partial<RomSimRunRow> & { run_id: string }): RomSimRunRow {
  return {
    schema_version: 1,
    created_utc: "2026-12-10T12:00:00.000000Z",
    canary_commit: "f".repeat(40),
    contract_sha256: CURRENT,
    status: "ok",
    reason: null,
    result_digest: "d".repeat(64),
    base_sha256: BASE_SHA,
    annotation: { label: null, note: null, updated_utc: null },
    edit_summary: "light load 2 % richer: 1 edit (fuel_compensation)",
    ...over,
  };
}

function listOf(runs: RomSimRunRow[], current: string | null = CURRENT): RomSimRunList {
  return {
    runs,
    count: runs.length,
    unreadable: [],
    base_sha256: BASE_SHA,
    current_contract_sha256: current,
    current_contract_unavailable: null,
  };
}

function okRun(header: RomSimRunRow): RomSimRun {
  const rest: Partial<RomSimRunRow> = { ...header };
  delete rest.edit_summary;
  return {
    ...(rest as Omit<RomSimRunRow, "edit_summary">),
    request: buildRequest(),
    revision_match: { status: "matched", revision: "ZS44A-20260920" },
    status: "ok",
    response: buildSimResult(),
  };
}

function show(settled = 0) {
  return render(
    <SavedRuns
      token="t"
      sha={BASE_SHA}
      baseLabel="Running tune"
      tables={TABLES}
      settled={settled}
    />,
  );
}

beforeEach(() => {
  vi.mocked(getRomSimRuns).mockReset();
  vi.mocked(getRomSimRun).mockReset();
  vi.mocked(setRomSimRunAnnotation).mockReset();
});
afterEach(cleanup);

describe("the saved runs list", () => {
  it("lists time, label, edit summary and status, in the order the daemon gave", async () => {
    vi.mocked(getRomSimRuns).mockResolvedValue(
      listOf([
        row({
          run_id: "20261210T130000Z-00000002",
          annotation: { label: "candidate for flash 20261215", note: null, updated_utc: null },
        }),
        row({
          run_id: "20261210T120000Z-00000001",
          status: "refused",
          reason: "draws_too_many",
          contract_sha256: null,
        }),
      ]),
    );
    show();
    const list = await screen.findByRole("list", { name: "Saved runs" });
    const items = within(list).getAllByRole("listitem");
    expect(items).toHaveLength(2);
    expect(items[0]).toHaveTextContent("candidate for flash 20261215");
    expect(items[0]).toHaveTextContent("light load 2 % richer: 1 edit (fuel_compensation)");
    expect(items[0]).toHaveTextContent("ok");
    expect(items[1]).toHaveTextContent("no label");
    expect(items[1]).toHaveTextContent("refused: draws_too_many");
    expect(getRomSimRuns).toHaveBeenCalledWith("t", BASE_SHA, expect.anything());
  });

  it("says plainly when there are none", async () => {
    vi.mocked(getRomSimRuns).mockResolvedValue(listOf([]));
    show();
    expect(await screen.findByText(/No saved runs for this base yet/)).toBeInTheDocument();
  });

  it("names a run directory it could not read", async () => {
    vi.mocked(getRomSimRuns).mockResolvedValue({
      ...listOf([]),
      unreadable: [{ run_id: "20261209T000000Z-deadbeef", error: "ValueError" }],
    });
    show();
    expect(await screen.findByText(/20261209T000000Z-deadbeef/)).toBeInTheDocument();
  });

  it("reads the list again when a simulate comes back", async () => {
    vi.mocked(getRomSimRuns).mockResolvedValue(listOf([]));
    const { rerender } = show(0);
    await screen.findByText(/No saved runs/);
    expect(getRomSimRuns).toHaveBeenCalledTimes(1);
    rerender(
      <SavedRuns token="t" sha={BASE_SHA} baseLabel="Running tune" tables={TABLES} settled={1} />,
    );
    await waitFor(() => expect(getRomSimRuns).toHaveBeenCalledTimes(2));
  });
});

describe("opening a saved run", () => {
  it("shows the stored result read-only, without recompute, and says so", async () => {
    const header = row({
      run_id: "20261210T120000Z-00000001",
      annotation: { label: "before flash", note: null, updated_utc: null },
    });
    vi.mocked(getRomSimRuns).mockResolvedValue(listOf([header]));
    vi.mocked(getRomSimRun).mockResolvedValue(okRun(header));
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Open" }));
    const saved = await screen.findByRole("region", { name: "Saved run" });
    expect(
      within(saved).getByText(/Read-only: this is what the simulator said then/),
    ).toBeVisible();
    // The existing result view, fed from the stored response.
    expect(within(saved).getByRole("region", { name: "Simulation result" })).toBeVisible();
    expect(within(saved).getByText("not recorded for a saved run")).toBeVisible();
    expect(getRomSimRun).toHaveBeenCalledWith("t", "20261210T120000Z-00000001", expect.anything());
    // No form to run anything from a saved run.
    expect(within(saved).queryByRole("button", { name: /Run simulation/ })).toBeNull();
  });

  it("notes a different contract without hiding the run", async () => {
    const header = row({ run_id: "20261210T120000Z-00000001", contract_sha256: OLD_CONTRACT });
    vi.mocked(getRomSimRuns).mockResolvedValue(listOf([header]));
    vi.mocked(getRomSimRun).mockResolvedValue(okRun(header));
    show();
    const item = await screen.findByRole("listitem");
    expect(item).toHaveTextContent("other contract");
    fireEvent.click(within(item).getByRole("button", { name: "Open" }));
    const saved = await screen.findByRole("region", { name: "Saved run" });
    expect(
      within(saved).getByText(
        new RegExp(`Made under simulator contract ${OLD_CONTRACT.slice(0, 12)}`),
      ),
    ).toBeVisible();
    expect(within(saved).getByRole("region", { name: "Simulation result" })).toBeVisible();
  });

  it("shows no contract note when the run's contract is the current one", async () => {
    const header = row({ run_id: "20261210T120000Z-00000001" });
    vi.mocked(getRomSimRuns).mockResolvedValue(listOf([header]));
    vi.mocked(getRomSimRun).mockResolvedValue(okRun(header));
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Open" }));
    await screen.findByRole("region", { name: "Saved run" });
    expect(screen.queryByText(/Made under simulator contract/)).toBeNull();
    expect(screen.queryByText("other contract")).toBeNull();
  });

  it("shows a refused run's reason, with no result view", async () => {
    const header = row({
      run_id: "20261210T120000Z-00000001",
      status: "refused",
      reason: "draws_too_many",
      contract_sha256: null,
    });
    vi.mocked(getRomSimRuns).mockResolvedValue(listOf([header]));
    vi.mocked(getRomSimRun).mockResolvedValue({
      ...okRun(header),
      status: "refused",
      response: {
        error: "sim_refused",
        kind: "simulation",
        reason: "draws_too_many",
        message: "3000 draws; at most 2000",
      },
    });
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Open" }));
    const saved = await screen.findByRole("region", { name: "Saved run" });
    expect(within(saved).getByText("The simulator refused: draws_too_many")).toBeVisible();
    expect(within(saved).getByText("3000 draws; at most 2000")).toBeVisible();
    expect(within(saved).queryByRole("region", { name: "Simulation result" })).toBeNull();
  });

  it("closes again", async () => {
    const header = row({ run_id: "20261210T120000Z-00000001" });
    vi.mocked(getRomSimRuns).mockResolvedValue(listOf([header]));
    vi.mocked(getRomSimRun).mockResolvedValue(okRun(header));
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Open" }));
    await screen.findByRole("region", { name: "Saved run" });
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("region", { name: "Saved run" })).toBeNull();
  });
});

describe("the label and note", () => {
  it("are saved as a pair, and the list is read again", async () => {
    const header = row({ run_id: "20261210T120000Z-00000001" });
    vi.mocked(getRomSimRuns).mockResolvedValue(listOf([header]));
    vi.mocked(getRomSimRun).mockResolvedValue(okRun(header));
    vi.mocked(setRomSimRunAnnotation).mockResolvedValue({
      run_id: header.run_id,
      annotation: { label: "flash 20261215", note: null, updated_utc: "2026-12-10T13:00:00Z" },
    });
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Open" }));
    const saved = await screen.findByRole("region", { name: "Saved run" });
    const save = within(saved).getByRole("button", { name: "Save label and note" });
    expect(save).toBeDisabled();
    fireEvent.change(within(saved).getByLabelText("Label"), {
      target: { value: "  flash 20261215 " },
    });
    expect(save).toBeEnabled();
    fireEvent.click(save);
    await waitFor(() =>
      expect(setRomSimRunAnnotation).toHaveBeenCalledWith("t", header.run_id, {
        label: "flash 20261215",
        note: null,
      }),
    );
    await waitFor(() => expect(getRomSimRuns).toHaveBeenCalledTimes(2));
  });
});
