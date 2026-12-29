# Skunkworks — bench ECU read/write research (`canary-rw`)

> **This is NOT roadmap work. NOT queue work. NOT overnight-eligible.**
> It lives under `docs/skunkworks/`, deliberately outside
> `docs/roadmap/`, so the `/overnight` orchestrator and
> `OVERNIGHT-QUEUE.md` never discover or action it. No task here is
> ever to be checked off by an unattended run. It is a for-fun,
> operator-driven research project pursued by hand, at the bench, on
> the operator's own schedule. "Challenging" or "not worth it" is not
> a reason to descope anything — the point is the doing.

Status: **graduated** (2026-12-29). What this page proved by hand is now CANary's
own flash path, `docs/roadmap/tasks/W10-ecu-flash.md`: the bench ECU has gone
stock to UpRev to stock through the daemon in about 52 s each way. What follows is
the bench log as it was written; where the two disagree, W10 is current.

## What this is

A learning/research effort to reproduce, from scratch, what a
commercial Nissan tuner (UpRev, EcuTek) does: read and write the
calibration flash of a Hitachi SH705x Nissan ECU. Scoped **entirely to
a bench ECU the operator buys** — never the vehicle, never the truck's
bus.

Motivation is curiosity and craft, not tuning throughput. For actually
tuning the truck, the UpRev Tuner license is the sane path and the
`engine-analysis-and-mapping.md` / `engine-tuning-support.md` roadmaps
are the real plan. This doc is the "but could we build the flasher
ourselves" rabbit hole, done properly and safely on isolated hardware.

## Hard boundaries (non-negotiable, this is what keeps it safe & legal)

- **Bench hardware only.** A separately purchased ECU on a bench
  harness. The write path never touches the vehicle or the vehicle's
  CAN bus. If it's plugged into the truck, this project is not running.
- **`canary-rw` is a SEPARATE tool from `canary`.** `canary` transmits
  freely — telemetry polling, session control, security access, memory
  reads. Since the operator decision of 2026-09-21, the main project may also
  grow a vehicle programming path, but only behind
  `src.control.nonvolatile_write`: one explicit operator confirmation bound to
  the exact image hash and ECU, fresh `ignition_only`/stationary state, adequate
  battery and UPS supply, a short TTL, single use, and a re-check between
  blocks. The MCP server cannot mint that authorization. `canary-rw` remains a
  distinct bench tool with its own entry point and hardware target; none of
  its experimental flashing code is imported into the daemon.
- **Own hardware, own vehicle.** Legitimate as personal
  reverse-engineering on hardware the operator owns (US DMCA
  §1201 vehicle exemption covers the operator's own vehicle; bench
  RE for interoperability is the *Sega/Sony* tradition). **Distributing**
  any of it — recovered keys, extracted factory code, a flasher built
  from them — is a different and riskier legal question (anti-trafficking
  §1201(a)(2), copyright, Clean Air Act). This project stays
  personal/non-distributed unless/until an IP attorney is consulted.
  Keep emissions-related experimentation on the bench, not on a
  street-driven tune.

## The prior art (most of the hard part is already open source)

The brick-prone 80% exists as a mature open-source stack for exactly
the SH7055/SH7058 microcontrollers in the VQ40DE-era ECU:

- **nisprog + npkern** (`github.com/fenugrec/npkern`) — open-source
  reflashing kernel for SH7055/SH7058 Nissan/Infiniti ECUs; read/write
  flash over K-line; boot-mode recovery of a bricked ECU. This is the
  dangerous part, already solved.
- **RomRaider** + Nissan **definition files** — ROM map interpretation
  (which offset is which table/axis). Community defs bootstrap the map;
  author-your-own for an unlisted ROM ID.
- **FastECU** (`github.com/miikasyvanen/FastECU`) — newer OSS
  logging/flashing for OEM ECUs incl. Nissan.
- **Nissan ECU RE wiki** (`nissanecu.miraheze.org`) — boot mode + RE
  specifics.
- **Ghidra** — SH-2 disassembly for the firmware/security-access RE.

