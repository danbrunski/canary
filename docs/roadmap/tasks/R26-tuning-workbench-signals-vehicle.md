# R26 — Tuning workbench, signals and vehicle records

Part of the 2026-11-12 review ([R22](R22-refactor-README.md)). Scope: the
tuning and workbench half of `src/analysis/` (`tuning*`, `workbench`,
`channels`, `digest`, `lambda_delivery`, `fuel_comp_*`, `operating_context`,
`refit`, `recipes/`, `gps_tracker`, events), `src/signals/`, `src/evidence/`,
`src/vehicle/`. Structure, duplication and efficiency only. Counts are review
snapshots; locate code by symbol. Nothing here has been implemented. Shared
acceptance rules are in R22.

**State of the area.** R05, R11, R16 and R17 held. There is one session
reader (`channels.read_channels` → `loader.read_session`) and one pairing
module; the tuning pipeline does not bypass `compare_channels`. No
`iterrows` or `apply(axis=1)` on session frames. No Xterra constants in shared
code: stoich has no float default anywhere (R05.1), and displacement, ratios
and tire come from `VehicleParameters`. No session is ordered by directory
name. What is left is second-order: a read pattern the digest already paid to
learn, a bin rule that is one rule in name only, a silent-zero in the digest,
and files with clean seams.

The cross-cutting copies found here (`_aware`, `_iso`,
`model_validate(load_yaml(…))`, the bin rule, time-lookup leftovers) are in
[R24](archive/R24-shared-primitives.md).

- [x] **R26.1 The workbench reads each session once per channel.**
  `workbench._read_optional` loops
  `for spec in dict.fromkeys(specs): read_channels(session, [spec], …)`, one
  scan of the parquet chunks per spec, so that one unresolvable name does not
  fail the rest. `tuning_digest._read_specs` records what that costs: "a
  24-minute capture went from seconds to 228 s". `shared_session_read` exists
  for this and `workbench.py` never enters one. `trim_surface` does it twice
  per session (five reads, then seven, then one for baro: about thirteen
  scans per session, times the sessions selected), in the workbench child
  behind the heaviest dashboard page.
  - [x] Time `trim_surface` on one 20-minute tuning session with
    `SharedSessionRead.disk_reads` counting. **Bench Pi 5, 2026-12-31, the same session:
    1 scan, 2.3 s the first time and 1.5 s after, 312 MB peak**, with the same result as the
    laptop byte for byte. The laptop, both ways:
    Session `_capture-tuning-2026-11-12T034249` (20.7 min, 1.78 M rows, 34.5 MB),
    scans counted by wrapping `channels.read_session`, one process, laptop
    under other sessions' load (so seconds are indicative, scans are exact):
    `trim_surface` 13 scans / 41.0 s before, 1 scan / 6.6 s after;
    `timing_surface` 4 / 11.6 s to 2 / 8.4 s (values, then the barometer in
    `conditions_block`); `session_frame` 6 / 16.6 s to 1 / 5.9 s. The result of
    each, `json`-dumped, is identical before and after (HEAD vs this tree, same
    inputs). Script: `<scratchpad>/r261/bench.py`.
  - [x] Wrap each per-session body in
    `with shared_session_read(session, specs, …)` (no behavior change), or
    resolve spec names against the catalog first and make one call.
    Chose the wrap: `read_channels` still runs once per spec, so a name that
    does not resolve (or whose rows refuse it, e.g. `_did_series` on pre-K01.1
    rows, which is decided from the data) fails alone exactly as before; a
    one-call read would fail the whole batch and need that isolation rebuilt.
    `_read_optional` itself enters the block (every caller: `_aligned_or_missing`
    for `trim_surface`, `timing_surface`, `pull_comparison`, the barometer, the
    regime channels), and `session_frame` and `trim_surface` enter an outer one
    that the inner ones reuse. `tests/test_workbench_analysis.py::
    test_read_optional_reads_the_session_once_and_isolates_each_spec` (an
    unresolvable, an absent and present specs: 4 scans in the old loop, 1 now,
    frame and `unresolved` equal to the old loop's),
    `test_session_frame_and_value_surfaces_read_each_session_once`.
  - [x] `trim_surface`: derive "missing" from what the first read returned and
    drop the second. One `_read_optional` of all seven specs; `_not_captured`
    names the missing from the required five (the optional bank 2 never
    appears in `missing`), and the barometer read for `conditions_block` is
    served from the same scan (`baro_reads`).
    `test_trim_surface_reads_each_session_once_including_the_barometer`
    (two sessions, two scans) and
    `test_trim_surface_not_captured_keeps_missing_order_and_reads_once`.
  - Must not change: `Unavailable.missing` order, the `not_captured` /
    `refused` split. Held: `test_trim_surface_not_captured_keeps_missing_order_and_reads_once`
    compares against the old `_aligned_or_missing` logic kept in the test with
    one spec unresolvable, one resolvable but absent, the rest present
    (`missing` = required order, the unresolvable one in its place). The
    `refused` kind is `_session_delivery`'s and untouched. Gate:
    `pytest -m ""` over every test file naming the workbench modules or
    `shared_session_read`, ruff, mypy green.
  - Verified independently: byte-identical JSON (HEAD vs tree) for
    `trim_surface`, `timing_surface`, `session_frame` and `pull_comparison`
    on five real sessions (current and old DID-only tuning captures, a default
    session); `pull_comparison` over two sessions 8 → 4 scans. Cost: one
    session's union frame is held at once, so peak RSS rises
    (laptop, 20.7-min capture: `trim_surface` 296 → 310 MB, `timing_surface`
    276 → 335 MB, two-session `pull_comparison` 273 → 398 MB). The frame is
    freed per session, so a multi-session selection does not stack it; the
    workbench child's `RLIMIT_AS` is 4 GiB on the 8 GB Pi. A session several
    times larger than 43 MB on disk was not measured against that cap.

- [x] **R26.2 The digest reports a failed read as "none measured".**
  `tuning_digest.py` has eleven `except Exception`. Three of them turn an
  exception into a count: `_infer_wot` (`except Exception: measured = 0`),
  the Mode 01 branch of `_wot_inventory` (`paired = 0`) and the tagged-pull
  branch (`pass`, then falls through to inference). Those counts feed the note
  "WOT seconds were captured but none carry both a measured and a commanded
  AFR … delivery error cannot be computed". A read that raised on a bad spec
  or a corrupt chunk is then stated as a fact about the drive. This is
  `AGENTS.md`'s "an empty result must say which kind of empty it is".
  - [x] Catch the set `workbench._read_optional` catches
    (`ChannelSpecError`, `ValueError`, `KeyError`); carry the cause in
    `WotInventory.reason` (the field exists) and log it with the session name.
    Done in `tuning_digest.py`: `_READ_FAILURES` is that set; the three blocks
    now catch only it, log `log.warning(... session_dir.name ...)`, and put
    "could not read <specs>: <cause>" in `reason`. New `WotInventory.read_failed`
    (also in `to_dict`) marks a count as unknown, not zero; `_section_wot`
    then emits "WOT inventory is incomplete — a read failed: <cause>" instead
    of the "none carry both ... delivery error cannot be computed" note. A
    failed tagged read falls through to inference as before but the result
    carries `read_failed` and says the tags could not be used (the tagged
    `try` now wraps only the `read_channels` call). Anything outside the set
    propagates to `digest._tuning_section`, which already turns it into
    `{"available": False, "kind": "failed", "error": ...}` (MemoryError
    re-raised). Left alone, as the item allows: the two first-read
    `except Exception` blocks (`_infer_wot`, Mode 01) already return
    `unavailable` with the cause and no count.
  - [x] Test: make `read_aligned` raise and assert the digest says it could
    not read, not that no pair exists. `tests/test_tuning_digest.py`: Mode 01
    pair read and tagged read through `compute_tuning_digest`; the inferred
    measured-AFR read through `_infer_wot` directly (the digest never reaches
    it on the Xterra DID profile, whose measured AFR is refused for want of a
    baro); each paired with a test that a `RuntimeError`/`TypeError` still
    propagates. `pytest tests/test_tuning_digest.py -n0`: 27 passed; the other
    `tuning_digest` test files: 89 passed.
  - Same shape found, not changed (follow-up): `tuning_digest.py` baro read
    in `_measured_afr_summary` (`baro_long = None` is then reported as
    "baro_missing"), the bank read there (`continue`, bank silently absent),
    `_did_pull_inventory` RPM read ("RPM provider could not be read", no
    cause) and the per-spec read fallback in `_read_specs`. Also
    `_coverage_notes`, which prints "{n} WOT seconds, {with_afr_pair}
    carrying an AFR pair" without checking `read_failed` (probably
    unreachable when the same read fails, but it is the same shape; found by
    the verifier).

