-- SPDX-FileCopyrightText: Lukas
--
-- SPDX-License-Identifier: AGPL-3.0-or-later

-- Gas storage extensions 2.1-2.3 ("Radar 3 – Gas", proposals by H. Pliefke, 12.12.2026).
-- NOT EVALUATED YET. Apply order: 3 of 3 (after 30_gas_indicators.sql).
-- Logic copied unchanged from the team's local database (sql/205_ind_gas_ext.sql).
-- Reads radar.ind_gas_daily, radar.stg_gas_storage_ext_daily and radar.cfg_* only.
--
-- Both indicator views are plain (not materialized) views on radar.ind_gas_daily; they are
-- current as soon as radar.ind_gas_daily is refreshed. No refresh of their own.

CREATE SCHEMA IF NOT EXISTS radar;

-- Parameters in exactly one place.
CREATE OR REPLACE VIEW radar.cfg_gas_ext AS
SELECT
    10::int   AS ref_window_years,       -- length of the reference window in gas years (default as in ind_gas_daily: 10)
    -- ASSUMPTION (proposal 2.2): storage filling obligations apply from 2022. Gas years up to
    -- 2020/21 therefore count as unregulated; 2021/22 is excluded as a transition year. The
    -- alternative reference therefore ends with gas year 2020 (= 2020/21). A setting, not a result.
    2020::int AS ref_alt_last_gas_year,
    7::int    AS percentile_window_days, -- +-days around the same day in the gas year; must match the
                                         -- fixed 7 in 30_gas_indicators.sql, otherwise the standard
                                         -- variant below deviates from ind_gas_daily
    30::int   AS status_window_days,     -- data quality: share of E/N in the last N gas days
    365::int  AS reach_display_cap_days; -- display cap of the reach (as in the panel "Reichweite in Tagen")

-- 2.1 + 2.3: data quality and reach at withdrawal capacity, one row per area and day.
-- reach_days (unchanged from ind_gas_daily): days until empty at the 7-day mean net withdrawal.
-- reach_days_capacity: days until empty if the reported maximum withdrawal rate were used
--   from today on. NULL when the capacity is missing or <= 0.
CREATE OR REPLACE VIEW radar.ind_gas_ext_daily AS
SELECT
    g.country,
    g.day,
    g.gas_year,
    g.full_pct,
    g.gas_in_storage_twh,
    g.net_withdrawal_7d_gwh_d,
    g.reach_days,
    s.status,
    s.withdrawal_capacity_gwh_d,
    s.injection_capacity_gwh_d,
    CASE WHEN s.withdrawal_capacity_gwh_d > 0
         THEN g.gas_in_storage_twh * 1000 / s.withdrawal_capacity_gwh_d
    END AS reach_days_capacity
FROM radar.ind_gas_daily g
LEFT JOIN radar.stg_gas_storage_ext_daily s
       ON s.country = g.country AND s.day = g.day;

-- 2.2: seasonal comparison with a configurable reference window. One row per area, day and variant.
--   ref_variant 'standard': gas years g-ref_window_years .. g-1 (with 10 identical to ind_gas_daily;
--                           a check that the same computation gives the same values).
--   ref_variant 'alt':      ref_window_years gas years ending with min(g-1, ref_alt_last_gas_year).
-- Formulas and thresholds exactly as in 30_gas_indicators.sql: one value per gas year and gas_doy
-- (28 Feb/29 Feb averaged); median on the same gas_doy; percentile over gas_doy +-percentile_window_days
-- (cyclic within the same gas year); fewer than min_hist_years reference years -> NULL; traffic
-- light from radar.cfg_gas_thresholds. No look-ahead: every reference year is < g.
-- Plain view: computed by index lookups on ind_gas_daily (country, day); filters on
-- country/day/ref_variant are pushed down. Always query with filters on country, day and ref_variant.
CREATE OR REPLACE VIEW radar.ind_gas_ref_daily AS
SELECT
    r.country,
    r.day,
    r.gas_year,
    r.gas_doy,
    r.full_pct,
    v.ref_variant,
    v.ref_last_gas_year - x.ref_window_years + 1             AS ref_first_gas_year,
    v.ref_last_gas_year,
    st.n_hist_years,
    CASE WHEN st.n_hist_years >= t.min_hist_years THEN st.hist_median_pct END
                                                             AS hist_median_pct,
    CASE WHEN st.n_hist_years >= t.min_hist_years
         THEN r.full_pct - st.hist_median_pct END            AS fill_gap_pp,
    CASE WHEN st.n_hist_years >= t.min_hist_years THEN st.fill_percentile END
                                                             AS fill_percentile,
    CASE WHEN st.n_hist_years >= t.min_hist_years THEN 1 - st.fill_percentile END
                                                             AS gas_stress,
    CASE
        WHEN st.n_hist_years < t.min_hist_years OR st.fill_percentile IS NULL THEN NULL
        WHEN 1 - st.fill_percentile >= t.gas_stress_rot  THEN 'rot'
        WHEN 1 - st.fill_percentile >= t.gas_stress_gelb THEN 'gelb'
        ELSE 'gruen'
    END                                                      AS gas_ampel
FROM radar.ind_gas_daily r
CROSS JOIN radar.cfg_gas_ext x
CROSS JOIN radar.cfg_gas_thresholds t
CROSS JOIN LATERAL (
    VALUES ('standard'::text, r.gas_year - 1),
           ('alt'::text,      least(r.gas_year - 1, x.ref_alt_last_gas_year))
) v(ref_variant, ref_last_gas_year)
CROSS JOIN LATERAL (
    SELECT
        count(yv.full_pct) FILTER (WHERE o.off = 0)                                   AS n_hist_years,
        (percentile_cont(0.5) WITHIN GROUP (ORDER BY yv.full_pct)
             FILTER (WHERE o.off = 0))::numeric                                       AS hist_median_pct,
        CASE WHEN r.full_pct IS NOT NULL THEN
            avg(CASE WHEN yv.full_pct <= r.full_pct THEN 1.0 ELSE 0.0 END)
                FILTER (WHERE yv.full_pct IS NOT NULL)
        END                                                                           AS fill_percentile
    FROM generate_series(v.ref_last_gas_year - x.ref_window_years + 1, v.ref_last_gas_year) y(gy)
    CROSS JOIN generate_series(-x.percentile_window_days, x.percentile_window_days) o(off)
    CROSS JOIN LATERAL (
        -- calendar day of (gas year gy, gas_doy) via the reference gas year 2001/02; "+1" covers
        -- 29 Feb (same gas_doy as 28 Feb), otherwise the gas_doy condition would drop it.
        SELECT date '2001-10-01' + ((r.gas_doy + o.off + 365) % 365) AS ref_day
    ) rd
    CROSS JOIN LATERAL (
        SELECT avg(h.full_pct) AS full_pct
        FROM radar.ind_gas_daily h
        WHERE h.country = r.country
          AND h.day BETWEEN make_date(
                    y.gy + CASE WHEN extract(month FROM rd.ref_day) >= 10 THEN 0 ELSE 1 END,
                    extract(month FROM rd.ref_day)::int,
                    extract(day FROM rd.ref_day)::int)
                AND make_date(
                    y.gy + CASE WHEN extract(month FROM rd.ref_day) >= 10 THEN 0 ELSE 1 END,
                    extract(month FROM rd.ref_day)::int,
                    extract(day FROM rd.ref_day)::int) + 1
          AND h.gas_doy = (r.gas_doy + o.off + 365) % 365
          AND h.gas_year = y.gy
    ) yv
) st;
