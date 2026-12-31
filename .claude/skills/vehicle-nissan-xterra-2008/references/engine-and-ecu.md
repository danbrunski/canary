# The VQ40DE and its ECM: specifications, fuel equation, tables, relearns

Read this for "is this reading normal?" on this truck, before advising on any
table edit, and after any flash, battery disconnect, or throttle-body change.
Factory figures come from the 2008 Xterra service manual on disk
(`xterra_fsm/ec.pdf`, the engine-control section). Cite its page when you use
one. Figures measured on this truck override the manual's typical values for
*this* engine, but a disagreement with the manual is worth reporting.

## Contents

- Engine and hardware
- Factory reference values (data monitor)
- The fuel equation as this ECM implements it
- Learned fuel trim: why it reads 0.00 and when it learns
- The supercharger build in this truck's data
- Fuel pressure: the pump and the AEM channel
- ROM tables and what an edit moves
- Relearn procedures
- Common VQ40DE faults and how they look in a log

## Engine and hardware

| | | Source |
|---|---|---|
| Displacement, bore × stroke | 3,954 cc, 95.5 × 92.0 mm | EM-134 (2009 FSM) |
| Compression ratio | 9.7:1 | EM-134 |
| Compression pressure at 300 rpm | 1,275 kPa std, 981 kPa min, ≤ 98 kPa between cylinders | EM-134 |
| Firing order | **1-2-3-4-5-6** (online "1-4-2-5-3-6" is wrong) | EC-34 |
| Bank 1 | cylinders 1-3-5, **RH / passenger side**. The Bank 2 A/F connector is by the brake booster | EM-17, EC-25 |
| Rating | 261 hp @ 5,600 rpm, 281 lb-ft @ 4,000 rpm (sea level) | Nissan 2008 press kit |
| Upstream sensor | **A/F sensor 1**: planar, limiting-current, wide-range, heated ~800 °C, ahead of each manifold catalyst. Reported as λ on PIDs `0x24`/`0x28` (λ + voltage); `0x34`–`0x3B` are not supported. **One sensor per bank behind every λ number:** PID `0x24`/`0x28` λ is the ECM's own computation from the A/F voltage DIDs `0x1225`/`0x1226`. It applies a **barometric gain** (k table `0xD00F`: 112 at 80 kPa, 94 at 63 kPa) before the AFR table `0xE644`. UpRev's AFR skips the gain and reads ~1.5–4.5 % lean on the rich side at this truck's altitudes (firmware, 2026-10-05). CANary's voltage route skipped it too until `e023c740` (B06.7, 2026-10-07), which applies the gain through the ECM's own AFR table (`tests/test_af_baro_gain.py`); the bias remains in UpRev's AFR and in CANary analyses made before that commit. Two consequences: short-term trim controls on this same word, so closed-loop agreement between λ and target says nothing about the sensor; and an independent λ needs an external wideband, which this truck does not have (the AEM gauge is fuel pressure) | EC-141, EC-32, `pid-probe-2026-07-22.md` |
| Downstream sensor | narrowband heated O2 sensor 2, swings 0–0.3 ↔ 0.6–1.0 V | EC-431 |
| Fuel system | **returnless** ("N50 models do not have fuel return system"). Stock: ≈ 350 kPa (51 psi), regulator in the in-tank module, fixed against atmosphere, not manifold (inferred from the in-tank location). **That module is no longer fitted:** the Aeromotive 340 pump assembly replaced it between 2026-10-10 and 2026-10-26 (see "Fuel pressure" below). The ECM still assumes 350 kPa (`0x8A89`) | EC-494, EC-499; `supercharger-build.md` |
| Injectors | Bosch EV14 `0280158007` (Nissan 16600-7S000), ~296 cc/min at 3 bar (≈ 320 cc/min at 350 kPa), 11.1–14.5 Ω. **Replaced by 2026-12-25** with Bosch 62416 = `0280158235`: 500 g/min n-heptane against 213 for stock, i.e. 694 against 296 cc/min on gasoline (its advertised 731 is n-heptane; compare like with like) | EC-500; vendor data |
| Cam timing | continuously variable, oil-pressure driven, **intake cams only**. Base intake opening is 4° ATDC with the phaser off. Maximum phaser travel is not in the FSM | EC-43, EM-134 |
| Variable intake (VIAS) | one solenoid and one power-valve actuator. The solenoid is **ON (valve closed, long path) at 2,200–3,300 rpm**, OFF (open) below and above. The firmware adds hysteresis: closes at 2,200 and opens near 3,550 rpm going up, closes near 3,350 and opens at 2,000 coming down. It has no real warm or load gate, and nothing at idle (`docs/ecu-firmware-analysis.md`, F01.16). Expect VE/torque steps at those four speeds; they are changeovers, not sensor faults | EC-44, EC-432; firmware `0x059818` |
| Knock sensors | two (bank 1, bank 2), on the block in the V. Knock DTCs (P0327/28, P0332/33) do not light the MIL | EC-211/213 |
| EVAP purge | volume-control solenoid is **normally closed** (open with 12 V); vent valve normally open | EC-243, EC-74 |
| Throttle | electronic, coolant-heated body. Stock bore ~70 mm (medium confidence) | EM-25 |

Redline was not found in an authoritative source. The fuel-cut rpm is read
from this ROM's code (rev limiter, under "The fuel equation" below); UpRev can
change it, so read it from the running ROM.

## Factory reference values (data monitor)

FSM EC-432 (SDS at EC-499). Conditions: engine warm, M/T in Neutral, A/C off,
no load.

