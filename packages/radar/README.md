<!--
SPDX-FileCopyrightText: Frederik Eickenbusch
SPDX-FileCopyrightText: Lukas

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Energy Radar

SQL views of the Energy Radar team project. 

| File                             | Content |
|----------------------------------| --- |
| `sql/10_lng_import_utilisation.sql` | `radar.v_lng_utilisation`: LNG terminal utilisation from GIE ALSI (`gie_agsi_alsi.daily_inventory`) |
| `sql/20_gas_storage_staging.sql`    | `radar.stg_gie_agsi_daily`, `radar.stg_gas_storage_daily`, `radar.stg_gas_storage_ext_daily`: AGSI country level from `gie_agsi_alsi.daily_inventory`, latest fetch per area and gas day (Radar 3 – Gas) |
| `sql/30_gas_indicators.sql`         | `radar.cfg_gas_thresholds`, materialized view `radar.ind_gas_daily`: fill level vs. the 10 previous gas years, gas stress and traffic light (Radar 3 – Gas) |
| `sql/40_gas_indicators_ext.sql`     | `radar.cfg_gas_ext`, `radar.ind_gas_ext_daily`, `radar.ind_gas_ref_daily`: data status, reach at withdrawal capacity, alternative reference window; not evaluated yet (Radar 3 – Gas) |
| `sql/45_gas_warning.sql`            | `radar.gas_warning`, `radar.gas_projection` and their views `radar.v_*`: weekly early warning for low gas storage, written by `oeds-post forecast gas-warning` (Radar 3 – Gas) |
| `sql/50_power_staging.sql`          | materialized views `radar.stg_power_generation_daily`, `radar.stg_power_load_daily`, `radar.stg_power_price_country_daily`, `radar.stg_power_flows_daily`: daily values per country from `entsoe_files` (Radar 3 – Strom) |
| `sql/60_power_indicators.sql`       | `radar.cfg_thresholds_power`, materialized view `radar.ind_power_daily`: residual load, price and nuclear vs. previous years, power stress and traffic light (Radar 3 – Strom) |

The VM update (`deploy/tools/oeds_clean_install_from_git.sh --ref studierende`) applies all
`sql/*.sql` files in file name order (`deploy/playbooks/oeds-install-radar.yml`). The number
prefix sets the order; a new file only needs a fitting prefix. Every file must be safe to rerun.

Apply a file by hand:

```bash
ssh oeds 'source /etc/oeds-gruppe.env; psql -v ON_ERROR_STOP=1' < packages/radar/sql/10_lng_import_utilisation.sql
```

## Refreshing materialized views

Plain views are always current. Materialized views are refreshed by
`oeds-post refresh radar <group>`, which the scheduler runs after the source crawler
(`post_run_scripts` in `CRAWLER_CONFIG.yml`). For a new materialized view:

1. Create a unique index on it (needed for `REFRESH ... CONCURRENTLY`).
2. Add it to `VIEWS` in `packages/post/scripts/refresh_radar.py`, after the views it reads.
   `packages/post/tests/test_refresh_radar.py` fails until this is done.
3. For a new group only: add the command to `post_run_scripts` of the source crawler in
   `deploy/CRAWLER_CONFIG.yml`, and in the active `runtime/CRAWLER_CONFIG.yml` on the VM, which
   updates do not overwrite. A list set in a job replaces the list of the crawler, so repeat
   the commands that should still run.

## Radar 3 – Gas

Dashboard `deploy/data/provisioning/grafana/dashboards/Teamprojekt/Dashboard/radar3_gas.json`
(uid `radar3-gas`). Only the `radar.stg_*` views read source schemas; the indicators and the
dashboard read `radar.stg_*`, `radar.ind_*` and `radar.cfg_*` only.

To apply by hand, use this order (each file is idempotent and can be applied again):

```bash
ssh oeds 'source /etc/oeds-gruppe.env; psql -v ON_ERROR_STOP=1' < packages/radar/sql/20_gas_storage_staging.sql
ssh oeds 'source /etc/oeds-gruppe.env; psql -v ON_ERROR_STOP=1' < packages/radar/sql/30_gas_indicators.sql
ssh oeds 'source /etc/oeds-gruppe.env; psql -v ON_ERROR_STOP=1' < packages/radar/sql/40_gas_indicators_ext.sql
```

