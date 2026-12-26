# Boost fuel and throttle cap: `ZS44A-Tuned-20261226-1` (2026-12-26)

Written before the flash. Follows [the startup tune](2026-12-25-supercharger-startup-tune.md).

- **File:** `Desktop/Uprev/Tuned ROMs/ZS44A-Tuned-20261226-1.OsirisROM`, SHA-256 `b23abacb…3b11`,
  image `e3e6c397…0642`. Base: the running `ZS44A-Tuned-20261225-4`.
- **Changes:** Fuel Targets leaner in boost; torque cap `0x8EBC` 3,138 → 3,400. 230 bytes with the
  slot copies and checksums. Timing, rev cut (5,500 rpm), injector words and the hold limit are unchanged.
- **Scripts:** `~/canary-data/analysis-scripts/2026-12-26/`: `table.py` (every supercharged capture, one
  row per round, joined on wire time), `cap_model.py`, `plate_scale.py`, `build_rom.py`, `preview.py`,
  `score_20261226_1.py`.

## What the `-4` drives showed

Captures `_capture-tuning-2026-12-26T154650` and `T160758` (31 minutes, 5,860 rounds).

**`-4` is too rich once the mixture settles.** Its prediction (lambda 0.76-0.80) missed:

| Time into a rich stretch | lambda x asked phi, `-3` | `-4` |
|---|---|---|
| 1-1.5 s | 1.11 (10 reads) | 0.99 (39) |
| 1.5-2 s | 1.08 (12) | 0.98 (38) |
| 2-3 s | 1.05 (5) | 0.95 (43) |
| 4 s and up | none | 0.94 (108; lambda 0.684-0.688, near the sensor's 10.0:1 floor, so perhaps richer) |

- The +7 % in `-4` was sized from `-3` reads that were mostly under 2 s old.
- That isn't the whole gap. At the same asked phi (1.25-1.30) `-3` read 1.05-1.09 and `-4` 0.92-0.97.
  The ECM metered the same pulse per BFS and phi on both (1.324 and 1.317), so the fuel or its burning
  differed, not the command. `-3` ran on the engine that was overheating with low coolant, in short
  stabs. Cause not established. **The new target therefore covers both cases, not the `-4` one alone.**

**The throttle follows the cap.** The ECM's own chain from cap word to opening (`0x075A16`, `0x0756E0`,
`0x07248C`) predicts 34-46 % at 2,000-4,400 rpm. 93 steady reads held at the cap sat 0.66 points above
it, sd 0.31.

