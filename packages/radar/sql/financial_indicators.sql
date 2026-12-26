-- SPDX-FileCopyrightText: Frederik Eickenbusch
--
-- SPDX-License-Identifier: AGPL-3.0-or-later

-- Financial indicators of the energy supply situation ("Radar – Finanzielle Indikatoren").
-- Current state only: plain views, no forecast. Three questions:
--   1. Is the market tense?       price change over 4 weeks and price level vs. the last 2 years
--   2. One area or supra-regional? share of tense areas, distance to the median of the other areas
--   3. What may be behind it?      German gas flows next to the price: hints, not a diagnosis
--
-- Prices are daily means, smoothed over 7 days (dampens single hours and the weekend pattern).
-- Gas: THE daily average price at the German virtual trading point, as a proxy for TTF.

CREATE SCHEMA IF NOT EXISTS radar;

-- All parameters in one place. ASSUMPTIONS. The change and level limits were only compared with THE
-- gas prices since October 2021, knowing the price history: plausibility check, not a backtest.
CREATE OR REPLACE VIEW radar.cfg_fin AS
SELECT
    30::numeric  AS change_gelb_pct,    -- yellow from here: 7-day mean vs. the same 7 days 4 weeks earlier
    50::numeric  AS change_rot_pct,     -- red from here
    -23::numeric AS change_relief_pct,  -- relief from here down (mirror of +30 %: 1 / 1.3 - 1)
    10::numeric  AS gas_comove_pct,     -- gas counts as rising along from here
    0.60::numeric AS wide_share,        -- supra-regional from this share of rising areas
    6::int       AS min_areas,          -- fewer areas with current data -> no scope
    3::int       AS max_age_days,       -- older last day -> series is stale
    5::numeric   AS min_base_price,     -- EUR/MWh; lower comparison price -> no percentage
    80::numeric  AS level_elevated_pct, -- 7-day mean above this share of the days of the last 2 years
    90::numeric  AS level_high_pct,     -- tense from here, even if the price no longer rises
    365::int     AS level_min_days,     -- fewer past days -> no level
    -- Hints on gas flows. At 5 % the pipeline hint was on for 30 % of all days since 2021; these limits
    -- keep the 2022 Nord Stream cuts visible and are on for 1 to 16 % of the days, depending on the item.
    15::numeric  AS pipeline_drop_pct,  -- drop in 4 weeks, in % of the whole inflow (pipeline + LNG)
    5::numeric   AS lng_drop_pct,       -- same for LNG, lower because LNG is only a small part of the inflow
    15::numeric  AS demand_pct,         -- consumption above the same days of previous years
    20::numeric  AS storage_pct;        -- more injection / less withdrawal than usual, in % of usual consumption

-- Day-ahead price per market area and delivery day (Europe/Berlin), complete days only.
-- DE-LU and AT also publish the EXAA auction as sequence 2; other areas have a blank sequence.
CREATE OR REPLACE VIEW radar.stg_power_price_daily AS
SELECT
    a.area,
    (p."DateTime(UTC)" AT TIME ZONE 'Europe/Berlin')::date AS day,
    avg(p."Price[Currency/MWh]") AS price_eur_mwh
FROM entsoe_files."EnergyPrices" p
JOIN (VALUES
    ('DE-LU', 'DE-LU'), ('France (FR)', 'FR'), ('Austria (AT)', 'AT'), ('Netherlands (NL)', 'NL'),
    ('Belgium (BE)', 'BE'), ('IT-North', 'IT-Nord'), ('Poland (PL)', 'PL'), ('Czech Republic (CZ)', 'CZ'),
    ('Switzerland (CH)', 'CH'), ('Spain (ES)', 'ES'), ('DK1', 'DK1'), ('Hungary (HU)', 'HU')
) AS a (source_name, area) ON a.source_name = p."AreaDisplayName"
WHERE p."DateTime(UTC)" >= now() - interval '800 days'
  AND p."AreaTypeCode" = 'BZN'
  AND p."ContractType" = 'Day-ahead'
  AND p."Currency" = 'EUR'
  AND p."Sequence" IS DISTINCT FROM '2'
