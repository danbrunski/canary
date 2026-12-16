# D03.45: Fuel Comp restore prediction, re-run once the deciding band has data (2026-12-10)

Desk work on the laptop corpus (`~/canary-data/sessions/nissan-xterra-2008`,
newest session `2026-11-12T064649`; nothing later has been pulled). **Nothing
here writes or exports a ROM, and nothing here is a proposal to flash.**
Follows `2026-11-08-n02-7-fuel-comp-corpus.md` (N02.7). Run 2026-12-10..16.

Outputs, logs and scripts are in
`~/canary-data/analysis-scripts/2026-12-10-d03-45/` (not in the repo):
- `samples/`: `tools.fuel_comp_samples`, `--since 2026-08-03`, HEAD `4f6130c2`, `SAMPLES_VERSION` 4;
- `fit-corpus/`, `fit-post-pump-1004/`: `tools.fuel_comp_fit`;
- `band_counts.csv`, `band_pressure.csv`: `scripts/band_counts.py`, `scripts/band_pressure.py`;
- `restore_eval_{repro,all,lodo-*}.json`: the 11-08 `restore_eval.py`,
  copied with three additions only (a `CUTOFF` and an `EXCLUDE` filter, and a
  per-session listing). Its bands, bins, floors, n rules and verdict rule are
  unchanged.

Pairing: the sampler pairs polled rows on their acquired time (`acquired_time=True`),
never the round stamp. Error is the sampler's per-sample same-instant error:
open loop λ_meas / λ_target − 1, closed loop STFT. Positive is lean. Every
comparison below is per-sample in matched rpm × load-byte bins, never an
aggregate.

## 1. Which calibration each sample is on

| Revision | Sessions | Fuel Comp in the deciding band |
|---|---|---|
| ZS44A-20260920 | 09-21 .. 10-04 (stock pump) | the "pre" side of the restore prediction |
| ZS44A-20261004 | 10-04 .. 11-10T23:40Z (pump changed ~10-20) | the "post" side |
| ZS44A-20261110 | `_capture-tuning-2026-11-10T235310` .. 11-11T173212 | **rows 9–15 × columns 11–15 cut 2.2–5.1 %**: a different table in the band |
| ZS44A-20261111 | `_capture-tuning-2026-11-11T174602` .. 11-11T183314 | Fuel Comp = 20261110; the full-pedal targets changed |
| ZS44A-20261111-2 | `_capture-tuning-2026-11-12T010305` onward (running) | Fuel Comp = 20261110; first-gear cap only |

The restore prediction is the 20260920 → 20261004 Fuel Comp change, so only
20261004 samples can be its post side. The 20261110+ samples are counted below,
but they never enter it: their table differs in the band.

## 2. Per-session counts in the deciding band

Every open-loop sampler candidate at 4,000–5,600 rpm (`band_counts.csv`). The
columns are: candidates in the rpm band; those with a load byte ≥ 144; and,
of those, how many are eligible.

