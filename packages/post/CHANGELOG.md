<!--
SPDX-FileCopyrightText: Johannes Schuhmacher

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Changelog

## Unreleased

- New command `oeds-post forecast gas-warning`: weekly early warning for critically
  low gas storage in DE and EU, projection for AT, FR, IT and NL. Runs after a GIE
  run and writes `radar.gas_warning` and `radar.gas_projection`.

- New command `oeds-post refresh radar gas`: refreshes the materialized views of
  the Energy Radar (`packages/radar`) after a GIE run. `oeds-post refresh radar
  power` does the same after the daily `revision_sweep_daily` job of `entsoe_files`.

- Day-ahead price forecast: `--swiss-update` also uses the model without EXAA,
  fitted with the Swiss price: as the whole hourly level when the EXAA prices of
  the target day are missing (backtest on 728 days: daily RMSE 18.79 -> 16.91
  EUR/MWh against the fit without the Swiss price), and with weight 0.3
  (`no_exaa_stale_weight`) on days with stale EXAA (177 days: 15.04 -> 14.45).
  The new option `--prepare-swiss` makes the fit ahead of the Swiss price; add
  `oeds-post forecast day-ahead-price --prepare-swiss` to the `post_run_scripts`
  of the job `energy_arena`, otherwise nothing changes. Model version 0.14.0.

- `oeds-post forecast day-ahead-price` runs its numerical libraries with one
  thread unless `OMP_NUM_THREADS` or `OPENBLAS_NUM_THREADS` are set. On a
  virtual machine with a fully loaded host, threads wait for each other: the
  Swiss model alone took 73 s with 8 threads and 4 s with one. The forecast does
  not change. The model without EXAA fits its time blocks in parallel processes.

- Day-ahead price forecast: without EXAA prices of the target day the hourly
  level comes from a new model (`no_exaa.py`) with its own wind and solar
  forecast from ECMWF IFS, and the quantiles from its own past errors. Backtest
  on 104 days (October 2025 to November 2026): daily RMSE 34.5 -> 23.2 EUR/MWh.
  If it fails, the forecast is LEAR without EXAA inputs as before. Forecasts
  with EXAA do not change. Model version 0.13.0.

- `oeds-post submit energy-arena` submits the forecast without EXAA when the
  EXAA prices are still missing in the last 45 minutes before the deadline;
  before, the day was left out. A later submission with EXAA replaces it. The
  submitted run is noted in `price_forecast.forecast_runs.message`.
- New command `oeds-post report energy-arena`: mails the submissions of the last
  seven target days (submitted, without EXAA, none recorded).

- Day-ahead price forecast: on days with stale EXAA, `--swiss-update` leaves the
  forecast unchanged when the daily mean of the Swiss price is more than
  `swiss_stale_max_gap` = 30 EUR/MWh above the EXAA. Backtest on 158 stale days
  (December 2023 to August 2026): daily RMSE of the hourly level -0.11 EUR/MWh
  per stale day, p 0.04; in the hindcast of September to December 2026 -1.47 on
  33 stale days. Model version 0.12.1.

- Day-ahead price forecast: the hourly level before the EXAA mix is the mean
  of LEAR and two further base models (`extra_models`): ChakraTS-OS-10M with
  load, calendar and EXAA as known covariates, and a BOA of ten networks with
  a linear skip connection that learns online (state in
  `price_forecast.model_state`). A model that fails or exceeds
  `extra_models_budget_s` is left out. Backtest on 546 days (December 2023 to
  November 2026): daily RMSE of the hourly level 11.38 -> 11.15 EUR/MWh, on
  days with stale EXAA 15.61 -> 15.04. New dependencies of the
  `price-forecast` extra: torch (CPU build) and yhatmodels. Model version
  0.12.0.

- Day-ahead price forecast: `--swiss-update` recomputes the quantiles, with
  CH - EXAA of the hour and of the day as further inputs of the boosted
  quantiles, instead of only moving the earlier quantiles. Backtest on 165 days
  (January to November 2026): mean pinball loss of the 5 Arena quantiles
  3.094 -> 3.029, better on 62 % of the days. Model version 0.11.0.

- Day-ahead price forecast: the quarter-hour shape within each hour is 0.8 times
  LEAR's shape plus 0.2 times the shape from a gradient-boosting model of the
  SDAC shape (`shape_model_weight`, `shape_model_days` = 364; inputs EXAA shape,
  level, ramp and curvature, SDAC shape of the day before and a week before,
  calendar). The hourly level is unchanged. Backtest on every second day from
  January to November 2026 (165 days): RMSE of the shape 8.20 -> 7.97 EUR/MWh,
  better on 77 % of the days; total RMSE on days with fresh EXAA 14.88 -> 14.82.
  Model version 0.11.0.

