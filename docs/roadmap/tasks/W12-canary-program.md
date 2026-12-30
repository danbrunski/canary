# W12 — CANary's own ROM, with RAM tuning tables

The operator's plan (2026-12-29): the RAM write is CANary's own feature, so it gets
CANary's own code. Build a ROM from the **bench ECM's factory program**, starting with
the tuning the truck runs now. Add our RAM-table receiver. Prove it on the bench ECM.
Then flash it to the truck, replacing the UpRev ROM. This replaces section D of
[W11](W11-ram-table-tuning.md) and its use of UpRev's `A1 02`.

**Every flash here is W10's operation with its own explicit permission**, engine off and
stationary. No unattended run may flash or write anything to an ECM from this checklist.

**Status (2026-12-29).** The ROM with the receiver runs on the bench ECM, and RAM changes
work there (D2–D5). CANary has its own link to it, which works there too (C1). It has
not been on the truck.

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
  Service `0x21` reports it whole; Mode 09 shows only `1ZS44A`. The base image is now `0b85d5c3ddfb…`.
- [x] **A5. A ROM map for that id.** Worked out from the truck's map and the recipe
  (`canary_rom_map`), so there is no second map file to drift; the ROM library offers it
  beside the truck's. Each table is at its factory address, and only the copy the receiver
  loads is listed. Every table reads the same bytes from our image as the truck's map reads
  from the truck's.

  **The way back needed it.** The flasher picks its map by the id the module reports, and
  knew two layouts, stock and UpRev's. It would have refused our ROM going on, and the
  factory ROM going back. `canary` is now a third (`canary_pointer` in both maps), flashed
  like a stock one: a calibration flash writes sector 8 alone. In
  `tests/test_flash_conversion_roundtrip.py` the production flash job puts our ROM on a
  model of the bench ECM holding its real bytes and takes it off again, byte for byte. Boot
  and UpRev's slot sector are never written.

## B. The receiver

Written and tested in the interpreter, then on the bench ECM (D2–D5, 2026-12-29). Source,
protocol and rules: [`firmware/ecm-ram-tables`](../../../firmware/ecm-ram-tables/README.md).
Addresses and what each word must hold before it is changed: `receiver:` in
`canary_program.yaml`. Requirements are in
[`adaptive-ecu-control.md`](../../skunkworks/adaptive-ecu-control.md), "First use".

- [x] **B1. The service: `0xBA` on CAN.** The factory service table (`0x024F84`, 24 entries
  of 24 bytes) has one entry with no handler, entry 1, which no service maps to. Filling it
  and one map byte (`0x02523E`) adds the service, with no table moved. How the program
  calls a handler, read from its dispatcher (`0x0CF9FC`) and its own handlers:

  | Item | What it is |
  |---|---|
  | Entry | Byte 0 the positive reply id; halfword at +4 the sessions it is offered in; +12 the handler |
  | Sessions | Checked against `0xFFFFA570`. Ours uses `0x4100`, as services `0x14` and `0x23` do. Outside them the ECM answers `7F BA 80` |
  | Handler call | `r4` the bytes after the service id, `r5` their count; the reply goes in the same place |
  | Reply | `0x0D014C(channel, length)`; to refuse, `0x0CF9EA(channel, code)` first, then length 0 |
  | Channel | The byte at `0xFFFFA358` |

  The dispatcher is the 8th of 9 routines in the **1 ms task table** (`0x021834`), so an
  answer has to be short: see B7.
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
- [x] **B3. Start-up copy.** The word at `0x028EFC` names a routine start-up calls once,
  after the RAM clear and with interrupts masked. It now names ours, which fills the tables
  and then calls the factory routine. It runs on **every** start with no marker to skip it,
  so any restart returns to the flashed tune. None of the 45 routines that run before it
  reads a moved table (their calls were followed statically).

  **The main loop can also re-initialize without restarting**: `0x028E22`, state 1 of the
  table at `0x022668`, picked by the word at `0xFFFF84A8`. It runs only after start-up has
  filled the tables, and the RAM it clears ends at `0xFFFF9828`, so they stay valid. It
  does not pass the hook, so an accepted change **stays** through it. When the ECM does
  this is not known. A change does stay through a short key-off (D3), whether by this
  path or because the ECM simply keeps running. `BA 01` shows it either way: the count of
  changes since start is not zero.
- [x] **B4. The moved pointers**: fuel targets, both timing trims, Fuel Comp and K, 11
  words, each checked to name a factory copy of its table before it is moved. The other
  tables stay in flash.
- [x] **B5. Limits in the ECM.** They are written from `ram_tables.yaml`, the file CANary's
  own planner enforces, so the two cannot differ; a test tries the values around every
  edge on both. A cell is checked when it arrives, against the flashed one. A set goes
  live whole, only with zero road speed and at most 1,200 rpm. An accepted table stays
  when CANary goes quiet.