| Item | Idle | Other point |
|---|---|---|
| Idle speed | **625 ± 50 rpm** (electrical loads off, wheels straight) | |
| IGN TIMING | 13–18° BTDC (SDS: 15 ± 5°) | 25–45° BTDC at 2,000 rpm |
| MASS AIRFLOW | 2.0–6.0 g/s (MAF 0.9–1.2 V) | 7.0–20.0 g/s at 2,500 rpm |
| CAL/LD VALUE | 5–35 % | 5–35 % at 2,500 rpm |
| INJ PULSE-B1/B2 | 2.0–3.0 ms | 1.9–2.9 ms at 2,000 rpm |
| INT/V TIM (B1/B2) | −5 to 5 °CA | ≈ 0–30 °CA at 2,000 rpm |
| INT/V SOL (B1/B2) | 0–2 % | ≈ 0–50 % at 2,000 rpm |
| PURG VOL C/V | 0 % | |
| A/F SEN1 (B1/B2) | fluctuates around **≈ 2.2 V** warm at 2,000 rpm (the "1.5 V at stoich" quoted online belongs to other Nissan sensors) | EC-431 |
| Fuel pressure | ≈ 350 kPa at idle (stock module) | |

These are sea-level, stock-calibration figures:

- **The FSM's "SP" check (B/FUEL SCHDL, A/F ALPHA, MAS A/F SE) is defined only
  at barometric pressure 98.3–104.3 kPa**, 20–30 °C, > 5,000 km (EC-79). It
  cannot be met at this truck's 63–82 kPa. Airflow and BFS read low at altitude
  on a healthy engine, so never call a fault from a reading below the SP band.
- The ranges assume the stock calibration. UpRev K, MAF and timing-trim edits
  move BFS, calculated load, and ignition timing off them by design.
- **No-load fuel cut:** in Neutral above 1,800 rpm the ECM cuts fuel "after some
  time" and restores it at 1,500 rpm (EC-486). A parked rev held above 1,800 rpm
  therefore contains fuel cut. Keep stationary rev sweeps short, or expect λ to
  peg lean.
- **MAF circuit fault fail-safe** (P0102/P0103): the ECM cuts fuel to hold the
  engine at or below 2,400 rpm (EC-463).
- **CONSULT has no knock item** (EC-72–75), and **generic Mode 03/07 never
  report the knock-sensor DTCs** P0327/28/32/33: their report bit is clear in
  this ECM's item config. The knock state lives in RAM and is readable with
  service 0x23: fault flag `0xFFFF479D` bit 7, applied retard `0xFFFF1254`, knock
  event `0xFFFF28AA` bit 2, HI DET `0xFFFF283F` bit 6 (firmware, 2026-10-05;
  `docs/ecu-firmware-analysis.md`, "Knock monitoring").

## The fuel equation as this ECM implements it

Nissan (JECS/Hitachi) ECMs build injection from a *base fuel schedule*: Tp, shown
as "B/FUEL SCHDL" in CONSULT and "BFS" in UpRev, in ms. Nissan's own patents give
the form:

```
Tp = K × Qa / Ne                                   (airflow per rev × injector constant K)
Ti = (Tp + transient corr.) × target φ × (α + αm − 1) + Ts
```

- `α` is the closed-loop feedback and `αm` the learned correction; 100 % is
  neutral. CONSULT's `A/F ALPHA-B1/B2` includes the learned part.
- `Ts` is the battery-voltage (injector latency) term. UpRev models latency
  as a 14 V offset plus a slope.
- UpRev: "MAF × K = BFS", "the theoretical pulse width to hold λ = 1. This is
  NOT the actual injector pulse width." The FSM: "prior to any learned on board
  correction".
- K is a unitless ROM integer (UpRev: never below 10,000). The MAF table is
  a percentage on a fixed voltage axis. **Only the product K × MAF matters.**
  UpRev notes that K × 1.2 with the MAF table × 0.8 runs identically, so
  compare the product between two tunes, never K alone.

