import { useId, type ReactNode } from "react";

import { fitWidth, useContainerWidth } from "../../hooks/useContainerWidth";
import {
  axisPosition,
  gappedLine,
  markerPath,
  niceAxis,
  seriesShape,
  steadyFrame,
  wrapText,
  type Axis,
} from "../../lib/chargeAirPlot";
import type { ScaleNotice } from "../../lib/chargeAir";
import { seriesVar } from "../../lib/chartTheme";
import { extent } from "../../lib/framePlot";

// Three SVG charts for the Charge air tab. Each carries its own title, axis
// titles with units, legend, provisional-scale notice and the scale used
// *inside* the image, so a screenshot of one stands on its own. Drawn at the
// container's width, not scaled, so the text stays readable on a phone.

const DEFAULT_WIDTH = 640;
const MIN_WIDTH = 280;
const LEFT = 56;
const RIGHT = 14;
const MARKER = 3;

export interface ChartText {
  title: string;
  /** Plain lines under the title: what was measured, what the markers mean. */
  subtitles: string[];
  /** What is not yet checked about the scales, set apart from the subtitles: a
   *  warning stands out, a note is quiet. */
  notices: ScaleNotice[];
  /** The scale used and other fine print, under the x axis. */
  footer: string[];
}

export interface LegendEntry {
  /** Position of the session in the result: picks color and shape. */
  index: number;
  label: string;
}

interface PlotBox {
  left: number;
  right: number;
  top: number;
}

interface Line {
  text: string;
  size: number;
  y: number;
  className: string;
  x: number;
}

/** Stack wrapped lines downwards from `y`; returns them and the next `y`. */
function stack(
  texts: readonly string[],
  y: number,
  width: number,
  size: number,
  className: string,
  x = 8,
): { lines: Line[]; bottom: number } {
  const lines: Line[] = [];
  let at = y;
  for (const text of texts) {
    // Bold lines (the title and the notice) set wider.
    const advance = className.includes("font-bold") ? 0.64 : 0.56;
    for (const part of wrapText(text, width - x - 8, size, advance)) {
      at += size + 4;
      lines.push({ text: part, size, y: at, className, x });
    }
  }
  return { lines, bottom: at };
}

function Lines({ lines, kind }: { lines: Line[]; kind: string }) {
  return (
    <g data-part={kind}>
      {lines.map((line) => (
        <text
          key={`${line.y}-${line.x}`}
          x={line.x}
          y={line.y}
          fontSize={line.size}
          className={line.className}
        >
          {line.text}
        </text>
      ))}
    </g>
  );
}

/** The image around a plot: heading, legend, the plot (from `children`, told
 *  where it starts) and the footer. */
