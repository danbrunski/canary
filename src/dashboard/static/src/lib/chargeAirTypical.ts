// The "typical" line over the boost chart (M02.5): what one drive usually made
// in each band of engine speed or airflow. Pure; no React.
//
// A plain average over a drive would let one long pull outweigh several short
// ones, and part throttle would drag it anywhere the pedal went. So: steady
// points inside pulls only, the median of each pull's points in a band, then
// the median of those. Sessions are never pooled.

import type { ChargeAirPoint, ChargeAirPull, ChargeAirSession } from "../types/chargeAir";

/** Band widths: engine speed in rpm, airflow in g/s. */
export const TYPICAL_BAND_WIDTH = { rpm: 500, airflow: 25 } as const;
export const TYPICAL_MIN_POINTS = 3;
/** Below this throttle limit boost follows the pedal and no line is drawn. */
export const TYPICAL_MIN_THROTTLE = 50;

export interface TypicalBand {
  /** The band's number: `lo` is `index * width`. */
  index: number;
  lo: number;
  hi: number;
  center: number;
  /** The median across pulls of each pull's median. */
  median: number;
  /** The lowest and highest single point. */
  min: number;
  max: number;
  points: number;
  pulls: number;
}

export function median(values: readonly number[]): number {
  const sorted = [...values].sort((a, b) => a - b);
  const mid = Math.floor(sorted.length / 2);
  return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
}

/** Which pull a time falls in, or -1. The tolerance covers the daemon's
 *  rounding of both numbers to a millisecond. */
function pullOf(t: number, pulls: readonly ChargeAirPull[]): number {
  return pulls.findIndex((p) => t >= p.start_s - 0.002 && t <= p.start_s + p.duration_s + 0.002);
}

export function typicalBands(
  session: ChargeAirSession,
  x: (point: ChargeAirPoint) => number | null,
  y: (point: ChargeAirPoint) => number | null,
  width: number,
): TypicalBand[] {
  // band number -> pull number -> that pull's values in the band
  const bands = new Map<number, Map<number, number[]>>();
  for (const point of session.points) {
    if (!point.steady) continue;
    const at = x(point);
    const value = y(point);
    if (at === null || value === null) continue;
    const pull = pullOf(point.t_s, session.pulls);
    if (pull < 0) continue;
    const index = Math.floor(at / width);
    const byPull = bands.get(index) ?? new Map<number, number[]>();
    bands.set(index, byPull);
    const values = byPull.get(pull) ?? [];
    byPull.set(pull, values);
    values.push(value);
  }
  return [...bands.entries()]
    .sort(([a], [b]) => a - b)
    .flatMap(([index, byPull]) => {
      const groups = [...byPull.values()];
      const all = groups.flat();
      if (all.length < TYPICAL_MIN_POINTS) return [];
      return [
        {
          index,
          lo: index * width,
          hi: (index + 1) * width,
          center: (index + 0.5) * width,
          median: median(groups.map(median)),
          // A loop, not a spread: a long drive's band can be very large.
          min: all.reduce((a, b) => Math.min(a, b)),
          max: all.reduce((a, b) => Math.max(a, b)),
          points: all.length,
          pulls: groups.length,
        },
      ];
    });
}

/** Runs of neighboring bands: the line is not drawn across a missing one. */
export function typicalRuns(bands: readonly TypicalBand[]): TypicalBand[][] {
  const runs: TypicalBand[][] = [];
  for (const band of bands) {
    const run = runs[runs.length - 1];
    if (run && run[run.length - 1].index === band.index - 1) run.push(band);
    else runs.push([band]);
  }
  return runs;
}
