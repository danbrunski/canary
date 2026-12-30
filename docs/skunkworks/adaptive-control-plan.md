# Skunkworks — adaptive fuel and spark: control model and shadow-mode plan

> Same standing as [adaptive ECU control](adaptive-ecu-control.md), which this note
> extends. Shadow mode (sections 6 and 7) writes nothing to the ECM and transmits
> nothing new. Everything past it needs the operator's decision first (section 8).

Written 2026-12-30, after two clean drives on `ZS44A-20261228-2`. The operator asked
whether CANary could enrich the mixture as temperatures rise or knock is detected,
which algorithms it would run, by how much it would trim for altitude, temperature and
manifold pressure, and what belongs in the ECM against the Pi.

## 1. Short answers

- **Yes, and spark should lead.** One degree of retard buys about as much knock margin
  as 7 °C of charge cooling. Enrichment is the weaker lever at 11.7:1; its main job here
  is to hold exhaust temperature down while timing is pulled.
- **The model is a proven range plus margins.** A tune is proven only where it has been
  driven clean: so far, charge air to 34 °C and manifold pressure to 114 kPa. Outside
  that range the controller adds margin in proportion to the distance outside. Clean
  drives widen the range. Knock narrows it.
- **Sizes (starting values, section 4):** 1° of retard per 7 °C of charge temperature past
  the proven range, 1° per 3 kPa of manifold pressure past it, 1 % more fuel per degree
  pulled. Capped at 6° and 6 % (11.7 → 11.0:1).
- **Altitude is protection, not tuning, so it goes in the ECM first** (operator,
  2026-12-30). At sea level the same pedal moves 23 % more air than anything driven so
  far. The ECM reads the barometer itself and has an unused torque limit map on it
  (section 4).
- **The ECM keeps everything fast and everything that must survive a dead Pi.** The Pi
  measures, predicts, learns and explains.
- **The ECM's fallback timing table was identical to its normal one** (section 5).
  `ZS44A-Tuned-20261229-1` (built, not flashed) lowers it 3° in boost and moves the
  latch threshold so 3° of held knock retard below 3,000 rpm selects it. Until then
  only a knock-sensor fault does.

## 2. What the stored drives show

17 boosted captures, 2026-12-26 to 12-29, 3,798 same-instant points at 10 kPa of boost
or more (`~/canary-data/analysis-scripts/2026-12-30/charge_conditions.py`, through
`src.analysis.charge_air`). Barometer 80–83 kPa throughout.

| Quantity | 5th pct | Median | 95th pct | Max |
|---|---|---|---|---|
| Inlet air (ECM's IAT), °C | 0 | 8 | 15 | 25 |
| Charge air after the intercooler, °C | 17.5 | 29.2 | 46.4 | 49.1 |
| Charge minus inlet, °C | 12.9 | 22.2 | 36.5 | 40.1 |
| Manifold pressure, kPa absolute | 96.6 | 107.4 | 114.5 | 123.2 |

- **Pressure ratio at full pedal above 3,500 rpm is 1.35–1.41** (514 points, median
  1.38). A roots blower holds ratio, not pressure, so manifold pressure follows the
  barometer.
- **The rise over inlet varies by drive, from 10 to 36 °C.** The 12-26 drives ran
  31–36 °C over inlet; the two 12-29 drives ran 16 and 19. The intercooler loop's state
  moves charge temperature as much as the weather does, and the ECM sees none of it:
  its IAT sensor reads inlet air.
- **Within a pull charge temperature climbs slowly:** median 3.3 °C, at most 9.7 °C, over
  pulls of 3 s or more (54 pulls). A one-second controller is fast enough for it.
- **The current tune's proven range** (two drives, 403 points in boost): charge air
  22.6–33.7 °C, manifold pressure to 113.6 kPa, inlet air 6–13 °C at 81 kPa.

**What a summer day does.** With 35 °C inlet air and the measured rise, charge air would
be 57–71 °C: 23–37 °C past the proven range. A failed intercooler pump adds about 20 °C
more on any day.

## 3. The control model

Three layers, each slower and less authoritative than the one before.

| Layer | Reacts in | Where | Algorithm |
|---|---|---|---|
| Knock feedback | One engine cycle | ECM (exists) | Detect, step retard, hold, slow restore |
| Feed-forward margins | 0.1–1 s | ECM, from measurements the Pi sends | Tables of retard and enrichment on charge temperature and manifold pressure |
| Learning | Minutes to weeks | Pi | Proven range, knock-rate test per cell, fuel-quality scalar, intercooler model |

**Layer 1 is Nissan's and stays.** Every production controller does the same five
things: detect against a tracked noise level, retard by a step, hold, restore 10–100
times slower, and often keep a long-term adaptation.

**What this ECM's layer 1 does, read from the knock task on 2026-12-29** (code, not
measured):

