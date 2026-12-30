import { useCallback, useState } from "react";

import {
  applyRamTables,
  getRamTables,
  previewRamTables,
  readRamTables,
  stopReloadingRamTables,
} from "../../api/ramTables";
import { getRomLibrary, getRomTables } from "../../api/workbench";
import { Notice } from "../../components/Notice";
import { Panel } from "../../components/Panel";
import { TableScroll } from "../../components/TableScroll";
import { TokenRequired } from "../../components/TokenRequired";
import { useAsyncAction } from "../../hooks/useAsyncAction";
import { useControlResource } from "../../hooks/useControlResource";
import {
  countCells,
  liveRows,
  plannedRows,
  ramRefusal,
  resultNotice,
  sentence,
  tableName,
  type CellRow,
} from "../../lib/ramTables";
import { entryTitle } from "../../lib/romLibrary";
import { buttonClass, cn, inputClass } from "../../styles";
import type { StatusResponse, WorkbenchItem } from "../../types";
import type { RamTablesPreview, RamTablesReload, RamTablesState } from "../../types/ramTables";
import type { RomLibraryEntry, RomTableValues } from "../../types/romLibrary";
import { formatTimeOfDay } from "../../util/time";

/** A change takes half a second, so its result is looked for often. */
const RUNNING_POLL_MS = 500;
const IDLE_POLL_MS = 3000;

/** Engine Tuning ▸ RAM Tables (W11.C6): what the ECM runs, and a library image's tables
 *  loaded into its RAM to drive on. Nothing here writes flash; an ECM restart loads the
 *  flashed tables again. */
export function RamTablesPage({
  token,
  status,
  onNavigate,
}: {
  token: string;
  status: StatusResponse | null;
  onNavigate: (item: WorkbenchItem) => void;
}) {
  const enabled = Boolean(token);
  const [fast, setFast] = useState(false);
  const ecm = useControlResource(
    useCallback((signal: AbortSignal) => getRamTables(token, signal), [token]),
    { enabled, intervalMs: fast ? RUNNING_POLL_MS : IDLE_POLL_MS, describe: ramRefusal },
  );
  const state = ecm.data;
  const running = state?.running ?? null;
  if ((running !== null) !== fast) setFast(running !== null);

  const library = useControlResource(
    useCallback((signal: AbortSignal) => getRomLibrary(token, signal), [token]),
    { enabled, intervalMs: null },
  );
  const entries = library.data?.entries ?? [];
  const [preview, setPreview] = useState<RamTablesPreview | null>(null);
  // Worked out against tables the ECM no longer runs, it says nothing about now.
  const current = preview !== null && preview.live_id === state?.tables?.live_id ? preview : null;

  // Any image the ECM can run has the same axes; one that changes them needs a flash.
  const axesOf = state?.tables?.image_sha256 ?? current?.image_sha256 ?? null;
  const named = useControlResource(
    useCallback(
      (signal: AbortSignal) => getRomTables(token, axesOf ?? "", signal),
      [token, axesOf],
    ),
    { enabled: enabled && axesOf !== null, intervalMs: null },
  );
  const tables = named.data?.tables ?? [];

  const { notice, busy, run } = useAsyncAction();
  const ask = (label: string, send: () => Promise<void>) =>
    run(
      label,
      async () => {
        try {
          await send();
        } catch (err) {
          throw new Error(ramRefusal(err), { cause: err });
        }
      },
      { okText: null, then: ecm.refresh },
    );
  const idle = enabled && !busy && running === null;

  return (
    <section className="space-y-4">
      <Panel title="What the ECM runs" count="From RAM, until it restarts">
        <div className="space-y-3 text-sm">
          {!token && <TokenRequired purpose="use the RAM tables" />}
          {ecm.error && <Notice notice={{ kind: "error", text: ecm.error }} />}
          {state && <Running state={state} entries={entries} tables={tables} />}
          <Notice notice={running === null ? resultNotice(state?.last ?? null) : null} />
          <div className="flex flex-wrap gap-2">
            <button
              className={buttonClass}
              disabled={!idle}
              onClick={() => void ask("read", async () => void (await readRamTables(token)))}
            >
              {running === "read" ? "Reading…" : "Read from the ECM"}
            </button>
            {state?.reload?.approved_table_id && (
              <button
                className={buttonClass}
                disabled={!idle}
                onClick={() =>
                  void ask("stop", async () => void (await stopReloadingRamTables(token)))
                }
              >
                Stop reloading after a restart
              </button>
            )}
          </div>
        </div>
      </Panel>

      <Panel title="Load tables" count="Nothing is written to flash">
        <div className="space-y-3 text-sm">
          <Choose
            entries={entries}
            calibrationId={status?.ecu_calibration_id ?? null}
            read={state?.tables != null}
            flashed={state?.tables?.runs_flashed_table ?? true}
            idle={idle}
            libraryError={library.error}
            onPreview={(sha) =>
              void ask("preview", async () => {
                setPreview(null);
                setPreview(await previewRamTables(token, sha));
              })
            }
          />
          <Notice notice={notice} />
          {current && (
            <Preview
              preview={current}
              tables={tables}
              idle={idle}
              onLoad={() =>
                void ask("load", async () => {
                  await applyRamTables(token, current);
                  setPreview(null);
                })
              }
              onCancel={() => setPreview(null)}
            />
          )}
          {running !== null && running !== "read" && (
            <Notice notice={{ kind: "busy", text: "Loading, then reading back…" }} />
          )}
          <p className="text-fg-dim">
            To make a change, edit a table in the ROM Editor and export it; the export is listed
            here.
          </p>
          <button className={buttonClass} onClick={() => onNavigate("tuning-rom-editor")}>
            Open the ROM Editor
          </button>
        </div>
      </Panel>
    </section>
  );
}

