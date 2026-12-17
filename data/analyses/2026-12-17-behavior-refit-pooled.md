# Behavior-model refit lane on the pooled corpus (B06.7, D03.61) — 2026-12-17

Desk only. Nothing was deployed, the published `behavior_models.yaml` was not
touched, and no Pi was reached. Corpus: `~/canary-data/sessions/nissan-xterra-2008`
as on the laptop today, whose newest session is `2026-11-12T064649` (no
telemetry); the newest with telemetry is `2026-11-12T040404`.

Corpus rule: operator decision 2026-12-10, "Detector retrain corpus"
(`docs/roadmap/OVERNIGHT-QUEUE.md`): pool ZS44A-20260920, -20261004,
-20261110, -20261111 and -20261111-2; training-eligible default-profile drives
only (`discover_sessions`, so no `_capture-*`); hold out at least one drive on
the running tune ZS44A-20261111-2 for the false-alarm check.

## 1. Labels

`scripts/label_sessions.py` needs the deployed operating-mode taxonomy
(`koeo, warmup, idle_transient, idle, idle_high, city, highway`), which is in
`canary.pi.example.yaml`; `canary.dev.example.yaml` carries a different one
(`idle, idle_high, city, highway, wot`). The Pi example also points the trend
pass's state at `/data/canary`, which does not exist on the laptop, so the run
used a scratch copy of `canary.pi.example.yaml` with only `collection.storage_path`
(`~/canary-data/sessions`) and `daemon.state_dir` (a scratch directory) changed.
The 84 pooled training-eligible sessions were passed by `--session`:

```
.venv/bin/python scripts/label_sessions.py --config <scratch copy of canary.pi.example.yaml> \
    --sessions-root ~/canary-data/sessions/nissan-xterra-2008 --session <each of 84>
```

6 min 50 s, peak RSS 1.3 GB: `done classifier_version=0.3.1 ready=40 review=23
quarantine=21 skipped=0 error=0`. The sidecars are in the session directories,
outside the repo.

Per-mode drive counts per tune. A drive is `group_drives` (600 s join) over the
sidecar spans; it counts for a mode when it holds at least 60 s of it; hours
are the mode's total.

Before (26 sidecars, all classifier 0.3.0, so all stale against 0.3.1):

| tune | sessions labelled / unlabelled | drives | koeo | warmup | idle_transient | idle | idle_high | city | highway |
|---|---|---|---|---|---|---|---|---|---|
| ZS44A-20260920 | 26 (stale) / 6 | 10 | 2 / 0.6 h | 4 / 0.2 h | 2 / 0.1 h | 6 / 0.6 h | 0 | 5 / 0.6 h | 3 / 0.2 h |
| ZS44A-20261004 | 0 / 39 | — | — | — | — | — | — | — | — |
| ZS44A-20261110 | 0 / 7 | — | — | — | — | — | — | — | — |
| ZS44A-20261111 | 0 / 2 | — | — | — | — | — | — | — | — |
| ZS44A-20261111-2 | 0 / 4 | — | — | — | — | — | — | — | — |

After (84 sidecars at 0.3.1):

| tune | sessions | drives | koeo | warmup | idle_transient | idle | idle_high | city | highway | ready / review / quarantine |
|---|---|---|---|---|---|---|---|---|---|---|
| ZS44A-20260920 | 32 | 13 | 3 / 0.8 h | 5 / 0.3 h | 3 / 0.1 h | 8 / 0.8 h | 0 | 6 / 0.8 h | 4 / 0.4 h | 19 / 9 / 4 |
| ZS44A-20261004 | 39 | 18 | 4 / 0.3 h | 4 / 0.4 h | 6 / 0.4 h | 4 / 0.7 h | 0 | 8 / 2.0 h | 3 / 0.5 h | 18 / 10 / 11 |
| ZS44A-20261110 | 7 | 4 | 2 / 0.4 h | 0 | 0 | 0 | 0 | 0 | 0 | 2 / 2 / 3 |
| ZS44A-20261111 | 2 | 2 | 1 / 0.0 h | 0 | 1 / 84 s | 0 | 0 | 1 / 113 s | 0 | 0 / 1 / 1 |
| ZS44A-20261111-2 | 4 | 3 | 1 / 0.1 h | 0 | 0 | 0 (22 s) | 0 | 0 (19 s) | 0 | 1 / 1 / 2 |