- One retard for all cylinders: about 1.2° per knock event, recovering at about 5° per
  second, limited to 9° (6° above 6,000 rpm, none below a base fuel schedule of about
  16,400).
- Its "learned" retard is the last retard below and above 3,000 rpm, kept while knock
  control is paused and cleared at engine stop. Nothing lasts past a key cycle.
- The HI DET latch that selects the second timing table cannot be set by knock on this
  calibration (section 5). Its input follows only the below-3,000 rpm word.
- **So the ECM has no lasting response to knock.** After each event it is back at full
  timing in a quarter of a second. The lasting stage is either the latch, with its
  threshold moved, or the Pi's layer 3.
- **The Pi misses short events.** The `tuning` capture reads the retard every 0.50 s, so
  a single event is seen about half the time. "Retard 0 on every read" (2026-12-29) shows
  no sustained knock; it does not exclude isolated events.
- **The better input is already cataloged and not captured:** per-cylinder knock
  intensity and the threshold in force (`mem:ECM_KNOCK_INTENSITY_IDX1`–`6`,
  `ECM_KNOCK_THRESHOLD_IDX1`–`6`). Their ratio is knock margin on every read, with or
  without an event, and it shows whether the sensors hear anything over the blower.

**Layer 2 is what production ECUs do with a sensor this one lacks.** The ECM already
retards on intake temperature: 1° at 46 °C rising to 7° at 94 °C, about 0.11° per °C
(`docs/ecu-firmware-analysis.md`, "Intake temperature retard"). It applies that to inlet
air. The same curve fed charge temperature is most of the feature. Tables in flash are
reviewable, and the flash checksum proves what the ECM holds.

**Layer 3 decides whether the tables are right**, with four estimators:

1. **Proven range.** Per tune, the envelope of charge temperature × manifold pressure ×
   rpm driven with no knock event and delivered mixture inside its band. Margins are
   measured from its edge. A drive widens it only after it has been scored clean.
2. **Knock rate per cell.** Single events are noise, and reacting to each one tunes the
   engine to that day's error. The published stochastic controllers (Peyton Jones et
   al.) hold a target knock *rate* and act only when a likelihood-ratio or cumulative-sum
   test says the observed rate exceeds it. The Pi runs that per rpm × load cell on the
   ECM's retard events. A confirmed cell gets 1° of learned retard, which decays after a
   set time driven clean in that cell, the remedy the knock-learning patents use for
   retard that would otherwise stick.
3. **Fuel-quality scalar.** One number per tank, as GM's octane scalar and Ford's octane
   adjust ratio do. Knock confirmed in two or more cells after a fill-up raises it; the
   next fill-up resets it. It scales the layer 2 margins.
4. **Intercooler model.** Recursive least squares on charge-minus-inlet against pressure
   ratio and airflow gives the loop's effectiveness. It predicts charge temperature
   before a pull and flags a failing pump or an air-bound loop.

**Left out on purpose:**

- **Closing the fuel loop in boost from the Pi.** The factory sensors are good to about
  ±5 % at full load and floor at 10.0:1, and delivery already moves by that much between
  drives.
- **Seeking best torque by perturbing spark** (extremum seeking). It needs a torque
  measurement and perturbs a knock-limited engine.
- **Leaner or more advanced than the flashed tune.** A separate decision (existing rule,
  "Cautious directions first").

## 4. How much: starting values

