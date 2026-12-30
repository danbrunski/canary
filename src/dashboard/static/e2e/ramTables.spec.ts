import { expect, test } from "@playwright/test";

import { LOADED_STATE, ramPreview, ramState } from "../src/test/ramTablesFixtures";
import { ENTRY_TUNED, TABLES } from "../src/test/romLibraryFixtures";
import { mockDaemon } from "./fixtures/mockDaemon";
import { overflowReport } from "./fixtures/overflow";

/** W11.C6: an image's tables are previewed, loaded into the ECM's RAM and shown running,
 *  on the laptop and on the phone that is in the truck. */
for (const viewport of [
  { width: 1280, height: 800 },
  { width: 412, height: 915 },
]) {
  test(`RAM tables are previewed and loaded at ${viewport.width}px`, async ({ page }) => {
    await page.setViewportSize(viewport);
    await mockDaemon(page, { status: { ecu_calibration_id: ENTRY_TUNED.calibration_id } });
    let state = ramState();
    await page.route(/\/control\/rom\/library(\?|$)/, (route) =>
      route.fulfill({ json: { entries: [ENTRY_TUNED], count: 1 } }),
    );
    await page.route(/\/control\/rom\/library\/[0-9a-f]+\/tables(\?|$)/, (route) =>
      route.fulfill({ json: TABLES }),
    );
    await page.route(/\/control\/ecu\/ram-tables\/preview$/, (route) =>
      route.fulfill({ json: ramPreview() }),
    );
    await page.route(/\/control\/ecu\/ram-tables$/, (route) => {
      if (route.request().method() === "POST") state = LOADED_STATE;
      return route.fulfill({ json: state });
    });
    await page.addInitScript(() => localStorage.setItem("canary.controlToken", "ui-test"));
    await page.goto("/#wb/tuning-ram-tables");

    await expect(page.getByText("Its flashed tables.")).toBeVisible();
    await page.getByLabel("Tables from").selectOption({ label: "Running tune" });
    await page.getByRole("button", { name: "Preview changes" }).click();
    await expect(page.getByRole("group", { name: "Preview" })).toContainText("11.54 AFR");
    const report = await overflowReport(page);
    expect(report.documentWidth).toBeLessThanOrEqual(report.viewport);
    expect(report.offenders).toEqual([]);

    await page.getByRole("button", { name: "Load 1 cell" }).click();
    await expect(page.getByText("Running tune: 1 cell changed from flash.")).toBeVisible();
  });
}
