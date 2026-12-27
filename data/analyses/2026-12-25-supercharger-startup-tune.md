# Supercharger startup tune: `ZS44A-Tuned-20261225-2` (2026-12-25)

Written before the first start; flashed 2026-12-25 about 23:02Z (`tune_revisions.yaml`,
`ZS44A-20261225-2`). The first drive found a fault, fixed in `-3`: see "First drive".

- **File:** `Desktop/Uprev/Tuned ROMs/ZS44A-Tuned-20261225-2.OsirisROM`, SHA-256
  `16defcef9ad59edeef2c03ed323e5159ee89b2a616717d2ad07e07094a155015`, image
  `d97f46369966830e4beaadc4f86e14106d2636c72113b21893afb85e16c72b75`.
- **Replaces** `ZS44A-Tuned-20261225.OsirisROM` (SHA-256 `4377f78e…95ec`), built the same day before
  the injector part number was known (660 cc/min assumed, about 5 % rich). Only the injector words
  and checksums differ. Don't flash that one.
- **Base:** `ZS44A-Tuned-20261111-2`, the last recorded flash.
- **Build and check scripts:** `~/canary-data/analysis-scripts/2026-12-25/`
  (`build_rom_supercharger.py`, `check_rom_supercharger.py`); `review.json` is in
  `~/canary-data/rom-candidates/20261225-2/`.

## What changed

| Item | Before | After | Why |
|---|---|---|---|
| Injector flow scaler `0x9254` | 10,601 | 4,519 | 296 → 694 cc/min at 3 bar, gasoline |
| Dead time at 14 V `0x8C41` | 0.47 ms | 0.93 ms | Bosch 0 280 158 235 |
| Dead-time slope `0x84F2` | 0.090 ms/V | 0.165 ms/V | same |
| Minimum pulse `0x93E0` | 0.96 ms | 0.41 ms | an absolute time: must shrink with the injector |
| Fuel Targets | 14.7 up to X 127 at 1,200–2,000 rpm | 10.5–11.2 in the last two columns at every rpm, richer from X 100 | boost must never run at 14.7 |
| Timing Trim A and B | A up to 4° above B | both the lower of the two, then up to 12° less by X 128 | table below |
| Rev limiter | 6,350 / 6,150 rpm | 4,500 / 4,300 rpm (alternate pair 4,400 / 4,200) | first-drive ceiling |
| First-gear torque cap threshold `0x9308` | off | 0: the cap applies in every gear | first-drive ceiling |
| UpRev map slots 2–5 | the NA maps | copies of slot 1 | the ECM can switch slots; none may run boost at 14.7 |

Unchanged: K, Load Point Scaler, MAF curve, Fuel Comp, short-pulse words, cam and
throttle tables. K stays so that no load axis moves.

**The injectors are Bosch 62416 = 0 280 158 235** (operator, 2026-12-25; the cross-reference is
from parts catalogs). Two sources behind the numbers:

