-- SPDX-FileCopyrightText: Lukas
--
-- SPDX-License-Identifier: AGPL-3.0-or-later

-- Power staging of the Energy Radar dashboards ("Radar 3 – Strom").
-- Apply order: 1 of 2 (then 60_power_indicators.sql).
--
-- These are the only power objects that read the source schema entsoe_files.
-- radar.ind_power_daily and the dashboard read radar.stg_power_* only.
-- Columns: country = ISO2 (DE, NL, IT, FR, ES, AT), day = UTC calendar day, energy in MWh
-- per day, prices in EUR/MWh, hours = hours with data. History from 2015-01-01.
--
-- Every value is averaged per hour first (sources mix 15 and 60 minute rows), then
-- aggregated per day.
--
-- Materialized, because the sources are large (generation alone 14 GB) and shared: created
-- once (IF NOT EXISTS); applying this file again neither drops nor refreshes them. For the
-- refresh order see packages/radar/README.md.

CREATE SCHEMA IF NOT EXISTS radar;

CREATE MATERIALIZED VIEW IF NOT EXISTS radar.stg_power_generation_daily AS
WITH h AS (
    SELECT "AreaDisplayName" AS area,
           date_trunc('hour', "DateTime(UTC)", 'UTC') AS ts,
           "ProductionType" AS production_type,
           avg("ActualGenerationOutput[MW]") AS mw
    FROM entsoe_files."AggregatedGenerationPerType"
    WHERE "DateTime(UTC)" >= '2015-01-01 00:00+00'
      AND "AreaDisplayName" IN ('Germany (DE)', 'Netherlands (NL)', 'Italy (IT)',
                                'France (FR)', 'Spain (ES)', 'Austria (AT)')
    GROUP BY 1, 2, 3
)
SELECT
    substring(area FROM '\(([A-Z]{2})\)') AS country,   -- 'Germany (DE)' -> 'DE'
    (ts AT TIME ZONE 'UTC')::date         AS day,
    production_type::text                 AS production_type,
    sum(mw)                               AS mwh,       -- NULL when hours = 0
    count(mw)::int                        AS hours
FROM h
GROUP BY 1, 2, 3;

CREATE UNIQUE INDEX IF NOT EXISTS stg_power_generation_daily_key
    ON radar.stg_power_generation_daily (country, day, production_type);

CREATE MATERIALIZED VIEW IF NOT EXISTS radar.stg_power_load_daily AS
WITH h AS (
    SELECT "AreaDisplayName" AS area,
           date_trunc('hour', "DateTime(UTC)", 'UTC') AS ts,
           avg("TotalLoad[MW]") AS mw
    FROM entsoe_files."ActualTotalLoad"
    WHERE "DateTime(UTC)" >= '2015-01-01 00:00+00'
      AND "AreaDisplayName" IN ('Germany (DE)', 'Netherlands (NL)', 'Italy (IT)',
                                'France (FR)', 'Spain (ES)', 'Austria (AT)')
    GROUP BY 1, 2
)
SELECT
    substring(area FROM '\(([A-Z]{2})\)') AS country,
    (ts AT TIME ZONE 'UTC')::date         AS day,
    sum(mw)                               AS mwh,
    max(mw)                               AS max_mw,
    count(mw)::int                        AS hours
FROM h
GROUP BY 1, 2;

CREATE UNIQUE INDEX IF NOT EXISTS stg_power_load_daily_key
    ON radar.stg_power_load_daily (country, day);

