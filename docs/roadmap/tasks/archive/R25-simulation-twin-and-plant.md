# R25 — Simulation, twin and plant analysis: one pipeline, one kit, split files

> Archived 2026-12-31: every item is done. "Nothing here has been implemented" below
> dates from the review; each item carries its own evidence.

Part of the 2026-11-12 review ([R22](../R22-refactor-README.md)). Scope: the
simulation half of `src/analysis/` (`sim_*`, `twin_*`, `paired_scenarios`,
`plant_validation`, `fuel_plant*`, `engine_dynamics`, `ecu_*`, `target_phi*`,
`rom_*`, `change_evaluation`, `candidate_promotion`, `artifact_lineage`, the
`*_evidence` minters), `tools/rom_sim.py` and `rust/`. Structure, duplication
and efficiency only; the physics of these models is [M01](../M01-physics-model-accuracy.md).
Counts are review snapshots; locate code by symbol. Nothing here has been
implemented. Shared acceptance rules are in R22.

**Context.** R01–R21 did not cover this half (only R11 touched it, and its
time-lookup consolidation is in use). It was written quickly through E05–E09
and it shows one pattern throughout: a second module needs something the first
keeps private, and imports the underscore name. There are 23 such imports
(`sim_montecarlo` → `paired_scenarios` 10, `plant_validation` →
`fuel_plant_eval` 6, `sim_cells` → `paired_scenarios` 4, `target_phi_stream` →
`target_phi` 2, `paired_scenarios` → `rom_effects` 1). Most items below end by
making one of those a public name with one owner.

The cross-cutting copies found here (the reasoned-refusal exception, `_Strict`,
load-YAML-and-hash, canonical hashing, `_aware`) are in
[R24](R24-shared-primitives.md) and are prerequisites for R25.2 and R25.5.

**Persisted hashes.** Design, contract, rules and evidence hashes are stored.
Any item that moves a model or a serializer needs a fixture proving the hash
did not change.

