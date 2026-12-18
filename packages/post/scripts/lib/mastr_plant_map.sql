-- SPDX-FileCopyrightText: Johannes Schuhmacher
--
-- SPDX-License-Identifier: AGPL-3.0-or-later

-- Large German power plants from the MaStR for the Germany map dashboard
-- (Analyses/germany_power_map.json). Run by scripts/refresh_mastr_plant_map.py
-- after the mastr crawler. Plain tables, not views: the mastr crawler alters
-- column types of its tables, which a dependent view would block.
--
-- MaStR publishes no coordinates for combustion units, and only the district
-- key (Kreis) as their municipality. Their position comes from
-- powerplantmatching, which lists MaStR unit numbers per plant; failing that,
-- from the mean position of the district's PV units.
--
-- No percent signs in this file: psycopg2 reads them as parameter markers.

CREATE SCHEMA IF NOT EXISTS mastr_plant_map;

-- One row per plant: units of one technology at one MaStR location
-- (Stromerzeugungslokation) in one district, at least 10 MW net.
CREATE TABLE IF NOT EXISTS mastr_plant_map.plants (
    technology text NOT NULL,
    name text,
    capacity_mw double precision NOT NULL,
    unit_count integer NOT NULL,
    lat double precision NOT NULL,
    lon double precision NOT NULL,
    location_source text NOT NULL
);

-- One row per ENTSO-E generation unit code (MaStR "Weic") of at least
-- 100 MW, for joining entsoe_files."ActualGenerationOutputPerGenerationUnit".
-- Several MaStR units can share one code (gas and steam turbine of a CCGT).
CREATE TABLE IF NOT EXISTS mastr_plant_map.eic_units (
    eic_code text PRIMARY KEY,
    technology text NOT NULL,
    name text,
    capacity_mw double precision NOT NULL,
    lat double precision NOT NULL,
    lon double precision NOT NULL
);