Cold-start events (classifier) per tune: 20260920 3 (`2026-09-21T223515`,
`2026-09-22T163415`, `2026-10-04T190056`), 20261004 3 (`2026-10-08T182550`,
`2026-10-26T003705`, `2026-10-26T011432`), 20261110 2, 20261111 1,
20261111-2 0.

**Hand check.** `2026-10-04T194342`, the pool's longest highway session: 631 s
labelled highway in three segments (19:58:38–19:59:56, 20:02:09–20:10:31,
20:10:34–20:11:25Z). Mode 01 SPEED has 874 of 1,717 rows at ≥ 80 km/h; 872
SPEED rows fall inside the highway segments, maximum 110 km/h, minimum 66 km/h
(a segment edge, inside the 3-tick dwell). The label agrees with the telemetry.

## 2. The running tune has no default-profile drive on this disk

Every drive on ZS44A-20261111-2 that the laptop holds was recorded as a
tuning capture (`_capture-tuning-2026-11-12T010305`, `…T034249`). Its four
default-profile sessions hold 41 s of driving modes between them
(`2026-11-12T034157`: city 19 s, idle 22 s; Mode 01 RPM ≥ 400 on 24 rows in
all four). The decision's held-out false-alarm drive on the running tune
therefore does not exist locally, and no refit here can pass that check. The
newest default-profile driving is `2026-11-11T180928` (ZS44A-20261111, city
113 s) and before it 2026-10-27 (ZS44A-20261004). Since 2026-11-08 the truck's
driving was recorded in captures, which never train or score a behavior model
(operator 2026-09-24/25).


## 3. D03.61 — the LTFT-balance relation now that LTFT learns (captures, relation only)

The `ltft_bank_balance_{idle,city,highway}` recipes fit a robust median/MAD of
`derived:LTFT_BANK_BALANCE` = `obd:LONG_FUEL_TRIM_1 − obd:LONG_FUEL_TRIM_2`
per mode, closed loop, rpm ≥ 400, sigma floor 0.8 %. Checked on the 11-08..12
captures, which never train. Script:
`<scratch>/ltft_relation.py` (pairs on `acquired_at`; mode stand-in from Mode 01
SPEED, or GPS speed where the profile polls no SPEED: ≥ 80 km/h highway,
≥ 1 city, else idle below 900 rpm / idle_high; FUEL_STATUS = 2, coolant ≥ 70 °C).

Bank 1 against bank 2, per sample (`compare_channels`, ≤ 250 ms, one Mode 01
batch):

| capture | n_pairs | r² | slope | offset | verdict |
|---|---|---|---|---|---|
| `_capture-ltft-gate-2026-11-08T180840` | 1,056 | 0.807 | 0.712 | −0.03 | unresolved |
| `_capture-ltft-gate-2026-11-08T182054` | 4,676 | 0.764 | 0.664 | −0.26 | drifting |
| `_capture-ltft-gate-2026-11-08T191721` | 5,475 | 0.770 | 0.690 | −0.14 | unresolved |
| `_capture-ltft-gate-2026-11-08T201601` | 10,739 | 0.722 | 0.700 | −0.40 | drifting |
| `_capture-tuning-2026-11-10T170119` | 2,206 | 0.750 | 0.751 | −0.20 | drifting |
| `_capture-tuning-2026-11-10T235310`, `-11-11T174602`, `-11-12T010305`, `-11-12T034249` | — | refused: LTFT 1 constant (0.0) | | | |

The balance in the learning window (the four 11-08 ltft-gate captures; the
11-10T170119 capture has neither Mode 01 SPEED nor GPS speed, so it gets no
mode), closed loop and warm:

| mode | rows | median | MAD | both banks 0.0 | per-capture medians |
|---|---|---|---|---|---|
| city | 8,988 | −0.78 % | 1.56 % | 3 % | −1.56, −0.78, −0.78, −0.78 |
| highway | 2,599 | −0.78 % | 0.78 % | 0 % | −0.78 (one capture) |
| idle | 5,111 | +0.78 % | 0.00 % | 32 % | +0.78, 0.00, +0.78 |
| idle_high | 2,044 | 0.00 % | 1.56 % | 15 % | 0.00, 0.00, 0.00 |