`radar.ind_gas_daily` is a materialized view. The scheduler refreshes it after every
successful `gie_agsi_alsi` run, see [Refreshing materialized views](#refreshing-materialized-views)
(the views of `40_gas_indicators_ext.sql` read it and need no refresh of their own). By hand:

```bash
ssh oeds 'source /etc/oeds-gruppe.env; psql -v ON_ERROR_STOP=1 -c "REFRESH MATERIALIZED VIEW CONCURRENTLY radar.ind_gas_daily"'
```

To change its definition, drop it first (`DROP MATERIALIZED VIEW radar.ind_gas_daily CASCADE`,
which also drops `radar.ind_gas_ext_daily` and `radar.ind_gas_ref_daily`), then apply
`30_gas_indicators.sql` and `40_gas_indicators_ext.sql` again.

### Limits

- Source is the live crawler `gie_agsi_alsi` only. AGSI covers DE, EU, AT, FR, IT and NL from
  2011-01-01, ALSI from 2012-01-01 (history for AT/FR/IT/NL backfilled 2026-12-22). Spain (ES)
  is missing. GIE revises past days, so values can change slightly between fetches.
- If the refresh of `radar.ind_gas_daily` fails, the indicator panels stop at the last
  refresh while "Letzter Datentag" (staging) moves on.
- Not in this dashboard yet: daily TTF price (no daily TTF source on the VM), gas imports
  (ENTSOG origin mix and Eurostat monthly data, not ported).

### Early warning for low storage

Warns of **critically low storage, not of a gas shortage**. Storage fell to 20.5 % in February 2026
without a shortage. Losses of supply and price shocks (2022) are outside its view.

Every Monday, `oeds-post forecast gas-warning` ([code](../post/scripts/run_gas_warning.py)) uses data
up to the Saturday before and continues today's fill level in two ways:

- **past years**: with the daily net flows of every earlier year, in % of working gas volume;
- **pace**: with the mean net flow of the last 28 days.

| Level | Active | Condition | Line |
| --- | --- | --- | --- |
| watch | May to October | at least 2/3 of the past years below the line on 1 November | 75 %, own safety margin |
| warning | June to October | pace below the line on 1 November | 70 %, average implied by the German ordinance (not an EU rule) |
| warning | October to March | pace, or at least 2/3 of the past years, below the line between 1 November and 31 March; or already below it | 30 %, ENTSOG check level for 31 March |

DE and EU get a level. AT, FR, IT and NL get the projection only. With missing days or fewer than
three past years nothing is stored, and the next daily run tries again.

**Data split.** Nothing is fitted; past years are a growing reference. 2011 to 2013 only serve as
past years, 2014/15 to 2020/21 are the development winters, 2021/22 to 2025/26 the check winters.
The thresholds were frozen on 2026-12-31 with all these winters known, so neither part is blind.
The first unseen data are the live runs from 2027-01-04. A live row is never changed afterwards.

**Backtest** (2026-12-31; event: below 30 % between 1 November and 31 March):

| | DE | EU |
| --- | --- | --- |
| Events caught | 6 of 6 | 6 of 6 |
| Lead time | 54 to 80 days | 53 to 143 days |
| False alarms in the other winters | 1 of 6 | 3 of 6 |
| First watch / summer warning 2026 | 4 May / 1 June | 24 August / none |
| Watch in years that still reached 75 % | 3 of 11 | 1 of 12 |

Six of six is compatible with a true hit rate of 54 to 100 %. Mean error of the past-years median
after 7 / 30 / 90 days: 1.3 / 3.6 / 8.2 percentage points for DE; of the pace: 1.4 / 5.5 / 19.2.
Read the median as the projection and the pace as an alarm signal only.

```bash
oeds-post forecast gas-warning                            # latest Monday, all areas
oeds-post forecast gas-warning --mode backtest --dry-run  # prints the table, writes nothing
```

The backtest exits with an error when a pass criterion fails. AGSI revisions can change it slightly.
Sources and reasoning: kickoff slides 9, 12 and 22, issue #78.

## Radar 3 – Strom

Dashboard `deploy/data/provisioning/grafana/dashboards/Teamprojekt/Dashboard/radar3_power.json`
(uid `radar3-power`). Countries: DE, NL, IT, FR, ES, AT, from 2015-01-01, days in UTC.

Apply in this order (creating everything took about 3 minutes on 2026-12-24):

```bash
ssh oeds 'source /etc/oeds-gruppe.env; psql -v ON_ERROR_STOP=1' < packages/radar/sql/50_power_staging.sql
ssh oeds 'source /etc/oeds-gruppe.env; psql -v ON_ERROR_STOP=1' < packages/radar/sql/60_power_indicators.sql
```

All five data objects are materialized views and are not updated by applying the files again.
The scheduler refreshes them after every successful `revision_sweep_daily` run of `entsoe_files`,
see [Refreshing materialized views](#refreshing-materialized-views). By hand, the indicators last:

```bash
ssh oeds 'source /etc/oeds-gruppe.env; psql -v ON_ERROR_STOP=1' <<'SQL'
REFRESH MATERIALIZED VIEW CONCURRENTLY radar.stg_power_generation_daily;
REFRESH MATERIALIZED VIEW CONCURRENTLY radar.stg_power_load_daily;
REFRESH MATERIALIZED VIEW CONCURRENTLY radar.stg_power_price_country_daily;
REFRESH MATERIALIZED VIEW CONCURRENTLY radar.stg_power_flows_daily;
REFRESH MATERIALIZED VIEW CONCURRENTLY radar.ind_power_daily;
SQL
```

### Limits

- A refresh rereads the full history, so it runs once a day and not after the hourly ENTSO-E job.
- Shares refer to generation reported to ENTSO-E, which is below or above load depending on
  country and year. Italy uses the price of zone IT-North.
- ENTSO-E revises past days, so values can change slightly between refreshes.
