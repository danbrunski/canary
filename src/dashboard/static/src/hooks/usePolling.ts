import { useCallback, useEffect, useRef, useState } from "react";

import { acceptReadLimit } from "../api/readLimit";

/** The one poll loop (R08.9). `useStatus`, `useBehaviorModels`,
 *  `useBehaviorLive` and `useControlResource` each ran their own; the last
 *  used `setInterval`, which fired again while the previous request was still
 *  in flight, stacking requests on a Pi that was already slow to answer.
 *
 *  Scheduling is completion-chained: the next fetch is armed `intervalMs`
 *  after the previous one *settles*, so two requests from one hook never
 *  overlap. `intervalMs: null` fetches once (and again on `refresh`).
 *
 *  A change of `intervalMs` (or `retryMs`) never restarts the loop: the request
 *  in flight is kept and only the pending timer is re-armed, `delay` after the
 *  last fetch settled. A slower cadence therefore fetches nothing, a faster one
 *  fetches at once only if the last result is already older than the new
 *  interval, and a cadence that flaps (a panel mounting and unmounting) cannot
 *  abort and reissue a request each time, which on the Pi's 1.3-2.6 s `/status`
 *  would queue them up. Only a new `fetcher`, `enabled`, `refresh`, or
 *  `intervalMs` going to or from `null` restarts it. */
/** How long one read may stay unanswered before it counts as failed. The Pi's
 *  slowest control read is a few seconds (`/status` 1.3-2.6 s); a read that is
 *  still silent after this is a daemon that died or a link that dropped
 *  mid-request, which `fetch` alone keeps waiting on for as long as the
 *  browser allows. Without a limit a panel that awaits its follow-up read
 *  (R28.3) stays busy that long, and a poll never re-arms. The one definition:
 *  every `usePolling`, and so every `useControlResource`, read gets it, except
 *  a read of a whole-session analysis route (`api/readLimit.ts`): the daemon
 *  runs those in its analysis child for up to 900 s, so the request itself
 *  lengthens the limit to `ANALYSIS_READ_TIMEOUT_MS`, whichever fetcher made it. */
export const READ_TIMEOUT_MS = 30_000;

/** A read got no answer within its limit. It is a failure (`failed` outcome,
 *  shown like any other), never an abandonment: the request was aborted and
 *  the view it was meant to refresh was not refreshed. */
export class ReadTimeoutError extends Error {
  constructor(timeoutMs: number) {
    super(
      `The daemon did not answer within ${Math.round(timeoutMs / 1000)} s. ` +
        "Check the Pi is powered and reachable.",
    );
    this.name = "ReadTimeoutError";
  }
}

export interface PollingOptions {
  /** Fetch only while true. Turning it off clears the state. */
  enabled?: boolean;
  /** Delay between one fetch settling and the next starting; `null` means
   *  fetch once. */
  intervalMs: number | null;
  /** Delay before the next fetch when the last one failed; omit to keep
   *  `intervalMs`. A slow poll (a 30 s one) would otherwise leave a transient
   *  failure on screen for a whole interval. */
  retryMs?: number;
  /** Wait one `intervalMs` before the first fetch instead of fetching on
   *  mount. For a poll that cannot have an answer yet (a job submitted a
   *  moment ago). A restart (`refresh`, a new `fetcher`) waits again. Ignored
   *  with `intervalMs: null`: a one-shot has no interval to wait, so it
   *  fetches at once rather than never. */
  delayFirst?: boolean;
  /** Give a read up after this long unanswered: its signal aborts and it
   *  fails with `ReadTimeoutError`, so the next poll arms and an awaited
   *  `refresh()` settles. Defaults to `READ_TIMEOUT_MS`; `null` waits
   *  forever (nothing needs it). Changing it never restarts the loop. */
  timeoutMs?: number | null;
}

