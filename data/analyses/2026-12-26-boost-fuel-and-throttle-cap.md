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
diverter hose is routed as Z1's manual shows (operator). Its arm rests on the stop with the
engine off (operator, 2026-12-26 23:14Z). Still open: belt slip; the blower's whine against rpm would measure the ratio directly.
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

Flashed 2026-12-26T23:12:06.96Z and verified from the CAN capture (16/16 range CRCs).

### Predictions, frozen before the flash

Warm, `tuning` capture. Medians, steady reads.

1. BFS 36,000-42,000: asked phi 1.25-1.34. Lambda 0.76-0.82 at 2 s or more into a stretch. *Failing lean:* above 0.85.
   *Below 0.74* means delivery is back to `-4`'s: look for the cause, don't edit the table again.
2. Throttle, BFS, boost voltage and knock as predicted for `-1` above. None of them should move.
3. Cruise trims between -6 and +3 %. The edit doesn't touch cruise, so a move here is delivery, not the tune.

**Lift if** the engine pings, lambda goes above 0.88 after 2 s in boost, or BFS passes 62,000. The pulley, belt and
diverter warning above still applies.

## Results: `-2`'s first drives, 2026-12-26 23:59Z-00:22Z and from 01:32Z

17 boosted stretches in the first drive, up to 5,112 rpm and 183 g/s at the MAF. 7 °C at the inlet.

| # | Prediction | Result | |
|---|---|---|---|
| 1 | lambda 0.76-0.82 at 2 s or more | 0.754 (9 reads) | **missed**, 0.006 rich; not below the 0.74 line |
| 1 | asked phi 1.25-1.34 | 1.320 (13) | held |
| 2 | throttle, BFS, boost, knock as `-1` | -0.07 / 44,240 (max 48,026) / 0.51 V / 0 of 2,940 | held |
| 3 | cruise trims -6 to +3 % | -3.1 / -3.9 % (34) | held |

- **Delivery was 1.01 x asked** (67 reads, 1 s or more in), between `-1`'s 1.055 and `-4`'s 0.944.
- **Fuel kept up at the top.** Lambda ended the longest pulls at 0.68-0.73 at 4,400-4,900 rpm and BFS 47,000-48,000,
  richer than asked. A supply running out goes lean there. Rail pressure is still unread.
- **A lead on the swings, not a finding:** drives with colder inlet air tend to read richer, at idle and cruise
  too (medians, five drives, everything else uncontrolled). The NA engine's idle did the same in November.
- **Lean for about a second when boost is asked for under 2,000 rpm:** 0.90 at 17:18 and 0.91 at 18:36 MST. Not new, and
  no knock. The timing edit below leaves those rows alone.

## Next file: `ZS44A-Tuned-20261226-3`

SHA-256 `ba1b1ba4…a997`, image `bf89ce65…a84f`, from `-2`. **One change:** Timing Trim A and B, +2° at X 104-128 and +1° at X 96
from 2,400 rpm up, +1° at X 104-128 at 2,000 rpm. Nothing at 1,600 rpm or below. Every changed cell stays at or under
the naturally aspirated tune's. Fuel, torque cap, the 5,500 rpm cut and injector words are unchanged.

Flashed 2026-12-27T01:43:59.92Z and verified from the CAN capture (16/16 range CRCs).

`-2`'s own reads sit a median 1.4° above its table (37 reads, IQR 1.0-2.0; `timing_residual.py`).

### Predictions, frozen before the flash

Warm, `tuning` capture, steady reads.

1. Timing at X 104 or more and 2,400 rpm or more: 0.4-2.4° above `-3`'s own table (so about 2° above `-2`'s logs).
2. Knock retard 0 to -1°. *Failing:* any read at -3° or worse, or -2° in two separate pulls: go back to `-2`.
3. Fuel as `-2`: asked phi 1.25-1.34, lambda 0.71-0.82 at 2 s or more. Throttle, BFS and boost unchanged.

**Lift if** it pings or lambda passes 0.88 after 2 s in boost. Today's air was 7-11 °C; a hot day is a new test of this file.

## Results: `-3`'s first drive, 2026-12-27 01:48Z-02:08Z

19 boosted stretches to 4,738 rpm, air 1-16 °C at the inlet, charge air 26 °C at the median in boost.

| # | Prediction | Result | |
|---|---|---|---|
| 1 | timing 0.4-2.4° above `-3`'s own table | 1.0° (42 reads, IQR 0.6-1.1) | held |
| 2 | knock retard 0 to -1° | 0 on all 2,307 reads | held |
| 3 | lambda 0.71-0.82 at 2 s or more | 0.729 (5) | held |
| 3 | asked phi 1.25-1.34 | 1.297 (14) | held |
| 3 | throttle, BFS, boost as before | +0.56 (2) / 45,110 (9), max 48,038 / 0.49 V | held |

