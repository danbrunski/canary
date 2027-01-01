# H10 — A Rust sensor reader, the daemon's stalls, and SPI0 on rev 3.0

Part of [H00](H00-hat-integration-README.md). Opened 2026-12-29 from the operator's
question: could CANary on the Pi send the TMAP's pressure to the ECM quickly enough
to be useful?

**Status 2026-12-30: Part A's stalls are fixed and confirmed on a drive. The Rust CAN receiver
(H10.6) passed on the bench Pi and in the truck, and is what a Pi uses by default. The Rust ADC
reader (H10.7-H10.9) is built, tested at the desk and off by default.** Since 2026-12-31 that
program can also send its readings on the bus (H10.12, off, never yet run on a real bus). The ECM patch
that would use the reading is separate and stays in [adaptive ECU control](../../skunkworks/adaptive-ecu-control.md).

## The short version

1. **The daemon stalls for about 270 ms, roughly once a minute.** The Pi keeps running;
   only the daemon stops. The likely cause is Python's garbage collector, and the likely
   fix is a few lines of Python (Part A). Do that first, whatever happens to the rest.
2. **A small Rust program should read the ADC**, so that no daemon stall can delay a
   reading (Part C). This is the experiment.
3. **Most of the daemon should not move to Rust.** The one other good candidate is
   receiving and storing CAN frames (Part B). Decide after Part A.
4. **Rev 3.0 should give the coprocessor its own SPI bus.** Its link shares SPI0 with the
   CAN controller today, and it holds the bus about 11 times longer than the ADC does now
   (Part E). This has to be settled before schematic entry.

## What was measured (2026-12-29, laptop, stored drives)

### How late can a reading be?

Fuel error from using a pressure reading that is late, in or near boost. Fourteen `tuning`
captures from 2026-12-26 to 12-28, Bosch's curve (`charge_air_sensor.yaml`), 80 kPa baro and
a fixed 350 kPa rail:

| Late by | 99 % of samples within | Worst lean error |
|---|---|---|
| 20 ms | 1.0 % | 2.3 % |
| 50 ms | 2.4 % | 5.0 % |
| 100 ms | 5.6 % | 9.1 % |
| 200 ms | 9.2 % | 12.1 % |

The stock vacuum estimate is about 8 % off at 5.5 psi. The ECM recomputes this correction
about every 20 ms (`0x053B8C`, every second main cycle). **So the target is 20 ms.** This is
arithmetic on recorded pressure, not a measured fuel error.

### What stalls today

Every capture from those three days with TMAP data, 4.3 hours:

- **268 stalls over 60 ms; 228 of them over 200 ms.** The typical length was 257–286 ms in
  every session that had any. A stall is a hole in `PORT_V1_VOLTAGE`; holes less than 0.1 s
  apart count as one.
- **The whole daemon stops, not just the ADC reader.** GPS and OBD rows stop as well.
- **The Pi does not stop.** CAN frames sent every 10 ms carry kernel timestamps right
  through the stall.
- **CAN frames are lost, and nothing reports it.** They run out about 135 ms in, when the
  socket's default buffer is full, and resume when the daemon wakes. `can0.rx_dropped` and
  `rx_over_errors` stay at zero, because neither counts socket overflow. CAN is silent for
  0.37 % of recorded time.
- **Two captures on 12-28 are worse at the start:** about 20 stalls in the first 20 s, up
  to 1.6 s. That is a different pattern with no known cause.

### Why: probably the garbage collector

| Evidence | Value |
|---|---|
| Objects the running pipeline keeps alive (laptop, synthetic bus) | about 400,000 |
| One full collection over them (laptop) | 155–230 ms once running, with every thread stopped |
| When Python starts a full collection | when new surviving objects pass a quarter of the old ones: about 100,000 |
| Rows the truck stores | about 1,560/s, so about 64 s per collection |
| Stall spacing seen on the later 12-27 drives | mostly 30–60 s |
| Full collections after `gc.freeze()` (laptop, smaller heap, simulated rows) | 0.6 ms typical, 2.0 ms worst, against 101 ms and 122 ms without it |

This fits the fixed length, the irregular spacing and the whole-process stop. **It is not
proven on the Pi.** H10.1 does that.

## Part A — Stop the stalls (daemon, Python)

- [x] **H10.1 Time the collector on the Pi.** Built 2026-12-29: `src/daemon/gc_pauses.py` times
  every collection and `/status` serves it as `gc` (counts and lengths per generation, and the
  last 64 pauses of 20 ms or more with the time each began). Each long pause is also logged.
  **Measured on the truck, 2026-12-29: garbage collection was the cause.** One full pass took
  236, 247 and 241 ms on three starts (`gc.frozen.collect_ms`), against stalls of typically
  272 ms, and with those passes gone so are the stalls (H10.2). None was left to match one by one.