What it says about the recipe:

- **The relation exists but sits at the PID's resolution.** The balance moves
  in steps of one LTFT LSB (100/128 = 0.78 %); within a mode its MAD is 0–2
  LSB, and the per-capture medians move by one LSB. The recipe's sigma floor
  (0.8 %) is one LSB, so a fitted band is about ±1–2 LSB wide.
- **The banks do not track 1:1** (slope 0.66–0.75, r² 0.72–0.81): each bank
  learns its own cells, which is what the balance is meant to see.
- **Idle mixes an unlearned cell.** 32 % of closed-loop idle rows read both
  banks exactly 0.0, the warm-idle cell that never learns
  (`data/analyses/2026-11-08-ltft-learning.md`); one capture's idle median is
  0.00 and the others +0.78. An idle baseline fitted now describes which cell
  idle happened to index, not bank balance.
- **After the 2026-11-10 flash** every capture reads LTFT 0.0 on both banks
  (the table was cleared; relearn not seen by the last session on disk).

**Recipes that read LTFT and the LTFT-cleared intervals**
(`labelled_events.yaml`: `ltft-cleared-flash-2026-09-20`, 2026-09-21T03:08:45Z
→ 2026-11-08T18:14:54Z; `ltft-cleared-flash-2026-11-10`, 2026-11-10T23:40Z →
at least 2026-11-12T04:09Z). Three recipes read LTFT: `ltft_bank_balance_*`
(the difference) and `total_trim_vs_rpm_load_b1/b2` (STFT + LTFT). None of
them consults these intervals: the refit's eligibility has no labelled-event
gate (only `detector_evaluation_*` read `labelled_events.yaml`). Rows inside
an interval are trained on as if the cleared table (0.0) were the learned
state. In the pooled default-profile corpus that is every LTFT row but 11
(`2026-11-08T182050` 1, `T191716` 1, `T201520` 6, `2026-11-10T170033` 3 are
non-zero; 0 non-zero on ZS44A-20261110 and later). Consequences:

- `ltft_bank_balance_*` on this corpus can only be a fit of the cleared
  table. See §4 for what the tool did with it.
- The deployed `total_trim_vs_rpm_load_b1/b2` (v1, fitted 2026-09-24 on
  ZS44A-20260920) were fitted entirely inside the first interval, so their
  "total trim" is STFT alone; on a drive with a learned table they read the
  LTFT as a deviation. They are `diagnostic_only` (failed B02), so nothing
  alarms on it.


## 4. The pooled refit

`scripts/refit_behavior_models.py` refused the pool as shipped: it refuses
mixed tune revisions. It now takes the decision as `--pool-revision REV`
(repeatable): every session must resolve to a named revision, anything else is
still refused, and the fit's `tune_revision` names the corpus's revisions,
`+`-joined in flash order (`tests/test_refit_behavior_models_script.py`).

```
.venv/bin/python scripts/refit_behavior_models.py --config <scratch copy of canary.pi.example.yaml> \
    --profile nissan-xterra-2008 --validation data/nissan-xterra-2008/behavior_validation.yaml \
    --out data/nissan-xterra-2008/_candidates/2026-12-17-pooled/behavior_models.yaml \
    --pool-revision ZS44A-20260920 --pool-revision ZS44A-20261004 --pool-revision ZS44A-20261110 \
    --pool-revision ZS44A-20261111 --pool-revision ZS44A-20261111-2 \
    --recipe <each in scope> <82 explicit session paths>
```

The candidate directory was seeded with a copy of the published
`behavior_models.yaml`, its report and `behavior_policy.yaml`, as on
2026-09-23. Captures were not passed, so no capture grant applies
(`profile_exclusions: []`).

- **Corpus.** The 84 training-eligible default-profile sessions on the five
  revisions (32 / 39 / 7 / 2 / 4), minus two that cross a flash and which the
  first run refused by name: `2026-11-11T173212` (ZS44A-20261110 →
  ZS44A-20261111) and `2026-11-11T183314` (ZS44A-20261111 → -20261111-2).
  Neither holds a Mode 01 RPM ≥ 400 row. 82 sessions, 58,629 feature rows.
