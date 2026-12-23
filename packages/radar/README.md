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
| `sql/gas_import_routes.sql`      | `radar.gas_import_points(from, to)`, `radar.gas_import_routes(from, to)`, `radar.cfg_country_location`: cross-border pipeline imports per country from ENTSOG, flow vs. firm capacity (dashboard `Teamprojekt/Dashboard/gas_import_routes.json`, uid `radar-gas-import-routes`) |
| `sql/gas_indicators_ext.sql`     | `radar.cfg_gas_ext`, `radar.ind_gas_ext_daily`, `radar.ind_gas_ref_daily`: data status, reach at withdrawal capacity, alternative reference window; not evaluated yet (Radar 3 – Gas) |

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

## Gas import routes

Map of cross-border pipeline imports into one country (`radar.gas_import_routes`), plus the top
N entry points (`radar.gas_import_points`). Apply `sql/gas_import_routes.sql` like the files above.

### Limits

- Firm technical capacity exists only where the `entsog` crawler stores it: it requests
  `periodType=hour`, so on the VM (2026-12-23) only DE, NL and AT operators have capacities.
  Other countries show flow without utilisation (grey markers).
- Double-reported flows are removed by heuristics (VIP points replace physical points on the
  same route; operators sharing one point name count once; identical series count once).
  Checked on DE only. Utilisation above 100 % is kept and flagged, never capped.
- Marker positions are approximate (an anchor in the exporting country), not the
  physical location of the points. LNG terminals are not included (see `radar.v_lng_utilisation`).
