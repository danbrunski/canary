import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { RamReloadStatus } from "../api/ramTables";
import { RamTableNotice } from "./RamTableNotice";

/** Just enough WebSocket for useControlStream: the test pushes control events. */
class MockSocket {
  static instances: MockSocket[] = [];
  onopen: ((ev: Event) => void) | null = null;
  onmessage: ((ev: MessageEvent) => void) | null = null;
  onerror: ((ev: Event) => void) | null = null;
  onclose: ((ev: CloseEvent) => void) | null = null;
  constructor(public url: string) {
    MockSocket.instances.push(this);
  }
  close() {}
}

function fakePi(status: RamReloadStatus | null, detail = "") {
  const pi = { status, detail };
  const fetchMock = vi.fn(() =>
    Promise.resolve(
      new Response(
        JSON.stringify({
          reload:
            pi.status === null
              ? null
              : { status: pi.status, detail: pi.detail, approved_table_id: "ram-1" },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
    ),
  );
  vi.stubGlobal("fetch", fetchMock);
  return { pi, fetchMock };
}

function say(action: string, result: string, message: string) {
  act(() =>
    MockSocket.instances[0].onmessage?.(
      new MessageEvent("message", {
        data: JSON.stringify({ action, result, payload: { message } }),
      }),
    ),
  );
}

const NOT_LOADED = "Your RAM tables are not loaded";

describe("RamTableNotice", () => {
  beforeEach(() => {
    MockSocket.instances = [];
    vi.stubGlobal("WebSocket", MockSocket);
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it.each<RamReloadStatus | null>([null, "nothing_approved", "loaded", "ecm_off", "waiting"])(
    "says nothing at load when the status is %s",
    async (status) => {
      const { fetchMock } = fakePi(status);
      const { container } = render(<RamTableNotice token="t" />);
      await waitFor(() => expect(fetchMock).toHaveBeenCalled());
      await act(async () => {});
      expect(container).toBeEmptyDOMElement();
    },
  );

  it("shows a miss that happened before the page was opened, until dismissed", async () => {
    fakePi("not_reloaded", "the vehicle moved before they could be");
    render(<RamTableNotice token="t" />);
    expect(await screen.findByText(NOT_LOADED)).toBeInTheDocument();
    expect(screen.getByText(/the vehicle moved before they could be/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByText(NOT_LOADED)).toBeNull();
  });

  it("shows the next miss after one was dismissed", async () => {
    fakePi("not_reloaded", "moved");
    render(<RamTableNotice token="t" />);
    fireEvent.click(await screen.findByRole("button", { name: "Dismiss" }));
    say("ram_tables.reload", "not_reloaded", "Your RAM tables were not loaded again: moved.");
    expect(await screen.findByText(NOT_LOADED)).toBeInTheDocument();
  });

  it("says once that the tables are loaded again", async () => {
    const { pi, fetchMock } = fakePi("loaded");
    render(<RamTableNotice token="t" />);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    vi.useFakeTimers();
    say("ram_tables.reload", "applied", "Your RAM tables are loaded again.");
    expect(screen.getByText("Your RAM tables are loaded again.")).toBeInTheDocument();
    act(() => void vi.advanceTimersByTime(10_000));
    expect(screen.queryByText("Your RAM tables are loaded again.")).toBeNull();
    expect(pi.status).toBe("loaded");
  });

  it("ignores other control events", async () => {
    const { fetchMock } = fakePi("loaded");
    const { container } = render(<RamTableNotice token="t" />);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    say("pairing.requested", "ok", "someone wants to pair");
    expect(container).toBeEmptyDOMElement();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});