- Against `-2`'s table the logged timing moved from +1.4° to +3.0°, so the truck gained about 1.6° of the 2° asked for.
- Delivery 0.99 x asked (50 reads). The heaviest stretches end at lambda 0.68-0.71, about 10.0-10.4:1.
- The brief lean spell when boost is asked for from under 2,000 rpm is still there (0.91, 0.88 and 0.89).
- **To watch, not a finding:** at light load off idle (BFS 4,000-8,000) bank 1's trim has read above bank 2's on every
  supercharged tune so far (medians, 10-90 reads each). Cruise trims agree between banks.

**What this drive does not show:** knock margin in warm air. Every boosted read so far had inlet air near or below 16 °C.

## Next file: `ZS44A-Tuned-20261226-4`

SHA-256 `c9fa8ed2…c31d`, image `a87edb35…10da`, from `-3`. **One change:** the last two Fuel Targets columns (X 127 and 128) are up to
4 % leaner, never leaner than the X 110 column beside them, so 2 % at 5,200 rpm. Asked for at 3,600 rpm: 11.1:1, was 10.6:1.
Every changed cell lies between `-1` and `-3`, both driven. Timing, torque cap, rev cut and injector words are unchanged.

Flashed 2026-12-27T02:14:10.78Z and verified from the CAN capture (16/16 range CRCs).

Why only there: at X 127 and up `-2` and `-3` ran 10.71 and 10.57:1 (69 reads, asked 10.63). At X 110-127 `-1` ran 12.1-12.3:1,
so that part stays. The ECM's enrichment retard, which could add timing when a target gets leaner, read 0 on all 261
reads with the target above phi 1.25.

### Predictions, frozen before the flash

Warm, `tuning` capture, steady reads 1.5 s or more into a stretch.

1. X 127 and up: asked phi 1.31-1.36; lambda 0.72-0.79 (10.6-11.6:1). *Failing lean:* above 0.82 (12.05:1): go back to `-3`.
2. X 110-119: asked as on `-3` (11.2-11.4:1).
3. Knock retard 0 to -1°; timing 0.4-1.6° above the table. Throttle, BFS and boost unchanged.

**Lift if** it pings or lambda passes 0.88 after 2 s in boost.

### Where the mixture goes next (operator, 2026-12-26: 11.1:1 or leaner in boost)

**Superseded 2026-12-28: the target is 11.5:1.** See "The boost target is 11.5:1" at the end.

`-4` should deliver this at X 119 and up, taking `-2` and `-3`'s delivery ratio at each engine speed (82 reads):

| rpm | asked, `-3` | asked, `-4` | delivered / asked | expected, `-4` |
|---|---|---|---|---|
| 2,000 | 10.8 | 11.3 | 0.98 (15) | 11.1 |
| 2,800 | 10.8 | 11.2 | 1.03 (16) | 11.5 |
| 3,600 | 10.6 | 11.1 | 1.00 (32) | 11.1 |
| 4,400 | 10.5 | 10.9 | 1.00 (17) | 10.9 |
| 5,200 | 10.4 | 10.6 | 1.00 (2) | 10.6 |

So the step after `-4` is the 4,400 and 5,200 rpm rows, X 108 and up, to 11.1. It waits on `-4` holding its predictions and on more
than the 2 heavy-load reads above 4,600 rpm we have. Injector duty was about 40 % there, so the injectors have room; rail
pressure in boost is still unmeasured, and that is what the gauge adapter is for.

### Room for more timing

Probably, in cold air. On `-3` the heavy-load reads (X 104 and up) sat at 11° from 2,400 to 4,000 rpm, 12.5° to 4,600 and 15° above
that, with no retard on 130 reads. Knock control was running on 125 of them (`ECM_KNOCK_CONTROL_FLAGS` bit 5), so the zeros mean
something. Bit 7 of that byte is the A/C cut at full pedal, not knock.

Next step if `-4` is clean: +1 to +2° from 2,400 rpm up at X 104 and up, as its own file, ahead of the high-rpm fuel step. Limits on
the evidence: the sensors replaced on 2026-12-25 have never had a knock to react to, so nothing shows they would catch one over the
blower, and every read so far had cool inlet air. Recheck knock before trusting any of this timing in warm weather. Below 2,400 rpm
stays as it is: that is where the lean spells are.

## Result: `-4`, one cold drive (2026-12-27 15:11-15:35Z)