function Running({
  state,
  entries,
  tables,
}: {
  state: RamTablesState;
  entries: RomLibraryEntry[];
  tables: RomTableValues[];
}) {
  const held = state.tables;
  if (held === null) {
    if (state.running !== null) return <p className="text-lead">Asking the ECM…</p>;
    return (
      <p className="text-lead">
        {state.reload?.status === "ecm_off"
          ? "The ECM is off. It starts on its flashed tables."
          : "Not known. Read the tables from the ECM."}
      </p>
    );
  }
  const image = entries.find((entry) => entry.sha256 === held.image_sha256);
  return (
    <>
      <p className="text-lead font-semibold">
        {held.runs_flashed_table
          ? "Its flashed tables."
          : `${image ? entryTitle(image) : "Tables that are not from the ROM library"}: ${countCells(held.changes.length)} changed from flash.`}
      </p>
      <p className="text-fg-dim">
        Read at {formatTimeOfDay(held.read_at)}. {afterRestart(state.reload)}
      </p>
      {held.not_understood && (
        <Notice notice={{ kind: "error", text: sentence(held.not_understood) }} />
      )}
      <CellTable rows={liveRows(held.changes, tables)} from="Flashed" to="Running" />
    </>
  );
}

function afterRestart(reload: RamTablesReload | null): string {
  switch (reload?.status) {
    case "loaded":
      return "If the ECM restarts, CANary loads these again until the vehicle first moves.";
    case "waiting":
    case "not_reloaded":
    case "read_again":
      return `Your approved tables are not loaded: ${sentence(reload.detail)}`;
    default:
      return "An ECM restart loads the flashed tables.";
  }
}

