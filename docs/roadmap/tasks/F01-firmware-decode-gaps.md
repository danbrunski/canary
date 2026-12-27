# F01 — Engine functions the firmware has not told us yet

Written 2026-11-12, from the operator's question "is there anything else about
the firmware we can disassemble to fill knowledge gaps about engine functions?"

**Why this exists.** The decoded part of the ECM is the warm fuelling chain
(base fuel schedule, Fuel Comp, target φ, the injector pulse), the λ chain,
intake cam timing, EVAP purge and trim learning, the torque and throttle
demand path, the base timing term, knock observation and DTC reporting
([`../../ecu-firmware-analysis.md`](../../ecu-firmware-analysis.md)). Most of
the image is still unread. E07's coverage count for `ZS44A-20260920`, slot 1:
modelled code reads 1,185 calibration bytes, and 52,741 are unknown. Of the
153 one-dimensional curves, 118 have an inferred input and 35 have none.

This file lists the engine functions that a listing pass can still explain,
in the order worth doing them, and says what question each one answers.

**Where it came from.** Compiled from `docs/ecu-firmware-analysis.md`, the
`uncovered` list in `data/nissan-xterra-2008/ecu_application_model.yaml`,
`engine_sim_contract.yaml`, the E05–E09 checklists and `~/ecu-re/NOTES.md`. No
new listing pass was made for it. "Nothing recorded" below means neither the
firmware doc nor the notes mention the function. It does not mean someone
looked for the code and failed to find it.

Same conventions as the other task files: task-level truth is the checkboxes,
`[x]` only with the evidence named, `[~]` for partial with a note.

## Working rules

- **The listing stays out of Git.** Disassembly and decompiled code live in
  `~/ecu-re/`. The repo records addresses and interpretations only, in
  `docs/ecu-firmware-analysis.md`, with each claim marked verified (code),
  verified (data) or inferred.
- **One owner for the Ghidra project.** If another session has it open, send
  that session the asks. If none does, run `analyzeHeadless … -readOnly`.
  Never copy the project.
- **Check every constant against the listing.** Ghidra folds calibration
  bytes into constants. Read each one from the image, on every calibration
  the claim is made for.
- **"No store found" is not evidence until F01.1 is done.** `0x0726DC` was
  missing from the listing and was found only by an opcode scan.
- **A decode is a hypothesis until it reproduces a known answer.** Each item
  names the logged quantity or truck read that would confirm it. Compare with
  `src.analysis.compare.compare_channels`, on `acquired_at`, never on
  aggregates.
- **Results land in the structured homes**, not only in prose: a closed gap
  removes or narrows its `uncovered` entry in `ecu_application_model.yaml`, a
  new table goes in `rom_map.yaml`, a new channel in `data/dids.yaml`
  (`hypothesized` until a live read).
- **These are not `implementer` dispatches.** They need `~/ecu-re`, which is
  on one machine. The follow-on work in the repo (a manifest node, a catalog
  entry, a simulator term) goes out at the Deep tier.
- **Reads only.** Nothing here writes the ECM.

## Foundation