`_capture-tuning-2026-12-27T151142`: inlet air -1 to 16 degC, up to 5,500 rpm and 197 g/s, no codes, no dropped records. Trims
-3.1 % on both banks at cruise; learned trim still 0.

| Prediction | Read | Verdict |
|---|---|---|
| 1. Asked phi 1.31-1.36 at X 127 and up | 1.336 (20 reads) | held |
| 1. Lambda 0.72-0.79 | 0.762 (20; middle half 0.747-0.784) | held |
| 1. Nothing above 0.82 | three reads: 0.821, 0.857, 0.866 | **tripped** |
| 2. X 110-119 asked as on `-3` | phi 1.281 (28) | held |
| 3. Knock retard 0 to -1° | 0 on 2,521 reads | held |
| 3. Timing 0.4-1.6° above the table | 1.03° (32) | held |
| Lift rule: lambda above 0.88 after 2 s in boost | none | held |

Delivered after 2 s in boost: 10.85:1 at 1,800-2,400 rpm, 10.8 to 3,200, 11.35 to 4,000, 11.0 to 4,800, 10.5 above (1 read).
Peak boost 0.504 V over ambient on the TMAP.

**By the frozen rule this file goes back to `-3`.** The three reads came 2.0 s or less into a pull, one of them just after a shift
and one after the engine flared to 5,000 rpm. After 2 s the leanest was 0.796-0.798 (11.7:1). My recommendation is to keep `-4`,
because the next section shows the rule was reading the sensor's delay as much as the mixture. That is a change of rule after the
fact, so the operator decides it, and the next file's rule is written with the delay in it.

### The lean reads at the start of a pull are mostly delay

- The commanded pulse matches what the target asks within 1-4 % from the first half second, and the ECM's air charge follows the
  TMAP at every age (ratio 0.99-1.006). The fuel is asked for on time.
- Lambda arrives late: 0.4 s dead time plus a 0.45 s time constant, fitted on lift-offs only. That alone predicts the median lambda
  at every age of the pulls within about 1 %.
- **Not all of it.** 59 of 498 reads past 1.1 s are more than 6 % leaner than the delay explains, 14-17 % at worst, on every
  boosted tune. The three reads above are 7-14 % leaner. Those are real or unexplained.
- Pulls held past 3 s run about 6 % richer than asked.
- Both banks lag alike (0.75 s and 0.62 s here), with no codes, so nothing singles out a sensor. The target is sampled only every
  0.5 s, which is part of the figure. Before the supercharger there are 11 usable reads: too few to compare.

Scripts: `~/canary-data/analysis-scripts/2026-12-27/` (`lean_reads.py`, `tip_in.py`, `tip_in_lag.py`, `sensor_lag_by_bank.py`).

## `ZS44A-Tuned-20261227-1` (flashed 2026-12-27T16:42:34Z, scored below)

SHA-256 `3fd21079…ffdf3`, image `27479928…40e6`, from `-4`. **One change:** Timing Trim A and B, 29 cells each. +1° at X 112 and up from 2,400 to 3,600 rpm
(none at 3,600, X 112); +1° at X 112 and +2° at X 120 and up from 4,000 rpm. Below X 112 and below 2,400 rpm nothing moves. No
cell passes the timing `20261111-2` ran before the supercharger, so 3,600 to 5,200 rpm reach that ceiling and stop there. Fuel,
torque cap, rev cut and injector words are unchanged.

| rpm | X 112 | X 120 | X 128 | was |
|---|---|---|---|---|
| 2,400 | 9 | 8 | 8 | 8, 7, 7 |
| 2,800 | 11 | 10 | 10 | 10, 9, 9 |
| 3,200 | 12 | 11 | 11 | 11, 10, 10 |
| 3,600 | 11 | 11 | 11 | 11, 10, 10 |
| 4,000 | 14 | 13 | 13 | 13, 11, 11 |
| 4,400 | 15 | 14 | 14 | 14, 12, 12 |
| 4,800 | 15 | 15 | 15 | 14, 13, 13 |
| 5,200 | 16 | 16 | 16 | 15, 14, 14 |

**What limits it.** The ceiling is not a safe line in itself: boosted air knocks earlier than the same cell did before. The knock
sensors have never had a knock to react to, every read so far had inlet air at or below 16 degC, and rail pressure in boost is
unmeasured.

### Predictions, frozen before any flash

Warm, `tuning` capture for the whole drive, `mem:ECM_KNOCK_RETARD_TARGET` polled. "Settled" is 2 s or more into a pull.

