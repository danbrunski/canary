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

**Status (2026-12-29).** The bench ECU went stock to UpRev to stock through the
daemon, 51.5 and 52.0 s, each flash compared whole in the kernel (step F). The
truck has not been flashed by CANary. Still open: the unticked boxes in E and F.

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
- [x] **C. Orchestration + control surface.** (1ba470c9, ff203a91, fc64209e,
  eac7b03d, 594f9b0c; 2026-12-28.)
  - **C1 -- the geometry and the kernel leave the bench script.**
    `rom_map.yaml` gains `map_selector` (offset, stock and patched pointers,
    confidence, evidence) and `MapSelectorSpec` validates it, including that the
    two pointers differ and that the offset is inside the image.
    `resolve_flash_plan` reads it from the vehicle's map and **no longer accepts
    one from its caller**: `ecu_flash.MapSelector` is deleted rather than
    duplicated, so a map that declares no selector is refused instead of flashed
    against an address somebody typed into a tool. `rom_targets.yaml` needed no
    change (`check_against_targets` cross-checks image size, the checksum block
    and fuel-targets placement, none of which the selector touches).
    `config.ecu_flash` names the out-of-band kernel and pins its sha256;
    `kernel_path` and `kernel_sha256` are refused apart, because a kernel with no
    pinned hash could not be checked before being run on an ECU. Unset by
    default: an install not deliberately set up to flash cannot. Both config
    goldens updated deliberately (39 -> 40 models).
  - **C2 -- the job.** `src/control/ecu_flash_job.py` (`EcuFlashJob`), shaped like
    `RomBackupJob` rather than `jobs.py` (the plan said `jobs.py`, but
    `JobController` spawns subprocesses for analysis jobs; the real sibling is the
    thread-based, dependency-injected read job). 14 tests in
    `tests/test_ecu_flash_job.py` against the in-memory ECU, which assert the two
    orderings **from the recorded event order**, not from reading the code:
    - *Everything read-only happens before permission is minted.* Image and sha,
      kernel against its pinned hash, K-line entry and upload, plan resolution and
      the pre-flight read all precede `guard.authorize`, so the authorization's
      TTL covers the writes instead of a minute of bring-up, and a run that was
      always going to be refused is refused before it reaches a flash cell.
    - *Nothing resets until every planned block has read back.* The writer checks
      each block as it writes; the job re-reads all of them after; the reset is
      sent only when that passed.
    - **A bug the second test caught**, in the rule that matters most: the
      writer's own per-block verify raises *before* the job's verify loop, so that
      path fell through to the generic handler and reported
      `kernel_left_running: false` -- telling the operator it was safe to reset
      when a write had already been attempted. `_AttemptWatcher` now records
      whether `write_block` was ever entered, which also separates the two cases
      needing opposite advice: an interlock refusal *between* blocks has written
      nothing, while a failure *inside* the writer leaves a calibration of unknown
      state. In that case the kernel is deliberately left running -- it is the
      only thing that can re-flash the block -- and the sidecar, the audit record
      and the operator-facing detail all say so.
    - Adds the `ecu_flash` ECM session holder and `daemon.flash_jobs_dir`
      (`control/flash_jobs`, scoped per vehicle): one JSON sidecar per attempt,
      written whatever the outcome, so a flash that failed is never only in
      memory.
  - **C3 -- the surface.** `src/dashboard/routes/ecu_flash.py`: `GET` (state +
    every precondition with its own verdict), `POST` (202, or 409 naming every
    refusing precondition) and `GET .../history`. 12 tests in
    `tests/test_ecu_flash_routes.py`. `POST` requires `confirm_image_sha256` and
    `confirm_ecu`, both with no default and neither derivable from the rest of the
    body. **No cancel route**: a flash is interruptible only in the way that makes
    a module unrecoverable.
    - **No MCP tool, deliberately against this plan.** The plan called for
      `src/mcp_server/write_tools/flash.py` with a hand-written confirm-gating
      closure. Building it would have invented a mechanism that exists nowhere in
      `write_tools/`, exceeded the read side's precedent (`/control/rom/backup`
      has no MCP tool at all, W08.7), and -- the actual objection -- let an agent
      supply both the request *and* the confirmations that exist to check it,
      making the one check whose whole purpose is to be performed by somebody
      looking at the hardware into a formality. `docs/mcp-server.md` records it as
      an explicit absence rather than an oversight. *Reversing this is an operator
      decision, not an implementation detail.*
    - The guardrail in `tests/test_nonvolatile_write.py` changed from "no flash
      route exists" to a **tighter** claim: the only mutating flash routes are the
      ones the module declares, both confirmations are required fields, and no
      file anywhere under `src/mcp_server` names the job, the route or the
      authorizer.
    - `tests/fixtures/scope_config_golden.json` was extended **by hand** with only
      `daemon.flash_jobs_dir`, after confirming it was the sole difference across
      all 12 entries. That fixture records what `scope_config` returned *before*
      the package split, so regenerating it would have quietly re-baselined every
      value it exists to pin; the docstring now says so and names what was added
      this way.
    - *Caught by the suite, both real rules:* a test module is not a library
      (`test_source_rules.py`), so the fake npkern ECU moved to
      `tests/ecu_flash_builders.py` under public names; and every route registrar
      takes exactly `(app, ctx)` (`test_app_context_wiring.py`), so the job comes
      from `app.state.ecu_flash_job` the way the ROM editor's images come from
      `app.state.rom_library`.
  - *Carried into D:* **no job is constructed yet, so no flash can be started
    from the product.** Entering the bootloader needs the GPL kernel's own
    encryption and the ECU's SecurityAccess keyset, neither of which is in this
    repository; the routes answer with that reason, distinct from "no kernel
    configured", rather than 404ing as if the feature were missing. How those two
    reach the daemon (a configured helper module? an `app.state` provider set by
    an out-of-tree entry point?) is the first open question in D, and it is an
    architecture decision, not a wiring detail. Also: `canary-rw/flash_dryrun.py`
    on the bench Pi still references the deleted `ef.MapSelector` and must read
    `rom_map.map_selector` before the next bench run.
