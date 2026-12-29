# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""OEDS-native day-ahead price forecasting helpers."""

# Schemas read by scripts/run_price_forecast.py; the admin UI draws the data flow from them.
# The last three only when the EXAA prices are missing (no_exaa.py).
INPUT_SCHEMAS = (
    "entsoe_files",
    "entsoe_api",
    "epex_spot",
    "open_meteo",
    "ecmwf_ifs",
    "eex_eua_auctions",
    "tradinghub",
)