1. Timing at X 112 and up reads 0.4-1.6° above the new table: +1° on `-4` from 2,400 to 3,600 rpm, +1 to +2° from 4,000 up.
2. Knock retard 0 to -1°. *Failing:* two reads in a row at -2° or lower: back to `-4`.
3. Settled lambda as on `-4`, 0.72-0.80 at X 127 and up. *Failing:* any settled read above 0.82: back to `-4`. Reads inside the
   first 2 s are reported, not judged, unless one passes 0.90.
4. Throttle, airflow and boost as on `-4`. The torque from 1-2° is about 1 %, below what one drive can show, so a clean drive
   proves it is tolerated and not that it is faster.

**Lift if** it pings.

### What the simulator says `-1` will command (desk, 2026-12-27, run after the predictions were frozen)

177 warm reads of the `-4` drive at X 104 and up from 2,000 rpm, through the ignition chain (`src.analysis.sim_timing`, code at
`852c3d80`). Recorded timing plus the simulated change, medians:

| rpm | Reads | `-4` recorded | `-1` simulated | Change |
|---|---|---|---|---|
| 2,000-2,400 | 64 | 10 | 10 | 0 |
| 2,400-2,800 | 41 | 9 | 10 | 0 to +1 |
| 2,800-3,600 | 34 | 11 | 12 | 0 to +1 |
| 3,600-4,000 | 13 | 11 | 12 | +1 to +2 |
| 4,000-4,400 | 11 | 12 | 14 | +1 to +2 |
| 4,400-4,800 | 7 | 15 | 17 | +2 |
| 4,800-5,600 | 7 | 16 | 18 | +2 |

Fuel target and base fuel schedule do not move. *Known answer:* recorded minus simulated timing on steady boosted reads is +0.92,
+1.00, +1.00 and +1.00° on `-1` to `-4` of 2026-12-26 against their own files, so the 2° step between `-2` and `-3` came through in
full, and the truck runs 1° above the table. Above 3,600 rpm only 9 of these reads are steady. The simulator has no knock model and no
boosted torque, so it says nothing about whether the advance is safe or what it is worth. `sim_27_1.py` beside the other scripts.

### `-1` scored (`_capture-tuning-2026-12-27T164835`, 16 min, inlet 8-16 degC)

| # | Prediction | Result |
|---|---|---|
| 1 | Timing 0.4-1.6° above the new table | **Held:** +1.0 (21 steady reads); 2.2° above `-4`'s table, 3.2° from 4,000 rpm (4 reads) |
| 2 | Knock retard 0 to -1° | **Held:** 0 on all 1,740 warm reads |
| 3 | Settled lambda 0.72-0.80 at X 127 and up, none above 0.82 | **Missed by one read.** Median 0.723 of 7; one at 0.8201 |
| 4 | Throttle, airflow and boost as on `-4` | Not shown either way: the two drives were at different throttle in every band. Peak 183 g/s, 4.5 psi above 4,800 rpm |

**The one read.** 3,075 rpm, 2.5 s into a broken pull, 0.5 s after 0.824 and 1.5 s after the throttle fell from 88 to 58 %, against
an asked 0.758. By the frozen rule it sends the truck back to `-4`. It was not followed: `-1` changes no fuel cell, so `-4` would
have fuelled that read the same, and the 29 reads past 5 s ran a median 2.6 % richer than asked (0.922-1.023). Operator flashed `-2`
at 17:21Z knowing this. The rule should have asked for two reads in a row, as the knock rule does.

Four steady reads above 4,000 rpm and inlet air at or below 16 degC: the timing is unproven in warm air. `score_27_1.py`.

## Then: `ZS44A-Tuned-20261227-2` (flashed 2026-12-27T17:21:41Z, scored below) and `-3` (first build, never flashed; revised below)

| File | From | One change | SHA-256 |
|---|---|---|---|
| `-2` | `-1` | the throttle limit off in every gear: `0x9308` 0 → 32,767, as `20261111-2` ran | `d55687d2…02c9` |
| `-3` | `-2` | rev cut 5,500 → 6,000 rpm, resume 5,800 (stock 6,350 / 6,150), all five map slots | `236be2ba…442c`, replaced before it was flashed |

Operator, 2026-12-27: "just remove the limits on -2", then "let's up the rev limit to 6000". `-2` was already placed, so the rev
limit is its own file. The two changes act in different places (2,400-4,800 rpm and above 5,500), so flashing `-3` straight after
`-1` still says which one did what.

**Why the throttle limit can go.** It was added while nobody knew what the blower moves or whether the fuel would keep up. Stock limits
first gear only. Ten reads at 180-197 g/s (about 5,000 rpm) came out 3 % richer than asked, and the limited band should reach about
170 g/s. More opening is worth little: at 3,200-4,200 rpm inlet air per revolution goes from 2.03-2.06 L at 52-60 % throttle to
2.08-2.11 L at 60 % and up. Rail pressure in boost is still unread, and every drive had cold air.

