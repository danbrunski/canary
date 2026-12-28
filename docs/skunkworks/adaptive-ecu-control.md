# Skunkworks — adaptive ECU control while driving

> **This is NOT roadmap work. NOT queue work. NOT overnight-eligible.** Same
> standing as [the bench ECU research](ecu-rw-bench-research.md): operator-driven,
> by hand, on the operator's own schedule. No unattended run may start any of it.

Status: **idea, written down 2026-12-26.** Nothing here is built, and nothing here
changes the rules in force (see "Rules this would need").

## The idea

The second brain sees things the ECM can't: charge temperature, boost, rail
pressure, GPS, and months of history. Today it can only advise, and its advice
reaches the engine through a new ROM and a flash. This note asks what it would take
for CANary to change what the ECM does **during** a drive. There are two uses:

1. **Tuning faster.** Try several calibrations in one drive instead of one per flash.
2. **Adapting to conditions.** Pick or adjust the calibration for altitude, charge
   temperature, fuel quality, load, or whatever else the brain learns to matter.

They need the same plumbing but not the same authority. In the first, the operator
approves each change. In the second, CANary acts by itself, so it gets less room.

## What the ECM offers today

Read from the 2026-09-20 image. Later flashes changed only calibration sectors
(8 and 15), so the program is the same.

**The main tables already run from RAM.** UpRev's patch copies one of five 2 KB map
slots from flash (`0x0E0000 + 0x800·(n−1)`) to RAM at `0xFFFFB040`, and the ECM's
readers use that copy. A slot holds fuel targets, both timing trims, the engine
torque map, Fuel Comp, the load scaler copy and K. The throttle cap, rev limit, MAF
curve and injector constants are outside the slots.

**The five slots can be switched while running.** The switch code (`0x0DE358`,
`0x0DE3E4`) watches bits 1 and 3 of `0xFFFF2EE0`: hold one input, tap the other N
times, release, and slot N is copied in. The inputs look like cruise-control buttons
(inferred). No switch has ever been observed on this truck.

**There is no general RAM write.** Checked 2026-12-26 in both dispatchers:

| Path | Services | Can it change the running tune? |
|---|---|---|
| CAN, table `0x24FB0`–`0x251BF` | 12, 14, 17, 21, 22, 23, 27, 2C, 30, 31, 32, 3B, 3E, A0; OBD 01–04, 06–09 | No `3D` (write memory by address) |
| K-line, dispatcher `0x030714` | Similar, plus the `34`/`36`/`37` download | No `3D`. The download stops the engine program and clears RAM |
| `A0`, requests `84`, `88`, `94`, `98` | EEPROM word, byte and block writes | No, and these are **non-volatile** |
| `30`, active tests | Timing retard among them | Stationary and warm only |
| `3B` item 1 | Scan-tool timing adjustment, ±2° (`0xFFFF99E8`) | A little. Its conditions aren't fully decoded, and the ECM can save the value to EEPROM record `0x74`, so it isn't a safe volatile knob |

**The CAN torque requests are not a shortcut.** The VDC frame `0x29E` can lower the
torque ceiling, but the real VDC module already sends it, and two senders would
collide. The automatic's torque-down frames (`0x253`/`0x255`) have no sender on a
manual, but enabling them tells the ECM it has an automatic, which also wakes its
shift and limp-cap logic.

**So anything beyond the five slots needs a small patch to the ECM's program**, put
there by one deliberate flash. There is room for it: `0x0E2800`–`0x0FFF7F` is blank,
enough for 58 more 2 KB maps, in a sector UpRev already rewrites every time.

## Four levels of control

Each level needs the one before it to have worked.

| Level | What CANary may do | New ECM code | Suits |
|---|---|---|---|
| **1. Driver picks a map** | Suggest; the driver presses the buttons | None | Tuning, now |
| **2. CANary picks a map** | Select among maps already in flash | A receiver that sets the selector; more slots | Altitude, conditions |
| **3. CANary trims** | Send a few bounded offsets: spark retard, added fuel, torque ceiling | A receiver, clamps, and a timeout | Charge temperature, rail pressure |
| **4. CANary writes cells** | Replace values inside the 2 KB live map, nowhere else | A receiver limited to that window | Tuning, operator approving each change |

**Level 2 is the best fit for conditions.** Every map can be simulated, reviewed and
flashed ahead of time, and the flash CRCs prove what is in the ECM. CANary chooses
among known tunes; it never invents one on the road.

There is no level 5. CANary writing its own calibration and applying it unreviewed
isn't a goal of this note.

## What is worth adapting to

The first question for each condition is whether the ECM handles it already, and the
second is whether an ordinary flash could. Live control is for what is left.

