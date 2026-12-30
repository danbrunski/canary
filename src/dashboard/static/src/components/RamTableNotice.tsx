import { useEffect, useState } from "react";

import { getRamTables, type RamTableState } from "../api/ramTables";
import { useControlStream } from "../hooks/useControlStream";
import { buttonClass, cn, noticeClass } from "../styles";
import type { ControlEvent } from "../types/control";

/** How long good news stays on screen. */
const NEWS_MS = 10_000;

/** A restart, a reload or a miss (`ram_table_keeper.py`), and the operator's own change. */
function isRamTableEvent(event: ControlEvent): boolean {
  return typeof event.action === "string" && event.action.startsWith("ram_tables.");
}

/** Tells the driver, on every page, when the ECM is not running the tables they approved.
 *
 *  A key-off loads the ECM's flashed tables again, and CANary sends the approved ones back
 *  by itself. That it did is said once; that it could not stays until dismissed, because
 *  the rest of the drive would be on the wrong tune. The daemon's state is the truth: an
 *  event only says "re-read it", so a page opened later shows the miss too. */
export function RamTableNotice({ token }: { token: string }) {
  const { events } = useControlStream(token);
  const latest = events.find(isRamTableEvent);
  const [reload, setReload] = useState<RamTableState["reload"]>(null);
  /** The miss the driver has seen, so that the next one shows again. */
  const [dismissed, setDismissed] = useState<ControlEvent | "at-load" | null>(null);
  const [newsOver, setNewsOver] = useState<ControlEvent | null>(null);

  useEffect(() => {
    if (!token) return;
    const controller = new AbortController();
    getRamTables(token, controller.signal)
      .then((state) => setReload(state.reload))
      .catch(() => {
        // Not authorized, or the Pi is away: nothing to say on every page about that.
        if (!controller.signal.aborted) setReload(null);
      });
    return () => controller.abort();
  }, [token, latest]);

  useEffect(() => {
    if (latest === undefined) return;
    const timer = window.setTimeout(() => setNewsOver(latest), NEWS_MS);
    return () => window.clearTimeout(timer);
  }, [latest]);

  const missed =
    token && (reload?.status === "not_reloaded" || reload?.status === "read_again") ? reload : null;
  if (missed !== null && dismissed !== (latest ?? "at-load")) {
    return (
      <Notice kind="error">
        <p className="m-0 font-semibold">Your RAM tables are not loaded</p>
        <p className="m-0 mt-1 text-body text-fg">
          The ECM is on its flashed tables, or may be: {missed.detail}.
        </p>
        <div className="mt-2 flex justify-end">
          <button
            type="button"
            className={cn(buttonClass, "text-xs")}
            onClick={() => setDismissed(latest ?? "at-load")}
          >
            Dismiss
          </button>
        </div>
      </Notice>
    );
  }
  const message = latest?.payload?.message;
  if (missed === null && latest !== newsOver && typeof message === "string") {
    return <Notice kind={latest?.result === "applied" ? "ok" : "busy"}>{message}</Notice>;
  }
  return null;
}

function Notice({ kind, children }: { kind: "ok" | "busy" | "error"; children: React.ReactNode }) {
  return (
    <div
      className="pointer-events-none fixed inset-x-0 top-2 z-40 flex justify-center px-2"
      aria-live="polite"
    >
      <div className={cn(noticeClass(kind), "pointer-events-auto w-full max-w-md shadow-panel")}>
        {children}
      </div>
    </div>
  );
}
