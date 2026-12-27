import { useCallback, useId, useRef, useState } from "react";

import { getChargeAir, getChargeAirScale, getLogs } from "../../api/workbench";
import { Panel } from "../../components/Panel";
import { SegmentedControl } from "../../components/SegmentedControl";
import { TableScroll } from "../../components/TableScroll";
import { useControlResource } from "../../hooks/useControlResource";
import { useAnalysisRun } from "../../hooks/useWorkbench";
import {
  BOOST_AXES,
  BOOST_X_AXES,
  TEMP_AXES,
  celsiusToF,
  chargeAirCsv,
  emptyPointsSentence,
  peakBoostPsi,
  pointsAtThrottle,
  pointsWithoutAirflow,
  pullChoices,
  pullPoints,
  sameScale,
  scaleFormula,
  scaleNotice,
  sessionLabel,
  strongestPull,
  temperatureNotice,
  type BoostAxis,
  type BoostXAxis,
  type Measure,
  type PullChoice,
  type ScaleNotice,
  type TempAxis,
} from "../../lib/chargeAir";
import {
  TYPICAL_BAND_WIDTH,
  TYPICAL_MIN_POINTS,
  TYPICAL_MIN_THROTTLE,
  typicalBands,
  typicalRuns,
  type TypicalBand,
} from "../../lib/chargeAirTypical";
import { describeRefusal } from "../../lib/workbenchApi";
import { buttonClass, cn, selectClass } from "../../styles";
import { downloadText } from "../../util/browser";
import { kpaToPsi } from "../../util/pressure";
import type { ChargeAirPoint, ChargeAirResponse, ChargeAirSession } from "../../types/chargeAir";
import type { SessionChoice } from "../../types/workbench";
import { PullChart, ScatterChart, type ScatterLine, type ScatterSeries } from "./ChargeAirCharts";
import { ChargeAirScaleCard, DiscardUnreadableScale } from "./ChargeAirScale";
import { RefusalNotice } from "./WorkbenchNotices";

const DEFAULT_MIN_THROTTLE = 50;
const THROTTLE_CHOICES: ReadonlyArray<{ value: number; label: string }> = [
  { value: 60, label: "60 % or more" },
  { value: 50, label: "50 % or more (pulls)" },
  { value: 40, label: "40 % or more" },
  { value: 20, label: "20 % or more" },
  { value: 0, label: "any (all driving)" },
];

/** Chart 1's title is this and what it is plotted against. */
const BOOST_TITLES: Record<BoostAxis, string> = {
  boost: "Boost",
  ratio: "Manifold pressure ratio",
  absolute: "Manifold pressure",
  volts: "Pressure sensor signal",
};

/** How chart 1's values are written, per vertical axis. */
const BOOST_DIGITS: Record<BoostAxis, number> = { boost: 1, ratio: 3, absolute: 1, volts: 3 };

/** A session's typical values in the bands of the horizontal axis. */
interface Typical {
  index: number;
  session: ChargeAirSession;
  bands: TypicalBand[];
}

function bandText(band: TypicalBand, axis: BoostXAxis): string {
  return `${band.lo} to ${band.hi} ${axis === "rpm" ? "rpm" : "g/s"}`;
}

function typicalLines(typical: Typical[], axis: BoostXAxis, digits: number): ScatterLine[] {
  return typical
    .filter((t) => t.bands.length > 0)
    .map(({ index, session, bands }) => ({
      index,
      runs: typicalRuns(bands).map((run) =>
        run.map((band) => ({
          x: band.center,
          y: band.median,
          single: band.pulls === 1,
          title:
            `${sessionLabel(session)}, ${bandText(band, axis)}: median ${band.median.toFixed(digits)}, ` +
            `lowest ${band.min.toFixed(digits)}, highest ${band.max.toFixed(digits)}; ` +
            `${band.points} points from ${band.pulls} ${band.pulls === 1 ? "pull" : "pulls"}`,
        })),
      ),
    }));
}

/** The typical line's numbers as a table, for a keyboard and a screen reader
 *  (the chart's tooltips are neither). */