**Empirical confirmation that K-line is live on this ECU (2026-07-26).**
These tools all assume a working K-line on the VQ40DE-era ECM; that is
no longer an assumption. UpRev's datalogger was observed pulling 16.2 Hz
of live parameters while putting **zero frames on CAN** — a 76 s
`candump` with the daemon in passive mode caught 124 086 frames and not
one tester frame on `7E0`/`7DF`/`0x743`. So the K-line is present,
active, and carries manufacturer parameters that CAN does not expose
(MAF sensor voltage, throttle map traces, `A/F ADJ`). Full evidence in
`docs/data-architecture.md` §5.

Note the split, because it matters for npkern: **reflashing on this
vehicle runs over CAN**, not K-line — captured the same day, with the
firmware streaming as raw 8-byte frames on `0x743` and *no* standard UDS
download services. npkern's K-line path is therefore an alternative
route to the ECU, not a mirror of what the stock tooling does.

So the realistic shape is *assemble + extend existing tools*, and the
genuinely novel contribution is the **CANary bridge**: translating
CANary's behavior-analysis output (binned AFR-error / correction
surfaces from `engine-tuning-support.md` Phase 2) into concrete ROM
table edits, then flashing them — one closed loop from "what the engine
is doing" to "what the ROM says." Nobody has built that.

## Milestones (hand-run; no acceptance-gate ceremony, no auto-checkoff)

Each milestone is a "prove the next scary thing works" step. Do them in
order; each de-risks the next. These are for the operator to tick by
hand if desired — never by automation.

- [ ] **M0 — Acquire + power a bench ECU.** Correct part for the
  VQ40DE-era Hitachi unit (or any SH705x unit to learn on). Bench
  harness: 12V, ground, switched ignition, K-line (and CAN) breakout.
  Confirm it powers up and responds to a basic Consult/diagnostic
  hello. *No reading/writing yet — just a live bench target.* Any SH705x
  teaches the method; the **adaptive-control patch** (`adaptive-ecu-control.md`)
  needs a unit running the truck's own `ZS44A` program, or its offsets won't
  transfer.
- [ ] **M1 — Read the ROM (boot mode, no security needed).** Put the
  MCU in boot mode; dump the calibration flash with nisprog/npkern.
  Deliverable: a byte-exact ROM image on disk, re-dumpable
  identically. This is the whole foundation and touches nothing that
  can brick irrecoverably (boot mode is the recovery path).
- [ ] **M2 — Recover to a bricked state and back.** Deliberately write
  garbage / interrupt a write, confirm boot-mode recovery restores a
  known-good dump. Proves the brick-and-recover loop *before* trusting
  any real write. Do this early — it's the safety net for everything
  after.
- [ ] **M3 — Map the ROM.** Load the dump in RomRaider; find or author
  a definition for this exact ROM ID (Ghidra for the SH-2 disassembly
  where defs are missing). Identify at minimum: fuel/AFR-target table,
  MAF transfer curve, timing table, and their axes. Deliverable: a
  definition file that reads sensible values out of the dump.
- [x] **M4 — Round-trip a no-op write.** Modify one benign cell, flash
  it, re-dump, diff — confirm the change landed exactly and only where
  intended, ECU still boots/responds. First real write; still bench,
  still recoverable.
  - *Done on the bench ECU (2026-12-28).* `canary-rw/kflash.py write` ran the
    full round-trip over CANary's own K-line transport + npkern: pre-flight
    (block 8 == stock8), erase block 8 (`0x08000-0x1FFFF`), write the edited
    image, read back == edited8 (**the 3-byte edit `0xA169` 80->81 plus the two
    recomputed checksum words landed in flash**), then erase + write stock8 and
    read back == stock8, then reset -- ECM healthy (`ignition_only`). First
    getting there needed two fixes.* `canary-rw/kflash.py write` erased block 8
    (`0x08000-0x1FFFF`) and stalled on the first page, because of two tool bugs:
    npkern wants a two-byte length header (`00 <len>`) on any frame over 63
    bytes, and its page check byte is an 8-bit sum with end-around carry. With
    both fixed, `kflash.py restore` attached to the still-running kernel without
    a reset, erased block 8 again, wrote all 768 pages of the stock image and
    read back sha `793d9875…`, identical to the pre-erase read. The ECM reset
    and came back `ignition_only`. Not yet done: flashing the 3-byte test edit
    (`0xA169` 80→81 with recomputed checksum words) and reading it back. Two
    block-8 erase cycles spent. Rule from the incident: no reset and no 12 V
    loss while block 8 is unverified, and no tool path may reset a running
    kernel before checking block 8.
