import { memo, useCallback, useEffect, useMemo, useState } from "react";

import { getRomLibrary, getRomTables, uploadRomImage } from "../../api/workbench";
import { Notice } from "../../components/Notice";
import { Panel } from "../../components/Panel";
import { SegmentedControl, type SegmentOption } from "../../components/SegmentedControl";
import { followUpFailureText, reloaded } from "../../hooks/followUpRead";
import { TelemetryChannelsContext } from "../../hooks/telemetryChannels";
import { useControlResource } from "../../hooks/useControlResource";
import { useEcmTune } from "../../hooks/useEcmTune";
import { useEditSession } from "../../hooks/useEditSession";
import { useGeneration } from "../../hooks/useGeneration";
import { useIsNarrow } from "../../hooks/useMediaQuery";
import type { ChannelSnapshot } from "../../hooks/useTelemetryStream";
import { usePreviewExport } from "../../hooks/usePreviewExport";
import { useSimRun } from "../../hooks/useSimRun";
import type { LoadedRom } from "../../hooks/useTuningContext";
import {
  buildEdits,
  describeOperation,
  duplicateCells,
  isEditableTable,
  isSimulatedSlot,
  isViewableTable,
  pendingCellSet,
  specFileName,
  tableChoice,
  valueMask,
} from "../../lib/romEditor";
import {
  ROM_UPLOAD_LIMIT,
  axisBreakpoints,
  describeEditorDisagreement,
  entryTitle,
  refusalText,
} from "../../lib/romLibrary";
import { SIM_BLOCK_TEXT, resultFileName } from "../../lib/romSim";
import { buttonClass } from "../../styles";
import type { StatusResponse, WorkbenchItem } from "../../types";
import type { CellSelection, RomEditOperation } from "../../types/romEditor";
import type { RomLibraryEntry, RomTableValues } from "../../types/romLibrary";
import { downloadText } from "../../util/browser";
import { BasePicker } from "./romEditor/BasePicker";
import type { GridOverlay } from "../cellOverlay";
import { CellGrid } from "./romEditor/CellGrid";
import { EcmTune, type TuneActions } from "./romEditor/EcmTune";
import { LiveOverlay } from "./romEditor/LiveOverlay";
import { OpenRom } from "./romEditor/OpenRom";
import { OperationPanel } from "./romEditor/OperationPanel";
import { PendingEdits } from "./romEditor/PendingEdits";
import { PreviewResult } from "./romEditor/PreviewResult";
import { RecentMenu } from "./romEditor/RecentMenu";
import { SimForm } from "./romEditor/SimForm";
import { SimCancelled, SimFailureAlert, SimRunning } from "./romEditor/SimRunStatus";
import { SavedRuns } from "./romEditor/SavedRuns";
import { SimResults } from "./romEditor/SimResults";
import { TableTree } from "./romEditor/TableTree";
import { TryView } from "./romEditor/TryView";
import { RevisionChip } from "./romLibraryParts";
import { TokenRequired } from "../../components/TokenRequired";

/** The chosen image's sha lives in `?rom=<sha>`. The hash is the router's
 *  (`#wb/<page>`), which rewrites it, so the sha rides in the query. */
const URL_PARAM = "rom";

function shaFromUrl(): string | null {
  try {
    return new URLSearchParams(window.location.search).get(URL_PARAM);
  } catch {
    return null;
  }
}

function writeShaToUrl(sha: string) {
  try {
    const url = new URL(window.location.href);
    url.searchParams.set(URL_PARAM, sha);
    window.history.replaceState(null, "", url);
  } catch {
    // A sandboxed frame: the choice just is not bookmarkable.
  }
}

/** The Workspace's view rides beside it in `?view=` (W10.9); a missing or
 *  unknown value is Tables. */
const VIEW_PARAM = "view";

type RomView = "tables" | "edits" | "simulate" | "try";

const ROM_VIEWS: readonly RomView[] = ["tables", "edits", "simulate", "try"];

