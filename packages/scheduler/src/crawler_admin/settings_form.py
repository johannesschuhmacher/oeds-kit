# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Read and write crawler settings for the settings page.

The form is built from what is in ``CRAWLER_CONFIG.yml``: every simple value
(switch, number, date, text, list of texts) becomes a field, so a new crawler
needs no code here. Labels below only make the fields easier to understand.
"""

import os
import re
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from dotenv import dotenv_values, set_key
from ruamel.yaml.comments import CommentedSeq

from crawler_admin.config_service import (
    _create_roundtrip_yaml,
    compute_content_hash,
    merge_with_defaults,
    validate_config_text,
    write_config_text_atomic,
)

# A path below the crawler section: ("lookback_days",) or ("jobs", "daily", "lookback_days")
SettingPath = tuple[str, ...]

# topic -> crawler -> name shown on the pages
TOPICS = {
    "Electricity": {
        "entsoe_files": "ENTSO-E File Library",
        "entsoe_api": "ENTSO-E Web API",
        "smard": "SMARD",
        "netztransparenz": "Netztransparenz",
        "regelleistung": "Regelleistung tenders",
        "jao_core": "JAO Core market coupling",
    },
    "Prices": {
        "epex_spot": "EPEX SPOT",
        "energyforecast": "energyforecast.de",
        "eex_eua_auctions": "EEX emission allowance auctions",
        "worldbank_commodities": "World Bank commodity prices",
    },
    "Gas": {
        "entsog": "ENTSOG gas flows",
        "gie_agsi_alsi": "GIE gas storage and LNG",
        "tradinghub": "Trading Hub Europe",
        "prisma_capacity": "PRISMA gas capacity",
    },
    "Weather and climate": {
        "open_meteo": "Open-Meteo weather",
        "dwd_cdc": "DWD climate averages",
        "copernicus_cds": "Copernicus Climate Data Store",
        "renewables_ninja": "Renewables.ninja",
        "tyndp_pecd": "TYNDP capacity factors",
    },
    "Power plants and technology": {
        "mastr": "Marktstammdatenregister",
        "powerplantmatching": "Power plants (PyPSA)",
        "pypsa_technology_data": "Technology costs (PyPSA)",
    },
    "Statistics": {
        "eurostat": "Eurostat",
        "eia": "U.S. EIA",
    },
}
OTHER_TOPIC = "Other"

LABELS = {
    "chunk_days": ("Days per request", ""),
    "country_code": ("Market area", "For example DE_LU, FR or AT."),
    "country_codes": ("Countries", "Two-letter codes, for example FR."),
    "database_batch_size": ("Rows per database write", ""),
    "dataset_id": ("Dataset", "Eurostat dataset code."),
    "default_start_date": ("Load data from", "Used when a table is still empty."),
    "download_files": ("Download the files", "Off: only the list of files is stored."),
    "end_year": ("Last year", ""),
    "fms_package_window_months": ("Months to refresh", "How many recent months each run loads again."),
    "forecast_hours": ("Forecast length in hours", ""),
    "include_day_ahead_prices": ("Day-ahead prices", ""),
    "include_exaa_prices": ("EXAA prices", ""),
    "include_wind_solar_forecast": ("Wind and solar forecast", ""),
    "include_cnecs": ("Network elements (CNECs)", "Several million rows per year."),
    "lookahead_days": ("Days ahead", "How far into the future to load."),
    "lookback_days": ("Days back", "How many past days each run loads again."),
    "max_files_per_run": ("Files per run", "Upper limit."),
    "past_hours": ("Past hours", ""),
    "request_pause_seconds": ("Pause between requests in seconds", "Keep it if the source limits requests."),
    "run_post_scripts": ("Follow-up steps", "Run gap filling, refreshes or the forecast afterwards."),
    "start_date": ("Load data from", ""),
    "start_year": ("First year", ""),
    "target_data_items": ("Data items", ""),
    "target_datasets": ("Datasets", ""),
    "update_interval_days": ("Days per update", ""),
}

# Shown in their own place, or internal: these stay in the YAML editor.
HIDDEN = {
    "base_download_url", "database_uri", "db_uri", "description", "email", "enable",
    "fms_package_write_mode", "gapfill", "jobs", "mode", "post_run_scripts", "schedule",
    "schema_name", "smoke_mode", "smoke_rows", "storage_dir",
}

# crawler -> (where to get access, [(variable in crawler/.env, label, secret)])
ACCESS = {
    "copernicus_cds": ("https://cds.climate.copernicus.eu/en/how-to-api",
                       [("COPERNICUS_CDS_KEY", "Access token", True)]),
    "eia": ("https://www.eia.gov/opendata/", [("EIA_API_KEY", "API key", True)]),
    "energyforecast": ("https://www.energyforecast.de", [("ENERGY_FORECAST_TOKEN", "Token", True)]),
    "entsoe_api": ("https://transparency.entsoe.eu/", [("ENTSOE_API_KEY", "Security token", True)]),
    "entsoe_files": ("https://transparency.entsoe.eu/",
                     [("ENTSOE_USERNAME", "E-mail of the account", False),
                      ("ENTSOE_PASSWORD", "Password", True)]),
    "epex_spot": ("", [("EPEX_SFTP_USERNAME", "Market data login", False),
                       ("EPEX_SFTP_PASSWORD", "Password", True)]),
    "gie_agsi_alsi": ("https://agsi.gie.eu/", [("GIE_API_KEY", "API key", True)]),
    "netztransparenz": ("https://www.netztransparenz.de/",
                        [("NETZTRANSPARENZ_CLIENT_ID", "Client ID", False),
                         ("NETZTRANSPARENZ_CLIENT_SECRET", "Client secret", True)]),
    "prisma_capacity": ("", [("PRISMA_API_BASE_URL", "Address of the API", False),
                             ("PRISMA_API_TOKEN", "API token", True)]),
}


# Other names of a variable that the crawler also reads
ALIASES = {"ENTSOE_API_KEY": ("ENTSOE_SECURITY_TOKEN", "ENTSOE_API")}


def source_name(crawler: str) -> str:
    for names in TOPICS.values():
        if crawler in names:
            return names[crawler]
    return crawler.replace("_", " ").capitalize()


def sources_by_topic(config: dict[str, Any]) -> dict[str, list[str]]:
    crawlers = [name for name in config if name != "default"]
    grouped = {topic: [n for n in names if n in crawlers] for topic, names in TOPICS.items()}
    known = {name for names in TOPICS.values() for name in names}
    grouped[OTHER_TOPIC] = [name for name in crawlers if name not in known]
    return {topic: names for topic, names in grouped.items() if names}


def field_label(key: str) -> tuple[str, str]:
    if key in LABELS:
        return LABELS[key]
    text = key.removeprefix("include_").replace("_", " ")
    return text[:1].upper() + text[1:], ""


def field_kind(value: Any) -> str | None:
    """Input for a value, or None if it is only editable as YAML."""

    if isinstance(value, bool):
        return "switch"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "date" if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) else "text"
    if isinstance(value, list) and value and all(isinstance(item, str) for item in value):
        return "list"
    return None


def editable_fields(section: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Fields of one section and the names of settings that need the YAML editor."""

    fields, yaml_only = {}, []
    for key, value in section.items():
        if key in HIDDEN:
            continue
        if field_kind(value):
            fields[key] = value
        elif value is not None:
            yaml_only.append(key)
    return fields, yaml_only


