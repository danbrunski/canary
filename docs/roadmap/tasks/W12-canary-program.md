# W12 — CANary's own ROM, with RAM tuning tables

The operator's plan (2026-12-29): the RAM write is CANary's own feature, so it gets
CANary's own code. Build a ROM from the **bench ECM's factory program**, starting with
the tuning the truck runs now. Add our RAM-table receiver. Prove it on the bench ECM.
Then flash it to the truck, replacing the UpRev ROM. This replaces section D of
[W11](W11-ram-table-tuning.md) and its use of UpRev's `A1 02`.

**Every flash here is W10's operation with its own explicit permission**, engine off and
stationary. No unattended run may flash or write anything to an ECM from this checklist.

**Status (2026-12-29).** The base image is built and checked offline (A). It has no
receiver yet and has not been on any ECM.

## Decisions (operator, 2026-12-29)

- **UpRev's program does not go on the bench ECM again.** It did once, as a test of the
  round trip.
- **Nothing of UpRev's is reused**: no code, service number, message layout, RAM address,
  restart marker or hook location. Only the tuning values carry over. UpRev's patch has
  already been read, so this is not a strict clean-room job; the design starts from
  Nissan's code and our own requirements.
- **No 180 km/h fuel cut.** The truck does not have it today.
- **The bench proves it before the truck gets it.**

## What the comparison found

A read of the truck's ECM (2026-09-20) against the bench ECM's factory read. The truck's
boot blocks and program are the same bytes in the current tune, `ZS44A-20261228-2`.

| Area | Result |
|---|---|
| Boot blocks, `0x000000`–`0x007FFF` | Identical |
| Program, `0x020000`–`0x0DE153` | 778,580 bytes, 135 differ |
| of those, table pointers | 29 words, each moved from a flash table to UpRev's RAM copy |
| of those, hooks into UpRev's code | 3 words: `0x028EF8`, `0x030934`, `0x0DA910` |
| of those, small edits | 4 places, below |
| UpRev's own code | `0x0DE170`–`0x0DE47F`; blank in the factory program |
| Calibration, `0x008000`–`0x01FFFF` | 1,730 bytes differ from the current tune |

**Nissan's unpatched `1ZS44A` settles whose they are.** The operator has it as
`ZS44A Back To Stock.OsirisROM` (used for comparison only). Its boot blocks and program are
the bench ECM's byte for byte, so all 135 bytes are UpRev's. It has the manual gearbox
byte and the 180 km/h cut, and UpRev's base ROM differs from it in the calibration sector
only by the checksums. The truck's own original, `ZS04C`, exists only in UpRev's
encrypted backups and is not needed.

The four small edits:

| Where | Factory | Truck | Effect of going back to the factory code |
|---|---|---|---|
| `0x0D28B8`, `0x0D296C` | CAN unlock levels `81`/`82` | `83`/`84` | Unlocks like a stock ECM. `W10` handles both |
| `0x03439E`, `0x0343A6` | K-line level `1`/`2` | `3`/`4` | The same, on the K-line |
| `0x04F6F2` | Fuel cut at 180 km/h | Always "no cut" | Kept off by calibration byte `0x8D4B` = 255 |

**The bench calibration is an automatic's.** `0x8ADE` is `0x1C` there and `0x80` on the
truck, where bit 7 means a manual gearbox (inferred), and the CAN receive slots differ
too. An automatic's calibration in this truck would wait for a transmission control unit
that isn't there, which this program treats as a torque cap in every gear. So the
**whole calibration sector** comes from the truck, not only the tuning tables. It is
settings, not code: one Nissan program serves both gearboxes.

## A. The base image

- [x] **A1. The recipe**, `data/platforms/nissan-xterra-n50/canary_program.yaml`: hashes of
  the factory boot blocks and program, the calibration range, what the calibration must
  contain, the deliberate edits, and every factory address of each slot table.
- [x] **A2. The builder**, `src/analysis/canary_program.py`, run with
  `tools/build_canary_program.py`. It refuses another factory program, an automatic's
  calibration, a bad checksum, and a tuned image with a moved table pointer that the
  recipe doesn't list. `tests/test_canary_program.py`.
- [x] **A3. Checked against the real images.** From the bench read and
  `ZS44A-20261228-2`: `498fdaff7571…`. The program and slot sector are the factory's byte
  for byte. All 29 table reads return what the truck reads today. Outside the tables the
  calibration differs from the truck's in `0x8D4B` and the two checksums. The factory
  speed-cut routine, run in the interpreter, cuts at 180 km/h on the bench ROM (the known
  answer), and never below 510 km/h on ours. Against `ZS44A.OsirisROM`, the ROM the
  tuning started from, every calibration byte that differs belongs to a named table, the
  speed-cut edit or a checksum, so nothing unexplained came along. Against Nissan's own
  `1ZS44A` the same holds for the whole image. Both are tests.