function TypicalTable({
  typical,
  axis,
  digits,
  what,
}: {
  typical: Typical[];
  axis: BoostXAxis;
  digits: number;
  what: string;
}) {
  return (
    <details className="mt-2 text-xs">
      <summary className="cursor-pointer">Typical values as a table</summary>
      <TableScroll className="mt-1">
        <table aria-label="Typical values" className="w-full text-left [&_td]:pr-3 [&_th]:pr-3">
          <caption className="text-left text-fg-dim">{what}</caption>
          <thead>
            <tr>
              <th>Drive</th>
              <th>Band</th>
              <th>Median</th>
              <th>Lowest</th>
              <th>Highest</th>
              <th>Points</th>
              <th>Pulls</th>
            </tr>
          </thead>
          <tbody>
            {typical.flatMap(({ session, bands }) =>
              bands.map((band) => (
                <tr key={`${session.session}-${band.index}`}>
                  <td>{sessionLabel(session)}</td>
                  <td className="whitespace-nowrap">{bandText(band, axis)}</td>
                  <td>{band.median.toFixed(digits)}</td>
                  <td>{band.min.toFixed(digits)}</td>
                  <td>{band.max.toFixed(digits)}</td>
                  <td>{band.points}</td>
                  <td>{band.pulls}</td>
                </tr>
              )),
            )}
          </tbody>
        </table>
      </TableScroll>
    </details>
  );
}

const MARKERS_SENTENCE =
  "One color and shape per drive. Solid: rpm and pressure were steady. Faint: either was changing.";

/** A session that was read, with its place in the result: the place picks its
 *  color and shape, the same on every chart. */
interface Drawn {
  index: number;
  session: ChargeAirSession;
}

function legendLabel(session: ChargeAirSession): string {
  const baro = session.baro_kpa === null ? "" : `, ambient ${session.baro_kpa.toFixed(1)} kPa`;
  return `${sessionLabel(session)}${baro}`;
}

function scatterSeries<Id extends string>(
  drawn: Drawn[],
  x: (p: ChargeAirPoint) => number | null,
  measure: Measure<Id>,
  minThrottle: number,
): ScatterSeries[] {
  return drawn
    .map(({ index, session }) => ({
      index,
      label: legendLabel(session),
      points: pointsAtThrottle(session, minThrottle).flatMap((p) => {
        const px = x(p);
        const py = measure.value(p);
        // A missing reading is left out, never drawn as zero.
        return px === null || py === null ? [] : [{ x: px, y: py, steady: p.steady }];
      }),
    }))
    .filter((s) => s.points.length > 0);
}

function present(...notices: Array<ScaleNotice | null>): ScaleNotice[] {
  return notices.filter((n): n is ScaleNotice => n !== null);
}

function subtitle(minThrottle: number): string {
  const shown = minThrottle > 0 ? `Throttle at ${minThrottle} % or more.` : "All driving.";
  return `Measured after the intercooler. ${shown}`;
}

/** M02.5: the supercharger's boost and charge temperature. The page owns which
 *  sessions are chosen; this owns the request, the charts and the scale. */