- [ ] **F01.1 Seed every task table, and decode the scheduler's periods.**
  Functions reached only through task tables are not all in the listing
  (`0x0726DC`, pointer at `0x021A20`, was one). The tick that every enrichment
  timer steps on (`0xFFFF84C3` bit 7) and the period of the `0x020EF2` cycle
  are undecoded (`uncovered: enrichment_tick_rate`), and the peripheral clock
  is inferred (20 MHz).
  - *Answers:* whether a missing writer is really missing, for every later
    item; the duration in seconds of every enrichment ramp and hold.
  - **Accept:** every pointer in the task tables at `0x0219D0`–`0x021A30…`
    resolves to a function in the saved project; the listing is regenerated;
    the periods are stated with the timer registers that set them; one
    `0xFFFF84B9`-paced counter is timed against acquisition time on the truck
    (the 1.024 ms tick).
  - [~] 2026-11-12, desk part done; truck reads owed. 24 functions seeded
    (2,532 → 2,556, backup `~/ecu-re/backup/XterraECM-20261112-pre-F01.1.tar.gz`),
    listing regenerated; all 254 entries of the eight task tables
    (`0x021818`–`0x021BE8`) resolve to functions, including the three that did
    not (`0x0726DC`, `0x05152C`, `0x051F48`). Group periods, the main-cycle
    trigger and the time base are in the firmware doc, "Scheduler and task
    tables". The ISR's divider cascade sets `84C3` bit 7 every 10.24 ms, bit 6
    every 102.4 ms, bit 5 every 1.024 s and bit 4 every 10.24 s. Each
    enrichment step is one main cycle that saw a 10.24 ms event (nominal
    10.24 ms; steps coalesce on overrun). `0xFFFF84BB` is the constant-zero
    clear source, not an event source. The byte-timer arrays tick at 1.024 ms,
    10.24 ms or 102.4 ms. `enrichment_tick_rate` is narrowed to Pφ and
    overrun. Owed on the truck: two host-timestamped reads of the tick counter
    `0xFFFF84B0` (the acceptance's paced counter) and of `0xFFFFF430` (the
    run-time words' clock, not decoded), plus the run-time words.
    *2026-12-25:* the enrichment timers were timed on the truck and step about
    every 0.1 s (107.5 ms, 95 % range 100-138 ms, one drive), not 10.24 ms:
    contract clock `ecu_enrichment_timer`. The code does test bit 7, so the
    decoded time base above is in doubt until `0xFFFF84B0` is read.
    *2026-12-27, `0xFFFF84B0` read at KOEO and again 21 min later at idle: the
    tick is the decoded 1.024 ms* (1.022–1.024 ms per count on the Pi's clock,
    1.0237–1.0241 on the laptop's; 1.000 ms would be 30 s out). So Pφ is 20 MHz
    and the paced counter in the acceptance is timed. The tick does not explain
    the enrichment timers' 0.1 s step. Still owed: that factor of ten, and the
    run-time words' clock (`0xFFFFF430` read 0 on nearly every try over service
    0x23, so it needs another route). **Trap:** a rate from reads a few seconds
    apart came out 2–5 % wrong, because the WSL laptop's clock was being slewed
    about 9 % at the time. Time an ECM clock over many minutes, or on the Pi.
    Side finding: `~/ecu-re` SeedCode.java's prologue mask `0xF0FF` can never
    match `mov.l Rn,@-r15` (needs `0xFF0F`), and it skipped GBR-saving
    prologues.

## Fuel control

- [ ] **F01.2 Closed-loop enable, authority and the rear-sensor trim.** What
  starts, freezes and resets the STFT controller `0x05E368` is untraced
  (`uncovered: closed_loop_enable`), and so is the writer that holds
  `0xFFFF26B4`/`0xFFFF26B6` at `0x6400`. The trim clamp is undecoded
  (`closed_loop_trim_authority_undecoded`). The downstream-O2 correction of
  the front sensor is traced as a chain but named by inference.
  - *Answers:* which samples carry feedback; why the simulator marks every
    closed-loop cell `unsupported`; whether UpRev's "closed loop only where
    the cell is exactly 14.7" holds (the gate already traced writes φ 1.0 for
    every lookup below cal `0x8B39`, lean cells included, so it is not that
    gate).
  - **Accept:** the enable conditions and the clamp are listed with their
    calibration addresses; a same-window read of `0xFFFF26B4`, `0xFFFF4722`
    and `0xFFFF46B2` at warm cruise in a 14.7 cell and in an enriching cell
    agrees; E09's `closed_loop_trim_authority_undecoded` is lifted.
  - [~] 2026-11-12: enable, holds, reset and clamp traced; the truck read and
    the simulator follow-on are owed. Controller `0x05E368` → `0xFFFF2D08`,
    clamp cal `0x8F64`/`0x8F62` (0.75–1.25, anti-windup at the clamp);
    arbitration `0x05CCD0` → `0xFFFF26B4` via `0x05C9F4`, clamp cal
    `0x8F66`/`0x8F68` (same values, identical on all seven images). Ready
    latch `0xFFFF26B9`: time since start beyond curve `0xD07F`, coolant warm,
    A/F sensor ready, held 200 cycles. The enrichment gate (`0x05DB04`) forces
    STFT to 1.0 whenever `0xFFFF26C0` ≠ `0x4000`, so the loop runs in lean
    cells and resets in rich ones. Mode 01 PID 0x03 is the firmware's own
    report of these gates (`0x083058`). Data: ten captures, 519/536 enriching
    reads report status 4 and STFT reads exactly 0 % on 99.1 %. Written up in
    the firmware doc ("Closed-loop enable and trim authority") and the model
    (`closed_loop_feedback_stft`; `closed_loop_enable` narrowed to the
    unidentified hold flags). The "rear-sensor trim" part is not done. Not
    lifted: `closed_loop_trim_authority_undecoded`. The clamp is decoded, but
    the reason lifts only when every closed-loop override is
    vehicle-qualified (E09.10), so applying the ±25 % clamp in `paired_steady`
    is a Deep follow-on.

- [ ] **F01.3 Cold start, after-start and warm-up fuelling.** UpRev documents
  a Cold Fuel Comp table used below 70 °C; the traced Fuel Comp lookup
  (`0x03CC3C`) has no coolant branch (`uncovered: cold_fuel_comp_table`). The
  inputs of the corrections `0xFFFF26F6` and `0xFFFF27DC` (`0xFFFF1114`,
  `0xFFFF10C6`, `0xFFFF2D10`/`2D14`, `w1762`/`w1726`/`w14DA`) and their gating
  flags are unidentified (`correction_inputs`, `enrichment_flags`). The hold
  counter `0xFFFF2947` has no decrement found. The wall-film term is located
  but its purpose is inferred. The cranking Tp curve (`0xEEBA`) is traced; the
  start and minimum pulse curves are only located.
  - *Answers:* what the engine is commanded below 70 °C, where every fuel
    plant fit is refused today (warm only); what the first start on 700 cc
    injectors needs changed besides the flow scaler.
  - **Accept:** the cold table is in `rom_map.yaml` with its reader; each
    correction input has a name and a source; a cold-start capture reproduces
    `mem:ECM_TARGET_EQUIV_RATIO` from coolant and time since start.
  - [~] 2026-11-12, first desk pass. **This ROM has no Cold Fuel Comp
    table**: both calls of the Fuel Comp wrapper read the one slot table, and
    nothing else touches its axes or RAM copy. UpRev's guide says the cold
    table is ROM-dependent. The acceptance's first clause becomes "shown
    absent", and `uncovered: cold_fuel_comp_table` is removed (the evidence is
    on node `fuel_comp_lookup`).
    *Checked 2026-12-10: the removal is in HEAD. No `cold_fuel_comp_table`
    remains in `data/nissan-xterra-2008/ecu_application_model.yaml`
    (`git log -S` puts the last change in `8067ba30`, F01.3's own commit; the
    "no cold variant" evidence is the node note on `fuel_comp_lookup`), and
    `tests/test_ecu_application_model.py` passes. The only other mention is
    E05.3's historical note, now annotated.*
    - Warm-up enrichment `L175C` runs while F01.2's ready latch is clear and
      fades out (`w14DA` −49 per call) once the loop conditions hold.
    - `w27DC`'s input `0xFFFF2D10`/`2D14` is a per-bank estimator state from
      the A/F excess over 14.7, applied only in the post-transition STFT
      hold; a catalyst oxygen-storage estimate, inferred.
    - The hold counter `0xFFFF2947` is a 10.24 ms byte timer, about 20 ms.
    - Firmware doc: "Cold and warm-up fuelling, first pass".
    - Not done: `0xFFFF1114`/`10C6`, the start and min pulse curves, the wall
      film's purpose, `0xFFFF2BA9`, and the cold-start capture.