GROUP BY 1, 2
HAVING count(DISTINCT date_trunc('hour', p."DateTime(UTC)")) >= 23;  -- 23 hours on the spring DST day

CREATE OR REPLACE VIEW radar.stg_gas_price_daily AS
SELECT
    'Gas (THE)'::text AS area,
    gas_day AS day,
    avg(value) AS price_eur_mwh
FROM tradinghub.report_values
WHERE report_id = 'PricesEnergyImbalance'
  AND measure = 'VTPDailyAveragePrice'
  AND gas_day >= current_date - 800
GROUP BY gas_day;

-- German gas balance per gas day in GWh. Positive = into the German grid; consumption as a positive number.
-- Only finished days with the large sources reported. LNG is missing before the first terminal (December 2022).
-- The items do not add up to zero, above all in 2021/22: not every entry point is reported.
CREATE OR REPLACE VIEW radar.stg_gas_balance_daily AS
SELECT
    gas_day AS day,
    sum(value) FILTER (WHERE measure IN ('Nordstream', 'Norway', 'Netherlands', 'Belgium_Luxembourg', 'France')) AS pipeline_gwh,
    coalesce(sum(value) FILTER (WHERE measure = 'LNG_Terminals'), 0) AS lng_gwh,
    sum(value) FILTER (WHERE measure = 'Storage') AS storage_gwh,
    -sum(value) FILTER (WHERE measure IN ('Total_RLM', 'Total_SLP')) AS consumption_gwh
FROM tradinghub.report_values
WHERE report_id = 'MarketAreaMonitor'
  AND gas_day < current_date
GROUP BY gas_day
HAVING count(DISTINCT measure) FILTER (
    WHERE measure IN ('Norway', 'Netherlands', 'Belgium_Luxembourg', 'Storage', 'Total_RLM', 'Total_SLP')) = 6;

-- One row per series and day with the 7-day mean (NULL with fewer than 5 days).
CREATE OR REPLACE VIEW radar.ind_fin_daily AS
WITH prices AS (
    SELECT 'power'::text AS sector, area, day, price_eur_mwh FROM radar.stg_power_price_daily
    UNION ALL
    SELECT 'gas', area, day, price_eur_mwh FROM radar.stg_gas_price_daily
)
SELECT
    sector, area, day, price_eur_mwh,
    CASE WHEN count(*) OVER w >= 5 THEN avg(price_eur_mwh) OVER w END AS price_7d
FROM prices
WINDOW w AS (PARTITION BY area ORDER BY day RANGE BETWEEN interval '6 days' PRECEDING AND CURRENT ROW);

