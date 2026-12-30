# W13 — One tuning workflow: edit, simulate, try, keep

Opened 2026-12-29. The operator's words, in order:

- "The intent is that the RAM tables are something like a temporary tune, and if the user is
  happy with it, they can then proceed to flash that to prom. The workflow should make it
  clear what the user is doing, but not have redundant pages which would get confusing."
- "it should all tie into the simulator seamlessly so the user can simulate changes in the ram
  editor if they want, upload the ram table, then commit it to prom"
- "there should be a workflow to allow them to download the current rom if they don't have any
  stored yet"
- "the ram editor process is intended for a canary rom. If the user already has an uprev rom,
  they need to be provided some stock canary rom. But there should be a process for copying
  their tuning tables into the canary rom as a starting point"
- "the simulator should not reject tunes that were not flashed"

It replaces W11.C6's separate RAM Tables page and the empty Flash page.

## The workflow

One place, the **ROM Editor**. No RAM Tables page and no Flash page.

| Step | What the user does | What it touches |
|---|---|---|
| 0. Start | Sees what this ECM runs. Reads its ROM if none is stored. On another program, makes a CANary ROM with their own tables and flashes it once | Reading: nothing. The one flash: the ECM's flash |
| 1. Edit | Changes cells in a tune | Nothing |
| 2. Simulate | Optional. Any tune, flashed or not | Nothing |
| 3. Try | Loads it as a **temporary tune**, drives, comes back, changes it, tries again | The ECM's RAM; gone when the ECM restarts, reloaded by CANary while parked (W12.C4) |
| 4. Keep or drop | **Keep:** flash the tune that is running. **Drop:** back to the flashed tune | Keep: the ECM's flash, with W10's checks and the operator's confirmation. Drop: RAM |

Words used on the page: *flashed tune*, *temporary tune*, *try*, *keep*, *drop*. Not "RAM
tables", "PROM" or "live id".

## A. The page

- [ ] **A1. "On this ECM"**, on the ROM Editor's start screen and in its fourth view: the flashed
  tune and the temporary one by name, with Edit, Keep, Drop. When the ECM's ROM is not in the
  library, the way to read it (W08.7's backup) is right there.
- [ ] **A2. The fourth view, "Try on the ECM"**: the pending edits (or the image as it is) are
  checked against what the ECM runs, shown cell by cell, and loaded. The user never exports or
  picks a file for this.
- [ ] **A3. Keep it: flash.** Names the tune, shows W10's live conditions, asks once, shows
  progress and the result. Only what the ECM is running as a temporary tune can be kept, so
  what is flashed is what was driven. A flash that stops part-way says what to do.
- [ ] **A4. The RAM Tables and Flash pages go.**

## B. From UpRev to CANary's ROM

- [ ] **B1. Make a CANary ROM with this tune's tables**: a button on an UpRev-format tune. The
  builder is W12.A2's; the result goes into the ROM library and opens in the editor. The
  program part comes from an image in the library: a read of an ECM that was never tuned, or
  any CANary ROM (its receiver is taken out and the program is checked against the recorded
  hash). Without one the page says what to add. **No ROM ships with CANary**: the program is
  Nissan's, and the repository never holds ROM bytes.
- [ ] **B2. Flash it** from the same page (`whole_image`), saying that it replaces UpRev's
  program and which stored image is the way back.
- [ ] **B3.** A tune in the factory format (an ECM that was never patched) as the starting
  point. `build_image` refuses it today: it expects UpRev's map slot.

## C. The simulator

- [ ] **C1. Any tune can be simulated**, flashed or not (operator). Today
  `rom_editor.sim_base` and `_recorded` refuse a base that `tune_revisions.yaml` does not list.
- [ ] **C2. CANary's ROM can be simulated.** Today it is refused (`sim_other_program`): the
  simulator reads the tables where UpRev's program keeps them. The two programs run the same
  Nissan code on the same tables (W12.A3), so the same tables must give the same answer. Known
  answer: the truck's tune and the CANary ROM built from it, with the same edit, give
  identical numbers.

## D. On hardware

- [ ] **D1.** Edit, try, change, try again and drop on the bench ECM, through the page.
- [ ] **D2.** Keep, on the bench ECM. **A flash: needs the operator's explicit yes.**