- **Held-out drive.** Declared before fitting: none on ZS44A-20261111-2 can
  qualify (§2), so the decision's running-tune false-alarm check cannot be
  run. The tool's own chronological split holds out the newest qualifying
  drive per recipe.
- **Runtime.** 14 min 6 s, peak RSS 7.75 GB (two feature-build workers);
  the refused first run 15 min 18 s, 7.71 GB.

| recipe | outcome |
|---|---|
| `afr_bank_balance_robust` | skipped: **97 clean samples < min_samples 300** |
| `tps_sensor_1_vs_sensor_2_did` | **fitted** (below) |
| `coolant_warmup`, `cold_start_idle_rpm_vs_coolant`, `cat_warmup` | skipped: "no session satisfies the run-time continuity selection" (a refit defect, §5) |
| `cam_primary/secondary_vs_command_rpm_did` | skipped: `did:ECM_INTAKE_CAM_ANGLE_COMMANDED` never polled (0 rows of DID 0x113A in any pooled session or capture) |
| `ve_manifold_vs_rpm_load` | skipped: no `derived:VE_MANIFOLD_PERCENT` (no MAP sensor) |
| `ltft_bank_balance_idle/city/highway` | skipped: zero-width domain (0.0, 0.0): every eligible LTFT row is 0.0 |

**`tps_sensor_1_vs_sensor_2_did` v1** (`did:ECM_THROTTLE_POS_SENSOR_1` against
`…_SENSOR_2`, degree-1 poly, V). Training: 407 rows, 8 drives (ZS44A-20261004
6, ZS44A-20260920 2; 20 sessions), axis 0.595–2.780 V. Held out:
drive `2026-10-27T171152` (ZS44A-20261004; pieces `…171152`, `…171651`,
`…173734`, `…175815#segment-001`), 61 evaluated rows of 3,118 (3,050 refused
`input_stale:did:ECM_THROTTLE_POS_SENSOR_2`: the DID is read about once a
minute). Held-out MAE 0.051 V, bias −0.024 V, p95 |error| 0.173 V, r² 0.943,
skill 0.79 against the baseline, 0 warning and 0 critical rows, 0 events in
0.70 h; envelope coverage 0.40. **B02 verdict: `insufficient_evidence`
(`no_declared_criteria`)**: `behavior_validation.yaml` declares no criteria
for this recipe, so it publishes `diagnostic_only` and cannot be promoted. No
TPS model is in the published artifact to compare against. Its training
drives sit on both sides of the fuel-pump change (2026-10-25); a throttle
sensor relation does not depend on fuel delivery.


## 5. Refit defect: the run-time continuity selection vetoed every cold start

`_select_contiguous_runtime` (`src/analysis/refit.py`) dropped a session when
`obd:RUN_TIME__gap` was true on *any* row. Since 2026-10 the default profile
reads RUN_TIME on the medium tier (median 15 s between reads; 3 s on 09-21/22),
so the rows before a session's first read carry no RUN_TIME and are
gap-flagged: 14 rows in `2026-10-08T182550`, 2 in `2026-10-26T003705`, with
the raw clock monotonic and no gap over 17.1 s / 16.0 s between reads. That is
a lead-in, not a broken clock, and it vetoed all nine pooled cold starts
(classifier events: 20260920 3, 20261004 3, 20261110 2, 20261111 1). Fixed at
source: only gaps between the first and last RUN_TIME sample count
(`tests/test_refit.py::test_run_time_continuity_ignores_rows_before_the_first_sample`).

Rerun of the three warmup recipes, same corpus and command (10 min 31 s, peak
RSS 7.62 GB):

| recipe | outcome |
|---|---|
| `coolant_warmup` | skipped: 103 training samples after holding out 2 test drives < `min_samples` 120 |
| `cat_warmup` | skipped: 56 clean samples < 120 |
| `cold_start_idle_rpm_vs_coolant` | fitted, **not published**: held-out critical rate 5.9 % > 2.0 %. Trained on `2026-09-22T163415` and `2026-10-04T190056` (ZS44A-20260920, stock pump); held out `2026-10-26T003705` (ZS44A-20261004, Aeromotive pump): 119 rows, MAE 79 rpm, bias −72 rpm, p95 316 rpm, skill −2.18, 1 event in 0.03 h. B02 verdict `insufficient_evidence` (`no_declared_criteria`). |

