import { useState } from "react";

import { startEcuFlash } from "../../../api/ecuFlash";
import { Notice } from "../../../components/Notice";
import type { Asking, EcmTuneState } from "../../../hooks/useEcmTune";
import { flashName } from "../../../lib/ecmTune";
import { sentence } from "../../../lib/ramTables";
import { entryTitle } from "../../../lib/romLibrary";
import { buttonClass, dangerButtonClass, inputClass } from "../../../styles";
import type { EcuFlashState, FlashOperation } from "../../../types/ecuFlash";
import type { RomLibraryEntry } from "../../../types/romLibrary";

/** The operator's own confirmation of one flash (W13.A3): what is written, what the
 *  daemon would refuse it for now, and the ECM's calibration ID typed by hand. */
export function FlashTune({
  token,
  flash,
  asking,
  flashed,
  entry,
  entries,
  operation,
  ecuId,
  onDone,
}: {
  token: string;
  flash: EcuFlashState | null;
  asking: Asking;
  /** What the ECM starts on now: the way back, when it is stored. */
  flashed: RomLibraryEntry | undefined;
  entry: RomLibraryEntry;
  entries: RomLibraryEntry[];
  operation: Exclude<FlashOperation, "repair">;
  /** What the ECM reports. */
  ecuId: string | null;
  /** Started, or put off. */
  onDone?: () => void;
}) {
  const [typed, setTyped] = useState("");
  if (!flash) return null;
  const title = entryTitle(entry);
  if (flash.status === "unavailable") {
    return <p className="text-warn">CANary can&apos;t flash this ECM. {sentence(flash.detail)}</p>;
  }
  const refused = flash.preconditions.filter((check) => !check.ok);
  return (
    <div
      role="group"
      aria-label="Flash"
      className="space-y-3 rounded-lg border border-accent/55 p-3"
    >
      <p className="font-semibold">
        {operation === "whole_image"
          ? `Replace the ECM's program with CANary's ROM and “${title}”`
          : `Flash “${title}”`}
      </p>
      <p>
        The ECM then starts on this tune every time. It takes about a minute, and the ECM restarts
        at the end.
      </p>
      {flashed ? (
        <p className="text-fg-dim">The way back is “{entryTitle(flashed)}”.</p>
      ) : (
        <p className="text-warn">
          There is no way back to the tune the ECM has now: it is not in the ROM library. Read the
          ROM from the ECM first.
        </p>
      )}
      {flash?.eeprom_copy === false && (
        <p className="text-warn">
          There is no copy of this ECM&apos;s EEPROM, which a ROM does not hold. If you may want
          one, read it first in the ROM Library. This does not stop the flash.
        </p>
      )}
      {refused.length > 0 && (
        <ul aria-label="Not ready to flash" className="list-inside list-disc text-warn">
          {refused.map((check) => (
            <li key={check.id}>{sentence(check.detail)}</li>
          ))}
        </ul>
      )}
      <ConfirmEcu
        ecuId={ecuId}
        typed={typed}
        onType={setTyped}
        action="Flash it"
        disabled={!asking.idle || refused.length > 0}
        onConfirm={() =>
          void asking.ask("flash", async () => {
            await startEcuFlash(token, {
              image_sha256: entry.sha256,
              confirm_image_sha256: entry.sha256,
              confirm_ecu: typed.trim(),
              operation,
              confirm_operation: operation,
              revision: flashName(entry, entries),
            });
            onDone?.();
          })
        }
        onCancel={onDone}
      />
    </div>
  );
}

