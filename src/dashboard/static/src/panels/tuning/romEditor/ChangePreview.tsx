import { TableScroll } from "../../../components/TableScroll";
import { countCells, plannedRows, tableName, type CellRow } from "../../../lib/ramTables";
import { buttonClass } from "../../../styles";
import type { RamTablesPreview } from "../../../types/ramTables";
import type { RomTableValues } from "../../../types/romLibrary";

/** What loading a tune into the ECM would change, before it is loaded. */
export function ChangePreview({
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
      aria-label={preview.restores_flashed ? "Drop the temporary tune" : "Changes on the ECM"}
      className="space-y-3 rounded-lg border border-accent/55 p-3"
    >
      <p className="font-semibold">
        {preview.restores_flashed ? "Back to the flashed tune: " : ""}
        {countCells(preview.cells)} would change ({perTable}).
      </p>
      {preview.warnings.map((warning) => (
        <p key={warning} className="text-warn">
          {warning}
        </p>
      ))}
      <CellTable rows={plannedRows(preview.changes, tables)} from="Now" to="New" />
      <p className="text-fg-dim">
        Park first. The engine may idle, or be off with the key on.
        {!preview.restores_flashed && " This is temporary: nothing is flashed."}
      </p>
      <div className="flex flex-wrap gap-2">
        <button type="button" className={buttonClass} disabled={!idle} onClick={onLoad}>
          {preview.restores_flashed ? "Drop it" : "Load it"}
        </button>
        <button type="button" className={buttonClass} onClick={onCancel}>
          Not now
        </button>
      </div>
    </div>
  );
}

export function CellTable({ rows, from, to }: { rows: CellRow[]; from: string; to: string }) {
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