/** How a `refresh()` ended. `failed` is the one outcome an action's follow-up
 *  must not swallow: the action went through, and the view it was waiting to
 *  show could not be read. `abandoned` is not a failure of any read: a newer
 *  read took over, the hook was disabled, or the panel unmounted. */
export type RefreshOutcome =
  { status: "ok" } | { status: "failed"; error: unknown } | { status: "abandoned" };

const OK: RefreshOutcome = { status: "ok" };
const ABANDONED: RefreshOutcome = { status: "abandoned" };

export interface PollingState<T> {
  /** Last successful result; kept across later failures. */
  data: T | null;
  /** Last failure, raw (callers describe it); cleared by the next success. */
  error: unknown;
  /** True until the first fetch settles (false while disabled). */
  loading: boolean;
  /** True while `data`/`error` came from a previous `fetcher` (its
   *  parameters changed) and the new fetch has not settled yet. Lets a page
   *  show "Loading…" over the old view instead of passing it off as current. */
  stale: boolean;
  /** Read again now. The promise settles when that read settles and never
   *  rejects: it resolves to `ok`, to `failed` with the raw error (also in
   *  `error`), or to `abandoned` when a newer read supersedes it, the hook is
   *  disabled, or it unmounts. A caller that must show fresh data before it
   *  reports done (an action's follow-up read) returns it to the action runner
   *  or passes it through `reloaded` (`followUpRead.ts`), which turns `failed`
   *  into the error the operator sees; a poll re-read that fails stays quiet. */
  refresh: () => Promise<RefreshOutcome>;
}

interface Snapshot<T> {
  data: T | null;
  error: unknown;
  loading: boolean;
  /** The fetcher whose request produced `data`/`error`. */
  source: unknown;
}

function initial<T>(enabled: boolean): Snapshot<T> {
  return { data: null, error: null, loading: enabled, source: null };
}

/** An aborted fetch rejects with an `AbortError` that is not reliably an
 *  `Error` under jsdom; narrow on the name. */
function isAbort(err: unknown): boolean {
  return (
    typeof err === "object" && err !== null && (err as { name?: unknown }).name === "AbortError"
  );
}

/** Poll `fetcher` (keep it stable with `useCallback`; a new identity restarts
 *  the loop). An `AbortError` is cancellation, never reported as an error. */
