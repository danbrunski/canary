# W10 — ECU flash capability in CANary (truck-ready)

Bring the bench-proven reflash capability into CANary proper: generate a tuned
ROM from a drive (the existing ROM Editor path) and flash it to the ECU through
the product, gated, verified, and vehicle-agnostic so it works on any N50
Xterra, not only the bench.

**Not a routine operation.** Every non-volatile write needs explicit
per-operation operator permission with the exact bytes confirmed against the
file, the vehicle stationary with the engine off (`vehicle_state ==
ignition_only`), and a read-back verify. This task builds the capability and
makes it truck-*ready*; **flashing the truck is a separate, later,
separately-permissioned milestone** (step D). The bench ECU (`canary-0750`,
1ZS02C) is where the mechanics were proven (`docs/skunkworks/ecu-rw-bench-research.md`).

## What already existed (W07/W08/W09)

- **ROM build**: `src/analysis/rom_editor.py::export_edits` → a checksummed
  plain image + provenance, vehicle-profile-driven (the truck's fuel table is
  already at `0xE0220`). The drive→edits step is the existing ROM Editor.
- **Library**: `src/control/rom_library.py`, content-addressed `<sha>.bin`+`.json`.
- **Gate**: `src/control/nonvolatile_write.py` — interlocks (engine stopped via
  `engine_running_evidence`, `ignition_only`, stationary, battery, UPS),
  single-use `Authorization`, `execute_authorized_blocks(...)` + the
  `AuthorizedBlockWriter` seam. **No transport attached, by design.**
- **Read side**: `src/control/rom_backup.py` (DSC 0x10 + ReadMemoryByAddress 0x23).
- **History**: `tune_revisions.yaml` / `src/vehicle/tune_revisions.py` /
  `calibration.append_flash`. **Bus arbitration**: `src/collection/tx_gate.py`.

The missing piece is the **authorized flash transport** that plugs into
`execute_authorized_blocks`.

## Architecture decisions

- **The RAM kernel stays out of Git.** The flasher uploads npkern (GPLv3) to
  RAM to erase/program (the stock ECU exposes no standard-UDS programming path
  for the calibration blocks). The binary travels out-of-band (scp / upload);
  its sha256 is pinned in daemon config and verified at flash time. The
  host-side protocol is CANary's own code.
- **Geometry in `rom_map.yaml`, process in `rom_flash.yaml`.** Erase sectors,
  regions, map slots and checksum words are stated once in the map; the recipe
  carries transports, kernel, SecurityAccess entry, page size and verify.
- **Truck-ready by construction.** One shared N50 recipe; `target.region` is
  `active_calibration`, resolved at flash time from the map + the `0x55EC4`
  map-selector pointer (stock block-8 copy vs active block-15 map slot). A new
  platform needs its own `rom_flash.yaml` + `rom_map.yaml`; the Python is
  vehicle-agnostic.
- **Transport selectable, K-line default.** Entry (SecurityAccess + upload) is
  always K-line; the running-kernel conversation runs over K-line (SCI 62500)
  or CAN (HCAN byte-pipe, route 1). Both bench-proven 2026-12-28.

## Checklist

- [x] **A. Flash recipe schema + N50 recipe + tests.** `src/control/rom_flash_recipe.py`
  (`FlashRecipe`/`load_flash_recipe`), `data/platforms/nissan-xterra-n50/rom_flash.yaml`,
  `tests/test_rom_flash_recipe.py`. Schema makes an in-Git kernel, a
  non-full-readback verify, and a missing K-line entry unrepresentable.
  (4c9a3dd, 2026-12-28.)
