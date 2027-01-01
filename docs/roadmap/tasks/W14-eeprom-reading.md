# W14 — Read the ECM's EEPROM from CANary and the dashboard

Opened 2026-12-29 at the operator's request: "add a roadmap item to add eeprom reading to
canary and the dashboard". A, B, C1 and C2 are implemented and tested against a simulated ECM
(2026-12-29), and CANary has read the bench ECM through the page (D1). The truck is left (D2).

**Why.** The ECM's serial EEPROM holds what the flash backup does not: the VIN, the learned
throttle, pedal and idle values, the monitor counters, the total distance, a fault recording,
and probably the immobilizer data. A ROM backup without it is half a backup of the ECM. A copy
from before a flash also shows afterwards what the flash changed.

## What is known

Read on the bench ECM on 2026-12-29: 4,096 bytes over CAN in 2.9 s, twice, identical.

- The requests and the session:
  [`uprev-flash-procedure.md`](../../skunkworks/uprev-flash-procedure.md), "Service 0xA0".
- What each record means, and how sure that is:
  [`ecu-firmware-analysis.md`](../../ecu-firmware-analysis.md), "The EEPROM".
- The script that did it, and the bench dump: `~/canary-data/ecu-eeprom/`. Not in the
  repository, because the dump holds the VIN.

**Read only.** Next to the three read requests, the same service has four that write and five
that overwrite the whole chip. Writing the EEPROM is a non-volatile write, and no item here
does it. Restoring a copy would be a plan of its own.

## A. Reading

- [x] **A1. One module that can only read.** Its request builder knows the three reads
  (`82`, `92`, `93`) and has no way to express any other sub-function, so a write cannot be
  built by mistake. A test tries all 256 and gets a refusal for the other 253.
  `src/control/eeprom_read.py` (`EepromRead`);
  `tests/test_eeprom.py::test_only_the_three_reads_can_be_built`.
- [x] **A2. The recipe is data**: `rom_eeprom.yaml` in the platform's directory, with the
  session, the block request, the size and the record table with its confidence. A vehicle
  without one is told so.
  `data/platforms/nissan-xterra-n50/rom_eeprom.yaml`, read by `src/analysis/eeprom.py`, whose
  schema refuses any other request; `test_the_recipe_cannot_ask_for_anything_else`,
  `test_a_vehicle_without_a_recipe_is_told_so`.
- [x] **A3. A read job**: takes the ECM session as `rom_backup` does, reads the chip twice,
  keeps the copy only if both agree, hands the normal session back, and polling resumes.
  Refused while a capture, a flash or another tester has the ECM. It waits behind a short turn,
  such as a RAM table change (R31, 2026-12-31).
  `src/control/eeprom_job.py`, with the backup's own preconditions
  (`src/control/ecm_read_guard.py`); `test_two_reads_that_differ_keep_nothing`,
  `test_a_read_that_may_not_start_names_what_is_in_the_way`,
  `test_what_happens_during_a_read_ends_it`. Like the backup it needs the key on and the engine
  off.
- [x] **A4. Copies are kept** per vehicle under `/data/canary`, with when, which ECM and which
  calibration it ran. Never in the repository, and never in an export unless the operator asks:
  they hold the VIN and probably the immobilizer data.
  `daemon.eeprom_dir`, `control/eeprom/<vehicle>/`; `test_eeprom_copies_are_per_vehicle_state`,
  `test_nothing_but_the_download_tells_the_vin`. `scripts/prepare_image.sh` would have put the
  copies into an SD card image, and now deletes them there (`tests/test_prepare_image.py`).
- [x] **A5. HTTP and MCP**: start a read, list the copies, one copy decoded, two compared, and
  download. Docs, route and tool snapshots.
  `/control/ecu/eeprom…` and four MCP tools; `test_the_routes`,
  `test_the_mcp_tools_reach_these_routes`. The download is on HTTP only.

## B. On the dashboard