**As decoded from this ECM (firmware, 2026-10-05; data-checked, median 1.006 over 5,039 samples):**
- **Trims add, they do not multiply:** `k = 1 + STFT + LTFT`.
- **`Ts` is linear in battery voltage, not a table:** 0.47 ms at 14.0 V plus 0.090 ms per volt below that (`0x8C41`, `0x84F2`).
- **An EVAP purge factor `α_purge`** (`0xFFFF4698`/`469A`, "EVAP purge factor α" in the firmware doc; not the feedback α of the patent form above) cuts the pulse while purge flows: `G_b = BFS·φ·α_purge + wall film`, reset to 1.0 when purge is inactive, clamped to [0.5, 1.0]. The pulse-chain known answer (median 1.006) **holds only with purge off**: on the four post-pump tuning captures of 2026-10-26/27 the same chain reads 1.006 with purge off (n 1,659) and **0.90–0.95 while purging** (settled 0.904–0.944 by drive; D03 measured 0.898 at idle and 0.950 off idle), returning within 2 s of purge ending (E07.3, E09.11). Score the chain on purge-off reads (DID `0x1110` = 0) until α is read live (it never has been), and never run a plant evaluation on a purging read without it.
- **A fuel-pressure factor** `≈ √(350/(350 + vacuum))` multiplies the pulse. The vacuum is *estimated* from load and rpm, never below about 0.2·baro, so the factor cannot see boost.
- **Fuel Comp is applied inside BFS**, before the manifold filter, so a Fuel Comp edit also moves the Target AFR and timing load axes.
- **An injector-flow scaler `0x9254`** multiplies every pulse after BFS without moving any load axis. K moves BFS and every load axis. For the 700 cc injectors the project uses `0x9254` plus new dead-time constants **and the minimum pulse `0x93E0`, an absolute 0.96 ms that `0x9254` does not scale**, with K left alone (`docs/roadmap/supercharger-build.md`, "Injector rescale"); UpRev's own K-first procedure is under "ROM tables" below.
- **DIDs `0x1206`/`0x1207` include `Ts`.** That plus the pressure factor is why they are convex in air charge.
- **PID `0x44` equals φ only while the A/F feedback target is 14.7:** `PID 0x44 = 0x26BE × 0x46AC / 3675`. This is why it dithers in closed loop and reads 0.871 at idle with φ = 1.0. Use `mem:ECM_TARGET_EQUIV_RATIO` for φ.
- **Load axes saturate before the BFS ceiling:** Target AFR and timing top out at BFS 44,019 (`0x9416`). The ceiling `D8B3` is 65,280.
- **Rev limiter:** 6,350 rpm cut, 6,150 resume. That is the NA tunes; `rom_map.yaml` `rev_limiter` read on the running image gives today's (5,500 / 5,300 on `ZS44A-20261225-4` and later). The second pair of words never applies here: its switch, RAM `0xFFFF2841` bit 1, is held clear by cals `0x8ADE` and `0x86DB` in every tune file. The limiter reads its thresholds from the map-slot words `0xFFFFB040`–`46`, which are the same in every slot and in the base (`docs/ecu-firmware-analysis.md`, "Injector pulse chain" → "Fuel cut").

Sources: UpRev *Nissan Tuning Guide* (pp. 10–14, 26–27); Nissan patents
US4967713 and US5615660; FSM EC "B/FUEL SCHDL", "A/F ALPHA". What that means on
this truck:

- **BFS is the load axis for almost everything.** UpRev indexes Fuel Targets,
  Ignition Timing Trim, Cam Phasing, Estimated Torque and Crank Drag (misfire)
  on BFS × rpm. Calculated load (`CAL/LD VALUE`, PID `0x04`) is BFS divided by a
  per-rpm table, so it moves with K too. The exception is **Fuel
  Compensation**, which is indexed on Volumetric Flow Ratio (the throttle's
  flow potential) × rpm.
- The Target AFR table is 8 rpm rows × 8 BFS columns, row-major. Its BFS axis
  runs raw `0x34`–`0x80` (8.76–21.57 ms), rpm breakpoints are raw × 50, and
  `AFR = 14.7 × 128 / raw` (`docs/uprev-rom-table-verification.md`,
  `rom_viewer.yaml`).
- **Closed loop depends on the target cell, but only on the rich side.**
  UpRev says closed loop is active only where the Target AFR cell is exactly
  14.7, and "anything BUT 14.7 the engine will operate in open loop". The
  firmware (F01.2) agrees for rich cells. A lookup ≥ 130 (cal `0x8B39`) moves
  the enrichment multiplier off 1.0, and the trim is then forced to 0 % (not
  frozen). The A/F error in that cell becomes the MAF/K/fuel-comp error
  directly. A lean cell, or 128–129, is gated to φ 1.0 and stays in closed
  loop at 14.7: the edit is ignored, not open-loop. After enrichment, STFT
  stays at 0 % until the A/F is within 0.3 AFR of target or a speed-dependent
  timeout of 0.2–4 s. Each bank's STFT is limited to ±25 % (cal
  `0x8F62`–`0x8F68`). UpRev also documents a *Cold* Fuel Comp table used below
  70 °C coolant (not yet found in the code, F01.3).