**Room at 6,000 rpm.** About 215-225 g/s in cold air against a MAF curve that ends at 362 g/s; injector duty near 50 % (42.6 % at
5,275 rpm). Fuel Targets end at 5,200 rpm, so that row holds above it. Nothing has run above 5,500 rpm in boost.

### Predictions, frozen before any flash (5 is replaced under the revised `-3`)

1. Full pedal opens the throttle fully from 2,000 rpm up, every gear, with no hold at 53-65 % between 2,400 and 4,800.
2. Inlet air per revolution there +2-4 % on `-4` at the same rpm; BFS stays under 52,000. *Failing:* +8 % or more, or BFS above
   56,000: the blower moves more than measured, back to `-1`. **Lift** above 62,000.
3. Settled lambda 0.72-0.80 at full pedal. Target throttle past 78 % reads the last fuel column, so 2,400-3,200 rpm asks for
   11.1-11.3:1 as soon as the pedal is down. *Failing:* any settled read above 0.82.
4. Knock retard 0 to -1°. *Failing:* two reads in a row at -2° or lower.
5. `-3` only, 5,500-6,000 rpm: settled lambda 0.70-0.78, injector duty under 55 %, timing 17-19° BTDC, the cut at 6,000.

First gear is unlimited too, as it was on `20261111-2`, with more torque behind it. After any belt, pulley or bypass-valve change go
back to a limited tune first.

### `-2` scored (`_capture-tuning-2026-12-27T172645`, 24 min, inlet 8-26 degC, 2,787 warm reads)

| # | Prediction | Result |
|---|---|---|
| 1 | Full pedal opens the throttle fully from 2,000 rpm up | **Held as far as it can be read:** 51 reads at 78-89 % from 1,675 to 5,175 rpm. Neither pedal nor gear is recorded, so 15 reads at 50-66 % could be a part pedal, and "every gear" is not shown |
| 2 | Air per revolution +2-4 % on `-4`, BFS under 52,000 | **Held to 4,000 rpm, a little under above:** +3.8 % (2,400-3,200), +2.4 % (to 4,000), +1.4 % (to 4,800), 4-8 reads each. BFS 47,728 at most |
| 3 | Settled lambda 0.72-0.80 at full pedal, none above 0.82 | **Tripped on one pull:** 0.843 and 0.835, 2-3 s into full pedal from 1,700 rpm. At X 127 and up: median 0.742, 0.783 at most (22) |
| 4 | Knock retard 0 to -1° | **Held:** 0 on 2,776 reads |

Timing +1.0° over the table (13 steady reads), as before. Peak 181 g/s, 5,175 rpm, duty 39 %. No codes.

**The lean pull is real, not sensor delay.** Lambda predicted from the asked target through this morning's lag (0.4 s + 0.45 s), against
both banks' sensors, 1.3-3.3 s into load, all six boosted tunes:

| Full pedal, by rpm at the start | Pulls | Reads | Measured / predicted |
|---|---|---|---|
| under 2,300 | 1 | 3 | 1.083 (12.4:1 against 11.2 asked, flat for 1.5 s) |
| 2,300-2,700 | 1 | 5 | 1.019 |
| 2,700-3,300 | 2 | 10 | 0.999 |
| above 3,300 | 3 | 11 | 0.951 |

Part-throttle pulls from under 2,300 rpm have a median of 0.999 and a 90th percentile of 1.056 (20 pulls). `-1` ran 6-8 % lean on its
one pull from 2,270 rpm too, before the sensor delay is taken out. One full-pedal pull is thin evidence; the change it leads to is in
the rich direction and has been driven before. Cause not known: fuel film on the port walls, or rail pressure, which is still unread.

By rpm at full pedal: 1.00 at 3,200-4,000, 0.97 to 4,800, 0.94 above (6 reads). So the top is already 3-6 % richer than asked.

## Revised `ZS44A-Tuned-20261227-3` (flashed 2026-12-27T18:05:14Z, scored on its second drive)

SHA-256 `fbf07acc…7274`, image `52a51743…3ea6`, from `-2`, 46 bytes. Operator: "review and make updates to -3 as needed". Two changes that
act in different places, so one drive can still tell them apart:

1. Rev cut 5,500 → 6,000 rpm, resume 5,800, all five slots: as in the first build.
2. Fuel Targets, last column only, 4 % richer below 3,600 rpm. Full pedal reads that column whatever the load:

| rpm | 1,200 | 1,600 | 2,000 | 2,800 | 3,600 and up |
|---|---|---|---|---|---|
| was | 11.47 | 11.33 | 11.27 | 11.20 | 11.07 to 10.63 |
| now | 11.00 | 10.88 | 10.81 | 10.75 | unchanged |

