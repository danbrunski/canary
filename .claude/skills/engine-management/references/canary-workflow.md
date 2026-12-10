# Doing this work inside CANary

Everything in the rest of this skill is tool-agnostic — it works on an UpRev
K-line log, an HP Tuners CSV, or a notebook. This file is the CANary-specific
mapping: which tool answers which question, and which gates the repo already
enforces so you don't re-derive them. Vehicle facts (which PID is λ and which is
φ, which DID is what) live in the vehicle skill and the profile's data files, not
here.

CANary logs, requests, decodes and analyzes, and its ad-hoc request path will
send any diagnostic service. It does **not** flash a calibration: the operator
does that with the tuning software (UpRev on the dev vehicle). CANary can view a
ROM, edit its tables *offline* and export a checksummed candidate image
(`docs/offline-rom-targets.md`), but writing it to the ECU is the operator's act. What it
offers short of that:

- **ROM Editor.** `preview_rom_edit` and `simulate_rom_edit` (`src/analysis/rom_editor.py`,
  `tools/rom_sim.py`) show and simulate an edit before anything is flashed. Which tables are
  editable comes from the profile's `rom_map.yaml` (`editable: true`), not from the code, and
  an edit to a table whose decode is only inferred previews but is never exported. A
  simulation is a paired Monte Carlo over a stated rpm × load grid: its request has **no
  defaults** (operating state is stated on every call), it can run for minutes, and it is
  deferred while a capture records.
- **Twin and plant.** `get_twin_session_evaluation` (the target twin's evaluation of one
  stored session; `not_evaluated` until a job has run), `get_ecu_application_model` (what the
  ECU application twin implements, observes and assumes, and where its coverage stops) and
  `tools.fuel_plant_check` (the pulse-chain known answer, then plant identification and
  held-out evaluation; `evaluate` spends each held-out recording once) compare what the ECU's
  model predicts against what the engine did.
- **Flash record.** `scripts/decode_uprev_flash.py` verifies and dates a flash from its
  capture (`verified` only when the capture itself proves the ECU holds the new image), and
  `<profile>/tune_revisions.yaml` is the calibration history that `resolve_session_revision`
  reads.

Any non-volatile ECU write needs the two conditions in `AGENTS.md`: explicit
per-operation permission, and `vehicle_state == ignition_only`. So "tuning" here
means *measure → decide the change → the operator flashes it → measure again*.

## Naming trap: two unrelated things are called "tuning"

| Tool | What it tunes |
|---|---|
| `get_tuning` / `set_tuning` / `estimate_tuning` / `revert_tuning` | **Anomaly-detector thresholds.** Nothing to do with the engine. `estimate_tuning` = "how many false positives would this detector change cost me." |
| `arm_tuning_capture` / `get_delivery_error` / `compare_tuning_sessions` / `get_current_capture` | **Engine calibration work**: capturing and analyzing fuelling and timing across a flash. |

Reading `set_tuning` as an engine change is the mistake to avoid. If a request
is about AFR, spark, or a flash, it is the second row.

Tuning captures are kept out of the anomaly detectors on purpose: they never
train, evaluate or score IF/sequence models. Don't "fix" a detector by feeding it
one.

## Getting data

| Question | Tool |
|---|---|
| What is the engine doing right now, and is it even running? | `get_status`, then read `vehicle_state` first. Nine states: `engine_running` (RPM ≥ 400, from OBD or, when Mode 01 is dark, a fresh broadcast rpm), `ignition_only` (key on, engine off), `engine_off` (CAN fresh, OBD stale), `parked` (both buses asleep on a live 12 V battery), `bench` (both buses silent and no 12 V: no vehicle on the port, the Pi on USB-C or UPS power), `no_data` (both silent and the 12 V sense explains nothing), `replay`, `passive` (CANary is not transmitting, so stale OBD means "not asking", not "engine off"; read `can_freshness_seconds`), `unknown` (trust the raw fields). `parked` and `bench` are normal, not faults; on `bench` the OBD collector does not transmit into an empty bus, and on `parked` it stays quiet when the profile sets `collection.obd_sleeps_with_bus` (the Xterra does). A conclusion drawn without this is unsafe. |
| Which PIDs does this ECU actually answer? | `get_obd_coverage` |
| Aligned channels over a past drive | `get_session_timeseries` (use `source:CHANNEL`, e.g. `obd:RPM`). 1 Hz for a whole drive; higher only to resolve a transient. |
| Arbitrary SQL over the Parquet ring buffer | `query_telemetry` (DuckDB) |
| A quick look at trims/AFR/timing binned by rpm × airflow | `get_binned_analysis`: value channel, x channel, optional y channel, agg ∈ mean/median/p95/count. It forward-fills onto a display grid, so it is fine for exploring and wrong for a claim (see below). `decoded:` channels are stored as raw counts: pass `units="engineering"` before reading one as rpm. |
| A dense, fast capture for a specific tuning question | `list_capture_profiles`, then `arm_tuning_capture` (profile + rate/budget); `tag_current_capture` / `record_vehicle_event` for the physical actions. `arm_tuning_capture` verifies after ~20 s and returns a `verdict` (`pass` / `degraded` / `fail` / `unverified`) with `failing_constraints`; `get_capture_quality` scores the capture against its profile's contract (rate, gaps, complete tuples, persistence) and names the clause that bound. |
| "The drive's over, what did we get?" | `get_session_digest`. Its tuning section (capture sessions only) counts usable WOT, achieved rate, delivery error and cam tracking. A very long or row-heavy session is refused with `digest_skipped`: that is a fact about the session, not a reason to retry. |
| Trip-level scalars (distance, economy, 0–60, ¼ mile) | `get_trip_summary` |
| Stored DTCs and MIL state | `get_dtc` |
| Another tool (UpRev, a scan tool) needs the ECU to itself | `set_passive_mode` with a TTL, which gates every CANary transmit |
| Test the live detector pipeline without the truck | `start_replay` (a stored session through the live pipeline, outputs isolated under `_replay-*`; `vehicle_state` reads `replay`) / `replay_window` (an offline job over a window of a stored session). The analysis functions below read a stored session directly and need no replay. |

