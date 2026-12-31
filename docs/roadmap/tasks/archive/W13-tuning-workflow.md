# W13 — One tuning workflow: edit, simulate, try, keep

> Archived 2026-12-31: every item is done.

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

- [x] **A1. "On this ECM"**, on the ROM Editor's start screen and in its fourth view: the flashed
  tune and the temporary one by name, with Edit, Keep, Drop. When the ECM's ROM is not in the
  library, the way to read it (W08.7's backup) is right there.
  Done (`EcmTune.tsx`). `GET /control/ecu/ram-tables` now names the flashed image, and a ROM
  read out of the ECM counts as knowing it: before, only flash records did. Tables that were
  flashed stop counting as temporary.
- [x] **A2. The fourth view, "Try on the ECM"**: the pending edits (or the image as it is) are
  checked against what the ECM runs, shown cell by cell, and loaded. The user never exports or
  picks a file for this.
  Done (`TryView.tsx`). Pending edits are stored as a named tune first, so what the ECM runs
  can always be named and kept. Once it runs, the editor goes on from it with nothing pending.
- [x] **A3. Keep it: flash.** Names the tune, shows W10's live conditions, asks once, shows
  progress and the result. Only what the ECM is running as a temporary tune can be kept, so
  what is flashed is what was driven. A flash that stops part-way says what to do.
  Done (`FlashTune.tsx`), tested against made-up answers only. The operator types the ECM's
  calibration ID, which the daemon compares with what the ECM reports. Whatever
  `GET /control/ecu/flash` would refuse is listed and turns the button off. A flash that did not
  finish blocks everything else and offers to finish it (`repair`), which has never been run on
  hardware.
- [x] **A4. The RAM Tables and Flash pages go.**

## B. From UpRev to CANary's ROM

- [x] **B1. Make a CANary ROM with this tune's tables**: a button on an UpRev-format tune. The
  builder is W12.A2's; the result goes into the ROM library and opens in the editor. The
  program part comes from an image in the library: a read of an ECM that was never tuned, or
  any CANary ROM (its receiver is taken out and the program is checked against the recorded
  hash). Without one the page says what to add. **No ROM ships with CANary**: the program is
  Nissan's, and the repository never holds ROM bytes.
  Done: `POST /control/rom/library/{sha}/canary-rom` (`src/control/canary_rom.py`). On the
  operator's own images, the program taken back out of our ROM equals the bench ECM's byte for
  byte, and a ROM built from it is identical to one built from the bench read.
- [x] **B2. Flash it** from the same page (`whole_image`), saying that it replaces UpRev's
  program and which stored image is the way back.
- [x] **B3.** A tune in the factory format (an ECM that was never patched) as the starting
  point. Done 2026-12-31, same button. Its tables are taken from the calibration, where Nissan's
  program reads them, and its own program is used, so the library needs no other image. Not
  flashed.
  - Known answer, on Nissan's own `1ZS44A` (`ZS44A Back To Stock`): every table reads back equal.
    In the interpreter, the ECM's start-up fills RAM with those values, and Nissan's timing lookup
    gives the same at all 256 cells with a warm engine, both tables
    (`test_a_rom_made_from_nissans_own_runs_nissans_tables`).
  - **One thing is not kept.** Nissan's program has a second Timing Main table, `0x9739`, for
    coolant at or below 56 °C, blended into `0x9839` up to 60 °C. Our receiver has one table for
    both, and gets the warm one. In Nissan's ROM 9 cells differ (2,000 and 2,400 rpm, load 88 to
    120): cold timing there is 2 to 4 counts lower. The page says so on the ROM it made, on tunes
    edited from it, and when it is made again. UpRev's base ROM has one table too, but filled from
    the cold one.
  - The 180 km/h cut is taken out here too, as in every CANary ROM.
  - **The ROM Editor shows and edits the tables such an image really uses**, where Nissan's program
    reads them, the cold timing table included. It used to offer Map 1, which is blank there. The
    simulator refuses it (`sim_other_program`) and says to make the CANary ROM, which can be simulated.
  - Refused by name: another program (`not_the_factory_program`), and values in Map 1 of a factory
    image (`edits_not_read`). The button answers `no_rom_map` for the bench ECM's `1ZS02C`, which no
    map here names. `wrong_calibration` is the builder's own check for an automatic's settings
    under the right id.
  - **A build takes the boot blocks and the program from the donor image, and nothing else.** Both
    are checked by hash. The bytes above the program used to come along unchecked: a factory image
    with a Map 1 edit in the library changed the next ROM built from the truck's tune. They are now
    written from the recipe, and a CANary ROM made that way comes out clean when made again
    (`test_an_edited_factory_rom_in_the_library_changes_no_other_build`,
    `test_a_canary_rom_with_leftovers_comes_out_clean`).
  - A patched tune is refused when a table pointer still names flash (`table_not_from_slot`) or Map 1
    is empty (`blank_slot`): the slot is then not what that engine runs.
  - From an UpRev tune nothing changed: the ROM proven on the bench ECM, `bc186b9efe25…`, comes out
    byte for byte (a test), and so does every other UpRev-format tune found on the laptop
    (22 different results, counted by the independent check).