function viewFromUrl(): RomView {
  try {
    const value = new URLSearchParams(window.location.search).get(VIEW_PARAM);
    return ROM_VIEWS.find((view) => view === value) ?? "tables";
  } catch {
    return "tables";
  }
}

function writeViewToUrl(view: RomView) {
  try {
    const url = new URL(window.location.href);
    url.searchParams.set(VIEW_PARAM, view);
    window.history.replaceState(null, "", url);
  } catch {
    // As for the sha.
  }
}

/** No live telemetry: the editor works without it (the overlay then has no
 *  inputs, and says so). */
const NO_CHANNELS = new Map<string, ChannelSnapshot>();

/** Engine Tuning ▸ ROM Editor (W09.3), and since 2026-10-26 the one page for
 *  viewing ROM tables too (it absorbed ROM Maps): pick a stored image, look at
 *  every table its map declares but the axes, shaded low to high, edit the
 *  tables `rom_map.yaml` marks `editable` (a slotted one in the server's
 *  `sim_slot`, the slot the simulator runs), preview the result, download the edit spec when every
 *  edited table is verified.
 *
 *  Loaded, the image is a one-line header (name, sha, chips, Open another
 *  ROM…, Recent ▾) over four views (W10, W13): Tables (a tree grouped as
 *  `rom_map.yaml` files the tables, each slotted table one family over its
 *  Map 1-5 copies, with Editable / View only / All; a select below 900px;
 *  beside the chosen table's grid and operation), Edits & Preview, Simulate,
 *  and Try on the ECM, which loads the tune as a temporary one and is where a
 *  tried tune is kept (flashed) or dropped. There is no slot choice: the slot is the chosen table's own. The
 *  view rides
 *  in `?view=` beside `?rom=`. Hidden views stay mounted, so a half-typed
 *  operation or Simulate form survives a switch, and a run keeps going when
 *  its view is left. The live overlay (inferred cell, ECM cell, log coverage)
 *  sits behind a toggle on the tables the vehicle maps a trace to, mounted
 *  only while Tables shows. With nothing loaded, the page starts from what the
 *  ECM runs. */
