/** How long a read may stay unanswered, decided by the endpoint it hits.
 *
 *  `usePolling` gives every read a short limit (`READ_TIMEOUT_MS`, 30 s), the
 *  right one for the Pi's control reads. A whole-session analysis is not that:
 *  the daemon runs it in its bounded single-flight child and may take minutes,
 *  answering `analysis did not finish within …s` itself when its own limit
 *  passes. A client that gave up at 30 s would show "the daemon did not
 *  answer" for a slow, healthy analysis, re-arm the poll, and pile a second
 *  request onto the child while the first still runs (aborting a fetch does
 *  not cancel the server's work).
 *
 *  So the limit is a property of the route, declared here and applied by
 *  `fetchJson` (the one place every JSON read goes through): a fetcher that
 *  reaches an analysis route carries the long limit on its own request,
 *  whichever panel or hook built it and however it wrapped the call. Nothing
 *  at a call site has to remember it. `tests/test_dashboard_read_limits.py`
 *  pins the constant to the server's and every path below to a real route. */

/** `src/control/trip_end.py` `DIGEST_TIMEOUT_SECONDS`, the limit
 *  `workbench_jobs.run_off_loop` and the trip-end digest give the child. */
export const SERVER_ANALYSIS_TIMEOUT_S = 900;

/** Past the server's own limit, so the server's answer ("analysis did not
 *  finish within 900 s") is what the operator sees, not ours. */
export const ANALYSIS_MARGIN_MS = 60_000;

export const ANALYSIS_READ_TIMEOUT_MS = SERVER_ANALYSIS_TIMEOUT_S * 1000 + ANALYSIS_MARGIN_MS;

/** The GET routes that read a whole session (or the corpus) in the daemon's
 *  analysis child, or defer to a recording capture and then compute: every
 *  route in `routes/workbench.py` that calls `run_off_loop`, the trip summary
 *  and digest that compute on first request, and the binned analysis. `{id}`
 *  stands for one path segment. A route not listed here is a stored-sidecar or
 *  configuration read and keeps the short default. */
export const ANALYSIS_ROUTES = [
  "/control/sessions/{id}/frame",
  "/control/sessions/{id}/cell-residency",
  "/control/sessions/{id}/digest",
  "/sessions/{id}/trip-summary",
  "/analysis/delivery-error",
  "/analysis/trim-surface",
  "/analysis/timing",
  "/analysis/dyno",
  "/analysis/pull-comparison",
  "/analysis/binned",
  "/control/analysis/charge-air",
] as const;

const ANALYSIS_PATTERNS = ANALYSIS_ROUTES.map(
  (route) => new RegExp(`^${route.replace("{id}", "[^/]+")}$`),
);

function pathOf(url: string): string {
  try {
    return new URL(url, "http://daemon.invalid").pathname;
  } catch {
    return url;
  }
}

/** The limit a request to `url` carries, or `null` for the polling default. */
export function readLimitFor(url: string): number | null {
  const path = pathOf(url);
  return ANALYSIS_PATTERNS.some((pattern) => pattern.test(path)) ? ANALYSIS_READ_TIMEOUT_MS : null;
}

const takers = new WeakMap<AbortSignal, (ms: number) => void>();

/** `usePolling` registers the read's signal; a request made with it can then
 *  lengthen that read's limit (never shorten it). */
export function acceptReadLimit(signal: AbortSignal, lengthen: (ms: number) => void): void {
  takers.set(signal, lengthen);
}

/** Called by `fetchJson` for every request: an analysis route declares its
 *  limit on the read that made it. A request with no signal, or a signal no
 *  poll registered (a one-off action, a test), has no limit to lengthen. */
export function declareReadLimit(signal: AbortSignal | null | undefined, url: string): void {
  if (!signal) return;
  const ms = readLimitFor(url);
  if (ms !== null) takers.get(signal)?.(ms);
}