- **`0x1208` (`ECM_AIR_CHARGE`) is BFS**, confirmed at raw × 0.00049 ms
  (405/405 rows against UpRev's display) and accepted by the operator as the
  verified BFS on 2026-10-02. It responds to air and to K, not to fuel. Its
  per-gram-of-air ratio stepped +7.5 % at the first Osiris flash (2026-07-26,
  K 1.07), in lock-step with UpRev's own BFS/air. The DID stays in raw counts
  (a deployed-model feature). `derived:BASE_FUEL_SCHEDULE` is the ms channel,
  and `derived:TARGET_AFR` is looked up on it. Idle and light cruise sit at
  ~2.7–4 ms, below the table's first BFS breakpoint (8.76 ms). **The ECM reads
  a BFS below 8.76 ms as the first column, and an rpm above 5,200 as the last
  row** (UpRev's own TARGET AFR, 2026-08-04 logs: 32 of 46 and 62 of 105 rows
  within 0.05 AFR; extrapolation matches 2 and 0). The lookup clamps there
  (`afr_calibration.yaml` `load_axis_out_of_range` / `rpm_axis_out_of_range`,
  P02.15). Rows below 1,200 rpm and above 21.57 ms stay empty, with no
  evidence either way, and so do rows in decel fuel cut (PID 0x44 reads exactly
  0; PID 0x03's 0x04 also covers power enrichment, so it cannot mark cut). Each
  row is looked up on the map of the revision flashed at its timestamp
  (P02.16). The first two UpRev flashes (K edits only) carry UpRev's base map,
  and the stock ZS04C map is not recorded.
  UpRev's "Fuel Target X Trace" reads ≈ 1.48 × BFS
  − 0.09 on six logs (2026-08-08..09-24), so it is not BFS ms. How it lands
  on the table axis is still unverified (`rom_viewer.yaml`).
- **Changing K (or the MAF table) walks every operating point across the BFS
  axis.** The same air now reads a different BFS, so each operating point lands
  in a different column of every BFS-indexed table. Raising K "to add fuel"
  also moves timing trim to higher-load cells, which usually means less advance,
  and can push a cruise point off a 14.7 cell into open loop. The 2026-08-03
  flash changed K (1.05 → 1.06), smoothed the AFR targets, and added spark at
  3000–4500 high load all at once. That is why its spark edit could not be
  measured (`tune_revisions.yaml`). Make one category of edit per flash, and
  compare logs across a K change on **g/s × rpm**, never on BFS.
- **Fix MAF error in the MAF table, not in Fuel Comp.** They sit on different
  axes, and tuner reports tie MAF error hidden in Fuel Comp to timing retard and
  idle bounce (medium confidence).
- **WOT fuel has been edited by two flashes since the "+3 % lean" finding, so
  read the revision.** The old claim ("WOT ran +2–4 % lean on three
  instruments") rested on one A/F sensor per bank read three ways, and the +3 %
  was in-sample: the held-out pulls were inside the 2.5 % noise floor.
  `ZS44A-20261110` cut Fuel Comp at 4,000–6,400 rpm and load byte ≥ 192 (35
  cells, 2.2–5.1 %), taking the error against target at 4,400–5,600 rpm from
  −4.2 / −7.1 / −6.8 % to +1.2 / +0.6 / +0.4 % (negative = rich;
  `data/analyses/2026-11-10-fuel-comp-wot-cut-prediction.md`). `ZS44A-20261111`
  then set the last Fuel Targets column to AFR 12.3 at 4,400 rpm and above
  (`2026-11-11-wot-target-lean-prediction.md`). Delivery above 4,400 rpm is
  within about 1 % of target, and first gear on `-20261111-2` runs ~3 % lean of
  its target while rpm rises 1,100–1,300 rpm/s (not separated from delivery lag
  on rising airflow). K scales fuel by one factor everywhere, so cutting it for
  light load would lean out WOT. **Don't propose a K change for this**; the
  tables do the work
  (`docs/roadmap/tasks/archive/N01-na-rom-response-experiments.md` → "Not now").
- **WOT enrichment is a switch on the ECM's target throttle opening** (≥ 78 % on
  PID `0x11`'s scale; ≥ ~227/255 broadcast pedal where it was first measured) into
  the Target AFR table's last BFS column, overriding the column the BFS lookup
  would pick. `0x1134` holds that active rich target (raw/64 as φ). The code
  confirms it (`docs/ecu-firmware-analysis.md`): the target function at
  `0x055DB2` replaces the lookup's load input with `0xFF`, the last column,
  while a flag is set. The flag switches with +8 counts of hysteresis on a
  value from the 1-D table at `0xCEDB`. **Confirmed live on 2026-10-04:**
  - the flag (bit 0 of RAM `0xFFFF2841`, `mem:ECM_PEDAL_ENRICH_FLAGS`) set at
    broadcast pedal 4.29–4.58 V, and never at or below 3.80 V;
  - while it was set, commanded φ read exactly 1.1640625, the last-column
    value, even though BFS sat mid-table.
  **First gear depends on the revision.** Through `ZS44A-20261111` a calibrated
  torque cap (cal `0x8EBC` = 3,138, armed while the ECM's ratio estimate
  `0xFFFF27D2` is at or above cal `0x9308` = 3,584, i.e. 3.50) holds first-gear
  full pedal to about 40 % throttle from ~1,800 to ~5,600 rpm, so first gear is
  fueled from the load-indexed cells. `ZS44A-20261111-2` (flashed
  2026-11-12T01:02Z) sets `0x9308` to 32,767, above the estimate's clamp (4,696),
  so the gear test never passes: first-gear full pedal is full throttle, reads
  the last column on 14 of 14 gated lookups, and measured AFR runs 12.5–12.9
  from ~4,100 rpm where it was 11.8–12.0
  (`data/analyses/2026-11-11-first-gear-cap-off-prediction.md`,
  `2026-11-12-ratio-estimate-and-full-pedal-lean.md`). Resolve the session's
  revision before reading first-gear full-pedal data. The cap is not a fault,
  not traction control and not a restriction: it is a calibrated gear test with
  no load threshold and no timer, and it holds at every rpm in its band.
  - **Sort full-pedal data by gear** (rpm ÷ wheel speed). On the 0x284 speed
    word that analysis used (0.005865 km/h of ECM speed per count) the bands are
    0.13 (6th), 0.17 (5th), 0.22 (4th), 0.30 (3rd), 0.43 (2nd) and 0.74–0.77
    (1st), rpm per count.
  - **A third trigger caps every gear:** bit 3 of `0xFFFF4856`, set when
    bit 7 of `0xFFFF4785` is set and a per-message counter kept by the CAN
    receive layer reaches 11 (inferred: a received-message timeout; not set in
    normal driving). It is the first read when the truck is down on power in
    all gears with no codes (`docs/ecu-firmware-analysis.md`, "What limits first
    gear"). The other trigger, `0xFFFF2208`, cannot fire on this calibration.
  - The cap value, its threshold and the output-shaft constant `0x91F8` are
    editable entries in `rom_map.yaml` (`first_gear_torque_cap`,
    `first_gear_ratio_threshold`, `output_shaft_speed_constant`). Leave `0x91F8`
    alone: the one consumer that wants it corrected is the disabled cap test.
- **Fuel Compensation** is the second fuel table: 16 × 16 at slot `+0x660`.
  **UpRev's editor labels its axes the wrong way round**; this is verified from
  the code (2026-10-04, `docs/ecu-firmware-analysis.md`):
  - **rpm** is `0xCACD`, which UpRev calls "VFR": raw × 50 = 400–6,400 rpm.
  - **Load** is `0xCB29`, which UpRev calls "RPM": raw 16…255, compared with
    RAM byte `0xFFFF118A` (`mem:ECM_FUEL_COMP_X_INPUT`).

  The k105 "rpm axis 800–12,750 → 800–7,200" edit therefore compressed the
  **load** axis to 16–144. Load above 144 (25 % of a 2026-10-04 drive) now
  reads the last column. That flattened the base table's +5–8 % high-load,
  high-rpm enrichment to about +2 %. `ZS44A-20261004` restored the axis and the
  cells to UpRev's base, so the supposed link to a "WOT lean" is moot: the
  later WOT error was rich, and the 2026-11-10 flash cut Fuel Comp there (see
  the WOT bullet above). Plan any Fuel Comp edit by the code's axes, not UpRev's labels.
  **Reading UpRev's Fuel Comp view (operator check, 2026-10-04):**
  - **The cells are right.** UpRev's 16 × 16 grid matched memory row for row,
    256/256, with rows = rpm and columns = load.
  - **The two axis lists are swapped.**
    - Real rpm of row *i* = the "VFR %" label of column *i* × 128: 3.13 %
      reads as 400 rpm, 50 % as 6,400 rpm.
    - Real load of column *j* = the "RPM" label of row *j* ÷ 128 (as VFR %):
      800 reads as 6.25 %, 12,750 as 99.6 %.
  - **Edits:** to change Fuel Comp's load breakpoints in UpRev, edit its "RPM"
    axis; to change rpm breakpoints, edit its "VFR" axis.
- The RAM map-trace channels (`mem:ECM_FUEL_TARGET_MAP_X_TRACE`,
  `mem:ECM_ENGINE_SPEED_RAM`) are the ECM's *own* coordinates into the Target
  AFR table. The disassembly shows they are exactly the two inputs the code
  passes to the lookup:
  - the load byte at `0xFFFF103E` is compared directly with the raw BFS axis
    bytes;
  - the rpm word at `0xFFFF11D8` counts 12.5 rpm per unit and is compared
    with axis byte × 4.
  Interpolation is bilinear, clamped at the edges.
  `X = min(255, BFS × 128 / 44019)`, where 44019 is UpRev's **Load Point
  Scaler** (at `0x9416`, with a copy in each slot at `+0x760`). One X count is
  0.1685 ms. Both axis mappings are code-verified (W05.1) and recorded in
  `rom_viewer.yaml`: the X byte's raw count (catalog decode undone) against
  the raw axis bytes, rpm against the rpm axis, clamped at the edges. The ROM
  Maps page and the cell-residency endpoint now place the ECM cell. While the
  pedal-switch enrichment flag is set the ECM reads the last load column but
  the X byte keeps its BFS value, so the ECM cell sits off the column read.

## Spark and knock on this ECM

- **There is no base timing table.** UpRev: final timing is
  "RPM → Engine Load → Mass Air Flow → Calculated MBT → Ignition Timing Trim →
  Knock Strength Feedback". MBT is computed by a formula. The Timing Trim
  tables (Main, High Det, Cold; High Octane on some ROMs) are unitless and
  **cannot be converted to degrees**. The only degree-valued outputs are
  `IGN TIMING` (PID `0x0E`) and `mem:ECM_IGNITION_TIMING_RAM`, so a timing
  change must be read from the log, not predicted from a trim edit.
- **Knock control is built into this ROM, and its state is readable from RAM**
  (see above). **On this truck it runs in the knock-sensor fault fallback**
  (fixed −5° target, trim B, no knock loop). The cause is knock sensor 1's
  circuit reading pegged high (P0328), confirmed live 2026-10-08 and reported
  to the scan tool's Nissan code read (`17 FF 00`) since at least 2026-07-27.
  The 2026-08-01 unplug test did not cause it and did not prove the sensor
  intact. Until the KS1 circuit is fixed, timing results describe the fallback,
  not the engine's knock margin (`docs/ecu-firmware-analysis.md`, "Knock
  monitoring"). The HI DET latch `0xFFFF283F` bit 6 also **selects the timing-trim
  table**: B (`+0x120`) while it is set, A (`+0x020`) only when it is clear
  (verified, `0x04E6FE`). Read it live before editing a trim table.
  UpRev's columns: CONSULT has no knock item. Pre-2009
  ROMs expose a loggable *Knock Strength* counter: it jumps negative on each
  event, recovers slowly, and its step size varies by ROM. After too many
  events the *High Det Flag* goes 0 → 1 and the ECM **latches onto the High Det
  trim table**. Log both through any pull that matters. A timing deficit that
  persists across drives may be the latch, not the map. On NA engines, knock
  learning re-advances a large pull over several runs. Whether this ROM also
  interpolates toward a high-octane map was not established.
- The FSM describes knock retard as "designed only for emergencies", i.e. it
  does not operate under normal driving. Treat any sustained Knock Strength
  activity as a finding.

## Learned fuel trim: why it reads 0.00 and when it learns

Every flash and every battery disconnect resets learned trim. A reading of
exactly 0.00 % on both banks is the neutral value (raw `0x80` on the PID `0x07`
scale), not a decode bug or a fault. Learning is not slow and the tune does not
disable it (every learning constant is identical in the UpRev base, k106 and
`ZS44A-20261004`). It is gated on purge
(`data/analyses/2026-11-08-ltft-learning.md`, firmware trace in
`docs/ecu-firmware-analysis.md`):

- **The gate.** The purge accumulator has to cross its threshold within **one
  engine start**: the gate opened about 43 min into the first start of
  2026-11-08, and at that day's steady-cruise fill rate it needs about 32–35 min
  of purging cruise. The accumulator restarts at every engine start, a
  stall-restart with the key on included, so a run of short town drives never
  opens it. A zero spell is a driving pattern, not a fault. (An earlier
  estimate of 20–30 min is superseded by the 11-08 measurement.)
- **Cells.** The warm-idle cell (r0c1) has never learned: purge flow closes the
  idle path on bank 1 and a 30-update cap closes it on bank 2. The near-idle
  cells r0c0 and r1c0 (< 6 g/s) were learned with purge duty 6–30 %, and
  section 7 of the analysis says they most likely carry the ECM's purge
  compensation error rather than a fuel-delivery one.
- **Analysis.** Total trim **adds**: `k = 1 + STFT + LTFT` (firmware;
  `derived:TOTAL_TRIM_B1/B2` is the sum). While LTFT is zero, analysis is
  STFT-only. Split trim by purge state (DID `0x1110`, the PID `0x2E` byte), not
  total trim alone. Visit counts (B1 `0xFFFF5335`, B2 `0xFFFF52F5`) are the
  only observable proof the learner ran.

## The supercharger build in this truck's data

What the build (see `SKILL.md`, boundary 2, for what is fitted) will look like
here. Generic mechanics are in `engine-management` → `air-load-and-boost.md`.

- The HTV1900 is a positive-displacement roots blower, so it holds pressure
  *ratio*. Expect about 21 % less gauge boost at home than a sea-level figure
  (7 psi → ~5.5 psi), and less again on mountain drives (~4.4 psi at 63 kPa).
  That is not belt slip.
- The ECM measures no boost. With returnless fuel and no MAP input, injector
  ΔP falls by the boost pressure and the trims never see it (WOT is open
  loop). The build doc puts it at roughly **10 % lean at 50 kPa of boost** on
  a fixed rail, about 2 % with a 1:1 boost-referenced regulator. It has two
  parts: the √ΔP flow loss alone (5–7 % at 5.5–7 psi, moving with baro) and
  the ECM's pressure factor, which assumes at least 0.2 × baro of vacuum
  that boost removes. Unless the fuel
  system gets a boost-referenced regulator, the TMAP and AEM data CANary
  collects can only reach the ECM as Fuel Targets (rpm × BFS) numbers. That
  table can't see baro or charge temperature. The ROM's commanded φ will also
  read richer than what is delivered, by design. See
  `supercharger-build.md` → "Boosted fuelling without a pressure input" and P5.
- **The ECM's IAT is still inlet air.** Z1's VQ40 manual leaves the kit's MAP/IAT sensor
  unplugged (the 2022+ Frontier kit doesn't), so `INTAKE_TEMP` is not charge temperature.
- **The knock circuit was replaced with the build.** Logs before it carry a fixed −5° at
  load from the KS1 fault, so timing before and after differs by 5° with no map edit.
- **The VIAS solenoid is gone.** P1800 sets with no MIL and hides P0328 on DID `0x120B`
  (`docs/ecu-firmware-analysis.md`, "VIAS"). The 2,000–3,550 rpm changeover steps no
  longer apply.
- **Tunes and results:** `data/analyses/2026-12-25-supercharger-startup-tune.md`, then
  `2026-12-26-boost-fuel-and-throttle-cap.md`, which also holds each tune's frozen predictions.
- **What it measures so far** (tunes of 2026-12-26, about 80 kPa, inlet air 1–16 °C): BFS to 48,000,
  past the tables' 44,019 end, and 183 g/s at 5,112 rpm. The blower moves 16–20 % less air than
  Eaton's map gives for the measured pulleys (85 mm blower; ratio about 1.70), cause not
  established. A torque cap (`0x8EBC`) in every gear, not the pedal, sets the throttle under boost.
- **The TMAP's volts are not kPa yet.** Engine off it reads ratio 0.281 at 79 kPa and 0.287 at 81; the
  published 3 bar curve sits 7 kPa high at both. Boost in the write-ups uses 54–66 kPa/V from
  that point. Engine-off readings at a very different altitude would pin it. Readings before
  2026-12-26T01:28:10Z are a miswired sensor.
- Z1's figures on 93 octane: Level 1 309 whp / 307 wtq, Level 2 350 / 343,
  Level 3 443 / 441 (snippets of Z1's own pages; the Level 2 boost and pulley
  are still unpublished). This truck will run 91 octane, so those figures
  and any timing borrowed from a 93-octane tune are an upper bound, not a
  target.

## Fuel pressure: the pump and the AEM channel

- **The stock in-tank module is gone.** The Aeromotive 340 pump assembly went
  in between 2026-10-10 and 2026-10-26. On the same analog instrument, warm-idle
  rail pressure reads 53.78 psi against 50.79 stock (2026-10-04), +3.0 psi at
  0–10 g/s falling to +1.3 psi at 60–100 g/s (n = 14 at the top band): about
  +2.5–3 % injector flow, not the +7–8 % a gauge-face 48 → 56 psi would imply
  (`docs/roadmap/supercharger-build.md`, F0; `data/analyses/2026-10-27-drive-log.md`).
  The ECM still assumes a fixed 350 kPa. Place a session against the pump as
  well as the flash; the rail also drifts within a drive (55.0 psi falling to
  50.5 over two hours on 2026-11-08, cause not identified).
- **The channel is `sensor:FUEL_PRESSURE`**: the AEM 30-0301's *analog* output
  (psig = 25.00 × V − 12.50) through a USB ADC (`hardware.usb_adc`,
  `data/usb_adc_sensors.yaml`, `docs/aem-fuel-pressure-analog-input.md`), live
  since 2026-10-04. It is not a CAN gauge and not the ECM.
- **Rate.** The v2 firmware (flashed 2026-10-04) streams 503.9 Hz; stored rows
  are the mean of each 5 samples (100 Hz) unless the capture profile sets
  `analog_full_rate` (the `fuel-pulsation` starter does). Before v2 it was a
  plain 100 Hz mean.
- **Bandwidth.** The gauge regenerates its output in steps at ~176 Hz, so
  nothing above ~88 Hz is rail pressure. Average at least 0.5 s for a pressure.
- **Offset.** A +1.8 psi analog-versus-gauge-face disagreement is unresolved
  (the vent check, F0, is still owed), so compare ratios on this one instrument,
  never its absolute reading against another gauge.
- **Which bank.** The fuel line enters on the driver side (bank 2) and loops
  round to bank 1, so the sensor mostly hears bank 2. Don't compare banks
  against it (`data/analyses/2026-10-08-fuel-pulsation-capture.md`).

## ROM tables and what an edit moves

- The calibration is an UpRev tune (`1ZS44A`, stock was `1ZS04C`), kept as
  `.OsirisROM` files. CANary loads and checks those offline
  (`src.analysis.osiris`, `docs/uprev-rom-codec-decoded.md`) and builds
  hash-bound Target AFR edits (`docs/offline-rom-targets.md`). Only the
  operator flashes.
- Table names and axes follow UpRev's *Nissan Tuning Guide*. The rom viewer
  cites Rev 8, pp. 9–10; the public Rev 2 PDF on uprev.com has the same
  structure. Not every ROM version has every table.
- **Five map slots exist, and the engine reads a RAM copy of one.** The
  loaded slot (2 KiB, at `0x0E0000 + 0x800·(n−1)`) runs from a copy in RAM at
  `0xFFFFB040`, and slot 1 is loaded at start-up. Target AFR is read from the
  copy (`0xFFFFB260` = copy + `0x220`), so the calibration's own table at
  `0x00A169` is unused.
- **The map is selected by a switch input, not a command.** The committed
  active map is at `0xFFFFB008`, as 1–5; it reads 0 after a cold boot,
  meaning slot 1 is loaded by default. It is the channel
  `mem:ECM_ACTIVE_MAP`, and it read 0 all through the 2026-10-04 drive. A
  non-zero reading is the only sign the map was switched.
- **What's in a slot, confirmed from the code that reads the RAM copy:**

  | Offset | Table |
  |---|---|
  | `+0x020` and `+0x120` | two 16 × 16 **timing trims** (rpm `0xCC93` × BFS-X `0xCC83`, cells masked `& 0x7F`; the HI DET latch `0xFFFF283F` bit 6 picks one: B `+0x120` while set, A `+0x020` when clear, verified 2026-10-05. `0xFFFF2842` does not) |
  | `+0x220` | Target AFR, 8 × 8 |
  | `+0x260` | a heavily used 16-bit map whose identity is still unknown |
  | `+0x660` | **Fuel Comp**, 16 × 16 (rpm `0xCACD` × load `0xCB29`, the reverse of UpRev's labels, verified from code) |
  | `+0x760` | Load Point Scaler |
  | `+0x762` | **K**, big-endian 16-bit, multiplied into Tp = K · Qa / Ne |

  The k106 "added spark" cells (`+0x09C`) are inside the first timing trim.
- **Flash image layout** (`docs/uprev-rom-table-verification.md`, 2026-10-04
  section, and the "Xterra ECM Flash Map" artifact):
  - boot block `0x000000–0x007FFF`, with vectors at `0x0`;
  - calibration block `0x008000–0x01FFFF`: calibration ID at `0x008204`,
    where the checksum range starts; checksum words at `0x9598`/`0x95A0`;
  - application `0x020000–0x0DFFFF`, with vectors at `0x020004`;
  - UpRev's additions at `0x0DE000–0x0DEFFF`;
  - map slots from `0x0E0000`.
  About 120 1-D curves (8- and 16-entry) are packed at `0x00CC1B–0x00D379`
  and read through two shared routines. Their names come from the variables
  each call passes (`docs/ecu-firmware-analysis.md`).
- Every flash, even the single-byte 2026-09-20 edit, reset LTFT to 0.00 %.
- **Injector swap: UpRev's procedure, and the project's plan.** UpRev's
  documented procedure for larger injectors is K-first: lower K (first cut
  K × old/new flow), enter the new latency line, and retune Cranking Enrichment
  Initial ("the main table when larger or smaller injectors are installed") and
  Injector Minimum. Then set the **Load Point Scaler** to the expected WOT BFS,
  because smaller pulse widths compress the BFS axis and the scaler re-spreads
  it (don't hand-edit axis values). **This project plans the other route:** the
  flow scaler `0x9254` with new dead-time (`0x8C41`/`0x84F2`) and short-pulse
  (`0x9120`–`0x9126`) constants, so K and every BFS-indexed table stay where
  they are (`docs/roadmap/supercharger-build.md`, "Injector rescale"). A larger
  MAF tube or cone intake goes the other way: raise K, then rework the MAF
  curve under load against a flat "AFR test" target table.
- UpRev-only log channels: Target AFR, Knock Strength, High Det Flag, Injector
  Duty Cycle. Nissan-standard channels include A/F correction B1/B2 and BFS.

## Relearn procedures

From FSM EC-19–22. The FSM lists these triggers:

| Learning | Required when | Manual procedure (no CONSULT) |
|---|---|---|
| Accelerator pedal released position | pedal sensor or ECM connector disconnected | Pedal fully up. Ignition ON ≥ 2 s → OFF ≥ 10 s → ON ≥ 2 s → OFF ≥ 10 s. |
| Throttle valve closed position | throttle actuator or ECM connector disconnected | Pedal up. Ignition ON → OFF ≥ 10 s, listening for the throttle valve to move. |
| Idle air volume | throttle actuator or ECM **replaced**, or idle speed/timing out of spec | See below. |
| Mixture ratio self-learning clear | after a fuel-system repair, when the learned value is wrong | CONSULT "SELF-LEARNING CONT → CLEAR". Generic-tool substitute (EC-179): unplug the MAF, idle ≥ 5 s, reconnect, confirm P0102 with Mode 03, erase with Mode 04. |

**Idle air volume learning.**

- Preconditions: battery > 12.9 V at idle, coolant 70–100 °C, Neutral, electrical
  loads off, wheels straight, stopped, and about 10 min of driving first when
  done without CONSULT.
- Steps:
  1. Do the two learnings above, then warm the engine.
  2. Ignition OFF ≥ 10 s.
  3. Ignition ON, pedal up, wait 3 s.
  4. Fully press and release the pedal 5× within 5 s.
  5. Wait 7 s, then hold the pedal down ~20 s until the MIL stops blinking and
     stays on.
  6. Release within 3 s.
  7. Start the engine and idle 20 s.
  8. Rev 2–3 times and confirm 625 ± 50 rpm and 15 ± 5° BTDC.

What the FSM doesn't cover:

- **A battery disconnect is not a listed trigger** for any of these. It clears
  diagnostic memory within 24 h (EC-60) and, on this truck, the learned fuel
  trim (`labelled_events.yaml`).
- **The FSM says nothing about reflashing.** The firmware does (2026-11-12,
  `docs/ecu-firmware-analysis.md`, "What a flash or a battery disconnect
  clears"; a read across a flash is still owed):
  - An UpRev flash re-initialises the battery-backed RAM exactly as a battery
    disconnect does. Learned fuel trim and all trouble-code state start
    over.
  - The ECM then restores the throttle closed positions, the pedal released
    positions and the idle-air learning from its serial EEPROM, as saved at
    the last key-off. So neither event needs the three learnings above.
  - The exceptions are an EEPROM fault (P0605) and a disconnect made before
    the after-run save finished. Key off, and wait for the ECM relay to drop
    before disconnecting.
- **Clearing learned trim, in the code.** Both FSM routes reset the trim
  maps, by two separate mechanisms:
  - CONSULT's clear sets a one-shot (inferred to be K-line `31 06`).
  - The MAF-unplug substitute works because a failing MAF item resets each
    bank's map to 1.0.
- **The 75 mm throttle body is an ECM-visible part swap.** Do all three
  learnings after fitting it. UpRev also says a larger throttle needs its
  "Throttle Opening Area / Duct Area Calculation" table recalibrated; the
  throttle's flow potential is Fuel Comp's x axis.

## Common VQ40DE faults and how they look in a log

- **P0171/P0174 (lean, both banks).** The FSM checks in this order (EC-181):
  1. Exhaust leak **ahead of the manifold catalyst**, i.e. upstream of the A/F
     sensor. It reads lean, so trims go rich with no intake fault.
  2. Intake leak after the MAF, including the PCV hose connection.
  3. A/F sensor circuit.
  4. Fuel pressure, pump, filter, regulator.
  5. MAF (against the 2.0–6.0 / 7.0–20.0 g/s reference, altitude permitting).
  6. Injectors.

  Cracked intake boots and PCV hoses are the usual forum finds. The trim-shape
  method in `engine-management` separates leak from MAF from fuel pressure.
- **P0101 (MAF range/performance)** sets on a high reading at light load or a
  low reading at heavy load (EC-106).
- **P2A00/P2A03 (A/F sensor 1 range/performance)** is a sustained lean or rich
  shift. The FSM's causes include fuel pressure, injectors, and intake leaks, not
  only the sensor (EC-386).
- **Secondary timing-chain whine** is covered by NTB09-128a (2005–2010 N50): a
  high-frequency buzz rising with rpm, fixed by replacing both secondary chains
  and tensioner shoes. The TSB names no DTC. Late-stage wear is linked to
  cam/crank correlation codes in forum reports (low confidence).
- **P0011/P0021 (intake cam timing)**: check the oil level first
  (NTB06-079a). The phaser is oil-pressure driven, so low oil shows as
  commanded-vs-measured cam tracking error at hot idle.
- **P0443 (purge flow while commanded closed)**: NTB08-059 covers the 2008
  Xterra, and the fix is an ECM reprogram. Whether the UpRev base ROM includes
  it is unknown.
- **Manifold catalysts** can crack or break up (P0420/P0430; forum-level).
- **Radiator ATF cross-contamination** affects automatics only. It is **not
  relevant** to this manual truck.