These are the values `20261226-2` and `-3` ran. Simulated on `-2`'s own reads: full pedal asks 4.2 % more to 2,800 rpm, 2.9 % to 3,200, 1.2 % to
3,600 and nothing above; 6 of 93 part-throttle reads move. *Known answer:* the same lookup with `-2`'s file matches the recorded
full-pedal target within -0.5 to +0.3 % (49 reads).

**Left alone.** Timing: nothing has run above 5,500 rpm in boost, and one drive should not test that and more advance together. Fuel
above 4,400 rpm: it could go leaner toward 11.1, but the rich side is the safe one for the first pulls to 6,000.

### Predictions, frozen before the flash

"Settled" is 2 s or more into a pull; two reads in a row are needed to fail 1 and 3.

1. Full pedal from under 2,300 rpm: lambda 0.78-0.82 at 1.5-3 s (it was 0.835-0.845). *Failing:* above 0.83.
2. Full pedal held at 2,000-2,800 rpm: 10.5-11.0:1. Part throttle and everything above 3,600 rpm as on `-2`.
3. 5,500-6,000 rpm: lambda 0.68-0.76, duty under 55 %, timing 18-20° (table 17-19° plus the usual 1°), the cut at 6,000. *Failing:*
   lambda above 0.82, or lambda rising with rpm through the pull, which would mean the fuel supply is running out: back to `-2`.
4. Knock retard 0 to -1°. *Failing:* two reads in a row at -2° or lower: back to `-2`.

**Lift if** it pings, or if the pull goes flat or stumbles above 5,500 rpm. `build_rom_27_3b.py`, `sim_27_3.py`, `score_27_2.py`, `lag_by_start.py`.

### First drive: city only (`_capture-tuning-2026-12-28T160946`, inlet 3-7 degC, 1,163 warm reads)

| # | Prediction | Result |
|---|---|---|
| 1 | Full pedal from under 2,300 rpm: lambda 0.78-0.82 | **Not tested:** the three hard pulls started at 2,900-3,500 rpm |
| 2 | Full pedal held at 2,000-2,800 rpm: 10.5-11.0:1 | **Not tested** |
| 3 | 5,500-6,000 rpm | **Not tested:** 4,350 rpm at most |
| 4 | Knock retard 0 to -1° | **Held:** 0 on 1,156 reads |

What it did show: settled lambda 0.755 median, 0.807 at most (8 reads); the full-pedal target reads as the new table says (median -0.1 %);
timing +1.0° over the table (5 steady reads, 2,400-4,000 rpm). Peak 160 g/s at 4,290 rpm, 4.8 psi, BFS 49,322, duty 34 %. No codes, no
dropped records. `score_27_3.py`.

### Second drive (`_capture-tuning-2026-12-28T171819` and `...T173231`, inlet 5-20 degC, 1,722 warm reads)

Full pedal from 2,325 to 4,900 rpm in one pull, and from 3,700 to about 5,700 rpm in another (5,812 rpm at most, just after the lift).

| # | Prediction | Result |
|---|---|---|
| 1 | Full pedal from under 2,300 rpm: lambda 0.78-0.82 at 1.5-3 s | **Better than asked for:** 0.753-0.773 (11.1-11.4:1) from 2,325 rpm, against 12.4:1 on `-2` |
| 2 | Held at 2,000-2,800 rpm: 10.5-11.0:1 | **Missed, lean side, harmless:** 11.3-11.4 |
| 3 | 5,500-6,000 rpm: lambda 0.68-0.76, duty under 55 %, timing 18-20°, cut at 6,000 | **Held on one read** (5,525 rpm: 0.705, 45 %, 19°). The cut was not reached |
| 4 | Knock retard 0 to -1° | **Held:** 0 on 1,705 reads |

Peak 206 g/s, 4.8 psi, BFS 48,816. No codes, no dropped records. Two settled reads crossed lambda 0.82 and neither is a lean mixture:
0.928 one second after a lift at 5,800 rpm, and 0.863 at 27 % throttle with 0.84 asked and the sensor still catching up.

**No sign of the fuel supply running out.** From 5,090 to 5,525 rpm PID `0x24` went 0.685, 0.685, 0.705, which looks like the rise the
failing rule names. 0.685 is the richest it can report. The sensor voltages say: bank 1 0.325 to 0.355 V, bank 2 0.195 to 0 V, so one
bank flat and the other going richer.

## The boost target is 11.5:1 (operator, 2026-12-28)