export function ChargeAirView({ token, choice }: { token: string; choice: SessionChoice }) {
  const { result, refusal, busy, run } = useAnalysisRun<ChargeAirResponse>();
  const scale = useControlResource(
    useCallback((signal: AbortSignal) => getChargeAirScale(token, signal), [token]),
    { enabled: Boolean(token), intervalMs: null, describe: describeRefusal },
  );
  // The route takes sessions by name, so "every session on a revision" is
  // turned into names from the same listing the chooser shows.
  const logs = useControlResource(
    useCallback((signal: AbortSignal) => getLogs(token, true, signal), [token]),
    {
      enabled: Boolean(token && choice.revision),
      intervalMs: null,
      describe: describeRefusal,
    },
  );
  const [minThrottle, setMinThrottle] = useState(DEFAULT_MIN_THROTTLE);
  const [asked, setAsked] = useState(DEFAULT_MIN_THROTTLE);
  const lastRequest = useRef<{ sessions: string[]; minThrottle: number } | null>(null);

  const sessions = choice.revision
    ? (logs.data?.logs ?? [])
        .filter((log) => log.revision.revision === choice.revision)
        .map((log) => log.session_id)
    : choice.sessions;
  const ready = Boolean(token && sessions.length);

  const load = (request: { sessions: string[]; minThrottle: number }) => {
    lastRequest.current = request;
    setAsked(request.minThrottle);
    void run((signal) => getChargeAir(token, request.sessions, request.minThrottle, signal));
  };

  // The scale the plotted numbers were computed with, else the one in use.
  const shownScale = result?.scale ?? scale.data?.scale ?? null;
  const notices = shownScale
    ? present(
        scaleNotice(shownScale, result ? peakBoostPsi(result.sessions) : null),
        temperatureNotice(shownScale),
      )
    : [];
  const warned = notices.some((n) => n.level === "warning");
  const outdated =
    result && scale.data && !busy ? !sameScale(result.scale, scale.data.scale) : false;

  return (
    <div className="flex flex-col gap-4">
      {notices.length > 0 && (
        <div
          role="note"
          aria-label="Scale notice"
          className={cn("rounded border p-3", warned ? "border-warn" : "border-border")}
        >
          {notices.map((n) => (
            <p
              key={n.text}
              data-level={n.level}
              className={cn(
                "m-0",
                n.level === "warning" ? "text-sm text-warn" : "text-xs text-fg-dim",
              )}
            >
              {n.text}
            </p>
          ))}
        </div>
      )}
      <Panel title="Charge air">
        <div className="flex flex-wrap items-end gap-2 text-xs">
          <label className="flex flex-col gap-1">
            Throttle shown
            <select
              className={selectClass}
              value={minThrottle}
              onChange={(e) => setMinThrottle(Number(e.target.value))}
            >
              {THROTTLE_CHOICES.map((t) => (
                <option key={t.value} value={t.value}>
                  {t.label}
                </option>
              ))}
            </select>
          </label>
          <button
            type="button"
            className={buttonClass}
            disabled={!ready || busy}
            onClick={() => load({ sessions, minThrottle })}
          >
            {busy ? "Running…" : "Run"}
          </button>
        </div>
        {choice.revision && logs.data && sessions.length === 0 && (
          <p role="status" className="m-0 mt-2 text-sm text-warn">
            No listed session ran {choice.revision}; tick sessions instead.
          </p>
        )}
        <div className="mt-2 flex flex-col gap-1">
          <RefusalNotice refusal={logs.error} />
          <RefusalNotice refusal={refusal} />
          {outdated && (
            <p role="status" className="m-0 text-sm text-warn">
              The charts below still use the previous scale. Press Run to apply the one in use.
            </p>
          )}
        </div>
      </Panel>
      {scale.error && !scale.data && (
        <>
          <RefusalNotice refusal={scale.error} />
          {scale.status === 409 && <DiscardUnreadableScale token={token} reload={scale.refresh} />}
        </>
      )}
      {result && <ChargeAirResults result={result} minThrottle={asked} />}
      {scale.data && (
        <ChargeAirScaleCard
          token={token}
          data={scale.data}
          reload={scale.refresh}
          onChanged={() => {
            if (lastRequest.current) load(lastRequest.current);
          }}
        />
      )}
    </div>
  );
}