function Figure({
  label,
  text,
  legend,
  marker,
  plotHeight,
  children,
}: {
  label: string;
  text: ChartText;
  legend: LegendEntry[];
  /** "points" draws the legend's sample as a marker, "line" as a stroke. */
  marker: "points" | "line";
  plotHeight: number;
  children: (box: PlotBox) => ReactNode;
}) {
  const [frame, measured] = useContainerWidth<HTMLDivElement>();
  const width = Math.max(MIN_WIDTH, fitWidth(measured, undefined, DEFAULT_WIDTH));
  const id = useId();

  const title = stack([text.title], 2, width, 14, "fill-fg font-bold");
  const subtitle = stack(text.subtitles, title.bottom + 2, width, 11, "fill-fg-dim");
  const noticeLines: Line[] = [];
  let y = subtitle.bottom + 4;
  for (const { level, text: words } of text.notices) {
    const tone = level === "warning" ? "fill-warn font-bold" : "fill-fg-dim";
    const block = stack([words], y, width, 11, tone);
    noticeLines.push(...block.lines);
    y = block.bottom;
  }
  y += 6;
  const rows: Array<{ entry: LegendEntry; row: ReturnType<typeof stack> }> = [];
  for (const entry of legend) {
    const row = stack([entry.label], y, width, 11, "fill-fg", 26);
    y = row.bottom;
    rows.push({ entry, row });
  }
  const top = y + 12;
  const footer = stack(text.footer, top + plotHeight + 2, width, 10, "fill-fg-dim");
  const height = footer.bottom + 8;

  return (
    <div ref={frame} className="w-full min-w-0 overflow-x-auto">
      <svg
        role="img"
        aria-label={label}
        aria-describedby={text.notices.length ? `${id}-notice` : undefined}
        width={width}
        height={height}
        className="block rounded bg-elev-2"
      >
        <Lines lines={title.lines} kind="title" />
        <Lines lines={subtitle.lines} kind="subtitle" />
        <g id={`${id}-notice`}>
          <Lines lines={noticeLines} kind="notice" />
        </g>
        {rows.map(({ entry, row }) => (
          <g key={entry.index} data-legend={entry.index}>
            {marker === "points" ? (
              <path
                data-shape={seriesShape(entry.index)}
                d={markerPath(seriesShape(entry.index), 14, row.lines[0].y - 4, 4)}
                style={{ fill: seriesVar(entry.index) }}
              />
            ) : (
              <line
                x1={6}
                x2={22}
                y1={row.lines[0].y - 4}
                y2={row.lines[0].y - 4}
                strokeWidth={2}
                style={{ stroke: seriesVar(entry.index) }}
              />
            )}
            <Lines lines={row.lines} kind="legend" />
          </g>
        ))}
        {children({ left: LEFT, right: width - RIGHT, top })}
        <Lines lines={footer.lines} kind="footer" />
      </svg>
    </div>
  );
}

function YGrid({ axis, box, height }: { axis: Axis; box: PlotBox; height: number }) {
  return (
    <g data-part="y-axis">
      {axis.ticks.map((tick) => {
        const y = axisPosition(tick, axis, box.top + height, box.top);
        return (
          <g key={tick}>
            <line x1={box.left} x2={box.right} y1={y} y2={y} className="stroke-border" />
            <text x={box.left - 4} y={y + 3} textAnchor="end" fontSize={10} className="fill-fg-dim">
              {tick.toFixed(axis.digits)}
            </text>
          </g>
        );
      })}
    </g>
  );
}

function XAxis({
  axis,
  box,
  bottom,
  title,
}: {
  axis: Axis;
  box: PlotBox;
  bottom: number;
  title: string;
}) {
  return (
    <g data-part="x-axis">
      {axis.ticks.map((tick) => {
        const x = axisPosition(tick, axis, box.left, box.right);
        return (
          <g key={tick}>
            <line x1={x} x2={x} y1={box.top} y2={bottom} className="stroke-border-soft" />
            <text x={x} y={bottom + 13} textAnchor="middle" fontSize={10} className="fill-fg-dim">
              {tick.toFixed(axis.digits)}
            </text>
          </g>
        );
      })}
      <text
        data-axis="x"
        x={(box.left + box.right) / 2}
        y={bottom + 29}
        textAnchor="middle"
        fontSize={11}
        className="fill-fg"
      >
        {title}
      </text>
    </g>
  );
}

interface ScatterPoint {
  x: number;
  y: number;
  steady: boolean;
}

export interface ScatterSeries extends LegendEntry {
  points: ScatterPoint[];
}

const SCATTER_HEIGHT = 300;
/** Room under a plot for the tick labels and the axis title. */
const X_AXIS_ROOM = 34;

/** One session's typical line, already split at the bands it has nothing in. */
export interface ScatterLine {
  index: number;
  runs: Array<
    Array<{
      x: number;
      y: number;
      /** Fed by a single pull: drawn hollow. */
      single: boolean;
      /** The marker's tooltip. */
      title: string;
    }>
  >;
}

const LINE_MARKER = 5;

/** A session's line over the points, with a dark edge so it reads on top of
 *  them, and a marker per band. */
