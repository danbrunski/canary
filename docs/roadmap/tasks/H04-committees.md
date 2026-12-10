# H04 — committees that flag

Part of [H00](H00-hat-integration-README.md). Operator decision 2: external
sensors take part in detection **only** through committees, and the wanted
flags are OBD speed that greatly disagrees with GPS speed and (once a working
part is fitted) the HAT barometer disagreeing with OBD barometric pressure.

## Where it stands

`src/signals/committees.py` declares seven committees; only
`SPEED_COMMITTEE` has members that exist. All seven are `trainable=False`.
Each emits a `derived:<NAME>` **residual**, the spread (max − min) across
members on rows where the gates hold, designed as an IF/LSTM feature
("residual-as-feature"). Three things stand between that and a flag:

- **Nothing flags.** A residual column is computed inside the feature
  pipeline and read by the fingerprint; no event, anomaly-log entry or status
  field says "these two disagree".
- **Residual-as-feature is retired by decision 1.** Every member of every
  committee is an external sensor, so no committee residual may become a
  detector feature again; `trainable` stops being a per-committee choice.
- **Known offsets read as faults.** ECU speed reads ~8 % under GPS on this
  truck (`obd/gps` 0.9203, `data/bindings.yaml` 0x6F7 notes: tire size plus an
  unexplained remainder, magnitude settled). A raw spread of 0.08 × speed would
  fire on every drive.

## Rules

- A committee flags a **departure from the known relationship**, never the
  relationship itself. Per-vehicle offsets and ratios are profile data with
  the evidence that measured them.
- Gates fail closed: a marginal GPS fix, a stationary vehicle or a stale member
  means "no verdict", and the flag says which.
- A flag names both members, their values, the expected relation and the
  departure, like a behavior-model event does.
- Replay a known-good session before trusting a new committee
  (`feedback_replay_to_test_models`): it must stay silent there.

---

## Desk

- [x] **H04.1 Committees become detectors, not features.** **Do:** remove
  `trainable` from `SensorCommittee` (H01.1's source gate excludes every
  member anyway) and stop emitting committee residuals into the feature
  frame; keep computing them for the fingerprint and for flags. Add the
  relation each committee checks as data: `expected_ratio` (and/or offset)
  per member pair, with the evidence, loaded from the vehicle profile
  (`data/<profile>/committees.yaml`), and a `tolerance` with its conditions.
  **Accept:** feature lists unchanged for the current corpus (committees were
  all non-trainable); a test that a profile with no committee data runs every
  committee as "not configured", named, rather than with defaults.
  - [x] 2026-09-25: `trainable` removed from `SensorCommittee`; every committee
    channel (the `derived:<NAME>` spreads and the H04.4 member transforms) is
    refused by name in `src/trainability.py` via
    `committees.committee_channel_reason` — even ECU-only
    `derived:OBD_SPEED_ACCEL_G`. Relations are data in
    `data/nissan-xterra-2008/committees.yaml` (strict schema
    `CommitteeProfile`: `reference`, per-member `ratio`/`offset` + required
    `evidence`, `tolerance` with required `conditions`, validated against the
    declared committees). No deployed manifest names a committee column
    (`models/nissan-xterra-2008/{isolation_forest,lstm_autoencoder}/model.manifest.json`
    checked), so nothing served changes. Accept:
    `test_trainability.py::test_committee_channels_leave_the_trained_feature_list_unchanged`
    (candidate list identical with and without the committee columns);
    `test_committee_checks.py::test_no_committee_data_runs_every_committee_as_not_configured_named`
    and `::test_a_partial_profile_leaves_the_rest_not_configured`.
    Not rolled into the feature frame: `featurize_wide_frame` computes the
    committee channels into `operating_frame` (evaluator, fingerprint) and
    hands `compute_features` the frame without them
    (`committee_channel_reason(base_channel(c)) is not None`).
    `tests/test_replay_script.py::test_replay_sessions_builds_preprocessing_report`
    passes unmodified (rolling count 12, as before). Fingerprint of
    2026-09-21T143331, HEAD vs this tree: identical except the documented
    `committee_residual_mean:speed_source_divergence` 8.024 → 8.423 (6F7
    member, engineering units) and new
    `committee_residual_mean:lon_accel_source_divergence` 0.038.
