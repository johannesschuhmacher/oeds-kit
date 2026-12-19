-- SPDX-FileCopyrightText: Lukas
--
-- SPDX-License-Identifier: AGPL-3.0-or-later

-- Gas storage staging views of the Energy Radar dashboards ("Radar 3 – Gas").
-- Apply order: 1 of 3 (then 30_gas_indicators.sql, then 40_gas_indicators_ext.sql).
--
-- These are the only radar objects that read the source schemas. Everything above
-- (radar.ind_*, radar.cfg_*, the dashboard SQL) reads radar.stg_* only, so a change of
-- the source touches this file alone. Output columns and units are the same as in the
-- team's local database (TWh, GWh/d, %), so the indicator SQL and the dashboard JSON
-- are unchanged.
--
-- Source: GIE AGSI, country level, from two tables with identical columns:
--   radar_gie.daily_inventory      one-off snapshot (fetched 2026-12-03), from 2011-01-01
--   gie_agsi_alsi.daily_inventory  live crawler; full history for DE and EU only,
--                                  the other countries from 2026-11-14 on
-- Both are combined; for each area and gas day the most recently fetched row wins, so
-- the live crawler (newer revision) overrides the snapshot where both have the day.
-- AGSI revises past days; values can therefore change between fetches.
--
-- Coverage (checked 2026-12-15): DE, NL, IT, FR, AT and EU. ES is in neither table;
-- it appears here as soon as a source delivers it (the area filter already lists it).

CREATE SCHEMA IF NOT EXISTS radar;

-- One row per area and gas day, latest fetch, numeric like the local raw table.
CREATE OR REPLACE VIEW radar.stg_gie_agsi_daily AS
SELECT DISTINCT ON (s.scope, s.gas_day_start)
    s.scope                                AS country,    -- ISO2 or 'EU'
    s.gas_day_start                        AS day,
    s.gas_in_storage::numeric              AS gas_in_storage_twh,
    s.working_gas_volume::numeric          AS working_gas_volume_twh,
    s.full_pct::numeric                    AS full_pct,
    s.injection::numeric                   AS injection_gwh_d,
    s.withdrawal::numeric                  AS withdrawal_gwh_d,
    s.injection_capacity::numeric          AS injection_capacity_gwh_d,
    s.withdrawal_capacity::numeric         AS withdrawal_capacity_gwh_d,
    nullif(btrim(s.status), '')            AS status,     -- C confirmed, E estimated, N no data
    s.fetched_at
FROM (
    SELECT scope, code, gas_day_start, gas_in_storage, working_gas_volume, full_pct,
           injection, withdrawal, injection_capacity, withdrawal_capacity, status, fetched_at
    FROM gie_agsi_alsi.daily_inventory
    WHERE platform = 'agsi'
    UNION ALL
    SELECT scope, code, gas_day_start, gas_in_storage, working_gas_volume, full_pct,
           injection, withdrawal, injection_capacity, withdrawal_capacity, status, fetched_at
    FROM radar_gie.daily_inventory
    WHERE platform = 'agsi'
) AS s
-- Country/EU aggregate only, never company or facility rows (AGSI codes the EU row 'eu').
-- Constant lists instead of lower(code) = lower(scope): the planner estimates them from
-- column statistics; the expression form made it expect ~200 rows instead of ~40 000 and
-- choose nested loops in radar.ind_gas_daily (minutes instead of seconds).
WHERE s.scope IN ('DE', 'NL', 'IT', 'FR', 'ES', 'AT', 'EU')
  AND s.code IN ('DE', 'NL', 'IT', 'FR', 'ES', 'AT', 'eu', 'EU')
ORDER BY s.scope, s.gas_day_start, s.fetched_at DESC;

-- Same columns as the local radar.stg_gas_storage_daily.
CREATE OR REPLACE VIEW radar.stg_gas_storage_daily AS
SELECT
    country,
    day,
    gas_in_storage_twh,
    working_gas_volume_twh,
    full_pct,
    injection_gwh_d,
    withdrawal_gwh_d
FROM radar.stg_gie_agsi_daily;

-- Same columns as the local radar.stg_gas_storage_ext_daily (proposals 2.1 and 2.3).
-- withdrawal_capacity_gwh_d / injection_capacity_gwh_d: maximum daily rates reported by
-- AGSI. Values <= 0 are passed through; the indicators treat them as missing.
CREATE OR REPLACE VIEW radar.stg_gas_storage_ext_daily AS
SELECT
    country,
    day,
    status,
    withdrawal_capacity_gwh_d,
    injection_capacity_gwh_d
FROM radar.stg_gie_agsi_daily;
