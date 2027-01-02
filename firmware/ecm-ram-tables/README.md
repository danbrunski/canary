# The ECM's RAM-table receiver

CANary's own code, added to Nissan's factory program for the N50 Xterra's ECM (SH7058). It
runs eight tuning tables from RAM and lets CANary change them while the vehicle is parked.
Plan and evidence: [`W12`](../../docs/roadmap/tasks/W12-canary-program.md).

| File | What it is |
|---|---|
| `receiver.c`, `receiver.ld` | The source and where it is linked (`0x0DEA00`) |
| `build.sh` | Builds the two files below. Needs `sh-elf-gcc` |
| `receiver.bin`, `receiver.json` | The compiled code and its entry points, committed so that building a ROM needs no cross-compiler. A test rebuilds and compares them |
| `v3/` | The same five for version 3: `flow.c`, linked after the unchanged `receiver.c` |

`src/analysis/ecm_receiver.py` puts it in an image, with the addresses from
`canary_program.yaml` and the limits from `ram_tables.yaml`.
`python -m tools.build_canary_program` builds the whole ROM. Built ROMs are never committed.

## Protocol

Service `0xBA` on CAN, in the same diagnostic sessions as service `0x23`. Every request fits
one CAN frame except an `03` with more than three bytes of data.

Ask for session `FB` before each request (`10 FB`, after one `10 85`), and hand back the
default one (`10 81`) when done: the ECM answers no Mode 01 polling in session `FB`.

| Request | Reply after `FA` | What it does |
|---|---|---|
| `01` | `01`, `CNRY`, version (2), staging (1), parked (1), changes since start (2), offset of the last refused cell or `FFFF` (2), sum of the running tables (4), sum of the staged ones (4) | Status |
| `02` | `02`, sum of the staged tables (4) | Stage a copy of the running tables |
| `05` | `05`, sum of the staged tables (4) | Stage the flashed tables |
| `03` offset (2) data (1–64) | `03`, offset (2) | Stage whole cells of one table |
| `04` sum (4) | `04`, sum (4) | Make the staged tables the running ones |

The sum covers all 1,280 bytes as big-endian 32-bit words: start at `0x811C9DC5`, and for
each word `sum = (sum ^ word) * 0x01000193`, modulo 2^32, then `sum = sum ^ (sum >> 16)`.

| Refusal | Meaning |
|---|---|
| `12` | No such request |
| `13` | Wrong length |
| `22` | `04` while moving, or above 1,200 rpm |
| `24` | `03` or `04` with nothing staged |
| `31` | `03`: outside a table, half a two-byte cell, or a value past its limits, and nothing in the message is staged. `04`: the MAF curve falls somewhere. Status names the cell |
| `72` | The sum does not match. The running tables are unchanged |

| Offset | Table | Bytes |
|---|---|---|
| `0x000` | Fuel targets | 64 |
| `0x040` | K | 2 |
| `0x042` | Injector-flow scaler | 2 |
| `0x080` | MAF curve | 128 |
| `0x100` | Timing trim A | 256 |
| `0x200` | Timing trim B | 256 |
| `0x300` | Fuel Compensation | 256 |
| `0x400` | Intake cam target, warm | 256 |

Each table's limits are in the ROM: the lowest and highest value, and the furthest a cell may
go from the flashed one, in counts or in 1024ths of that cell. They are the `ecm` limits in
`ram_tables.yaml`. CANary's own are narrower, so those can be loosened without a flash. How lean
all tables are together is checked by CANary only. A table can also be marked as
a curve that may only rise; the ECM checks that when a set is to go live, because a cell's
neighbors may arrive later. A fall the flashed table has too is let through.

## Rules for changing it

- **Keep every request short.** The factory program answers CAN from its 1 ms task, so a
  slow answer holds up the engine's other work. The first version checked every cell in
  `04` and took 111,000 instructions. Now the longest, `05`, takes 9,050, `04` 7,600 and the
  rest under 6,600; Nissan's own 63-byte memory read takes 2,530. A test holds every request
  under 10,000.
- No static variables: their RAM would not be ours. The linker script refuses them.
- It must have no way to write flash or EEPROM.
- Change the protocol or a table's place, and `version` in `canary_program.yaml` goes up. A
  ROM with another version still runs; CANary offers to make it again before it changes
  anything in it.

| Version | What changed |
|---|---|
| 1 | Five tables, 1,024 bytes (on the bench ECM, 2026-12-29) |
| 2 | Three more tables, 1,280 bytes, steps in 1024ths, the rising curve, the stronger sum |
| 3 | Version 2 byte for byte, and after it the flow correction below. On the bench ECM since 2027-01-01, not on the truck |

## Version 3: injector flow for the real manifold pressure

Version 2 is what CANary builds and what the truck runs. Version 3 is built only when asked for,
with `--recipe data/platforms/nissan-xterra-n50/canary_program_v3.yaml`, and reports a
calibration id of its own, so one CANary works with an ECM running either.

`v3/flow.c` stands in for Nissan's routine that makes the injector-flow word `0xFFFF1800`. It
calls that routine, then multiplies the word by

    1 + gain x (shortfall / reference - 1), inside the limit in flash

`shortfall` is the flow the injectors lose to the manifold pressure CANary measures, over what
Nissan's own estimate allows for. `reference` is the shortfall the tune already carries at that
rpm and load. The numbers, their evidence and the limit are in `canary_program_v3.yaml`, which
`src/analysis/flow_correction.py` packs into a second configuration block at `0x0DFC00`.

- **The pressure** comes in as message `0x6FF` (`measurement_feed.yaml`), in receive slot 23, by
  that file's `reader` rule. A reading lasts 40 ms. Without one the word is Nissan's own.
- **The gain** is a live table at offset `0x044`, 0 to 1,024, changed like the others: parked
  only. In flash it is 0, and at 0 the word is Nissan's bit for bit.
  CANary counts the most a gain could take away with a wrong reading in its 2 % combined lean
  limit, so it loads no gain over about 11 % today.
- **The age of slot 23** is set to 0 every cycle, or a CANary that is off would set a trouble code.
- **What it worked out** is 48 bytes at `0xFFFFB200`, also at a gain of 0. Service `0x23` reads
  them in one request and `flow_correction.read_state` decodes them. The `tuning` capture
  records ten of its words as `mem:ECM_FLOW_*`.

It takes up to 1,910 instructions a cycle with Nissan's 475 in them, and holds interrupts off for
up to 750 of those, Nissan's included. Tests hold both.