- [x] **H04.2 A committee event path.** **Do:** evaluate committees on the
  live tick and in replay, and emit an event when the departure exceeds the
  tolerance for a sustained window (debounced, like behavior events), into the
  anomaly log with `detector: committee:<name>`, and a per-committee state in
  `/status` (`agree` / `disagree` / `no_verdict: <reason>`). **Accept:**
  synthetic tests for agree, disagree, and each no-verdict reason; the MCP
  `get_recent_anomalies` payload carries committee events.
  - [x] 2026-09-25: `CommitteeEvaluator` (`src/analysis/committees.py`) runs on
    every live tick over the operating point (`src/daemon/committees_live.py`,
    wired in `LiveInferencePipeline._snapshot`, timed as stage `committees`);
    replay is the same path and the event lands in the replay's log, never
    pushed. Debounce: departed verdicts spanning `sustain_seconds` over
    `min_verdicts`, gaps ≤ `max_verdict_gap_seconds`, one flag per episode,
    re-armed by `agree`. Events: `source: committee`,
    `model_version: committee/<NAME>`, `detail.detector: committee:<NAME>`,
    both members + values + relation (with evidence) + departure in
    `detail.cause`; score = departure / tolerance, threshold 1.0; dedupe per
    committee+member; roles/tuning/ntfy via `AnomalyEventEmitter._emit`.
    **Role `evidence` by default** (`models.roles.committee`, stored, never
    pushed) until a committee has a confirmed real catch, the bar the
    2026-09-23 IF/sequence decision set; `alert` promotes it with no
    artifact verdict (deterministic: applied beside, not through, the
    artifact role gate — `DetectorRolesConfig.deterministic_by_source`).
    `committees.enabled` (default true) removes the evaluator; `/status`
    then reads `{"enabled": false}`. Tests:
    `test_committees_live.py::test_committee_events_default_to_the_evidence_role`,
    `::test_committees_can_be_switched_off`,
    `test_role_gate.py::test_the_daemon_wires_the_gate_into_components`.
    `/status` `detectors.inference.committees.committees.<NAME>`: `state`,
    `reason`, `detail`, `alerting`, `events`, `counts`, relations.
    **R03.12 decision by analogy (operator may overrule):** not
    capture-profile gated — a committee compares two instruments against a
    relation measured once, learns no normal, so like plausibility it runs
    under `tuning` (reasoning in `docs/sensor-committees.md` and the module
    docstring). Tests: `tests/test_committee_checks.py` (agree, sustained
    disagree fires once and re-arms, isolated spikes silent, verdict-gap reset,
    session reset, each no-verdict reason parametrized: reference_missing,
    member_missing, stale, gate, gate-channel absent, condition slow,
    condition accel; event and emitter shape);
    `tests/test_committees_live.py` (real `build_components` +
    `LiveFeatureSource` under a tuning capture: one event, one push, `/status`
    block, dashboard `/anomalies` → MCP `get_recent_anomalies(source="committee")`
    carries it, replay stores without pushing; malformed file withheld and
    named).
