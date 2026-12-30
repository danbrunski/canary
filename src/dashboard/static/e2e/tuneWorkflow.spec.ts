import { expect, test } from "@playwright/test";

import { FLASHED_TUNE, TRIED_TUNE, flashState } from "../src/test/ecmTuneFixtures";
import { LOADED_STATE, ramPreview, ramState } from "../src/test/ramTablesFixtures";
import { mockDaemon } from "./fixtures/mockDaemon";
import { overflowReport } from "./fixtures/overflow";
import { mockRomApi } from "./fixtures/romEditorApi";

/** W13: from the flashed tune to a changed one that is tried on the ECM and then flashed,
 *  all on the ROM Editor, on the laptop and on the phone that is in the truck. */
for (const viewport of [
  { width: 1280, height: 800 },
  { width: 412, height: 915 },
]) {
  test(`a tune is edited, tried and kept at ${viewport.width}px`, async ({ page }) => {
    await page.setViewportSize(viewport);
    await mockDaemon(page, { status: { ecu_calibration_id: "1ZS44ACAN01" } });
    const library = [FLASHED_TUNE];
    const api = await mockRomApi(page, { library });
    let ram = ramState();
    let flash = flashState();
    await page.route(/\/edits\/export$/, (route) => {
      library.unshift(TRIED_TUNE);
      return route.fulfill({ json: { entry: TRIED_TUNE, created: true, provenance: {} } });
    });
    await page.route(/\/control\/ecu\/ram-tables\/preview$/, (route) =>
      route.fulfill({ json: ramPreview() }),
    );
    await page.route(/\/control\/ecu\/ram-tables$/, (route) => {
      if (route.request().method() === "POST") ram = LOADED_STATE;
      return route.fulfill({ json: ram });
    });
    const flashes: unknown[] = [];
    await page.route(/\/control\/ecu\/flash$/, (route) => {
      if (route.request().method() === "POST") {
        flashes.push(route.request().postDataJSON());
        flash = flashState({ status: "running", detail: "erasing and programming blocks" });
      }
      return route.fulfill({ json: flash });
    });
    await page.addInitScript(() => localStorage.setItem("canary.controlToken", "ui-test"));
    const fits = async (shot: string) => {
      const report = await overflowReport(page);
      expect(report.documentWidth).toBeLessThanOrEqual(report.viewport);
      expect(report.offenders).toEqual([]);
      await page.screenshot({ path: test.info().outputPath(`${shot}.png`), fullPage: true });
    };
    const step = (name: string) =>
      page.getByRole("group", { name: "ROM Editor views" }).getByRole("button", { name });

    await page.goto("/#wb/tuning-rom-editor");
    await expect(page.getByRole("group", { name: "Flashed tune" })).toContainText("Flashed tune A");
    await fits("1-start");
    await page.getByRole("button", { name: "Edit Flashed tune A" }).click();

    const grid = page.getByRole("grid").first();
    await grid.getByRole("gridcell", { name: /^Row 1, column 1:/ }).click();
    const operation = page.getByRole("form", { name: "Operation" });
    await operation.getByLabel("Operation").selectOption("scale");
    await operation.getByLabel("Scale (%)").fill("2");
    await operation.getByLabel("Rounding").selectOption("nearest");
    await operation.getByRole("button", { name: "Apply to selection" }).click();

    await step("Try on the ECM").click();
    await page.getByRole("textbox", { name: /^Name for this tune/ }).fill("Two richer");
    await page.getByRole("button", { name: "Compare with the ECM" }).click();
    await expect(page.getByRole("group", { name: "Changes on the ECM" })).toContainText(
      "11.54 AFR",
    );
    await fits("2-compare");
    await page.getByRole("button", { name: "Load it", exact: true }).click();

    // The editor goes on from the tune the ECM now runs, with nothing left pending.
    await expect(page.getByLabel("Loaded ROM")).toContainText("Two richer");
    await expect(page.getByText(/^The ECM runs this tune/)).toBeVisible();
    await expect(step("Edits & Preview")).toHaveText("Edits & Preview");
    await page.getByRole("button", { name: "Keep it: flash…" }).click();
    await page.getByRole("group", { name: "Flash" }).getByRole("textbox").fill("1ZS44ACAN01");
    await fits("3-keep");
    await page.getByRole("button", { name: "Flash it" }).click();
    await expect(page.getByText(/^Flashing\. Leave the key on/)).toBeVisible();
    expect(flashes).toMatchObject([
      { image_sha256: TRIED_TUNE.sha256, operation: "active_calibration" },
    ]);
    flash = flashState({ status: "ok", image_sha256: TRIED_TUNE.sha256 });
    const flashed = { ...LOADED_STATE.tables!, runs_flashed_table: true, changes: [] };
    ram = ramState({ tables: { ...flashed, flashed_image_sha256: TRIED_TUNE.sha256 } });
    await expect(page.getByText("Flashed “Two richer” and checked.")).toBeVisible();
    await expect(page.getByRole("group", { name: "Flashed tune" })).toContainText("Two richer");
    await expect(page.getByRole("group", { name: "Temporary tune" })).toHaveCount(0);
    await fits("4-kept");
    expect(api.unexpected).toEqual([]);
  });
}
