# W11 — Tune in the ECM's RAM, flash once

The loop the operator asked for (2026-12-29): write fuel target, Fuel Comp, timing trim
tables and K to RAM, drive and record, park and analyze, update the tables with the
engine running, drive again, and repeat until the result is right. Then write that tune
to flash once. Design and reasoning:
[`adaptive-ecu-control.md`](../../skunkworks/adaptive-ecu-control.md), "First use".

**These are volatile writes.** They need no flash permission, and a restart loads the
flashed tune again. The final flash is W10's operation, with its own explicit
permission. **No unattended run may send anything to an ECM from this checklist.**

**Status (2026-12-29).** The planner, limits, writer and daemon job are built, with HTTP
routes and MCP tools (A, B, C1–C4). Nothing has been written to any ECM's RAM.

**Changed the same day: the ECM side moves to our own code,
[W12](W12-canary-program.md).** The operator wants the RAM write to be CANary's own
feature, not built on UpRev's service, and UpRev's program off the bench ECM. Sections A
to C carry over. D is replaced by W12's, and E and F follow W12 onto the truck.

## What makes it possible

The truck's UpRev program already contains a memory write on the K-line, service
`A1 02`, and already runs these tables from a 2 KB RAM copy of map slot 1 at
`0xFFFFB040`. So:

- The plain factory program has neither: it reads its tables from flash and refuses
  `A1`. W12 adds both to it in code of our own.

| Fact | Evidence |
|---|---|
| `A1 01` (read) and `A1 03` (identity) answer on the truck | Sniffed at UpRev's connects, 2026-11-11 to 12-27 |
| `A1 02` writes exactly the bytes sent and answers `E1` | The real program run in an interpreter; **not seen on hardware** |
| `A1` answers with the engine running | The program has no check against it; **not seen on hardware** |
| Clearing `0xFFFFB004` makes a restart load the flashed slot | The real start-up routine, same interpreter; **not seen on hardware** |
| 30 data bytes per request | UpRev's 36-byte upload blocks are the longest this ECM is known to take |

## Decisions (operator, 2026-12-29)

- **CANary may enforce the limits, not the ECM**, for changes the operator approves and
  makes parked. `A1` enforces nothing. Changes while moving would still need the ECM's
  own limits (G).
- **K may be changed in RAM too.** This replaces the design note's rule against it. K
  also scales the load the fuel and timing tables are looked up with, so less K is
  leaner and more advanced.
- **Step limits** in `data/platforms/nissan-xterra-n50/ram_tables.yaml`, each measured
  from the flashed cell. Proposed to the operator, not measured; change them there. Fuel
  targets 24 counts richer or 8 leaner (an 11.5 cell can reach 10.0 to 12.1); timing
  trims 2 counts of advance or 6 of retard; Fuel Comp 8 counts richer or 3 leaner
  (+6.3 % / −2.3 %). K +861 or −574 counts (+3 % / −2 % from 28,715) was added after that
  proposal.

## A. Which changes are allowed

- [x] **A1. The platform file and its schema.** `ram_tables.yaml` holds the window, the
  restart marker, the service, and the limits per table. It loads only against a ROM map
  of the same program: `fuel_targets` must land on the map selector's own pointer.
  `src/analysis/ram_tables.py`, `tests/test_ram_tables.py`.
- [x] **A2. The planner.** `plan_table_change` compares the flashed, live and wanted
  tables and returns the writes, or refuses and names the cell. The rev limiter, the
  engine torque map and unidentified bytes are refused. Limits are measured from the
  flashed cell, so small steps can't add up past them.
- [x] **A3. The winner becomes ROM Editor edits.** `flash_edits` returns them for
  `rom_editor.export_edits`, so what is flashed is what was driven. Tested through that
  export: the slot in the built image equals the RAM table byte for byte.

## B. Sending a change

- [x] **B1. The K-line link.** `KlineTableLink` in `src/control/ram_table_writer.py`
  writes only inside the table window, and clears the marker as its one other write.
- [x] **B2. The sequence.** Parked and at idle (or engine off) → identity → live table
  equals the one planned from → clear the marker and confirm it → write → read back all
  2 KB. A failure part-way puts the old table back and confirms it. If it can't, the
  outcome is `unknown`, and it tells the operator not to drive and to restart the ECM.