- [x] **D. Reachable, budgeted, and honest about which ECU it is for.**
  (a41acc10, 028a491a, 9c8d4e4b, 27d82cff, fd314150; 2026-12-28.) Done:
  - **The job is built, so a flash can actually start.**
    `config.ecu_flash.entry_provider` names the out-of-tree callable that enters
    the bootloader and uploads the kernel; `src/control/ecu_flash_entry.py`
    resolves that one dotted path and nothing else (no registry, no search, no
    discovery). A provider that is configured but will not load is *named*, not
    swallowed, because reporting "this install cannot flash" for a typo in the
    one field that decides whether flashing is possible is the wrong failure.
    `build_flash_job` wires the real daemon components, including
    `read_flash_signals` -- the production `SignalReader`
    `nonvolatile_write` has been waiting for since H03, read fresh when
    permission is requested and never cached, because a stale 12.6 V is
    precisely what it must not accept.
  - **The erase budget is enforced.** `src/control/flash_wear.py`: a ledger at
    `control/flash_jobs/erase_cycles.json`, checked before permission is minted,
    refusing at `ecu_flash.erase_cycle_budget` (default 100). The pre-ledger
    count is seeded from the recorded tune history as an explicit lower bound.
    *Which* sectors a flash spends is platform data (`rom_flash.yaml`
    `wear.erase_sectors`, required), not a constant in code.
  - **MCP tools** `get_ecu_flash_status`, `get_ecu_flash_history` and
    `start_ecu_flash` (operator decision 2026-12-28, reversing C3's deliberate
    omission). The objection is recorded rather than dropped: called from MCP
    the agent supplies the request *and* the confirmations, so the gate compares
    a transcription, not an independent check. Bounded and pinned by
    `test_nonvolatile_write.py`: the tool reaches the ECU only through
    `POST /control/ecu/flash`, nothing under `src/mcp_server` imports the job,
    guard, authorizer or writer, and both confirmations are required parameters.
    The failure it opens is "wrote the wrong image", not "flashed a moving
    truck".
  - **Three refusals found by checking the bench path end to end**, all before
    any erase:
    1. *An image built for a different calibration layout.* The plan came from
       the live map selector and the image was sliced at those addresses, with
       nothing checking the image was built for that layout. The selector word
       lives in the program area -- in neither sector a calibration flash writes
       (a test pins that) -- so the same word inside the image states which
       layout it was built for. Flashing a stock-layout image onto a patched ECM
       would write the block-15 map slot from bytes the image never populated,
       and the ECM would come up reading erased flash as its fuel map.
    2. *A planned block whose image bytes are entirely `0xFF`*, independently of
       the layout agreeing.
    3. *A map that does not describe the ECU on the bus.* The job reads the
       ECU's calibration id and refuses unless `rom_map.calibration_ids` lists
       it.
