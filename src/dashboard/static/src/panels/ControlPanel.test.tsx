// Behaviour of ControlPanel's Capture section, pinned before R08.12 moved it
// onto <Panel>: the header states idle/active, Start sends the typed fields,
// Tag and Stop act on the open window, and every action waits for a token.
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { READ_TIMEOUT_MS } from "../hooks/usePolling";
import { mockHttp } from "../test/harness";
import type { CaptureState } from "../types";

const mocks = mockHttp([
  "getCompanionStatus",
  "clearPi",
  "discoverPis",
  "selectPi",
  "getPreflight",
  "getControlVersion",
  "getCurrentCapture",
  "listJobs",
  "getSequenceDetector",
  "startCapture",
  "stopCapture",
  "tagCapture",
  "cancelJob",
  "getJobLogs",
  "submitJob",
  "uploadModelArtifact",
  "switchSequenceDetector",
]);
vi.doMock("../api/websocket", () => ({
  openReconnectingSocket: () => ({ close: () => undefined }),
}));

const { ControlPanel } = await import("./ControlPanel");

const COMPANION = { baseUrl: "", token: "", setBaseUrl: () => {}, setToken: () => {} };

const ACTIVE: CaptureState = {
  capture_id: "c1",
  session_id: "_capture-drive-2026-09-25T120000",
  session_path: "/data/canary/_capture-drive-2026-09-25T120000",
  started_at: "2026-09-25T12:00:00Z",
  purpose: "fuel pulls",
  protocol: "drive",
  vehicle_state: "driving",
};

function serve(capture: CaptureState | null): void {
  mocks.getCompanionStatus.mockReturnValue(new Promise(() => {}));
  mocks.getPreflight.mockResolvedValue({
    ok: true,
    checked_at: "2026-09-25T12:00:00Z",
    checks: [],
  });
  mocks.getControlVersion.mockResolvedValue({
    api_version: 1,
    package_version: "0",
    git_sha: null,
    config_token_env: "CANARY_CONTROL_TOKEN",
  });
  mocks.getCurrentCapture.mockResolvedValue({ capture, active: capture !== null, detail: null });
  mocks.listJobs.mockResolvedValue({ jobs: [], count: 0 });
  mocks.getSequenceDetector.mockResolvedValue({
    sequence_detector: { selector: "tcn", active: "tcn", active_version: null, available: {} },
  });
}

/** The Capture panel: the <section> whose <header> holds the "Capture" <h2>. */
function capturePanel(): HTMLElement {
  const heading = screen.getByRole("heading", { level: 2, name: "Capture" });
  const header = heading.closest("header");
  expect(header).not.toBeNull();
  const section = header!.parentElement!;
  expect(section.tagName).toBe("SECTION");
  return section;
}

function button(panel: HTMLElement, name: string): HTMLButtonElement {
  return within(panel).getByRole("button", { name });
}

describe("ControlPanel capture section", () => {
  afterEach(() => vi.useRealTimers());
  beforeEach(() => {
    mocks.startCapture.mockResolvedValue({ capture: ACTIVE });
    mocks.tagCapture.mockResolvedValue({ tag: {}, capture: ACTIVE });
    mocks.stopCapture.mockResolvedValue({ capture: null });
  });

  it("reads idle and starts a capture with the typed fields", async () => {
    serve(null);
    render(<ControlPanel token="t" companion={COMPANION} />);
    const panel = capturePanel();
    await waitFor(() => expect(mocks.getCurrentCapture).toHaveBeenCalled());
    expect(within(panel.querySelector("header")!).getByText("idle")).toHaveClass("text-fg-dim");

    fireEvent.change(within(panel).getByPlaceholderText("purpose"), {
      target: { value: "fuel pulls" },
    });
    await waitFor(() => expect(button(panel, "Start")).toBeEnabled());
    fireEvent.click(button(panel, "Start"));
    await waitFor(() =>
      expect(mocks.startCapture).toHaveBeenCalledWith("t", {
        purpose: "fuel pulls",
        protocol: "drive",
        vehicle_state: "driving",
        fields: {},
      }),
    );
    // Tag and Stop need an open window.
    expect(button(panel, "Tag")).toBeDisabled();
    expect(button(panel, "Stop")).toBeDisabled();
  });

  it("shows the active window, tags it and stops it", async () => {
    serve(ACTIVE);
    render(<ControlPanel token="t" companion={COMPANION} />);
    const panel = capturePanel();
    await waitFor(() =>
      expect(within(panel.querySelector("header")!).getByText("active")).toHaveClass("text-ok"),
    );
    expect(within(panel).getByText(ACTIVE.session_id)).toBeInTheDocument();
    expect(button(panel, "Start")).toBeDisabled();

    fireEvent.change(within(panel).getByPlaceholderText("tag label"), {
      target: { value: " pull 1 " },
    });
    fireEvent.click(button(panel, "Tag"));
    await waitFor(() =>
      expect(mocks.tagCapture).toHaveBeenCalledWith("t", {
        label: "pull 1",
        kind: "event",
        fields: {},
      }),
    );

    fireEvent.change(within(panel).getByPlaceholderText("stop reason"), {
      target: { value: "parked" },
    });
    await waitFor(() => expect(button(panel, "Stop")).toBeEnabled());
    fireEvent.click(button(panel, "Stop"));
    await waitFor(() =>
      expect(mocks.stopCapture).toHaveBeenCalledWith("t", { reason: "parked", fields: {} }),
    );
  });

  it("disables every capture action without a token", () => {
    mocks.getCompanionStatus.mockReturnValue(new Promise(() => {}));
    render(<ControlPanel token="" companion={COMPANION} />);
    const panel = capturePanel();
    expect(button(panel, "Start")).toBeDisabled();
    expect(button(panel, "Tag")).toBeDisabled();
    expect(button(panel, "Stop")).toBeDisabled();
    expect(mocks.getCurrentCapture).not.toHaveBeenCalled();
  });
});