export function RomEditorPage({
  token,
  channels = NO_CHANNELS,
  status,
  selectedLogId = null,
  onNavigate,
  onLoadedChange,
}: {
  token: string;
  status: StatusResponse | null;
  /** Live telemetry, for the overlay's inferred and ECM cells. */
  channels?: Map<string, ChannelSnapshot>;
  /** The log picked on Logs: the coverage overlay's subject. */
  selectedLogId?: string | null;
  onNavigate?: (item: WorkbenchItem) => void;
  /** The Engine Tuning group's record of the image in view (its context bar). */
  onLoadedChange?: (rom: LoadedRom | null) => void;
}) {
  const enabled = Boolean(token);
  const library = useControlResource(
    useCallback((signal: AbortSignal) => getRomLibrary(token, signal), [token]),
    { enabled, intervalMs: null },
  );
  // A file just opened is held here until the library list has caught up, so
  // the editor never shows another image in between.
  const [opened, setOpened] = useState<OpenedRom | null>(null);
  const entries = useMemo(() => {
    const stored = library.data?.entries ?? [];
    return opened && !stored.some((entry) => entry.sha256 === opened.entry.sha256)
      ? [opened.entry, ...stored]
      : stored;
  }, [library.data, opened]);
  const [chosen, setChosen] = useState<string | null>(shaFromUrl);
  // Unloaded until the operator opens a file, picks a recent one, or arrives
  // by a `?rom=<sha>` link: never a base nobody chose.
  const selected = entries.find((entry) => entry.sha256 === chosen) ?? null;
  const selectedSha = selected?.sha256 ?? null;
  useEffect(() => {
    if (selectedSha) writeShaToUrl(selectedSha);
  }, [selectedSha]);

  const [busy, setBusy] = useState<string | null>(null);
  const [refusal, setRefusal] = useState<string | null>(null);
  const [dragging, setDragging] = useState(false);
  const load = useGeneration();

  /** Load a file into the editor in one step: upload it (the library keeps it
   *  by sha256, idempotently), make the answered entry the base. A refusal
   *  leaves the current base as it was. */
  async function openFile(file: File | undefined) {
    if (!file || !enabled) return;
    setRefusal(null);
    if (!file.size) {
      setRefusal(`${file.name} is empty.`);
      return;
    }
    if (file.size > ROM_UPLOAD_LIMIT) {
      setRefusal(`${file.name} is larger than the 2 MiB upload limit.`);
      return;
    }
    const mine = load.next();
    setBusy(`Opening ${file.name}`);
    try {
      const entry = await uploadRomImage(token, file);
      if (!load.isCurrent(mine)) return;
      setOpened({ entry, name: file.name, existed: entry.created === false });
      setChosen(entry.sha256);
      writeShaToUrl(entry.sha256);
      await reloaded(library.refresh());
    } catch (err) {
      if (load.isCurrent(mine)) setRefusal(`${file.name}: ${refusalText(err)}`);
    } finally {
      if (load.isCurrent(mine)) setBusy(null);
    }
  }

  const loading = enabled && library.loading;
  const recent = [...entries].sort((a, b) => Date.parse(b.added_at) - Date.parse(a.added_at));
  const linkMissing =
    enabled &&
    !!library.data &&
    !!chosen &&
    !selected &&
    !library.loading &&
    !library.error &&
    !library.stale;
  const nothingLoaded = !selected;
  const name =
    selected && opened?.entry.sha256 === selected.sha256
      ? opened.name
      : selected && entryTitle(selected);
  useEffect(() => {
    onLoadedChange?.(selectedSha && name ? { sha256: selectedSha, name } : null);
  }, [onLoadedChange, selectedSha, name]);
  const choose = useCallback((sha: string) => {
    setChosen(sha);
    writeShaToUrl(sha);
  }, []);
  const editTune = useCallback(
    (sha: string) => {
      writeViewToUrl("tables");
      choose(sha);
    },
    [choose],
  );
  const refreshLibrary = library.refresh;
  const [listError, setListError] = useState<string | null>(null);
  /** Open a tune that was just stored, where it can be tried. */
  const openMade = useCallback(
    async (entry: RomLibraryEntry) => {
      writeViewToUrl("try");
      setOpened({ entry, name: entryTitle(entry), existed: false });
      choose(entry.sha256);
      setListError(null);
      setListError(followUpFailureText(await refreshLibrary()));
    },
    [choose, refreshLibrary],
  );
  return (
    <section className="space-y-4">
      {nothingLoaded && !loading && (
        <OnThisEcm
          token={token}
          status={status}
          entries={entries}
          onEdit={editTune}
          onMade={openMade}
          onLibraryChanged={refreshLibrary}
        />
      )}
      {/* Not clipped: the Recent ▾ menu hangs below this one-line panel. */}
      <Panel
        title="ROM Editor"
        count={library.data ? `${entries.length} ${entries.length === 1 ? "image" : "images"}` : ""}
        className="overflow-visible!"
      >
        <div className={nothingLoaded ? "space-y-4" : "space-y-2"}>
          {nothingLoaded && (
            <p className="text-sm text-fg-dim">
              Open a tune and edit its fuel and timing tables, simulate the change if you like, then
              try it on the ECM. A tune you try is temporary until you keep it. Opening a file adds
              it to the ROM library.
            </p>
          )}
          {!token && <TokenRequired purpose="use the ROM Editor" />}
          {library.error && <Notice notice={{ kind: "error", text: library.error }} />}
          {listError && <Notice notice={{ kind: "error", text: listError }} />}
          <OpenRom
            label={nothingLoaded ? "Open ROM…" : "Open another ROM…"}
            primary={nothingLoaded && !loading}
            disabled={!enabled || !!busy}
            dragging={dragging}
            onDraggingChange={setDragging}
            onFile={(file) => void openFile(file)}
            bare={!nothingLoaded}
            trailing={
              !nothingLoaded && (
                <RecentMenu entries={recent} selectedSha={selectedSha} onChoose={choose} />
              )
            }
          >
            {selected ? (
              <div className="flex min-w-0 flex-wrap items-center gap-2" aria-label="Loaded ROM">
                <span className="font-semibold">{name}</span>
                <span className="font-num text-xs text-fg-faint">
                  {selected.sha256.slice(0, 12)}
                </span>
                <RevisionChip match={selected.revision_match} />
              </div>
            ) : (
              <span className="text-sm text-fg-dim">
                Choose a ROM file, or drop one here: a plain image (.bin) or an .OsirisROM.
              </span>
            )}
          </OpenRom>
          {busy && <Notice notice={{ kind: "busy", text: `${busy}…` }} />}
          {refusal && <Notice notice={{ kind: "error", text: refusal }} />}
          {opened?.existed && opened.entry.sha256 === selectedSha && !busy && (
            <p role="status" className="text-xs text-fg-dim">
              {opened.name} is already in the library; nothing new was stored.
            </p>
          )}
          {linkMissing && (
            <p role="status" className="text-xs text-fg-dim">
              The ROM this link names ({chosen?.slice(0, 12)}) is not in the library. Open a file or
              choose a recent ROM.
            </p>
          )}
          {loading && <p className="text-fg-dim">Reading the library…</p>}
          {nothingLoaded && recent.length > 0 && (
            <div className="space-y-2">
              <h3 className="text-sm font-semibold">Recent ROMs</h3>
              <BasePicker entries={recent} selectedSha={selectedSha} onChoose={choose} />
            </div>
          )}
        </div>
      </Panel>
      {selected && (
        <TelemetryChannelsContext.Provider value={channels}>
          <Workspace
            key={selected.sha256}
            token={token}
            entry={selected}
            entries={entries}
            status={status}
            selectedLogId={selectedLogId}
            onNavigate={onNavigate}
            onEdit={editTune}
            onMade={openMade}
            onLibraryChanged={refreshLibrary}
          />
        </TelemetryChannelsContext.Provider>
      )}
    </section>
  );
}