- Day-ahead price forecast: `--swiss-update` now also runs on days with fresh
  EXAA, with a model trained on the fresh days, but only when the daily means
  of CH and EXAA are at most `swiss_fresh_max_gap` = 30 EUR/MWh apart. The
  settings are renamed to `swiss_weight` and `swiss_train_days`, the model
  function to `swiss_level`. Backtest on 220 fresh days (March 2025 - November
  2026): daily RMSE of the hourly level 9.60 -> 9.40 EUR/MWh; quarter-hours
  since October 2025 12.78 -> 12.63. Model version 0.10.0.

- Day-ahead price forecast: on days with stale EXAA (Sundays, Mondays, days
  after EXAA holidays) `--swiss-update` moves the hourly level of the latest
  forecast half of the way towards a gradient-boosting model of SDAC - CH on
  the Swiss day-ahead price of the target day (`swiss_weight`, 728
  training days), and `--submit` submits it to the Energy Arena. The Swiss
  price is published shortly before 11:00 UTC, so the new `entsoe_api` job
  `energy_arena_swiss` loads it once a minute from 10:52 to 10:58 UTC.
  Backtest on 180 Sundays and Mondays (March 2025 - November 2026): daily RMSE
  of the hourly level 16.62 -> 15.37 EUR/MWh; quarter-hours since October
  2025 19.18 -> 18.17. Model version 0.9.0.

- Day-ahead price forecast: the quantiles are the mean of the residual
  quantiles and quantiles from gradient boosting on SDAC - EXAA (one
  scikit-learn model per quantile, quantile loss, trained on the last 364
  days; inputs EXAA, load forecast, SDAC - EXAA of the days before, calendar).
  `boosted_quantile_weight` = 0.5, 0 turns them off. Backtest every second day
  from 1 Oct 2025 to 25 Nov 2026 (211 days): mean pinball loss of the five
  Arena quantiles 3.288 -> 3.153, better on 79 % of the days. The point
  forecast is unchanged. Model version 0.8.0.

- Day-ahead price forecast: on days with fresh EXAA the hourly level takes
  0.7 instead of 0.5 EXAA (`exaa_weight`; with `exaa_hourly` it weights the
  hourly level only). Backtest since 1 Oct 2025 (211 days): daily RMSE
  14.27 -> 14.22 EUR/MWh; every second day from Dec 2023 to Nov 2026 on
  hourly means (546 days): 11.55 -> 11.46, better in every year. Model
  version 0.7.0.
- Day-ahead price forecast: the EXAA enters the mean with its hourly means;
  within the hour the quarter-hours follow LEAR's own shape (`exaa_hourly`).
  The EXAA's quarter-hour profile misses more often than LEAR's. Backtest
  every second day from 1 Oct 2025 to 25 Nov 2026 (211 days): daily RMSE
  14.41 -> 14.27 EUR/MWh, better on 57 % of the days. Model version 0.6.0.
- Day-ahead price forecast: LEAR is fitted on 56, 112, 182 and 364 training days
  (`short_train_days` below `train_days`), and the forecast takes the mean of the
  four fits before the EXAA weights. A quarter-hour of a short fit more than
  100 EUR/MWh away from the 364-day fit takes the 364-day value
  (`window_guard_eur_mwh`); the short fits occasionally explode. Backtest every
  second day from 1 Oct 2025 to 25 Nov 2026 (211 days, with the weekend and
  holiday rules): daily RMSE 14.67 -> 14.41 EUR/MWh, better on 65 % of the days.
  The forecast run takes about 1.5 minutes longer.
  Model version 0.5.0.
- Day-ahead price forecast: the quantile offsets (quantiles of SDAC - EXAA of
  the past 56 days) are scaled with the square root of the target day's EXAA
  intraday standard deviation relative to the median of those days
  (`quantile_exaa_std_power`). Backtest every second day 1 Oct 2025 - 25 Nov
  2026 (211 days): mean pinball loss of the five Arena quantiles 3.418 ->
  3.362, better on 64 % of the days. Model version 0.4.0.