| Condition | What the ECM does now | Better fixed by a flash? | What live control could add |
|---|---|---|---|
| **Altitude** | Fuel is metered from measured air, so it follows by itself. Baro is read continuously. The tables are indexed by air per cycle, so thin air simply uses lower-load cells | Partly. The full-load torque limit has a baro × rpm map (`0xB374`) and an intake-temperature curve (`0xECAA`), and both are flat 1.0 in this tune, with zeroed axes | Different timing or targets for the same air mass, if the drives show the engine wants them |
| **Charge temperature** | Retards for hot intake air: 1° at 46 °C, up to 7° at 94 °C. But it reads **inlet** air; the kit leaves its post-intercooler sensor unconnected to the ECM | Maybe with a wire instead: Z1's D41 kit feeds its post-intercooler sensor to the ECM's intake-temperature input. That changes every other use of that reading | **Strongest case.** 2026-12-26: about 40 °C charge with about 7 °C inlet air, 49 °C at most. By Nissan's own schedule that is worth 2° at most so far; it matters more as the charge gets hotter |
| **Rail pressure** | Assumes 350 kPa and an estimated vacuum; it can't see boost | Mostly. Boost follows rpm and load, so a table can carry the average: about 4 % less flow at 4 psi | The part that varies: a weak pump, hot fuel, a clogging filter |
| **Fuel delivery drift** | Closed-loop trims, not in boost | No. Delivery moved about 14 % between drives at one request, cause unknown | Find the cause first. Trimming over it would hide it |
| **Fuel quality** | Knock control retards after it hears knock | No | A milder timing map after a fill-up that knocks, or on lower octane |
| **Heat soak, long climbs, towing** | Coolant limits only | No | Lower the torque ceiling before temperatures peak; GPS can see the climb coming |
| **Cruise economy, low range** | One map for everything | A slot each | Choose by speed, load and terrain |

**Altitude is less of a win than it first looks**, because of the metering and the
load axis above. It still matters indirectly: a roots blower holds a pressure
*ratio*, so making the same air mass in thin air takes a higher ratio and hotter
charge. That makes charge temperature the better thing to act on, with altitude as
context. This is reasoning, not a measurement. There are drives from 63 to 82 kPa
before the supercharger and only about 81 kPa since.

**A condition earns a map only when stored drives show a repeatable error against
it**, at the same rpm, load and temperature, beyond the drive-to-drive spread.

## What hardware would run it

Processing power isn't the limit. The Pi's delays are the 1 Hz inference tick, which is
our own choice, and Linux, which can't promise a reply by a given moment. A faster
computer changes neither the bus nor the fact that CANary hears about an event after
the ECM has already seen it. So split the work by how quickly it must react (rough
figures; one engine cycle at 6,000 rpm is 20 ms):

| Where | Reacts within | Its job |
|---|---|---|
| Pi | 0.1–1 s | Choose maps, work out slow trims, score, learn |
| Microcontroller on CAN | A few ms, predictably | Read sensors, send fresh values and a heartbeat |
| Patch inside the ECM | One engine cycle | Apply, clamp, time out, compute compensation |
| The ECM's own code | One cylinder | Knock response, injection and spark timing, fuel cut |

**Prefer sending measurements to sending commands.** If the microcontroller broadcasts
charge temperature and rail pressure, the patch can do the compensation in the ECM's
own loop from tables in flash. The ECM then has the sensors it lacks, a late message
costs little, and a missing one falls back to today's behavior. Commands from the Pi
are left for real choices, such as which map.

What could send them:

- **The Pi itself, through `can0`.** No new hardware, so start here. Both measurements are
  slow, and the patch must survive missing frames anyway. The weakness is that frames stop
  whenever the daemon or Linux does.
- **HAT rev 3.0's coprocessor (STM32U575, 160 MHz, CAN).** Already planned and fast
  enough, but nothing is built. Its rules (`H09`, decisions 1–4) make it listen-only on
  CAN. A transmit path is proposed, undecided, in
  [`CANary-HAT-Revisions.md`](../CANary-HAT-Revisions.md) §13.3.15.
- **A CANable** (STM32G4 with a CAN transceiver). A stand-in for the bench; the repo
  already builds firmware for it.