- **Flow:** 500 g/min in n-heptane at 3 bar, against 213 g/min for the stock 0 280 158 007 in the
  same fluid ([new](https://spareto.com/products/bosch-injector/0-280-158-235),
  [stock](https://spareto.com/products/bosch-injector/0-280-158-007)). That is 694 against
  296 cc/min on gasoline. The advertised 731 cc/min is n-heptane, so never pair it with 296.
- **Dead time at 3 bar:** a supplier table for the "700 cc" set (part number not stated) gives
  0.917 / 1.042 / 1.268 ms at 14 / 13 / 12 V
  ([post 24](https://www.miataturbo.net/megasquirt-18/kraken-ev14-700cc-bosch-injector-problems-107726/page2/)).
  One owner's bench test of 0 280 158 235 on E85 gives 1.101 ms at 13.2 V and 0.208 ms/V
  ([thread](https://www.msextra.com/forums/viewtopic.php?t=67031)). The ECM's straight line is set
  between them at 13 V, where this truck runs (median 12.96 V at warm idle, 13.12 V at cruise).
  Below 11 V it is 0.1-0.2 ms short, so cranking on a weak battery is a little lean.
- **Low-pulse behavior is unknown.** Owners report these going non-linear near 1.7-1.8 ms, and warm
  idle here is about 1.78 ms. The ECM's short-pulse words are still the stock injector's.

**Why the boost columns command 10.5–11.2.** The ECM can't see boost, so it can't
correct the injector pressure drop. With 35–65 kPa of boost and the rail droop seen
at NA full throttle, delivery should be about 9–14 % leaner than commanded: about 11.5–12.9.

## Checks

- Known answer: the same code reproduces UpRev's own 2026-09-20 file byte for byte.
- Only the intended words, the map slots and the checksum words differ. Checksums
  verify, and the container round-trips.
- 3,377 logged warm reads through both ROMs' pulse chains (logged ÷ predicted on the old
  ROM: median 0.975). Fuel delivered, new ÷ old, by what the injectors really are:

| | idle | light cruise | cruise | high load |
|---|---|---|---|---|
| 694 cc, supplier dead times | 1.06 | 1.03 | 1.01 | 1.01 |
| 694 cc, bench-test dead times | 0.92 | 0.96 | 0.99 | 0.99 |
| 674 cc, supplier dead times | 1.03 | 1.00 | 0.98 | 0.98 |
| 715 cc, supplier dead times | 1.09 | 1.06 | 1.04 | 1.04 |
| supplier dead times + 0.10 ms | 0.91 | 0.94 | 0.97 | 0.99 |
| supplier dead times - 0.10 ms | 1.20 | 1.12 | 1.04 | 1.02 |
| the withdrawn first file, supplier dead times | 1.06 | 1.06 | 1.06 | 1.05 |

- Duty at 6,000 rpm and the air-charge ceiling: 65 %.

## Timing (degrees BTDC, knock control healthy)

Computed from the ECM's own sum, 27C6 + trim − 64 + 2. The +2 is the median residual of
337 warm reads on 2026-11-11/12, which also show the ECM was reading trim B.

| rpm | X 80 | 88 | 96 | 104 | 112 | 120 | 128+ |
|---|---|---|---|---|---|---|---|
| 1,200 | 9 | 8 | 6 | 5 | 4 | 4 | 2 |
| 2,000 | 20 | 15 | 12 | 8 | 7 | 6 | 6 |
| 2,800 | 22 | 18 | 15 | 10 | 8 | 7 | 7 |
| 3,600 | 20 | 17 | 14 | 10 | 9 | 8 | 8 |
| 4,400 | 22 | 20 | 17 | 14 | 12 | 10 | 10 |
| 5,200 | 23 | 20 | 18 | 15 | 13 | 12 | 12 |

Above 5,000 rpm the residual was +3.5 to +4 (6 reads), so expect about 2° more there.

**The knock repair changes timing everywhere, not only in boost.** From at least
2026-07-26 KS1 read open and the ECM held a fixed −5° at load. With the new sensors
and harness (operator, 2026-12-25) that 5° comes back, so light and medium load will
show more timing than any stored log. If the circuit still faults, every number above
is 5° lower.

## Predictions, frozen before the first start

1. **Knock circuit:** `ECM_KS1_LEVEL` about 127 (healthy 50–199, was 255),
   `ECM_KS_FAULT_FLAGS` bit 7 clear, `ECM_KNOCK_RETARD_TARGET` not a constant −5.0,
   HI DET clear. Anything else: no boosted pulls.
2. **Warm idle, purge off:** total trim between −20 % and +25 % on both banks. Same percent at idle
   and cruise means the flow figure is off; much larger at idle means the dead time is.
3. **Full pedal:** plate held near 40 % at 2,400–4,200 rpm, fuel cut at 4,500 rpm. That is not a
   boost limit at low rpm: see "The 85 mm pulley".
4. **Timing at X ≥ 112:** within ±2° of the table with no knock retard.
5. **P1800** sets (VIAS solenoid removed) and changes nothing else.

Don't read DID `0x120B` for knock health any more: it reports the lowest active item, and
P1800 (`0x33`) now comes before P0328 (`0xAB`). Use the RAM channels above.

## First drive (2026-12-26 00:03-00:16Z) and the revision `-3`

Session `_capture-tuning-2026-12-25T235826`: neighborhood, hilly, several full-pedal pulls.

- **The rich target was not delivered.** Below 3,400 rpm the table asked for phi 1.15-1.34 (up to
  39,000 BFS) while the ECM held 14.7:1, closed loop, lambda 0.99, for up to 3 s. The cause is stock
  logic (`docs/ecu-firmware-analysis.md`, enrichment state): without the full-throttle switch (78 %
  target throttle, which the torque cap makes unreachable) the state machine waits, then ramps.
  Stepping it on the logged load and rpm at 102.4 ms per step puts 93 % of 72 reads of the
  final target within 0.05 phi (8 % at 10.24 ms). It says the mixture was short of the request for
  36.8 of 40.9 s.
- **The startup tune's own design exposed it:** the torque cap was meant as a first-drive ceiling,
  and it also keeps the fast path (full-throttle switch) from ever arming.
- **No knock:** retard 0 throughout, KS1/KS2 126-127, no codes. *(2026-12-26: eight reads at 23:23:57-23:24:34Z, at idle, say
  +0.5 to +93°. They are not knock: retard is never positive and timing held 17°. A second program was reading memory on
  0x7E0 through that whole capture, `_capture-tuning-2026-12-25T232209`, 3,565 requests, and its replies crossed into
  CANary's. No other tuning capture from 2026-11-10 on has such requests or such a value. Don't use that one's `mem:` channels.)*
- **Injector settings hold.** Fuel the steady closed loop wants, bank 1: +0.4 % at idle (721 reads),
  -2.0 % at BFS 24-30,000 (16), +2.1 % at 36-42,000 (9). The one settled enriched stretch was
  3.3-3.5 % lean of the request. Left alone. Below BFS 5,500 (coasting) the trims hit +25 %: few
  reads, not corrected.
- **The operator felt a power cut:** the 4,500 rpm rev cut, 4,619 rpm at 00:10:11.7Z. Unchanged in `-3`.

**`ZS44A-Tuned-20261225-3.OsirisROM`** (SHA-256 `19d9d89b...5005`, image `7c028837...8a01`): `-2` with cal
`0x8794` 25 -> 0 and the checksum words, nothing else (three bytes differ). Both waiting states then
fall through to state 3, which delivers the lookup at once. Script `build_rom_enrichment.py`,
simulation `enrichment_delay_sim.py`.

Predictions for `-3`, frozen before its flash:

1. With `mem:ECM_TARGET_LOOKUP_GATED` above 1.05 for at least 0.5 s, `mem:ECM_TARGET_EQUIV_RATIO` is within 0.05 of it
   on at least 90 % of reads. Failing: held at 1.00 below 3,400 rpm.
2. Lambda settles at 0.76-0.84 within 1.5 s of a request of 1.28-1.32. Failing: above 0.86.
3. Knock retard stays 0. Timing in a pull reads a few degrees higher than on `-2`, because the
   enrichment retard (3 deg while the request is unmet) drops out.
4. Idle and cruise trims stay within 3 % of this drive's.

## Second drive on `-3` (2026-12-26 01:20-01:59Z)

Flashed about 00:46Z and confirmed by reading the changed byte and both checksum words back from the
ECM. Captures `_capture-tuning-2026-12-26T012053`, `T012837` and `T014603`. Scripts are in the session
scratch directory; the measures are restated here.

| Prediction | Result |
|---|---|
| 1. Final target within 0.05 of the request on >= 90 % of reads | **Held:** 59 of 60 (3 of 41 on `-2`) |
| 2. Lambda 0.76-0.84 within 1.5 s, never above 0.86 | **Partly:** from 1.4 s on, 16 of 23 reads are at or under 0.840 and the rest 0.843-0.858 |
| 3. No knock retard | **Held:** 0 on all 3,756 reads; KS1/KS2 126-127, no codes |
| 4. Idle and cruise trims within 3 % of the first drive | **Missed at idle:** the need moved from +0.4 % to +2.4 % and then -4.4 % (warmer). Cruise -5 to +2 % on 4-13 reads a bin |

- **Boosted fuel settles 7.4 % lean of the request** (median of 28 reads more than 1 s into a stretch with a
  steady request, IQR 6.8-8.4 %, 1,800-3,625 rpm, BFS 36,100-39,250): lambda 0.834, about 12.3:1. It isn't
  sensor delay, because it doesn't shrink between 1.5 and 3 s. Cruise needs no such correction, which
  points at boost (injector pressure drop) rather than at flow or dead time. Bank 1's factory sensor
  only, good to about +/-5 % when rich.
- **Boost** peaked at about 20-25 kPa over ambient (3-3.5 psi) at 35-45 % throttle. Air charge stayed near
  39,000 BFS. Injector duty 23 % at most.
- **Misfires** (Mode 06, key on after each leg): 2-1-0-1-2-0, then 0-0-0-0-0-1.
- **Coolant climbed to 106 degC at idle** at the end (01:49:40-01:52:20Z), then fell to 84 in under a minute
  once the engine was revved. Pulls and cruise held 81-91. A drop that fast is cooler water reaching
  the sensor, so coolant was not circulating properly at idle: trapped air, low coolant or a
  sticking thermostat. The kit manual (pages 71 and 74) requires bleeding the engine circuit after the
  first run. **No more driving until that is resolved** (`labelled_events.yaml`).

## `ZS44A-Tuned-20261225-4` (flashed 2026-12-26 15:31Z)

Flashed by the operator at 08:31 MST, Pi unplugged, so there is no flash capture. Before it the
operator found the radiator low and topped it off; more air may still come out over the next few
heat cycles. The idle temperature has not been re-checked yet.
Read back at 15:45Z, engine off: checksums, rev-cut words and all 64 target cells match the file, two
reads each. No stored codes; learned trims 0.0 %.

SHA-256 `8601ba60...1a4c`, image `7dd8ab29...9940`; `build_rom_boost_fuel.py`, `review.json` in
`~/canary-data/rom-candidates/20261225-4/`. From `-3`, in all five map slots, plus checksums:

- **Fuel Targets** x1.07 at X 100-110, x1.04 at X 93, x1.05 in the last two columns, only where a cell was
  already richer than 14.7.
- **Rev cut** 5,500 rpm, resume 5,300 (alternate 5,400 / 5,200). Not removed: stock is 6,350.
- The torque cap (`0x9308` = 0), timing and injector words are unchanged.

Predictions, frozen before its flash: the same settled measure reads lambda 0.76-0.80 (about 11.5:1) at
the same rpm and BFS (failing: above 0.82); knock retard stays 0; idle and cruise trims don't move
beyond their session-to-session spread, because no cell they use changed.

**Before the torque cap comes off:** the coolant fault fixed and shown at idle, a clean drive on `-4`, and a rail
pressure reading under load (the gauge needs an adapter for the new rail).

## TMAP wired (2026-12-26 01:28Z)

The kit's Bosch 0 261 230 416 is on the HAT rev 2.1 sensor terminals (J2 8-11). `hardware.hat_adc` is on and
`hardware.usb_adc` off since 01:18Z on the Pi.

- **Pinout confirmed by behavior:** 1 ground, 2 NTC, 3 +5 V, 4 pressure. The first landing order was wrong.
  It read a believable 77 kPa and 47 degC, but the voltage was a function of the resistance (engine-on
  values predicted from engine-off data to 0.2 mV) and ignored the engine starting. After the
  wires were swapped, the voltage was steady at 1.405 V engine off and fell to 0.63 V within 2 s of cranking.
- **The pressure scale is not pinned.** Engine off: ratio 0.2810 at 79 kPa and 0.2869 at 81 kPa (PID 0x33, 1 kPa
  steps). The published 4 bar curve (50 kPa = 0.40 V) reads 133 kPa there and is ruled out; the
  3 bar one (27 kPa = 0.5 V, 289 = 4.5 V) reads 7 kPa high at both. Boost above uses 54-66 kPa/V from
  the 79 kPa point. Engine-off readings at a very different altitude would fix the slope.
  **Settled 2026-12-27:** Bosch's catalog prints this part's curve, 0.40 V at 10 kPa and 4.65 V at 300 kPa
  (68.2 kPa/V). It fits the engine-off reads within 0.6 kPa. `charge_air_sensor.yaml` has it.
- **`PORT_V1_*` and `PORT_R1_*` before 2026-12-26T01:28:10Z are the miswired sensor.** Don't use them.
- No CAN frame was dropped with the ADC at 500 bursts/s, idling or driving.

## No TMAP on the first tests

Written before the TMAP was wired; see the section above. The kit's TMAP was on the truck but not
wired to CANary (operator, 2026-12-25), so the
first logs have **no boost and no charge temperature**. What that changes:

- **Watch instead:** knock retard and KS levels, λ against `ECM_TARGET_EQUIV_RATIO`,
  `sensor:FUEL_PRESSURE`, and air per revolution (BFS, or MAF ÷ rpm) against the November
  NA pulls, which peaked near BFS 38,500. Above that, the blower is making boost. It can't
  be turned into a psi figure without the charge temperature.
- **λ leaner than commanded at high load is expected** (the uncorrected pressure drop), and
  can't be split into boost, rail and MAF error. Judge it by λ itself: ease off if it is
  leaner than about 0.85 above BFS 38,500.
- **Heat soak is invisible.** Keep loaded runs short and spaced out.
- Keep the torque cap and rev limit until the TMAP is logging. Injector words can be
  corrected without it, from idle and cruise trims.

## The 85 mm pulley (operator, 2026-12-25: kit Level 2)

**Superseded 2026-12-26 by measurement:** the blower moves about 2.0 L per crank revolution, so open throttle
is nearer BFS 43,000-46,000 than the range below
([boost fuel and throttle cap](2026-12-26-boost-fuel-and-throttle-cap.md)). The crank pulley is 166 mm.

Blower airflow is 1.9 L × crank ÷ 85 mm × efficiency per engine revolution. The crank pulley
diameter isn't published anywhere found, so this is a range for 140–170 mm and 88–94 %
efficiency, at 81 kPa and 20 °C. Counts come from this truck's logs (21,712 BFS counts per g/rev;
NA peak 38,500). Estimates, not measurements.

- **Open throttle:** BFS about 57,500–74,700, so roughly 7–12 psi at home. **The ECM's air ceiling is
  65,280.** A crank pulley of about 150 mm or more could pass it at home, and cold air adds up to
  12 %. Above the ceiling fuel stops rising and the mixture goes lean by the excess.
- **With the torque cap on:** the ~40 % plate passes as much as an effective 560 mm² (191 NA reads at
  36–44 % throttle, 2026-11-10..12; IQR 476–641), scaled to the 75 mm body
  (`plate_airflow.py`). Expected BFS at full pedal, against NA full throttle:

| rpm | capped, supercharged | NA full throttle |
|---|---|---|
| 2,000 | 51,300–61,900 | 34,800 |
| 2,400 | 49,000–57,500 | 36,000 |
| 2,800 | 46,400–53,000 | 36,100 |
| 3,600 | 41,100–44,200 | 38,000 |
| 4,000 | 38,400–40,100 | 38,200 |

So the cap keeps this tune under the ceiling at 20 °C, and near NA airflow from 3,600 rpm. Below
3,000 rpm full pedal still makes real boost. **No full pedal on the first drives.**

**Before the cap comes off:** log BFS at full pedal and work out the open-throttle figure. If it lands
above about 62,000, the next tune must lower K (and re-place the load axes) first.

## The intake

Z1's cold air intake for the Xterra, with the factory MAF sensor. **Bore at the sensor: about
78.44 mm, against about 78.36 mm for the stock air box** (both measured by the operator, 2026-12-25).
The area ratio is 1.002, so the stock MAF curve is kept. If each reading were 0.3 mm off in opposite
directions, the error would be about 1.7 %. The bore settles the scaling only: a different airflow
profile at the sensor can still shift the reading a little, and the trims will show it.

## Spark plugs

The kit's plugs, one step colder, gapped to about 0.033 in (0.84 mm) against 1.1 mm stock (operator,
2026-12-25). No table depends on it. A breakup or misfire that
appears only in boost points at the gap before the fuel or timing tables.

## Thermostat

A cooler 170 °F (77 °C) thermostat (operator, 2026-12-25). Expect warm coolant below November's
85-95 °C, so compare warm idle and trims at matched coolant temperature. The FSM's P0128 check
passes above 71 °C (EC-139). The ECM's base idle target is 700 rpm at 70 °C and 625 at 80 °C.
Idle air volume learning needs 70 °C, so the engine must not sit off for minutes before the pedal steps.

## Limits of this tune

- Home altitude only. At sea level full boost would almost certainly pass the ECM's air-charge ceiling
  (65,280 counts) and run lean with today's K.
- The MAF curve is the stock housing's, which the matching bore supports. An off-idle trim error
  therefore points at injector flow or fuel pressure before the MAF.
- 91 octane or better.
- The ECM reads inlet air, not charge air, so it pulls no timing for a heat-soaked
  intercooler. Leave time between pulls.

## Lifting the ceiling

One step per flash, each after a log with knock retard near 0, λ no leaner than about 0.85 in
boost and the rail above 45 psi under load: injector words from the trims first; then, with the
TMAP logging, the torque cap
(`0x9308` back to 32,767) with the rev limit still at 4,500; then the rev limit; then
fuel and timing.

## What the simulator says `-4` will ask for (desk, 2026-12-25)

Run on 91 steady reads above 45 g/s from the three `-3` captures of 2026-12-26 (01:20, 01:28,
01:46). The simulator computes the fuel target from airflow and rpm alone. Against the ECM's recorded
target on `-3`, the 21 rich reads come out a median 0.023 phi richer than recorded (about 0.3 AFR; 90 %
within 0.086 phi). The four richest are within 0.13 AFR. The other 70 are at 14.7 on both.

| Base fuel schedule | Reads | `-3` recorded | `-3` simulated | `-4` simulated |
|---|---|---|---|---|
| under 30,000, below 3,500 rpm | 65 | 14.70 | 14.70 | 14.70 |
| 34,000-38,000, 2,500-3,500 rpm | 4 | 12.85 | 12.30 | 11.51 |
| 38,000-42,000, 1,500-3,500 rpm | 4 | 11.4-11.5 | 11.3-11.4 | 10.6-10.7 |

These are the ECM's targets, not delivered AFR: no plant exists for this engine yet. The reads stop
at a base fuel schedule of about 40,200 and 4,050 rpm, so nothing here speaks for the higher boost columns.