- [x] **B3. The fake ECM is held to the real program.** `tests/test_ram_table_firmware.py`
  runs the dispatcher and start-up routine out of the operator's image and compares.
  Skips where that image is absent.

## C. The daemon job

A change is always **an image from the ROM library**, not cells typed in here: the ROM
Editor builds it as it does for a flash, and its map slot goes to RAM. The winner is then
already the file to flash. An image that also changes something outside the map slots (an
injector constant, the torque cap) is refused, because it would be driven without that
change.

- [x] **C1. The K-line.** The conversation runs as a function of the K-line collector,
  which owns the port (`KLINE_ACTIONS`, kind `ram_tables`). It takes the ECM session, so
  CAN polling stands aside, and it is refused during a flash, a repair, a ROM backup or
  passive mode, and while another tester is on the line.
- [x] **C2. The job.** `src/control/ram_table_job.py`: read, preview, send the previewed
  change (confirmed by its target id), go back to the flashed table. The flashed table is
  read from the ECM, not taken from the flash history.
- [x] **C3. HTTP routes, MCP tools and docs.** `/control/ecu/ram-tables`;
  `get_`/`preview_`/`read_`/`set_ram_tables`.
- [~] **C4. Each session records the tune it ran.** Every read and change appends the
  table id, the image and the whole table to `ram_tables.jsonl` in the live session. The
  newest row at or before a moment says what ran then, and `null` is not known. A session
  that begins with a table already running starts with a `running` row, and an ECM restart
  is recorded from the moment the ECM went silent (W12.C4).
  Owed: analysis that uses the file. Until then a RAM tune is still credited to the
  flashed one. K matters most here: the fuel analyses take K from the tune's record.
- [x] **C5. After an engine restart, say so.** Done for CANary's own ROM as W12.C4, where
  the operator also decided that the approved change is loaded again by itself. An ECM with
  UpRev's patch is not asked: reading it stops polling for about 15 s. There the state goes
  back to not known, and a change sent without a new read is refused (`table_moved`).
- [~] **C6. A Tuning page panel.** Engine Tuning ▸ **RAM Tables** (`RamTablesPage.tsx`,
  2026-12-29): the cells that differ from flash with their rpm and load, a preview of a ROM
  Library image, load, go back to the flashed tables, and stop reloading after a restart. Only
  images of the program the ECM reports are listed. What was previewed is what is sent
  (`confirm_target_id`), and a preview is dropped once the ECM runs something else. Tested in
  a browser at laptop and phone widths against the bench ECM's own answers.
  **Owed:** used on the bench ECM through the page.

## D. The bench ECM

**Superseded by W12 section D.** The bench ECM keeps the factory program until it gets
ours. The list below is what W12.D3 runs.

- [ ] **D1.** A write of the bytes already there answers `E1`, and the 2 KB is unchanged.
- [ ] **D2.** A one-cell change reads back, and nothing else in the 2 KB moved.
- [ ] **D3.** A full 256-cell change, timed.
- [ ] **D4.** A key cycle, a quick key blip and an ECM reset each end on the flashed table.
- [ ] **D5.** The K-line pulled mid-change ends `restored` or `unknown`, never `applied`.
- [ ] **D6.** CAN polling at the drive's usual rate runs beside it, or the pause is measured.

## E. The truck

- [ ] **E1.** Key on, engine off: read the live table; it equals the flashed slot.
- [ ] **E2.** Key on, engine off: D1, D2 and a key cycle.
- [ ] **E3.** Engine idling: read, then a one-cell change in a cell idle doesn't use.
- [ ] **E4.** The first real loop: change, drive, analyze, change, drive. Go back to the
  flashed table now and then: delivery has moved about 14 % between drives on its own.

## F. Closing the loop

- [ ] **F1. Analysis per tune id** (needs C4), not per flash.
- [ ] **F2. Flash the winner** through W10, then check that the flashed slot equals the
  RAM table that won, byte for byte. Confirm with one drive: a flash clears the learned
  trims.

## G. A receiver of our own

Now [W12](W12-canary-program.md).
