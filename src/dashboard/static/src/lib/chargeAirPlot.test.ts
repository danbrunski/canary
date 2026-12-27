import { describe, expect, it } from "vitest";

import {
  SHAPES,
  gappedLine,
  markerPath,
  niceAxis,
  seriesShape,
  steadyFrame,
  wrapText,
} from "./chargeAirPlot";

describe("chart geometry", () => {
  it("frames a chart by its steady points and the line, and not by a pedal coming up", () => {
    const steady = Array.from({ length: 10 }, (_, i) => ({ y: 4 + i / 10, steady: true }));
    const lift = { y: -9, steady: false };
    expect(steadyFrame([...steady, lift])).toEqual([4, 4.9]);
    expect(steadyFrame([...steady, lift], [5.2])).toEqual([4, 5.2]);
    // Too few to frame by: the caller falls back to every point.
    expect(steadyFrame([...steady.slice(1), lift])).toBeNull();
  });

  it("puts ticks on round steps around the data", () => {
    expect(niceAxis(0.4, 4.9)).toMatchObject({ lo: 0, hi: 5, ticks: [0, 1, 2, 3, 4, 5] });
    expect(niceAxis(1800, 5100).ticks).toEqual([1000, 2000, 3000, 4000, 5000, 6000]);
    expect(niceAxis(1.0, 1.4).digits).toBe(1);
    const flat = niceAxis(13, 13);
    expect(flat.lo).toBeLessThan(13);
    expect(flat.hi).toBeGreaterThan(13);
  });

  it("lifts the pen at a missing value and across a time gap", () => {
    const id = (v: number) => v;
    expect(gappedLine([0, 0.1, 0.2, 0.3, 5], [1, 2, null, 4, 5], id, id, 1)).toBe(
      "M0.0,1.0L0.1,2.0M0.3,4.0M5.0,5.0",
    );
  });

  it("gives each session a different closed marker", () => {
    const paths = SHAPES.map((shape) => markerPath(shape, 10, 10, 3));
    expect(new Set(paths).size).toBe(SHAPES.length);
    for (const path of paths) expect(path).toMatch(/^M.*Z$/);
    expect(seriesShape(SHAPES.length)).toBe(SHAPES[0]);
  });

  it("wraps a long notice into lines that fit", () => {
    const lines = wrapText("one two three four five six seven eight nine ten", 120, 11);
    expect(lines.length).toBeGreaterThan(1);
    expect(lines.join(" ")).toBe("one two three four five six seven eight nine ten");
    for (const line of lines) expect(line.length).toBeLessThanOrEqual(19);
  });
});