-- Current state per series, at its own last complete day.
CREATE OR REPLACE VIEW radar.ind_fin_status AS
WITH daily AS MATERIALIZED (
    SELECT * FROM radar.ind_fin_daily
), latest AS (
    SELECT DISTINCT ON (area) sector, area, day, price_7d FROM daily ORDER BY area, day DESC
), compared AS (
    SELECT
        l.sector, l.area, l.day, l.price_7d,
        (SELECT d.price_7d FROM daily d WHERE d.area = l.area AND d.day = l.day - 28) AS price_4w_ago,
        (SELECT CASE WHEN count(*) >= 60 THEN avg(d.price_eur_mwh) END
         FROM daily d WHERE d.area = l.area AND d.day BETWEEN l.day - 96 AND l.day - 7) AS price_90d
    FROM latest l
), pct AS (
    SELECT
        k.*,
        k.day < current_date - c.max_age_days AS is_stale,
        CASE WHEN k.price_4w_ago >= c.min_base_price THEN 100 * (k.price_7d / k.price_4w_ago - 1) END AS change_4w_pct,
        CASE WHEN k.price_90d >= c.min_base_price THEN 100 * (k.price_7d / k.price_90d - 1) END AS vs_90d_pct
    FROM compared k CROSS JOIN radar.cfg_fin c
), level AS (
    -- Share of the days of the last 2 years that were cheaper than the current 7-day mean.
    SELECT
        l.area,
        100.0 * count(*) FILTER (WHERE d.price_eur_mwh < l.price_7d) / count(*) AS level_pct,
        percentile_cont((SELECT level_high_pct / 100 FROM radar.cfg_fin)::float8)
            WITHIN GROUP (ORDER BY d.price_eur_mwh) AS level_high_price
    FROM latest l
    JOIN daily d ON d.area = l.area AND d.day BETWEEN l.day - 730 AND l.day - 1
    WHERE l.price_7d IS NOT NULL
    GROUP BY l.area
    HAVING count(*) >= (SELECT level_min_days FROM radar.cfg_fin)
)
SELECT
    p.*,
    CASE
        WHEN p.is_stale OR p.change_4w_pct IS NULL THEN 'keine Daten'
        WHEN p.change_4w_pct >= c.change_rot_pct THEN 'rot'
        WHEN p.change_4w_pct >= c.change_gelb_pct THEN 'gelb'
        WHEN p.change_4w_pct <= c.change_relief_pct THEN 'Entspannung'
        ELSE 'normal'
    END AS status,
    v.level_pct,
    v.level_high_price,
    -- Distance to the median of the other areas with current data (power only), EUR/MWh.
    p.price_7d - (
        SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY o.price_7d)
        FROM pct o WHERE p.sector = 'power' AND o.sector = 'power' AND o.area <> p.area AND NOT o.is_stale
    ) AS vs_median_eur,
    CASE
        WHEN p.is_stale OR p.change_4w_pct IS NULL OR v.level_pct IS NULL THEN 'keine Daten'
        WHEN p.change_4w_pct >= c.change_gelb_pct OR v.level_pct >= c.level_high_pct THEN 'angespannt'
        WHEN v.level_pct >= c.level_elevated_pct THEN 'erhöht'
        ELSE 'unauffällig'
    END AS situation
FROM pct p
LEFT JOIN level v USING (area)
CROSS JOIN radar.cfg_fin c;

-- One area or supra-regional? One row. Counts tense areas: fast rise or high level.
CREATE OR REPLACE VIEW radar.ind_fin_scope AS
WITH s AS MATERIALIZED (
    SELECT * FROM radar.ind_fin_status WHERE situation <> 'keine Daten'
), n AS (
    SELECT
        count(*) FILTER (WHERE sector = 'power') AS n_areas,
        count(*) FILTER (WHERE sector = 'power' AND status IN ('gelb', 'rot')) AS n_rising,
        count(*) FILTER (WHERE sector = 'power' AND status = 'Entspannung') AS n_relief,
        string_agg(area, ', ' ORDER BY change_4w_pct DESC)
            FILTER (WHERE sector = 'power' AND status IN ('gelb', 'rot')) AS rising_areas,
        max(change_4w_pct) FILTER (WHERE sector = 'gas') AS gas_change_4w_pct,
        count(*) FILTER (WHERE sector = 'power' AND situation = 'angespannt') AS n_tense,
        max(situation) FILTER (WHERE sector = 'gas') AS gas_situation
    FROM s
)
SELECT
    n.n_areas, n.n_rising, n.n_relief, n.rising_areas, n.gas_change_4w_pct,
    CASE
        WHEN n.n_areas < c.min_areas THEN 'keine Daten'
        WHEN n.n_tense = 0 THEN 'unauffällig'
        WHEN n.n_tense = 1 THEN 'Einzelphänomen'
        WHEN n.n_tense >= c.wide_share * n.n_areas THEN 'überregional'
        ELSE 'regional'
    END AS scope,
    CASE
        WHEN n.n_areas < c.min_areas OR n.gas_situation IS NULL THEN 'keine Daten'
        WHEN n.n_tense = 0 THEN 'unauffällig'
        WHEN n.gas_situation = 'angespannt' OR n.gas_change_4w_pct >= c.gas_comove_pct THEN 'Gas auch angespannt'
        ELSE 'stromspezifisch'
    END AS driver,
    n.n_tense
