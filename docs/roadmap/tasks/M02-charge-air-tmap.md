# M02 — Charge air (TMAP): a pressure scale and charts

Operator, 2026-12-27: "make a best effort to create a scale for the TMAP data, but make it
configurable so we can calibrate it later … data charts in the dashboard to show TMAP". The
supercharger's makers want to see the data and the true scale is pending with them.

The numbers are settled in `data/nissan-xterra-2008/charge_air_sensor.yaml`: **Bosch's own curve for
this exact part** (0.40 V at 10 kPa, 4.65 V at 300 kPa), found 2026-12-27 after the first draft guessed at a
sister part's. Don't re-derive them. Sessions store raw port volts, ratio and ohms. **The scale is applied when
data is read, never stored**, so a later calibration re-scales every past recording.

A scale not checked under boost must not reach fuel or engine-model verdicts. `fuel_system.yaml`
(`manifold_pressure: source: recorded`), the engine sim contract (`manifold_pressure_scale:
requires_measurement`) and the delivery residual stay as they are: no `sensor:MANIFOLD_PRESSURE`
channel is written, and nothing in `src/analysis` outside this feature reads the scale.

## The contract both halves build to

`GET /control/charge-air/scale` →

```json
{"scale": {"slope_kpa_per_v": 68.235, "offset_kpa": -17.294, "status": "manufacturer",
           "slope_range_kpa_per_v": null, "temperature_status": "provisional", "source": "profile",
           "device": "…", "evidence": "…", "updated_at": null, "note": null,
           "calibration_points": [{"at": "…", "ratio": 0.2868, "kpa": 81, "reference": "PID 0x33"}]},
 "profile_scale": {"slope_kpa_per_v": 68.235, "offset_kpa": -17.294, "status": "manufacturer"}}
```

`status` is `provisional` (a guess), `manufacturer` (the maker's curve for this exact part, not checked under
boost) or `calibrated` (checked against a reference under boost). `temperature_status` is the same for the NTC
table, which is the sensor family's; a pressure override leaves it alone.

`source` is `profile` (the tracked file) or `override`. `PUT` the same path with
`{"slope_kpa_per_v", "offset_kpa", "status", "note"}`, or `{"points": [{"volts", "kpa"}, …], "status",
"note"}` (two or more points at different volts: a least-squares line), stores an override under the
daemon's state directory. `DELETE` goes back to the profile's. Both answer with the `GET` body. A
profile with no `charge_air_sensor.yaml` answers 404 with a reason that says so.

`GET /control/analysis/charge-air?session=<name>&session=<name>&min_throttle=50` →

```json
{"scale": {"…": "as above"},
 "sessions": [{"session": "…", "revision": "ZS44A-20261226-4", "started_at": "…",
   "available": true, "unavailable_reason": null,
   "baro_kpa": 81.0,
   "points": [{"t_s": 512.4, "rpm": 4387.5, "volts": 1.943, "ratio": 0.3886, "ohms": 2050,
               "map_kpa": 114.5, "boost_kpa": 33.5, "pressure_ratio": 1.414,
               "charge_temp_c": 25.1, "inlet_temp_c": 0.0, "maf_g_s": 162.3,
               "throttle_pct": 66.3, "timing_deg": 13.0, "steady": true}],
   "pulls": [{"start_s": 508.0, "duration_s": 7.4, "peak_rpm": 5100, "peak_boost_kpa": 34.8}],
   "counts": {"rows": 0, "kept": 0, "below_throttle": 0, "no_throttle": 0, "engine_off": 0, "no_baro": 0}}]}
```

- Points sit on the port's own instants. Polled channels join on `metadata_json.acquired_at`
  (`read_channels(…, acquired_time=True)`), nearest within a bounded age per channel; a miss is null,
  never a held value. Thin to at most ~10 points a second.
- `min_throttle` filters `points` (default 50, changed from 60 on 2026-12-27: the ECM held 53-65 % at full
  pedal on the limited tunes, so 60 lost half the pulls; 0 keeps all). `pulls` are stretches at or above it
  lasting 1.5 s or more, and points inside 2 s either side of a pull are kept so a trace has its
  lead-in and lift.