> **Corrected later on 2026-12-26.** The crank pulley is not 166 mm where the belt runs. The operator measured
> 152 mm over the belt (4.5 mm thick) and about 85 mm at the blower pulley, so the drive ratio is about 1.70, not 1.95.
> The shortfall below is then about 16 % (20 % on the few reads inside Eaton's map), not 30 %, and the 108 mm
> pulley is ruled out. See "Results".

**The blower moves about 2.0 L of inlet air per crank revolution, not the 2.8-3.6 assumed.** Two steps:

1. The plate, from November's naturally aspirated drives: flow area is 0.0567 mm² per count of the ECM's
   own area curve, the same within 3 % from 14 to 36 % throttle. The 75 mm body passes (75/70)² of that.
2. With the plate known, pressure behind it is 88-95 % of outside at 34-45 % throttle and 1,800-3,600 rpm.
   Dividing airflow by it gives 1.92-2.06 L per revolution, rising slightly with rpm. Low-rpm pulls at
   60-65 % throttle, where the plate hardly matters, agree (1.7-1.9 L at 1,700-1,800 rpm).

The TMAP agrees: MAF airflow over the charge density from its pressure and temperature gives an engine VE of
0.80 in boost at 2,200-2,600 rpm (110 steady reads; 0.80-0.84 over the scales in use, 54-72 kPa/V), against
0.83 at full throttle naturally aspirated. Twice the boost would need a VE near 0.6.

So the startup doc's open-throttle estimate (BFS 57,500-74,700, 7-12 psi) was too high. Expect about
43,000-46,000 and 3.5-5.5 psi. The pressure scale (54-72 kPa/V) rests on engine-off pairs over 79-82 kPa, so
psi is good to about +/-15 %; the predictions below use the voltage.

**That is about 30 % less than Eaton's map says it should move.** The crank pulley is 166 mm: two replacements for
Nissan's 12303-EA21B list that outside diameter ([Dorman 594-432](https://partshawk.com/dorman-products-594-432-engine-harmonic-balancer.html),
[Dayco PB1664N](https://shop.advanceautoparts.com/p/powerbond-premium-oem-replacement-harmonic-balancer-166mm-diameter-pb1664n/11349612-P)),
the truck still has the stock one (operator), and the kit drives the blower from it with one 7-rib belt. With an
85 mm blower pulley the ratio is 1.95. [Eaton's R1900 map](https://www.superchargerforums.com/threads/eaton-compressor-maps.94/)
(`blower_map.py`, read from the image) gives volumetric efficiency 0.79 at 5,000 blower rpm and 0.90 at 8,000, at pressure
ratio 1.4. Read by read, at each one's own speed and pressure ratio (`blower_share.py`, 151 steady reads):

| rpm | Reads | Measured L/rev | Eaton's map | Share |
|---|---|---|---|---|
| 2,000-2,400 | 106 | 1.97 | 2.78 | 0.70 |
| 2,400-2,800 | 35 | 2.01 | 2.92 | 0.69 |
| 2,800-3,200 | 10 | 2.07 | 3.05 | 0.68 |

- **The share is flat**: 0.69 from under 1 to 3 inHg behind the throttle, and 0.72 on the one steady read at 65 % throttle.
  A stuck-open bypass would lose a larger share at low rpm; one opened by vacuum would lose more at small openings.
  Neither shows.
- **A slower drive fits best.** A blower pulley of about 108 mm instead of 85 mm explains the whole gap. The 85 mm is the
  kit's Level 2 figure; nobody has recorded measuring the one on the truck. Belt slip would have to be a steady 30 %.
- Limits: blower speeds under 5,000 rpm (2,560 engine rpm) are off the map's edge and extrapolated. The plate model and the
  MAF each add a few percent. Neither closes a 30 % gap.

**Charge temperature doesn't fall when the load does.** 40 °C (105 °F) in boost and 39 °C at closed-loop
cruise, with 7 °C air at the MAF, and only 3 °C lower after ten easy minutes. A liquid intercooler that is
circulating should come well below that. Either its water isn't moving (pump, air pocket) or the sensor reads
the metal around it. The thermistor curve is a typical Bosch one, checked at one cold point (16.4 against
15 °C coolant).

**No knock:** retard 0 on 980 reads above 30,000 BFS across `-2`, `-3` and `-4`.

## Where there is performance

| Lever | What the data says |
|---|---|
| Throttle, 2,400-4,800 rpm | The cap costs 8-16 % airflow there. **In this file.** |
| Throttle below about 2,200 rpm | 1-3 %: the plate is nearly out of the way already |
| Blower output | The largest: about a third less air than the parts should move. A hardware check, not a tune |
| Timing | 8-10° in boost with no retard at all, so there is probably room. **Next step**, after a clean drive at the new airflow; not in this file, because more air, less fuel and more timing together could not be told apart |

## The new values

Fuel Targets as AFR, columns X 52 68 93 100 108 110 127 128. X 128 is BFS 44,019.

| rpm | 52 | 68 | 93 | 100 | 108 | 110 | 127 | 128 |
|---|---|---|---|---|---|---|---|---|
| 1,200 | 14.7 | 14.7 | 14.7 | 13.3 | 12.4 | 12.1 | 11.5 | 11.5 |
| 1,600 | 14.7 | 14.7 | 14.7 | 13.1 | 12.2 | 12.0 | 11.3 | 11.3 |
| 2,000 | 14.7 | 14.7 | 14.7 | 13.1 | 12.1 | 11.9 | 11.3 | 11.3 |
| 2,800 | 14.7 | 14.7 | 14.7 | 12.9 | 12.0 | 11.8 | 11.2 | 11.2 |
| 3,600 | 14.7 | 14.7 | 14.0 | 12.5 | 11.8 | 11.5 | 11.1 | 11.1 |
| 4,000 | 14.7 | 14.7 | 12.9 | 12.3 | 11.7 | 11.5 | 11.0 | 11.0 |
| 4,400 | 14.7 | 13.5 | 12.3 | 12.0 | 11.5 | 11.3 | 10.9 | 10.9 |
| 5,200 | 12.8 | 12.4 | 11.8 | 11.5 | 11.2 | 11.1 | 10.8 | 10.8 |

On the `-4` drive's own load and rpm (BFS 34,000-42,000) this asks for 11.7:1 at the median. Delivered: about 11.0 in long
pulls, 11.7 in short ones, and 12.6 if the engine behaves as it did on `-3`, which `-3` ran without knock.
The last columns stay richer because the new cap reaches them and the injectors lose pressure as boost rises.

Throttle ceiling, percent on PID `0x11`:

| rpm | 2,000 | 2,400 | 2,800 | 3,200 | 3,600 | 4,000 | 4,400 | 4,800 | 5,200 |
|---|---|---|---|---|---|---|---|---|---|
| `-4` | 45 | 34 | 36 | 37 | 42 | 38 | 43 | 53 | 64 |
| new | open | 59 | 58 | 56 | open | 53 | 65 | 82 | open |

The cap is a flat torque and the ECM's torque map isn't, hence the open band near 3,600 rpm. Air changes
little across it (BFS 42,000-44,000), since the plate is no longer what limits it.

**Why not remove the cap.** Rail pressure under load has never been read on this fuel system, and
airflow goes to about 180 g/s against 148 seen. **This cap does not protect the engine if the blower starts moving what
Eaton's map says.** At 7 °C that would be BFS 52,000-63,000 and 7.5-12 psi from 2,000 to 4,400 rpm, and about 65,700 from
4,800 rpm, over the ECM's 65,280 ceiling. The fuel and timing tables end at 44,019.

## Predictions, frozen before the flash

Warm, `tuning` capture, scored by `score_20261226_1.py`. Medians.

1. BFS 36,000-42,000: asked phi 1.20-1.29; lambda 0.73-0.80 at 3 s or more into a stretch and 0.77-0.87
   at 1-2 s. *Failing:* above 0.82 at 3 s or more.
2. Throttle held at the cap sits -0.3 to +1.7 points from the ceiling above, 2,300-4,900 rpm.
3. BFS 41,000-45,500 with throttle over 50 %, 2,300-4,900 rpm. *Failing high* (above 50,000) means the
   blower moves far more than measured here.
4. Peak boost 0.42-0.55 V over ambient on the TMAP (about 3.5-5.5 psi). It was 0.37-0.39 V on `-4`.
5. Knock retard 0.
6. Cruise trims within 3 points of `-4`'s (-3.9 % and -4.7 %).

**Lift if** the engine pings, lambda goes above 0.88 after 2 s in boost, or BFS passes 62,000.

**Before full pedal:** check that the intercooler pump runs and its water moves. **If the blower pulley,
belt or bypass valve is changed, this tune is no longer good for full pedal**: log part throttle and build a new one.

## Results: first drive, 2026-12-26 17:44Z-18:16Z

Flashed about 17:44Z. Engine at temperature, 81 kPa, 9-14 °C at the MAF. Reads are few: the boosted stretches were short.

| # | Prediction | Result | |
|---|---|---|---|
| 1 | lambda 0.73-0.80 at 3 s or more | 0.824 (6 reads) | **missed**, over the 0.82 failing line |
| 1 | lambda 0.77-0.87 at 1-2 s | 0.846 (9) | held |
| 1 | asked phi 1.20-1.29 | 1.258 (17) | held |
| 2 | throttle -0.3 to +1.7 from the ceiling | +0.37 (5) | held |
| 3 | BFS 41,000-45,500 over 50 % throttle | 42,909 (11), max 45,746 | held |
| 4 | peak boost 0.42-0.55 V | 0.486 V | held |
| 5 | knock retard 0 | 0 of 2,830 | held |
| 6 | cruise trims within 3 points of `-4` | +0.8 / 0.0 % (57) | **missed**, 4-5 points up |

**Fuel delivery is not the same from drive to drive.** At one and the same request (phi 1.24-1.30) lambda x phi was
1.05 here (15 reads), 1.07 on `-3` (8) and 0.93 on `-4` (13). Cruise trims moved the same way: on one wider filter
(286 reads) about -2 % on `-3` and here, -5 % on `-4`. `-4` is the odd one out, and the table did not cause it. Cause not established; rail
pressure under load has still never been read.

**The blower.** At 55-77 % throttle with almost no inlet vacuum (17 reads) it still moved 1.9-2.2 L per revolution, so the
throttle was not the limit. With the measured pulleys that is about 16 % under Eaton's map (20 % on the 8 reads
inside it; the rest extrapolate below 5,000 blower rpm). A MAF reading 5 % low in boost, which the lean mixture
allows, and inlet air 10 °C warmer than at the MAF would leave 8-13 %. **No hardware fault is established.** The
diverter hose is routed as Z1's manual shows (operator). Still open: whether its arm rests on the stop with the
engine off, and belt slip; the blower's whine against rpm would measure the ratio directly.
Scripts: `ratio_from_belt.py`, `audit.py`.

**Charge temperature** was 44 °C at the median in boost, 49 °C at most, and fell to 37-40 °C in the last leg. The operator
hears water gurgling in the intercooler pump, so there is air in its lines.

## Next file: `ZS44A-Tuned-20261226-2`

SHA-256 `c768641a…9c58`, image `3fc68c7f…45e4`, from `-1`. **One change:** enriched Fuel Targets cells from X 93 up are
4 % richer. Every cell lies between `-1` and `-4`, both already driven. Cap, timing, rev cut and injector words
are unchanged. Timing waits: with delivery moving 11 % between drives and rail pressure unread, it would add
load to a fuel supply nobody has checked.

On `-1`'s own reads it asks for phi 1.31 at BFS 38,000-42,000 (was 1.26) and 1.36 above. Expected lambda is 0.80 if fuel
arrives as on `-1` and 0.71 if it arrives as on `-4`.

### Predictions, frozen before the flash

Warm, `tuning` capture. Medians, steady reads.

1. BFS 36,000-42,000: asked phi 1.25-1.34. Lambda 0.76-0.82 at 2 s or more into a stretch. *Failing lean:* above 0.85.
   *Below 0.74* means delivery is back to `-4`'s: look for the cause, don't edit the table again.
2. Throttle, BFS, boost voltage and knock as predicted for `-1` above. None of them should move.
3. Cruise trims between -6 and +3 %. The edit doesn't touch cruise, so a move here is delivery, not the tune.

**Lift if** the engine pings, lambda goes above 0.88 after 2 s in boost, or BFS passes 62,000. The pulley, belt and
diverter warning above still applies.