export function usePolling<T>(
  fetcher: (signal: AbortSignal) => Promise<T>,
  {
    enabled = true,
    intervalMs,
    retryMs,
    delayFirst = false,
    timeoutMs = READ_TIMEOUT_MS,
  }: PollingOptions,
): PollingState<T> {
  const [snapshot, setSnapshot] = useState<Snapshot<T>>(() => initial<T>(enabled));
  const [wasEnabled, setWasEnabled] = useState(enabled);
  const [tick, setTick] = useState(0);

  // Reset on an enabled flip during render rather than in the effect, so a
  // disabled hook never shows the previous token's data for a frame.
  if (wasEnabled !== enabled) {
    setWasEnabled(enabled);
    setSnapshot(initial<T>(enabled));
  }

  // Callers of `refresh` awaiting the read it starts. The loop that the tick
  // restarts takes the list and releases it when its first read settles, or
  // when that loop is torn down first (superseded, disabled, unmounted).
  const waiting = useRef<Array<(outcome: RefreshOutcome) => void>>([]);
  // A refresh in the same batch as the unmount lands on the list after the
  // running loop took its share, so nothing else would drain it.
  useEffect(
    () => () => {
      for (const resolve of waiting.current.splice(0)) resolve(ABANDONED);
    },
    [],
  );
  const refresh = useCallback(() => {
    const settled = new Promise<RefreshOutcome>((resolve) => waiting.current.push(resolve));
    setTick((t) => t + 1);
    return settled;
  }, []);

  // The cadence the running loop reads each time it arms its timer, and the
  // loop's re-arm hook (`null` while no loop runs). Declared before the loop's
  // effect so a loop that starts in the same commit reads the new cadence.
  const cadence = useRef({ intervalMs, retryMs, timeoutMs });
  const rearm = useRef<(() => void) | null>(null);
  useEffect(() => {
    cadence.current = { intervalMs, retryMs, timeoutMs };
    rearm.current?.();
  }, [intervalMs, retryMs, timeoutMs]);

  const repeating = intervalMs !== null;
  useEffect(() => {
    const mine = waiting.current;
    waiting.current = [];
    const release = (outcome: RefreshOutcome): void => {
      for (const resolve of mine.splice(0)) resolve(outcome);
    };
    if (!enabled) {
      release(ABANDONED);
      return;
    }
    const controller = new AbortController();
    let timer: number | null = null;
    let cancelled = false;
    let inFlight = false;
    let failed = false;
    let settledAt = Date.now();

    // Arm the next fetch `delay` after the last one settled (now, if that is
    // already past). Never while one is in flight: its completion arms.
    const arm = (): void => {
      if (timer !== null) window.clearTimeout(timer);
      timer = null;
      const { intervalMs: interval, retryMs: retry } = cadence.current;
      if (cancelled || inFlight || interval === null) return;
      const delay = failed ? (retry ?? interval) : interval;
      timer = window.setTimeout(() => void load(), Math.max(0, settledAt + delay - Date.now()));
    };

    const load = async (): Promise<void> => {
      timer = null;
      inFlight = true;
      failed = false;
      let outcome = ABANDONED;
      // This read's own signal: aborted with the loop, or alone on timeout.
      const read = new AbortController();
      let giveUp: number | null = null;
      let timedOut = false;
      let over = false;
      let limit = cadence.current.timeoutMs;
      const startedAt = Date.now();
      let expire: (err: ReadTimeoutError) => void = () => undefined;
      const expired = new Promise<never>((_, reject) => {
        expire = reject;
      });
      // (Re)start the clock for the limit `ms`, counted from when the read
      // began. A request to an analysis route lengthens it (`readLimit.ts`).
      const setLimit = (ms: number | null): void => {
        if (giveUp !== null) window.clearTimeout(giveUp);
        giveUp = null;
        limit = ms;
        if (ms === null || over) return;
        giveUp = window.setTimeout(
          () => {
            timedOut = true;
            // Reject first: a fetcher that rejects with `AbortError` on abort
            // must lose the race to the timeout, not win it as a cancellation.
            expire(new ReadTimeoutError(ms));
            read.abort();
          },
          Math.max(0, startedAt + ms - Date.now()),
        );
      };
      const stop = (): void => {
        over = true;
        setLimit(null);
        read.abort();
      };
      controller.signal.addEventListener("abort", stop, { once: true });
      acceptReadLimit(read.signal, (ms) => {
        if (limit !== null && ms > limit) setLimit(ms);
      });
      setLimit(limit);
      try {
        const next = await Promise.race([fetcher(read.signal), expired]);
        if (cancelled) return;
        setSnapshot({ data: next, error: null, loading: false, source: fetcher });
        outcome = OK;
      } catch (err) {
        if (cancelled || controller.signal.aborted || (isAbort(err) && !timedOut)) return;
        failed = true;
        setSnapshot((prev) => ({ data: prev.data, error: err, loading: false, source: fetcher }));
        outcome = { status: "failed", error: err };
      } finally {
        over = true;
        setLimit(null);
        controller.signal.removeEventListener("abort", stop);
        release(outcome);
      }
      inFlight = false;
      settledAt = Date.now();
      arm();
    };
    rearm.current = arm;
    if (delayFirst && repeating) arm();
    else void load();

    return () => {
      cancelled = true;
      release(ABANDONED);
      rearm.current = null;
      controller.abort();
      if (timer !== null) window.clearTimeout(timer);
    };
  }, [fetcher, enabled, repeating, delayFirst, tick]);

  const { data, error, loading, source } = snapshot;
  const stale = enabled && !loading && source !== fetcher;
  return { data, error, loading, stale, refresh };
}
