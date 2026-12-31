# M01 — Physics model accuracy

A review of the physics in the code, 2026-11-12: do the equations say what
the engine and the truck do, in the units and conditions they are used in?
Run beside the refactor review ([R22](R22-refactor-README.md)); this file is
about correctness, not structure. Nothing here has been implemented.

**Scope.** Derived channels, trip and economy figures (`src/signals/`), the
driving dyno (`src/analysis/dyno_*`), IMU frame resolution
(`src/preprocessing/imu_*`), the manifold, fuel and torque plants and the
fuel-pressure evidence (`src/analysis/engine_dynamics.py`, `fuel_plant*.py`,
`torque_plant.py`, `delivery_evidence.py`, `fuel_comp_droop.py`), the λ chain
(`signals/afr.py`, `lambda_delivery.py`), vehicle parameters and the Xterra
profile data.

**Method.** Each relation was re-derived and compared with the code, then
exercised on hand-computed cases at this truck's operating points (63–82 kPa,
idle 700 rpm / 4 g/s, cruise 2,500 rpm / 25 g/s, full throttle 5,500 rpm /
150 g/s). Two errors were reproduced by running the repo's own functions on
synthetic input (M01.1, M01.7). **No recorded session was read**, so every
size below is a derivation until someone measures it on a stored drive; each
item says what that measurement is.

**Labels.** *Error*: the code computes something other than the quantity it
names. *Out of range*: a correct formula used outside the conditions it holds
for, without saying so. *Question*: the physics cannot settle it; a
measurement or the operator can. *Vehicle fact*: a property of this truck in
shared code.

All of this is Deep-tier work (measurement and inference). Several fixes
change stored numbers (trip sidecars, derived channels, dyno results). Before
changing a channel, check whether a trained feature set contains it: if one
does, the fix is a spec change and a retrain is owed (the 2026-09 IF incident).

## What matters most

| Item | Today | True |
|---|---|---|
| M01.1 0–60 mph, ¼ mile | include the wait at the line (39.0 s for a 9.0 s run) | time from launch |
| M01.2 trip distance, average speed | 8.0 % low | ÷ 0.9203 |
| M01.2 + M01.3 reported mpg | ≈ 0.955 × true (two errors that partly cancel) | fix both together |
| M01.7 dyno pitch offset | 0.262° for a true 0.300° on a ±0.5 % crest; road-load `A` 9 % low | weight by distance |
| M01.9 "corrected" power | × 1.26–1.70 at 82–63 kPa, ±4–5 % from assumed inputs | label as extrapolated |
| M01.14 fuel-pressure droop | exact for the NA engine | under boost it reports 0 % for a 5.6 % flow loss |

## Part A — Trip, economy and acceleration figures

- [x] **M01.1 (Error) 0–60 mph and quarter-mile times include the time spent
  stationary.** `signals/derived.py` `_accel_metrics` sets `launch_t` at the
  *first* sample at or below launch speed (2 mph). While the truck sits at
  exactly 0 km/h, which is what the integer speed PID reads at a stop,
  `dist_m` stays 0, the "bogged down, abandon" test (`speed <= launch and
  dist_m > 0`) never fires, and the clock keeps the old start.
  - Reproduced through the function: 30 s at rest, then a constant 3 m/s².
    It returns 0–60 = 39.0 s and ¼ mile = 48.0 s; the run is 9.0 s and
    18.0 s at 1 Hz sampling.
  - The "best across launches" rule hides it only when some launch in the
    session had no stop before it.
  - [x] Reset `launch_t` and `dist_m` on every sample at or below launch
    speed, so the clock starts at the last one. Regression test: the case
    above.
    *Done 2026-11-12:* `_accel_metrics` rewritten as one pass; every sample
    ≤ launch speed restarts the clock and zeroes distance (which also covers
    the old "bogged down" abandon). The case above, run through the function
    on the old code, returned (39.0, **47.0**) — not 48.0 — and returns
    (8.9408, 16.3704, trap 176.8 kph) now; analytic is 8.941 s and
    sqrt(2·402.336/3) = **16.377 s** (the 18.0 s above was a slip).
    Tests in `tests/test_derived.py`:
    `test_accel_metrics_clock_starts_at_last_stopped_sample`,
    `test_accel_metrics_wait_is_excluded_through_summarize_trip`,
    `test_accel_metrics_creep_below_launch_speed_restarts_clock` (creep at
    ≤ 2 mph before the pull), `test_accel_metrics_bogged_run_does_not_count`.
  - [x] The thresholds are on raw `obd:SPEED` (M01.2), so "60 mph" is reached
    at about 65 true and the quarter mile ends at about 437 m. Use corrected
    speed.
    *Done 2026-11-12 with M01.2:* `summarize_trip` hands `_accel_metrics`
    road speed (its `SpeedCorrection`). `test_accel_metrics_run_on_road_speed`:
    true speed ramps at 3 m/s² after a 30 s wait and the ECM reports 0.9203
    of it. Corrected: 0–60 8.9408 s (60 mph reached at an indicated 55.2),
    ¼ mile 16.3704 s at 402.336 m of road, trap 176.8 km/h; analytic 8.941 s
    and 16.377 s. Uncorrected, the same trace gives 9.7151 s and 17.0701 s
    (60 mph at a true 65.2, the quarter mile at 437 m).
  - [x] At 1 Hz the crossing time is quantized to a second. Interpolate the
    crossing between samples, or report the resolution with the figure.
    *Done 2026-11-12:* linear interpolation between the straddling samples —
    speed for the 60 mph time, cumulative trapezoid distance for the
    quarter-mile ET, and the trap speed is the speed at that interpolated
    instant (docstring says so). The start is still the last stopped sample,
    so figures can read long by up to one sample interval of the real
    launch. `test_accel_metrics_crossing_is_interpolated_not_quantized`
    (4 m/s²: 6.7056 s, not 7 s); the 3 m/s² case lands within 0.007 s of the
    analytic quarter mile.