function OnThisEcm(
  props: TuneActions & {
    token: string;
    status: StatusResponse | null;
    entries: RomLibraryEntry[];
  },
) {
  return <EcmTune ecm={useEcmTune(props.token)} {...props} />;
}

interface OpenedRom {
  entry: RomLibraryEntry;
  /** The file's own name, kept client-side for the header. */
  name: string;
  existed: boolean;
}

// Memoised: telemetry replaces `channels` up to once a frame, and the page
// above hands them down through context, so this 500-line tree renders only
// when something it shows changes. Only the live overlay reads the channels.
const Workspace = memo(function Workspace({
  token,
  entry,
  entries,
  status,
  selectedLogId,
  onNavigate,
  onEdit,
  onMade,
  onLibraryChanged,
}: TuneActions & {
  token: string;
  entry: RomLibraryEntry;
  entries: RomLibraryEntry[];
  status: StatusResponse | null;
  selectedLogId: string | null;
  onNavigate?: (item: WorkbenchItem) => void;
}) {
  const sha = entry.sha256;
  const tables = useControlResource(
    useCallback((signal: AbortSignal) => getRomTables(token, sha, signal), [token, sha]),
    { enabled: Boolean(token), intervalMs: null },
  );
  // Every table the map declares that is worth a grid, every slot's copy
  // (W10.14). The first single-copy table or copy in the slot the server
  // names (`sim_slot`) opens: the slot the editor edits and the simulator runs.
  const viewable = useMemo(
    () => (tables.data?.tables ?? []).filter(isViewableTable),
    [tables.data],
  );
  const [choice, setChoice] = useState<string | null>(null);
  const table =
    viewable.find((item) => tableChoice(item) === choice) ??
    viewable.find(isSimulatedSlot) ??
    viewable[0] ??
    null;
  const editable = table !== null && isEditableTable(table);
  const [overlayOn, setOverlayOn] = useState(false);
  const [view, setView] = useState<RomView>(viewFromUrl);
  const narrow = useIsNarrow();

  const [selection, setSelection] = useState<CellSelection | null>(null);
  const [opRefusal, setOpRefusal] = useState<{ reason: string; message: string } | null>(null);
  const baseTables = tables.data?.tables ?? [];
  const { preview, exported, invalidate, runPreview, runExport, downloadExport } = usePreviewExport(
    token,
    sha,
  );
  const session = useEditSession(sha, invalidate);
  const { pending, edits, label } = session;
  const { clear } = session;
  const openSaved = useCallback(
    (made: RomLibraryEntry) => {
      clear();
      void onMade(made);
    },
    [clear, onMade],
  );
  const simRun = useSimRun({ token, sha, entry, baseTables, pending, edits });
  const { sim } = simRun;

  function apply(op: RomEditOperation) {
    if (!table) return;
    if (!selection) {
      setOpRefusal({ reason: "no_selection", message: "select the cells to edit first" });
      return;
    }
    const built = buildEdits(table, selection, op);
    if (!built.ok) {
      setOpRefusal({ reason: built.reason, message: built.message });
      return;
    }
    const [edit] = built.edits;
    if (!edit) return;
    const duplicates = duplicateCells(pending, edit);
    if (duplicates.length > 0) {
      setOpRefusal({
        reason: "duplicate_edit",
        message: `${duplicates.length} selected ${duplicates.length === 1 ? "cell is" : "cells are"} already in a pending edit; remove that edit first (composition order is not expressible)`,
      });
      return;
    }
    setOpRefusal(null);
    session.add({
      summary: describeOperation(op, built.cells.length, table.decode?.unit ?? null),
      edit,
      tableName: table.name,
      chain: built.chain,
    });
  }

  if (tables.loading || tables.stale) return <p className="text-fg-dim">Reading tables…</p>;
  if (tables.error) return <Notice notice={{ kind: "error", text: tables.error }} />;
  if (!table) {
    return (
      <Panel title="Tables">
        <p className="text-fg-dim">
          {tables.data?.reason ?? "This image has no table to show or edit."}
        </p>
      </Panel>
    );
  }

  const decodeLine = [
    table.dtype,
    table.decoded ? (table.decode?.formula ?? null) : "raw: decode unconfirmed",
    table.confidence,
  ]
    .filter(Boolean)
    .join(" · ");
  const rowAxis = table.axes.rows ? axisBreakpoints(table.axes.rows) : null;
  const colAxis = table.axes.cols ? axisBreakpoints(table.axes.cols) : null;
  const mask = valueMask(table.decode);
  const maskBits = mask === null ? null : `the low ${mask.toString(2).length} bits`;
  const simBlockedReason =
    preview.kind === "refused"
      ? "preview_refused"
      : preview.kind === "ok"
        ? preview.data.sim_base.reason
        : null;
  const simBlocked = simBlockedReason
    ? {
        reason: simBlockedReason,
        text: SIM_BLOCK_TEXT[simBlockedReason] ?? "",
      }
    : null;

  const simStale = simRun.stale;
  const simState =
    sim.kind === "running"
      ? " · running"
      : sim.kind === "failed"
        ? " · failed"
        : simStale
          ? " · stale"
          : "";
  const views: ReadonlyArray<SegmentOption<RomView>> = [
    { id: "tables", label: "Tables" },
    {
      id: "edits",
      label: pending.length > 0 ? `Edits & Preview (${pending.length})` : "Edits & Preview",
    },
    { id: "simulate", label: `Simulate${simState}` },
    { id: "try", label: "Try on the ECM" },
  ];
  const show = (next: RomView) => {
    setView(next);
    writeViewToUrl(next);
  };
  const chooseTable = (item: RomTableValues) => {
    setChoice(tableChoice(item));
    setSelection(null);
    setOpRefusal(null);
  };

  const grid = (overlay: GridOverlay | null) => (
    <CellGrid
      key={`grid-${tableChoice(table)}`}
      table={table}
      label={`${table.label ?? table.name} cells`}
      selection={editable ? selection : null}
      onSelect={editable ? setSelection : undefined}
      pendingCells={pendingCellSet(pending, table.id ?? "")}
      overlay={overlay}
    />
  );

  return (
    <div className="space-y-4">
      <SegmentedControl
        label="ROM Editor views"
        options={views}
        value={view}
        onChange={show}
        className="flex-wrap"
      />
      {/* Every view stays mounted while hidden: SimForm's typed fields and
          OperationPanel's value would not survive an unmount. */}
      <div hidden={view !== "tables"}>
        <Panel title="Tables">
          <div className="grid grid-cols-[15rem_minmax(0,1fr)] items-start gap-4 max-[900px]:grid-cols-1">
            <TableTree
              tables={viewable}
              chosen={table}
              pending={pending}
              narrow={narrow}
              onChoose={chooseTable}
            />
            <div className="min-w-0 space-y-4">
              <h3 className="text-base font-semibold">{table.label ?? table.name}</h3>
              <p className="font-num text-xs text-fg-faint">{decodeLine}</p>
              <p className="text-xs text-fg-dim">
                {rowAxis
                  ? `Rows: ${rowAxis.label}${rowAxis.unit ? ` (${rowAxis.unit})` : ""}`
                  : "Rows: index"}
                {" · "}
                {colAxis
                  ? `Columns: ${colAxis.label}${colAxis.unit ? ` (${colAxis.unit})` : ""}`
                  : "Columns: index"}
                {" · "}Cells: {table.decoded ? (table.unit ?? "value") : "raw"}
              </p>
              {table.editor_disagreement && (
                <p
                  role="note"
                  aria-label={`${table.name} editor labels`}
                  className="text-sm text-warn"
                >
                  {describeEditorDisagreement(table.editor_disagreement)}
                </p>
              )}
              {editable ? (
                <p className="text-xs text-fg-faint">
                  Click a cell, shift-click or drag for a range; arrows move, shift+arrows extend.
                  Dashed cells are in a pending edit.
                </p>
              ) : (
                <p role="note" className="text-xs text-fg-dim">
                  Viewing only:{" "}
                  {!isSimulatedSlot(table)
                    ? `edits and the simulator cover Map ${table.sim_slot} only.`
                    : `the ROM map does not mark ${table.name} editable.`}
                </p>
              )}
              {maskBits !== null && (
                <p role="note" className="text-xs text-fg-dim">
                  The ECM reads {maskBits} of each cell and strips the rest as a flag (decode mask{" "}
                  <span className="font-num">0x{mask?.toString(16).toUpperCase()}</span>). The grid
                  shows the value; the raw count, flag included, is on hover.
                  {editable &&
                    " Add and Scale act on the value and keep each cell's flag; Set to value keeps it too. A raw count may not change it."}
                </p>
              )}
              <label className="flex items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  checked={overlayOn}
                  onChange={(event) => setOverlayOn(event.target.checked)}
                />
                Live overlay: inferred cell, ECM cell and log coverage
              </label>
              {overlayOn && view === "tables" ? (
                <LiveOverlay
                  token={token}
                  sha={sha}
                  status={status}
                  selectedLogId={selectedLogId}
                  onNavigate={onNavigate}
                  table={table}
                  tables={viewable}
                >
                  {(overlay) => grid(overlay)}
                </LiveOverlay>
              ) : (
                grid(null)
              )}
              {editable && (
                <OperationPanel
                  key={`operation-${table.id}`}
                  table={table}
                  selection={selection}
                  refusal={opRefusal}
                  onApply={apply}
                />
              )}
            </div>
          </div>
        </Panel>
      </div>

      <div hidden={view !== "edits"} className="space-y-4">
        <Panel title="Pending edits" count={`${pending.length}`}>
          <PendingEdits
            pending={pending}
            label={label}
            busy={preview.kind === "busy"}
            onLabel={session.setLabel}
            onRemove={session.remove}
            onPreview={() => void runPreview(label, edits)}
          />
        </Panel>

        <Panel title="Preview">
          <div className="space-y-3" aria-live="polite">
            {preview.kind === "idle" && (
              <p className="text-sm text-fg-dim">
                Preview applies the pending edits to the image in memory and shows the tables after
                them.
              </p>
            )}
            {preview.kind === "busy" && <Notice notice={{ kind: "busy", text: "Previewing…" }} />}
            {preview.kind === "error" && <Notice notice={{ kind: "error", text: preview.text }} />}
            {preview.kind === "refused" && (
              <div role="alert" className="space-y-1 rounded-lg border border-bad/55 p-3">
                <p className="font-semibold text-bad">Refused: {preview.refusal.reason}</p>
                <p className="text-sm">{preview.refusal.message}</p>
              </div>
            )}
            {preview.kind === "ok" && (
              <PreviewResult
                preview={preview.data}
                baseTables={baseTables}
                onDownload={() => {
                  if (preview.data.spec_yaml === null) return;
                  downloadText(preview.data.spec_yaml, specFileName(label), "application/x-yaml");
                }}
                exportState={exported}
                onExport={() => void runExport(label, edits)}
                onDownloadImage={(exportSha) => void downloadExport(exportSha)}
              />
            )}
            {preview.kind === "ok" && (
              <div role="group" aria-label="Next step" className="flex flex-wrap gap-2">
                <button type="button" className={buttonClass} onClick={() => show("simulate")}>
                  Simulate it
                </button>
                <button type="button" className={buttonClass} onClick={() => show("try")}>
                  Try it on the ECM
                </button>
              </div>
            )}
          </div>
        </Panel>
      </div>

      {/* Mounted only while shown: it asks the daemon about the ECM as it goes. */}
      {view === "try" && (
        <TryView
          token={token}
          status={status}
          entry={entry}
          entries={entries}
          tables={baseTables}
          edits={edits}
          label={label}
          onLabel={session.setLabel}
          onSaved={openSaved}
          onEdit={onEdit}
          onLibraryChanged={onLibraryChanged}
        />
      )}

      <section
        aria-label="Simulate"
        data-slot="simulate"
        hidden={view !== "simulate"}
        className="space-y-4"
      >
        <Panel title="Simulate">
          <div className="space-y-4">
            <SimForm
              token={token}
              sha={sha}
              tables={baseTables}
              label={label}
              edits={edits}
              blocked={simBlocked}
              startedAt={sim.kind === "running" ? sim.startedAt : null}
              timings={simRun.timings}
              onRun={(simRequest, naming) => void simRun.run(simRequest, naming)}
            />
            {sim.kind === "running" && (
              <SimRunning
                startedAt={sim.startedAt}
                expected={sim.expected}
                onCancel={simRun.cancel}
              />
            )}
            {sim.kind === "cancelled" && (
              <SimCancelled
                startedAt={sim.startedAt}
                cancelledAt={sim.cancelledAt}
                expected={sim.expected}
              />
            )}
            {sim.kind === "failed" && (
              <SimFailureAlert failure={sim.failure} cancelled={simRun.abandoned} />
            )}
          </div>
        </Panel>
        <Panel title="Saved runs">
          <SavedRuns
            key={sha}
            token={token}
            sha={sha}
            baseLabel={entry.label ?? entry.filename ?? sha.slice(0, 12)}
            tables={baseTables}
            settled={simRun.settled}
          />
        </Panel>
        {sim.kind === "ok" && (
          <Panel title="Simulation result">
            <SimResults
              result={sim.result}
              run={sim.run}
              tables={baseTables}
              stale={simStale}
              onDownload={() =>
                downloadText(
                  JSON.stringify(sim.result),
                  resultFileName(sim.run.request.label),
                  "application/json",
                )
              }
            />
          </Panel>
        )}
      </section>
    </div>
  );
});