describe("ControlPanel poll timing (R28.3)", () => {
  afterEach(() => vi.useRealTimers());

  it("reads at once, then 5 s after each read settles", async () => {
    vi.useFakeTimers();
    serve(null);
    render(<ControlPanel token="t" companion={COMPANION} />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(mocks.getCurrentCapture).toHaveBeenCalledTimes(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(4999);
    });
    expect(mocks.getCurrentCapture).toHaveBeenCalledTimes(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(mocks.getCurrentCapture).toHaveBeenCalledTimes(2);
  });

  it("never overlaps a slow read", async () => {
    vi.useFakeTimers();
    serve(null);
    mocks.getCurrentCapture.mockReturnValue(new Promise(() => {}));
    render(<ControlPanel token="t" companion={COMPANION} />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    expect(mocks.getCurrentCapture).toHaveBeenCalledTimes(1);
  });

  it("reports a failed first read, not a failed re-read", async () => {
    vi.useFakeTimers();
    serve(null);
    mocks.getCurrentCapture
      .mockRejectedValueOnce(new Error("first read down"))
      .mockRejectedValue(new Error("re-read down"));
    render(<ControlPanel token="t" companion={COMPANION} />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(screen.getByText("first read down")).toBeInTheDocument();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    expect(mocks.getCurrentCapture).toHaveBeenCalledTimes(2);
    expect(screen.queryByText("re-read down")).not.toBeInTheDocument();
  });

  it("stops reading on unmount", async () => {
    vi.useFakeTimers();
    serve(null);
    const { unmount } = render(<ControlPanel token="t" companion={COMPANION} />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    unmount();
    await vi.advanceTimersByTimeAsync(30_000);
    expect(mocks.getCurrentCapture).toHaveBeenCalledTimes(1);
  });

  it("holds a capture start busy until the follow-up read lands (no second Start in the gap)", async () => {
    vi.useFakeTimers();
    serve(null);
    mocks.startCapture.mockResolvedValue({ capture: ACTIVE });
    render(<ControlPanel token="t" companion={COMPANION} />);
    const panel = capturePanel();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(button(panel, "Start")).toBeEnabled();

    // The read that follows the action is slow; it is the only thing outstanding.
    let landed!: (value: unknown) => void;
    mocks.getCurrentCapture.mockReturnValue(
      new Promise((resolve) => {
        landed = resolve;
      }),
    );
    fireEvent.click(button(panel, "Start"));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(mocks.startCapture).toHaveBeenCalledTimes(1);
    // `capture` is still null, so only `busy` keeps Start from a second click
    // (which the daemon answers 409), and "completed" is not claimed yet.
    expect(button(panel, "Start")).toBeDisabled();
    expect(screen.queryByText("capture start completed.")).not.toBeInTheDocument();

    await act(async () => {
      landed({ capture: ACTIVE, active: true, detail: null });
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(screen.getByText("capture start completed.")).toBeInTheDocument();
    expect(within(panel.querySelector("header")!).getByText("active")).toBeInTheDocument();
  });
  // R28.3: `fetch` has no timeout of its own, so a Pi that dies after the POST
  // would keep Start busy for as long as the browser waits. `usePolling` gives
  // every read a limit (`READ_TIMEOUT_MS`) and fails it like any other read.
  it("releases a capture start whose follow-up read never answers, and says so", async () => {
    vi.useFakeTimers();
    serve(null);
    render(<ControlPanel token="t" companion={COMPANION} />);
    const panel = capturePanel();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    mocks.getCurrentCapture.mockReturnValue(new Promise(() => {}));
    fireEvent.click(button(panel, "Start"));
    // Let the click's refresh start its read (React applies its tick on exit).
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(READ_TIMEOUT_MS - 1);
    });
    expect(button(panel, "Start")).toBeDisabled();
    expect(screen.queryByText(/Done, but the refreshed view/)).not.toBeInTheDocument();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(
      screen.getByText(
        /Done, but the refreshed view could not be loaded: The daemon did not answer/,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText("capture start completed.")).not.toBeInTheDocument();
    expect(button(panel, "Start")).toBeEnabled();
  });
  // Operator, 2026-11-15: the action went through, so a follow-up read that
  // fails must say so instead of leaving a silently stale panel.
  it("says so when the read after a successful start fails (the POST went through)", async () => {
    serve(null);
    render(<ControlPanel token="t" companion={COMPANION} />);
    const panel = capturePanel();
    await waitFor(() => expect(button(panel, "Start")).toBeEnabled());

    mocks.getCurrentCapture.mockRejectedValue(new Error("pi went away"));
    fireEvent.click(button(panel, "Start"));
    expect(
      await screen.findByText("Done, but the refreshed view could not be loaded: pi went away"),
    ).toBeInTheDocument();
    expect(mocks.startCapture).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("capture start completed.")).not.toBeInTheDocument();
    expect(button(panel, "Start")).toBeEnabled();
  });
});
