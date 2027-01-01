# T01 — Test-suite reliability

> **Archived 2027-01-01, every item done.** New flaky tests go in [`T02-flaky-tests.md`](../T02-flaky-tests.md).

Opened 2026-09-23, when the new pre-push gate (`scripts/git-hooks/pre-push`)
first ran. A gate is only as trustworthy as the suite under the conditions it
runs in, and on this laptop that includes other agent sessions running their
own tests. Same conventions as the other task files: `[x]` only with the
measurement in hand.

- [x] **T01.1 `tests/test_daemon.py` fails under host load and passes alone.**
  These tests start a real daemon, including spawned children, and give it
  1–5 s of wall clock (`asyncio.wait_for(..., timeout=1.0 | 2.0 | 5.0)` for a
  published message, a task finishing or the daemon shutting down).

  | run | commit | load average | failed |
  |---|---|---|---|
  | local CI reproduction, `-n auto` (12 workers) | `bad00f1` | not recorded | `test_run_daemon_end_to_end_telemetry_published_to_ws` (TimeoutError) |
  | the same test alone, `-n0`, three times | `bad00f1` | — | 0 of 3 |
  | pre-push gate, `-n auto` | `c7756f9` | 8.9–12.9 on 12 cores | six: `wires_retention_sweeper_task`, `does_not_start_online_training_scheduler_by_default`, `wires_online_training_scheduler_when_enabled`, `end_to_end_inference_emits_anomaly`, `disable_live_inference_skips_inference_task`, `end_to_end_telemetry_published_to_ws` |
  | `tests/test_daemon.py` alone, `-n auto` | `c7756f9` | 8.9–10.8 | 0 of 68 |
  | pre-push gate, `-n auto` | `9073929` | 9.1–9.7 (1/5-min) | `tests/test_can_obd_collector.py::test_negative_pid_response_does_not_block_following_pids`, passed serially |
  | `scripts/ci_gate.sh`, `-n auto` | `80fde31` | 7.6–11.7 | `test_run_daemon_end_to_end_telemetry_published_to_ws` again, passed serially in 4.5 s (third time in one day) |
  | `scripts/ci_gate.sh`, `-n auto` | `f0b578c` | not recorded | `test_run_daemon_end_to_end_telemetry_published_to_ws` (fourth time); `tests/test_multi_pid_batching.py::test_healthy_channels_are_not_backed_off_by_a_failed_batch`, both passed serially |
  | GitHub CI (run 35905954599), `-n auto` | `ab6676b` | not recorded | `tests/test_daemon_startup_order.py::test_run_daemon_records_while_the_live_source_is_still_building` (`assert []`: no parquet yet) — T01.5 |
  | controlled load, before the fix: 9 runs beside 12 busy-loop burners (below; the first four over `test_daemon.py`, `test_can_obd_collector.py`, `test_multi_pid_batching.py`, `test_daemon_startup_order.py`, three of them with `-x`) | `145e223` | 8.2–20.7 (1-min, at end of run) | every run: `end_to_end_telemetry_published_to_ws` 9/9, `starts_retention_sweeper_and_protects_active_session` 9/9, `does_not_start_online_training_scheduler_by_default` 4/9, `test_healthy_channels_are_not_backed_off_by_a_failed_batch` 7/9, `test_loop_falls_back_when_the_ecu_refuses_batches` 6/9 (T01.6) |
  | controlled load, after the fix: 5 runs, same command | `145e223` + T01 diff | 10.9–21.4 | 0 of 194, five times |
  | `tests/test_daemon.py` alone beside the burners, after | `145e223` + T01 diff | 15.1–29.6 | 0 of 68, five times |
  | two burners per core, after | `145e223` + T01 diff | 27.5–36.6 | 0 of 194, three times |
  | `scripts/ci_gate.sh`, `-n auto` | `3f2845d` | 18.9–23.0 (1/5-min, at the serial re-run) | `tests/test_sustained_validation.py::test_fuel_map_persists_tuples_and_known_answers_hold`, passed serially in 39 s — T01.9 |
  | `scripts/ci_gate.sh`, `-n auto` | `9d3fa4b` | 30.1 (1-min, at the serial re-run) | same test again, passed serially in 25 s — T01.9 |
  | `scripts/ci_gate.sh` vitest (full dashboard suite) | `92b5374` | not recorded | `src/panels/SessionsPanel.test.ts` › hosts SessionsCard and ReplayCard side by side; failed again in a full local `pnpm vitest run`, passed 3 of 3 alone — T01.10 |
  | `scripts/ci_gate.sh`, `-n auto` | `dda8835` | not recorded | `tests/test_daemon.py::test_run_live_inference_sequence_detector_emits_on_full_window`, passed serially in 7.5 s (a `test_daemon.py` test: T01.1's family, after its fix) |
| `scripts/ci_gate.sh`, `-n auto` | `95eca7c` | 15.67 (1-min, at the serial re-run) | same test again, passed serially in 4.9 s; the commit touched only `tests/test_layering.py` and docs — T01.13 |
| R09.2 verifier, `-m slow`, beside the R09.3 implementer | `5f6717b` | 9.77 (5-min) | `tests/test_daemon.py::test_run_daemon_end_to_end_inference_emits_anomaly`, 32.7 s against a normal 5–6 s; 8 of 9 alone |
| R09.3 implementer, `-n 4` | `5f6717b` + R09.3 diff | not recorded | the same test again, passed alone and in the slow run |
| R09.4 implementer, inner loop, beside a 31-min replay | `c9d11ab` + R09.4 diff | not recorded | `tests/test_daemon.py::test_run_live_inference_scores_during_replay_despite_engine_off_reading` (30 s hang-guard `CancelledError`), passed alone in 5.9 s |
| R09.5 verifier, inner loop | `1df5e66` | not recorded | `tests/test_can_collector.py::test_collect_can_counts_malformed_frames_without_aborting` (`assert 3 == 4`), 3 of 3 alone — T01.14 |
| `scripts/ci_gate.sh`, `-n auto` | `b7a82cd` | 11.02 (1-min, at the serial re-run) | `tests/test_background_chunk_publish.py::test_a_disk_that_keeps_failing_is_not_retried_on_every_record` (`assert 2 == 1`), passed serially in 1.4 s; a production bug, not a timing flake — T01.29 |
| `scripts/ci_gate.sh`, `-n auto` | `6707fc7` | not kept (1-min 4.3, 5-min 7.3 at the serial repeats) | `tests/test_daemon.py::test_run_live_inference_scores_during_replay_despite_engine_off_reading` (`TimeoutError` at its 30 s guard), passed serially in the gate; then failed 2 of 5 alone at 32 s, passed 15 of 15 at load 2.3-3.7 in 1.5 s. A hang, not a slowdown — T01.30 |
| `scripts/ci_gate.sh` vitest (full dashboard suite) | `7565383` | 5.59 (1-min), 8.47 (5-min) at the serial re-run | `src/panels/tuning/RomEditorPage.test.tsx` › "select, scale 2 % nearest, preview: sends the exact cells and shows the after values" and "renders a refusal by its reason", both at vitest's 5 s default timeout (5.3 s, 5.5 s); the file's 42 tests passed serially in 15 s. Both drive the operation form through `userEvent.type`; the gate ran 503 s against its ~60 s, so the box was busy |

  The pre-push hook now re-runs parallel-run failures serially once, and names
  a failure that passes serially as flaky. That keeps the gate usable. It is
  not the fix.

  Controlled load (2026-09-23, 12 cores, `stress-ng` not installed): one
  `.venv/bin/python -c "while True: pass"` per core, started 5 s before and
  killed after each run, beside
  `.venv/bin/pytest -n auto -q -rf -p no:cacheprovider tests/test_daemon.py tests/test_can_obd_collector.py tests/test_multi_pid_batching.py tests/test_daemon_startup_order.py tests/test_startup_timeline.py tests/test_replay_isolation.py`.
  - [x] Capture the failing tracebacks under controlled load: run
    `tests/test_daemon.py` with `-n auto` beside a CPU burner of one process per
    core. Record which `wait_for` expires and what the daemon was doing: which
    child was still spawning, and whether shutdown or the first publish was late.
    **Shutdown was late, every time, and always for the same reason.** All 13
    `test_daemon.py` failures in the 6 runs that kept full tracebacks (the
    other 3 kept only the summary) are the shutdown join
    `wait_for(daemon_task, timeout=5.0)` expiring (lines 873, 1112 and 2583 at
    `145e223`) while `run_daemon`'s trip-end fallback sat in
    `compute_digest_off_loop` → `wait_for(future, 900.0)`: the digest of the
    active session in a fresh `spawn` child (a new interpreter importing pandas
    and the analysis stack). The cancel logged `digest skipped for …
    (interrupted_at_shutdown)`. The first publish was never late:
    `end_to_end_telemetry_published_to_ws` had its three records before it
    failed on the join. No collector was involved (these tests pass
    `collectors=[]` or a fake).
  - [x] Replace wall-clock allowances with conditions the test controls: an
    event the daemon sets when the awaited stage is reached, a fake clock, or a
    stubbed spawn. Don't just raise the numbers: a larger timeout only moves
    the load at which it fails.
    Stubbed spawn: `tests/conftest.py::no_trip_end_digest_child` replaces
    `src.daemon.runtime.handle_trip_end_off_loop` with a recorder, applied by
    `pytestmark` in every module that starts `run_daemon` (`test_daemon.py`,
    `test_daemon_startup_order.py`, `test_startup_timeline.py`,
    `test_replay_isolation.py`); the digest child keeps its own tests in
    `tests/test_trip_end_digest.py`. Conditions: new `tests/waits.py`
    (`wait_until`, `settle`, `StopWhen`, `hang_guard_deadline`). Every
    fixed-count poll loop and sleep-then-assert-it-happened in `test_daemon.py`
    now waits for what it asserts: the sweeper's deletion, the spy being
    called, the poller's v2 swap, a second poll after the exception, a skipped
    tick, two fallback observations, the derived channels reaching the writer,
    and the startup timeline's `collector_tasks_created` /
    `first_record_stored` stages. The one number left is `HANG_GUARD_SECONDS`
    (30 s), which only turns a hang into a failure. Measured against it: the
    slowest wait, beside two burners per core (load 27–36), was `run_daemon`'s
    shutdown at 6.0 s, waiting for the dashboard app whose cold import in its
    build thread took 5.7 s; the slowest whole test was 10.9 s. That is real
    work proportional to load, so a big enough load still reaches the guard,
    about 5x above the worst measured here. No production code changed.
  - [x] Acceptance: `tests/test_daemon.py` passes 5 of 5 under `-n auto` beside
    the CPU burner. 68 passed, five runs of
    `.venv/bin/pytest tests/test_daemon.py -n auto -q -rf -p no:cacheprovider`
    beside 12 burners (1-min load 15.1–29.6 at end of run); also 194 passed,
    five runs of the six-file command above (10.9–21.4), and three runs with
    two burners per core (27.5–36.6). Before the fix, the same six-file
    command failed 9 of 9.
  - [x] Every test the gate names as "flaky under load" gets a row in the table
    above, and an item here if it is not a `test_daemon.py` test. The stamp in
    `.git/ci-gate/<sha>` records them.
    The two stamps that name any (`80fde31`, `f0b578c`) are rows above; the
    non-`test_daemon.py` tests are T01.2 (`9073929` gate), T01.3 (canary-a2's
    gate), T01.4 (`f0b578c` stamp), T01.5 (CI run 35905954599) and T01.6
    (found by the controlled-load runs).

- [x] **T01.2 `test_negative_pid_response_does_not_block_following_pids` fails under
  load.** In `tests/test_can_obd_collector.py`. It failed once in the parallel
  gate on `9073929` and passed serially in 1.8 s. Not investigated yet: find
  what it waits on in wall-clock time, and apply T01.1's remedy.
  Its stop condition ("RPM read and two requests sent") never fired: RPM holds
  the priority lane, so the one RPM read came with one request sent (probe,
  quiet machine: RPM sent and read at 0.3 ms, ENGINE_LOAD refused at 1.6 ms,
  then a Mode 03 poll the fake bus never answers, 1 s timeout). The test ended
  only at its 0.4 s deadline, so a loop that took 0.4 s to reach its first
  read failed it. Now it stops on the RPM read that *follows* the refusal
  (`StopWhen`, hang-guard deadline), with the DTC and Mode 06 polls off, and
  asserts `negative_responses == 1`, `request_timeouts == 0` and no
  ENGINE_LOAD reading. The failure did not reproduce in the 9 pre-fix burner
  runs, so the mechanism is the probe's, not a captured traceback; the test
  passed in all 8 post-fix burner runs.

- [x] **T01.3 `test_force_poll_trigger_forces_a_channel_due_immediately` fails under
  load.** In `tests/test_can_obd_collector.py`, with a 0.5 s wall-clock deadline.
  It failed in canary-a2's non-slow gate before `ab6676b` and passed 3 of 3
  serially. Same remedy as T01.1.
  Fake clock (`tests/capture_round_fakes.FakeClock`, new `_ClockedDtcBus`
  whose empty receive advances simulated time by its timeout). Three 0.1 s
  support-probe timeouts come first, so the forced read lands at 0.309 s
  simulated. On a real clock that was 0.19 s of margin before the 0.5 s
  deadline. The unforced first `DTC_STORED` read lands at 4.854 s simulated,
  so the 0.5 s window still needs the trigger. Probe: with no `request()` the
  loop does not meet the condition inside the window. It did not reproduce in
  the 9 pre-fix burner runs, and it passed in all 8 post-fix runs.

- [x] **T01.4 `test_healthy_channels_are_not_backed_off_by_a_failed_batch` fails
  under load.** In `tests/test_multi_pid_batching.py`. It failed once in the
  parallel gate on `f0b578c` and passed serially. Not investigated yet.
  Failed in 7 of the 9 pre-fix burner runs, with `a channel went silent:
  {'RPM': 8, 'SPEED': 0, 'ENGINE_LOAD': 0}`. Giving up on batching costs ten
  whole-batch timeouts of 0.05 s plus the RPM reads between them, so the first
  single SPEED read lands at 0.755 s even on a fake clock. The test gave that
  0.8 s of *wall* clock: 45 ms of scheduling delay failed it. Now it runs on
  `FakeClock` + `ScriptedEcu(answer_batches=False)` for 2.0 s simulated
  (`_BATCH_REFUSAL_WINDOW_SECONDS`, asserted below `AUTO_MISS_BACKOFF_SECONDS`
  = 30 s). Mutation check: charging every member of a failed batch a miss
  (`_update_response_state(..., emitted=False)` in the whole-batch-failure
  branch) fails it and T01.6 with `{'RPM': 0, 'SPEED': 0, 'ENGINE_LOAD': 0}`.
  0 failures in 8 post-fix burner runs.

- [x] **T01.5 `test_run_daemon_records_while_the_live_source_is_still_building`
  fails on CI.** In `tests/test_daemon_startup_order.py`. It failed on GitHub CI
  run 35905954599 (`ab6676b`) with `assert []`: no parquet file yet. It
  polled 100 × 50 ms (~5 s) for a file that the writer's 5 s
  `flush_interval_seconds` timer produces ~5.5 s after the record, so the test
  raced the timer and lost on the slower runner. Now it waits with
  `wait_until` (hang guard only), then also asserts the live source is *still*
  unbuilt when the file appears, which is the test's claim. The stand-in
  build's `release.wait(timeout=10.0)` is now the hang guard, so a slow run
  cannot release it before the test looks. The same `release` guard was fixed
  in `test_startup_timeline.py`'s `_GatedWriter`. 0 failures in 8 post-fix
  burner runs.

- [x] **T01.6 `test_loop_falls_back_when_the_ecu_refuses_batches` fails under
  load.** In `tests/test_multi_pid_batching.py`. It is not in any gate stamp.
  The controlled-load runs found it (6 of 9 pre-fix, `assert {'RPM'} >=
  {'ENGINE_LOAD', 'RPM', 'SPEED'}`). It has the same 0.8 s window as T01.4 and
  the same fix: the shared `_run_against_a_batch_refusing_ecu` on the fake
  clock. The step-down sibling `test_batch_size_steps_down_instead_of_giving_up`
  had the same 0.8 s shape but was not seen failing. It now stops once every
  asserted channel is read (`StopWhen`, hang-guard deadline). 0 failures in 8
  post-fix burner runs.

- [x] **T01.7 `test_live_replay_live_does_not_cross_contaminate_state` fails at
  `145e223`, and it is not load.** In `tests/test_replay_isolation.py`
  (`integration` tier, so it is not in the gate). It fails as a `TimeoutError`
  at shutdown, which hides the real assertion: a scratch copy that sets
  `live_b_ready` in `finally` shows `assert live_source.buffer_size > 0` fails,
  with the buffer at 0. Suspected cause, not confirmed: the 2026-09-22
  startup-order change. Records that arrive before the live source is built are
  stored but never scored, and the test's collector never waits for the source.
  Decide whether that is a test assumption to update or a live-path gap:
  records stored but never seen by inference. Found while doing T01.1.
  - [x] **Cause: the test's assumption was stale.** Probe at `6ca6d85` (quiet
    laptop, timeline stages): `collector_tasks_created` 1.55 s,
    `live_source_ready` 2.05 s. The collector's 15 fixed records ended 0.46 s
    after the daemon task started, 0.15 s before the source existed, so no
    record was ever observed and `buffer_size` stayed 0. The live sink joins
    the fanout only when the source resolves, which is S01's intended order.
  - [x] **The test now waits for conditions and fails on the real assertion.**
    Each live phase feeds records, stamped when sent, until the state it
    asserts is reached (`wait_until`: buffer filled, gate active, emitter
    fired). Live A's records are drained before the boundary
    (`health_monitor.wait_for_queues_idle(("ingest", "live"))`). Every
    collector wait also ends on `stop`, and the shutdown join is `settle`.
    "Pre-replay" emitter state is now captured inside
    `emitter.enter_replay_mode` by a spy. A snapshot taken before `start()` raced
    a live tick that could emit while `start()` awaited the writer's switch.
    That failed 2 of 5 loaded runs as `assert 2 == 1`, a live emission that is
    correctly kept. Mutation checks: skipping `live_source.reset()` in
    `ReplayController._reset_in_memory_state` fails with `assert 5 == 0` in
    3.7 s, and skipping the counter restore in `exit_replay_mode` fails with
    `assert 0 == 1`. Neither hangs. Loaded: 10 of 10 alone (`-n 4`, 12
    burners, load 6.0–15.3) and 5 of 5 alongside the six T01.8 files
    (`-n auto`, load 15.3–22.3). No production code changed.
  - [x] **Live-path gap: real, measured, and accepted.** *Operator,
    2026-09-23: losing the first 0.5–1 s after a daemon start is fine; no fix.*
    Records that arrive before the live source is built are stored but never
    observed by it. On the Pi on 2026-09-23 (`/status.startup` after the 17:46Z
    restart at `0d4b32b`: `first_record_stored` 5.078 s, `live_source_ready`
    5.598 s) that was 5.08 s → 5.6 s, a 0.52 s
    gap. The first 0.52 s of 18 stored sessions from 2026-09-18/19 held
    764–1,263 records across 35–67 channels. `LiveFeatureSource` keeps one
    current value per channel, and its ring buffer holds *tick* rows stamped
    `now`, not records. So no replay of held records could score those
    0.52 s: nothing ticks before the source exists. The only loss is the last
    value of a channel sampled only in the gap. In 12 of the 18 sessions that
    was 1–15 channels (slow/medium-tier Mode 01, GPS, DIDs). Their next
    sample came 1.5–15 s later (DIDs about 61 s, one outlier 197 s), and
    until then they read as gaps. Those sessions start at rollover or arming,
    not always at a daemon start, so the cadence figure is what transfers.
    A fix would hold the newest record per `(source, channel)` in the fanout
    while the source builds, then feed those records to the live sink when it
    joins: about 40 lines on the drain's hot path. It would buy a few seconds
    of slow-channel coverage after a daemon start, which rarely coincides
    with driving. Left open for that call; the drain docstring already states
    the behaviour.
