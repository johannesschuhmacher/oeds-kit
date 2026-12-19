<!--
SPDX-FileCopyrightText: Frederik Eickenbusch
SPDX-FileCopyrightText: Lukas

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Energy Radar

SQL views of the Energy Radar team project. 

| File                             | Content |
|----------------------------------| --- |
| `sql/10_lng_import_utilisation.sql` | `radar.v_lng_utilisation`: LNG terminal utilisation from GIE ALSI (`radar_gie.daily_inventory`) |
| `sql/20_gas_storage_staging.sql`    | `radar.stg_gie_agsi_daily`, `radar.stg_gas_storage_daily`, `radar.stg_gas_storage_ext_daily`: AGSI country level from `radar_gie.daily_inventory` and `gie_agsi_alsi.daily_inventory`, latest fetch per area and gas day (Radar 3 – Gas) |
| `sql/30_gas_indicators.sql`         | `radar.cfg_gas_thresholds`, materialized view `radar.ind_gas_daily`: fill level vs. the 10 previous gas years, gas stress and traffic light (Radar 3 – Gas) |
| `sql/40_gas_indicators_ext.sql`     | `radar.cfg_gas_ext`, `radar.ind_gas_ext_daily`, `radar.ind_gas_ref_daily`: data status, reach at withdrawal capacity, alternative reference window; not evaluated yet (Radar 3 – Gas) |

The VM update (`deploy/tools/oeds_clean_install_from_git.sh --ref studierende`) applies all
`sql/*.sql` files in file name order (`deploy/playbooks/oeds-install-radar.yml`). The number
prefix sets the order; a new file only needs a fitting prefix. Every file must be safe to rerun.

Apply a file by hand:

```bash
ssh oeds 'source /etc/oeds-gruppe.env; psql -v ON_ERROR_STOP=1' < packages/radar/sql/10_lng_import_utilisation.sql
```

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

`radar.ind_gas_daily` is a materialized view. It is filled when it is created and is not
updated automatically. Refresh it after new AGSI data (the views of
`40_gas_indicators_ext.sql` read it and need no refresh of their own):

```bash
ssh oeds 'source /etc/oeds-gruppe.env; psql -v ON_ERROR_STOP=1 -c "REFRESH MATERIALIZED VIEW CONCURRENTLY radar.ind_gas_daily"'
```

To change its definition, drop it first (`DROP MATERIALIZED VIEW radar.ind_gas_daily CASCADE`,
which also drops `radar.ind_gas_ext_daily` and `radar.ind_gas_ref_daily`), then apply
`30_gas_indicators.sql` and `40_gas_indicators_ext.sql` again.

### Limits

- Spain (ES) is in neither AGSI table on the VM; the dashboard shows DE, NL, IT, FR, AT and EU.
- `radar_gie` is a snapshot (fetched 2026-12-03). The live crawler `gie_agsi_alsi` has the full
  history for DE and EU only, the other areas from 2026-11-14. Where both have a day, the later
  fetch wins. GIE revises past days, so values can change slightly between fetches.
- Nothing refreshes `radar.ind_gas_daily` automatically yet; until it is refreshed, the
  indicator panels stop at the last refresh while "Letzter Datentag" (staging) moves on.
- Not in this dashboard yet: daily TTF price (no daily TTF source on the VM), gas imports
  (ENTSOG origin mix and Eurostat monthly data, not ported).
