# CANary-PWR — Power Board Spec

> **Status: first-pass capture done 2026-10-13; functional placement and
> hand-laid power copper 2026-10-15 (§P2); fully routed 2026-10-20; ready to
> order 2026-10-21** (§P10: the fan inlet accepted, the stack checked against
> HAT rev 2.1, every part in stock but the passives, which are assumed). The
> KiCad project is [`hardware/canary-pwr-rev1.0/`](../hardware/canary-pwr-rev1.0/)
> (§P11). Opened 2026-10-04, when the operator retired the X1202 and moved every
> power function off the CANary HAT; [`CANary-HAT-Revisions.md`](CANary-HAT-Revisions.md)
> §13.3.0 records that decision and what it does to HAT rev 3.0. The 2026-10-13
> sessions settled the stack order, the 5 V path, the terminals, the cap bank,
> field programming, the board outline, a parts trim and the parked budget;
> reversed choices are noted where they were reversed, so the reasoning is not
> re-run. Sections are numbered §P1–§P11 so they never collide with the HAT's
> §1–§13.
>
> Values come from each datasheet's design equations and are first-pass. Energy
> and current figures are estimates until §P10's measurements replace them.
>
> **The enclosure is not a constraint** (operator, 2026-10-13). It will be built
> around the finished stack, so nothing here is sized to a case.
>
> **HAT compatibility: rev 2.1 and later only** (operator, 2026-10-13). Rev 2.0
> is not supported (§P8).

## P1. What this board is

A board that sits **between the Pi 5 and the CANary HAT** and owns power for the
whole rig:

- vehicle 12 V input from always-hot OBD pin 16, and its protection;
- **supercapacitor hold-up**, in a separate cap bank on a lead, in place of the
  X1202's four Li-ion 18650s;
- the 5 V supply to the Pi, through the Pi's header;
- 12 V on to the HAT through a jumper, from the backed-up bus, so the HAT's
  vehicle-side front ends ride through cranking too (§P3);
- an **always-on supervisor MCU**: wake, the Pi's power switch, watchdog,
  power-fail signalling, parked battery monitoring, field-reflashable from the
  Pi.

**Why hold-up.** The whole point (operator, 2026-10-13): the Pi stays up
through engine cranking, and shuts down cleanly if the rig is unplugged. Both
need **seconds to a minute**, not hours.

**Why supercaps instead of a battery.** Li-ion is the wrong chemistry for a
truck cab: it sits at 60 °C+ parked in summer and gets charged below 0 °C in
winter. Automotive-grade supercaps are rated about −40 to +85 °C and charging
cold does not wear them.

**Why smart power management.** The rig stays plugged into the OBD port. A
halted Pi 5 still draws ~80 mA at 12 V (§13.3.1), so the Pi has to be genuinely
off while parked, and something always-on has to wake it. The Pi keeps the
*policy* it has today — it decides when to sleep, from `vehicle_state` — and
this board owns the *mechanism*: the Pi's 5 V switch, wake, the watchdog, the
low-battery refusal, and the call between a crank dip and an unplug (§P7).

**Why the supervisor is here and not on the HAT.** Whatever wakes the Pi has to
be alive while the Pi is off. The rev 3.0 HAT MCU runs from the Pi's 3V3
(§13.3.0, so the HAT stays one power domain) and is dark exactly then. It is a
data coprocessor and has no role in power.

**Why an MCU and not a comparator and a latch.** Without firmware every number
is a resistor: the holdoff window after key-off, the VIN thresholds, the
crank-versus-unplug timing, the watchdog period. The holdoff window alone — set
from watching how long the Xterra's bus stays busy after key-off — justifies
firmware, and the MCU also records what happened while parked.

**Parked draw: ~4.5 mA, accepted (operator, 2026-10-13).** The LTC3350 draws
4 mA quiescent and has **no shutdown pin** (datasheet IQ). The first-pass
design parked it behind a supervisor-controlled high-side switch to meet the
original < 1 mA budget; the operator traded that budget for 11 fewer parts.
At ~4.5 mA the rig takes ~3.2 Ah a month from the truck: nothing for a truck
driven weekly, worth watching across a long lay-up (the supervisor logs parked
battery voltage, §P7). The upside: the bank stays topped up, so key-on never
waits for a recharge (§P4).

## P2. Stack and mechanics

```
  CANary HAT        (rev 2.1 and later) — its 13.5 mm J1 plugs onto PWR's header tails
  CANary-PWR        ← this board, plugged directly on the Pi
  Pi 5 + active cooler
  NVMe base         ← in the slot the X1202 + 18650s used
```

**PWR goes under the HAT** (2026-10-13; the 2026-10-04 draft put it on top):

- **5V crosses one connector.** PWR plugs straight onto the Pi's header, the
  arrangement every Power HAT+ product uses (§P5).
- **PWR reads the Pi's pins directly**, so nothing depends on J1 tails protruding
  through the HAT.
- **The HAT stays on top**, so J2's screws, the GNSS antenna and the HAT's own
  test points are reachable without unstacking.

**Outline: the HAT+ 65 × 56 mm outline, no ribbon slot, no overhang**
(2026-10-13). The outline, the four M2.5 mounting holes and J1's position are
taken from the HAT rev 2.1 board; the HAT+ ribbon-cable slot is dropped
(operator) because nothing passes a ribbon up through PWR, and dropping it
frees the left edge. An earlier draft added an 85 × 28 mm overhang past the
Pi's header edge for the connectors; it went because everything a person
touches can be **edge-mounted and reached from the side of the stack**
(operator):