- [x] **A4. Our own calibration id: `1ZS44ACAN01`** (operator, 2026-12-29), in both stored
  copies. The truck's ROM map no longer claims the image, so its slot edits are refused.
  A scan tool shows the id. The base image is now `0b85d5c3ddfb…`.
- [ ] **A5. A ROM map for that id**, with each table at its factory address, before the ROM
  Editor or W10 may handle the image.

## B. The receiver

Read from the factory program; none of it is tried. Requirements are in
[`adaptive-ecu-control.md`](../../skunkworks/adaptive-ecu-control.md), "First use".

- [ ] **B1. The service.** CAN. The factory service table (`0x024F84`, 24 entries of 24
  bytes) has one entry with no handler, entry 1, which no service maps to. Service `0xBA`,
  in the range the UDS standard leaves to suppliers, is unmapped at `0x02523E`. One entry
  and one map byte add a service, with no table moved. A handler gets the bytes after the
  service id in `r4` and their count in `r5`; the refusal routine is `0x0CF9EA`. Still to
  read: the session mask, the positive reply, and what else uses the table.
- [x] **B2. The RAM: `0xFFFFA800`.** Read on the running bench ECM, factory program, key on
  (2026-12-29, nine passes in 17 s over `0xFFFFA700`–`0xFFFFBFFF`, no write sent):

  | Range | What is there |
  |---|---|
  | up to `0xFFFFA717` | The factory program's own variables |
  | `0xFFFFA718`–`0xFFFFAFFF` | Power-up noise, unchanged, no word that looks like a pointer: never written |
  | `0xFFFFB000`–`0xFFFFB83F` | UpRev's slot copy and its marker, left by the round trip earlier that day. The factory program has not written there since |
  | `0xFFFFBC7C`–`0xFFFFBFFF` | A stack: 507 bytes changed, the rest holds return addresses |

  So the tables go at `0xFFFFA800`, 1 KB, over 4 KB below the deepest trace of the stack.
  RAM also outlived the ECM's resets, so a table left there would too: B3 copies on every
  start. Not covered: the bench has no engine, and a running one may use more stack. Read
  the same range on the truck at speed before E2.
- [ ] **B3. Start-up copy.** Copy the tables from their factory addresses to RAM on
  **every** start, after the factory RAM clear (`0x028E30`) and before the first table
  read. With no marker to skip it, any restart returns to the flashed tune.
- [ ] **B4. The moved pointers**: fuel targets, both timing trims, Fuel Comp and K, 11
  words. The other tables stay in flash.
- [ ] **B5. Limits in the ECM.** Refuse unless road speed is zero and the engine is off or
  at idle. Hold each cell to a range around its flashed value. Take a change whole or not
  at all. Keep an accepted table when CANary goes quiet.
- [ ] **B6. Version and state.** One read gives the receiver's version, the table's
  checksum, and whether it is the flashed one.
- [ ] **B7. Tests in the interpreter**, on the built image: each refusal, a whole change,
  a change that stops halfway, and a restart. Our source goes in Git; built images don't.

## C. CANary's side

- [ ] **C1.** A link for the new service beside W11's `KlineTableLink`. The limits,
  preview, read-back, undo, job, routes and records from W11 stay.
- [ ] **C2.** The planner takes tables at their factory addresses. The winner is then a
  calibration edit, so flashing it erases sector 8 alone instead of 8 and 15.
- [ ] **C3.** Retire `A1 02` once the truck runs this ROM. Until then nothing new is
  built on it.

## D. The bench ECM

Needs the operator's permission for each flash.

- [x] **D1.** Read the candidate RAM on the factory program (B2). No flash needed.
- [ ] **D2.** Flash our ROM. It answers on CAN and K-line, no new trouble codes beyond
  those of a manual calibration on a bare bench, and the calibration reads back.
- [ ] **D3.** W11's list: a write of the same bytes, one cell, a whole table timed, a key
  cycle, a quick key blip and a reset, the cable pulled halfway.
- [ ] **D4.** Every refusal in B5, with simulated speed and rpm if the bench can make them.
- [ ] **D5.** Polling at the drive's rate beside it loses nothing.
- [ ] **D6.** A calibration flash leaves the receiver working, and the factory ROM goes
  back byte for byte.

The bench has no engine, so it can't show fueling, timing or knock. The first start on
the truck is the first real test of the whole program.

## E. The truck

- [ ] **E1.** The way back first: the current UpRev image, stored and verified.
- [ ] **E2.** Flash, six sectors. Expect the learned trims to be cleared.
- [ ] **E3.** Key on, engine off: tables, identity, trouble codes. Then idle, then a short
  drive without boost, then a normal one, against the last drives on `20261228-2`.
- [ ] **E4.** What is lost: UpRev's own software, its map switching, and its K-line data
  service. Check that no CANary capture still needs any of them.
- [ ] **E5. The UpRev license, before E2.** UpRev says flashing its Back To Stock file
  clears the license. Whether replacing its program with ours does the same, and whether
  flashing the stored image back (E1) restores a licensed ECM, is unknown. The operator
  decides with that in view.
