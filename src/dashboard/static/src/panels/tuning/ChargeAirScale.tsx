import { useId, useState, type FormEvent } from "react";

import { deleteChargeAirScale, putChargeAirScale } from "../../api/workbench";
import { Notice } from "../../components/Notice";
import { Panel } from "../../components/Panel";
import { SegmentedControl, type SegmentOption } from "../../components/SegmentedControl";
import { reloaded } from "../../hooks/followUpRead";
import type { RefreshOutcome } from "../../hooks/usePolling";
import {
  readScaleForm,
  scaleFormula,
  scaleSourceLabel,
  type MeasuredRow,
  type ScaleFormValues,
} from "../../lib/chargeAir";
import { describeRefusal } from "../../lib/workbenchApi";
import { buttonClass, cn, dangerButtonClass, inputClass } from "../../styles";
import { formatDateTime } from "../../util/time";
import type {
  ChargeAirScaleRequest,
  ChargeAirScaleResponse,
  ChargeAirScaleStatus,
} from "../../types/chargeAir";
import type { NoticeState } from "../../styles";

type Mode = ScaleFormValues["mode"];
const MODES: ReadonlyArray<SegmentOption<Mode>> = [
  { id: "line", label: "Slope and offset" },
  { id: "points", label: "Measured points" },
];

const BLANK: MeasuredRow = { volts: "", kpa: "" };

const STATUSES: ReadonlyArray<{ id: ChargeAirScaleStatus; label: string; meaning: string }> = [
  { id: "provisional", label: "Provisional", meaning: "a guess; every chart carries a warning" },
  {
    id: "manufacturer",
    label: "Manufacturer",
    meaning: "the sensor maker's curve for this exact part, not checked under boost",
  },
  {
    id: "calibrated",
    label: "Calibrated",
    meaning: "checked against a reference under boost; no notice",
  },
];

/** The scale in use, who it is from, and the form that replaces or reverts it
 *  (M02.6). `onChanged` runs after the daemon has taken a change. */
export function ChargeAirScaleCard({
  token,
  data,
  reload,
  onChanged,
}: {
  token: string;
  data: ChargeAirScaleResponse;
  reload: () => Promise<RefreshOutcome>;
  onChanged: () => void;
}) {
  const [notice, setNotice] = useState<NoticeState | null>(null);
  const [busy, setBusy] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const { scale, profile_scale: builtIn } = data;
  const mine = scale.source === "override";

  const change = async (done: string, action: () => Promise<unknown>) => {
    setBusy(true);
    setNotice(null);
    try {
      await action();
      // The charts follow the daemon's scale even if re-reading it here fails.
      onChanged();
      await reloaded(reload());
      setNotice({ kind: "ok", text: done });
    } catch (error) {
      setNotice({ kind: "error", text: describeRefusal(error).message });
    } finally {
      setBusy(false);
      setConfirming(false);
    }
  };

  return (
    <Panel title="Sensor scale" count={`${scaleSourceLabel(scale.source)} · ${scale.status}`}>
      <p className="m-0 text-sm">{scaleFormula(scale)}</p>
      <dl className="m-0 mt-1 grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5 text-xs text-fg-dim">
        {scale.slope_range_kpa_per_v && (
          <>
            <dt>Slope could be</dt>
            <dd className="m-0">
              {scale.slope_range_kpa_per_v[0]} to {scale.slope_range_kpa_per_v[1]} kPa per volt
            </dd>
          </>
        )}
        {mine && (
          <>
            <dt>Built-in</dt>
            <dd className="m-0">
              slope {builtIn.slope_kpa_per_v}, offset {builtIn.offset_kpa} ({builtIn.status})
            </dd>
          </>
        )}
        {scale.updated_at && (
          <>
            <dt>Saved</dt>
            <dd className="m-0">{formatDateTime(scale.updated_at)}</dd>
          </>
        )}
        {scale.note && (
          <>
            <dt>Note</dt>
            <dd className="m-0 break-words">{scale.note}</dd>
          </>
        )}
        {scale.device && (
          <>
            <dt>Sensor</dt>
            <dd className="m-0">{scale.device}</dd>
          </>
        )}
      </dl>
      {scale.evidence && (
        <details className="mt-1 text-xs text-fg-dim">
          <summary>Where this scale comes from</summary>
          <p className="m-0 mt-1">{scale.evidence}</p>
        </details>
      )}
      {mine && (
        <div className="mt-2 flex flex-wrap items-center gap-2">
          {confirming ? (
            <>
              <span className="text-sm">Discard your saved scale?</span>
              <button
                type="button"
                className={dangerButtonClass}
                disabled={busy}
                onClick={() =>
                  void change("Reverted to the built-in scale.", () => deleteChargeAirScale(token))
                }
              >
                Confirm revert
              </button>
              <button type="button" className={buttonClass} onClick={() => setConfirming(false)}>
                Keep it
              </button>
            </>
          ) : (
            <button type="button" className={buttonClass} onClick={() => setConfirming(true)}>
              Revert to built-in scale
            </button>
          )}
        </div>
      )}
      <details className="mt-2">
        <summary className="cursor-pointer text-sm">Change the sensor scale</summary>
        <ScaleForm
          // A saved or reverted scale refills the fields.
          key={`${scale.slope_kpa_per_v}|${scale.offset_kpa}|${scale.status}|${scale.updated_at}`}
          data={data}
          busy={busy}
          onSave={(request) => change("Scale saved.", () => putChargeAirScale(token, request))}
        />
      </details>
      <Notice notice={notice} className="mt-2" />
    </Panel>
  );
}

