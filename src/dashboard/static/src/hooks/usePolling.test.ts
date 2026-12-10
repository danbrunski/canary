import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ANALYSIS_READ_TIMEOUT_MS } from "../api/readLimit";
import { fetchJson } from "../api/core";
import { READ_TIMEOUT_MS, ReadTimeoutError, usePolling, type RefreshOutcome } from "./usePolling";

describe("usePolling delayFirst (R28.3)", () => {
  afterEach(() => vi.useRealTimers());

  it("fetches on mount by default", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn(() => Promise.resolve(1));
    renderHook(() => usePolling(fetcher, { intervalMs: 2000 }));
    expect(fetcher).toHaveBeenCalledTimes(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
  });

  it("waits one interval before the first fetch, then chains from completion", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn(() => Promise.resolve(1));
    const { result } = renderHook(() =>
      usePolling(fetcher, { intervalMs: 2000, delayFirst: true }),
    );
    expect(fetcher).not.toHaveBeenCalled();
    expect(result.current.loading).toBe(true);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1999);
    });
    expect(fetcher).not.toHaveBeenCalled();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(result.current.data).toBe(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it("fetches at once, not never, when there is no interval to wait", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn(() => Promise.resolve(1));
    const { result } = renderHook(() =>
      usePolling(fetcher, { intervalMs: null, delayFirst: true }),
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(result.current.data).toBe(1);
    let settled = false;
    act(() => {
      void result.current.refresh().then(() => {
        settled = true;
      });
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(settled).toBe(true);
  });

  it("fetches nothing when unmounted before the first interval", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn(() => Promise.resolve(1));
    const { unmount } = renderHook(() =>
      usePolling(fetcher, { intervalMs: 2000, delayFirst: true }),
    );
    unmount();
    await vi.advanceTimersByTimeAsync(10_000);
    expect(fetcher).not.toHaveBeenCalled();
  });
});

