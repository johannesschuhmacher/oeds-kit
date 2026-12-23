-- SPDX-FileCopyrightText: Frederik Eickenbusch
--
-- SPDX-License-Identifier: AGPL-3.0-or-later

-- Gas storage seasonal classification (#76): fill level against the same calendar day
-- of the 10 previous years. Median, not mean, because 2022-2024 are outlier years.
-- Source: GIE AGSI in radar_gie (see #101). 29 February compares to 28 February.
-- years_n < 10 for gas days before 2021 (AGSI backfill starts 2011-01-01).

CREATE SCHEMA IF NOT EXISTS radar;
CREATE OR REPLACE VIEW radar.v_storage_seasonal AS
SELECT
    d.scope AS area,
    d.gas_day_start AS gas_day,
    d.full_pct,
    h.median_pct,
    d.full_pct - h.median_pct AS deviation_pp,
    h.years_n
FROM gie_agsi_alsi.daily_inventory AS d
CROSS JOIN LATERAL (
    SELECT
        percentile_cont(0.5) WITHIN GROUP (ORDER BY p.full_pct) AS median_pct,
        count(p.full_pct) AS years_n
    FROM generate_series(1, 10) AS k
    JOIN radar_gie.daily_inventory AS p
        ON p.platform = d.platform
        AND p.scope = d.scope
        AND p.code = d.code
        AND p.gas_day_start = (d.gas_day_start - make_interval(years => k))::date
) AS h
WHERE d.platform = 'agsi';