def effective(config: dict[str, Any], crawler: str, job: str | None, key: str) -> Any:
    """Value after applying the defaults and, for a job, the crawler section."""

    section = config[crawler]
    merged = merge_with_defaults(config.get("default") or {}, section)
    if job is not None:
        merged = merge_with_defaults(merged, section["jobs"][job] or {})
    return merged.get(key)


def apply_changes(yaml_text: str, crawler: str, changes: dict[SettingPath, Any]) -> str:
    """Set values in the crawler section; comments in the file are kept."""

    yaml = _create_roundtrip_yaml()
    config = yaml.load(yaml_text)
    for path, value in changes.items():
        section = config[crawler]
        for part in path[:-1]:
            section = section[part]
        old = section.get(path[-1])
        if isinstance(value, list) and isinstance(old, CommentedSeq):
            old[:] = value
        else:
            section[path[-1]] = value
    buffer = StringIO()
    yaml.dump(config, buffer)
    return buffer.getvalue()


def save_changes(root: Path, yaml_text: str, crawler: str, changes: dict[SettingPath, Any]) -> list[str]:
    """Check and write the changes; returns the reasons if they are not saved."""

    new_text = apply_changes(yaml_text, crawler, changes)
    errors = [
        issue.message
        for issue in validate_config_text(new_text).issues
        if issue.level == "error" and issue.scope.split(":")[0] == crawler
    ]
    if errors:
        return errors
    written, _ = write_config_text_atomic(new_text, compute_content_hash(yaml_text), root)
    return [] if written else ["Someone else changed the configuration meanwhile. Reload the page."]


# variable in crawler/.env -> key below default.email in CRAWLER_CONFIG.yml
MAIL_VARIABLES = {
    "OEDS_EMAIL_TOADDRS": "toaddrs",
    "OEDS_EMAIL_FROMADDR": "fromaddr",
    "OEDS_EMAIL_MAILHOST": "mailhost",
    "OEDS_EMAIL_USERNAME": "username",
    "OEDS_EMAIL_PASSWORD": "password",
}


def saved_environment(env_path: Path) -> dict[str, str]:
    """crawler/.env as it is now, on top of the variables this process started with."""

    saved = dotenv_values(env_path) if env_path.is_file() and os.access(env_path, os.R_OK) else {}
    return os.environ | {name: value or "" for name, value in saved.items()}


def mail_settings(config: dict[str, Any], env_path: Path) -> dict[str, str]:
    """Mail settings in use: crawler/.env goes before CRAWLER_CONFIG.yml."""

    email = (config.get("default") or {}).get("email") or {}
    values = saved_environment(env_path)
    settings = {}
    for variable, key in MAIL_VARIABLES.items():
        fallback = email.get(key) or ""
        settings[variable] = values.get(variable) or (
            ", ".join(fallback) if isinstance(fallback, list) else str(fallback)
        )
    return settings


def access_status(env_path: Path, crawler: str) -> dict[str, bool]:
    """Which access variables of a crawler have a value (template values do not count)."""

    values = saved_environment(env_path)
    _, variables = ACCESS.get(crawler, ("", []))
    return {
        name: any(
            values.get(n) and not values[n].startswith("your_") for n in (name, *ALIASES.get(name, ()))
        )
        for name, _, _ in variables
    }


def save_access(env_path: Path, values: dict[str, str]) -> None:
    """Write variables to crawler/.env; the next run reads them.

    ``set_key`` replaces the file, which a file mounted into a container does not
    allow, so it edits a copy whose text is then written in place.
    """

    with TemporaryDirectory() as folder:
        copy = Path(folder) / ".env"
        copy.write_text(env_path.read_text(encoding="utf-8") if env_path.exists() else "", encoding="utf-8")
        for name, value in values.items():
            set_key(copy, name, value)
        env_path.write_text(copy.read_text(encoding="utf-8"), encoding="utf-8")
    os.environ.update(values)  # the other admin pages read the variables of this process
