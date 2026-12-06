-- SPDX-FileCopyrightText: Frederik Eickenbusch
--
-- SPDX-License-Identifier: AGPL-3.0-or-later

-- TTF price jump: change of the monthly TTF mean vs. previous month.
-- Source: World Bank Pink Sheet, "Natural gas, Europe" (TTF), $/mmbtu.

CREATE SCHEMA IF NOT EXISTS radar;
CREATE OR REPLACE VIEW radar.v_ttf_month_change AS
SELECT period_start::date AS month,
    price AS ttf_usd_mmbtu,
    LAG(price) OVER w AS prev_usd_mmbtu,
    round(100 * (price / NULLIF(LAG(price) OVER w, 0) - 1)::numeric, 2) AS change_pct
FROM worldbank_commodities.monthly_prices
WHERE commodity = 'Natural gas, Europe'
WINDOW w AS (ORDER BY period_start);