| Session | Revision | rpm in band | byte ≥ 144 | eligible | why the rest are out (≥ 144) |
|---|---|---|---|---|---|
| `_capture-tuning-2026-09-21T223734` | 20260920 | 3 | 3 | 0 | target_transient 3 |
| `_capture-tuning-2026-09-21T232153` | 20260920 | 22 | 22 | 7 | target_transient 11, post_fuel_cut 4 |
| `_capture-tuning-2026-09-22T235224` | 20260920 | 13 | 13 | 1 | target_transient 5, post_fuel_cut 4, unpaired 3 |
| `_capture-tuning-2026-09-23T142926` | 20260920 | 10 | 10 | 3 | target_transient 5, unpaired 2 |
| `_capture-tuning-2026-09-23T164007` | 20260920 | 19 | 11 | 4 | target_transient 5, unpaired 2 |
| `_capture-tuning-2026-10-26T010515` | 20261004 | 6 | 1 | 0 | target_transient 1 |
| `_capture-tuning-2026-10-26T140411` | 20261004 | 7 | 3 | 0 | target_transient 3 |
| `_capture-tuning-2026-10-27T154559` | 20261004 | 20 | 14 | **3** | target_transient 6, post_fuel_cut 3, unpaired 1 |
| `_capture-ltft-gate-2026-11-08T191721` | 20261004 | 1 | 1 | 0 | target_transient 1 |
| `_capture-tuning-2026-11-10T170119` | 20261004 | 121 | 63 | **16** | target_transient 24, post_fuel_cut 23 |
| `_capture-tuning-2026-11-10T235310` | 20261110 | 105 | 55 | 13 | target_transient 27, post_fuel_cut 11, unpaired 4 |
| `_capture-tuning-2026-11-11T174602` | 20261111 | 123 | 38 | 3 | post_fuel_cut 16, target_transient 14, cold 3, unpaired 2 |
| `2026-11-11T180928` | 20261111 | 1 | 1 | 0 | unpaired (rpm delay bracket) 1 |
| `_capture-tuning-2026-11-12T010305` | 20261111-2 | 3 | 1 | 0 | target_transient 1 |
| `_capture-tuning-2026-11-12T034249` | 20261111-2 | 35 | 17 | 5 | target_transient 11, post_fuel_cut 1 |

- No 20261004 *pre-pump* session (10-04 .. 10-10) has an eligible sample in
  the band, and none ever will: that configuration is gone.
- These sessions have no Fuel Comp candidate at all, by construction:
  2026-11-08 plain sessions, 11-10T172935, 11-10T181818,
  `_capture-tuning-2026-11-10T234558`, 11-10T234815,
  `_capture-tuning-2026-11-11T013510`, 11-12T011119 and 11-12T040328. Each is
  "never captured: no STFT / no commanded-target reads".

**The band is now filled on the post side:** 19 eligible 20261004 samples
from two drives, against 3 from one drive on 11-08. 16 of the 19 come from the
morning WOT capture of 2026-11-10, before the 20261110 flash.

Rail pressure (`sensor:FUEL_PRESSURE`, mean within ±0.25 s; `band_pressure.csv`)
at each eligible band sample. MAF is 115–147 g/s throughout.

| Session | n | rail pressure | median error |
|---|---|---|---|
| 20260920, four drives | 15 | not logged (the sensor arrived 10-04) | −0.6 .. +2.8 % per drive |
| `_capture-tuning-2026-10-27T154559` | 3 | **not logged** (the first read is at 16:08:59Z, after the pull) | −4.4 % |
| `_capture-tuning-2026-11-10T170119` | 16 | 342.6–347.8 kPa (49.7–50.4 psi), 16/16 | −6.8 % |
| 20261110 `…11-10T235310` | 13 | 340.6–343.3 kPa, 13/13 | +0.6 % |
| 20261111 `…11-11T174602` | 3 | 343.9–348.6 kPa, 3/3 | +1.6 % |
| 20261111-2 `…11-12T034249` | 5 | 342.8–346.8 kPa, 5/5 | +2.3 % |

The pump correction in `restore_eval.py` above 120 g/s carries the 100–120 g/s
gain (+1.34 %), an extrapolation. The 11-10 pulls now measure it. At
49.7–50.4 psi against the stock pump's 48.6 psi (> 120 g/s, n 11, 11-08
record), √ flow gives +1.1 to +1.9 %, and the extrapolated +1.34 % lies inside
that range.

## 3. Reproduction first

`CUTOFF=2026-10-28` restricts the re-run to the 11-08 sessions. With current
code it reproduces the 11-08 record:
- **Deciding band:** exactly. The post-pump comparison is 10 / 3 (3 / 1
  drives), raw −7.93 [−12.29, −4.02] against −2.94 predicted, pump-corrected
  −6.68 [−11.09, −2.74]. Verdict UNRESOLVED (n).