function ChargeAirResults({
  result,
  minThrottle,
}: {
  result: ChargeAirResponse;
  minThrottle: number;
}) {
  const [boostAxis, setBoostAxis] = useState<BoostAxis>("boost");
  const [boostXAxis, setBoostXAxis] = useState<BoostXAxis>("rpm");
  const [showTypical, setShowTypical] = useState(true);
  const [tempAxis, setTempAxis] = useState<TempAxis>("temp");
  const drawn: Drawn[] = result.sessions
    .map((session, index) => ({ index, session }))
    .filter(({ session }) => session.available);
  const unavailable = result.sessions.filter((session) => !session.available);
  const plotted = drawn.filter(({ session }) => session.points.length > 0);
  const empty = drawn.filter(({ session }) => session.points.length === 0);

  const scale = result.scale;
  const pressureNotice = scaleNotice(scale, peakBoostPsi(result.sessions));
  const tempNotice = temperatureNotice(scale);
  const formula = scaleFormula(scale);
  const boost = BOOST_AXES.find((a) => a.id === boostAxis) ?? BOOST_AXES[0];
  const temp = TEMP_AXES.find((a) => a.id === tempAxis) ?? TEMP_AXES[0];
  const boostX = BOOST_X_AXES.find((a) => a.id === boostXAxis) ?? BOOST_X_AXES[0];
  const noAirflow =
    boostX.id === "airflow"
      ? pointsWithoutAirflow(
          plotted.map((d) => d.session),
          minThrottle,
        )
      : 0;

  const atFullerThrottle = minThrottle >= TYPICAL_MIN_THROTTLE;
  const bandWidth = TYPICAL_BAND_WIDTH[boostX.id];
  const digits = BOOST_DIGITS[boost.id];
  const typical: Typical[] =
    atFullerThrottle && showTypical
      ? plotted.map(({ index, session }) => ({
          index,
          session,
          bands: typicalBands(session, boostX.value, boost.value, bandWidth),
        }))
      : [];
  const lines = typicalLines(typical, boostX.id, digits);
  const bandName = `${bandWidth} ${boostX.id === "rpm" ? "rpm" : "g/s"}`;

  let boostNotices = present(pressureNotice);
  if (pressureNotice?.level === "warning") {
    if (boostAxis === "volts") {
      // The guess does not touch the unscaled signal; say so instead.
      boostNotices = [
        {
          level: "warning",
          text: "Raw sensor signal: the provisional pressure scale is not applied to these values.",
        },
      ];
    } else if (boostAxis !== "boost") {
      boostNotices = [
        {
          level: "warning",
          text: `${pressureNotice.text} Absolute pressure and pressure ratio move with it.`,
        },
      ];
    }
  } else if (boostAxis === "volts") {
    boostNotices = [];
  }

  return (
    <>
      {unavailable.length > 0 && (
        <ul aria-label="Unavailable sessions" className="m-0 space-y-1 p-0 text-sm">
          {unavailable.map((session) => (
            <li key={session.session} className="list-none text-warn">
              <code>{session.session}</code> — {session.unavailable_reason ?? "unavailable"}
            </li>
          ))}
        </ul>
      )}
      {empty.map(({ session }) => (
        <p key={session.session} role="status" className="m-0 text-sm text-warn">
          <code>{session.session}</code> — {emptyPointsSentence(session, minThrottle)}
        </p>
      ))}
      {plotted.length > 0 && (
        <>
          <Panel title={`Boost by ${boostX.against}`}>
            <div className="mb-3 flex flex-col gap-2 text-xs text-fg-dim">
              <div className="flex flex-wrap items-center gap-2">
                <span className="w-20">Across</span>
                <SegmentedControl
                  label="Boost chart horizontal axis"
                  options={BOOST_X_AXES}
                  value={boostXAxis}
                  onChange={setBoostXAxis}
                  className="flex-wrap"
                />
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <span className="w-20">Up</span>
                <SegmentedControl
                  label="Boost chart vertical axis"
                  options={BOOST_AXES}
                  value={boostAxis}
                  onChange={setBoostAxis}
                  className="flex-wrap"
                />
              </div>
              <label className="flex items-center gap-2 text-fg">
                <input
                  type="checkbox"
                  checked={atFullerThrottle && showTypical}
                  disabled={!atFullerThrottle}
                  onChange={(e) => setShowTypical(e.target.checked)}
                />
                Typical line per drive
              </label>
              {!atFullerThrottle && (
                <p className="m-0">
                  No typical line below {TYPICAL_MIN_THROTTLE} % throttle: at part throttle boost
                  follows the pedal, so a middle value means nothing.
                </p>
              )}
              {atFullerThrottle && showTypical && lines.length === 0 && (
                <p className="m-0">
                  No typical line: no {bandName} band holds {TYPICAL_MIN_POINTS} steady points
                  inside a pull.
                </p>
              )}
            </div>
            <ScatterChart
              lines={lines}
              label={`${boost.axis} against ${boostX.against}`}
              text={{
                title: `${BOOST_TITLES[boost.id]} by ${boostX.against}`,
                subtitles: [
                  subtitle(minThrottle),
                  MARKERS_SENTENCE,
                  ...(lines.length > 0
                    ? [
                        `Line: typical value per ${bandName} band (median of each pull, then across pulls; steady points only). Hollow marker: one pull only.`,
                      ]
                    : []),
                  ...(noAirflow > 0
                    ? [
                        `${noAirflow} ${noAirflow === 1 ? "point has" : "points have"} no airflow reading and ${noAirflow === 1 ? "is" : "are"} not shown.`,
                      ]
                    : []),
                ],
                notices: boostNotices,
                footer: boost.id === "volts" ? [] : [formula],
              }}
              series={scatterSeries(plotted, boostX.value, boost, minThrottle)}
              xTitle={boostX.axis}
              yTitle={boost.axis}
            />
            {lines.length > 0 && (
              <TypicalTable typical={typical} axis={boostX.id} digits={digits} what={boost.axis} />
            )}
          </Panel>
          <Panel
            title="Charge temperature by airflow"
            actions={
              <SegmentedControl
                label="Temperature chart vertical axis"
                options={TEMP_AXES}
                value={tempAxis}
                onChange={setTempAxis}
                className="flex-wrap"
              />
            }
          >
            <ScatterChart
              label={`${temp.axis} against airflow`}
              text={{
                title:
                  temp.id === "temp"
                    ? "Charge air temperature by engine airflow"
                    : "Charge air temperature rise by engine airflow",
                subtitles: [subtitle(minThrottle), MARKERS_SENTENCE],
                notices: present(tempNotice),
                footer: [
                  temp.id === "rise"
                    ? "Rise = charge air temperature after the intercooler minus engine inlet air temperature."
                    : "Temperature sensor behind the intercooler.",
                ],
              }}
              series={scatterSeries(plotted, (p) => p.maf_g_s, temp, minThrottle)}
              xTitle="Engine airflow, mass air flow sensor (g/s)"
              yTitle={temp.axis}
            />
          </Panel>
          <PullSection
            minThrottle={minThrottle}
            drawn={plotted}
            notices={present(pressureNotice, tempNotice)}
            formula={formula}
          />
          <SessionTable drawn={drawn} />
          <button
            type="button"
            className={cn(buttonClass, "self-start")}
            onClick={() =>
              downloadText(chargeAirCsv(result), `charge-air-${scale.status}-scale.csv`, "text/csv")
            }
          >
            Download CSV of the points shown
          </button>
        </>
      )}
    </>
  );
}