/** A flash that is running, how the last one ended, or what a failed one still owes. */
export function FlashStatus({
  token,
  ecm,
  asking,
  entries,
}: {
  token: string;
  ecm: EcmTuneState;
  asking: Asking;
  entries: RomLibraryEntry[];
}) {
  const { flash } = ecm;
  if (!flash) return null;
  if (flash.status === "running") {
    return (
      <Notice
        notice={{
          kind: "busy",
          text: `Flashing. Leave the key on and everything plugged in. ${sentence(flash.detail)}`,
        }}
      />
    );
  }
  if (flash.repair_owed) {
    return <RepairOwed token={token} asking={asking} flash={flash} entries={entries} />;
  }
  return (
    <>
      <FlashResult ecm={ecm} flash={flash} entries={entries} />
      {flash.key_off_owed && (
        <div role="status" className="rounded-lg border border-warn/55 p-3">
          <p className="font-semibold text-warn">{flash.key_off_owed.message}</p>
          <p className="text-fg-dim">This goes away once CANary has seen the ECM off.</p>
        </div>
      )}
    </>
  );
}

function FlashResult({
  ecm,
  flash,
  entries,
}: {
  ecm: EcmTuneState;
  flash: EcuFlashState;
  entries: RomLibraryEntry[];
}) {
  if (!ecm.flashSeen) return null;
  const image = entries.find((item) => item.sha256 === flash.image_sha256);
  return (
    <Notice
      notice={
        flash.status === "ok"
          ? { kind: "ok", text: `Flashed${image ? ` “${entryTitle(image)}”` : ""} and checked.` }
          : { kind: "error", text: `Not flashed. ${sentence(flash.detail)}` }
      }
    />
  );
}

function RepairOwed({
  token,
  asking,
  flash,
  entries,
}: {
  token: string;
  asking: Asking;
  flash: EcuFlashState;
  entries: RomLibraryEntry[];
}) {
  const [typed, setTyped] = useState("");
  const [parked, setParked] = useState(false);
  const sha = flash.repair_owed?.image_sha256 ?? null;
  const image = entries.find((item) => item.sha256 === sha);
  return (
    <div role="alert" className="space-y-3 rounded-lg border border-bad/55 p-3">
      <p className="font-semibold text-bad">
        The last flash did not finish. Leave the key on, the engine off and everything plugged in.
      </p>
      <p>{sentence(flash.detail)}</p>
      {image && sha ? (
        <>
          <p>CANary can write the rest of “{entryTitle(image)}”.</p>
          <label className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={parked}
              onChange={(event) => setParked(event.target.checked)}
            />
            The vehicle is parked, with the key on and the engine off
          </label>
          <ConfirmEcu
            ecuId={image.calibration_id}
            typed={typed}
            onType={setTyped}
            action="Finish the flash"
            disabled={!parked || asking.busy}
            onConfirm={() =>
              void asking.ask("repair", () =>
                startEcuFlash(token, {
                  image_sha256: sha,
                  confirm_image_sha256: sha,
                  confirm_ecu: typed.trim(),
                  operation: "repair",
                  confirm_operation: "repair",
                  stationary_attested_by: "the operator, on the dashboard",
                }),
              )
            }
          />
        </>
      ) : (
        <p>
          The image it was writing is not in the ROM library, so it can&apos;t be finished from
          here. Add that image to the library first.
        </p>
      )}
    </div>
  );
}

function ConfirmEcu({
  ecuId,
  typed,
  onType,
  action,
  disabled,
  onConfirm,
  onCancel,
}: {
  ecuId: string | null;
  typed: string;
  onType: (value: string) => void;
  action: string;
  disabled: boolean;
  onConfirm: () => void;
  onCancel?: () => void;
}) {
  return (
    <div className="flex flex-wrap items-end gap-2">
      <label className="flex min-w-0 flex-1 basis-56 flex-col gap-1">
        <span>
          Type <span className="font-num">{ecuId ?? "the ECM's calibration ID"}</span> to confirm
        </span>
        <input
          className={inputClass}
          value={typed}
          autoComplete="off"
          spellCheck={false}
          onChange={(event) => onType(event.target.value)}
        />
      </label>
      <button
        type="button"
        className={dangerButtonClass}
        disabled={disabled || ecuId === null || typed.trim() !== ecuId}
        onClick={onConfirm}
      >
        {action}
      </button>
      {onCancel && (
        <button type="button" className={buttonClass} onClick={onCancel}>
          Not now
        </button>
      )}
    </div>
  );
}
