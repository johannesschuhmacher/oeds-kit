-- SPDX-FileCopyrightText: Lukas
--
-- SPDX-License-Identifier: AGPL-3.0-or-later

-- Power indicators per country and day ("Radar 3 – Strom"). Reads radar.stg_power_* only.
-- Apply order: 2 of 2 (after 50_power_staging.sql).
-- Logic copied unchanged from the team's local database (sql/210_ind_power.sql).
--
-- One row per country and day (driven by load). `complete` = load and the core generation
--   types (gas, solar, wind onshore, nuclear) each have >= complete_min_hours hours, and
--   flows exist. Shares, percentiles, norms and the traffic light are only set on complete
--   days, otherwise NULL. The latest day is typically incomplete.
-- Generation = REPORTED generation (ENTSO-E). Coverage differs from load by country and year
--   (e.g. DE gas under-reported 2015-17, IT ~80-88 %). Pumped storage: generation only.
-- No look-ahead: comparisons only use days BEFORE the day itself.
--   Seasonal (residual load, nuclear): same calendar day +-15 days in up to 5 previous years;
--   the most recent comparison day is about 350 days back.
--   Price percentile: all days of the 3 years strictly before the day.
-- Percentile = share of comparison values <= today's value (0..1).

CREATE SCHEMA IF NOT EXISTS radar;

-- Thresholds in exactly one place.
CREATE OR REPLACE VIEW radar.cfg_thresholds_power AS
SELECT
    0.10::float8 AS dunkelflaute_share,     -- wind+solar < 10 % of load -> dark doldrums day
    0.80::float8 AS power_stress_gelb,      -- yellow from here
    0.95::float8 AS power_stress_rot,       -- red from here
    23::int      AS complete_min_hours,     -- hours per day required for `complete`
    2::int       AS min_hist_years,         -- seasonal comparison from 2 previous years
    20::int      AS gas_share_min_days,     -- gas_share_30d from 20 complete days in the window
    365::int     AS price_min_hist_days,    -- price percentile from 365 comparison days
    0.01::float8 AS nuclear_norm_min_share; -- nuclear_vs_norm only if the norm > 1 % of load

