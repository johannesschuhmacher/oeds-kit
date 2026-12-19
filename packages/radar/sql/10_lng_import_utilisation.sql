-- SPDX-FileCopyrightText: Frederik Eickenbusch
--
-- SPDX-License-Identifier: AGPL-3.0-or-later

-- Gas indicators of the Energy Radar team project.

-- LNG terminal utilisation (#86): send-out / technical send-out capacity.
-- Source: GIE ALSI in radar_gie. The free capacity feeds the LNG replacement scenario (#89).
-- Change db path //TODO

CREATE SCHEMA IF NOT EXISTS radar;
CREATE OR REPLACE VIEW radar.v_lng_utilisation AS
SELECT
    scope AS area,
    gas_day_start AS gas_day,
    lng_send_out_gwh_per_day AS send_out_gwh_d,
    lng_send_out_capacity_gwh_per_day AS capacity_gwh_d,
    100 * lng_send_out_gwh_per_day / NULLIF(lng_send_out_capacity_gwh_per_day, 0) AS utilisation_pct,
    lng_send_out_capacity_gwh_per_day - lng_send_out_gwh_per_day AS free_capacity_gwh_d,
    status -- GIE data quality: C confirmed, E estimated, N no data
FROM radar_gie.daily_inventory
WHERE platform = 'alsi';