Literature sensitivities for octane requirement (a guideline table citing SAE 902134
and 922324; the papers themselves were not retrieved): **1 octane number per degree of
spark, per 7 K of intake temperature, and 3–4 per 10 kPa of intake pressure.** So 7 °C of
charge temperature and 3 kPa of manifold pressure each cost about 1° of knock margin.
Nissan's own curve, 1° per 9 °C, agrees. These are priors for a shadow controller to be
scored against, not measurements of this engine.

**Charge temperature**, past the proven 34 °C:

| Charge air, °C | Retard | Extra fuel | Full-pedal AFR |
|---|---|---|---|
| to 34 | 0 | 0 | 11.7 |
| 41 | 1° | 1 % | 11.6 |
| 48 | 2° | 2 % | 11.5 |
| 55 | 3° | 3 % | 11.4 |
| 62 | 4° | 4 % | 11.3 |
| 69 | 5° | 5 % | 11.1 |
| 76 and up | 6° | 6 % | 11.0 |

**Manifold pressure and altitude.** Pressure ratio 1.35–1.41 gives, at full pedal:

| Barometer, kPa | Where | Manifold pressure | Against the proven 114 kPa | Margin by the guideline |
|---|---|---|---|---|
| 63 | 3,900 m | 85–89 | 25–29 lower | 8–12° gained |
| 73 | 2,900 m | 99–103 | 11–15 lower | 3–6° gained |
| 82 | Home | 111–116 | Proven | 0 |
| 90 | 1,000 m | 122–127 | 8–13 higher | 2–5° lost |
| 101 | Sea level | 136–142 | 22–28 higher | 7–11° lost |

