import { useCallback, useState, type ReactNode } from "react";

import { getEeprom, startEepromRead } from "../../api/eeprom";
import { Notice } from "../../components/Notice";
import { Panel } from "../../components/Panel";
import { TokenRequired } from "../../components/TokenRequired";
import { followUpFailureText } from "../../hooks/followUpRead";
import { useControlResource } from "../../hooks/useControlResource";
import { PHASE_TEXT, eepromRefusals } from "../../lib/eeprom";
import { sentence } from "../../lib/ramTables";
import { refusalText } from "../../lib/romLibrary";
import { buttonClass } from "../../styles";
import type { StatusResponse } from "../../types";
import type { EepromCopy, EepromRead } from "../../types/eeprom";
import { formatDateTime } from "../../util/time";
import { EepromCompare } from "./EepromCompare";
import { EepromCopyView } from "./EepromCopyView";
import { ChecksSummaryChip } from "./eepromParts";
import { Chip } from "./romLibraryParts";

const RUNNING_POLL_MS = 1000;
const IDLE_POLL_MS = 5000;

/** The ECM's EEPROM, beside the ROM backup (W14.B): read it, look at a copy, compare two. */
export function EepromPanel({ token, status }: { token: string; status: StatusResponse | null }) {
  const [fast, setFast] = useState(false);
  const overview = useControlResource(
    useCallback((signal: AbortSignal) => getEeprom(token, signal), [token]),
    {
      enabled: Boolean(token),
      intervalMs: fast ? RUNNING_POLL_MS : IDLE_POLL_MS,
      describe: refusalText,
    },
  );
  const read = overview.data?.read ?? null;
  const copies = overview.data?.copies ?? [];
  const running = read?.state === "running";
  if (running !== fast) setFast(running);

  const [starting, setStarting] = useState(false);
  const [refused, setRefused] = useState<string | null>(null);
  const [shown, setShown] = useState<string | null>(null);
  // A read started here opens its copy when it ends; `after` is the copy before it.
  const [awaiting, setAwaiting] = useState<{ after: string | null } | null>(null);
  if (awaiting && read?.state === "done" && read.copy_id && read.copy_id !== awaiting.after) {
    setAwaiting(null);
    setShown(read.copy_id);
  }

  async function start() {
    setStarting(true);
    setRefused(null);
    const after = read?.copy_id ?? null;
    try {
      await startEepromRead(token);
      setAwaiting({ after });
    } catch (err) {
      setRefused(refusalText(err));
    } finally {
      const lost = followUpFailureText(await overview.refresh());
      if (lost) setRefused((prev) => prev ?? lost);
      setStarting(false);
    }
  }

  return (
    <Panel title="ECM EEPROM" count="Read-only">
      <div className="space-y-3 text-sm">
        <p className="text-fg-dim">
          A small memory in the ECM that the ROM backup does not include: learned values, distance,
          counters and the VIN. Reading it takes about 7 seconds, with the key on and the engine
          off.
        </p>
        {!token && <TokenRequired purpose="read the EEPROM" />}
        {overview.error && <Notice notice={{ kind: "error", text: overview.error }} />}
        {token && !overview.data && !overview.error && <p className="text-fg-dim">Checking…</p>}
        <ReadState read={read} refused={refused} status={status} />
        <button
          type="button"
          className={buttonClass}
          disabled={!token || starting || !read?.can_start}
          onClick={() => void start()}
        >
          Read the EEPROM
        </button>
        {overview.data &&
          (copies.length === 0 ? (
            <p className="text-fg-dim">No copy of the EEPROM has been saved yet.</p>
          ) : (
            <ul aria-label="EEPROM copies" className="divide-y divide-border">
              {copies.map((copy) => (
                <CopyRow
                  key={copy.id}
                  copy={copy}
                  open={shown === copy.id}
                  onToggle={() => setShown(shown === copy.id ? null : copy.id)}
                >
                  <EepromCopyView token={token} id={copy.id} />
                </CopyRow>
              ))}
            </ul>
          ))}
        {copies.length > 1 && <EepromCompare token={token} copies={copies} />}
      </div>
    </Panel>
  );
}

/** Running, failed, done or not able to start; nothing when a read can simply be started. */
function ReadState({
  read,
  refused,
  status,
}: {
  read: EepromRead | null;
  /** Why the last press of the button started nothing. */
  refused: string | null;
  status: StatusResponse | null;
}) {
  if (read?.state === "running") {
    const percent = read.bytes_total > 0 ? Math.round((read.bytes / read.bytes_total) * 100) : 0;
    return (
      <div className="space-y-2">
        <Notice
          notice={{
            kind: "busy",
            text: `${PHASE_TEXT[read.phase ?? ""] ?? "Reading"}… Leave the key on and the engine off.`,
          }}
        />
        <div
          role="progressbar"
          aria-label="EEPROM read"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={percent}
          className="h-2 overflow-hidden rounded bg-elev-3"
        >
          <div className="h-full bg-accent" style={{ width: `${percent}%` }} />
        </div>
      </div>
    );
  }
  const blockers = eepromRefusals(read?.preconditions, status);
  const notStarted = refused ?? (read?.state === "refused" ? read.reason : null);
  return (
    <>
      {notStarted ? (
        // What is in the way now is listed below in plain words; say the daemon's only
        // when nothing is.
        <Notice
          notice={{
            kind: "error",
            text: blockers.length ? "Not started." : `Not started. ${sentence(notStarted)}`,
          }}
        />
      ) : read?.state === "failed" ? (
        <Notice
          notice={{
            kind: "error",
            text: `The read failed, so no copy was saved. ${sentence(read.reason ?? "")}`,
          }}
        />
      ) : read?.state === "done" ? (
        <Notice notice={{ kind: "ok", text: "The last read saved a copy." }} />
      ) : null}
      {blockers.length > 0 && (
        <div className="text-warn">
          <p>Can&apos;t read it now:</p>
          <ul aria-label="Why it can't be read" className="list-disc space-y-1 pl-5">
            {blockers.map((reason) => (
              <li key={reason}>{reason}</li>
            ))}
          </ul>
        </div>
      )}
    </>
  );
}

function CopyRow({
  copy,
  open,
  onToggle,
  children,
}: {
  copy: EepromCopy;
  open: boolean;
  onToggle: () => void;
  /** The copy itself, under its row while open. */
  children: ReactNode;
}) {
  const when = formatDateTime(copy.read_at);
  return (
    <li className="flex flex-wrap items-center gap-2 py-2">
      <span className="font-semibold">{when}</span>
      {copy.calibration_id && <span className="font-num text-fg-dim">{copy.calibration_id}</span>}
      <ChecksSummaryChip checks={copy.checks} />
      {copy.this_vehicle === false && <Chip tone="bad">another vehicle&apos;s VIN</Chip>}
      <button
        type="button"
        className={`${buttonClass} ml-auto`}
        aria-expanded={open}
        aria-label={`${open ? "Hide" : "Show"} the copy from ${when}`}
        onClick={onToggle}
      >
        {open ? "Hide" : "Show"}
      </button>
      {open && <div className="basis-full pt-2">{children}</div>}
    </li>
  );
}
