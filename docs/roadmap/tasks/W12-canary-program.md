# W12 — CANary's own ROM, with RAM tuning tables

The operator's plan (2026-12-29): the RAM write is CANary's own feature, so it gets
CANary's own code. Build a ROM from the **bench ECM's factory program**, starting with
the tuning the truck runs now. Add our RAM-table receiver. Prove it on the bench ECM.
Then flash it to the truck, replacing the UpRev ROM. This replaces section D of
[W11](W11-ram-table-tuning.md) and its use of UpRev's `A1 02`.

**Every flash here is W10's operation with its own explicit permission**, engine off and
stationary. No unattended run may flash or write anything to an ECM from this checklist.

**Status (2026-12-29).** The ROM with version 2 of the receiver, which keeps eight tables in
RAM, is proven on the bench ECM (D, F6), through CANary's own link and page. The way back to
the factory ROM is proven too. It has not been on the truck. Before that: E, the load scale
(F5). The limits are agreed (F3, 2026-12-30), and the ROM with the ECM's wider ones is built but
not yet run on an ECM.

## Decisions (operator, 2026-12-29)

- **UpRev's program does not go on the bench ECM again.** It did once, as a test of the
  round trip.
- **Nothing of UpRev's is reused**: no code, service number, message layout, RAM address,
  restart marker or hook location. Only the tuning values carry over. UpRev's patch has
  already been read, so this is not a strict clean-room job; the design starts from
  Nissan's code and our own requirements.
