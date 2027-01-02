<!--
SPDX-FileCopyrightText: Johannes Schuhmacher

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Changelog

The former module repositories keep their own history in
`packages/*/CHANGELOG.md` and `deploy/CHANGELOG.md`.

## Unreleased

- The Energy Arena forecast is also submitted when the EXAA prices are missing,
  and the new job `entsoe_api.energy_arena_report` sends a weekly mail about the
  submissions. Existing installations add the job to their `CRAWLER_CONFIG.yml`;
  see `docs/energy_arena.md`.

- `mastr` drops references to control characters that XML forbids. On 2026-12-28
  a single `&#x02;` in the name of a solar unit stopped the whole run.

- `energyforecast` tries once more after 5 minutes when the host stays
  unreachable during the session retries (about 35 s). On 2026-12-26 such an
  outage lost the 04:00 forecast, which cannot be loaded later. This also
  applies when the host answers with 502 at the end of the session retries, as
  on 2027-01-02.

- The job `entsoe_api.energy_arena` also runs at 09:20 and 10:20 UTC. The
  forecast is submitted at about 11:25 Europe/Berlin, and the run at 11:40
  is a second chance. Existing installations keep their schedule; set
  `20,40 9,10 * * *` there.

- New pages in the admin UI for people who do not edit YAML: `/sources` shows
  whether every data source loads, with a form for schedule, settings and access
  data, the logs of its runs and "Load now"; `/alert-mails` sets up the mails
  about failed runs; `/data-flow` shows which Grafana dashboards and which
  forecast use a source and what a failure affects. It reads the dashboards from
  Grafana, so new ones appear by themselves. The pages are built with NiceGUI;
  the older ones stay at `/admin`.
- `runtime/crawler/.env` is mounted into the crawler containers and read for
  every run, so a new key works without recreating them. The file now belongs to
  UID 1000 (mode `0640`), because the admin UI writes it.
- The scheduler keeps 2000 run logs instead of 200, so weekly jobs keep theirs.

- API keys no longer appear in crawler logs and alert mails. EIA, the ENTSO-E
  Web API and energyforecast.de take the key as a URL parameter, and failed
  requests logged the whole URL. Existing log files are not changed.

- `powerplantmatching` empties and refills `eic_geo_location` instead of
  dropping it. Since the plant availability map reads this table, the drop
  failed, and the EIC locations were no longer updated.

- Crawlers retry HTTP 527 (a Cloudflare error between edge and origin) like
  other temporary server errors. The ENTSO-E Web API answered one request of
  `entsoe_api:load_forecast_versions` with 527, and the whole run failed.

- Grafana and pgAdmin read optional settings of one installation from
  `runtime/grafana.env` and `runtime/pgadmin.env`, for example a single
  sign-on login. Updates keep both files; `deploy/README.md` shows an example.

- Grafana also provisions the directory `OEDS_GRAFANA_SITE_DASHBOARDS` from
  `deploy/.env` (default: the empty `site-dashboards/`), for dashboards of one
  installation such as a public site. `deploy/README.md` explains how to
  restrict the `readonly` role on a public site; it reads every schema by
  default, and anonymous Grafana viewers can query through it.

