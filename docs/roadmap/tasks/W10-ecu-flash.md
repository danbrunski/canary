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
- [ ] **B. The transport** (layer 6, `src/control/`). Implements
  `AuthorizedBlockWriter`: K-line entry (reuse `src/collection/kline`), upload
  the recipe's kernel (sha-checked, from config), resolve the live target
  region, erase + program over K-line or CAN, read-back verify per block. Uses
  `tx_gate.claim_ecm_session`. Unit-tested against `tools/bench_ecu_twin.py` /
  a fake bus; no real ECU in CI. The clean-room host logic proven in
  `canary-rw/kflash.py` moves here; the kernel binary does not.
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