- [x] **B6. Version and state.** `BA 01` gives the version, whether a change is staged,
  whether the vehicle counts as parked, how many sets were accepted since start, and the
  sums of the running and staged tables.
- [x] **B7. Tests in the interpreter**: `tests/test_ecm_receiver.py`, on the compiled code.
  Each refusal, a whole change, one that stops halfway, a restart, and random requests
  that must write nowhere but its own RAM. With the operator's ROMs present, requests also
  go through Nissan's own dispatcher, and the factory image is first shown to refuse the
  service. **The interpreter has no clock, interrupts or peripherals.** The first version
  passed every test and took 111,000 instructions to accept a change, more than the 1 ms
  task has. Requests now take 3,700 to 9,100, against 2,530 for Nissan's own 63-byte
  memory read, and a test holds them under 10,000. Measured on the ECM: D5.
- [ ] **B8. A stronger sum, with the next flash.** Multiplying carries a change upward
  only, so a change in a word's first byte reaches just the top 8 bits of the sum. One
  changed cell always shows. Two in such columns can cancel, about 1 time in 256. Every
  staged message is also acknowledged, so nothing is lost silently today. Folding the high
  half into the low half at each word fixes it. Changes the protocol: version 2.

## C. CANary's side

- [x] **C1. CANary's own link** (2026-12-29). The routes, tools,
  preview, limits and records from W11 serve both programs; the calibration id the ECM
  reports picks one. `src/control/ram_table_receiver.py` stages a change over CAN, checks
  the ECM's sum, makes it live in one request and reads the RAM back.
  - Before anything is sent it reads the ROM's own list of tables (`0x0DE800`), so an ECM
    whose receiver keeps a table elsewhere is refused. The limits may differ: each side
    holds a change to its own.
  - It claims the ECM (`ram_tables`) for one conversation and hands back the default
    session however that ends.
  - Requests longer than a frame are the CAN client's job now, for any service.
  - Tested against the compiled receiver behind a simulated bus
    (`tests/test_ram_table_receiver.py`): lost requests and replies, the cable pulled, a
    vehicle the ECM knows is moving.
  - **On the bench ECM**, key on, engine off, through the HTTP routes: a read, one fuel
    cell, one cell in each of the other four tables, then 499 cells at once, then back to
    the flashed tables. Each took 0.5–0.7 s, was read back whole, and gave the table id
    worked out beforehand from the image where one was (three of the four). Mode 01 polling
    was silent for 1.8 s at most.
  - Two faults that run showed, both fixed. `GET` listed the flashed value of a changed
    cell as the live one. And a preview could not check an image against the one flashed
    when CANary had flashed it, because only the hand-kept history was read.
- [x] **C2. Tables at their factory addresses.** `TableLayout` says where a program keeps
  its tables, in RAM and in flash, and the planner works from that. The ROM Editor now
  reads an image of CANary's ROM with that ROM's map, so a tune is edited and exported
  from it directly; it used to refuse. It cannot be simulated: the simulator models the
  UpRev program. A winner differs from the flashed image in sector 8 alone.
