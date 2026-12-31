-- SPDX-FileCopyrightText: Frederik Eickenbusch
--
-- SPDX-License-Identifier: AGPL-3.0-or-later

-- Early warning for critically low gas storage ("Radar 3 – Gas"). Not a shortage warning.
-- Written by `oeds-post forecast gas-warning` (packages/post/scripts/run_gas_warning.py),
-- which holds the rule and its thresholds. Reads nothing from other radar objects.

CREATE SCHEMA IF NOT EXISTS radar;

-- One row per area and issue date (Mondays). Live rows are written once and never changed.
CREATE TABLE IF NOT EXISTS radar.gas_warning (
    mode text NOT NULL,                   -- live | backtest
    area text NOT NULL,                   -- AGSI area: DE, EU, AT, FR, IT, NL
    issue_date date NOT NULL,
    data_until date NOT NULL,             -- last gas day used
    fill_pct double precision,            -- % of working gas volume at data_until
    level text NOT NULL,                  -- none | watch | warning | off | no_data
    n_years integer NOT NULL,             -- past years replayed
    watch boolean NOT NULL,
    summer_warning boolean NOT NULL,
    winter_warning boolean NOT NULL,
    years_below_watch_line integer,       -- past years below 75 % on 1 Nov (May to Oct)
    pace_nov1_pct double precision,       -- level on 1 Nov at the 28-day pace
    years_below_winter_line integer,      -- past years below 30 % by 31 Mar (Oct to Mar)
    pace_winter_min_pct double precision, -- lowest winter level at the 28-day pace, may be < 0
    median_crossing_date date,            -- past-years median first below 30 %
    pace_crossing_date date,              -- 28-day pace first below 30 %
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (mode, area, issue_date)
);

-- Projected fill level in % per live issue date, clipped to 0..100.
CREATE TABLE IF NOT EXISTS radar.gas_projection (
    area text NOT NULL,
    issue_date date NOT NULL,
    gas_day date NOT NULL,
    pace_pct double precision NOT NULL,
    past_min_pct double precision NOT NULL,    -- lowest past year = stress path
    past_median_pct double precision NOT NULL,
    past_max_pct double precision NOT NULL,
    PRIMARY KEY (area, issue_date, gas_day)
);

-- Latest projection per area.
CREATE OR REPLACE VIEW radar.v_gas_projection AS
SELECT p.*, p.gas_day - p.issue_date AS days_ahead
FROM radar.gas_projection p
WHERE p.issue_date = (SELECT max(l.issue_date) FROM radar.gas_projection l WHERE l.area = p.area);

-- All warnings with the reason in words (German, for the dashboard).
CREATE OR REPLACE VIEW radar.v_gas_warning AS
SELECT
    w.*,
    w.mode = 'live' AND w.issue_date = max(w.issue_date) OVER (PARTITION BY w.mode, w.area)
        AS is_latest,
    current_date - w.issue_date > 8 AS is_stale,  -- a weekly run is missing
    concat_ws('; ',
        CASE WHEN w.years_below_winter_line IS NOT NULL
             THEN w.years_below_winter_line || ' von ' || w.n_years
                  || ' Vorjahren fallen bis 31. März unter 30 %' END,
        CASE WHEN w.pace_winter_min_pct IS NOT NULL
             THEN 'Tempo der letzten 28 Tage führt im Winter auf einen Tiefststand von '
                  || round(greatest(w.pace_winter_min_pct, 0)::numeric) || ' %' END,
        CASE WHEN w.years_below_watch_line IS NOT NULL
             THEN w.years_below_watch_line || ' von ' || w.n_years
                  || ' Vorjahren enden am 1. November unter 75 %' END,
        CASE WHEN w.pace_nov1_pct IS NOT NULL
             THEN 'Tempo der letzten 28 Tage führt am 1. November auf '
                  || round(least(greatest(w.pace_nov1_pct, 0), 100)::numeric) || ' %' END
    ) AS reason
FROM radar.gas_warning w;