- [x] **T01.8 Audit the remaining short wall-clock `deadline_monotonic` collector
  tests.** About 46 tests still end on one. They are in
  `test_can_obd_collector.py`, `test_multi_pid_batching.py`,
  `test_multi_did_batching.py`, `test_tx_gate.py`, `test_tuning_profile.py` and
  `test_d02_accounting.py`. None failed in 17 loaded runs, but the riskiest
  shape is a deadline that must cover several request timeouts before the thing
  asserted. Move those to `FakeClock` + `StopWhen`, as T01.3, T01.4 and T01.6
  were, before they surface in a gate.
  Measured, not guessed: a scratch plugin wrapped every `run_can_obd_loop` call
  in the six files (quiet laptop, `-n0`). For each call it recorded the
  wall-clock budget, whether the loop ended on its stop condition or on the
  deadline, the first read of each channel, and the first send of each
  service/PID. The *margin* is the budget divided by the time at which the
  asserted state was reached. The rule: convert when the margin is under 10x,
  or when the claim compares or covers the work done inside a wall-clock
  window. T01.2–T01.6 failed at margins of 1.06–1.6x.
  - [x] **Converted to `FakeClock`** (the fakes gained an optional `clock`:
    `_BatchingEcu` and subclasses, `_SchedulerDidEcu`/`_SleepyDidEcu`, new
    `_ClockedFreezeFrameBus`. A receive with nothing pending costs its timeout
    in simulated time, as in `ScriptedEcu`):
    `test_batch_silence_from_a_sleeping_ecu_does_not_narrow` (0.41 s needed of
    1.2 s, 14 timeouts first), `test_an_awake_ecu_that_ignores_batches_still_disables_batching`
    (0.35 of 1.0, 9 whole-batch timeouts), `test_an_ecu_that_refuses_batches_with_an_nrc_narrows_regardless`
    (0.13 of 0.6, 4 timeouts), `test_a_pid_whose_measured_width_contradicts_the_registry_leaves_batches`
    ×2 (0.08 of 1.0, 3 timeouts) and `test_a_desync_followed_by_silence_does_not_storm`
    (shares `_run_capture`), `test_batching_beats_single_pid_on_round_trips`
    (compared two wall-clock-bounded runs), `test_rejected_did_batches_fall_back_without_backing_off_members`
    (0.31 of 0.5), `test_did_batch_silence_from_a_sleeping_ecu_does_not_disable_batching`
    (0.44 of 0.8, 9 timeouts), `test_freeze_frame_trigger_is_consumed_once_then_reads_go_dormant`
    (sweep behind a 0.1 s timeout; its claim is about the rest of the second).
    Also `test_accounting_reconciles_over_a_whole_run_with_failing_batches`: the
    single-PID recovery it claims to reconcile came at 0.73 s of 0.8 s, so a
    loaded run silently skipped it. It now runs the 2.0 s simulated
    `_BATCH_REFUSAL_WINDOW_SECONDS` and asserts the recovery happened.
  - [x] **Converted to `hang_guard_deadline()`** (they already stop on their
    condition): `test_scheduler_polls_fast_tier_more_often_than_slow_tier`
    (0.25 of 1.0, 4 timeouts), `test_scheduler_metrics_report_rates_and_backoff_state`
    (0.056 of 0.4), `test_custom_pid_response_decodes_through_evaluator_into_custom_channel`
    (0.20 of 1.0, behind a 0.2 s timeout).
  - [x] **Left as safe, with the reason:**
    `test_query_with_tap_*` ×4 and D02's `test_failed_batch_names_every_send_it_swallowed` /
    `test_failed_batch_does_not_back_off_its_members`: one request whose own
    timeout is shorter than the deadline, with an instant answer or an
    assertion about the frame sent. `test_force_poll_trigger_ignores_unknown_channel_names`:
    asserts only that the loop returns. `test_mode06_discovery_retries_after_successful_obd_contact`
    (stops at 0.14 of 2.0), `test_dtc_poll_reads_codes_and_mil_with_engine_off_koeo`
    (0.026 of 2.0), `test_run_loop_emits_can_frames_pid_readings_and_did_readings`
    (0.007 of 1.0), `test_did_session_windows_read_gated_dids_and_resume_mode_01`
    and `test_failed_session_entry_skips_window_and_keeps_mode_01_alive` (0.35
    of 5.0), `test_did_requests_stay_quiet_outside_windows` (0.11 of 2.0,
    negative assertion): all stop on their condition, at 14x or more.
    `test_dtc_poll_skips_cleanly_when_bus_never_answers`: the Mode 03 send it
    needs is at 0.02 of 0.5, and the rest is lower bounds.
    `test_loop_batches_and_emits_one_reading_per_channel`,
    `test_every_pid_in_a_batch_lands_on_one_timestamp`,
    `test_a_capture_round_puts_every_channel_on_one_row`,
    `test_batch_readings_share_receipt_time_and_round_but_not_a_claim_of_atomicity`,
    `test_a_capture_round_with_baro_walks_every_member` ×3: the asserted state
    is reached in under 3 ms with no timeout before it, and the per-reading
    properties do not depend on how many rounds ran.
    `test_active_scheduler_batches_known_width_dids_with_full_provenance`
    (4.6 ms of 0.2 s), `test_known_answer_decode_matches_single_and_batched_scheduler_paths`
    (12.8 ms of 0.2 s, no timeout first), `test_physical_did_batch_rejects_a_different_ecu_responder`
    (about 0.01 of 0.15, then a negative assertion). tx_gate's three loop tests
    and `test_tuning_mode_does_not_defeat_passive_mode`: negative assertions,
    or the first send at 0.3 ms. `test_poll_loop_only_requests_tuning_channels_when_active`
    and `test_poll_loop_polls_everything_when_inactive`: the last channel they
    need is sent at about 0.02 of 0.6 s.
  - [x] Mutation checks on the conversions. Counting every silent batch
    failure toward narrowing (`if not counts:` → `if False:`) fails both
    sleeping-ECU tests. A `FreezeFrameTrigger.take()` that never clears fails
    the dormancy test.
  - [x] Acceptance: 5 of 5 under `-n auto` beside 12 busy-loop burners (one
    per core, killed by a trap and checked gone afterwards): 194 passed each
    run of the six files (1-min load 8.6–20.3 at end of run), and 195 passed
    each run with `tests/test_replay_isolation.py` added (15.3–22.3).

