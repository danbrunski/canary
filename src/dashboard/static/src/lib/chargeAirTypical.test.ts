import { describe, expect, it } from "vitest";

import { chargePoint, chargeSession } from "../test/chargeAirFixtures";
import type { ChargeAirPoint, ChargeAirSession } from "../types/chargeAir";
import { median, typicalBands, typicalRuns } from "./chargeAirTypical";

const rpm = (p: ChargeAirPoint) => p.rpm;
const boost = (p: ChargeAirPoint) => p.boost_kpa;

/** `n` steady points from `t`, a tenth of a second apart. */
function run(t: number, n: number, over: Partial<ChargeAirPoint>): ChargeAirPoint[] {
  return Array.from({ length: n }, (_, i) => chargePoint({ t_s: t + i / 10, rpm: 3200, ...over }));
}
const pull = (start_s: number) => ({
  start_s,
  duration_s: 3,
  peak_rpm: null,
  peak_boost_kpa: null,
});
const session = (points: ChargeAirPoint[], starts = [10, 20]): ChargeAirSession =>
  chargeSession({ points, pulls: starts.map(pull) });
const bands = (s: ChargeAirSession) => typicalBands(s, rpm, boost, 500);

describe("typicalBands", () => {
  it("takes each pull's median first, so a long pull does not outweigh a short one", () => {
    const points = [...run(10, 25, { boost_kpa: 20 }), ...run(20, 3, { boost_kpa: 30 })];
    expect(median(points.map((p) => p.boost_kpa!))).toBe(20);
    expect(bands(session(points))).toEqual([
      {
        index: 6,
        lo: 3000,
        hi: 3500,
        center: 3250,
        median: 25,
        min: 20,
        max: 30,
        points: 28,
        pulls: 2,
      },
    ]);
  });

  it("needs three steady points in a band", () => {
    expect(bands(session(run(10, 2, { boost_kpa: 20 })))).toEqual([]);
    expect(bands(session(run(10, 3, { boost_kpa: 20 })))).toMatchObject([{ points: 3, pulls: 1 }]);
  });

  it("leaves out unsteady points, missing readings and points outside a pull", () => {
    const points = [
      ...run(10, 3, { boost_kpa: 20 }),
      ...run(11, 3, { boost_kpa: 90, steady: false }),
      ...run(12, 3, { boost_kpa: null }),
      ...run(12.5, 3, { boost_kpa: 90, rpm: null }),
      ...run(50, 3, { boost_kpa: 90 }),
    ];
    expect(bands(session(points))).toMatchObject([{ median: 20, max: 20, points: 3 }]);
  });

  it("breaks the line at a missing band", () => {
    const points = [
      ...run(10, 3, { rpm: 3100, boost_kpa: 20 }),
      ...run(10.5, 3, { rpm: 3600, boost_kpa: 22 }),
      ...run(11, 3, { rpm: 4600, boost_kpa: 26 }),
    ];
    const runs = typicalRuns(bands(session(points)));
    expect(runs.map((r) => r.map((b) => b.center))).toEqual([[3250, 3750], [4750]]);
  });

  it("reads one session at a time", () => {
    const one = session(run(10, 3, { boost_kpa: 20 }));
    const other = session(run(10, 3, { boost_kpa: 30 }));
    expect([one, other].map((s) => bands(s)[0].median)).toEqual([20, 30]);
  });
});
