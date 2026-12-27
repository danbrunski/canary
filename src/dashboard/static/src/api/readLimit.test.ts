import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  getBinnedAnalysis,
  getCanCoverage,
  getDatasetHealth,
  getObdCoverage,
  getSessionDigest,
  getTrends,
  getTripSummary,
} from "./http";
import { getInvestigationCard, getTwinSession } from "./brain";
import { getJobResult } from "./jobs";
import {
  ANALYSIS_READ_TIMEOUT_MS,
  ANALYSIS_ROUTES,
  acceptReadLimit,
  readLimitFor,
} from "./readLimit";
import { getTuning } from "./tuning";
import {
  getCellResidency,
  getChargeAir,
  getChargeAirScale,
  getDeliveryError,
  getDyno,
  getFrame,
  getLogs,
  getPullComparison,
  getRomTrace,
  getTiming,
  getTrimSurface,
} from "./workbench";

afterEach(() => vi.unstubAllGlobals());

const CHOICE = { sessions: ["s1"], revision: null };
const DYNO = {
  road: "dyno",
  payload_kg: 100,
  induction: "na",
  ambient_temp_c: 20,
  allow_single_direction: false,
  tire_pressure_front_kpa: 220,
  tire_pressure_rear_kpa: 220,
} as unknown as Parameters<typeof getDyno>[2];

type Call = (signal: AbortSignal) => Promise<unknown>;

/** Every api function that reaches a daemon route, with that route. The
 *  analysis ones (`route` in `ANALYSIS_ROUTES`) must carry the long limit on
 *  their own request; the rest must not. */
const READS: Array<{ name: string; route: string; analysis: boolean; call: Call }> = [
  {
    name: "getFrame",
    analysis: true,
    route: "/control/sessions/{id}/frame",
    call: (s) => getFrame("t", "s1", { specs: ["a"], grid: "1s", regime: "all", offset: 0 }, s),
  },
  {
    name: "getCellResidency",
    analysis: true,
    route: "/control/sessions/{id}/cell-residency",
    call: (s) => getCellResidency("t", "s1", "fuel", s),
  },
  {
    name: "getSessionDigest",
    analysis: true,
    route: "/control/sessions/{id}/digest",
    call: (s) => getSessionDigest("t", "s1", s),
  },
  {
    name: "getTripSummary",
    analysis: true,
    route: "/sessions/{id}/trip-summary",
    call: (s) => getTripSummary("s1", s),
  },
  {
    name: "getDeliveryError",
    analysis: true,
    route: "/analysis/delivery-error",
    call: (s) => getDeliveryError("t", CHOICE, "afr", null, s),
  },
  {
    name: "getTrimSurface",
    analysis: true,
    route: "/analysis/trim-surface",
    call: (s) => getTrimSurface("t", CHOICE, s),
  },
  {
    name: "getTiming",
    analysis: true,
    route: "/analysis/timing",
    call: (s) => getTiming("t", CHOICE, s),
  },
  {
    name: "getDyno",
    analysis: true,
    route: "/analysis/dyno",
    call: (s) => getDyno("t", CHOICE, DYNO, s),
  },
  {
    name: "getPullComparison",
    analysis: true,
    route: "/analysis/pull-comparison",
    call: (s) => getPullComparison("t", "a", "b", null, s),
  },
  {
    name: "getBinnedAnalysis",
    analysis: true,
    route: "/analysis/binned",
    call: (s) => getBinnedAnalysis({ value: "v", x: "x" }, s),
  },
  {
    name: "getChargeAir",
    analysis: true,
    route: "/control/analysis/charge-air",
    call: (s) => getChargeAir("t", ["s1"], 60, s),
  },
  // Stored-sidecar, ledger, catalog and configuration reads: the short default.
  {
    name: "getChargeAirScale",
    analysis: false,
    route: "/control/charge-air/scale",
    call: (s) => getChargeAirScale("t", s),
  },
  { name: "getLogs", analysis: false, route: "/control/logs", call: (s) => getLogs("t", false, s) },
  { name: "getTuning", analysis: false, route: "/control/tuning", call: (s) => getTuning("t", s) },
  {
    name: "getDatasetHealth",
    analysis: false,
    route: "/control/datasets/health",
    call: (s) => getDatasetHealth("t", s),
  },
  { name: "getTrends", analysis: false, route: "/control/trends", call: (s) => getTrends("t", s) },
  {
    name: "getObdCoverage",
    analysis: false,
    route: "/obd/coverage",
    call: (s) => getObdCoverage(s),
  },
  {
    name: "getCanCoverage",
    analysis: false,
    route: "/can/coverage",
    call: (s) => getCanCoverage(s),
  },
  {
    name: "getRomTrace",
    analysis: false,
    route: "/control/rom/library/{id}/trace",
    call: (s) => getRomTrace("t", "a".repeat(64), s),
  },
  {
    name: "getJobResult",
    analysis: false,
    route: "/control/jobs/{id}/result",
    call: (s) => getJobResult("t", "j1", s),
  },
  {
    name: "getTwinSession",
    analysis: false,
    route: "/control/brain/twin/sessions/{id}",
    call: (s) => getTwinSession("t", "s1", s),
  },
  {
    name: "getInvestigationCard",
    analysis: false,
    route: "/control/brain/investigations/{id}/card",
    call: (s) => getInvestigationCard("t", "i1", s),
  },
];

