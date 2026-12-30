# ZS44A-Tuned-20261229-1: High Det timing sits below Main at high load, and knock can select it

Built 2026-12-29 (local) from `ZS44A-Tuned-20261228-2`, the tune on the truck. Not
flashed. The file is in the UpRev "Tuned ROMs" folder; the build script and
`review.json` are in `~/canary-data/analysis-scripts/2026-12-29/build_rom_29_1.py` and
`~/canary-data/rom-candidates/20261229-1-threshold/`.

The file was built twice that day. The first build changed the table only
(`~/canary-data/rom-candidates/20261229-1/`, image `d86daf43…03ff`). The operator asked
for the threshold change in the same file, not a `-2`, so the second build replaced it.
Neither was flashed.

## The change

Timing High Det (trim B, slot offset `+0x120`), all five map slots, every rpm row:

| Load column (X) | 88 and below | 96 | 104 | 112 | 120 | 128 |
|---|---|---|---|---|---|---|
| Counts off trim B | 0 | 1 | 2 | 3 | 3 | 3 |

- One count is one degree in the decoded chain (`docs/ecu-firmware-analysis.md`,
  "Ignition timing chain"). X 112–128 is where the truck runs in boost: base fuel
  schedule 38,500 and up, against 47,000–48,000 at full pedal.
- Bit 7 of each cell is a flag and is kept. Timing Main (trim A) is unchanged in every
  slot. So are fuel, the rev cut, the throttle limit, the injector words and K.
- **The latch threshold** (cal `0x8E94`, `rom_map.yaml` `high_det_set_threshold`):
  `0xE000` (−32°) → `0xFD00` (−3°). The clear threshold `0x8E92` is unchanged.
- 409 image bytes differ from 20261228-2: 400 table cells, the threshold's high byte and
  the checksum words.
- Image sha256 `fb00bd20…3998`, file sha256 `73ed79a0…645f`, fingerprint
  `313c805101efe9209ca29659` (not in `tune_revisions.yaml`; add it when it is flashed).

Checks: the same path reproduces UpRev's own `ZS44A-Tuned-20260920` from k106 byte for
byte; the checksum verifies; the container round-trips; an independent diff of the two
files finds no byte outside trim B and the checksum words.

## When the ECM uses this table

Read from the knock task `0x04A2E8` on 2026-12-29 (listing and decompile in
`~/ecu-re/out`; code, not a live test):

- **Through 20261228-2 only a knock-sensor circuit fault selects it.** The HI DET latch
  (`0xFFFF283F` bit 6) sets on a sensor fault (`0xFFFF479D` bit 7) or when the
  accumulated-knock word `0xFFFF1400` falls to −8,192 (cal `0x8E94`, −32°). That word
  follows the learned retard, and the retard limit is 9° (table `0xCA40`), so it cannot
  go below −2,304. Real knock therefore never latched HI DET.
- **With this tune, 3° of held retard below 3,000 rpm sets it.** `0xFFFF1400` is the
  below-3,000 rpm retard word `0xFFFF124E`, which is the running half-average, every
  102.4 ms, of the live retard. One knock event pulls about 1.2° and recovers at about
  5° per second, so one event moves the word about 0.6° at most. Reaching 3° takes
  several events inside a few tenths of a second: sustained knock, not a single ping.
- **3° is the table's own step.** On the pass where the latch sets, the task adds
  (A − B) to the retard word, so the 3° the knock control was holding becomes the
  table's 3° and the retard starts again from about zero, with its full 9° below that.
- **Knock above 3,000 rpm does not set it.** That retard goes to the other word
  (`0xFFFF1250`), which the latch does not read.
- **Fuel does not change under the latch.** The enrichment scaling curve `0xD247` is all
  128 (no change), and the truck drove on the latch from July to December with the
  Fuel Targets cells delivered as written.
- With a sensor fault the ECM also holds a fixed 5° of knock retard wherever its retard
  limit is not zero (base fuel schedule above about 16,400).
- So a sensor fault gives Main − 5° today and **Main − 8° in boost with this tune**.
- 8° is sized to the plan's worst charge temperature: about 56 °C past the proven range
  at 1° per 7 °C (`docs/skunkworks/adaptive-control-plan.md`, sections 2 and 4). In that
  state the ECM cannot hear one bank.
- The latch clears at engine stop and not before: the clear threshold is +32° and the
  word is never positive. The next start is on Main.
- A knock-sensor fault lights no lamp and is not in a generic code read; CANary's
  `tuning` capture reads the fault flags, the latch byte and `0xFFFF1400`.

## Frozen predictions

1. **A drive with no knock is identical to 20261228-2.** HI DET stays 0,
   `mem:ECM_KNOCK_HIGHDET_METRIC` stays above −768, and timing and delivered mixture by
   rpm and load match within the run-to-run spread. Any timing difference at matched rpm
   and load with HI DET = 0 falsifies the reading above.
2. **If the metric reaches −768**, HI DET reads 1 from the next read until the engine
   stops, and final timing at load X 112–128 reads 3° below what Main gives at the same
   rpm and load, less whatever retard is then in force. HI DET = 1 with the metric never
   at −768 and no sensor fault, or the metric at −768 with HI DET = 0, falsifies it.
3. **If a knock-sensor fault is ever flagged**, final timing in boost reads 8° below what
   Main gives at the same rpm and load, and 5° below it under X 88.

The two drives on 20261228-2 read the metric at 0 on all 4,442 reads, so prediction 1 is
the expected case. The capture reads the metric every 0.5 s and it recovers in a few
tenths of a second, so a latch can show with no −768 read beside it; the test of
prediction 2 is then the timing step, not the metric.

**Before flashing:** the knock intensity and threshold channels are not captured yet
(`docs/skunkworks/adaptive-control-plan.md`, S0). If the sensors read blower noise near
their thresholds, this latch would cost 3° of boost timing for the rest of a drive on
no real knock. One boosted drive with those channels answers that first.

## Not in this tune

- Knock above 3,000 rpm setting the latch: the firmware has no input for it.
- The enrichment the ECM applies under HI DET (curve `0xD247`, all 128 = no change).
- The retard limits (`0xCA40` and `0xCA49`, identical: 0 / 6 / 9°).
