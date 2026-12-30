import { useCallback, type ReactNode } from "react";

import { getEepromCopy } from "../../api/eeprom";
import { Notice } from "../../components/Notice";
import { TableScroll } from "../../components/TableScroll";
import { useControlResource } from "../../hooks/useControlResource";
import { checkText, isSecondCopy, namedCounters, recordName, recordValue } from "../../lib/eeprom";
import { refusalText } from "../../lib/romLibrary";
import { cn, smallLabelClass } from "../../styles";
import type { EepromDecoded, EepromRow } from "../../types/eeprom";
import { SureChip } from "./eepromParts";

/** One kept copy in words (W14.B2). */
export function EepromCopyView({ token, id }: { token: string; id: string }) {
  const copy = useControlResource(
    useCallback((signal: AbortSignal) => getEepromCopy(token, id, signal), [token, id]),
    { enabled: Boolean(token), intervalMs: null, describe: refusalText },
  );
  if (copy.error) {
    return <Notice notice={{ kind: "error", text: `Can't show this copy. ${copy.error}` }} />;
  }
  if (!copy.data) return <p className="text-fg-dim">Opening the copy…</p>;
  return <Decoded decoded={copy.data} />;
}

function Decoded({ decoded }: { decoded: EepromDecoded }) {
  const { records, unknown, blank, copy } = decoded;
  const group = (name: string) => records.filter((row) => row.group === name && !isSecondCopy(row));
  const counters = group("counters");
  const faults = group("fault_recording");
  const privates = [...new Map(records.filter((r) => r.private).map((r) => [r.name, r])).values()];
  const second = records.filter(isSecondCopy);
  return (
    <div className="space-y-4">
      <ul aria-label="Checks" className="space-y-1">
        {copy.checks.map((check) => (
          <li
            key={check.id}
            className={cn(
              check.status === "fail" && "text-bad",
              check.status === "not_asked" && "text-fg-dim",
            )}
          >
            {checkText(check)}
          </li>
        ))}
      </ul>
      <p className="text-fg-dim">
        Confirmed: the ECM&apos;s own program or answers show it. Inferred: a reading nothing has
        checked yet.
      </p>

      <Section title="Distance">
        <Rows rows={group("distance")} />
      </Section>

      <Section title="Counters">
        <Counters decoded={decoded} />
        <Fold summary={`All counter values (${counters.length})`}>
          <Rows rows={counters} numbered />
        </Fold>
      </Section>

      <Section title="Learned throttle, pedal and idle values">
        <Rows rows={group("learned")} />
      </Section>

      <Section title="Fault recording">
        <Faults rows={faults} />
      </Section>

      {privates.length > 0 && (
        <Section title="Private">
          <ul className="space-y-1">
            {privates.map((row) => (
              <li key={row.records} className="flex flex-wrap items-center gap-2">
                <span>{recordName(row)}: in the copy, never shown here.</span>
                <SureChip confidence={row.confidence} />
              </li>
            ))}
          </ul>
        </Section>
      )}

      {second.length > 0 && (
        <Fold summary={`Second copies the ECM keeps (${second.length})`}>
          <Rows rows={second} />
        </Fold>
      )}
      <Fold summary={`Records nothing has identified (${unknown.length})`}>
        <Rows rows={unknown} />
        {blank.length > 0 && (
          <p className="break-words text-fg-dim">
            The other records are empty: <span className="font-num">{blank.join(", ")}</span>.
          </p>
        )}
      </Fold>
    </div>
  );
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div role="group" aria-label={title} className="space-y-2">
      <h3 className={smallLabelClass}>{title}</h3>
      {children}
    </div>
  );
}

function Fold({ summary, children }: { summary: string; children: ReactNode }) {
  return (
    <details>
      <summary className="cursor-pointer text-accent-2">{summary}</summary>
      <div className="mt-2 space-y-2">{children}</div>
    </details>
  );
}