Lambda 0.78 *delivered* and settled, in place of 11.1. The ordinary range for a low-boost blower on pump gas is about 11.3-11.8, and this
truck makes 4.5-5 psi at 80 kPa. Delivered now: about 11.1 to 4,400 rpm, 10.2-10.5 above 4,800 (asked 10.6).

| Step | 2,800-4,400 rpm | 4,400 rpm and up | Waits on |
|---|---|---|---|
| next file | 11.3 | 11.0 | a clean pull to 6,000 rpm on `20261227-3` |
| the one after | 11.5 | 11.5 | that file clean, and preferably rail pressure read in boost |

- The full-pedal column at 1,200-2,800 rpm stays as `20261227-3` has it until a full-pedal pull from about 2,000 rpm is recorded: `-2` ran
  12.4:1 there for 1.5 s.
- Size the table from delivered over asked at each rpm, not from the asked number: the top runs 3-6 % richer than asked.
- The lean limit used so far (settled lambda above 0.82, 12.05:1) was set for an 11.1 target. Restate it with each file's predictions.
- Why steps: the factory sensors are good to about 5 % at full throttle, every clean drive had cold inlet air, and rail pressure in boost
  is unmeasured.

## Next file: `ZS44A-Tuned-20261228-1` (placed 2026-12-28, not flashed)

**Kept as the milder fallback;** the operator asked for leaner everywhere the same day, see `-2` below.

SHA-256 `2e923220…3d0b`, image `839ca1e0…b050`, from `20261227-3`, 68 bytes. **One change:** Fuel Targets from 4,000 rpm up, 12 cells in
each map slot. Timing, rev cut (6,000), throttle limit (off) and injector words are unchanged.

Delivered over asked, settled boost at X 112 and up, five drives on the same upper table, by bank (`delivery_by_rpm.py`):

| rpm | Reads per bank | Asked | Bank 1 | Bank 2 | Delivered / asked |
|---|---|---|---|---|---|
| 2,000-2,800 | 73 | 11.4 | 11.3 | 11.3 | 0.99 |
| 2,800-3,400 | 18 | 11.3 | 11.9 | 11.7 | 1.05 |
| 3,400-3,800 | 22 | 11.1 | 11.2 | 11.1 | 1.01 |
| 3,800-4,200 | 21 | 11.1 | 11.2 | 11.1 | 1.01 |
| 4,200-4,600 | 21 | 11.0 | 10.8 | 10.7 | 0.98 |
| 4,600-5,000 | 16 | 10.9 | 10.5 | 10.5 | 0.97 |
| 5,000-5,900 | 10 | 10.8 | 10.4 | 10.0 | 0.965 / 0.92 |

So the rows to 3,600 rpm stay: they already deliver 11.1-11.9.

| rpm, X 110 and up | Was asked | Now asked | Expected, bank 1 / bank 2 |
|---|---|---|---|
| 4,000 | 11.00 | 11.13 | 11.3 / 11.2 |
| 4,400 | 10.88 | 11.20 | 11.1 / 10.9 |
| 5,200 and up | 10.63 | 11.33 | 10.9 / 10.5 |

The top asks 6.6 % less fuel, not the 9 % that would put 11.0 on both banks. Part of the "richer than asked" may be the sensor: exhaust
back pressure makes a wideband read a rich mixture richer than it is, and nothing here measures it. If all of it were, the engine would
get 11.3. *Known answer:* the same lookup with `-3`'s file matches the recorded full-pedal target at a median of 0.0 % (26 reads).

### Predictions, frozen before the flash

Both banks' mean, 1.5 s or more into a pull. Two reads in a row are needed to fail.

1. 3,600-4,400 rpm: 10.9-11.5:1. 4,600-5,000: 10.6-11.2. Above 5,000: 10.4-11.3.
2. *Failing lean:* above 12.05:1 (lambda 0.82) from 3,400 rpm up, or either bank's sensor voltage climbing by more than 0.25 V from 4,600 rpm to
   the top of a pull: back to `20261227-3`.
3. Knock retard 0 to -1°. *Failing:* two reads in a row at -2° or lower: back to `20261227-3`.
4. Below 3,600 rpm, timing, airflow and boost as on `20261227-3`.

**Lift if** it pings, goes flat or stumbles. A clean drive opens the second step, 11.5 on both banks; read rail pressure in boost first if the
gauge adapter is in. Scripts: `~/canary-data/analysis-scripts/2026-12-28/`.

## Leaner everywhere: `ZS44A-Tuned-20261228-2` (on the truck since 2026-12-28)

Operator, 2026-12-28: "I think we can lean it out a bit everywhere. if we get knock we'll enrich as needed". SHA-256 `c364dca0…bf0e`, image
`a9a02423…40cc`, from `20261228-1`. **One category of change:** Fuel Targets, all five slots. Against `20261227-3`, on the truck now:

