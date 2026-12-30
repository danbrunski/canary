# ZS44A-Tuned-20261229-1: the High Det timing table sits below Main at high load

Built 2026-12-29 (local) from `ZS44A-Tuned-20261228-2`, the tune on the truck. Not
flashed. The file is in the UpRev "Tuned ROMs" folder; the build script and
`review.json` are in `~/canary-data/analysis-scripts/2026-12-29/build_rom_29_1.py` and
`~/canary-data/rom-candidates/20261229-1/`.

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
- 408 image bytes differ from 20261228-2: 400 table cells and the checksum words.
- Image sha256 `d86daf43…03ff`, file sha256 `25126ca7…3261`, fingerprint
  `2c3c805101efe9207fa29659` (not in `tune_revisions.yaml`; add it when it is flashed).

Checks: the same path reproduces UpRev's own `ZS44A-Tuned-20260920` from k106 byte for
byte; the checksum verifies; the container round-trips; an independent diff of the two
files finds no byte outside trim B and the checksum words.

## When the ECM uses this table

Read from the knock task `0x04A2E8` on 2026-12-29 (listing and decompile in
`~/ecu-re/out`; code, not a live test):

- **Only a knock-sensor circuit fault selects it on this calibration.** The HI DET latch
  (`0xFFFF283F` bit 6) sets on a sensor fault (`0xFFFF479D` bit 7) or when the
  accumulated-knock word `0xFFFF1400` falls to −8,192 (cal `0x8E94`, −32°). That word
  follows the learned retard, and the retard limit is 9° (table `0xCA40`), so it cannot
  go below −2,304. **Real knock therefore never latches HI DET here.**
- With a sensor fault the ECM also holds a fixed 5° of knock retard wherever its retard
  limit is not zero (base fuel schedule above about 16,400).
- So a sensor fault gives Main − 5° today and **Main − 8° in boost with this tune**.
- 8° is sized to the plan's worst charge temperature: about 56 °C past the proven range
  at 1° per 7 °C (`docs/skunkworks/adaptive-control-plan.md`, sections 2 and 4). In that
  state the ECM cannot hear one bank.
- On the pass where the latch sets, the task adds (A − B) to the retard word, so timing
  does not step; it settles to trim B − 5° over the next passes.
- The latch clears at engine stop. A knock-sensor fault lights no lamp and is not in a
  generic code read; CANary's `tuning` capture reads the fault flags.

## Frozen predictions

1. **A drive with healthy knock sensors is identical to 20261228-2.** HI DET stays 0,
   timing and delivered mixture by rpm and load match within the run-to-run spread, and
   knock retard is as before. Any timing difference at matched rpm and load with
   HI DET = 0 falsifies the reading above.
2. **If a knock-sensor fault is ever flagged**, final timing in boost reads 8° below what
   Main gives at the same rpm and load, and 5° below it under X 88.

Prediction 1 is the only one a normal drive can test. Nothing tests prediction 2 short
of a fault, or of unplugging a sensor, which nobody has asked for.

## Not in this tune

- **Making real knock select High Det.** It needs the latch threshold `0x8E94` moved
  inside the retard range (for example −768, three learned degrees). That is a change to
  knock control itself and is the operator's decision.
- The enrichment the ECM applies under HI DET (curve `0xD247`, all 128 = no change).
- The retard limits (`0xCA40` and `0xCA49`, identical: 0 / 6 / 9°).
