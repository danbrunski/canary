// Geometry for the Charge air charts: axis ticks, marker shapes, gap-aware
// lines and the line wrapping SVG text does not do for itself. Numbers in,
// strings out; no React.

export interface Axis {
  lo: number;
  hi: number;
  ticks: number[];
  /** Decimals a tick label needs. */
  digits: number;
}

/** Fewer steady points than this say too little to frame a chart by. */
export const FRAME_MIN_STEADY = 10;

/** The vertical range the steady points (and any `also` values) need, or null
 *  when there are too few of them. A handful of points caught while the pedal
 *  was coming up reach deep vacuum, and a chart framed by those squashes the
 *  boost it is for into a line. */
export function steadyFrame(
  points: readonly { y: number; steady: boolean }[],
  also: readonly number[] = [],
): [number, number] | null {
  const steady = points.filter((p) => p.steady).map((p) => p.y);
  if (steady.length < FRAME_MIN_STEADY) return null;
  return [...steady, ...also].reduce<[number, number]>(
    ([lo, hi], y) => [Math.min(lo, y), Math.max(hi, y)],
    [Infinity, -Infinity],
  );
}

/** An axis on round steps (1, 2, 2.5 or 5 times a power of ten) that contains
 *  `lo`..`hi` in about `count` intervals. A single value gets a unit either
 *  side. */
export function niceAxis(lo: number, hi: number, count = 5): Axis {
  if (!(hi > lo)) {
    const pad = Math.abs(lo) * 0.05 || 1;
    return niceAxis(lo - pad, lo + pad, count);
  }
  const raw = (hi - lo) / count;
  const power = 10 ** Math.floor(Math.log10(raw));
  const unit = [1, 2, 2.5, 5, 10].find((m) => m * power >= raw * 0.999) ?? 10;
  const step = unit * power;
  const first = Math.floor(lo / step + 1e-9);
  const last = Math.ceil(hi / step - 1e-9);
  const digits = Math.max(0, -Math.floor(Math.log10(step) + 1e-9)) + (unit === 2.5 ? 1 : 0);
  const ticks: number[] = [];
  for (let i = first; i <= last; i++) ticks.push(Number((i * step).toFixed(digits)));
  return { lo: ticks[0], hi: ticks[ticks.length - 1], ticks, digits };
}

export function axisPosition(value: number, axis: Axis, from: number, to: number): number {
  return from + ((value - axis.lo) / (axis.hi - axis.lo)) * (to - from);
}

/** Marker shapes, so sessions differ by more than color. Five of them against
 *  six series colors, so a pairing repeats only after thirty sessions. */
export const SHAPES = ["circle", "square", "triangle", "diamond", "plus"] as const;
export type Shape = (typeof SHAPES)[number];

export function seriesShape(index: number): Shape {
  return SHAPES[index % SHAPES.length];
}

/** One marker centered at (x, y) as a closed sub-path, so a series of thousands
 *  is one `<path>`. */
export function markerPath(shape: Shape, x: number, y: number, r: number): string {
  const p = (dx: number, dy: number) => `${(x + dx).toFixed(1)},${(y + dy).toFixed(1)}`;
  switch (shape) {
    case "circle":
      return `M${p(-r, 0)}a${r},${r} 0 1,0 ${2 * r},0a${r},${r} 0 1,0 ${-2 * r},0Z`;
    case "square":
      return `M${p(-r, -r)}L${p(r, -r)}L${p(r, r)}L${p(-r, r)}Z`;
    case "triangle":
      return `M${p(0, -r * 1.25)}L${p(r * 1.15, r * 0.85)}L${p(-r * 1.15, r * 0.85)}Z`;
    case "diamond":
      return `M${p(0, -r * 1.35)}L${p(r * 1.35, 0)}L${p(0, r * 1.35)}L${p(-r * 1.35, 0)}Z`;
    case "plus": {
      const a = r * 0.45;
      const b = r * 1.25;
      return (
        `M${p(-a, -b)}L${p(a, -b)}L${p(a, -a)}L${p(b, -a)}L${p(b, a)}L${p(a, a)}` +
        `L${p(a, b)}L${p(-a, b)}L${p(-a, a)}L${p(-b, a)}L${p(-b, -a)}L${p(-a, -a)}Z`
      );
    }
  }
}

/** A line through (x, y) pairs that lifts the pen at a missing value and where
 *  samples are more than `maxGap` apart: a gap is drawn as a gap. */
export function gappedLine(
  xs: readonly number[],
  ys: ReadonlyArray<number | null>,
  toX: (v: number) => number,
  toY: (v: number) => number,
  maxGap: number,
): string {
  let out = "";
  let previous: number | null = null;
  xs.forEach((x, i) => {
    const y = ys[i];
    if (y === null) {
      previous = null;
      return;
    }
    const move = previous === null || x - previous > maxGap;
    out += `${move ? "M" : "L"}${toX(x).toFixed(1)},${toY(y).toFixed(1)}`;
    previous = x;
  });
  return out;
}

/** Break `text` into lines that fit `width` at `fontSize`, by words. `advance`
 *  is the average width of a character as a share of the font size; bold and
 *  capitals run wider than the default. */
export function wrapText(text: string, width: number, fontSize: number, advance = 0.56): string[] {
  const max = Math.max(12, Math.floor(width / (fontSize * advance)));
  const lines: string[] = [];
  let line = "";
  for (const word of text.split(/\s+/).filter(Boolean)) {
    if (line && line.length + 1 + word.length > max) {
      lines.push(line);
      line = word;
    } else {
      line = line ? `${line} ${word}` : word;
    }
  }
  if (line) lines.push(line);
  return lines;
}