- `steady`: volts within 4 % and rpm within 8 % of both neighbours 0.5 s away (rpm was 4 %, which threw out
  most of a fast pull).
- Before `valid_from`, without the port channels, or without baro: `available: false` and a reason
  that says which. An empty result says which kind of empty it is.
- Reads whole sessions, so it goes through the same bounded, single-flight, deferred-while-capturing
  path as the other workbench reads.

## Items

- [x] **M02.1 Profile data and its loader.** A strict schema for `charge_air_sensor.yaml` (found by
  `src.vehicle.platforms.vehicle_data_file`, loaded with `load_yaml`); converters volts/ratio → kPa and
  ohms → °C as pure functions, null outside the table, the 0.25–4.8 V diagnostic window refused. *Accept:*
  known answers pinned: ratio 0.2835 → 79.43 kPa, 0.2893 → 81.41 kPa, 3,143 ohm → 14.5 °C.
  Done 2026-12-27: `src/vehicle/charge_air.py`. `tests/test_charge_air.py`:
  `test_known_answers_of_the_profile_scale` (79.43 / 81.41 kPa, 14.5 °C), the window and table-end
  tests, `test_the_schema_is_strict`, `test_the_loader_finds_the_profile_file_and_says_when_there_is_none`,
  `test_only_the_charge_air_feature_reads_the_scale` (pins who imports the scale).
