import { describe, expect, it } from "vitest";

import { FLASHED_TUNE, OTHER_PROGRAM, TRIED_TUNE } from "../test/ecmTuneFixtures";
import { ramState } from "../test/ramTablesFixtures";
import { readyStatus } from "../test/romLibraryFixtures";
import { flashName, flashedTune } from "./ecmTune";

const ENTRIES = [TRIED_TUNE, FLASHED_TUNE, OTHER_PROGRAM];

describe("which tune is flashed", () => {
  const status = readyStatus({ registry_revision: "ZS44A-20261229-1" });

  it("believes the ECM's own tables over the tune history", () => {
    expect(flashedTune(ENTRIES, ramState(), status)).toBe(FLASHED_TUNE);
    const unknown = { ...ramState().tables!, flashed_image_sha256: null };
    expect(flashedTune(ENTRIES, ramState({ tables: unknown }), status)).toBeUndefined();
  });

  it("goes by the history until the ECM was asked, unless the ECM contradicts it", () => {
    const state = ramState({ tables: null });
    expect(flashedTune(ENTRIES, state, status)).toBe(OTHER_PROGRAM);
    const contradicted = { ...status, calibration_matches_registry: false };
    expect(flashedTune(ENTRIES, state, contradicted)).toBeUndefined();
  });
});

it("names a flash after its tune, and a repeat of one by its time", () => {
  expect(flashName(TRIED_TUNE, ENTRIES)).toBe("Two richer");
  const again = { ...OTHER_PROGRAM, label: "ZS44A-20261229-1.OsirisROM" };
  expect(flashName(again, ENTRIES, new Date("2026-12-30T04:05:06Z"))).toBe(
    "ZS44A-20261229-1 (2026-12-30 04:05)",
  );
});