- The plant availability map (dashboard "ENTSO-E – Power plants and
  availability") shows plants at their location again. It matched outage
  assets against `powerplantmatching.powerplants.eic_code`, which holds a set
  of codes as text, so no asset had a location and all were drawn as country
  points. It now uses `eic_geo_location` (intern: 350 of 522 assets placed).
  Each asset is counted once; assets reported for several areas were counted
  several times in the country totals.
- The map "Actual Generation Output Per Generation Unit" shows the mean output
  in MW over the selected period (`mean_output_mw`). It summed the MW values of
  all time steps, a number that grew with the period length.

- `entsog` treats ENTSOG's answer 404 `{"message": "No result found"}` as an
  empty result. Since 2026-12-12 `aggregateInterconnections` answers this way,
  and the whole run failed before the gas flows were loaded. The reference
  table keeps its last rows and the run logs a warning.
- `entsoe_files` has a new job `other_items_daily` for the 20 data items that
  no job covered, among them `CommercialSchedules` and
  `ImplicitAllocationsNetPositions`. These tables were loaded once and then
  kept that state (intern: German schedules ended on 14 Nov 2026).
- `entsoe_files` no longer loads `ExpansionAndDismantlingProjects_9.1`. ENTSO-E
  replaced the CSV extract by a folder of PDF reports
  (`ExpansionAndDismantlingProjectsReport_9.1_r3`), so every run with this item
  failed with "No File Library folder found". The existing table keeps its rows.
- `entsoe_api` now retries HTTP 5xx and 599 answers of the ENTSO-E Web API
  with backoff. entsoe-py only retried broken connections, so one 599 for the
  Austrian load forecast failed the whole `load_forecast_versions` run
  (intern, 2026-11-27). Error messages and urllib3 retry warnings show
  `securityToken=***` instead of the API token.

## 1.6.0 (2026-11-20)

- `open_meteo` can keep an archive of past forecasts in
  `open_meteo.previous_day_forecast`: the ICON forecasts issued 1 and 2 days
  ahead, from early 2024, for the countries in `archive_countries` (off by
  default). It gives the price forecast a weather history to learn from.
- `pypsa_technology_data` ends as skipped instead of failed when the GitHub
  API rate limit (60 requests per hour and IP address) is used up.
- `energyforecast` now uses the retrying crawler HTTP session. One run failed
  on a single "Network is unreachable" and the 04:00 forecast was lost.
- `smard` no longer logs an ERROR on Sunday mornings when the chart file of
  the next week does not exist yet (HTTP 404 for a week that starts in the
  future). It logs INFO; a 404 for a past week is still an error.
- `open_meteo` no longer waits for hours when Open-Meteo answers 429 (call
  limit used up). urllib3 obeyed Open-Meteo's Retry-After of up to 11 hours,
  which blocked the following runs; now the run stops at once and logs the
  error.
- Crawler HTTP sessions also retry status 599 (gateway timeout). The ENTSO-E
  File Library returned it once for `listFolder`, which failed the hourly
  `entsoe_files` run.
- New crawlers: `tyndp_pecd` (hourly PECD capacity factors of TYNDP 2024,
  climate years 1982-2019, and TYNDP 2026, 30 weather scenarios per target
  year; CC BY 4.0), `pypsa_technology_data` (cost assumptions of every PyPSA
  technology-data release), `worldbank_commodities` (World Bank Pink Sheet
  monthly prices: coal, crude oil, natural gas, LNG and other commodities; CC
  BY 4.0) and `eex_eua_auctions` (EEX EU ETS auction results with the EUA
  clearing price; EEX terms forbid republication, so not for public
  dashboards). All start disabled.
- `eia`: the template has two jobs, `rto_hourly` (the previous default
  request) and `fuel_prices_daily` (daily Brent, WTI and Henry Hub spot prices
  with their full history). An existing `runtime/CRAWLER_CONFIG.yml` keeps its
  `eia` section; copy the jobs from `deploy/CRAWLER_CONFIG.yml` to use them.
- Day-ahead price forecast: weather from `open_meteo` as known at submission
  time (first run of the previous day), used once the kept runs cover the
  training year (about November 2027). Until then the forecast is unchanged.
- Day-ahead price forecast: one year of LEAR training days instead of 56 and
  the mean of LEAR and the EXAA price as point forecast. In a backtest
  (1 Oct - 10 Nov 2026) the daily RMSE fell from 18.4 to 17.0 EUR/MWh and the
  WIS of the Energy Arena quantiles from 9.0 to 8.2. A forecast run takes
  about 20 s longer and reads a year of prices from `entsoe_files`.
- Installation on Fedora (tested on Fedora 45): the host preparation takes
  Docker CE from its Fedora repository and skips EPEL and CRB; the installer
  installs Fedora's `ansible-core`, because the PyPI release of Ansible does
  not yet run on Fedora 45's Python 3.15.

## 1.5.0 (2026-11-08)

Clearer crawler names and one Open-Meteo crawler with much more data.

- Renamed crawlers (configuration section, schema, module, dashboard and
  documentation): `entsoe_fms` -> `entsoe_files` (gap filling
  `entsoe_files_gapfilled`, command `oeds-post gapfill entsoe-files`), `ninja`
  -> `renewables_ninja` (replaces the core crawler `ninja`),
  `power_system_data` -> `powerplantmatching` (table `powerplants`),
  `energy_forecast_crawler` -> `energyforecast`, `eurostat_crawler` ->
  `eurostat`.
- `open_meteo` replaces the former `open_meteo` (five German locations) and
  `weather_forecast` (15 cities, schema `weather`): DWD ICON forecasts on a
  1-degree grid over the ENTSO-E countries (667 land points), 15 hourly
  variables including wind at 120 m, country averages weighted by cell area.
  It keeps the newest run and the first run of each UTC day. Dashboards and
  the day-ahead price forecast read `open_meteo`. Its dashboard keeps the uid
  `open-meteo-forecasts` of the former `open_meteo` dashboard, so Grafana
  replaces it on update and removes the former weather dashboard.
- Update of an existing installation: `oeds-deploy.yml` stops the scheduler
  and the admin interface and runs `deploy/oeds_ops/rename_crawlers.py`, which
  renames the schemas, the `public.metadata` rows, the gap-filling records and
  the sections of the runtime `CRAWLER_CONFIG.yml`. An enabled
  `weather_forecast` enables `open_meteo`. The schema `weather` is left
  unchanged and can be dropped.
- `entsoe_files` downloads a file again after 60 s when the File Library
  returns it empty, instead of failing the run (seen once on 2026-11-07).

## 1.4.0 (2026-11-06)

Documentation, Energy Arena submission and fixes found in operation since 1.3.0.

- Documentation on Read the Docs (#34, #35):
  <https://open-energy-data-server-kit.readthedocs.io> builds the READMEs and
  new pages: `CRAWLER_CONFIG.yml` and one page per crawler (source, access
  keys, tables and keys, configuration).
- Energy Arena: `oeds-post submit energy-arena` submits the OEDS day-ahead
  price forecast (DE_LU, point and quantiles) to energy-arena.org. The new
  job `entsoe_api.energy_arena` (09:40 and 10:40 UTC, off by default) runs
  the forecast before the 12:00 Europe/Berlin deadline and submits it. The
  forecast additionally writes the quantiles 0.025 and 0.975. See
  `docs/energy_arena.md`. The job runs the forecast without backtest, so the
  submission is about four minutes earlier (#36, #37).
- Trading Hub (#38): reports that return only the running gas day
  (`AggregateImbalancePositions`, `PricesFlexibilityChargeIntraday`) keep their
  history; each run had deleted the whole 45-day window of the report.
- Retries (#31, #32): Netztransparenz retries reset connections for about
  four minutes and Open-Meteo (weather forecast) its "overloaded" answers,
  instead of failing the run.
- Deployment (#33): Grafana can be opened to the network
  (see `deploy/README.md`).

## 1.3.0 (2026-10-29)

Fixes found in operation since 1.2.0 and a new admin interface.

- Time zones (#24): ENTSO-E API query windows run from local midnight to
  local midnight; FMS watermarks are UTC whatever the session time zone;
  EPEX files with header times in the clock-change hour load; Netztransparenz
  slots that end on the next day keep the repeated hour; the price forecast
  delivers the whole local day on clock changes.
- Schedules are UTC (#23, #24): MaStR runs at 07:00 UTC, when the daily
  export is available; the ENTSO-E API jobs at 12:35 UTC.
- MaStR (#25, #28, #29): each table gets its right key (Ertuechtigungen
  `Id`, the operator change log none; a table without key is replaced per
  run instead of appended); the download page is retried like the download;
  the export is downloaded once and resumes after a broken connection, so
  `remotezip` is no longer needed.
- ENTSOG (#26): returned records are replaced by id, so long-valid firm
  technical capacities are neither duplicated nor deleted.
- Admin UI redesigned: the crawler overview is one table (status, schedule,
  next and last run as relative times), crawlers without a schedule are
  folded away; the crawler page has tabs for overview, runs, gapfill, price
  forecast and configuration; editor and dialogs use the same layout; dark
  mode follows the system. `ui.css` and `ui.js` replace `admin.css`.
- Admin UI in macOS style: a sidebar with navigation and the status filters
  (with counts), large titles, the crawlers as an inset list with name and
  schedule in two lines, segmented controls for tabs and schedule modes,
  switches for on/off settings and settings-style detail rows. CSS and JS
  are served with `Cache-Control: no-cache`, so browsers load the new
  stylesheet after an update.

## 1.2.0 (2026-10-24)

Streamlining without removing features in use; about 7,300 lines less (#17).

- Crawler pack: dead ENTSO-E FMS code and never-created table definitions
  removed; FMS unique constraints built from one key table (identical DDL);
  the localhost `main()` scripts removed; more crawlers write with COPY;
  `copy_insert` keeps empty strings (only `None` becomes NULL); ENTSOG, SMARD
  and FMS use `build_session`.
- Scheduler and admin: "Run once" uses the scheduler's runner (honours
  `run_post_scripts` and timeouts); the config is parsed once per page;
  the gapfill and price-forecast panels recognise the `oeds-post` commands;
  run logs are tailed from the end; per-data-item `lock_keys`, scheduling
  indirection, dead code and unused CSS removed.
- Post-processing: the four dashboard generator scripts removed (the JSON
  files are the source); unused gapfill extensions removed; the gapfiller
  lives in `oeds_gapfill`; price-forecast backends share their code and
  load inputs on one connection. Outputs are unchanged.
- Deployment: one `group_vars/all.yml` instead of `*_effective` variables
  (an `oeds_data_root` override now reaches the backup playbooks); one
  crawler image `oeds-crawler:local` for scheduler and admin; only missing
  images are pulled; no second package run; facts gathered only where needed;
  ownership repaired only under `logs/`; uninstall removes the real backup
  directory; `compose.test.yml` and `smoke_lib.sh` removed.

Decided removals and changes, about 3,200 lines less (#18):

- Admin: the Gapfill Tests page and the in-process special actions
  (weather window, Eurostat range, ENTSO-E targeted run and backfill) are
  removed; the gapfill panel keeps exactly one post-run step, validates its
  fields and shows the last gapfill run; the dashboard and crawler pages
  show scheduler runs and whether a crawler is running (PostgreSQL lock).
- `oeds-post` is a plain dispatcher for its four commands; `--list`,
  `--print-command`, `--json`, `--from-script` and `--migrate-config` are gone.
- The price forecast uses only the upstream LEAR model; the ridge fallback,
  `--model-backend`, `--upstream-repo-path` and `OEDS_PRICE_FORECAST_BACKEND`
  are removed. The GloHydroRes import script is removed.
- Gapfill scores all donor candidates at once: 87 s to 0.4 s on an 8-week
  test series, identical filled values.
- ENTSO-E FMS upserts through COPY and one `INSERT … ON CONFLICT` (shared
  `copy_upsert` with EPEX) and no longer reloads the PyPSA power plant list
  every run; the availability map reads `power_system_data.powersystemdata`.
- Deployment: no core-only install (scheduler and admin always installed);
  Ansible always runs on the VM, with one committed `inventory.yml`; the
  installer's sample-data options are removed; installation is documented
  in `deploy/README.md`, operations in `deploy/playbooks/README.md`. The
  dashboard "ENTSO-E – Power plants and availability" is provisioned.

Configuration template:

- The ENTSO-E FMS jobs load outages, installed capacity and generation per
  production unit, which the availability map and its dashboard need; the
  job `initial_unit_data` loads their history once (#19, #20).

## 1.1.0 (2026-10-23)

- Installer and updates build the new images in `repo.next/` while the
  running services continue, retry once with an empty build cache, and then
  replace only the changed containers (`up -d`, no `down`). A failed build
  leaves the old services running. The database dump before an update is
  off by default (`--backup` / `oeds_backup_before_update=true`); the update
  waits up to 15 minutes for running crawls (#15).
- One deployment playbook, `oeds-deploy.yml`, replaces `oeds-docker-config.yml`,
  `oeds-update.yml`, `oeds-update-crawlers.yml` and the `tasks/` files; an
  update is a rerun of `oeds-install-crawlers.yml`. The source is always the
  checkout at `oeds_repo_local_src` (the `git` and `local_archive` modes and
  `oeds_update_docker_packages` are removed; use `oeds_package_state=latest`).
  The installer no longer runs the smoke test a second time (#15).
- `copy_insert` writes whole floats as integers, so COPY accepts them in
  bigint columns (#14).

## 1.0.0 (2026-10-22)

First release of the merged repository; the archived module repositories end
here.

- Core crawlers: the pinned `oeds-core` installs `oeds.crawler`, its data
  files and the extra `oeds[crawlers]`; `oeds-crawl` and the scheduler run core
  crawlers when no crawler-pack entry point has the name (#11, #12).
- Crawlers: Trading Hub Europe DataExport API, Copernicus zipped NetCDF (#4);
  EPEX skips unchanged files and upserts through COPY, COPY inserts for MaStR,
  ENTSOG, ninja and DWD, price forecast skips incomplete training days (#5);
  faster MaStR XML parsing and longer download retries (#7); the OSM power
  crawler is removed because Overpass blocks automated clients (#8). Earlier:
  EPEX SFTP reconnects, Netztransparenz Hochrechnung paths (#2), ENTSO-E FMS
  parsing, conditional upserts and UpdateTime indexes (#3).
- Grafana: one dashboard per crawler in `Crawlers/` and cross-source views in
  `Analyses/`; `check_dashboards.py --all` queries every provisioned panel
  (#6, #9).
- Deployment: install and update stop scheduler and admin before the database
  (#10).
- Workspace and image (#1):

- Merge oeds-crawler-pack, oeds-scheduler-ui, oeds-post-scripts and
  oeds-deployment into this repository (`git subtree`, history preserved) as
  one `uv` workspace: `packages/crawler-pack`, `packages/scheduler`,
  `packages/post` and `deploy/`. One root `uv.lock` replaces the three
  per-package lock files, `deploy/docker/requirements.lock` and
  `constraints.txt`; the SQLAlchemy `<2.1`, pandas `<4` and numpy `<3` limits
  are `[tool.uv] constraint-dependencies`. The `oeds` core revision
  (13b508d) is pinned once in the root `[tool.uv.sources]`; the scheduler
  declares its dependency on the crawler pack, the post-scripts declare it as
  the optional extra `backfill`.
- Remove `compatibility.yml`, `tools/assemble_workspace.py`,
  `tools/update_requirements_lock.sh`, `compose.modular.yml` and the
  assembled `modular_repos/` workspace. The deployment installs this
  repository directly: `/open_energy_data_server/repo` is a copy of the clone,
  Compose runs from `repo/deploy`, the runtime config is seeded from
  `deploy/CRAWLER_CONFIG.yml` and the post-processing SQL comes from
  `packages/post/scripts/lib/`. The default repository URL is
  `https://github.com/johannesschuhmacher/oeds-kit.git`; `git` source mode
  clones into `repo/` itself (no `deployment-source/` checkout).
- Rebuild the runtime image in two stages: a builder runs `uv sync --frozen`
  from the lock (third-party dependencies in one layer, the three packages in
  the next) and the `runtime` stage copies only `/app/.venv`, so
  `build-essential` is gone. The former `core`/`crawlers`/`post` targets are
  replaced by the single `runtime` target; `tests/integration.py` keeps its
  layer arguments and runs them all in that image.
- Installer: `bash deploy/tools/oeds_clean_install_from_git.sh` clones
  oeds-kit (`--repo-url`, `--ref`) and runs the playbooks from
  `deploy/playbooks`; no assembly step.
- One GitHub Actions workflow: package and deployment tests, compile and
  syntax checks, a build of the runtime image with the offline crawler test
  against TimescaleDB, and an Ansible syntax check.