function TypicalLine({
  line,
  x,
  y,
}: {
  line: ScatterLine;
  x: (v: number) => number;
  y: (v: number) => number;
}) {
  const color = seriesVar(line.index);
  const path = line.runs
    .map((run) =>
      run.map((p, i) => `${i ? "L" : "M"}${x(p.x).toFixed(1)},${y(p.y).toFixed(1)}`).join(""),
    )
    .join("");
  return (
    <g data-typical={line.index}>
      <path d={path} fill="none" strokeWidth={5} className="stroke-bg" />
      <path data-typical-line="" d={path} fill="none" strokeWidth={2.5} style={{ stroke: color }} />
      {line.runs.flat().map((p) => (
        <path
          key={p.x}
          data-marker={p.single ? "hollow" : "filled"}
          d={markerPath(seriesShape(line.index), x(p.x), y(p.y), LINE_MARKER)}
          strokeWidth={2}
          className={p.single ? "fill-bg" : undefined}
          style={p.single ? { stroke: color } : { stroke: color, fill: color }}
        >
          <title>{p.title}</title>
        </path>
      ))}
    </g>
  );
}

/** Points of every session on one pair of axes: steady ones solid, the rest
 *  faint, one color and one shape per session. */
export function ScatterChart({
  label,
  text,
  series,
  xTitle,
  yTitle,
  lines = [],
}: {
  label: string;
  text: ChartText;
  series: ScatterSeries[];
  xTitle: string;
  yTitle: string;
  lines?: ScatterLine[];
}) {
  // A band's center can lie past the last point in it, so the lines count too.
  const linePoints = lines.flatMap((line) => line.runs.flat());
  const marks = [...series.flatMap((s) => s.points), ...linePoints];
  const xs = extent(marks.map((p) => p.x));
  const ys =
    steadyFrame(
      series.flatMap((s) => s.points),
      linePoints.map((p) => p.y),
    ) ?? extent(marks.map((p) => p.y));
  if (!xs || !ys) {
    return (
      <p role="status" className="m-0 text-sm text-fg-dim">
        Nothing to plot for “{yTitle}”: no point has both readings.
      </p>
    );
  }
  const xAxis = niceAxis(xs[0], xs[1]);
  const yAxis = niceAxis(ys[0], ys[1]);
  const inFrame = (p: ScatterPoint) => p.steady || (p.y >= yAxis.lo && p.y <= yAxis.hi);
  const outside = series.reduce((n, s) => n + s.points.filter((p) => !inFrame(p)).length, 0);
  const framed: ChartText = outside
    ? {
        ...text,
        subtitles: [
          ...text.subtitles,
          `${outside} faint ${outside === 1 ? "point lies" : "points lie"} outside this range and ${outside === 1 ? "is" : "are"} not drawn; the download has every one.`,
        ],
      }
    : text;
  return (
    <Figure
      label={label}
      text={framed}
      legend={series}
      marker="points"
      plotHeight={SCATTER_HEIGHT + X_AXIS_ROOM}
    >
      {(box) => {
        const bottom = box.top + SCATTER_HEIGHT;
        const x = (v: number) => axisPosition(v, xAxis, box.left, box.right);
        const y = (v: number) => axisPosition(v, yAxis, bottom, box.top);
        const middle = box.top + SCATTER_HEIGHT / 2;
        return (
          <>
            <YGrid axis={yAxis} box={box} height={SCATTER_HEIGHT} />
            <XAxis axis={xAxis} box={box} bottom={bottom} title={xTitle} />
            <text
              data-axis="y"
              transform={`rotate(-90 14 ${middle})`}
              x={14}
              y={middle}
              textAnchor="middle"
              fontSize={11}
              className="fill-fg"
            >
              {yTitle}
            </text>
            {/* Every faint point under every solid one. */}
            {[false, true].map((steady) =>
              series.map((s) => (
                <path
                  key={`${s.index}-${String(steady)}`}
                  data-series={s.index}
                  data-steady={String(steady)}
                  data-points={s.points.filter((p) => p.steady === steady && inFrame(p)).length}
                  d={s.points
                    .filter((p) => p.steady === steady && inFrame(p))
                    .map((p) => markerPath(seriesShape(s.index), x(p.x), y(p.y), MARKER))
                    .join("")}
                  style={{ fill: seriesVar(s.index) }}
                  opacity={steady ? (lines.length ? 0.6 : 0.95) : 0.28}
                />
              )),
            )}
            {lines.map((line) => (
              <TypicalLine key={line.index} line={line} x={x} y={y} />
            ))}
          </>
        );
      }}
    </Figure>
  );
}

