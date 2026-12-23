-- SPDX-FileCopyrightText: Frederik Eickenbusch
--
-- SPDX-License-Identifier: AGPL-3.0-or-later

-- Gas origin per country: proportional flow tracing over radar.gas_entries (gas_import_routes.sql,
-- apply that first). Written by `python -m energy_radar.gas_origin`
-- (packages/radar/src/energy_radar/gas_origin.py). Monthly, an estimate, not measured data.

CREATE SCHEMA IF NOT EXISTS radar;

-- Pipeline entries whose origin is known from the pipeline, not from the exporting country's mix.
-- to_country NULL = into any country. Assumptions from public pipeline facts, not from data:
-- review before relying on them. Applied to every month alike: changes of a route's origin
-- over time are not modelled. A row with to_country set overrides the NULL row for that route.
CREATE OR REPLACE VIEW radar.cfg_gas_external_origin AS
SELECT from_country, to_country, origin, note
FROM (VALUES
    ('NO', NULL, 'NO', 'Norwegian production (Europipe, Norpipe, Zeepipe, Franpipe, Langeled, Baltic Pipe)'),
    ('DZ', NULL, 'DZ', 'Algerian production (Transmed, Medgaz)'),
    ('LY', NULL, 'LY', 'Libyan production (Greenstream)'),
    ('RU', NULL, 'RU', 'Russian production'),
    ('BY', NULL, 'RU', 'Russian gas through Belarus'),
    ('AL', 'IT', 'AZ', 'TAP: Azerbaijani gas'),
    ('TR', 'GR', 'AZ', 'TANAP/TAP at Kipi: Azerbaijani gas'),
    ('TR', 'BG', 'RU', 'TurkStream at Strandzha 2: Russian gas'),
    ('RS', 'HU', 'RU', 'TurkStream via Serbia: Russian gas'),
    ('UA', NULL, 'unknown', 'Reverse flows from Ukraine, origin not traceable'),
    ('MA', NULL, 'unknown', 'Maghreb-Europe pipeline, origin not traceable')
) AS t (from_country, to_country, origin, note);

-- Origin mix per country and month. share: fraction of the gas entering the country (sums to 1);
-- retained_gwh_d: share * gas that stays in the country (inflow - exports to neighbours).
-- origin: a producing country code (own production or pipeline origin), 'LNG', 'storage'
-- (withdrawal; origin of the stored gas not traced) or 'unknown'.
CREATE TABLE IF NOT EXISTS radar.gas_origin_monthly (
    month date NOT NULL,
    country text NOT NULL,
    origin text NOT NULL,
    share double precision NOT NULL,
    retained_gwh_d double precision NOT NULL,
    created_at timestamptz NOT NULL,
    PRIMARY KEY (month, country, origin)
);

-- Balance per country and month (mean GWh/d), the quality check of the tracing.
-- unknown_gwh_d: exports exceeding all recorded inflows (missing entries or data errors),
-- added as origin 'unknown' so the node balances.
CREATE TABLE IF NOT EXISTS radar.gas_origin_balance_monthly (
    month date NOT NULL,
    country text NOT NULL,
    local_gwh_d double precision NOT NULL,    -- LNG + production + storage + external pipelines
    imports_gwh_d double precision NOT NULL,  -- from traced neighbours
    exports_gwh_d double precision NOT NULL,  -- to traced neighbours
    unknown_gwh_d double precision NOT NULL,
    retained_gwh_d double precision NOT NULL,
    created_at timestamptz NOT NULL,
    PRIMARY KEY (month, country)
);
