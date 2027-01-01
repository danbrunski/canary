# What the TMAP says the injectors lose in boost (W12.F8 step 1), 2027-01-01

## Question

Can manifold pressure from the TMAP correct the fuel calculation, and does the missing correction
explain the mixture measured on the supercharged engine?

## Answer

- **The ECM's pressure correction is wrong in boost by 42-48 kPa.** It does not stop at zero
  vacuum. It assumes about 16 kPa of vacuum when the manifold is 20-35 kPa above ambient, so the
  injectors flow **5.5 % less than it thinks** (5th-95th percentile 4.0-7.4 %, up to 7.9 %). The
  earlier 4-5 % estimate left out the vacuum it assumes.
- **The mixture does go lean with boost, in the predicted direction.** Within a drive, allowing for
  rpm, each 1 % of calculated shortfall goes with 1.5 % of lean error (95 % range 0.9-2.1), or
  2.0 % (1.2-2.7) once a pull has settled for 0.7 s. At least the full calculated effect is there.
- **It is not the main cause of the mixture error.** Removing the calculated shortfall at face value
  lowers the within-drive spread only from 2.69 % to 2.53 % (settled reads), and drives still
  differ from each other by far more than it can explain (sd of 2.7-3.8 % against about 1 %).
- **The present tune already carries the average.** In boost the mixture is 1-2 % *rich* of target
  while the calculated shortfall is 5.5 %. Turning on a correction without taking that fuel out of
  the tables would make full pedal about 5-6 % richer.
- **At home, a fuel table can hold most of it.** An rpm x BFS surface leaves about 0.5-0.6 % (sd) of
  the shortfall uncorrected, 5th-95th percentile about -0.8 to +1.0 %. All of this data is at
  79-83 kPa ambient with one pulley. A live correction earns more with altitude, heat or a
  different boost level, which these drives do not test.

## Method

- Recordings from 2026-12-26T14:00Z on, `_capture-tuning-*`. Mixture error is
  `src.analysis.lambda_delivery.delivery_samples` (final target from RAM against the bank 1
  sensor, its own transport delay, fuel cut and transients excluded); enrichment rows only, paired on
  acquisition time. Coolant 70 C or more, manifold above ambient - 15 kPa: 563 reads, 148 pulls,
  17 drives.
- Manifold pressure: `sensor:PORT_V1_RATIO`, mean over +/-0.1 s, scale from
  `charge_air_sensor.yaml`. The ECM's vacuum: `injector_pulse.vacuum_estimate_512` with the curves of
  the truck's own ROM.
- Shortfall = `sqrt((350 + ECM vacuum) / (350 + ambient - manifold)) - 1`, rail fixed at 350 kPa gauge.
- Fits remove each drive's mean; ranges resample whole pulls, not reads.

## Known answer first

Six drives, every steady read (manifold moving less than 3 kPa/s), the ECM's estimate against the TMAP:

| True vacuum, kPa | Reads | ECM's vacuum | Error, kPa | Flow error |
|---|---:|---:|---:|---:|
| 60 to 70 | 1,841 | 64.1 | +0.9 | 0.1 % |
| 50 to 60 | 2,656 | 56.0 | -0.2 | 0.0 % |
| 40 to 50 | 290 | 52.5 | +7.7 | 1.0 % |
| 20 to 30 | 215 | 38.5 | +14.8 | 2.0 % |
| 0 to 10 | 119 | 27.6 | +21.5 | 3.0 % |
| -20 to -10 (boost) | 70 | 14.2 | +30.9 | 4.5 % |
| -30 to -20 | 112 | 16.0 | +41.6 | 6.2 % |
| -40 to -30 | 53 | 16.4 | +47.6 | 7.2 % |

Two independent sources agree at idle and light cruise, where no correction is needed. That supports
the decoded curves and the TMAP's scale *in vacuum*. They part steadily from about 45 kPa of vacuum
upward, well before boost.

## Checks

- Leaving out any one drive: 1.3-1.8 (all reads), 1.8-2.4 (settled).
- Within one drive and rpm band: 1.5 (0.9-2.3).
- Adding an rpm x BFS surface, which is all a table can see: 1.2 (0.5-1.9), settled 2.0 (1.1-2.8).
  So the TMAP carries something the table's axes do not.
- `20261228-2` and later alone: 1.9 (0.6-3.1), 96 reads in 31 pulls.
- Airflow fits the error about as well as the calculated shortfall does (R2 0.24 each), since both rise
  together.

## What this cannot settle

- **Rail sag looks the same.** A rail that fell 0.2-0.35 kPa per g/s (40-70 kPa at 200 g/s) would
  bring the settled slope to 1.25-0.85, that is, to what the calculation predicts. An error in the
  MAF curve at high flow would do it too. Only the rail gauge (F6) separates them.
- The TMAP has never been checked against a gauge in boost (M02.7).
- Bank 1 only, and nothing on CANary's ROM in boost yet.

## For steps 2-4

- Replace the ECM's vacuum with the measured one at `0x053B8C`. The word is unsigned, so boost needs
  its own path, not a negative vacuum.
- With the message late or lost, fall back to the ECM's estimate. Fuel tables matched to a live
  correction would then be 5-7 % lean in boost, so the fallback must add that fuel back, or the
  tables must stay as they are and the TMAP only correct the *difference* from the boost they were
  tuned at. The second is safer: losing the sensor leaves today's tune.
- Rail pressure enters the same expression and matters as much. Fit the gauge before step 4.

Scripts and the paired reads are on the laptop: `~/canary-data/tmap-fuel-20270101/`.