| Edge | Parts (all facing out) |
|---|---|
| Far long edge (y = 100, under the HAT's J2) | *Vehicle in* pluggable terminal, *HAT out* Micro-Fit, status LEDs (side-view) |
| Left edge (x = 100) | Cap-bank connector, bench button (side-actuated), SWD (right-angle) |
| Header edge | J1 only |
| USB/Ethernet end | nothing: the Pi's port stack sits just below PWR there |

The HAT-out connector sits directly under the HAT's J2, so the jumper between
them is a few centimetres.

**Two-sided placement.** The part courtyards alone (~2,870 mm² before the trim)
equal the usable top face of a 65 × 56 board, so the board is populated on both
sides:

- **Top (F.Cu):** the power stage — input protection, LTC3350 and its FETs,
  inductors and electrolytics, the 5 V buck, the ideal diode, the edge parts.
  The gap up to the HAT is ~13 mm (the HAT's 13.5 mm J1 socket sits on PWR's
  tails), enough for the tallest parts (7.7 mm electrolytics, 6.1 mm inductors)
  and the right-angle connectors.
- **Bottom (B.Cu):** the supervisor, the CAN wake transceiver, the I²C buffer,
  the crossing-net parts, the five cell-ballast resistors and their tap ladder,
  the HAT-out polyfuse F1 and two passives — all ≤ 1.75 mm. F1, a Bourns
  MF-MSMF050/40X-2, is 0.85 mm at most.
  The gap down to the cooler is **~6.3 mm** (measured under a 13.5 mm header,
  2026-10-03; operator confirms "a quarter inch", 2026-10-13).
- **Fan-inlet keep-out on B.Cu.** §13.3.13's rule moves to this board: no
  bottom-side parts over the fan inlet, whatever their height. The Active
  Cooler brief gives a 63.5 × 42.5 × 13.7 mm cooler with a 30 × 30 mm fan block
  at one end but not its position on the Pi; the board carries a B.Cu rule area
  at x 136.5–162.5, y 53–79 (the USB end, header side, where the fan cable
  reaches the FAN header). The position is an assumption, **accepted without
  measuring** (operator, 2026-10-21, §P10 #1).

**Heat.** The 5 V buck dissipates ~2 W at full load; keep it and the LTC3350
FETs away from the cap-bank connector and the HAT's barometer/IMU above.

**Placement (2026-10-15)** replaces the generator's packed grid with
functional blocks. Board coordinates run x 100–165 from the left edge and
y 44–100 from the header edge.
- **5 V path, top, along the header edge.** LM61460 (U2) at x ≈ 133–139 with
  its two input-capacitor pairs above and below, L2 to its left, then the
  output capacitors, the R28 shunt and the Q7 ideal diode under J1 pins 2/4.
  5 V can reach pins 2/4 only through the gaps between pins 1, 3 and 5,
  because MH1 blocks the left side. Q7's drain therefore faces up into the
  pin field, and the routing has to use more than one layer.
- **LTC3350, top, centre**, rotated so its power pins face down. The charger
  FETs stack below it, with the switch node toward L1 and C20/C21 across the
  bus and ground. R15, Q5 and the VCAP capacitors sit at the cap-bank power
  pins. RSNSI and the input FET are to its right, and the analogue dividers
  are above it in two rows, 2 mm clear of its pins so the top-row escapes
  (laid by hand) fan out beneath them.
- **Input protection, top, lower right:** Q1's tab faces *Vehicle in*, with
  the TVS and the protected-node bulk beside it. The two bus electrolytics
  are at the top right.
- **Bottom:**
  - the I²C buffer and the Pi-crossing parts in a row under J1;
  - the MCU under the empty top area left of the LTC3350, with its
    decoupling, reset cap and VIN divider in a column on its left. It sat
    under the LTC3350's analogue rows until 2026-10-15, where its escapes and
    the LTC3350's fought over the same B.Cu;
  - the always-on LDO beside the fan keep-out;
  - the CAN wake transceiver between the HAT-out and Vehicle-in CAN pins;
  - the ballast resistors stacked beside the cap-bank sense pins. Each takes
    0.5 W while shunting, so spread them if the shunts run for long.
- **Edge order:** the far edge runs LEDs, *HAT out*, *Vehicle in* from left to
  right. The left edge runs button, SWD, cap bank from the header edge down.
- **For HAT rev 3.0** (its sensitive-parts rule, §13.3): the buck occupies
  x ≈ 121–148, y ≈ 51–66 (U2, L2, input capacitors). The charger FETs and L1
  occupy x ≈ 117–136, y ≈ 76–86.

**Layers (2026-10-15).** The stack is F.Cu, 0.1 mm prepreg, In1, a
1.24 mm core, In2, 0.1 mm prepreg, B.Cu, with 1 oz copper (operator, 2026-10-18;
§P10 item 13). Each outer layer therefore sits 0.1 mm from one inner plane, and
that decides what each plane carries.
- **In1 is solid GND.** The top-side power stage returns on it directly under
  its own copper, so the buck's input loop and the charger's bus-capacitor and
  FET loop are each only 0.1 mm tall. That is why every part in those loops is
  on top, side by side.
- **In2 is GND too, except a +12V_BUS island, and carries signals.** It is a
  mixed layer since 2026-10-18: signals may cross its GND, and rule areas keep
  every track out of its two islands (§P10 item 15). The island covers x 132–164,
  y 52–79, plus a band at x 113–136, y 73–85. Under it are the buck input, the
  bus electrolytics, RSNSI, the charger FETs, Q5 and the HAT-out polyfuse. The
  bottom-side MCU, I²C buffer and Pi-crossing parts therefore sit 0.1 mm above
  GND rather than above the bus and its ripple. The island holds every
  +12V_BUS pad except R9 and C12 (the OUTFB divider top and its feed-forward
  capacitor), which the autorouter reaches with a narrow tap.
- **5 V runs on F.Cu, then In2 at J1.** It is a wide F.Cu pour from L2 to Q7:
  about 4–5 mm for 5 A on 1 oz copper, half that on 2 oz. On the outer layers
  J1 pins 2 and 4 are reachable only through the gaps between pins 1, 3 and 5.
  So In2 also has a +5V_PI island under them (x 107.3–112.2, y 45.2–55.0). Four
  vias from Q7's drain pour feed it, and the island takes both pins at their
  barrels.
- **Vias.**
  - Stitch In1 and In2 GND together around the island's edge and across the
    supervisor area.
  - Keep the bottom-to-top signal vias out from under the two switch nodes and
    the two hot loops, where In1 must stay unbroken. That covers I²C, PFO,
    SMBALERT, BUCK_PG, PI_5V_OFF and the cell-tap lines.

**Power copper (2026-10-15).** The current paths are laid by hand in
`gen/copper.py`, and `gen_pcb.py` adds them after placement. The autorouter
never routes them.
- **Pours.** Every current path is a pour: unions of rectangles, joined
  solidly to their pads, above the GND pours. That covers vehicle in, the
  protected input with the TVS and C1, the input ideal diode to RSNSI, both
  +12V_BUS buck input loops, the bulk capacitors, the charger FETs and C20/C21,
  both switch nodes, L1 to RSNSC, the cap bank, the buck output, the INA226
  shunt to Q7, and Q7 to the In2 island.
- **Bus vias.** Groups of 0.8 mm vias tie the +12V_BUS pours to the In2
  island.
- **Kelvin pairs.** Each pair leaves its shunt at the inner edge of its pads
  and keeps clear of the pours:
  - RSNSI (R14) to LTC3350 pins 30/31, on B.Cu.
  - RSNSC (R15) to pins 21/22, on B.Cu, between the ballast resistors' pads.
  - R28 to INA226 pins 9/10: IN− beside the shunt on top, IN+ under the board.
- **Gate drives.** TG and BG each drop through a via under U1's bottom row and
  come up beside their FET's gate. Q3's gate is boxed in by the switch-node and
  bus pours, and nothing else reaches it.
- **Placement changes for this:**
  - C4, C5 and C8 were re-placed so U1's right-hand pins leave in lanes.
  - C14 and C10 moved 0.7 mm down, with Q3, Q4, C20 and C21, to make room for
    the gate and Kelvin vias.
  - C2 moved off the bus band, and C9 moved on B.Cu.
  - R25, R9 and C12 were turned so their bus ends face the copper that feeds
    them.
  - D5/D6 were swapped and turned.
  - C30/C31 turned so their 5 V pads face the buck output pour; C23 (the
    LM61460's BIAS cap) moved beside U2's pin 1, from 12 mm away; C12 and R7
    swapped so the OUTFB and CAPFB columns do not cross.
- **No vias in pads.** Plugged vias raise the board's cost a lot (operator,
  2026-10-15). KiCad's DRC does not flag a via inside a same-net pad, so
  `hardware/tools/via_in_pad.py` checks it and `autoroute.sh` refuses a result
  that has one. The two GND vias in the LM61460's input loop moved clear of
  C27, U6's pad and U2's pin 9 for this.
- **Routing the rest.** `hardware/tools/autoroute.sh` routes the signals and
  the low-current taps of the power nets (dividers, decoupling caps, IC supply
  pins) with Freerouting. Its `dsn_export.py` hands the router each pour as
  fixed copper, drops the fan-inlet keep-out that KiCad's export wrongly makes
  solid, and narrows the power classes to 0.3 mm for the taps.

The table is `gen/placement.py`, and `gen_pcb.py` applies it after packing,
so a regenerated board reproduces it. `hardware/tools/review_placement.sh`
scores a placement. Against the packed grid this one cuts the signal
ratsnest from 2,465 to 911 mm and the power nets from 945 to 460 mm, with no
courtyard overlaps.

**J1** is the same 2 × 20 stacking header with a 13.5 mm body that HAT rev 2.1
uses, operator-sourced and fitted (do-not-populate at the fab, §13.5.6), on
B.Cu at the HAT's J1 coordinates (checked pad-for-pad when the board is
generated).

## P3. 12 V input, CAN pass-through and HAT out

**The HAT's input chain moves here**: Q1 (SUD50P06-15 reverse block), its
gate clamp (BZT52C15) and pull-down, D1 (SMBJ24A TVS, 38.9 V max clamp) and
47 µF/50 V bulk. §3.7.1 is the design record. Every capacitor on the 12 V side is
50 V because of D1's clamp; the switching FETs are 60 V for the same reason.

**Vehicle in: a pluggable terminal** (Phoenix MC 1,5/4-G-3,81, order number
1803293; plug MC 1,5/4-ST-3,81). The OBD harness is field wiring, 20 AWG
throughout: its wires are screwed into the plug off the stack and the plug
pushes in from the side, no crimping.

**20 AWG on the power pair** (operator, 2026-10-14). RSNSI caps the input at
4 A (load plus charger), and that peak lasts only while the bank recharges; the
worst steady load (Pi at 5 A plus the HAT) is ~2.9 A at 12 V. A 1 m pigtail
drops ~0.27 V at 4 A, ahead of the buck and far above the 8.95 V PFI
threshold. The plug stays MC 1,5 (8 A, 28–16 AWG): Phoenix's 2.5 mm
FK-MC 0,5 would save ~5 mm of edge but is rated 4 A, no margin over RSNSI, and
RS lists its 4-way plug as discontinued.

| Pin | Net | Wire |
|---|---|---|
| 1 | `+12V_RAW` (OBD 16) | 20 AWG |
| 2 | GND, chassis (OBD 4) | 20 AWG |
| 3 | `CANH` (OBD 6) | 20 AWG |
| 4 | `CANL` (OBD 14) | 20 AWG |

**Wire colors** (yellow and green are the SAE J1939 CAN pair; K-line's blue is the operator's choice, 2026-12-27):

| Wire | Color | OBD pin | *Vehicle in* | *HAT out* | HAT J2 (rev 2.1) |
|---|---|---|---|---|---|
| +12 V | Red | 16 | 1 | 1 | 1 |
| Ground | Black | 4 | 2 | 2 | 2 |
| CAN High | Yellow | 6 | 3 | 3 | 5 |
| CAN Low | Green | 14 | 4 | 6 | 6 |
| K-line | Blue | 7 | none | none | 7 |

K-line runs straight to the HAT. A bought OBD pigtail uses its vendor's own colors, so meter each wire to its
OBD pin before landing it.

**HAT out: Molex Micro-Fit 3.0, 2 × 3, right-angle (43045-0600)** (2026-10-13,
replacing a 5-way Phoenix MC). Every wire in the jumper is light-duty — 12 V at
≤ 0.5 A behind the polyfuse and CAN — so 20 AWG on
Micro-Fit's 18–24 AWG contacts is plenty. It is 14.2 mm along the edge against
21.6 mm, latches, and shares the cap-bank connector's family and crimp tool; a
2 × 3 plug cannot go into the bank's 2 × 5 header. The jumper is crimped at this
end and ferruled into the HAT's J2 at the other. Molex numbering, 1–3 on one
row and 4–6 on the other:

| Pin | Net | Pin | Net |
|---|---|---|---|
| 1 | `+12V_HAT` | 4 | Unused (GNSS backup removed 2026-10-18) |
| 2 | GND | 5 | GND |
| 3 | `CANH` | 6 | `CANL` |

CANH and CANL share a column, so the pair runs side by side; 12 V sits beside a
ground.

**The harness lands once.** 12 V, ground and the CAN pair land on *Vehicle in*;
a short jumper (20 AWG) carries them from *HAT out* to the HAT's J2. The K-line, sensor
wires and everything else still go straight to the HAT. CAN passes through PWR
so the wake transceiver (§P7) sees it without a splice; NUP2105L clamps the pair.

**`+12V_HAT` comes off the backed-up bus through a 0.5 A polyfuse**
(2026-10-13): F1, a Bourns MF-MSMF050/40X-2 (1.0 A trip, 40 V, 1812) since
2026-10-20, the only 1812 part with a 0.5 A hold that is both rated ≥ 40 V and
≤ 1.75 mm tall. Its 40 V is 1.1 V above D1's 38.9 V clamp, which matters only if
it is tripped during a load dump. The 2026-10-13 first pass switched it with a TPS1HB35 smart
switch (11 parts); the trim replaced that with one PTC. It is fed from
`+12V_BUS`, not the raw input, on purpose: the HAT's *logic* already rides
through a crank (it runs on the Pi's rails), but its 12 V front ends — the
K-line transceiver, the K-line pull-up and U9's TMAP supply — sag with the
input, and rev 2.1 only *tolerates* that (ratiometric `5V_SENS`, §13.5.3), it
doesn't keep the readings valid. With the LTC3350 holding the bus ≥ 9 V, MAP
and K-line stay in spec through the crank itself, which is the event §13.3.3(b)
wants. Parked, the HAT's 12 V loads draw ~0.1 mA (mostly its `V12_SENSE`
divider).

**Consequence for software:** the HAT's `V12_SENSE` now reads the bus, not the
battery — identical in normal running, but it stops following the battery below
~9 V. PWR measures the battery directly (`VIN_SENSE` and the LTC3350's
`meas_vin`); `vehicle_state`'s supply-voltage input should come from PWR's
telemetry once PWR is fitted (§P9).

**No barrel jack.** A bench cable with a barrel plug on one end and ferrules
into *Vehicle in* does the same job with no circuitry.

**Ground enters once**, at *Vehicle in*, and reaches the HAT through the jumper
and the header.

## P4. Hold-up — LTC3350 and the cap bank on a lead

**What it must cover:**

1. **The crank dip.** OBD pin 16 sags during cranking. Size from measurement 16
   (§13.1), not from folklore. **Full Pi load must be carried through it**: that
   is what sets the controller choice below.
2. **Unplugged with the Pi running.** A clean shutdown, including the NVMe
   drive flushing its write cache (most consumer NVMe drives have no power-loss
   protection). Budget **≥ 15 s at ≤ 10 W** until measured (§P10).

**Store energy on the 12 V side.** 4 cells in series at 2.5 V (10 V): 4 × 25 F
gives ~234 J ideal, ~200 J delivered, ~25 s at 8 W. Run cells at 2.5 V, not
2.7 V, and pick 85 °C parts: life roughly halves per 10 °C and per 0.1 V.

**Controller: ADI LTC3350** (AEC-Q100). VIN → input ideal-diode FET →
`+12V_BUS` (the system bus every hold-up load hangs off) ↔ bidirectional
synchronous converter ↔ the stack; an output ideal-diode FET connects the stack
straight to the bus whenever the stack is higher. First-pass values (datasheet
Application Circuit 2, 11–20 V in / 10 V backup):

| Item | Value | Why |
|---|---|---|
| FETs (input, output, top, bottom) | 4 × onsemi NTTFS5C673NLTAG, 60 V, 13.3 mΩ max at 4.5 V, 4.5 nC, logic-level | D1's 38.9 V clamp; every gate is driven to 5 V; the LTC3350 dissipates the switches' gate charge |
| Input current limit (RSNSI) | 8 mΩ → 4 A, load + charger | the charger yields to the load |
| Charge / backup current (RSNSC) | 8 mΩ → 4 A (peak 7.25 A) | backup power from a low stack; ESR readout scales with it |
| Stack voltage (CAPFB) | 732k/100k → 9.98 V at full-scale DAC | 4 × 2.5 V; the DAC lowers it in firmware (e.g. when hot) |
| Backup bus (OUTFB) | 649k/100k → 9.0 V, 120 pF lead | the buck and the HAT's 12 V loads stay in regulation |
| Power-fail (PFI) | 665k/100k → 8.95 V falling | PFO goes to the **MCU**, not the Pi (§P7) |
| Switching frequency (RT) | 71.5k → 748 kHz | |
| Inductor | 4.7 µH Würth 744393465047, Isat 14.4 A (needs > 7.2 A) | L = VIN(max)/(ICHG·fSW); same part as the buck's (§P5) |
| Bootstrap diode | 1N4148W, not Schottky | datasheet: BST–SW pumps past 5.5 V with a Schottky beside the output ideal diode |
| Capacitance test (RTST) | 121 Ω; `ctl_cap_scale = 1` | ≈ 2 mF per LSB on a 6.25 F stack |
| Cell ballast | 5 × 2.7 Ω 2512 | 500 mA shunt at VSHUNT 2.7 V; ~0.5 W each while shunting |
| Thermistor | 10 kΩ 0.1 % from INTVCC to GPI; NTC on the bank | the LTC3350 reads it (`meas_gpi`) and can alarm on it |

**Always on, always topped up.** With VIN straight from the protected input the
LTC3350 is never off; that is the 4 mA (§P1). It also answers the old
gate-versus-latency question: the bank is charged at every key-on, so the
supervisor need not hold the Pi off waiting for a recharge.

**The bank is a separate board on a lead.** Four 25 F cells, the NTC and a
connector; no active parts. It lets the caps sit somewhere cooler than between
two boards over a Pi, and placed where the enclosure wants them.

- **KiCad project: [`hardware/canary-capbank-rev1.0/`](../hardware/canary-capbank-rev1.0/)**
  (2026-10-20). Its README has the part choices, layout and assembly. Cells:
  Eaton TVA1625-3R0256-R, 3.0 V rated, laid flat. Every 2.7 V cell is derated
  to 2.3 V at 85 °C; this one holds 2.5 V there, is AEC-Q200, and is rated
  4.2 A continuous. The lead's pin map lives in `hardware/tools/capbank_lead.py`,
  which both boards' generators read. `hardware/tools/check_capbank_lead.py`
  checks both KiCad schematics against it.

- **Connector: Molex Micro-Fit 3.0, 2 × 5, right-angle, keyed and
  latching.** Ten pins, not the seven first planned, because the stack's top
  and bottom get **Kelvin sense wires**: otherwise the cell-4 and cell-1
  measurements include the drop along the power wires at 4 A. **Gold:
  43045-1002** on both boards, the same footprint as the tin 43045-1000. The
  lead uses 172952-1001 housings with TPA and 43030-0009 gold crimps
  (2026-10-20). The tin header was out of stock at DigiKey that day, and gold also resists fretting under vibration. Gold never mates
  tin, so `check_capbank_lead.py` checks both ends' part numbers too.

  Molex numbering: pins 1–5 on one row, 6–10 on the other.

  | Pin | Net | Pin | Net |
  |---|---|---|---|
  | 1 | Stack + (power) | 2 | Stack + (power) |
  | 3 | Stack − (power) | 4 | Stack − (power) |
  | 5 | Stack + sense | 6 | Stack − sense |
  | 7 | Tap 3 | 8 | Tap 2 |
  | 9 | Tap 1 | 10 | NTC (to stack − on the bank) |

- **Lead length ≤ ~30 cm**; record its resistance at bring-up so the ESR
  readout can subtract it.
- **Discharging the bank is firmware, not a circuit** (2026-10-13 trim: the
  FET-and-resistor discharge bank went). Lowering `vshunt` makes each cell's
  shunt bleed ~0.5 A through its ballast resistor (datasheet: the shunt setting
  "may also be used to discharge the capacitors"). It needs the LTC3350
  powered, which it always is while the rig is plugged in. **Rule: discharge
  before unplugging the bank** — 6 F at 10 V into a screwdriver is a welding
  event. The bench button held, or an I²C command, starts it; the red LED shows
  the bank is live.
- **Tap ladder: the cell pins never float** (2026-10-20). Four 100 kΩ across
  the taps and 100 kΩ from CAPRTN to GND (R43–R47), every rung on the LTC side
  of the 2.7 Ω ballasts. A bridged rung then shorts its cell through two
  ballasts (0.46 A at 2.5 V, 0.58 W in each) rather than straight through the
  lead. With the bank unplugged every CAP pin sits at 0 V. The datasheet
  allows −0.3 to 5.5 V between neighbouring CAP pins and has unused ones tied,
  never floating. With the bank in, the ladder draws 25 µA from every cell
  alike, so it does not unbalance them.
  **Plugging in a charged bank needs PWR powered, or the bank discharged
  first:** the Micro-Fit has no mating order, and into an unpowered PWR the
  half-mated states reach −3.75 V between CAP pins (100 kΩ-limited).
- **Bank unplugged, the rig still runs, without hold-up.** The input ideal
  diode feeds the bus from VIN whatever the stack does, so the buck, *HAT out*
  and the supervisor keep running, and the charger holds the empty board-side
  VCAP node at ~10 V. There is nothing to boost from: an unplug is an instant
  power loss with no shutdown window. In a crank the PFI comparator turns the
  input FET off and the bus is fed through its body diode, ~0.8 V lower, so
  the Pi rides dips to about 6.5 V input and browns out below that. The
  supervisor flags it (§P7, *No bank*).

**Alternative considered: LTC4041** (2026-10-13). A 2.5 A supercap backup
manager for 2.9–5.5 V rails: it would sit between the 5 V buck and the Pi with
1–2 cells (≤ 5.4 V).

| | LTC3350 (chosen) | LTC4041 |
|---|---|---|
| Rail | 12 V input, 4.5–35 V | 5 V rail, 2.9–5.5 V (abs max 6 V) |
| Cells | 4 in series, 10 V | 2 in series, ≤ 5.4 V |
| Through a crank | bus held ≥ 9 V, the buck delivers its full 6 A | **2.5 A rated backup** at 5 V — below a Pi 5 + NVMe peak |
| HAT's 12 V in a crank | held (polyfuse from the bus) | not held |
| Parked | 4 mA, no shutdown | 5.5 µA shutdown, ≤ 1 µA from the caps |
| Telemetry | I²C: per-cell voltages, currents, VIN/VOUT, NTC, capacitance and ESR, alarms | status pins + analog input-current output; no I²C, no capacitance/ESR |
| Qualification | AEC-Q100 | not claimed |
| Parts on PWR | ~42 incl. 4 FETs | ~15–18 (internal switches, 1 FET) |

Energy per cell is the same either way, so the same backup time needs about
the same cell volume. **Revisit only if** the INA226 shows the Pi's 5 V current
during cranking stays well under 2.5 A on real drives (§P10): then the LTC4041
saves ~25 parts and the 4 mA.

## P5. 5 V to the Pi — LM61460 through the header

**Buck: TI LM61460AASQRJRRQ1** (36 V, 6 A, auto mode, spread spectrum), fed
from `+12V_BUS`. Datasheet Table 10-2, 400 kHz / 5 V row: 4.7 µH,
RFBT 100k / RFBB 24.3k → 5.115 V, CFF 22 pF + RFF 1k, RT 33.2k, CBOOT 100 nF with
RBOOT tied straight to CBOOT, 2 × 47 µF out, split 10 µF + 100 nF at each
VIN/PGND pair. Its enable is the Pi's power switch: a 100k/27k divider from the
bus (on above ~5.9 V) pulled down by a BSS138 the MCU drives — **MCU high = Pi
off**, so a supervisor in reset, in its bootloader or hung leaves the Pi powered.

**Inductor: Würth 744393465047** (WE-XHMI Performance 6060: 4.7 µH, 14.4 A
saturation at a 30 % drop, 10.1 mΩ max, AEC-Q200, 6.6 × 6.4 × 6.1 mm), the same
part as L1's (§P4). The table names Coilcraft's XAL7070-472, which DigiKey does
not stock (2026-10-20). The datasheet asks for a saturation current at least the
high-side switch's current limit, IL-HS, 11.5 A max (SNVSB70F §10.2.2.3), so that a
shorted output cannot saturate the inductor.

**Delivery: header pins 2 and 4** (decided 2026-10-13). The Raspberry Pi HAT+
spec defines this as a Power HAT+, requires ≥ 3 A at 5.1 V and recommends 5 A;
shipping Pi 5 PoE HATs deliver 4.5 A this way. With PWR directly on the Pi the
current crosses one connector and no HAT copper.

Between the buck and the header:

- **5 mΩ shunt + INA226** (private I²C, 0x40; the industrial INA226AIDGSR, §P10 #10): the Pi's 5 V current and the
  voltage at the header — the number that diagnoses undervoltage with NVMe and
  USB loads, and the measurement that decides the LTC4041 question (§P4). Put it
  in power-down while parked.
- **LM74700-Q1 + NTTFS5C673NLTAG ideal diode.** A Power HAT+ "must only source
  current and tolerate accidental use while connected to USB-C power": the Pi's
  own USB-C is the bench fallback, and this keeps it from pushing into the buck.

About 65 mV is lost at 5 A: 25 mV across R28 (5 mΩ) and 40 mV across the ideal
diode (8 mΩ typical; the LM74700 drives its gate 8 V or more above the source).
The 5.115 V setpoint covers that against the Pi's 4.63 V undervoltage threshold.

**No ID EEPROM.** The Power HAT+ classes (EEPROM 0x52/0x53) must not connect to
GPIOs 2–27, and PWR uses I²C1 and three GPIOs; the Standard class (0x50) belongs
to the HAT. Set `usb_max_current_enable=1` (or `PSU_MAX_CURRENT=5000`) in config
instead (§P9).

## P6. Connections

**To the Pi, directly on its header:**

| Net | Pin | Direction | Purpose |
|---|---|---|---|
| `+5V` | 2, 4 | PWR → Pi | Pi and HAT 5 V, through the ideal diode |
| GND | 6, 9, 14, 20, 25, 30, 34, 39 | | |
| I²C1 SDA/SCL | 3, 5 (GPIO2/3) | Pi master, PWR target | through a **TCA9511A** powered from the Pi's 3V3 |
| `~PWR_FAIL` | 31 (GPIO6) | PWR → Pi | **HIGH = power OK**, the X1202's polarity, so existing software keeps its pin. MCU open-drain, 10k pull-up to the Pi's 3V3 |
| `PI_BOOT0` | 13 (GPIO27) | Pi → PWR | Holds the MCU's BOOT0 high for a reflash (10k pull-down on PWR) |
| `PI_NRST` | 18 (GPIO24) | Pi → PWR | Resets the MCU, through a BSS138: a resistor would let an unpowered Pi pin clamp NRST and hold the supervisor in reset |
| Pi 3V3 sense | 1, 17 | Pi → PWR | Halt detection: on a Pi 5, halt = 3V3 down. 10k series into the MCU |

GPIO24 is free on rev 2.1 (its K-line pull-up moved to GPIO21, §13.5.13);
GPIO27 is free on rev 2.1. Every other header pin passes through to the HAT
untouched.

**Crossings.** This board is always-on and the Pi is not, so every net into
the Pi's domain has a safe state with the Pi dark: the I²C buffer has
powered-off high-impedance I/O and its card-side pull-ups go to the **Pi's**
3V3, so the always-on side can never pull up, drive or hang I²C1 (which also
carries the HAT's IMU); `~PWR_FAIL`'s pull-up is on the Pi's rail too; BOOT0
idles low; NRST is behind a FET.

**MCU private I²C** (4.7k pull-ups to the always-on 3.3 V): LTC3350 (0x09),
INA226 (0x40). The Pi sees one target, the supervisor; the system bootloader
answers at 0x56 on the same pins (§P7).

**Edge connectors:** *Vehicle in* (Phoenix MC), *HAT out* (Micro-Fit 2 × 3)
(§P3), cap bank (Micro-Fit 2 × 5, §P4), SWD (Cortex 10-pin, right-angle, bench
only). All four are through-hole and, like J1, do-not-populate at the fab: the
operator fits them after the SMD assembly (2026-10-20).

**Rule: no 3.3 V or 5 V logic rail goes to the HAT except through the Pi.** The
HAT's logic stays on the Pi's 3V3 so it powers up and down with the Pi (§3.7.5).

## P7. Supervisor

**MCU: STM32G031K8T6** (Cortex-M0+, 64 KB, LQFP-32) on an always-on 3.3 V
rail: a TPS7A1633-Q1 (60 V, ~5 µA Iq) fed by two BAT46WS-AQ diodes from the
protected input and from `+12V_BUS`, so it stays up through hold-up after the
input is lost. 100 V diodes because one leg can sit at 0 V while the other sees
the 38.9 V clamp.

| Function | Pin | Notes |
|---|---|---|
| Pi-facing I²C (also bootloader I²C1) | PB6 SCL, PB7 SDA | AN2606 Table 105: STM32G03x bootloader I²C1 = PB6/PB7, target 0x56 |
| Private I²C | PA11 SCL, PA12 SDA | I2C2 |
| SWD / BOOT0 | PA13 SWDIO, PA14 SWCLK = BOOT0 | |
| Reset | PF2-NRST | 100 nF; also from the Pi via FET, and on the SWD header |
| Battery voltage | PA0 (ADC) | 1M/150k divider from the protected input, ~10 µA |
| Pi 3V3 sense | PA4 | |
| Pi's 5 V off | PB0 | to the buck's enable FET |
| `~PWR_FAIL` | PA8 | open-drain |
| LTC3350 PFO / SMBALERT | PB8 / PB9 | internal pull-ups |
| Buck PGOOD | PC14 | internal pull-up — **drop it while parked**: PGOOD sits low with the buck off |
| CAN wake: RXD / EN / nSTB / nFAULT | PB4 / PA15 / PB3 / PB5 | RXD with internal pull-up |
| Button, LEDs | PA5 / PA6 green, PA7 red | button with internal pull-up |
| Spare | PA1–PA3, PB1, PB2, PC6, PC15 | freed by the trim |

**Field reflash from the Pi.** The Pi holds GPIO27 (BOOT0) high and pulses
GPIO24 (NRST); the MCU starts its system bootloader as an I²C target on I²C1 at
0x56 (AN2606); the Pi writes the image (AN4221 protocol) and releases both.
Bring-up sets the option bytes once: `nBOOT_SEL = 0` (honour the BOOT0 pin —
AN2606 "Pattern 11") and the hardware IWDG on (the bootloader refreshes it).
No SWD session is needed: a blank chip starts its bootloader anyway, and a RAM
helper loaded through it clears nBOOT_SEL
(`hardware/canary-pwr-firmware/`, `pwr_tool.py boot-sel`; first board done
2026-11-20, IWDG still owed). During a reflash the 5 V stays on by the
default-on rule, so the Pi cannot cut its own power by updating the supervisor.

**Wake.** A **TCAN1043H-Q1** on the CAN pass-through, TXD tied to VIO so it is
**physically incapable of transmitting** (§13.3.5's receive-only rule, enforced
by wiring). Its VCC comes from the buck, so while parked it sits in sleep; a
bus wake-up pattern pulls RXD low (datasheet 8.4.6.1), which wakes the MCU.
Also: VIN rising past ~13.2 V (alternator), and the bench button. Its local
WAKE input (pin 9) is unused and tied straight to GND (datasheet 8.4.6.2);
the 10k pull-down R29 was retired on 2026-10-20 to free the routing round it.
A wired wake (an ignition line, say) would need that trace cut and a series
resistor added.

**Implemented in firmware 0.2** (`src/supervisor.c`, 2026-12-25), tested in
simulation and not yet run on the board
([bench test](../hardware/canary-pwr-firmware/BENCH-TEST-0.2.md)). It departs from the
outline below in four ways:

- **A Pi 3V3 drop is not the halt signal by itself.** A Pi 5 keeps its 3.3 V up
  in halt unless `POWER_OFF_ON_HALT=1`. The Pi announces the last step of a
  shutdown (`systemd/canary-pwr-shutdown.py`); the board then cuts the 5 V when the
  3.3 V drops, the current falls below 350 mA for 3 s, or 30 s pass. A 3.3 V drop
  nobody announced must last 5 s, longer than a reboot's gap.
- **HOLDUP ends in HOLDOFF, not PARKED**, and a sixth state, CYCLE, holds the 5 V
  off for at least 3 s when the Pi must restart.
- **A CAN wake needs 3 s of traffic, and the bus must first be quiet for 60 s.**
  From 193 recorded Xterra key-offs: modules come back in bursts of mostly 0–2 s
  or 5–6 s, nearly all within a minute of the traffic before.
- **The low-battery refusal covers CAN wakes only.** An alternator at 13.2 V and
  SW1 still switch the Pi on.

**States:**

```
 PARKED ──wake──► RUN ──Pi 3V3 drops──► OFF_HOLDOFF ──bus quiet──► PARKED
                   │
                   └──PFO──► DIP? ──input back within the window──► RUN
                               └──input still gone──► HOLDUP ──Pi halted / bank empty──► PARKED
```

- **PARKED.** Buck off, Pi off; the LTC3350 keeps the bank topped up (4 mA);
  the HAT's 12 V loads idle (~0.1 mA); the transceiver sleeps.
- **RUN.** The Pi decides when to shut down (sustained `engine_off` in
  `vehicle_state`, or an I²C sleep command). When Pi 3V3 drops, the supervisor
  cuts the buck — required, not a nicety, at 80 mA halted.
- **DIP vs HOLDUP.** The LTC3350's PFO comes to the MCU, not the Pi: a crank
  drops VIN below the 8.95 V PFI threshold for a second or two and the bank
  carries the bus through it, invisibly. The MCU asserts `~PWR_FAIL` only when
  the input stays gone past a window, or VIN reads like an unplug (near 0 V).
  The Pi then shuts down at once.
- **Crank summary** (2026-10-14). For every dip judged to be a crank, record
  the resting VIN just before it, the plateau minimum, the duration and the
  recovery time from `VIN_SENSE`. This board is the only one that sees the
  battery below ~9 V: the HAT's `V12_SENSE` is on the held bus (§P3). This is
  the battery-health trend from HAT §13.3.3(b). `VIN_SENSE` is ~12 Hz wide
  (1 MΩ ∥ 150 kΩ into C3, 100 nF), enough for the plateau but not the first
  inrush spike. Keep it a summary, or at most a ~100 Hz waveform (~400 B per
  crank): no DMA buffers and no timebase work on the supervisor.
- **OFF_HOLDOFF.** After key-off the bus stays busy while modules wind down;
  re-arm wake only after it has been quiet for a window set from observation.
- **Watchdog.** Heartbeat over I²C; on timeout, power-cycle the Pi.
- **Low-battery refusal.** Do not power the Pi from a resting VIN below
  ~11.8 V. A no-start is the one failure this rig could inflict on the truck.
  A Pi that is already running stays up to 11.4 V (`PWR_LOW_BATTERY_VOLTS`,
  2026-12-29): key on and engine off is a loaded reading, not a resting one.
- **No bank** (a flag, not a state; §P4). The NTC comes through the cap-bank
  lead, so an unplugged bank reads as an open thermistor: GPI pulled to the bias
  rail, colder than anything real. Two checks confirm it: a capacitance test
  near 0 F (an open NTC with real capacitance is a broken NTC), and four 0 V
  cells under a ~10 V `meas_vcap` (the tap ladder). With it set, report it, skip
  capacitance/ESR runs and the discharge command, and don't take a Pi 3V3 drop
  while VIN is low for a halt. A crank browns the Pi out with no bank. Power it
  back up when VIN recovers, rather than leaving it dark for the drive.
- **Default-on.** In reset, in the bootloader or hung, the MCU's pins float and
  the pull-downs leave the buck enabled: a dead supervisor degrades to an
  always-on Pi, never a dark rig.

**Telemetry.** VIN, bus and stack voltages, per-cell voltages, charge/input
current, measured capacitance and ESR, bank temperature (LTC3350); Pi 5 V
voltage and current (INA226); state, last wake source, last shutdown cause,
firmware version, parked battery-voltage history, crank summaries. The Pi ingests the parked
history at each boot.

## P8. Running with HAT rev 2.1

- **12 V and CAN.** The OBD harness's 12 V, ground and CAN pair land on PWR's
  *Vehicle in*; the 20 AWG jumper from *HAT out* (Micro-Fit pins 1, 2, 3, 6) lands
  on rev 2.1's J2: `+12V_HAT` → pin 1 (`+12V_RAW`), GND → pin 2, CANH/CANL →
  the HAT's CAN pair. The HAT's own
  Q1/D1 stay in circuit behind PWR's. J2 pins 3–4 (the old X1202 feed) go
  unused.
- **Header.** The HAT's J1 plugs onto PWR's stacking header; nothing on the
  HAT's header changes.
- **GNSS backup.** The HAT retains its own BT1. PWR supplies no GNSS backup
  rail (decided 2026-10-18); R2 and the J3 pin-4 connection are removed.
- **Rev 2.0 is not supported** (operator, 2026-10-13): it uses GPIO24 for its
  K-line pull-up, which PWR now uses for the MCU reset.

### Running with HAT rev 3.0

**Required (operator, 2026-10-15).** HAT §13.3.14 holds the check and the
rules. In short:
- The rev 3.0 header map uses none of this board's signal pins (1/17, 3/5, 13,
  18, 31).
- The HAT leaves GPIO2/3, 6, 24 and 27 unconnected, with no I²C1 pull-ups.
- HAT out pin 4 is unused (decided 2026-10-18). The HAT must provide its own
  GNSS retention supply; PWR no longer exports `V_BCKP_AON`.
- The HAT keeps rev 2.1's outline, holes and J1 position, holds its B.Cu parts
  to ≤ 2 mm, and keeps B.Cu clear above this board's far-edge connectors until
  §P10 item 8 is measured.
- Keep the HAT's IMU, ADC and crystal off the area above the 5 V buck.

Nothing on this board changes for rev 3.0.

## P9. Software implied

- **Done in software 2026-12-25, not yet run against the board:** the next two
  items and the ingest. `scripts/pwr_supervisor.py` (started by
  `ups_shutdown_watch.py` when no X1202 answers) powers off on `~PWR_FAIL` or a low
  battery, sends heartbeats and publishes the registers;
  `src/collection/pwr_board_collector.py` records `sensor:PWR_*`; idle shutdown asks
  the watcher for the power-off, since the daemon's user may not do it. Both idle
  shutdown and the heartbeat watchdog ship off.
- **Replace `scripts/ups_shutdown_watch.py`'s logic.** `~PWR_FAIL` (GPIO6, HIGH =
  OK) is now unambiguous — the supervisor already filtered out crank dips — so
  the watcher becomes: on LOW, shut down now. `src/daemon/ups.py`'s `input_lost`
  heartbeat field maps onto it directly.
- **Key-off shutdown**: escalate sustained `engine_off` in `vehicle_state` to a
  poweroff (§3.7.6, §11).
- **Battery voltage source.** With PWR fitted the HAT's `V12_SENSE` reads the
  backed-up bus (§P3); `vehicle_state`'s `supply_voltage` should come from PWR's
  telemetry.
- **Ingest** the supervisor's telemetry and parked history: a small I²C reader
  feeding a status field and channels.
- **LTC3350 setup** (through the supervisor): `vshunt` below 2.7 V for margin,
  `vcapfb_dac` (lower when hot), `ctl_cap_scale = 1`, periodic capacitance/ESR
  runs, alarm thresholds; the bank-discharge command (§P4).
- **Reflash tool**: drives GPIO27/GPIO24, talks the STM32 I²C bootloader
  protocol (AN4221), verifies, releases. Refuses while a capture is recording,
  like `scripts/restart_canary.sh`. **Done (2026-11-20):**
  `hardware/canary-pwr-firmware/pwr_tool.py`, with stm32flash speaking AN4221,
  and bring-up firmware that reports but switches nothing (its README).
- **Pi config**: `usb_max_current_enable=1` (or `PSU_MAX_CURRENT=5000`) — no
  EEPROM sets it (§P5); `BOOT_ORDER=0xf416` once the NVMe base is fitted;
  `PCIE_PROBE=1` and `dtparam=pciex1` if the NVMe base has no HAT+ EEPROM.

## P10. Open items and measurements

| # | What | Decides |
|---|---|---|
| 1 | Fan-inlet position on the Pi 5 (centre and diameter relative to a mounting hole). **Closed 2026-10-21 (operator): the assumed position is accepted, unmeasured.** Bottom-side parts sit 0.15–0.25 mm outside the keep-out on three sides (U6 and D5 west, R37 north, C42 and C43 south), so an inlet off the assumed spot would put their edges over it. Every part clears a circle of 13.2 mm radius about the assumed centre, which is 12.0 mm from MH2 toward the SD-card end and 18.5 mm from it away from the header | The B.Cu keep-out (§P2) |
| 2 | Crank dip profile at OBD pin 16 (§13.1 measurement 16) | Bank size; whether 8.95 V PFI is right |
| 3 | Shutdown time and peak power on NVMe, `~PWR_FAIL` to Pi 3V3 down | The ≥ 15 s / ≤ 10 W budget |
| 4 | Pi 5 V current through cranks on real drives (INA226) | Whether the LTC4041 would do (§P4) |
| 5 | Pi 5 3V3 rise after 5 V is applied (§13.1 measurement 15) | 3V3 sense as the halt signal; the rev 3.0 split |
| 6 | Bus-quiet time after key-off on the Xterra. **Measured 2026-12-25** from 193 sessions: 60 s, and a wake needs 3 s of traffic (§P7) | OFF_HOLDOFF window |
| 7 | Crank-dip window: longest dip the bank should ride before `~PWR_FAIL`. Firmware 0.2 uses 5 s, chosen from the bank's budget (25 s, less 15 s to shut down), not measured | DIP vs HOLDUP timing |
| 8 | Right-angle connector heights (Phoenix MC 1,5 G, Micro-Fit 43045 2 × 3 and 2 × 5, SWD) against the ~13 mm gap under the HAT. **Checked 2026-10-21** against HAT rev 2.1's board, which shares PWR's coordinates, with each part's 3D model: everything clears. The tightest is J3 (Micro-Fit 2 × 3, 9.4 mm in the estimated `gen_3dmodels.py` STEP) under the through-hole tails of the HAT's J2 terminal block (2.9 mm), at 0.7 mm; next is PWR J2, at 2.55 mm. J5's stand-in 1.27 mm header (3.4 mm) is under nothing on the HAT | Edge placement |
| 9 | Side-view LED and side-actuated button orientation on the footprints. **Checked 2026-10-21:** D7's and D8's lenses and SW1's actuator face their board edges, about 0.25 mm inside them | They face the edge |
| 10 | Part choices still open: the right-angle SWD header. The polyfuse is the Bourns MF-MSMF050/40X-2 on Bourns' land (2026-10-20, §P3). The 25 F cells are Eaton TVA1625-3R0256-R (2026-10-20, the cap bank's README); it and every cap-bank and lead part are in stock at DigiKey (operator, 2026-10-20), as is the HAT-out 43045-0600. So are MF-MSMF050/40X-2, RC0402FR-07100KL, EEE-FK1H470XP, SUD50P06-15-GE3, BZT52C15-7-F, 1N4148W-7-F, TPS7A1633QDGNRQ1 and the 744393465047 inductor (operator, 2026-10-20). On 2026-10-21 the operator found LM61460AASQRJRRQ1, RT0603BRD0710KL, LTC3350EUHF#PBF, STM32G031K8T6, the APA1606 LEDs and EVQ-P7A01P in stock, and six parts at zero. All six were replaced the same day by parts in stock on the same footprints ("Changes after routing"): BAT46WS-AQ for BAT46WJ,115 (D5, D6), INA226AIDGSR for INA226AQDGSRQ1 (U3), LM74700QDBVTQ1 for LM74700QDBVRQ1 (U4), TCAN1043HDQ1 for TCAN1043DRQ1 (U7), TCA9511ADGKR for TCA4307DGKR (U8) and onsemi NTTFS5C673NLTAG for CSD18543Q3A (Q2–Q5, Q7). For the FETs, CSD18543Q3AT and BSZ099N06LS5ATMA1 were also at zero; NTTFS5C673NLTAG and DMT6007LFG-7 were in stock. BSS138, NUP2105LT1G and SMBJ24A are in stock too (operator, 2026-10-21), which covers every BOM line but the passives. **The passives are assumed in stock, not checked** (operator, 2026-10-21): those not named above are Yageo, Samsung, Murata and Vishay high-volume lines | BOM |
| 11 | The cap-bank lead's resistance at bring-up | Calibrates the ESR readout |
| 12 | The Vehicle-in plug's order number (KiCad's footprint confirms 1803293 for the header) and the HAT-out Micro-Fit's housing and crimps (43025-0600, 43030). The cap-bank lead's are settled in `hardware/tools/capbank_lead.py` | BOM |
| 13 | Copper weight: TI recommends 2 oz outer layers for the LM61460. **Settled 2026-10-18 (operator): the outer layers stay 1 oz.** Every current path is a wide pour sized for 1 oz, and 0.15 mm signal clearance costs nothing extra at that weight | Fab order |
| 14 | Alternator ripple at `+12V_HAT` against `VIN_SENSE`'s input, engine running | Whether the HAT coprocessor can measure ripple from `V12_SENSE` through the hold-up path (HAT §13.3.3b) |
| 15 | Routing. **Done 2026-10-15** (`gen/copper.py`, §P2 Power copper): every current path as a pour; +12V_BUS pours stitched to the In2 island; 5 V into J1 pins 2/4 through an In2 +5V_PI island; Kelvin pairs to RSNSI, RSNSC and R28; TG/BG through via pairs; U1's top-row escapes; the starved-thermal GND pads (the outer GND pours now join SMD pads solidly). The committed board is that copper with the signals still unrouted: DRC shows only the unrouted connections (153 then, 149 after the 2026-10-18 placement edits, 133 since the routing aids below), with parity clean and no vias in pads. **Left:** the signals and the power nets' low-current taps. The best autoroute reproduces exactly (Freerouting 46bf9e2ef is deterministic): `autoroute.sh` with `-mp 1 --router.scoring.start_ripup_costs=1500 --router.min_trace_width_um=150`, taps at 0.3 mm, then a second run on its result with `dsn_export.py --fix-existing` (add-only, 2 passes). That reports 36 connections left, with no vias in pads, but the result is not valid: it routes CAN_WAKE across In1 and has one clearance error (PWR_FAIL 0.22 mm from a router-placed +12V_BUS via), and without the In1 track it leaves 37 (2026-10-16). Both routers put signals on In1 although the DSN declares it a power layer: their maze search skips an inactive layer only when it is a signal layer (freerouting-rs Q01.7). Freerouting 7f56b062d fixes that bug. With it, the same two runs leave 45 and then 37 connections, with no errors besides 4 starved thermals, no vias in pads and no inner-layer tracks. Two add-only runs on 2026-10-17 wrote byte-identical sessions; the first add-only run, on 2026-10-16, gave 40, and its inputs are gone. The fix still lets an In2 plane net leave its island: +5V_PI tracks crossed the +12V_BUS pour, and `inner_tracks.py` refuses them. Two placement moves made no difference (2026-10-17, same flow): reordering the balancer column so CAPRTN, CAP2 and CAP3 sit nearest U1 gave 41 then 38, and moving U7 above U1 gave 55 then 50. The R15 Kelvin pair on B.Cu runs down x 124.0/124.6 and turns west at y 85.0 and 89.4, so it splits the balancer column and closes R19's CAP3 pad in, with L1, R15 and J3 above it on F.Cu. Rerouting it round the bottom of the column, with VCAP hopping over ICAP on F.Cu, routed clean but no better: 47 then 40, reverted 2026-10-17. All four CAP nets still failed, now at U1's end. The bottleneck is U1's west pins (CAPRTN, CAP1-CAP4 at x 124.55): C6's pad lines up with CAP3 and CAP4, so they cannot leave west on F.Cu, and the rows above leave only the gap over C6 and C7. Laying C6 and C7 on their sides below the CAP rows (C6 at (119.1, 74.7) rot 0, C7 at (122.2, 74.7) rot 180) fixed that locally: CAP3, CAP4 and CFN connected and only CAP2 failed. Freerouting lost about a dozen unrelated connections elsewhere, though, and both positions tried gave 41 after add-only, so the placement stays as committed (2026-10-17). Hand-laid escapes for those pins remain untried. What is left: 6 GND pads cut off from the pour, short taps blocked by earlier routes, and long MCU signals (CAN, LEDs, BUTTON). Further Freerouting passes add nothing, and KiCadRoutingTools only gets further by putting vias in pads. **On hold (operator, 2026-10-15) for freerouting-rs**, the Rust port of Freerouting: this board is its test bed, so nobody finishes it by hand or with another router meanwhile. A route counts when, after `ses_import.py`, KiCad's DRC at the committed rules shows no errors besides the unconnected ones, `via_in_pad.py` and `inner_tracks.py` both report 0. Starved thermals are counted but do not disqualify a route. The number to beat is 33: freerouting-rs with its add-only completion sweep (`--router.autorouter.sweep=free --router.autorouter.sweep_passes=2`, one run, Q10) on the 9511d9a DSN, clean, with 9 starved thermals (2026-10-17). Every starved thermal so far is a GND through-hole connector pin that also joins the In1 plane, which is why they do not disqualify a route. The test that counts, though, is a default-options freerouting-rs plugin run inside KiCad, graded from the board it saves (operator, 2026-10-17). The command-line flow above shows what the router can do. On 2026-10-17 the plugin run (freerouting-rs 9c97117, `enhanced`) left 68 unconnected, with two GND vias 0.297 mm from the board edge and +5V_PI on In2 outside its island. Its export has none of `dsn_export.py`'s fixes, and the sweep is not in its default profile. freerouting-rs tracks bringing the plugin to 33 or better as K09.9. The first Rust run (freerouting-rs 4336133, 2026-10-16, one run, not add-only) leaves 46 with its In1 tracks removed. In2 is a mixed layer since 2026-10-18 (operator): signals may cross its GND, and track keep-outs hold its +12V_BUS and +5V_PI islands whole. On the f778dc14 placement, routed fresh through the plugin's export (freerouting-rs b93bcd0, the operator's options, one run each), In2 as a plane left 39; mixed with no keep-outs left 29 but cut the +12V_BUS island into 6 pieces and +5V_PI into 2; mixed with the keep-outs left 33 with both islands whole, whether the keep-outs also barred foreign vias or not (`--router.wire_keepout=traces_only`). In1 stays free of tracks, which `inner_tracks.py` now checks on plane-type layers only; DRC refuses a track in an island keep-out. **Routing aids (operator, 2026-10-18):** the hold now allows the hand copper of "Routing aids, 2026-10-18" below. Through the same plugin path (two rip-up costs each, 1500 and 1400), the board before them left 29 and 28; 0.15 mm signal clearance with the U1/U2 hand copper left 25 and 25; adding 37 GND vias beside the passives' GND pads left 19 and 19; U1's VCC2P5, VIN and CAP4 escapes by hand, with C6 turned, left 18 and 18 (the two rip-up costs gave identical sessions). All were clean, with both islands whole and no vias in pads. The last step connected every pin it laid, but the router lost OUTFET, VOUTSP, SMBALERT, PFI and CAP3 elsewhere round U1 instead. A via of its own for every GND pad that routes had cut off (four on the 18 run: U1's exposed pad, R8, U2 PGND and the INA226), with U2's bus tap moved off PGND, and OR_GATE and the LM74700 anode by hand, left 14 (one run): GND in one piece and both islands whole, but VCAP, GPI, CAP2, CAN_RXD and a +12V_PROT tap failed instead. Every run also leaves 6 to 11 dangling vias, DRC warnings that do not count; most sit mid-track with the same layer on both sides. The number to beat is 14. **Hand-routed since 2026-10-19 (operator): fully routed on 2026-10-20, 0 unconnected**, after retiring R29 and moving C7 ("Hand routing, 2026-10-19" below) | Layout |
| 16 | **U6's pin 2 was grounded, which the A part's datasheet forbids** (found in the BOM review, 2026-10-20). U6 was the TPS7A1633**A**QDGNRQ1. Its datasheet (TPS7A16A-Q1, SBVS342A) says of FB/DNC on the fixed-voltage parts: do not connect it, "not even to GND or IN". The schematic ties pin 2 to GND (#PWR068), and on B.Cu a three-segment stub runs from it to pin 4's track. The non-A TPS7A1633QDGNRQ1 allows GND or floating (SBVS188E, which also covers the HAT's U9). There were two fixes. One was to leave pin 2 open: a no-connect flag, and delete the stub, since pin 4 keeps its own track to C40. The other was to fit the non-A part. **Fixed 2026-10-20 (operator): U6 is the non-A TPS7A1633QDGNRQ1**, and the copper stays. Every pin the board leaves open or ties off is allowed by SBVS188E: DELAY, PG and NC open, EN on IN, FB/NC on GND. Its land pattern is TI's DGN0008C. SBVS188E also draws a DGN0008B outline, whose exposed pad (up to 1.88 × 1.98 mm) is larger than the 1.60 × 1.93 mm land, which is no concern at this LDO's few-mA load. U6's Note and FAB-NOTES bar the A variant | Fab order |
| 17 | **One unexplained supervisor reset**, 2026-12-26 at about 18:45:24 MST, some 15 s after an engine start. The reset flag is `pin` alone, so not a brown-out or a watchdog. The Pi stayed up, its 5 V held 5.06–5.07 V and the 12 V input 13.4–13.7 V. Nothing recorded was driving GPIO24, and the K-line reads that evening came three minutes later. The cost was the stored crank record; the Pi's own shutdown timer was unaffected | Whether `NRST` needs more than 100 nF against ignition noise. Look for `woken by reset` in `pwr_tool.py status` after more engine starts before changing anything |

## P11. Hardware project

`hardware/canary-pwr-rev1.0/` — KiCad 10, a root sheet and five sub-sheets
(Input, Holdup, Pi_Supply, Supervisor, Pi_Interface), **122 parts**, 4 layers
(the HAT rev 2.1 stackup and rules). State at 2026-10-13: ERC clean at every
severity; the exported netlist checked pin-for-pin against the design data
(the checker was shown to fail on a deliberately broken label); placement done
on both sides (functional placement 2026-10-15, §P2); power copper laid by
hand (2026-10-15), signals **unrouted**; DRC clean apart from the unrouted
connections (§P10 item 15).

**BOM** (2026-10-20). PCBWay's KiCad plugin builds the BOM from the footprints' fields. PCBWay
works from each line's Value and MPN and does not read the notes (operator, 2026-10-20), so those
two columns carry everything the assembler must get right:

- **A passive's Value states what a substitute must match.** For a capacitor that is voltage and
  dielectric (`100nF 50V X7R`). For a resistor it is tolerance (`10k 0.1%`), plus power on a 2512
  (`8mOhm 1% 1W`). Milliohms are spelled out because `8m` reads easily as 8 MΩ.
- **J1–J5, which the operator fits, are excluded from the BOM and the position files** on both the
  symbol and the footprint. The plugin then leaves them out, so PCBWay sees no line it could buy or
  place.

Every part also carries a Description, the Manufacturer, a Package, and a Note where one applies.
The Notes keep the reasons and the do-not-substitute warnings for whoever reads them.
`gen/verify_netlist.py` checks those fields, the DNP flags and the BOM and position exclusions
against `design.py`, as well as the pins. DRC's schematic parity checks the footprints against the
schematic. `BOM.csv` is the plugin's BOM, written by `hardware/tools/pcbway_bom.py`.
`FAB-NOTES.md` goes with the gerbers: double-sided SMD, J1–J5 not fitted, U5 supplied blank, the
parts that must not be substituted, and pin 1.

**Libraries** (`lib/`). Every vendor footprint was checked pad-by-pad against
its datasheet land pattern, and two of five were wrong:

| Part | Source | Result |
|---|---|---|
| LTC3350 | Ultra Librarian | Matches ADI's UHF land pattern (toe +0.1 mm, EP at max size). Pin-1 `*` drawn twice; deduplicated |
| LM61460 | SnapMagic, with STEP | Matches TI RJR0014A exactly, incl. the L-shaped corner pins. The Ultra Librarian version landed only the foot of those L pads and was discarded |
| TCA4307 | Ultra Librarian | Standard VSSOP-8. Pin-1 `*` drawn twice; deduplicated and moved beside pin 1 at 0.8 mm. U8 is the pin-compatible TCA9511A since 2026-10-21 |
| TPS7A1633A | Ultra Librarian (DGN0008C) | Exposed pad renumbered `EPAD` → `9` so it joins GND. Pin-1 `*` drawn twice, 0.6 mm outside the part, where it landed on the MCU's pin; deduplicated and moved beside pin 1 at 0.8 mm |
| TPS1HB35 (since trimmed) | — | Both UL versions wrong (stencil-sized EP; thermal vias off the EP net) |

The UL symbols' pin numbers match the datasheets; their electrical pin types
were corrected (UL marked the LM61460's ground pins as power outputs).

**`gen/`** generated the first pass: `design.py` is the netlist with every
value's rationale in each part's Note field; `gen_proj.py` writes the project and
schematic, including the net classes. Each class lists design nets, which are written as the exact
names KiCad gives them: a net on one sheet is `/<sheet>/<net>`. Generation refuses a name the design
lacks and a `+` rail with no class. Until 2026-10-15 the patterns were bare names, and KiCad anchors
patterns, so `VCAP`, `+12V_RAW` and `+5V_SHUNT` fell into the 0.2 mm default class. Nothing flagged
it, because DRC does not check a track against its class width. Since 2026-10-17 the class track widths are the routed taps' widths: 0.3 mm (GND 0.4), not 1.5 and 0.5 mm. Every current path is a hand-laid pour, and the wide classes reached KiCad's Specctra export, so the freerouting-rs plugin tried to land 1.5 mm tracks on 0.25 mm pins. A new current path must still be a pour, since DRC will not catch a thin one. `verify_netlist.py` checks KiCad's netlist against it, `gen_pcb.py`
builds the board on the HAT rev 2.1 template (run with KiCad's own Python) and
places it from `placement.py`, then labels it with `hardware/tools/silk_refs.py`
(0.8 mm designators, each clear of pads and silk; 20 small passives in the
densest rows have no room and keep only their fab-layer label). It then adds
the hand-laid power copper from `copper.py`.
`placement_review.json` configures `hardware/tools/review_placement.sh` for
this board. Since 2026-10-15 a
regenerated board matches the committed one footprint for footprint.
**Once the KiCad files are edited by hand they are the source of truth;
regenerating overwrites them.**

## Routing review changes, 2026-10-18

Removed R2 and the GNSS backup output; J3 pin 4 is unused. Removed C44, the
extra 100 nF capacitor on +5V_PI; C34/C35 remain at the header feed and C45
remains on the Pi-side I2C buffer's 3.3 V supply. Existing designators are
preserved, with R2 and C44 retired in the bootstrap generator.

Kept the existing component placement. Moved the LTC3350 BG via from
(128.75, 75.6) to (129.0, 75.5) mm and added a 0.2 mm F.Cu bootstrap
escape from U1 pin 26 to C14. KiCad 10.0.7 after refill: 41 -> 40
unconnected, eight starved thermals, 17 dangling vias, no other copper errors,
zero schematic-parity issues, zero vias in pads, zero inner-layer tracks.
The broader C6/C7 and C24/C23 placement trial with fanout disabled finished
at 43 unconnected and was rejected. Do not treat the smaller edit as a
validation of those moves or of disabling fanout by default.

## Routing aids, 2026-10-18

Operator-requested, to give the router room it could not make itself. Each was
measured as above (§P10 item 15).

- **Signal clearance 0.15 mm** for Default, CAN, GND and Power (`gen_proj.py`), on
  1 oz outer copper. Power_High and Switch_Node keep 0.25 mm, and zones 0.3 mm.
- **U1's INTVCC and bootstrap, by hand.** C10 (DRVCC 100 nF) moves to B.Cu under
  pins 28/29, which a via at (129.95, 75.6) joins to C9 and to an F.Cu run east to
  D4. D4 moves to (135.3, 76.4), so BST runs straight from C14 to D4 on F.Cu. The
  pin-30 Kelvin turns diagonally to clear the via.
- **U2's bootstrap, by hand** (LM61460 datasheet §12.1): C24 sits beside the CBOOT
  and RBOOT pins, and SW reaches it through the gap between VIN2 and RBOOT. C29 moves
  0.3 mm west to open that lane, and the +12V_BUS F.Cu pour steps round it.
- **37 GND vias**, one beside each passive's GND pad that the pours had cut off
  (`copper.py`). Each via is outside its own part's pads and 0.15 mm from every pad.

- **U1's VCC2P5 (pin 23) runs under the package.** Pin 23 has no way out between
  ICAP, SW and the TG via. The pin pitch is 0.5 mm, and the three vias there need two
  via rows. So a 0.15 mm track runs inside U1's courtyard instead, in the 0.43 mm
  between the exposed pad and the pin rows, to pins 35/36 and C8. It keeps 0.135 mm
  to the pads under the U1 land-pattern rule (0.13 mm). C8 stays by CAP_SLCT,
  about 8 mm from pin 23. If the fab or the operator rejects copper between a QFN's
  pad and its pins, this is the one item to undo.
- **U1's VIN (pin 34)** runs east under C8 to the +12V_PROT pour at C4.
- **U1's CAP4 (pin 16)** drops through a via between C6 and the pin column and then
  runs on B.Cu to R20. C6 is turned (CFP north, CFN south), so CFP and CFN no longer
  cross. C6 and C7 move 0.5 mm west to fit the via, and CFP passes under it.

- **A GND via for every GND pad routes cut off.** U1's exposed pad reached GND only
  through the top pour, through pin 8, and routes cut it off on three of six plugin
  runs. Pin 8 now drops through a via between RT and OUTFB, which leave their pins
  0.1 mm apart to make room. R8's GND pad, cut off on all six, was boxed in by OUTFB
  going round it to C12; OUTFB now climbs straight to R9/C12, and R8 gets a via under
  C12. U2's PGND (pin 11) is tied to C29's GND pad and its via, the VIN2 input loop.
  The top trace that fed R9/C12 (OUTFB divider top) from the buck's input pour ran
  between them, so the tap now comes from the In2 +12V_BUS island, through a via and
  a B.Cu track. The INA226's GND pin 7, boxed in by the IN- Kelvin trace, gets a via
  under the package. LM61460 AGND, LM74700, TCA4307, TCAN1043, Q6, Q8, D3 and the
  INA226's pin 1 get a via each beside them.
- **LM74700 (U4) ANODE and GATE, by hand.** ANODE runs under the package to the
  shunt-side pour. GATE cannot cross that pour, which carries the Pi's 5 V from R28 to
  Q7's sources past Q7's gate pin. So it drops through vias beside both pins and joins
  them on In2, the first hand-laid In2 track (In2 is mixed, and `inner_tracks.py`
  checks only In1). C45 moves 0.5 mm east and the INA226 IN+ Kelvin via moves to
  make room under U4.

## Hand routing, 2026-10-19

The operator unlocked the copper and routed by hand on top of the 2026-10-18 21:02
plugin run (c2020a48); the routing hold is now theirs to call. With the pours that
routing had cut repaired, 6 connections were left. Track edits on 2026-10-20 took it
to 2, with nothing else new in DRC, no vias in pads and no In1 tracks:

- **Nothing runs under U2's body on F.Cu.** BUCK_EN leaves pin 7 northwards and runs
  along y 53.8 above R21–R23 to R25. LM_RT moves north to y 56.0 to make room.
  BUCK_PG drops through a via beside pin 5 and runs west on B.Cu to its via at
  (122.2, 57.1).
- **~PWR_FAIL** runs from U5 pin 18 to the J1/R37 run with three vias: In2 west of
  the buck, F.Cu at x 123.05, then B.Cu under L2 and north-east to J1. No via sits in
  the LM_SW pour, where the switch node's edges would couple into the fault line.
- **C42/C43 GND** gets a via on their shared B.Cu track at (143.55, 79.15). On F.Cu
  it sits in the branch of the +12V_PROT pour that feeds D2.
- **+5V_PI sense.** U4's CATHODE reaches C35 on B.Cu through two vias. That frees
  F.Cu for the INA226 VBUS (U3 pin 8) to join U4 pin 4 directly. C33's anode-side
  pad now joins U4 pin 3 (EN, tied to ANODE) instead of hanging off the INA226's IN−
  trace, so U3 pin 9 is a Kelvin line to R28 alone.

The last two needed a part change each, made with the operator's OK the same day.
**The board is fully routed: 0 unconnected,** DRC clean apart from the long-standing
R42/R35 silk overlap and J1's two starved thermals, parity 0, ERC clean, no vias in
pads, no In1 tracks.

- **R29 retired; WAKE tied to GND.** CAN_WAKE ran from U7 pin 9 round R29 and C41 to
  R29 pin 1, the +12V_PROT feed to C41 closed the other side, and Q1's drain pad
  above left no via site, so C41's GND pad was an island. The TCAN1043 datasheet
  (§8.4.6.2) asks only that an unused WAKE pin be "pulled to ground or VSUP". Its
  series resistor protects a WAKE line to an off-board switch from ground loss, and
  this pin's ground is the transceiver's own, millimetres away. Pin 9 now reaches GND
  at 0.15 mm along the old CAN_WAKE path, and C41's GND pad has one via, on F joined
  to D2's GND pad. The generator retires R29 too (`gen/design.py` RETIRED_REFS).
- **C7 moved to (122.5, 75.25)**, horizontal below the CAP rows with pad 1 (VCAPP5)
  east. In its old place it was boxed in on F.Cu by CAP2, OUTFET and VCAPP5, with
  R20's pad under it on B.Cu, and all 120 routing orders of those five nets left CAP2
  or CAP3 unrouted. Now VCAPP5 and VCAP reach it on F.Cu with no vias, about 5 mm of
  loop from pin 19 to pin 21. L1's reference moves onto L1's body.
- **OUTFET re-routed** to Q5's gate with six vias: round the west of J4 on F.Cu, then
  on B.Cu under Q5, up through a via beside pin 4. It keeps out from under Q5's body
  (between tab and pins), out of the VCAP pour that feeds Q5's sources from the south,
  from under L1, and out of the LTC_SW pour. The gate only switches on power failure,
  so the via count costs nothing.

## Changes after routing, 2026-10-20

Changes the operator approved before PWR goes to fab, made on the routed board.
After them DRC shows no errors (J1's two starved thermals and the R42/R35 silk
overlap are gone), parity 0, ERC clean, 0 unconnected, no vias in pads, no In1
tracks, and `review_placement.sh` reports no problems. The three top-side
courtyard overlaps it used to report (C24/C29, L1/C7 and U1/C7) never existed. It
compared boxes round the courtyards, and KiCad's box adds the courtyard line's
width (0.05 mm on those parts) on every side, while U1's courtyard steps in at
the corner where C7 sits. `kicad_placement.py` now asks KiCad whether the
courtyards themselves collide, touching included, the same test as DRC's
`courtyards_overlap`.

- **F1 is the Bourns MF-MSMF050/40X-2 on Bourns' land** (§P3), a footprint of the
  board's own (`lib/footprints.pretty/Fuse_1812_Bourns_MF-MSMF`): 1.68 × 2.95 mm
  pads at ±2.39 mm (datasheet p. 7, style 2). That land is 6.46 mm long, and the
  gap it lay in between the BG via and U7 is 5.8 mm, so F1 now stands vertical at
  (133.3, 82.6) with pad 1 (+12V_BUS) up in the bus band. The band's leg down to
  the old pad 1 is gone. CAN_RXD's via moves 1.7 mm west, out from under pad 2,
  and runs that 1.7 mm on F.Cu. C20's GND via moves to (135.6, 83.2), and the
  F.Cu stub that led to its old place is gone.
- **The tap ladder R43–R47** (§P4): every rung on the LTC side of the 2.7 Ω
  ballasts and at least 3.1 mm from any through-hole pin. R43 (CAPRTN to CAP1,
  0402) stands on B.Cu under U1's corner, a short track from each of the CAPRTN
  and CAP1 vias. R44 (CAP1 to CAP2, 0402) stands on F.Cu on CAP2's diagonal, its
  CAP1 end on a new via down to CAP1's In2 track. R45 (CAP2 to CAP3, 0402) stands
  on B.Cu right of R20 and R17, between the CAP3 and CAP2 tracks. R46 (CAP3 to
  CAP4, 0402) stands on the CAP4 track right of R20 and drops to the CAP3 track.
  R47 (CAPRTN to GND, 0603) lies at the corner of CAPRTN's B.Cu track above R20,
  its GND pad in the pour. These four 0402s are the board's only parts smaller
  than 0603. The first placement, the same day, put R43–R45 flat in the gaps of
  J4's right column on the bank side of the ballasts, 0.48 mm from pins soldered
  by hand, where a bridged rung shorted a cell straight through the lead, and
  R47 left of J4's pin 3. CAPRTN's 0.28 mm step to y 76.05 and OUTFET's via at
  (113.47, 80.55), made for that placement, stay; neither is in anything's way.
- **J2–J5 are do-not-populate** (operator, 2026-10-20), like J1: the operator
  fits every through-hole part after the fab's SMD assembly. The SMD pads
  nearest the hand-soldered pins are R3 0.92 mm and R4 1.09 mm from J5 (whose own
  pins are 0.27 mm apart), F1 0.98 mm from J3's unconnected pin 4, Q5 1.34 mm and
  the ballasts 1.54 mm from J4, U7 1.61 mm from J2, and C26 1.93 mm from J1.
- **R42's and R35's designators** moved apart, to (120.55, 52.0) and
  (117.77, 52.0).
- **L1 and L2 are Würth 744393465047** (§P5) on KiCad's `L_Wuerth_XHMI-6060`,
  Würth's recommended land: 1.45 × 5.5 mm pads at ±2.0 mm. DigiKey does not stock
  the XAL7070-472 they replace. Their BOM Value, `4.7uH Isat 14.4A`, carries the
  rating, because PCBWay buys from Value and MPN alone. At L2's old place the new
  land put its LM_SW pad 0.15 mm from BUTTON's vias at (127.83, 56.76) and
  (127.83, 58.33), which have nowhere to go: VCAP holds In2 beside them, and
  BUCK_PG and LTC_INTVCC hold B.Cu. L2 moves 0.15 mm east, to (127.15, 55.8),
  which leaves 0.30 mm. C7's designator moves off L1's silk, to (119.9, 75.9).
- **J1's starved thermals are fixed by rerouting, not by rules.** Pin 6 (GND)
  had one F.Cu spoke, because BUTTON came down between pins 4 and 6 and ran under
  pin 6. It now drops between pins 2 and 4 and runs along the channel between the
  rows. That frees the strip along the board's top edge, and pin 6's two upper
  spokes reach the pour through it. The channel needed PI_3V3's F.Cu track out of
  it, so that track now leaves pin 1 under pin 3, as its B.Cu twin does. Pin 25
  (GND) had one B.Cu spoke: +5V_BUCK holds the channel above it, and ~PWR_FAIL ran
  close beneath it to get past PI_3V3's via at (141.97, 50.74). PI_3V3 now stays
  on F.Cu to a via beside R37, at (147.33, 50.74). ~PWR_FAIL runs at y 51.3, and
  pin 25's two lower spokes reach the pour.
- **Five out-of-stock parts replaced** (2026-10-21; DigiKey had none of the
  originals). Each replacement keeps its footprint and pinout, so only the parts'
  fields changed, and ERC, DRC and parity are as before:
  - D5, D6: **Diotec BAT46WS-AQ** for the BAT46WJ,115. SOD-323F, 100 V repetitive
    and 75 V DC at 125 °C (twice the 38.9 V clamp), 150 mA, AEC-Q101.
  - U3: **INA226AIDGSR**, the INA226-Q1's industrial grade: the same die and pinout.
  - U4: **LM74700QDBVTQ1**, the same part on a 250-piece reel.
  - U7: **TCAN1043HDQ1**, the H variant in a tube: bus, VSUP, INH and WAKE rated
    70 V instead of 58 V, the same 2 Mbps, otherwise the TCAN1043.
  - U8: **TCA9511ADGKR**, the TCA4307 without its stuck-bus recovery. It keeps the
    powered-off high-impedance pins §P6 depends on. What is lost: a supervisor
    that holds SDA low now hangs I²C1, which the HAT shares, until the Pi resets
    it through `PI_NRST`; the TCA4307 cut it loose after about 40 ms.
- **Q2–Q5 and Q7 are onsemi NTTFS5C673NLTAG** (2026-10-21), for the
  CSD18543Q3A. DigiKey had none of it, its 250-piece reel (CSD18543Q3AT) or
  Infineon's BSZ099N06LS5ATMA1. It has the same pins (S 1–3, G 4, D 5–8 and the
  pad), keeps the CSD18543Q3A's symbol and land, and matches or beats it on each
  number this board uses (the TI part's in brackets):
  - 60 V; 13.3 mΩ max at 4.5 V (15.6). Every gate here is driven to 5 V: DRVCC
    for the switches, and the ideal diodes' charge pumps.
  - Gate charge 4.5 nC at 4.5 V (5.6), gate–drain 0.8 nC (1.7).
  - VGS(th) 2.0 V max (2.7). The LM74700 datasheet asks for 2–2.5 V at most.
  - The land: onsemi's μ8FL pattern matches KiCad's NexFET land to within
    0.08 mm, except for a 3.46 mm band across the drain pad that solders the two
    tie-bar tabs on the package's sides. Here those tabs stay unsoldered. They
    are not terminals, and no other net's exposed copper is within 0.5 mm of
    them (C14's pad beside Q3 is the nearest, at 0.53 mm).
  - Diodes' DMT6007LFG-7, also in stock, was rejected. It is AEC-Q101 and has a
    lower RDS(on), but its 19.3 nC of gate charge would cost (19.3 + 19.3) nC ×
    748 kHz × 12 V ≈ 0.35 W inside the LTC3350, against 0.08 W for the onsemi
    part. The LTC3350 datasheet asks for the least gate charge for that reason.
  - NTTFS5C673NLTAG (1,500-piece reel) is onsemi's active code; the 5,000-piece
    NTTFS5C673NLTWG is discontinued. Like the CSD18543Q3A, it is not AEC-Q101.
