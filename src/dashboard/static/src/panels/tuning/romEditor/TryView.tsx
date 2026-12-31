import { useEffect, useState, type ReactNode } from "react";

import { applyRamTables, previewRamTables } from "../../../api/ramTables";
import { exportRomEdits, makeCanaryRom } from "../../../api/workbench";
import { Notice } from "../../../components/Notice";
import { Panel } from "../../../components/Panel";
import { useAsk, useEcmTune } from "../../../hooks/useEcmTune";
import { flashedTune } from "../../../lib/ecmTune";
import { entryTitle } from "../../../lib/romLibrary";
import { buttonClass, inputClass } from "../../../styles";
import type { StatusResponse } from "../../../types";
import type { RamTablesPreview } from "../../../types/ramTables";
import type { RomEdit } from "../../../types/romEditor";
import type { RomLibraryEntry, RomTableValues } from "../../../types/romLibrary";
import { ChangePreview } from "./ChangePreview";
import { EcmTune, type TuneActions } from "./EcmTune";
import { FlashTune } from "./FlashTune";

/** "Try on the ECM" (W13.A2): the open tune, pending edits included, loaded as the
 *  temporary tune. Pending edits become a stored tune first, so what the ECM runs always
 *  has a name and can be kept. */
export function TryView({
  token,
  status,
  entry,
  entries,
  tables,
  edits,
  label,
  onLabel,
  onSaved,
  ...actions
}: Omit<TuneActions, "onMade"> & {
  token: string;
  status: StatusResponse | null;
  entry: RomLibraryEntry;
  entries: RomLibraryEntry[];
  tables: RomTableValues[];
  edits: RomEdit[];
  label: string;
  onLabel: (label: string) => void;
  /** The pending edits are now part of this stored tune, or it was made from them. */
  onSaved: (entry: RomLibraryEntry) => void;
}) {
  const ecm = useEcmTune(token);
  const { state, running } = ecm;
  const asking = useAsk(ecm);
  const { idle, ask } = asking;
  const held = state?.tables ?? null;
  const [preview, setPreview] = useState<{ tune: RomLibraryEntry; of: RamTablesPreview } | null>(
    null,
  );
  const [sent, setSent] = useState<RomLibraryEntry | null>(null);
  const current = preview !== null && preview.of.live_id === held?.live_id ? preview : null;
  const title = entryTitle(entry);
  const named = edits.length === 0 || label.trim() !== "";

  // Loaded: the editor goes on from the tune the ECM runs.
  const landed = sent !== null && running === null && held?.image_sha256 === sent.sha256;
  useEffect(() => {
    if (landed && sent.sha256 !== entry.sha256) onSaved(sent);
  }, [landed, sent, entry.sha256, onSaved]);

  /** The open tune, with its pending edits stored as one of its own. */
  const store = async (): Promise<RomLibraryEntry> =>
    edits.length === 0
      ? entry
      : (await exportRomEdits(token, entry.sha256, { label: label.trim(), edits })).entry;

  const nameIt = edits.length > 0 && (
    <label className="flex flex-col gap-1">
      Name for this tune ({edits.length} {edits.length === 1 ? "edit" : "edits"} to {title})
      <input
        className={inputClass}
        value={label}
        placeholder="idle 2 % richer"
        onChange={(event) => onLabel(event.target.value)}
      />
    </label>
  );
  const act = (text: string, onClick: () => void, ready = true) => (
    <button
      type="button"
      className={buttonClass}
      disabled={!idle || !named || !ready}
      onClick={onClick}
    >
      {text}
    </button>
  );

  const needsRom = state?.other_receiver
    ? "This ECM runs a ROM from another version of CANary. It needs the current one flashed once."
    : "This ECM needs CANary's ROM flashed once.";

  let body: ReactNode;
  if (entry.canary_rom == null) {
    body = (
      <p className="text-fg-dim">
        CANary has no ROM of its own for {entry.calibration_id ?? "this image"}, so this tune can be
        edited and exported but not tried.
      </p>
    );
  } else if (!entry.canary_rom || entry.other_receiver) {
    body = (
      <>
        <p>
          {entry.canary_rom
            ? `“${title}” was made by another version of CANary. To try it, CANary makes its ROM again with this tune's tables.`
            : `“${title}” is written for another program. To try it, CANary makes its own ROM with this tune's tables.`}
        </p>
        {nameIt}
        {act(
          "Make a CANary ROM with these tables",
          () =>
            void ask("make", async () =>
              onSaved(await makeCanaryRom(token, (await store()).sha256)),
            ),
        )}
      </>
    );
  } else if (!state || state.canary_rom === null) {
    body = <p className="text-fg-dim">Waiting to learn what this ECM runs.</p>;
  } else if (!state.canary_rom || state.other_receiver) {
    body =
      edits.length > 0 ? (
        <>
          <p>{needsRom} Save these edits as a tune first.</p>
          {nameIt}
          {act("Save as a tune", () => void ask("save", async () => onSaved(await store())))}
        </>
      ) : (
        <>
          <p>{needsRom} After that, tunes can be tried on it without a flash.</p>
          <FlashTune
            token={token}
            flash={ecm.flash}
            asking={asking}
            flashed={flashedTune(entries, state, status)}
            entry={entry}
            entries={entries}
            operation="whole_image"
            ecuId={status?.ecu_calibration_id ?? null}
          />
        </>
      );
  } else if (edits.length === 0 && held?.image_sha256 === entry.sha256) {
    body = <p>The ECM runs this tune. Drive it, then keep it, drop it or edit it further.</p>;
  } else if (
    edits.length === 0 &&
    held?.runs_flashed_table &&
    held.flashed_image_sha256 === entry.sha256
  ) {
    body = <p>This is the flashed tune. Edit a table to have something to try.</p>;
  } else {
    body = (
      <>
        <p>
          Loads this tune into the ECM&apos;s memory to drive on. Nothing is flashed, and you can
          drop it at any time.
        </p>
        {nameIt}
        {!current &&
          act(
            "Compare with the ECM",
            () =>
              void ask("preview", async () => {
                const tune = await store();
                setPreview({ tune, of: await previewRamTables(token, tune.sha256) });
              }),
            held !== null,
          )}
        {held === null && running === null && (
          <p className="text-warn">Ask the ECM what it runs first.</p>
        )}
        {current && (
          <ChangePreview
            preview={current.of}
            tables={tables}
            idle={idle}
            onLoad={() =>
              void ask("load", async () => {
                await applyRamTables(token, current.of);
                setSent(current.tune);
                setPreview(null);
              })
            }
            onCancel={() => setPreview(null)}
          />
        )}
      </>
    );
  }

  return (
    <div className="space-y-4">
      <EcmTune
        token={token}
        ecm={ecm}
        status={status}
        entries={entries}
        openSha={entry.sha256}
        onMade={onSaved}
        {...actions}
      />
      <Panel title="Try this tune" count={title}>
        <div className="space-y-3 text-sm">
          {entry.note && <p>{entry.note}</p>}
          {body}
          <Notice notice={asking.notice} />
        </div>
      </Panel>
    </div>
  );
}