function Choose({
  entries,
  calibrationId,
  read,
  flashed,
  idle,
  libraryError,
  onPreview,
}: {
  entries: RomLibraryEntry[];
  /** The program the ECM reports; an image of another one cannot be loaded. */
  calibrationId: string | null;
  read: boolean;
  flashed: boolean;
  idle: boolean;
  libraryError: string | null;
  onPreview: (sha: string | null) => void;
}) {
  const [chosen, setChosen] = useState("");
  const usable = calibrationId
    ? entries.filter((entry) => entry.calibration_id === calibrationId)
    : entries;
  const others = entries.length - usable.length;
  const sha = usable.some((entry) => entry.sha256 === chosen) ? chosen : "";
  return (
    <>
      {libraryError && <Notice notice={{ kind: "error", text: libraryError }} />}
      <div className="flex flex-wrap items-end gap-2">
        <label className="flex min-w-0 flex-1 basis-64 flex-col gap-1">
          Tables from
          <select
            className={cn(inputClass, "w-full")}
            value={sha}
            onChange={(event) => setChosen(event.target.value)}
          >
            <option value="">Choose a ROM image</option>
            {usable.map((entry) => (
              <option key={entry.sha256} value={entry.sha256}>
                {entryTitle(entry)}
              </option>
            ))}
          </select>
        </label>
        <button
          className={buttonClass}
          disabled={!idle || !read || !sha}
          onClick={() => onPreview(sha)}
        >
          Preview changes
        </button>
        <button
          className={buttonClass}
          disabled={!idle || !read || flashed}
          onClick={() => onPreview(null)}
        >
          Go back to the flashed tables…
        </button>
      </div>
      {!read && <p className="text-warn">Read the tables from the ECM first.</p>}
      {others > 0 && (
        <p className="text-fg-dim">
          {others.toLocaleString()} {others === 1 ? "image is" : "images are"} not listed, being for
          another program than {calibrationId}.
        </p>
      )}
    </>
  );
}

function Preview({
  preview,
  tables,
  idle,
  onLoad,
  onCancel,
}: {
  preview: RamTablesPreview;
  tables: RomTableValues[];
  idle: boolean;
  onLoad: () => void;
  onCancel: () => void;
}) {
  const perTable = Object.entries(preview.cells_by_table)
    .map(([id, count]) => `${tableName(tables, id)} ${count.toLocaleString()}`)
    .join(", ");
  return (
    <div
      role="group"
      aria-label="Preview"
      className="space-y-3 rounded-lg border border-accent/55 p-3"
    >
      <p className="font-semibold">
        {preview.restores_flashed ? "Back to the flashed tables: " : ""}
        {countCells(preview.cells)} would change ({perTable}).
      </p>
      {preview.warnings.map((warning) => (
        <p key={warning} className="text-warn">
          {warning}
        </p>
      ))}
      <CellTable rows={plannedRows(preview.changes, tables)} from="Running" to="New" />
      <p className="text-fg-dim">
        Park first. The engine may idle or be off with the key on.
        {preview.restores_flashed && " CANary then stops loading your tables after a restart."}
      </p>
      <div className="flex flex-wrap gap-2">
        <button className={buttonClass} disabled={!idle} onClick={onLoad}>
          {preview.restores_flashed ? "Go back to flashed" : `Load ${countCells(preview.cells)}`}
        </button>
        <button className={buttonClass} onClick={onCancel}>
          Not now
        </button>
      </div>
    </div>
  );
}

function CellTable({ rows, from, to }: { rows: CellRow[]; from: string; to: string }) {
  if (rows.length === 0) return null;
  return (
    <TableScroll className="max-h-80 overflow-y-auto">
      <table className="w-full min-w-96 text-left">
        <thead>
          <tr>
            <th className="pr-3">Table</th>
            <th className="pr-3">Cell</th>
            <th className="pr-3">{from}</th>
            <th>{to}</th>
          </tr>
        </thead>
        <tbody className="font-num tabular-nums">
          {rows.map((row) => (
            <tr key={row.key} className="border-t border-border">
              <td className="py-1.5 pr-3">{row.table}</td>
              <td className="pr-3">{row.place}</td>
              <td className="pr-3 text-fg-dim">{row.from}</td>
              <td>{row.to}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </TableScroll>
  );
}