- [x] **D-remaining: what still stands between this and a bench flash.** Closed
  by the bench flashes of 2026-12-29 (step F): the `1ZS02C` map, the entry
  provider and the bench Pi's config all exist, and `rehearsal: true` on the real
  route is the read-only dry run, so the off-git `flash_dryrun.py` (items 4 and
  5) is retired rather than repaired. What follows is what was open on 12-28; a
  conversion (step E) then made flashing a truck ROM onto the bench the right
  task after all.
  The goal is to flash one of the recent tuning ROMs onto the bench ECU
  (canary-0750) and ultimately the truck. Checking the path found that this is
  **not only a tooling gap**:
  - **The bench ECM is a different program.** It reports `1ZS02C`; the shipped
    N50 map describes `1ZS44A00000` only. `canary-rw/kbridge` already found the
    consequence on 2026-12-28: on the bench the live fuel table is the **block-8
    cal copy at 0xA169**, while the truck's ZS44A keeps its targets in a
    **block-15 map slot** (the bench's slots are blank `0xFF`). The same map
    cannot be right for both, and the new calibration guard refuses the
    mismatch rather than writing the right bytes to the wrong places.
  - So **"flash a truck tuning ROM onto the bench" is the wrong shape of the
    task.** The right one: the tune is a *surface* (the AFR correction over
    rpm x BFS), and it is applied to whichever ROM the target ECU actually runs
    -- which is exactly what `canary-rw/kbridge.py` does, and what it already
    proved end to end on the bench (33 cell edits, flashed, verified, reverted).
    What is missing is doing that *through the product* instead of the bench
    tool.
  - Open items, in the order they unblock a bench flash:
    1. **A `1ZS02C` rom_map** (a bench profile under `data/`, or
       `calibration_ids` extended only if the layout is genuinely shared -- it
       is not, so a separate map). Until it exists the product refuses, which is
       correct.
    2. **The entry provider module**, off git on the bench Pi, exposing
       `build(config) -> (transport, kernel_bytes) -> KernelLink`. The pieces
       all exist in `canary-rw/` (`unlock.py`, `scode.json`,
       `npk_SH7058.bin`, and `encrypt_kernel` from `flash_dryrun.py`); it wraps
       `src.control.ecu_flash.upload_kernel` + `open_sci_kernel_link`. This is
       the only reason `can_enter` is false on every install.
    3. **`ecu_flash:` in the bench Pi's config** (kernel path + sha +
       `entry_provider`), and the image in that Pi's ROM library.
    4. **`canary-rw/flash_dryrun.py` still references the deleted
       `ef.MapSelector`** and must read `rom_map.map_selector`.
    5. Then a **read-only dry run through the product's own route** (`GET
       /control/ecu/flash` showing all preconditions green) before any write.
  - **The flash itself is a separate, separately-permissioned event** -- bench
    first, truck after, each asked for in those words at that time. Nothing
    above is that permission.

- [x] **E. Two formats, detected, and the write that switches between them.**
  (d02ecfe3, eba5abb0) The operator's goal, stated 2026-12-29: load a recent
  UpRev tune onto the bench ECU, revert that ECU to stock, and on the truck
  flash a format of our own and revert it to UpRev -- with the application
  detecting which format it is in and deciding whether the intended operation
  is safe. *Closed 2026-12-31: every item below is done. The bench half ran on
  2026-12-29; putting our format on the truck is W12.E2.*

  **The measurement that shaped it** (laptop diff of the real images,
  2026-12-29: the bench's `1ZS02C-bench-cdec70b9.bin` against
  `ZS44A-Tuned-20261226-4.OsirisROM`, decoded):

  | | |
  |---|---|
  | Boot sectors 0-7 | **byte-identical** -- the same program base the bench M3 notes read off the reset vectors (0x261C boot, 0x21C24 app) |
  | Differ | **6 of 16 sectors**: 8 (1,729 B), 9 (20), 10 (42), 11 (68), 14 (747), 15 (9,455) |
  | Identical | 0-7, 12, 13 |
  | Selector @0x055EC4 | bench `0x0000A169` (stock), tune `0xFFFFB260` (patched) |

  The small diffs in 9/10/11 are UpRev's patch hooks and the selector literal;
  14 is its patch code (the `UpRev` banner block at 0x0DE000); 15 the map
  slots. So a conversion is **not a one-word selector write** -- the patch is
  code, not a pointer -- but it is also not a whole-flash rewrite: ten sectors
  including all of boot are untouched, cost no wear, and cannot be damaged.

  - [x] **Format detection, read-only and kernel-free.**
    `src/analysis/rom_format.py`: one classifier for the selector word wherever
    it is read (file, live ECM, running kernel), `stock` / `patched` /
    `unrecognised`, plus `classify_intent()` naming what writing one onto the
    other would be (`calibration` / `conversion` / `unclassified`). The write
    path already refused a mismatch, but only *inside* a flash attempt behind a
    kernel upload. `tests/test_rom_format.py` (19).
  - [x] **The map for the ECU on the bus.** `RomLibrary.map_for_calibration()`,
    the counterpart of `map_for()` for a file. The flash path loaded the active
    profile's map and refused every ECU it did not name -- right for the truck,
    wrong for every other module. `tests/test_rom_map_lookup.py` (+6).
  - [x] **The conversion plan.** `ecu_flash.plan_image_equality()`: make this
    flash equal this image, writing only the erase sectors that differ from a
    full read taken first. Refuses a differing protected sector, a difference
    outside every declared erase sector (the write would report success and
    leave the flash *not* equal to the image), and nothing differing at all.
    Order is ascending address with the checksum-word sector last, so an
    interrupted conversion leaves an image whose checksum does not match its
    contents rather than one that claims to be valid.
    `tests/test_flash_conversion.py` (24).
  - [x] **`protect:` in `rom_flash.yaml`, required.** The N50 protects boot
    (0-7): the code that answers SecurityAccess and accepts the kernel upload
    sits behind it, so erasing one puts the only way back out of reach and
    canary-0750 has no boot-mode recovery. Costs nothing -- all eight are
    identical between the two images. `tests/test_rom_flash_recipe.py` (+6).
  - [x] **The job and the route.** `operation: active_calibration |
    whole_image`, defaulting to the one that cannot change which program runs;
    `whole_image` also requires `confirm_operation: whole_image`. The job reads
    the module's whole flash and **stores it in the ROM library as the way back
    before the plan exists** -- a store that fails refuses the flash rather
    than leaving a module converted with no return path.
    `tests/test_ecu_flash_job.py` (+8), `tests/test_ecu_flash_routes.py` (+4).
  - [x] **The MCP tool cannot reach it.** `start_ecu_flash` takes no
    `operation`, pinned in `tests/test_nonvolatile_write.py`: a wrong image on
    a calibration flash leaves a running ECM with wrong tables, a wrong image
    on a whole-image flash can leave one that does not start, which is a bigger
    step than the operator took when they asked for that tool.
  - [x] **The bench ECU's own map.** `data/5n1an08w28c539868/rom_map.yaml`
    (slug = `slugify(VIN)`, what the bench Pi registers for
    5N1AN08W28C539868). Identity, checksums, erase geometry, regions and the
    selector, every fact re-read from the 2026-12-28 image on 2026-12-29
    before it was written. **No tables**, deliberately: a conversion needs
    none, and MAP-NOTES holds the factory offsets back until a deliberate
    single-change edit confirms each on *this* module -- a table added without
    that is a guess wearing a schema, and the ROM Editor would then take edits
    to it.
  - [x] **The round trip, on the real bytes.**
    `tests/test_flash_conversion_roundtrip.py` runs the job end to end against
    the bench module's actual flash and a real tuning ROM decoded from its
    Osiris container (fake ECU, everything else production code):
    tune on, stock back, byte for byte, with boot never erased. It writes
    sectors **9, 10, 11, 14, 15, 8** in that order (checksum words last) and
    the module returns to `cdec70b9...`. The map follows the calibration the
    module reports -- bench map going out, truck map coming back -- which is
    what `map_for_calibration` is for. Skips where the operator's files are
    not on the machine.
  - [x] **E-remaining: what the bench test needed that is not in this repo.** On
    canary-0750 since 2026-12-29: the entry provider (`bench_entry.py`, off git),
    `daemon.rom_map_lookup: calibration_id` (without it the revert is refused
    after the conversion succeeds, because the module then reports the other
    program's calibration) and both images in its ROM library.
  - [x] **The conversion and the revert, on hardware** (2026-12-29, step F). One
    erase on each of six sectors per direction. The request is `POST
    /control/ecu/flash` with `operation` and `confirm_operation: whole_image`, the
    image's sha twice, and `confirm_ecu` naming what the module reports *now*:
    `1ZS02C00000` going out, `1ZS44A00000` coming back. `rehearsal: true` stops it
    before the first erase.
  - [x] **A kernel-free format check on the live bus** (2026-12-29).
    `POST /control/ecu/format` and the MCP tool `read_ecu_format` read the four
    selector bytes with plain `10 85` / `10 FB` / `23`
    (`src/control/ecu_format.py`), at the address in the map that names the
    calibration the ECU reports; with no such map they refuse. The read is
    `RomBackupJob.read_memory`, so it has the backup's preconditions, session and
    release, and the two exclude each other. On the bench: `stock`, `0x0000A169` at
    `0x055EC4`, 0.53 s, four times of four, with polling back after each. After a
    daemon restart it refuses until the calibration id has been read (49 s here).

- [~] **F. Review of steps A-E (2026-12-29).** Everything below was reproduced
  against the fake ECU or the production gate class before anything ran on
  hardware; the bench items below say where they did.
  - [x] **A link failure during a write was reported as "nothing written".**
    Only `KernelFlashError` was treated as a failed write, and a K-line timeout
    is a plain `RuntimeError`: cut after one erase and 5 of 1,792 pages, the job
    reported `kernel_left_running: false`, `blocks: []` and no warning against a
    reset. The final read-back had the same hole. The ending is now decided from
    `_Progress` (what was erased and verified), never from the exception type.
  - [x] **A refusal after the kernel upload left the ECM in the kernel**,
    answering nothing, with nothing saying so. Every ending that touched no
    flash now sends the restart and says it did. `tests/test_ecu_flash_job.py`
    ("what each ending leaves the ECM running").
  - [x] **A restart is never sent onto an earlier run's half-written flash.**
    `UnverifiedWrite` (`flash_jobs/unverified_write.json`) names the sectors at
    risk from before the first erase until they verify, across runs and daemon
    restarts. A later flash clears it only if it covers every one of them; a
    whole-image flash always does, because its plan comes from a full read.
  - [x] **The CAN kernel link took `7F xx 78` (still working) as the final
    reply**, so an erase answered that way would have read as refused. It now
    waits it out like the K-line link. Whether the CAN kernel build sends one
    was not checked on hardware.
  - [x] **`confirm_ecu` was compared with itself**, so any text passed. It is
    compared with the calibration id the module reported.
  - [x] **An image whose checksum words do not hold is refused** before entry,
    and so is a whole-image flash whose layout classifies as `unclassified`
    (it was named and then written anyway).
  - [x] **Nothing stopped a restart or an update during a flash**, and the
    K-line collector could transmit on the flasher's wire.
    `restart_canary.sh` refuses, `--force` included; the updater refuses; the
    collector gives up the whole line, sniffing included.
  - [x] **The tune history recorded the calibration that was just replaced**
    after a conversion, and each flash CANary made was charged to the wear
    ledger twice after a restart.
  - [x] **A vehicle with a tune history but no `rom_flash.yaml` lost its whole
    dashboard** at start-up; now only the flash's `recipe` precondition fails.
  - [x] **The gate could not authorize any real flash** (fixed by operator
    decision, 2026-12-29). It demanded OBD data under 5 s old at authorization
    and before every block, and by then the RAM kernel has replaced the program
    that answers OBD. The tests injected 0.1 s-old signals, so none saw it. Now:
    the full rule set runs immediately before the kernel upload
    (`check_before_entry`) and is carried forward with its age in the audit log
    (`PreEntryEvidence`, at most `max_pre_entry_age_seconds`, judged before the
    first erase only); at authorization and before every block the kernel must
    answer, 12 V is read live, and any engine or road speed heard since
    entry refuses. Speed nothing broadcasts is recorded as
    `speed_rechecked: false`, never as zero. The flash tests' fake ECM now goes
    silent when the kernel is up.
  - [x] **The gate read its live values from disk.** The Parquet files are
    flushed every 5 s, the gate's own age limit, so at a random instant the 12 V
    reading was too old 2 % of the time and OBD speed 7-61 % (three sessions).
    A conversion rechecks five times, so about one in ten would have stopped
    half-written on that alone. It reads the daemon's memory now (0.1 s and
    0.67 s between samples). Broadcast speed was also compared as raw counts of
    0.1 km/h.
  - [x] **The UPS rules are gone** (operator, 2026-12-29). Nothing ever produced
    `runtime_seconds`, so `ups_runtime_unknown` refused every write on every
    install, and CANary-PWR reports no state of charge by design (its hold-up
    bank is ~25 s, not a battery), so `ups_soc_unknown` always refused on the
    truck. Both watched the wrong supply: the ECM runs from the vehicle battery,
    which the UPS does not back up. The charge is still written to the audit log.
    Accepted risk: a Pi that loses power mid-write leaves the ECM half-written.
    Configs that still set either key load, with a warning.
  - [x] **A falling-voltage forecast was tried and not built.** Projecting the
    pre-write drop to the end of the write, replayed over ten stored key-on,
    engine-off stretches (200-1583 s), missed every real fall below the floor (6
    of 6 for a 60 s write) and refused healthy windows instead: voltage drops
    right after key-on, then settles. The battery floor, read live before
    every block, is the check.
  - [x] **The battery floor is 11.5 V, not 12.0** (operator, 2026-12-29). 12.0 was
    inside the normal range: over 19 stored key-on, engine-off sessions the truck
    read 11.8-12.4 V, dipped below 12.0 in 11 and below 11.5 in one. The ECM's
    own firmware refuses to unlock below 10.48 V.
  - [x] **The truck's 12 V sense gates a write uncalibrated** (operator,
    2026-12-29: "we don't need to test the truck against the meter... whatever
    gate is stopping that, remove it"). Withholding rev 2.1's sense until
    `gain_trim` was measured did not make a write careful, it made it
    impossible: the sense was held back and the only source left, the ECM's own
    reading, is one `VOLTAGE_SOURCES_DURING_A_WRITE` cannot accept, because it
    stops with the program the kernel replaces. The truck has in fact been
    reflashed many times. The margin absorbs the error: ±1.6 % at the 11.5 V
    floor is ±0.18 V, a fifth of the ~1.0 V the floor already carries over the
    10.48 V at which the ECM's own handler refuses to unlock, and the practical
    alternative is the no-monitoring-at-all that every UpRev flash has had.
    Readings stay marked `calibrated: false`, and measuring `gain_trim`
    (`data/hat_adc_rev2_1.yaml`, open item 23) is still worth doing — it is
    simply not a precondition. `VOLTAGE_SOURCES_DURING_A_WRITE` is unchanged and
    pinned by a test: that one is physics, not policy.
    **Checked against the ECM instead of a meter** (stored truck sessions
    2026-12-25 to 12-28, each `CONTROL_MODULE_VOLTAGE` paired with the nearest
    `SUPPLY_VOLTAGE` within 0.5 s). Engine running, 24 sessions: the per-session
    median difference is -0.10 to +0.05 V at about 13-14 V. Key on, engine off, 21
    sessions, 6,681 pairs: the sense reads 0.06-0.16 V *below* the ECM in
    19, level in one, and 0.32 V below in one (`2026-12-27T021526`). So the
    divider is wired and scaled right, and where it is wrong it is low, which can
    refuse a flash the ECM would accept but not pass one it would not.
    That one session was a real dip, not a sense error (bench session,
    2026-12-29): the PWR board's separate ADC followed the same ~0.7 V dip within
    0.085 V, and the ECM reports its voltage about once a second in 0.08 V steps.
    **What the sense reads is the HAT's branch of the 12 V wiring**, not the
    battery or the ECM's own pin; the stored data does not support a resistance
    for that branch.
  - [ ] **On the bench, optional: does the Pi's own current explain the offset?**
    Vary the Pi's load at a fixed supply and read the sense against the supply.
  - [x] **A second ECM's flash stopped at bring-up for want of a file**
    (canary-0750, 2026-12-29; nothing written). `kline.yaml` was only in the
    truck's profile directory, so profile `5n1an08w28c539868` had none. It is now
    the N50 platform's (`data/platforms/nissan-xterra-n50/`), and `scope_config`
    resolves `daemon.kline_profile` to a profile's own file or its platform's, so
    every reader gets it. An override in `canary.yaml` could not have fixed it:
    scoping puts the profile name into that path too. Every start check had
    passed, so there is now a `kline` one, which loads the same file the entry
    will. Tests: `test_vehicle_platforms.py`,
    `test_missing_kline_facts_refuse_the_start_not_the_bring_up`,
    `test_the_kline_check_reads_the_file_the_entry_will`.
  - [x] **A rehearsal** (`rehearsal: true`, 2026-12-29): the same request up to
    the first erase, then a restart. The daemon's own job had never sent the ECM
    a byte (`canary-rw` and the ROM backup prove other paths), so the first real
    flash would also have been the first test of the entry, the upload, the reads
    over the kernel link, the evidence age and the restart. It grants no
    permission and builds no writer. Refused for a repair and while a write is
    unverified, because it ends in a restart. The confirmations, the image's
    layout and the library for the way back are now also checked before the
    entry instead of after the full read. Tests: `test_ecu_flash_job.py`
    (rehearsal section), `test_only_a_request_that_says_rehearsal_is_one`.
  - [x] **What the bench's audit log showed** (2026-12-29). Every event was
    recorded twice, by the job and again by the publisher it calls; once now. The
    same call could also raise out of a run's ending (a full disk), leaving the
    job "running" and the ECM claimed for good; it is logged instead. The
    failed attempt did release its claim, 1.5 ms later. `passive: true` in the
    `pre_entry` record is the flash's own claim, taken before that last look;
    the `passive` start check asks about the operator's switch. The sidecar and
    state now carry `phase_seconds`, with the full read as its own `read` phase.
  - [x] **On the bench: a rehearsal over K-line** (canary-0750, 2026-12-29
    19:17Z). Passed: blocks 9, 10, 11, 14, 15, 8 planned, nothing written, the
    ECM back on OBD with no key cycle, session released, polling resumed. It took
    **336.6 s**: bring-up 13.8, the full read 187.8, and a second read of the
    six sectors 135.0, whose result was logged and compared with nothing. Hence
    the next item.
  - [x] **The flash path's wasted time** (operator, 2026-12-29: "remove the
    inefficiencies, use CAN path"). Measured on canary-0750 before the change,
    with the kernel loaded and no flash command sent:

    | step | before | after |
    |---|---|---|
    | kernel upload, 124 blocks (K-line) | 12.7 s, 55 ms gap | 6.35 s, 5 ms gap |
    | what the module holds vs the image | 188 s full read | 1.2 s CRC compare |
    | second read of the planned sectors | 135 s | removed |
    | one page-sized request (CAN) | 41 ms, 2 ms a frame | 5.7 ms, 0.2 ms |
    | read rate (CAN) | 19.3 KB/s, 48 B | 25.1 KB/s, 240 B |

    - *The compare* is npkern's own `BE 03`, which its host tool uses for the same
      purpose: CRC16 per 256 bytes, computed from flash. `FlashCompare` can only
      be built by showing that it accepts bytes just read and refuses them
      altered. It replaces everything the full read decided: boot and uncovered
      differences refuse, which sectors differ, an earlier write proven complete.
    - *The verify* is the kernel's byte-for-byte check of each page as it programs
      it, the compare of each sector before the next erase, then the whole flash
      (`whole_image`) or the written sectors before the restart. The recipe's
      `verify.full_readback` is now `verify.method: kernel_crc16`.
    - *Blank pages are not programmed.* 1,477 of 5,888 going to UpRev and 1,558
      coming back; the sector compare covers them.
    - *The CAN link* waits when can0's 10-frame queue is full instead of failing
      with half a request sent, and filters for the kernel's frames.
    - 5,000 page-sized requests ran at the new gap without a loss.
  - [x] **A backup is advised, not taken** (operator, 2026-12-29: "the tool should
    warn the user that an existing backup should exist", "but not block on it").
    Replaces step E's rule that a conversion first stores its own way back.
    `RomLibrary.backup_for` finds an intact image for the calibration the ECU
    reports, never the one being written; `warnings` carries its absence in the
    status, the reply, the sidecar and the audit log, and refuses nothing. The
    one repair whose record is unreadable still reads the module out first.
    The bench's backup is `cdec70b9...`: read twice by independent paths with one
    sha, and the kernel's CRCs agreed with it for all 1,024 KiB.
  - [x] **On the bench: a rehearsal over CAN** (canary-0750, 2026-12-29 19:53Z,
    `145b486b`, kernel `6a4c967b...`). **11.7 s** to where the first erase would be:
    bring-up 11.0, compare and plan 0.7. The same six blocks as over K-line,
    nothing written, the ECM back on OBD with no key cycle, 12 of 12 checks green
    again. Inside the daemon the entry took 9.8 s, against 7.4 to 8.7 with the
    daemon stopped.
  - [x] **On the bench: stock to UpRev** (canary-0750, 2026-12-29 19:55Z, asked
    for by the operator): ZS44A-Tuned-20261228-2 (`a9a02423...`), CANary's first
    flash through the daemon. **51.5 s**: bring-up 8.9, compare and plan 0.7,
    write 40.4 (736 KiB erased, 551 KiB programmed), whole-flash compare 1.5. The ECM reset
    itself, answers `1ZS44A00000` to Mode 09 04 with no key cycle, and sends the
    same seven broadcast ids at the same rate. Wear 1 of 100 on each of the six.
    An independent read-back through the ECM's own program, 586 s with no retry,
    hashed to the image exactly.
  - [x] **The old calibration id outlived the flash.** The daemon kept
    `1ZS02C00000` from before the write until its next refresh, up to five minutes
    later, and the next flash takes its map and `confirm_ecu` from that id. A
    run that attempted a write now forgets it before polling resumes, and the poll
    loop reads it again at its next window. A repair never used it.
  - [x] **A converted ECM could not be entered again.** The first revert was
    refused before anything was sent to flash: `27 01` -> `7F 27 11`. UpRev's patch
    moves SecurityAccess from sub-functions 01/02 to 03/04, and the entry knew only
    01. `rom_flash.yaml` now lists both (`security_levels`) and the entry asks the
    next one on that refusal alone. The truck runs the patched program, so this
    would have stopped its first CANary flash too.
  - [x] **On the bench: back to stock** (2026-12-29 20:15Z, `0f12e062`, asked for
    by the operator once the tuned flash verified). **52.0 s**: bring-up 9.8, plan
    0.7, write 40.1, whole-flash compare 1.5. The ECM reset itself, answers
    `1ZS02C` to Mode 09 04, sends the same seven ids at the same rate and stores
    only the bench's baseline codes. The daemon had the new id 18 ms after the
    flash ended. Wear 2 of 100 on each of the six by the ledger, which does not
    count the erases of sectors 8 and 15 made by hand on 12-28.
    An independent read-back through the ECM's own program, 585 s with no retry,
    hashed to the backup exactly and was stored as verified.
  - [x] **A backup of a converted ECM was stored as unverified** (fixed
    2026-12-29). Its integrity check used the active profile's ROM map, which does
    not list the other program's calibration (`no map definition for calibration
    1ZS44A00000`). `store_image` now looks the map up from the image itself. Run
    over the three images on the bench Pi, both tuned ones went from unverified to
    verified and the stock one is unchanged. Found with it: a calibration that two
    maps name made the library refuse the image *after* the ten-minute read, so the
    read was lost. The `recipe` precondition refuses that before it starts.
  - [x] **A repair operation finishes a write that stopped part-way**
    (`operation: repair`, 2026-12-29). It refuses unless
    `unverified_write.json` exists, takes its target from the image that record
    names (the request must agree, and may only name one itself when the record
    is unreadable), reads the module's whole flash, writes what the failed write
    left unfinished, and clears the marker.
    A flash that already equals the image erases nothing: the failed run had
    written all of it and only failed to read it back. Protected-sector and
    uncovered-span refusals are unchanged, and an unclassified layout is
    expected rather than refused, because a write that died in the selector's
    sector leaves exactly that. After a failure the job holds the ECM session, so
    OBD polling cannot talk over the repair that is owed.
    Two operator decisions made it possible (2026-12-29):
    - **Stationary is attested, everything else measured.** The ordinary gate
      refuses every repair, because the module that would show the vehicle is
      stationary is the broken one — "gate-required" was no safe default, it
      was a feature that could never run. `attest_before_entry` takes the
      operator's own words; the engine must still not be running on the
      broadcast, any speed ever heard must be zero (no age limit: a real failed
      flash began stationary, and after a daemon restart there is no reading at
      all), and 12 V must be above the floor from the HAT's own sense. The
      attestation counts **only while the module is silent** — with fresh OBD
      the full rule set runs and the words are ignored, since an unverified
      write can sit on an ECM that still runs its engine. `PreEntryEvidence`
      carries `attested_by`, and `authorize` refuses it unless the request is a
      repair, so attesting cannot stand in for a check a write could have made.
      The audit says `stationary_measured: false`.
    - **A repair may erase past the wear budget**, recorded in the ledger and
      named in the outcome, rather than leave a module half-written: a worn
      sector is a risk, a half-written ECM is a certainty. The override is the
      repair's alone and covers only the sectors its plan needs.
    Tests: `tests/test_ecu_flash_job.py` (repair finishes the erased sectors; a
    module that never answered OBD; an already-matching flash erases nothing;
    nothing to repair; no attestation; a different image refused; the wear
    override and that an ordinary flash still refuses), and
    `tests/test_nonvolatile_write.py` (attested evidence refused for an ordinary
    write; the same window authorizes a repair; attestation ignored with fresh
    OBD at rpm 800; a measured check yields evidence good for anything; empty
    attestation; any speed ever heard; no speed at all; the ECM's own voltage;
    a flat battery; the audit wording). **Not run on hardware.**
  - [x] **Review of the repair** (2026-12-29), each fault reproduced by a test
    before it was fixed:
    - A failed flash kept the `ecu_flash` claim, which `restart_canary.sh`
      (`--force` included) and the updater read as a flash in progress. Both
      would have refused until a repair succeeded, including the update that
      fixes the repair. It now holds `ecu_repair` instead.
    - A repair of a failed *calibration* flash wrote every sector that differed
      from the image, so it could finish as a conversion nobody asked for, and
      could refuse over a boot sector that flash never looked at. The marker now
      records `whole_flash`, and a repair stays inside the write that failed.
    - With an unreadable marker, an image of unknown layout, or one no ROM map
      describes, was written and the ECM restarted onto it. Both now refuse, the
      map comes from the image (a silent ECM names none), and the module's
      current flash is stored first.
    - A repair that found everything written did not record the revision, and one
      refused before entry audited a session hold it never took.
    - `GET /control/ecu/flash` now carries `repair_owed`, and the failure text
      names the operation.
  - [x] **Rejoin a CAN kernel after a daemon restart** (2026-12-29, on the bench,
    nothing erased or written). Restarting the daemon with the kernel running
    failed in two ways, and a repair would have been impossible after either:
    - *The kernel hung.* Polling goes out on `0x7DF`, the id the kernel listens
      to. It took the bytes for the start of a message, has no timeout, and
      answered none of eight `81` requests. `CanKernelLink.resync` sends 266 bytes
      of `55`, which end any message and cannot begin one: 80 of 80 cut-off
      messages cleared with 0.15 s to settle (22 of 25 with 0.05 s; the code waits
      0.3). `open_can_kernel_link` does it once before it decides there is no
      kernel.
    - *The wrong vehicle was served.* The kernel answers no VIN request, so the
      start fell back to the `vehicle:` block, which on the bench Pi names the
      truck, and there no repair was owed. A start that reads no VIN now serves the
      vehicle whose flash never verified (`resolution.how: unverified_flash`). A
      VIN that is read still wins.

    The start also takes the `ecu_repair` hold again before any collector exists
    (`src/control/unverified_write.py`). Repeated with a hand-placed marker: the
    bench ECU's profile, `repair_owed` filled in, one VIN request on the bus and no
    polling. The kernel was then jammed on purpose, rejoined on the first try, and
    the flash still equaled stock. The K-line kernel has the same parser and no
    such recovery; only a flash transmits there.
  - [x] **An unreadable wear ledger refuses a flash** (operator, 2026-12-29). It
    read as zero erases and the next save replaced it. Now only a missing file is
    empty: a damaged one is never written to, and the `flash_wear` precondition
    names the file and what to do (restore it, or move it aside to count again from
    the tune history). A repair still goes ahead, and a count that fails during a
    write does not stop the write; both say in the outcome what went uncounted.
  - [x] **The K-line sniffer takes a moment to close its port** after a flash
    claims the line, so an entry provider that opens the port at once can fail
    bring-up. Nothing is written when it does. The bench provider now retries a
    busy port for 6 s at 0.4 s intervals and names the collector and the ECM
    session in the refusal (off-git, on canary-0750, 2026-12-29).

Task-level truth is these checkboxes. `[x]` only with the code landed and the
tests named.
