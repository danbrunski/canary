# The ECM's RAM-table receiver

CANary's own code, added to Nissan's factory program for the N50 Xterra's ECM (SH7058). It
runs eight tuning tables from RAM and lets CANary change them while the vehicle is parked.
Plan and evidence: [`W12`](../../docs/roadmap/tasks/W12-canary-program.md).

| File | What it is |
|---|---|
| `receiver.c`, `receiver.ld` | The source and where it is linked (`0x0DEA00`) |
| `build.sh` | Builds the two files below. Needs `sh-elf-gcc` |
| `receiver.bin`, `receiver.json` | The compiled code and its entry points, committed so that building a ROM needs no cross-compiler. A test rebuilds and compares them |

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