- [x] **R26.3 The catalogs are validated again on every `read_channels`.**
  `channels.py` builds a `_Catalogs` per `raw_read_filters`, `read_channels`
  and `rescale_channel_rows` call. `decode/bindings.load_bindings` has no
  cache; `decode/dids.load_did_map` caches the parse and re-validates. Each
  measured about 10 ms on the laptop (pydantic over `data/dids.yaml`,
  296 kB). `read_channels` has 39 call sites; with R26.1 that is a quarter of
  a second of validation per session.
  - [x] A module cache keyed by `(path, mtime_ns, size)` that `_Catalogs`
    shares. `load_did_map`'s docstring says each caller gets its own model to
    mutate: find out whether any caller does, and return a copy only if so.
    Evidence: `load_did_map` and `load_bindings` both go through
    `src.yaml_load.load_yaml_model` (R24.3), so `_Catalogs` (unchanged) shares
    one cached model per file; `dids._parsed_yaml` removed. No caller mutates
    the returned models: a static scan of every `load_did_map`/`load_bindings`
    caller in `src`, `scripts`, `tools` (the `model_copy(update=...)` sites
    build new models), and the verifier's own AST scan agrees. A scratch pytest
    plugin (not committed) that snapshotted each cached model's JSON and
    compared on every hit also logged no drift across a 5923-test sweep of every
    test file mentioning the loaders (1 unrelated failure, in
    `test_plant_validation_ecu_outputs`). So no copy is returned.
    `tests/test_yaml_load_model.py::test_an_edited_dids_yaml_is_picked_up_by_the_next_read_channels`
    (edit in `tmp_path` seen by the next `read_channels` and `raw_read_filters`).
    Measured on the laptop (median of 40 calls, hand-built 3-row frame with one
    DID row, not a session; ratios, not Pi numbers), command
    `.venv/bin/python <scratchpad>/bench.py` (loads `data/dids.yaml` and
    `data/bindings.yaml`, times `load_did_map`, `load_bindings`,
    `read_channels(frame, ["did:ECM_COOLANT_TEMP"])`, the same plus
    `decoded:ECM_COOLANT_TEMP`, and `raw_read_filters` on both specs):

    | call | before | after |
    |---|---|---|
    | `load_did_map` | 6.71 ms | 0.04 ms |
    | `load_bindings` | 16.0 ms | 0.04 ms |
    | `raw_read_filters` (2 specs) | 26.0 ms | 0.15 ms |
    | `read_channels` (1 did spec) | 24.2 ms | 13.9 ms |
    | `read_channels` (did + decoded) | 53.7 ms | 31.8 ms |

    Absolute numbers vary with laptop load; the ratio is what reproduced. The
    verifier's re-run measured `load_did_map` 1.99 to 0.01 ms, `load_bindings`
    4.41 to 0.01, `raw_read_filters` 6.94 to 0.04, `read_channels`
    5.71 to 3.67 and 14.43 to 6.63. The remaining `read_channels` cost is the
    frame work, not the catalogs.
    The first call after a file change still pays the parse and validation.

