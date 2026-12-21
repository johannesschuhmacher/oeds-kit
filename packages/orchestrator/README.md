<!--
SPDX-FileCopyrightText: Johannes Schuhmacher

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# oeds-orchestrator

Trial of [Dagster](https://dagster.io) as scheduler and run UI for the OEDS
crawlers, next to the old scheduler and admin UI.

Every crawler job in `CRAWLER_CONFIG.yml` becomes a Dagster job (`smard`,
`entsoe__prices` for the named job `entsoe:prices`). A run is the same
`oeds-crawl` subprocess with the same post-run commands and the same run log
under `logs/runs/` as a run of the old scheduler, so the admin UI lists it
too. The PostgreSQL advisory lock per crawler keeps Dagster, the scheduler and
the admin UI from running one crawler at the same time; a Dagster run whose
crawler is busy waits for the lock (up to two hours).

## Start

```bash
cd /open_energy_data_server/repo/deploy
docker compose --profile dagster up -d dagster
```

The UI listens on `127.0.0.1:3020` (`OEDS_DAGSTER_PORT`); use an SSH tunnel.
Run history and schedule state live in the `dagster-home` volume.

## Data map

*Lineage* shows what the day-ahead price forecast depends on: crawlers, the
tables they fill, and the forecast. The sensor `data_map` checks the database
and the run logs every five minutes and only reads; the nodes cannot be run.
It does not matter which scheduler ran a crawler. The check `fresh` of a
crawler or input table fails after 30 hours without new data. A fresh crawler
with a stale table points to the source.

The tables and their queries are listed in `data_map.py`. Update the list when
`run_price_forecast.py` reads another table.

## Taking over a crawler

All schedules start stopped, so Dagster only runs what you start by hand.
To move a crawler job from the old scheduler to Dagster:

1. set `enable: false` for the job in `CRAWLER_CONFIG.yml` (the old scheduler
   reloads the file by itself),
2. switch the job's schedule on under *Automation* in the Dagster UI.

After editing `CRAWLER_CONFIG.yml`, click *Reload definitions* in the Dagster
UI. Schedules use the cron expressions from the file in UTC, like the old
scheduler.

Failure mails still come from the crawler itself (`email` settings in the
config); Dagster sends none of its own.