- [ ] **F01.4 The short-pulse correction.** Cal `0x9120`–`0x9126`, applied
  after DID `0x1206` is taken, undecoded (`short_pulse_undecoded`).
  - *Answers:* idle and light-load delivery with 700 cc injectors, where the
    pulse is shortest and this term is largest.
  - **Accept:** the formula is in the firmware doc and `rom_map.yaml`, and a
    same-window read of `0xFFFF279C` (x) and `0xFFFF27A8` (y) at hot idle
    matches it. (Amended 2026-11-12: DID `0x1206` is x, taken before this
    stage, so the pulse-chain known answer cannot include it.)
  - [~] 2026-11-12, decoded; truck read owed. `INJ_short_pulse_linearize`
    `0x05B8B0`: `y = max(x, a, b)`, a/b = `min(0xFFFF, (x·gain + 100·offset)
    >> 14)`, cal 16358/15846/74/959, identical in every ZS44A image. At most
    +50 µs and zero above 1.78 ms. On 700 cc injectors more of idle and
    light load falls below 1.78 ms, so it acts on more cells; whether the cal
    should change with them is a supercharger-build question (the values
    describe the injector, not the engine). In the firmware doc, `rom_map.yaml`
    (`short_pulse_gain_a/b`, `short_pulse_offset_a/b`) and
    `src.analysis.injector_pulse.short_pulse_linearize` with tests. Follow-on
    (Deep): the simulator still refuses short pulses as
    `short_pulse_undecoded` (`paired_scenarios.py`); applying y in the plant and
    renaming that reason is an E07 modelling change.
  - [x] Follow-on (desk), 2026-12-16 with E09.9: the paired plant meters y
    (`injector_pulse.final_pulse`, read through the rom map), and
    `short_pulse_undecoded` is renamed `short_pulse_below_plant_floor`. It now
    means a metered pulse below the frozen plant's identified floor, since the
    correction itself is decoded. `short_pulse_undecoded` remains only for a
    calibration read without the map. The words are editable levers;
    `short_pulse_linearize` wraps at 32 bits as `mul.l` does. Tests:
    `tests/test_injector_levers.py`, `tests/test_injector_pulse.py`. The truck
    read above is still owed, so F01.4 stays open.

- [ ] **F01.5 Fuel cut.** The rev limiter (`0x04F768`) and the stationary
  high-load cut (`0x04F6A4`) are traced. Open (`uncovered: fuel_cut_paths`):
  every writer of `0xFFFF26B8` and where it sits in the cycle, the decel-cut
  trigger and its recovery (the BFS decel-cut curves are all zero, so it is
  not BFS-based), the item-`0x30` limp cut, and the flag `0xFFFF2841` bit 1
  that selects the lower rev limit.
  - *Answers:* predicting cut and re-entry instead of reading them; the lean
    spikes at closed-loop re-entry that the light-load trim cells carry
    (N01's noise floor).
  - **Accept:** entry and exit conditions listed with their thresholds, and
    checked against `0xFFFF26B8` on one logged drive.
  - [~] 2026-11-12: entry traced, exit partly. The only writer of
    `0xFFFF26B8` is `0x04F240`, main entry 29, before the fuel task (37).
    - **Decel cut** `0x050130`: idle flag `0xFFFF2833` bit 4 plus
      `0xFFFF2835` bit 4, and rpm above curve `0xD379` on coolant. Warm, that
      is 1,800 rpm, or 1,400 rpm on the moving path (curve `0xD3AD`); 3,000
      cold. No hysteresis. Identical on all seven images.
    - **Checked against the captures' fuel-cut sentinel** (ten drives, 1,884
      cut reads). No closed-throttle read below 1,300 rpm cuts, and 66 % at
      or above 2,000 rpm do. So `0xFFFF2835` bit 4, or a delay, still gates
      entry.
    - **Dead on this calibration:** the zone cut `0x050000` (tables zero, zone
      flag never set) and the BFS decel curves.
    - **Protection cuts listed:** overheat above 2,200 rpm, stationary
      high-rpm, and the diagnostic limps.
    - **Not done:** `0xFFFF2835` bit 4, `0xFFFF282B` bit 6, the limp flags'
      meanings, and the same-window truck check. Firmware doc: "The cut mask
      and the decel cut".
    - [x] 2026-12-26: `0xFFFF2841` bit 1, the lower rev limit's switch, is
      dead on this calibration. One writer (`0x064248`), gated by cals
      `0x8ADE` bit 7 and `0x86DB` bits 7 and 6, which hold it clear in all 14
      ZS44A tune files. Raising the limit takes the cut and resume words
      only. Firmware doc: "The alternate rev limit is dead".
    - [x] 2026-12-26: the re-entry group. A decel cut waits 1.02 s (0.82 s from
      3,000 rpm), then resumes at 1,500 rpm, or 1,200 with `0xFFFF282B` bit 6
      set, three cylinders first for 0.15 s. Checked on three drives. Firmware
      doc: "How a decel cut starts and ends".