- [x] **B1. In the ROM Library, with "Back up ECU"; no page of its own.** "Read the EEPROM"
  takes about 7 s (two reads), and the ROM backup saves a copy with it.
  An "ECM EEPROM" panel under "Back up ECU" (`EepromPanel.tsx`). The daemon makes the backup's
  copy, once the image is kept and polling is back (`RomBackupJob.when_done`,
  `EepromJob.start_after_backup`), so a backup started over HTTP or MCP has one too, and a copy
  that fails costs no backup. The panel shows how it went. `test_a_rom_backup_saves_a_copy_too`,
  `EepromPanel.test.tsx`. On the bench ECM (2026-12-30) a full ROM backup took 9 min 46 s, its image
  was byte for byte the one flashed there, and the EEPROM copy after it passed its checks. That read
  was marked unverified: started 20 s after the daemon, it had stopped the polling that asks the
  ECM for its ID. A backup now waits up to a minute for the ID first: started 17 s after
  the daemon, it waited 45 s and the read came out verified.
- [x] **B2. The copy in plain words**: ignition cycles, distance, monitor counters, learned
  throttle, pedal and idle values, the fault recording. Each says whether it is confirmed or
  inferred; unknown records are shown as raw values, not left out.
  `EepromCopyView.tsx`. A counter is named only when the copy's check found the ECM's Mode 09
  number for it; the VIN and immobilizer records are only said to be there.
  `EepromPanel.test.tsx` ("shows a copy in words", "does not guess which counter is which");
  `e2e/phone.spec.ts` ("an open EEPROM copy fits the phone").
- [x] **B3. Compare two copies**, listing only the records that differ. This is the check after a
  ROM swap.
  `EepromCompare.tsx`, the two newest unless others are chosen; `EepromPanel.test.tsx`
  ("compares the two newest copies", "says when two copies are the same").
- [x] **B4. A flash warns when there is no copy** of this ECM's EEPROM, beside the warning about
  a missing ROM backup. It never refuses (operator's rule for backups).
  The daemon decides (`EepromJob.has_copy`): a copy with another vehicle's VIN does not count, and
  a vehicle whose EEPROM CANary can't read gets no warning. `GET /control/ecu/flash` has it as
  `eeprom_copy` and among `warnings`, a flash's record keeps it, and the page shows it above the
  confirmation (`tests/test_ecu_flash_routes.py`, `EcmTune.test.tsx`).

## C. Known answers

- [x] **C1.** Records 0x57-0x69 equal Mode 09 PID 08 read at the same visit (all 16 did on the
  bench), and the VIN equals Mode 09 PID 02.
  Asked after every read and kept with the copy as `pass`, `fail` or `not_asked`. The counters
  are looked for by value, because which record holds which is not known. Two counters may share
  a record: both catalysts' "could have run" is one, which the first read on hardware showed;
  `test_one_other_counter_fails_the_check`, `test_the_vin_check_says_which_way_it_went_and_no_vin`.
- [x] **C2.** The pairs stored twice agree: records 0-4 with 0x78-0x7C, 0x71 with 0x72.
  `test_a_record_that_disagrees_with_its_second_copy_is_named`; the bench ECM's copy passes
  (`test_the_bench_ecms_chip_reads_as_described`, on a machine that has it).
- [~] **C3. The distance unit.** 2,548 counts are a km. It was taken as 16 until CANary's first
  read of the bench ECM showed 45,943,536 km (2026-12-29); it is 288,500 km by the scale the
  program itself uses (`ecu-firmware-analysis.md`, "The EEPROM").
  **Left:** read the truck before and after a drive of known length.

## D. On hardware

- [x] **D1.** The bench ECM, through the page. Done 2026-12-29 on canary-0750: "Read the EEPROM"
  took 6 s, both reads agreed and all three checks passed. The first read had shown two mistakes
  of ours, both fixed: the distance scale (C3) and the rule that two counters need two records.
  A copy from before and one from after two whole-program flashes (factory ROM, then CANary's)
  are identical: a flash leaves the EEPROM alone.
- [x] **D2.** The truck: the first read, **saved before its ROM is replaced** (W12.E), and one
  after to compare. A read, so it needs no flash permission. The first is done (2026-12-30): two
  reads 71 s apart, identical, with the ROM backup. Its `monitor_counters` check fails for the four
  oxygen-sensor counters (W12.E1). **After the flash** (2027-01-01 22:36Z, two days of driving after
  the first copy): 31 changes: the learned throttle and idle values by 1-2 counts, the
  distance, the counters, two fault-recording pages, an immobilizer record (`0xFE`) and `0x6D` and
  `0x6E`, which are not identified. Driving and the flash cannot be told apart in those last three.
