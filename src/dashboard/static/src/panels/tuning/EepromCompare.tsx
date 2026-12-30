import { useCallback, useState } from "react";

import { compareEepromCopies } from "../../api/eeprom";
import { Notice } from "../../components/Notice";
import { useControlResource } from "../../hooks/useControlResource";
import { recordName, recordValue } from "../../lib/eeprom";
import { refusalText } from "../../lib/romLibrary";
import { buttonClass, inputClass, smallLabelClass } from "../../styles";
import type { EepromChange, EepromCopy } from "../../types/eeprom";
import { formatDateTime } from "../../util/time";
import { SureChip } from "./eepromParts";

/** The records that differ between two copies (W14.B3), as after a ROM swap. */
export function EepromCompare({ token, copies }: { token: string; copies: EepromCopy[] }) {
  const [before, setBefore] = useState<string | null>(null);
  const [after, setAfter] = useState<string | null>(null);
  const [asked, setAsked] = useState<string | null>(null);
  // Unless chosen, the two newest.
  const a = before ?? copies[1]?.id ?? "";
  const b = after ?? copies[0]?.id ?? "";
  const pair = `${a} ${b}`;

  const chooser = (label: string, value: string, choose: (id: string) => void) => (
    <label className="flex min-w-0 flex-col gap-1">
      <span className={smallLabelClass}>{label}</span>
      <select className={inputClass} value={value} onChange={(event) => choose(event.target.value)}>
        {copies.map((copy) => (
          <option key={copy.id} value={copy.id}>
            {formatDateTime(copy.read_at)}
          </option>
        ))}
      </select>
    </label>
  );

  return (
    <div role="group" aria-label="Compare two copies" className="space-y-2">
      <h3 className={smallLabelClass}>Compare two copies</h3>
      <div className="flex flex-wrap items-end gap-2">
        {chooser("Before", a, setBefore)}
        {chooser("After", b, setAfter)}
        <button
          type="button"
          className={buttonClass}
          disabled={a === b}
          onClick={() => setAsked(pair)}
        >
          Compare copies
        </button>
      </div>
      {a === b && <p className="text-warn">Choose two different copies.</p>}
      {a !== b && asked === pair && <Differences key={pair} token={token} a={a} b={b} />}
    </div>
  );
}

function Differences({ token, a, b }: { token: string; a: string; b: string }) {
  const result = useControlResource(
    useCallback((signal: AbortSignal) => compareEepromCopies(token, a, b, signal), [token, a, b]),
    { enabled: Boolean(token), intervalMs: null, describe: refusalText },
  );
  if (result.error) {
    return <Notice notice={{ kind: "error", text: `Can't compare them. ${result.error}` }} />;
  }
  if (!result.data) return <p className="text-fg-dim">Comparing…</p>;
  const { changed, same } = result.data;
  if (same) return <p>The two copies are the same.</p>;
  return (
    <div className="space-y-2">
      <p>
        {changed.length === 1 ? "1 entry differs." : `${changed.length} entries differ.`} The rest
        is the same.
      </p>
      <ul aria-label="Differences" className="divide-y divide-border">
        {changed.map((change) => (
          <Difference key={change.records} change={change} />
        ))}
      </ul>
    </div>
  );
}

function Difference({ change }: { change: EepromChange }) {
  return (
    <li className="space-y-1 py-2">
      <p className="flex flex-wrap items-center gap-2">
        <span>{recordName(change)}</span>
        <SureChip confidence={change.confidence} />
      </p>
      {change.private ? (
        <p className="text-fg-dim">It changed. The value is never shown.</p>
      ) : (
        <dl className="grid grid-cols-[auto_1fr] gap-x-3">
          <dt className="text-fg-dim">Before</dt>
          <dd className="min-w-0 break-words font-num">{recordValue(change, change.a)}</dd>
          <dt className="text-fg-dim">After</dt>
          <dd className="min-w-0 break-words font-num">{recordValue(change, change.b)}</dd>
        </dl>
      )}
    </li>
  );
}