- **Arduino VENTUNO Q.** A Linux computer with an AI accelerator (up to 40 TOPS) plus an
  STM32H5 microcontroller with its own CAN-FD transceiver, and a Pi-compatible 40-pin
  header (our HAT is untested on it). About $399 in October 2026
  ([CNX Software](https://www.cnx-software.com/2026/08/25/299-arduino-ventuno-q-sbc-combines-qualcomm-dragonwing-iq8-soc-and-stm32h5-mcu/)).
  It would do the job, but only the microcontroller is needed here, and that is the cheap
  part. The rest would suit running larger models in the truck, which the roadmap ranks
  last. Rated −10 to +60 °C, which a winter cold start here can go below.

Controlling injectors and coils directly is a different project: a standalone ECU.

## Flashing: wear budget and speed

Reflashing is the **install** path (the patch, and loading map slots), not the live
loop: the `34`/`36`/`37` download halts the engine and clears RAM, so a flash is
always key-off, and the flash itself is finite. Both facts shape how we should tune.

**Wear budget.** The SH705x on-chip flash is rated ~100 erase/write cycles per
sector (fenugrec/nisprog; real endurance is "significantly higher" but finite, and
once a sector stops verifying it is effectively terminal — boot-mode recovery writes
the same silicon). Every calibration flash erases **two** sectors: sector 15 (the
2 KB map slots at `0x0E0000`) and sector 8 (the checksum words `0x9598`/`0x95A0`
move every time). Bytes changed don't matter — one flash is one cycle on each. As
of 2026-12-28 **about 20 flashes are on record** (`tune_revisions.yaml` is the
count; 11 of them in the 2026-12-25…28 push), so sectors 8 and 15 are ~20 cycles
into ~100. Not near a cliff, but the recent pace would reach it in weeks of daily
flashing, and the budget is worth spending deliberately.

**Spend fewer cycles, not fewer changes.** One change per flash is the right tuning
discipline — it keeps results attributable — so the wear fix is not to batch changes
but to stop using flash as the iteration mechanism:

- **Load several calibrations per flash and switch while driving.** Levels 1–2 put
  up to five candidates in the slots in one flash and switch among them out of boost
  — ~5× fewer flashes per tuning question, and it cancels drive-to-drive drift (Path
  step 2). Blank space at `0x0E2800`–`0x0FFF7F` holds ~58 more slots behind a patch.
- **Develop the self-flasher on the bench ECU, never the truck** — brick/recover,
  resident-kernel and diff-writer work cost the bench's flash, not the truck's.

**Speed, when a flash is unavoidable.** UpRev re-uploads its 4,224-byte loader
(6.7 s on K-line at ~630 B/s) and resets on every flash, and writes 8 fixed 8 KB
pages. Measured on our own consecutive tunes, a typical change differs in only
**3 of those 8 KB pages (6 of ~64 128-byte blocks)**. A host of our own could:

- **Keep the kernel resident** across writes — upload once, then erase/write/verify
  several calibrations with no re-upload and no reset between them (npkern's model).
- **Write only the pages that differ** — fewer writes, and less wear per flash.
- **Raise the K-line upload divisor** (npkern `SID_CONF` SETSPEED, ~5.4 kB/s) — ~10×
  on the one-time upload; moot once the kernel stays resident.

The wear win and the speed win point the same way: upload once, write only what
changed, and prefer slot-switching over flashing for anything still being decided.

## Design rules

- **Map 1 must be safe everywhere on its own.** The Pi can crash, lose power or lose
  the bus at any moment. Adaptation may add performance or margin; it is never the
  only thing protecting the engine.
- **The ECM enforces the limits, not the Pi.** Clamps, allowed range and timeout live
  in the patch, so a CANary bug can't ask for more than the patch allows.
- **Silence returns to map 1.** Trims fade out. A map change waits until the engine is
  out of boost.
- **Never switch mid-pull.** Change only out of boost, with hysteresis and a minimum
  time between changes.
- **Cautious directions first.** Lower torque and small spark retard before anything
  else. Advance, leaner targets and a higher ceiling need their own decision. Even
  the cautious ones are bounded: too much retard raises exhaust temperature.
- **The driver always wins.** Selecting map 1 with the buttons reloads it from flash,
  with or without the Pi.
- **Don't trim fuel through K.** K also scales the load value that the fuel and timing
  tables are looked up with, so it would move spark as well.

## What would bite us

- **Learned trim.** In closed loop the ECM corrects against a fuel change and stores
  the correction in battery-backed RAM, where it outlasts the change. Keep live fuel
  changes to open-loop enrichment.
- **A bad table can survive a reset.** UpRev's start-up skips the copy from flash if
  its marker (`0xFFFFB004`) is still in RAM. After normal flashes the new tables were
  in force following the key cycle. A quick key blip or an internal reset is untested.
- **Half-written tables.** The ECM reads the live map while it is being changed. Write
  whole aligned words, or build the map in spare RAM and swap it. `0xFFFFB840`–
  `0xFFFFBFFF` has no direct reference in the program and is just large enough; that
  it is really unused is unproven.
- **Every analysis assumes one tune per flash.** Sessions are matched to a tune by
  flash time. With live control the active map and trims must be logged on every read,
  **read back from the ECM** rather than copied from what the Pi sent. The `tuning`
  capture doesn't log the active map today; `twin` does.
- **Chasing noise.** A controller that reacts to drive-to-drive drift will tune the
  engine to that day's error.

## Path

Stop at any step that doesn't pay for the next one.

1. **Prove the map switch.** Parked, key on, engine off, on `ZS44A-20261226-2`, whose
   five slots are identical. Press the buttons and read `0xFFFF2EE0`, `0xFFFFB003`
   and `0xFFFFB008`.
2. **Several maps in one drive.** Level 1, with fuel tables already driven. Switching
   back and forth within a drive cancels most of the drive-to-drive drift.
3. **Live scoring.** The Pi keeps results per map and load area with streaming
   arithmetic, and says what evidence is still missing.
4. **Shadow mode.** CANary logs the map or trim it *would* have chosen, and why.
   Replay it over stored drives first. No writes. Drop any condition that would have
   changed nothing.
5. **Patch on a bench ECU.** The receiver, clamps, timeout and fallback, tested with
   the Pi unplugged mid-command, bad values, resets and a full bus. The bench unit
   must run the **same `ZS44A` program** as the truck for the patch's offsets
   (`0xFFFFB040`, the hook site, the `0x095F1` receive table) to carry over; any
   other SH705x teaches the method but not the addresses.
6. **Level 2 on the truck**, between maps that have each been driven on their own.
7. **Level 3**, torque ceiling and retard only. **Level 4**, if the tuning loop still
   needs it by then.

Steps 1–4 need no new ECM code. Step 2 needs an ordinary flash. **Step 5 needs our
own flasher first**, not just UpRev: UpRev's flow only erases sectors 8 and 15, and
the patch's hook almost certainly lands in another (program) sector, so installing
it means erasing a sector UpRev never touches. That makes the bench read /
brick-and-recover / write work ([bench research](ecu-rw-bench-research.md),
M1–M6) a prerequisite for step 5, not a parallel track — the only escape is fitting
the whole patch *and its hook* into sector 15's blank space, unlikely for the hook.

## Rules this would need

These are the operator's to decide. Until then the current rules stand.

- `docs/roadmap/ecu-second-brain.md` says nothing adaptive writes the ECU. Levels 2–4
  need that changed. Steps 1–4 above don't.
- `AGENTS.md` lets volatile, reversible writes go ahead without conditions. It was
  written about diagnostics. Changing fuel or spark under load deserves its own rule:
  which values, what limits, and whether each change or only the feature is approved.
- `src/collection/isotp.py` and `data/dids.yaml` leave out service `3D` on purpose.
  That stays; a purpose-built receiver doesn't need it.
- Flashing the patch is a non-volatile write like any other: explicit permission for
  that flash, key on, engine off, stationary. It would also be the first change to
  the ECM's **program**. Every flash recorded so far touched calibration sectors only.

## Open questions

- Which physical buttons drive `0xFFFF2EE0` bits 1 and 3, and do they work with cruise
  off?
- Does a lamp confirm the selected map? The code starts a blink counter; the output
  isn't traced.
- How should a patch receive messages: a new diagnostic service, or one of the ten
  empty CAN receive slots in the table at `0x095F1`?
- Will UpRev flash a program-sector edit? Likely not usefully — its flow only
  erases sectors 8 and 15, so a hook elsewhere waits for our own flasher (Path,
  step 5). Confirm on the bench before relying on either way.
- What varies fuel delivery by 14 % between drives? Rail pressure under boost is still
  unread.
- Can the charge-temperature sensor feed both the HAT and the ECM, and what else in the
  ECM uses intake temperature?
- Does the engine want different timing or fuel at altitude for the same air mass and
  charge temperature? This needs boosted drives well above home.

## Pointers

- [Bench ECU research](ecu-rw-bench-research.md) — the hardware and recovery work that
  step 5 depends on.
- [How UpRev flashes the ECM](uprev-flash-procedure.md) — sequence, timing, sectors.
- [ECU firmware analysis](../ecu-firmware-analysis.md) — map slots, torque limits, baro,
  timing chain, CAN tables.
- [ECU second brain](../roadmap/ecu-second-brain.md) — the reasoning this would act on.
- [Boost fuel and throttle cap](../../data/analyses/2026-12-26-boost-fuel-and-throttle-cap.md)
  — the drives quoted here.