- Day-ahead price forecast: days after an EXAA holiday (no auction on 1 Jan,
  Good Friday, Easter Monday, 1 May, Ascension, Whit Monday, 26 Oct and 24,
  25, 26 and 31 Dec, read from the EXAA publication times at ENTSO-E) are
  treated like Sundays and Mondays: 0.2 EXAA instead of 0.5. They get no spread
  shift; the holiday's own spread made it worse. Backtest on the 14 such days
  from May 2025 to October 2026: daily RMSE 22.70 -> 20.43 EUR/MWh.
- Day-ahead price forecast: Sundays and Mondays get their EXAA from Friday's
  auction (the EXAA trades on working days only), and both EXAA and forecast
  missed most there. On these days the point forecast now takes 0.2 instead of
  0.5 EXAA (`stale_exaa_weight`) and is shifted by half the mean SDAC - EXAA of
  the day before (`stale_spread_weight`), whose EXAA came from the same
  auction. Backtest on every weekend from March 2025 to November 2026 (90
  each), daily RMSE: Sundays 17.67 -> 15.53, Mondays 24.42 -> 21.31 EUR/MWh;
  1 Aug - 16 Nov 2026, all days: 16.50 -> 16.14. Model version 0.3.0.
- Day-ahead price forecast: SDAC prices missing at ENTSO-E are filled from
  `epex_spot.day_ahead_auction_prices_volumes` (20 and 21 Nov 2026 had none).
  When the EXAA of the target day is incomplete, the forecast uses LEAR without
  EXAA inputs instead of reading the previous day's EXAA as the target day's.
- Day-ahead price forecast: weather covariates now come from the kept daily
  runs of `open_meteo.hourly_forecast` (for each delivery day the first run of
  the day before) and only enter once these cover the whole training window.
  Before, the schema `open_meteo` was never found, and the view of the newest
  run would have filled all earlier training days with its first value.
  Three variables: temperature, wind speed at 80 m, shortwave radiation.
- Day-ahead price forecast: LEAR trains on 364 instead of 56 days
  (`OEDS_PRICE_FORECAST_TRAIN_DAYS`), and the point forecast is the mean of
  LEAR and the EXAA price of the target day (`exaa_weight`). Backtest
  1 Oct - 10 Nov 2026: daily RMSE 18.4 -> 17.0 EUR/MWh, WIS 9.0 -> 8.2. The
  quantile offsets keep their 56-day window. Model version 0.2.0.
- Add `oeds-post submit energy-arena`: submits the newest completed day-ahead
  price forecast for tomorrow to the Energy Arena (challenge 2 point,
  challenge 8 quantiles), only before the deadline and only when the EXAA
  prices of the target day were in the forecast. Key `ENERGY_ARENA_API_KEY`.
- The price forecast also writes the quantiles 0.025 and 0.975.
- Add `oeds_post_scripts.runtime_env` with own `resolve_database_uri` and
  `load_crawler_dotenv` helpers so post-scripts no longer import
  `crawler_core` from `oeds-crawler-pack`. `python-dotenv` is now a declared
  dependency and `OEDS_CRAWLER_ENV` can name the `.env` file to load.
- Remove the unused `scripts/lib/gapfill.py`: it carried hard-coded localhost
  credentials and its only caller was the removed SMARD gapfill.
- Remove `oeds-post gapfill smard` and `scripts/gapfill_smard.py`: the script
  filled one hard-coded week (2–9 June 2024) against hard-coded localhost
  credentials and ran uselessly after every SMARD run.
- Use ENTSO-E's harmonised r3.1 column names (`AreaMapCode`,
  `ValidityPeriodStart(UTC)`, `InstalledCapacity[MW]`, `Comment`, ...).
- Gapfill: target tables created by `to_sql` get an index on their time column
  (`CREATE INDEX IF NOT EXISTS`).
- ENTSO-E availability map: the materialized views are created `IF NOT
  EXISTS` and refreshed with `REFRESH MATERIALIZED VIEW` (one transaction per
  view) instead of being dropped and recreated every hour. After editing a
  materialized view definition, drop it once by hand. `v_outage_event_latest`
  drops closed `EndTimeSeries(UTC)` partitions before ranking versions.

## 0.1.0

- Packaged post-processing scripts, helper packages, and SQL resources.
- Declared runtime and optional price-forecast dependencies.
- Removed the installed CLI's dependency on a KIT monorepository checkout.

## 0.0.0-local

- Initial local split repository for stable `oeds-post` commands.
- Copied current KIT gapfill, forecast, refresh, and derived-data scripts.
- Added config migration from legacy `post_run_scripts` to stable commands.
- Added repo-root resolution and first direct-call support for scripts with
  safe `main()` entry points.
- Added starter GitHub Actions CI for compile and unit test checks.