So the warmup recipes are data-limited for real now, not vetoed: the pool has
nine cold starts, but too few warm-up rows survive the gates once the held-out
drives are taken.

## 6. Fuel-pump boundary (2026-10-25)

- `afr_bank_balance_robust` and `ltft_bank_balance_*`: no fit was made.
- `tps_sensor_1_vs_sensor_2_did`: crosses (training drives 10-08..10-27 and
  09-2x; held-out drive 10-27, after the change). A throttle-sensor relation
  does not depend on fuel delivery; not split per side.
- `cold_start_idle_rpm_vs_coolant`: its split falls exactly on the boundary
  (both training drives on the stock pump and ZS44A-20260920, the held-out
  drive the first on the new pump and ZS44A-20261004). Its held-out residual
  (bias −72 rpm on that one drive) is therefore confounded three ways: pump,
  tune, and drive-to-drive. The pump side has no training drive, so there is
  no same-model per-sample residual on the stock-pump side to set beside it.
  Cold idle speed is held by the ECM's idle air control and is not obviously
  a fuel-delivery quantity; the candidate was not published either way.


## 7. B06.7 — `afr_bank_balance_robust` on `derived:LAMBDA_BANK_BALANCE_AF_VOLTAGE_BARO`

**Not refittable from default-profile drives.** The recipe reads the A/F
sensor voltage DIDs 0x1225/0x1226 (stored `DID_1225`/`DID_1226`, decoded to
`did:ECM_AF_SENSOR_V_B1/B2`) and PID 0x33 within 60 s. The default profile
reads those DIDs about once a minute (`2026-10-10T134622`: 27 reads in 28 min).
Across the 84 pooled default-profile sessions:

| tune | DID 0x1225 reads | + 0x1226 ≤ 1 s, RPM ≥ 400 ≤ 5 s, baro ≤ 60 s | + closed loop (PID 0x03 = 2) | + coolant ≥ 70 °C |
|---|---|---|---|---|
| ZS44A-20260920 | 174 | 131 | 109 | 94 |
| ZS44A-20261004 | 233 | 220 | 186 | 164 |
| ZS44A-20261110 | 12 | 0 | 0 | 0 |
| ZS44A-20261111 | 4 | 4 | 3 | 3 |
| ZS44A-20261111-2 | 5 | 0 | 0 | 0 |
| total | 428 | 355 | 298 | 261 |

(`<scratch>/afr_upper.py`, a raw-read upper bound.) After the recipe's own
gates (steady rpm/load rates, warmup excluded, freshness) the refit counts
**97 clean samples against `min_samples` 300**, before any drive is held out.
The running tune contributes none. The 2026-09-23 fit (3,675 held-out rows)
came from `_capture-tuning-2026-09-22T235224`, which polls the DIDs at about
1 Hz; tuning captures no longer train or score behavior models (operator
2026-09-24/25, R03.12), so that source is closed.

**No deployed fit to compare.** Neither the published artifact
(`data/nissan-xterra-2008/behavior_models.yaml`, 12 models) nor the Pi's as of
the 2026-11-12 backup (`~/canary-data/backups/pi-20261112/…/behavior_models.yaml`,
sha256 `816c150b…e565`, the D03.62 diagnostic-only set) holds
`afr_bank_balance_robust`: the 2026-09-23 fit was not published (critical rate
18 %, no declared criteria). There is therefore no deployed fit for the Pi to
flag `contract_changed:recipe`, and no fit-quality or per-sample comparison
(`compare_channels`) between a deployed and a candidate model can be made: both
sides are absent. The recipe is a per-mode constant baseline, so a per-sample
comparison of its expected value would in any case be refused as a constant
side.

**What would make it refittable** (operator decision): the A/F voltage DIDs
and PID 0x33 at a usable rate in the default profile, or a running-tune
default-profile corpus long enough to reach 300 gated rows at one read a
minute: at the pass rate seen here (97 clean of 261 warm closed-loop reads)
roughly 800 warm closed-loop minutes, plus drives for the held-out fold.

