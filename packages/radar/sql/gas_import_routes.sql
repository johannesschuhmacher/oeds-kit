-- SPDX-FileCopyrightText: Frederik Eickenbusch
--
-- SPDX-License-Identifier: AGPL-3.0-or-later

-- Gas import routes per country from ENTSOG (map "Gas import routes").
-- Import = cross-border entry from a Transmission system of another country into a
-- Transmission system (entsog.interconnections). The map counts no LNG terminals, storage,
-- production or distribution (LNG: see radar.v_lng_utilisation); radar.gas_entries also
-- returns LNG, production and storage entries for the gas origin model.
-- Units: ENTSOG reports kWh/h; all outputs are GWh/d (kWh/h * 24 / 1e6).
--
-- Functions instead of views: the time window filters entsog.physical_flow on its
-- periodfrom index; a view would scan the whole table (~14 million rows) per panel.

CREATE SCHEMA IF NOT EXISTS radar;

-- Approximate marker anchor per ENTSOG country key (lat, lon), not a precise centroid.
-- Large non-EU suppliers are anchored at their gas-relevant part (e.g. DZ/LY coast,
-- RU at Moscow) so markers stay near Europe.
CREATE OR REPLACE VIEW radar.cfg_country_location AS
SELECT country, lat, lon
FROM (VALUES
    ('AL', 41.15, 20.17), ('AT', 47.59, 14.12), ('BA', 44.17, 17.79), ('BE', 50.64, 4.66),
    ('BG', 42.77, 25.23), ('BY', 53.71, 27.95), ('CH', 46.80, 8.23), ('CZ', 49.80, 15.47),
    ('DE', 51.17, 10.45), ('DK', 56.00, 9.50), ('DZ', 35.50, 3.00), ('EE', 58.70, 25.50),
    ('ES', 40.40, -3.70), ('FI', 61.50, 25.00), ('FR', 46.60, 2.40), ('GR', 39.20, 22.00),
    ('HR', 45.10, 15.50), ('HU', 47.16, 19.50), ('IE', 53.20, -8.00), ('IT', 42.80, 12.60),
    ('LT', 55.20, 23.90), ('LU', 49.80, 6.10), ('LV', 56.90, 24.60), ('LY', 32.50, 13.00),
    ('MA', 33.50, -6.00), ('MD', 47.20, 28.50), ('MK', 41.60, 21.70), ('NL', 52.20, 5.50),
    ('NO', 60.50, 8.50), ('PL', 52.10, 19.40), ('PT', 39.60, -8.00), ('RO', 45.90, 24.97),
    ('RS', 44.00, 20.90), ('RU', 55.75, 37.60), ('SI', 46.15, 14.99), ('SK', 48.70, 19.70),
    ('SM', 43.94, 12.46), ('TR', 40.50, 30.50), ('UA', 49.00, 31.40), ('UK', 52.80, -1.60)
) AS t (country, lat, lon);

