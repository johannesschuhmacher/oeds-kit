-- SPDX-FileCopyrightText: Frederik Eickenbusch
--
-- SPDX-License-Identifier: AGPL-3.0-or-later

-- Gas import routes per country from ENTSOG (map "Gas import routes").
-- Import = cross-border entry from a Transmission system of another country into a
-- Transmission system (entsog.interconnections). LNG terminals, storage, production and
-- distribution are not counted (LNG: see radar.v_lng_utilisation).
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

-- One row per import point and operator (entry side) with mean flow over [p_from, p_to)
-- and the firm technical capacity valid at p_to.
CREATE OR REPLACE FUNCTION radar.gas_import_points(p_from timestamptz, p_to timestamptz)
RETURNS TABLE (
    country text, from_country text, pointkey text, pointlabel text, operatorkey text,
    flow_gwh_d double precision, hours_with_flow int, cap_gwh_d double precision,
    flow_duplicate boolean
)
LANGUAGE sql STABLE AS $$
WITH ip AS (
    SELECT DISTINCT i.tocountrykey AS country, i.fromcountrykey AS from_country,
           i.topointkey AS pointkey, i.pointlabel, i.tooperatorkey AS operatorkey
    FROM entsog.interconnections i
    WHERE i.frominfrastructuretypelabel = 'Transmission'
      AND i.toinfrastructuretypelabel = 'Transmission'
      AND i.fromcountrykey <> i.tocountrykey
),
-- ponytail: ENTSOG's hasvirtualpoint flag is unreliable (Waidhaus has VIP Waidhaus but
-- flag false), so a route with any "VIP " point keeps only its VIP points. Physical points
-- outside a VIP on such a route are dropped; replace with a point-to-VIP mapping if that matters.
sel AS (
    SELECT ip.* FROM ip
    WHERE ip.pointlabel LIKE 'VIP %'
       OR NOT EXISTS (SELECT 1 FROM ip v
                      WHERE v.country = ip.country AND v.from_country = ip.from_country
                        AND v.pointlabel LIKE 'VIP %')
),
flow AS (
    SELECT f.pointkey, f.operatorkey,
           avg(f.value) * 24 / 1e6 AS flow_gwh_d,   -- mean over hours with data
           count(*)::int AS hours_with_flow
    FROM entsog.physical_flow f
    WHERE f.directionkey = 'entry' AND f.periodfrom >= p_from AND f.periodfrom < p_to
    GROUP BY 1, 2
),
pts AS (
    SELECT s.country, s.from_country, s.pointkey, s.pointlabel, s.operatorkey,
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
-- from ENTSOG's aggregated data, if that gets crawled.
SELECT pts.*,
       coalesce(flow_gwh_d > 0 AND (
           row_number() OVER (PARTITION BY country, from_country, pointlabel
                              ORDER BY flow_gwh_d DESC NULLS LAST, operatorkey) > 1
        OR row_number() OVER (PARTITION BY country, from_country, round(flow_gwh_d::numeric, 3)
                              ORDER BY pointkey, operatorkey) > 1), false) AS flow_duplicate
FROM pts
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