/** A saved scale the daemon cannot read blocks the whole tab; only discarding
 *  it helps, so that is offered, behind the same confirmation as a revert. */
export function DiscardUnreadableScale({
  token,
  reload,
}: {
  token: string;
  reload: () => Promise<RefreshOutcome>;
}) {
  const [confirming, setConfirming] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);
  const discard = async () => {
    setFailure(null);
    try {
      await deleteChargeAirScale(token);
      await reloaded(reload());
    } catch (error) {
      setFailure(describeRefusal(error).message);
    }
  };
  return (
    <div className="flex flex-wrap items-center gap-2 text-sm">
      {confirming ? (
        <>
          <button type="button" className={dangerButtonClass} onClick={() => void discard()}>
            Confirm discard
          </button>
          <button type="button" className={buttonClass} onClick={() => setConfirming(false)}>
            Keep it
          </button>
        </>
      ) : (
        <button type="button" className={buttonClass} onClick={() => setConfirming(true)}>
          Discard the saved scale
        </button>
      )}
      {failure && (
        <p role="alert" className="m-0 text-bad">
          {failure}
        </p>
      )}
    </div>
  );
}

function ScaleForm({
  data,
  busy,
  onSave,
}: {
  data: ChargeAirScaleResponse;
  busy: boolean;
  onSave: (request: ChargeAirScaleRequest) => Promise<void>;
}) {
  const [mode, setMode] = useState<Mode>("line");
  const [slope, setSlope] = useState(String(data.scale.slope_kpa_per_v));
  const [offset, setOffset] = useState(String(data.scale.offset_kpa));
  const [points, setPoints] = useState<MeasuredRow[]>([BLANK, BLANK]);
  // Newly typed numbers are a guess until the operator says otherwise: only a
  // saved scale of their own keeps its status.
  const [status, setStatus] = useState<ChargeAirScaleStatus>(
    data.scale.source === "override" ? data.scale.status : "provisional",
  );
  const statusName = useId();
  const [note, setNote] = useState("");
  const [refused, setRefused] = useState<string | null>(null);

  const values: ScaleFormValues =
    mode === "line" ? { mode, slope, offset, status, note } : { mode, points, status, note };
  const reading = readScaleForm(values);

  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (!reading.ok) {
      setRefused(reading.message);
      return;
    }
    setRefused(null);
    void onSave(reading.request);
  };
  const setPoint = (index: number, field: keyof MeasuredRow, value: string) =>
    setPoints((rows) => rows.map((row, i) => (i === index ? { ...row, [field]: value } : row)));

  return (
    <form
      aria-label="Sensor scale"
      noValidate
      className="mt-2 flex flex-col gap-2 text-xs"
      onSubmit={submit}
    >
      <SegmentedControl
        label="Scale entry"
        options={MODES}
        value={mode}
        onChange={(next) => {
          setMode(next);
          setRefused(null);
        }}
        className="flex-wrap"
      />
      {mode === "line" ? (
        <div className="flex flex-wrap items-end gap-2">
          <label className="flex flex-col gap-1">
            Slope (kPa per volt)
            <input
              className={inputClass}
              inputMode="decimal"
              value={slope}
              onChange={(e) => setSlope(e.target.value)}
            />
          </label>
          <label className="flex flex-col gap-1">
            Offset (kPa at 0 V)
            <input
              className={inputClass}
              value={offset}
              onChange={(e) => setOffset(e.target.value)}
            />
          </label>
        </div>
      ) : (
        <div className="flex flex-col gap-2">
          <p className="m-0 text-fg-dim">
            Sensor volts at a 5 V supply (5 × sensor ratio; the CSV has that column) beside the
            absolute pressure a reference read at the same moment. Two or more at different
            voltages; the line is fitted to them.
          </p>
          {points.map((row, index) => (
            <div key={index} className="flex flex-wrap items-end gap-2">
              <label className="flex flex-col gap-1">
                Point {index + 1} volts
                <input
                  className={cn(inputClass, "w-28")}
                  inputMode="decimal"
                  value={row.volts}
                  onChange={(e) => setPoint(index, "volts", e.target.value)}
                />
              </label>
              <label className="flex flex-col gap-1">
                Point {index + 1} absolute kPa
                <input
                  className={cn(inputClass, "w-28")}
                  inputMode="decimal"
                  value={row.kpa}
                  onChange={(e) => setPoint(index, "kpa", e.target.value)}
                />
              </label>
              {points.length > 2 && (
                <button
                  type="button"
                  className={buttonClass}
                  aria-label={`Remove point ${index + 1}`}
                  onClick={() => setPoints((rows) => rows.filter((_, i) => i !== index))}
                >
                  Remove
                </button>
              )}
            </div>
          ))}
          <button
            type="button"
            className={cn(buttonClass, "self-start")}
            onClick={() => setPoints((rows) => [...rows, BLANK])}
          >
            Add point
          </button>
          {reading.ok && (
            <p role="status" className="m-0 text-fg-dim">
              These points give a slope of {reading.fit.slope.toFixed(2)} kPa per volt and an offset
              of {reading.fit.offset.toFixed(2)} kPa.
            </p>
          )}
        </div>
      )}
      <fieldset className="m-0 flex flex-col gap-1 border-0 p-0">
        <legend className="mb-1 p-0">How far to trust these numbers</legend>
        {STATUSES.map((option) => (
          <label key={option.id} className="flex items-start gap-2">
            <input
              type="radio"
              name={statusName}
              checked={status === option.id}
              onChange={() => setStatus(option.id)}
            />
            <span>
              {option.label}
              <span className="text-fg-dim">: {option.meaning}</span>
            </span>
          </label>
        ))}
      </fieldset>
      <label className="flex flex-col gap-1">
        Note (where the numbers came from)
        <input
          className={inputClass}
          // The daemon's own limit.
          maxLength={500}
          value={note}
          onChange={(e) => setNote(e.target.value)}
        />
      </label>
      {refused && (
        <p role="alert" className="m-0 text-sm text-bad">
          {refused}
        </p>
      )}
      <button type="submit" className={cn(buttonClass, "self-start")} disabled={busy}>
        {busy ? "Saving…" : "Save scale"}
      </button>
    </form>
  );
}
