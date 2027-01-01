# Roadmap — supercharger build (Xterra)

Status: **installed** (operator, 2026-12-25; the date is when it was reported, the
install date isn't recorded). Started and driven that evening. The truck runs `ZS44A-20261226-4`
(flashed 2026-12-26, not driven yet). Coolant climbed to 106 °C at idle at the end of the second drive;
the radiator was low and was topped off on 2026-12-26. Four drives since read 90 °C at most, and
warm idles of up to 7 minutes ended at 81-82 °C, all in cool air (inlet 1-16 °C on the last one).
Tunes, drives, predictions and limits:
[2026-12-25](../../data/analyses/2026-12-25-supercharger-startup-tune.md),
[2026-12-26](../../data/analyses/2026-12-26-boost-fuel-and-throttle-cap.md).
Planned 2026-09-21.
Straight to `main`, no feature branches. Vehicle-specific: this is the Xterra's
build, and everything it learns about the Xterra belongs in the vehicle's data
files and skill, not shared code.

## The build

| Part | Replaces | Notes |
|---|---|---|
| Z1 Off-Road supercharger kit, **Level 2** | naturally aspirated intake | Harrop HTV1900 (1.9 L Eaton TVS roots), carbon inlet manifold, liquid intercooler with dual-pass radiator. Z1 quotes Level 2 at **350 rwhp / 343 rwtq on 93 octane** — +132 whp / +123 wtq over a stock VQ40. |
| Aeromotive 340 fuel pump assembly | in-tank pump **housing**, including the filter | Replaces the whole module, so the stock filter — and whatever pressure regulation lives in that housing — changes too. The supply pressure is a new unknown. |
| Bosch 700 cc injectors | stock injectors | Injector constant (K) and dead-time table both change. |
| 75 mm throttle body | stock throttle body | Throttle-to-airflow relation, idle air, and the throttle-map axes all change. |
| Cone intake | stock airbox | The MAF housing and inlet flow change, so the MAF transfer function changes. |

**As fitted (operator, 2026-12-25):** the supercharger, the 75 mm throttle body, the
larger Bosch injectors, the new fuel pump (in since 2026-10-25, vehicle ledger), and
**new knock sensors and harness**. The **VIAS solenoid is removed** and its connector is
loose. The kit's
TMAP is wired to the HAT since 2026-12-26T01:28Z and records port volts and ohms. Its pressure
scale isn't pinned yet, so P2 stays open and P5's delivery residual has no pressure term. The fuel-pressure
gauge is off until an adapter for the new rail arrives. The injectors are **Bosch 62416
= 0 280 158 235**: 500 g/min in n-heptane at 3 bar against 213 for stock, so 694 against 296 cc/min
on gasoline (the advertised 731 is n-heptane). The kit is
**Level 2 with the 85 mm blower pulley**, breathing through Z1's Xterra cold air intake. The
intake's bore at the MAF sensor is about 78.44 mm against 78.36 mm stock (operator), so the MAF
curve needs no scaling. The spark plugs
are the kit's, one step colder, gapped to about 0.033 in (0.84 mm; stock is 1.1 mm). The **thermostat is a cooler 170 °F
(77 °C)** one. The FSM's P0128 (thermostat) check passes once coolant is above 71 °C (EC-139), so it
should not set that code. The crank pulley is the stock one, 166 mm (operator; Dorman and Dayco listings).

Sources: [Z1 Xterra kit](https://www.z1offroad.com/supercharger-kits/z1-off-road/05-15-nissan-xterra-supercharger-kit-by-z1-off-road-p-68066.html),
[Z1 Frontier kit](https://www.z1offroad.com/supercharger-kits/z1-off-road/05-19-nissan-frontier-supercharger-kit-by-z1-off-road-p-76800.html),
[Harrop HTV1900](https://www.harrop.com.au/htv1900-supercharger). Z1's pages refuse
automated fetches, so the Level 2 details below are open questions, not facts.

**Open questions for Z1 / the install** (answer them here, with the source):

Web research on 2026-09-25 answered part of this list. Z1's pages still return
403, so Z1 figures come from search-engine snippets of them. Z1's installation
manual for the **2022+ D41 Frontier kit** (VQ38, same HTV1900 blower) did download
from Z1's CDN. Its facts are marked *D41* and may not carry over to the VQ40 kit.

- [~] Boost at Level 2 (psi), pulley size, and what separates Level 1/2/3/4.
  *2026-12-25:* the truck has the 85 mm pulley. Estimated 7–12 psi at home, and open throttle may
  pass the 65,280-count air ceiling here, not only at sea level
  ([working](../../data/analyses/2026-12-25-supercharger-startup-tune.md)).
  *Measured 2026-12-26:* that was too high. The blower moves about 2.0 L of inlet air per crank
  revolution and peaks near 3–5 psi ([working](../../data/analyses/2026-12-26-boost-fuel-and-throttle-cap.md)).
  With the pulleys measured on the truck (152 mm over the belt at the crank, about 85 mm at the blower: ratio
  about 1.70) that is about 16–20 % under Eaton's map, and no fault is established. The diverter hose is
  routed as Z1 shows and its arm rests on the stop with the engine off (operator); belt slip is still
  to check. Charge temperature also stays near 40 °C at
  cruise with 7 °C intake air, so check that the intercooler water circulates.
  *Partly answered:* Z1's published results on 93 octane are Level 1
  309 whp / 307 wtq, Level 2 350 / 343, and Level 3 443 / 441, against about
  220 / 220 stock. One unsourced snippet says Level 1 is the tune only, Level 2
  adds colder plugs, and Level 3 adds a low-pressure fuel pump (low confidence).
  Z1's Frontier upgrade page lists an 85 mm "Level 2" pulley, but its power
  figures match the VQ38 kit. Level 2 boost in psi is not published anywhere
  found. Z1 says a retune is mandatory before driving on a changed pulley.
- [x] **What the VQ40 manuals say** (2026-12-25, fetched from Z1's CDN:
  [supercharger](https://cdn.z1motorsports.com/upload/Install_Z1OR_VQ40_Supercharger_Kit.pdf),
  [fuel system](https://cdn.z1motorsports.com/upload/Install_Z1OR_VQ40_Fuel_System.pdf),
  [throttle body](https://cdn.z1motorsports.com/upload/Install_Z1OR_VQ40_Throttle_Body_Upgrade.pdf)).
  - The kit's MAP/IAT sensor "will remain unplugged and is not used", unlike the D41 kit.
    So the ECM's IAT is still inlet air at the MAF, and `INTAKE_TEMP` keeps its meaning.
  - The factory MAF sensor moves into Z1's intake tube. The diameter isn't given.
  - The VIAS solenoid and vacuum tank come off and never go back on.
  - The fuel system stays returnless. The pump drops into the factory basket.
  - The throttle body needs all three relearns: closed position, idle air volume, pedal
    released position.
  - Injector size depends on the power level. No part number, boost or pulley figure is given.
- [~] Crank and blower pulley diameters. *2026-12-26:* crank 166 mm (stock); the 85 mm blower pulley is the kit's figure, to be measured on the truck. Blower rpm = engine rpm × crank ÷ blower
  diameter, and it must stay under the rotor pack's rating at the rev limit (Eaton
  R1900: about 18,000 rpm, per a snippet of Eaton's page).
- [~] Does Z1 supply a base UpRev tune for this combination, or only a
  recommendation? Its injector data (K, dead times) for the Bosch 700 cc.
  *Partly answered:* Z1 tunes with UpRev and EcuTek. Whether a base ROM ships
  with the VQ40 kit was not found. UpRev's injector-swap procedure lists every
  table to change (K, latency, Cranking Enrichment Initial, Injector Minimum,
  Load Point Scaler); see the vehicle skill's `references/engine-and-ecu.md`.
- [~] Where the MAF sits in the kit's intake path and its housing diameter —
  the MAF scaling depends on both. *Partly answered (D41):* the throttle body
  sits upstream of the blower inlet, and the MAF moves into a new intake tube.
  Z1 calls the VQ40 kit "limited only by the factory mass air flow sensor". If
  the factory MAF saturates, UpRev sells a MAF GT for this sensor's part number
  (22680-7S000), with about 180 % of the factory range; it needs a new MAF curve.
- [~] Where intake-air temperature is measured after the kit (pre- or
  post-intercooler). Every VE and density number depends on it. *Partly
  answered:* CANary gets a **post-intercooler** IAT from the kit's Bosch TMAP
  (ADC, HAT rev 2.1). *D41:* an adapter harness feeds the TMAP's IAT into the
  **MAF connector**, so the ECM's IAT becomes post-intercooler charge air. If
  the VQ40 kit does the same, `INTAKE_TEMP` changes meaning at the build
  boundary. The NA-era "IAT is engine-bay air at idle" rule then no longer
  applies, and nothing in the ECM reads inlet air any more.
- [~] Fuel pressure the Aeromotive assembly regulates to, and whether it is
  referenced to manifold pressure. *Partly answered:* the system is
  **returnless** — the regulator does not see manifold pressure, so injector
  ΔP falls with boost (`docs/CANary-HAT-Rev2.1.md` §13.5). The stock set point
  is ≈ 350 kPa (51 psi) at idle (FSM EC-494/499). The Aeromotive assembly's set
  point is still open; the AEM gauge will measure it. For comparison, Z1's VQ35
  kits keep returnless fuel up to 400 hp and add a return system at 500 hp.
- [~] Bypass-valve behaviour at part throttle (what the ECM's MAF sees off-boost).
  *Partly answered (generic roots):* a spring-closed butterfly opened by manifold
  vacuum. At idle and cruise it is open and the rotors recirculate, so the MAF
  sees near-NA airflow. It closes as vacuum falls. *D41:* a "diverter valve" hose
  returns to the blower inlet, downstream of the MAF, so recirculated air is not
  metered twice. Where the VQ40 kit's bypass returns is still open.

## What the build breaks in CANary

Nearly every assumption the current analysis rests on is a naturally-aspirated
one. Name them now, before data from the new engine arrives looking plausible:

- **No manifold or boost pressure from the ECM.** The VQ40DE is MAF-based; Mode 01
  PID 0x0B is unsupported (checked live 2026-09-21), and so is absolute load
  (0x43). Boost is *not observable* through the ECM. Without an added sensor,
  every boosted analysis is blind to the one quantity that defines it.
- **No fuel pressure from the ECM either.** PIDs 0x0A, 0x22, 0x23 and 0x59 are all
  unsupported. The open question from 2026-09-21 — is WOT lean the MAF curve or
  delivery sagging? — could only ever be answered by an external gauge, and
  after the build fuel pressure matters more, not less.
- **Knock monitoring is possible, and generic code reads cannot do it (2026-10-05).** The firmware's
  knock variables (detection, retard, fault flags) are in RAM and readable live. Knock control appears
  active (a follow-up pass retracted the "fault fallback" reading). Knock-sensor faults are never reported
  by generic Mode 03/07, so watch the RAM fault flag `0xFFFF479D` bit 7 and the applied retard
  (`docs/ecu-firmware-analysis.md`, "Knock monitoring"). Confirm with the live reads before boost. The
  paragraph below predates this.
- **No knock stream.** Final ignition timing (`mem:ECM_IGNITION_TIMING_RAM`, PID
  0x0E) is the only knock proxy. Under boost, timing pulled by knock control and
  timing mapped low look the same unless the map is known — so the ROM that is
  running must be on hand for every boosted analysis.
- **VE above 1.** The VE/density math assumes manifold ≈ baro. Boosted, VE vs
  baro exceeds 1 by design; the honest quantity becomes air per cylinder-event
  (g/cyl), which the analysis already computes.
- **Calculated load (PID 0x04) saturates at 100 %** by construction, so it cannot
  separate 0 psi from full boost. Gates that use `load >= 85` as "WOT" still work
  as a gate, not as a measure.
- **Boost falls with altitude, by design.** A roots blower holds pressure
  *ratio*, so a pulley making 7 psi at sea level makes ~5.5 psi at home (80 kPa)
  and ~4.4 psi at 63 kPa (93 kPa absolute, below sea-level atmosphere). Low gauge
  boost at altitude is not belt slip. Every boosted comparison needs baro. A
  belt-slip check compares **airflow per engine revolution** with a same-baro
  baseline: slip is boost sagging at high rpm and varying pull to pull.
- **Commanded λ stops meaning delivered λ under boost** (see "Boosted fuelling
  without a pressure input" below). The delivery residual gains a
  boost-dependent lean offset by design.
- **Every learned "normal" is invalidated.** IF/LSTM/TCN models and behavior
  surfaces are trained on the NA engine; on the new engine they will fire
  everywhere. The corpus needs a hardware boundary as firm as a tune boundary.
  `tune_revisions.yaml` records calibrations; nothing records hardware.
- **RAM addresses.** They survive calibration flashes on the same program
  (2026-09-21). A new UpRev base tune for a supercharged combination may still
  be the same program — re-run `tools.verify_memory_channels` on first start
  rather than assume.
- **Injector-derived channels.** `ECM_INJECTOR_PULSE_1/2` (0x1206/0x1207) stay in
  ms, but ms → fuel mass changes with the 700 cc injectors. `ECM_AIR_CHARGE`
  (0x1208, air × K) changes scale with K.

## What the ECM firmware says about the build (2026-10-05)

From the injector-chain, λ and Fuel Comp passes; the detail is in
`docs/ecu-firmware-analysis.md`.

- **Injector rescale:** use the injector-flow scaler `0x9254` (pulse width
  only, no load axis moves) in preference to K. K also moves the Target AFR
  and timing load axes, the ECM's pressure model and every BFS threshold.
  - **The minimum pulse `0x93E0` must be cut by the same ratio** (found 2026-12-25). It is
    an absolute 0.96 ms that `0x9254` doesn't scale. Left at 246, warm idle would run
    about 32 % rich. This is probably UpRev's "Injector Minimum" (inferred).
  - The 700 cc injectors also need their own dead-time constants
    (`0x8C41`/`0x84F2`; dead time is linear in battery voltage, not a table)
    and short-pulse constants (`0x9120`–`0x9126`).
- **The ECM's fuel-pressure model cannot see boost.** It estimates vacuum from
  load and rpm, never below about 0.2·baro, so it always assumes at least
  366 kPa across the injector.
  - A rail held 350 kPa above atmosphere is about 300 kPa above the manifold
    at 50 kPa boost, so roughly 10 % lean before any correction.
  - A regulator that tracks boost 1:1 leaves about 2 %.
  - Fuel Comp cannot absorb this: its load byte saturates near full throttle
    and does not see boost. Target AFR via a rescaled Load Point Scaler can.
- **Load axes saturate first:** Target AFR and timing index on BFS up to
  44,019 (the Load Point Scaler), 17 % above today's WOT peak. Boosted
  operation runs in the last column unless `0x9416` is rescaled.
- **The BFS ceiling** (`D8B3`, 65,280 counts) does not clip at home altitude
  even at +50 % air. It would at sea level with today's K. The 85 mm pulley may move more than
  +50 % (2026-12-25 estimate: +49 to +94 %), so check it before full throttle at home too.
- **λ reference:** PID 0x24/0x28 are the ECM's altitude-corrected λ. UpRev's
  AFR and CANary's voltage curve skip the altitude gain, reading lean at
  altitude. An external wideband is the only independent check.
- **Knock:** the knock state is readable from RAM (detection, applied retard,
  fault flag). Generic Mode 03/07 never report knock-sensor faults. The HI DET
  latch also selects the timing-trim table, so edit the table that is live.

## Boosted fuelling without a pressure input

The ECM has no MAP input, and the fuel system is returnless. Injector ΔP =
rail − (MAP − baro) therefore falls under boost, and **nothing in the ECM
corrects for it.** Flow follows √ΔP: 7 psi (48 kPa) against a 350 kPa rail
leaves ΔP ≈ 302 kPa, flow 0.93, a **~7 % deficit**. WOT is open loop, so the
trims never see it. There are two ways to handle it:

1. **Remove it at source**: a 1:1 boost-referenced regulator on a return
   conversion holds ΔP constant, and the ECM's NA assumption holds again. This is
   an operator decision about hardware, not decided here.
2. **Carry it in the fuel tables**: pre-compensate the cells that see boost. The
   ECM can't read the TMAP, but CANary can. What CANary learns from the TMAP and
   the AEM gauge ends up as ROM numbers.

If option 2 is the path, these are the facts that shape it:

- **The correction is computed, not discovered.** With the AEM (rail) and the
  TMAP (manifold) logged, the expected flow ratio `√(ΔP / ΔP_ref)` is known per
  sample (ΔP_ref = rail gauge pressure, i.e. manifold at ambient, which is what
  the NA calibration was tuned at). Measure the rail rather than assume 350 kPa:
  the Aeromotive set point is unknown, and rail pressure can sag at high flow.
- **Fuel Targets is the table that can hold it.** It is indexed on rpm × BFS, and
  BFS is air per rev, which pins manifold absolute pressure at a given charge
  temperature. Fuel Comp is indexed on throttle flow ratio, which saturates at
  WOT and cannot tell boost levels apart. The Target AFR table has only 8 BFS
  columns, and the Load Point Scaler decides how many of them land in the boosted
  range after the injector swap.
- **Two things the table cannot see**, and both push lean at the worst moment:
  - *Baro.* In one cell, ΔP moves 1:1 with ambient pressure, so a table tuned at
    home runs ~2.5 % lean at 63 kPa.
  - *Charge temperature.* Hotter charge raises manifold pressure for the same air
    mass, so heat soak leans the mixture by ~2 % per +30 °C near 7 psi.

  The within-cell spread of ΔP over real drives is the error no table can
  remove. Measure it before deciding how much margin the targets need.
- **The ROM's target stops meaning delivered λ.** A 7 % deficit with a λ 0.80
  goal means commanding λ ≈ 0.75. PID `0x44` and `mem:ECM_TARGET_EQUIV_RATIO`
  will then read richer than the engine actually runs, by the ΔP term.

## Phase 1 — Catalog the NA engine (now, before teardown)

The name of the game: a baseline complete enough that every post-build number
has an NA number to be compared against, on the same instruments. Every capture
uses the `tuning` profile, so the baseline and the new engine share a schema.

- [ ] **NA1 — Steady WOT gear pulls.** 3rd gear, 2,500 rpm → limiter, at least
  three on the same stretch of road, tagged at start and end. The 2026-09-21
  drives produced only 2–6 s tip-ins; a steady pull is what makes a fuelling,
  timing and airflow curve rather than a scatter. Also the only way to reach the
  5,200 rpm / BFS 18.20 cell edited in the 2026-09-20 flash.
  **2026-09-22:** still open, and not for want of pulls — the operator drove
  three over 5,000 rpm (peaks 5,475, 5,362, 5,250 rpm) but every one landed
  on `default` at ~1 Hz with no RAM channels: one was lost to a slow warm-up
  check, two to the capture-start defect fixed in `cdd355e`. The `tuning`
  capture (17:05–17:15Z) caught a single 2.7 s burst to 4,512 rpm. Its known
  answers all landed (φ 1.0000, rpm 1.0000, timing median Δ 0°), so the
  profile itself is sound. `POST /control/capture/autostart` now arms the
  capture for the whole drive, which is what NA1 needs; the pulls still need
  3rd gear from ≤ 2,500 rpm.
- [~] **NA2 — Fuel pressure through a pull.** The AEM CAN gauge (P2) on the
  stock system, logged through NA1 — which means P2's fuel-pressure half must
  land *before* teardown, not after. Settles the 2026-09-21 question — steady pressure
  says MAF curve, falling pressure says delivery — and gives the stock pump's
  figure to compare the Aeromotive against. The single most useful baseline
  number the ECM cannot give.
  *2026-10-04, first drive with the gauge (no pull; max 118 g/s):* pressure
  falls with airflow, steepening, from 50.8 psi below 10 g/s to 48.9 psi at
  ~107 g/s (analog reading, +1.8 psi over the face). That is −1.9 % injector
  flow, about half the measured WOT lean, so the answer leans **delivery**. A
  3rd-gear pull is still owed to read it at WOT airflow
  ([analysis](../../data/analyses/2026-10-04-fuel-pressure-first-drive.md)).
- [x] **NA3 — Closed-loop trim map.** Warm, rpm × MAF, both banks, across idle,
  cruise at several speeds, and light load. **Wait for LTFT to relearn first**:
  it read exactly 0.00 % after the 2026-09-20 flash, so today's map is STFT
  alone.
  *2026-11-08 (relaxed per operator: no dedicated speed steps; town and
  highway driving stand in for "several speeds").* LTFT has relearned: 20–21
  learned cells per bank, and learning was seen live
  ([analysis](../../data/analyses/2026-11-08-ltft-learning.md)). The maps use
  total trim (1+STFT)(1+LTFT)−1, warm closed loop, with trims paired to
  RPM/MAF within 0.25 s. They cover leg 1 (`_capture-ltft-gate-2026-11-08T182054`,
  town ≤ 40 km/h, n 4,512) and leg 2 (`…T191721`, town plus highway to
  ~75 km/h, n 5,103), on ZS44A-20261004 with the new pump.
  - **Idle (< 900 rpm, < 4 g/s):** B1 +6..+9 %, B2 +2..+6 %.
  - **Cruise cells (900–3,400 rpm × 4–60 g/s, n ≥ 20):** B1 −1.1..+5.1 %,
    B2 −2.3..+1.6 %.
  - **Split by purge (DID 0x1110):** with purge off, idle and 0–15 g/s run
    lean (+5..+9 % B1, +3..+6 % B2), shrinking roughly as 1/MAF. With purge on,
    light cruise sits near 0. B1 − B2 ≈ +3 % on every band, new since 10-27.
  - **Caveat for the baseline:** that low-load lean looks like a leak (see
    [proposals](../../data/analyses/2026-11-08-tuning-proposals.md)). If one is
    found and fixed, re-run this map after the repair; the new map supersedes
    this one. Scripts: `~/canary-data/analysis-scripts/2026-11-08-drive/`
    `trim_map.py` and `decompose.py`.
- [~] **NA4 — Idle baseline.** Warm idle MAF, throttle position, STFT, idle rpm
  stability; with electrical loads stepped (headlights, blower, A/C) — the
  stock-injector dead-time reference (`injector-deadtime-idle`, archived, has
  the protocol). The throttle body and injectors both change idle.
  *2026-11-08, idle half done; load steps owed.* Warm idle filter: 500–1,000
  rpm, TPS < 9 %, MAF < 7 g/s, ECT ≥ 85 °C.
  - **Leg 1 (`…T182054`, n 1,520):** rpm 762 (p5 712, p95 962, SD 79), MAF
    3.43 g/s, TPS 3.14 %, STFT +7.0 / +4.7 %, LTFT −0.8 / −1.6 %, timing 17°,
    Vb 13.04 V, IAT 43 °C, ECT 91 °C.
  - **Leg 2 (`…T191721`, n 1,549):** rpm 762 (p5 718, p95 962, SD 77), MAF
    3.41 g/s, TPS 3.14 %, STFT +8.6 / +5.5 %, LTFT 0.0 / 0.0, timing 17°,
    13.04 V, IAT 45 °C, ECT 92 °C.
  - Warm idle runs above the FSM's 625 ± 50 rpm, which is a sea-level, stock
    figure. The idle LTFT cell has never learned, so STFT carries all of it.
  - **Load steps were not driven.** Natural Vb spread at idle was too small to
    resolve dead time (within-stop SD 0.135 V; slope +1.1 %/V B1, CI
    −2.3..+3.9). Still owed: headlights, blower on high and rear defrost, 30 s
    on / 30 s off ×3.
- [ ] **NA5 — Whole-vehicle performance.** 40→80 mph (or 2,500 rpm → limiter) in
  a fixed gear on flat road, GPS speed, both directions to cancel grade and
  wind. A before/after acceleration number is the result the build is for, and
  it does not depend on any ECU channel meaning the same thing afterwards.
- [ ] **NA6 — Heat.** IAT and coolant through a long climb or repeated pulls.
  The NA intake is the reference for the intercooler's job.
- [ ] **NA7 — Snapshots.** A full DID sweep and Mode 06 at key-on, engine-running
  and warm idle; readiness; the exact ROM file and hash that is running
  (`ZS44A-20260920`). The static configuration DIDs are the easiest place to see
  what the new tune changed.
- [ ] **NA8 — Write the baseline down.** One document with the NA curves (λ error,
  timing, VE, g/cyl by rpm band; trim map; idle; acceleration) and the sessions
  they came from — the thing every post-build comparison cites.
- [ ] **NA9 — How the engine responds to ROM edits.** *Not run before the build; retired
  2026-12-31. The timing-trim half continues as D03.73.* Before the build, learn
  what a fuel-table and a spark-table edit actually do on this ECM, one
  category per flash, predictions frozen before each drive. The plan, the
  measured noise floor it rests on and the first two flashes are in
  [`tasks/archive/N01-na-rom-response-experiments.md`](tasks/archive/N01-na-rom-response-experiments.md)
  (operator's goal, 2026-09-23).

## Phase 2 — Prepare CANary for the new engine (desk, before first start)

- [~] **P1 — Hardware boundary.** Record the build as a boundary the corpus
  respects: training discovery must not mix NA and boosted sessions, and
  analyses that compare across it must say so. Extend the revision registry
  (an entry type for hardware, or a separate `build_revisions`) rather than
  inventing a second mechanism. Models will need retraining on the new corpus;
  per AGENTS.md, fix the model rather than adding kill-switches for the
  interim.
  *2026-12-26, recorded, used by the analyses, and enforced where models are
  trained. The retrain itself is still owed.*
  - **One boundary, two records that already existed.** `labelled_events.yaml`
    `supercharger-build-2026-12-25` (`corpus_boundary: true`) and
    `engine_sim_contract.yaml` `supercharged_2026_12` with its in-service
    period. No third mechanism was added. The naturally aspirated build's period
    now ends just after its last session directory began (2026-11-12T06:46:50Z, was
    2026-12-25; that directory is empty, the last with data is `2026-11-12T040404`): the build happened at an unknown time in between, so a session
    dated there belongs to no build (`tests/test_hardware_periods.py`).
  - **A session's engine is asked for by session.**
    `src/analysis/engine_builds.py` `EngineBuilds.for_session` gives the induction
    and fuel system of the build in service when the session's stored data
    starts, or refuses: `session_date_unresolved`, `engine_build_changeover`,
    `engine_build_not_declared`. `TuningContext` no longer has an undated
    `induction` or `fuel_system` to read (`tests/test_engine_builds.py`). The
    dyno refuses a stated induction the session's engine contradicts
    (`dyno_workbench._induction_contradiction`).
  - **What keeps the two sides apart when training or evaluating** (2026-12-26):

    | Where | Enforced? |
    |---|---|
    | `detector_evaluation_plan.plan_drives` | Yes. `era_resolver` takes the labelled boundary: 2026-11-12 is `hw0`, 2026-12-25T230639 is `hw1`. A drive across it is skipped (`Drive.straddles`), and a drive from an era the artifact did not train in is left out of every summary (`cross_era`) |
    | `evaluation_corpus.grouped_folds`, `Fold.check_eras` | Yes, but nothing outside the tests calls them |
    | `change_evaluation.assemble_drives`, `fuel_plant.check_hardware_period` | Yes, by the contract's periods |
    | `refit_behavior_models._consistent_tune_revision` | Only through the flash: mixed tune revisions are refused, and the build came with one (`ZS44A-20261225-2`). Pooled revisions are checked against hardware by the refusal below |
    | `retrain.py`, `train_anomaly_model.py`, `train_sequence.py` (`train_lstm.py`, `train_tcn.py`), `sequence_bakeoff.py` | Yes. `evaluation_corpus.refuse_corpus_across_boundary` refuses the training, calibration and evaluation sessions together when they span a labelled boundary, before any feature frame. It is called by what every route already passes through: `holdout_by_drive`, `retrain_holdouts`, `prepare_training_inputs`, and both entries of `training_entry` |
    | `refit_behavior_models.py`, `analysis.refit.refit_all` | Yes. The script refuses before the frame; `refit_all` takes the boundaries as a required argument and checks the frame's own row times. `--pool-revision` across the build is refused by the same check |
    | `scripts/fingerprint.py freeze` (the "normal" band the trends are judged by) | Yes, the same refusal and flag (`tests/test_fingerprint_script.py`) |
    | Golden baselines (`training_inputs.apply_quarantine_exclusion`, `ledger golden`) | **No.** The exclusion screens training cells against a frozen golden run whichever engine it came from, so one from before the build could drop normal boosted cells. The laptop has no golden run; the Pi was not checked |
    | `detector_evaluation_plan` comparison baselines | **Partly.** Their thresholds take both artifacts' calibration sessions, so they mix engines while only one detector is retrained. Report only |
    | Dashboard, MCP and scheduled jobs (`control.jobs`) | Yes: they run the scripts above. A job passes `since_boundary: true` for the flag |
    | `scripts/_cli.apply_since_boundary` (`--since-boundary`, now on every script above) | Takes the later of the labelled boundary and the vehicle ledger's (`vehicle.labelled_events.latest_corpus_boundary`), so the laptop's empty ledger and the Pi's older pump change both give 2026-12-25. With no boundary in either it warns and keeps every session |
    | `session_reader.discover_sessions` | No, by design: it lists what exists, and the routes above refuse |
    | `datasets.health.analyze_corpus` | Warns only, from the same latest boundary, by date rather than time. `scripts/dataset_health.py` now reads the vehicle profile's ledger, not the unscoped one |

    A flash is not a labelled boundary, and a ledger boundary alone refuses
    nothing. A session neither its samples nor its name can date is on no side:
    it is named in a warning and refuses nothing, as in `era_resolver`.
  - **On the real corpus** (`~/canary-data/sessions/nissan-xterra-2008`, read
    only, stopped before the first frame): default discovery finds 211 sessions
    and every script refuses it, 180 before the build and 31 from it on (the
    refit counts 179: a provenance resolution excludes one). With
    `--since-boundary` 31 remain, `2026-12-25T230639` to `2026-12-27T021526`.
    The refit then stops on its older rule: those 31 cover seven tune revisions
    and need `--pool-revision`. Tests: `tests/test_corpus_boundary.py`.
  - **Remaining:** the retrain on the boosted engine, which needs boosted
    default-profile drives. Before it: check for a golden run from the old
    engine (above), and refit the behavior models first, because the detectors
    train on their deviations.
- [ ] **P2 — Boost and fuel pressure sensors.** The ECM supplies neither.
  The hardware design is `docs/CANary-HAT-Rev2.1.md` §13.5 (2026-09-14): the
  kit's Bosch `0 261 230 416` TMAP in the back of the intercooler (not
  connected to the ECM — CANary's only boost and post-intercooler temperature),
  and the AEM gauge on the rail. The fuel system is **returnless**, so injector
  ΔP = rail − (MAP − baro) falls under boost; that derived channel is why both
  sensors matter together. **The current HAT (rev 2.0) has one CAN channel** —
  until rev 2.1 is built, the aux bus is a USB CAN adapter.
  *Landed 2026-09-21:* the AEM decoder and collector (`hardware.sensor_can`,
  `sensor:FUEL_PRESSURE`, `docs/can-setup.md` "Aux sensor bus"); layout
  `verified: false` until a bench `candump`.
  **Decided (operator, 2026-09-21):**
  - *Fuel pressure* — an **AEM fuel-pressure gauge with CAN output**, on a
    **second CAN channel** on the Pi (not the vehicle bus). CANary work: bring
    up the second interface (bitrate per the gauge; it is a separate bus, so the
    vehicle bus's MCP2515 limits and budget do not apply), decode AEM's CAN
    frame for pressure into a channel with its own source prefix, record it into
    the same session, and make it a selectable capture channel so it lands in
    `tuning` captures and same-instant pairing.
  - *Boost* — the **supercharger kit's MAP sensor**, read through an **ADC on the
    Pi**. CANary work: an ADC collector (sample rate, the sensor's
    voltage→kPa transfer from its datasheet, and a sanity check that it reads
    baro with the engine off — the NA-era check that MAP must equal baro at
    KOEO), recorded as a first-class channel.
  - *The engine simulator's MAP measurement (operator, 2026-10-08)* — this
    TMAP is the `map_sensor` that `engine_sim_contract.yaml` names. That
    contract needs it to validate the `manifold_breathing` stage, the throttle
    flow and the pumping loss (E07.5 remaining 1). No MAP sensor can be
    fitted before this build. The contract marks the measurement `planned`
    with this build, and it stays unavailable until it is logged. Record it as
    `sensor:MANIFOLD_PRESSURE`, the channel the contract's `manifold_pressure`
    is `observed_as`. **No MAP on the NA intake, ever** (operator,
    2026-10-08): the TMAP mounts after the intercooler, and no temporary NA
    port will be fitted. The NA manifold stage stays a best-effort fit and
    is never validated against measured MAP. Only the boosted plant (a new
    hardware configuration) gets MAP validation.
  - Both must share the capture clock (monotonic receive time, like the OBD
    path), or boosted fuelling analysis stays blind to the quantities that
    define it. Keep transports symmetric: a second CAN channel is a CAN source
    like `can0`, not a special case.
- [~] **P3 — Vehicle data.** New injector K and dead times into
  `afr_calibration.yaml` once known; update the vehicle skill's physical facts
  (injectors, pump, throttle body, intake, boost, and that absolute load
  remains unsupported).
  *2026-12-26:* `fuel_system.yaml` is re-declared per build (`schema_version: 2`,
  `src/analysis/fuel_system.py` `FuelSystemByBuild`): the naturally aspirated entry
  keeps its facts, the supercharged one is `forced`, returnless, injector model
  vacuum-only, manifold pressure `recorded`, with the rail gauge noted as
  disconnected. A forced build that claims ambient as its manifold pressure does
  not load. `profiles.yaml` says `forced` for the truck as it is now, and a test
  holds it to the build in service (`tests/test_fuel_system.py`,
  `test_the_profile_states_the_engine_of_the_build_in_service`). The vehicle skill
  has the injectors, throttle body, intake and TMAP. K is recorded per flash
  (`tune_revisions.yaml` `k`), the target maps per tune are in
  `afr_calibration.yaml`, and that file has no field for K or a dead time.
  **Remaining:** the injectors' real dead time and flow are not measured
  (`engine_sim_contract.yaml` `injector_dead_time`, `injector_static_flow`,
  `requires_measurement`), and the TMAP scale (P2) needs engine-off reads at
  another altitude.
- [ ] **P4 — Boosted capture profile.** The `tuning` profile plus whatever P2
  adds, at rates set for a boosted pull (a roots blower makes boost almost at
  once, so transients are faster).
- [~] **P5 — ΔP in the delivery residual.** `lambda_delivery` / `delivery_error`
  must include the predicted flow ratio `√(ΔP / ΔP_ref)` from
  `sensor:FUEL_PRESSURE` and the TMAP. Without it, every boosted cell shows a
  "lean of command" that is the returnless deficit, pre-compensated in the ROM by
  design, and that will be misread as a MAF or K error. For a boosted sample
  without both pressure channels, the residual refuses and names the missing
  channel. It does not report a number. The same channels give the within-cell ΔP
  spread (baro and charge temperature) that sets how much target margin the
  boosted cells need.
  *2026-12-26, the fuel-pressure half:* `mint_fuel_pressure_droop` judges a session
  by the engine it was recorded on (tool version 5). It used to read the profile's
  undated `naturally_aspirated`, so a boosted drive with a rail gauge would have had
  its boost loss read as zero. Stored sessions, this code against the commit before
  it: five naturally aspirated captures give the same results, values and counts in
  both regions (flow loss 4.47 % and droop 5.21 % on `_capture-tuning-2026-11-11T174602`),
  and four supercharged ones now refuse with
  `forced_induction_without_manifold_pressure` naming the channels, where they said
  only that fuel pressure was never captured. With a manifold channel a synthetic
  boosted drive is evaluated (`tests/test_fuel_pressure_droop_evidence.py`).
  *2026-12-26, the delivery error says which engine it came from:* evidence records
  (tool version 3), `get_delivery_error` and `tuning_report.py delivery-error` carry the
  session's `induction` and what the number leaves out: on a boosted drive a lean error
  can be pressure lost across the injector and is not by itself a MAF or K error. The
  drive digest adds that as a note on a boosted drive, or one whose engine is not known
  (`engine_builds.delivery_labels`, `tests/test_engine_builds.py`). The number is
  unchanged: −0.69 % over 33 rows on `_capture-tuning-2026-12-27T014513`.
  *2026-12-26, the dashboard's delivery page never averages two kinds of engine:*
  `workbench.pooled_delivery_error` (`GET /analysis/delivery-error`, `DeliveryView.tsx`)
  read −0.04 % over `_capture-tuning-2026-11-11T174602` (+1.13 %) and
  `_capture-tuning-2026-12-27T014513` (−0.64 % there, no load floor), a perfect delivery
  neither engine had. Sessions of different `induction`, or two that cannot be placed,
  now answer `engines_mixed` with no average and no bands, and `engines` gives each
  engine's own figure and whether it holds across the transport-delay bracket. The page shows those, with the limitation beside a boosted one
  (`tests/test_workbench_analysis.py`, `DeliveryView.test.tsx`). The two pumps before the
  blower still pool, with each one's figure listed.
  **Remaining, hardware:** no ΔP term; it needs the TMAP scale (P2) and the rail gauge's
  adapter. **Operator decision:** this item says a boosted session gets no number until
  then, but the tunes are being scored on commanded against measured λ. Refuse, or keep
  the labelled number (recommended)?

## Phase 3 — First start and the safe tune

**Flashing is a non-volatile write to the ECU**, so AGENTS.md's conditions hold
without exception: the operator asks for that flash, in those words, at that
time; `vehicle_state` must read `ignition_only` (key on, engine off,
stationary). An agent may prepare and review a ROM; it does not flash. The flash
itself is done with UpRev.

What a *safe* first tune has to get right, to be reviewed against the ROM
before it is written:

- **Injector scaling and dead times** for the Bosch 700 cc. Wrong K is the
  single biggest first-start risk: the engine runs lean or rich in every cell.
- **MAF scaling** for the new intake/housing.
- **Rich, conservative targets under boost** and **timing reduced in the
  boost cells**, both relaxed only as logs prove margin. Source the numbers from
  Z1's base tune or the tuner, not from this document.
- **A rev/load ceiling for the first drives**, lifted in steps.

All four are covered by `ZS44A-Tuned-20261225-2`; MAF scaling needed no edit (bores match). Still owed on the desk: let the
simulator read `0x93E0` from the image instead of the plant file.

First-start monitoring, in order, each step gated on the one before:

- [ ] **F0 — While the fuel system is open for the Aeromotive swap.** Vent the
  AEM pressure sensor to atmosphere with the key on and record what
  `sensor:FUEL_PRESSURE` reads. Set `offset` in `data/usb_adc_sensors.yaml` to
  minus that. This settles the +1.8 psi analog-vs-face disagreement before the
  new pump's set point is measured against it
  (`docs/aem-fuel-pressure-analog-input.md`; v2 firmware re-checked against the
  face 2026-10-04: 1.5-2.5 psi, within the face's 1 psi resolution).
  2026-10-27: the pump went in between 10-10 and 10-26, and the vent check
  wasn't done: the ADC was disconnected from the swap until 16:06Z on 10-27.
  The same analog instrument, so the offset cancels in the ratio, reads the
  new pump at 53.78 psi warm idle (10-04 stock: 50.79). By MAF band
  (`_capture-tuning-2026-10-27T160919`, 542 pairs, ±0.25 s means):
  +3.0 psi at 0–10 g/s, falling to +1.3 psi at 60–100 g/s (n = 14). The new
  pump droops more with airflow than the stock one did, which is a lead
  until a pull confirms it. That's +2.5–3 % injector flow, not the +7–8 % a
  48 → 56 psi face reading implies (`data/analyses/2026-10-27-drive-log.md`).
  The vent check is still owed.
- [x] **F1a — Knock circuit, first idle** (operator, 2026-12-25: sensors and harness are
  new). `ECM_KS1_LEVEL` was pegged at 255 and should read about 127 like KS2,
  `ECM_KS_FAULT_FLAGS` bit 7 clear, `ECM_KNOCK_RETARD_TARGET` not a constant −5.0, HI DET
  clear. No boosted pull until it does. The `tuning` profile already polls all of them.
  The check only runs with the engine running, so key-on zeros prove nothing.
  *Passed 2026-12-25 and on every drive since* (12 captures of 2026-12-26 and -27 UTC): KS1 and KS2 124-128, fault flags clear, retard target 0. The new sensors
  have never had a knock to react to, so this shows a sound circuit, not that it would catch one.
- [ ] **F1 — KOEO.** Fuel pump primes; no DTCs except P1800 (VIAS solenoid removed; no MIL,
  `docs/ecu-firmware-analysis.md`, "VIAS"); `ignition_only`. Re-verify the
  RAM memory channels (`tools.verify_memory_channels`).
  *2026-12-27, KOEO on `-4`, cold (15 °C):* `ignition_only`, no stored, pending or permanent codes, MIL off, so not
  even P1800. The memory check ran at KOEO and at warm idle and could decide nothing: 0 pass, 0 fail, 70 unverifiable,
  because no reference value moves at rest. It needs a rev or a drive. **Remaining:** that, and hearing the pump prime.
- [~] **F2 — Idle.** λ at stoich, STFT near 0 on both banks (a large STFT at idle
  says K or dead time is off — stop and correct before driving), stable idle,
  no leaks, IAT sane.
  *2026-12-26:* STFT medians at warm idle run from -5 to +5 % over six drives, both banks together; the operator's
  leak test found nothing; IAT follows the inlet air. **Remaining:** a warm idle in warm weather (trim and coolant).
  *2026-12-27, cold start on `-4` (15 °C):* STFT -13 / -11 % at 1,190 rpm, -7 to -8 / -7 % at 762 rpm and 68-75 °C,
  λ on target throughout, as on the 2026-12-26 cold start. The operator felt a slightly rough idle that cleared as it
  warmed; codes clear, one misfire count (cylinder 1), unchanged 100 s later, no weak cylinder in the roughness bytes. Closed
  loop starts within ~15 s of a cold start, so leaner cold fuel would change little after that, and a warm restart
  (2026-12-25T235826) needed +4 %: any correction must be cold-only.
- [ ] **F3 — Light load.** Closed-loop trims across rpm × MAF; compare with NA3.
- [~] **F4 — Progressive load.** Part-throttle, then short WOT, then pulls; λ
  against target and timing each step, fuel pressure (P2) holding.
  *2026-12-26:* stepped through six tunes to 5,112 rpm, 183 g/s and BFS 48,038. After 2 s in boost the mixture
  is 0.99 of what is asked; no knock retard; timing within 1.6° of the table. **Remaining:** fuel pressure under boost
  (the rail adapter), the first second of boost below 2,000 rpm (it reads λ 0.88-0.91), and `-4`'s own drive.
- [ ] **F5 — Compare with the baseline.** NA8's curves against the new engine;
  acceleration (NA5) before and after.
- [ ] **F6 — Rail pressure in boost, and what to do with it** (operator, 2026-12-29: "let's add that
  to the roadmap. I'll get the sensor put back in eventually"). It has never been read on this
  engine, and the fueling has been leaned out without it. The ECM has no rail sensor: its
  pressure correction assumes 350 kPa and estimates a vacuum. Calculated, not measured: boost
  at home (about 31 kPa) costs 4-5 % of injector flow, and a 5 psi sag would cost about 5 % more.
  *2027-01-01:* against the TMAP it is 5.5 % (4.0-7.4 %), because the ECM assumes about 16 kPa of vacuum
  in boost. The mixture leans by 1.5-2 times that, which a sagging rail would explain and so would a
  MAF curve error ([analysis](../../data/analyses/2027-01-01-tmap-injector-flow.md)). F6.2 decides.
  - [ ] **F6.1 Refit the gauge (operator).** The adapter for the new rail, then the gauge on the
    HAT (H08.11) or back on the USB ADC. **Read it before it goes on the rail**, open to the air
    with the key on: that is the zero check F0 and M01.15 still owe, and it is easiest now while
    the sensor is off. Then update `rail_sensor_evidence` in `fuel_system.yaml`.
  - [ ] **F6.2 One boosted drive on an unchanged tune**, with the prediction written down first.
    Report rail pressure against airflow, the lowest value at full pedal, and whether it repeats
    from pull to pull. Recommended before any leaner fuel or more boost.
  - [ ] **F6.3 Does it explain the drift?** Delivery has moved 11-14 % between drives at one
    request. For the rail alone to cause 14 %, it would have to move by 12-13 psi. If it holds
    steady, the cause is elsewhere.
  - [ ] **F6.4 A warning when it falls under load**, with the floor taken from F6.2's clean pulls, not
    guessed. The response is to lift, and later to allow less boost. Never to add fuel: longer
    pulses ask more of a pump that is already behind.
  - [ ] **F6.5 Correct the fuel for it.** With the TMAP's scale checked under boost (P2), the expected
    flow is `√(ΔP / ΔP_ref)` (P5). If the loss repeats, carry it in the fuel tables. Only if it
    varies is a live correction in the ECM worth building (W12.F8).