-- One row per entry point and operator into a Transmission system, with mean flow over
-- [p_from, p_to) and the firm technical capacity valid at p_to. kind:
--   pipeline   cross-border from another country's Transmission system
--   lng        from an LNG terminal
--   production from domestic production
--   storage    from a storage facility (withdrawal)
-- Used by the import map (kind = pipeline) and by the gas origin model (gas_origin.sql).
-- Not counted: entries straight into distribution grids, and flows between Transmission
-- systems inside one country (a country is one node).
CREATE OR REPLACE FUNCTION radar.gas_entries(p_from timestamptz, p_to timestamptz)
RETURNS TABLE (
    kind text, country text, from_country text, pointkey text, pointlabel text, operatorkey text,
    flow_gwh_d double precision, hours_with_flow int, cap_gwh_d double precision,
    flow_duplicate boolean
)
LANGUAGE sql STABLE AS $$
WITH ip AS (
    SELECT DISTINCT
           CASE i.frominfrastructuretypelabel
               WHEN 'Transmission' THEN 'pipeline' WHEN 'LNG Terminals' THEN 'lng'
               WHEN 'Production' THEN 'production' WHEN 'Storage' THEN 'storage' END AS kind,
           i.tocountrykey AS country, i.fromcountrykey AS from_country,
           i.topointkey AS pointkey, i.pointlabel, i.tooperatorkey AS operatorkey
    FROM entsog.interconnections i
    WHERE i.toinfrastructuretypelabel = 'Transmission'
      AND (i.frominfrastructuretypelabel IN ('LNG Terminals', 'Production', 'Storage')
           OR (i.frominfrastructuretypelabel = 'Transmission' AND i.fromcountrykey <> i.tocountrykey))
),
-- ponytail: ENTSOG's hasvirtualpoint flag is unreliable (Waidhaus has VIP Waidhaus but
-- flag false), so a route with any "VIP " point keeps only its VIP points. Physical points
-- outside a VIP on such a route are dropped; replace with a point-to-VIP mapping if that matters.
sel AS (
    SELECT ip.* FROM ip
    WHERE ip.pointlabel LIKE 'VIP %'
       OR NOT EXISTS (SELECT 1 FROM ip v
                      WHERE v.kind = ip.kind AND v.country = ip.country
                        AND v.from_country = ip.from_country AND v.pointlabel LIKE 'VIP %')
),
flow AS (
    SELECT f.pointkey, f.operatorkey,
           -- Assumption: hours without a report are missing data, not zero flow, so the
           -- mean runs over hours with data only.
           avg(f.value) * 24 / 1e6 AS flow_gwh_d,
           count(*)::int AS hours_with_flow
    FROM entsog.physical_flow f
    WHERE f.directionkey = 'entry' AND f.periodfrom >= p_from AND f.periodfrom < p_to
      -- ponytail: plausibility cap against reporting errors (Kiskundorozsma-2 RS -> HU, week of
      -- 2026-11-30: up to 9.1e11 kWh/h, normally ~1e7). 1.5e8 kWh/h = 3,600 GWh/d, about twice
      -- the largest single European entry point. Moderate errors below the cap pass.
      -- Applies to all kinds (pipeline, lng, production, storage).
      AND f.value <= 1.5e8
    GROUP BY 1, 2
),
pts AS (
    SELECT s.kind, s.country, s.from_country, s.pointkey, s.pointlabel, s.operatorkey,
           fl.flow_gwh_d, fl.hours_with_flow,
           (SELECT ft.value * 24 / 1e6
            FROM entsog.firm_technical ft
            WHERE ft.pointkey = s.pointkey AND ft.operatorkey = s.operatorkey
              AND ft.directionkey = 'entry'
              AND ft.periodfrom < p_to AND ft.periodto >= p_to
            ORDER BY ft.lastupdatedatetime DESC
            LIMIT 1) AS cap_gwh_d
    FROM sel s
    LEFT JOIN flow fl USING (pointkey, operatorkey)
)
-- ponytail: double-reported flows, heuristic only (checked on Dornum, 2026-12-23):
-- (a) operators sharing one point name each report the whole point's flow (Dornum OGE
--     744 GWh/d, GUD 751 GWh/d against firm capacities 417 and 153) -> only the highest counts;
-- (b) a second point repeats a series exactly (Dornum GASPOOL = ITP-00126, 120/120 hours)
--     -> an identical mean flow > 0 on the same route counts once.
-- Undercounts if operators of one point carry separate shares. Upgrade: flow per point
-- from ENTSOG's aggregated data, if that gets crawled. Checked on pipeline points only;
-- applied unchecked to lng, production and storage entries.
SELECT pts.*,
       coalesce(flow_gwh_d > 0 AND (
           row_number() OVER (PARTITION BY kind, country, from_country, pointlabel
                              ORDER BY flow_gwh_d DESC NULLS LAST, operatorkey) > 1
        OR row_number() OVER (PARTITION BY kind, country, from_country, round(flow_gwh_d::numeric, 3)
                              ORDER BY pointkey, operatorkey) > 1), false) AS flow_duplicate
FROM pts
$$;

-- Cross-border pipeline entries only (import map).
CREATE OR REPLACE FUNCTION radar.gas_import_points(p_from timestamptz, p_to timestamptz)
RETURNS TABLE (
    country text, from_country text, pointkey text, pointlabel text, operatorkey text,
    flow_gwh_d double precision, hours_with_flow int, cap_gwh_d double precision,
    flow_duplicate boolean
)
LANGUAGE sql STABLE AS $$
SELECT country, from_country, pointkey, pointlabel, operatorkey,
       flow_gwh_d, hours_with_flow, cap_gwh_d, flow_duplicate
FROM radar.gas_entries(p_from, p_to)
WHERE kind = 'pipeline'
$$;

-- One row per route (from_country -> country). Marker sits at the exporting country's anchor:
-- every exporter has its own position, so markers of one importer never coincide.
-- utilisation_pct only uses points that
-- have a firm capacity; > 100 is kept (data issue or interruptible capacity), never capped.
CREATE OR REPLACE FUNCTION radar.gas_import_routes(p_from timestamptz, p_to timestamptz)
RETURNS TABLE (
    country text, from_country text, lat double precision, lon double precision,
    cap_gwh_d double precision, flow_gwh_d double precision, utilisation_pct double precision,
    n_points int, n_points_without_capacity int
)
LANGUAGE sql STABLE AS $$
SELECT p.country, p.from_country, f.lat::double precision, f.lon::double precision,
       sum(p.cap_gwh_d),
       sum(p.flow_gwh_d) FILTER (WHERE NOT p.flow_duplicate),
       100 * sum(p.flow_gwh_d) FILTER (WHERE NOT p.flow_duplicate AND p.cap_gwh_d IS NOT NULL)
           / nullif(sum(p.cap_gwh_d), 0),
       count(*)::int,
       count(*) FILTER (WHERE p.cap_gwh_d IS NULL)::int
FROM radar.gas_import_points(p_from, p_to) p
LEFT JOIN radar.cfg_country_location f ON f.country = p.from_country
GROUP BY p.country, p.from_country, f.lat, f.lon
$$;
