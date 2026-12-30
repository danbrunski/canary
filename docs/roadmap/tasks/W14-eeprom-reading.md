# W14 — Read the ECM's EEPROM from CANary and the dashboard

Opened 2026-12-29 at the operator's request: "add a roadmap item to add eeprom reading to
canary and the dashboard". Nothing here is implemented.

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

- [ ] **A1. One module that can only read.** Its request builder knows the three reads
  (`82`, `92`, `93`) and has no way to express any other sub-function, so a write cannot be
  built by mistake. A test tries all 256 and gets a refusal for the other 253.
- [ ] **A2. The recipe is data**: `rom_eeprom.yaml` in the platform's directory, with the
  session, the block request, the size and the record table with its confidence. A vehicle
  without one is told so.
- [ ] **A3. A read job**: takes the ECM session as `rom_backup` does, reads the chip twice,
  keeps the copy only if both agree, hands the normal session back, and polling resumes.
  Refused while a capture, a flash or another tester has the ECM. Moves to R31's link when
  that exists.
- [ ] **A4. Copies are kept** per vehicle under `/data/canary`, with when, which ECM and which
  calibration it ran. Never in the repository, and never in an export unless the operator asks:
  they hold the VIN and probably the immobilizer data.
- [ ] **A5. HTTP and MCP**: start a read, list the copies, one copy decoded, two compared, and
  download. Docs, route and tool snapshots.

## B. On the dashboard

- [ ] **B1. In the ROM Library, with "Back up ECU"; no page of its own.** "Read the EEPROM"
  takes about 3 s, and the ROM backup saves a copy with it.
- [ ] **B2. The copy in plain words**: ignition cycles, distance, monitor counters, learned
  throttle, pedal and idle values, the fault recording. Each says whether it is confirmed or
  inferred; unknown records are shown as raw values, not left out.
- [ ] **B3. Compare two copies**, listing only the records that differ. This is the check after a
  ROM swap.
- [ ] **B4. A flash warns when there is no copy** of this ECM's EEPROM, beside the warning about
  a missing ROM backup. It never refuses (operator's rule for backups).

## C. Known answers

- [ ] **C1.** Records 0x57-0x69 equal Mode 09 PID 08 read at the same visit (all 16 did on the
  bench), and the VIN equals Mode 09 PID 02.
- [ ] **C2.** The pairs stored twice agree: records 0-4 with 0x78-0x7C, 0x71 with 0x72.
- [ ] **C3. The distance unit.** Records 0x53/0x54 are taken as km × 16, which nothing has
  confirmed. Read the truck before and after a drive of known length.

## D. On hardware

- [ ] **D1.** The bench ECM, through the page.
- [ ] **D2.** The truck: the first read, **saved before its ROM is replaced** (W12.E), and one
  after to compare. A read, so it needs no flash permission.
