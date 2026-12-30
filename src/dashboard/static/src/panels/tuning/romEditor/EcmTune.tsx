import { useState, type ReactNode } from "react";

import {
  applyRamTables,
  previewRamTables,
  readRamTables,
  stopReloadingRamTables,
} from "../../../api/ramTables";
import { makeCanaryRom } from "../../../api/workbench";
import { Notice } from "../../../components/Notice";
import { Panel } from "../../../components/Panel";
import { useAsk, type EcmTuneState } from "../../../hooks/useEcmTune";
import type { RefreshOutcome } from "../../../hooks/usePolling";
import { useRomTables } from "../../../hooks/useRomTables";
import { afterRestart, flashedTune, notLoaded, temporaryTune } from "../../../lib/ecmTune";
import { countCells, liveRows, resultNotice, sentence } from "../../../lib/ramTables";
import { entryTitle } from "../../../lib/romLibrary";
import { buttonClass } from "../../../styles";
import type { StatusResponse } from "../../../types";
import type { RamTablesPreview } from "../../../types/ramTables";
import type { RomLibraryEntry } from "../../../types/romLibrary";
import { EcuBackupCard } from "../EcuBackupCard";
import { CellTable, ChangePreview } from "./ChangePreview";
import { FlashStatus, FlashTune } from "./FlashTune";

/** What the page around it does with a tune. */
export interface TuneActions {
  /** Open a stored tune in the editor. */
  onEdit: (sha: string) => void;
  /** Open a tune that was just stored, where it can be tried. */
  onMade: (entry: RomLibraryEntry) => Promise<void> | void;
  /** The page's re-read of the library. */
  onLibraryChanged: () => Promise<RefreshOutcome>;
}

/** "On this ECM" (W13.A1): the flashed tune, the temporary one if there is one, and what
 *  can be done with each. */
