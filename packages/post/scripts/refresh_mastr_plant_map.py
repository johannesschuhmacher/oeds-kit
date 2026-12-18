# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Rebuild the tables of schema mastr_plant_map (large German power plants)."""

import logging
import os
from pathlib import Path
import sys

import yaml
from sqlalchemy import create_engine, inspect

ROOT = Path(__file__).resolve().parents[1]
SQL_FILE = ROOT / "scripts" / "lib" / "mastr_plant_map.sql"
CONFIG_FILE = Path(
    os.getenv("OEDS_CRAWLER_CONFIG", ROOT / "CRAWLER_CONFIG.yml")
).expanduser()
REQUIRED_SOURCE_TABLES = (
    ("mastr", "EinheitenWind"),
    ("mastr", "EinheitenSolar"),
    ("mastr", "EinheitenStromSpeicher"),
    ("mastr", "EinheitenBiomasse"),
    ("mastr", "EinheitenWasser"),
    ("mastr", "EinheitenVerbrennung"),
    ("mastr", "EinheitenKernkraft"),
    ("powerplantmatching", "powerplants"),
)

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from oeds_post_scripts.runtime_env import resolve_database_uri


def load_database_uri() -> str:
    with CONFIG_FILE.open(encoding="utf-8") as handle:
        config = yaml.safe_load(handle)

    default_uri = config["default"]["database_uri"]
    crawler_uri = config.get("mastr", {}).get("database_uri", default_uri)
    return f"{resolve_database_uri(crawler_uri)}mastr"


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] %(levelname)s %(message)s",
    )

    engine = create_engine(load_database_uri())
    inspector = inspect(engine)
    missing_tables = [
        f'{schema}."{table}"'
        for schema, table in REQUIRED_SOURCE_TABLES
        if not inspector.has_table(table, schema=schema)
    ]
    if missing_tables:
        logging.warning(
            "Skipping MaStR plant map refresh because required source tables "
            "are missing: %s",
            ", ".join(missing_tables),
        )
        return

    logging.info("Refreshing MaStR plant map tables...")
    # One transaction: readers see the previous rows until the commit.
    with engine.begin() as conn:
        conn.exec_driver_sql(SQL_FILE.read_text(encoding="utf-8"))
    logging.info("MaStR plant map tables refreshed.")


if __name__ == "__main__":
    main()
