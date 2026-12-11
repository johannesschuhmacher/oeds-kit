<!--
SPDX-FileCopyrightText: Frederik Eickenbusch

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Energy Radar

SQL views and forecasts of the Energy Radar team project.

| File                             | Content |
|----------------------------------| --- |
| `sql/lng_import_utilisation.sql` | `radar.v_lng_utilisation`: LNG terminal utilisation from GIE ALSI (`radar_gie.daily_inventory`) |
| `sql/storage_projection.sql`     | `radar.storage_projection` table and views `v_storage_projection`, `v_storage_projection_error`, `v_storage_projection_skill` (#78) |
| `src/energy_radar/storage_projection.py` | Gas storage projection, writes `radar.storage_projection` |

Apply a file to the database on the VM:

```bash
ssh oeds 'source /etc/oeds-gruppe.env; psql -v ON_ERROR_STOP=1' < packages/radar/sql/lng_import_utilisation.sql
```

## Gas storage projection (#78)

Projects the AGSI storage level (`radar_gie.daily_inventory`) up to 182 days ahead, so it
reaches 1 February and 31 March from any winter date.

- **persistence**: the last 7 days' mean net flow continued. Benchmark.
- **analogue**: today's stock plus the daily net flow (injection − withdrawal) each analogue
  gas year had on the same calendar days. Min / median / max across years form the band.
- **analogue_adjusted**: the same, with each analogue's flows scaled by the ratio of net
  withdrawal over the last 28 days to the analogue's same 28 days, clamped to [0.5, 2].
  The ratio is 1 when either window is not clearly withdrawing (October, April).

No look-ahead: the projection only sees gas days up to `data_until`. Backtests issue weekly
(Mondays, 1 October to 31 March) with `data_until` = issue date − 2 days, because AGSI
publishes gas day D on D+1 at 19:30 CET. Analogue years whose needed days lie after
`data_until` are skipped.

Run on the VM (needs `source /etc/oeds-gruppe.env`), after applying `sql/storage_projection.sql`:

```bash
uv run --package oeds-radar radar-storage-projection --mode live --areas DE,EU
uv run --package oeds-radar radar-storage-projection --mode backtest --winter 2025 --analogue-years 2022,2023,2024
uv run --package oeds-radar radar-storage-projection --mode backtest --winter 2022 --analogue-years 2016,2017,2018,2019,2020,2021
```

`--analogue-years` are gas years (2022 = October 2022 to September 2023). The default is
2022–2025, post-crisis. Results per winter, method and target (7/30/90 days, 1 Feb, 31 Mar):
`select * from radar.v_storage_projection_skill`.

### Limits

- `radar_gie` is a one-off snapshot (fetched 2026-12-03) of the latest revision. GIE corrects
  past days, so backtests are pseudo-real-time, and the live run is only as fresh as the snapshot.
- 2–4 post-crisis analogue years give a narrow band that misses the actual more often than
  it should. Check `coverage_pct` before reading the band as an uncertainty range.
- The level ratio is a heuristic. It also scales spring injection, and it extrapolates a
  heavy recent withdrawal over the whole winter.
- 29 February maps to 28 February. Paths are clipped to [0, working gas volume].
- A projection is a stress diagnosis, not a forecast of a supply shortfall.