- [x] **M02.2 The override.** Stored like the other control ledgers under the state directory
  (`tests/test_state_dir.py` picks its side), with `updated_at` and `note`; `GET`/`PUT`/`DELETE` as above;
  refuse a slope outside 20–150 kPa/V, points that share one voltage, and a non-finite number. *Accept:*
  a PUT changes what the analysis endpoint returns for an old session, DELETE restores it, a restart keeps it.
  Done 2026-12-27: `daemon.charge_air_override` (`control/charge_air_scale.yaml`, per vehicle).
  `test_the_routes_put_rescale_persist_and_delete` (a PUT moves an old session's peak boost by
  exactly the offset change, a new app keeps it, DELETE restores the `GET` body),
  `test_the_override_refuses`, `test_the_put_route_refuses_and_stores_nothing`,
  `test_an_unreadable_override_is_refused_and_delete_removes_it`; `tests/test_state_dir.py` green.
  `status` takes `manufacturer` too, and the scale object carries `temperature_status` (the NTC
  table's, unchanged by a pressure override). `slope_range_kpa_per_v` is served `null` when the
  profile states none; with a range, an override keeps it only while `provisional` with a slope
  inside it.
- [x] **M02.3 The analysis endpoint.** As the contract. *Accept:* checked on
  `_capture-tuning-2026-12-27T151142`: median boost at 60 %+ throttle between 4,200 and 4,800 rpm is
  4.0–5.0 psi (27.5–34.5 kPa), and a pre-`valid_from` session is refused by name.
  Done 2026-12-27: `src/analysis/charge_air.py`, workbench job `charge_air`. On
  `_capture-tuning-2026-12-27T151142` (laptop copy): median boost at 60 %+ throttle between 4,200
  and 4,800 rpm 30.6 kPa (4.44 psi, 62 points; 32.7 kPa over the 26 steady ones), 4 pulls peaking
  30.0-35.1 kPa, 327 points kept of 13,959, 258 with no throttle reading within 0.5 s, 0 without
  baro; 4 s to read. `_capture-tuning-2026-11-12T034249` is refused: "recorded before
  2026-12-26T01:28:10Z, when the charge-air port was miswired". Sessions of 2026-12-26 that never
  polled barometric pressure are refused saying so. `counts`: `rows` = `kept` + `below_throttle` +
  `no_throttle` + `engine_off` (a floored pedal with the engine off, left out unless `min_throttle` is
  0); `no_baro` counts kept points with no boost.
- [x] **M02.4 MCP tool and docs.** One read tool for the analysis and one for the scale (read), the write
  through the existing write-tool pattern; `docs/mcp-server.md`, `docs/headless-api.md`.
  Done 2026-12-27: `get_charge_air` (points only with `include_points`), `get_charge_air_scale`,
  `set_charge_air_scale`, `revert_charge_air_scale`; `test_the_mcp_tools_read_write_and_audit`,
  `tests/test_mcp_tool_snapshot.py`; both docs.
- [x] **M02.5 Charge air tab** under Engine Tuning ▸ Analysis, beside Delivery, Trims and Timing, using
  the same session chooser and chart parts. Three charts:
  1. **Boost by engine speed** (the headline): x rpm, switchable to airflow (MAF g/s; with pressure ratio
     that is the layout of a blower map); y switchable between boost above ambient (psi,
     default), pressure ratio, absolute kPa and raw sensor volts. Only points at or above the throttle limit;
     the 2 s either side of a pull are for chart 3. One color per session; steady points
     solid, others faint.
     Over the points, a typical line per session (on by default, can be hidden): 500 rpm bands (25 g/s in the
     airflow view), steady points only, the median of each pull first and then the median across pulls, so a
     long pull counts once. A band needs 3 steady points; one pull only is drawn hollow. Never pooled across
     sessions, and off below 50 % throttle, where boost follows the pedal. The band's low, high and counts are
     in the tooltip.
  2. **Charge temperature by airflow**: x MAF g/s; y charge temperature (°F), switchable to rise over
     the inlet air.
  3. **One pull over time**: x seconds from the pull's start; stacked panels sharing that axis for rpm,
     boost, charge temperature and timing; a picker lists the pulls.
  Done 2026-12-27: `src/dashboard/static` `panels/tuning/ChargeAirView.tsx` and `ChargeAirCharts.tsx`,
  `lib/chargeAirTypical.ts`. `ChargeAirView.test.tsx`: three charts with axis titles and notices inside
  each image; `plots boost against airflow on request, leaving out and counting points without it`;
  `draws a typical line per drive, hidden on request, hollow where one pull fed it`;
  `draws no typical line below 50 % throttle, and says why`, `keeps lift-off points out of the boost chart, and says how many`. `chargeAirTypical.test.ts`: median of pull
  medians, three-point minimum, gap, unsteady/null/outside-pull left out, one session at a time. Tab:
  `AnalysisPage.test.tsx` `opens the Charge air tab beside the other analyses`. Rendered in Chromium at
  1280 and 412 px with every request answered in the browser (no sideways scroll, no page errors), also
  with the backend's `charge_air()` output for `_capture-tuning-2026-12-27T151142`. Not run against a
  live daemon; `pnpm e2e` not run.
- [x] **M02.6 Say the scale is provisional, and let it be changed.** A plain notice on the tab while
  `status` is `provisional`, with the ± the slope range puts on the shown boost; a small form (slope and
  offset, or measured points) that saves and reverts; a CSV download of the points shown that always carries
  raw volts, ratio and ohms beside the scaled values, so the makers can apply their own curve.
  Done 2026-12-27: `ChargeAirScale.tsx`, `lib/chargeAir.ts`, all three statuses, temperature notice from
  `temperature_status`. `chargeAir.test.ts` `the scale notices`, `chargeAirCsv`, `the scale form`;
  `ChargeAirView.test.tsx`: warns when provisional (with the plus/minus), quiet note for the maker's
  curve, none once calibrated, save and re-run, client and server refusals, measured points, revert after
  a confirmation, discarding an unreadable saved scale, CSV download. CSV carries measured volts, ratio,
  volts at a 5 V supply and ohms beside the scaled values, with both status words.
  *Reviewed on four real drives, 2026-12-27* (`-1` to `-4`): default throttle limit 60 → 50 %; the scatter charts
  leave out the lead-in, the lift and engine-off readings; the scale frames the steady points and says how many
  faint ones fall outside. Typical boost 3.4–3.6 psi at 2,250 rpm, 4.5–4.7 at 3,750, 4.3–4.5 at 4,250 and
  4.5–4.8 at 4,750. The dip at 4,250 sits where the ECM's limit holds the throttle at 53–65 %, so
  `ZS44A-20261227-2` or later, which removes the limit, should fill it in.
- [ ] **M02.7 Check it under boost (truck, operator).** A reference gauge under boost, or engine-off reads
  about 10 kPa lower. Then `status: calibrated`, and P2, `fuel_system.yaml` and
  the sim contract can be revisited.