- [x] **R25.1 `run_paired` runs the whole ECU chain eleven times per point.**
  `paired_scenarios.run_paired`: inside the loop over points, each point with
  a λ delta runs
  `for case in cases.values(): cp = _pair_point(kit, stages, sides, point, stfts, {**overrides, **case})`.
  `_pair_point` calls `_ecu_chain` for both sides (the ROM table lookups) and
  then the fuel chain. The Xterra profile has ten sensitivity cases, and the
  ECU chain does not depend on plant overrides, so ten of the eleven ECU
  evaluations per side repeat the first. `sim_montecarlo._build_cache` already
  has the right shape (ECU once per combination, plant vectorized per draw).
  - [x] Profile `run_paired` on a 100-point grid design first; record the
    split between ECU chain and plant. *(2026-11-13, HEAD a154a241, cProfile,
    10x10 `design grid` 91169e3b… on ZS44A-20260920 → 20261004, 99 of 100
    points carry a λ delta, 1,090 `_pair_point` calls = 1 + 10 cases per
    point.)* Of 4.13 s profiled: ECU chain (`_ecu_chain`, 2,180 calls) 0.41 s
    (10 %); pulse stage (`stated_pulse`, 2,178) 0.45 s (11 %);
    `plant_parameters` (2,178) 0.24 s (6 %); the plant the remaining ~72 %,
    and most of that is not the kernel: per call, building the one-row sample
    frame (`stated_plant_samples`) and turning it into inputs (`plant_inputs`)
    took ~1.7–1.9 ms against ~0.17–0.29 ms for `fuel_plant.predict`, and
    neither reads a plant parameter.
  - [x] Compute the two ECU sides once per point and vary only the fuel
    closure per case (`_pair_loop` already takes one). `paired_scenarios.
    _PointChain`: both `ecu_chain`s once per point, each side's pulse stage
    and plant inputs once (lazily, as before), one `plant_parameters` per case
    per run (`functools.cache`, resolved on first use); a case reruns only
    `twin_runner.plant_predict_inputs`. `twin_runner.plant_predict` is split
    into `plant_stage_inputs` + `plant_predict_inputs` (same arithmetic, still
    the runner's stage). Pinned by
    `test_run_paired_runs_each_ecu_side_once_per_point_and_reruns_only_the_plant`
    (call counts 2n ECU / 2n pulse / 2n(1+cases) plant, and the range equals
    the per-case full `_fuel_chain` recomputation exactly). Measured, HEAD vs
    tree, best of 3, shared laptop: 100-point grid 2.10–2.40 s → 0.64 s
    (~21 → 6.4 ms/point); 200 points of the WOT drive design f4332b8d… 4.15 s
    → 0.89 s (20.7 → 4.4 ms/point). `run_monte_carlo` (20 draws) only gains
    in its `run_paired` self-check: grid 0.50 → 0.41 s, 917-point drive design
    2.55 → 2.58 s (noise; `_build_cache`'s per-combination ECU dominates).
  - Must not change: `relative_delta_range_over_assumptions`, bit for bit.
    Monte Carlo's `_verify_assembled` self-check compares against `run_paired`
    and will say so. *Held:* `run_paired(...).to_dict()` (plain, and on draw 1's
    overrides) byte-identical HEAD vs tree on the grid design and on 200 drive
    points; `tools.rom_sim run` (20 draws, seed 1) `result.json`,
    `traces.parquet` and `report.html` byte-identical HEAD vs tree on both
    designs, and across two HEAD runs of one seed.

- [x] **R25.2 `run_monte_carlo` copies `run_paired`'s prologue, and the copies
  have drifted.** Both carry the `image_hash_mismatch` loop, the
  plant-identity check (Monte Carlo's message omits `hardware_configuration`),
  the `learned = {…}` derivation (Monte Carlo writes a literal `0.0` where
  `run_paired` uses `NEUTRAL_TRIM_PCT`) and the `unresolved` assembly.
  `sim_montecarlo` imports ten private names from `paired_scenarios`
  (`_LOAD_BYTE`, `_PLANT_OUTPUTS`, `_ecu_chain`, `_fuel_side`, `_pair_loop`,
  `_refuse_recorded_sources`, `_resets`, `_Side`, `_side`,
  `_with_contract_mode`).
  - [x] A `paired_run.py` with public `check_run_inputs`, `learned_state` and
    `plant_unresolved`, used by both; publish the ten names from one owner.
    `src/analysis/paired_run.py` owns the prologue (`check_run_inputs`:
    recorded sources, contract and mode, image hashes, plant identity with
    hardware configuration, then the resets; `learned_state`;
    `plant_unresolved`), plus `refuse_recorded_sources`,
    `check_contract_mode`, `candidate_resets`, `NEUTRAL_TRIM_PCT` and
    `LEARNED_TRIMS`. `paired_scenarios` publishes `PLANT_OUTPUTS`, `PairSide`,
    `pair_side`, `ecu_chain`, `fuel_side`, `pair_loop` (and `FuelFn` in
    `__all__`); `_LOAD_BYTE` is replaced by `paired_steady.FILL_BYTE`, its
    owner. Tests: `test_both_paired_entry_points_refuse_a_plant_mismatch_in_the_same_words`,
    `test_the_monte_carlo_learned_state_is_run_paireds`,
    `test_monte_carlo_imports_no_private_name_from_the_paired_modules`
    (AST, no `_` name from either module).
    Behaviour change, deliberate: Monte Carlo now runs the whole
    `check_run_inputs` before `sample_draws`. With several faults at once,
    the argument refusals (`draws_invalid`, `parameter_unknown`) therefore
    come after the contract, image, plant and event refusals rather than
    before (for example, image + recorded source was `image_hash_mismatch`
    and is now `recorded_value_refused`). Every single-fault input gives the
    same reason and text as before, and nothing pinned the old order.
    Verified 2026-11-13: `run_paired` dumps and `rom_sim run` outputs
    (result.json, traces.parquet, report.html) were byte-identical to HEAD on
    a new 68-point grid, the 917-point drive design, seeds 2/7/13 and nonzero
    trims. `run_paired` was 5.4–6.9x faster, and Monte Carlo was no slower.

- [x] **R25.3 Two drivers of the simulate pipeline.** `rom_editor._simulate`
  and `tools/rom_sim.py` `cmd_run` (153 lines) both run design →
  `require_base` → `run_monte_carlo` → `compare_roms` → axes → `aggregate_cells`
  → `ignition_timing_block` → `ignition_timing_points`, and each has its own
  `_template` building the same `PairedScenario`. The tool hard-codes
  `slot_source="default_slot"` where the library uses `SLOT_SOURCE`, and the
  two result documents already differ (`cells` against `cell_table`). A
  pipeline change has to be made twice, and the dashboard and the CLI can
  disagree without anything noticing.
  - [x] `rom_editor.simulate_cells(…)` and one `scenario_template(…)`; each
    caller keeps its own document assembly.
    `simulate_cells(kit, template, design, base, candidate, uncertainty, *,
    grid, slot, timing_state, timing_coolant_c, all_timing_cells, draws,
    seed)` runs `require_base` → `ignition_timing_block` → `run_monte_carlo`
    → `compare_roms` (`_effects`, now slot-parameterised) → axes →
    `aggregate_cells` → `ignition_timing_points` and returns
    `SimulatedCells(result, cells, timing)`. `scenario_template(kit, base_sha,
    candidate_sha, *, slot, learned, candidate_events)` replaces both
    `_template`s; each caller builds its own `LearnedState` (`rom_editor._learned`
    from the request, `rom_sim._learned` from the flags plus `LEARNED_HELD`) and
    its own document (`cells` vs `cell_table`, unchanged). The slot sources were
    the same value: the tool's literal and its `SLOT_SOURCE` were both
    `"default_slot"`, equal to `rom_editor.SLOT_SOURCE`; the tool now takes the
    library's constant (`rom_sim.SLOT_SOURCE = rom_editor.SLOT_SOURCE`).
    `cmd_run` loses 19 lines. Behaviour change, refusal order only: the CLI
    now runs the timing block before the draws (the editor's order), so with
    two faults at once `timing_state_incomplete`/`timing_state_unstated` now
    come before a Monte Carlo refusal, and a trim edit with no timing state is
    refused without first spending the draws. Single-fault inputs give the
    same reason. Verified 2026-11-13 against a HEAD (519e9423) worktree, with
    only this diff applied to a second worktree: byte-identical
    `rom_sim run` result.json, traces.parquet and report.html for the stored
    917-point drive design f4332b8d… (seed 1, 200 draws, ecu_reflash,
    ZS44A-20260920 → ZS44A-Tuned-20261004; result_digest 8ddbd8da… both
    sides), the same candidate on the target_afr grid with HI DET set /
    fallback (seed 3, ltft 2.5) and a Fuel Comp edit spec (seed 5, trims
    1.5/−2, HI DET clear / active); byte-identical ROM Editor responses for
    `simulate_edits` (Fuel Comp add_raw; K ×1.05 with ecu_reflash) and
    `_simulate` with the 20261004 image on the target_afr grid. Design hash,
    `TOOL_VERSION`s (rom_sim 4, rom_editor 1) and slot_source unchanged.
  - [x] A test that runs one edit through both and compares the cell results.
    `tests/test_rom_sim_cli.py::test_one_edit_through_the_rom_editor_and_the_cli_gives_the_same_cells`:
    the CLI's spec run and `rom_editor.simulate_edits` with the same edit, grid,
    learned state, draws and seed give the same design sha, the same
    `cells` == `cell_table`, and the same Monte Carlo provenance; the edited
    cell is `changed`, and seed 8 gives a different table (not vacuous).
    Independently verified 2026-11-13 at e4154e05:
    - Byte-identical on 4 more CLI runs and 3 more editor calls (20261111-2
      and 20261110 candidates, K and timing-trim specs, events `none`, seeds
      2/5/11/31/42/77).
    - Single-fault refusals are unchanged.
    - Mutating either side's seed or trim fails the new test.
  - [x] The rest of the duplication, seen from the tool (R30.5, done
    2026-11-15): the CLI's loader, compare/trace, `LEARNED_HELD`, both
    `LEARNED_SOURCE`s and the learned-state builder now live once in
    `src/analysis/` (`rom_editor.learned_state` / `compare_images` /
    `spec_candidate` / `file_candidate`, `rom_sim_world.SimWorld`). Evidence in
    `R30-scripts-tools-tests-gates.md` R30.5.
  - [x] Follow-up (pre-existing, found verifying R25.3): the slot can split.
    The editor simulates the constant `SIM_SLOT = 1`, and its `_editable`
    refusal hard-codes it too. The CLI uses the profile's
    `fuel_comp_fit.yaml` `map_slot`. Today the only declaration is the
    2008's `map_slot: 1`, so they agree. A profile declaring another slot
    would make the two drivers simulate different slots. Make that
    impossible: the editor reads the declared slot, or `simulate_cells`
    refuses (`slot_not_simulated`) when its `slot` differs from the
    declaration.
    Both are done.
    - **The editor reads the declared slot.** `rom_editor.declared_slot(profile)`
      is the `fuel_comp_fit.yaml` `map_slot`, or None. `editor_slot(profile)`
      is that slot, falling back to `SIM_SLOT` only on a vehicle that declares
      none, which cannot simulate because a design reads the declaration.
      Preview, export and simulate all use it.
      - `editor_spec` and `_candidate` take `slot=` as a keyword, and
        `_effects` no longer has a default slot.
      - The `_editable` refusal names the slot it runs.
    - **`simulate_cells(…, profile_dir=…)` checks the slot.** It refuses
      before any draw:
      - `slot_not_simulated` when the run slot, or either template ROM's
        slot, differs from the declaration, naming both values ("the run slot
        is 1, but profile/fuel_comp_fit.yaml declares map_slot 2");
      - `slot_undeclared` when the vehicle declares no slot.
    - **Tests** in `tests/test_rom_sim_cli.py`:
      - `test_a_declared_map_slot_2_is_the_slot_both_drivers_run` uses a
        synthetic profile with `map_slot: 2`. Its Map 2-5 tables are stated
        verified, because the twin refuses inferred ones. A Map 2 K ×1.05
        edit run through `rom_sim run` and through `simulate_edits` gives
        `inputs.slot == cell_table.slot == 2`, `cells == cell_table`, the same
        Monte Carlo provenance and a changed BFS cell. A Map 1 edit is refused
        `slot_not_simulated` ("simulator runs slot 2"). With `editor_slot`
        mutated back to the constant, the test fails.
      - `test_simulate_cells_refuses_a_slot_the_profile_does_not_declare`.
    - **Xterra outputs are byte-identical to HEAD.** Checked 2026-11-13
      between a ba5ecd68 worktree and a second one with only this diff
      applied, with the real ZS44A-20260920 base, the ZS44A-Tuned-20261004
      candidate and design f4332b8d…:
      - `rom_sim run` result.json, traces.parquet and report.html, for both
        the edit spec (seed 5) and the target_afr/fallback run (seed 3);
      - the ROM Editor response for `simulate_edits` (Fuel Comp; K ×1.05 with
        ecu_reflash) and for `_simulate` with the 20261004 image.
    - **The dashboard reads the server's slot** (verifier, 2026-11-13: the
      page still held `SIM_SLOT = 1`, so on a `map_slot: 2` vehicle it offered
      only Map 1 copies, which the backend refuses).
      - `RomLibrary.tables` and `preview_edits`' `tables` give every table
        `sim_slot`, which is `editor_slot` of the profile `map_for` picks, the
        one the editor routes use (`rom_editor.with_sim_slot`).
      - The TypeScript `SIM_SLOT` is gone. `isSimulatedSlot` compares `slot`
        with the table's own required `sim_slot`, so `isEditableTable`,
        `buildEdits`' `slot_not_simulated` text, the tree's Editable filter,
        the page's default table and its "Map N only" note all follow the
        server.
      - `romEditor.test.ts` "offers the slot the server names, so a vehicle
        declaring Map 2 edits Map 2": a Map 2 copy is editable under
        `sim_slot: 2`, Map 1 is refused "the simulator runs Map 2 only", and
        a single-copy table stays editable.
      - `test_rom_library_api.py::test_tables_and_compare_routes` asserts
        `sim_slot == 1` on every table of the 2008.
      - Fixtures carry `sim_slot: 1`, so slot 1 behaves as before.
      - The `preview_rom_edit` description, docs/mcp-server.md and
        docs/headless-api.md now say "the slot the profile's
        `fuel_comp_fit.yaml` declares (slot 1 when none)", and the tables
        response documents `sim_slot`.
  - [x] Follow-up (pre-existing): bad CLI arguments are accepted or crash
    instead of being refused. `rom_sim run --seed -1` crashes with numpy's
    `ValueError` (exit 1) instead of refusing, and `--ltft 400` is accepted.
    Validate both at the argument boundary.
    - **The trim bound.** The library already bounds the trims in one place:
      `src.signals.fsm.PHYSICAL_LIMITS` for `obd:SHORT_FUEL_TRIM_1` and
      `obd:LONG_FUEL_TRIM_1`, the J1979 decode bounds [-100, 100] %. That
      decode is the contract's `observed_as` for `stft_b1`/`ltft_b1`.
      `rom_editor.STFT_LIMIT` and `LTFT_LIMIT` name those bounds.
      **Operator, 2026-11-15: keep ±100 %** (the PID decode), not the ECM's
      measured +25 % STFT clamp. The bound says what the PID can carry, not
      what this ECM's calibration allows.
    - **The CLI.** `rom_sim._run_bounds` runs right after `_need`, before any
      work. It refuses with `argument_invalid`:
      - `--seed` below 0;
      - a trim outside the bound, naming the bound and the PID formula.

      Both flags' help text states its range.
    - **The editor had the same gap for trims only** (`seed` already had
      `ge=0`). `SimRequest.stft_pct`/`ltft_pct` now carry `ge`/`le` from the
      same limits, so the route answers 422. The typical-value checks inherit
      the bound.
    - **At HEAD vs now** on the real ROMs:
      - `--seed -1`: exit 1 "ValueError: expected non-negative integer" at
        HEAD, now exit 2 `argument_invalid`;
      - `--ltft-pct 400`: ran (exit 0) at HEAD, now exit 2 `argument_invalid`.
    - **Test:** `test_a_run_refuses_a_negative_seed_and_a_trim_outside_the_pid_decode`.
      It covers seed -1, ltft 400 and stft -100.5. Nothing is written for a
      refused run, the bounds themselves pass, a seed-0 run at LTFT −100 %
      completes, and the editor's request refuses the same trims.
    - **The −100 % bound used to be refused falsely.** At HEAD a run at
      `--ltft-pct -100` was refused `fast_path_diverged`. The bound admits it,
      and a trim that zeroes the fuel multiplier gives NaN delivered lambda on
      both sides. `sim_montecarlo._verify_assembled` compared `relative_delta`
      with `!=`, and NaN != NaN.
      - It now uses `_same`, the NaN-equal comparison the base/candidate check
        beside it already used. A NaN-free comparison is unchanged.
      - Real ROMs (20260920 → 20261004, design f4332b8d…, seed 3, 20 draws,
        LTFT −100): exit 2 `fast_path_diverged` at HEAD 5508a4a5, now exit 0.
      - A normal run is byte-identical to HEAD: `rom_sim run` result.json,
        traces.parquet and report.html (edit spec, seed 5), and the editor
        responses for `simulate_edits` (Fuel Comp; K ×1.05) and `_simulate`.
      - The `simulate_rom_edit` description and docs/mcp-server.md state the
        trims' [−100, 100] % bound. `tests/fixtures/mcp_tool_snapshot.json`
        was regenerated, and only those two descriptions changed.
  - [x] Follow-up (found verifying the above, 2026-11-13). None of these
    changes a 2008 result today. Done 2026-11-13:
    - **Third slot declaration.** Chose (a) plus a profile-data test. Reading
      `afr_calibration.yaml`: `target_maps[].provenance.map_slot` is not a
      copy of the live slot but the slot each *revision's* table was decoded
      from (one per listed revision), and `TargetEditor` already refuses an
      upload whose provenance slot differs from `rom_targets.yaml`
      (`Map slot mismatch`). The two declarations of the one fact were
      `rom_targets.yaml` `map_slot` (the overlay's) and `fuel_comp_fit.yaml`
      `program.map_slot` (`editor_slot`), joined nowhere. (a) is a dozen lines
      in `library_trace_context` and one small YAML read per request, so
      the impossible form is cheap: it raises `ValueError("map_slot_mismatch:
      rom_targets.yaml says map_slot N but fuel_comp_fit.yaml says the ECM runs
      slot M ...")`, a 422 at `GET /control/rom/library/{sha}/trace`. A
      vehicle with no `fuel_comp_fit.yaml` is unchecked. The 2008's response is
      unchanged (`map_slot: 1`). (b) alone would only cover profiles shipped
      in `data/`, not a user's own. Tests in `tests/test_rom_library_api.py`:
      `test_trace_context_refuses_two_declarations_of_the_map_slot`,
      `test_the_route_answers_422_for_disagreeing_map_slot_declarations`,
      `test_every_shipped_profile_declares_one_map_slot` (every profile under
      `data/`: `rom_targets` = `fuel_comp_fit` = every revision's
      `provenance.map_slot`). Route and MCP snapshots pass. The upload
      inspector (`inspect_rom`) places traces on `rom_targets`' slot too, so both
      call one helper, `require_one_map_slot`
      (`test_inspect_refuses_disagreeing_map_slot_declarations`).
    - **Two axis lookups pin slot 1.** `suggestEdges` (`lib/romSim.ts`) and
      `trimTable` (`lib/romSimTiming.ts`) now use `isSimulatedSlot` (both
      receive `RomTableValues`, which carries `sim_slot`). `suggestEdges`'s
      empty-case note no longer says "Map 1". vitest: "read the table of the
      slot the simulator runs, not slot 1" (`romSim.test.ts`) and "reads the
      trim axes of the slot the simulator runs, not slot 1"
      (`romSimTiming.test.ts`), each with a slot-2 declaration.
    - **The −100 % LTFT test.** The first assertion rested on an incidental
      reason: the fixture's cells are all closed-loop, so they stayed
      `unsupported` through `closed_loop_trim_authority_undecoded`, and an
      open-loop cell at −100 % carries only `short_pulse_undecoded`, which a
      later short-pulse decode lifts. The cause is now named at the source:
      `paired_scenarios.output_reasons` appends `FUEL_MULTIPLIER_ZERO`
      (`fuel_multiplier_zero`) to `delivered_lambda` and `fuel_per_event_g`
      when either side's stated fuel multiplier `k_word` (`trim_k` of
      STFT + LTFT) is ≤ 0. The test
      asserts it on every `support` entry of every visited cell (and
      `supported_share == 0`, no quantiles). Mutations: dropping the
      `short_pulse_undecoded` append, the test still passes; dropping the
      `fuel_multiplier_zero` append, it fails.
    - **Docs nit.** `docs/headless-api.md` states the [−100, 100] % bound on
      `ltft_pct` and `stft_pct` in the typical-values list and in the request
      paragraph.

- [x] **R25.4 Three kit types, three `load_kit`s, and the same YAML parsed
  several times per request.** `paired_scenarios.SimKit` and
  `twin_runner.TwinKit` share eight fields; the `RunnerKit` Protocol exists
  only to bridge them, and `TwinKit` has no importer outside its module.
  `paired_scenarios.load_kit`, `engine_dynamics.load_kit` (a different
  3-tuple) and `sim_montecarlo.load_sim_kit` share a name;
  `load_sim_kit` loads the plant, then `kit_for_plant` loads it again, reads
  every `fuel_plant*.yaml` and calls `load_b06` a second time.
  `load_application_model` (130 ms per parse of
  `ecu_application_model.yaml`, per `src/yaml_load.py`) is called
  independently from `control/brain_state`, `control/twin_identity` (twice),
  `dashboard/routes/rom_maps`, `paired_scenarios.load_kit` and
  `twin_runner.load_twin_kit`, with no cache.
  - [x] `SimKit(TwinKit)`; delete `RunnerKit`;
    `load_kit(profile_dir, *, plant_version=None)` with one plant load; rename
    `engine_dynamics.load_kit`.
    *(2026-12-09.)* `SimKit(TwinKit)` adds only `contract`, `contract_sha256`
    and `plant_file`; `RunnerKit` is deleted (every `kit: RunnerKit` is
    `TwinKit`). `twin_runner.twin_kit_for_plant(profile_dir, plant)` builds the
    eight shared fields and both `load_twin_kit` and
    `paired_scenarios.load_kit(profile_dir, *, plant_version=None)` call it.
    `load_kit` loads the plant once (`_plant_declaration`: `None` is
    `fuel_plant.yaml`; a name is refused unless frozen, `plant_not_frozen`, and
    takes its file name from `plant_files`, as `kit_for_plant` did);
    `kit_for_plant` moved beside it and shares `_plant_declaration`, with
    `sim_montecarlo.kit_for_plant` the same object (`is` test).
    `load_sim_kit` is now `load_kit(profile_dir, plant_version=version)`: one
    `load_fuel_plant` and one `load_b06`, where it made two of each
    (`tests/test_kit_loading.py`, spies on both). `engine_dynamics.load_kit` is
    `load_manifold_kit` (`tools/manifold_check.py` and
    `tests/test_engine_dynamics.py` repointed; no alias kept, since the shared
    name was the defect; `hasattr` test). Persisted values unchanged: a golden
    script (`run_paired(...).to_dict()`, a 20-draw seed-1 Monte Carlo's
    `digest()`, `traces()`, provenance and drawn parameters, every kit sha256
    and `plant_file`, `kit_for_plant` on fuel-mv-1/2/3, a grid design's sha256
    and its Monte Carlo adaptation) printed identical digests at HEAD (detached
    worktree) and on the tree. Regrowth guards (`tests/test_source_rules.py`):
    `kit-type-restates-twin-kit` (empty allowlist) and `kit-loader-copies`
    (the four sanctioned loaders, one each; a fifth fails).
  - [x] The loaders go through R24.3's cached `load_yaml_model`. The sha256
    stays the hash of the raw file bytes.
    *(2026-12-09.)* Through `load_yaml_model`: `load_application_model`,
    `load_contract`, `load_twin_definition`, `load_rom_map` (and the
    `rom_targets.yaml` it cross-checks against, on every call),
    `load_viewer_definition`, `load_fuel_plant`, `load_manifold_plant`,
    `load_sim_kit_declaration` and `load_uncertainty`; every `sha256` is the
    cached helper's hash of the raw bytes. `load_application_model` (the six
    callers `brain_state`, `twin_identity` x2, `rom_maps`, `load_kit`,
    `load_twin_kit`, `plant_validation`) is cached in the function, so none of
    them changed. Measured on the laptop (same process, best of 3, quiet): warm
    `load_kit` 72.9 -> 3.1 ms, `load_twin_kit` 43.4 -> 2.9 ms, `load_sim_kit`
    57.5 -> 3.5 ms; YAML parses of the three big files over `load_sim_kit` x3 +
    `load_twin_kit` + `load_application_model` x2 (14 parses on the first kit,
    42 over the sequence at HEAD, 17 after): `ecu_application_model.yaml`
    (201 kB) 6 -> 1, `engine_sim_contract.yaml` (81 kB) 3 -> 1, `rom_map.yaml`
    (68 kB) 4 -> 1. A cold first load is unchanged (242 ms at HEAD, 245 ms on
    the tree, both under load).
    Tests: `test_every_kit_loader_in_a_request_shares_one_parse_of_each_file`
    (spies `yaml_load._parse`, every file parsed once),
    `test_every_hash_a_kit_carries_is_the_sha256_of_the_files_raw_bytes` and
    `test_a_hash_covers_bytes_a_parse_would_throw_away` (CRLF and a trailing
    comment: the hash follows the bytes), and
    `test_a_run_does_not_change_the_models_every_caller_shares` (the cache
    hands every caller one instance; and a mutation tripwire, a throwaway
    pytest plugin that re-parses every cached model at process exit and
    compares `model_dump`, over 770 tests in 27 files (the kit, paired, Monte
    Carlo, design, cells, editor, levers, twin, brain, plant-validation and
    ROM-map suites) found none of the ~100 cache entries (six workers)
    different from a fresh parse). A guard,
    `uncached-yaml-model-load-in-analysis`, lists the 14 remaining
    `model_validate(load_yaml(...))` sites (in 13 files) under `src/analysis`
    and may only shrink. **Not moved, and why:** `fuel_plant.load_b06`
    validates only the `eligibility` block of `lambda_delivery.yaml` and
    names `delay_not_declared` for a missing key, which a whole-file model cannot reproduce (0.9 ms); and
    the sibling reads in `plant_files`, `refuse_spent_elsewhere` and
    `plant_limitations` stay raw dict parses (0.1 ms for the three plant files).
    Error type: a malformed or invalid file in these loaders is now
    `YamlModelError` (a `ValueError`, names the file) where it was a pydantic
    `ValidationError` or, for a YAML syntax error, a bare `yaml.YAMLError`;
    `sim_kit_invalid` and `uncertainty_invalid` now carry the file path and
    pydantic detail, and a YAML syntax error in either refuses by name.

- [x] **R25.5 Evidence minting rebuilds its envelope per tool.** There are
  eleven `Evidence(` constructions across `delivery_evidence`,
  `compare_evidence`, `twin_evidence`, `behavior_residual_evidence`,
  `candidate_promotion` and `change_evaluation`; only
  `delivery_evidence._Minter.record` is shared. `_session_window` exists three
  times with the same footer-else-started-at rule and three error messages,
  and the twin copy does not pass `started` through `_aware`. `Provenance(…)`
  is built six ways. Each `mint_*` hand-builds its refusal as a second
  `Evidence`. `mint_fuel_pressure_droop` is 318 lines with the droop math
  inline.
  - [x] A golden-record test per tool first: records are persisted and hashed.
    *(2026-12-09.)* `tests/test_evidence_minting_goldens.py` and
    `tests/fixtures/evidence_goldens/*.json`, **generated from HEAD before any
    minter was touched** and passing unchanged after the move. Seven cases, 52
    records, every record each case appends, whole and in key order (a stored
    line is its keys in order): `compare` (evaluated, `missing_input`, too few
    pairs refused), `delivery` (evaluated on the committed WOT drive,
    `missing_input`, nothing declared, `uncovered`), `droop` (both regions
    evaluated, `uncovered` with its values, `missing_input`, undeclared and
    forced induction), `twin` (blocked, qualified, a named refusal), `behavior`
    (diagnostic-only, no ROM, a named refusal, qualified beside another record
    plus its qualifying `Reference`), `change` (the policy freeze, 12 synthetic
    and 3 observed per-drive records, 6 alarms, the reference; a 4-point offset
    on the last test drives is what raises the alarms) and `candidate`
    (prediction, three gain records, three outcomes). Between them they reach
    all ten `Evidence(` constructions. Three things are normalised, because
    they are not the record's own content: `provenance.code_version` (it hashes
    the producing modules' source, so it moves with every edit to them), every
    id (a hash over the record and the ids it cites, recomputed in write
    order), and `input_hashes` that are a repo data file's sha256 or a
    Parquet file written by the test (masked by name; `bindings` and `dids` are
    asserted against the files). A record's values still come from repo data
    (the Xterra's calibration and fault model): a data edit that changes them
    fails a case, and `python -m tests.test_evidence_minting_goldens --write`
    regenerates it for review of `git diff`. Tripwire: swapping the label merge
    order in the envelope fails `[delivery]`.
  - [x] Move `_Minter` to `src/evidence/` as `EvidenceEnvelope` with
    `session_window()`, `record()` and `unevaluable()`; the other mints use it.
    *(2026-12-09.)* `src/evidence/envelope.py`: `EvidenceEnvelope`, a frozen
    keyword-only dataclass holding what a minted record has in common (ledger,
    vehicle, provenance, conditions, subject, incident, session/channels/window
    or stated `sources`, `valid`, inputs, policy, labels, flags, timestamp
    basis, `now`), with `record(result, values, n, n_samples, extra, window)`,
    `unevaluable(reason, detail, kind=None, extra=None)` (the `empty_kind` label
    only when the tool says one: the comparison's and the twin's refusals never
    carried it) and `session_window` (also `EvidenceEnvelope.session_window`). A
    record whose header differs derives a second envelope with
    `dataclasses.replace` (the comparison's `pairs` hash and clock basis exist
    only once it has pairs; one envelope serves its refusal and its result).
    Users: delivery (two envelopes), comparison, twin (`_envelope` shared by
    `_mint` and `_mint_refusal`), behavior residual, candidate gain, and change
    evaluation's three (`freeze_policy`, per-drive, alarm). **`Evidence(` is
    built in one place** (guard `evidence-built-by-hand`, empty allowlist);
    `_session_window` was three copies and is `session_window` (guard
    `session-window-reread`, empty allowlist). The three error messages are the
    comparison's (no test named either of the others), and the twin copy's
    missing `utc_datetime` changed nothing (`started_at` is already UTC-aware
    with no microseconds). `_Minter` and the three `_session_window`s had no
    reference outside their modules, so no alias is kept; `tests/
    test_evidence_envelope.py` (19) pins the window (footers, name, neither),
    what `record` and `unevaluable` add, a stated `sources` and `valid`, and
    that no old name survives. **Layering:** `evidence` and `storage` are both
    layer 1 and `storage` imports nothing from `evidence`; `envelope` is the one
    evidence module that reads Parquet footers, so `src/evidence/__init__`
    does not import it (its docstring says so). **A behaviour that moves by
    design:** every minter's `code_version` now also hashes `src.evidence.
    envelope` (the old `_Minter` sat in a hashed module; a test reads each
    `code_version(...)` call), so a record minted from here carries a new
    `code_version` and, as with any edit to these modules, supersedes an older
    record of the same subject. `Provenance(...)` is still built six ways: it
    is in the finding but in no bullet.
  - [x] Split `_window_means`, `_bracketed_state` and `_long` out of
    `mint_fuel_pressure_droop`.
    *(2026-12-09.)* `_window_means` and `_bracketed_state` were already
    `signals.series.window_means` and `held_state` (R24.7, the same functions;
    `tests/test_signals_series.py` pins them against the old bodies) and are
    reused. `_long` and the arithmetic go to `src/analysis/
    fuel_pressure_droop.py` (new, no ledger): `long_reads`, `non_overlapping`,
    `median_se`, `closed_loop_reads` (the pressure window means, the held
    closed-loop status and the low/high airflow masks), `compare_pressure` (ratio,
    droop, flow loss, standard error, drift), `droop_sign`, `flow_loss_sign`.
    `CLOSED_LOOP_STATUS` moved with them and is still importable from
    `delivery_evidence`, as are `_median_se` and `_non_overlapping` (kept for
    `tests/test_fuel_pressure_droop_evidence.py`; an `is` test). In
    `delivery_evidence` the tool's own steps are `_droop_policy`,
    `_droop_regime`, `_induction_refusal`, `_eligible_enrichment`, `_uncovered`
    and `_droop_verdict`. `mint_fuel_pressure_droop` is **369 lines at HEAD
    (331 without its docstring) and 218 (178) now**, `delivery_evidence.py` 910
    -> 836; what remains in it is the order of the steps. Tests:
    `tests/test_fuel_pressure_droop_math.py` (14: the log reads, the greedy
    windows, which MAF reads are closed-loop, a known droop and its flow loss, a
    drift that follows time, every sign branch). The records are unchanged: the
    `droop` golden (seven records: both regions evaluated, five refusals).
  - Verified 2026-12-09: the seven goldens pass unchanged; `tests/
    test_layering.py`, `tests/test_source_rules.py` (two new rules) and
    `tests/test_mcp_tool_snapshot.py` pass; `ruff check .`, `ruff format
    --check .` and `mypy` are clean on these files; push-gate tier 13,730
    passed, 5 failed in files other work holds (the daemon's task wiring and
    `refit_behavior_models`' import), none in the evidence modules; `-m slow` on
    the ten slow tests in these files passes. Three golden cases measure 1.9 -
    3.4 s (`droop`, `delivery`, `twin`): `scripts/mark_slow_tests.py` owns
    `tests/slow_tests.txt`, and was not run.

- [x] **R25.6 `plant_validation.py` (2,920 lines) is three modules, and one
  scoring rule is written three times with two answers.**
  - Seams (imports already run one way): schema and rules, lines ~141–850
    (`InterventionCase` alone is 206 lines) → `plant_validation_schema.py`;
    the λ/trim intervention evaluation stays; ECU-output evaluation from
    ~1621 (`ecu_output_reads`, `ecu_effect_test`, `evaluate_ecu_outputs`,
    `score_ecu_outputs`, `ecu_null_control`) → `plant_validation_ecu.py`.
  - `lambda_effect_test` and `trim_effect_test` share about 25 identical
    lines (reset filter, `match_pairs`, direction and within scoring, an
    11-key result tail). `ecu_effect_test` has a third copy.
  - **The copies disagree when no pair predicts a change.** The λ and trim
    tests set `direction = 0.0`, which fails `_verdict`. The ECU test sets
    `direction = None`, and `_ecu_verdict` returns
    `pass … direction_not_applicable`. One of these may be intended (a schema
    comment near `EffectAcceptance` says such a test "has no direction"); it
    should be one function that says which.
  - `InterventionVerdict` and `EcuOutputVerdict` are two copies of an
    HMAC-sealed dataclass.
  - [x] Operator question first: is "no signed pair" a pass or a fail for the
    λ and trim tests? Record the answer here.
    **Answered 2026-12-31 (the recommended answer):** with no signed pair there
    is no direction to agree with. The test is judged on within-uncertainty
    alone and its reason says `direction_not_applicable`, as
    `EcuOutputRules.unsigned_prediction: within_only` already declared. A met
    no-change prediction passes, a missed one fails, and `direction_agreement`
    is `None`.
  - [x] One `score_effect(observed, predicted_mid, band, acceptance)` used by
    all three; a `Sealed` mixin; then the file split.
    *(2026-12-31.)* `score_effect` (`plant_validation.py`, `band` = `Band(lo,
    hi, floor)`) is the only reader of the two bounds, pinned by
    `test_only_score_effect_reads_an_effect_tests_bounds`. A predicted change
    within `UNSIGNED_PCT` (1e-9 %) is no change: the trim prediction reaches it
    as about 1e-15, and with 0.0 a met no-change trim prediction fails at
    direction 0.52. `Sealed` carries both verdicts. Files:
    `plant_validation_schema.py` (796 lines), `plant_validation.py` (1,007),
    `plant_validation_ecu.py` (1,317), no re-exports, callers repointed
    (`InterventionVerdict` stays where it was). The λ/trim reset filter and
    result tail are one helper each. New tests: the four no-change cases and
    `test_one_rule_scores_signed_unsigned_and_short_sets_of_pairs`
    (`test_plant_validation.py`), the split pins in
    `test_module_splits_r25.py`.
    **Compared before and after:** every `rules_sha256`, the synthetic
    λ/trim/ECU reports and key order, the four real ECU scores, the WOT null
    control and `tools.plant_validation case|inventory` (8 sessions) are
    identical, apart from the per-process seal and one thing that follows from
    the rule: a λ or trim test with no signed pair (0 pairs included) now reports `direction_agreement`
    `None`, not 0.0 (same outcome and reason). The real prediction's three
    bands are all signed.
  - Must not change: `rules_sha256` values and seals.
    `ecu_output_reads` also repeats the first sixty lines of
    `fuel_plant_eval.build_samples`; that part is R24.7.

- [x] **R25.7 The ignition-timing slice lives inside two unrelated files.**
  `paired_scenarios.py` (2,409 lines) carries about 700 lines under the banner
  "E09.7: ignition timing, ECU side only" (`TimingState`, `BaseTimingImage`,
  `timing_tables`, `ignition_timing_at`, `ignition_timing_cells`, …) that
  `run_paired` never calls. `sim_cells.py` (1,539) has the other half
  (`timing_reach_reasons`, `ignition_timing_block`, `ignition_timing_points`)
  and imports eight timing names plus four private ones back.
  - [x] `src/analysis/sim_timing.py` holding both (about 1,000 lines);
    re-export `ignition_timing_*` from `sim_cells` until `rom_editor`,
    `tools/rom_sim` and the tests are repointed.
    *(2026-12-10.)* `sim_timing.py` (1,179 lines, `__all__`) holds the whole
    slice: `TimingState`, `EnrichmentRetardCals`, `BaseTimingImage`,
    `TimingTables`, `timing_tables`, `base_timing_image`, `ignition_timing_at`,
    `ignition_timing_cells`, `timing_cell_summary`, `charge_word_sweep` /
    `_routes`, the coolant bytes and the constants, from `paired_scenarios`
    (2,408 -> 1,651 lines), and `timing_reach_reasons`, `ignition_timing_block`,
    `ignition_timing_points`, `TIMING_INPUT_CHANGED` and the four helpers they
    used from `sim_cells` (1,526 -> 1,146). `sim_timing` imports `SimKit` and
    `rpm_word` from `paired_scenarios`, so **`paired_scenarios` cannot
    re-export the slice** (a cycle): its timing names are gone, not aliased
    (a test pins that), and `rom_editor`, `tools/rom_sim`, `sim_report`'s
    docstring, `tests/test_ignition_timing.py`, `test_timing_rate_term.py`,
    `test_rom_editor.py`, `test_rom_editor_private_rom.py` and
    `tests/sim_builders.py` import from `sim_timing`. `sim_cells` re-exports
    `ignition_timing_block`, `ignition_timing_points`, `timing_reach_reasons`
    and `TIMING_INPUT_CHANGED` (`is` tests; `sim_cells.__all__` unchanged). The
    one shared string, the unevaluable-x reason, is `paired_steady.X_NOT_COMPUTED`
    (it was a private literal in both). Comment and doc references repointed
    (`docs/headless-api.md`, three dashboard `.ts` comments).
    **Pinned before the move**: `tests/test_sim_timing.py` + the committed
    `tests/fixtures/sim_timing_golden.json` were generated from HEAD
    `7abc77e3` (a shim serving the old names as `sim_timing`) and pass unchanged:
    `ignition_timing_at` over 11 table-pair edits x 4 states x rpm / x / coolant /
    pedal / moved-phi / lookup combinations (864 sampled calls), the cell grids
    and summaries, the sweep, routes, coolant bytes, constants, state refusals,
    the ROM Editor's whole simulate response for a Fuel Comp edit, a K edit and a
    K edit with HI DET clear, and `ignition_timing_block` for a -3 trim B edit
    (the 3 timing tests are `slow`, 22 s). A larger one-off golden (50 digests,
    50,688 `ignition_timing_at` calls, real operator ROMs through the Editor and
    five `tools.rom_sim run` CLI runs - `result.json`, `traces.parquet`,
    `report.html` - plus `inspect`, and the grid and drive design sha256s) was
    generated at HEAD in a detached worktree and is identical on the tree (0 of 50
    differ). Tests: `test_sim_timing.py` 6, `test_ignition_timing.py`,
    `test_timing_rate_term.py`, `test_sim_cells.py`, `test_rom_editor.py` pass.

- [x] **R25.8 Three "operating point" types and re-declared vocabulary.**
  `sim_design.DesignPoint` (pydantic), `sim_montecarlo.DesignPoint` (a
  different frozen dataclass of the same name) and
  `paired_scenarios.OperatingPoint`, with adapters between them. The rail and
  battery source vocabulary is declared three times, twice as identity dicts
  (`_RAIL_SOURCES = {"stated": "stated", …}`) whose only job is to narrow a
  `str`. `"fuel_comp_load_byte"` is a constant in one module, an alias in two
  and a bare literal in two more; `"stoich_air_per_open_ms"` is a literal in
  two files and a constant in a third; `fuel_plant_eval.py` multiplies by a
  literal `16384` where `injector_pulse.PHI_Q14` exists.
  - [x] One declaration of the source literals; rename the Monte Carlo point
    `McPoint`; export `FILL_BYTE` and `LUMPED_SCALE` from one module.
    *(2026-12-09.)* `paired_scenarios` declares `MapSource`, `RailSource`,
    `BatterySource` and (new, a subset of `RailSource`) `GridRailSource`;
    `sim_design.DesignPoint` and `GridEnvironment` take their field types from
    them (four inline `Literal`s gone), and `sim_montecarlo` lost
    `_RAIL_SOURCES` / `_BATTERY_SOURCES`: `_known_source` checks against
    `typing.get_args` of the alias, so a `model_copy` that skips validation
    still refuses by name (`rail_source_unknown`, `battery_source_unknown`,
    the same messages). `sim_montecarlo.DesignPoint` is `McPoint` (no alias:
    the shared name was the defect; `tests/sim_builders.py` repointed).
    `FILL_BYTE: Final` is declared in `paired_steady` and imported by
    `sim_design` and `sim_cells` (the `Coordinate` `Literal` keeps the text, a
    type cannot name a constant, and a test pins that it agrees); the
    `paired_scenarios._LOAD_BYTE` alias is gone. `LUMPED_SCALE` is declared in
    `fuel_plant` (beside `PLANT_READS`, which and `predict` now use it) and
    imported by `fuel_plant_eval` (4 literals) and `paired_scenarios` (3).
    `fuel_plant_eval` multiplies by `injector_pulse.PHI_Q14`. Read as "each is
    declared once": the two declarations are in different modules (the plant's
    parameter id belongs to the plant, the fill byte to the steady comparison),
    and `sim_montecarlo` is still the one module that exports both for
    callers (identity test). Guards: `operating-point-type-copies`,
    `point-source-literal-restated`, `fill-byte-literal` (one allowance: the
    `Coordinate` type), `lumped-scale-literal`, `phi-q14-literal`. Tests:
    `tests/test_paired_vocabulary.py` (9). Designs are hashed: the golden
    script's grid-design sha256 and Monte Carlo adaptation are identical at
    HEAD and on the tree, and `test_a_designs_hash_is_the_one_it_had_before_
    the_types_moved` pins a hand-built grid design's sha256, computed at HEAD
    by the old types (`49a8d7da...`).
  - Designs are hashed: field names and values stay.

- [x] **R25.9 Functions that are several steps in one.**
  - [x] `candidate_promotion.evaluate_candidate` (235 lines): four gates,
    numbered 2, 1, 3, 4 in the order they run. Split into
    `_contamination_reasons`, `_independent_drives`, `_judge_test_drives`,
    `_known_answer_gate`, and number them in order.
    *(2026-12-10.)* `evaluate_candidate` is 112 lines of orchestration, down from 235 (the
    module docstring and the in-function comments number the gates 1-4 in run
    order: contamination, independent drives, the pre-registered prediction,
    known answers). Each helper returns what its gate decided
    (`_contamination_reasons` -> the reasons and the retiring boundary,
    `_judge_test_drives` and `_known_answer_gate` -> "rejected?" as a `bool`,
    so no caller re-reads `decision.status`; `checkpoint` / `spec` are typed
    `CandidateCheckpoint` / `CandidateSpec`, not `Any`). **Pinned before the
    split**: `tests/test_candidate_promotion.py::test_every_branch_of_a_decision_
    is_what_it_was_before_the_split` compares 14 whole decisions (qualified,
    no reference, in-sample only, contradicted, 2 and 3 drives, mixed exclusions,
    a 2-of-2 rule, no floor, frozen by an alarm, an open alarm, a recall
    regression, more alarms, no prediction) with
    `tests/fixtures/candidate_decisions_golden.json`, generated at HEAD in a
    detached worktree, with ledger ids, fingerprints and the content key masked;
    it also asserts the matrix reaches every status and ten named reasons. The
    evidence-minting goldens (`test_evidence_minting_goldens.py`) pass unchanged.
  - [x] `sim_design.build_drive_design` (262) and `build_grid_design` (172) share
    the "attach plant-derived MAF, MAP, battery and rail sources and build a
    point" step: `_place_point`.
    *(2026-12-10.)* **Smaller than the item reads.** The two builders take MAF,
    battery and rail from different places (a read's row and the plant's
    measured flag, against a grid's stated environment), so what they share is
    the tally and the label that is the same in both: `_place_point(placement,
    manifold_model=..., **fields)` tallies `PLACED` and returns the point's
    fields with `map_kpa_source` (the plant's manifold model, never a sensor);
    `_refuse_point(placement, why, unplaced=, dwell=)` is the refusal tally
    (the dwell-weighted design also totals the refused dwell). The MAP-refusal
    chain differs by design (the grid has the model's own refusal and a target
    mismatch; a drive has an unresolved MAP) and is left alone. Design hashes
    are pinned: the grid-design and drive-design sha256s in the one-off golden are
    identical at HEAD and on the tree, and `tests/test_sim_design.py` (26) passes.
  - [x] `artifact_lineage.py` (1,848): the last ~230 lines are an AST reader of
    `src/signals/derived.py` constants (`parse_derived_definitions`, …),
    unrelated to catalog lineage → `derived_definitions.py`; the
    session-reading recheck group → `lineage_recheck.py`.
    *(2026-12-10.)* `artifact_lineage.py` 1,839 -> 1,309 lines.
    `derived_definitions.py` (284) holds `DerivedDefinitions`,
    `parse_derived_definitions`, `parse_derived_sources`,
    `derived_definitions_loader` and `DERIVED_MODULE_PATHS`; it reads git through
    `git_output` and imports nothing from `artifact_lineage`, so
    `artifact_lineage` re-exports all five (`is` tests; `residual_chain`,
    `tools/audit_artifact_lineage` and three tests import the old path
    unchanged). `lineage_recheck.py` (348) holds `find_session`,
    `session_obd_rows`, `Mode01Recheck`, `recheck_mode01`, `MemoryRecheck`,
    `recheck_memory`, `redecode_raw_dids`, `stale_sidecar_labels`. It reads the
    catalog types from `artifact_lineage`, so **`artifact_lineage` cannot
    re-export it** (a cycle): `tools/audit_artifact_lineage.py` (three function-
    level imports) and `tests/test_artifact_lineage.py` were repointed and a
    test pins that the old names are gone. The three private names it needs from
    `artifact_lineage` are now public (`RAW_DID_RE`, `did_label`,
    `resolve_catalog_entry`; no other importer of the old names). The section
    header that said "Historical derived definitions" over `summarize` now says
    "Summary". `test_artifact_lineage.py` (incl. the slow committed-history
    test), `test_derived_inputs_declared.py` pass.
  - [x] `target_phi.py` (1,818): the pydantic definition (~25 classes) →
    `target_phi_definition.py`. `target_phi_stream.py` already imports the
    private `_assess` and `_Series`; publish them.
    *(2026-12-10.)* `target_phi.py` 1,799 -> 1,531 lines;
    `target_phi_definition.py` (305) holds the 25 definition classes,
    `TWIN_FILE` and `load_twin_definition`. `check_windows` stays in
    `target_phi` (it raises `TwinRefusalError`, defined there). `target_phi`
    re-exports `TWIN_FILE`, `MapIdentity`, `TwinDefinition` and
    `load_twin_definition` (`is` tests; every other class had no importer
    outside the module), so no caller moved. `_Series` -> `Series` and
    `_assess` -> `assess` (both now in `__all__`; `target_phi_stream` and
    `tests/test_time_lookup.py` follow; `fuel_comp_samples` has its own
    unrelated `_Series`, untouched). `test_target_phi.py`, `test_twin_runner.py`,
    `test_twin_live.py`, `test_operating_context.py`, `test_ecu_twin_contract.py`
    pass (271); `tests/test_module_splits_r25.py` (22) holds the `is` and
    "gone from the old module" assertions for all four sub-items.

- [x] **R25.10 "Nearest breakpoint, ties low" derived three times.**
  `sim_cells.nearest_index(hit)` (integer rule), `rom_trace.nearest_cell_index`
  (float rule) and `rom_trace.nearest_index(axis, value)`: the same tie rule,
  and one name with two signatures.
  - [x] `AxisHit.nearest` and `nearest_breakpoint(breakpoints, value)` in
    `src/decode/ecm_lookup.py`, which already owns the axis search. The tie
    cases in `test_sim_cells` pin it.
    *(2026-12-09.)* `AxisHit.nearest` (a property of the hit's `position`: a
    tie goes low) and `nearest_breakpoint(breakpoints, value)` (the hit's
    `nearest`; a value past an end is that end; `ValueError` for the empty axis
    and the non-finite value `search_axis` refuses). `sim_cells.nearest_index`,
    `rom_trace.nearest_cell_index` and `rom_trace.nearest_index` are deleted;
    `sim_cells.nearest_breakpoint` is the same object as the kernel's (`is`
    test, as are the `hasattr` checks that the three names are gone);
    `rom_trace` gains `axis_hit(breakpoints, value, *, clamp)` (one clamp rule;
    `axis_position` is built on it and `ecm_cell` takes hits). `test_sim_cells`'
    tie cases (`test_a_cell_is_the_table_cell_the_lookup_weighs_most`) pass
    unchanged against the kernel's function. **The tie rule is not the one the
    item assumed.** The integer rule (`2 * numerator > span`) and the float rule
    (`position - floor(position) <= 0.5`) agree on every whole count, but not on
    decimal axes: a first version using the integer rule for both disagreed
    with the float rule on 4,602 of 247,928 constructed decimal-midpoint
    values (`24.445` between `9.41` and `39.48`, where the difference is
    rounding noise), and the page's `nearestIndex(position)`
    (`romTrace.ts`) is the float rule. `nearest` therefore reads the hit's
    `position`, which keeps both old callers' outputs: that sweep, now 0
    disagreements; `tests/test_ecm_lookup.py` holds both old functions verbatim
    as oracles (six integer axes including a 16-bit word axis, every whole
    count from -3 past the top; a float axis; decimal-midpoint noise cases) and
    checks `ecm_cell` row and column are `nearest_breakpoint` of each axis.
    `ecm_cell` costs 11.5 us both before and after. The one behaviour that
    moved is unreachable: `sim_cells.nearest_breakpoint`'s refusal for an
    empty axis or non-finite value was `SimulationRefusalError`
    (`coordinate_invalid`), now the kernel's `ValueError`, and `_increasing`
    already refuses an empty axis while the values are integers. Guard
    `nearest-breakpoint-derived` (a `nearest_*` function, or a comparison of an
    axis hit's `numerator` with its `span`, outside `ecm_lookup`; empty
    allowlist). Tests: `tests/test_ecm_lookup.py` 26 passed (6 new functions),
    `tests/test_rom_trace.py`, `tests/test_sim_cells.py` pass.

- [x] **R25.11 Small items.**
  *(2026-12-10; every item done, none needed an operator decision.)*
  - [x] `fuel_plant.load_b06` imports `Eligibility` inside the function. A
    transitive import walk shows no cycle behind it; hoist it.
    Hoisted to the module's import block (`import src.analysis.lambda_delivery`
    does not pull `fuel_plant` in; both import together; `test_layering.py`
    passes).
  - [x] `_byte` / `_word` range validators are copied in `ecu_state_models.py`,
    `decode/fuel_comp_load.py` and `decode/air_charge.py`, each with its own
    `BYTE_MAX` / `WORD_MAX`.
    `src/decode/ecm_lookup.py` (the kernel all three already import) owns
    `BYTE_MAX`, `WORD_MAX`, `require_whole(name, value, lo, hi, *, within=)`,
    `require_byte`, `require_word`; the three local copies and their constants
    are gone (`air_charge_twin` takes `BYTE_MAX` from the kernel too). The
    messages the callers' tests pin are kept: "not a whole raw count", "not a
    byte", "not a 16-bit word", "outside" (a `within` form reads
    `K 65536 is not a 16-bit word: outside 0..65535`); `test_air_charge`,
    `test_timing_rate_term`, `test_ecm_lookup`, `test_fuel_comp_load`,
    `test_ecu_state_models` pass unedited. Guard `range-validator-copied`
    (a module-level `_byte` / `_word` / `_whole` / `_whole_word` or its own
    `BYTE_MAX` / `WORD_MAX`, outside `ecm_lookup`); **one allowance, found by its
    first run:** `src/decode/target_phi_command.py::_whole`, a fourth copy
    (non-negative count with an optional maximum, "a 16-bit word" / "a 32-bit
    flag word" wording). Not folded: `require_whole` has no unbounded form and
    bounding `bfs` would change what it accepts. Shrink-only.
  - [x] `ManifoldPlantProfile.get` and `ParameterRegistry.get` are the same scan.
    `fuel_plant.parameter_by_id(parameters, id)` (KeyError when absent); both
    `.get` methods call it.
  - [x] Five private git-subprocess helpers (`artifact_lineage`,
    `plant_validation`, `validation/report`, `control/update_runner`,
    `dashboard/version`). One `git_output()`.
    New `src/git_output.py` (layer 0 in `tests/layers.py`): `git_output(*args,
    repo=, timeout=, check=, text=)` returns stdout, `None` on any failure, or
    raises `GitError` with `check=True`; `text=False` returns bytes (needed where
    a sha256 of the committed file is compared); `run_git(argv, timeout=, env=)`
    is the lower step that never raises and reports `TIMED_OUT` (124) and
    `NOT_RUNNABLE` (127), which `SystemCommands.git` (the updater, which builds its
    own privilege-dropping argv) now uses. All five call it, and so do two more
    the sweep found, `scripts/evaluate_behavior_models.py` and
    `tools/fuel_comp_fit.py`. Guard `git-subprocess-by-hand`
    (`subprocess.run/check_output/Popen(["git", ...])` outside `git_output`;
    empty allowlist). `tests/test_git_output.py` (8) runs a real repo: unstripped
    stdout, None vs `GitError` (exit 128), CRLF bytes preserved, missing
    repo, timeout and unrunnable codes, a non-UTF-8 file. `test_update_runner`,
    `test_update_canary_script`, `test_plant_validation` (the prediction-of-record
    check), `test_artifact_lineage`, `test_derived_inputs_declared` pass.
  - [x] `fuel_plant_eval.py` writes `sorted(sessions)` in four places. It looks
    like determinism rather than chronology; confirm none of the consumers
    reads it as time order (`AGENTS.md`, "Never order sessions by directory
    name").
    **Confirmed: determinism only; no change.** `sessions` is a `set` of
    recording names. Sites 568 and 626 (`identify_ve`, the lumped fit) put it in
    a result dict that is printed as JSON; 730 passes it to
    `refuse_spent_elsewhere`, which does `set(recordings)`; 879-888 writes
    `sessions` and one `spent_records` row per name, and the only consumer,
    `tools/fuel_plant_check.record_spent`, skips names already in the
    ledger (`profile.spent()` is a dict keyed by name) and appends each with
    today's date. Nothing takes a first, last, earlier or later. (There are five
    `sorted(sessions)` sites, not four: the fifth is the `for name in
    sorted(sessions)` in the same function.)

- [x] **R25.12 Operator question: where does one ECM program's model live?**
  `ecu_state_models.py` (1,765 lines) is the decoded RAM and calibration
  logic of a single program (`0xFFFF2EE0`, `UPREV_MAGIC`), and
  `paired_scenarios.py` hard-codes `0xFFFF283F` and `COOLANT_BYTE_OFFSET = 50`
  in its timing section. `AGENTS.md` wants vehicle facts in data. These are
  bound to the program-identity check and to the Rust contract vectors, so
  moving them to YAML is not a cheap win. The cheap step is to name the
  module for its program, the way `recipes/nissan_xterra_2008.py` is. Whether
  a second platform's ECM model is planned decides how far to go.
  *Done 2026-12-31, the cheap step:* no second program's model is planned in any
  roadmap document, so the module is now `src/analysis/nissan_1zs44a_state_models.py`.
  No alias. Nothing moved to YAML; if a second program's model is ever written, that is
  the time to decide it. `0xFFFF283F` and `COOLANT_BYTE_OFFSET` stay in the
  timing slice, `src/analysis/sim_timing.py`, which imports that module.

## Looked at and fine

- Python and Rust constants (`CONTRACT_VERSION`, `KERNEL_VERSION`,
  `STATE_MODEL_VERSION`) are duplicated by hand and pinned by
  `tests/test_ecu_twin_contract.py` and `test_ecu_twin_state_vectors.py`; both
  sides run the same vectors. The Rust core has no importer under `src/`
  (`tools/bench_ecu_twin.py` and tests only), which is E06's design.
- `sim_montecarlo`'s shape is sound: no per-draw re-read or re-derivation.
- `twin_runner._run_bfs/_x/_phi/_pulse/_plant` look alike but build
  stage-specific results; a base class would not pay.
- `sim_report.py` is the only HTML renderer in `src/`.
- This half does not bypass `analysis/compare.py`: pairing goes through
  `match_ordered` / `PairingPolicy`.

## Not reviewed

Bodies of `rom_editor` beyond `_simulate`, `rom_levers`, `rom_effects`,
`rom_map`, `rom_edit_spec`, `ecu_application`, `twin_command_change`,
`twin_investigation`, `air_charge_twin`, `sim_report`'s SVG code, the Rust
`target_phi.rs` / `fuel_comp_load.rs` / `uprev.rs`. No profiling was done:
R25.1 and R25.4 give call counts, not seconds.
