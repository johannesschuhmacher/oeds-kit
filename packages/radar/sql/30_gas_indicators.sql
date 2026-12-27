-- SPDX-FileCopyrightText: Lukas
--
-- SPDX-License-Identifier: AGPL-3.0-or-later

-- Gas storage indicators per area and gas day ("Radar 3 – Gas"). Reads radar.stg_gas_storage_daily only.
-- Apply order: 2 of 3 (after 20_gas_storage_staging.sql, before 40_gas_indicators_ext.sql).
-- Logic copied unchanged from the team's local database (sql/200_ind_gas.sql).
--
-- Gas year g: 1 Oct g .. 30 Sep g+1.
-- Day in gas year (gas_doy, 0..364): position of the calendar day (month/day) in the
--   reference gas year 2001/02 (no leap year). 29 February gets the index of 28 February;
--   every other day has the same index in every year. The dashboard's year comparison
--   uses the same rule.
-- History: ONLY the 10 previous gas years (g-10 .. g-1), never the current or a later
--   gas year -> no look-ahead.
-- Fewer than min_hist_years (3) previous years -> all comparison columns NULL.

CREATE SCHEMA IF NOT EXISTS radar;

-- Thresholds in exactly one place.
CREATE OR REPLACE VIEW radar.cfg_gas_thresholds AS
SELECT
    0.70::numeric AS gas_stress_gelb,   -- yellow from here: fill level below the 30th percentile of previous years
    0.90::numeric AS gas_stress_rot,    -- red from here:    fill level below the 10th percentile of previous years
    3::int        AS min_hist_years,    -- fewer previous years -> comparison NULL
    0.0005::numeric AS withdrawal_norm_min_share;  -- withdrawal_ratio only when the seasonal
                                        -- norm exceeds 0.05 % of the working gas volume per day