describe("usePolling refresh promise (R28.3)", () => {
  afterEach(() => vi.useRealTimers());

  function deferred<T>() {
    let resolve!: (value: T) => void;
    let reject!: (err: unknown) => void;
    const promise = new Promise<T>((res, rej) => {
      resolve = res;
      reject = rej;
    });
    return { promise, resolve, reject };
  }

  it("settles when the read it started settles, not before", async () => {
    vi.useFakeTimers();
    const reads = [deferred<number>(), deferred<number>()];
    let n = 0;
    const fetcher = vi.fn(() => reads[n++].promise);
    const { result } = renderHook(() => usePolling(fetcher, { intervalMs: null }));
    await act(async () => {
      reads[0].resolve(1);
      await vi.advanceTimersByTimeAsync(0);
    });
    let settled = false;
    act(() => {
      void result.current.refresh().then(() => {
        settled = true;
      });
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(settled).toBe(false);
    await act(async () => {
      reads[1].resolve(2);
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(settled).toBe(true);
    expect(result.current.data).toBe(2);
  });

  it("resolves, without rejecting, when the read fails", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn().mockResolvedValueOnce(1).mockRejectedValueOnce(new Error("down"));
    const { result } = renderHook(() => usePolling(fetcher, { intervalMs: null }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    let outcome = "pending";
    act(() => {
      result.current.refresh().then(
        () => {
          outcome = "resolved";
        },
        () => {
          outcome = "rejected";
        },
      );
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(outcome).toBe("resolved");
    expect(result.current.error).toBeInstanceOf(Error);
  });

  it("resolves when a newer refresh supersedes it, and when the hook unmounts", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn(() => new Promise<number>(() => {}));
    const { result, unmount } = renderHook(() => usePolling(fetcher, { intervalMs: null }));
    let first = false;
    let second = false;
    act(() => {
      void result.current.refresh().then(() => {
        first = true;
      });
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    act(() => {
      void result.current.refresh().then(() => {
        second = true;
      });
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(first).toBe(true);
    expect(second).toBe(false);
    unmount();
    await vi.advanceTimersByTimeAsync(0);
    expect(second).toBe(true);
  });

  it("resolves a refresh that is followed by an unmount in the same batch", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn(() => new Promise<number>(() => {}));
    const { result, unmount } = renderHook(() => usePolling(fetcher, { intervalMs: null }));
    let settled = false;
    act(() => {
      void result.current.refresh().then(() => {
        settled = true;
      });
      unmount();
    });
    await vi.advanceTimersByTimeAsync(0);
    expect(settled).toBe(true);
  });

  it("resolves at once while the hook is disabled", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn(() => Promise.resolve(1));
    const { result } = renderHook(() => usePolling(fetcher, { enabled: false, intervalMs: null }));
    let done = false;
    act(() => {
      void result.current.refresh().then(() => {
        done = true;
      });
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(done).toBe(true);
    expect(fetcher).not.toHaveBeenCalled();
  });
});

describe("usePolling refresh outcome (R28.3, operator 2026-11-15: a failed follow-up is loud)", () => {
  afterEach(() => vi.useRealTimers());

  /** Call `refresh()` and keep what it resolved to. */
  function track(refresh: () => Promise<RefreshOutcome>): { outcome: RefreshOutcome | null } {
    const seen: { outcome: RefreshOutcome | null } = { outcome: null };
    void refresh().then((o) => {
      seen.outcome = o;
    });
    return seen;
  }

  it("is ok when the read succeeds", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn(() => Promise.resolve(1));
    const { result } = renderHook(() => usePolling(fetcher, { intervalMs: null }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    let seen!: { outcome: RefreshOutcome | null };
    act(() => {
      seen = track(result.current.refresh);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(seen.outcome).toEqual({ status: "ok" });
  });

  it("is failed, carrying the raw error, when the read fails", async () => {
    vi.useFakeTimers();
    const down = new Error("down");
    const fetcher = vi.fn().mockResolvedValueOnce(1).mockRejectedValueOnce(down);
    const { result } = renderHook(() => usePolling(fetcher, { intervalMs: null }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    let seen!: { outcome: RefreshOutcome | null };
    act(() => {
      seen = track(result.current.refresh);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(seen.outcome).toEqual({ status: "failed", error: down });
  });

  it("is abandoned, not failed, when a newer read supersedes it", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn(() => new Promise<number>(() => {}));
    const { result } = renderHook(() => usePolling(fetcher, { intervalMs: null }));
    let first!: { outcome: RefreshOutcome | null };
    act(() => {
      first = track(result.current.refresh);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    act(() => {
      void result.current.refresh();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(first.outcome).toEqual({ status: "abandoned" });
  });

  it("is abandoned, not failed, on unmount and while disabled", async () => {
    vi.useFakeTimers();
    const hanging = vi.fn(() => new Promise<number>(() => {}));
    const mounted = renderHook(() => usePolling(hanging, { intervalMs: null }));
    let unmounted!: { outcome: RefreshOutcome | null };
    act(() => {
      unmounted = track(mounted.result.current.refresh);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    mounted.unmount();
    await vi.advanceTimersByTimeAsync(0);
    expect(unmounted.outcome).toEqual({ status: "abandoned" });

    const off = renderHook(() =>
      usePolling(() => Promise.resolve(1), { enabled: false, intervalMs: null }),
    );
    let disabled!: { outcome: RefreshOutcome | null };
    act(() => {
      disabled = track(off.result.current.refresh);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(disabled.outcome).toEqual({ status: "abandoned" });
  });

  it("an aborted read (the fetcher rejects with AbortError) is abandoned, not failed", async () => {
    vi.useFakeTimers();
    const abort = Object.assign(new Error("aborted"), { name: "AbortError" });
    const fetcher = vi.fn().mockResolvedValueOnce(1).mockRejectedValueOnce(abort);
    const { result } = renderHook(() => usePolling(fetcher, { intervalMs: null }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    let seen!: { outcome: RefreshOutcome | null };
    act(() => {
      seen = track(result.current.refresh);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(seen.outcome).toEqual({ status: "abandoned" });
  });
});

describe("usePolling read timeout (R28.3: a hung read must not hold a panel busy)", () => {
  afterEach(() => vi.useRealTimers());

  /** A read that never answers and records whether its signal was aborted. */
  function hung() {
    const signals: AbortSignal[] = [];
    const fetcher = vi.fn((signal: AbortSignal) => {
      signals.push(signal);
      return new Promise<number>(() => {});
    });
    return { fetcher, signals };
  }

  it("fails an unanswered read with ReadTimeoutError and aborts its request", async () => {
    vi.useFakeTimers();
    const { fetcher, signals } = hung();
    const { result } = renderHook(() => usePolling(fetcher, { intervalMs: null }));
    let outcome: RefreshOutcome | null = null;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    act(() => {
      void result.current.refresh().then((o) => {
        outcome = o;
      });
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(READ_TIMEOUT_MS - 1);
    });
    expect(outcome).toBeNull();
    expect(signals[1].aborted).toBe(false);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(outcome).toMatchObject({ status: "failed", error: expect.any(ReadTimeoutError) });
    expect(signals[1].aborted).toBe(true);
    expect(result.current.error).toBeInstanceOf(ReadTimeoutError);
    expect(result.current.loading).toBe(false);
  });

  it("re-arms the poll after a timeout instead of stalling on the hung read", async () => {
    vi.useFakeTimers();
    const fetcher = vi
      .fn()
      .mockReturnValueOnce(new Promise(() => {}))
      .mockResolvedValue(7);
    const { result } = renderHook(() => usePolling(fetcher, { intervalMs: 5000 }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(READ_TIMEOUT_MS);
    });
    expect(result.current.error).toBeInstanceOf(ReadTimeoutError);
    expect(fetcher).toHaveBeenCalledTimes(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(result.current.data).toBe(7);
    expect(result.current.error).toBeNull();
  });

  it("honours a per-hook limit, and null waits for as long as the read takes", async () => {
    vi.useFakeTimers();
    const short = hung();
    const quick = renderHook(() =>
      usePolling(short.fetcher, { intervalMs: null, timeoutMs: 2000 }),
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });
    expect(quick.result.current.error).toBeInstanceOf(ReadTimeoutError);

    const long = hung();
    const patient = renderHook(() =>
      usePolling(long.fetcher, { intervalMs: null, timeoutMs: null }),
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(READ_TIMEOUT_MS * 10);
    });
    expect(patient.result.current.error).toBeNull();
    expect(patient.result.current.loading).toBe(true);
  });

  it("is a failure even when the fetcher rejects with AbortError on the timeout's abort", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn(
      (signal: AbortSignal) =>
        new Promise<number>((_, reject) => {
          signal.addEventListener("abort", () =>
            reject(Object.assign(new Error("aborted"), { name: "AbortError" })),
          );
        }),
    );
    const { result } = renderHook(() => usePolling(fetcher, { intervalMs: null }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(READ_TIMEOUT_MS);
    });
    expect(result.current.error).toBeInstanceOf(ReadTimeoutError);
  });

  it("a read that answers in time leaves no timer to fail it later", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn(() => Promise.resolve(1));
    const { result } = renderHook(() => usePolling(fetcher, { intervalMs: null }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(READ_TIMEOUT_MS * 2);
    });
    expect(result.current.data).toBe(1);
    expect(result.current.error).toBeNull();
    expect(vi.getTimerCount()).toBe(0);
  });
});

describe("usePolling read timeout by route (R28.3: an analysis takes minutes)", () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  /** A daemon that never answers; the fetcher goes through the real `fetchJson`. */
  function silentDaemon() {
    vi.stubGlobal(
      "fetch",
      vi.fn(
        (_input: unknown, init?: RequestInit) =>
          new Promise<Response>((_, reject) => {
            init?.signal?.addEventListener("abort", () =>
              reject(Object.assign(new Error("aborted"), { name: "AbortError" })),
            );
          }),
      ),
    );
  }

  it("a read of an analysis route is not cut at the 30 s default, only past the server's limit", async () => {
    vi.useFakeTimers();
    silentDaemon();
    const fetcher = vi.fn((signal: AbortSignal) =>
      fetchJson<number>("/control/sessions/s1/digest", { signal }),
    );
    const { result } = renderHook(() => usePolling(fetcher, { intervalMs: 5000 }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(READ_TIMEOUT_MS * 4);
    });
    expect(result.current.error).toBeNull();
    expect(result.current.loading).toBe(true);
    // No second request piled on while the first is still running server-side.
    expect(fetcher).toHaveBeenCalledTimes(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ANALYSIS_READ_TIMEOUT_MS - READ_TIMEOUT_MS * 4 - 1);
    });
    expect(result.current.error).toBeNull();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(result.current.error).toBeInstanceOf(ReadTimeoutError);
  });

  it("a read of a control route still gives up at the default", async () => {
    vi.useFakeTimers();
    silentDaemon();
    const fetcher = (signal: AbortSignal) => fetchJson<number>("/control/tuning", { signal });
    const { result } = renderHook(() => usePolling(fetcher, { intervalMs: null }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(READ_TIMEOUT_MS);
    });
    expect(result.current.error).toBeInstanceOf(ReadTimeoutError);
  });

  it("the class holds however the fetcher wraps the call", async () => {
    vi.useFakeTimers();
    silentDaemon();
    const fetcher = async (signal: AbortSignal) => {
      const body = await fetchJson<{ summary?: number }>("/sessions/s1/trip-summary", { signal });
      return body.summary;
    };
    const { result } = renderHook(() => usePolling(fetcher, { intervalMs: null }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(READ_TIMEOUT_MS * 2);
    });
    expect(result.current.error).toBeNull();
  });
});
