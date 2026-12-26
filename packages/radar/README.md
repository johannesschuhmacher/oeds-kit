<!--
SPDX-FileCopyrightText: Frederik Eickenbusch
SPDX-FileCopyrightText: Lukas

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Energy Radar

SQL views of the Energy Radar team project. 

| File                             | Content |
|----------------------------------| --- |
| `sql/lng_import_utilisation.sql` | `radar.v_lng_utilisation`: LNG terminal utilisation from GIE ALSI (`gie_agsi_alsi.daily_inventory`) |
| `sql/gas_storage_staging.sql`    | `radar.stg_gie_agsi_daily`, `radar.stg_gas_storage_daily`, `radar.stg_gas_storage_ext_daily`: AGSI country level from `gie_agsi_alsi.daily_inventory`, latest fetch per area and gas day (Radar 3 – Gas) |
| `sql/gas_indicators.sql`         | `radar.cfg_gas_thresholds`, materialized view `radar.ind_gas_daily`: fill level vs. the 10 previous gas years, gas stress and traffic light (Radar 3 – Gas) |
| `sql/gas_indicators_ext.sql`     | `radar.cfg_gas_ext`, `radar.ind_gas_ext_daily`, `radar.ind_gas_ref_daily`: data status, reach at withdrawal capacity, alternative reference window; not evaluated yet (Radar 3 – Gas) |
| `sql/financial_indicators.sql`   | `radar.cfg_fin`, `radar.stg_power_price_daily`, `radar.stg_gas_price_daily`, `radar.stg_gas_balance_daily`, `radar.ind_fin_*`: current power and gas price situation (change and level), number of tense areas, hints from German gas flows; plausibility check only (Radar – Finanzielle Indikatoren) |

Apply a file to the database on the VM:

```bash
ssh oeds 'source /etc/oeds-gruppe.env; psql -v ON_ERROR_STOP=1' < packages/radar/sql/lng_import_utilisation.sql
```

## Radar 3 – Gas

Dashboard `deploy/data/provisioning/grafana/dashboards/Teamprojekt/Dashboard/radar3_gas.json`
(uid `radar3-gas`). Only the `radar.stg_*` views read source schemas; the indicators and the
dashboard read `radar.stg_*`, `radar.ind_*` and `radar.cfg_*` only.

Apply in this order (each file is idempotent and can be applied again):

```bash
ssh oeds 'source /etc/oeds-gruppe.env; psql -v ON_ERROR_STOP=1' < packages/radar/sql/gas_storage_staging.sql
ssh oeds 'source /etc/oeds-gruppe.env; psql -v ON_ERROR_STOP=1' < packages/radar/sql/gas_indicators.sql
ssh oeds 'source /etc/oeds-gruppe.env; psql -v ON_ERROR_STOP=1' < packages/radar/sql/gas_indicators_ext.sql
```

`radar.ind_gas_daily` is a materialized view. It is filled when it is created and is not
updated by applying the file again. Refresh it after new AGSI data (the views of
`gas_indicators_ext.sql` read it and need no refresh of their own):

```bash
ssh oeds 'source /etc/oeds-gruppe.env; psql -v ON_ERROR_STOP=1 -c "REFRESH MATERIALIZED VIEW CONCURRENTLY radar.ind_gas_daily"'
```

To change its definition, drop it first (`DROP MATERIALIZED VIEW radar.ind_gas_daily CASCADE`,
which also drops `radar.ind_gas_ext_daily` and `radar.ind_gas_ref_daily`), then apply
`gas_indicators.sql` and `gas_indicators_ext.sql` again.

### Limits

- Source is the live crawler `gie_agsi_alsi` only. AGSI covers DE, EU, AT, FR, IT and NL from
  2011-01-01, ALSI from 2012-01-01 (history for AT/FR/IT/NL backfilled 2026-12-22). Spain (ES)
  is missing. GIE revises past days, so values can change slightly between fetches.
- Nothing refreshes `radar.ind_gas_daily` automatically yet; until it is refreshed, the
  indicator panels stop at the last refresh while "Letzter Datentag" (staging) moves on.
- Not in this dashboard yet: daily TTF price (no daily TTF source on the VM), gas imports
  (ENTSOG origin mix and Eurostat monthly data, not ported).

## Radar – Finanzielle Indikatoren

Dashboard `deploy/data/provisioning/grafana/dashboards/Teamprojekt/Dashboard/radar_finanzen.json`
(uid `radar-finanzen`). Plain views, no refresh needed:

```bash
ssh oeds 'source /etc/oeds-gruppe.env; psql -v ON_ERROR_STOP=1' < packages/radar/sql/financial_indicators.sql
```

### Limits

- Shows the current state, not a forecast. All thresholds in `radar.cfg_fin` are assumptions. They
  were compared with THE gas data since October 2021, knowing the price history: a plausibility
  check, not a backtest. Season, weather and public holidays are not removed.
- "Tense" means a fast rise (4 weeks) or a high level (last 2 years). After two expensive years a
  high price counts as normal.
- The gas flow hints cover Germany only and do not prove a cause. A price rise driven by fear of a
  shortage changes no flow and gives no hint.
- Gas is the THE spot price as a proxy for TTF. Power and gas futures are missing (no open source).
- Needs `tradinghub.report_values` back to at least 3 years for the usual consumption and storage
  flows (loaded on 2026-12-26 from 2021-10-01 with `lookback_days: 1912`).