/** Run `call` against a stub `fetch` and return the limit it declared on the
 *  signal it was given (null when it declared none). */
async function declared(call: Call): Promise<number | null> {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("{}", { status: 200 })));
  const controller = new AbortController();
  let limit: number | null = null;
  acceptReadLimit(controller.signal, (ms) => {
    limit = ms;
  });
  await call(controller.signal).catch(() => undefined);
  return limit;
}

describe("a read's timeout class belongs to its route (R28.3)", () => {
  it("is 960 s: the server's 900 s limit and a margin, so its own answer arrives first", () => {
    expect(ANALYSIS_READ_TIMEOUT_MS).toBe(960_000);
  });

  it.each(READS.map((read) => [read.name, read] as const))(
    "%s carries the limit its route's class says",
    async (_name, read) => {
      expect(await declared(read.call)).toBe(read.analysis ? ANALYSIS_READ_TIMEOUT_MS : null);
    },
  );

  it("every analysis route has an api function above, so none is declared but unchecked", () => {
    const covered = new Set(READS.filter((read) => read.analysis).map((read) => read.route));
    expect(ANALYSIS_ROUTES.filter((route) => !covered.has(route))).toEqual([]);
    expect(
      [...covered].filter((route) => !(ANALYSIS_ROUTES as readonly string[]).includes(route)),
    ).toEqual([]);
  });

  it("no api path that looks like an analysis route is missing from the table", () => {
    // Session routes the daemon answers from stored sidecars, a listing or a
    // file: not run in the analysis child, so the short default is right.
    const SHORT_SESSION_LEAVES = ["metadata", "pin", "unpin", "export", "chart", "gps"];
    const here = __dirname;
    const missing: string[] = [];
    for (const name of readdirSync(here)) {
      if (!/\.ts$/.test(name) || /\.test\./.test(name)) continue;
      const text = readFileSync(join(here, name), "utf8")
        .replace(/\/\*[\s\S]*?\*\//g, "")
        .replace(/\/\/.*$/gm, "");
      for (const match of text.matchAll(/(?:\/control)?\/analysis\/([a-z-]+)/g)) {
        // The one /analysis route that reads stored cards, not a session.
        if (match[1] === "llm-assist") continue;
        if (readLimitFor(match[0]) === null) missing.push(`${name}: ${match[0]}`);
      }
      for (const match of text.matchAll(/sessions\/\$\{[^}]*\}\/([a-z-]+)/g)) {
        if (SHORT_SESSION_LEAVES.includes(match[1])) continue;
        if (
          readLimitFor(`/sessions/x/${match[1]}`) === null &&
          readLimitFor(`/control/sessions/x/${match[1]}`) === null
        )
          missing.push(`${name}: ${match[0]}`);
      }
    }
    expect(missing).toEqual([]);
  });
});