- [x] **R26.4 `vehicle/profiles.py` (1,724 lines) is six modules.** By line
  range: schema and naming; registry file I/O and overlay merge;
  edit / delete / restore with their evidence rules; active-profile resolution
  from the VIN probe; path scoping (`scope_config`, `profile_data_paths`,
  `operational_file`); legacy-calibration migration. The flash-history
  accessors (`active_registry`, `active_flash_history`,
  `_flash_history_cache`) read `tune_revisions.yaml` and belong with
  `tune_revisions.py`, which does not import `profiles`: the three
  function-level imports hide no cycle. `active_flash_history` is on the
  per-tick feature path (`features/live.py`) and re-reads and hashes both
  registry files each tick.
  - [x] A `src/vehicle/profiles/` package (`model`, `edit`, `resolve`,
    `scope`, `legacy`) whose `__init__` re-exports every name now imported
    (107 import sites). Flash history moves to `tune_revisions.py` or
    `flash_history.py`.
    `src/vehicle/profiles.py` is gone; `profiles/model.py` (338 lines: schema,
    naming, registry I/O and overlay merge), `edit.py` (586: edit, revert,
    delete, restore, the evidence rules, and `ProfileResolution` with its
    process record, which the rules read and `resolve` writes), `scope.py`
    (201: `scope_config`, `profile_data_paths`, the profile data locations),
    `legacy.py` (216: adoption and migration of the pre-R05.15 directory),
    `resolve.py` (363: the VIN-probe resolution), and `__init__.py` (227:
    re-exports of every public name the module had, 64 names). Imports run one
    way: `model` < `scope`, `edit` < `legacy` < `resolve`
    (`test_a_profiles_module_imports_only_below_itself`). One placement differs
    from the item's list: `operational_file` is in `legacy`, not `scope`. It falls
    back to `legacy_operational_dir`, and `legacy` needs `scope`'s `operational_dir`
    and `source_registry_path`, so the other way round is a cycle. The flash history is the new `src/vehicle/flash_history.py`
    (`active_registry`, `active_flash_history`, `_flash_history_cache`, and with
    them `active_registry_path` and `active_registry_sources`, which only name the
    files it reads); its three function-level imports are module-level there.
    `tune_revisions.py` itself is untouched: putting the accessors in it would
    make it import `profiles`, which imports it.
    **Moved code is body-identical.** `<scratchpad>/r264/ast_proof.py` compares
    `ast.dump` of every top-level definition in `git show HEAD:src/vehicle/profiles.py`
    against the new modules: 97 names, 97 present once, 95 identical, and the 2
    others (`active_registry`, `active_flash_history`) identical once their three
    hoisted function-level imports are removed. Nothing missing, nothing extra.
    **Re-exports.** `src.vehicle.profiles` re-exports all 64 public names (the 51
    any file imports, plus the rest of the old surface); the four flash-history
    names (`active_registry`, `active_registry_path`, `active_registry_sources`,
    `active_flash_history`) are served by a module `__getattr__` (PEP 562, with
    `TYPE_CHECKING` imports so mypy sees the real types): `flash_history` imports
    `profiles.legacy` and `profiles.scope`, which run the package `__init__`
    first, so an eager import there fails whichever of the two is imported first.
    `test_each_module_imports_first_in_a_fresh_interpreter` imports each of the
    seven modules first in a clean interpreter; `import src.vehicle.profiles`
    still loads no pandas. Private names are not re-exported: the one caller that
    used one (`tests/test_profiles.py`, `_scope_file`) imports it from
    `src.vehicle.profiles.scope`.
    **Monkeypatch traps: none to repoint.** No test or script patched an attribute
    of `src.vehicle.profiles` (`monkeypatch.setattr(<profiles alias>, ...)`,
    `"src.vehicle.profiles.X"` strings, `patch.object`, direct assignment): the one
    module alias, `profiles_mod` in `tests/test_profiles.py`, was used only to read
    `_scope_file`. `test_nothing_patches_a_name_the_package_only_re_exports` (an
    `ast` walk of `src`, `scripts`, `tools`, `tests`, with
    `test_the_tripwire_for_a_patch_through_the_package_can_fail`) keeps it so.
    **Pickles and caches.** Nothing persists `src.vehicle.profiles.<Class>` names:
    the IF artifact payload holds sklearn models and dicts, and the score cache
    (`src/models/evaluation_cache.py`) is keyed by a hash of every `src/**/*.py`
    path and byte, so any move already invalidates it. The two things pickled
    across a process boundary, `CanaryConfig._scope_source` (a `VehicleProfile`, to
    the scoring child) and the `ProfileEditError` family, now pickle by reference to
    `src.vehicle.profiles.model` / `.edit`
    (`test_the_classes_that_cross_a_process_boundary_pickle_from_their_new_modules`;
    `tests/test_exceptions_pickle.py` still holds every class to it). Logger names
    are now `src.vehicle.profiles.resolve` and `.legacy` (children of the old name,
    so `caplog.at_level(logger="src.vehicle.profiles")` still reaches them).
  - [x] `active_flash_history` per tick: R29.9's memo already did the work that
    mattered, so no second memo was added. `load_tune_revisions` now caches the
    parse by file identity (`load_yaml_model`, with its racy-window rule), so
    what each call still does is `active_registry_sources` (two `exists`) and one
    `read_bytes` + sha256 per file to build the bytes key. Measured at HEAD, median
    of 300 calls on the laptop, Xterra scoped config: 0.034 ms with the 10 kB
    tracked registry alone, 0.036 ms with an operational copy beside it (parse
    memo alone, 0.038 ms); the same after the move (0.034 and 0.035 ms,
    `<scratchpad>/r264/bench_flash.py`). A stat-keyed memo in front of that would reintroduce
    the coarse-mtime stale read the bytes key exists for
    (`test_an_edited_flash_history_is_reread`), to save ~30 microseconds per tick.
  - [x] Must not change: `scope_config`'s output, the registry file format, the
    bytes-keyed flash-history cache
    (`test_an_edited_flash_history_is_reread`).
    `tests/fixtures/scope_config_golden.json` was generated by
    `tests/test_profiles_split.py::scope_snapshot` run against the unsplit
    module (HEAD `2f83f934`): for each of the four tracked example configs and
    each of the two profiles in the tracked `profiles.yaml` (2008 and 2013
    Xterra) plus a synthetic profile with no year or VIN, every dotted field of
    the whole config that scoping changes (25 paths, nothing removed), the
    `_scope_source` identity, idempotence, the re-scope refusal text, and
    `rescope_like`. `test_scope_config_returns_what_it_returned_before_the_split`
    compares the split module field by field (12 entries, passed);
    `test_the_vehicle_block_is_the_profiles_own` holds the `vehicle:` block, which
    follows `profiles.yaml` edits, to the property instead. The registry format
    is untouched (`REGISTRY_SCHEMA_VERSION`, `save_registry`, `load_registry` are
    in the AST proof; `tests/test_profiles.py`, `test_profile_edit.py`,
    `test_profile_delete.py`, `test_operational_calibration_scope.py` pass).
    `test_an_edited_flash_history_is_reread` passes on the moved cache.
    Gate: `ruff check .`, `ruff format --check .`, bare `mypy` clean; `pytest -m ""
    -n 4` over the 96 test files that import `src.vehicle.profiles` or mention
    `tune_revisions`, `flash_history` or `active_registry`, plus
    `test_layering.py`, `test_state_dir.py`, `test_config_golden.py`: 2485
    passed, 1 xfailed, 1 failed
    (`tests/test_exceptions_pickle.py::test_the_bases_reach_the_classes_that_were_hand_written`,
    which names the R29.7 agent's untracked `TuningStorageSwitchError` in
    `src/control/tuning_mode.py`, not a profiles class).
    `src/vehicle/` is in `scripts/ml_paths.txt`: the push gate adds the
    `ml_training` tier for this change.