FROM n CROSS JOIN radar.cfg_fin c;

-- German gas flows as 7-day means (NULL with fewer than 5 days), with the values they are compared with:
-- inflows 4 weeks earlier, season-driven items on the same days of up to 3 previous years.
CREATE OR REPLACE VIEW radar.ind_fin_gas_flows AS
WITH smooth AS MATERIALIZED (
    SELECT
        day,
        CASE WHEN count(*) OVER w >= 5 THEN avg(pipeline_gwh) OVER w END AS pipeline_7d,
        CASE WHEN count(*) OVER w >= 5 THEN avg(lng_gwh) OVER w END AS lng_7d,
        CASE WHEN count(*) OVER w >= 5 THEN avg(storage_gwh) OVER w END AS storage_7d,
        CASE WHEN count(*) OVER w >= 5 THEN avg(consumption_gwh) OVER w END AS consumption_7d
    FROM radar.stg_gas_balance_daily
    WINDOW w AS (ORDER BY day RANGE BETWEEN interval '6 days' PRECEDING AND CURRENT ROW)
)
SELECT
    s.*,
    m.pipeline_7d AS pipeline_4w_ago,
    m.lng_7d AS lng_4w_ago,
    y.storage_usual,
    y.consumption_usual
FROM smooth s
LEFT JOIN smooth m ON m.day = s.day - 28
LEFT JOIN LATERAL (
    SELECT avg(p.storage_7d) AS storage_usual, avg(p.consumption_7d) AS consumption_usual
    FROM smooth p WHERE p.day IN (s.day - 364, s.day - 728, s.day - 1092)  -- same weekday
) y ON true;

-- Hints on the latest day, one row per item. Several hints can apply at once; none proves a cause.
CREATE OR REPLACE VIEW radar.ind_fin_gas_hints AS
WITH l AS (
    SELECT * FROM radar.ind_fin_gas_flows WHERE pipeline_7d IS NOT NULL ORDER BY day DESC LIMIT 1
), items AS (
    SELECT l.day, v.*
    FROM l CROSS JOIN radar.cfg_fin c
    CROSS JOIN LATERAL (VALUES
        (1, 'Pipeline-Zufluss', l.pipeline_7d, l.pipeline_4w_ago, 'vor 4 Wochen', 'weniger Pipelinegas',
         l.pipeline_7d - l.pipeline_4w_ago <= -c.pipeline_drop_pct / 100 * (l.pipeline_4w_ago + l.lng_4w_ago)),
        (2, 'LNG', l.lng_7d, l.lng_4w_ago, 'vor 4 Wochen', 'weniger LNG',
         l.lng_7d - l.lng_4w_ago <= -c.lng_drop_pct / 100 * (l.pipeline_4w_ago + l.lng_4w_ago)),
        (3, 'Verbrauch', l.consumption_7d, l.consumption_usual, 'gleiche Tage der 3 Vorjahre', 'mehr Verbrauch',
         l.consumption_7d - l.consumption_usual >= c.demand_pct / 100 * l.consumption_usual),
        (4, 'Speicher (+ Entnahme, − Einspeicherung)', l.storage_7d, l.storage_usual, 'gleiche Tage der 3 Vorjahre',
         'mehr Einspeicherung / weniger Entnahme',
         l.storage_7d - l.storage_usual <= -c.storage_pct / 100 * l.consumption_usual)
    ) AS v (sort, item, value_7d, reference, reference_label, hint_text, is_hit)
)
SELECT
    sort, item, day, value_7d, reference, reference_label, value_7d - reference AS difference,
    CASE
        WHEN is_hit IS NULL OR day < current_date - (SELECT max_age_days FROM radar.cfg_fin) THEN 'keine Daten'
        WHEN is_hit THEN hint_text
        ELSE 'unauffällig'
    END AS hint
FROM items;