- [ ] **M5 — Recover the security-access algorithm (optional).** For
  normal-mode (non-boot) diagnostic read/write, extract the seed→key
  routine from the firmware via static analysis; validate against the
  bench ECU dynamically. Skippable if boot-mode flashing suffices for
  the research goal.
  - *Done for the vehicle ECM (2026-12-28), ahead of the bench.* SID `0x27`
    level 3/4 is the public NPT_DDL algorithm; the truck's `scode` was recovered
    from four recorded seed/key exchanges (4/4) and is a published keyset at ROM
    `0x35BD4`. Tooling and the recovered value are under
    `~/canary-data/ecu-seedkey/` (not committed). For the bench ECU, read its
    own `scode` from its ROM at the same offset and validate against one live
    exchange before trusting it — a different part or region may differ. Method
    and evidence: `uprev-flash-procedure.md` → "What CANary would still need".
  - *Validated live on the bench ECU `canary-0750` (2026-12-28), zero writes.*
    Its base K-line session exposes SecurityAccess at **level 01/02** (not
    UpRev's 3/4, which belong to its patched program: a converted ECM serves only
    those, see `uprev-flash-procedure.md`); `27 01`→seed, `unlock.key` with the ROM-read scode `0x3621E84E`,
    `27 02`→`67 02`. No `A0 84` EEPROM write needed — that is UpRev bookkeeping,
    confirmed from the firmware (`FUN_00034398` gates on RAM conditions only).
- [x] **M6 — `canary-rw` skeleton.** *Substantially done (2026-12-28):* a
  standalone tool off-git on the Pi at `/home/canary/canary-rw/` (reuses
  `src.collection.kline` as a library, NOT linked into the daemon) that, over
  CANary's own K-line transport and zero flash writes, unlocks, uploads the
  trusted precompiled **npkern** `npk_SH7058.bin` to RAM (`34 80` → genkey1-
  encrypted `36` blocks → `37` → `BF` RAMjump), runs it (self-relocating kernel,
  62500 baud), reads flash back through the kernel (SID 23) matching the
  `cdec70b9` dump, and resets to stock (SID 11). Still to add: the write/verify
  path (erase/program via the kernel) — that is M4. Read-back-verify and
  bench-only interface guard carry into that.
- [x] **M7 — The CANary bridge (the actual novel bit).** Offline:
  take a correction surface from `engine-tuning-support.md` Phase 2,
  map its RPM×load / MAF-voltage cells onto the ROM tables from M3,
  emit a proposed modified ROM. Human reviews the diff; `canary-rw`
  flashes the bench ECU; re-dump confirms. Closed loop, entirely on
  the bench.
  - *Done on the bench ECU (2026-12-28).* `canary-rw/kbridge.py` consumed a
    desired-AFR correction surface (`surface.yaml`) and emitted a candidate ROM:
    **33 `fuel_targets` cell edits at `0xA169`** (the live table on the stock
    1ZS02C ROM — the map slots at `0xE0220` are blank `0xFF`, so the ECM reads
    the sector-8 cal copy), checksum recomputed, with a guard that refuses if
    any byte beyond the edited cells and the two checksum words would move.
    `kflash.py write` then flashed `tuned8` to block 8 over CANary's own K-line
    stack + npkern, read it back == `tuned8` (**every surface-derived cell
    landed exactly**), reverted to stock and read back == stock, reset — ECM
    healthy. Surface → table edits → flash → verify, no UpRev in the path. The
    surface was a representative `+0.3 AFR` enrichment rule (the bench has no
    engine); on the truck the input would be a real Phase-2 surface, and its
    live targets sit in a populated map slot (sector 15), not the cal copy.

## Toward UpRev parity (post-M7, 2026-12-28)

Goal: edit any table (fuel, timing, AFR, MAF, injectors, …) and flash it with
CANary, as UpRev does. Two steps done on the bench:

- **Step 1 — generic rom_map-driven editor.** `canary-rw/romedit.py` decodes and
  encodes *any* table in `rom_map.yaml` by its own spec (dtype `u8`/`be16`;
  decode `linear` with optional `mask` / `reciprocal` / raw; absolute or
  map-slot-relative offsets), emits a modified image with the `be32_sum_xor`
  checksum recomputed, and guards that only the edited cells and the two
  checksum words move. **All 90 catalog tables round-trip** (encode∘decode is
  the identity), and it applied an arbitrary 4-table edit (first-gear ratio,
  MAF curve, injector flow, dead-time — both dtypes, blocks 8 and 15) cleanly.