- [x] **R26.5 `signals/afr.py` (1,513 lines) is five modules, and its error
  surface is used only by its own tests.** Calibration schema; baro samples;
  sensor-to-AFR transform; target lookup (about 350 lines); frame appenders.
  `afr_error_surface` has no caller in `src/`, `scripts/` or `tools/` — four
  tests in `tests/test_afr.py` and nothing else — and bins rpm × load its own
  way in a layer-0 module. The production surface is `workbench._cells`.
  `signals/derived.py` has the same shape on a smaller scale: `TripSummary`,
  `summarize_trip` and `_accel_metrics` are a per-trip report, not a signal
  formula.
  - [x] Operator question: `docs/roadmap/capture-profiles.md` still lists the
    AFR error surface as "software complete; data blocked". Keep it for that,
    or delete it with its tests? (The `engine-management` skill's
    `canary-workflow.md` also points readers at it; see L01.23.)
    Answered 2026-12-08: delete it. Done: `afr_error_surface` and its
    `__all__` entry are gone (its imports `cell_codes`, `cast`, `Any` went
    with it); `tests/test_afr.py` lost the two tests that were only the
    surface (`test_afr_error_surface_excludes_censored_samples`,
    `..._bins_every_breakpoint_by_the_one_rule`) and the surface assertions
    in the other two (`test_decel_fuel_cut_is_censored_like_the_rich_floor`,
    `test_engine_load_never_reaches_the_target_lookup`, whose censoring and
    refusal assertions stay). `test_afr_package.py` pins that it stays gone.
    `capture-profiles.md` 4.5 says it was deleted 2026-12-08 and the
    production surface is `workbench._cells`; one-line notes in P02, R24 and
    L01. `canary-workflow.md` line 95 still names it: its owner is a
    separate dispatch (L01.23), the exact edit is in the R26.5 report.
  - [x] `signals/afr/` package behind a re-exporting `__init__`
    (`calibration`, `baro`, `transfer`, `target`, `flash_history`, `frame`).
    Done 2026-12-08, behavior unchanged. Modules as named: `calibration` (the
    schema models, `AfrCalibration`, `load_afr_calibration`; 677 lines),
    `baro` (`BaroSamples`), `transfer` (`VoltageAfr`, `voltage_to_afr`),
    `target` (`ChannelUnits`, the load-axis refusal, `target_afr`,
    `target_afr_by_revision`, the `TARGET_AFR*` channel names; 299 lines),
    `flash_history` (`FlashHistory` and its two implementations), `frame`
    (`append_afr_channels`, the bank-balance appender, `_logged_refusals`).
    Each imports its owner, never `src.signals.afr`
    (`test_afr_package.py` parses every module's imports). Inventory: 72 files
    name `src.signals.afr`; every one imports public names the facade still
    serves, so none changed. Three tests reached inside: the two that reset
    `_logged_refusals` (`test_detector_evaluation_golden.py`,
    `test_target_afr_revision.py`) now patch `afr.frame`, which owns the set
    (patching the facade would have patched nothing), and that test's caplog
    logger is `src.signals.afr.frame`; `test_anomaly_signals_table`'s
    "no `did:` in shared code" scan read `inspect.getsource(afr)`, which for a
    package is only the facade, so it now globs the package's files. No
    pickled type changes meaning: classes now report
    `src.signals.afr.<module>`, and the facade resolves the old path.
    `tests/test_afr_package.py`: 54 tests, `is`-identity for all 45 exported
    names against their owning module, `__all__` equals the owner map, and the
    no-facade-import rule. `tests/layers.py` needed nothing (`signals` is one
    layer). Not edited: `data/nissan-xterra-2008/afr_calibration.yaml`'s
    comment still says `src/signals/afr.py` (its sha256 is pinned in
    `feature_pipeline_golden.json`; a comment edit there broke
    `test_feature_pipeline_golden`, so it was reverted).
  - [x] Trip summary to `signals/trip.py` or `analysis/`.
    Done 2026-12-08: `src/signals/trip.py` (`TripSummary`, `_accel_metrics`,
    `summarize_trip` and the five constants only they use); `signals` is
    layer 0 and `trip` needs only `derived`, so `analysis/` was not needed.
    `derived.py` re-exports both names through a module `__getattr__` with a
    `TYPE_CHECKING` import (a top-level import is a cycle, since `trip`
    imports `derived`); `derived.py` lost 210 lines. `trip_summary_sidecar`
    imports `trip` directly; `test_derived.py` imports the moved names from
    `trip`. Pinned before moving: `tests/test_trip_summary_pin.py` with
    `fixtures/trip_summary/golden.json` and `trip_summary.json` (a 89 s
    synthetic drive with a 0-60, a quarter mile, idle and 6 fuel-cut rows,
    under uncorrected and 0.9203 road speed, plus the empty frame; the
    sidecar compared as bytes at a fixed `now`). Green before and after the
    move with no change to the goldens. `is`-identity for the re-exports in the
    same file.
  - Gate (2026-12-08): `ruff check .`, `ruff format --check .`, `mypy src`
    clean; `pytest -n 6` over the 49 test files that name `src.signals.afr`,
    `TripSummary`, `summarize_trip` or import `derived`, plus
    `test_afr_package.py` and `test_trip_summary_pin.py`: 1733 passed, 2
    skipped; `test_afr.py`, `test_derived.py`, `test_layering.py`,
    `test_source_rules.py`, `test_artifact_lineage.py`,
    `test_trip_summary_sidecar.py`, `test_trip_report_script.py`,
    `test_detector_evaluation_golden.py` among them. `src/signals/` is in
    `scripts/ml_paths.txt`: `pytest -m ml_training -n 6` (the whole tier):
    125 passed, 1 skipped.

- [x] **R26.6 `signals/fsm.py` mixes serve-time limits with a PDF scraper.**
  `PhysicalLimit` and `PHYSICAL_LIMITS` are imported by
  `preprocessing/derived_store.py` and `plausibility/limits.py`. The other
  ~400 lines (`clean_param_name`, `extract_param_names`,
  `extract_pdf_section*`, `classify_spec`, `parse_ranges`) are used only by
  `tools/extract_fsm_signals.py` and `tests/test_fsm.py`.
  `tests/test_runtime_dependencies.py` exists because pdfplumber once
  crash-looped the daemon through this module.
  - [x] Move the extraction helpers to `signals/fsm_extract.py` or into the
    tool, so "no pdfplumber at serve time" is structural rather than tested.
    Done 2026-11-15. `signals/fsm_extract.py` (new, in `src`, not the tool:
    two users, `tools/extract_fsm_signals.py` and `tests/test_fsm.py`, and
    tests import from `src`, not `tools`) holds `clean_param_name`,
    `looks_like_param_name`, `extract_param_names`, `classify_spec`,
    `parse_ranges`, `extract_physical_limits_from_fsm` (only the tests call
    it), `extract_pdf_section_with_specs` and their regexes and noise table.
    `fsm.py` is now `PhysicalLimit` and `PHYSICAL_LIMITS` with a stdlib-only
    import (`dataclass`); it names neither `pdfplumber` nor `fsm_extract`.
    `ast.dump` (docstrings stripped) of all 19 top-level definitions of HEAD's
    `fsm.py` against the two modules: 19 identical, 0 missing, 0 extra.
    `tests/test_runtime_dependencies.py` gained two fresh-subprocess tests that
    check `sys.modules` (not a blocked import): `src.signals.fsm` plus the
    daemon entry modules, and `src.signals.fsm` alone, load neither
    `pdfplumber` nor `src.signals.fsm_extract`. `test_layering` needed no
    change (`signals` is already a layer). Gate: ruff, format, mypy src clean;
    pytest `test_fsm`, `test_runtime_dependencies`, `test_layering`,
    `test_source_rules`, `test_derived_store`, `test_plausibility`,
    `test_quality_gate`, `test_cold_start_imports`, `test_rom_editor`: 334
    passed.
    Re-verified 2026-12-10 (parent box ticked; the sub-item was done and the
    parent left open): `src/signals/fsm.py` is 169 lines, its only import is
    `dataclasses`; the only importers of `fsm_extract` are
    `tools/extract_fsm_signals.py` and `tests/test_fsm.py`, nothing on the
    serve path (`rg "fsm_extract" src` finds only the module itself and
    comments). `fsm.py` does not re-export the scraper names, deliberately:
    no caller imports them from there (`tests/test_fsm.py` already imports
    `fsm_extract`), and a re-export would make `fsm` import `fsm_extract`,
    which `test_runtime_dependencies` pins as never loaded at serve time.

- [x] **R26.7 `analysis/digest.py` (1,056 lines) is a memory-admission gate
  plus digest compute.** About 450 lines (`DigestSkipped`, `DigestBudgets`,
  the three `*_budget` functions, `digest_preflight`,
  `write_digest_skipped`, `_ranked_start`, …) decide whether a digest may run;
  the rest computes and persists one. They meet at one call.
  - [x] `analysis/digest_admission.py`, re-exported from `digest.py` until
    callers move. D03.63 touched this region recently; go after it.
    `digest_admission.py` (600 lines) holds the budgets, `DigestBudgets`,
    `digest_preflight`, `DigestSkipped`, `write_digest_skipped`,
    `clear_digest_skipped` and the top-level lock and rank rules
    (`_TOP_LEVEL_LOCK`, `_ranked_start`, `_top_level_may_take`, ...), 35
    top-level definitions moved verbatim. `digest.py` is 552 lines and imports
    them; `SCHEMA_VERSION` moved with `DigestSkipped`, which defaults to it.
    `ast.dump` of all 55 top-level definitions of HEAD's `digest.py` against
    the two modules: 55 identical, 0 missing, 0 extra (only `log` is written
    twice: the admission module's is `getLogger("src.analysis.digest")`, so the
    refusal warning keeps the logger name the Pi's logs address). One
    `_TOP_LEVEL_LOCK` object, shared by `write_digest` and
    `write_digest_skipped`. Repointed `src/control/trip_end.py`'s import of the
    private `_MIB` to `digest_admission`; every public name and
    test-imported name still imports from `digest` (`__all__` gained
    `REASON_INTERRUPTED_AT_SHUTDOWN` and `TOP_LEVEL_RANK_KEY` so mypy sees the
    re-export). No test patched a moved global of `digest`.
    `tests/test_analysis_module_splits.py` pins the re-exports to the owner's
    objects, the logger name and the single lock. Tests importing either
    module (37 files, plus `test_layering`, `test_source_rules`,
    `test_cold_start_imports`, and the evidence/droop files below): HEAD
    1,103 passed 3 skipped, HEAD plus this change 1,103 passed 3 skipped.

- [x] **R26.8 `analysis/channels.py` (1,414 lines): reading and alignment
  separate cleanly.** Read plan and narrowing (`raw_read_filters`,
  `SharedSessionRead`); series builders and `read_channels`; alignment
  (`read_aligned`, `align_long`, `as_of_*`), which is pure frame code and is
  most of what `workbench` and `tuning` import. `align_long` also filters
  `long[long["spec"] == name]` once per spec; one `groupby("spec")` does it in
  a pass.
  - [x] `channels_align.py` and `channels_plan.py`, re-exported. After R26.1
    and R26.3, which touch the same functions.
    Split by dependency, not only by the three groups named above. `channels.py`
    is 500 lines: the series builders, `read_channels`, `read_aligned`,
    `rescale_channel_rows`. `channels_plan.py` (797 lines, 42 definitions) is
    everything that decides what to read and reads it: the spec grammar and
    catalogs, `raw_read_filters` and narrowing, `SharedSessionRead`, the
    acquisition clock and `read_acquisition_frame`. The grammar and the clock
    had to go with it because `SharedSessionRead` and `parse_spec` sit under
    both halves; otherwise `channels_align` and `channels_plan` would import
    each other. `channels_align.py` (232 lines, 10 definitions) is the pure
    frame code: `AS_OF_ATTR`, `as_of_validity`, `as_of_refusal`,
    `refuse_as_of`, `concat_channel_frames`, `align_long`. `read_aligned` stays
    in `channels.py` because it calls `read_channels`; moving it would make
    `channels_align` import `channels`, which re-exports it. Every public name
    imports from `channels` unchanged (`__all__` of the 23 re-exports).
    `ast.dump` of all 65 top-level definitions of HEAD's `channels.py` against
    the three modules: 65 identical, 0 missing, 0 extra, none defined twice.
    Facade hazard, swept with `ast` over src, scripts, tools, tests and
    data/: no string patch target; module-attribute uses were
    `channels.read_session` (three tests), `channels._on_acquisition_clock` and
    `channels._Narrowing` (`tests/test_channels_raw_read.py`). Every
    `read_session` call now lives in `channels_plan`, so those tests
    (`test_channels_raw_read.py`, `test_tuning_digest.py`,
    `test_workbench_analysis.py`) patch `channels_plan` (one target, and
    `test_every_session_read_of_channels_goes_through_one_module` keeps it so).
    The patches of `channels._raw_read_filters`, `_read_columns` and
    `_narrowing` stay on `channels`: `read_channels`, their only caller on
    those paths, is still there. `compare_evidence` and `delivery_evidence`
    hash `channels.py` into `code_version`; they now hash `channels_plan.py`
    and `channels_align.py` too, or an edit to the reader would not change the
    evidence's code version. Tests importing either module (same set as
    R26.7): HEAD 1,103 passed 3 skipped, HEAD plus this change 1,103 passed 3
    skipped. `ruff check .`, `ruff format --check .` and bare `mypy` clean;
    `test_layering` green.
    Not done: the `align_long` filter `long[long["spec"] == name]` once per spec
    (one `groupby("spec")`). That is a change of code, not a move, and would
    break the verbatim comparison above; it is the open sub-item below.
  - [x] `align_long` (`channels_align.py`): one `groupby("spec")` in place of
    the per-spec `long[long["spec"] == name]` filter, with a test that the
    aligned output is identical.
    Done 2026-12-10. `by_spec = dict of long.groupby("spec", sort=False,
    observed=True)`; a requested spec with no rows gets `long.iloc[0:0]`, so
    its column is built from the same empty frame the boolean filter gave.
    `tests/test_session_frame_vectorization.py` keeps the old function as an
    oracle and asserts `assert_frame_equal(check_exact=True)` over 7 argument
    sets (both `require_all`, `last`/`mean`, `max_staleness`, `with_age`,
    500 ms/2 s grids) x 4 seeded frames with out-of-order rows, duplicate
    timestamps and NaN values and one requested spec with no rows; a held
    (change-only, `AS_OF_ATTR`) spec with a spec asked twice; 0, 1 and 2-row
    frames; `object` and `category` `spec` columns. Measured on the laptop
    (machine shared with six other agents, best of 3-5), on the stored
    `_tuning-2026-08-05T142720` session read for six `obd:` specs (48,984
    long rows, four of them present): 261.7 ms before, 268.4 ms after, i.e.
    no change at six specs (the per-spec cost there is the per-cell
    `groupby("bucket")`, not the filter); the same rows relabelled over 60
    specs: 2,451 ms before, 1,772 ms after (-28 %). A win only at many specs,
    so this is a tidy-up with a modest gain, not a hot-path fix.

- [x] **R26.9 `GpsTracker` is daemon state that lives in `analysis/`.**
  733 lines; `observe` runs per telemetry record and `persist` fsyncs. It is
  imported by `daemon/components.py`, three dashboard modules and
  `control/trip_end.py`.
  - [x] Use the durable helper from R23.13 in `persist`. Moving the class out
    of `analysis/` needs a layer decision in `tests/test_layering.py`; do it
    only if something else forces it.
    **Done 2026-11-15 with R23.13 (a9742919).** `persist` is
    `atomic_write_text(self._state_path, payload, mkdir=True, durable=True,
    hidden_tmp=True)`: best-effort fsync (a failure is logged and the totals
    still land), the fixed hidden `.<name>.tmp` it had at HEAD. Pinned by
    `tests/test_gps_tracker.py::test_persist_survives_a_failed_fsync` and
    `tests/test_atomic_write.py`'s "os.fsync only in atomic_write" check. The
    class stays in `analysis/`: nothing forced the move.

- [x] **R26.10 Per-row Python loops on session frames.** Mostly cold; listed
  so they are found once.
  Done 2026-12-10, all three sites. Every one keeps its old implementation
  as an oracle in `tests/test_session_frame_vectorization.py` (95 tests) and
  asserts exact equality: `assert_series_equal(check_exact=True)` and equal
  NaN positions for `speed_accel_g`, `==` on the `DetectedEvent` lists for
  the detectors, `==` on the cell dicts for the deviation bins. Timings are
  laptop, best of 3 (the machine was shared with six other agents), on the
  stored `_tuning-2026-08-05T142720` session's `obd:SPEED` rows (17,402
  rows, 5 idle periods and 5 stops found by both versions) unless noted.
  - [x] `signals/committees.speed_accel_g`: 58.4 ms -> 20.2 ms for the 17,402
    rows; 491 ms -> 64 ms for 174,020 rows (a training-sized frame; the
    remaining time is `pd.to_datetime` and the Series round trip). The
    scalar pointer's row `i` reference is the newest `j < i` with
    `seconds[i] - seconds[j] >= span`; on a finite, non-decreasing clock
    that predicate is monotone in `j`, so `previous_sample_indices` finds it
    and a fix-up loop walks it onto the loop's own float subtraction (the
    first oracle run caught a 1-in-800 miss: three equal timestamps straddling
    the boundary, where `s[i] - span` and `s[i] - s[j] >= span` differ by an
    ulp). Anything else (a step back, NaT, a non-positive span) takes the
    kept scalar loop `_trailing_accel_scalar`, so the hole semantics there
    are the old code, not a re-derivation. Oracle cases: jittery clocks with
    holes past `max_span` and NaN runs x 6 seeds x 5 span settings, regular
    clocks with the span an exact multiple of the step (7 steps incl. 1/3),
    duplicate timestamps and a single instant, 0-5 row frames, unsorted
    clock and NaT, span 0 and -1, int/string/inf speeds. An offline 3,000-seed
    stress of the two kernels (boundary-heavy grids, 3 clock offsets) found
    0 differences. `tests/test_committees*.py` green.
  - [x] `analysis/events/idle_period.py` and `events/stop.py`: run edges from
    one `np.diff` over the padded mask. `stop` also loses the O(n) backward
    scan per stop (`_last_rolling_speed`) for one `np.maximum.accumulate`:
    idle 189.8 ms -> 18.3 ms, stop 363.2 ms -> 21.5 ms. The helpers
    `_last_rolling_speed` and `_advance_past_run` are gone (no other caller;
    the old `pre_speed < 8` branch was unreachable, the lookup is strict `>`).
    Oracle cases: 12 random drives of 1,500 rows with NaN, boundary speeds
    (1.0, 1.0001, 8.0, 8.5) and three sample rates (a guard test requires
    the drives to yield at least 3 events each), 16 named edge drives (one
    row, NaN-only, all stopped, opens/ends stopped, NaN run inside a stop,
    leading NaN, ffilled NaN, negative speeds), duplicate timestamps, int and
    string speed columns, a non-zero-based index, empty and missing column.
  - [x] `analysis/session_deviations.py`: `bin_indices` over the whole
    sample array instead of `bin_index` per sample (2D and 1D); the per-cell
    sum stays a sequential Python sum, so `mean_deviation` is bit-identical.
    50,000 samples: 2D 3,436 ms -> 45.5 ms, 1D 1,798 ms -> 36.1 ms. Oracle:
    4 seeds of 600 samples with out-of-range, edge, NaN and +-inf values,
    empty and single-sample inputs.