## Spark

- [ ] **F01.6 The rest of the final timing chain.** `0xFFFF27C6` is computed
  and `0xFFFF279A`'s inputs are known. Still open (`uncovered:
  timing_final_chain`): no node writes `0xFFFF11CB` (intake-temperature term,
  source `0xFFFF2BD0`), `0xFFFF27C4` or `0xFFFF1203`; the `0x04E5B0` slew; the
  gating flags of `0xFFFF1766`; inside `27C6`, `0xFFFF26E8` and the
  `175C`/`1736` corrections; and the unnamed words `174A`, `1D3E`, `1344`,
  `2334`, `272A`, `62B4`, `1215`, `9932`.
  - *Answers:* absolute ignition timing from the ROM (E05.4), not only the
    change a trim edit makes; how much timing the ECM pulls for intake
    temperature, which decides what a post-intercooler IAT signal does to
    spark after the build.
  - **Accept:** `ignition_chain_unmodelled` names nothing but the knock term;
    the chain reproduces DID `0x1107` at hot idle and steady cruise.
  - [~] 2026-11-12: every former argument now has a writer. Only the knock
    branch (F01.7) is left. Firmware doc: "Ignition timing chain: the
    remaining terms".
    - **Intake temperature** (`11CB`, `0x04D8FC`): 0 below IAT 46 °C,
      +0.11°/°C above 30 °C, capped at 7° from 94 °C, off idle only. It comes
      off the trim term.
    - **Zero or constant on this calibration:** `1D3E` = 0x40 (cam error
      term, neutral below 120 °C coolant); `1344` and `2334` = 0 (map
      `0xAEF4` and curve `0xE584` all zero).
    - **Transient:** `272A`, a post-coast retard (−20 floor).
    - **`1215` is not knock.** It is the larger of the torque-reduction retard
      `2798` and the decel fuel-cut retard `27BE`.
    - **Scan tool:** `62B4` is the ±2° stored adjustment (record 0x74), and
      `9932` the service-0x30 active-test retard.
    - **RAM catalog:** `1344`, `1215`, `11CB` and `1D3E` corrected.
    - **Not done:**
      - the twin nodes for these terms, so `ignition_chain_unmodelled` still
        lists the chain;
      - the `0x1107` comparison, which needs one truck window set (listed in
        the model's `next_evidence`);
      - `26E8`/`175C`/`1736` inside `27C6`, the `279A` ramps and the enable
        flags.

- [ ] **F01.7 Knock control's response (operator decision first).** The
  knock work so far is observation only by choice: sensors, levels, the fault
  path, HI DET and the fallback are decoded; the retard step per event, the
  recovery rate and the threshold tables are deliberately not recorded.
  - *Answers:* how much margin the ECM takes back on its own under boost, and
    how fast it returns it.
  - **Accept:** the operator says whether to open it. If yes: the response
    law is in the firmware doc and matches `0xFFFF1254` on a logged knock
    event. Fix KS1 first (P0328); the truck is in fallback and shows no
    normal knock control to check against.

## Air and throttle

- [x] **F01.8 The MAF curve and the MAF-fault fallback.** The MAF transfer
  curve `0xE27E` is not in `rom_map.yaml` (E09.8). The airflow pipeline is
  decoded but stateful. The fallback table `0x95E5` (item `0x114`) has one
  unidentified axis input (`b107F`).
  - *Answers:* the main lever for the cone intake and new MAF housing; what
    the engine runs on if the MAF signal is lost.
  - **Accept:** `0xE27E` is a declared, editable table with a verified axis;
    the fallback's second input is named.
  - [x] 2026-11-12. Firmware doc: "The MAF curve and the MAF-fault fallback".
    - **The curve.** `rom_map.yaml` `maf_transfer_curve` is editable and
      verified: 64 be16 cells, entry *i* at MAF A/D word 16 *i* (0.078 V
      nominal), cells in the airflow word (149/25,600 g/s).
      - The axis is implicit, from the lookup's step, so it is stated in the
        entry's evidence. The schema has no implicit-axis field.
      - Checked against the 2026-09-17 sweeps: DID `0x1209` ÷ curve(DID
        `0x1204`) has median 1.0000 below 8 g/s, and 1.007 above 16 g/s,
        where purge adds.
    - **The model.** `airflow_qa` cites the curve, so the classifier names the
      lever (blocked on `airflow_qa`, E09.8). The "unmapped byte" tests and
      the dashboard fixture moved to `0xE584`.
    - **The fallback.** Its second input is `0xFFFF107F`, the PID `0x45`
      relative throttle position. Its rpm bands end in a fuel cut at 2,400
      rpm, the FSM's MAF fail-safe.

- [x] **F01.9 Throttle area units.** The area curve (axis `0xDD94`, values
  `0xEE6A`) is used both ways: by the air model that makes the Fuel Comp load
  byte and by the torque-to-throttle path. Its absolute units and the
  displacement factor (158) are unconfirmed.
  - *Answers:* what the 75 mm throttle body changes. The same target area
    will pass more air than the ECM expects, in both paths.
  - **Accept:** the units are pinned from a second calibration or program
    (another VQ40 or VQ35 image with a different throttle body), or the item
    is closed as not settleable at the desk with the truck measurement named.
  - [x] 2026-11-12: closed as not settleable at the desk. Firmware doc:
    "Throttle area units: not settleable at the desk".
    - **Why.** Every image is one program and calibration lineage, and the
      code applies no physical constant to the area or to 158.
    - **The swap does not need the unit.** Both paths are wrong by the ratio
      of new to old effective area at each sensor reading, which is
      measurable.
    - **The measurement that would pin it:** a choked-flow window of
      `0xFFFF2C32`, `0xFFFF63FC`, MAF, baro and IAT at idle and on closed
      coasts. That gives Cd·A mm² per count.

- [x] **F01.10 Idle speed control.** Only the integrator and the learned
  value appear (`w63FC = min(w3CB2 + w5EA6, 1185)`). Nothing recorded: the
  target idle speed and its coolant, A/C and electrical-load steps, the
  feedback law, idle spark feedback, and the learning conditions.
  - *Answers:* what "idle air volume learning" needs to complete after the
    throttle body swap, and what an idle that hunts afterward is doing.
  - **Accept:** target, feedback and learning conditions listed with
    addresses; the learned word is a catalogued RAM channel.
  - [~] 2026-11-12: the idle-air half is done. Firmware doc: "Idle air: the
    throttle-area correction and its learning".
    - **What `w63FC` is.** The integrator `0xFFFF3CB2` plus the learned
      `0xFFFF5EA6` form a throttle-area correction. It matches the throttle
      model's area to the area the measured air implies. It is not an rpm
      loop.
    - **Decoded:** the feedback law, its enable conditions (`0xFFFF480B`
      bit 4), the learning step, the IAVL procedure (700 calls at double
      gain), and non-volatile persistence (records 0x71/0x72). Only the
      integrator persists; the learned term restarts each power-up.
    - **Catalogued:** `mem:ECM_IDLE_AIR_*` (four channels, hypothesized).
    - **Not done:** the idle speed controller (target rpm and its steps) and
      idle spark feedback.
  - [x] 2026-12-10: the idle speed half is done at the desk. Firmware doc:
    "Idle speed: target, rpm feedback, learning and idle spark".
    - **Target.** The raw target `0xFFFF26EE` comes from `0x042C1E`, and
      `0x04410A` ramps the used target `0xFFFF26BD` toward it (rpm/12.5).
      - The base is curve `0xD3F5` on coolant: 1,250 rpm at −40 °C,
        1,200 rpm at 30–50 °C, 700 rpm at 60–70 °C and 625 rpm from
        80 °C.
      - An after-start factor `0xFFFF27C8` of up to 1.5 multiplies it.
      - Floors: A/C on 725 rpm (625 rpm at low refrigerant pressure); a
        stored adjustment `0xFFFF38DA` (EEPROM record 0x74) of
        625 + 12.5 × n rpm for n ≤ 20; low battery stage 3 (≤ 11.92 V)
        800 rpm; faults 1,000 rpm; item 0x49 800 rpm.
      - An idle-up ladder adds up to 800 rpm.
      - It ramps one count per 50 timer counts (about 244 rpm/s), or per
        10 after a switch change.
      - No electrical-load step other than the battery-voltage one; the
        step tables `0xD35C`–`0xD36C` are zero.
      - No vehicle-speed step: `0x042C1E` reads no speed word. `282A` bits 1 and 2,
        a debounced switch inferred to be the clutch or neutral switch,
        select alternate A/C floors and idle-timing curves.
    - **Feedback** (`0x045730`). Integral only:
      - a 12.5 rpm deadband, and no action while rpm already approaches a
        reference `0xFFFF120E` (`0x041F5C`) that decays toward the target
        by 27/256 per call;
      - outside it, an accumulator of 3,204 (cal `0x90F6`) minus |error|
        per call steps the integrator one count;
      - a droop-catch term (curve `0xD599`) is added on undershoot;
      - limits −14..256; anti-windup at the demand's 0/0x610;
      - enable `0xFFFF283E` bit 6 (`0x041D90`).
      - The output `0xFFFF1274` feeds the idle air demand `0xFFFF126E`
        (`0x048410`; × the barometric factor `36E4`, clamped 0x610). The
        demand reaches the throttle target through `0xFFFF13B6`.
    - **Learning** (`0x044A1A`, `0x044C9E`):
      - conditions: rpm within ±50 rpm of a target at its plain warm base,
        A/C off, fan off (inferred) and four flags, held 0.26 s;
      - update: 0.32 × the 32-event mean of `1274`, clamped ±8 counts
        (±100 in the first, fast phase) and to `0xFFFF6548`..+950;
      - stored at `0xFFFF52C8` (EEPROM records 0x75/0x4F), floor `6548`
        (records 0x73/0x4E). These are two of F01.11's unidentified
        record pairs.
    - **Idle spark.** There is no rpm-error feedback. `0xFFFF27C3` =
      curve `0xCF13`/`0xCF1B` on rpm (flat 10° from 400 to 2,000 rpm),
      plus coolant curve `0xCCBF` (15 → 5°), plus a transition hold and a
      cam term. Warm idle PID 0x0E reads 17.0° with p10 = p90 over 1,369
      reads while rpm wandered (2026-10-10T171856).
    - **Session check** (Mode 01 idle rpm against curve `0xD3F5`):
      - Cold 20–50 °C (2026-10-04T190056, 161 reads): median residual 0,
        p10..p90 −12.5..+12.5, exactly the deadband. This is the known
        answer.
      - Warm idle in four sessions runs 750–762.5 rpm against the curve's
        625. This is unexplained by data. It is predicted to be
        `0xFFFF38DA` = 10 or 11.
    - **Catalogued:** `mem:ECM_IDLE_TARGET`, `_TARGET_RAW`,
      `_TARGET_ADJUST`, `mem:ECM_ISC_AIR_DEMAND`, `_OUTPUT`, `_LEARNED`
      and `_LEARNED_FLOOR` (hypothesized, in no profile).
    - **ROM map:** ten tables (target curve, A/C, adjustment, battery and
      fault floors, ramp periods, droop catch, three idle-timing curves),
      `tests/test_rom_map.py` green.
    - **Owed:** a warm-idle read of `26BD`, `26EE`, `38DA`, `1833`,
      `1274`, `52C8`, `6548` and `126E`, A/C off then on. The feed-forward
      terms of `0xFFFF193E` and `19FA` are not decoded.

- [ ] **F01.11 What a flash or a battery disconnect clears.** LTFT is known
  to reset on both. Whether throttle closed-position and idle air learning
  survive is unknown (vehicle skill), and the loss condition of the inverted
  backup copy is not decoded (`engine_sim_contract.yaml`).
  - *Answers:* which relearn procedures a flash actually requires.
  - **Accept:** the backup-RAM validity check and its consumers are listed;
    one before/after read across an operator flash confirms it.
  - [~] 2026-11-12: the desk half is done. The read across a flash is owed.
    Firmware doc: "What a flash or a battery disconnect clears".
    - **The check.** The battery-backed block is `0xFFFF4C10`–`6AC7`. It is
      guarded by a signature (`6ACA` = `0xAA55`), a clean-shutdown marker
      (`6ACC` = `0x6997`) and a byte sum (`6AC8`).
    - **Without the marker**, the block survives only if three tests pass:
      trim maps in range, `52DA` in range, and seven complement pairs
      intact. Otherwise `0x0276D6` zeroes it and restores from the EEPROM.
    - **Why a flash clears it.** UpRev's `34 80` makes the ECM's own
      download entry (`0x035784`) zero `0xFFFF1000`–`6AC7`. At the restart
      the zeroed trim maps fail the range test, so the flash ends exactly
      like a battery disconnect.
    - **Reset:** both 8 × 8 learned trim maps and all trouble-code and
      readiness state.
    - **Restored from the serial EEPROM** (as saved at the last key-off):
      the throttle closed positions, the pedal released positions
      (inferred), the idle-air integrator, and the VIN (inferred), with
      three unidentified words.
    - **Answer:** a flash needs no throttle, pedal or idle-air relearn, only
      LTFT time. A throttle-body swap still needs both relearns, because
      the old values are restored.
    - UpRev's `A0 84 D8 F0 0D` writes EEPROM record 0xD8 = 0xF00D
      (inferred), a marker the ECM never reads.
    - **Owed (truck):** at KOEO, read the list at the end of the doc
      section before the next flash, after the flash, and after its key
      cycle.
      *Before-flash read taken 2026-12-27 on `ZS44A-20261226-4`, KOEO, 15 °C*
      (`raw_koeo_144716.json` in `~/canary-data/analysis-scripts/2026-12-27/`): `6AC8` = `793e`, `6ACA` = `aa55`;
      `4C72` = 0x0064, `4C74` = 0x0063; `618C` = 0x009D, `618E` = 0x009A;
      `5EA0` = `ffb0`, `52C8` and `6548` = `ffbe`; `6958` = 0x02; every cell of
      both trim maps neutral (0x6400). A learned map would make the comparison
      stronger: with every cell already neutral, only the restored words can
      show a change. The two reads after a flash are still owed.

- [x] **F01.12 Barometric pressure: when it updates.** The chain is traced
  (`0xFFFF4C30` from a slew-gated slow filter, PID `0x33` from it). That the
  source is the EVAP pressure sensor read while the canister is vented is
  inferred from the fault items that force the default.
  - *Answers:* whether baro tracks a climb from 82 to 63 kPa or holds a stale
    value. It feeds the λ gain, the injector pressure model and a torque
    limit.
  - **Accept:** the update gate is traced; PID `0x33` is compared with GNSS
    altitude over one mountain drive.
  - [x] 2026-11-12. Firmware doc: "Barometric pressure: when it updates".
    - **Chain.** EVAP sensor (AN3 slot 7) → `11A2` → a 1/16 filter `6272`
      (about 0.16 s) → learned `4C60` (`0x03DA8C`, every 10.24 ms).
      - `4C60` copies the filter while within 2.3 kPa, once the hold has
        been clear for 1 s.
      - Larger gaps slew at 1.1 kPa per 102.4 ms.
    - **Gate.** The hold is `0xFFFF4853` bit 0. Its writers are
      `EVAP_purge_control` (through `4858` bit 2 and `47B3` bit 1) and four
      autocoded state machines. That these are the EVAP leak tests is
      inferred.
    - **Persistence.** Baro sits in the battery-backed block. After a flash
      it restarts at 103.6 kPa and settles in about 2 s.
    - **Drives.** 1,377 same-second pairs over 2026-08-06 and 2026-09-18
      (1,688–3,882 m GNSS, 63–83 kPa) track the standard atmosphere at
      0.998–1.018 by altitude band. There is no plateau, and no lag at
      1 kPa resolution: the residual against climb rate has the opposite
      sign to a lag.
    - **Answer:** baro tracks the climb. It is not a stale value.

- [x] **F01.13 Torque limits and who asks for them.** The arbitration is
  traced. Open: the torque-down request `0xFFFF3C36` (`0x07A00C`) and what
  sends it on a truck with no TCM, the baro × rpm and intake-temperature
  limit `0xFFFF37A2` (table `0xB374`, all 1.0 today), the all-gear limp cap's
  inputs (`0xFFFF4856` bit 3, `0xFFFF2B46`/`2B47`, and which received
  messages `0xFFFF41B1`/`41BB` track).
  - *Answers:* what can close the throttle under boost without a code; what
    VDC asks of the engine.
  - **Accept:** each limit has a source, and the limp cap names its CAN ids.
  - [x] 2026-11-12. Firmware doc: "Torque limits and who asks for them".
    - **Torque-down `3C36`.** Only the automatic's transmission frames
      `0x253`/`0x255` feed it: type byte `40F2` (5 = ceiling, 6 = floor,
      7 = both) and values `452C`/`452E` × 5 − 4,000. On this calibration
      the unpackers return at once (`0x8ADE` bit 7) and no slot names the
      frames, so it is 0x7FFF. The shift torque `4764` needs the
      transmission's gear bytes, which stay 0.
    - **Full-load cap `37A2`.** (full-load torque + losses `3C44`) ×
      `0xB374`[baro, rpm] × `0xECAA`[IAT] − losses. Both tables are 1.0
      with zero axes, so the cap is the torque map's last column and never
      binds before full throttle.
    - **VDC.** Frame `0x29E` (checksum byte 7, counter byte 6): byte 0 × 30
      + 1,500 as a ceiling, byte 1 × 2 per call as its ramp, active on byte
      2 bit 4. It becomes `3C6C`, which the doc had called cruise. The
      request bit was never set in 329,698 stored frames.
    - **Limp cap.** `2B46`/`2B47` are the time-since-received counters of
      receive slots 8 and 9, which hold `0x251` and `0x253`/`0x255` on an
      automatic and are empty in ZS44A. The other inputs are disabled by
      calibration or have no writer. It cannot fire here.
    - **Answers.** Nothing in the arbitration reads airflow, boost or baro,
      so none of it closes the throttle under boost. VDC can ask for a
      ramped torque ceiling and has not.
    - Truck reads (confirmation only): `3C36`, `479F` bit 1, `4800`, `4856`
      bit 3, `2B46`/`2B47`, `3C6C`, and `37A2` against the map's last
      column.

## Nothing recorded yet

- [x] **F01.14 The CAN frames the ECM builds and reads.** Trace the transmit
  builders and receive handlers.
  - *Answers:* the exact byte, scale and offset of every ECM-originated
    broadcast signal, replacing statistical bindings in `data/bindings.yaml`
    with code evidence; which received frames the ECM acts on (F01.13).
  - **Accept:** a table of id → bytes → RAM word for every frame, and every
    ECM-originated entry in `bindings.yaml` either agrees or is corrected.
  - [x] 2026-11-12. Firmware doc: "The CAN frames the ECM builds and
    reads". Byte maps for all 8 transmit frames and all 8 receive frames.
    - **Agree:** `ECM_RPM`, `ECM_RPM_23D`, the three coolant copies, and
      `COOLING_FAN_1F9_0` (every bit now named).
    - **Corrected in `bindings.yaml`:**
      - `0x23D` b1 is a pedal position (0.954 × APP1 against DID
        `0x120D`), and b2 is the *target* opening. The second matches the
        enrichment-switch known answer, 223.8 against 223 measured.
      - `0x23D` b6 and `0x231` b0/b3 are signed torques; b0 decodes to −78
        to 363 N·m.
      - `0x29E` b0 is the VDC's torque echo.
      - `0x233` b1–2 are one 16-bit commanded fuel flow (new
        `ECM_FUEL_FLOW_233`; ratio to MAF × φ 31–33 across φ bins).
      - `0x233` b4 is the low byte of rpm.
      - `0x29E` b7 is a checksum and b3 a bit flag.
    - **New bindings:**
      - `ECM_FUEL_USED_COUNTER_551`: the ECM's rolling fuel count, 24.7
        field-seconds per count in all 3 captures.
      - `VEHICLE_SPEED_280`: 0.01 km/h, 10.006 × `0x2D1`.
    - `0x794` broadcasts the lowest-numbered failing DTC (it read P0328).
      `0x23E` is automatic-only and all zeros here.
    - Existing names, scales and trainability were kept, because manifests
      read them.
    - The signed decode followed the same day: a `signed` flag on the
      shared `ByteSlice` and six signed torque bindings in N·m that
      supersede the unsigned reads (firmware doc, "Signed torque
      bindings").

- [ ] **F01.15 Misfire monitor.** Only its DTC items and MIL blink routine
  are noted.
  - *Answers:* whether a per-cylinder crank-speed roughness word exists in
    RAM. It would be a new channel for the anomaly detectors and a
    per-cylinder check that fuel trims cannot give.
  - **Accept:** the roughness and counter words are located and read live at
    idle, or the item is closed with why they are not reachable.
  - [~] 2026-11-12, located; the truck read is owed. Firmware doc: "Misfire
    monitor (F01.15)".
    - Roughness is a six-event history `0xFFFF3F40`–`3F45`, cylinder of the
      newest in `4602`, with the six-event mean in `3F88` (`0x087A0C`).
    - Three detectors feed per-cylinder counters (`3F22`, `3F30`, `3EF8`,
      `3F06`, `3F14`) over 200- and 1,000-revolution windows. The ten-cycle
      EWMA is `3838`.
    - The counters are already read live: Mode 06 MIDs A2–A7. The
      2026-11-11 `MONITOR_RESULTS` sweeps match the firmware's EWMA
      round-up rule.
    - Open (truck): the live idle read of the roughness bytes. The Pi is
      unplugged; listed under "Not disassembly".
    - *Read 2026-12-27* (`raw_idle_*.json` in `~/canary-data/analysis-scripts/2026-12-27/`): 40 reads warming up (59 °C,
      the operator felt a slightly rough idle) and 40 at 68 °C. The bytes sit at
      0x80 as decoded (125–134) and `3F88` read 0x80 every time. Mapped through
      `4602`, every cylinder averages within 0.9 counts of zero in both, so no
      cylinder stands out, and for the same reason the phase rule is not tested:
      it needs an engine with one weak cylinder. No `memory:` channel yet.

- [x] **F01.16 Outputs: fans, A/C cut, alternator, VIAS.** Nothing recorded.
  The FSM gives the VIAS valve as closed from 2,200 to 3,300 rpm.
  - *Answers:* expected-state rules for behaviour models (fan on by coolant,
    A/C cut at full throttle), and the real VIAS switch points, which put
    steps in VE and torque.
  - **Accept:** each output's condition and thresholds listed from the image.
  - [x] 2026-11-12. Firmware doc: "Outputs: fans, A/C, alternator, VIAS
    (F01.16)".
    - **Fan.** Sent as a stage in `0x1F9`. Low at 98 °C (A/C off, under
      40 km/h), else 105 °C. High at 105 °C, on high refrigerant pressure,
      or with a P0500 fault. Stage 2 is unreachable.
    - **A/C.** Cut transiently at 84 % pedal, on pressure out of band by
      rpm, at coolant ≥ 114 °C, and at start.
    - **Alternator.** Targets 13.04, 13.84 or 14.0 V by mode, gated by the
      battery current sensor.
    - **VIAS.** On from 2,200 rpm, with hysteresis to about 3,550 rpm going
      up and 3,350 to 2,000 rpm coming down. Gated by electronic-throttle
      status, not by coolant or load.

- [x] **F01.17 The unidentified curves and maps.** 35 curves with no input,
  118 inferred, and the flash-resident two-dimensional maps.
  - *Answers:* nothing by itself. It is the sweep that finds what the items
    above missed.
  - **Accept:** `~/ecu-re/out/tables_1d.yaml` has no `unknown` input, and
    each curve is assigned to a function in this file or marked unused.
  - [x] 2026-11-12. Firmware doc: "The 1-D curve sweep (F01.17)". All 153
    entries carry an `input` from their call site.
    - Confidence: 121 verified, 30 inferred (one step from a RAM read),
      0 unknown.
    - Two entries are not curves (`0x8681`, `0xDAB3`), and `0xCA52` is
      always read at input 0.
    - Each keeps its consuming function in `callers`.
    - Coolant indexes 57 curves and rpm 22. The variables nobody has named
      yet are listed in the doc.
    - The two-dimensional maps were not swept. They need their own pass
      and are not part of this accept.

## Not disassembly: decoded, waiting on a truck read

These are not listing work. More disassembly will not close them. Each is
tracked where it is named; listed here so they are not mistaken for F01 items.

- Purge α in the pulse chain: read `0xFFFF4698`–`469B` with the fuel window
  (E07.3, E09.11).
- Seven hypothesized timing-chain channels: `0xFFFF15DA`–`15DE`, `17C6`,
  `19CB`, `1B24`, `10EB` with `27C6` and `1A58` (E05.4 (c)).
- First-gear limit word `0xFFFF3C62`, the ratio word `0xFFFF27D2` in steady
  fifth, and the cruise conversion words (firmware doc, "Open").
- Airflow state through throttle steps and purge on/off
  (`uncovered: airflow_pipeline`).
- Air-charge branch state at key-on and crank (`air_charge_branch_state`).
- `mem:ECM_ACTIVE_MAP` stepping when the map switch is used.
- Misfire roughness at warm idle (F01.15): read `0xFFFF3F40` (6 bytes) and
  `0xFFFF4602` together at 5–10 Hz for a minute. Check two things: that the
  bytes sit near 0x80, and that the cylinder phase rule in the firmware doc
  holds (each cylinder's value stays steady when its slot is re-labelled).
  Only then add a `memory:` channel.
- Done 2026-11-12: signed bindings (from F01.14). The flag sits on the
  shared `ByteSlice`, and every decode path honours it
  (`tests/test_signed_bindings.py`). `ECM_TORQUE_ARBITRATED`,
  `ECM_TORQUE_DRIVER_DEMAND` and `VDC_TORQUE_29E` are model features; the
  unsigned `ECM_ENGINE_STATE_A`/`_B`/`_C` are superseded and no longer
  train. A model trained before this keeps serving, logs the three as
  policy violations, and takes up the signed torques at its next retrain.

## Order

F01.1 first: it makes every later "not found" trustworthy. Then by what is
coming:

- **Supercharger build:** F01.3, F01.4, F01.8, F01.9, F01.10, F01.11, then
  F01.6 and F01.13.
- **Simulator and twin:** F01.2, F01.5, F01.6.
- **New instruments for CANary:** F01.14, F01.15, F01.16.