- **The pre-pump rows and the 64–144 band:** unchanged.
- **Load < 64, post-pump purge 0:** within 0.12 point. Raw is −6.63
  [−7.31, +0.36] against −6.75 [−7.58, +0.31]; pump-corrected −2.24 against
  −2.36. Both stay UNRESOLVED.
- **The relaxed "≥ 144, any rpm" row moved:**
  - n post 14 → 20;
  - raw −4.95 → −5.05 (FAIL either way);
  - pump-corrected PASS → UNRESOLVED, −3.22 [−6.23, −1.05] → −3.32 [−7.01, −1.86].

  The sampler and bin-rule changes since `cf4422c5` (R24.6, M01.18) admit 6
  more samples there. That row was never the deciding one.

## 4. The restore prediction, re-run (`restore_eval_all.json`)

Same rules as written before the 11-08 numbers were read:
- the WOT bands need ≥ 5 samples per side and ≥ 1 drive;
- the floor is the larger of the placebo |Δ| and 1.25 %;
- **PASS:** the CI holds the prediction and excludes 0.

| Band | Comparison | n pre / post (drives) | Δ measured [95 % CI] | Δ predicted | Verdict |
|---|---|---|---|---|---|
| **≥ 144, 4,000–5,600 rpm, open loop** | post-pump, raw | 14 / 19 (3 / 2) | −8.06 [−11.08, −3.45] | −3.94 | **PASS** |
| | post-pump, pump-corrected | 14 / 19 (3 / 2) | −6.81 [−9.86, −2.16] | −3.94 | **PASS** |
| | pre-pump | 0 / 0 | – | – | UNRESOLVED (no samples, ever) |
| ≥ 144, any rpm (context) | post-pump, raw | 38 / 45 (4 / 4) | −5.09 [−6.30, +1.79] | −2.55 | UNRESOLVED |
| | post-pump, pump-corrected | 38 / 45 (4 / 4) | −3.48 [−4.59, +1.50] | −2.55 | UNRESOLVED |
| < 64, closed loop | post-pump, purge 0, raw | 116 / 2,080 (7 / 5) | +0.42 [−6.65, +7.86] | +1.01 | UNRESOLVED |
| | post-pump, purge 0, pump-corrected | 116 / 2,080 (7 / 5) | +5.14 [−2.45, +12.34] | +1.01 | UNRESOLVED |
| 64–144, closed loop | post-pump, all, raw | 49 / 837 (7 / 4) | +2.18 [−1.95, +5.19] | +0.46 | UNRESOLVED |
| | post-pump, all, pump-corrected | 49 / 837 (7 / 4) | +5.75 [+1.59, +8.47] | +0.46 | FAIL |
| | purge 0, either side | 0 / 0 | – | – | UNRESOLVED (no samples) |

- Deciding-band floor: 2.33 % (pre-vs-pre placebo, 4 / 8 samples on 1 / 2
  drives).
- Deciding-band per-sample medians: pre +1.52 %, post −6.83 % (raw).

**Sensitivity, leaving one post drive out:**
- Without `…11-10T170119` the deciding band falls back to the 11-08 state
  (3 samples, UNRESOLVED (n)).
- Without `…10-27T154559` it stays PASS: raw −7.47 [−8.27, −3.16] and
  pump-corrected −6.21 [−7.01, −1.87], against −3.84 predicted, n 14 / 16.
- **The PASS rests on the 2026-11-10 morning drive.** It is also the only
  20261004 post side with rail pressure logged through the pull.

**Verdict: the restore prediction passes in its deciding band under the frozen
rule.** WOT at 4,000–5,600 rpm ran richer after the restore, as predicted. The
CI holds the prediction and excludes zero, raw and pump-corrected.

**What the verdict does not say:**
- **The size is about 2× the prediction:** −8.1 % raw and −6.8 %
  pump-corrected, against −3.9 %. The rule accepts it because the CI is wide
  (two drives post).
- **Closed loop stays unresolved,** as on 11-08. Drive-to-drive offsets are
  larger than the ±1 % effect.