- [x] **T01.9 `test_fuel_map_persists_tuples_and_known_answers_hold` fails under
  load and passes alone.** Named "flaky under load" by the `3f2845d` gate
  (2026-09-23; the commit touched no daemon, collector or sustained-validation
  code): failed in the 8.5-minute parallel run, passed serially in 39 s with the
  host at load 18.9–23.0. It runs the `fuel-map` sustained scenario end to end
  with inference on (`_run(scenario("fuel-map"), tmp_path, inference=True)`), so
  it is the same shape as T01.1: real work with a wall-clock budget somewhere
  inside. The failing traceback was not kept (the gate prints only the summary
  line). Reproduce beside the per-core burners, record which wait expires, and
  replace it with a condition, as T01.1–T01.6 did.
  **No wait expired. The host clock stepped.** Beside 12 burners the test
  passed alone (2 of 2, 25 s each), and so did four concurrent copies (8 of 8).
  An instrumented `_heartbeat` found the cause. Each `time.time()` read sat
  between two `time.monotonic()` reads under 0.3 ms apart, and still this WSL2
  host stepped `CLOCK_REALTIME` forward +2.93 s every 32.25 s under load
  (`steps.py`, 150 s: five steps). Every process saw each step at the same
  monotonic instant, so neither the GIL nor a descheduled thread explains it.
  `run_scenario_clean` marks a stepped run invalid and reruns it, three
  attempts at most. A 17–35 s attempt beside a 32 s period can lose all three.
  One loaded run did exactly that: 118 s, 3 attempts, a +2.93 s step in the
  last, `invalid_reasons: ["host_wall_clock_step"]`. That is the test's first
  assertion, `evidence["valid"] is True`. Its other margins held under load:
  known-answer bias 0.03–0.42 rpm against a 15 rpm tolerance, slope within
  0.0007 of 1, 40–105 complete tuples against >10, and every scheduled tick
  completed.
  Fix: new `tests/conftest.py::step_free_wall_clock`. `time.time()` becomes
  the setup-time wall clock advanced by `time.monotonic()`, and so does live
  inference's `src.daemon.inference._utc_now`, which judges record freshness.
  It applies to all of `tests/test_sustained_validation.py` via `pytestmark`.
  The T01.9 test now also asserts `attempts_used == 1`. The step path, no
  longer reachable from those runs, is tested by injection:
  `test_heartbeat_records_an_injected_wall_clock_step` (+0.5 s recorded once)
  and `test_a_run_that_saw_a_wall_clock_step_is_rerun_then_reported`. Two
  mutations were run. A 1.0 s step threshold fails the first ("hung: the
  heartbeat seeing the step"), and `attempts=1` fails the second
  (`assert 1 == 2`). Acceptance: 12 of 12 passed with `attempts_used == 1`,
  as three rounds of four concurrent `pytest -n0` copies beside 12 burners
  (load 16.2–17.9, 26–35 s each). A logger in the same rounds recorded 3, 2
  and 3 host steps, so every copy ran across at least one step. The whole
  module passed, 21 of 21 (`-n 4 -m ""`, 51 s). No production code changed.

- [x] **T01.10 `SessionsPanel.test.ts` fails in the full vitest run and passes
  alone — and the gate has no retry for vitest.** Blocked the `92b5374` push
  (2026-09-23), a commit whose only dashboard change was two tag labels in
  `LoggingPage.tsx`; failed again in a full local run (1 of 357), passed 3 of 3
  run alone. The Python side of `scripts/ci_gate.sh` re-runs parallel-run
  failures serially and names them flaky; the vitest side does not, so a
  dashboard flake blocks a push outright. Two fixes: find what the test waits
  on by wall clock under load (the T01.1 approach), and give the gate the same
  serial re-run for vitest.
  **What it waited on: the text, when the next step needs the picker value.**
  The session list reaches the DOM in one commit. ReplayCard's picker gets its
  value two passive-effect passes later: SessionsPanel's selection effect,
  then ReplayCard's follow effect. A probe `MutationObserver` saw the three
  `<option>`s with `value=""` first. React's scheduler works in 5 ms slices
  timed by `performance.now()`. When a busy host uses up a slice between
  those passes, `findAllByText` resolves first: testing-library's post-wait
  drain is a single `setTimeout(0)`. The test then read `picker.value` (the
  failing test), or clicked Start (the other two), where an empty picker
  throws "Select a session first." Three full `pnpm vitest run`s beside 12
  burners did not hit it by chance, and neither did 300 render loops. A
  `performance.now()` that advances 10 ms per read, so every slice is spent,
  hit it every time: `value=""` in 50 of 50 renders, and 3 of the file's 4
  tests failed. Fix, test only (`SessionsPanel.tsx` unchanged): the file now
  keeps that clock skew in `beforeEach` as a standing load reproduction.
  `pickerHolds(id)` waits for the picker value before reading it or clicking
  Start. 4 of 4 pass under the skew. The full suite passed beside 12
  burners: 428 of 428, load 19.3.
  **Gate:** `scripts/ci_gate.sh` now re-runs the files that fail in
  `vitest related` once, with `--no-file-parallelism`. Failing again blocks the
  push. Passing prints "FLAKY UNDER LOAD" and adds them to the stamp's
  `flaky-under-load` list. Tested by extracting the block with a scratch test
  file: fails-once-then-passes gave FLAKY UNDER LOAD, exit 0 and the path in
  `.flaky`; always-fails gave "failed again serially" and exit 1. The file
  parser was checked on the ANSI-coloured and collection-error `FAIL` forms.
  Two other files failed in the loaded full-suite runs before this fix, in R08's
  area and not investigated here: `useControlResource.test.ts` (3 tests, 1 run;
  the file was being edited at the time) and `TuningContextBar.test.tsx`
  (1 test, 2 of 3 runs).

- [x] **T01.11 `tests/test_passive_restart.py::test_a_passive_arm_survives_a_restart_and_nothing_is_sent_first`
  fails under full-suite load and passes alone.** Seen 2026-09-25 in the
  isolated fast-tier run of the R05.16 commit (`-n 6`, 5875 other tests
  passing); passed 3 of 3 alone (`-n0`) and beside `test_daemon.py` +
  `test_tx_gate.py` (`-n 6`). The test came in with D03.30 (`96edfcf`) and
  drives a real restart. Reproduce beside the per-core burners (T01.1's
  method), record which wait expires, and replace it with a condition the test
  controls.
  **The wait that expired was "first collector send" (the 30 s hang guard),
  and the daemon was already dead: the two runs shared one storage root.**
  Caught on a quiet host, no burners, `-n0`, on the 3rd of a loop of runs
  (an earlier 30.9 s failure, traceback not kept, had the same duration): the second `run_daemon` raised
  `FileExistsError` in `make_session_dir` for `storage/2026-09-25T233019`,
  the first run's session directory. Session directories are named to the
  second and created `exist_ok=False` (collisions loud on purpose,
  `test_make_session_dir_refuses_collision`), so whenever the restart fell in
  the same wall-clock second as the first start, the second daemon died
  before any collector existed and `_first_status_read` waited out the guard.
  Load is incidental: it only moves where the second boundary falls. Not
  D03.30's restore ordering: `restore_passive_state` still runs synchronously
  as `run_daemon`'s first statement, before the writer and every collector,
  and the captured log shows `passive mode RESTORED ... 1799 s of its 1800 s
  TTL left` before the crash. No production code changed. The sibling
  `test_a_disarm_before_the_restart_is_not_resurrected` had the same race and
  had not been seen yet. Deterministic reproduction: a scratch pytest plugin
  pinning `src.storage.parquet_writer.datetime.now` to one instant. At `HEAD`
  both restart tests fail (the survive test after 31.2 s on "hung: first
  collector send", the disarm test on `FileExistsError`). Fix, test only:
  `_restarted(config, run)` gives each run its own storage root and keeps the
  shared control-state directory, where the passive file lives. So the test
  now also pins that restore does not depend on the session directory.
  `_run_once` now races the probe against the daemon task, so a daemon that
  dies first fails the test at once with its own traceback, not after 30 s.
  Mutation (`_restarted` returning `config` unchanged, clock pinned): both
  fail on `FileExistsError` in 3.9 s total. Fixed, clock pinned: 3 of 3 pass.
  Acceptance: the file passed 10 of 10 copies beside 12 burners (two rounds
  of five concurrent `pytest -n0` copies, 11–13 s each, 1-min load 4.8 and
  8.4 at the end of the short runs), and 15 of 15 sequential quiet runs,
  where the collision had hit 1 in 3 before.

- [x] **T01.12 `tests/test_inference_scheduling.py::test_run_live_inference_records_timing_and_shuts_down`
  fails under CI load and passes alone.** Seen 2026-09-27 in CI run
  36311185614 (`34f9886`, which touched no inference code):
  `assert snap.ticks_scheduled >= 3` got 2. Passed 5 of 5 alone (`-n0`). The
  test slept a fixed 0.4 s after starting `run_live_inference` at a 50 ms
  cadence, so the scheduler's startup (executor, first feature build) shared
  the window, and a slow start left room for only two ticks. The test measured
  the runner's startup speed, not the scheduler. Fix, test only: wait until
  three ticks are scheduled (10 s deadline, failing at once with the task if
  the pipeline dies first), then stop. The later assertions are unchanged.
  Acceptance: 10 of 10 copies (two rounds of five concurrent `pytest -n0`)
  beside 12 CPU burners, and the whole file 28 of 28.

- [x] **T01.13 `tests/test_daemon.py::test_run_live_inference_sequence_detector_emits_on_full_window`
  fails under gate load and passes alone.**
  - **Seen twice in the parallel push gate:** at `dda8835`, and again on
    2026-09-27 at `95eca7c` (load average 15.67, with another session running).
    The second commit touched no `src/` code. It passed serially both times,
    in 7.5 s and then 4.9 s.
  - **Not T01.12's shape.** The test's only wait is
    `settle(sub.get())`, the 30 s `HANG_GUARD_SECONDS`, not a short
    wall-clock bound. So the failure may be an assertion (the first message
    on the anomalies broadcaster not being `lstm_autoencoder`) rather than a
    timeout.
  - **No traceback survives.** `scripts/ci_gate.sh` writes the pytest log
    inside its throwaway worktree, which is deleted afterwards.

  **Do:**
  1. Capture the failure by running the file beside one CPU burner per
     core, as in T01.1's controlled-load recipe.
  2. Fix the test, not the daemon, unless the traceback shows a daemon bug.
  3. Consider having `ci_gate.sh` copy the log out of the worktree when a
     test fails, so the next flake keeps its traceback.

  **Acceptance:** 10 of 10 copies under the controlled load, as in T01.12.

  *Fixed 2026-10-03, test only.* The failure was the hang, not an assertion.
  Beside 12 burners (load average 13.8), 7 of 20 copies failed after ~37 s
  with `TimeoutError` in `settle(sub.get())`. The passing copies took 9–10 s.
  - **Cause.** The test fed the live source a single `obd:RPM` record and
    then waited. Scoring needs `vehicle_state` `engine_running`, which needs
    OBD fresher than `FRESHNESS_THRESHOLD_SECONDS` (10 s,
    `src/vehicle_state.py`). A loaded startup (the captured log shows
    "overran 14 deadline(s)" first) could take the first scoreable tick past
    10 s. The vehicle then read `engine_off`, every tick counted
    `skipped_vehicle_state`, nothing fed RPM again, and the test waited out
    the 30 s guard.
  - **Mutation.** The old one-record shape, stamped 11 s old, never emits on
    a quiet machine (`TimeoutError` at an 8 s cap).
  - **Fix.** A feeder task keeps observing RPM every 0.2 s until `stop`, as a
    running engine does. It is awaited with the inference task. The
    assertions are unchanged.
  - **Acceptance.** 20 of 20 copies (four rounds of five concurrent
    `pytest -n0`) beside 12 burners, load average 12.2. The whole
    `tests/test_daemon.py` passed 69 of 69.
  - **Gate log (Do 3).** `scripts/ci_gate.sh` now copies a failed pytest or
    vitest log out of the worktree to `.git/ci-gate/failed-logs/` before the
    serial re-run, keeps the newest 20, and prints the path. The next flake
    keeps its traceback.

- [x] **T01.14 `tests/test_can_collector.py::test_collect_can_counts_malformed_frames_without_aborting`
  races its own stop condition.**
  - **Seen** 2026-09-27 by the R09.5 verifier in an inner-loop run at
    `1df5e66`, which touched nothing in `can_collector`. The failure was
    `assert 3 == 4` on `parse_errors`. It passed 3 of 3 alone.
  - **Diagnosis (verifier, not yet confirmed under controlled load).** The
    test sets `stop` once the queue holds 8 frames, which can happen before
    the collector reads the 4th malformed frame. The assertion then counts
    three.
  - **Do:** wait for `stats.parse_errors == 4`, or for all 12 bus calls to be
    consumed, before setting `stop`, with a deadline in the style of
    `tests/waits.py`. Fix the test only.
  - **Acceptance:** 10 of 10 copies beside 12 CPU burners, as in T01.12.

  *Fixed 2026-10-03, test only.* The diagnosis is confirmed. `FlakyBus`
  serves good frames on calls 1, 2, 4, 5, 7, 8, 10 and 11 and raises on 3, 6,
  9 and 12. So the queue reaches 8 at call 11's push, and `CanReader` checks
  `stop` before call 12. If the reader loses the CPU between that push and
  that check, the loop sees 8 frames, sets `stop`, and the 4th malformed
  frame is never read. Under plain load the window is too narrow to hit: the
  old test passed 40 of 40 beside 12 burners. Deterministic reproduction: a
  scratch fixture wrapping `ThreadHandoff.push` to sleep 0.2 s after the 8th
  push. The old condition then fails with exactly `assert (8, 3, 8) == (8, 4,
  8)`, and the new one passes. The test now waits with `wait_until(bus.calls >
  bus.total_calls)`: the reader has asked past the script, so all 12 scripted
  results were consumed. It then `settle`s the task. Acceptance: 10 of 10
  copies (two rounds of five concurrent `pytest -n0`) beside 12 burners, load
  average 9.4. The whole file passed 29 of 29 under the same load.

- [x] **T01.15 `tests/test_control_can_activity.py::test_can_activity_reports_frame_rate_and_changed_bytes`
  failed once under load and passes alone.**
  - **Seen** 2026-10-03 in an inner-loop run (`-m "not integration and not
    ml_training and not slow"`, 12 workers) while two replay processes ran
    beside it, on an uncommitted R09.8 tree that touched no CAN or
    can_activity code. 1 failed, 6,392 passed. The assertion was not
    captured.
  - **Not reproduced:** 4 of 4 alone, then 20 of 20 copies (four rounds of
    five concurrent `pytest -n0`) beside 12 CPU burners.
  - **Suspected shape.** The test's subject is a 0.3 s sampling window
    (`seconds: 0.3`). A sender thread starved inside that window delivers
    fewer than two frames, so `changed_byte_indices` (which needs two
    frames that differ) or `frame_count > 0` fails. The window is the
    subject, so its number stays (`tests/waits.py`). The fix is probably to
    have the sender produce frames throughout the window regardless of
    scheduling, or to assert on what arrived.
  - **Do:** capture the failing assertion first. The gate now keeps failed
    logs in `.git/ci-gate/failed-logs/` (T01.13), so the next occurrence will
    have it. Then fix the test.
  - *Fixed 2026-10-05, test only, without the failing assertion* (no kept log
    has caught it since). The suspected shape is the only way this test can
    go wrong: everything it asserts depends on a wall-clock sender thread
    getting scheduled inside the window. The window now runs on a clock that
    moves 0.05 s per `recv` (`can_activity.time` patched). The route still opens
    the real virtual-bus handle through `bus_factory`; four frames are queued
    on it as soon as it opens, so six polls fill the 0.3 s window. The window
    keeps its number, and the asserts got stricter: exactly 4 frames,
    `hz == 13.333`, `duration_seconds == 0.3`, first/last hex, and 0x123 as
    the only id, plus the old `changed_byte_indices == [0]`.
  - *Loaded runs.* The test was repeated with a scratch `pytest_generate_tests`
    plugin (pytest-repeat is not installed). Before the fix: 40 of 40 at
    `-n 8` beside 12 burners, and 120 of 120 at `-n 12` beside 24 burners
    (load 33–37). Like the entry above, I could not reproduce it. After: 80 of
    80 at `-n 8` beside 12 burners (load 15–20), then the whole file, 60
    copies of each of its 4 tests, at `-n 12` beside 24 burners (load 42):
    240 of 240.

- [x] **T01.16 `tests/test_multi_did_batching.py::test_known_answer_decode_matches_single_and_batched_scheduler_paths`
  read no DID on a slow CI runner.**
  - **Seen** 2026-10-03 in CI run 37153594932 (`12fcba9`, P02.2, which
    touched no collection code). It failed with `assert {} == {'DID_1101': …}`:
    the first of the two scheduler passes produced no DID reading at all. It is
    a slow-tier test, so the push gate never ran it.
  - **Cause.** `run_can_obd_loop` was given `time.monotonic() + 0.2` of real
    wall clock, the same shape T01.8 fixed in the test below it.
  - *Fixed 2026-10-03, test only.* Each pass runs on its own `FakeClock`
    (`install_clock`, and `_SchedulerDidEcu(clock=clock)`), with a 0.5 s fake
    deadline. The file passed 3 of 3 runs, and the test passed 20 of 20 copies
    (four rounds of five concurrent `pytest -n0`) beside 12 CPU burners.

- [x] **T01.17 `tests/test_inference_scheduling.py::test_run_live_inference_records_timing_and_shuts_down`
  failed again under load after T01.12.**
  - **Seen** 2026-10-04 in the push gate for `12a2351` (USB ADC v2, which
    touched no inference code), parallel run; it passed on the serial
    rerun. Log: `.git/ci-gate/failed-logs/20261004T212734Z-12a2351-pytest.log`.
  - **What failed:** the ticks arrived (T01.12's wait held), but
    `snap.stages` lacked `compute` and `isolation_forest`: the log shows
    "in-flight inference compute did not finish within 1.0s; releasing the
    worker without waiting" and 46 overrun deadlines. Under load no compute
    finished before `stop`, so no compute stage was ever timed.
  - **Do:** wait for `ticks_completed >= 1` (a computed tick), not only
    `ticks_scheduled >= 3`, before setting `stop`, with the same 10 s bound.
  - *Fixed 2026-10-05, test only.* The test now uses `tests.waits.wait_until`
    (the hang guard, not a 10 s pass/fail number) to wait for exactly what it
    asserts before it sets `stop`: `ticks_scheduled >= 3`, `ticks_completed >= 1`,
    and all five timed stages. `ticks_completed` alone is not enough, because a
    tick with nothing to score is applied inline and records no `compute`. The
    join is now `settle(task)`, where it was `wait_for(task, 2.0)`. A compute
    still running at `stop` can outlive `close`'s 1 s bounded join by design:
    the executor is released and the release is logged. So the no-worker-thread
    check now waits for the thread to exit, where it used to check once.
  - *Loaded runs* (`-n 8`, 12 burners, the test repeated by a scratch plugin):
    before, 31 of 40 passed. All nine failures were `ticks_completed == 0` with
    `ticks_scheduled` at 3–4, the shape seen in the gate. After, 80 of 80 at
    load 15–20, then 60 of 60 at `-n 12` beside 24 burners (load 42).

- [x] **T01.18 `tests/test_sequence_bakeoff.py::test_main_writes_json` crashed
  its xdist worker in the `ml_training` tier.**
  - **Seen** 2026-10-04 in the push gate for `12a2351`: "worker 'gw8'
    crashed", 1 failed, 121 passed in 433 s. Passes alone (`-n0`, 79 s).
  - **Suspected shape:** memory. Torch bake-offs in parallel workers on the
    laptop. The crash left no traceback, so the next occurrence should
    check `dmesg` for the OOM killer first.
  - **Do:** confirm the cause, then cap the tier's workers or mark the
    bake-off serial.
  - **Cause confirmed: the global OOM killer.** The kernel journal
    (`journalctl -k`, no sudo needed) shows it during the `12a2351` gate
    (stamped 21:31:21Z, 1002 s). At 15:25:33 MDT the box had `Free swap = 0kB`
    of 8 GB. About 37 `python3` processes were up: twelve torch-sized ones
    (~42 GB virtual) from one xdist run, plus another session's pytest workers.
    The killer took pids 2091713 (anon-rss 988 MB) and 2091694 (1.09 GB, at
    15:26:14), both torch workers from that 12-process group. It also killed
    user `systemd`, `dbus-daemon` and others. The same journal has 13 more
    `python3` OOM kills between 21:17 and 22:05 MDT that day.
  - **Measured.** `test_main_writes_json` alone (`-n0`, `/usr/bin/time -v`)
    peaks at **1.76 GB RSS**. Over the whole tier at 4 workers, the largest
    single worker reached **2.03 GB**, and `MemAvailable` fell from ~13 GB to
    7.8 GB. Twelve workers at ~2 GB each is ~24 GB on a 15 GB laptop with
    8 GB of swap that other sessions also use.
  - *Fixed 2026-10-05: workers capped, the bake-off left parallel.* The repo
    had no serial-marker or `xdist_group` mechanism. Every tier picks up
    `-n auto` from `addopts`, so the cap goes where `auto` is resolved.
    `tests/conftest.py` implements xdist's `pytest_xdist_auto_num_workers`.
    When `-m` keeps `ml_training` tests and drops unmarked ones
    (`selects_ml_training_tier`: `-m ml_training`, `-m "ml_training or slow"`),
    `auto` becomes `min(4, cores)` (`ML_TRAINING_MAX_WORKERS`). Every other
    selection keeps every core. An explicit `-n N` or
    `PYTEST_XDIST_AUTO_NUM_WORKERS` still overrides it. `ci_gate.sh` runs
    bare `pytest -m ml_training`, so it gets the cap with no edit, and so does
    a hand run. `tests/test_ml_tier_workers.py` pins the selection rule (9
    cases). Verified: `pytest -m ml_training` gives `created: 4/4 workers`, and
    a default-tier run still gives `12/12`. The full tier at 4 workers passed
    122 tests (1 skipped) in 183 s. Its only errors were 3 collection errors
    per worker, from another session's uncommitted λ-chain edits
    (`test_analysis_tuning.py`, `test_bank_balance_persistence.py`,
    `test_workbench_analysis.py`).

- [x] **T01.19 `tests/test_candidate_promotion.py::test_a_held_out_fit_hashes_as_it_did_before_promotion_existed`
  pinned a digest of floats.**
  - **Seen** 2026-10-05 in CI run 37269461354 (shard 3/4, on `798db53`):
    the reference hashed `fc80c781…` where the laptop gives `36844796…`; the
    next run passed. Not load or order: the reference is *fitted*, and its
    floats differ in the last bits across machines/BLAS builds, so a literal
    digest of them is not portable.
  - **Fixed:** the test now pins the property it was written for — unset
    promotion fields stay out of the hash — by recomputing the fingerprint
    from the reference's own payload without those fields, and checks that a
    set field does change it. No literal digest of fitted floats remains.

- [x] **T01.20 `tests/test_retrain_script.py::test_run_benchmark_gate_runs_the_evaluation_protocol_and_discovers_prior_baseline`
  failed under parallel load.**
  - **Seen** 2026-10-05, twice during the A02.3 work (no fix landed between):
    - in a `-n 4 -k benchmark_gate` run of `tests/test_retrain_script.py`
      (1 failed, 5 passed). It passed alone with `-n0` (73 s) and in the next
      134-test `-n 4` run.
    - by the verifier under `-n auto`: an Isolation Forest score-cache
      `.pkl` got a new inode mid-test. It passes alone.
  - **Suspected shape:** the test, or the harness it runs, reads a cache
    file that another worker or another phase of the same test rewrites in
    place, and asserts on the file's identity (inode) rather than on its
    content. Not confirmed; the first failure's output was not kept.
  - **Do:** reproduce under `-n auto` with `--count`/a loop, find which cache
    path is shared (test `tmp_path` vs a module- or repo-level cache dir), and
    either give each test its own cache root or assert on content, not inode.
  - **Not a shared cache path.** The score cache root is the test's own
    `tmp_path/cache/evaluation_frames/scores` (every failing path below sits
    under `/tmp/pytest-of-dan/pytest-*/test_run_benchmark_gate_runs_t0/`).
    xdist alone does not reproduce it: 24 copies at `-n auto` (12 workers,
    load 9–14, scratch `pytest_generate_tests` plugin) passed 24 of 24 on
    `83188bc`.
  - **Cause: the cache keys on the shared working tree.** The harness's
    key inputs (`scripts/evaluate_detectors.py::key_inputs`) include `code`
    (`code_version`: every `src/**/*.py`), the config file, the bindings, the
    behavior models and `data` (`data/*.yaml`, the DBCs, the profile's
    files), all read from the live checkout, and the component key carries
    `code`. The test runs the gate three times over about a minute while
    other sessions edit `src/` and `data/` (28 such files modified within
    the four hours before this run). An edit between the first and second
    gate makes the second run key under a new `isolation_forest-<code>`
    directory, so `written()` grows a path (pytest prints
    `{PosixPath('/...kl'): 2175381} == {PosixPath('/...kl'): 2171381}`, which
    reads as "a `.pkl` got a new inode"); an edit during the first gate makes
    it discard its entries ("score cache: nothing kept; key inputs changed
    during the run: code"), so `assert kept` fails. The cache is right both
    times; the test was deciding on whether anyone saved a file.
  - **Reproduced deterministically.** A scratch plugin ran the harness child
    with `evaluation_cache.code_version` salted, i.e. the edit another
    session makes. Before the fix, 12 copies at `-n auto` per shape: edit
    between gates 12 of 12 failed (`assert written() == kept`), edit inside
    the first gate 12 of 12 failed (`assert kept` → `{}`).
  - *Fixed 2026-10-07, test only (no production change).* The gate now runs
    the harness through `tests/pinned_checkout_harness.py`
    (`retrain.EVALUATE_DETECTORS_SCRIPT` patched, so `run_evaluate_detectors`
    still launches it as its own process). That script runs the real
    `evaluate_detectors.main` with the five checkout key inputs (`code`,
    `config_file`, `bindings`, `behavior_models`, `data`) held at the values
    the test's first harness run hashed, recorded in a `tmp_path` JSON file
    (`CANARY_TEST_SCORE_KEY_PINS`); spawned scoring workers load it as
    `__mp_main__` and re-check against the same pins. What the test owns, the
    IF artifact and the sessions' frames, is still keyed live, and the inode
    assertion stands. The test now also asserts that all five pins were
    recorded, so a gate that bypassed the pinned harness fails. After, the
    same probe loops: 12 of 12 passed per shape (the salt verified applied:
    `T01-PROBE` lines in the child's stderr), and the unprobed loop, 24 copies
    at `-n auto` (load 12–15), passed 24 of 24.
  - **Left exposed:** an edit that changes the parsed config
    (`canary.example.yaml`, the profile's config files: `feature_key` hashes
    `config.model_dump`) or the decoded value of the fixture's own channels
    between gates still rekeys the second run. Both are real inputs to the
    scores, not hashes of the tree.

- [x] **T01.21 `tests/test_replay.py::test_rows_already_due_yield_the_loop_every_few_milliseconds`
  judged the per-row yield by wall time.**
  - **Seen** 2026-10-05 in the push gate for `cb2eda9` (an unrelated B03.7
    commit), parallel and serial at load average ~31: longest heartbeat gap
    0.107 s against a 0.04 s bound, with the yield working (most gaps were
    the expected ~5 ms; a few were preemption).
  - **Fixed:** the test now counts the rows emitted between consecutive
    heartbeat turns -- more than 10 turns, none carrying 20,000 of the
    60,000 rows -- so load cannot decide it. With `_MAX_HOLD_SECONDS = 1e9`
    it fails (`assert 1 > 10`: the whole chunk in one turn).

- [x] **T01.22 `tests/test_replay.py::test_a_fast_pass_never_holds_the_event_loop[0.0]`
  judged the replay's yield by wall time.**
  - **Seen** 2026-10-08 in the push gate for `2eefc0d` (the 0x1134 rename),
    parallel run at load average ~13: longest heartbeat gap 0.229 s against a
    0.15 s bound. Passed serially (FLAKY UNDER LOAD).
  - **Fixed** the T01.21 way: the heartbeat records rows emitted per loop
    turn. More than 50 turns are required, none carrying 2,000 of the 20,000
    rows. The off-loop read is checked by thread identity: every `_read_chunk`
    call runs off the event loop's thread. The gc-disable workaround is gone,
    because nothing is timed any more. Mutations: with `_MAX_HOLD_SECONDS =
    1e9` it fails (`10000 < 2000`); with `asyncio.to_thread` run inline on the
    loop it fails (`38 > 50`).

- [x] **T01.23 `tests/test_evaluate_detectors_script.py::test_workers_and_the_score_cache_leave_the_report_unchanged`
  decided on whether anyone saved a file under `src/` or `data/`.**
  - **Seen** 2026-10-08 on `398165a`: failed once in a plain `-n0` run (the
    assertion's output was not kept) while a concurrent D03.38 session was
    editing `src/collection/`; passed in the next run. The T01.20 sibling its
    commit recorded (same exposure, in-process).
  - **Cause:** T01.20's. The test calls `main` four times in its own process
    and keys the score cache on the live working tree (`code`, `config_file`,
    `bindings`, `behavior_models`, `data`). An edit between the parallel run
    and the re-run rekeys the re-run, which featurizes (`AssertionError: an
    unchanged re-run featurized rows`, before `hits == lookups` is reached).
    An edit inside a run makes the spawned scoring workers, which re-hash the
    tree in `_init_scoring_worker`, refuse ("key inputs changed since the run
    started: code"); the pool breaks and the drives are scored in the test's
    process, so `os.getpid() in scored_by`.
  - **Reproduced deterministically** with a scratch probe: a `sitecustomize`
    on `PYTHONPATH` salting `evaluation_cache.code_version` with a per-xdist-
    worker file in every process (pytest, xdist workers, spawned scoring
    workers), a plugin bumping the salt on each `main` call (shape *between*:
    in `parse_args`; shape *inside*: in `_evaluate`, after `main`'s early
    hash), and 12 copies at `-n auto`. Before: *between* 12 of 12 failed
    (featurized), *inside* 12 of 12 failed (pid assertion).
  - *Fixed 2026-10-08, test only (no production change),* by reusing
    `tests/pinned_checkout_harness.py`: new `pin_in_process(monkeypatch,
    pins)` sets `CANARY_TEST_SCORE_KEY_PINS` and monkeypatches the harness's
    `key_inputs` and `_evaluate` with the same pinning `install()` applies (now
    shared through `_pinned`). The pool's workers are spawned with the test
    runner as `__main__`, not the pinned script, so they cannot get the pins
    through `__mp_main__`. The pool initializer `_init_scoring_worker` is
    therefore replaced by `init_scoring_worker`, a module-level function
    picklable by name, which calls `install()` in the worker and then the real
    initializer. Its re-check then compares pins to pins. No `sys.path` edit:
    spawn hands the parent's `sys.path` to the worker. The test asserts that
    all five pins were recorded. The new-IF-artifact leg still rescores the IF
    alone (artifacts and frames keyed live).
  - **After:** the same loops, *between* 12 of 12 passed and *inside* 12 of
    12 passed. The salt reached 4 in every copy's file, and the probe's stderr
    shows the workers hashing salt 2 against a parent pinned at salt 1.
    Mutation: without the initializer swap, *inside* fails 3 of 3 on the pid
    assertion.
  - **Left exposed:** what T01.20 leaves (an edit to the parsed config or to
    the fixture channels' decode).
- [x] **T01.24 `tests/test_replay.py::test_a_fast_pass_never_holds_the_event_loop`
  failed on a fast machine with the yield working.**
  - **Seen** 2026-10-12 in the push gate for `11a5613` (the HAT rev 2.1
    split) on a WSL2 laptop. Both parametrizations failed, and failed again
    serially: `max(per_turn)` was 2,426 against the < 2,000 bound. Run alone,
    the same test failed `wall > 0.5` at 0.41 s. Not load, but speed.
  - **Cause:** T01.22's fix judged rows per turn so that *load* cannot decide
    the result, but the emit loop yields on a *time* budget
    (`_MAX_HOLD_SECONDS`, 5 ms), so rows per turn scale with CPU speed. The
    2,000-row bound assumed ≥ 2.5 µs per row; this machine emits ~2 µs per
    row. `wall > 0.5` assumed a slow pass in the same way.
  - **Fixed, test only:** the test monkeypatches `_MAX_HOLD_SECONDS` to 1 ms,
    putting the bound ~4× clear of this machine's ~500 rows per turn. The 5 ms
    value itself stays covered by T01.21's
    `test_rows_already_due_yield_the_loop_every_few_milliseconds`. The
    `wall > 0.5` premise check is removed: a held pass puts all 20,000 rows in
    one turn, 10× the bound, on any machine.
  - **After:** 3 of 3 serial and 3 of 3 `-n auto` runs of the file passed.
    Mutation: with the yield branch disabled (`elif False:`) it fails
    (`10000 < 2000`).
  - **Left exposed:** a machine ~4× faster than this one per row. The bound
    is still a time budget measured in rows.
- [x] **T01.25 `tests/test_multi_did_batching.py::test_active_scheduler_batches_known_width_dids_with_full_provenance`
  saw no DID batch within its 0.2 s wall-clock deadline under load.**
  - **Seen** 2026-10-12 in the push gate for `391c27a` (T01.24, which touched
    no collection code), parallel run at load average ~8.8:
    `assert bus.did_batches > 0` → `0 > 0`. It passed serially (FLAKY UNDER
    LOAD). The failed log is kept in
    `.git/ci-gate/failed-logs/20261012T152353Z-391c27a-pytest.log`.
  - **Cause:** T01.16's shape in a sibling test. `run_can_obd_loop` got
    `deadline_monotonic=time.monotonic() + 0.2` of real time, so one stall
    before the first batch used up the whole run. CPU burners alone did not
    reproduce it (68 of 68 copies passed beside 16 or 32 burners on 8 cores).
    The full suite's I/O and GC pauses are what stall a worker. A scratch probe
    confirmed the cause deterministically: one real 0.25 s sleep on the first
    `send` fails the old test with the gate's exact `0 > 0`.
    `test_physical_did_batch_rejects_a_different_ecu_responder` had the same
    exposure on 0.15 s of wall clock.
  - **Fixed 2026-10-12, test only:** both tests now run on a `FakeClock`
    (`install_clock`, `_SchedulerDidEcu(clock=clock)`) with a 0.5 s simulated
    deadline, like T01.8 and T01.16. No test in the file reads the wall clock
    any more, and `import time` is gone.
  - **After:** the file runs 20 of 20 in 0.34 s. The same probe on the fake
    clock passes, because a real stall does not advance simulated time.
- [x] **T01.26 `tests/test_twin_command_change.py::test_the_brain_memory_and_card_routes_serve_a_what_if_unchanged`
  raised "record time cannot move backwards on an append-only ledger".**
  - **Seen** 2026-10-13 in the push gate for `030bcf1` (a docs/scripts-only
    change), parallel run at load average 24.5 (1-min): `record_command_change`
    → `MemoryLedger.append(prediction, now=None)` → `ValueError` at
    `src/evidence/ledger.py` `_append_locked`. Passed serially in 3.5 s
    (FLAKY UNDER LOAD). Log:
    `.git/ci-gate/failed-logs/20261013T145525Z-030bcf1-pytest.log`.
  - **Likely cause, not yet confirmed:** the only earlier record in the ledger
    was appended a moment before with `now=None` too, so both stamps came from
    the wall clock (`_now()`), and the second read lower than the first. WSL2
    steps the guest clock back when it re-syncs with the host, which is
    likeliest under heavy load. If that holds, it is not a test-only flake: a
    Pi whose clock NTP steps backwards would refuse the same append. Decide
    whether the ledger should clamp to `index.latest` (monotonic record time)
    or the test should pass `now=`.
  - **Seen again** the same day in the push gate for `8f46a20`:
    `tests/test_investigation_cases.py::test_the_memory_path_reproduces_the_known_answer[ecm-calc-load-b]`,
    the same `ValueError`, passed serially. Log:
    `.git/ci-gate/failed-logs/20261013T150458Z-8f46a20-pytest.log`. Two
    different tests in one hour point at the shared ledger path, not at
    either test.
  - **And a third:** the push gate for `7cf315b` (a KiCad board file only)
    failed
    `tests/test_twin_investigation.py::test_a_later_occurrence_of_the_same_direction_updates_its_investigation`
    with the same `ValueError` at `_append_locked`. It passed serially. Log:
    `.git/ci-gate/failed-logs/20261013T150132Z-7cf315b-pytest.log`.
  - **Fixed 2026-10-13: the ledger, not the tests.** Record time is when the
    ledger came to believe a record, so it is monotonic. In
    `MemoryLedger._append_locked`, a stamp the ledger mints from the wall
    clock (`now=None`) that reads below `index.latest` is held at
    `index.latest` instead of refusing. An explicit `now=` earlier than the
    newest record is still the caller's error and still refuses. So a Pi
    whose NTP steps the clock back keeps appending, in record order, rather
    than losing the record. Test:
    `tests/test_evidence_memory.py::test_a_wall_clock_stepped_back_does_not_refuse_an_append`
    (patches `_now` an hour back after an append: fails before the fix with
    the same `ValueError`; after it, the stamp equals the newest, the id
    differs, a reopened ledger reads the same, and an explicit earlier
    `now=` still refuses). The three tests named above and the 10 ledger-using
    files pass (168).
- [x] **T01.27 `tests/test_residual_chain.py` failed under load (four tests).**
  - **Seen** 2026-10-13 by another session in one full parallel
    `pytest -m "not integration and not slow"` run on the laptop, while it
    worked on H08. They passed alone, 3 of 3 runs in parallel on their own, in
    a second full run and in the push gate. That run was outside the gate, so
    no log or error text was kept. Next time it shows up, keep the failure
    text and the load average.
  - **Probably T01.26:** B08.5's residual chain appends to the same evidence
    ledger, and T01.26's `ValueError` hit three other ledger tests that day.
    Close this with T01.26 if the ledger fix stops it.
  - **Closed with T01.26, 2026-10-13.** Every `test_residual_chain.py` test
    appends without `now=` (`residual_chain` passes its `now=None` through
    to `MemoryLedger.append`), so its stamps come from the wall clock: the one
    path that raised T01.26's `ValueError`, and it no longer can. The failure
    text was not kept, so that this was the same error is an inference from
    the shared path and the same day. If it recurs with a different error,
    reopen it with the text and the load average.
- [x] **T01.28 `tests/test_evaluate_detectors_script.py::test_an_input_edited_mid_run_leaves_no_entry_under_either_key[2]`
  failed once under load.**
  - **Seen** 2026-10-16 in one full `pytest -m slow` run on the laptop (13 min,
    566 passed), while several other agent sessions ran tests in parallel. Only
    the summary line was kept: no error text, no load average.
  - **Re-run:** passed alone, then 6 of 6 serial repeats of the `[2]` (two-worker)
    variant. The `[1]` variant passed too.
  - **Ruled out:** the two-worker variant ships a worker's refusal back through a
    process pool, and the same commit (`7dedd10`) gave `EvaluationRefusedError` a
    `__reduce__`. A pickling fault would fail every run, not one in seven, and
    `tests/test_exceptions_pickle.py` round-trips that class. The test edits an
    input mid-run, so a timing-dependent race under load is the likelier cause.
  - **Likely cause, found 2026-12-31:** not load. The run's key inputs include a hash of
    every file under `src/`, and other sessions were editing this working tree. A source
    edit during the test makes the message read "code, bindings", and the test wanted the
    exact text "during the run: bindings". Reproduced by changing the code hash mid-run:
    both variants fail with that text. Whether it was the October failure cannot be
    checked, because its error text was not kept.
  - **Fix:** the test looks for `bindings` among the names. It passes with the code hash
    changing mid-run, and everything else it asserts is unchanged.
- [x] **T01.29 `tests/test_background_chunk_publish.py::test_a_disk_that_keeps_failing_is_not_retried_on_every_record`
  failed under load: `assert 2 == 1`, a second write to a failing disk.**
  - **Seen** 2026-10-19 in the push gate for `b7a82cd` (a board-layout commit
    that touched no Python), parallel run, load average 11.02 at the serial
    re-run. It passed serially (FLAKY UNDER LOAD). Log:
    `.git/ci-gate/failed-logs/20261019T163601Z-b7a82cd-pytest.log`. It logged
    two failed writes, of 2 rows and then 42.
  - **Cause, production code:** `ParquetTelemetryWriter.publish_due` checked
    the retry interval (`_retry_at`) *before* the backpressure wait. When the
    buffer reached its cap (`max_rows` × `BACKGROUND_BUFFER_CHUNKS`, 2 × 20
    in the test) with a chunk still in flight, it waited for that chunk.
    `_collect` counted the failure and set `_retry_at`, and `_submit()` then
    ran anyway: the 2 failed rows plus the 40 buffered went straight back to
    the failing disk. On the Pi that is a card that stalls and *then* raises,
    the 2026-10-11 card's failure mode, retried at once rather than one flush
    interval later.
  - **Why it passed serially:** it took that path every time. The trace showed
    `deferred=38, waits=1` serially too, because the GIL lets the main thread
    fill the buffer before the worker raises. `calls == 1` held only because
    the 500 writes that followed finished before the worker ran the
    resubmitted chunk. Under load the worker got scheduled in time and
    exposed it.
  - **Fixed 2026-10-19:** the retry-interval check moved after the
    backpressure wait, so a failure found there waits its interval like any
    other. Nothing else changes: `_retry_at` is only ever in the future with
    nothing in flight.
  - **Tests:** the original test also asserts `publish_stats.rows_in_flight ==
    0`, which sees a resubmit at once, whatever the scheduler does. The new
    `test_a_failure_found_while_waiting_at_the_cap_still_waits_its_interval`
    makes the write raise only once the writer is waiting on it, the gate's
    order on purpose. Before the fix both failed 3 of 3 serially
    (`rows_in_flight` 42, not 0). After it the file passes 10 of 10, three
    times.
- [x] **T01.30 `tests/test_daemon.py::test_run_live_inference_scores_during_replay_despite_engine_off_reading`
  hangs to its 30 s guard on a busy host, serially too.**
  - **Seen** 2026-10-20 in the push gate for `6707fc7` (a KiCad-tooling commit, no daemon code):
    `asyncio` `TimeoutError` at the test's 30 s guard, passed serially (FLAKY UNDER LOAD). Log:
    `.git/ci-gate/failed-logs/20261020T220847Z-6707fc7-pytest.log`. The R09.4 row above is the
    same test and the same 30 s guard (2026-10-03).
  - **Re-run alone** (`-n0`), minutes later while another session worked (1-min load 4.3, 5-min
    7.3): failed 2 of 5, each at 32 s; passed 15 of 15 once the load fell to 2.3-3.7, each in
    1.5 s. So it either finishes in 1.5 s or waits out the whole guard. That is a missed wake-up
    or a race, not the proportional slowdown T01.1 fixed. The log shows `live inference overran 1
    deadline(s); skipping to the next future tick` just before the timeout.
  - **Noise, not the cause:** every run, passing ones included, logs `AttributeError:
    'FakeIsolationForest' object has no attribute 'feature_contributions'` from
    `_rank_feature_contributors`, which catches it.
  - **Cause (2026-12-26): one reading, and a race against its own staleness.** The test observed a
    single rpm reading and waited for an event. A fast channel is stale after two grid steps (2 s
    at 1 Hz), and the persistence gate needs three scored ticks (`min_consecutive_ticks`). When the
    first ticks take over 2 s together, the row has no fresh channel left, nothing scores again,
    and the test sits out its guard. That is why it took 1.5 s or 30 s and nothing between; the
    kept log has exactly two scored ticks. The daemon is right to stop scoring a dead channel.
  - **Reproduced without load**, by holding the first feature builds: one of 2.2 s, or two of 1.1 s,
    failed it every time; two of 0.5 s passed. The same holds failed two more tests:
    `test_run_live_inference_emits_event_when_outlier` (2.2 s and 1.1 s) and
    `test_inference_profile_gate.py::test_replay_of_a_non_eligible_capture_scores_nothing` (2.2 s).
  - **Fix:** `tests/waits.py::repeated` repeats a reading for as long as the block runs, as a live
    bus does. The three tests use it, and so do the three in `test_inference_profile_gate.py` that
    had a private copy of the idea. Both holds pass now, in both files.
- [x] **T01.31 Every xdist worker ran torch's and OpenBLAS's thread pools at
  full width, so the parallel run oversubscribed the cores eight times over.**
  - **Seen** 2026-10-23, measuring the push gate (8 cores, quiet host):
    `tests/test_evaluation_detectors.py::test_batched_sequence_scoring_matches_the_served_engine`
    took 33.7 s in the gate and 2.0 s alone;
    `tests/test_synthetic_fault_eval.py::test_lstm_training_completes_and_populates_per_mode_thresholds`
    24.3 s against 0.17 s. Neither was in the slow tier, because each is
    fast alone.
  - **Cause:** torch's OpenMP pool and OpenBLAS each default to every core,
    and OpenMP's idle threads spin rather than sleep. Eight workers ran up to
    64 compute threads, and the spinning slowed every test sharing those
    cores. It is a plausible common cause for the torch-adjacent and
    timing-window rows above that fail only under load; none has been
    re-checked against it.
  - **Fixed:** `tests/conftest.py` `_limit_native_threads` gives each worker
    `cores // workers` threads (`OMP_NUM_THREADS`, `OPENBLAS_NUM_THREADS`,
    `MKL_NUM_THREADS`) in `pytest_configure`, before anything loads numpy or
    torch. A serial run keeps every core, and a variable already set wins.
  - **Effect:** the gate's pytest ran 108 s before and 81 s after, both with
    cold bytecode; the `ml_training` tier (four workers) ran 224 s before
    and 38 s after.
  - **Tests:** `tests/test_worker_threads.py` checks the budget arithmetic,
    and checks that a worker's OpenBLAS pool really has the budgeted size.
    That check fails if numpy loads before `pytest_configure` (shown with
    `-p numpy`: `{8} == {4}`).
- [x] **T01.32 `tests/test_target_afr_revision.py::test_an_edited_flash_history_is_reread`
  failed once the suite got faster: the flash-history cache served a stale
  registry.**
  - **Seen** 2026-10-23, in the first parallel run with libyaml parsing
    (`src/yaml_load.py`): `['ZS44A-20260920'] == ['ZS44A-k106']`.
  - **Cause, production code:** `src.vehicle.profiles.active_flash_history`
    keyed its cache on `st_mtime_ns` alone. The kernel stamps writes from its
    coarse clock, so an in-place rewrite within one tick (~4 ms) kept the old
    stamp. Once parsing got fast, the test's read-rewrite-read fit in one tick.
  - **Fixed:** the key is the sha256 of each registry file's bytes (a few
    kB). A loop of the test failed 182 of 300 before and 0 of 300 after.
  - **Not swept:** other caches keyed on mtime alone, such as
    `src.signals.afr`'s `_load_afr_calibration_cached`,
    `src.decode.engineering` and `src.collection.capture_profiles`. None has
    failed yet. Each one that does has the same fix.
- [x] **T01.33 The push gate hung at 99 % for an hour: a test capped its own
  pytest worker's address space (2026-11-12).** The non-slow run for `0ffe917d`
  sat at 99 % with every worker idle on a futex. SIGABRT to the workers
  (pytest's faulthandler dumps every thread) showed one worker in
  `trip_end._in_digest_child` → `run_in_executor` → `Thread.start()`, waiting
  forever for a thread that had died in its bootstrap.
  - **Cause.** `compute_digest_off_loop` hands its compute an `RLIMIT_AS`
    ceiling whatever the executor. A D03.63 test
    (`test_a_second_trip_ending_while_the_first_digest_runs_is_not_dropped`)
    ran the digest on a `ThreadPoolExecutor` without patching the limiter out,
    so the cap landed on the xdist worker for good. Every later thread that
    worker started then died before it signalled it had started. The other
    digest test files already patched `trip_end.limit_address_space` (the
    tuning-refresh fixture's docstring describes exactly this hang); the new
    file did not. That is a fix every caller had to remember.
  - **Fix, at the shared function.** `child_pool.limit_address_space` raises
    `AddressSpaceCapRefusedError` and changes nothing when
    `multiprocessing.parent_process()` is `None`: the daemon itself, or a test
    worker running a child's entry in a thread. Spawn children (the digest,
    capture-quality, brain and workbench children) are unaffected. A missed
    opt-out now fails loudly in its own test instead of hanging an unrelated
    one later on the same worker.
    - `tests/test_trip_end_digest.py`:
      `test_the_cap_refuses_a_process_that_is_not_a_child` and
      `test_a_thread_pool_digest_refuses_rather_than_capping_the_caller`;
      `test_limit_address_space_never_widens_an_existing_hard_limit` now runs
      in a real child.
    - `tests/test_trip_digests_per_trip.py` gained the opt-out fixture.
  - **How to find the next one.** A gate stuck near 100 % with idle workers is
    a hang, not load. `kill -ABRT` on each `python3` child of the pytest
    process names the stuck test and its stack in `.prepush-pytest.log`.
- [x] **T01.34 `tests/test_sequence_feature_set.py::test_engine_response_over_the_deployed_schema_names_every_column`
  reads git-ignored local state (2026-11-12).** It loads
  `models/nissan-xterra-2008/lstm_autoencoder/model.manifest.json`, which is
  ignored since S03, and pins the 2026-09-20 artifact's 361 columns. The
  laptop's copy is the 2026-09-24 artifact (254 columns), so a full `pytest` in
  the main checkout fails it (`assert 254 == 361`). The gate's clean worktree
  has no `models/` and skips it, so the gate never sees it. Fix: commit the
  2026-09-20 schema's `feature_columns` as a fixture (the Pi's
  `/data/canary/models/` or a backup may hold that artifact) and resolve over
  the fixture, or skip by name unless the local manifest's `model_version` is
  that artifact's. Not a code regression: nothing in `src/` changed the count.
  **Done 2026-11-12:** the artifact was still on the dev Pi, at
  `/data/canary/models/nissan-xterra-2008/_prior/2026-09-24-pre-r2/lstm_autoencoder/`
  (`lstm_autoencoder_2026-09-20T064628.385918Z`, 361 columns). Its
  `schema.feature_columns` and `model_version` are committed as
  `tests/fixtures/sequence_feature_set/lstm_autoencoder_2026-09-20_feature_columns.json`.
  The test reads that file, asserts its `model_version`, and no longer skips,
  so the gate's clean worktree now runs it too. `tests/fixtures/deployed_manifests/`
  holds only the 2026-09-24 LSTM manifest, so it could not serve.
  `pytest tests/test_sequence_feature_set.py -m ""`: 7 passed.

- [x] **T01.35 `tests/test_canary_desk.py::test_the_launcher_serves_the_dashboard_and_leaves_the_checkout_alone`
  fails whenever another session edits the tree during the run (2026-11-12).**
  It diffs `git status --porcelain --ignored -uall` over the whole checkout
  (`CHECKOUT_PATHS`, excluding docs and the dashboard) before and after the
  launcher runs, so any concurrent edit reads as the launcher writing into the
  checkout. In a 17-minute `pytest -m slow` it failed on
  `?? src/features/bus_freshness.py`, `?? src/features/trip_integrals.py` (an
  R27.6 implementer) and ` M .claude/skills/vehicle-nissan-xterra-2008/SKILL.md`
  (another session); alone it passed in 11 s. Not a launcher regression.
  Fix: run the launcher against a pinned copy of the checkout
  (`tests/pinned_checkout_harness.py`, as the T01 item that introduced it did),
  so the before/after listing covers a tree nothing else edits.
  - *Fixed 2026-12-10.* `tests/pinned_checkout_harness.py` pins the evaluation
    harness's key inputs, not a tree, so it could not be reused as it stands.
    The pattern it stands for, run against inputs nothing else edits, is
    `pin_checkout` in `tests/test_canary_desk.py`: the `launcher` fixture copies
    the checkout (`git ls-files --cached --others --exclude-standard`, minus
    `docs/`, `tests/`, `.claude/`, the agents' folders, the frontend tree and
    `*/datasheets/`; this session's own uncommitted edits are what runs) into
    `tmp_path/checkout`, links `.venv` and the built `dist/` in, and starts
    `checkout/scripts/canary_desk.py --no-bootstrap` there. `checkout_listing`
    is now `{path: (size, mtime_ns)}` of that copy (`__pycache__` and the two
    symlinks aside), so a file the launcher or its daemon creates, resizes or
    rewrites shows by name, and nothing outside the test can. The first copy
    omitted `hardware/`, and the daemon failed on
    `hardware/canary-hat-firmware/hat_revisions.json`: only the datasheets are
    left out now. `pytest tests/test_canary_desk.py -m "" -n0 -k launcher_serves`:
    1 passed in 45 s at load ~27 with other sessions editing `src/`, `data/`
    and `tests/` throughout (the failing condition); the file's 59 tests pass
    (234 passed with `test_layering.py`, `test_source_rules.py`,
    `test_worker_threads.py` and `test_ml_tier_workers.py`, `-n 4`).
- [x] **T01.36 The `slow` tier's xdist workers are OOM-killed when another
  session's gate runs beside it (2026-11-12).** It is T01.18's cause in the
  tier T01.18 did not cap: `pytest_xdist_auto_num_workers` caps only
  `ml_training` selections, so `pytest -m slow` still starts one worker per
  core (12 here, on 15 GB RAM and 8 GB swap).
  - **Seen** twice in by-hand `pytest -m slow` runs on `c735096c`, in a clean
    worktree, after a push gate that was green:
    - 21:58:08 MDT. One failure,
      `tests/test_twin_runner.py::test_fuel_mv_2_against_fuel_mv_1_per_sample_through_the_runner`
      (589 passed). The test passed alone (`-n0`, 210 s), and its file passed
      24 of 24 at `-n auto`.
    - 22:25:38 MDT. "worker 'gw10' crashed" in
      `tests/test_sim_montecarlo.py::test_cached_and_vectorised_equals_the_plain_run_paired_loop_exactly`
      (589 passed, 1,541 s). Another session's `scripts/push.sh` gate was
      running at the same time.
  - **Cause:** the global OOM killer, read from `journalctl -k`. Both times
    the kernel logged `Free swap = 0kB` and killed one of this run's
    workers: pid 465037 (anon-rss 721 MB, 43.9 GB virtual) and pid 517860
    (1.16 GB, 43.0 GB virtual). The first kill also took user `systemd` at
    21:56:31.
  - **Do:** measure the slow tier's per-worker peak RSS, as T01.18 did for
    `ml_training` (`/usr/bin/time -v`, and `MemAvailable` over a run). Then
    extend `pytest_xdist_auto_num_workers` to `slow` selections, with a cap
    the measurement justifies. A worker count from `MemAvailable` ÷ measured
    peak would also cover a second session's gate, which a fixed cap does not.
  - *Fixed 2026-12-10: the slow tier's `-n auto` is `MemAvailable` ÷ 2,000 MB,
    two workers at least, no more than the cores.* **Measured** by a /proc
    sampler summing each xdist worker's process tree every 2 s, on this 15 GB,
    12-core laptop with eight other sessions running (load average mean 17,
    max 28 during the runs; wall times are therefore not a measurement):
    - `pytest -m slow -n 6`, stopped by the sampler at 18 minutes and 50 % of
      the tier (free memory down to 0.6 GB, swap 0.3 GB, almost all of it other
      sessions'; it stops the run before the OOM killer picks): the six trees
      peaked at 7.1 GB together and averaged 4.6 GB, 1.2 GB a worker at the
      worst moment. Largest xdist worker process (`VmHWM`) 1.16 GB, largest
      tree (worker plus the scoring/harness subprocesses its test spawns)
      2.26 GB. Twelve workers at that rate are 14 GB of 16, so the two
      by-hand kills above are this arithmetic plus a second session's gate.
    - `pytest -m slow` with the new cap, which resolved to `created: 2/2
      workers` (1.1 GB free at start), to the end: 569 items, 564 passed,
      2 failed, 3 skipped, 1 xfailed, 57 min. Each worker process reached
      1.9 GB (`VmHWM`), a tree 2.4 GB, the two together 4.1 GB at most, 2.1 GB
      on average. A worker's footprint grows with the tests it has run (95
      tests each at six workers, 285 at two), so 2 GB a worker is the worst
      case seen, not the mean.
    - **The cap** (`tests/conftest.py`: `selects_slow_tier`,
      `slow_tier_workers`, `SLOW_TIER_WORKER_MB`, `SLOW_TIER_MIN_WORKERS`):
      when `-m` keeps `slow` tests and drops unmarked ones, `-n auto` is
      `min(cores, max(2, MemAvailable // 2000 MB))`, read from `/proc/meminfo`
      when xdist resolves `auto` (no `/proc`: no cap). It combines with the
      `ml_training` cap by `min`. A fixed count would not shrink for a second
      session's gate, and this does. On this machine: 13 GB free gives 6
      workers, 9 GB gives 4, a full box gives 2.
    - **Resolved here, by the hook itself** (`MemAvailable` 224 MB at the time,
      12 cores): default `-m "not integration and not ml_training"` -> `None`
      (xdist's rule, 12), the push-gate tier `... and not slow` -> `None` (12),
      `-m ""` -> `None` (12), `-m slow` -> 2 (`created: 2/2 workers`, a real
      run), `-m ml_training` -> 4. A bare `pytest` and `-m ""` run the ~420 slow
      tests among ~13,000 light ones, so no worker holds more than a few at a
      time; only `-m slow` makes every worker heavy. Not capped.
    - `tests/test_ml_tier_workers.py` (26 passed): `selects_slow_tier` on 9
      selections, `slow_tier_workers` on 6 memory/core pairs, the hook's
      answer for each tier on a stubbed machine, and the
      `PYTEST_XDIST_AUTO_NUM_WORKERS` override.
    - **Failures in the full slow run, neither from this work:**
      `tests/test_slow_tests_list.py::test_every_listed_id_names_an_existing_test`
      (`tests/slow_tests.txt` lists
      `test_committee_coverage.py::test_on_the_real_slice_no_committee_reads_rpm_and_speed_is_caught_in_part`,
      which another session's uncommitted edit to `tests/test_committee_coverage.py`
      renamed or removed) and
      `tests/test_sim_timing.py::test_the_timing_slice_gives_the_numbers_it_gave_before_the_move`
      (its `editor` digests differ; the tree held other sessions' edits to
      `data/nissan-xterra-2008/*` and `src/`). Neither was chased. The
      push-gate tier, once at the end: 14072 passed, 4 skipped, 501 s.
- [x] **T01.37 `tests/test_detector_evaluation_golden.py::test_the_run_matches_the_pinned_one[full]`
  lost 73 of its 74 pinned log lines in a worker that had run
  `tests/test_plausibility.py` first (2026-11-13).** Order-dependent, not a
  regression. The test passed alone.
  - **Seen** in a by-hand `pytest -m slow -n 4` on `ee89225f`:
    `full/stdout[3]: '[74 log line(s), …]' != '[1 log line(s), …]'`.
  - **Cause:** `scripts/evaluate_plausibility.py` and
    `scripts/evaluate_committee_coverage.py` call
    `logging.getLogger("src.plausibility.evaluator").setLevel(logging.ERROR)`
    in `main()`, and the tests run those mains in-process. The 73 missing
    lines are that logger's `plausibility: …` warnings. `conftest`'s autouse
    fixture restored only the root logger.
  - **Fix:** `_restore_root_logger_state` (`tests/conftest.py`) now also
    restores every named logger's level, `propagate` and `disabled`. A repo
    logger (`src`, `scripts`, `tools`, `tests`) first created during the test
    goes back to the defaults; a third-party one keeps what its library set
    on import.
  - **Evidence:** `pytest -n0 tests/test_plausibility.py
    "…golden.py::test_the_run_matches_the_pinned_one[full]"` failed before
    the fix (1 failed, 48 passed) and passes after (49 passed). The
    non-slow tier passes with it: 12,196 passed, `-n 6`.
- [x] **T01.38 `tests/test_control_obd_request.py::test_data_hex_is_the_whole_argument_after_the_service_byte`
  failed once under load (2026-12-25).** In a non-slow run with `-n 10`, the
  fake ECU had recorded no request when the test looked (`IndexError` on
  `seen[0]`). The file then passed 3 of 3 runs with `-n0`. Not caused by the work
  in that tree (CANary-PWR firmware 0.2), which does not touch this path.
  - **Cause (2026-12-26):** the fake ECU joined the virtual bus from inside its
    own thread. That bus keeps nothing for a listener that has not joined, so a
    request sent before the thread ran was lost: the endpoint timed out and
    `seen` was empty. Joining 0.5 s late gave the same `IndexError` every time,
    and under pytest so did 0.01 s.
  - **Fix:** `_ecu_on` joins the bus before it starts the thread, and still
    reads what is queued when told to stop. All four fake ECUs in the file use
    it. With every such thread started 0.6 s late, 25 of 25 pass.
  - **Same shape elsewhere, not changed:** the senders in
    `test_can_activity.py` and `test_control_can_activity.py` also join from
    their thread, against a capture window of 0.2-0.3 s. Neither has failed.
- [x] **T01.39 `tests/test_inference_scheduling.py::test_feature_builder_runs_in_spawned_process_without_blocking_loop`
  timed out once under load (2026-12-29).** In the after-push run on `ad83328e`
  (`TimeoutError`), at a load average of 24 on 12 cores with a second session's tests
  running. It passed serially (FLAKY UNDER LOAD). That commit does not touch this path.
  - **Cause (2026-12-31):** the test gave a new process, which imports pandas first, 15 s
    of wall clock, and the loop 1 s to turn once. Beside two burners per core (load 37)
    the whole test took 11.2 s. Which of the two limits expired is not known; the log is gone.
  - **Fix:** it waits with the shared 30 s hang guard (`tests/waits.py`), and "does not
    block the loop" is now checked by order (the build is not finished when the loop turns)
    and not by a clock. The file's other 5 s wait uses the guard too. 28 of 28 passed
    three times beside the burners, at load 21 to 37.
  Log: `.git/ci-gate/after-push/logs/20261229T220120Z-ad83328.log`. Cause not looked at.
- [x] **T01.40 Four cases of `tests/test_capture_request_ledger.py` failed on `main` for a
  day and nothing said so (2026-12-31).** They are in the slow tier, which nothing runs
  while CI is off, so `7401cabe` (knock-margin channels in the `tuning` capture) was
  pushed green on 2026-12-30.
  - **Cause:** the test pins how long one lost read leaves a hole, to 0.02 s. The new
    channels moved the next read slot by 13 to 40 ms. Found by running one case on
    `7401cabe~1` (passes) and `7401cabe` (fails). The recorder and the attribution are right.
  - **Fix:** the pins allow 0.1 s, against 0.95 s between the sizes they tell apart, and
    whether a hole counts as long is read from the hole and not from the pin.