-- Units in operation (status 35); nuclear units all closed by 2023 (status 38).
-- Nettonennleistung is in kW.
CREATE TEMP TABLE map_units ON COMMIT DROP AS
WITH units AS (
    SELECT CASE WHEN "Seelage" IS NULL THEN 'Wind onshore' ELSE 'Wind offshore' END AS technology,
           "EinheitMastrNummer" AS unit_id, "LokationMastrNummer" AS location_id,
           COALESCE("NameWindpark", "NameStromerzeugungseinheit") AS name, "Weic" AS eic_code,
           "Nettonennleistung" AS kw, "Breitengrad" AS lat, "Laengengrad" AS lon, "Gemeindeschluessel" AS ags
    FROM mastr."EinheitenWind" WHERE "EinheitBetriebsstatus" = 35
    UNION ALL
    -- Solar and storage units below 1 MW are rooftop and home systems, never
    -- part of a 10 MW plant; leaving them out keeps millions of rows out.
    SELECT 'Solar', "EinheitMastrNummer", "LokationMastrNummer", "NameStromerzeugungseinheit", "Weic",
           "Nettonennleistung", "Breitengrad", "Laengengrad", "Gemeindeschluessel"
    FROM mastr."EinheitenSolar" WHERE "EinheitBetriebsstatus" = 35 AND "Nettonennleistung" >= 1000
    UNION ALL
    -- Technologie 1537 = Pumpspeicher; nearly all other large storage is batteries.
    SELECT CASE WHEN "Technologie" = 1537 THEN 'Pumped storage' ELSE 'Battery storage' END,
           "EinheitMastrNummer", "LokationMastrNummer", "NameStromerzeugungseinheit", "Weic",
           "Nettonennleistung", "Breitengrad", "Laengengrad", "Gemeindeschluessel"
    FROM mastr."EinheitenStromSpeicher" WHERE "EinheitBetriebsstatus" = 35 AND "Nettonennleistung" >= 1000
    UNION ALL
    SELECT 'Biomass', "EinheitMastrNummer", "LokationMastrNummer", "NameStromerzeugungseinheit", "Weic",
           "Nettonennleistung", "Breitengrad", "Laengengrad", "Gemeindeschluessel"
    FROM mastr."EinheitenBiomasse" WHERE "EinheitBetriebsstatus" = 35
    UNION ALL
    SELECT 'Hydro', "EinheitMastrNummer", "LokationMastrNummer",
           COALESCE("NameKraftwerk", "NameStromerzeugungseinheit"), "Weic",
           "Nettonennleistung", "Breitengrad", "Laengengrad", "Gemeindeschluessel"
    FROM mastr."EinheitenWasser" WHERE "EinheitBetriebsstatus" = 35
    UNION ALL
    -- Energietraeger catalogue values (mastr."Katalogwerte").
    SELECT CASE "Energietraeger" WHEN 2408 THEN 'Lignite' WHEN 2407 THEN 'Hard coal'
                                 WHEN 2410 THEN 'Gas' WHEN 2411 THEN 'Gas' WHEN 2409 THEN 'Oil'
                                 ELSE 'Other' END,
           "EinheitMastrNummer", "LokationMastrNummer",
           COALESCE("NameKraftwerk", "NameKraftwerksblock", "NameStromerzeugungseinheit"), "Weic",
           "Nettonennleistung", "Breitengrad", "Laengengrad", "Gemeindeschluessel"
    FROM mastr."EinheitenVerbrennung" WHERE "EinheitBetriebsstatus" = 35
    UNION ALL
    SELECT 'Nuclear (closed)', "EinheitMastrNummer", "LokationMastrNummer",
           COALESCE("NameKraftwerk", "NameStromerzeugungseinheit"), "Weic",
           "Nettonennleistung", "Breitengrad", "Laengengrad", "Gemeindeschluessel"
    FROM mastr."EinheitenKernkraft"
), ppm AS (
    SELECT DISTINCT ON (m[1]) m[1] AS unit_id, lat, lon
    FROM powerplantmatching.powerplants,
         regexp_matches(project_id, 'MASTR-(SEE[0-9]+)', 'g') AS m
    WHERE country = 'Germany' AND lat IS NOT NULL AND strpos(project_id, 'MASTR-') > 0
    ORDER BY m[1], capacity DESC
), district_centre AS (
    -- District key: an eight-digit municipality key without its leading zero
    -- (5162024) or, as for combustion units, the five-digit district key (5162).
    SELECT CASE WHEN "Gemeindeschluessel" >= 100000 THEN floor("Gemeindeschluessel" / 1000)
                ELSE "Gemeindeschluessel" END AS district,
           AVG("Breitengrad") AS lat, AVG("Laengengrad") AS lon
    FROM mastr."EinheitenSolar"
    WHERE "Breitengrad" IS NOT NULL
    GROUP BY 1
), units_with_district AS (
    SELECT *, CASE WHEN ags >= 100000 THEN floor(ags / 1000) ELSE ags END AS district
    FROM units
)
SELECT u.technology, u.unit_id, u.location_id, u.name, u.eic_code, u.kw, u.district,
       COALESCE(u.lat, p.lat, c.lat) AS lat,
       COALESCE(u.lon, p.lon, c.lon) AS lon,
       CASE WHEN u.lat IS NOT NULL THEN 'MaStR'
            WHEN p.lat IS NOT NULL THEN 'powerplantmatching'
            ELSE 'district centre (approximate)' END AS location_source
FROM units_with_district u
LEFT JOIN ppm p ON u.lat IS NULL AND p.unit_id = u.unit_id
LEFT JOIN district_centre c ON u.lat IS NULL AND c.district = u.district;

DELETE FROM mastr_plant_map.plants;
INSERT INTO mastr_plant_map.plants
SELECT technology, mode() WITHIN GROUP (ORDER BY name), SUM(kw) / 1000, COUNT(*),
       AVG(lat), AVG(lon), mode() WITHIN GROUP (ORDER BY location_source)
FROM map_units
WHERE lat IS NOT NULL
GROUP BY technology, COALESCE(location_id, unit_id), district
HAVING SUM(kw) >= 10000;

DELETE FROM mastr_plant_map.eic_units;
INSERT INTO mastr_plant_map.eic_units
SELECT eic_code, mode() WITHIN GROUP (ORDER BY technology), mode() WITHIN GROUP (ORDER BY name),
       SUM(kw) / 1000, AVG(lat), AVG(lon)
FROM map_units
WHERE eic_code <> '' AND lat IS NOT NULL AND technology <> 'Nuclear (closed)'
GROUP BY eic_code
HAVING SUM(kw) >= 100000;