-- Bidding zone -> country. DE and AT shared the zone DE-AT-LU until 2018-09-30; Italy has
-- several zones, IT-North is the reference. On the changeover day both zones exist (22 h and
-- 2 h): one row per country and day, the zone with more hours wins, then the newer zone (prio 1).
CREATE MATERIALIZED VIEW IF NOT EXISTS radar.stg_power_price_country_daily AS
WITH zone_map (zone, country, prio) AS (
    VALUES
        ('DE-LU',            'DE', 1),
        ('DE-AT-LU',         'DE', 2),
        ('Austria (AT)',     'AT', 1),
        ('DE-AT-LU',         'AT', 2),
        ('Netherlands (NL)', 'NL', 1),
        ('France (FR)',      'FR', 1),
        ('Spain (ES)',       'ES', 1),
        ('IT-North',         'IT', 1)
),
h AS (
    -- First auction only, otherwise a second auction would count twice. Sequence is a blank,
    -- not NULL, for zones with a single auction.
    SELECT "AreaDisplayName"::text AS zone,
           date_trunc('hour', "DateTime(UTC)", 'UTC') AS ts,
           avg("Price[Currency/MWh]") AS price
    FROM entsoe_files."EnergyPrices"
    WHERE "DateTime(UTC)" >= '2015-01-01 00:00+00'
      AND "AreaDisplayName" IN ('DE-LU', 'DE-AT-LU', 'Austria (AT)', 'Netherlands (NL)',
                                'France (FR)', 'Spain (ES)', 'IT-North')
      AND "ContractType" = 'Day-ahead'
      AND "Currency" = 'EUR'
      AND coalesce(nullif(btrim("Sequence"), ''), '1') = '1'
    GROUP BY 1, 2
),
d AS (
    SELECT zone,
           (ts AT TIME ZONE 'UTC')::date AS day,
           avg(price)        AS mean_eur_mwh,
           min(price)        AS min_eur_mwh,
           max(price)        AS max_eur_mwh,
           count(price)::int AS hours
    FROM h
    GROUP BY 1, 2
)
SELECT DISTINCT ON (m.country, d.day)
    m.country, d.day, d.mean_eur_mwh, d.min_eur_mwh, d.max_eur_mwh, d.hours, d.zone
FROM d
JOIN zone_map m ON m.zone = d.zone
ORDER BY m.country, d.day, d.hours DESC, m.prio;

CREATE UNIQUE INDEX IF NOT EXISTS stg_power_price_country_daily_key
    ON radar.stg_power_price_country_daily (country, day);

-- Physical cross-border flows, sum over all borders of a country. Only country-to-country
-- rows (CTY on both sides), otherwise bidding zone rows would count twice.
CREATE MATERIALIZED VIEW IF NOT EXISTS radar.stg_power_flows_daily AS
WITH areas (area) AS (
    VALUES ('Germany (DE)'), ('Netherlands (NL)'), ('Italy (IT)'),
           ('France (FR)'), ('Spain (ES)'), ('Austria (AT)')
),
h AS (
    SELECT "InAreaDisplayName" AS in_area,
           "OutAreaDisplayName" AS out_area,
           date_trunc('hour', "DateTime(UTC)", 'UTC') AS ts,
           avg("Flow[MW]") AS mw
    FROM entsoe_files."PhysicalFlows"
    WHERE "DateTime(UTC)" >= '2015-01-01 00:00+00'
      AND "InAreaTypeCode" LIKE '%CTY%'
      AND "OutAreaTypeCode" LIKE '%CTY%'
      AND ("InAreaDisplayName" IN (SELECT area FROM areas)
           OR "OutAreaDisplayName" IN (SELECT area FROM areas))
    GROUP BY 1, 2, 3
)
SELECT
    substring(a.area FROM '\(([A-Z]{2})\)')                AS country,
    (h.ts AT TIME ZONE 'UTC')::date                        AS day,
    coalesce(sum(h.mw) FILTER (WHERE h.in_area = a.area), 0)  AS import_mwh,
    coalesce(sum(h.mw) FILTER (WHERE h.out_area = a.area), 0) AS export_mwh
FROM h
JOIN areas a ON a.area IN (h.in_area, h.out_area)
GROUP BY 1, 2;

CREATE UNIQUE INDEX IF NOT EXISTS stg_power_flows_daily_key
    ON radar.stg_power_flows_daily (country, day);

-- Statistics for the planner: 60_power_indicators.sql is applied right after this file.
ANALYZE radar.stg_power_generation_daily;
ANALYZE radar.stg_power_load_daily;
ANALYZE radar.stg_power_price_country_daily;
ANALYZE radar.stg_power_flows_daily;