export function EcmTune({
  token,
  ecm,
  status,
  entries,
  openSha = null,
  onEdit,
  onMade,
  onLibraryChanged,
}: TuneActions & {
  token: string;
  ecm: EcmTuneState;
  status: StatusResponse | null;
  entries: RomLibraryEntry[];
  /** The tune already open in the editor. */
  openSha?: string | null;
}) {
  const { state, running } = ecm;
  const asking = useAsk(ecm);
  const { idle, ask } = asking;
  const held = state?.tables ?? null;
  const flashed = flashedTune(entries, state, status);
  const temporary = temporaryTune(state);
  const image = entries.find((entry) => entry.sha256 === temporary?.image_sha256);
  const [keeping, setKeeping] = useState(false);
  const [reading, setReading] = useState(false);
  const [preview, setPreview] = useState<RamTablesPreview | null>(null);
  // Worked out against a tune the ECM no longer runs, it says nothing about now.
  const current = preview !== null && preview.live_id === held?.live_id ? preview : null;

  // Every tune the ECM can run has the same axes; one that changes them needs a flash.
  const showsCells = current !== null || (held?.changes.length ?? 0) > 0;
  const tables = useRomTables(
    token,
    showsCells ? (image?.sha256 ?? flashed?.sha256 ?? null) : null,
  );

  if (!token || !state) {
    return ecm.error ? <Notice notice={{ kind: "error", text: ecm.error }} /> : null;
  }
  const look = (sha: string | null) =>
    void ask("preview", async () => {
      setKeeping(false);
      setPreview(await previewRamTables(token, sha));
    });
  const edit = (entry: RomLibraryEntry | undefined) =>
    entry &&
    entry.sha256 !== openSha && (
      <Action
        label="Edit"
        about={`Edit ${entryTitle(entry)}`}
        onClick={() => onEdit(entry.sha256)}
      />
    );
  const takesTunes = state.canary_rom === true && !state.other_receiver;
  const needsRom = state.canary_rom !== null && !takesTunes;
  const canMake =
    flashed != null &&
    flashed.canary_rom != null &&
    (!flashed.canary_rom || flashed.other_receiver);
  const readRom = !flashed && state.canary_rom !== null && (
    <Action
      label="Read the ROM from the ECM…"
      disabled={reading}
      onClick={() => setReading(true)}
    />
  );
  const unknown = state.tables ? UNKNOWN : "Not known";
  const ecuId = status?.ecu_calibration_id ?? null;

  return (
    <>
      <Panel title="On this ECM" count={ecuId ?? ""}>
        <div className="space-y-4 text-sm">
          <FlashStatus token={token} ecm={ecm} asking={asking} entries={entries} />
          {ecm.error && <Notice notice={{ kind: "error", text: ecm.error }} />}
          {state.canary_rom === null && (
            <p className="text-lead">
              Not known yet. With the key on, CANary finds out within a minute.
            </p>
          )}
          {needsRom && (
            <>
              <Tune kind="Flashed tune" name={flashed ? entryTitle(flashed) : unknown}>
                {edit(flashed)}
                {readRom}
              </Tune>
              <p className="text-fg-dim">
                {state.other_receiver
                  ? "This ECM runs a ROM from another version of CANary, so a tune can't be tried on it before it is flashed."
                  : "This ECM does not run CANary's own ROM, so a tune can't be tried on it before it is flashed."}
                {canMake && " Make a CANary ROM with this tune's tables, and flash it once."}
              </p>
              {canMake && (
                <Action
                  label="Make a CANary ROM with its tables"
                  disabled={!idle}
                  onClick={() =>
                    void ask("make", async () => onMade(await makeCanaryRom(token, flashed.sha256)))
                  }
                />
              )}
            </>
          )}
          {takesTunes && held === null && !temporary && (
            <p className="text-lead">
              {running
                ? "Asking the ECM…"
                : state.reload?.status === "ecm_off"
                  ? "The ECM is off. It starts on its flashed tune."
                  : "CANary has not asked this ECM what it runs."}
            </p>
          )}
          {takesTunes && (held !== null || flashed) && (
            <Tune kind="Flashed tune" name={flashed ? entryTitle(flashed) : unknown}>
              {edit(flashed)}
              {readRom}
            </Tune>
          )}
          {takesTunes && temporary && (
            <Tune
              kind="Temporary tune"
              name={image ? entryTitle(image) : UNKNOWN}
              about={
                temporary.loaded
                  ? `${countCells(held?.changes.length ?? 0)} changed. ${afterRestart(state.reload)}`
                  : notLoaded(state.reload)
              }
            >
              {edit(image)}
              {temporary.loaded ? (
                <>
                  {image && (
                    <Action
                      label="Keep it: flash…"
                      disabled={!idle || keeping}
                      onClick={() => {
                        setPreview(null);
                        setKeeping(true);
                      }}
                    />
                  )}
                  <Action label="Drop it…" disabled={!idle} onClick={() => look(null)} />
                </>
              ) : (
                <>
                  <Action
                    label="Load it again…"
                    disabled={!idle || held === null}
                    onClick={() => look(temporary.image_sha256)}
                  />
                  <Action
                    label="Forget it"
                    disabled={!idle}
                    onClick={() => void ask("forget", () => stopReloadingRamTables(token))}
                  />
                </>
              )}
            </Tune>
          )}
          {held?.not_understood && (
            <Notice notice={{ kind: "error", text: sentence(held.not_understood) }} />
          )}
          {!current && held && (
            <CellTable rows={liveRows(held.changes, tables)} from="Flashed" to="Now" />
          )}
          <Notice notice={running === null ? resultNotice(state.last) : null} />
          <Notice notice={asking.notice} />
          {current && (
            <ChangePreview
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
          {keeping && image && temporary?.loaded && (
            <FlashTune
              token={token}
              flash={ecm.flash}
              asking={asking}
              flashed={flashed}
              entry={image}
              entries={entries}
              operation="active_calibration"
              ecuId={ecuId}
              onDone={() => setKeeping(false)}
            />
          )}
          {running !== null && running !== "read" && (
            <Notice notice={{ kind: "busy", text: "Loading, then reading back…" }} />
          )}
          {takesTunes && held === null && (
            <Action
              label="Ask the ECM"
              disabled={!idle}
              onClick={() => void ask("read", () => readRamTables(token))}
            />
          )}
        </div>
      </Panel>
      {reading && (
        <EcuBackupCard
          token={token}
          status={status}
          entries={entries}
          onOpenEntry={onEdit}
          onLibraryChanged={onLibraryChanged}
        />
      )}
    </>
  );
}

const UNKNOWN = "Not in the ROM library";

function Tune({
  kind,
  name,
  about,
  children,
}: {
  kind: string;
  name: string;
  about?: string;
  children?: ReactNode;
}) {
  return (
    <div role="group" aria-label={kind} className="space-y-1">
      <p className="text-fg-dim">{kind}</p>
      <div className="flex flex-wrap items-center gap-2">
        <span className="mr-2 text-lead font-semibold">{name}</span>
        {children}
      </div>
      {about && <p className="text-fg-dim">{about}</p>}
    </div>
  );
}

function Action({
  label,
  about,
  disabled,
  onClick,
}: {
  label: string;
  about?: string;
  disabled?: boolean;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      className={buttonClass}
      aria-label={about}
      disabled={disabled}
      onClick={onClick}
    >
      {label}
    </button>
  );
}