- [x] **H04.3 Speed committee: OBD ↔ GPS.** **Do:** members `obd:SPEED` and
  broadcast `decoded:WHEEL_SPEED_6F7_A` (whichever is present, since the
  `tuning` profile does not poll SPEED) against `gps:speed`; gates: satellites
  ≥ 7, HDOP ≤ 2, speed ≥ 20 km/h, and not accelerating hard (GPS speed lags);
  expected ratio 0.9203 from the profile. Tolerance from data: measure the
  ratio's spread on known-good drives first and set the flag well outside it.
  **Accept:** replaying the ground-truth drive slice and two other known-good
  drives gives zero events; a synthetic 25 % VSS drop fires within the
  debounce window.
  - [x] 2026-09-25: members `obd:SPEED`, `decoded:WHEEL_SPEED_6F7_A` (scaled
    through its binding) vs `gps:speed`, ratio 0.9203 each; gates sats ≥ 7,
    HDOP ≤ 2 (code), conditions GPS ≥ 20 km/h, |`derived:GPS_SPEED_ACCEL_G`|
    ≤ 0.05 g and |`derived:OBD_SPEED_ACCEL_G`| ≤ 0.05 g (profile). The last
    was added after verification: on held-out
    `_capture-tuning-2026-09-22T235224` a launch at 30-40 km/h
    (00:09:12-00:09:22Z) fired a false event — GPS lagged the wheels 3-5 s,
    so the GPS derivative stayed under 0.05 g while the wheels read 0.13 g;
    with the ECU condition 1 → 0 events, 318 agree
    (`test_committee_checks.py::test_a_launch_with_gps_lagging_the_wheels_is_not_an_event`,
    which also shows the event returns without that condition). Re-measured
    with all three conditions, |departure| p95/p99: default-profile drives
    0.044-0.104 / 0.058-0.183; tuning captures (6F7 member only)
    21T223734 0.094/0.197, 21T232153 0.085/0.176, 22T170459 0.066/0.171,
    22T235224 0.105/0.220; 0 events on all 17 drives listed in the YAML
    evidence (23T022831, 23T142926, 23T164007, 08-04T162651: no verdicts). Measured with the evaluator on gated same-tick pairs
    (~/canary-data/sessions/nissan-xterra-2008): median obd/gps
    0.9152-0.9248 across 9 drives (known answer 0.9203 reproduced);
    |departure| p95 0.075-0.118, p99 0.139-0.232, single-tick tails to 0.84.
    Tolerance 0.15 / 10 s / ≥ 5 verdicts / gap ≤ 3 s. Calibration drives
    (07-28T164657, 07-30T210101, 07-31T145209, 08-04T162651, 08-06T162657):
    0 events, and already 0 at 0.10. Held out, 0 events at 0.10 and 0.15:
    08-03T163440 (the ground-truth drive's source), 09-20T152758,
    09-20T175050, 09-21T143331. At 0.10 g the accel condition let
    09-23T150658 fire twice (HAT GNSS lagging ~5 s into a stop); at 0.05 g it
    does not. Synthetic 25 % drop injected mid-drive into the real sessions:
    fires 10-13 s after onset where the truck is cruising (07-28, 07-30,
    07-31, 09-20T175050, tuning 22T235224; the step itself reads as a hard
    deceleration for ~2 ticks), at the next qualifying cruise otherwise. Ground-truth slice: offline (`evaluate_committee_frame`, the
    `scripts/replay.py` resample path) 0 events — as committed every tick is
    `no_verdict:gate`, the slice was cut without sats/HDOP; with a good fix
    asserted, 104 `agree`, 0 `disagree`, 0 events. The same slice pushed
    through the *live* path (records → `LiveFeatureSource`, CAN decoded live,
    1 Hz `tick` → `LiveCommittees`, fix-health injected; scratch script, not a
    test — 419 s): 0 events, 199 `agree`, 1 `disagree` (the live decode adds
    `WHEEL_SPEED_6F7_A` verdicts the offline slice lacks). Tests:
    `test_committee_checks.py::test_a_25_percent_vss_drop_fires_within_the_debounce_window`,
    `::test_the_ground_truth_slice_gives_no_event_and_says_why`,
    `::test_the_ground_truth_slice_agrees_when_its_fix_is_trusted`,
    `::test_either_ecu_member_gives_a_verdict`.
- [~] **H04.4 Longitudinal-acceleration committee members.** **Do:** compute
  the missing `derived:` members as upstream transforms: `OBD_SPEED_ACCEL_G`
  (prefer the 100 Hz `0x2D1` speed, scaled by the profile ratio, over the
  1 km/h-quantised PID), `GPS_SPEED_ACCEL_G`, against `imu:ACCEL_LON` from
  H02.4. **Accept:** synthetic known-acceleration tests; with H02.6 data,
  zero events on the known-answer drive. Catches a loose IMU mount or a
  wandering frame estimate, which H07 depends on.
  - [~] 2026-09-25: `derived:OBD_SPEED_ACCEL_G` (first present of
    `decoded:VEHICLE_SPEED_2D1` → `decoded:WHEEL_SPEED_6F7_A` → `obd:SPEED`,
    per frame, never mixed per row) and `derived:GPS_SPEED_ACCEL_G`, 2 s
    trailing difference over real elapsed time, NaN across holes > 5 s,
    computed in `append_committee_member_transforms` (called at the existing
    committee seam in `featurize_wide_frame`, so live and offline agree). The
    ECU derivative stays ECU-relative; the relation's `ratio` carries the
    ECU/ground factor. The GPS one already serves as the speed committee's
    accel condition. Tests: `test_committee_checks.py::test_speed_accel_g_recovers_a_known_constant_acceleration`,
    `::test_speed_accel_g_uses_real_elapsed_time_and_refuses_holes`,
    `::test_member_transforms_prefer_the_100hz_broadcast_speed`.
    **Remaining:** the relation + tolerance in `committees.yaml`, measured
    on the H02.6 known-answer drive through the *live* path (see the
    2026-10-05 measurement below: live and offline differ by p95 0.097 g on
    real drive timing), and the first parity check on a real IMU recording
    (no stored session has IMU rows yet); until then
    `LON_ACCEL_SOURCE_DIVERGENCE` reports `not_configured`. The IMU member
    itself is delivered (2026-10-05, next item).
  - [x] **Found 2026-10-03 (desk): the IMU member can never reach the
    committee, on either path.** The committee names `imu:ACCEL_LON`, but
    nothing delivers that column to the committee seam in
    `featurize_wide_frame`:
    - **Offline:** `imu_stream` resolves a signed `imu:ACCEL_LON`. Then
      `_decimate_imu_long` (`src/preprocessing/loader.py`; `decimate_imu_wide`
      on the wide path) replaces it with `ACCEL_LON_MAX`/`_RMS`/`JERK_MAX`
      and drops the raw column, before resampling.
    - **Live:** `imu_live` emits only those aggregates, and its docstring
      says it resolves no sign ("every live output is a magnitude").

    Adding the relation to `committees.yaml` would therefore not compare the
    IMU at all. It would run OBD against the GPS derivative, which the speed
    committee already does. The member needs a **signed** per-tick channel
    (for example `imu:ACCEL_LON_MEAN`), produced offline by the decimation
    and live by an `imu_live` that resolves sign, with a live/offline parity
    test. The member name should follow it. Also add a refusal so a committee
    member that no path produces cannot be declared silently. Desk work, but
    live sign resolution is a design change to H02.4's frame. Do it before
    the H02.6 drive, so that drive can set the tolerance.
    - [x] 2026-10-05: **member `imu:ACCEL_LON_MEAN`**, the signed per-tick
      mean of the resolved `imu:ACCEL_LON` (g, forward +), one aggregation
      on both paths. Offline: `imu_decimation.decimate_imu_wide` and
      `loader._decimate_imu_long` add it beside the magnitudes
      (`IMU_TICK_COLUMNS`); the sign is the sidecar's (speed-derivative
      votes); `IMU_STREAM_CODE_VERSION` 1 → 2 so stored IMU frames rebuild.
      Orientation is never configured: tilt, yaw and sign are resolved from
      the drive (H02 rule), so there is no profile field to add.
      **Live sign, gated (revised after the verifier's repro: with the first
      vote deciding, 18 of 40 seeds of cruise jitter signed a following
      0.15 g pull backwards).** `LiveImuFrame` votes at the first IMU sample
      after each new reading of the best fresh speed source, with the
      speed change against the *mean* horizontal acceleration `h̄` over the
      same interval. A vote counts only if `|Δv|` is ≥ 2 quantisation steps
      (`SPEED_QUANTUM_KPH`: PID 1 km/h, GPS 0; a `decoded:` source's
      binding scale), the rate ≥ 0.05 g and `|h̄|` ≥ 0.05 g. Votes accumulate
      as `F = Σ sign(Δv)·h̄` and `S = Σ h̄h̄ᵀ`, and the sign resolves by a
      test valid under continuous monitoring: the 2-D normal-mixture
      supermartingale `sqrt(det ρI / det(S+ρI))·exp(½Fᵀ(S+ρI)⁻¹F)`
      (ρ = 0.05 g²) reaching `1/α` (Ville's inequality), **α = 1e-3 per
      drive** for pure-noise votes resolving at all
      (`imu_live.sign_log_evidence`, `SIGN_ALPHA`). It replaced an
      uncorrected 3σ look after every vote (a few percent per drive). The
      sign is then `sign(u·F)`, held while `F` is > 60° off the current yaw
      axis. Until then `sign_unresolved` and no mean
      (magnitudes still flow). The live/offline divergence this creates
      (offline votes every row unweighted over the whole session) is in the
      `imu_live` docstring. Absent, never 0: no sample in a tick → NaN
      offline / no value live; IMU silent → `stale`, then `member_missing`.
      **Which kind of empty:** `CommitteeEvaluator.producer_status` carries
      the producer's current status into the `*_missing` detail and the
      snapshot (`/status` `detectors.inference.committees.producer_status`):
      live from `LiveImuFrame.lon_mean_absence` (wired in
      `LiveCommittees.build`), offline from the frame's
      `attrs["imu_frame"]` (`offline_producer_status`, default in
      `evaluate_committee_frame`). Mode 01 members' fallback text is neutral
      ("no Mode 01 response this window: not polled, passive, or ECM
      silent"). `imu:GYRO_Z` is `pending` until a frame-rotated yaw-rate
      channel exists.
      **Refusal:** `committees.CHANNEL_PRODUCERS` declares a producer for
      every member and gate (`obd_pid`, `can_binding`, `gps_collector`,
      `imu_collector`, `imu_tick`, `member_transform`, or `pending` naming
      what will build it); `check_committee_producers` runs at import and in
      `CommitteeEvaluator.__init__` and raises `CommitteeDeclarationError`
      naming committee and channel; `CommitteeProfile` refuses a relation,
      reference or condition on a pending/undeclared channel.
      Tests: `tests/test_committee_producers.py` (13: undeclared member and
      gate refused by name, profiles on pending `baro:altitude` and
      `imu:GYRO_Z` refused, each delivered claim held to its producer — PID
      table, bindings catalog, `gps_collector.reading_to_records`,
      `IMU_TICK_COLUMNS` + a `LiveImuFrame` run, `MEMBER_TRANSFORMS` — live
      and offline status in the detail, neutral Mode 01 text);
      `test_committees_live.py::test_status_names_the_live_imu_frame_step`.
      `tests/test_imu_lon_mean.py` (9):
      `::test_cruise_jitter_never_signs_a_pull_backwards` (the verifier's
      case, 40 seeds: 0 wrong-signed ticks, and 0 signed at all — one pull
      is too little evidence, fail closed);
      `::test_random_sign_votes_resolve_within_the_declared_rate` (10,000
      simulated drives × 500 fair-coin votes through `sign_log_evidence`:
      3 resolved, 3e-4 ≤ α; 1 of 10,000 at 1,000 votes);
      `::test_consistent_votes_resolve_the_right_way` (75 % agreeing votes:
      1,000 of 1,000 drives resolve, 0 wrong, median 91 votes); stop-and-go cycles signed right
      with the board facing forward and backward (35° / 215°), nothing
      signed through the first pull; speed silent → `sign_unresolved`;
      wide/long decimation agree, NaN for an IMU-less tick; synthetic drive
      (two laps of `test_imu_stream.DRIVE`) through `resample_and_segment` vs
      `LiveFeatureSource`: 74 common seconds (live signs from 55 s), offline
      within 1.6 mg of the injected acceleration, live 1.5 mg, each other
      1.2 mg,
      every live verdict `agree` under a test-only relation, then `stale` →
      `member_missing` once the IMU goes silent; **real drive timing** (the
      committed 08-03 ground-truth slice — real Mode 01 + GPS speed and
      course — with a 50 Hz IMU synthesised from per-second GPS, because no
      local session under `~/canary-data` holds IMU rows; the first
      synthesis differentiated bursty GPS delivery into 7.9 g spikes and is
      replaced): live signs from 179 s, 239 common seconds, sign right on
      all 30 with |a| ≥ 0.1 g on both paths, |live − offline| median
      0.032 g / p95 0.097 g / max 0.145 g, corr 0.81; vs injected 0.92 live,
      0.78 offline. Without lateral acceleration the offline yaw lands on
      the mount (−0.700 rad; −0.102 with the turns) yet p95 vs truth stays
      86 mg offline / 59 mg live: the turns pull the session-wide yaw fit,
      and the gravity low-pass absorbs slow acceleration on both paths. Operator
      decision 2026-10-05: keep `ACCEL_LON_MEAN` as the member; the H02.6
      drive sets the tolerance.
      Gate: `test_committee*`, `test_imu_*`, `test_layering`,
      `test_state_dir`, `test_trainability`, `test_derived_store`,
      `test_preprocessing_{loader,live,segmenter}`, `test_autotag*`,
      `test_inference_scheduling` with `-m ""`: 376 passed.

- [x] **H04.6 RPM and throttle plumbing committees: Mode 01 ↔ broadcast.**
  *Opened 2026-10-13 by operator decision (A05.8):* the committee owns
  RPM/THROTTLE_POS faults at idle and stuck-at-cruise, which single-channel
  plausibility cannot see. No committee reads either today, so those faults
  are caught by nothing (`scripts/evaluate_committee_coverage.py`: every
  RPM/THROTTLE fault `uncovered` on the committed slice).
  **Do:** members `obd:RPM` ↔ `decoded:ECM_RPM` and `obd:THROTTLE_POS` ↔
  `decoded:ECM_THROTTLE_SENSOR_V`, both already in the resampled frame. Each
  pair is one sensor read two ways, so it detects *plumbing* faults (a stuck,
  scaled or dropped PID or binding), not sensor faults; name it that way in
  the flag. The throttle relation (volts to percent) is profile data with the
  evidence that measured it, never assumed. Pairing is acquisition-paired
  (`compare_channels`), not by aggregate.
  **Accept:** relations and tolerances measured on known-good default drives
  per this file's rules (at least the drive count the other committees used);
  a known-good replay stays silent; `evaluate_committee_coverage.py` on the
  A05.8 split shows the committee owner catching RPM/THROTTLE spike, scale,
  drift and stuck faults, with the counts recorded here and in A05.8.
  Needs: those drives (`~/canary-data`). ~~which are not on the laptop~~ They
  are (triage 2026-12-10): default drives under
  `~/canary-data/sessions/nissan-xterra-2008`, 2026-09-18 in `sessions-0918/`.
  - [x] 2026-12-10: **declared** as `RPM_PLUMBING_COMMITTEE` and
    `THROTTLE_PLUMBING_COMMITTEE` (`src/signals/committees.py`), relations
    and tolerances in `data/nissan-xterra-2008/committees.yaml` with their
    evidence. Every flag carries `departure_means` (new `SensorCommittee`
    field, in the flag text, `to_dict` and `/status`): RPM "plumbing: one
    crank sensor read two ways … not a sensor fault". **Throttle is not one
    sensor read twice:** `ECM_THROTTLE_SENSOR_V` (0x23D byte 2) is the ECM's
    driver-demand *target* (firmware 2026-11-12, bindings notes), PID 0x11 the
    plate, so that flag reads "plumbing, or the plate not following its
    target". Percent against volts has no spread residual
    (`spread_residual=False`).
    **Relations (acquisition-paired, `compare_channels` pairing within 30 ms,
    separation p95 5 ms; fit drives 2026-07-28T164657, 07-30T210101,
    07-31T145209, 08-03T163440, 08-04T162651, 08-06T162657, default profile,
    six against the speed committee's five):**
    RPM n_pairs 380-2,591 per drive (6,720 pooled), slope 0.9989-1.0004,
    `scale_verdict` stable on 5, unresolved on 08-04 (idle only); per-sample
    obd/broadcast median 0.9975, p5-p95 0.9877-1.0026, p1-p99 0.983-1.017
    (idle median 0.9958). Ratio 1.0: the firmware builds 0x1F9 from the word
    PID 0x0C reads. Throttle n_pairs 106-875 per drive (2,734 pooled; 08-04
    refused, target constant); whole-session verdicts drifting/unresolved
    because the idle cluster (target byte 0, plate open for idle air) is off
    the line; off-idle least squares over 1,415 pairs: 24.62 %/V − 13.47 %,
    per drive 24.17-24.74 %/V, residual p5-p95 −1.8..+2.1 %, per-sample
    measured/predicted median 0.996 (per drive 0.981-1.001); idle PID
    2.7-8.6 % (p1-p99) against 3.37 % predicted. Re-checked held out on
    10-04T194342, 10-08T172943, 10-10T153117, 10-27T173734: RPM median ratio
    0.9974-0.9979, throttle residual median −0.29..+0.04 %.
    **Pairing skew.** The committee reads the 1 Hz tick, which carries the
    last PID answer and the last broadcast frame of each second. Same
    channels on the tick, fit drives, no conditions: |departure| p95 / p99
    11.7 % / 36.8 % (rpm), 20.3 / 44.2 points (throttle). A verdict is
    therefore given only while the *broadcast* reference is steady over the
    last tick: new member transforms `derived:ECM_RPM_RATE` (rpm/s) and
    `derived:ECM_THROTTLE_TARGET_RATE` (V/s), 1 s trailing difference over
    real elapsed time (`trailing_rate`, sharing `speed_accel_g`'s code), and
    conditions |rate| ≤ 50 rpm/s and ≤ 0.05 V/s; with them p95 / p99 is
    2.1 % / 4.5 % (4,898 of 6,620 tick pairs) and 4.9 / 11.2 points (1,496
    of 2,726, idle included). The gates read the broadcast only, so a PID
    fault cannot gate itself out
    (`test_committee_plumbing.py::test_a_pid_spike_cannot_gate_itself_out`).
    **Tolerances:** RPM relative 0.10, 10 s / 5 verdicts / gap 7 s; throttle
    absolute 10 points, 10 s / 3 verdicts / gap 11 s; both need
    `decoded:ECM_RPM` ≥ 400. Gaps from the PIDs' measured cadence on the tick
    (RPM median 1 s, p99 6-7 s; THROTTLE_POS median 3 s, p95 7 s, p99 10 s:
    at the speed committee's 3 s no throttle run could complete, and the
    committed slice caught 0/20 throttle faults). Fit drives: 0 events at
    these tolerances and at half of them for RPM (0.05); throttle at 5 points
    fires once, a coast in gear on 08-03T163440 at 3,600-4,000 rpm with the
    target 0 and the plate held at 8.6-9.8 % (+5.3..+6.4): overrun opens the
    plate beyond the idle relation, so 10 points keeps ~1.5x over the largest
    sustained departure seen.
    **Replay silence, held out (`evaluate_committee_frame`, the replay
    path):** 0 events on 10-04T194342, 10-08T172943, 10-10T153117,
    10-27T173734 (RPM 3,233 agree / 5 disagree, throttle 2,188 / 10);
    11-11T173212 and 11-11T183314 no verdicts (key on, engine off).
    **A05.8 split, 38 held-out evaluation drives**
    (`scripts/evaluate_committee_coverage.py`, seed 42, 5 injections per
    channel and kind; `data/analyses/2026-12-10-h04-6-committee-coverage-38-drives.json`,
    merged from four invocations with identical options, one of them D03.54's):
    clean, **0 committee flags on all 38** (RPM 26,213 agree / 11 disagree
    verdicts, throttle 22,152 / 16); 5 give no plumbing verdict by
    construction (08-08T214218 key on engine off, 09-18T134052 no CAN,
    09-18T200809 and 203541 under 3 s, 09-20T211925 no Mode 01 RPM).
    Committee-owned faults caught: RPM spike 5/19, scale 31/42, drift 37/75,
    stuck 46/151; THROTTLE_POS scale 59/98, drift 3/8 (SPEED stuck, the speed
    committee's, 27/98). Windows under 20 s (a tenth of a drive under ~200 s)
    rarely outlast the 10 s sustain: RPM spike 0/9, drift 3/30, scale 8/19,
    stuck 1/53, throttle scale 14/41, drift 0/5. On windows of 20 s or more:
    RPM scale 23/23, drift 34/45, stuck 45/98, spike 5/10 (the five misses
    are the key-on engine-off session: below 400 rpm the relative relation is
    undefined and the committee withholds), throttle scale 45/57, drift 3/3.
    Of the 105 missed RPM stuck faults, 68 never produced a departed verdict:
    whenever a verdict was given the held value sat within 10 % of the
    broadcast (stuck at idle while idling, as all 10 of D03.54's are), which
    no detector can see. The committees also catch faults owned by
    plausibility (either detector over plausibility alone: scale 559 vs 552,
    drift 614 vs 590, stuck 79 vs 75).
    Tests: `tests/test_committee_plumbing.py` (11: profile relations and
    conditions, flag wording, committed slice silent with real verdicts,
    scaled RPM at idle fires at 10-12 s and says plumbing, stuck RPM at cruise
    fires once, a rev's skew is `no_verdict:condition`, a PID spike cannot
    gate itself out, throttle idle agrees and a stuck plate reading fires,
    off-idle follows the line, no throttle spread, `trailing_rate` honours
    elapsed time and holes);
    `test_committee_checks.py::test_the_xterra_profile_loads_and_configures_speed_and_the_plumbing_committees`;
    `test_committee_coverage.py::test_on_the_real_slice_the_rpm_committee_grades_rpm_and_speed_is_caught_in_part`
    (slice: RPM spike 4/5, scale 4/5, drift 2/5, stuck 2/5, dropout 0/5; was
    all `uncovered`). `tests/fixtures/feature_pipeline_golden.json` re-pinned:
    only the three new operating-frame columns and their dependency entries
    are added; feature columns, spec and trainable list unchanged.

## Hardware

- [ ] **H04.5 Barometer committee** **(hardware — H03.6)**. HAT barometer vs
  `obd:BAROMETRIC_PRESSURE` (the ECM's own sensor). Offset measured per
  session at key-on (both read ambient then), not assumed: the truck drives
  between ~63 and ~80 kPa (`project_operating_altitude_80kpa`). A departure
  from the key-on offset during a drive flags either sensor.
