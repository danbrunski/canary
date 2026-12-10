import { createElement } from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { DatasetHealthResponse, TrainingRunsResponse } from "../types";
import { mockHttp } from "../test/harness";

const mocks = mockHttp(["getDatasetHealth", "getTrainingRuns", "submitJob", "approveTrainingRun"]);

const { DatasetHealthPanel } = await import("./DatasetHealthPanel");
const { TrainingPanel } = await import("./TrainingPanel");

const COMPANION = {
  baseUrl: "http://127.0.0.1:8765",
  token: "",
  setBaseUrl: vi.fn(),
  setToken: vi.fn(),
};

describe("DatasetHealthPanel", () => {
  it("prompts for a token when none is set (no fetch)", () => {
    render(createElement(DatasetHealthPanel, { token: "" }));
    expect(screen.getByText(/needs the control token/)).toBeInTheDocument();
    expect(mocks.getDatasetHealth).not.toHaveBeenCalled();
  });

  it("shows the readiness verdict", async () => {
    const resp: DatasetHealthResponse = {
      sessions: [
        {
          session_id: "2026-05-17T120000",
          row_count: 70,
          duration_seconds: 69,
          mode_coverage: { all: 70 },
          tags: [],
          gap_fraction: 0,
          pinned: false,
          training_candidate: true,
          parse_error_ratio: null,
          warnings: [],
        },
      ],
      total_rows: 70,
      total_duration_seconds: 69,
      mode_coverage: { all: 70 },
      channel_availability: { "obd:RPM": 1 },
      readiness: { ready: false, reasons: ["only 1 usable sessions (need ≥ 3)"] },
      warnings: [],
    };
    mocks.getDatasetHealth.mockResolvedValue(resp);
    render(createElement(DatasetHealthPanel, { token: "secret" }));
    expect(await screen.findByText("✗ Not ready to retrain")).toBeInTheDocument();
    expect(screen.getByText("only 1 usable sessions (need ≥ 3)")).toBeInTheDocument();
    expect(screen.getByText("obd:RPM")).toBeInTheDocument();
  });
});

describe("TrainingPanel", () => {
  it("renders a run with its publish status", async () => {
    const resp: TrainingRunsResponse = {
      count: 1,
      runs: [
        {
          run_id: "lstm_v1",
          model_type: "lstm_autoencoder",
          model_version: "lstm_v1",
          created_at: "2026-05-16T10:00:00+00:00",
          status: "succeeded",
          input_sessions: ["s1"],
          feature_schema: ["obd:RPM"],
          hyperparams: {},
          metrics: {
            loss_curve: [0.9, 0.5, 0.3],
            false_positive_benchmark: {
              false_positive_rate: 0.01,
              alerts_per_hour: 0.2,
              meets_v1_budget: true,
              global: {
                held_out_error_distribution: {
                  minimum: 0.01,
                  maximum: 0.4,
                  p50: 0.08,
                  p95: 0.16,
                  threshold: 0.3,
                },
              },
              k_sweep: [
                { k: 2, alerts_per_hour: 1.4, meets_v1_budget: false },
                { k: 3, alerts_per_hour: 0.2, meets_v1_budget: true },
              ],
            },
          },
          artifacts: {},
          publish_status: "active",
          compute_target: "pi",
          approved: false,
          approved_at: null,
          notes: null,
        },
      ],
    };
    mocks.getTrainingRuns.mockResolvedValue(resp);
    render(createElement(TrainingPanel, { token: "secret", companion: COMPANION }));
    expect(await screen.findByText("lstm_v1")).toBeInTheDocument();
    expect(screen.getByText("active")).toBeInTheDocument();
    expect(screen.getByText("1 runs")).toBeInTheDocument();
    expect(screen.getByText("budget ok")).toBeInTheDocument();
    expect(screen.getByText("score distribution")).toBeInTheDocument();
  });

  it("says so on the run's card when the list cannot be re-read after an approval", async () => {
    const run = {
      run_id: "lstm_v1",
      model_type: "lstm_autoencoder",
      model_version: "lstm_v1",
      created_at: "2026-05-16T10:00:00+00:00",
      status: "succeeded",
      input_sessions: [],
      feature_schema: [],
      hyperparams: {},
      metrics: {},
      artifacts: {},
      publish_status: "active",
      compute_target: "pi",
      approved: false,
      approved_at: null,
      notes: null,
    };
    mocks.getTrainingRuns
      .mockResolvedValueOnce({ count: 1, runs: [run] })
      .mockRejectedValue(new Error("pi went away"));
    mocks.approveTrainingRun.mockResolvedValue({});
    render(createElement(TrainingPanel, { token: "secret", companion: COMPANION }));
    fireEvent.click(await screen.findByRole("button", { name: "approve" }));
    expect(
      await screen.findByText("Done, but the refreshed view could not be loaded: pi went away"),
    ).toBeInTheDocument();
    expect(mocks.approveTrainingRun).toHaveBeenCalledTimes(1);
  });

  it("starts a laptop training job through the companion API", async () => {
    mocks.getTrainingRuns.mockResolvedValue({ count: 0, runs: [] });
    mocks.submitJob.mockResolvedValue({
      job: {
        job_id: "job1",
        kind: "retrain_if",
        status: "queued",
        created_at: "2026-05-17T10:00:00+00:00",
        started_at: null,
        finished_at: null,
        returncode: null,
        log_path: "job.log",
        command: [],
        params: { days: 14 },
      },
    });
    render(createElement(TrainingPanel, { token: "secret", companion: COMPANION }));

    fireEvent.click(screen.getByRole("button", { name: "Start" }));

    await waitFor(() =>
      expect(mocks.submitJob).toHaveBeenCalledWith(
        "",
        "retrain_if",
        { days: 14 },
        "http://127.0.0.1:8765",
      ),
    );
    expect(await screen.findByText(/queued on laptop/)).toBeInTheDocument();
  });

  it("with no companion URL, runs the laptop job on this server with the control token", async () => {
    mocks.getTrainingRuns.mockResolvedValue({ count: 0, runs: [] });
    mocks.submitJob.mockResolvedValue({
      job: {
        job_id: "job1",
        kind: "retrain_if",
        status: "queued",
        created_at: "2026-05-17T10:00:00+00:00",
        started_at: null,
        finished_at: null,
        returncode: null,
        log_path: "job.log",
        command: [],
        params: { days: 14 },
      },
    });
    render(
      createElement(TrainingPanel, {
        token: "secret",
        companion: { ...COMPANION, baseUrl: "", token: "ignored" },
      }),
    );

    // History is read relative to this server, with the control token.
    await waitFor(() =>
      expect(mocks.getTrainingRuns).toHaveBeenCalledWith("secret", expect.anything(), ""),
    );
    fireEvent.click(screen.getByRole("button", { name: "Start" }));
    await waitFor(() =>
      expect(mocks.submitJob).toHaveBeenCalledWith("secret", "retrain_if", { days: 14 }, ""),
    );
  });

  it("describes a refused job in the shared words (R08.2)", async () => {
    const { HttpErrorStub } = await import("../test/harness");
    mocks.getTrainingRuns.mockResolvedValue({ count: 0, runs: [] });
    mocks.submitJob.mockRejectedValue(
      Object.assign(new HttpErrorStub("HTTP 401: {}"), { status: 401, body: "{}" }),
    );
    render(createElement(TrainingPanel, { token: "secret", companion: COMPANION }));
    fireEvent.click(screen.getByRole("button", { name: "Start" }));
    expect(
      await screen.findByText("Not authorized — enter or check the control token."),
    ).toBeInTheDocument();
  });
});