- **Going down is the dangerous direction.** The fuel and timing tables are indexed by
  air per revolution and end at a load the truck already exceeds at home (base fuel
  schedule 47,000–48,000 against the tables' 44,019). Below home, 10–25 % more air gets
  the last column's timing and mixture, unchanged.
- **So past the proven pressure the first response is less air, not richer.** Hold
  manifold pressure to the proven maximum with the throttle (the ECM's torque cap did
  this under boost until the 2026-12-27 tunes raised it), then 1° per 3 kPa beyond it. Retard alone cannot cover sea
  level: 7–11° is past any sensible cap.
- **At sea level the fuel ceiling is close.** The ECM cannot ask for more than 65,280
  counts of base fuel schedule. Home peaks at 47,000–48,000; scaled by 101/82 that is
  58,000–59,000 (89–91 %), and −10 °C inlet air against the drives' 8 °C adds 7 %
  (95–97 %). Past the ceiling fuel stops following air and the mixture goes lean. The
  airflow meter has room: 254 g/s against a curve that ends at 362.
- **The ECM can do this without the Pi.** It reads the barometer continuously (PID
  `0x33`), and its full-load torque limit is scaled by a baro × rpm map (`0xB374`, 8 × 8)
  that is flat 1.0 with zeroed axes in every tune so far (`docs/ecu-firmware-analysis.md`,
  "Torque limits and who asks for them"). Filled so the limit falls as 82 / baro above
  about 84 kPa, it would hold air per revolution to what is proven at home. It is an
  ordinary calibration flash. That the map bites as read is unproven; it can be shown
  at home by setting a 10 % cut at 82 kPa for one drive and seeing 10 % less air.
- **Going up gains margin**, but spending it means leaner or more advance, which is
  the separate decision above.
- **Fuel delivery moves about ±1 % with altitude by itself.** The rail is not
  boost-referenced, so injector flow falls as √(350 − boost) / √350: 4.2–4.9 % at home
  (29–34 kPa of boost), 5.2–6.1 % at sea level, 3.2–3.8 % at 63 kPa. Feed-forward from
  measured manifold pressure and barometer; computed, not measured.

**Enrichment is the least certain number here.** Published work shows knock peaking
near λ 0.9 and falling as the mixture richens, with no figure found for degrees gained
per step. By arithmetic, 5 % more fuel cools the charge about 1.5 °C by evaporation
(0.0043 kg of fuel per kg of air × 350 kJ/kg), a fifth of a degree of spark. Evaporation
is not the whole effect, but it shows the scale. So the 1 % per degree above is sized for
exhaust temperature, which retard raises, and is a guess until something measures it.

**Example, a 35 °C summer day at home, healthy intercooler:** charge 57–71 °C, so 3–5° of
retard and 3–5 % more fuel (11.1–11.4:1). On a cold day like the drives so far: nothing.

## 5. ECM or Pi

| Job | ECM | Pi |
|---|---|---|
| Detect knock, retard, restore | Yes, exists | Reads the result at 2 Hz |
| Apply retard and enrichment for charge temperature and pressure | Yes: tables in flash, limits, rate limit | Sends the two measurements, 20–50 Hz, with a counter and checksum |
| Act when the measurements stop or freeze | Yes: substitute a hot value within 2 s | — |
| Limit how far any trim goes | Yes: richer and retard only, 6° and 6 % | Asks only inside those limits |
| Hold manifold pressure to the proven maximum | Yes: torque ceiling | Sets the ceiling, slowly, out of boost |
| Proven range, knock-rate test, fuel-quality scalar | — | Yes |
| Intercooler model, pump-failure warning | — | Yes |
| Record what was applied | Counters readable by `0x23` | Reads them back into the session |

**Send measurements, not commands** (existing rule). The ECM then has the sensors it
lacks, a late frame costs little, and a Pi bug can ask for nothing the tables do not
already hold. Commands are left for slow choices: the learned per-cell retard, the
fuel-quality scalar, the torque ceiling.

**The fallback table, corrected 2026-12-29.** The ECM switches from timing trim A (Main)
to trim B (High Det) while its HI DET latch is set. In `ZS44A-20261228-2` the two tables
are byte-identical. `ZS44A-Tuned-20261229-1` (built, not flashed) lowers trim B by 3° at
boost loads. Reading the knock task for that build showed the latch cannot be set by
knock on this calibration: its threshold is −32° of learned retard and the retard limit
is 9°. Only a knock-sensor fault sets it, and that state also holds a fixed 5° of retard.
So through 20261228-2 the table protects a deaf ECM, not a knocking one. The same file
moves the threshold (`0x8E94`) to −3°, inside the retard range, so sustained knock below
3,000 rpm selects the table until the engine stops
(`data/analyses/2026-12-29-high-det-timing-table.md`).

## 6. Shadow mode

The controller of section 3 runs on the Pi, reads what the daemon already collects, and
records what it *would* have sent. It sends nothing.

**Inputs, all in the `tuning` capture today:** charge temperature and manifold pressure
(`sensor:PORT_R1_RESISTANCE`, `PORT_V1_RATIO`), barometer, inlet air, rpm, airflow, base
fuel schedule, throttle, knock retard and flags, timing, commanded and delivered
mixture.

**Output, one row per decision in the session's `shadow_control.jsonl`:** the inputs,
each margin with the rule and distance that produced it, the proven range in force, and
the tune's table id.

**What it can show:**

- How often and how far it would act, by drive and by condition.
- Whether its margins lead the ECM's own retard events when any occur.
- Whether it is quiet when nothing is wrong: no chatter, no trim on a cold clean drive.
- How well the intercooler model predicts charge temperature (a known answer every pull).
- How well the pressure feed-forward predicts delivered mixture across altitude.

**What it cannot show:** that a trim would have prevented knock. Only an applied trim
shows that.

## 7. Steps

Each step states its pass condition before it runs. Stop at any step that fails.

- [~] **S0. Capture knock margin.** Add the intensity and threshold windows to the
  `tuning` capture (two more reads per round). Pass: on one boosted drive, intensity
  moves with load and stays under threshold where no retard is read. A flat intensity
  means the channel or the sensors are not doing what the code says. Do this before
  flashing the latch threshold: a sensor that reads blower noise near threshold would
  trip a low threshold falsely.
  *2026-12-30:* a live read while driving (39 and 44 reads, 2,140–3,050 rpm, load not
  recorded beside it) gave thresholds of 1,175–3,167 that rise with engine speed and
  intensities of −72 to 486, different on every read, with no knock. So the channels
  are alive and at that load the sensors sit well under threshold. The windows are in
  `tuning` from this date (`data/nissan-xterra-2008/capture_profiles.yaml`). Owed: a
  boosted drive after the truck's Pi takes the update.
- [ ] **S1. Known answers first.** The controller, run over synthetic inputs: a charge
  ramp from 20 to 80 °C gives section 4's table; a frozen input gives the hot
  substitute; a burst of retard events in one cell trips the rate test, and the same
  count spread across a drive does not.
- [ ] **S2. Replay the 17 stored drives.** Frozen prediction: no trim on either 12-29
  drive (they define the range); with that range applied to the older drives too, 1–2° on
  the 12-26 drives that reached 46–49 °C; no
  knock learning anywhere (no retard event exists).
- [ ] **S3. The intercooler model.** Fit on the 12-26 to 12-28 drives, predict both 12-29
  drives. Pass: charge temperature within 5 °C on 90 % of boost points. Say whether it
  separates the 12-26 loop state from the later one.
- [ ] **S4. Live, in the daemon.** A bounded task off the collection path writes the
  rows. Pass: no change in dropped records or stalls with it on (H10's measures).
- [ ] **S5. A report per drive** beside the tune's score: time at each margin, the
  largest, the reason, and what widened or narrowed the range.
- [ ] **S6. Warm data.** The first drives with inlet air over 25 °C are the experiment.
  Until then a heat-soaked start (idle after a drive, then a pull) is the nearest
  stand-in; the 12-26 drives suggest it reaches the high 40s.
- [ ] **S7. The gate to anything live.** At least: ten drives scored, two of them warm,
  no chatter, the intercooler model passing, and the operator's decisions below.

## 8. Decisions for the operator

1. **Flash `ZS44A-Tuned-20261229-1`?** Trim B lowered and the latch threshold moved,
   section 5. S0 first: it shows whether the sensors would trip the latch on noise.
1. **Fill the barometer torque map?** Section 4. Needed before any drive well below
   home; nothing else here protects the engine there with the Pi off.
2. **Which way does silence fail?** This note proposes that a missing measurement makes
   the ECM assume hot air, as production ECUs do with a failed sensor. The existing rule
   is "silence returns to map 1", which is the cold-day tune.
3. **Charge temperature by wire or by CAN?** Z1's D41 kit wires its sensor to the ECM's
   IAT input. That needs no code, and it changes every other use of that reading.
4. **Measure exhaust temperature and knock independently?** A thermocouple sizes the
   enrichment. The knock sensors have never reported an event over this blower, so
   nothing yet shows they would.
5. **Is shadow mode roadmap work?** It writes nothing, so it could run as an ordinary
   checklist.
6. **What may change while moving**, and by how much (open since 2026-12-29).

## Sources

- [A Review of the Effect of Engine Operating Conditions on Borderline Knock, SAE 960497](https://saemobilus.sae.org/papers/a-review-effect-engine-operating-conditions-borderline-knock-960497)
- [Octane requirement sensitivities, guideline table (OSTI 2561394)](https://www.osti.gov/servlets/purl/2561394)
- [A Stochastic Knock Control Algorithm, SAE 2009-01-1017](https://saemobilus.sae.org/papers/a-stochastic-knock-control-algorithm-2009-01-1017)
- [Performance Assessment of Knock Control Systems Subject to Disturbances](https://saemobilus.sae.org/content/03-14-06-0049)
- [Vehicle engine ignition timing system with adaptive knock retard, US5090382](https://patents.google.com/patent/US5090382)
- [Effectiveness of Fuel Enrichment on Knock Suppression, SAE 2018-01-1665](https://saemobilus.sae.org/content/2018-01-1665)
- [Effects of Lambda on Knocking Characteristics and RON Rating, SAE 2019-01-0627](https://saemobilus.sae.org/content/2019-01-0627)
- [Model-Based Exhaust Gas Temperature Control to Reduce the Mixture Enrichment at High Loads](https://saemobilus.sae.org/articles/model-based-exhaust-gas-temperature-control-reduce-mixture-enrichment-high-loads-03-16-03-0020)
- [Haltech: Air Temperature Ignition Correction](https://support.haltech.com/portal/en/kb/articles/ignition-air-temp-correction)
- [HP Academy: compensation tables for air temperature](https://www.hpacademy.com/forum/efi-tuning/show/compensation-tables-for-air-temperature/)
