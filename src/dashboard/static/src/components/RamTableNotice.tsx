import { useState } from "react";

import { buttonClass, cn, noticeClass } from "../styles";
import type { RamTableNews } from "../types";

/** How long good news stays on screen, by the daemon's own clock. */
const NEWS_SECONDS = 10;

/** Tells the driver, on every page, when the ECM is not running the tables they approved.
 *
 *  A key-off loads the ECM's flashed tables again, and CANary sends the approved ones back
 *  by itself. That it did is said once; that it could not stays until dismissed, because
 *  the rest of the drive would be on the wrong tune. It comes with `/status`, so a screen
 *  that is not paired is told too. */
export function RamTableNotice({ state }: { state: RamTableNews | null }) {
  /** The miss the driver has seen, so that the next one shows again. */
  const [dismissed, setDismissed] = useState<string | null>(null);
  if (state === null) return null;
  const { status, detail, news } = state;
  if (status === "not_reloaded" || status === "read_again") {
    const miss = news?.at ?? "";
    if (dismissed === miss) return null;
    return (
      <Notice kind="error">
        <p className="m-0 font-semibold">Your RAM tables are not loaded</p>
        <p className="m-0 mt-1 text-body text-fg">
          The ECM is on its flashed tables, or may be: {detail}.
        </p>
        <div className="mt-2 flex justify-end">
          <button
            type="button"
            className={cn(buttonClass, "text-xs")}
            onClick={() => setDismissed(miss)}
          >
            Dismiss
          </button>
        </div>
      </Notice>
    );
  }
  if (news === null || news.age_seconds > NEWS_SECONDS || news.result === "not_reloaded") {
    return null;
  }
  return <Notice kind={news.result === "applied" ? "ok" : "busy"}>{news.message}</Notice>;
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
