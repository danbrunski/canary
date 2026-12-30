import { TableScroll } from "../../../components/TableScroll";
import { entryTitle } from "../../../lib/romLibrary";
import { buttonClass, cn, smallLabelClass } from "../../../styles";
import type { RomLibraryEntry } from "../../../types/romLibrary";
import { RevisionChip } from "../romLibraryParts";

/** The library images an edit can start from: label and revision match. */
export function BasePicker({
  entries,
  selectedSha,
  onChoose,
}: {
  entries: RomLibraryEntry[];
  selectedSha: string | null;
  onChoose: (sha: string) => void;
}) {
  return (
    <TableScroll>
      <table className="w-full min-w-[40rem] text-left text-sm" aria-label="Base images">
        <thead className={smallLabelClass}>
          <tr>
            <th className="py-2 pr-3">Image</th>
            <th className="py-2 pr-3">Calibration</th>
            <th className="py-2 pr-3">Revision</th>
            <th className="py-2" />
          </tr>
        </thead>
        <tbody>
          {entries.map((entry) => {
            const title = entryTitle(entry);
            const selected = entry.sha256 === selectedSha;
            return (
              <tr
                key={entry.sha256}
                className={cn("border-t border-border align-top", selected && "bg-elev-2/60")}
              >
                <td className="py-2 pr-3">
                  {title}
                  <span className="block font-num text-xs text-fg-faint">
                    {entry.sha256.slice(0, 12)}
                  </span>
                </td>
                <td className="py-2 pr-3 font-num">{entry.calibration_id ?? "not readable"}</td>
                <td className="py-2 pr-3">
                  <RevisionChip match={entry.revision_match} />
                </td>
                <td className="py-2">
                  <button
                    type="button"
                    className={buttonClass}
                    aria-pressed={selected}
                    aria-label={`Edit from ${title}`}
                    onClick={() => onChoose(entry.sha256)}
                  >
                    {selected ? "Selected" : "Use"}
                  </button>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </TableScroll>
  );
}