- [x] **B. The transport** (layer 6). `src/control/ecu_flash.py`:
  `FlashWriter` is the `AuthorizedBlockWriter` (erase + program + read back one
  erase block per call; type-checked against `AuthorizedBlockWriter[FlashSector]`),
  `resolve_flash_plan` reads the live map-selector pointer and returns the blocks
  for `active_calibration` (stock: calibration block; patched: map-slot block then
  calibration block; any other pointer refused), `SciKernelLink` / `CanKernelLink`
  carry the kernel conversation, `upload_kernel` is the K-line entry, and
  `open_sci_kernel_link` / `open_can_kernel_link` open the link for the kernel's
  build (the CAN build answers only on can0, so the upload cannot confirm it itself). The
  kernel bytes, the seed->key signer and the upload transform are **injected**, so
  nothing GPL or secret is in the module. Refused before any bus traffic, so a bad
  plan can never erase: a page size other than npkern's fixed 128 (it would refuse
  every page *after* the erase) and a sector that is not its erase block's exact
  full span (the erase would blank the rest). `KlineTransport.set_baud` / `.baud`
  added so the transport keeps `char_s` and the inter-byte gap in step with its own
  speed instead of the flasher poking its internals. Tests: `tests/test_ecu_flash.py`
  (32, against an in-memory npkern `FakeEcu` driven directly, through the CAN
  byte-pipe and through the SCI framing, incl. 134-byte extended frames and
  responsePending) and `tests/test_kline_transport.py::test_set_baud_*`. No ECU in CI.
  (Fixed on the way: `reset_ecu` treated the timeout a real K-line link raises after
  SID 11 as an error.)
  - *Proven on the bench ECU (canary-0750, 2026-12-28), read-only, first try.*
    `canary-rw/flash_dryrun.py` (off-git; imports the out-of-Git seed-key helper)
    drove the module itself with the daemon stopped: `upload_kernel` did the
    K-line entry and loaded the SCI kernel (sha checked against the value step C
    will pin), `open_sci_kernel_link` confirmed it, `read_pointer_be32` read the
    map selector as `0x0000A169` and classified the ROM **stock**,
    `resolve_flash_plan` returned exactly `block 8 @0x008000 +0x18000` with its
    slice equal to the staged image, `read_region` read all 96 KiB back
    **byte-identical** to `stock8.bin` (sha `793d9875...`), and `reset_ecu`
    rebooted the ECM, which came back `ignition_only` answering Mode 01. No erase
    and no program: `FlashWriter` is never constructed on that path, so neither
    request exists in the run. The ECM and the daemon were left as found.
  - *Measured: the SCI read path is 28x slower than it needs to be.* 96 KiB took
    135.2 s (0.7 KB/s) against 19.6 KB/s for the same read over CAN. 112.6 s of
    that (83 %) is `SciKernelLink` sleeping the vehicle profile's
    `timing.p3_min_ms: 55` before **every** request -- that gap is the *stock
    application's* requirement, and the running RAM kernel is not the stock
    application. `kflash.py` inherited the same sleep. Two independent fixes,
    both now fixed and measured, not guessed (`d8474fa9`).
  - *Fixed: 135.2 s -> 17.6 s for block 8, verified on the bench.* A sweep of
    gap x step over a known 4 KiB window (`canary-rw/kline_read_sweep.py`,
    off-git), every read checked against the staged image, found **all 63 reads
    byte-correct at every pair down to a 0 ms gap**:

    | step | 55 ms | 25 ms | 10 ms | 5 ms | 2 ms | 1 ms | 0 ms |
    |---|---|---|---|---|---|---|---|
    | 48 B | 0.71 | 1.29 | 2.22 | 2.92 | 3.59 | 3.89 | 4.24 |
    | 128 B | 1.58 | 2.55 | 3.68 | 4.31 | 4.81 | 5.00 | 5.21 |
    | 240 B | 2.34 | 3.41 | 4.44 | 4.93 | 5.29 | 5.41 | **5.56** |

    (KB/s.) `SciKernelLink.inter_request_s` now has **no default**, so the entry
    (which does need the profile's 55 ms) and the kernel (which does not) each
    state their side; the kernel's is `KERNEL_INTER_REQUEST_S = 1 ms`, 97 % of the
    achievable rate with margin for host jitter that 0 ms has none of.
    `SciKernelLink` reads npkern's extended (`00 <len>`) reply header itself, so a
    read carries 240 B instead of 59, and `read_region` takes its step from the
    link's own `max_read_step` -- **the CAN pipe stays at 48**, because a 240 B
    reply is 35 back-to-back frames out of the kernel's single mailbox and whether
    the host keeps up was never tested. Re-ran the dry run on the bench: 96 KiB in
    **17.6 s (5.5 KB/s), same sha, byte-identical** -- 89 % of the 6.25 KB/s wire
    ceiling at 62500 baud. A full_readback of the patched-truck plan (blocks 15+8,
    224 KiB) now costs ~40 s rather than ~5 minutes. CAN stays ~3.5x faster, so
    prefer it for large verifies.
  - *Carried into C:* source `MapSelector` from vehicle data, not shared code
    (candidate: a `map_selector` block in `rom_map.yaml`, which `rom_targets.yaml`
    must match); check the kernel's sha256 against daemon config before upload;
    wire `sign_seed` / `encrypt_kernel` from the out-of-Git helper; pick the link
    from `recipe.transports`; and enforce *never reset until every planned block
    has read back*.
- [ ] **C. Orchestration + control surface.** A flash job (jobs.py pattern):
  load the image from the library by sha, authorize via `nonvolatile_write`
  (operator restates image sha + ECU), run `execute_authorized_blocks` with the
  transport, full read-back verify, record the revision
  (`calibration.append_flash` / `tune_revisions`), write a flash-job sidecar
  under a new `control/` state path (add to `DAEMON_STATE_LAYOUT`). New
  `src/dashboard/routes/control/flash.py` + `src/mcp_server/write_tools/flash.py`
  (hand-written closure for confirm-gating). **Deliberately** update the
  guardrail `tests/test_nonvolatile_write.py` (currently pins that no flash
  route/MCP tool exists) and the route-table snapshot. Docs: `headless-api.md`
  (after W08), `mcp-server.md`.
- [ ] **D. Truck-ready specifics.** Flash-wear ledger (~100 erase/sector
  budget; track per sector — `reference_flash_wear`), the block-15 map-slot
  target end to end, and the truck's own `rom_flash.yaml` if it diverges. The
  **actual truck flash** is a separate operator-permissioned event, not part of
  this task.

Task-level truth is these checkboxes. `[x]` only with the code landed and the
tests named.