- [~] **M01.2 (Error) Trip distance integrates the ECM's speed, which reads
  0.9203 × true on this truck.** `compute_derived_channels`
  (`derived:TRIP_DISTANCE_KM`), `summarize_trip` and the live accumulator in
  `features/live.py` all integrate raw `obd:SPEED`. The bias is recorded in
  `data/nissan-xterra-2008/dyno.yaml` (`ratio_to_gps: 0.9203`), in
  `committees.yaml`, in the `gps_tracker` docstring ("wrong for distance") and
  in `docs/can-pids-dids.md`. The trip path does not apply it. Distance and
  average speed are 8.0 % low, so L/100 km reads 8.7 % high from this term
  alone. One hour at an indicated 100 km/h is 108.7 km.
  - [x] A per-profile speed correction for the Mode 01 speed channel, read by
    one function that the batch and live paths both call (they are pinned
    equal by
    `test_live_trip_integrals_match_batch_compute_derived_channels`). A
    vehicle with no measured ratio integrates uncorrected and **says so**:
    the trip summary carries a `speed_basis` field.
    *Done 2026-11-12:* `src/signals/speed_correction.py` `SpeedCorrection`
    (`road_speed`, `basis`; `TRIP_SPEED_CHANNEL = "obd:SPEED"`) is a
    **required** keyword of `compute_instantaneous_channels`,
    `compute_derived_channels`, `summarize_trip` and
    `TripSample.from_point`, so no caller can forget it. The ratio is read
    from the profile's own `dyno.yaml` `motion_sources.speed` entry for
    `obd:SPEED` by `src/vehicle/speed_correction.py`
    `trip_speed_correction(config)` (mtime-cached; no file / no entry is
    `SpeedCorrection.unmeasured`, naming which; malformed raises), not
    through a platform: another truck of the generation on other tires must
    not borrow it. Callers: `trip_summary_sidecar`, `feature_transform`
    (instant economy, gear) and `LiveFeatureSource` (trip integrals).
    `TripSummary.speed_basis` and `fuel_basis` are required dataclass fields
    (and in the TS type; `dashboard/schemas.py` `TripSummaryFields` also
    listed them but nothing validated against it, and R29.15 deleted it).
    Tests: `test_live_and_batch_apply_the_same_speed_ratio_and_fuel_cut`
    (live = batch = hand-computed, at ratio 0.9203 with a fuel cut),
    `test_distance_and_average_speed_integrate_road_speed` (1 h at an
    indicated 100 km/h = 108.66 km), `test_the_summary_states_its_speed_basis`,
    `test_the_basis_fields_are_required`, and `tests/test_speed_correction.py`
    (bounds, unmeasured kinds, malformed file, and the loader agreeing with
    the dyno's `MotionSources` schema for every tracked `dyno.yaml`).
    Maximum speed and instant economy use road speed too.
  - [x] The ratio drifts with tire wear (full tread is about 2 % of radius)
    and was measured in September on the pre-HAT receiver. Decide whether it
    is a profile constant or follows the rolling-circumference estimate
    (`/control/tires`).
    *Decided (operator, 2026-11-12): a profile constant, 0.9203 for
    `obd:SPEED`.* Provenance and the tire-wear caveat are in its `evidence`
    in `data/nissan-xterra-2008/dyno.yaml`: measured 2026-08-06T162657
    (2185 paired seconds), re-measured 0.915–0.924 on six drives
    2026-07-28..09-21 by the committee evaluator on 2026-09-25, all on the
    pre-HAT USB receiver; re-measure after a tire change.
  - [ ] *Future item (not part of this fix):* follow the per-drive
    rolling-circumference estimate (`/control/tires`) instead of the
    constant, so tire wear and a tire change track themselves.
  - [x] Bump the trip-summary sidecar's schema version so old sidecars
    recompute, and note the date in the docs: mpg trends do not carry across
    it (the same warning as the 2026-07-26 `dt` fix).
    *Done 2026-11-12:* `trip_summary_sidecar.SCHEMA_VERSION` 3 → 4 (the
    daemon route and `get_or_compute_trip_summary` recompute any other
    version); the dated warning is in its comment and in
    `docs/mcp-server.md` (`get_trip_summary`). `docs/headless-api.md` was
    dirty with another session's edit, so its row is not changed.
  - [x] `_gear_estimate` matches rpm ÷ speed against the ratio table using the
    same biased speed. It still picks correctly on this gearbox (8.6 % bias
    against 30 % spacing between 5th and 6th); apply the correction there too
    so a close-ratio box is not marginal.
    *Done 2026-11-12:* `compute_instantaneous_channels` hands
    `_gear_estimate` road speed.
    `test_gear_estimate_matches_on_road_speed`: gears 6 % apart, indicated
    8 % low; uncorrected names gear 1, corrected gear 2 (true).

- [x] **M01.3 (Error, two parts) One constant is doing two jobs: the fuel's
  stoichiometric ratio and the ECM's AFR display scale.**
  - **(a) Latent.** `analysis/tuning_context.py` fills
    `TuningContext.afr_stoich` from
    `fuel_properties(config.vehicle.parameters).afr_stoich`, and
    `lambda_delivery.to_lambda` divides the voltage route's "AFR" by it. That
    AFR comes from the ECM's own table (`afr_calibration.yaml`,
    `table_afr_x500`): it is λ times a constant the ECM's author chose, 14.7,
    whatever is in the tank. A wideband measures oxygen balance and cannot
    know the fuel. `dashboard/routes/rom_maps.py` already has it right
    (`"afr_stoich": editor.definition.afr_numerator / 128`). Today the two
    agree because `fuel_type` is `gasoline` = 14.7, so there is no numeric
    error. The day the profile says E10 (14.1), every voltage-route λ reads
    4.3 % lean at every load, which is above the 2.5 % noise floor and would
    be read as a fueling error in every cell; E85 gives 50 %. The
    `TuningContext` docstring ("it comes from the configured fuel … a
    gasoline literal is wrong for every other profile") steers the next
    editor toward that mistake.
    - [x] Carry the AFR scale on the thing that produced the number (the AFR
      calibration, or the measured-source declaration for a third-party
      gauge) and remove `afr_stoich` from `TuningContext`, so an AFR-quantity
      source cannot be converted with a fuel property. Sweep the callers
      (`delivery_evidence`, `sim_design`, `plant_validation`).
      *Done 2026-11-12:* `AfrCalibration.afr_scale` is a required field
      (Xterra `afr_scale: 14.7`, the 0xE644 table's λ × 7350 = AFR × 500);
      `MeasuredSource.afr_scale` is required for an `identity` AFR source and
      refused on `voltage_afr` (whose scale is the calibration's) and on λ
      sources; `CommandedSource.afr_scale` is required for `quantity: afr`.
      `to_lambda(..., afr_scale=)` refuses an AFR without one, and every
      `afr_stoich` parameter on the delivery, tuning-frame, channel and
      digest paths is gone: the scale is resolved from the source
      (`MeasuredSource.scale_for(calibration)`), so no caller can hand in a
      fuel property. The same defect in reverse was swept too: φ→AFR
      (`obd:COMMANDED_AFR`, the tuning frame's `equiv_ratio_afr`), the
      delivery report's AFR columns, `derived:AFR_B*` and the A/F-voltage λ
      bank balance now use `calibration.afr_scale`. `sim_design`,
      `plant_validation.fill_samples` and `tools/rom_sim.py` lost their
      `fuel_type` / `--fuel-type` (it only fed that conversion), as did
      `scripts/lambda_delivery_evidence.py` and three `tools/fuel_comp_*`
      CLIs. The ROM-maps API emits `afr_scale` (and the old `afr_stoich`
      alias). Values unchanged: the delivery samples of every
      commanded × measured route (voltage routes included) and the tuning
      frame hash identically at HEAD and after, on
      `_capture-ram-study-2026-10-04T204557`,
      `_capture-tuning-2026-11-12T010305`/`T034249` and the committed
      fixtures. Refusals: `test_an_afr_source_declared_without_a_scale_is_refused`,
      `test_an_afr_calibration_without_its_scale_is_refused`,
      `test_an_afr_reading_needs_its_sources_scale`
      (`tests/test_lambda_delivery.py`).
    - [x] Test: set the profile's fuel to something other than gasoline and
      assert the voltage-route λ does not move.
      *Done 2026-11-12:*
      `test_a_non_gasoline_fuel_does_not_move_the_voltage_route_lambda`
      (gasoline vs E85 profile through `TuningContext.from_config`; λ at the
      stoich knot = 7387/500/14.7),
      `test_the_context_carries_no_fuel_stoichiometry`,
      `test_a_non_gasoline_profiles_workbench_afr_is_the_ecms_afr`
      (`tests/test_tuning_context.py`), and
      `test_lambda_balance_is_taken_in_lambda_after_each_banks_own_transfer[e85]`
      (`tests/test_bank_balance_persistence.py`, fails on the old code).
  - **(b) Present.** `signals/derived.py`
    `FUEL_PROPERTIES["gasoline"] = (14.7, 0.745, 2.31, 43.0)` (stoich, kg/L,
    kg CO2/L, MJ/kg) are E0 values. `fuel_plant.yaml` works at 14.1 with the
    note "E10 assumed" (status `requires_measurement`), and the
    `engine-management` skill says pump fuel is E10 at about 14.1. For E10 by
    volume: stoich 14.08, density 0.749 kg/L, about 2.28 kg CO2/L, LHV about
    41.7 MJ/kg. Fuel volume = MAF ÷ (stoich · λ · ρ), so the derived figure is
    3.65 % low and mpg 3.8 % high. At 25 g/s and λ = 1 the fuel plant says
    1.773 g/s and the derived channel 1.701 g/s, for the same fuel.
    - **Answered (operator, 2026-11-12):** the truck runs whatever standard
      pump gasoline is available, usually the 10 % ethanol blend; with the
      supercharger it moves to 91 octane. So E10 is the working fuel and the
      blend is not constant: stoich lies between 14.1 (E10) and 14.7 (E0),
      the bracket `fuel_plant.yaml` already states, and any fuel-mass, economy
      or CO2 figure carries up to 4 % from the blend alone. λ does not.
    - [x] Add an `e10` fuel type (stoich 14.08, 0.749 kg/L, 2.28 kg CO2/L,
      41.7 MJ/kg), or put stoich and density in the profile, and select it for
      this truck. **Do (a) first**, or selecting it triggers the latent error.
      *Done 2026-11-12:* `FUEL_PROPERTIES["e10"]` in `signals/derived.py`,
      `"e10"` in `VehicleParameters.fuel_type` (dashboard choices follow:
      `tests/test_profile_edit.py`), and `profiles.yaml` sets
      `fuel_type: e10` for `nissan-xterra-2008` (the 2013 stays `gasoline`:
      no operator answer for it). Selected last, after (a) in this tree.
      Per sample on 2026-10-10T153117 and 2026-09-20T152758, every
      non-fuel-cut row's `derived:FUEL_RATE_LPH` moved by exactly
      ×1.038458 = (14.7·0.745)/(14.08·0.749) (8,219 rows, min = max).
      `test_e10_constants`,
      `test_e10_fuel_volume_moves_by_the_analytic_factor_per_unit_air`.
      LHV is **41.3**, not the 41.7 above: the blend arithmetic used for e85
      (0.0789 kg ethanol at 26.8 MJ/kg + 0.6705 kg E0 at 43.0, over
      0.7494 kg) gives 41.29, and 41.7 cannot be reproduced from those
      components; CO2 2.28 is that arithmetic's. LHV feeds only
      `_estimated_power_kw`'s fuel-energy route: E0 → E10 moves
      `derived:ESTIMATED_POWER_HP` / `ESTIMATED_TORQUE_NM` ×1.0028 (×1.0125
      at 41.7). Pinned by
      `test_blend_co2_and_heating_value_follow_the_blend_arithmetic[e10]`.
    - [x] The trip summary states the fuel basis it used, next to
      `speed_basis` (M01.2).
      *Done 2026-11-12:* `TripSummary.fuel_basis` (required), e.g. `e10:
      stoich 14.08, 0.749 kg/L, 2.28 kg CO2/L, LHV 41.3 MJ/kg; zero in decel
      fuel cut (obd:COMMANDED_EQUIV_RATIO = 0 on 60 rows)`, or "decel fuel
      cut not detectable (no obd:COMMANDED_EQUIV_RATIO), so fuel-cut rows
      count fuel". `test_fuel_basis_says_whether_fuel_cut_was_detectable`.
    - [x] Octane does not change stoich: 91 is still an ethanol blend, so
      these constants stay when the grade changes. What the grade changes is
      knock margin, so record the change as a vehicle event when it happens
      and do not compare spark or knock data across it without saying so.
      Z1's published power figures are on 93 octane
      (`docs/roadmap/supercharger-build.md`); the build will run on 91.
      *Done 2026-11-12 (text only, as briefed):* the `FUEL_PROPERTIES`
      comment and the comment on the Xterra's `fuel_type` in `profiles.yaml`
      say both. No machinery built.
    - [x] The `e85` row's CO2 (1.56 kg/L against about 1.64) and LHV are also
      a little low; check them when the table is touched.
      *Done 2026-11-12:* 1.64 kg CO2/L and 29.1 MJ/kg by blend arithmetic
      (85 % ethanol by volume at 0.789 kg/L, 52.14 % C, 26.8 MJ/kg; 15 % E0 at
      0.745 kg/L, 86.6 % C, 43.0 MJ/kg); the CO2 also matches the volume blend
      of EPA's 5.75 / 8.78 kg CO2/gal factors. Component figures are handbook
      values from memory, not a fetched source; the arithmetic is pinned in
      `test_blend_co2_and_heating_value_follow_the_blend_arithmetic[e85]`. Stoich
      and density unchanged.
  - With M01.2: reported mpg ≈ 0.955 × true. The two errors have opposite
    signs, so fixing one alone makes the number worse.

- [x] **M01.4 (Approximation, undocumented) Fuel is counted during decel fuel
  cut.** `_instant_fuel_g_s` computes MAF ÷ (stoich · λ) for every sample with
  λ > 0. In fuel cut the injectors are off, MAF still reads a few g/s and the
  wideband sits at its lean limit, so each second counts a little fuel that
  was not injected: 5 g/s at λ 2.0 is 0.82 L/h. `signals/afr.fuel_cut_rows`
  (PID 0x44 = 0) exists and this path does not use it.
  - [x] Measure it first on a stored mountain drive: the share of
    `derived:FUEL_USED_L` accrued in rows `fuel_cut_rows` marks. The estimate
    is about 1 % on an ordinary drive and 3 % on a long descent.
    *Measured 2026-11-12* (HEAD code, `resample_and_segment` 1 Hz grid,
    `compute_derived_channels` without calibration as the sidecar runs it;
    wideband λ present on every drive; descent = largest drop of 30 s-smoothed
    GPS altitude):

    | Drive | Whole drive: fuel, share in cut rows | Descent: drop, distance, share |
    |---|---|---|
    | 2026-09-20T152758 (mountain) | 2.706 L, **2.10 %** | 467 m over 8.9 min, 8.6 km indicated, **12.4 %** |
    | 2026-10-10T153117 (ordinary) | 3.031 L, **0.92 %** | 148 m, 11.3 km, 0.82 % |
    | 2026-08-06T162657 | 9.63 L, 1.46 % | 303 m, 12.5 km, 3.6 % |
    | 2026-09-10T142711 | 3.53 L, 2.30 % | 306 m, 7.0 km, 4.4 % |
    | 2026-10-10T134622 | 3.64 L, 1.11 % | 293 m, 7.5 km, 3.2 % |

    These are lower bounds: PID 0x44 is fresh on only 29–60 % of grid rows,
    and a row without it is not known to be in cut. On φ-observed rows alone
    the share is 3.5 % (09-20T152758) and 1.4 % (10-10T153117), and 24 % of
    the 09-20 descent. The 160 φ = 0 rows of those two drives sit at a median
    6 % throttle, 60 km/h and λ 2.0 (the wideband's lean limit), so φ 0 is
    fuel cut, not "λ unavailable" as an older test assumed.
  - [x] Zero the fuel rate in fuel-cut rows. Keep the existing rule that a
    missing λ during open-loop enrichment yields NaN, not stoich; that part is
    right and its comment says why.
    *Done 2026-11-12:* `_instant_fuel_g_s` returns 0 g/s on
    `fuel_cut_rows` for every method. `fuel_cut_rows` and
    `COMMANDED_EQUIV_RATIO_COLUMN` moved to `signals/fuel_cut.py` (`derived`
    cannot import `afr`, which imports `derived`); `afr` re-exports them, and
    `test_fuel_cut_is_defined_once` holds it to one definition under `src/`.
    The feature-frame cache moved to version 11 and hashes the profile's
    `dyno.yaml` (`test_the_feature_cache_key_hashes_the_speed_ratio_the_trip_channels_read`),
    so retraining cannot reuse pre-fix frames. The live integrals read
    the same zeroed `derived:FUEL_RATE_LPH`, so there is no live copy. The
    commanded-ratio route used to give NaN there, and the integrator bridged
    the cut with the fuelled samples either side. Removing it took 1.005 %
    of 10-10T153117's fuel and 2.379 % of 09-20T152758's (more than the
    rows' own increments, because a zeroed row also halves its neighbors'
    trapezoids). Tests: `test_fuel_cut_rows_count_no_fuel_on_the_wideband_route`,
    `test_fuel_cut_is_not_bridged_on_the_commanded_ratio_route`,
    `test_missing_lambda_outside_fuel_cut_stays_nan_not_stoich`,
    `test_a_commanded_ratio_of_zero_is_fuel_cut_not_infinite` (was
    `..._lambda_of_zero_is_absent_not_infinite`). Cross-check against the
    ECM's own fuel counter (0x551 byte 1, F01.14): in φ-0 rows it advanced on
    13 of 98 (09-20) and 19 of 60 (10-10) rows, at 0.32 and 0.68 L/h on the
    fuelled-row scale against the old 1.45 and 1.82 L/h, so zero is much the
    nearer; the residual (≈0.3–0.4 % of each drive's fuel) is the 1 Hz grid's
    φ timing at the edges of a cut.
    *Known answer, M01.2 + M01.3(b) + M01.4 together* (stored sidecar path
    `compute_trip_summary`, HEAD worktree against this tree, per sample):
    every moving row's distance increment ×1.086602 = 1/0.9203 (1,667 rows,
    min = max); every non-cut fuel-rate row ×1.038458; every cut row 0.
    Re-integrating the old per-row rates with those two changes reproduces
    the new totals to 5 decimals. 10-10T153117: 19.846 → 21.565 km, 3.0313 →
    3.1162 L, 15.40 → 16.28 mpg (×1.0570 = (1/0.9203) / 1.03846 /
    (1 − 0.01005)); 09-20T152758: 11.304 → 12.283 km, 2.7064 → 2.7436 L,
    9.82 → 10.53 mpg (×1.0719, cut share 2.379 %).

- [ ] **M01.5 (Question) MAF-based economy has never been checked against a
  fill-up.** Fuel = MAF ÷ (stoich · λ) inherits the MAF's calibration error
  1:1. The fuel plant's fitted scale (`stoich_air_per_open_ms` 0.0510) sits
  8.9 % below its stated prior (0.0560: 296 cc/min at 300 kPa → 319.7 at
  350 kPa, × 0.745 g/cc, × 14.1), and the fit does not say which of its four
  components moved. Candidates, cheapest first:
  - the injector rating's test fluid. cc/min ratings are commonly on
    n-heptane (0.684 g/cc); on that basis the gasoline mass flow is about
    4.2 % below what `× 0.745` gives. From memory of the rating convention,
    not from this part's data sheet;
  - an injector dead-time offset absorbed by a single scale;
  - the rail-pressure zero (M01.15: 337 kPa true instead of 350 is −1.9 %);
  - the MAF reading low.
  - [ ] One tank-to-tank comparison: liters at the pump against
    `derived:FUEL_USED_L` summed over the tank, distance from GPS. It assigns
    the MAF share and validates M01.2–M01.4 together. The injector headroom
    arithmetic for the supercharger rests on this scale (the implied
    full-throttle pulse is 11.2 ms at 5,500 rpm, 51 % duty).

- [x] **M01.6 Small items in `derived.py`.** Two of three bullets done
  2026-11-13; the collector's snap-to-zero is measured and stays as it is
  (decided 2026-12-31, below).
  - `_estimated_power_kw`'s fuel-energy route scales with fuel flow. Rich of
    stoich the extra fuel does not burn, so at λ 0.85 it reads about 18 %
    high. Cap the energy at the stoichiometric fuel for the air, or do not
    use it to compare pulls at different commanded AFR.
    - [x] *Done 2026-11-13:* the burn is `min(fuel, air / AFR_stoich)`, with
      the profile's fuel (`fuel_properties`, E10 = 14.08 on the Xterra) and
      `_air_g_s`, the air the fuel route already uses (MAF, else
      speed-density from MAP/rpm/IAT; the speed-density block moved into
      `_speed_density_air_g_s`, bit-identical). Lean of stoich the fuel flow
      stands; a fuel-cut row stays 0, with or without air on the row (no
      fuel burns nothing; found by the verifier: 2 of 8,570 rows of
      2026-09-20T152758, 17:47:24Z and 17:48:08Z, are fuel cut with no MAF
      sample and read NaN until `burned_g_s.mask(fuel_g_s == 0, 0.0)`).
      **Decision: without air the route refuses** (channel absent with no air
      source; NaN on a fuelled row whose air is missing), never the uncapped
      figure. Torque-PID route unchanged.
      Declaration (B08.1): `ESTIMATED_POWER_HP` now needs torque PIDs or air
      (MAF, or MAP and rpm); the fuel-rate PID, λ, PID 0x44 and IAT are its
      optional inputs (any air also yields a fuel flow, so the fuel-rate PID
      is not required); `test_derived_inputs_declared` 53 passed.
      - Known answer `tests/test_derived.py::test_fuel_energy_power_burns_only_the_stoichiometric_fuel_for_the_air`:
        100 g/s of air on E10 at λ 1.0 is 100.31 hp; at λ 0.85 the fuel rate
        is ×1/0.85 (the old reading, 118.01 hp) and the power equals the
        stoich case to 1e-9; at λ 1.2 it is 1/1.2 of it. Also
        `test_the_air_cap_uses_speed_density_air_without_maf`,
        `test_fuel_energy_power_refuses_without_air`,
        `test_fuel_cut_rows_make_no_power` (includes a fuel-cut row with
        `obd:MAF` NaN, asserted 0.0; fails without the mask).
      - Per sample on stored drives (new ÷ old power, same rows): the ratio
        is exactly λ on every capped row (max error 7e-16) and exactly 1 on
        the other rows where both are defined. That run predates the
        fuel-cut fix; the two 2026-09-20T152758 rows above were NaN under the
        cap and are 0 again, as at HEAD. 2026-10-10T153117: 817 of 1,611 rows capped (closed-loop
        dither: median λ 0.980, min 0.772), peak 133.0 → 116.9 hp, mean
        19.90 → 19.57 hp. 2026-10-27T173734: 547 of 973, peak 119.9 → 107.0
        hp. 2026-09-20T152758: 4,315 of 6,608, peak 82.1 → 73.1 hp.
      - **Spec change; retrain owed for exactness, not urgent.** The
        deployed IF and LSTM manifests
        (laptop copies `models/nissan-xterra-2008/*/model.manifest.json`,
        2026-09-20, and `tests/fixtures/deployed_manifests`) consume
        `derived:ESTIMATED_POWER_HP` and `derived:ESTIMATED_TORQUE_NM`; rich
        rows now read λ× what they trained on. Nothing refuses at serve time;
        the next retrain takes it up. New sequence trainings already drop
        both (`DERIVED_DROPPED`). Feature-frame cache 11 → 12; the
        feature-pipeline golden moves only in `dependencies` and
        `cache_version`.
      - Model impact, measured by the verifier (deployed IF, sequence and
        fused stack scored with the capped power vs HEAD's uncapped power
        monkeypatched in, same frames; review scratchpad `verify-m016/score.py`):
        **0 verdict flips** for IF, sequence or fused on the 3 drives with
        capped rows. 2026-10-10T153117 (1,850 rows, 817 capped; IF 41 flags
        both ways, sequence 291): max |Δscore| IF 0.0023, sequence 0.0048.
        2026-10-27T173734 (1,241 rows, 547 capped; sequence 155 flags):
        sequence 0.0065. 2026-09-20T152758 (8,570 rows, 4,315 capped; IF 25,
        sequence 5,815 flags): IF 0.0050, sequence 0.0045. Max IF move 0.005
        against IF thresholds of about 0.105. 2026-11-11T173212 and
        T183314 had no capped rows (Δ 0); 2026-11-12T011119 has no power
        column.
  - Idle fraction divides idle time by session duration, which includes
    key-on engine-off time.
    - [x] *Done 2026-11-13:* `TripSummary.idle_fraction` is idle time over the
      new `engine_running_s`: the trapezoid of `rpm >= ENGINE_RUNNING_MIN_RPM`
      (`src.operating`, 400, the `vehicle_state` threshold) on the idle
      integral's own rows (rpm and speed both sampled), so it is ≤ 1 by
      construction. Idle itself now uses the same definition (`rpm >= 400`,
      was `> 200`, which counted cranking as idle), in the batch integral and
      the live `trip_integrals` accumulator alike
      (`tests/test_preprocessing_live.py::test_live_trip_integrals_match_batch_compute_derived_channels`
      now starts with 300 and 400 rpm rows at 0 km/h and pins idle to 4.0 s
      as well as live = batch; reverting the live `>=`, the batch `>=`, or
      the floor to 200 each fails it). `idle_fraction` is `None`
      when the engine never ran (`engine_running_s` 0.0) or rpm/speed is
      absent (`engine_running_s` `None`).
      - Known answer `test_idle_fraction_divides_by_engine_running_time`:
        10 s KOEO, 10 s idle, 10 s driving at 1 Hz → idle 10 s, running
        19.5 s, fraction 0.513 (over duration it read 0.345). Also
        `test_idle_uses_the_shared_engine_running_definition` (300 rpm is
        neither, 400 is both) and `test_idle_fraction_is_none_without_rpm_or_speed`.
      - Stored drives, old → new fraction: 2026-10-10T153117 0.159 → 0.193
        (running 1,516.5 of 1,850 s; idle 294.0 → 293.0 s);
        2026-10-27T173734 0.148 → 0.171; 2026-09-20T152758 0.531 → 0.867
        (running 5,251.5 of 8,570 s).
      - Basis step: trip-summary sidecar schema 4 → 5 (old sidecars
        recompute), recorded in `trip_summary_sidecar.SCHEMA_VERSION`,
        `docs/headless-api.md` and `docs/mcp-server.md`: idle-fraction trends
        do not carry across 2026-11-13. Distance, fuel and economy are
        unchanged, so no new `speed_basis`/`fuel_basis` value; the denominator
        is stated in the new `engine_running_s` field instead. No model
        consumes idle time or fraction.
  - `gps_tracker`'s odometer uses a rectangle rule, and the collector's
    5 km/h snap-to-zero drops crawl distance.
    - [x] *Trapezoid, done 2026-11-13:* `GpsTracker._accumulate` integrates
      the segment's mean speed; a segment counts when either end is at the
      3 km/h moving threshold. Known answer
      `tests/test_gps_tracker.py::test_odometer_integrates_a_constant_acceleration_exactly`
      (0 → 36 km/h over 4 s is 20 m; the rectangle read 25 m) and
      `test_odometer_counts_the_segment_leaving_a_stop_and_entering_one`.
      `moving_time_s` changes with it: it now also counts the segment
      entering a stop (moving end → 0), which the rectangle rule's closing
      speed of 0 left out (2 s of moving time in that test, was 1 s).
      On 2026-10-27T173734 (GPS speed at 10 Hz, 1,029 s): rectangle
      12,058.2 m, trapezoid 12,111.2 m, road-speed integral (`obd:SPEED` ÷
      0.9203, trapezoid, same window) 12,113.2 m.
    - [x] *Snap-to-zero measured, not changed.* It lives in
      `gps_collector.reading_to_records` (`_STATIONARY_SPEED_KMH` = 5), at
      storage time, so the stored `gps:speed` is snapped; it exists for the
      segmenter's stopped modes (`speed_max: 0`), not for the odometer, which
      has its own 3 km/h gate. Pairing each GPS sample with the `obd:SPEED`
      at or before it (≤ 2 s): on 2026-10-27T173734 GPS read 0 while road
      speed was > 0 for 15.9 s, 12.2 m of road-speed distance (0.10 % of the
      drive; road speed there median 2.2, max 6.5 km/h); on
      2026-10-27T171651 5.9 s, 4.1 m. Parked side: the raw sub-5 km/h
      speed-over-ground is not stored, so what the snap suppresses can only
      be bounded by position: on parked 2026-10-27T161320 (191 s, OBD 0) the
      10 Hz fixes wander 27.7 m (position-derived speed p95 1.28, p99 1.98
      km/h); in 173734's stops 55.0 m over 133 s (p95 4.6 km/h). The snap
      leaked 3 stored nonzero samples (≤ 6.0 km/h) in 1,276 stopped rows,
      0.6 m to the odometer. **Remainder: an operator decision.** Gating the
      snap on a second source needs something the collector does not have:
      (a) leave it, 0.10 % of distance (recommended); (b) the collector also
      stores the unsnapped speed-over-ground as a new channel and the
      odometer accrues it while vehicle speed reads > 0 (a new stored
      channel; parked drift above stays out because OBD reads 0); (c) store
      `gps:speed` unsnapped and move the snap into the segmenter, which sees
      `obd:SPEED` (changes stored data and the mode labels it feeds).
      **Decided 2026-12-31: (a)**, the recommended answer, on the operator's word to
      use it.

## Part B — Driving dyno

The force balance itself is right (see "Checked and correct"). These are
about its inputs and its corrections. Same-day A/B comparisons cancel most of
them; absolute and "corrected" figures do not.

- [x] **M01.7 (Error) The two-heading pitch offset is averaged over time, not
  distance.** `dyno_motion.estimate_pitch_offset` takes `pitch.mean()` over
  each heading's samples and averages the two headings. Its docstring says
  the result is "exact when both legs cover the same stretch". Grade cancels
  between headings only if each meter of road carries the same weight in
  both; in a coast-down or a pull, speed changes monotonically, so each
  heading over-weights the end it crosses slowly, and those are opposite ends
  of the road.
  - Reproduced with the repo's functions (script in the review scratchpad;
    true offset 0.300°, 2,311 kg, a 1,400 m road with a symmetric crest,
    coast-downs both ways):

    | Crest grade | Estimated offset | Fitted `A` (true 180 N) |
    |---|---|---|
    | 0 | 0.3000° | 180.1 N |
    | ±0.3 % | 0.2770° | 170.1 N |
    | ±0.5 % | 0.2621° | 163.7 N |
    | ±1.0 % | 0.2261° | 147.8 N |

    Weighting each sample by `v·dt` returns 0.3000° in all three.
  - 0.1° is 39.6 N at this mass: under 1 % of a full-throttle pull, but the
    H07 notes record that 0.3° moves the fitted engine inertia by about 44 %,
    and road-load `A` comes straight from it.
  - [x] Distance-weight the per-heading mean. Commit the simulation as the
    regression test (a known-answer case, per `AGENTS.md`). Correct the
    docstring. Re-run the stored offset and road-load fits and record how far
    they move.
    *Done 2026-11-13:* `dyno_motion.distance_weights` gives each sample
    `v·dt`, `dt` half the interval to each neighbour (the trapezoid rule for
    `∫v dt`, so the weights sum to `distance_m(...)[-1]`), and
    `estimate_pitch_offset` takes each heading's weighted mean over all its
    runs. A stopped sample weighs nothing and does not count towards
    `min_samples` ("N moving samples (of M)"); a heading that covered no
    distance is refused `no_distance` (new `RefusalKind`; a moving heading
    whose runs are single samples is `too_few_samples`), a negative speed
    `invalid_input`. The motion reader (`dyno_inputs.build_motion_inputs`)
    now clamps its smoothed speed at 0: the quadratic smoother undershot to
    about −0.02 m/s at a standstill corner, so a first-gear launch from rest
    would have refused its gear's offset (found by the verifier). Acceleration
    is the derivative kernel on the raw speed, so the clamp does not touch
    it; the refusal stays for a caller's own negative input. Gaps: the motion reader already refuses holes
    (`inputs_gap`), and a hole that reaches the estimator is bridged by its
    two bounding samples. `PitchOffset.heading_distance_m` records each
    heading's distance, since unequal stretches are the leak that remains
    (the docstring now says so, and drops "exact when both legs cover the
    same stretch" for a time mean).
    - Regression test `tests/test_dyno.py::test_pitch_offset_is_distance_weighted_over_a_crest`,
      built from the repo's functions (`Driveline.neutral_effective_mass`,
      `_pitch_sf`, `estimate_pitch_offset`, `fit_road_load`): true offset
      0.300°, 2,311 kg, 1.2°/g squat, A/B/C 180 / 5.0 / 0.55, no wind, no
      noise, 10 Hz, a 1,400 m parabolic crest (grade `c·(1 − 2s/L)` in the
      direction of travel), coasts entering at 26 m/s both ways. The review
      script was not in the repo; this geometry reproduces its table to
      within 0.001°, not exactly (its `A` column, 170.1 / 163.7 / 147.8 N,
      is not reproduced):

      | Crest grade | Time-weighted (HEAD) | `A` at HEAD | `v·dt` weighted | `A` now |
      |---|---|---|---|---|
      | 0 | 0.3000° | 180.0 N | 0.3000° | 180.0 N |
      | ±0.3 % | 0.2773° | 171.0 N | 0.30014° | 180.06 N |
      | ±0.5 % | 0.2625° | 165.2 N | 0.30005° | 180.02 N |
      | ±1.0 % | 0.2271° | 151.1 N | 0.30009° | 180.03 N |

      The test asserts the new offset within 5e-4° (the residual is the last
      10 Hz sample stopping short of the road's end: 1e-5° at 100 Hz),
      `A` within 0.2 N, `B`/`C` within 1e-4 relative, and the old
      time-weighted formula on the same samples at the HEAD values within
      1e-4°. Run against HEAD's estimator in a worktree, the three graded
      cases fail at 0.2773 / 0.2625 / 0.2271.
      `test_pitch_offset_gives_a_stop_no_weight` (a minute parked on a 3 %
      slope moves the new offset < 1e-4°, the old one > 0.3°) and
      `test_pitch_offset_refuses_a_heading_that_covered_no_distance`
      (`no_distance`, `invalid_input`, stopped samples not counted, a
      one-sample run is `too_few_samples`).
      `test_pitch_offset_pools_a_headings_runs_by_distance`: a full-road and a
      summit-stop (700 m) run northbound pool to 0.39563° (= distance-weighted
      mean of the runs' 0.30009° and 0.58706°; a third of the climb's grade
      above the full run, 0.09554° vs 0.09549° analytic); run-by-run
      averaging would give 0.44357°.
      `tests/test_dyno_inputs.py::test_a_launch_from_rest_reads_no_negative_speed_and_reaches_the_pitch_offset`:
      stopped until 8 s then 2.5 m/s² through `build_motion_inputs` →
      `estimate_pitch_offset`. Without the clamp it fails (min speed
      −0.0165 m/s on seed 1).
    - Stored fits: **none to re-run.** `data/nissan-xterra-2008/dyno.yaml`
      has `road_load: null` and `squat: null` (owed by H07.12), nothing else
      in `data/` or `models/` stores an offset or `A`/`B`/`C`, and no session
      in `~/canary-data/sessions/nissan-xterra-2008` (265 entries) has an
      `imu_frame.json`, so no real window reaches the estimator. Nothing
      stored moves and no update is owed. What moved are the synthetic pins
      in `tests/fixtures/dyno_golden.json` (regenerated; constant-grade
      noisy coasts, where both weightings are unbiased): offset
      0.29910 → 0.29926°, no-squat offset 0.27835 → 0.27466°, road-load
      pair `A` 182.812 → 182.781 N (`B`, `C` < 1e-9 relative), no-squat
      `A` 178.25 → 176.69 N, engine inertia 0.184241 → 0.184276 kg·m²,
      plus the new `heading_distance_m` field, the reworded
      `too_few_samples` reason and `no_distance` in the stored refusal
      kinds.

- [x] **M01.8 (Missing condition) Road load stores no air density.**
  `RoadLoadConditions` holds road, date, sessions, payload, tire pressures and
  ambient temperature; its docstring names "air". `C` in `A + B·v + C·v²` is
  ½·ρ·Cd·A, and `compute_power` applies the stored `C` whatever the run's
  barometer reads. A fit made at 80 kPa and used at 70 kPa overstates aero
  drag by 62 N at 100 km/h (1.7 kW) and 121 N at 140 km/h (4.7 kW, about 4 %
  of fourth-gear wheel force); at 63 kPa, 81 N and 160 N. This truck's roads
  span exactly that range.
  - [x] `baro_kpa` becomes a required field of `RoadLoadConditions` (a
    constraint, so a schema field, not a note); `compute_power` scales
    `C` by `ρ_run / ρ_fit`. Existing records need the session's measured baro
    backfilled; refuse a record without it rather than assume one.
    - `RoadLoadConditions.baro_kpa` (required, > 0); a `mode="before"`
      validator refuses a missing or null value naming `baro_kpa` and M01.8,
      so `load_dyno_profile` raises on an old record rather than assume one.
      `RoadLoadCoefficients.in_air(baro, ambient)` returns the
      `AirScaledRoadLoad` with `C × ρ_run/ρ_fit`, ideal-gas dry air
      (`air_density_ratio`); `compute_power` applies it and carries it as
      `road_load_air`. **Temperature: ambient on both sides**
      (`ROAD_LOAD_TEMPERATURE_SOURCE`): drag acts on the air the body moves
      through, and IAT reads engine-bay air at low flow (M01.9). A run always
      has a baro (`RunConditions.baro_kpa` is required; the workbench already
      refuses `inputs_missing` without `obd:BAROMETRIC_PRESSURE`). What has no
      baro is an unrecorded `RoadLoadFit`: `compute_power` now refuses it
      `inputs_missing`, naming `baro_kpa` and M01.8, and takes only a record.
    - Known answer, `test_a_fit_at_80_kpa_applied_at_70_kpa_carries_no_extra_drag_m01_8`:
      `C = ½·ρ(80 kPa, 25 °C)·1.376 m² = 0.643`; used unscaled at 70 kPa it
      overstates drag by 62.0 N at 100 km/h (1.72 kW) and 121.6 N at
      140 km/h (4.73 kW); `in_air(70, 25)` leaves 0 N (atol 1e-9) and
      `density_ratio` = 70/80 to 1e-12.
      `test_compute_power_moves_the_road_loads_c_into_the_runs_air`: the same
      pulls at 70 vs 80 kPa differ in wheel force by `−C·(1−70/80)·v²` at
      each rpm's speed (rtol 1e-3). The item's 63 kPa figures do not
      reproduce with the same `C`: `C·v²·(1 − 63/80)` is 105.4 N at
      100 km/h and 206.7 N at 140 km/h, not 81 / 160 N.
    - Backfill: **none owed.** `grep -rn road_load data/` finds only
      `data/nissan-xterra-2008/dyno.yaml` (`road_load: null`) and unrelated
      `torque_plant_tq0.yaml` / `engine_sim_contract.yaml` names; no other
      profile or platform has a `dyno.yaml`.
      `test_a_stored_road_load_without_baro_is_refused_naming_the_field`
      covers the model and `load_dyno_profile`.
  - [x] Also unenforced: that a run's mass, payload and tire pressures match
    the road-load record it borrows. Name the mismatch in the result.
    - `DynoPower.road_load_mismatches` (`road_load_mismatches()`): one
      `RoadLoadMismatch` per field that `differs` (test mass, payload, front,
      rear tire pressure), plus `unstated` for a tire pressure the run does
      not give. `RunConditions` gained optional `tire_pressure_front_kpa` /
      `tire_pressure_rear_kpa` (None = not stated) so old results still
      read. Named, never refused.
      `test_a_runs_mass_payload_and_tires_against_the_borrowed_road_load_are_named`
      (empty when all match and are stated; both tires `unstated` by default;
      +73 kg, payload 200 vs 127, front 220 vs 240 kPa each named).
      The workbench request states tire pressures optionally (see the
      follow-up below), and a run lists one as `unstated` only when its box is
      left blank. The dashboard shows each `detail`:
      `differs` in the warning color, `unstated` as a quiet note, never a
      warning (`DynoView.test.tsx` asserts the classes).
    - Golden (`tests/fixtures/dyno_golden.json`): no curve value moved, because
      the test road load is coasted in the run's own air (density ratio exactly
      1). Added: `baro_kpa: 80` on the road-load record, the stored profile and
      the schema (M01.8); `road_load_air`, `road_load_mismatches` (both tires
      `unstated`), `speed_scale` (unchecked) and `correction_range` on the
      power cases (the `power_corrected` one: 79.0 kPa dry, extrapolated;
      M01.8/9/10); two `None` tire fields in each power case's conditions.
      Six cases that changed only by float noise (relative change ≤ 7e-13: the
      altitude-noise, squat, grade and single-direction road-load cases) were
      restored by hand.
    - `RoadLoadConditions.baro_kpa` must lie within
      `ROAD_LOAD_BARO_MIN_KPA`–`ROAD_LOAD_BARO_MAX_KPA` (45–110 kPa: the
      standard atmosphere at 5,800 m is ~48 kPa; the sea-level record ~108.4).
      Outside that range the value is refused as probably another unit (800 hPa, 11.6 psi).
  - [x] **Follow-up: the run's tire pressures are owed in the request.**
    `DynoRequest`, `GET /analysis/dyno` and the dashboard form have no tire
    fields, so every workbench run reports both pressures `unstated`. Add
    `tire_pressure_front_kpa` / `tire_pressure_rear_kpa` to the request,
    route, MCP tool and form, and pass them into `RunConditions`.
    - *2026-11-13.* `DynoRequest` gained both fields (kPa, `None` = not
      stated, in `as_dict` and so in the cached job params and the response's
      `request`); `_run_conditions` passes them into `RunConditions`;
      `GET /analysis/dyno` takes `tire_pressure_front_kpa` /
      `tire_pressure_rear_kpa`. **Range, a schema constraint:**
      `TIRE_PRESSURE_MIN_KPA`–`MAX` = 80–600 kPa (about 11.6–87 psi: the floor
      lets a trail pressure of 12–14.5 psi through, and an LT load range E
      tire's cold maximum is 80 psi) in `dyno_comparison`, one
      `check_tire_pressure_kpa` used by `RunConditions` (a field validator,
      with `minimum`/`maximum` in `model_json_schema`) and by
      `DynoRequest.__post_init__`. It exists to refuse a unit slip: every psi
      figure from 12 to 79 and every bar figure (1–6) falls under 80 as a kPa
      figure, and a kPa figure converted as psi (241 → ~1,662) falls over 600. The route turns
      the refusal into a 400 naming the field, the range and "psi or bar".
      `RoadLoadConditions` is unchanged (its tire fields stay `gt=0`).
    - **Matching tolerance:** `_differs` was 1e-6 relative, so a road load
      recorded at 234 kPa against a run entered as 34 psi (234.42 kPa) read as
      `differs`. The two tire fields now use an absolute
      `TIRE_PRESSURE_MATCH_TOLERANCE_KPA` = 3.5 kPa (about 0.5 psi, below a
      gauge's resolution) in `dyno_power`, and a `differs` detail states it
      ("+7.0 kPa; within 3.5 kPa counts as the same pressure"). Mass and
      payload keep the exact rule.
      `test_tire_pressures_within_the_gauge_tolerance_match_and_mass_and_payload_stay_exact`
      (240.42, 240 ± 3.5 match; 243.6 and 247 differ; payload 127.3 vs 127
      still named) and, through the workbench,
      `test_a_tire_pressure_that_differs_from_the_road_loads_is_named_and_the_other_is_not_m01_8`
      (234.42 and 34 psi match 234 kPa; 241 differs). The golden
      (`tests/fixtures/dyno_golden.json`) did not move: every golden power case
      states no tire pressure, so its mismatches are `unstated`, which the
      tolerance does not touch.
    - **No MCP tool to thread:** `grep -rniE dyno src/mcp_server
      docs/mcp-server.md` finds nothing; there is no MCP dyno tool (L01.x
      also lists the driving dyno as not yet in the skill). The tire fields
      are on the HTTP route and the form only. An MCP dyno tool, if one is
      added, takes them from the route's signature.
    - **Form (`DynoView`):** the app takes and shows tire pressure in psi (the
      tire ledger and tread-wear card), so the form has "Front tires (psi)" and
      "Rear tires (psi)"; `readTirePsi` (new `util/pressure.ts`) converts at the
      edge (`psi × 6.894757293168361`, unrounded, so a record converted the same
      way matches exactly) and the request carries kPa. A blank box is "not
      stated" (null, never 0). A figure outside the range is refused in psi's
      words ("241 psi is outside 11.7-87 psi: is it kPa or bar? Enter psi") with
      Run disabled; the range is mirrored from the Python constants with the
      daemon the authority. The runs table's conditions show
      `tires front 35.0 psi, rear not stated`; the `unstated` note stays quiet.
    - Tests: `tests/test_dyno_workbench.py`
      `test_the_requests_tire_pressures_reach_the_run_conditions_and_match_the_road_load_m01_8`
      (234/234 kPa stated against a road load coasted at 234/234: both reach
      `conditions`, `road_load_mismatches == []`),
      `test_a_tire_pressure_that_differs_from_the_road_loads_is_named_and_the_other_is_not_m01_8`
      (front 220 `differs`; one axle stated leaves the other `unstated`),
      `test_a_tire_pressure_outside_the_range_is_refused_naming_the_range_m01_8`
      (35, 2.4, 79.9, 1662 and NaN refused on request and `RunConditions`;
      80 and 600 accepted),
      `test_a_trail_pressure_is_accepted_and_a_psi_slip_is_not_m01_8` (12 psi =
      82.7 kPa accepted; every whole figure 12 to 79 typed as kPa refused),
      `test_the_schema_states_the_tire_pressure_range_m01_8`,
      `test_the_forms_psi_range_is_the_daemons_kpa_range_m01_8` (regex-reads
      `TIRE_PRESSURE_RANGE_KPA` out of `util/pressure.ts` and compares it to the
      Python constants, so the two copies cannot drift),
      `test_dyno_route_passes_the_tire_pressures_into_the_request_m01_8` and
      `test_dyno_route_refuses_a_tire_pressure_that_is_probably_psi_or_bar_m01_8`
      (400). `tests/fixtures/route_table_snapshot.json` regenerated: the
      `/analysis/dyno` query gained the two names and nothing else.
      `DynoView.test.tsx`: psi sent as kPa, one axle without the other, a kPa
      or bar figure refused with Run disabled, the conditions sentence;
      `util/pressure.test.ts`: conversion, blank is unstated, range edges
      (80 kPa is 11.603 psi, so 11.6 psi is 79.98 kPa and is refused, 11.7 is
      accepted, 12 and 14.5 are accepted; the form's message therefore names
      11.7-87 psi, rounded inward so every figure it names is accepted). Docs:
      `docs/headless-api.md` (route params, range, 400, the stale "always
      `unstated`" sentence).
  - [x] **The inertia fit applies the road load unscaled too.**
    `dyno_inertia.fit_engine_inertia` calls `road_load.force(v)`, which is
    the record in the air it was fitted in, and takes no run conditions. In
    the verifier's synthetic two-gear harness, a fit at 80 kPa used at
    70 kPa moved `engine_kg_m2` by +38 % (+45 % at 82 kPa). This is the
    verifier's measurement; I did not re-run it. No production caller exists
    yet. Fix it before any H07.12 inertia fit: give it the run's conditions
    and `RoadLoadCoefficients.in_air`, as `compute_power` does.
    - *2026-11-13.* `fit_engine_inertia` now takes `road_load:
      RoadLoadCoefficients` (a record, no longer the `RoadLoadLike` force
      protocol) and two required keyword arguments, `baro_kpa` and
      `ambient_temp_c` (the pulls' air), so the unscaled call cannot be
      written. It applies `road_load.in_air(baro_kpa, ambient_temp_c)`
      (ambient on both sides, `ROAD_LOAD_TEMPERATURE_SOURCE`) and carries it
      as `EngineInertiaFit.road_load_air`. At run time an unrecorded
      `RoadLoadFit` is refused `inputs_missing` (naming `baro_kpa` and M01.8),
      the same way `compute_power` refuses it, and a barometer outside
      `ROAD_LOAD_BARO_MIN_KPA`–`MAX` (45–110) is refused `invalid_input` as
      probably another unit. `dyno_inertia` may now import `dyno_road_load`
      (`DEPENDS_ON` in `tests/test_dyno_boundaries.py`; no cycle, because
      road load does not import inertia). Callers swept with
      `grep -rn fit_engine_inertia`: no production caller, only the facade
      re-export plus `tests/test_dyno.py` and `tests/test_dyno_golden.py`,
      both through `_inertia_kwargs`. That helper now passes a
      `RoadLoadCoefficients` recorded at 80 kPa / 18 °C, in the same air.
    - Known answer,
      `test_inertia_fit_moves_the_road_load_into_the_pulls_air_m01_8[None|21]`:
      road load recorded at 80 kPa (C = 0.55), pulls in 2nd and 3rd generated
      at 70 kPa (true C = 0.55 × 70/80), same ambient. Scaled, the fit
      recovers 0.18 kg·m² (silent: +0.07 %, asserted rel 0.005; seed 21,
      three pulls per gear: +0.03 %, asserted rel 0.03), with
      `road_load_air.density_ratio` = 0.875. Unscaled (the record in its
      own air, the old behavior), it reads **+33.1 %** silent and +33.9 % on
      seed 21 (asserted 0.33 ± 0.02). The excess drag does not cancel
      between gears, because at one rpm 3rd is faster than 2nd. Other
      measured cases (scratch, same harness): pulls at 63 kPa read +56 %
      unscaled; at 70 kPa / 30 °C (density ratio 0.840), +42 %; at 82 kPa
      (denser than the fit), −6.6 %. Scaled, all of them come back within
      0.3 % silent and within 0.9 % with seed-21 noise. The earlier figures
      (+38 %, and +45 % "at 82 kPa") are the same effect with C = 0.55
      pinned to the pulls' air rather than the record's: the error is linear
      in the excess drag ΔC, and 0.55·(80/70 − 1) is 8/7 of 0.55·(1 − 70/80).
      The second verifier reproduced +37.6 % that way, and a fit at 82 kPa
      used at 70 gives ΔC = 0.094, about +45 %.
      `test_inertia_fit_refuses_a_road_load_without_its_air` covers the two
      refusals.
    - Golden (`tests/fixtures/dyno_golden.json`): no value moved. The test
      road load is applied in its own air, so the density ratio is exactly 1.
      Added: `road_load_air` on `inertia_fit` and `inertia_no_squat`. The
      stored Xterra `dyno.yaml` inertia `evidence` string changed (M01.12).
      25 squat and road-load floats that changed only by noise on
      regeneration (relative ≤ 1e-9) were restored to the pinned values.

- [x] **M01.9 (Out of range) SAE J1349 is applied at 63–82 kPa.**
  `dyno_power._j1349_factor` implements the right formula
  (`1.18·(99/p_dry)·√((T+273)/298) − 0.18`). The standard limits the test
  conditions to roughly 90–105 kPa dry and 15–35 °C (from memory of the
  standard; check the text before quoting it). At 25 °C and 1 kPa vapor the
  factor is 1.262 at 82 kPa, 1.513 at 70 and 1.704 at 63. At that size the
  assumed inputs dominate: mechanical efficiency 0.80 against 0.90 moves it
  ±2 %; vapor pressure 0 against 2 kPa, 3.3 %, and humidity is stated, not
  measured; and the code feeds it `intake_temp_c`, which on this truck reads
  engine-bay air at low flow, where the standard means ambient inlet air
  (+10 °C is +1.9 %). Together about ±4–5 %, more than the A/B effects the
  workbench resolves. 150 kW at the wheels at 70 kPa becomes 227 "corrected".
  It is also applied to wheel power, though the 0.85 is engine friction.
  - Already right: the workbench compares uncorrected curves; the correction
    refuses forced induction and a vapor pressure that leaves no dry air.
  - [x] Every corrected curve carries a range flag ("extrapolated: N kPa is
    outside J1349's range") and the temperature source it used. Decide
    whether a correction this far out is shown at all, or only the density
    ratio beside it.
    - Done: `DynoPower.correction_range` (`J1349Range`), present exactly when
      `corrected` is: `flag` ("extrapolated: 69.0 kPa dry is outside J1349's
      range (90-105 kPa)", and the same for temperature outside 15-35 °C),
      `in_range`, `temperature_source` (`J1349_TEMPERATURE_SOURCE`:
      `intake_temp_c`, engine-bay air at low flow, kept because a WOT pull is
      high flow), `density_ratio` (dry air against 99 kPa / 25 °C),
      `applied_to` (`J1349_APPLIED_TO`: the 1.18/0.18 encode a 0.85 engine
      mechanical efficiency, so applying it to wheel power scales driveline
      loss too; math unchanged) and `range_source`.
    - **The range is not verified.** The standard's text was not available;
      `J1349_DRY_PRESSURE_RANGE_KPA = (90, 105)` and
      `J1349_TEMPERATURE_RANGE_C = (15, 35)` are named constants whose comment
      and `range_source` say they are this review's recollection, not a quote.
    - Known answers, `test_j1349_at_this_trucks_altitudes_is_flagged_extrapolated`:
      factor 1.262 / 1.513 / 1.704 at 82 / 70 / 63 kPa (25 °C, 1 kPa vapor;
      abs 5e-4), each flagged `extrapolated`, density ratio (p−1)/99.
      `test_j1349_range_flag_inside_and_on_temperature`: 99 kPa dry is
      `within`; 45 °C intake at 100 kPa is flagged on temperature; no
      correction gives no flag.
    - **Remaining (operator decision):** whether a correction this far out is
      shown at all, or only the density ratio beside it. Nothing displays a
      corrected curve today: the workbench calls `compute_power` without a
      correction, so the UI is unchanged. Recommendation: show only the
      uncorrected curve with the density ratio, and keep the factor as data.
      **Decided 2026-12-31: as recommended**, on the operator's word to use it. No
      code changes, because nothing displays a corrected curve.

- [x] **M01.10 (Approximation) A speed-scale error enters power squared.**
  `P = F·v`, and both `a` and `v` scale with the speed ratio. The
  accelerometer term would not, except that `dyno_squat.fit_squat` regresses
  `asin((f − a)/g)` on `a/g`, so its slope also absorbs any speed-scale error
  and IMU scale error (1.3 % is equivalent to 0.74°/g). `dyno_inputs`
  `SPEED_SCALE_TOLERANCE = 0.03` is described as a gross-error check and its
  comment notes that using 0x6F7's 0.9203 for 0x2D1 (0.932) "is a 1.3 % error
  and passes it". That is a 2.6 % power error; at the tolerance, 6.1 %.
  - [x] State the squared consequence beside the tolerance and in the result
    (`speed_scale_residual`, and the power band it implies).
    - The `SPEED_SCALE_TOLERANCE` comment states it (1.3 % passes and is up to
      2.6 % of power; at the tolerance, up to **6.3 %**, not the 6.1 % above:
      the check bounds `GPS / scaled` at 0.97, a speed 3.09 % fast, and
      `1/0.97² − 1` = 6.28 %). `dyno_contract` holds
      `speed_scale_power_band(r) = (1+|r|)² − 1` and
      `SPEED_SCALE_POWER_MEANING`. The band is an upper bound: the IMU's `m·f`
      term does not scale with speed. `GpsSpeedCheck` gained
      `speed_scale_residual` = `1/ratio − 1` = **scaled / GPS − 1** (the sign
      the `speed_scale_mismatch` refusal already prints) and `power_band`.
      With that convention the band bounds `|(1+r)² − 1|` for either sign:
      exact for `r ≥ 0`; for `r < 0` the error is `2|r| − r²` against the
      band's `2|r| + r²`. (The first version defined `r = GPS / scaled − 1`,
      where the same band understated a −3 % ratio: 6.09 % for a true 6.28 %;
      caught by the verifier.) `PowerPull`
      carries the window's residual (set in `dyno_pulls._resolve`), and
      `DynoPower.speed_scale` (`SpeedScale`) reports the per-pull residuals,
      the worst, its band, and `n_unchecked`, so an unchecked pull is named
      rather than read as 0. Workbench `flags.speed_scale`; the dashboard
      shows e.g. "speed scale +1.3 % (power up to ±2.6 %)" for the
      borrowed-ratio case (scaled speed reads fast; a slow one shows negative).
    - `test_the_speed_scale_residual_and_its_power_band_are_carried_into_the_result`
      (−0.03 gives 0.0609; 0x6F7's ratio on 0x2D1, r = +0.0127, gives
      0.02559 = (0.932/0.9203)² − 1 exactly; unchecked counted),
      `test_the_power_band_bounds_the_squared_error_for_either_sign` (44 ratios
      0.90–1.10: band ≥ |1/ratio² − 1|, equal for r ≥ 0, over by 2r² for
      r < 0), `test_the_power_band_at_the_speed_scale_tolerance` (0.97 → 6.28 %
      exact; 1.03 → 5.91 % bounding 5.74 %),
      `test_the_producer_carries_its_gps_check_into_the_pull`,
      `test_the_scale_check_is_a_gross_error_check_not_a_calibration` (the
      producer's 1.3 % case: band ≈ 0.026), `test_dyno_pulls` asserts the
      residual travels from the window to the pull.
  - [x] Report the squat slope as *apparent*: it is not purely squat.
    - `dyno_squat.SQUAT_SLOPE_MEANING` ("apparent squat: … 1.3 % of scale is
      0.74 deg/g"), referenced from the `deg_per_g` field comments. The stored
      key is unchanged, so existing records still read. The workbench's squat
      prerequisite detail and each run's `flags.squat_slope` carry the label
      (`test_dyno_workbench` asserts it).

- [x] **M01.11 (Question) Driven-wheel slip under full throttle is not
  bounded.** *Answered 2026-12-10 from data on disk
  (`data/analyses/2026-12-10-m01-11-wheel-slip.md`). 0x2D1 follows the
  driven wheels. 0x6F7_A stays within ±0.1 %/kN of GPS ground speed. WOT
  slip is +1.9 % in 2nd and +1.2 % in 3rd against 0x6F7_A (+0.8…+2.2 % and
  +0.5…+1.4 % against GPS). Dyno power reads high by it; the two-gear inertia
  fit does not. The dyno now states the slip as a band on hub power (option
  (c), 2026-12-10). The rolling circumference got no force gate: none helped,
  and what did help was taking the GPS delay off (last box, 2026-12-31).*
  `decoded:VEHICLE_SPEED_2D1` is described in `data/bindings.yaml`
  as a vehicle speed of unknown wheel origin. It reads 0.932 × GPS while
  0x6F7 reads 0.9203 ×, consistent with different wheels, and both ratios
  were measured at steady cruise. Two to five percent longitudinal slip in
  second and third gear is ordinary on a rear-drive truck; if the channel
  follows the driven wheels, power and the two-gear inertia fit read high by
  about the slip, more in lower gears, so it does not cancel between gears.
  The rpm-against-speed gear check cannot see it.
  - [x] From data on disk: the per-sample ratio of 0x2D1 to lagged GPS speed
    during pulls against the same ratio at cruise (`compare_channels`, then
    the ratio itself). And against an undriven-wheel ABS speed if one is
    bound.
    - **Data.** 17 sessions with 0x2D1, 0x6F7 and the torque broadcast
      (2026-09-20 to 11-12), read column-selected. Four of them carry usable
      GPS speed: three on the HAT receiver, one on the USB receiver. Pull
      windows are the dyno's own step 1: `detect_pulls` with
      `PullDetection()` defaults on `ECM_RPM`. Samples count only in one
      gear (rpm/speed within 4 % of a ratio over ±1.5 s).
    - **Which wheels (CAN only, no lag to fit).** Each ratio is regressed on
      axle force `F = T_arb·N/r` and on `a/v` (the latter absorbs any delay).
      - 0x2D1 against rpm through the gear: −0.03 to −0.04 %/kN. It follows
        the driven wheels.
      - 0x2D1 against `WHEEL_SPEED_6F7_A`: **+0.18 to +0.34 %/kN**, positive
        in 16 of 16 sessions (SE ≤ 0.017).
      - 0x6F7_C and 0x280 follow 0x2D1 (|slope| ≤ 0.015).
      - No undriven-wheel speed is *bound*. 0x6F7_A behaves as one, and the
        binding's "do not difference the 0x6F7 fields for slip" rests on a
        left–right yaw test that cannot see a front–rear split.
    - **`compare_channels` then the ratio** (`2026-10-27T173734`, 20 ms
      pairs), 0x6F7_A against 0x2D1:
      - pulls: 3,854 pairs, slope 1.0221, r² 0.9997, `stable`; per-sample
        median 1.0218 (IQR 1.0168–1.0262)
      - light cruise: 15,674 pairs, slope 1.0091, `stable`; median 1.0094
        (IQR 1.0071–1.0117)
      - Against GPS in the same pulls (0.31 s lag): 0x2D1/GPS 0.9372 and
        0x6F7_A/GPS 0.9184, against 0.9338 and 0.9249 at cruise. Both are
        `drifting`: the split is right, but where GPS sits inside it moves
        with any lag error.
    - **Measured GPS lag** (derivative cross-correlation, the same 1 s filter
      on both signals).
      - HAT receiver: 0.38–0.44 s on in-gear deceleration, and
        **0.315 ± 0.009 s** from a joint level fit (ratio on `F` and `a/v`).
      - USB receiver: 1.69–1.73 s.
      - On accelerating segments 0x2D1 shows 0.1 s more lag than 0x6F7_A
        (0.43 against 0.34, 0.74 against 0.62, 2.06 against 1.96). That is
        the slip, not a clock: slip grows with force, so the driven-wheel
        derivative leads.
      - A 0.1 s lag error is 0.7–2 % of ratio in a 2nd-gear pull, so pulls
        cannot be referenced to GPS directly.
    - **GPS reference on steady cruise**, lag applied (no lag enters at
      constant speed), regressed on `F` and `a/v`:
      - 0x2D1/GPS **+0.108 ± 0.017 %/kN** (HAT, 3 drives, n = 1,005) and
        **+0.287 ± 0.068** (USB, n = 321)
      - 0x6F7_A/GPS **−0.107 ± 0.018** and **+0.061 ± 0.068**
      - Ground speed is near 0x6F7_A, to ±0.1 %/kN.
    - **WOT slip by gear** (`ECM_THROTTLE_SENSOR_V` ≥ 4.0 V), 0x2D1 against
      0x6F7_A, less the +0.15 % already in the 0.932 calibration. Each line
      gives the median, IQR and n.
      - 2nd: **+1.9 %**, IQR +1.5…+2.3, n = 429 (26 windows, 8 sessions),
        95 % CI of the median +1.7…+2.2
      - 3rd: **+1.2 %**, IQR +1.0…+1.4, n = 503 (18 windows, 10 sessions),
        CI +1.0…+1.3
      - 4th: +0.9 %, n = 84; 5th: +0.8 %, n = 174
      - 1st: not resolved (13 samples, one session)
      - Against GPS, carrying the cruise slopes to WOT force: 2nd
        +0.8…+2.2 %, 3rd +0.5…+1.4 %. That is below the 2–5 % assumed above.
      - Slip curve: −0.30 % at −2…0 kN, +0.50 % at 2–4 kN, +1.82 % at
        8–10 kN.
    - **Falsification, cruise against cruise** (alternating 30 s blocks):
      the 0x2D1/0x6F7_A |difference| has a median of 0.026 %, 16 of 17
      sessions within ±0.16 %. 2nd-gear WOT slip is about 70 times that.
    - **Dyno.**
      - Power (`F·v`, `v` = 0x2D1/0.932, `F` from the IMU) reads high
        against ground speed by the slip: +0.9 % at 1,500 rpm rising to
        +2.1 % in 2nd, +1.0–1.4 % in 3rd, against 0x6F7_A.
      - On `_capture-tuning-2026-11-11T174602`'s WOT pulls: +2.5 / +2.2 /
        +2.3 % in 2nd, +1.7 / +1.5 % in 3rd.
      - The **two-gear inertia fit is not biased**: `α = N·a/r` is the
        engine's true angular acceleration *because* `a` is the driven
        wheels'. Feeding it a ground speed would make `η·I_e` read 2.7 %
        high.
      - The gear check cannot see slip.
      - The dyno's per-window GPS scale check ranged −2.7…+1.6 % on the
        10-27 pulls, uncorrelated with slip, so it cannot bound it.
      - No stored session has an IMU frame, so no dyno power was computed
        end to end.
      - `detect_pulls` flags 20 of 24 rises in the 11-11 capture as `dip`
        (`lift_or_shift`), including single-gear WOT pulls. The tables use
        every window's in-gear samples; the dyno-accepted subset agrees.
  - [x] **Dyno speed for power: hub or road.** *Operator decision
    2026-12-10: option (c).* Hub power stays (`F·v_wheel`, which ÷ ω_engine
    is the correct axle torque); the measured slip is stated as a band, the
    way `speed_scale` states its band. No road-power number (that is option
    (b)); 0x2D1 still gives `a`, α and the gear check; the two-gear inertia
    fit is unchanged (`dyno_inertia.py` untouched, its golden cases
    identical).
    - **Schema** (`dyno_contract.py`): `DrivenWheelSlip` (`speed_channel`,
      `reference_channel`, `condition`, `by_gear_baseline`, `by_gear` of
      `GearSlip` {`slip`, `resolution` resolved/thin/not_resolved, `ci95`
      required when resolved and holding the median, `iqr`, `n_samples`,
      `n_windows`, `n_sessions`, `axle_force_kn`}, `by_force` of `ForceSlip`
      bins with a required `by_force_baseline`, `measured`, `evidence`).
      `DynoProfile.driven_wheel_slip` is that band or the literal
      `not_measured`; a band about a speed `motion_sources.speed` does not
      list is refused. A silent file (`None`) is saved without the key, so
      older profiles keep their bytes.
    - **Required wherever power is reported.** `compute_power` takes
      `driven_wheel_slip` keyword-only with no default (anything but a band or
      `"not_measured"` is refused `invalid_input`). The workbench's new
      `driven_wheel_slip` prerequisite is `missing` (blocks power,
      `prerequisites_missing`) when `dyno.yaml` is silent, `pending`
      (non-blocking) for `not_measured`, `recorded` for a band.
    - **Output.** `DynoPower.driven_wheel_slip` (`SlipBand`): status, the
      run's gear's `slip`/`ci95`/`resolution` (`not_listed` for a gear the
      band lacks), channels, condition, the force curve, `detail` ("hub power
      …; road power ~= hub power * (1 - slip); gear 3: +1.2 % …") and
      `meaning` (`DRIVEN_WHEEL_SLIP_MEANING`). `PowerPull.speed_source`
      (threaded from `DynoInputs.speed_source` in `dyno_pulls`) decides
      `applies`: only when every pull's speed is the band's channel; a
      fallback to 0x6F7_A or GPS, or an unstated source, says the band does
      not describe the curve. Workbench `flags.driven_wheel_slip`; the
      dashboard's run line adds "hub power; road ≈ hub × (1 − 1.2 %) (CI
      1.0–1.3 %)" beside the speed scale (`slipSentence`);
      `docs/headless-api.md` documents both.
    - **Xterra values** (`data/nissan-xterra-2008/dyno.yaml`, measured
      2026-12-10, against `decoded:WHEEL_SPEED_6F7_A`, full throttle ≥ 4.0 V
      in gear, less the +0.153 % inside 0.932): 2nd +1.9 % (CI +1.7…+2.2,
      n 429/26 windows/8 sessions), 3rd +1.2 % (+1.0…+1.3, n 503/18/10), 4th
      +0.9 % thin (n 84), 5th +0.8 % thin (n 174), 1st +2.4 % not resolved
      (13 samples, one session). Force curve (light-load baseline): −0.30 %
      at −2…0 kN, +0.12 % 0…2, +0.50 % 2…4, +0.96 % 4…6, +1.37 % 6…8,
      +1.82 % 8…10, +3.38 % 12…14. The GPS bracket (+0.8…+2.2 % 2nd,
      +0.5…+1.4 % 3rd) and the ±0.1 %/kN caveat on 0x6F7_A are in the
      evidence. The 0x2D1 evidence now says it follows the driven wheels.
    - **Tests:** `tests/test_dyno_power.py`
      `test_compute_power_has_no_default_slip_so_no_caller_can_forget_it`,
      `test_the_xterra_band_is_the_m01_11_measurement_with_its_provenance`,
      `test_the_band_travels_with_hub_power_and_never_changes_it` (curve
      bit-identical with and without the band),
      `test_not_measured_is_carried_as_said_not_as_zero_slip`,
      `test_a_band_about_another_speed_does_not_describe_the_curve`,
      `test_a_gear_the_band_does_not_list_is_named_not_borrowed`,
      `test_the_slip_schema_refuses_an_unsound_band`;
      `tests/test_dyno_workbench.py`
      `test_a_profile_silent_on_slip_blocks_power_m01_11`,
      `test_not_measured_slip_is_pending_and_does_not_block_power_m01_11`,
      and the Xterra prerequisite and run-flag assertions;
      `tests/test_dyno_pulls.py` (speed source threaded); `DynoView.test.tsx`
      (`slipSentence`). `tests/fixtures/dyno_golden.json` grew only the new
      keys and the 0x2D1 evidence text (every pinned number kept).
    - **Still owed, not done here:** the 0x6F7_A/C finding in
      `data/bindings.yaml`. Option (b), a ground-referenced `v` beside hub
      power, would belong with H07.12.
  - [x] The same effect is in `rolling_circumference.py` (it measures the
    driven tires including slip): about 0.3–0.5 % at flat cruise and more
    with grade and headwind, the same size as the 0.15–0.43 % drive-to-drive
    scatter in the tread-depth estimate. Gate on grade and tractive effort.
    - *Closed 2026-12-31: no force or grade gate and no force correction
      shipped, because none earned it. The GPS delay did, and is taken off.*
      Every stored drive with 50 or more steady pairs, 2026-07-26 to 11-12: 46
      as it was. Figures are σ of the drive medians about a straight line in
      time, from the shipped module (the force and grade rows select from its
      pairs). `2026-11-08T201601` is left out: it reads 1 % low on every wheel
      speed, so it is not slip. Each row compares the same drives, before →
      after.

      | variant | drives | pairs kept | drive-to-drive σ |
      |---|---|---|---|
      | as it was (paired at GPS receipt) | 46 | 100 % | 0.204 % |
      | \|F\| < 1 kN | 19 | 19 % | 0.137 → 0.259 % |
      | \|F\| < 1.5 kN | 30 | 43 % | 0.180 → 0.159 % |
      | matched force, 1–2 kN | 30 | 48 % | 0.151 → 0.167 % |
      | grade < 1 % / < 2 % | 27 / 38 | 33 / 62 % | 0.132 → 0.185 / 0.179 → 0.199 % |
      | fixed −0.14 %/kN | 46 | 100 % | 0.204 → 0.168 % |
      | each drive's own delay fit, never refused | 50 | 112 % | 0.204 → 0.141 % |
      | own fit, only where the drive settles it (no receiver declared) | 37 | 102 % | 0.204 → 0.126 % |
      | **receiver's declared delay (shipped): 1.55 s USB, 0.5 s HAT** | **48** | **111 %** | **0.204 → 0.139 %** |
      | shipped, then \|F\| < 1 / < 1.5 kN | 27 / 34 | 24 / 50 % | 0.121 → 0.244 / 0.129 → 0.189 % |
      | shipped, then grade < 2 % | 41 | 68 % | 0.131 → 0.134 % |
      | shipped, then fixed −0.14 %/kN | 48 | 111 % | 0.139 → 0.128 % |
      | control: 1.7 s more than declared | 46 | 103 % | 0.206 → 0.208 % |

      The "shipped, then" rows start from the shipped drives.
      - **Delay.** It belongs to the receiver, so it is declared once per
        receiver, dated, in `data/nissan-xterra-2008/gnss_receivers.yaml`.
        Better than before in over 99 % of bootstrap resamples of the drives.
      - **Where the values come from.** The median of the drives' own fits, over
        drives whose two halves and whole agree within 0.3 s: USB 1.55 s (37 of
        64 drives; 10th–90th percentile 1.35–1.87 s), HAT rev 2.0 0.5 s (11 of
        12; 0.40–0.50 s). They were not chosen on the scatter above. The loader
        refuses a value that is not the median of the fits listed with it.
      - **Declared against per-drive fit: no less scatter** (0.139 against
        0.141 % over the same 46 drives, better in 52 % of resamples). What it
        gains is drives. Left to itself a drive must settle its own delay, and
        12 of these cannot. `2026-11-12T034249` is one: 2.05 s over the
        drive, 0.45 and 2.25 s over its halves. Its own fit read it 0.24 %
        smaller than the declared delay does.
      - **The exact USB value is not settled by the scatter.** On the USB drives
        1.2, 1.4, 1.55, 1.65, 1.9 and 2.2 s give 0.146, 0.131, 0.146, 0.116,
        0.121 and 0.136 %. The jumps are drives with 60–110 pairs, whose medians
        move by their own error. Over the 28 with 150 or more pairs, 1.4 to 1.9 s
        give 0.109–0.120 % (plain σ). So 1.65 s was not taken for its 0.116.
      - **The control is weaker than it looks.** 1.7 s too long is no better
        than no correction over all drives, but it does improve the USB drives
        alone (0.213 → 0.181 %; the declared delay gives 0.146). Why is not established.
      - **Why the force correction looked good first.** A late GPS speed
        reads as force on a ramp. Across drives the slope is −0.199 ± 0.039
        %/kN before the delay is off and −0.054 ± 0.035 after.
      - **Why it was not shipped.** What it still gives (0.139 → 0.128 %) came
        in 84 % of resamples, on the best of several variants. It would need
        `ECM_TORQUE_ARBITRATED`, whose scale on the supercharged engine nobody
        has checked. Try it again once supercharged drives have GPS.
      - **Not tested: any drive since 2026-12-25.** Every one has 0 satellites,
        so none has a GPS speed. The rev 2.1 HAT (2026-11-20) is therefore not
        declared: its first drives must settle their own delay or are refused.
        Declare it once three or more drives agree with their halves.
      - **Code.** `src/vehicle/gnss_receivers.py` (the dated file),
        `rolling_circumference.py` (`declared_receiver`, `fit_gps_delay`),
        `align_pairs(b_delay_s=)`. Each result carries `gps_delay_s`,
        `gps_delay_basis` (`receiver`, `drive_fit` or `immaterial`),
        `gps_receiver`, and `gps_delay_fit`: the drive's own fit and how far it
        is from the declared delay, reported and never acted on. With no
        receiver declared, a drive whose halves disagree is refused
        (`gps_delay_unresolved`) unless each of their delays gives the same
        circumference within 0.05 %; one with too few fixes to fit is
        `gps_delay_too_few_fixes`. That 0.05 % compares fits with each other and
        does not bound the error: a cruise whose speed drifts steadily was
        accepted up to 0.14 % off (simulated). A drive that contradicts its
        receiver's declared delay by over 1 s is named by `/control/tires`. `METHOD_VERSION` 2: `/control/tires` never
        trends a version 1 sidecar and says how many it left out.
        `scripts/backfill_rolling_circumference.py` measures those again, and any
        whose receiver or declared delay has changed.
      - **Tests.** `tests/test_tire_wear.py`
        `test_a_late_gps_speed_does_not_change_the_tires` (known 2.559 m at 0,
        0.45 and 1.6 s late; 1.6 s read 1.2 % large before),
        `test_a_delay_that_steps_mid_drive_is_refused_without_a_receiver`,
        `test_a_declared_receivers_delay_stands_when_the_drive_is_ambiguous`,
        `test_a_declared_delay_is_what_gets_taken_off`,
        `test_a_wrong_declared_delay_is_named`,
        `test_a_noisy_near_constant_cruise_is_not_passed_off_as_a_fit`,
        `test_an_unmoving_rpm_is_not_a_fitted_delay_of_zero`,
        `test_a_drive_with_no_usable_fix_has_its_own_reason`,
        `test_a_gps_delay_past_the_search_is_refused_by_name`,
        `test_a_drive_is_measured_at_the_delay_of_the_receiver_fitted_that_day`,
        `test_a_changed_declaration_makes_a_sidecar_stale`,
        `test_drives_of_an_older_method_are_named_not_trended`;
        `tests/test_gnss_receivers.py`; `tests/test_analysis_compare.py`
        `test_a_stated_delay_moves_only_the_late_side`.
    - *Measured 2026-12-10.* With the module's
      own steady-pair rule, `C` falls **0.14 ± 0.02 % per kN** of
      same-instant axle force (HAT drives) and 0.33 ± 0.07 (USB drive),
      receiver lag applied. At the module's own same-instant pairing it is
      −0.15 to −0.47 per drive.
      - Drives cruise at a median 0.6–2.0 kN, so each reads 0.15–0.5 % below
        its zero-force circumference, and drives differ by 0.2–0.4 %: the
        size of the scatter, as estimated.
      - A per-drive extrapolation to F = 0 *widened* the scatter (s.d.
        0.18 → 0.34 % over four drives).
      - The options left open that day were tried 2026-12-31, above.
  - [x] **Why `detect_pulls` flags most WOT windows `dip` (checked
    2026-12-10; real slope collapses, not sampling artifacts; nothing
    changed).** `PullDetection()` defaults on `decoded:ECM_RPM`, reproduced:
    `_capture-tuning-2026-11-11T174602` 24 windows / 20 `dip`;
    `_capture-tuning-2026-11-10T235310` 45/41, `…-11-12T010305` 9/8,
    `…-11-12T034249` 22/16 (100 windows, 85 `dip`). Scratch scripts were
    not kept in the repo.
    - **Not sampling.** The rpm channel is change-only (held) at a median
      10.4 ms (p99 82 ms); within ±0.35 s of every 11-11 dip the largest gap
      is ≤ 0.072 s but one (0.184 s, at #9's start edge). Resolution is
      3.125 rpm, ≤ 16 rpm/s on the 0.2 s central difference against 40 %
      thresholds of 80–480 rpm/s. The 100 ms grid is uniform, so the
      derivative is not on uneven spacing. The raw 10 ms rows show the
      collapses directly: 4759 → 4553 rpm over 0.16 s at 699.0 s, 4122 →
      3991 at 674.85 s, 2628–2634 flat for 0.25 s at 629.0 s, 3816 → 3775
      at 585.2 s. A least-squares slope on the raw timestamps (±0.15 s)
      keeps 17 of the 20 on 11-11 and 75 of 85 over the four sessions.
    - **What they are** (11-11, from `ECM_THROTTLE_SENSOR_V`,
      `ECM_ACCEL_PEDAL_POS_V` and rpm / 0x2D1 at each sub-40 % sample):
      clutch engagement, rpm/speed off every ratio (#2 start 242 → 125,
      #13 166 → 121, #15 after the 2–3 shift, #16 38 → 51, #17 190 → 122);
      the lift that ends the rise, throttle to 0.68 V (#0, #11 at 587.8 s,
      #17, #20, #21); a tip-in transient, the pedal stepping up while the
      rpm slope collapses for 0.1–0.2 s and 0x2D1 keeps accelerating (#3,
      #9 at 453.0 s 1.56 → 4.10 V, #11 at 585.2 s, #14, #20); part-throttle
      surging in gear at a steady ~1.3–1.6 V pedal, rpm and 0x2D1 stalling
      together (#0, #5, #6, #8's lead-in, #10, #12, #18, #19). One sits at
      full throttle mid-pull: #15 at 678.6 s (4.10 V, pedal 4.58 V, 3rd), rpm
      slope 281/406/62/94/438 rpm/s per 0.1 s with 0x2D1 dipping too; cause
      not identified (traction or torque).
    - **The "single-gear WOT pulls" are rises with a part-throttle lead-in.**
      Of the 26 windows (four sessions) with ≥ 5 samples at ≥ 4.0 V, only 4
      have an interior sub-40 % sample inside the WOT stretch (11-11 #15,
      11-12T010305 #4, 11-10T235310 #32, 11-12T034249 #12). 19 are refused
      `lift_or_shift` for dips in the lead-in, tip-in or closing lift (11-11
      #8, #9, #11, #14, #16). 18 of those 19 hold part-throttle samples above
      the 2,500 rpm floor, so `compute_power` would refuse them `not_wot`
      anyway: the dip flag costs no curve the dyno accepts today.
    - **The edge-only four** (11-11 #1, #13, #17, #21) are real flanks: a
      clutch engaging at the start, or a lift at the end. The window's edge
      sample takes its slope from a stencil (3-sample median, then a central
      difference) that reaches one or two grid steps outside the window. With
      the detector unchanged, #1, #17 and #21 never reach full throttle and
      #13 is 6 % WOT, so none would give a curve. Over the four sessions 14
      windows are edge-only. One of them is a clean full-WOT pull refused
      for its last sample alone: `_capture-tuning-2026-11-10T235310` #15
      (3,838 → 5,866 rpm, 2nd, 100 % ≥ 4.0 V, ratio 71.8 throughout). Its
      stencil reaches the lift 0.1 s after the window (pedal 4.58 → 0.80 V
      at 671.75–671.85 s).
    - **Not changed**, as the dispatch asked for a real finding. Two
      follow-ups, for the operator: (a) leave samples whose slope stencil
      reaches outside the window out of the dip test (would move only
      11-10T235310 #15 from refused to accepted in these four sessions),
      (b) trim each rise to its WOT stretch before the dip test and
      `compute_power`, which would make the 19 lead-in windows candidate
      pulls. Option (b) changes which pulls the dyno uses.

- [x] **M01.12 Data notes in `data/nissan-xterra-2008/dyno.yaml`.**
  Wheel-side inertia is given as "about 19.4 kg m²" beside "~119 kg"; at
  r = 0.4073 m those are 117 kg and 19.7 kg m² (a 1.5 % mismatch in a stated
  estimate). `wheel_shape_factor: 0.7` looks high for this wheel and tire
  (about 0.57 by estimate, worth 0.9 % of effective mass); H07.6 is meant to
  replace it with a measurement. A tank of fuel is 2.6 % of test mass and
  enters force 1:1; payload is operator-stated only.
  - *2026-11-13, notes only; no value changed.* The `inertia.evidence` in
    `dyno.yaml` is corrected. With 4 × 0.7 × 40.3 kg × r² at r = 2.559/2π =
    0.4073 m, the wheels are 18.72 kg·m², and with `driveline_output_kg_m2`
    19.72 kg·m² = 118.9 kg equivalent mass. That is what
    `Driveline.wheel_side_kg_m2` computes. The old "19.4" was the four wheels
    alone at the pre-2026-10-03 2.609 m radius (19.46). Taken at r = 0.4073,
    19.4 kg·m² is 117.0 kg and 119 kg is 19.74 kg·m², which reproduces the
    item's figures. The wheels' equivalent mass (112.8 kg) does not depend on
    the radius. **`wheel_shape_factor` stays 0.7.** It is recorded as an open
    question: about 0.57 by estimate is 21 kg less equivalent mass, 0.84 % of
    the ~2,495 kg 3rd-gear m_eff (0.91 % of the 2,311 kg test mass). H07.6
    replaces it with a measurement. Also noted: the test mass is `mass_kg`
    (curb = full fuel, itemised estimate) + `usual_payload_kg` 127 kg
    (operator-stated, never weighed). Fuel enters force 1:1 through m·f, and a
    full tank is ~60 kg, 2.6 % of test mass. The tank figure uses the
    published 21.1 US gal (~80 L) at ~0.745 kg/L, from outside the repo; no
    profile states a tank capacity. Golden: the evidence string in the
    stored-profile case changed, nothing else.

## Part C — IMU

- [~] **M01.13 (Error) The gravity low-pass constant is per sample, so its
  time constant follows the IMU rate.** *Fixed 2026-11-13 (τ = 10 s); the
  measurement on a drive recorded with the IMU is still owed (box 1).*
  `imu_frame.GRAVITY_LOW_PASS_ALPHA = 0.02`, applied as
  `ewm(alpha=…, adjust=False)` over quiescent samples in `estimate_gravity`,
  `imu_stream` and `imu_live`. The neighboring quiescence window was
  converted to seconds (`imu_session`:
  `round(quiescent_seconds * rate_hz)`); this was not. τ = −Δt / ln(1 − α):
  3.96 s at 12.5 Hz, 0.48 s at 104 Hz, 0.24 s at 208 Hz. The default
  `quiescent_window=20` suggests it was chosen at about 10 Hz.
  - Why it matters (derived, with a standalone simulation; not measured on a
    drive): the quiescence gate passes a steady 0.04 g acceleration and about
    0.15 g of gentle cornering. At τ ≈ 0.5 s the "gravity" estimate swallows
    that within a second, so sustained gentle acceleration reads near zero,
    and the absorbed offset is then held into the next maneuver with the
    wrong sign. Changing the ODR setting changes what the channel means.
  - Not affected: the dyno's `SF_*` channels, which use one constant rotation
    from the mean of the quiescent rows.
  - [~] Measure first on a stored drive: `imu:ACCEL_LON` against d(speed)/dt
    through a long gentle acceleration, per sample.
    *2026-11-13, simulated over real drives; the truck measurement remains.*
    **No stored drive has IMU rows**: every `telemetry-*.parquet` under
    `~/canary-data/sessions*` holds 0 `imu:ACCEL_X` rows, and the 2026-10-27
    status snapshot reads `imu: null` (the HAT IMU is off until H02.3 picks
    its rate). So the IMU was synthesised from two real drives' motion and
    run through the production resolver (`imu_session.resolve_imu_frame`,
    with the session's own 0x2D1 speed, held change-only, and GPS course):
    truth `a_lon` = d/dt of road speed = decoded 0x2D1 ÷ 0.9203 (`dyno.yaml`
    `ratio_to_gps`, 1 s centred smoothing); lateral = v·d(GPS course)/dt;
    grade = d(GPS altitude)/d(distance) over 20 s; mount 6° pitch, −3° roll,
    25° yaw; 0.02 g white vibration per axis. `ACCEL_LON` was paired with the
    truth at each IMU instant; "swallowed" is the per-sample
    `(a − ACCEL_LON)/a`, and the medians below are over those paired values,
    never over window means. Drives: 2026-10-04T194342 (32 min; 141 s of
    gentle 0.03–0.08 g, 11 pulls of ≥ 4 s; 82 s of level cruise on
    |grade| > 3 %) and 2026-10-10T153117 (31 min; 116 s gentle, 2 pulls).
    2026-10-27T171651 was dropped: its GPS speed covers only the last 9 min.
    2026-10-04T194342:

    | Rate | Filter | τ | Swallowed (median, gentle samples) | At the end of each pull (median) | Grade term left in `ACCEL_LON` | RMS residual, moving, 2 s |
    |---|---|---|---|---|---|---|
    | 12.5 Hz | α = 0.02 | 3.96 s | 26 % | 54 % | 23 % | 0.0222 g |
    | 104 Hz | α = 0.02 | 0.48 s | 67 % | 105 % | 5.5 % | 0.0258 g |
    | 208 Hz | α = 0.02 | 0.24 s | 71 % | 107 % | 4.4 % | 0.0278 g |
    | 12.5 Hz | τ = 10 s | 10 s | 14 % | 39 % | 39 % | 0.0233 g |
    | 104 Hz | τ = 10 s | 10 s | 15.5 % | 41.5 % | 39 % | 0.0230 g |
    | 208 Hz | τ = 10 s | 10 s | 14.5 % | 37 % | 40 % | 0.0230 g |

    2026-10-10T153117 at 104 Hz: α = 0.02 swallows 30 % (98 % at pull end),
    τ = 10 s −15 % (its gentle samples sit on grades, so it reads high) and
    48 %; RMS 0.0310 → 0.0253 g; at 208 Hz α = 0.02 swallows 37 % (102 %).
    Controlled case (`test_a_sustained_gentle_pull_reads_the_same_at_every_imu_rate`,
    a noise-free 10 s 0.035 g pull, which the gate passes the whole way):
    the pull's last second kept 9 / 0 / 0 % at 12.5 / 104 / 208 Hz before,
    38.4 / 38.6 / 38.6 % after. Half of a gate-passing ramp was gone
    τ·ln 2 = 2.7 / 0.33 / 0.17 s after the gate opened; now 6.9 s at every
    rate. **Remaining:** the same per-sample comparison on a drive recorded
    with the HAT IMU (`hardware.imu` on at H02.3's rate), with H02.6.
  - [x] Fix the time constant, `α = 1 − exp(−Δt/τ)`, with τ a named constant
    in seconds. Offline and live are pinned bit for bit
    (`test_imu_stream`, `test_live_and_offline_agree_except_where_live_cannot_see_accel`);
    keep that. This changes `imu:` channels the segmenter, tags and the
    lon-accel committee read: treat it as a spec change.
    *Done 2026-11-13.* `imu_frame.GRAVITY_TIME_CONSTANT_SECONDS = 10.0`;
    `gravity_low_pass_alpha(Δt) = −expm1(−Δt/τ)`, Δt clamped to
    `[0, GRAVITY_MAX_SAMPLE_SECONDS = 0.1]`. Δt is per sample, the interval
    to the previous IMU sample (quiescent or not) from the timestamps:
    integer ns / 1e9 offline (`sample_intervals_seconds`),
    `timedelta.total_seconds()` live, the same double. The cap keeps a
    sample after a dropout or FIFO overrun from taking α → 1 and replacing
    the estimate with one vibrating sample. The slowest LSM6DSOX rate in use
    is 12.5 Hz (0.08 s). One scalar step (`gravity_step`) serves the offline
    loop (`low_pass_gravity`: `estimate_gravity`, `imu_stream`) and
    `LiveImuFrame`. `estimate_gravity` now requires the timestamps. The
    constant was used nowhere else (`grep GRAVITY_LOW_PASS_ALPHA`).
    - **Bias-corrected.** The filter carries its weight
      `w = 1 − exp(−T/τ)` (`GravityState`) and steps `g ← g + (α/w)(a − g)`,
      so until a few τ of quiescent samples it is their time-weighted mean,
      not the first sample held for τ. This was needed: with a plain EWM at
      τ = 10 s the single seed sample still carries 37 % of the estimate 10 s
      later. Live and offline seed at different first-quiescent instants, and
      `test_live_and_offline_agree_except_where_live_cannot_see_accel` failed
      at 2.68 mg against its 2 mg bound. With the correction the largest
      live/offline `ACCEL_LON_MAX` difference on that drive is 0.21 mg (56
      ticks). Cost: early on, a contaminating sample weighs more. Three
      synthetic `resolve_frame` tests in `test_imu_frame.py` called it with a
      trailing mask (no look-ahead), which marks the first second of each
      pull quiescent; their 0.30 g pull read 0.249 g. They now pass
      `quiescent_lookahead` = 1.5 s, as every production caller does, and
      recover 0.300 / −0.350 / 0.250 g exactly (assertions unchanged). The
      drive simulation above is unchanged to four decimals.
    - τ: the gate (speed std ≤ 1.5 km/h over 2 s + 1.5 s look-ahead) passes
      a ramp up to ~0.042 g, so a gentle pull is swallowed at
      `1 − exp(−T/τ)` whatever τ is. The same τ sets how fast a new grade
      leaves `ACCEL_LON`, and the accelerometer cannot tell the two apart.
      The RMS residual is flat from 5 to 15 s (10-04: 0.0221 / 0.0224 /
      0.0230 / 0.0245 g at 5 / 7.5 / 10 / 15 s; 10-10: 0.0257 / 0.0255 /
      0.0253 / 0.0253 g). 10 s is the longest τ within 5 % of the minimum on
      both drives. It keeps 61 % of a 5 s gate-passing ramp (37 % at 5 s)
      and leaves 24–39 % of a grade's term (14–28 % at 5 s), which settles
      within ~30 s of a new grade. Mount and load changes are slower still.
    - Sidecar: `ImuFrameInputs.gravity_time_constant_seconds` /
      `gravity_max_sample_seconds` record the low-pass the linear yaw and
      sign were fitted through, and `IMU_FRAME_CODE_VERSION` is 3. The
      stream names a sidecar `stale` when either differs from the code's,
      including every sidecar written before this. Re-running
      `scripts/resolve_imu_frame.py` fixes it without `--replace`, since the
      `SF_*` reference does not depend on the low-pass. No stored session
      has a sidecar today.
    - Tests: `tests/test_imu_frame.py`
      `test_the_gravity_time_constant_is_the_same_at_every_imu_rate` (12.5 /
      104 / 208 Hz), `test_a_sample_after_a_gap_moves_the_estimate_by_one_sample_at_most`,
      `test_offline_and_live_low_pass_steps_are_bit_identical` (irregular µs
      stamps and a 2.5 s gap) and
      `test_a_sustained_gentle_pull_reads_the_same_at_every_imu_rate` (fails
      at HEAD's α: 9 / 0 / 0 % kept), and
      `test_the_low_pass_is_a_mean_until_its_weight_fills`, and
      `test_a_non_finite_sample_is_skipped_not_carried`: `gravity_step` skips a
      sample with a non-finite axis, as the `ewm` it replaced did, so one NaN
      no longer freezes that axis for the session (the verifier's repro:
      final x 0.1 before the skip, 0.19996 with it). `tests/test_imu_stream.py`
      `test_a_sidecar_from_another_gravity_low_pass_is_stale` (3 cases).
      Parity is unchanged and unweakened:
      `test_stream_equals_the_whole_session_frame` (3 cuts) and
      `test_an_imu_dropout_holds_only_the_look_ahead` hold bit for bit, and
      `test_live_and_offline_agree_except_where_live_cannot_see_accel` keeps
      < 2 mg (now 0.21 mg) and 54 / 73 / 19.
    - Spec change, consumers: the segmenter's accel-gated modes (`launch`,
      `hard_brake`, `cornering` where configured, via
      `imu:ACCEL_LON_MAX` / `ACCEL_LAT_MAX`), the auto-tagger (offline
      `scripts/autotag.py`, live `LiveAutoTagHook`) and
      `LON_ACCEL_SOURCE_DIVERGENCE` (`imu:ACCEL_LON_MEAN`, which has no
      relation in the Xterra's `committees.yaml` yet). **No learned model
      reads them**: `imu:*` is `source_not_trainable` (H01.1), behavior
      models refuse `imu:` inputs, and `bindings.yaml` and the IF features
      carry none. No deployed model's inputs change and no retrain is owed.
      `src/preprocessing/` is in `scripts/ml_paths.txt`, so the
      `ml_training` tier was run.

## Part D — Fuel plant, pressure and λ

- [x] **M01.14 (Approximation now; an error under boost) Fuel-pressure droop
  uses the gauge-pressure ratio, not the pressure across the injector.**
  `delivery_evidence.mint_fuel_pressure_droop` computes
  `loss = 1 − √(med_target / med_low)` from rail gauge pressure. Injector
  flow goes as √ΔP with ΔP = rail gauge + baro − manifold; `fuel_plant`
  has that (`injector_delta_p_kpa`). The gauge ratio is exact only when
  manifold pressure equals baro in both groups. For the NA engine it answers
  "did the pump sag" to within 0.02–0.16 points, which is the question. On
  the planned returnless boosted system the dominant loss is manifold
  pressure rising against a gauge-referenced rail: at 38 kPa of boost with
  the rail flat at 350 kPa, flow is down 5.6 % and this evidence reports
  0.00 %; with the rail drooping to 330, 8.7 % against a reported 2.9 %. The
  ECM's own pressure factor has the same blind spot, so nothing in the chain
  would flag it.
  - [x] A required `limitations` field on the minted evidence, as
    `fuel_comp_droop.py` already has, stating that manifold pressure is not
    in it.
    *Done 2026-11-13:* `delivery_evidence.DROOP_LIMITATIONS` is written by
    `mint_fuel_pressure_droop` into `labels["limitations"]` of every record
    it mints, evaluated or not ("manifold pressure is not in it: … rail gauge
    + baro − manifold …"); `labels["induction"]` beside it. `DROOP_TOOL_VERSION`
    2 → 3. `tests/test_fuel_pressure_droop_evidence.py::
    test_every_droop_record_states_that_manifold_pressure_is_not_in_it`
    (evaluated, `uncovered` and `missing_input` records on the committed
    2026-10-04 and rom-trace fixtures).
  - [x] Refuse (by name) when the profile declares forced induction and no
    manifold-pressure channel is recorded. Do this before the supercharger
    goes on, not after.
    *Done 2026-11-13:* new vehicle parameter `induction: undeclared |
    naturally_aspirated | forced` (`VehicleParameters`, default `undeclared`;
    dashboard choice via `PARAMETER_FIELDS`), carried into
    `TuningContext.induction`. The 2008 Xterra in `profiles.yaml` states
    `naturally_aspirated`; the 2013 (another operator's truck, owner has not
    said) states `undeclared`. The minter refuses `undeclared`
    (`unknown_context`, `empty_kind: not_declared`) and refuses `forced` in
    every case, under two names: a session with neither `obd:INTAKE_PRESSURE`
    nor `decoded:MAP` is `forced_induction_without_manifold_pressure`, one
    with manifold pressure is `forced_induction_delta_p_not_implemented`
    (both `refused`). Tests:
    `test_an_undeclared_induction_is_refused_before_anything_is_read`,
    `test_forced_induction_is_refused_by_name_with_or_without_manifold_pressure`,
    `test_the_dev_xterra_states_naturally_aspirated_and_the_2013_does_not`.
    Side effect: `VehicleParameters` gained a field, so the feature-frame
    cache key (`src/features/feature_cache.py`, which hashes the parameters'
    dump) changes and cached frames rebuild once.
  - [x] `_median_se` assumes independent samples. Its inputs are
    `_window_means` over ±0.25 s around each MAF read; at 4–15 Hz reads the
    windows overlap 60–90 %, so the standard error is about 2× too tight
    (a 3.3 σ droop is nearer 1.5 σ). One value per non-overlapping window or
    per pull, or a block bootstrap.
    *Done 2026-11-13, non-overlapping windows:* `_median_se(times, values,
    half)` keeps only reads more than 2·half apart (`_non_overlapping`,
    greedy in time); the median is still over every read. Chosen over a block
    bootstrap (random: a re-mint would not reproduce its record) and per pull
    (a drive has a handful). Monte Carlo
    (`test_median_se_is_calibrated_on_overlapping_windows`: 100 Hz AR(1)
    pressure, 300 drives of 60 s): at 10 Hz reads the old SE was 1/2.17 of the
    median's true spread (0.0355 vs 0.0771 kPa), the new one 1.14× (0.0875);
    at 4 / 15 Hz old 1/1.69 and 1/2.62, new 1.03× and 1.11×. Test bounds: old
    < 1/1.8, new within 0.9–1.3×. On the committed 2026-10-04 drive (MAF reads
    ~0.67 s apart, little overlap) the high-airflow droop moves only in its
    error: 1.988 % ± 0.078 → ± 0.084 (195 of 215 low and 64 of 71 high reads
    independent), margin 0.482 → 0.493, sign `+` unchanged.
  - [x] Compute the flow loss from ΔP across the injector
    (`fuel_plant.injector_delta_p_kpa`) for forced induction; lift the
    `forced_induction_delta_p_not_implemented` refusal.
    *Done 2026-12-10:* a required per-vehicle fuel-system declaration,
    `data/nissan-xterra-2008/fuel_system.yaml` (schema
    `src/analysis/fuel_system.FuelSystemDeclaration`, no defaults, loaded into
    `TuningContext.fuel_system`): `regulator: returnless` (FSM EC-494/499),
    `rail_sensor_reference: ambient` (AEM psig transfer; sealed vs vented stays
    M01.15's), `injector_model_compensates: vacuum` (firmware 0x53B8C:
    √(350/(350+vac)) with an unsigned vacuum estimate, so boost is never
    compensated), `manifold_pressure.source: ambient_upper_bound` (no MAP
    sensor; the speed-density manifold rests on VE 0.7, bracket 0.4–1.0, so it
    is not used). The schema refuses what cannot be computed: a
    manifold-referenced regulator with a compensating model, `nothing` or an
    absolute rail sensor without a recorded manifold. The flow ratio
    (`fuel_pressure_droop.compare_pressure`, now taking a required
    `InjectorPressure` per group: regulated, uncompensated and compensated
    manifold terms per read) is ΔP over the ΔP the injector model assumes:
    `(P + b − m)/(P_ref + b − m̂)`, `m̂` = manifold clipped at ambient under
    `vacuum`; the reference rail is the drive's low-airflow median as before.
    The droop stays the regulated pressure's own fall (rail gauge for
    returnless, rail − manifold for manifold-referenced). Refusals:
    `forced_induction_delta_p_not_implemented` is gone; forced induction is
    `forced_induction_without_manifold_pressure` when the source is
    `ambient_upper_bound` or a `recorded` source finds no
    `obd:INTAKE_PRESSURE`/`decoded:MAP`, and is evaluated otherwise (MAP as the
    window mean beside each rail read, baro `obd:BAROMETRIC_PRESSURE` nearest
    within the declared `baro_max_age_s`). No fuel-system declaration is
    `unknown_context`. Records carry `labels["fuel_system"]`,
    `labels["limitations"]` by source, `manifold_pressure_spec` and median
    `manifold_uncompensated`/`manifold_compensated` values when recorded;
    `input_hashes.fuel_system`; `DROOP_TOOL_VERSION` 3 → 4.
    **Before/after (NA, ambient bound):** identical by construction (at
    ambient both manifold terms are 0 and the flow ratio is the gauge ratio bit
    for bit, `test_at_ambient_manifold_the_flow_ratio_is_the_gauge_ratio_bit_for_bit`).
    Minted at HEAD and with the change over all 63 stored sessions since
    2026-10-04 that logged `sensor:FUEL_PRESSURE` (126 records, 15 evaluated):
    every status, reason, droop, flow change, residual, uncertainty, margin
    and sign identical. E.g. 2026-10-04T194342 high airflow droop 1.966 %,
    flow −0.988 %; _capture-tuning-2026-11-10T235310 enrichment loss 4.110 %
    `+`. The `droop` golden moves only in version, labels, the masked
    `fuel_system` input hash, two refusal texts and the ids; no value moves.
    **The bound's slack** (scratch run, the speed-density manifold at the
    target reads, vacuum compensated): at VE 0.4 and 0.7 the modelled manifold
    caps at baro on nearly every high-airflow read (loss moves ≤ 0.02 points);
    at VE 1.0 the median modelled vacuum is 16–23 kPa at high airflow and
    11–14 at enrichment, and the loss falls by 0.03–0.17 points (0.988 →
    0.938, 3.244 → 3.079, 4.110 → 3.954). At VE 1.0 two enrichment signs
    (2026-11-10T235310, 2026-11-12T034249) go from `+` to none: those `+`s rest
    on the bound. **Under boost:** the loss now counts manifold pressure above
    ambient the vacuum-only model does not compensate. 38 kPa on a flat 350
    rail: loss 5.58 % (was 0.00), droop 0; rail at 330: 8.66 % (was 2.90)
    (`test_boost_on_a_flat_returnless_rail_is_flow_lost_that_the_gauge_does_not_show`;
    through the minter on a synthetic boosted drive with MAP and baro,
    `test_forced_induction_with_a_recorded_manifold_counts_the_boost_as_lost_flow`,
    and with an absolute rail sensor). Tests: `tests/test_fuel_system.py`,
    `tests/test_fuel_pressure_droop_math.py`,
    `tests/test_fuel_pressure_droop_evidence.py`.
    **Owed at the supercharger build, enforced by refusal:** fit a MAP sensor
    and record it, then re-declare `induction: forced` and
    `manifold_pressure.source: recorded`; until both, every droop record on the
    boosted truck refuses. Whether the reflashed ECM still compensates vacuum
    only is the build tune's firmware fact to re-check before re-declaring.

- [ ] **M01.15 (Question) The AEM gauge's analog zero is unresolved and
  applied as 0.** `data/usb_adc_sensors.yaml` (and `hat_adc_rev2_1.yaml`)
  record that on 2026-10-03 the analog output read a constant +1.8 ± 0.3 psi
  above the gauge face from 0 to 51 psi, that the face read 0 at zero
  pressure, and leave `offset: 0.0` until the sensor is vented. The transfer
  (25·V − 12.5 psi) is AEM's and is applied correctly. If the face is right,
  the rail reads 362.8 kPa for a true 350: modeled flow +1.8 %, predicted λ
  −1.8 % on every sample that uses measured rail, against a 2.0 % acceptance
  bound.
  - [ ] Operator: with the rail at atmosphere the true gauge pressure is 0 by
    definition. If the "0 on the face, 0.574 V on the output" reading was
    taken with the rail fully bled, it already is the vented measurement and
    the offset is −1.85 psi. If residual pressure was possible, do the vented
    read the comment plans.
    *Operator, 2026-12-31: the rail was **not** fully bled for that reading, so it is
    not the vented measurement. They will take one open to atmosphere; `offset` stays
    0.0 until then.*
  - [ ] Record whether the sender is sealed-gauge or vented. A sealed sender
    would read 21 kPa low at 80 kPa ambient; the +1.85 psi zero argues
    against it, but the check is not written down.

- [x] **M01.16 (Approximation) The VE envelope is a sample maximum.**
  `fuel_plant_eval.identify_ve` takes `values.max()` per rpm band. Without
  noise that is sound (charge fraction ≤ VE). With noise the maximum of n
  samples is biased up by about σ·√(2 ln n), and the bands have 805, 286, 24
  and 5 samples, so the bias differs by band and puts a small false shape
  into the curve. The effect on λ is small (VE +4 % is about +0.4 % flow).
  The practical effect is coverage: 150 g/s at 5,500 rpm, 80 kPa, 25 °C is a
  charge fraction of 0.885; the top band's envelope is 0.873 from five
  samples, so the plant answers `manifold_above_ambient` and predicts
  nothing. A slightly denser day refuses every full-throttle sample.
  - [x] A high quantile with a minimum sample count per band, and the count
    in the refusal message.
    *Done 2026-11-13:* `VeFitRule.form: rpm_quantile` with a declared
    `quantile` (0.5 < q < 1) and `min_reads ≥ 1/(1 − q)` (below that count
    the quantile is set by the top one or two reads, so the read count still
    biases it); the validator refuses either missing. `identify_ve` takes the q-quantile (Hyndman-Fan type 9,
    `normal_unbiased`) of the band's steady warm reads **above the working VE**
    (only those can lift a band: it runs at max(envelope, floor)), so part
    throttle composition does not pull it down. A band short of `min_reads`
    is refused: `bands[…]["refused"] = "below_min_reads: rpm 5000-6500 has 5
    steady warm reads above the working VE 0.7 (5 in all); the q0.95 envelope
    needs 20, …"`, envelope `None`, runs at the working VE as an unfitted band
    always has. Suggested declaration: q 0.95, min_reads 20. `rpm_envelope`
    (the maximum) stays only to reproduce fuel-mv-2/-3's frozen curves:
    `FuelPlantProfile` refuses it without a frozen baseline, so no new fit
    can use it. Tests (`tests/test_fuel_plant.py`):
    `test_the_quantile_envelope_has_no_read_count_bias` (VE 0.88, sd 0.01,
    bands of 805/286/24/20 reads, 200 drives: max bias +3.19/+2.84/+1.92/+1.85
    sd, a 1.34 sd false shape; q0.95 +1.65/+1.65/+1.67/+1.68, 0.03 sd across
    it; numpy's default linear rule read 0.2 sd low at 20 reads),
    `test_a_band_below_the_minimum_is_refused_with_its_count`,
    `test_the_ve_rule_forms_are_declared_whole`; the unfrozen-declaration
    case in `tests/test_fuel_plant_mv3.py` now declares `rpm_quantile`.
    **Nothing frozen moves:** fuel-mv-2/-3 keep `rpm_envelope`, the mv3 curve
    re-identifies to its frozen values, and the slow
    `test_the_identification_numbers_through_the_runner_and_the_cli[fuel-mv-2]`
    passes byte for byte. What the new rule would give on mv3's three
    identification drives (measured, not frozen): 2000-3000 0.8884 → 0.8740,
    3000-4000 0.8947 → 0.8924, 4000-5000 0.9055 → 0.9045, 5000-6500 refused
    (5 reads) → runs at 0.7, so a full-throttle read above 5,000 rpm would be
    `manifold_above_ambient` until a drive puts 20 reads there. By design a
    q-quantile envelope sits below about (1 − q) of the full-breathing reads,
    so it refuses about that share (5 % at q 0.95) of held-out full-throttle
    reads as `manifold_above_ambient`. Adopting it is a new plant version and
    frozen baseline (a refit): not done here.
  - [ ] Adopt `rpm_quantile` in a new frozen plant version. Operator: (a)
    refit after a drive with ≥ 20 high-rpm WOT reads (recommended) / (b) refit
    now / (c) a looser q.

- [x] **M01.17 (Question) The voltage route's stoichiometric knot is 14.774,
  not 14.700.** `afr_calibration.yaml`: the table value at 880 counts
  (2.200 V) is 7387, ÷ 500 = 14.774, which is λ 1.0050 when divided by 14.7.
  The same file records the voltage route reading +0.52 % against PID 0x24
  near stoich, attributed to unmodeled learned offsets. 14.774 / 14.7 − 1 is
  +0.50 %: it reproduces that bias to 0.02 points. Inside the noise floor,
  but systematic and sitting where closed-loop cells are judged.
  - [x] One check: does the ECM form PID 0x24 from this table with a
    different constant, or does its setpoint sit at a neighboring knot?
    Related to M01.3(a): the divisor belongs to the ECM.
    *Answered 2026-12-10: 14.7, and the knot is λ 1.0050 in the ECM's own
    units. The +0.52 % was the learned rear-O2 offset; the match with the
    knot is a coincidence. No code or data change follows.*
    - **Inputs exist.** 21 captures (tuning, ltft-gate, one fuel-pw-research) in
      `~/canary-data/sessions/nissan-xterra-2008` carry PID 0x24, DID 0x1225
      and PID 0x33 on one clock (2026-09-18..11-12). Pairs come from
      `src.analysis.compare.align_pairs` on `acquired_at`, within the
      declaration's 0.25 s (per-session median 0.08–0.22 s), and are steady as in
      `tests/test_af_baro_gain.py`: 12,324 steady pairs. The route is
      `voltage_to_afr` with the baro gain. The rpm × BFS offset `b` comes from
      table 0xACF4 on `decoded:ECM_RPM` (Mode 01 RPM where that is missing)
      and DID 0x1208 raw counts (axes from `~/ecu-re/out/lambda_tables.yaml`).
      The analysis scripts were scratch and are not kept in the repo.
    - **The divisor: PID 0x24 is the word over 7350, and that test needs no
      offset.** All 5,197 distinct raw PID 0x24 values in the corpus
      (A,B below the 65535 saturation) lie on the firmware's lattice
      `floor(word × 16384 / 3675)`. The lattice for dividing by the knot,
      `floor(word × 32768 / 7387)`, holds 22.65 % of them, which is its
      chance share; a divisor of 7360 holds 22.69 %. The learned offsets are
      whole words, so they cannot move a value off the lattice.
    - **The table input: per-sample ratio on the k-free knot band, with the
      learned offset at zero.** The learned rear-O2 offset `c` (0xFFFF4CA4)
      is never captured, and it moves PID minus route by 0 to +0.17 AFR from
      one drive to the next. It goes back to zero at a flash. The three
      captures that start 1.5, 4.8 and 13.9 min after a flash (11-12T010305,
      11-11T174602, 11-10T235310) read PID − route − b medians of
      −0.001..+0.001 AFR in each third of the session. Over PID λ
      0.985–1.015 the gain is the identity to under 0.003 AFR, so `k` drops
      out. On those 1,419 pairs, route / (PID − b) has median **1.00007**
      (IQR 0.99757–1.00237, p5–p95 0.98482–1.01543). 43.9 % of pairs sit
      within 0.002 of 1 and 12.1 % within 0.002 of 1.00503, the value a
      14.774 divisor predicts. On the 43 pairs exactly on the knot (route AFR
      14.774), PID λ has median 1.00555 (IQR 1.00366–1.00726); H0 predicts
      1.0050 + b/14.7 and 14.774 predicts 1.0000. Before those flashes the
      same quantity read +0.059..+0.062 AFR (11-10T170119), +0.13..+0.17
      (11-08 ltft-gate) and +0.15..+0.16 (09-18T200606). It climbs again
      after a flash (09-21T223734 +0.000 → 09-23T164007 +0.044). That is
      where the +0.52 % (08-07) and PID/DID 1.0041 (10-04) came from.
      Explaining the three post-flash zeros with a 14.774 divisor would need
      the offset to reset to exactly +37 words, three times.
    - **Setpoint:** the firmware's default feedback target is 7350 (PID λ
      1.000), and closed-loop steady pairs give a pooled PID λ median of
      0.99768. At c = 0 that puts the route at AFR 14.7 (x2 ≈ 864, 2.16 V),
      between the knots at 844 (14.608) and 880 (14.774), so the setpoint is
      not on a knot.
    - **The relation can fail.** Shifting the route by +3 or +10 DID reads
      within each session raises the within-session residual SD from
      0.125 AFR to 0.546 and 0.612 AFR. Pairing PID 0x24 with bank 2's DID
      0x1226 gives within-r² 0.767 and SD 0.291 AFR (bank 1: 0.958, 0.125),
      and the post-flash IQR doubles (0.99661–1.00635). Its median near stoich
      still reads 1.0006: closed loop holds both banks there, so a median at
      stoich alone cannot validate a pairing. The lattice test is the one that
      fails cleanly.
    - **Unresolvable, and why:** a slope fit of PID − b on route AFR
      (session fixed effects, AFR 11–16, 11,937 pairs, 20 sessions) gives
      0.955, 99 % session bootstrap 0.931–0.973. That excludes 1.000 and
      0.995 alike, which is the errors-in-variables attenuation of the
      0.08–0.22 s pairing skew. One count of `k` (byte resolution, PID 0x33
      floored to 1 kPa) moves λ 0.85 by ~0.012 AFR, the same size as the
      0.5 % scale. A slope therefore cannot carry this question on this
      corpus; the k-free knot band can. `compare_channels` on PID 0x24 vs
      DID 0x1225 over the three post-flash captures: n_pairs 712 / 1,625 /
      3,159, verdicts unresolved / drifting / stable. That is a linear fit to
      a 16-knot table, so expect it to look poor; it is not the measure used
      here.
    - **Pinned** in `tests/test_af_baro_gain.py`:
      `test_pid_0x24_is_the_afr_word_over_7350_not_over_the_knot` (the
      fixture's 1,247 distinct raw values all on the 3675 lattice; 7387 and
      7360 below 30 %) and `test_the_knot_reads_lambda_1_005_on_pid_0x24`
      (`afr_scale` = 14.7; 17 knot pairs, PID λ median within 0.001 of
      7387/7350 and more than 0.003 from 1.0). **Not read directly:** the
      offset word right after a flash. Reading `mem:ECM_AF_LEARNED_OFFSET_B1`
      or DID 0x1249 in a post-flash capture would confirm the zero; it is
      already on the D03 key-on read.

- [x] **M01.18 (Question) Does the Fuel Comp fit keep purge-active samples?**
  `fuel_comp_samples` reconstructs the purge term for the load byte
  (`purge_moves_cell`). No gate was found that removes or corrects
  purge-active samples in the trim-derived error; the fit internals were not
  read end to end, so one may exist under another name. The ECM cuts the
  pulse 5–10 % while purging and any error in its estimate lands in STFT. If
  that estimate is off by a fifth, 1.5–3 % of trim in light-cruise cells is
  purge, and a fit would write it into a table that applies with purge off.
  - [x] Find out. If purge-active samples are kept, make purge state a stated
    stratifier of the fit or gate them out.
    *Done 2026-11-13: they were kept; now refused.* Read end to end:
    `fuel_comp_samples` uses purge only to place the load byte
    (`purge_area_lo/hi`, `purge_moves_cell` → `cell_ambiguous`), and
    `fuel_comp_fit.prepare_fit_samples` had no purge test, so a sample with
    purge paired and commanded on went straight into the fit. On the stored
    corpus fit (`~/canary-data/analysis-scripts/2026-11-08-n02/fit-corpus`,
    `samples-after`) 454 of the 564 usable samples (declared configuration,
    10 of 13 drives) were purge-on, 95 purge-unknown, and only 8 closed-loop
    plus 7 open-loop known purge-off. **Gated, not stratified:** while purging
    the ECM's vapor estimate error lands in STFT, follows canister loading
    (varies within and between drives, logged nowhere) and is scheduled by
    load and rpm, so neither a per-cell nor a per-drive term separates it on
    this corpus, and the table it would be written into also applies with
    purge off. `fuel_comp_fit.purge_state` reads `off` only for a purge byte
    paired within the separation whose flow area is 0 (byte 0 or 1); refusals
    `purge_active` / `purge_unknown` (not paired, not captured, or a purge gain
    of 0 that cannot show off) are tested **last**, so every other refusal
    counts as before and the required factor is still formed; `purge_state` is
    a prepared column; `FIT_VERSION` 1 → 2. The stratification survives as a
    description: `purge_strata` (n, drives, median remainder and required vs
    current, per route × purge state) in `fit.json` and `report.md`, never a
    fit input. Tests (`tests/test_fuel_comp_fit.py`):
    `test_only_samples_with_purge_flow_paired_and_zero_enter_the_fit`;
    `test_purge_biases_a_fit_that_keeps_it_and_not_one_that_refuses_it` (six
    drives, 75 % of samples purging with +3 % ± a ±1 % per-drive canister
    term: kept, the six cells fit +1.49..+2.53 % high over seeds 3-5; gated,
    −0.54..+0.40 %). **The stored fit, re-run** with the gate on the same
    samples (`tools.fuel_comp_fit --samples …/samples-after/samples.parquet`):
    usable 564 → 15 samples, 13 → 6 drives; cells proposed / insufficient /
    not covered 10 / 50 / 196 → 0 / 26 / 230 (DID route included: 14 / 53 /
    189 → 0 / 26 / 230). All ten previously proposed cells (rows 5-6, −4.3 to
    +1.5 %, eight "resolved") rested on purging samples. Verdict unchanged,
    "no improvement", now "(no cell passed the refusals in any fold)"; held-out
    RMS current 2.848 → 4.035 %, global 2.555 → 2.713 % (different samples,
    not comparable). Strata (closed loop, median remainder): purge on −0.65 %
    (n 454, 10 drives), off −0.83 % (n 8, 5 drives), unknown −1.51 %
    (n 105): the purge effect is not resolvable from 8 purge-off samples.
    This matches the 2026-11-08 analysis' own request (§5): part-throttle
    closed loop with purge commanded 0 on ≥ 2 drives before any proposal.

- [x] **M01.19 Documented approximations; state their limits where they are
  used.**
  - One λ transport delay, 0.10 s (`lambda_delivery.yaml`), fitted on
    enrichment. Physically the delay is about 0.12 s at full throttle, 0.16 s
    at cruise and 0.35–0.45 s at idle. Fine for steady 2 s windows; it would
    bias a low-rpm tip-in comparison. Refuse or flag transient windows below
    a stated rpm.
  - `manifold_plant.yaml` says manifold volume is identifiable from a MAP
    step through τ = 120 V / (VE·Vd·rpm). That τ is the isothermal
    mass-filling constant; `engine_dynamics.integrate` implements the
    adiabatic law (correctly), where pressure responds at τ/γ. Measured in
    the model: τ 0.0694 s, 63 % rise at 0.0499 s. Read with the yaml's
    formula, a step would give a volume 1.4× too small. No MAP sensor exists
    yet; correct the text before the boosted build adds one.
  - `hold_on_grid` zero-order-holds MAF sampled at 4–15 Hz, a lag of
    33–125 ms against a manifold τ of 27 ms at 5,500 rpm. Cylinder-flow
    transients from this model are dominated by sampling.
  - The fuel plant uses IAT as charge temperature and gives idle manifold
    pressure of 22–26 kPa where 28–35 is typical at this altitude: 0.6–1.6 %
    of flow. Idle cells carry about ±1.5 % model uncertainty from this term.
  - `torque_plant`'s 0–15 kPa exhaust back-pressure bracket is probably low
    at full throttle (about 2 % of torque).

  *Done 2026-11-13, each limit where it is used:*
  - [x] λ delay: `RegimeDelay.transient_min_rpm` (`lambda_delivery.py`),
    required on a frozen delay, refused on a `not_estimated` one;
    `lambda_delivery.yaml` sets `transient_min_rpm: 2500` on the enrichment
    RAM-target delay, from the rpm of the 161 reads that chose it (re-measured:
    p5 2,100, p10 2,600, median 3,275; MAF p10 54 g/s). The one place that
    compares transient windows under the single delay is
    `plant_validation.replay_report`'s `transient` block (B06's delivery rows
    are steady-target only; `fuel_comp_samples`' open loop uses the 0–0.5 s
    bracket, which covers idle's 0.35–0.45 s): it now scores only transients
    at or above the limit and reports `min_rpm` and `below_min_rpm`
    (`B06Rules.transient_min_rpm`). On the committed 2026-09-23T142926 slice:
    859 transients → 573 scored, 286 below (median error 4.06 → 4.35 %, |p90|
    44.0 → 37.6 %; below the limit alone |p90| 53.5 %). Tests:
    `test_a_frozen_delay_names_its_drives_and_sits_inside_its_bracket`
    (missing limit refused; `load_b06` refuses `delay_not_frozen` without it), `test_the_real_case_is_pending_because_the_plant_failed_its_bounds`
    (counts split at the limit).
  - [x] Manifold τ: verified in `engine_dynamics.integrate` (2,500 rpm, 4.0 L,
    VE 0.7, 3.954 L, rk4 at the contract's 1.28 ms and at 10 µs): τ 0.0694 s,
    pressure 63 % at 0.04955 s = τ/γ exactly (adiabatic p obeys a first-order
    law at γ/τ), air mass 63 % at 0.0694 s; isothermal pressure at τ. The
    item's 0.0499 s reads 0.7 % late: normalizing by the end of a 6τ run
    (0.25 % unsettled) moves the crossing. New
    `ManifoldParameters.pressure_tau_s` and `volume_from_pressure_tau` (γ·τ_MAP
    adiabatic, τ_MAP isothermal; the pair is the bracket); `manifold_plant.yaml`
    `manifold_volume` basis and evidence rewritten to say so. Test:
    `test_manifold_pressure_responds_at_tau_over_gamma_and_a_map_step_volume_uses_it`
    (the τ formula read on the adiabatic step gives 4.0/1.4).
  - [x] ZOH: `engine_dynamics.REPLAY_LIMITATIONS` on every `ManifoldReplay`
    (`limitations`), `hold_gap_on_grid` gives the MAF read gap each solver step
    is held across (`maf_hold_gap_s`), and `resolved_period_s` is now the longer
    of one engine cycle (`cycle_period_s`) and that gap. The item's 27 ms is not
    reproduced: at the working 4.0 L / VE 0.7, τ at 5,500 rpm is 31.5 ms and
    the pressure constant τ/γ 22.5 ms (103 ms at 1,200 rpm); the text states
    those. Tests: `test_the_held_boundary_states_the_read_gap_it_spans`,
    `test_replay_refuses_outside_its_envelope_and_never_clips_above_ambient`
    (0.25 s reads resolve 0.25 s, not the 60 ms cycle).
  - [x] IAT / idle MAP: one sidecar, `data/nissan-xterra-2008/plant_limitations.yaml`,
    keyed by `plant_version` (the plant files stay at HEAD bytes: fuel-mv-2's
    sha256 189276b8… is pinned by the fuel-comp restore prediction of
    record). `load_fuel_plant` attaches them as `FuelPlantProfile.limitations`
    and refuses `limitations_undeclared` when the sidecar is absent or names
    no entry for a version `plant_files` returns; a plant file that declares
    `limitations` itself is refused. `fuel_plant_eval.evaluate` writes them
    into its result (`limitations`). Each version's own idle MAP: fuel-mv-1/-2 17.5 kPa →
    idle flow 1.3–2.2 % high against 28–35 kPa; fuel-mv-3 21.8 kPa (22.2 at
    exhaust 1.1 × baro) → 0.7–1.6 % (rail 350 kPa, baro 81). IAT-as-charge:
    a charge 20–40 K above IAT (not measured) is 7–13 % on MAP. The item's
    "22–26 kPa" upper end was not reproduced. `manifold_pressure_speed_density`
    docstring names it.
    Tests: `test_every_plant_version_states_its_limits_and_a_missing_one_is_refused`,
    `test_the_held_out_slice_is_scored_against_the_predeclared_bounds`.
  - [x] Back pressure (in-file: nothing pins `torque_plant_tq0.yaml`'s
    bytes): `TorquePlantProfile.limitations` (required) carried on
    every `TorqueResult`; `torque_plant_tq0.yaml` states it: Vd/4π = 0.315 Nm
    per kPa, a stock exhaust's 20–40 kPa at full flow (literature, not
    measured) is 1.6–7.9 Nm beyond the 15 kPa top, 0.5–2.6 % of ~300 Nm at
    80 kPa. Tests: `test_the_registry_follows_e07_3s_rules` (missing refused)
    and `test_a_hand_computed_case_is_reproduced` (`r.limitations`).

## Part E — Vehicle facts in shared code

- [~] **M01.20 (Vehicle fact) `VehicleParameters` defaults describe a
  truck.** `src/config/vehicle.py`: `mass_kg = 1900.0`,
  `displacement_l = 4.0`, `volumetric_efficiency = 0.85`,
  `drivetrain_loss_fraction = 0.15`, `thermal_efficiency = 0.30`. A vehicle
  whose profile omits them computes power, VE and speed-density fuel as a
  4.0 L, 1,900 kg truck and says nothing.
  - [x] `None` defaults for mass and displacement and a named refusal in the
    channels that need them ("displacement not set for this vehicle"), as the
    dyno already does for mass without `mass_evidence`. Sweep the readers.
    *Done 2026-11-13:* both are `float | None = Field(default=None, gt=0)`;
    the refusal texts are `DISPLACEMENT_NOT_SET` / `MASS_NOT_SET`
    (`src.config`). Sweep (`displacement_l`, `mass_kg`, `.parameters.` over
    `src/`, `scripts/`, `tools/`, the dashboard and the MCP): the only
    `VehicleParameters.displacement_l` readers are in `src/signals/derived.py`
    (speed-density air: fuel rate, economy, trip fuel/CO2 and the power cap
    without a MAF or fuel-rate PID; the 100 %-VE fill of `VE_PERCENT`,
    `VE_MANIFOLD_PERCENT`, `VE_AMBIENT_PERCENT`). All now go through one
    `_displacement_l`, which returns `None` (the channel is absent, as for a
    missing input, per channel, never a raise) and logs
    "`<channel>` refused: displacement not set for this vehicle" once per
    channel per process. `fuel_plant.yaml`, `engine_dynamics`,
    `torque_plant` and the simulator carry their own displacement and do not
    read the profile's. The only `mass_kg` reader is `dyno_workbench`: unset,
    the `mass` prerequisite is `missing` ("mass not set for this vehicle"),
    blocking power, before the existing no-`mass_evidence` row. Scripts,
    tools and the MCP read neither. The dashboard needs no change:
    `parameterText(null)` shows "—", an empty field saves `null`, and
    `DynoView`'s `finiteMass(null)` is `null`. The Pi overlay merges
    parameter by parameter, and a pre-change row loads: a tracked-profile row
    holds only what the machine changed, and a machine-only row holds every
    parameter with the old defaults as numbers, which are kept (nothing can
    tell an old default from a real 4.0 L). Tests:
    `test_ve_channels_refuse_by_name_without_displacement`,
    `test_speed_density_refuses_without_displacement` (absent channels, one
    named log line; 3.954 vs 4.0 fuel ratio exactly 0.9885),
    `test_a_mass_without_evidence_blocks_power_rather_than_using_the_default`,
    `test_an_overlay_written_before_mass_and_displacement_lost_their_defaults_loads`.
    Test reader of `mass_kg` as a number:
    `tests/test_dyno.py::test_xterra_profile_builds_a_driveline_with_estimated_inertia`
    (asserts it is set before adding the payload).
    `volumetric_efficiency`, `drivetrain_loss_fraction` and
    `thermal_efficiency` keep their defaults: they are assumptions of the
    estimates that use them (speed-density air, fuel-energy power, the dyno's
    crank estimate), not measurements of a vehicle; the docstring says so.
  - [x] `profiles.yaml` has `displacement_l: 4.0` for both Xterras. The
    VQ40DE is 3,954 cc (95.5 × 92.0 mm × 6), which `fuel_plant.yaml` and the
    vehicle skill use. VE channels read 1.15 % low. Set 3.954.
    *Done 2026-11-13:* both profiles (and `canary.example.yaml`,
    `canary.sim.example.yaml`) say 3.954;
    `test_both_xterra_profiles_state_the_vq40de_displacement` computes it
    from bore and stroke. `config_golden.json` regenerated (its `imports`
    section kept at HEAD's); `feature_pipeline_golden.json` regenerated, and
    only `VE_PERCENT`, `VE_AMBIENT_PERCENT`, `deviation:ve_vs_rpm_load` and
    their rolling features move (and the `fallback_decisions` sums that
    include them). Feature-frame cache: no bump; its key already hashes the
    vehicle parameters. Trip-summary sidecar: no bump; the Xterra has MAF and
    no MAP, so its fuel never takes speed-density air.
    - Model impact, deployed IF + sequence + fused (laptop
      `models/nissan-xterra-2008`), scored with 3.954 vs 4.0 on the same
      frames: per sample VE_PERCENT and VE_AMBIENT_PERCENT are ×1.011634
      (4.0/3.954) on every row; **0 verdict flips** in any detector.
      2026-10-10T153117 (1,850 rows, 1,462 with VE): max |Δscore| IF 0.0,
      sequence 0.0019. 2026-09-20T152758 (8,570 rows, 4,706 with VE): IF
      0.0041, sequence 0.0011. 2026-11-11T173212: no VE rows, Δ 0. Max IF
      move 0.004 against per-mode IF thresholds of 0.026–0.105. The deployed IF and
      LSTM manifests consume `VE_PERCENT` (LSTM also `VE_AMBIENT_PERCENT`),
      and the laptop `behavior_models.yaml` has a `ve_vs_rpm_load` surface
      fitted on the 4.0 L numbers, so its deviation now carries a +1.16 %
      VE offset: refit/retrain owed for exactness, not urgent.
  - [x] Refit `ve_vs_rpm_load` (data/nissan-xterra-2008/behavior_models.yaml)
    on 3.954 L. *Done 2026-12-10 (`f86f8aa0`); evidence below. Reaches the Pi
    by model upload, not by pull.*
  - [ ] Retrain the IF/LSTM that consume VE on 3.954 L. 0 verdict flips
    measured, so do it at the next scheduled retrain, together with M01.6's
    (M01.6's snap-to-zero question is open with the operator; one retrain
    covers both).
    - **How.** `scripts/refit_behavior_models.py --recipe ve_vs_rpm_load
      --config canary.pi.example.yaml` (the config the v3 fit used), `--all`,
      over the training-eligible sessions of the same calibration,
      ZS44A-20260920. That is `preprocessing.loader.discover_sessions` on
      `~/canary-data/sessions/nissan-xterra-2008` filtered by
      `resolve_session_revision`: 32 sessions, 2026-09-21T142126 to
      2026-10-04T215234, 21 of which yielded fitted rows. No captures were
      passed in. The v3 fit had seven `_capture-*` pieces, and 13 of its
      sessions have since been moved to `_archive/`: 09-21T234903 and
      T235645, 09-22T154716–T163209 (8), 09-23T032755, T165316 and
      T174610.
    - **Displacement isolated.** The same command was run twice, once with a
      scratch `profiles.yaml` at `displacement_l: 4.0` and once with the
      tracked 3.954. Samples are identical (n = 5,921 in each cell, same
      counts per cell, same bin edges), and every one of the 46 populated cell
      means moves by exactly ×1.011634 = 4.0/3.954 (min = median = max).
    - **Held-out**, the newest two drives (2026-10-04T190056 +194342 and
      T202737 +204120 +204542; 1,686 evaluated rows, coverage 92.9 %), 4.0 →
      3.954 L:
      - MAE 3.4386 → 3.4786 VE points (×1.01163, the scale itself);
      - bias +1.537 → +1.555;
      - p50 1.093 → 1.106 and p90 10.42 → 10.54;
      - r² 0.8850 → 0.8850 and skill vs baseline 0.6272 → 0.6272;
      - per-drive MAE 4.361 / 0.974 → 4.411 / 0.986.

      So the refit fixes the units and leaves the fit's quality unchanged.
      The verdict stays `failed` (diagnostic-only), as v3 was: MAE 3.48 and
      warning half-width 7.02 against a meaningful deviation of 3.0, and
      synthetic detection 0.35 against a required 0.8.
    - **Against the tracked v3** (4.0 L, fitted 2026-09-24, n = 4,842,
      captures included): the cell means move by a median of ×1.0053 (range
      0.872–1.345), mostly the corpus change rather than the displacement.
      v3's held-out drives were 09-22T154716 and 09-22T233855 (MAE 3.168), so
      the two MAE figures do not compare. `version` goes 3 → 4. Only the
      `ve_vs_rpm_load` block of the tracked file was replaced; the refit
      run's other carried-over entries, which it re-stamped "loses trust"
      for stale decoder identities, were not taken.
    - **Downstream.** `tests/fixtures/feature_pipeline_golden.json` was
      regenerated. Only `deviation:ve_vs_rpm_load` and its `__mean`, `__std`
      and `__roc` columns moved (`__roc` coverage 0.0310 → 0.0286), plus the
      `behavior_models` sha256 and the `fallback_decisions` sums and masks
      that include them. The laptop's deployed IF and LSTM manifests
      (`models/nissan-xterra-2008`) consume no `deviation:` feature, so
      nothing they score moves.
    - **Shipping.** The tracked file ships with the commit, but the Pi's
      daemon reads `/data/canary/models/nissan-xterra-2008/behavior_models.yaml`
      (S03 `state_dir`; `src/config/daemon.py`), not `data/`. The refit
      reaches the Pi only by `canaryctl models upload` or `scp`, and hot-reloads
      there once it lands.

## What is not modeled

Say so wherever these outputs are quoted:

- No wall-wetting or fuel-film dynamics and no transient fuel compensation.
  The paired simulation solves steady fixed points; "the sim predicts λ after
  a ROM edit" is a steady-state statement.
- No manifold pressure sensor: every manifold pressure is inferred from MAF,
  rpm and an identified VE.
- No exhaust back-pressure dynamics and no cam-phasing term in VE.
- `sim_design`'s claim that λ deltas are independent of battery voltage holds
  only while the plant subtracts the same injector dead time the ECM adds.
  After an injector change it will not: 0.05 ms on a 2.1 ms idle pulse is
  3 %.

## Checked and correct

- **Manifold** (`engine_dynamics`): mass and adiabatic energy balance,
  `p = mRT/V`; steady 37.106 kPa at 25 g/s, 2,500 rpm, VE 0.7, 4 L matches
  the hand value; RK4 order 4.03–4.08; `charge_fraction`; R = 287.05.
- **Fuel plant**: events per second and air per event; injector ΔP and
  √ flow factor; `predict` (λ independent of `fuel_stoich_afr`).
- **ECU mirror** (`injector_pulse`): additive trims; dead time 0.47 ms at
  14.0 V with 0.090 ms/V; the linearized pressure factor 239/256 = 0.934
  against √(350/400) = 0.9354.
- **λ chain**: φ ↔ λ handling for PID 0x44; residual sign (positive = lean);
  the barometric word's scale and offset; the gain about stoich; the refusal
  without fresh baro.
- **Fuel Comp**: the required-factor arithmetic, consistent with additive
  trims; `fuel_comp_droop`'s √(P/P_ref) with its stated limitation.
- **Torque plant**: indicated torque, Vd/4π, pumping work, the friction form.
- **Rust twin core against Python**: `lookup_2d`, `lookup_shift12_q16`,
  `interpolate_q16`, `x_from_bfs`, `LoadCurves.reconstruct`: zero differences
  in about 160,000 fuzz cases (on the existing build, not a rebuild).
- **Dyno**: `F = m·f + (m_eff − m)·a + F_rl(v)` and the coast-down form;
  wind cancellation in the two-direction pair; the inertia convention and the
  two-gear fit; rolling radius = circumference / 2π for both kinematics and
  force; matched smoothing kernels; per-bin mean of F·v, not a ratio of
  averages.
- **Derived**: ideal-gas fill and speed-density; air mass per cycle;
  boost and vacuum channels refuse without measured baro (no sea-level
  default anywhere reviewed); the trapezoid integrator and its gap cap; unit
  constants.
- **Tires**: Δdepth = ΔC / 2π and its error propagation; 1 mm of tread =
  0.2455 % of 2.559 m.
- **IMU**: the rotation (up = mean quiescent specific force, principal-axis
  yaw, sign from the speed derivative); LSM6DSOX rate and scale codes.
- **`sim_design.build_grid_design`** refuses unstated baro, IAT, battery,
  rail pressure and load basis.

The skills' arithmetic was checked in [L01](L01-skill-updates.md); the three
physics statements wrong there are L01 items (trim composition, the injector
rescale, the WOT VE range).

## Not reviewed

Spark and knock physics (not at all); `ecu_state_models.py` (ignition chain);
`plant_validation.py`, `twin_runner.py`, `rom_levers.py`, `tools/rom_sim.py`,
`sim_cells` / `sim_montecarlo` / `sim_report` internals; `air_charge_twin.py`;
`fuel_comp_fit.py` internals; `dyno_inputs.py` past its speed check,
`dyno_workbench`, `dyno_pulls`; the committee evaluator; segmenter
thresholds; `plausibility/limits.py` logic; dashboard unit conversions.
Firmware constants were taken as stated in tracked documents; no disassembly
was consulted.

## Order

1. M01.1 (a three-line fix with a known answer).
2. M01.3(a), then M01.2, M01.3(b) and M01.4 as one change to the trip path
   with one sidecar version bump, then M01.5 to check the result against a
   tank.
3. M01.7 and M01.8 before any more road-load or inertia fitting.
4. M01.14's refusal and M01.19's manifold text before the supercharger build.
5. M01.13 after its measurement. The rest as the code is next touched.
