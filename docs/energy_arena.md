<!--
SPDX-FileCopyrightText: Johannes Schuhmacher

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Energy Arena submission

`oeds-post submit energy-arena` submits the OEDS day-ahead price forecast
(`oeds-post forecast day-ahead-price`, upstream LEAR) to the
[Energy Arena](https://energy-arena.org) benchmark. The forecast is still
written to the schema `price_forecast` as before; the submission reads it and
notes in `forecast_runs.message` which run it submitted.

## What is submitted

| Challenge | Content | Values |
| --- | --- | --- |
| 2: Day-Ahead Prices, DE_LU, point | the point forecast | one value per quarter-hour |
| 8: Day-Ahead Prices, DE_LU, quantile | the quantiles 2.5, 25, 50, 75 and 97.5 % | five values per quarter-hour |

A target is one calendar day in Europe/Berlin: 96 quarter-hours, 92 or 100 on
clock-change days, in EUR/MWh with two decimals, sent with `target_start` (local
midnight) to `POST https://api.energy-arena.org/api/v1/submissions`. The
deadline is 12:00 Europe/Berlin on the day before; the latest submission before
it counts.

The command takes the newest `completed` `day_ahead` run for tomorrow
(Europe/Berlin). It submits nothing (exit code 0) when the deadline has passed,
or while `entsoe_api.day_ahead_prices` does not yet hold EXAA prices for the
whole target day and the deadline is more than 45 minutes away. Without them the
forecast takes the model without EXAA (see below). In the
last 45 minutes, so in the runs at 11:20 and 11:40, this forecast is submitted
if the EXAA prices are still missing; a later run with EXAA replaces it. On 28
December 2026 the EXAA held its auction, but the DE_LU prices never reached
ENTSO-E. It fails (exit code 1, no alert mail) when the key is missing,
when no forecast run is newer than the EXAA prices, or when the API refuses
the submission.

The point forecast is the mean of the LEAR forecast (trained on the past 364
days) and the EXAA price of the target day (`PriceForecastConfig.train_days`
and `exaa_weight`). In a backtest from 1 October to 10 November 2026 this
lowered the mean daily RMSE from 18.4 (LEAR on 56 days, used until November
2026) to 17.0 EUR/MWh and the WIS from 9.0 to 8.2; EXAA alone had 18.8.

The LEAR forecast itself is the mean of four LEAR fits on the past 56, 112,
182 and 364 days (`short_train_days`). The short fits occasionally explode in
single quarter-hours, so a quarter-hour more than 100 EUR/MWh away from the
364-day fit takes the 364-day value (`window_guard_eur_mwh`). On every second
day from 1 October 2025 to 25 November 2026 (211 days) this lowered the daily
RMSE of the submitted forecast from 14.67 to 14.41 EUR/MWh, better on 65 % of
the days.

Before the EXAA enters, the hourly level of LEAR is averaged with those of two
further base models (`extra_models`, module `extra_models.py`); the
quarter-hour shape stays LEAR's:

- ChakraTS-OS-10M (YHat Labs), a zero-shot time-series foundation model, on
  the hourly SDAC of the past 8192 hours with load forecast, weekday, holiday
  and EXAA as known covariates. The weights (42 MB, Hugging Face) are under the
  Chakra Non-Commercial Model License 1.0; the Energy Arena counts as a
  competition under it (decision of 20 Dec 2026). Built with ChakraTS-OS by
  YHat Labs.
- Bernstein Online Aggregation of ten small networks with a linear skip
  connection (El Mahtout and Ziel 2026, arXiv:2601.02856). Each network is
  retrained every day (10 epochs on its last 90 to 350 days); networks and BOA
  weights are kept in `price_forecast.model_state`. Without a stored state the
  regular runs leave it out; start it once by hand (learns from 1 December 2021
  on, two to three hours of CPU):
  `oeds-post forecast day-ahead-price --extra-models-budget-s 20000`.

On every second day from December 2023 to November 2026 (546 days, hourly
means) the daily RMSE of the hourly level fell from 11.38 to 11.15 EUR/MWh, on
days with stale EXAA from 15.61 to 15.04. A model that fails, lacks the EXAA of
the target day or takes longer than `extra_models_budget_s` (300 s for both)
is left out; the forecast run's `source_summary_json` names the status of each
under `extra_models`.

The EXAA enters this mean with its hourly means only (`exaa_hourly`); within
the hour the quarter-hours follow LEAR's own shape. Our gain over the EXAA
lies mostly in the quarter-hour shape, and the EXAA's profile within the hour
misses more often than LEAR's. Same backtest: 14.41 -> 14.27 EUR/MWh, better
on 57 % of the days.
The hourly level then takes 0.7 EXAA on days with fresh EXAA
(`exaa_weight`): 14.27 -> 14.22 EUR/MWh since October 2025, and 11.55 ->
11.46 on hourly means from December 2023 to November 2026 (546 days).

Sundays and Mondays are the exception (`stale_exaa_weight`,
`stale_spread_weight`). The EXAA trades on working days only, so their EXAA
comes from Friday's auction, two and three days ahead, and missed most: on
every weekend from March 2025 to November 2026 the EXAA alone had a daily RMSE
of 22.9 on Sundays and 31.0 on Mondays. On these days the forecast takes 0.2
instead of 0.5 EXAA and adds half the mean SDAC - EXAA of the day before
(Saturday, Sunday), whose EXAA came from the same auction and whose SDAC is
known at submission. Sundays went from 17.67 to 15.53 and Mondays from 24.42
to 21.31 EUR/MWh (90 each). Days after an EXAA holiday (`exaa_auction_day`:
1 Jan, Good Friday, Easter Monday, 1 May, Ascension, Whit Monday, 26 Oct, 24,
25, 26 and 31 Dec) also take 0.2 EXAA, but without the shift: 22.70 -> 20.43
EUR/MWh on 14 days. Wider quantiles on these days scored worse.

On these stale days a second job adds the Swiss day-ahead price of the target
day (`swiss_weight`, `swiss_train_days`). The Swiss auction (11:00
CET) runs on every day, also on weekends, so its price is the only fresh
auction result for a Sunday or Monday. Gradient boosting (absolute error)
learns SDAC - CH of each hour on the stale days of the last 728 days, from the
Swiss price, the EXAA of the day, the SDAC and SDAC - EXAA of the day before,
the load forecast and the calendar. The hourly level of the submitted forecast
moves half of the way to CH plus that prediction; quarter-hour shape and
quantile offsets stay. On all Sundays and Mondays from March 2025 to November
2026 (180 days, monthly refits) the daily RMSE of the hourly level went from
16.62 to 15.37 EUR/MWh, better on 68 % of the days, and on quarter-hours since
October 2025 from 19.18 to 18.17. With the forecasts submitted on 7 and 14
December 2026 the daily RMSE would have been 53.6 instead of 87.0 and 49.1
instead of 63.3.

The update is left out on a stale day when the daily mean of the Swiss price is
more than 30 EUR/MWh above the EXAA (`swiss_stale_max_gap`). On 563 stale days
from December 2021 to November 2026 (one base model, MLP-BOA) it changed the
daily RMSE by -1.37 EUR/MWh with a gap of at most 30, by +0.1 with CH 30 to 100
above and by +4.5 with CH more than 100 above. The limit gains 0.11 per stale
day on 158 days until August 2026 (p 0.04) and 1.47 in the hindcast of
September to December 2026 (33 stale days, which suggested the limit). There is
no limit downwards: such days are rare, and on 7 December 2026 (CH 84 below the
EXAA) the update took the daily RMSE from 93 to 58.

Days with fresh EXAA get the same update, trained on the fresh days of the last
728 days, but only when the daily means of CH and EXAA are at most 30 EUR/MWh
apart (`swiss_fresh_max_gap`). With a larger gap Switzerland is decoupled from
Germany (24 October 2026: SDAC 30, EXAA 26, CH 227 EUR/MWh) and the model
extrapolates; without this guard single days got up to 25 EUR/MWh worse and
the mean did not improve. With it, on 220 fresh days from March 2025 to
November 2026 the daily RMSE of the hourly level went from 9.60 to 9.40
(p < 0.001, worst day +3.3), on quarter-hours since October 2025 (147 days)
from 12.78 to 12.63, better in every half-year; the update runs on about 79 %
of the fresh days.

Without EXAA prices of the target day, a separate model gives the hourly level
(`no_exaa.py`); LEAR without EXAA inputs only gives the quarter-hour shape. The
TSO wind and solar forecasts for the target day come in the evening, so the
model makes its own from the ECMWF IFS run of the day before, 00 UTC
(`ecmwf_ifs.region_forecast`): mean absolute error for German wind 1.5 GW,
carrying the day before forward 8.1 GW. Its price is the mean of three gradient
boosting models and a ridge regression on the residual load of Germany and its
neighbours, the price at a similar residual load in the last weeks, prices up
to the day before, gas, CO2, temperature and calendar, minus half of its own
recent daily error. The quantiles are the quantiles of its own errors of the
past 56 days, scaled as below. Mean daily RMSE, quarter-hours:

| | LEAR without EXAA | Model without EXAA |
| --- | --- | --- |
| every fourth day, October 2025 to November 2026 (104 days) | 34.5 | 23.2 |
| 19 November to 17 December 2026 (29 days) | 56.4 | 38.1 |

Hourly means of all 724 days in 2025 and 2026: 18.7. The 95 % band held 94 %
of the hours, with offsets from SDAC - EXAA 86 %. `source_summary_json` names
the status under `no_exaa_model`. When the model fails, for example because the
weather run of the day is not loaded, the forecast is LEAR without EXAA inputs
as before. The `ecmwf_ifs` table has no crawler in this repository; without it
the model is always left out.

A second fit of this model also takes the Swiss price of the target day (level,
daily mean, profile, change from the day before, distance to the merit-order
estimate). On all 728 days from January 2025 to December 2026 (refitted every
four weeks) the daily RMSE of the hourly level went from 18.79 to 16.91
EUR/MWh, better on 69 % of the days and in every half-year. The Swiss update
uses it in two cases:

- Without EXAA prices of the target day it gives the whole hourly level, and its
  past errors the quantiles.
- On days with stale EXAA it takes 0.3 of the hourly level
  (`no_exaa_stale_weight`), after the step above and also when that step is left
  out because of the gap. On 177 Sundays and Mondays from March 2025 to November
  2026: 15.04 -> 14.45 EUR/MWh, weights of 0.2 to 0.4 about the same (chosen on
  the same days). In the hindcast of September to December 2026 (33 stale days,
  quarter-hours): 25.6 -> 24.5, WIS 13.4 -> 12.3, better on 58 % of the days.

On days with fresh EXAA it is not used.

The quantiles are the point forecast shifted by quantiles of the SDAC - EXAA
differences of the past 56 days, not an error model of the forecast; offsets
from the forecast's own past errors or per hour of day did not score better.
The offsets are scaled with the square root of the target day's EXAA
intraday standard deviation relative to the median of the past 56 days
(`quantile_exaa_std_power`): SDAC - EXAA is larger on days with a wide EXAA
profile. From 1 October 2025 to 25 November 2026 (every second day, 211 days)
this lowered the mean pinball loss of the five Arena quantiles from 3.42 to
3.36, better on 64 % of the days.

These residual quantiles take half of the submitted quantiles. The other half
comes from gradient boosting (`boosted_quantile_weight`): one scikit-learn
model per quantile (quantile loss) learns SDAC - EXAA of each hour from the
EXAA of the target day (level, daily mean, spread, ramps), the load forecast,
SDAC - EXAA of the days before, hour, weekday, season and stale EXAA, trained
on the last 364 days. The boosted quantile is the EXAA hourly mean plus the
predicted quantile, with the point forecast's quarter-hour shape. From
1 October 2025 to 25 November 2026 (every second day, 211 days, monthly
refits) the mean pinball loss of the five Arena quantiles went from 3.288 to
3.153, better on 79 % of the days; alone the boosted quantiles were too narrow
(the 95 % band held 90 % of the hours). Weather forecasts and the intraday
prices of the day before as further inputs did not help.

Weather covariates (temperature, wind speed at 80 m and shortwave radiation,
German averages from `open_meteo`) enter only once the crawler's kept daily
runs cover the whole training window, with 364 days from about November 2027
on. For each delivery day the forecast takes the first run of the day before
(about 00:45 UTC), so training days and the target day see forecasts with the
same lead time. In the backtest these variables changed neither RMSE nor WIS
(17.06 instead of 17.04), because the ENTSO-E load, wind and solar forecasts
already carry the weather.

## Schedule

The job `energy_arena` of the crawler `entsoe_api` loads the ENTSO-E data, runs
the forecast and then submits it, at 09:20, 09:40, 10:20 and 10:40 UTC:

| | 09:20 and 09:40 UTC | 10:20 and 10:40 UTC | Deadline |
| --- | --- | --- | --- |
| Winter (CET) | 10:20 and 10:40, before the EXAA auction result | 11:20 and 11:40, submit | 11:00 UTC |
| Summer (CEST) | 11:20 and 11:40, submit | 12:20 and 12:40, too late, nothing submitted | 10:00 UTC |

EXAA prices appear in the ENTSO-E File Library around 11:10 Europe/Berlin
(09:10 UTC in summer, 10:10 UTC in winter). On 241 trading days from October
2025 to December 2026 they were complete by 11:20 on at least 87 % and by 11:40
on at least 93 % of the days (later corrections overwrite the time stamp). The
run at 11:20 submits early, the one at 11:40 covers days with late EXAA prices
or a failed first run. A run takes about three to four minutes
to the submission; the job skips the forecast's backtest (`--backtest-days 0`),
which would add about a minute per backtest day. A second submission on the same day replaces the
first. The daily forecast at 12:35 UTC
(`forecast_daily`) stays as it is and submits nothing.

The Swiss price comes too late for these runs: ENTSO-E published the price for
14 December 2026 between 10:53 and 10:55 UTC, the File Library the one for 13
December at 10:50 UTC. The job `energy_arena_swiss` therefore loads the Swiss
price (`country_codes: [CH]`, stored in `entsoe_api.day_ahead_prices` with
market area `CH`) once a minute from 10:52 to 10:58 UTC (09:52 to 09:58 UTC
for summer time) and runs `oeds-post forecast day-ahead-price --swiss-update
--submit`. Once the Swiss price is out, this writes the latest forecast moved
towards the Swiss price as a new run (a few seconds, no LEAR fit) and submits
it; before the price is out, once the forecast holds it, and on fresh days with
CH and EXAA too far apart, it does nothing. If the price comes after the deadline,
the 10:40 submission stays.

The model without EXAA takes several minutes to fit, too long for these last
minutes. The job `energy_arena` therefore fits it after the submission
(`--prepare-swiss`), once per target day, and keeps the fit in
`price_forecast.model_state` (`no_exaa_swiss`). This needs the ECMWF run of the
day, so the first run of the day may leave it out and a later one makes it. The
Swiss update only evaluates the fit; without one it does the other steps alone.
`source_summary_json` names the status under `no_exaa_swiss_model`.

```yaml
entsoe_api:
  jobs:
    energy_arena:
      enable: true
      schedule: 20,40 9,10 * * *
      lookback_days: 14
      lookahead_days: 2
      run_post_scripts: true
      post_run_scripts:
      - oeds-post forecast day-ahead-price --backtest-days 0
      - oeds-post submit energy-arena
      - oeds-post forecast day-ahead-price --prepare-swiss
    energy_arena_swiss:
      enable: true
      schedule: 52-58 9,10 * * *
      country_codes:
      - CH
      target_datasets:
      - day_ahead_prices
      lookback_days: 0
      lookahead_days: 2
      run_post_scripts: true
      post_run_scripts:
      - oeds-post forecast day-ahead-price --swiss-update --submit
```

The job `energy_arena_report` sends a mail every Monday at 11:15 UTC. It lists
the last seven target days, up to the next day: submitted, submitted without
EXAA, or no submission recorded. `oeds-post report energy-arena` takes the mail
server, sender and recipients of the alert mails from the `OEDS_EMAIL_*`
variables in `runtime/crawler/.env`; `--dry-run` prints the mail instead.

```yaml
entsoe_api:
  jobs:
    energy_arena_report:
      enable: true
      schedule: 15 11 * * 1
      target_datasets:
      - day_ahead_prices
      lookback_days: 0
      lookahead_days: 2
      run_post_scripts: true
      post_run_scripts:
      - oeds-post report energy-arena
```

Enable the jobs on one server only, otherwise every forecast is submitted twice.
At KIT, `iip-vm-oeds-intern` submits.

## Key

The API key is created in the [dashboard](https://energy-arena.org/dashboard)
and goes into `/open_energy_data_server/runtime/crawler/.env`:

```bash
ENERGY_ARENA_API_KEY="..."
ENERGY_ARENA_EMAIL="..."   # account of the key, not used by the code
```

The scheduler reads this file when its container starts. After changing it,
recreate the container:

```bash
cd /open_energy_data_server/repo/deploy && docker compose --profile crawlers up -d scheduler
```

Leaderboard and forecast visibility are set per challenge in the dashboard.

## Run by hand

```bash
docker exec oeds-scheduler oeds-post submit energy-arena --dry-run
docker exec oeds-scheduler oeds-post submit energy-arena --target-date 2026-11-08
```

`--dry-run` prints the payloads instead of submitting them and ignores the
deadline.

## Switch off

Set `enable: false` for the job `energy_arena` in
`/open_energy_data_server/runtime/CRAWLER_CONFIG.yml` (or on the configuration
tab in the admin UI). The scheduler rereads the file. To keep the early
forecast without submitting it, remove only the line
`oeds-post submit energy-arena`.