- [x] **H10.2 Freeze the startup objects.** Built 2026-12-29: 5 s after startup finishes, the
  daemon collects once and calls `gc.freeze()`. It does not wait for a first stored record,
  because a parked truck stores none. Laptop, the real `run_daemon` replaying the 12-27 15:11
  drive at real speed for a minute, both arms at once:

  | | Longest full pass after startup | Stalls over 60 ms |
  |---|---|---|
  | Without the freeze | 172 ms, and a pass every 10–15 s | 3 (longest 183 ms), one per pass |
  | With it | 19 ms | 0 (longest 38 ms) |

  At 4× speed, without live inference: 18 stalls over 60 ms became 0. Passes still reached
  43 ms there, because more rows were waiting to be written.
  **On the truck, 2026-12-29** (`_capture-tuning-2026-12-29T220313`, 19 min, up to at least
  4,950 rpm, live inference on, one `/ws/telemetry` client; `python -m tools.daemon_stalls`):

  | | Stalls | Per hour | CAN silent |
  |---|---|---|---|
  | 12-26 to 12-28, 17 captures, 4.3 h | 268 | 62 | 56.9 s (0.37 %) |
  | With the freeze | **0** | 0 | 0 |

  At the old rate 19 minutes would hold about 19. The longest gap between any two of 1,238,492
  CAN records was 11 ms, and between sensor records 48 ms. The longest collection after the
  freeze was 16.0 ms, a generation-1 pass. The tool still finds the stalls it should: the same
  day's first capture, opened during start-up, is full of them.
  Its verdict still fails, on `rate_shortfall` alone (8 Mode 01 channels), which all 15 earlier
  captures with a verdict fail too. Those also failed `acquisition_gap` on 31–36 channels; this
  one has none. It opened after start-up's losses, so it lost no CAN frames.
  A second drive the same day (`_capture-tuning-2026-12-29T234505`, cold start) had 0 stalls in
  the 18 minutes after the freeze, and 33 in the minute before it (H10.5).
  **Memory, 2026-12-31** (bench Pi and ECM, daemon's own memory: resident less shared, one sample a
  minute, both models scoring once a second; a 20-minute drive replayed again and again beside
  the live bus; one dashboard's requests):

  | | Daemon | |
  |---|---|---|
  | 9 h under that load, a fresh start | 485 MB at first, 531 at 1.5 h, 535 at 3 h, 549 at 5.5 h, 569 at 8.5 h (half-hour medians) | about 5 MB/h after the first 90 minutes |
  | 2 h 10 min, an earlier start | 490 -> 544 MB (10-minute medians) | the same shape |
  | 12 model swaps, then 40 more | 543 -> 668, then 669 -> 706 MB | +4 MB over the last 24 |
  | 20 capture profile changes | 706 -> 684 MB | |

  The scoring process and the CAN receiver stayed at 82 and 16 MB. So swaps cost about 160 MB
  once, and profile changes nothing. **Closed on this:** between 1.5 and 3.5 hours it held within
  10 MB, which is the two hours asked for, though it is not perfectly flat after that. At 5 MB/h the
  6 GB limit is over a month away, and a truck's daemon restarts with every drive. The freeze is
  not the cause: it exempts a fixed 240,000 objects, once. What does grow was not looked for.
  From 3 h on, the daemon also built the features itself (D03.75).
- [x] **H10.3 A CAN socket buffer that outlasts a stall, and a counter.** Built 2026-12-29. Every
  CAN socket asks for 3 MiB (1.5 until H10.5; the kernel grants double, about 4 s of this bus) through one
  constructor, `can_bus.open_bus`, and a test refuses a bus built anywhere else.
  `systemd/sysctl-canary.conf` raises the kernel's limit; `install_pi.sh` installs it, and
  `canary-update` runs that by itself because `systemd/` changed. If the limit is still low, the
  daemon logs a warning. Lost frames are `telemetry_sinks.<sink>.socket_dropped` in `/status`, and
  count in `dropped_records`, **so a capture that lost CAN frames now fails its verdict** instead
  of passing unnoticed.
  The counter is `SO_MEMINFO`, not the `SO_RXQ_OVFL` first planned here: python-can asserts one
  ancillary message per frame, so with that option on, every read after the first loss would
  raise. On a UDP socket the two report the same number, and read plus dropped equals sent.
  **On the truck, 2026-12-29:** no warning at startup, and nothing lost after startup on any of
  three starts. Startup itself loses frames, which nothing reported before: 2,700 and 4,739 on a
  warm restart, 35,757 on a cold boot (H10.5). A capture that opens before startup ends therefore
  fails its verdict.
  **Forced stalls, 2026-12-31** (bench Pi and ECM, about 700 frames/s on the bus, the daemon
  stopped with `SIGSTOP`):

  | Stall | The daemon's own socket (`mode: daemon`) | `canary-can-rx` (the default) |
  |---|---|---|
  | 0.5 s | 0 lost, no gap over 60 ms in the recording | not run |
  | 5 s | 0 lost, no gap over 60 ms | 0 lost, no gap over 10 ms |
  | 30 s | 13,963 lost, all counted | 0 lost, no gap over 10 ms |

  The bench bus is quieter than the truck's, so 5 s fitted in the buffer here and it took 30 s to
  overflow. After the 30 s stall the frames that were still in the daemon's own buffer were recorded
  at the time they were read, because `frame_arrival` does not trust a stamp over 5 s old. That is its
  rule, and it touches only the mode that is no longer the default.
- [x] **H10.4 A tracked stall counter.** `python -m tools.daemon_stalls <sessions…>` (method:
  `src/analysis/daemon_stalls.py`). It reproduces the baseline: 268 stalls, 228 over 200 ms,
  56.9 s of CAN silence. It refuses a session that cannot show a stall instead of reporting 0,
  and with `--status` it separates the stalls a collection explains from the ones it does not.
- [x] **H10.5 The start-up stalls.** Built 2026-12-29. On the second drive's cold start autostart
  opened the capture 50 s before the daemon had finished loading, and it lost about 33,000 frames
  in its first 38 s, most of them in two back-to-back stops of the whole process (18 s together).
  Two causes, each measured alone on the truck's Pi:
  - **Importing PyTorch from a cold SD card holds the interpreter lock until its libraries are
    read:** 18 s with every thread stopped. After another process has read them, 0.25 s. The daemon
    loads its own copy of both models even though the scoring child does the scoring, so it now
    waits until the child has loaded (`DaemonComponents.own_models_may_load`, 3 minutes at most).
  - **One busy thread starves the CAN reader.** The reader gives up the lock on every frame and
    waits up to Python's 5 ms switch interval to get it back. On a virtual bus carrying 1,760
    frames/s it read 1,760, 115 and 32 with 0, 1 and 2 busy threads; at 0.1 ms, 1,760 in all three.
    `src/main.py` now sets 0.1 ms. It costs about 2 % of one core at the drive's record rate.

  The real daemon, started with an empty page cache on `vcan0`, fed 40 s of the drive's frames in a
  loop at 1,760 frames/s:

  | | Frames lost | Longest CAN gap |
  |---|---|---|
  | Before | 41,787 | 19.4 s |
  | Both fixes | 5,850 | 1.9 s |
  | And a 4 s socket buffer instead of 2 s | **2,618** | 1.1 s |

  What is left falls in the first 7 s after the collectors start, while the live source is built.
  Autostart is armed only after that build, so its capture opens after the loss. After those 7 s
  there was no gap over 60 ms, model loads included. Autostart therefore does not wait for startup.
  The child took about a minute to load cold, so `/status` can still count one `swap_timeout` (30 s)
  during a cold start, as it did before.
  **In the truck (2026-12-30):** a real cold start with `tuning` armed dropped nothing inside the
  capture. The Rust receiver was on (H10.6), so `daemon` mode's own cold start is still only
  measured on `vcan0`.

## Part B — What is worth moving to Rust

| Part of the daemon | Share of the load | Verdict |
|---|---|---|
| **CAN receive** | about 1,150 of 1,560 rows/s (73 %) | **Yes, H10.6.** Storing stays in Python |
| **ADC reader** | 330 rows/s with the other sensors | **Yes, Part C.** It is small and time-critical |
| OBD poller | about 70 rows/s | No. Large, still changing, and mostly waiting on the ECM |
| Parquet writer | 29 ms per 10,000 rows (laptop) | Not alone. The file writing is already C++; it would move with CAN |
| Live features and scoring | — | No. Already in separate processes |
| ECU twin | 13 µs p99 on the Pi | No. Deferred in [E06](E06-rust-twin-core-trial.md) |
| Dashboard and API | — | No. If it ever causes stalls, a separate process is the fix, not a new language |

**Rust would not fix the stalls by itself.** A Rust library inside the daemon still waits when
it hands data to Python. What helps is a separate process, or not creating the Python objects.

- [x] **H10.6 A Rust process that receives and buffers CAN** (operator, 2026-12-29). *Passed on
  the bench Pi and in the truck, where it has been on since 2026-12-30.* It is a receiver, not the recorder first
  sketched here: it writes no files, so the change-only rule, the arming gate, capture modes and
  session rotation stay in Python exactly as they are.
  - **`canary-can-rx`** (`rust/canary_acq`) opens `can0` itself, never transmits, and keeps the
    last 524,288 frames: five minutes, 17 MB. Each frame has a number.
  - **It hands them over at the daemon's pace**, on a Unix socket, in batches of up to 512. The
    daemon acknowledges a batch once it is in the ingest queue. Until then the frames are still
    owed, so a stall makes the daemon late and a restart makes it later; neither loses any.
  - **Every loss is counted, and only where it happens:** `socket_dropped` (the kernel's buffer
    filled before Rust read it) and `buffer_dropped` (the daemon was away for more than five
    minutes), both in `telemetry_sinks.can_receive`.
  - **A daemon that has just started takes up to 60 s of backlog** (`backlog_seconds`). One that
    only lost the connection takes everything it is owed.
  - **The OBD loop's own socket** then receives diagnostic frames only (`0x700`-`0x7FF`), about
    1,700 fewer frames a second through Python. While the vehicle sleeps it listens to
    everything again, so waking does not depend on the receiver.
  - **On by default since 2026-12-30** (operator): `hardware.can_receiver.mode: auto` uses it
    where it is installed, and `install_pi.sh` and `canary-update` install it, with `cargo` from
    apt if need be (checked in a Debian Trixie container: Rust 1.85 builds it). A Pi that cannot
    build it goes without. `daemon` and `process` decide it by hand. A
    missing receiver is named in `/status` (`health.can_receiver`) and retried. The daemon never
    goes back to reading the bus by itself.
  - **It records other senders' requests, as `daemon` mode does** (2026-12-30): the ad-hoc OBD
    route's, for example. The OBD loop marks its own socket with `SO_PRIORITY`, and the receiver
    leaves out only the frames with that mark (`SO_RCVPRIORITY`, Linux 6.14; the Pi runs 6.18).

  | Checked at the desk | Result |
  |---|---|
  | 40 s of the 12-29 drive, daemon stalled for 3 s and 6 s, then stopped for 8 s and started again | 45,449 frames sent, 45,449 stored, identical and in order |
  | 2,000 random frames by both paths (extended, remote, error and private ones included) | the same records |

  **On the bench Pi** (canary-0750, `d9d5f939`, 2026-12-29). The real daemon on a virtual bus at
  1,760 frames/s, about a third of them numbered: sender started 2 s before a cold start with the
  page cache dropped, then the daemon frozen for 8 s, then restarted.

  | Mode | Numbered frames sent | Stored | Lost at the cold start | In the freeze | In the restart |
  |---|---|---|---|---|---|
  | `daemon`, two runs | 32,793 and 33,783 | 20,881 and 20,169 | 6,288 and 5,252 | 2,643 and 2,668 | 2,981 and 5,694 |
  | `process`, two runs | 29,961 and 30,045 | all, once each and in order | 0 | 0 | 0 |

  In `daemon` mode the frames that did survive the freeze were also stamped up to 8 s late: a
  kernel stamp more than 5 s old is distrusted (`frame_time.py`). In `process` mode they keep
  their own times.

  On its real `can0`, the bench ECM broadcasting about 690 frames/s:
  - An 8 s freeze and a restart lost nothing. Across the restart the largest gap in the three
    ids that change on every frame was 10.6 ms, against their normal 10.2 ms.
  - Over 20 s the receiver counted 13,882 frames, and so did an independent socket.
  - `canary-update` built the program in 6 s and started it when the config asked for it, and
    stopped and disabled it when the config no longer did.
  - **`can0.rx_packets` also counts the Pi's own requests** on this controller (MCP2518FD): 14,033
    in those 20 s, which is the 13,882 plus 151 sent. Subtract `tx_packets` before comparing.

  **Key off and on, same Pi and receiver** (`6c2d51fd`, the operator at the ignition switch, off
  for 63 s and then for 6 s). `obd_sleeps_with_bus` was on, as in the truck, and
  `disarm_after_seconds` was 20 instead of 300. A second socket recorded every frame beside the
  daemon:
  - **Nothing was lost:** 77,693 frames received, 0 dropped. The three ids that change on every
    frame, every ECM reply and all 8 bus error frames were stored, both key-ons included.
  - **Requests stopped and resumed.** None was sent into either silence; the first went out
    within 10 ms of the ECM's first frame, and it answered within 10 ms.
  - **Recording stopped after 20 s of silence** and resumed with the first frame.
  - `vehicle_state` read `parked` 10 s after the bus went quiet and `ignition_only` 1 s after the
    long key-off ended.

  **In the truck** (2026-12-30, three versions: `95c44b2c`, `988f0099`, `19d0c7cc`):
  - **A cold start with the engine running lost 1,240 frames, all in the first moments of
    `can0`, before any program could listen.** The receiver kept the next 65,428 until the daemon
    was ready 41 s later. `tuning` opened 15 s after that. Over the 24-minute drive that followed
    (1.84 million rows stored, up to 4,600 rpm) no socket or buffer dropped a frame, and the
    longest gap in the two busiest ids was 16 ms.
  - **The daemon alone, that morning: about 87,000 frames.** 44,125 arrived before anything
    listened, 42,630 overflowed its socket. That was `3c37d90e`, older than H10.5's start-up
    fixes, so it is not a measure of `daemon` mode today.
  - **The first drive, 32 minutes:** the bus count minus the daemon's stayed constant, and
    nothing was dropped. The only gap was made by an update (below).
  - **With the receiver, key on, engine off:** an 8 s freeze and a restart lost nothing. The 11
    ids that change on nearly every frame, and every ECM reply, were stored completely.
  - **The updater threw away 24.7 s of that drive.** The old daemon needed 23 s to finalize its
    capture, the receiver kept the bus meanwhile, and then the updater restarted the receiver
    because its code had changed. It now leaves the old one running until the new daemon has
    taken everything, and only then replaces it (`acquisition_replace`). The same update again,
    key on, engine off: the daemon took the 5,754 frames held for it, and of the 20,940 frames of
    the two ids counted beside it, none was missing. Not repeated during a capture.
  - **Open: the CAN controller itself overflowed twice** (`can0.rx_over_errors` 0 to 6) within
    half a minute of the day's first update, with gaps of up to 1.4 s, once with the receiver off
    and once with it on. The kernel's own CAN thread was not serving the chip, so no program
    above it can help. It has not happened again in two drives, two updates and two cold boots.
    To catch it: the `wakeup_rt` tracer, with `kernel.sched_schedstats=1`.

  This Pi has no Torch, so its cold start is not the truck's, and the first `daemon` run used
  `vcan`, the others `vxcan`. (`vcan` hands a frame back as sent by this host, and the receiver
  leaves those out, so on `vcan` it correctly stores nothing.) Scripts and results:
  `~/canary-data/2026-12-29-bench-h10-rust/` and `~/canary-data/2026-12-30-truck-h10-rust/`.

## Part C — The experiment: a Rust ADC reader

**Question:** on the stock kernel, in a real drive with the daemon recording, can a separate
Rust process read the TMAP on time, every time?

### Design

- **`canary-adc`**, a second program in `rust/canary_acq`, beside `canary-can-rx`. No async
  runtime.
- **It does what the reader thread does now** (`src/collection/hat_adc_collector.py`): all five
  inputs in one SPI message at 500 Hz, numbered slots, late slots skipped rather than caught up,
  a register checked in every burst, and all of them once a second.
- **Two threads.** The timing thread sleeps to absolute deadlines and never allocates, logs or
  touches a file. A normal-priority thread sends its results on.
- **It sends raw codes to the daemon** over a Unix socket: slot, timestamp, codes, how late the
  burst started and how long the SPI call took. Scaling stays in Python and in
  `hat_adc_rev2_1.yaml`, so recorded channels don't change. It keeps the last five minutes, and
  the daemon acknowledges what it has queued, exactly as with H10.6.
- **The daemon tells it how to read** (device, clock, rate, inputs, range) on every connection, so
  `canary.yaml` is still the only place that decides it. The same configuration again leaves the
  chip alone: the readings go on while the daemon restarts.
- **Real-time priority 40**, below the CAN driver's interrupt thread (normally 50), so CAN
  reception still wins.
- **One owner of the chip, enforced.** Two readers would corrupt each other's channel
  selection. The Rust program and any Python that configures the chip take an exclusive lock on
  `/dev/spidev0.1`, and the second one is refused.

Three things open the chip today besides the collector:

| What | With `canary-adc` holding the chip |
|---|---|
| The start-up 12 V reading, which decides whether to ask for the VIN | asks `canary-adc` for its newest reading; reads the chip itself only if the program has none |
| The revision probe (this HAT's ID EEPROM is blank, so a refusal would read as "no HAT") | takes no lock: it only reads registers, which disturbs nobody |
| The bring-up command | refused, by name |

### Items

- [x] **H10.7 The Rust ADS8688A driver (desk).** `src/ads8688a.rs`, `src/spi.rs`, `src/adc.rs`.
  *Evidence:* `tests/fixtures/acq_wire/ads8688a_v1.txt` holds four conversations between the
  Python driver and `tests/ads8688a_fake.py`, two of them with the chip losing its configuration.
  The Rust driver sends the same bytes and reaches the same codes and refusals. Eight more tests
  cover a chip that resets, keeps resetting, vanishes, or waits 60 ms for the bus (100 of 100
  runs passed, eight at a time).
- [x] **H10.8 The daemon side (desk).** `hardware.hat_adc.reader: thread | process`, default
  `thread`. A missing process is named in `/status` (`health.hat_adc`), and it never switches
  back by itself. *Evidence:* `tests/test_hat_adc_process.py`. The same 600 bursts give the same
  records by either path, averaged and at full rate, with a clipped input, an unplugged sensor
  and a failed sensor supply among them. End to end, with the real program on a simulated chip at
  500 Hz: the daemon stalled for 3 s and 6 s, stopped for 5 s and started again, and all 10,482
  bursts were stored once each and in order.
  - **`/status` measures what H10.10 and H10.11 are judged on:** how late bursts began, how long
    the SPI calls took, and how many moments were missed.
  - **The sensor supply stays on when the daemon stops** in this mode, or a restart would spoil
    the readings taken meanwhile.
  - **Found on the way:** a daemon stall of more than 5 s was taken for the program's silence, so
    the daemon reconnected. Nothing was lost, but it caught up late. Fixed for both programs, and
    the daemon now refuses to acknowledge past a batch that it never got.
- [x] **H10.9 Service and install (desk).** `systemd/canary-adc.service`: priority 40, locked
  memory, the `spi` group. `canary-update` builds, starts or stops it to match the config, as it
  does `canary-can-rx`. The daemon drives the sensor supply, so the program needs no `gpio` group.
  - **Real-time priority works on the Pi's stock kernel** (bench Pi, 2026-12-29). The timing
    thread at 500 Hz on a simulated chip, 15 s a run, "busy" being six Python loops on the four
    cores. This says nothing about waiting for the SPI bus, which is H10.10's question.

    | Load | Priority | Latest start | Starts over 2 ms late | Moments missed |
    |---|---|---|---|---|
    | quiet | normal | 0.05 ms | 0 | 0 |
    | quiet | 40 | 0.05 ms | 0 | 0 |
    | busy | normal | 6.0 ms | 14 | 10 |
    | busy | 40 | 0.04 ms | 0 | 0 |
- [~] **H10.10 Parked runs (truck, key on, engine off).** The bus carries its normal ~1,500
  frames/s there. Ten minutes each with a `tuning` capture running:

  | Run | Reader | Shows |
  |---|---|---|
  | 1 | Python thread, after Part A | what Part A alone achieves |
  | 2 | Rust, normal priority | the gain from a separate process |
  | 3 | Rust, real-time priority | the gain from priority |
  | 4 | Rust, real-time, on reserved core 3 | whether reserving a core is worth it |
  | 5 | run 3 at 1,000 and 2,000 Hz | what the ADC costs CAN (closes H08.9) |
  | 6 | run 1 again | whether conditions drifted |

  Runs 2 to 4 need `reader: process`, then `systemctl edit canary-adc` with `--priority 0`, the
  unit as installed, and `--cpu 3`. Reserving core 3 also needs `isolcpus=3` at boot. Restart the
  daemon before each run: the counters in `health.hat_adc` start with it.

  **First run, 2026-12-30** (`adf04c9a`, run 3 only, 8 minutes, two short `tuning` captures; the
  truck has kept `reader: process` since). Runs 2 and 4 to 6 are still to do.
  - **It starts on time:** of 241,226 bursts, 4 began more than 2 ms late, the latest 2.8 ms.
  - **It then waits for SPI0:** 104 calls took over 2 ms and 22 over 20 ms (longest 68 ms), and
    517 moments (0.2 %) were missed. 493 of those were in the first two minutes, where the stored
    readings have one bad stretch, 20:36:24.9 to 20:36:26.1.
  - **CAN stalled in the same second,** with gaps up to 266 ms, and `can0.rx_over_errors` went
    from 0 to 8 between 20:34 and 20:41. So this is the overflow left open in H10.6, and it is
    below both programs: more Rust or a higher priority in user space cannot fix it.
  - **In a 20 s trace without a stall,** no message waited over 0.22 ms for the bus. The ADC held
    it 11 % of the time (224 µs a burst, not the 75 µs assumed) and CAN 20 %.
  - **A cause, found 2026-12-31: the SPI controller slept between messages.** Linux suspends it
    after each message in an ordinary-priority kernel worker. The CAN controller's real-time
    thread, starting the next message, has to wait for a suspend already under way, and that
    worker can be queued behind any busy program. Caught in a trace on the truck: 3.5 ms for a
    0.03 ms read. Bench, processors loaded, 200 s in alternating 9 s blocks: 117 of 318,507
    messages over 2 ms with sleep allowed, 0 of 318,844 without.
  - **Fixed** by `systemd/70-canary-spi-awake.rules` (`power/control` = `on`), installed by
    `install_pi.sh`.
  - **Not proven to cure the long stall.** It has not been caught in a trace. Each of its reads
    took about 20 ms, longer than any the bench load produced. It has hit five times, each time
    with the key on and within 0.2 s of a login session's slice being removed: 2026-12-30 12:44:01,
    12:45:01, 20:36:25 and 20:39:59 (small), and 2026-12-31 16:05:16, over Wi-Fi, so the Ethernet
    cable is not needed (4 overflows, reads up to 54 ms).
  - **Not reproduced** by restarts, 40 quick session closings, 60,000 files written, or a full
    update and logout, on the bench or with the truck parked (also with the caches dropped first),
    nor by a second update with the key on. None came while the engine ran on 2026-12-31.
  - **Moving the interrupts to processor 2 did not help:** alternated every 5 minutes on that
    drive, 16 slow calls in 666,000 bursts there against 15 in 762,000 on processor 0. Dropped.
  - **Next:** `watch.py` stays on the truck's Pi and keeps a trace of any stall (40 ms of quiet, or
    an overflow). With the key on, repeat update and logout with the fix in. Scripts and data:
    `~/canary-data/2026-12-30-truck-adc/` and `~/canary-data/2026-12-31-truck-drive/`.

- [~] **H10.11 One drive (truck)** of 30 minutes or more, with boost, on the simplest setup that
  passed. This also closes H08.10.

**Pass, on the drive:**
- no burst more than 20 ms late, and 99.9 % within 2 ms;
- no SPI call over 2 ms;
- no more CAN loss than run 1.

**If it fails, the two timings say why.** A long SPI call means waiting for the bus: go to Part
E. A late start with a normal SPI call means scheduling: that is the only case where trying a
real-time kernel makes sense. It needs no patch, since the option has been in mainline since
6.12, but it does need a different kernel build and a re-check of the HAT's drivers.

  **First drive, 2026-12-31:** 47.6 minutes of engine running in six legs, with boost. 1.43 million
  bursts, none more than 2 ms late, 12 slots missed, no CAN overflow. Stored at 100 Hz with no gap
  over 11 ms. **One criterion failed:** 31 SPI calls took over 2 ms (longest about 4.4 ms). That is
  the sleeping controller (H10.10), fixed afterwards; a drive with the fix is owed.

## Part D — Sending it over CAN

After Part C passes.

- [~] **H10.12 Send from the Rust process.** Pressure ratio, charge temperature, a counter and a
  status, every 10 ms, on an ID that no capture has ever shown on this truck. Off by default and
  armed by the operator.
  - Built 2026-12-31. `canary-adc` sends, on its own real-time thread. The daemon
    (`src/collection/measurement_feed.py`) gives it permission for 0.2 s at a time, so a daemon that
    stalls, dies or restarts has stopped it. `POST /control/measurement-feed` arms it.
  - **The ID is 0x6FF.** It is in none of the truck's 444,190,153 stored CAN rows, nor the bench
    ECM's 37,910, nor the flash captures, nor among the IDs the ECM's program names. It loses
    arbitration to every broadcast the vehicle sends below 0x700; only 0x794 has a higher number.
    The layout and the evidence are in `data/platforms/nissan-xterra-n50/`, `measurement_feed.yaml`
    and `can_ids.yaml`, and the loader refuses any known ID.
  - **Only on a vehicle that was counted:** the 2008 truck and the bench ECM. The 2013 and new
    profiles share the files but are refused, and told how to be added
    (`python -m tools.count_can_ids`).
  - **The barometer is the collector's own reading,** never the daemon's newest value, which during
    a replay is the stored drive's. The feed also holds while a replay runs.
  - **One frame can outlast a hold.** The controller repeats a frame that nobody acknowledges, and
    SocketCAN cannot withdraw a single one. Resetting the interface would, along with the daemon's
    own requests. So after key-off one frame may keep the bus busy, and arrive old when a module
    wakes, marked `measured`. There can be two, back to back: a second frame is tried after 1 s
    without an acknowledgment, or after `canary-adc` restarts. (Arming again does not add one: the
    program remembers the frame that is waiting.) The rule for a listener: after 25 ms without a
    frame, and at the very start, use nothing for the next 25 ms. `FeedReader`
    (`src/vehicle/measurement_feed.py`) does so, and an ECM patch must.
  - Tested at the desk (`tests/test_measurement_feed.py`, `rust/canary_acq/src` and
    `rust/canary_acq/tests/feed.rs`): no new frame is handed over while passive, during a flash, a
    repair or a replay, while anything else has the ECM, on a quiet bus, after a disarm or after a
    restart. The controller's error frames do not count as a module talking. The Rust arithmetic
    matches the daemon's converters. The status tells measured, stale, sensor fault and made-up
    readings apart. Each half was tested against a stand-in for the other: the daemon with a fake
    program, the program with a fake bus.
  - By design it stops within about 10 ms of passive mode or a claim, 0.2 s if the daemon stalls just
    then. Not measured.
  - **On a real bus, 2026-12-31** (bench Pi and ECM, made-up readings, version `fb7aaa1c`): nothing
    sent until armed; then 500 frames in 5 s, 7 bytes, the fifth `04`; none in the 5 s after
    passive mode went on, with `holding: passive`; none after a daemon restart, and `armed` false.
- [~] **H10.13 Measure the age of each frame.** From the ADC timestamp to the kernel's own
  timestamp for the sent frame. The bench ECM is enough to acknowledge frames, but its Pi has a
  rev 2.0 HAT with no such ADC, so use made-up readings there and the truck for the full path.
  **Accept:** 99.9 % under 20 ms and none over 50 ms.
  - The tool is ready: `tools/feed_age.py`. It prints p50, p99, p99.9 and the maximum of the
    age, its parts and the interval, and the verdict. Measured on the bench, below; not on the truck.
  - **It judges a list of every 10 ms moment that was due, not the frames that arrived.** A moment is
    good only when a `measured` reading under 20 ms old reached the bus (made up, on a bench). It
    fails on a frame over 50 ms old or never seen on the bus, and when the next usable frame is over
    50 ms overdue. Nothing is due during a hold. It prints `NO VERDICT` when the records do not cover
    the time asked for, the feed held for over half of it, one is missing, another node took the id, the wall clock was set during the
    run, or the kernel gave a frame no timestamp.
  - **Bench steps** (`canary-0750`, bench ECM powered, key on, nobody else using it, after the
    update that brings this):
    1. In `/etc/canary/canary.yaml`, under `hardware:`, set
       `measurement_feed: {enabled: true, source: synthetic}`. Run `sudo canary-update`.
    2. Check that nothing is sent yet: `timeout 5 candump can0,6FF:7FF` prints nothing.
    3. Arm it (docs/headless-api.md, "Measurement feed"). `sending` is true and `candump`
       shows 7-byte frames whose fifth byte is `04` (made up). `frame_refused` here means that the
       profile is not `5n1an08w28c539868`.
    4. In `/home/canary/canary`, as `canary`, with the daemon working normally:
       `.venv/bin/python -m tools.feed_age --frame data/platforms/nissan-xterra-n50/measurement_feed.yaml --seconds 600`.
       Then again with dashboards open and a session export running. A ROM read is no load test: the
       feed holds. Exit 0 is a pass, 1 a fail, 2 no verdict.
    5. With it armed, switch passive mode on: `candump` goes quiet at once, and starts again when
       it is switched off. Restart the daemon: quiet, and `armed` is false.
    6. Switch the ECM's power off with it armed. `holding` becomes `bus_quiet`. If `in_flight` stays
       true, one frame is waiting: `candump -t a can0,6FF:7FF` across the next power-on shows it.
       The new ones that follow must be 10 ms apart.
  - **Bench result, 2026-12-31: passed, idle and under load.** Steps 1 to 5; 601 s each. The load was
    `/status`, `/anomalies` and three more routes twice a second, with a digest, a `tar` and a copy
    of a 1.5 M-row drive running over and over (load average 3.7).

    | | Moments due | Good | Age on the bus, p50 / p99.9 / max | Interval off 10 ms, max |
    |---|---|---|---|---|
    | idle | 60,156 | 100.000 % | 1.4 / 2.9 / 5.6 ms | 4.1 ms |
    | loaded | 60,152 | 100.000 % | 1.5 / 4.5 / 6.5 ms | 5.1 ms |

    The bench bus is quieter than the truck's, and a made-up reading skips the ADC and SPI0.

    **Step 6** (the operator cut the ECM's 12 V for 18 s): `holding: bus_quiet`, `in_flight` true, and
    the last frame was 0.04 s after the ECM's last answer. At power-on the waiting frame came first,
    then new ones 10 ms apart. The bus went quiet once more for 1.2 s as the ECM started, with the
    same result. `FeedReader` over the recording used neither old frame, and lost two to three good
    ones each time.
  - **Truck:** the same with `source: adc` and `hat_adc.reader: process`, key on and then on a drive.
    **Let each run end before the key goes off:** the last frame can wait for the next key-on, and is
    then honestly hours late, which fails the run. Afterwards key off with the feed armed, no run
    going, and check that the bus still goes to sleep.

Nothing in the ECM listens yet, so these frames change nothing on the truck. When a patch does
listen, it must cope alone: it uses nothing for 25 ms after a silence, and on a missed deadline
it uses a boost table in flash (rpm × load), never the stock vacuum estimate, which would run about
8 % lean once the fuel tables are tuned around measured pressure.

## Part E — SPI0 and the rev 3.0 design

### On rev 2.1, contention should be small

The ADC and the CAN controller share SPI0. One ADC burst holds it for about 75 µs, 500 times a
second, or just under 4 % of the time. Either device should therefore wait well under a
millisecond for the other. That is arithmetic; H10.10 measures it. **It can't explain the
270 ms stalls.**

### On rev 3.0, it gets worse in two ways

Moving the ADC behind the coprocessor is already decided, partly to give the CAN controller its
bus back (`docs/CANary-HAT-Revisions.md` §13.3.9 item 2). But the coprocessor's own link also sits on SPI0:

1. **It holds the bus longer.** Its largest transfer is 1,052 bytes: 0.84 ms at 10 MHz, or
   0.42 ms at 20 MHz, against 75 µs for an ADC burst. The boot-gap dump is up to 512 KB of these
   back to back, just as the daemon starts.
2. **A reading sent by the Pi crosses SPI0 twice,** once from the coprocessor and once to the
   CAN controller. ADC blocks are also batched, and are the link's lowest-priority stream. As
   drawn, rev 3.0 would deliver a Pi-sent TMAP reading later than rev 2.1 does.

### Options

| Option | Cost | Effect |
|---|---|---|
| **A. Stay on SPI0**, 20 MHz, transfers capped at 256 bytes | Link spec change only | Holds of about 0.1 ms. Still two crossings |
| **B. Give the link its own bus, SPI1** (GPIO18–21) | GNSS PPS (20) and SWCLK (21) move to GPIO4 and 5 | No sharing at all |
| **C. The coprocessor sends CAN itself** (§13.3.15, proposed) | A second transceiver's footprint, about 60 mm² | No SPI0 crossings, and it keeps working when Linux doesn't |

**Recommended: B, and keep C's footprints.**

- **B costs no parts.** It frees GPIO7 and leaves 7 and 17 spare, one of which C needs. It also
  removes the reason for the MISO buffer (§13.3.0): a faulty coprocessor could no longer corrupt
  CAN reads. The buffer's pull-down stays, because the link uses it to detect a missing
  coprocessor.
- **SPI3 won't do.** It needs GPIO5–7, and GPIO6 is CANary-PWR's `~PWR_FAIL`.
- **Check first** that the Pi 5 offers SPI1 on those pins as a separate controller, and that the
  PPS and SWCLK moves can be routed. Neither has been checked.
- **C is for the truck depending on it.** Parts C and D of this plan show whether Linux is good
  enough. If it is, leave C's parts off the board.

- [ ] **H10.14 Imitate the rev 3.0 link on rev 2.1 (truck, key on, engine off).** Send
  1,052-byte all-zero frames to the ADC's chip select, at the rate the link would use. The ADC
  should read them as "no operation" (check SBAS680 for frames this long first), so the CAN
  controller sees the same bus holds it would on rev 3.0. Compare CAN loss and delay with run 1.
  Not during a recording worth keeping.
- [ ] **H10.15 Decide A, B or C before schematic entry (operator).**

  | Result | Decision |
  |---|---|
  | H10.14 shows CAN loss, or waits over 1 ms | B is required, not just preferred |
  | H10.14 is clean, but B can't be routed | A |
  | H10.13 passes | Keep C's footprints, leave the parts off |
  | H10.13 fails because of Linux | Fit C |

## Order

1. **H10.1–H10.4**, then an ordinary drive. This helps every recording, even if the rest never happens.
2. **H10.7–H10.11**, the experiment.
3. **H10.14 and H10.15.** These depend only on the Rust driver, and rev 3.0's schematic waits on them.
4. **H10.12 and H10.13**, sending over CAN.
5. **H10.6** was built early (operator, 2026-12-29). Its drive can share H10.11's.