Two operating rules. **Pull a session to the laptop before analyzing it**: no analysis on
the Pi while it collects (an analysis run on the Pi once cost a 3-minute outage and 150k
dropped records), and pull as a tar stream, never per-file `rsync`. While a capture records,
`query_telemetry`, `get_delivery_error`, `compare_tuning_sessions`, `get_binned_analysis` and
`simulate_rom_edit` refuse with `analysis_deferred` and name the laptop path; a refusal
`capture_state_unknown` means the daemon would not say whether it is recording. And **a tuning
capture runs for the whole drive**, started at `engine_running` and kept to parking, because
the driver cannot announce the pulls in advance.

Capture sessions are written under `_`-prefixed directories so they never
contaminate the training corpus. That also means **"which session is live"
(`src.storage.sessions.latest_session`) and "which sessions may train"
(`preprocessing.loader.discover_sessions`) are different questions.** Don't use
one to answer the other, and never order sessions by directory name: prefixes
sort before dates, so use `session_started_at`.

## The analysis functions, and why not to hand-roll around them

These already refuse the failure modes described in `log-analysis-method.md`.
Reaching past them into a bespoke pandas script is how this project produced its
retracted findings.

| Job | Call |
|---|---|
| Does channel A track channel B? | `src.analysis.compare.compare_channels`. It pairs real observations on the acquisition clock itself (`align_pairs`: each used at most once, nothing forward-filled or interpolated) within a `PairingPolicy` you must supply (there is no default separation), refuses too-few-pairs and barely-moving signals, and reports `scale_verdict` (`stable` / `drifting` / `unresolved`, where `unresolved` means the session lacked the dynamic range to say), not just r². It takes **specs and a session**, not a frame, so a pre-aggregated input is unrepresentable. Then look at the per-sample ratio anyway: the verdict can mislead in either direction. |
| Is a measured scale factor stable or drifting? | `src.analysis.compare.scale_stability` |
| Is this difference bigger than run-to-run noise? | `src.analysis.noise_floor.significance`. The floor was measured from two same-tune captures, and it **requires a `conditions` argument**: a floor measured at WOT is 16× tighter than one across all conditions, so quoting it against idle turns jitter into a "finding". It refuses when no floor exists. |
| Commanded vs measured fuelling at enrichment, banded by rpm | `src.analysis.tuning.delivery_error`. It enforces the closed-loop, DFCO, band-composition and forbidden-axis gates below, pairs a target read with a measured read by acquisition time, and reports how many samples each gate dropped. The caller names the measured source (the ECM's own λ and the A/F-sensor path differ by ~3.8 % at WOT). It refuses a vehicle with no `lambda_delivery.yaml` rather than guessing. |
| Commanded vs measured λ as a declared relationship | `src.analysis.lambda_delivery`: which commanded source is valid in which regime, the λ/φ convention of each source, and the transport delay, declared per vehicle in `<profile>/lambda_delivery.yaml`. |
| Same analysis across a flash boundary | `src.analysis.tuning.compare_sessions` (the `compare_tuning_sessions` tool). It refuses the calculated-load channels as an axis, and takes a noise floor only with the `conditions` it was measured under. |
| Which calibration was in the ECU for this session? | `src.vehicle.tune_revisions.resolve_session_revision`, over `<profile>/tune_revisions.yaml`. It reads the capture's own recorded `tune_revision` first and falls back to the registry; sessions before the first recorded flash resolve to none. Don't reconstruct it from prose. |
| Which ROM cell is the ECM actually reading? | `src.analysis.rom_trace`: the ECM's own table coordinates (from RAM trace channels) beside the inferred rpm × BFS lookup. A disagreement between the two means a wrong axis decode, a wrong BFS scale or unmodelled interpolation. An axis whose trace mapping is `unverified` in the profile's `rom_viewer.yaml` is refused, not guessed. |
| Bin anything by anything | `src.analysis.binned_analysis.compute_binned_analysis`. It uses the training pipeline's forward-fill resample, so it describes; it does not pair. |
| Fit an expected-behavior surface over rpm × load | `src.analysis.surface_2d.fit_grid_binned_mean`: per-cell mean/std/**count**. Empty cells stay empty instead of getting a made-up value. |
| Derived physics channels (fuel rate, air mass/cycle, bank balances) | `src.signals.derived`: `compute_derived_channels`, `compute_anomaly_signals` |
| Measured/target AFR reconstruction | `src.signals.afr` (a package; `append_afr_channels` is the entry point). The target lookup refuses calculated load as the table's load axis. |
| Closed-loop total trim (STFT + LTFT) per bank over rpm × airflow, per session beside pooled | `src.analysis.workbench.trim_surface` (the surface the dashboard draws), gated to closed loop. |

Before trusting a new analysis chain, run it where the answer is already known.
`tests/test_analysis_ground_truth.py` runs the real chain over a committed slice
of a real drive, with expectations in `tests/fixtures/ground_truth/expectations.yaml`.
Recording a newly established fact is an edit to that YAML.

## Gates these functions enforce (each one cost a retraction)

- **Forbidden grid axes.** `ENGINE_LOAD` / `CALCULATED_LOAD` / `ABSOLUTE_LOAD`
  are rejected as comparison axes when fuelling moved: calculated load comes out
  of the fuel/airflow math, so conditioning on it while fuelling changes partly
  conditions on the thing that changed. Grid on **rpm × MAF** (real airflow) or
  on rpm × the actual table axis instead.
- **Closed-loop dilution.** In closed loop the ECU corrects back to target
  whatever you changed, so pooling closed-loop samples drives any measured
  effect toward zero *by construction*.
- **`FUEL_STATUS == 4` is "open loop", not "power enrichment".** It also covers
  decel fuel cut, which dominates a normal drive. Filtering on it alone gives
  you mostly overrun.
- **Band-composition bias.** Two datasets pooled across rpm bands with
  different coverage compare coverage, not fuelling.
- **Target moves vs delivery moves.** An error-versus-target metric silently
  credits a target edit to delivery. When a flash changed both the target table
  and a fuel/airflow table, decompose them: measure delivery against the ECU's
  own commanded value, and read the target change from the map diff, never from
  binned data.
- **Empty must say which empty.** `delivery_error` refuses with the cause when
  the inputs were never captured (e.g. a Mode 22 profile disables Mode 01, so
  commanded AFR is absent by construction). It does not report a zero result
  that reads as "the gates rejected everything."

## Rate and staleness in CANary data

The general rules are in `log-analysis-method.md`. What is specific here:

- Mode 01 PIDs, Mode 22 DIDs, RAM windows and broadcast frames arrive on
  different cadences (≈1 Hz, ≈15 Hz, per window, ≈100 Hz), and a DID read has
  been measured 0.1–0.35 s away from the Mode 01 batch it was compared with. On a fast
  transient that skew alone reads as a scale error: one "MAF is 5 % low at high
  flow" finding was exactly this, and it vanished once gated to |dMAF/dt| ≤ 5 %/s.
- **A round-stamped capture's `timestamp` is a presentation stamp, not the wire time.**
  Polled rows carry the round's scheduled start as `timestamp`; the time the answer was
  actually acquired is `metadata_json.acquired_at`, and RAM reads sit a median ~164 ms
  after their stamp. Pair polled rows against broadcast frames on the acquired clock
  (`read_channels(..., acquired_time=True)`, which `compare_channels` already does); a
  hand join on `timestamp` manufactured a "stray read" that was withdrawn.
- Two channels in the same Mode 01 batch share a request time, so a lag scan
  between them resolves only to the batch period. Split them into separate
  batches when lag is the question.
- A single-frame source (the UpRev K-line log, a RAM window read) needs no join.
  That is why results from one survive when join-based ones don't.

## Handoffs

- **Which byte / PID / DID carries this quantity, or is this binding real?** →
  `ecu-reverse-engineering` skill. This skill assumes channels are already
  correctly identified and in engineering units.
- **Planning a multi-factor test (several changes, few runs, confounding)?** →
  `designed-experiments` skill. Come back here to interpret the results.
- **Facts about the specific truck** (which PID is λ, what a DID means, what a
  flash resets) → its vehicle skill, e.g. `vehicle-nissan-xterra-2008`.