## C. The simulator

- [x] **C1. Any tune can be simulated**, flashed or not (operator). It used to refuse a base
  that `tune_revisions.yaml` does not list. The flash record only decided which engine the tune
  ran on: with none, the engine in the vehicle now is taken and `caveats` says so
  (`src/analysis/rom_sim_base.py`). Known answer (`tests/test_rom_sim_base.py`): an unflashed
  export with a further edit gives the base fuel schedule and target phi of the recorded base
  with both edits, and the same pulse in open loop. In closed loop the pulse is relative to the
  tune the trims were learned on, so there the two runs ask different questions. Recorded bases:
  previews and results of two real tunes, five edit sets each, byte-identical before and after.
- [x] **C2. CANary's ROM can be simulated.** It was refused (`sim_other_program`): the
  simulator reads the tables where UpRev's program keeps them. The two programs run the same
  Nissan code on the same tables (W12.A3), so the same tables must give the same answer. Known
  answer: the truck's tune and the CANary ROM built from it, with the same edit, give
  identical numbers. Done: after `factory_program` accepts the program, the simulator runs a copy
  in memory with the tables where it reads them (`provenance.simulated_as`). Every number is
  equal for six edit sets, on made-up images and on the truck's tune with the ROM built from it.
  The bytes that still differ are read by no modeled node (tested). A program that does not
  check is still `sim_other_program`.
- [x] **C3. The Simulate form for a temporary tune.** Loading a tune into RAM keeps the learned
  trims. The form's "Same learned state on both" is that case, and now says so.
- [x] **C4. Injector table edits are simulated.** They were refused with `reach_contradicted`. The
  check was right and the reach was wrong: it was read from the application model's outputs, and
  the pulse chain feeds none of them, so an edit there read as reaching nothing. The reach now
  also follows the end of that chain (`paired_steady.PULSE_CHAIN_NODE`), in the result and in the
  preview, which used to say "the edit reaches no output". The check is unchanged.
  Done 2026-12-29, on the truck's tune: scaler 4,519 to 4,745 (x1.0500) gives pulses of 4.36,
  5.25 and 6.12 ms as 4.53, 5.46 and 6.37, x1.048 to x1.050 before dead time (within a count or
  two); in closed loop the pulse holds and the trim goes to -4.7 to -4.8 % (-4.76 % exactly). Dead
  time +5 counts adds 0.05 ms to each. Base fuel schedule and target phi do not move. Six
  other edit sets give byte-identical previews and results before and after. An altered run is
  still refused (`tests/test_rom_sim_injector_and_air_edits.py`).

## D. On hardware

- [x] **D1.** Edit, try, change, try again and drop on the bench ECM, through the page
  (2026-12-29, `039b414d`). Each change was on the page about 1 s after "Load it", and the ECM
  ended on its flashed tables with nothing approved. Keep was opened, not pressed. Making a
  CANary ROM from `ZS44A-20261228-2` took 1 s on the Pi and gave the same file as the laptop.
  The bench profile has no simulator, so simulating that ROM was checked on the laptop with
  the truck's profile: 5.7 s for 224 points.
- [x] **D2. Keep, on the bench ECM** (2026-12-29, with the operator's permission for the bench ECM
  that night). On the page: one cam cell, two MAF curve cells and the injector flow edited, tried,
  one changed and tried again. The page was then opened afresh, as after a drive: it showed the
  temporary tune, "Keep it: flash…" named the way back, and 13.3 s after "Flash it" it said
  "Flashed and checked". Only sector 8 was written. The ECM started on the tune, and there was
  nothing left to reload.