export interface PullPanel {
  id: string;
  /** The panel's axis title, with its unit; written above it. */
  title: string;
  values: Array<number | null>;
}

const PANEL_HEIGHT = 80;
const PANEL_HEAD = 18;
/** Samples further apart than this are a gap (points arrive ~10 a second). */
const MAX_GAP_S = 1;

/** One pull over time: stacked panels sharing a seconds axis, the pull itself
 *  shaded so the lead-in and lift read as such. */
export function PullChart({
  label,
  text,
  legend,
  seconds,
  duration,
  panels,
}: {
  label: string;
  text: ChartText;
  legend: LegendEntry;
  /** Seconds from the pull's start, one per sample. */
  seconds: number[];
  duration: number;
  panels: PullPanel[];
}) {
  const xs = extent(seconds);
  if (!xs) {
    return (
      <p role="status" className="m-0 text-sm text-fg-dim">
        No samples were returned for this pull.
      </p>
    );
  }
  // Fine steps, so the axis ends close to the samples.
  const xAxis = niceAxis(xs[0], xs[1], 10);
  const stackHeight = panels.length * (PANEL_HEIGHT + PANEL_HEAD);
  return (
    <Figure
      label={label}
      text={text}
      legend={[legend]}
      marker="line"
      plotHeight={stackHeight + X_AXIS_ROOM}
    >
      {(box) => {
        const x = (v: number) => axisPosition(v, xAxis, box.left, box.right);
        const bottom = box.top + stackHeight;
        return (
          <>
            {panels.map((panel, i) => {
              const top = box.top + i * (PANEL_HEIGHT + PANEL_HEAD) + PANEL_HEAD;
              const range = extent(panel.values);
              const axis = range ? niceAxis(range[0], range[1], 3) : null;
              const y = (v: number) =>
                axis ? axisPosition(v, axis, top + PANEL_HEIGHT, top) : top;
              return (
                <g key={panel.id} data-panel={panel.id}>
                  <rect
                    data-pull-window=""
                    x={x(0)}
                    width={Math.max(0, x(duration) - x(0))}
                    y={top}
                    height={PANEL_HEIGHT}
                    className="fill-fg-dim/10"
                  />
                  <text x={box.left} y={top - 5} fontSize={11} className="fill-fg">
                    {panel.title}
                  </text>
                  {axis ? (
                    <>
                      <YGrid axis={axis} box={{ ...box, top }} height={PANEL_HEIGHT} />
                      <path
                        data-line={panel.id}
                        d={gappedLine(seconds, panel.values, x, y, MAX_GAP_S)}
                        fill="none"
                        strokeWidth={2}
                        strokeLinecap="round"
                        strokeLinejoin="round"
                        style={{ stroke: seriesVar(legend.index) }}
                      />
                    </>
                  ) : (
                    <text x={box.left + 8} y={top + 24} fontSize={11} className="fill-fg-dim">
                      not recorded during this pull
                    </text>
                  )}
                </g>
              );
            })}
            <XAxis
              axis={xAxis}
              box={{ ...box, top: bottom }}
              bottom={bottom}
              title="Seconds from start of pull (pull shaded)"
            />
          </>
        );
      }}
    </Figure>
  );
}