-- Materialized: fill_percentile compares every day with up to 150 values of previous years
-- (7 areas x 5800 days -> ~4 million comparisons, ~3 s). As a plain view this would be
-- recomputed on every dashboard query (window function and CTEs used several times
-- prevent filter push-down). With the (country, day) index panels take a few ms.
--
-- Created once (IF NOT EXISTS), like the materialized views of the post scripts; applying
-- this file again neither drops nor refreshes it. Refresh after new AGSI data:
--   REFRESH MATERIALIZED VIEW CONCURRENTLY radar.ind_gas_daily;
-- radar.ind_gas_ext_daily and radar.ind_gas_ref_daily are plain views on top of it and
-- need no refresh of their own.
-- To change the definition: DROP MATERIALIZED VIEW radar.ind_gas_daily CASCADE, then apply
-- this file and 40_gas_indicators_ext.sql again (CASCADE also drops those two views).
CREATE MATERIALIZED VIEW IF NOT EXISTS radar.ind_gas_daily AS
WITH base AS (
    SELECT
        s.country,
        s.day,
        s.full_pct,                     -- never capped, values > 100 are real
        s.gas_in_storage_twh,
        s.working_gas_volume_twh,
        s.injection_gwh_d,
        s.withdrawal_gwh_d,
        s.withdrawal_gwh_d - s.injection_gwh_d AS net_withdrawal_gwh_d,
        extract(year FROM s.day - interval '9 months')::int AS gas_year,
        make_date(
            CASE WHEN extract(month FROM s.day) >= 10 THEN 2001 ELSE 2002 END,
            extract(month FROM s.day)::int,
            CASE WHEN extract(month FROM s.day) = 2 AND extract(day FROM s.day) = 29
                 THEN 28 ELSE extract(day FROM s.day)::int END
        ) - date '2001-10-01' AS gas_doy
    FROM radar.stg_gas_storage_daily s
),
roll AS (
    -- 7-day mean of net withdrawal: today and the 6 days before (past only).
    SELECT b.*,
        CASE WHEN count(b.net_withdrawal_gwh_d) OVER w7 = 7
             THEN avg(b.net_withdrawal_gwh_d) OVER w7 END AS net_withdrawal_7d_gwh_d
    FROM base b
    WINDOW w7 AS (PARTITION BY b.country ORDER BY b.day ROWS BETWEEN 6 PRECEDING AND CURRENT ROW)
),
year_doy AS (
    -- one value per area, gas year and gas_doy (29 Feb and 28 Feb averaged)
    SELECT country, gas_year, gas_doy,
           avg(full_pct) AS full_pct,
           avg(net_withdrawal_7d_gwh_d) AS net_withdrawal_7d_gwh_d
    FROM roll
    GROUP BY country, gas_year, gas_doy
),
hist_exact AS (
    -- same day in the gas year, 10 previous gas years
    SELECT r.country, r.day,
        count(h.full_pct)                                                   AS n_hist_years,
        min(h.full_pct)                                                     AS hist_min_pct,
        percentile_cont(0.1) WITHIN GROUP (ORDER BY h.full_pct)::numeric             AS hist_p10_pct,
        percentile_cont(0.5) WITHIN GROUP (ORDER BY h.full_pct)::numeric             AS hist_median_pct,
        percentile_cont(0.9) WITHIN GROUP (ORDER BY h.full_pct)::numeric             AS hist_p90_pct,
        max(h.full_pct)                                                     AS hist_max_pct,
        percentile_cont(0.5) WITHIN GROUP (ORDER BY h.net_withdrawal_7d_gwh_d)::numeric AS hist_median_net_withdrawal_7d_gwh_d
    FROM roll r
    JOIN year_doy h
      ON h.country = r.country
     AND h.gas_doy = r.gas_doy
     AND h.gas_year BETWEEN r.gas_year - 10 AND r.gas_year - 1
    GROUP BY r.country, r.day
),
probe AS MATERIALIZED (
    -- 15 lookup keys per target day (gas_doy -7..+7, cyclic); materialized so the planner
    -- hash-joins on (country, win_doy) instead of a nested loop.
    SELECT r.country, r.day, r.gas_year, r.full_pct,
           (r.gas_doy + o.off + 365) % 365 AS win_doy
    FROM roll r
    CROSS JOIN generate_series(-7, 7) AS o(off)
    WHERE r.full_pct IS NOT NULL
),
hist_window AS (
    -- sample for fill_percentile: gas_doy +-7 days (cyclic across 30 Sep/1 Oct) in the
    -- 10 previous gas years, one value per gas year and day -> up to 150 values.
    SELECT p.country, p.day,
        avg(CASE WHEN h.full_pct <= p.full_pct THEN 1.0 ELSE 0.0 END) AS fill_percentile
    FROM probe p
    JOIN year_doy h
      ON h.country = p.country
     AND h.gas_doy = p.win_doy
     AND h.gas_year BETWEEN p.gas_year - 10 AND p.gas_year - 1
    WHERE h.full_pct IS NOT NULL
    GROUP BY p.country, p.day
)
SELECT
    r.country,
    r.day,
    r.gas_year,
    r.gas_doy,
    r.full_pct,
    r.gas_in_storage_twh,
    r.working_gas_volume_twh,
    r.injection_gwh_d,
    r.withdrawal_gwh_d,
    r.net_withdrawal_gwh_d,
    r.net_withdrawal_7d_gwh_d,
    c.n_hist_years,
    c.hist_min_pct,
    c.hist_p10_pct,
    c.hist_median_pct,
    c.hist_p90_pct,
    c.hist_max_pct,
    r.full_pct - c.hist_median_pct                         AS fill_gap_pp,
    c.fill_percentile,
    c.hist_median_net_withdrawal_7d_gwh_d,
    -- Ratio only in the withdrawal season: the norm must exceed withdrawal_norm_min_share x
    -- working gas volume per day. With a norm around 0 (season change) or < 0 (injection
    -- season) the ratio cannot be interpreted -> NULL.
    CASE WHEN c.hist_median_net_withdrawal_7d_gwh_d
              > t.withdrawal_norm_min_share * r.working_gas_volume_twh * 1000
         THEN r.net_withdrawal_7d_gwh_d / c.hist_median_net_withdrawal_7d_gwh_d
    END                                                    AS withdrawal_ratio,
    -- Reach: days until empty at the current 7-day withdrawal rate (1 TWh = 1000 GWh).
    CASE WHEN r.net_withdrawal_7d_gwh_d > 0
         THEN r.gas_in_storage_twh * 1000 / r.net_withdrawal_7d_gwh_d
    END                                                    AS reach_days,
    -- gas_stress = 1 - fill_percentile: share of previous-year values (same season, +-7 days,
    -- 10 previous years) that were HIGHER than today. 0 = fuller than ever, 1 = emptier than ever.
    1 - c.fill_percentile                                  AS gas_stress,
    CASE
        WHEN c.fill_percentile IS NULL              THEN NULL
        WHEN 1 - c.fill_percentile >= t.gas_stress_rot  THEN 'rot'
        WHEN 1 - c.fill_percentile >= t.gas_stress_gelb THEN 'gelb'
        ELSE 'gruen'
    END                                                    AS gas_ampel
FROM roll r
CROSS JOIN radar.cfg_gas_thresholds t
LEFT JOIN (
    -- comparison columns only with enough previous years, otherwise NULL
    SELECT e.*, w.fill_percentile
    FROM hist_exact e
    LEFT JOIN hist_window w ON w.country = e.country AND w.day = e.day
    WHERE e.n_hist_years >= (SELECT min_hist_years FROM radar.cfg_gas_thresholds)
) c ON c.country = r.country AND c.day = r.day;

-- Unique index: fast (country, day) lookups and required for REFRESH ... CONCURRENTLY.
CREATE UNIQUE INDEX IF NOT EXISTS ind_gas_daily_country_day ON radar.ind_gas_daily (country, day);