function Rows({ rows, numbered = false }: { rows: EepromRow[]; numbered?: boolean }) {
  if (rows.length === 0) return <p className="text-fg-dim">None.</p>;
  return (
    <ul className="divide-y divide-border">
      {rows.map((row) => (
        <li key={row.records} className="flex flex-wrap items-center gap-x-3 gap-y-1 py-1">
          <span className="min-w-0 flex-1 basis-48">
            {recordName(row)}
            {numbered && <span className="text-fg-dim"> (record {row.records})</span>}
          </span>
          <span className="min-w-0 break-words font-num">{recordValue(row, row)}</span>
          <SureChip confidence={row.confidence} />
        </li>
      ))}
    </ul>
  );
}

function Counters({ decoded }: { decoded: EepromDecoded }) {
  const { ignitionCycles, conditionsMet, monitors } = namedCounters(decoded);
  const singles = [
    ["Ignition cycles", ignitionCycles],
    ["Trips that could run the self-tests", conditionsMet],
  ] as const;
  if (ignitionCycles === null && conditionsMet === null && monitors.length === 0) {
    return (
      <p className="text-fg-dim">
        Which counter is which is not known for this copy: it was not matched with what the ECM
        reports.
      </p>
    );
  }
  return (
    <div className="space-y-2">
      <ul className="space-y-1">
        {singles.map(
          ([label, value]) =>
            value !== null && (
              <li key={label} className="flex flex-wrap items-center gap-2">
                <span>
                  {label}: <span className="font-num">{value.toLocaleString("en-US")}</span>
                </span>
                <SureChip confidence="confirmed" />
              </li>
            ),
        )}
      </ul>
      {monitors.length > 0 && (
        <table className="w-full text-left" aria-label="Self-test counters">
          <thead className={smallLabelClass}>
            <tr>
              <th className="py-1 pr-2">Self-test</th>
              <th className="py-1 pr-2 text-right">Ran</th>
              <th className="py-1 text-right">Could have run</th>
            </tr>
          </thead>
          <tbody>
            {monitors.map((monitor) => (
              <tr key={monitor.label} className="border-t border-border">
                <td className="py-1 pr-2">{monitor.label}</td>
                <td className="py-1 pr-2 text-right font-num">
                  {monitor.ran?.toLocaleString("en-US") ?? "—"}
                </td>
                <td className="py-1 text-right font-num">
                  {monitor.could?.toLocaleString("en-US") ?? "—"}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <p className="text-fg-dim">A counter at 0 can&apos;t be told apart, so it is not listed.</p>
    </div>
  );
}

/** The samples taken when a trouble code set, a line per quantity, newest first. */
function Faults({ rows }: { rows: EepromRow[] }) {
  if (rows.every((row) => row.raw?.every((word) => word === 0xffff))) {
    return <p className="text-fg-dim">Nothing is recorded: this part of the memory is empty.</p>;
  }
  const lines = rows.flatMap((row) =>
    row.fields.map((field, at) => ({
      key: `${row.records} ${at}`,
      name: field.name,
      unit: field.unit,
      values: field.values,
      confidence: row.confidence,
    })),
  );
  const rest = rows.filter((row) => row.fields.length === 0);
  const samples = Math.max(0, ...lines.map((line) => line.values.length));
  return (
    <div className="space-y-2">
      <p className="text-fg-dim">
        Saved when a trouble code sets. None of it has been checked against a real fault.
      </p>
      <Fold summary="Show the recording">
        {lines.length > 0 && (
          <TableScroll>
            <table className="text-left" aria-label="Fault recording samples">
              <thead className={smallLabelClass}>
                <tr>
                  <th className="py-1 pr-3">Quantity</th>
                  <th className="py-1" colSpan={samples}>
                    Samples, newest first
                  </th>
                </tr>
              </thead>
              <tbody>
                {lines.map((line) => (
                  <tr key={line.key} className="border-t border-border">
                    <th className="py-1 pr-3 font-normal">
                      <span className="flex items-center gap-2 whitespace-nowrap">
                        {line.name}
                        {line.unit ? `, ${line.unit}` : ""}
                        <SureChip confidence={line.confidence} />
                      </span>
                    </th>
                    {line.values.map((value, at) => (
                      <td key={at} className="px-1 py-1 text-right font-num">
                        {value.toLocaleString("en-US", { maximumFractionDigits: 1 })}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </TableScroll>
        )}
        {rest.length > 0 && <Rows rows={rest} />}
      </Fold>
    </div>
  );
}
