# Simulator against the supercharged drives, and the first timing and fuel sweep (2026-12-27)

Five `tuning` captures on four tunes, `ZS44A-20261226-1` to `-4`, all recorded with the blower and the 694 cc injectors fitted. A
sixth drive, on `20261227-1`, was replayed after this was written; it is under "Checked on the next tune".

## Does the simulator track?

What the ECM computes, yes. What the engine does with it, not yet: there is no plant for this engine in boost.

Each drive was replayed with the ROM it ran (`twin_runner.run_twin`, plant fuel-mv-2). Error is recorded over predicted, or recorded
minus predicted for timing.

| Quantity | Reads | Median, tunes -1 / -2 / -3 / -4 | 90 % of reads within |
|---|---|---|---|
| Load word (BFS) | 59 / 232 / 178 / 163 | +2.2 / -1.3 / -1.6 / -1.5 % | 2.4 to 3.5 % |
| Injector pulse, less dead time | 13 / 39 / 35 / 51 | +0.8 / +0.2 / +0.4 / +0.2 % | 1.5 to 2.3 % |
| Fuel target, BFS over 28,000 | 52 / 74 / 66 / 94 | between -0.5 and -0.1 % | 0.8 to 2.2 % |
| Timing, X 104 and up | 42 / 43 / 46 / 59 | +1.0 / +1.2 / +1.0 / +1.1 deg | 1.5 to 2.3 deg |

The first two rows are the runner's own. The fuel target and timing rows come from a separate script on the same decoded tables: the
`tuning` profile does not poll the map slot, so the runner scores no fuel target from these drives.

- **Fixed: the runner used the old injectors' dead time** (47 counts; these tunes declare 93) and read every pulse about 36 % long. It
  now takes the dead time from the ROM that ran (`test_a_replay_uses_the_dead_time_of_the_tune_that_ran`).
- **Open: recorded timing sits about 1 deg above computed** in boost on all four tunes. A second analysis, written separately, got
  +0.92 to +1.00 deg. The cause is not known, and it is not the same on every drive (next section).
- **Delivered lambda is not predicted on this engine.** fuel-mv-2 was fitted to the 296 cc injectors and refuses manifold pressure above
  ambient, so the runner marks it `calibration_unresolved:plant:other_injectors`. Measured instead, lambda x asked phi 2 s or more into
  boost has medians of +4.4, -0.3, -1.1 and -2.9 % on the four tunes, with 90 % of reads within 9 to 14 %.

### Checked on the next tune

`_capture-tuning-2026-12-27T164835` on `20261227-1` (timing only: +1 to +2 deg in boost from 2,400 rpm up), replayed with that ROM.
None of its reads were used above.

- Load word: median -1.3 %, 90 % within 2.0 % (36 reads). Injector pulse: +0.1 %, 1.5 % (70 reads).
- Timing, recorded minus computed, X 104 and up, loose steadiness gate:

| rpm | Tunes -1 to -4 of 12-26 | `20261227-1` |
|---|---|---|
| 1,600-2,400 (this tune changed nothing here) | +1.14 deg, 85 reads | +0.37 deg, 42 reads |
| 2,400-3,200 | +1.00 deg, 55 reads | +1.04 deg, 17 reads |
| 4,000-5,600 | +0.94 deg, 26 reads | +1.00 deg, 5 reads |

Where the tune moved the timing the offset is what it was, so the change was computed correctly. Below 2,400 rpm the offset fell by about
0.8 deg in cells the tune did not touch, and a tighter gate gives the same drive median (+0.44 deg over all rpm). So **the offset moves
between drives**, and a comparison of two drives on different tunes can be out by most of a degree from this alone. The computation
fixes two inputs that vary between drives, coolant at 83 degC and the uncomputed charge word `0xFFFF1B24`; neither has been tested as the cause.

## The sweep

`rom_sim sweep`, starting from the `-4` drive, with fuel delivery drawn from all five. Torque change at the same air, as 5th / 50th / 95th
percentile of 8,000 draws, for one change at a time:

| rpm | X | Reads (`-4`) | Now: timing, lambda | +1 deg | +2 deg | 4 % leaner | 8 % leaner | Lambda at 8 % leaner |
|---|---|---|---|---|---|---|---|---|
| 2,000-2,800 | 93-112 | 11 | 11 deg, 0.74 | -0.1 / 1.1 / 4.7 | -0.2 / 2.0 / 9.1 | 0.5 / 1.5 / 3.1 | 0.9 / 2.7 / 5.9 | 0.80 |
| 2,000-2,800 | 112+ | 22 | 9 deg, 0.76 | 0.2 / 1.2 / 5.0 | 0.2 / 2.3 / 9.6 | 0.3 / 1.2 / 2.9 | 0.4 / 2.1 / 5.4 | 0.83 |
| 3,600-4,400 | 112+ | 6 | 11 deg, 0.74 | 0.0 / 1.1 / 4.8 | -0.2 / 2.0 / 9.3 | 0.5 / 1.4 / 3.0 | 0.9 / 2.6 / 5.7 | 0.81 |
| 4,400-5,400 | 112+ | 7 | 15 deg, 0.71 | -0.6 / 0.8 / 4.6 | -1.4 / 1.5 / 9.0 | 0.6 / 1.7 / 3.6 | 1.1 / 3.2 / 6.9 | 0.77 |

2,800 to 3,600 rpm has too few settled reads to sweep. Another seed, a lambda delay of 0.4 or 1.1 s and a 3 s settle time move no median
by more than 0.7 points.

**How to read it.**

- **The direction comes largely from the assumed ranges.** Best torque is drawn between lambda 0.85 and 0.95 and MBT from 10 deg up. The
  engine now runs at 0.71 to 0.76 and 9 to 15 deg, so "leaner" and "more timing" win most draws before any truck data is used. The lambda
  range is ordinary for a gasoline engine. The MBT range is a guess for this one.
- **Timing: the size is not known.** The spread on +2 deg runs from a small loss to 9 %, and MBT is what drives it.
- **Knock, exhaust heat and rail pressure in boost are not in it.** All three argue against leaner and more advanced, and rail pressure in
  boost has not been measured. The sweep ranks what to try; it does not say a setting is safe.
- **Trims are not swept.** These cells run open loop, where the short-term trim does nothing.

**What would settle it:** same-day, back-to-back full-throttle pulls on two tunes that differ only in timing, then only in fuel. The expected
difference at 1 to 2 deg is about 1 to 2 %, and the repeatability of a pull has never been measured (H07.8), so measure that first.

```
python -m tools.rom_sim sweep --profile nissan-xterra-2008 --revision ZS44A-20261226-4 \
  --sessions _capture-tuning-2026-12-27T151142 \
  --delivery-sessions _capture-tuning-2026-12-27T014513 _capture-tuning-2026-12-27T013151 \
      _capture-tuning-2026-12-26T235936 _capture-tuning-2026-12-26T174907 \
  --rpm-edges 2000 2800 3600 4400 5400 --load-edges 93 112 160 --timing-steps 0 1 2 \
  --phi-steps-pct -8 -4 0 --settle-s 2 --lambda-delay-s 0.75 --min-reads 4 --draws 8000 --seed 1 --out <scratch>
```