- **The 64–144 purge-off comparison can never be made.** The 20260920 side has
  no purge-off sample in that band, and 20260920 no longer runs. Driving
  purge-off part throttle now adds only post-side samples. That part of the
  item's truck ask cannot resolve anything without flashing 20260920 back.
- The 64–144 pump-corrected FAIL is still all purge-on. As on 11-08, it is not
  evidence about Fuel Comp.

## 5. The fit

N02.7's rule allows a proposal to inform an edit only after the prediction
passes. **It still proposes nothing**, because no cell passes the fit's own
refusals.

**20261004 post-pump only** (`fit-post-pump-1004`; 27 sessions, 10-26 ..
`_capture-tuning-2026-11-10T170119`; one calibration, one pump; target
ZS44A-20261004):
- 9,751 eligible, 30 usable from 4 drives. The rest are refused:
  - `cell_ambiguous` idle air: 5,044 alone, 8,232 in combinations;
  - purge active: 675;
  - purge unknown: 440;
  - other ambiguity: 374.
- Cells: **0 proposed, 36 insufficient, 220 not covered.**
- Held-out (4 folds, 28 samples, DID route excluded):

  | Model | RMS | Mean signed |
  |---|---|---|
  | current | 7.436 % | −4.31 % |
  | global factor | 8.285 % | −0.47 % |
  | MAF bins | 7.436 % | – |
  | cells | 7.436 % | – |

  Verdict "no improvement".

**Corpus, 08-03 onward** (`fit-corpus`): 76 samples from 11 drives (564 on
11-08), 0 proposed, 51 insufficient, 205 not covered, no improvement.
- The drop from 564 is M01.18 (`c8cf5ec2`): purge-active and purge-unknown
  samples are now refused.
- It pools six calibrations and both pumps, so it is not a usable proposal for
  any one of them. It is reported only for continuity with N02.7.

**No fit on the running calibration.** `fuel_comp_fit.yaml` names
`fit.target_revision: ZS44A-20261004`, and pooling the 20261110/1111/1111-2
samples into a 20261004 fit would mix tables that differ in the band. Fitting
20261111-2 needs that declaration changed, which is out of scope here.

## 6. What it means for N01

- **Fuel Comp reaches WOT delivery, in the predicted direction, and by more
  than the table says.** This is the second Fuel Comp edit to show that:
  - the restore (+3.9 % predicted in the matched bins) moved WOT error by
    −6.8 to −8.1 %;
  - the 20261110 cut (3.0–5.1 %) moved it by 5.4–7.7 points, while BFS moved
    about a point *less* than the cells (`2026-11-10-fuel-comp-wot-cut-prediction.md`).

  Each case is one or two drives per side, and both span a WOT noise floor of
  about 2.5 %. So this is a pattern to test, not a gain to use. N01.1's
  predictions are frozen at "+2.5 to +5.5 points STFT for −3.9 %". A drive
  that lands near the top of that range, or past it, fits this. Record the
  response/edit ratio per cell when N01.1 is scored.
- **The question D03.45 was holding has already been acted on.** 20261110 took
  back the restore's WOT share on direct same-pump evidence, one day apart, and
  was scored "keep". The later revisions read +0.6 to +2.3 % lean of target in
  the same band (n 13 / 3 / 5).
  Nothing here argues for another WOT Fuel Comp edit.
- **No more 20261004 data can come.** New drives run 20261111-2, so the
  restore comparison is final at n 14 / 19.

## 7. What would change this

Nothing short of flashing 20261004 back adds a 20261004 sample, and that is
not recommended: it would undo the 20261110 cut that was scored "keep".

Any further Fuel Comp fit belongs to the running calibration. It needs:
- `fit.target_revision` set to ZS44A-20261111-2 (or 20261110, whose table is
  the same);
- part-throttle, warm, purge-off closed loop at steady rpm × load off idle, on
  ≥ 2 drives. Idle is `cell_ambiguous` by construction, which is where most
  eligible samples die.
