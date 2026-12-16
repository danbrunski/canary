import { describe, expect, it } from "vitest";

import { BASE_SHA, buildRequest, buildSimResult, tablesWithAxes } from "../test/romSimFixtures";
import type { RomSimRun } from "../types/romEditor";
import { contractNote, describeSavedEdit, runStatusText, savedRunContext } from "./romSavedRuns";

const CURRENT = "a".repeat(64);
const OTHER = "b".repeat(64);

describe("contractNote", () => {
  it("says nothing when the contract is the current one", () => {
    expect(contractNote(CURRENT, CURRENT)).toBeNull();
  });

  it("states a different contract plainly, with both shas", () => {
    const note = contractNote(OTHER, CURRENT);
    expect(note?.differs).toBe(true);
    expect(note?.text).toContain(OTHER.slice(0, 12));
    expect(note?.text).toContain(CURRENT.slice(0, 12));
  });

  it("has nothing to compare for a run that stored no contract", () => {
    expect(contractNote(null, CURRENT)).toBeNull();
  });

  it("does not claim a difference when the current contract is unknown", () => {
    const note = contractNote(OTHER, null);
    expect(note?.differs).toBe(false);
    expect(note?.text).toMatch(/could not be read/);
  });
});

describe("describeSavedEdit", () => {
  it("names the table, the selector and the raw operation", () => {
    expect(
      describeSavedEdit({
        table: "fuel_compensation",
        slot: 1,
        cells: [[0, 0]],
        scale: 1.02,
        rounding: "nearest",
      }),
    ).toBe("fuel_compensation slot 1: 1 cell, scale x1.02 (nearest)");
    expect(describeSavedEdit({ table: "k_constant", all: true, add_raw: 3 })).toBe(
      "k_constant: all cells, add 3 raw",
    );
    expect(
      describeSavedEdit({
        table: "fuel_targets",
        slot: null,
        region: { rpm: [4000, 5000], units: { rpm: "rpm" } },
        set_raw: 200,
      }),
    ).toBe("fuel_targets: region rpm 4000-5000 rpm, set raw to 200");
  });
});

describe("runStatusText", () => {
  it("adds the reason of a refused run", () => {
    expect(runStatusText({ status: "ok", reason: null })).toBe("ok");
    expect(runStatusText({ status: "refused", reason: "draws_too_many" })).toBe(
      "refused: draws_too_many",
    );
  });
});

describe("savedRunContext", () => {
  const run = {
    schema_version: 1,
    run_id: "20261210T120000Z-abcdef01",
    created_utc: "2026-12-10T12:00:00.000000Z",
    canary_commit: null,
    contract_sha256: CURRENT,
    status: "ok",
    reason: null,
    result_digest: null,
    base_sha256: BASE_SHA,
    annotation: { label: null, note: null, updated_utc: null },
    request: buildRequest(),
    revision_match: { status: "matched", revision: "ZS44A-20260920" },
    response: buildSimResult(),
  } as Extract<RomSimRun, { status: "ok" }>;

  it("is built from the stored request and the stored revision, with no elapsed time invented", () => {
    const context = savedRunContext(run, "Running tune", tablesWithAxes().tables);
    expect(context.request).toBe(run.request);
    expect(context.base).toEqual({
      sha256: BASE_SHA,
      label: "Running tune",
      revision: "ZS44A-20260920",
    });
    expect(context.edits).toHaveLength(run.request.edits.length);
    expect(context.edits[0]?.tableName).toBe("fuel_compensation");
    expect(context.elapsedS).toBeNull();
  });
});