- [~] **C4. After an ECM restart, load the approved change again** (operator, 2026-12-29:
  "yes" to reloading by itself, replacing W11.C5's "never send it unasked").
  `src/control/ram_table_keeper.py`. A restart is a gap of 0.2 s or more between the ECM's
  own engine-speed frames, by the frames' own stamps. CANary records it, reads what the ECM
  runs and sends the change again. The limits they agreed to, each with a test:
  - only the change they last approved, byte for byte, and only onto the flashed tables it
    was approved on. A newer change of theirs that did not land leaves nothing approved;
  - only until the vehicle first moves after the restart, so not at a red light. The
    engine must be seen stopped once the ECM is back, or nothing is sent: CANary may have
    started late, or lost frames in a stall that looks like a restart. **A morning start is
    often the first case**: the Pi takes a minute to boot;
  - every restart, reload and miss is a control event and a notice on every dashboard page,
    paired or not (`/status.ram_tables`). A miss stays until dismissed;
  - going back to the flashed tables ends it, and so does
    `POST /control/ecu/ram-tables/stop-reloading`.

  A reload that breaks off is not tried again until the next restart.

  On the bench ECM (2026-12-29, `37a81345`), restarted by a flash rehearsal, which writes
  nothing: CANary found the flashed tables, and the approved cell was loaded again 1.4 s
  after its first question. The session file says not known from the moment the ECM went
  silent. After going back to the flashed tables, the same restart reloaded nothing.
  By the key, off for about 10 s (operator, same day): the ECM was silent for 7 s and came
  back on its flashed tables; the approved cell was running again 1 s after CANary noticed.
  The operator's key test found three faults, fixed the same day:
  - pairing by the key never finished, because the reload that follows each key-on made the
    vehicle state `passive`, which resets it. It now waits out CANary's own few seconds;
  - a channel that was asked as the ECM went off, or as the reload took the session, was not
    asked again for 30 s. One key-on of 15 s got no road speed, so nothing was reloaded;
  - the page showed a key-off up to 20 s late. The ECM's own frame going quiet now decides
    after 2 s instead of 10, and the page asks every second instead of every five. The ECM
    itself runs on for about 4 s.

  Measured by the key with these in (`1a604ec4`): key-off decided 2.3 s after the ECM's last
  frame, key-on 0.2 s after its first, the approved cell running 2.6 s after it. Pairing by
  the bench switch has not been tried again.

  A cut of the ECM's 12 V supply (operator, same day) ends the same way: the ECM stopped
  without the 3.8 s it runs on after a key-off, came back on its flashed tables, and ran the
  approved cell again 2.7 s later.
  **Owed:** the truck's engine starting.
- [ ] **C3.** Retire `A1 02` once the truck runs this ROM. Until then nothing new is
  built on it.

## D. The bench ECM

Needs the operator's permission for each flash.

- [x] **D1.** Read the candidate RAM on the factory program (B2). No flash needed.
- [x] **D2. Our ROM runs on the bench ECM** (operator's permission, 2026-12-29). Image
  `20629cb7…`: the receiver, and the calibration of `ZS44A-Tuned-20261229-1` (file
  `73ed79a0…`), so High Det sits below Main in boost and knock can select it. Two files
  carry that name; the first build (`25126ca7…`) lacks the latch threshold.
  - Sectors 9, 10, 14 and 8 written in 47 s, and the whole flash matched the image.
  - It starts, reports `1ZS44ACAN01` for service `0x21` and `1ZS44A` for Mode 09, and
    start-up fills all 1,024 bytes as intended.
  - Trouble codes: the same as before the flash, less `U1000`.
  - K-line and the way back: a rehearsal of the factory image from our ROM entered over
    the K-line, uploaded the kernel and passed every step before the first erase.
- [~] **D3. Changes to RAM.** Done: the same bytes, one cell, 824 bytes at once (583 ms
  with 14 messages), a change left half done, and a restart, which brings the flashed
  tables back.
  - **The key** (2026-12-29, a switch in the ignition wire, pin 109, the other 12 V pins
    left on; times from the recorded frames). The ECM keeps running for 3.7–3.8 s after
    key-off and then stops sending. Off for 0.2 s (six times), 1.0, 2.2 and 3.2 s: it never
    stopped, and one changed cell **stayed**. Off for 5.5, 6.7 and 11.6 s, and about
    18 min: the flashed tables were back. Not tried: 3.8 to 5.5 s. The truck's ECM may run
    on for longer after a drive, so read the tables instead of counting seconds.
  - A 12 V supply cut loses the change (C4). **Owed:** the cable pulled during a change.
- [~] **D4.** All 12 refusals tried answer as designed, and outside the diagnostic session
  the service answers `7F BA 80`. Road speed and rpm refusals have only run in the
  interpreter: the bench cannot make either.
- [x] **D5. Time.** Every request answers in 1.0 to 1.7 ms (worst 2.7), against 1.0 (worst
  2.7) for Nissan's own 63-byte read. Over 5,000 of them, back to back, move the ECM's
  10 ms broadcasts by nothing: worst gap 10.55 ms, 10.56 with no requests. **Our service
  needs session `FB`, in which Mode 01 is not answered**, so a sender must hand back the
  default session (`10 81`). With that, polling never paused more than 0.4 s; without it,
  34 s. C1 has to do this.
- [ ] **D6.** A calibration flash leaves the receiver working, and the factory ROM goes
  back byte for byte. Each is a flash with its own permission.

Scripts and output: `~/canary-data/bench-ecu/w12-first-flash-20261229/`.

The bench has no engine, so it can't show fueling, timing or knock. The first start on
the truck is the first real test of the whole program.

## E. The truck

- [x] **E0. An update must not break the flasher** (2026-12-29). `scripts/install_pi.sh`
  rewrote `/etc/canary/canary.env` and dropped lines added by hand. On the bench Pi that
  was the `PYTHONPATH` its `ecu_flash.entry_provider` needs: the daemon would not start and
  the update rolled back. The installer now rewrites only its own five lines.
- [ ] **E1.** The way back first: the current UpRev image, stored and verified.
  A copy of the truck's EEPROM too (W14.D2): the image does not hold it.
- [ ] **E2.** Flash, six sectors. Expect the learned trims to be cleared.
- [ ] **E3.** Key on, engine off: tables, identity, trouble codes. Then idle, then a short
  drive without boost, then a normal one, against the last drives on `20261228-2`.
- [ ] **E4.** What is lost: UpRev's own software, its map switching, and its K-line data
  service. Check that no CANary capture still needs any of them.
- [ ] **E5. The UpRev license, before E2.** UpRev says flashing its Back To Stock file
  clears the license. Whether replacing its program with ours does the same, and whether
  flashing the stored image back (E1) restores a licensed ECM, is unknown. The operator
  decides with that in view.