-- Materialized: every day is compared with up to 155 (season) and ~1095 (price) earlier days.
-- Created once (IF NOT EXISTS); applying this file again neither drops nor refreshes it.
-- Refresh after the staging views (see packages/radar/README.md).
-- To change the definition: DROP MATERIALIZED VIEW radar.ind_power_daily, then apply this file.
CREATE MATERIALIZED VIEW IF NOT EXISTS radar.ind_power_daily AS
WITH cfg AS (
    SELECT * FROM radar.cfg_thresholds_power
),
gen AS (
    SELECT
        country,
        day,
        sum(mwh)                                                            AS gen_total_mwh,
        coalesce(sum(mwh) FILTER (WHERE production_type = 'Fossil Gas'), 0) AS gen_gas_mwh,
        coalesce(sum(mwh) FILTER (WHERE production_type IN ('Solar', 'Wind Onshore', 'Wind Offshore')), 0)
                                                                            AS gen_wind_solar_mwh,
        sum(mwh) FILTER (WHERE production_type = 'Nuclear')                 AS gen_nuclear_mwh,
        coalesce(sum(mwh) FILTER (WHERE production_type LIKE 'Hydro%'), 0)  AS gen_hydro_mwh,
        min(hours) FILTER (WHERE production_type IN ('Fossil Gas', 'Solar', 'Wind Onshore', 'Nuclear'))
                                                                            AS core_min_hours
    FROM radar.stg_power_generation_daily
    GROUP BY country, day
),
base AS (
    SELECT
        l.country,
        l.day,
        l.mwh            AS load_mwh,
        l.max_mw         AS load_max_mw,
        l.hours          AS load_hours,
        g.gen_total_mwh,
        g.gen_gas_mwh,
        g.gen_wind_solar_mwh,
        g.gen_nuclear_mwh,
        g.gen_hydro_mwh,
        g.core_min_hours AS gen_core_min_hours,
        f.import_mwh,
        f.export_mwh,
        p.mean_eur_mwh   AS price_mean,
        p.max_eur_mwh    AS price_max,
        p.min_eur_mwh    AS price_min,
        coalesce(l.hours >= cfg.complete_min_hours
                 AND g.core_min_hours >= cfg.complete_min_hours
                 AND g.gen_total_mwh > 0
                 AND l.mwh > 0
                 AND f.import_mwh IS NOT NULL, false) AS complete
    FROM radar.stg_power_load_daily l
    CROSS JOIN cfg
    LEFT JOIN gen g                         ON g.country = l.country AND g.day = l.day
    LEFT JOIN radar.stg_power_flows_daily f ON f.country = l.country AND f.day = l.day
    LEFT JOIN radar.stg_power_price_country_daily p ON p.country = l.country AND p.day = l.day
),
roll AS (
    SELECT
        b.*,
        b.load_mwh - b.gen_wind_solar_mwh AS residual_load_mwh,
        -- Ratio of sums over the complete days in day-29 .. day, so days with little
        -- reported generation do not dominate.
        sum(b.gen_gas_mwh) FILTER (WHERE b.complete) OVER w30
            / nullif(sum(b.gen_total_mwh) FILTER (WHERE b.complete) OVER w30, 0) AS gas_share_30d_raw,
        count(*) FILTER (WHERE b.complete) OVER w30 AS n_complete_30d,
        -- 0/NULL = no active nuclear fleet (any more)
        sum(b.gen_nuclear_mwh) OVER w365 AS nuclear_365d_mwh
    FROM base b
    WINDOW
        w30  AS (PARTITION BY b.country ORDER BY b.day RANGE BETWEEN INTERVAL '29 days' PRECEDING AND CURRENT ROW),
        w365 AS (PARTITION BY b.country ORDER BY b.day RANGE BETWEEN INTERVAL '364 days' PRECEDING AND CURRENT ROW)
),
hist_season AS (
    -- same season, previous years 1..5, complete days only
    SELECT
        r.country,
        r.day,
        count(DISTINCT k.k) AS n_hist_years,
        avg(CASE WHEN h.residual_load_mwh <= r.residual_load_mwh THEN 1.0::float8 ELSE 0.0::float8 END)
                                                                         AS residual_load_percentile,
        percentile_cont(0.5) WITHIN GROUP (ORDER BY h.residual_load_mwh) AS residual_load_norm_mwh,
        percentile_cont(0.5) WITHIN GROUP (ORDER BY h.gen_nuclear_mwh)   AS nuclear_norm_mwh
    FROM roll r
    CROSS JOIN generate_series(1, 5) AS k(k)
    CROSS JOIN generate_series(-15, 15) AS o(o)
    JOIN roll h
      ON h.country = r.country
     AND h.day = (r.day - make_interval(years => k.k))::date + o.o
    WHERE r.complete AND h.complete
    GROUP BY r.country, r.day
),
hist_price AS (
    -- all days of the 3 years strictly before the day
    SELECT
        r.country,
        r.day,
        count(*) AS n_price_hist_days,
        avg(CASE WHEN h.price_mean <= r.price_mean THEN 1.0::float8 ELSE 0.0::float8 END) AS price_percentile
    FROM base r
    CROSS JOIN generate_series(1, 1096) AS o(o)
    JOIN base h
      ON h.country = r.country
     AND h.day = r.day - o.o
    WHERE r.price_mean IS NOT NULL
      AND h.price_mean IS NOT NULL
      AND h.day >= (r.day - INTERVAL '3 years')::date
    GROUP BY r.country, r.day
),
ind AS (
    SELECT
        r.country,
        r.day,
        r.complete,
        r.load_hours,
        r.gen_core_min_hours,
        r.load_mwh,
        r.load_max_mw,
        r.gen_total_mwh,
        r.gen_gas_mwh,
        r.gen_wind_solar_mwh,
        r.gen_nuclear_mwh,
        r.gen_hydro_mwh,
        r.residual_load_mwh,
        r.import_mwh,
        r.export_mwh,
        r.import_mwh - r.export_mwh AS net_import_mwh,
        r.price_mean,
        r.price_max,
        r.price_min,
        -- reported generation / load (data quality, not an indicator)
        CASE WHEN r.complete THEN r.gen_total_mwh / r.load_mwh END AS gen_coverage,
        CASE WHEN r.complete THEN r.gen_gas_mwh / r.gen_total_mwh END AS gas_share,
        CASE WHEN r.n_complete_30d >= cfg.gas_share_min_days THEN r.gas_share_30d_raw END AS gas_share_30d,
        CASE WHEN r.complete THEN r.gen_wind_solar_mwh / r.load_mwh END AS wind_solar_share_of_load,
        CASE WHEN r.complete THEN (r.import_mwh - r.export_mwh) / r.load_mwh END AS import_dependence,
        hs.n_hist_years,
        CASE WHEN r.complete AND hs.n_hist_years >= cfg.min_hist_years
             THEN hs.residual_load_percentile END AS residual_load_percentile,
        CASE WHEN r.complete AND hs.n_hist_years >= cfg.min_hist_years
             THEN hs.residual_load_norm_mwh END AS residual_load_norm_mwh,
        -- NULL without nuclear power (IT, AT) and once none was reported for 365 days
        -- (DE from 2024-04-15; 0 between the phase-out on 2023-04-15 and then).
        CASE WHEN r.complete
              AND hs.n_hist_years >= cfg.min_hist_years
              AND coalesce(r.nuclear_365d_mwh, 0) > 0
              AND hs.nuclear_norm_mwh > cfg.nuclear_norm_min_share * r.load_mwh
             THEN coalesce(r.gen_nuclear_mwh, 0) / hs.nuclear_norm_mwh END AS nuclear_vs_norm,
        hp.n_price_hist_days,
        CASE WHEN hp.n_price_hist_days >= cfg.price_min_hist_days
             THEN hp.price_percentile END AS price_percentile,
        -- dark doldrums, daily proxy (no hourly view)
        CASE WHEN r.complete THEN r.gen_wind_solar_mwh < cfg.dunkelflaute_share * r.load_mwh END AS dunkelflaute
    FROM roll r
    CROSS JOIN cfg
    LEFT JOIN hist_season hs ON hs.country = r.country AND hs.day = r.day
    LEFT JOIN hist_price  hp ON hp.country = r.country AND hp.day = r.day
)
SELECT
    i.*,
    -- Maximum, not mean, of the physical and the market channel: one strained channel is
    -- enough. A mean would dilute e.g. August 2022 (record prices, low summer residual load).
    -- If one channel is missing, the other one counts.
    greatest(i.residual_load_percentile, i.price_percentile) AS power_stress,
    CASE
        WHEN greatest(i.residual_load_percentile, i.price_percentile) IS NULL THEN NULL
        WHEN greatest(i.residual_load_percentile, i.price_percentile) >= t.power_stress_rot  THEN 'rot'
        WHEN greatest(i.residual_load_percentile, i.price_percentile) >= t.power_stress_gelb THEN 'gelb'
        ELSE 'gruen'
    END AS power_ampel
FROM ind i
CROSS JOIN radar.cfg_thresholds_power t;

-- Fast (country, day) lookups and required for REFRESH ... CONCURRENTLY.
CREATE UNIQUE INDEX IF NOT EXISTS ind_power_daily_country_day ON radar.ind_power_daily (country, day);