- **Step 2 — block-15 (map-slot) flashing + the multi-block flow.**
  `canary-rw/kflash15.py` proved the first erase of **block 15**
  (`0xE0000–0xFFFFF`, 1024 pages): it populated fuel_targets **map slot 1** at
  `0xE0220` (blank `0xFF` on the stock ROM — UpRev territory), and because the
  checksum words live in block 8 it flashed block 8 too, verified both, then
  reverted both to stock. ECM healthy throughout. Added a **block-8-and-15 reset
  guard** (never resets unless both blocks match a known image) and a **5×
  faster reader** (240 B/request via npkern's extended-length reply frame).

Both blocks UpRev touches (8 and 15) are now provably flashable and every mapped
table is editable.

- **Step 3 — map-slot semantics (resolved, verified on both ROMs).** UpRev's
  map-switching is a *firmware patch*, not stock behaviour (RE workspace
  `~/ecu-re`, `FUN_000de1a4/de3e4/de358`): it copies the active 2 KB slot
  (`0xE0000 + 0x800·(n−1)`, five slots) into RAM `0xFFFFB040`, selects the slot
  from a dash switch (discrete input `0xFFFF2EE0`, DID 0x130D; default slot 1 at
  boot), and **redirects Nissan's fuel-target pointer at literal `0x55EC4`** to
  the RAM copy `0xFFFFB260`. So the live-read target is decided by `0x55EC4`:
  `0x00A169` → **stock, ECM reads the block-8 cal copy**; `0xFFFFB260` →
  **patched, ECM reads the active map slot (block 15)**. Verified directly: the
  bench 1ZS02C reads `0x00A169` (switcher blank), the truck ZS44A reads
  `0xFFFFB260` with all five slots populated at stride `0x800`.
  `romedit.live_read_target()` encodes this rule, so an edit auto-targets the
  location the ECM actually reads (demoed both ways). Consequence: tuning a
  **stock** ROM edits the block-8 cal copies (what M7 did); tuning the
  **patched truck** edits the map slot(s) in block 15 (what kflash15 proved it
  can flash).

- **Step 4 — stock cal-copy offsets for the other switchable tables (found +
  cross-validated 2026-12-28).** Each switchable table's stock-read location was
  recovered by finding the RAM-copy literal the patched truck code loads and
  reading the same literal-pool slot in the stock bench ROM (where it is the
  unredirected cal address): `fuel_compensation` **0x9ED9** (two sites agree;
  decodes ~97.6–101.6 %), `k_constant` **0x91CC** (two sites; 27089),
  `timing_trim_a` **0x9839**, `timing_trim_b` **0x9939** (first row
  `[64,64,66,65,…]`, **identical to the truck's populated slot 1** — a
  known-answer cross-check; 0x9739 is a neighbour timing table). With these the
  `live_read_target` resolver can route a stock-ROM edit for every switchable
  table. *Not yet landed in `rom_map.yaml`* (that catalog is the vehicle's
  production data; adding these `inferred` `_calibration` entries is an operator
  decision, not a bench change).

## Flash transport: CAN flash works on this ECU — UpRev proves it (2026-12-28)

Can the flash run over CAN, to use the HAT's primary transport? **Yes** — and
UpRev already does it, as a **hybrid**: K-line for the *entry*, CAN for the
*flash itself*. Our own flash captures and decoder settle this (see
`scripts/decode_uprev_flash.py`, `docs/skunkworks/uprev-flash-procedure.md`,
captures under `~/canary-data/flash-captures/`):

- **Entry is K-line.** SecurityAccess and uploading the loader into RAM happen
  over K-line (the daemon's sniffer records them as `source='kline'`). This is
  the only way *in*: the loader can be got into the ECU only over K-line.
- **The flash is CAN.** Once the loader is running it drives the whole program
  cycle over CAN on three ids — `0x742` tester→loader, `0x762` loader→tester,
  `0x743` raw page data (8 KiB / 1024 frames per page). Confirmed in the
  2026-11-11 capture: `04`→status, `20 <addr><len>`→range CRC-32, `50 SS` erase
  sector, `64` open page buffer, `55 <addr>` program it, `67 <crc>` finalize
  (whole-image CRC), `66` exit. This protocol is fully reverse-engineered in
  `decode_uprev_flash.py` across the 2026-09-20 / 10-04 / 11-11 flashes.

What my first probe found still holds but was the wrong endpoint: the **stock
OBD endpoint** `7E0`/`7E8` has no programming path (DiagnosticSessionControl
`0x10`→NRC `0x12` for every sub-function, SecurityAccess rejected,
RequestDownload `0x34`→NRC `0x11` serviceNotSupported). UpRev's CAN flash does
not use that endpoint — it uses the **loader's** ids `0x742`/`0x762`/`0x743`,
which exist only after the K-line entry. So "no stock CAN reflash path" is true
and irrelevant to CAN-flash parity.

**CANary's flash was K-line-only when this was written** (npkern/nisprog have no CAN mode; the
kernel's comms is SCI, `platf_7050.c init_sci()`; the SH7058's HCAN2 controllers
at `0xFFFFD000` are defined but unused by the command loop). **CAN-flash parity
with UpRev is therefore achievable**, and it is UpRev's own architecture, not a
speculative milestone: keep the K-line entry (upload a loader to RAM), then run
the erase/program/verify + page data over CAN. Two ways to get the CAN loader:

1. **Port npkern's comms to HCAN2** — add CAN init + TX/RX to the open (GPL)
   kernel, keeping its erase/write back-end, and flash over our own CAN ids.
   Clean-room; the firmware work is the HCAN2 driver.
2. **Drive UpRev's loader** — its CAN protocol is already decoded and its entry
   is captured; replicate the K-line upload, then issue the `0x742`/`0x743`
   command+data stream. Less firmware, but leans on UpRev's proprietary loader
   bytes (bench/own-ECU use only; distribution stays out of scope).

Either way the write boundary is unchanged (non-volatile write → explicit
per-operation permission, bench in `ignition_only`). Flash stays on the proven
K-line path until a CAN loader is built and verified on the bench.

### Route 1 progress — CAN comms proven on the bench (2026-12-28)

Taking route 1 (clean-room npkern-on-CAN). Done:

- **Toolchain.** `sh-elf-gcc 13.2.0` + `binutils-sh-elf` (apt) build npkern; the
  stock `npk_SH7058` reproduces byte-for-byte at the entry/vectors and is
  reproducible. Source at `~/code/npkern` (GPLv3 working tree).
- **HCAN1 driver (`can_7058.c`, `can_comms.h`).** It *inherits* the
  stock-initialised HCAN1 controller (`0xFFFFD800`) rather than re-initialising:
  RX mailbox 27 (id `0x7DF`, which the tester already addresses), TX mailbox 28
  (id `0x7E8`), stock 500 k timing and `MBC` untouched. The disassembly placed
  those mailboxes (writes to `0xFFFFDC60`=`0x7DF`, `0xFFFFDC80`=`0x7E8`; `MB[]`
  at base+`0x100`, 32 B each). Pending bits updated by masked WORD write (MB27
  = `0x0800`, MB28 = `0x1000` in the MB16–31 register), never read-modify-write.
- **Echo kernel + bench test.** A `NPK_CANECHO` build (CMake target
  `npk_SH7058_canecho`) calls `can_poll_echo()` inside the normal `cmd_loop`, so
  K-line `StartComm` still confirms boot. Bench run 2026-12-28: GCC-13 kernel
  bootstrapped over K-line, block 8 read back == stock8 (no flash), and **5/5
  CAN frames sent to `0x7DF` echoed byte-perfect on `0x7E8`**; SID 11 reset
  cleanly, ECM healthy (`ignition_only`, 12.1 V). This validates the toolchain
  and the in-kernel CAN TX/RX on real hardware.

- **Byte-pipe + CAN read (done, bench 2026-12-28).** A second build flag
  `NPK_COMMS_CAN` (CMake target `npk_SH7058_can`) tunnels npkern's *entire*
  K-line byte stream over CAN: `cmd_loop` pulls bytes from `can_getbyte()` and
  `iso_sendpkt` pushes through `can_putbytes()`/`can_tx_flush()`, so the
  ISO-14230 framing and the host protocol are unchanged — only the physical
  layer swaps. Each CAN frame is `[count][≤7 bytes]` (host→kernel `0x7DF`,
  kernel→host `0x7E8`). Host side `canflash.py`: K-line entry to the stock app
  (unlock, upload `npk_SH7058_can.bin`, RAMjump), then everything over `can0`.
  Bench result: CAN StartComm answered `C1 67 8F`, and **8 KiB of block 8 read
  over CAN matched stock8 exactly at 19.6 KB/s**, SID 11 reset over CAN clean,
  ECM healthy. npkern's full command protocol now runs over CAN after the
  K-line entry.

- **CAN flash proven + reverted (bench 2026-12-28, explicit per-op permission,
  `ignition_only`).** `canflash.py flash` drove npkern's whole flash cycle over
  CAN: full pre-flight read `== stock8`, erase block 8, **program all 768 pages
  (`BC 02`) over CAN**, full read-back `== edited8` (edit landed), then erase +
  reprogram stock8, full read-back `== stock8` (reverted), SID 11 reset, ECM
  healthy. Full block reads ran at ~19.3 KB/s (98304 B in 5.1 s). **Net ECU
  change: zero** — block 8 verifies byte-for-byte back to stock. The single RX
  mailbox (MB27) never overflowed because the kernel drains it far faster than
  the host's 2 ms inter-frame pacing, and each page is gated by its own `FC`
  reply. `edited8.bin` is the staged multi-cell fuel-target test edit (~33 cells
  `0xA170–0xA1A8` + checksum words `0x9598`/`0x95A0`), the same file the K-line
  M4 proof used — read its actual diff before quoting bytes.

**Route 1 is complete: full read *and* write parity over CAN**, matching
UpRev's own hybrid architecture (K-line entry, CAN flash). Any future
non-volatile write still needs explicit per-operation operator permission with
the exact bytes confirmed against the file, bench in `ignition_only`, verified
by a CAN read-back + revert.

- **CAN folded into the flash tool as a selectable transport (bench 2026-12-28).**
  `kflash.py` (in `canary-rw`, not this repo) now takes `--can`: a small
  `KernelLink` abstraction (`SciLink` / `CanLink`, each a single `xfer()`) carries
  the running-kernel conversation, so `kread_block` / `erase_and_write` /
  `reset_to_stock` and every mode (`dryrun`/`bringup`/`write`/`restore`) work over
  either transport. **K-line stays the default and unchanged**; the K-line entry
  (SecurityAccess + kernel upload) is always K-line and only the post-RAMjump
  conversation moves to CAN (the chosen build — `npk_SH7058.bin` or
  `npk_SH7058_can.bin` — is uploaded accordingly). The never-reset-a-kernel-with-
  block-8-unverified guard and the attach-running-kernel path are transport-aware
  too. Validated by back-to-back `dryrun` and `dryrun --can` on the bench: both
  brought up npkern, read block 8 `== stock8`, and reset cleanly, no flash
  written. `kbridge.py` (the offline surface→ROM image builder) is unchanged — it
  only produces `tuned8.bin`; the transport choice is the flasher's.

## Remaining gap, needing the truck

- **Decode verification** for the tables still `confidence: inferred` that UpRev
  exposes (cam, idle targets, base-timing maps, enrichment-retard): each needs a
  verified scale/offset and a known-answer check before the editor may write it.
  Needs the truck and logs.

## Explicitly out of scope

- Anything on the vehicle's bus or a driven tune (that's UpRev + the main
  CANary roadmaps).
- Distribution of tools, keys, or extracted factory code.
- Reusing or importing the bench flasher inside the monitoring daemon. Any
  future vehicle-side transport is separate work and must take W07's
  `Authorization` at its write boundary.
- Any overnight/automated execution of the above.

## Pointers

- `engine-tuning-support.md` — the read-side companion (behavior
  analysis → correction surfaces) that M7 consumes. That doc IS
  roadmap/queue-eligible; this one is not. Keep the entanglement
  one-directional: skunkworks may read roadmap outputs; roadmap never
  depends on skunkworks.
- `AGENTS.md` / W07 — non-volatile writes require explicit permission for
  each exact operation and fresh key-on/engine-off/stationary state. The
  former blanket no-write interpretation was replaced by this enforceable
  gate on 2026-09-21; ordinary diagnostics and deep reads remain normal.