- [x] **R26.11 Dead symbols.** Each checked by word-grep over `src`,
  `scripts`, `tools`, `tests` and `docs`:
  `analysis/refit.py` `_validation_r_squared`;
  `analysis/surface_2d.py` `_clean_xyz`;
  `analysis/fuel_comp_samples.py` `_separation`;
  `signals/fsm.py` `extract_pdf_section` (superseded by
  `extract_pdf_section_with_specs`).
  *Done 2026-11-13.* Re-grepped (`grep -rnw`) over `src scripts tools tests
  docs data` and `src/dashboard/static`: each name occurred only at its own
  `def` (and in this item); `extract_pdf_section_with_specs` does not match
  `-w`. No test, no string reference (`getattr`, registry, YAML). All four
  deleted, none had a test to take with it. `src/analysis/fuel_comp_samples.py`
  `_separation` also names an unrelated `self._separation` in
  `collection/hybrid_cycle.py`, untouched. The `extract_pdf_section_with_specs`
  docstring said "Like `extract_pdf_section`"; reworded. `pdfplumber` stays a
  function-level import there. `pytest tests/test_refit.py test_surface_2d.py
  test_fuel_comp_samples.py test_fsm.py` green; `ruff`, `mypy` clean.

- [ ] **R26.12 Large but cohesive; split only when next touched.**
  `evidence/ledger.py` `MemoryLedger` (635 lines, 28 methods): the three
  `_check_*` write rules and `assess` could become functions over an index in
  `evidence/outcome_rules.py`. `analysis/operating_context.py` (1,366): the
  pydantic declaration schema (~230 lines) could leave the evaluator.

## Looked at and fine

- `cross_reference.py` and `broadcast_correlate.py` hand-roll nearest-in-
  tolerance pairing and rank by r². `docs/analysis-pairing.md` evaluated and
  declined to change them (a different storage format; `broadcast_discovery`
  is the successor). If either is ever trusted for a binding, route it through
  `match_ordered` and `scale_stability` first.
- `tuning.compare_sessions` compares session against session per cell with a
  regime-keyed noise floor. That is not a two-signal aggregate comparison.
- `recipes/shared.py` `shared_recipes` (283 lines) is a table of
  declarations. R05.7's "trailing loop overwrites minimums" did not regrow.
- `MemoryLedger._refresh` is incremental and indexed; it is not a
  `JsonlStore` duplicate.
- Per-vehicle recipe and signal modules loaded by slug are an operator
  decision (2026-09-25).

## Not reviewed

`capture_coverage.py` (another session's uncommitted edits),
`kline_exchanges`, `known_cases`, `memory_verification`, `did_scan`,
`hypothesis_tracking`, `training_disposition`, `fingerprint`, `llm_assist/`,
`dyno_*` beyond one grep, most of `events/`, `vehicle/{vin,vehicle_ledger,
platforms,interventions}.py`.
