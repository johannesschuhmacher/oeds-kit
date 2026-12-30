# SPDX-FileCopyrightText: Frederik Eickenbusch
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Refresh the materialized views of the Energy Radar (packages/radar/sql)."""

import argparse
import logging
import os
from pathlib import Path

import yaml
from sqlalchemy import create_engine, text

from oeds_post_scripts.runtime_env import resolve_database_uri

ROOT = Path(__file__).resolve().parents[1]
CONFIG_FILE = Path(
    os.getenv("OEDS_CRAWLER_CONFIG", ROOT / "CRAWLER_CONFIG.yml")
).expanduser()

# One group per source crawler, so each crawler refreshes only its own views.
# Every materialized view of packages/radar/sql must be listed, in the order of the
# SQL files: a view comes after the views it reads. tests/test_refresh_radar.py checks this.
VIEWS = {
    "gas": ("ind_gas_daily",),  # after gie_agsi_alsi
    "power": (  # after entsoe_files, job revision_sweep_daily
        "stg_power_generation_daily",
        "stg_power_load_daily",
        "stg_power_price_country_daily",
        "stg_power_flows_daily",
        "ind_power_daily",
    ),
}


def refresh(engine, group: str) -> None:
    for view in VIEWS[group]:
        # One transaction per view. CONCURRENTLY keeps the dashboards readable.
        with engine.begin() as conn:
            # The radar deploy skips SQL files whose source tables do not exist yet.
            if (
                conn.execute(
                    text("SELECT to_regclass(:name)"), {"name": f"radar.{view}"}
                ).scalar()
                is None
            ):
                logging.warning("Skipping radar.%s: the view does not exist.", view)
                continue
            logging.info("Refreshing radar.%s ...", view)
            conn.execute(text(f"REFRESH MATERIALIZED VIEW CONCURRENTLY radar.{view}"))
    logging.info("Radar views refreshed: %s", group)


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="oeds-post refresh radar", description=__doc__
    )
    parser.add_argument("group", choices=VIEWS)
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO, format="[%(asctime)s] %(levelname)s %(message)s"
    )

    config = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8"))
    engine = create_engine(
        f"{resolve_database_uri(config['default']['database_uri'])}radar"
    )
    refresh(engine, args.group)


if __name__ == "__main__":
    main()
