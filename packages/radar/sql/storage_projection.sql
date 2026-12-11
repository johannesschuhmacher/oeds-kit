-- SPDX-FileCopyrightText: Frederik Eickenbusch
--
-- SPDX-License-Identifier: AGPL-3.0-or-later

-- Gas storage projection (#78): analogue-year band, level-adjusted variant, persistence benchmark.
-- Written by `radar-storage-projection` (packages/radar/src/energy_radar/storage_projection.py).
-- Actuals: GIE AGSI in radar_gie (gas_in_storage and working_gas_volume in TWh).

CREATE SCHEMA IF NOT EXISTS radar;

CREATE TABLE IF NOT EXISTS radar.storage_projection (
    mode text NOT NULL,              -- live | backtest
    area text NOT NULL,              -- AGSI scope: EU, DE, AT, FR, IT, NL
    issue_date date NOT NULL,        -- when the projection is (or would have been) issued
    data_until date NOT NULL,        -- last gas day used; nothing later entered the projection
    method text NOT NULL,            -- persistence | analogue | analogue_adjusted
    gas_day date NOT NULL,
    horizon_days integer NOT NULL,   -- gas_day - data_until
    stock_min_twh double precision,
    stock_median_twh double precision,
    stock_max_twh double precision,
    analogue_years text NOT NULL,    -- gas years (Oct-Sep) behind the band, empty for persistence
    wgv_twh double precision,        -- working gas volume at data_until
    created_at timestamptz NOT NULL,
    PRIMARY KEY (mode, area, issue_date, method, gas_day)
);

-- Latest live projection per area, in % of working gas volume.
CREATE OR REPLACE VIEW radar.v_storage_projection AS
SELECT
    p.area,
    p.method,
    p.issue_date,
    p.data_until,
    p.gas_day,
    p.horizon_days,
    100 * p.stock_min_twh / NULLIF(p.wgv_twh, 0) AS fill_min_pct,
    100 * p.stock_median_twh / NULLIF(p.wgv_twh, 0) AS fill_median_pct,
    100 * p.stock_max_twh / NULLIF(p.wgv_twh, 0) AS fill_max_pct,
    p.stock_min_twh,
    p.stock_median_twh,
    p.stock_max_twh,
    p.analogue_years
FROM radar.storage_projection p
WHERE p.mode = 'live'
  AND p.issue_date = (
      SELECT max(l.issue_date) FROM radar.storage_projection l WHERE l.mode = 'live' AND l.area = p.area
  );

-- Projection vs actual at the evaluation targets: 7/30/90 days ahead, 1 February and 31 March.
-- Error = median - actual; inside_band = actual within [min, max].
CREATE OR REPLACE VIEW radar.v_storage_projection_error AS
SELECT
    p.mode,
    p.area,
    p.method,
    extract(year FROM p.issue_date - interval '9 months')::integer AS winter, -- gas year of the issue
    p.analogue_years,
    p.issue_date,
    p.data_until,
    p.gas_day,
    t.target,
    p.horizon_days,
    p.stock_min_twh,
    p.stock_median_twh,
    p.stock_max_twh,
    a.gas_in_storage AS actual_twh,
    p.stock_median_twh - a.gas_in_storage AS error_twh,
    100 * (p.stock_median_twh - a.gas_in_storage) / NULLIF(p.wgv_twh, 0) AS error_pct_pts,
    a.gas_in_storage BETWEEN p.stock_min_twh AND p.stock_max_twh AS inside_band
FROM radar.storage_projection p
CROSS JOIN LATERAL (VALUES
    (CASE WHEN p.horizon_days IN (7, 30, 90) THEN p.horizon_days || 'd' END),
    (CASE WHEN to_char(p.gas_day, 'MM-DD') = '02-01' THEN '1 Feb' END),
    (CASE WHEN to_char(p.gas_day, 'MM-DD') = '03-31' THEN '31 Mar' END)
) AS t(target)
JOIN radar_gie.daily_inventory a
  ON a.platform = 'agsi' AND a.scope = p.area AND a.gas_day_start = p.gas_day
WHERE t.target IS NOT NULL;

-- Backtest skill per winter, method and target. Analogue methods should beat persistence.
CREATE OR REPLACE VIEW radar.v_storage_projection_skill AS
SELECT
    mode,
    area,
    winter,
    method,
    target,
    count(*) AS n,
    avg(abs(error_pct_pts)) AS mae_pct_pts,
    avg(error_pct_pts) AS bias_pct_pts,
    avg(abs(error_twh)) AS mae_twh,
    100 * avg(inside_band::integer) AS coverage_pct
FROM radar.v_storage_projection_error
GROUP BY mode, area, winter, method, target;