function PullSection({
  minThrottle,
  drawn,
  notices,
  formula,
}: {
  minThrottle: number;
  drawn: Drawn[];
  notices: ScaleNotice[];
  formula: string;
}) {
  const [picked, setPicked] = useState<string | null>(null);
  const id = useId();
  const choices = pullChoices(drawn.map((d) => d.session));
  const current = choices.find((c) => c.key === picked) ?? strongestPull(choices);
  // With no throttle limit every stretch of the drive counts as a "pull".
  if (minThrottle === 0) {
    return (
      <Panel title="One pull over time">
        <p role="status" className="m-0 text-sm text-fg-dim">
          Choose a throttle limit above zero and press Run to list pulls.
        </p>
      </Panel>
    );
  }
  return (
    <Panel title="One pull over time" count={`${choices.length} pulls`}>
      {!current ? (
        <p role="status" className="m-0 text-sm text-fg-dim">
          No pull found: no stretch at the throttle limit lasted 1.5 s or more.
        </p>
      ) : (
        <>
          <label htmlFor={id} className="mb-1 block text-xs">
            Pull
          </label>
          <select
            id={id}
            className={cn(selectClass, "mb-3 w-full max-w-full text-xs")}
            value={current.key}
            onChange={(e) => setPicked(e.target.value)}
          >
            {choices.map((c) => (
              <option key={c.key} value={c.key}>
                {c.label}
              </option>
            ))}
          </select>
          <Pull
            choice={current}
            index={drawn.find((d) => d.session === current.session)?.index ?? 0}
            notices={notices}
            formula={formula}
            minThrottle={minThrottle}
          />
        </>
      )}
    </Panel>
  );
}

function Pull({
  choice,
  index,
  notices,
  formula,
  minThrottle,
}: {
  choice: PullChoice;
  index: number;
  notices: ScaleNotice[];
  formula: string;
  minThrottle: number;
}) {
  const points = pullPoints(choice);
  const series = (value: (p: ChargeAirPoint) => number | null) => points.map(value);
  return (
    <PullChart
      label="Engine speed, boost, charge temperature and ignition timing through one pull"
      text={{
        title: "One pull over time",
        subtitles: [
          `Measured after the intercooler. A pull: ${minThrottle} % throttle or more for 1.5 s or longer.`,
        ],
        notices,
        footer: [formula],
      }}
      legend={{ index, label: legendLabel(choice.session) }}
      seconds={points.map((p) => p.t_s - choice.pull.start_s)}
      duration={choice.pull.duration_s}
      panels={[
        { id: "rpm", title: "Engine speed (rpm)", values: series((p) => p.rpm) },
        {
          id: "boost",
          title: "Boost above ambient pressure (psi)",
          values: series((p) => (p.boost_kpa === null ? null : kpaToPsi(p.boost_kpa))),
        },
        {
          id: "temp",
          title: "Charge air temperature (°F)",
          values: series((p) => (p.charge_temp_c === null ? null : celsiusToF(p.charge_temp_c))),
        },
        {
          id: "timing",
          title: "Ignition timing (degrees before top dead center)",
          values: series((p) => p.timing_deg),
        },
      ]}
    />
  );
}

function SessionTable({ drawn }: { drawn: Drawn[] }) {
  return (
    <TableScroll>
      <table aria-label="Sessions plotted" className="w-full text-left text-xs">
        <thead>
          <tr>
            <th>Session</th>
            <th>Start and tune</th>
            <th>Ambient (kPa)</th>
            <th>Points</th>
            <th>Pulls</th>
            <th>Peak boost (psi)</th>
          </tr>
        </thead>
        <tbody>
          {drawn.map(({ session }) => {
            const peak = peakBoostPsi([session]);
            return (
              <tr key={session.session}>
                <td>{session.session}</td>
                <td>{sessionLabel(session)}</td>
                <td>{session.baro_kpa === null ? "—" : session.baro_kpa.toFixed(1)}</td>
                <td>{session.points.length}</td>
                <td>{session.pulls.length}</td>
                <td>{peak === null ? "—" : peak.toFixed(1)}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </TableScroll>
  );
}