- **No 180 km/h fuel cut.** The truck does not have it today.
- **The bench proves it before the truck gets it.**
- **Three more tables go in RAM, and the load scale is raised, in the next build** (operator,
  same day: "agreed. Add all of this to the roadmap"). See F.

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

  **Read on the truck during a drive, 2026-12-30: passed.** UpRev's program, 27 minutes, reads
  only (`23`, in the capture's own `C0` session):
  - `0xFFFFA700`-`0xFFFFBFFF`, eight passes: not one byte changed. Outside UpRev's own block at
    `0xFFFFB000` it is power-up noise, so nothing had written there since key-on.
  - `0xFFFF6000`-`0xFFFF7FFF`, five passes: the stack is here. Both programs start it at
    `0xFFFF7FFC` (reset vector). Its deepest trace is `0xFFFF7B30`, 1,228 bytes, the same after
    18 minutes and at the end. Our tables start 10 KB above it, and it grows away from them.
  - So the traces at `0xFFFFBC7C` on the bench were not where it normally runs. Those are return
    addresses of the factory program exactly `0x4000` higher, read before the ECM's first power cut
    after a flash. After a flash the program keeps the flash kernel's stack
    until the next power cut (shown on the bench, below). At the truck's depth that reaches `0xFFFFBB30`, 2,352 bytes above the
    window's end (`0xFFFFB1FF`), so it is clear of the tables in both cases.
  - Not covered: how much high rpm and full pedal the drive had was not checked.
  - [x] On the bench, read both ranges right after a flash or a rehearsal, and again after a power
    cut. Done 2026-12-30 on `bc186b9e…`, two passes each, reads only:
    - First read. Nobody logged a power cut since that day's flash; the RAM shows there was one.
      `0xFFFFBD00`-`0xFFFFBFFF`, which the kernel's stack fills with zeros and addresses, held
      only power-up noise (3 zero bytes of 768, against 223 after a rehearsal). When it was cut, and
      whether by the key switch or the supply, is not known.
    - Then: the stack is at `0xFFFF7D54` and up, and `0xFFFFA700`-`0xFFFFBFFF` has no
      return address and no byte that changes.
    - After a rehearsal, which runs the kernel and writes nothing: the stack is at `0xFFFFBD06`
      and up, with 231 bytes changing between passes, and nothing in `0xFFFFA7C0`-`0xFFFFB1FF`
      changed. The same search finds 22 return addresses in the reads of 2026-12-29.
    - So the program does keep the kernel's stack until its RAM next loses power, and it stays clear of
      the tables. Reads: `~/canary-data/bench-ecu/ram-after-power-cut-20261230/`.

  Reads and scripts: `~/canary-data/bench-ecu/truck-ram-check-20261230/`.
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
- [x] **B5. Limits in the ECM.** They are written from the `ecm` limits in `ram_tables.yaml`,
  beside the narrower ones CANary's own planner enforces (F3); a test tries the values around
  every edge on the compiled code. A cell is checked when it arrives, against the flashed one. A set goes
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
- [x] **B8. A stronger sum, with the next flash.** Built in version 2 (2026-12-29); a test
  changes two cells in such columns 3,000 times and every sum differs. Multiplying carries a change upward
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
  the bench switch worked on 2026-12-31 (R31.5).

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
- [x] **D3. Changes to RAM.** Done: the same bytes, one cell, 824 bytes at once (583 ms
  with 14 messages), a change left half done, and a restart, which brings the flashed
  tables back.
  - **The key** (2026-12-29, a switch in the ignition wire, pin 109, the other 12 V pins
    left on; times from the recorded frames). The ECM keeps running for 3.7–3.8 s after
    key-off and then stops sending. Off for 0.2 s (six times), 1.0, 2.2 and 3.2 s: it never
    stopped, and one changed cell **stayed**. Off for 5.5, 6.7 and 11.6 s, and about
    18 min: the flashed tables were back. Not tried: 3.8 to 5.5 s. The truck's ECM may run
    on for longer after a drive, so read the tables instead of counting seconds.
  - A 12 V supply cut loses the change (C4).
  - **The CAN cable** (2026-12-31, the operator pulling it three times while 544 bytes were changed
    and put back over and over, 39 changes). Two pulls broke a change off while it was still
    reading, and the third came between two. Each time CANary said the ECM was silent, and the
    ECM then ran one whole set of tables, the one from before. The next change worked. No pull
    happened to land while bytes were being sent; that case is the change left half done, above.
- [~] **D4.** All 12 refusals tried answer as designed, and outside the diagnostic session
  the service answers `7F BA 80`. Road speed and rpm refusals have only run in the
  interpreter: the bench cannot make either.
- [x] **D5. Time.** Every request answers in 1.0 to 1.7 ms (worst 2.7), against 1.0 (worst
  2.7) for Nissan's own 63-byte read. Over 5,000 of them, back to back, move the ECM's
  10 ms broadcasts by nothing: worst gap 10.55 ms, 10.56 with no requests. **Our service
  needs session `FB`, in which Mode 01 is not answered**, so a sender must hand back the
  default session (`10 81`). With that, polling never paused more than 0.4 s; without it,
  34 s. C1 has to do this.
- [x] **D6. Both ways** (2026-12-29, with the operator's permission for the bench ECM that night).
  The factory ROM went back over ours in 46 s, blocks 8, 9, 10 and 14, and the whole flash
  matched its image; the ECM answered as `1ZS02C`. A calibration flash of a tried tune, through
  the page (W13.D2), wrote block 8 alone, and the receiver test passed again after it.

Scripts and output: `~/canary-data/bench-ecu/w12-first-flash-20261229/`.

The bench has no engine, so it can't show fueling, timing or knock. The first start on
the truck is the first real test of the whole program.

## E. The truck

- [x] **E0. An update must not break the flasher** (2026-12-29). `scripts/install_pi.sh`
  rewrote `/etc/canary/canary.env` and dropped lines added by hand. On the bench Pi that
  was the `PYTHONPATH` its `ecu_flash.entry_provider` needs: the daemon would not start and
  the update rolled back. The installer now rewrites only its own five lines.
- [x] **E1.** The way back first: the current UpRev image, stored and verified. Done 2026-12-30,
  through CANary, key on and engine off:
  - ROM: `a9a02423fdf7…`, tune 20261228-2, read in 9 min 47 s with no retry. 64 blocks read twice and
    the checksums agree, and it is byte for byte the image on record for that flash.
  - EEPROM: two reads, identical. `monitor_counters` fails: 10 of the 14 counters the ECM answers are
    in the records, the four for the oxygen sensors are not. On the bench ECM those were zero, which
    the check leaves out, so the rule was never proven for them. This ECM answers no VIN and its
    EEPROM holds none.
    - [ ] Ask the truck's ECM for Mode 09 PID 08 once and settle what those four are.
  - Both are in the truck Pi's library and in `~/canary-data/truck-ecu-way-back-20261230/`.
  A copy of the truck's EEPROM too (W14.D2): the image does not hold it.
- [x] **E2.** Flash, six sectors. Expect the learned trims to be cleared. With F in the
  image, so the truck's program is flashed once.
  - The High Det changes reach the truck with this flash. The UpRev file `ZS44A-Tuned-20261229-1`
    may never be flashed (operator, 2026-12-30), so its pre-flash check belongs here: one boosted
    drive with the knock intensity and threshold channels. Checked in image `bc186b9e…`: High Det is
    1/2/3/3/3 counts under Main at load X 96-128, the latch sets at -3° (`0x8E94`). The table can be
    changed from RAM (+2/-6 counts); the latch threshold needs a flash.
  - [x] **The boosted drive with those channels** (2027-01-01). Seven `tuning` recordings on
    `20261228-2` (12-31T02:55Z to 01-01T01:30Z), 14 full-pedal pulls, 69 reads above 70 % pedal,
    2,050-4,725 rpm, up to 168 g/s. Each of the six intensities against its own threshold: the worst
    at full pedal is 0.37 of the threshold, and it does not rise with load or engine speed. The worst
    anywhere is 0.80, one read at light load (2,640 rpm). Knock retard, the High Det metric and the
    sensor fault flags read 0 on every read (8,683, 8,683 and 2,185). So blower noise does not come
    near the thresholds up to 4,725 rpm. **Not covered:** above that (the rev cut is 6,000), and
    anything between reads, which come twice a second.
  - [x] **The plan, worked out on the laptop from both images** (2027-01-01): erase sectors 9, 10,
    11, 14, 15, then 8 (753,664 bytes) going in, the same six coming back; boot untouched and both
    checksums right. Of the mapped tables both programs have, 107 are identical; only High Det (80
    of 256 cells, 1-3 counts less) and its latch threshold differ.
  - [x] **The truck's Pi is set up** (2027-01-01): kernel, entry tool and the `ecu_flash` block, as on
    the bench, and `bc186b9e` in its library beside `a9a02423`. `rom_map_lookup` is not needed there.
    Key on, engine off after the restart (22:28Z): all 12 rows of `GET /control/ecu/flash` pass, the
    ECM reads `1ZS44A00000`, patched, with fingerprint `34229c47…` (the way back's own), no trouble
    codes, 12.2-12.45 V, 20 of 100 erases on sectors 8 and 15.
  - [x] **Rehearsed on the truck** (2027-01-01 22:31:52Z, operator's yes): K-line entry from UpRev's
    program, kernel upload, compare over CAN, plan and restart in 12 s, nothing written. The plan
    read from the ECM is the one above: 9, 10, 11, 14, 15, then 8. Afterwards the ECM answered again,
    still patched, with no trouble codes and all 12 rows passing. The battery read 11.85-12.0 V, down
    from 12.45 V five minutes before: put a charger on it for the flash (floor 11.5 V).
  - [x] **Flashed** (2027-01-01 22:35:09-22:36:11Z, operator's yes, on battery alone): sectors 9, 10,
    11, 14, 15, 8 written in 48 s, the whole flash compared equal, lowest voltage 11.81 V. The ECM
    came back as `1ZS44ACAN01`, format canary, fingerprint `ac41e757…`, on its flashed tables, with no
    trouble codes.
  - [x] **The first start needs a key cycle first.** The engine was started without one and idled
    wrong: the throttle stayed at 4.31 % while the coolant went from 49 to 67 °C, and idle timing fell
    from 14° to -2° in 75 s and stayed (925 rpm, 7.9 g/s; 17°, 2.0 %, 760 rpm and 4.5 g/s before the
    flash). No code was set. Key off for about 50 s and a restart put all four back exactly. The cause is not
    traced; the flasher restarts the ECM without a key-off, and something it learned or keeps in RAM
    was wrong until the next power-up. Recordings `_capture-tuning-2027-01-01T224336` (wrong) and
    `…T224743` (right).
    - [x] Have a finished flash say so, until the ECM has been seen asleep. Done 2027-01-01
      (`src/control/key_off_owed.py`): after a flash, a repair, a rehearsal or a run that stopped after
      entry with nothing at risk, `GET /control/ecu/flash` carries `key_off_owed` and the ROM Editor says
      to turn the key off for a minute. It is kept over a daemon restart and clears after 45 s without
      a frame from the ECM: the one key-off known to help was about 50 s, and nothing shorter was
      tried. While a repair is owed the page says to leave the key on instead. Not yet seen on hardware.
- [x] **E3.** Key on, engine off: tables, identity, trouble codes. Then idle, then a short
  drive without boost, then a normal one, against the last drives on `20261228-2`.
  - [x] Key on, engine off: tables, identity and trouble codes, all as expected (2027-01-01).
  - [x] Warm idle after the key cycle (2027-01-01 22:47:43Z, 85 s, 73-75 °C): 750-762 rpm, 17.0°,
    throttle 1.96 %, 4.4-4.5 g/s, trims -3 to -5 %, no knock retard, no codes.
  - [x] At idle, before the first drive: `/status` `did_profile.memory_session.session` says `0xC0` and
    a `tuning` capture fills its `mem:` channels. `0xFB` means the poller is switching (E5), which
    is unproven while moving: look at that before driving.
  - [x] First drive, 2027-01-01 22:57-23:28Z (`_capture-tuning-2027-01-01T225754`), to 4,525 rpm,
    89 % pedal and 29.5 kPa of boost, against four drives on `20261228-2`:
    - Timing: the same. Median difference 0.0° over 48 rpm and load cells, and over the 18 heavier ones.
    - Knock: retard 0 on every read. Worst reading 0.52 of its threshold under load and 0.75 at light
      load (0.60 and 0.62 before).
    - Mixture in enrichment: median 1.8 % lean of target (0.5 % before), within the usual spread between
      drives. Two reads at 3,300-3,700 rpm as the pedal went to half were 3-9 % lean.
    - TMAP at 100 Hz, no gap over 10 ms. RAM channels in `0xC0` at 2 Hz. No trouble codes.
- [x] **E4.** What is lost: UpRev's own software, its map switching, and its K-line data
  service. No capture uses the K-line service. Every other RAM channel is a variable of Nissan's
  program, which ours leaves where it was. **Reading them is another matter, see E5.** Two things
  assumed UpRev's program; both are fixed (2026-12-30).
  - [x] **UpRev's map-switch bytes are not polled from our ROM.** A memory channel can name the
    programs that have it (`calibration_ids` in `dids.yaml`), and a capture leaves it out on another
    known one (`memory_left_out`, a forced poll is refused `other_program`). The `twin` profile was
    the one that asked for them, not `tuning`. `tests/test_memory_channel_programs.py`,
    `tests/test_profile_capture.py`.
  - [x] **The analysis reads each image as its own program** (`src/analysis/ecu_program.py`): the
    fuel-target twin, operating context, Fuel Comp, simulator and tools. An unknown program is
    still refused. Known answer: our ROM built from the UpRev tune, run on the same four stored
    drives, gives the same numbers. **Not proven on a real drive: the fuel-target prediction.** No
    stored drive had the reads for one, so that rests on a grid of 6,880 lookups and an altered
    log. UpRev sessions come out byte-identical to before.
  - [x] **A drive is named for the tables its engine ran on**
    (`src/storage/ram_table_record.py`), from the session's `ram_tables.jsonl`: the flashed tune,
    `<tune>+<table id>`, or a name of its own when several ran. Tables that ran under 30 s do not
    count, such as the flashed ones before CANary loads the tune again. If nobody knows, it has no
    tune, and nothing pools it. Two checks by a second agent found this wrong several times first;
    each has a test that fails without its fix.
  - [x] **A damaged line in the vehicle's record no longer stops the daemon from starting.** A power
    cut can leave one. It now reads as not known, and nothing is loaded again by itself
    (`test_a_ledger_a_power_cut_damaged_does_not_stop_the_daemon`).
  - Open: "now" is still named by the flash alone (`/control/calibration`, the ROM Editor's
    overlay); a laptop without the vehicle's record computes `derived:TARGET_AFR` from the flashed
    map.
  - [x] The first drive on our ROM has a `ram_tables.jsonl`, and it says the flashed tables ran
    (2027-01-01). The tune is `canary-bc186b9efe25`, in `tune_revisions.yaml` since that day.
  - [ ] Compare that drive's fuel-target prediction with the commanded value.
- [x] **E5. RAM channels were blank in a capture on the bench ECM.** Fixed in the poller
  2027-01-01 (`src/collection/window_session.py`). No ROM change is needed. Seen on the bench ECM
  (`bc186b9e…`, key on, engine off, 2026-12-31):

  | Session | `23` RAM | `22` DID | Mode 01 |
  |---|---|---|---|
  | `81` | `7F 23 80` | `7F 22 80` | answers |
  | `C0` | **`7F 23 22`** | answers | `7F 01 80` |
  | `FB` | answers | `7F 22 80` | `7F 01 80` |

  - **The cause is the ECM's state, not our ROM.** This item first said that UpRev's program
    answers in `C0` and Nissan's does not. The handler, `0x0D1BE0`, is the same bytes in both. In
    `C0` it answers while RAM `0xFFFF6242` has bit 0 set and bit 1 clear and `0xFFFF43CD` is 8 or 0.
    The truck's `6242` read `0001` in all five passes of 2026-12-30; the bench ECM's reads `0006`,
    and its `43CD` `0B`. They look like the immobilizer's state (the bench ECM has no body computer
    or key); that is a guess. Run in the interpreter with those values, both programs answer or
    refuse as the two ECMs do.
  - So **the truck should go on answering in `C0` with our ROM**. Not proven until E3.
  - **`FB` and a running engine** (the RAM flash session's question). The handler always answers in
    `FB`, and looks at neither engine speed nor road speed. Session `FB` itself sets a number and a
    timer, and every reference to either in the program is in the CAN diagnostic code
    (`0x0CF000`-`0x0D0FFF`), so entering it switches nothing else off. On the truck `10 FB` and a read
    worked at warm idle (D03.17, 2026-12-27). Never tried while moving.
  - [x] The poller asks in `C0` first. Only an ECM that refuses there with `0x22` and answers the same
    read in `FB` gets the switches, one a window. The truck's requests stay as they were: the
    recorded bus traces did not change. If `FB` is refused, the DIDs go on and `/status`
    `did_profile.memory_session` names the code.
  - [x] **The switches ended only with the daemon.** The truck's ECM also refuses in `C0` just after
    it starts (22:26:41Z and, after the flash, 22:36:12Z on 2027-01-01) and answers there minutes
    later, so one early read left the poller switching for the whole drive. Now it asks in `C0` again
    every 5 s with one read and stays there once the ECM answers. The bench ECM pays one refused
    request each time. `test_a_refusal_that_clears_ends_the_switches`.
  - [x] `POST /control/memory-channels/verify` switches the same way (2027-01-01), and a refusal in
    both sessions is named with its code (`reads_refused`). On the bench ECM, 10 samples: all 36
    channels that have a check were read 10 of 10 times, in 2.7 s for the lot. One passes
    (`ECM_TIMING_TRIM_SELECTED`), none fails, and 35 cannot be told from a coincidence while the
    engine does not turn. The other 104 channels have no check declared.
  - [x] **The check used an old copy of the catalog.** The first verify on a Pi copied all of
    `dids.yaml` to `control/calibration/<vehicle>/`, and every later one read that. The bench's had no
    `memory_session`; the truck's (2026-11-12 backup) is the repo's file of 2026-10-08, with 70 of
    today's 140 channels. Now the repo's file is always read, and only the verification stamps are
    stored, each with its address (`memory_stamps.json`). `tests/test_memory_stamps.py`.
  - [x] **Accept:** the truck's `tuning` profile for 60 s on the bench ECM, 2027-01-01. Every RAM
    window and DID planned at 2 Hz was read 114 times (1.9 Hz), those at 0.5 Hz 29 times, with no
    refusal and no cycle missed. Mode 01: load, MAF, rpm, throttle, lambda 1.92 Hz, `0x44` and the
    trims 1.9, context 1.0; timing advance does not answer with the engine off. A switch takes
    1.0 ms, 2.8 at worst.
  - The tune fingerprint is a `0x23` read too, so it had never been read on the bench either.

- [x] **E6. The UpRev license does not hold up E2** (operator, 2026-12-30: "If it messes it up,
  then so be it. I intend to replace it with canary anyway"). UpRev says flashing its Back To
  Stock file clears the license; whether our program does the same, and whether flashing the
  stored image back (E1) restores a licensed ECM, stays unknown. So E1 is the way back for the
  engine, not for UpRev's software. E2 still needs the operator's own yes for that flash.

## F. More tables, and the load scale, in the next build

Agreed with the operator on 2026-12-29, after checking what the tunes so far needed and UpRev's
Nissan Tuning Guide (Rev 8). It goes in the same build as B8, because
each change to the receiver costs a flash.

| Add | Factory address | Size | Program word to move | Why |
|---|---|---|---|---|
| Intake cam target, warm | `0xA579` | 16 × 16 bytes | `0x0C5924` | The main performance table still missing. Its values are for the engine without the blower: 20 to 35° of advance from 1,600 to 4,000 rpm at full load. That other values suit the blower better is likely, not tested |
| MAF curve | `0xE27E` | 64 words | `0x03BD78` | The guide sets it before Fuel Compensation (pp. 10-11). No tune has changed it yet |
| Injector-flow scaler | `0x9254` | 1 word | `0x053DE8` | Changes every pulse without moving the load value. K moves both, so a K change also shifts the timing and cam lookups |

Each word is the only one in the program that names its table, in the bench factory image and
in CANary's ROM alike, and no word names an address inside one (searched 2026-12-29).

- [x] **F1. The cam targets are mapped** in `rom_map.yaml` (2026-12-29): `intake_cam_target`
  (warm, editable), `intake_cam_target_cold` and `intake_cam_high_det_retard` (shown only).
  Nissan's own lookups, run in the interpreter on numbered maps, settle it
  (`tests/test_intake_cam_map.py`):
  - rows are rpm and columns are load X, in all three. `0xC5684` works the column axes out from
    a base register, so no program word names `0xDADB`;
  - the cold map alone up to 56 °C coolant, the warm one alone from 60 °C, a blend between. An
    edit to the warm map does nothing on a cold engine;
  - **with the full-pedal switch on, the cam takes the last column whatever the load**, as the
    fuel targets do;
  - High Det can hold the cam back by its own map. That map is all zero today.
- [x] **F2. Room in RAM** (built 2026-12-29). Read again on the running bench ECM first: after that
  evening's power cuts `0xFFFFB000`-`0xFFFFB83F` holds power-up noise, unchanged over four passes,
  so the factory program neither clears nor writes it. None of the 45 routines that run before the
  start-up copy reads one of the three new tables (followed statically, as in B3). The longest
  request takes 9,050 instructions, `05` again. The truck's stack was checked on
  2026-12-30 (B2).

  The MAF curve and the scaler fit in the gap at `0x042`-`0x0FF`. The cam
  map does not, so the window grows from `0x400` to `0x500` bytes: live `0xFFFFA800`, staged
  `0xFFFFAD00`, ending at `0xFFFFB1FF`. The factory program had not written there on the bench
  (B2). B2's check of the stack on the truck passed on 2026-12-30. While UpRev's ROM is
  on the truck its slot copy fills `0xFFFFB000`-`0xFFFFB83F`. That copy did not change either, so
  nothing wrote there during the drive.
  - Eight tables is the receiver's limit (`MAX_TABLES`), and this makes eight. Raise it to 16 in
    the same build: the space before the code (`0x0DE800`-`0x0DE9FF`) holds up to 23.
  - A bigger window takes longer to sum. The slowest request already takes 9,100 of the 10,000
    instructions a test allows (B7), so measure it again, then on the ECM as in D5.
- [x] **F3. Limits**, in `ram_tables.yaml` and in the ECM. Built 2026-12-29, **agreed by the
  operator, 2026-12-30**. They were chosen by judgment, not measured. From the flashed value:
  scaler +2.9 % and -1.95 % (within 10 % of 4,519), MAF curve +5.0 % and -1.95 % per cell and never
  falling, cam +5° and -15°.
  - **The ECM's own limits are wider** (operator, 2026-12-30), so CANary's can be loosened up to them
    without a flash: twice CANary's step, and one CANary step more at each end of the range. Fuel
    targets still stop at 14.7:1 and the cam at 0 and 35°. They are the required `ecm` fields in
    `ram_tables.yaml`, and one narrower than CANary's does not load
    (`test_an_ecm_limit_narrower_than_canarys_does_not_load`).
  - Tests hold the ECM's compiled code to those limits, on every edge and on random curves
    (`test_the_ecm_allows_exactly_what_its_limits_say`,
    `test_the_ecm_and_the_planner_agree_on_whole_curves`), and check that it takes both ends of
    CANary's reach on every cell (`test_the_ecm_takes_every_cell_canary_may_send`).
  - The ROM on the bench ECM (`edf04e6633ae…`) has the narrower limits. It is still the same receiver
    to CANary. A value it won't take comes back as a refusal naming the cell, and what the ECM
    runs stays known (`test_a_stricter_ecm_wins_and_names_the_cell`,
    `test_a_change_the_ecm_holds_too_wide_leaves_what_runs_known`).
  - Built, not flashed: `bc186b9efe25…`, in
    `~/canary-data/rom-candidates/w12-receiver-v2-ecm-limits-20261230/`. It differs from
    `edf04e66…` in 41 bytes: the limits at `0x0DE83F`-`0x0DE8EB` and the two checksums. The same
    inputs with the old limits give `edf04e66…` again.
  - Cam: 128 to 198 counts, which is 0 to 35°, never past the factory's own most advance.
  - Scaler: small steps in proportion, as K has.
  - MAF curve: the receiver holds one fixed step per table, and these cells run from 204 to
    62,215, so no single step fits. It needs a step in percent of the flashed cell, and a check
    that the curve never falls. That changes the receiver's table format: version 2, with B8.
- [x] **F3a. One limit for all tables together, toward lean** (operator, 2026-12-30). Built
  2026-12-30, in CANary only: `src/analysis/lean_limit.py`, called by the planner, so the page, MCP and
  the reload after a restart all have it. At high load the tables together may not take away more
  than 2 % of the fuel the flashed ones give at the same air and rpm. It covers RAM changes only, never a ROM edit or
  a flash, and going back to the flashed tables always passes.
  - **High load** is where the flashed fuel target is 130 or more, because below that the ECM commands
    14.7:1 and its trims correct the mixture. Full pedal counts from a load of 90 up, with the
    last column of the targets. The numbers and their evidence are `combined_lean` in
    `ram_tables.yaml`.
  - It follows the ECM's chain without its rounding, at every cell, every axis point and between
    them. No point of 300,000 random ones, worked out separately, is leaner than the one reported by
    more than 0.1 % (`tests/test_lean_limit.py`).
  - **Not counted: less K, MAF curve or Fuel Comp also reads the fuel target at a lighter load**, which
    leans part throttle further. At full pedal the ECM reads the last column whatever the load, so
    nothing moves there. The first build counted it, and on the tune of 2026-12-29 refused K at
    -0.35 %: its targets step by up to 5 % between loads 127 and 128, one count apart. That shift is
    along targets the tune already has. How large it is: K at -2 % makes the mixture up to 6.7 % leaner
    near a load of 95 at 2,800 rpm, where enrichment begins, and 6 % just above 127 at 2,000 rpm.
  - **Fuel targets are limited by what they ask for, not by how far they moved** (operator, 2027-01-01:
    "maybe our limit is too aggressive here", then "yes" to this). A cell states its mixture outright,
    so lowering one is not counted while it still asks for 159 counts (11.83 AFR) or richer
    (`leanest_target`); a leaner one counts in full. The other tables together keep their 2 %. CANary's
    step for a target cell went from 8 counts to 13. The ECM already allowed 16: no flash, same ROM.
  - It takes about 12 ms on the laptop; a whole preview takes 30 ms on the Pi.
- [x] **F3b. The wider limits on the bench ECM** (2026-12-30, with the operator's permission for that
  flash; image `bc186b9efe25…`, over `8f51c035…`). Blocks 14 and 8, 26 s, and the whole flash matched.
  - In a raw test each table took a cell exactly at the new limit, both ways, and refused one count
    past it; all of W12.F6's checks passed again. Same 11 trouble codes.
  - Through CANary's routes, every table alone and all at once. The scaler's lean step passes, and so
    does K's; the two together are refused (2.29 % at full pedal, 3,200 rpm), and so is Fuel Comp -3 in one
    full-load cell. The same cell change at light load passes, and a lean scaler with a richer K does.
  - It showed a mistake: CANary still named the tune before it. A flash sent without a name was left
    out of the tune history, and so was a name used before. Both are recorded now, under the image's
    library name or with the date.

  Scripts and output: `~/canary-data/bench-ecu/w12-ecm-limits-20261230/`.
- [x] **F4. CANary's side.** The three show and edit in the ROM Editor and go through W13's steps
  like the others (on the bench ECM through the page, W13.D2). A MAF curve edit is
  simulated since 2026-12-31 (E09.8); a cam target edit is still named as not simulated.
  For each of the three, simulate the edit or say it is not simulated; never show "no change".
  - [x] The simulator half (2026-12-29). The scaler is simulated (W13.C4). A cam target or MAF
    curve edit, alone or beside a Fuel Comp edit, gives no number for any output, and the result
    and the page start with "not simulated", the table, and every output it may move
    (`paired_scenarios.unsimulated_edits`, `tests/test_rom_sim_injector_and_air_edits.py`,
    `SimResults.test.tsx`).
- [~] **F5. Raise the load scale**, `load_point_scaler` (`0x9416`). It is 44,019, and full pedal now
  reaches a base fuel schedule of 47,000 to 48,000. Every table ends at 44,019, so above it the
  ECM holds the last column, and timing and cam can't be set separately there. The guide says to
  set the scale to the highest load expected and not to edit the axes (p. 13). It is a flash
  change, not a RAM table: it moves every table looked up by load at once.
  - First list everything that reads the scale or the load value from it. Five program words
    name it: `0x03CCD8`, `0x0661A4`, `0x066400`, `0x0754EC`, `0x075648`.
  - Agree the new value with the operator. The highest reading so far is 48,038, at home. At sea
    level the same pedal is estimated at 58,000 to 59,000
    ([adaptive control plan](../../skunkworks/adaptive-control-plan.md), section 4), so a scale of
    about 50,000 would run out again there. Either cover sea level, with columns about a third
    wider than today's, or hold the air to what is proven at home with the barometer torque map,
    as that plan proposes.
  - Re-space fuel targets, both timing trims, the cam maps and whatever else the list finds, so
    the tune is unchanged below 44,019. Known answer: the same looked-up value, within a
    count, at every logged rpm and load, before and after.
  - Fuel targets keep their last column's meaning: the full-pedal switch selects it
    whatever the load.
  - CANary has the 44,019 written into `rom_viewer.yaml` text and past results. Compare old and
    new sessions by base fuel schedule, not by load X.
  - **Desk work done 2026-12-29. Left: the operator's value and its flash.** The readers are listed
    in `data/nissan-xterra-2008/load_scale.yaml`; `src/analysis/load_scale.py` and
    `tools/load_scale.py` make the edits and report what they cannot keep. No ROM was built.
  - **The throttle does not depend on the scale.** Four of the five program words feed the torque
    model, but not the part that opens the throttle:

    | Program word | Makes | Drives | To keep it |
    |---|---|---|---|
    | `0x03CCD8` | X (`0xFFFF104E`, `103E`) | every table below | re-space the tables |
    | `0x0661A4` | torque from load (`0xFFFF1AF2`) | the net torque on CAN `0x23D`, and a learned torque factor with no reader found | re-space the map at slot `+0x460` (`0xC474` in the factory program) |
    | `0x066400` | loss torque (`0xFFFF1AE8`) | the same, and it is added to and then taken off the full-load torque limit, so the limit does not move while the barometer map `0xB374` is 1.0 | `0x91EC` up and `0x87BB` down with the scale |
    | `0x0754EC` | a fuel limit (`0xFFFF3CA0`) | the injector pulse, only with a throttle sensor fault set | cannot be kept: its curves belong to the throttle model |
    | `0x075648` | `0xFFFF1FD2` | nothing found | nothing |

    In CANary's own program, a spare word holding 44,019 with the last four pointed at it would
    keep all four exactly. That is a program change and is not made.
  - **What reads X.** With the full-pedal switch on, the trims, the fuel targets and the cam take
    the last column whatever X is.

    | Reader | Table | When the scale rises |
    |---|---|---|
    | Fuel targets `0x055DB2` | `0xA169` (slot `+0x220`) | re-space |
    | Timing trims `0x04E6D8`; knock control `0x04A4E0`, at X itself | slot `+0x020`, `+0x120` | re-space, and the bit that lets knock control retard moves with the load |
    | Cam: warm, cold, High Det `0x0C5684` | `0xA579`, `0xA679`, `0xA319` (all zero) | re-space |
    | Base timing `0x04BA6C`, `0x03D110` | `0x9AF9`, `0x9B89` | re-space |
    | Base timing `0x04B9D0`, `0x04BA52` | `0xCD9B` | leave: X cancels |
    | Enrichment retard cap `0x04C9D8` | `0xD19F`, `0xD1AF` | values up with the scale |
    | Wall film `0x052DBE` | `0xCEF3`, at 2X | re-space |
    | Enrichment `0x053400`, `0x055386` | `0xA329`, `0xA0D9`, `0xD26F`, at 2X | re-space |
    | Hot-coolant enrichment `0x0556EC` | limits `0xC8E9` | limits down with the scale |
    | Airflow-meter check `0x0839A2` | `0xD0C7` | values down with the scale; left alone, load reads low against it |
    | Second cam family `0x0C78DE` | `0xA439`, `0xA479`, `0xA309` | nothing: all zero |
    | Scan-tool absolute load (PID `0x43`), stored fault data | none | reads lower in proportion |

    Not affected, because they read base fuel schedule itself: fuel cuts, knock thresholds, the
    pulse, air-fuel feedback, purge, misfire, CAN fuel flow, cam enable. High Det's entry is on the
    retard (`0xFFFF1400`), not on load.
  - **Highest load logged is 49,322, not 48,038**: `_capture-tuning-2026-12-28T160946`, 82 kPa. The
    same pedal at sea level is then about 60,750 (x 101 / 82), and at home at -10 °C about 52,800.

    | Scale | Columns wider | Trim columns above 44,019 | Over 49,322 (48,038) | Against 58,000-59,000 | Worst fuel, trim, cam difference |
    |---|---|---|---|---|---|
    | 44,019 (today) | 0 % | none | -10.8 % (-8.4 %) | -24 to -25 % | 0, 0, 0 |
    | 48,500 | 10.2 % | 45,469, 48,500 | -1.7 % (+1.0 %) | -16 to -18 % | 18, 1, 17 |
    | 50,000 | 13.6 % | 46,875, 50,000 | +1.4 % (+4.1 %) | -14 to -15 % | 17, 2, 19 |
    | 53,000 | 20.4 % | 46,375, 49,688, 53,000 | +7.5 % (+10.3 %) | -9 to -10 % | 15, 2, 19 |
    | 56,000 | 27.2 % | 45,500 to 56,000 (4) | +13.5 % (+16.6 %) | -3 to -5 % | 11, 2, 22 |
    | 60,000 | 36.3 % | 45,000 to 60,000 (5) | +21.6 % (+24.9 %) | +2 to +3 % | 19, 3, 23 |

    Differences are in raw counts on ZS44A-20261226-4 with the axes held. The last column of the
    trims, fuel targets and both cam maps is at the scale; the base timing maps end at 7/8 of it,
    the High Det cam map at 3/4, one enrichment curve at 7/16.
  - Other ceilings: base fuel schedule stops at 65,280 (`0xD8B3`). From 52,429 the torque-from-load
    divide overflows and reads its last column, at any scale, as today. The misfire monitor holds
    off from 53,760. The X byte itself runs out only at twice the scale.
  - **Recommended, for the operator to agree: 53,000**, with the barometer torque map holding the
    air below that at low altitude. It clears the highest load logged by 7.5 % and a -10 °C day at
    home, and gives the trims a column inside today's loads (46,375) and one just above them
    (49,688). 60,000 is still short of the new sea-level estimate and makes every column a third
    wider.
  - **It changes less than hoped at full pedal.** Of 373 logged reads above 44,019, 231 were below the
    throttle where the switch clears and could use the new columns. At full pedal the switch still
    picks the last column, so timing and cam there still cannot follow load unless the switch's
    threshold (`0xCEDB`) changes too.
  - **"Within a count" does not hold with the axes held**, except on the trims (2 counts). Their
    breakpoints are close enough together; the other tables bend between the new ones. The one that
    matters is base timing: at 53,000 its two 4 x 4 maps would give up to 3 counts more advance
    near 36,000 at 3,200 rpm. Moving their load axis (`0xC88C`, read by nothing else) instead keeps
    it within 1. `--move-axis` does that for the six axes only load tables read: fuel targets
    15 → 4 counts, base timing maps 9 → 2, warm cam 19 → 11, cold cam 7 → 2. A moved axis still
    ends at the old scale, so leave the trims, and the warm cam if it is to be tuned up there.
  - Known answers (`tests/test_load_scale.py`): the same scale gives no edits; the scale alone, or
    one wrong cell, fails the check; Nissan's own routines in the interpreter, on the tune and on the
    re-spaced tune, differ by no more than the report says (seven tables), read the same at full
    pedal, and give the same throttle torque limit. At the 1,463 logged points of that drive the
    trims are within 2 counts and the fuel targets, on a moved axis, within 4.
  - Still to do before a flash: agree the value and which axes move; let the ROM Editor take edits to
    the scale, the axes and the tables it refuses today (the tool lists them), and to the trims' bit 7
    (13 cells in each at 53,000), which an edit spec cannot write.
- [x] **F6. Proven on the bench ECM** (2026-12-29, image `edf04e6633ae…`, over the factory ROM; the
  operator's permission covered that night's bench flashes).
  - At start-up the ECM filled all eight tables, 1,280 bytes, as flashed.
  - In a raw test, every refusal answered as designed, among them each new table one count past
    its step, half a cell, the gap after the scaler, and a MAF curve that falls (code 31, naming
    the cell). 1,151 changed bytes loaded at once in 0.85 s. Requests take 1.0 to 1.7 ms in the
    middle, 2.7 at worst, as with version 1 (D5). Over about 7,800 of them back to back, changes
    included, the ECM's 10 ms broadcasts came at most 10.6 ms apart, 10.5 with no requests; one
    frame of some 11,000 was 4 ms late.
  - Through CANary's routes: each of the eight tables alone, the whole MAF curve +1 %, one cell of
    every table at once, and back to the flashed tables. Each took about 1.5 s with its read-back.
  - After a restart CANary loaded the approved change again 1.4 s after the ECM was back.
  - Trouble codes are the same 11 as with version 1.
  - It showed two mistakes of CANary's own, both fixed (`066416ec`): a change asked for right
    after a read was refused, because our read had stopped polling and the road speed was old;
    and after a flash the ECM was still reported as having another version of the receiver.

  Scripts and output: `~/canary-data/bench-ecu/w12-receiver-v2-20261229/`.
- [ ] **F7. On the truck, after E3, one table at a time.** Each has a known answer:
  - scaler +2 %: closed-loop trims settle about 2 % lower and load X does not move;
  - MAF curve: a change to the cells used at a steady cruise moves the reported airflow by the same
    percentage;
  - cam: the measured angle (`ECM_INTAKE_CAM_ANGLE_B1`/`_B2`) follows the new target. Then check
    fuel again, because the cam changes the air.
  - [x] **Fuel targets, 2027-01-01: the first table changed on the truck.** Operator: "do it", then
    "let's just load the tables now". Last load column, 1,200-2,800 rpm, 3 counts leaner (AFR 11.20,
    11.07, 11.00, 10.94 to 11.40, 11.27, 11.20, 11.13); image `7d8b6371…`, table `ram-d5efc09bd577`.
    - Loaded parked at idle in 0.86 s, five requests, every live table read back.
    - **Known answer, exact:** at full pedal from 2,512 to 2,815 rpm the ECM commanded 168 and 169 counts.
      On the flashed table, earlier the same day, it commanded 171 and 172 there. Above 3,600 rpm, which
      was not changed, it commanded the same on both.
    - Measured at 2,000-3,600 rpm: 11.8-12.1 in the first pulls, 11.4-11.6 in two later ones. One held
      pull near 2,050 rpm read 12.0 against 11.6 asked, from a cell this did not change.
    - Knock retard 0 on every read. Worst reading at high load 0.57 of its threshold, above 4,700 rpm,
      where there are only some ten reads; the truck reached 5,550 rpm.
    - **Kept in RAM for now, by the operator's choice.** Not for a flash yet: cool air (16-18 °C),
      short pulls, and a spread between pulls larger than the change.
    - **New full-pedal target, operator 2027-01-01: 12.1, was 11.7.** Taken as the measured AFR once
      a pull has settled. Settled boost measured a median 2-3 % leaner than asked (178 reads, seven
      drives; one read in ten 4-8 % leaner), so reaching 12.1 means asking for about 11.8.
      - Asking 11.8 in every row takes up to 7.6 % off the flashed tune, which the 2 % limit
        refused. The operator agreed to limit what a target asks for instead (F3a).
      - Two loads with a drive between, each with its own yes. **Load 1:** 11.5 up to 2,800 rpm,
        11.5-11.8 above. **Load 2:** 11.8 in every row.
    - **Both tables are lean as boost arrives:** 7-11 % in the first second, sensor delay included,
      fading over 2-3 s.
- [~] **F8. Leave room for adaptive control and the TMAP** (operator's question, 2026-12-29). None of
  its code goes in this build; this only keeps the way open. **Agreed 2026-12-30: the TMAP waits for
  version 2**, so the truck's first start with our program changes as little as possible. The MAF
  stays the main fuel input; the TMAP corrects injector flow for boost. The order:
  **Asked for again 2027-01-01** (operator: "I want that feature where we can introduce tmap data into
  fueling calculations"), with the truck on our ROM. Step 1 is done. Step 2 is built and waits for the bench.
  1. **Done 2027-01-01** ([analysis](../../../data/analyses/2027-01-01-tmap-injector-flow.md)). In
     boost the ECM assumes about 16 kPa of vacuum, so the injectors flow 5.5 % less than it thinks
     (4.0-7.4 %). The mixture follows it within a drive, at 1.5-2 times the calculated size, but it
     is not the main cause of the mixture error. The present tables already carry the average, so the
     TMAP should correct only the *difference* from the boost they were tuned at: losing the sensor
     then leaves today's tune. At home a table could hold all but about 0.6 %; the gain is with
     altitude, heat or more boost. Pressure under boost and rail pressure (F6) are still unproven.
  2. Build it and prove it on the bench ECM, lost and late messages included.
     **Built 2027-01-01, not yet on any ECM**: receiver version 3 (`firmware/ecm-ram-tables/v3`,
     `canary_program_v3.yaml`, [README](../../../firmware/ecm-ram-tables/README.md)). Version 2 stays
     the one CANary builds and the truck runs; version 3 has an id of its own, and one daemon reads,
     changes and reloads either (`tests/test_receiver_versions.py`). Its first 1,624 bytes are
     version 2's. With the same tune as the truck's ROM it is `canary-6f32fbad749d`.
     - **First on the bench ECM 2027-01-01, as `canary-256621da2bae`, and it set P0605** (item `0x6D`).
       Nissan's program adds up `0x02040C`-`0x022627` while it runs and compares two words of its own,
       `0x020404` and `0x020408`. The hook is inside that part, and the build knew only the calibration's
       checksum. Now every ROM map names it, every image is checked against it (library, editor,
       backup, flash) and the build writes it (`tests/test_program_checksum.py`). The faulty image is
       refused, version 2's and ten others on file agree, and the truck's ROM is unchanged. **Never flash
       `256621da2bae` again**; the fixed image differs from it in checksum bytes only. It went on the
       bench the same evening (blocks 9 and 8, 24 s, the whole flash matched) and P0605 was gone.
     - **Checked at the desk, as compiled** (`tests/test_ecm_flow_correction.py`, 66 tests): step 1's
       shortfall from step 1's 563 reads; the sum against Python over a grid; no Pi, stopped, frozen,
       stale, half-copied, wrong and out-of-range messages, restarts, and Nissan's own routine
       under it. Without a good, recent message the word is Nissan's own in every one. Fourteen deliberate
       faults in the code each failed a test.
     - **The reference** is the shortfall of 35,515 steady reads in 29 drives, by rpm and load: 0 to 3 %
       in vacuum, 4 to 8 % in boost. What it leaves over is ±0.6 % in boost (5-95 %).
     - **The limit is ±4 %**: the largest calculated case is -3.2 % (sea level) to +3.1 % (20 kPa more boost).
     - **The gain is a live table** and 0 in flash, so step 4 needs no flash.
     - **The program differs from the design below in four places.** The receive slot's age is zeroed
       only from the second message on. No reader of `0xFFFF1800` was found in an interrupt. The ECM's
       barometer word is finer than PID 0x33, which CANary divides by, so the ECM rounds it the same way
       first. Slots 7, 17, 18 and 25 have their ages read elsewhere, so the message is in slot 23.
     - **On the bench, before any truck flash** (each with the operator's permission for the flash):
       - [x] The ROM starts: version 3 in the status, no new code (the 11 this bench always has), and every
             table changes through CANary's routes, the gain too, and goes back. A gain over 1,024 is
             refused by the ECM and by the library.
       - [x] The CAN controller takes `0x6FF` into slot 23: the state at `0xFFFFB200` counts messages.
             97.6 a second of the 100 sent (it looks every 10.24 ms).
       - [x] The other receive slots still work: no new codes, and every slot's status and age as on version 2.
       - [x] No messages for five minutes: no new code, slot 23's age at 0 or 1 in 598 reads, reason
             `no_message`. Not from a key-on: those starts were watched for half a minute each.
       - [x] `synthetic`, `stale`, `sensor_fault` and unknown states: never used.
       - [x] `measured` messages made up by the bench, with the gain at 0 (nine ratios, 0.3 to 1.5, each
             within 0.00004): `would` and `shortfall` as
             `FlowCorrection.multiplier` gives, and `0xFFFF1800` equal to Nissan's. The feed says
             `synthetic` without a sensor, so this needs a sender of its own.
       - [~] The same with the gain at 1,024 and a simulated engine speed over 1,000 rpm, if the bench can
             give one. Without one only the refusal (`engine_slow`) can be seen, and it was: at 256, 512
             and 1,024 the word stayed Nissan's.
       - [x] Messages stopped, frozen, out of range, with a bad checksum, and two stale ones on waking:
             never used, and steady ones are taken up again.
       - [x] Restarts with and without messages, and key-off for longer than the ECM's shutdown: three
             power cycles, two with no messages and one with them arriving all through a 20 s power-off.
             No new code, messages taken from the start, the word Nissan's.
       - [x] The main cycle keeps its time: 48.8 a second, with and without messages, and no broadcast
             came later than 10.6 ms.

       Scripts and output: `~/canary-data/bench-ecu/w12-flow-v3-20270101/`. Item `0x50`, which
       also carries P0605 but was not reported, was marked after the flash and clear after the first
       power cycle. It follows an input and a timer (`0x0BFB86`) that version 3 does not touch.
     - **Design, 2027-01-01** (read from the program):
     - **Where it runs.** One word, `0x021A78` in the main-cycle table, starts `0x053B8C`. It will name
       our routine, which calls Nissan's first. Nissan's body runs on every second call (`0xFFFF2867`
       bit 3 is clear after it ran) and only then may ours change `0xFFFF1800`. Otherwise the
       correction would be applied twice. Nissan's write and ours must be one step to any interrupt
       that reads the word.
     - **What it applies:** the flow shortfall the TMAP gives, over the shortfall expected at that rpm
       and load on the flashed tune. So at the usual boost it is 1, and without a good reading it is
       exactly 1: today's tune. The ECM holds the limit, and a gain that starts at zero (step 3).
     - **How readings arrive:** `0x6FF` in an empty receive slot. **Never slots 8 or 9**, whose counters
       feed the limp-mode torque cap (`0x063D7C`).
     - **A silent slot sets a trouble code.** `0x0CB480` counts up each receive slot every 10 ms, and
       `0x094288` raises item `0x4E` past 199, about 2 s. The Pi being off is the normal case, so our
       routine must keep that counter down.
     - **Bench tests before any truck flash:** no Pi from key-on, messages that stop, a frozen value
       that keeps arriving, values out of range, and restarts with and without the Pi. Each must leave
       `0xFFFF1800` at Nissan's own value and set no code.
  3. In the truck, the ECM works the correction out and reports it but does not use it.
     - [x] Recorded: ten `mem:ECM_FLOW_*` channels, one 32-byte read each 0.5 s in the `tuning` capture,
       only on an ECM that reports `1ZS44ACAN03` (2027-01-02, `tests/test_flow_correction_record.py`).
       On the bench ECM the same day: ten values in every record, 0.5 s apart, `WOULD_APPLY` 1.00146 at
       a made-up ratio of 1.2 and 0.95999 at 0.5 as worked out from the record's own inputs, none without
       messages, and the word Nissan's in every record (`record/` beside the bench scripts). That was
       with the engine stopped.
     - [ ] The truck flash (operator's permission), a drive, and its `WOULD_APPLY` against the measured
       lambda's error.
  4. Turned on, with small limits.
     - [x] The gain counts in the 2 % combined lean limit (operator, 2027-01-02), by the most it could
       take away with a wrong reading that the ECM still accepts. That reaches 2 % at a gain of 11 %
       and the ECM's own 4 % at 22 %, so today nothing over 11 % loads.
     - [ ] **To decide with step 3's drive in hand:** an allowance of its own for the correction. At 11 %
       a home drive's -1.5 to +1.1 % becomes under 0.2 %, which no lambda reading can show.
  - **RAM:** keep `0xFFFFB200`-`0xFFFFB2FF` free for received measurements and state, on the same
    conditions as F2. Its margin tables belong in flash, so it needs little more.
  - **Flash:** 4,348 bytes are blank after the receiver in sector 14, and about 128 KB in sector 15.
  - **Its own way in, not service `0xBA`.** That service refuses changes while the vehicle moves,
    which stays so, and needs session `FB`, in which Mode 01 is not answered (D5), so steady
    sending would stop polling. Measurements would come in as an ordinary CAN message, through an
    empty receive slot in the table at `0x095F1`.
  - **Where manifold pressure would enter the fuel calculation:** the fuel-pressure correction at
    `0x053B8C`, which works from an estimated vacuum and can't see boost. The flow scaler is
    applied after it, so the two don't collide. **Rail pressure enters at the same place**, for the
    350 kPa the ECM assumes (`0x8A89`). Measure it first:
    [supercharger build](../supercharger-build.md), F6.
  - **Where charge temperature would enter:** the intake-temperature retard, which reads inlet air
    today.

**These stay in flash:**

| Setting | Why |
|---|---|
| Fuel target lookup delay (`0x8794`), injector dead time and short-pulse values, first-gear torque cap | Set once for the hardware. The guide wants the delay at 0 for boost, and it is. CANary's ROM already has the truck's values for all of them |
| Cranking fuel | Every ECM start reloads the flashed tables, so a temporary value is awkward to test |
| Rev limits, knock and High Det thresholds | They protect the engine |
| Idle speed targets | Little to gain |