| rpm | Full pedal asks | was | Should get | was |
|---|---|---|---|---|
| 2,000 | 11.0 | 10.8 | 10.9 | 10.7 |
| 2,800 | 10.9 | 10.75 | 11.2 | 11.0 |
| 3,600 | 11.3 | 11.1 | 11.4 | 11.2 |
| 4,000 | 11.4 | 11.0 | 11.5 | 11.1 |
| 4,400 | 11.5 | 10.9 | 11.3 | 10.7 |
| 5,200 and up | 11.5 | 10.6 | 11.0 | 10.1 |

- Full pedal from about 2,300 rpm should start at 11.5-11.9 (11.3 on `-3`, 12.4 on `20261227-2`): half of what `-3` added comes out.
- Part throttle in boost asks up to 2 % less fuel at 1,600-2,000 rpm. The 2,800 rpm row stays: it already gets 11.5-11.9.
- No cell at X 110 and up asks for leaner than 11.6. That is the bound if the "richer than asked" at high rpm is all sensor error.
- It skips the planned stop at 11.0 for the top, so it goes ahead of a rail pressure reading. Operator's choice.

### Predictions, frozen before the flash

Both banks' mean, warm. Two reads in a row are needed to fail.

1. 1.5 s or more into a pull: 10.7-11.9:1 to 3,400 rpm, 11.1-11.8 to 4,400, 10.8-11.6 above. First 1.5 s after flooring it from under 2,500 rpm: up to 12.1.
2. *Failing lean:* above 12.25:1 (lambda 0.833) at 1.5 s or more, or either bank's sensor voltage climbing by more than 0.25 V from 4,600 rpm to the
   top of a pull: back to `20261227-3`.
3. Knock retard 0 to -1°. *Failing:* two reads in a row at -2° or lower: back to `20261227-3`, then enrich where it knocked.
4. Timing, airflow and boost as on `20261227-3`.

**What knock control can and cannot show.** The sensors read healthy, but they have never had a knock to react to over this blower, so zero
retard is not proof of margin. An audible ping counts as knock whatever the log says. Every drive so far had inlet air under 26 degC.

### Result: two drives, 2026-12-29 (`...T220313`, `...T234505`)

**No limit reached; keep it, and go no leaner.** 23 pulls, 30 reads at 1.5 s or more (17 + 13), inlet 6-27 degC, coolant 75-84. The ECM's own
flash read back as this file (checksum words `34229c47...8799`), and the recorded full-pedal target matches its table at a median of -0.1 % and 0.0 %.

| rpm | Reads / pulls | Asked | Got, median | Range | Inside prediction 1 |
|---|---|---|---|---|---|
| to 3,400 | 9 / 4 | 11.0-11.5 | 11.8 | 11.2-12.24 | 7 |
| 3,400-4,400 | 11 / 7 | 11.1-11.4 | 11.7 | 11.5-12.06 | 8 |
| above 4,400 | 10 / 4 | 11.3-11.5 | 11.6 | 10.9-11.97 | 6 |

At 80 % throttle and up: 11.7 median, 11.3-12.0, 14 reads in 3 pulls.

1. **Missed on the lean side.** 21 of 30 inside. The rest are up to 0.4 lean of the band, none rich of it. The first 1.5 s after flooring it from
   under 2,500 rpm also ran past 12.1: 12.3 at 0.5 s and 12.0-12.1 at 1.0 s (the read at 0 s still shows the air before the pull).
2. *Failing lean:* not reached. Leanest settled read 12.24, once, at half throttle; the limit is 12.25 twice in a row. Sensor voltage falls toward
   the top of both pulls that got there (0.96 to 0.56 V, 0.90 to 0.76 V); the one rise, 0.22 V, came with the lift.
3. Knock retard 0 on all 4,393 reads, knock sensor faults 0. Every drive so far had cold inlet air, so this is still not proof of margin on a warm day.
4. Airflow 187 g/s and 4.6 psi at 5,200 rpm. No pull went past 5,440, so the top 500 rpm is untested on this file.

Delivered is 1-5 % leaner than asked up to 5,000 rpm and 3-4 % richer above (4 reads per bank). `20261227-3`'s five drives had the rich side
starting at 4,200. A step to 11.5 everywhere would add 2-3 % fuel below 5,000 rpm and leave the top alone. Both captures' verdicts read *fail* on Mode 01
rate; the second also lost 32,746 CAN frames in its first 38 s (H10.5), before any pull. Scripts: `~/canary-data/analysis-scripts/2026-12-29/`.
