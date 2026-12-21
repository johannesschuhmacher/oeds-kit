# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Data map of the day-ahead price forecast: crawlers -> tables -> forecast.

The assets are external: Dagster shows them in its lineage graph but cannot
run them. A sensor looks at the database and at the run logs and reports each
change, so the map is right no matter whether Dagster, the old scheduler or a
person started the crawler. The check `fresh` marks a node red when its last
update is too old; the lineage graph does not show Dagster's freshness policies.

A crawler counts as updated when its newest run log ended successfully, a table
when it has a new row version for DE-LU. The two together show where data is
stuck: a fresh crawler with a stale table points to the source.
"""

import json
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import dagster as dg
from crawler.common.runtime_env import resolve_database_uri
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from oeds_scheduler_ui.runtime import last_log_line

RUN_LOGS = Path("logs/runs")
FORECAST = dg.AssetKey(["price_forecast", "forecast"])
# Every input is published at least once a day.
FRESH_WITHIN = timedelta(hours=30)
CHECK_INTERVAL_SECONDS = 300
CHECK_NAME = "fresh"

# Inputs read by oeds-post `scripts/run_price_forecast.py`. Each query returns
# (time of the newest row version, last delivery time covered).
_FILES_QUERY = """
    SELECT (SELECT max("UpdateTime(UTC)") FROM entsoe_files."{table}"
            WHERE "AreaDisplayName" IN ('DE_LU', 'DE-LU')),
           (SELECT max("DateTime(UTC)") FROM entsoe_files."{table}"
            WHERE "AreaDisplayName" IN ('DE_LU', 'DE-LU'))
"""
_API_QUERY = """
    SELECT max(download_time_utc), max(delivery_start_utc)
    FROM entsoe_api.{table} WHERE market_area IN ('DE_LU', 'DE-LU')
"""
INPUT_TABLES = {
    ("entsoe_files", "EnergyPrices"): (
        "SDAC and EXAA prices", _FILES_QUERY.format(table="EnergyPrices")),
    ("entsoe_files", "DayAheadTotalLoadForecast"): (
        "Load forecast", _FILES_QUERY.format(table="DayAheadTotalLoadForecast")),
    ("entsoe_files", "GenerationForecastsForWindAndSolar"): (
        "Wind and solar forecast", _FILES_QUERY.format(table="GenerationForecastsForWindAndSolar")),
    ("entsoe_api", "day_ahead_prices"): (
        "SDAC and EXAA prices, latest days", _API_QUERY.format(table="day_ahead_prices")),
    ("entsoe_api", "load_forecasts"): (
        "Load forecast, latest days", _API_QUERY.format(table="load_forecasts")),
    ("entsoe_api", "wind_solar_forecasts"): (
        "Wind and solar forecast, latest days", _API_QUERY.format(table="wind_solar_forecasts")),
    ("epex_spot", "day_ahead_auction_prices_volumes"): (
        "SDAC prices, fill gaps in the ENTSO-E data",
        """SELECT max(download_time_utc), max(delivery_start_utc)
           FROM epex_spot.day_ahead_auction_prices_volumes
           WHERE market_area IN ('DE_LU', 'DE-LU')"""),
    ("open_meteo", "hourly_forecast"): (
        "Weather forecast", "SELECT max(retrieved_at), NULL FROM open_meteo.runs"),
}
FORECAST_QUERY = """
    SELECT max(created_at), max(target_date) FROM price_forecast.forecast_runs
    WHERE status = 'completed' AND variant = 'day_ahead'
"""


CRAWLERS = sorted({schema for schema, _ in INPUT_TABLES})
# Without the forecast: not every installation runs it daily.
CHECKED = [dg.AssetKey(["crawler", name]) for name in CRAWLERS] + [
    dg.AssetKey(list(key)) for key in INPUT_TABLES
]


def build_assets() -> list[dg.AssetSpec]:
    return [
        *(
            dg.AssetSpec(
                ["crawler", name],
                group_name=name,
                description=f"Last successful run of oeds-crawl {name}",
                kinds={"python"},
            )
            for name in CRAWLERS
        ),
        *(
            dg.AssetSpec(
                [schema, table],
                deps=[dg.AssetKey(["crawler", schema])],
                group_name=schema,
                description=description,
                kinds={"postgres"},
            )
            for (schema, table), (description, _) in INPUT_TABLES.items()
        ),
        dg.AssetSpec(
            FORECAST,
            deps=[dg.AssetKey(list(key)) for key in INPUT_TABLES],
            group_name="price_forecast",
            description="Day-ahead price forecast for DE-LU",
            kinds={"postgres"},
        ),
    ]


def last_successful_run(crawler_name: str, run_logs: Path) -> datetime | None:
    """End of the newest successful run in the run logs."""

    logs = sorted(run_logs.glob(f"{crawler_name}-*.log"), key=lambda p: p.stat().st_mtime)
    for path in reversed(logs):
        if last_log_line(path) == "# finished: succeeded":
            return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    return None


def current_state(engine, run_logs: Path) -> Iterator[tuple[dg.AssetKey, datetime, str]]:
    """``(asset, updated at, covered until)`` for everything that has data."""

    for name in CRAWLERS:
        finished = last_successful_run(name, run_logs)
        if finished:
            yield dg.AssetKey(["crawler", name]), finished, ""

    queries = {dg.AssetKey(list(key)): query for key, (_, query) in INPUT_TABLES.items()}
    queries[FORECAST] = FORECAST_QUERY
    with engine.connect() as conn:
        for key, query in queries.items():
            schema, table = key.path
            table = "forecast_runs" if key == FORECAST else table
            if conn.scalar(text("SELECT to_regclass(:t)"), {"t": f'{schema}."{table}"'}) is None:
                continue  # crawler not used on this installation
            updated, covered_until = conn.execute(text(query)).one()
            if updated:
                yield key, updated, str(covered_until or "")


def _engine(database_uri: str):
    return create_engine(
        resolve_database_uri(database_uri),
        poolclass=NullPool,
        connect_args={"options": "-c statement_timeout=10000"},
    )


def _metadata(updated: datetime, covered_until: str) -> dict:
    metadata = {"updated_at": dg.MetadataValue.timestamp(updated)}
    if covered_until:
        metadata["covered_until"] = covered_until
    return metadata


def is_fresh(updated: datetime) -> bool:
    return datetime.now(timezone.utc) - updated < FRESH_WITHIN


def build_check(database_uri: str, run_logs: Path = RUN_LOGS) -> dg.AssetChecksDefinition:
    """The `fresh` check of all nodes; "Execute" in the UI only reads as well."""

    @dg.multi_asset_check(
        name="data_map_checks",
        specs=[
            dg.AssetCheckSpec(
                CHECK_NAME, asset=key, description=f"Updated within {FRESH_WITHIN}"
            )
            for key in CHECKED
        ],
        can_subset=True,  # assets without data get no result
    )
    def data_map_checks(context: dg.AssetCheckExecutionContext):
        for key, updated, covered_until in current_state(_engine(database_uri), run_logs):
            if dg.AssetCheckKey(key, CHECK_NAME) in context.selected_asset_check_keys:
                yield dg.AssetCheckResult(
                    asset_key=key,
                    check_name=CHECK_NAME,
                    passed=is_fresh(updated),
                    metadata=_metadata(updated, covered_until),
                )

    return data_map_checks


def build_sensor(database_uri: str, run_logs: Path = RUN_LOGS) -> dg.SensorDefinition:
    @dg.sensor(
        name="data_map",
        description="Reports new and overdue data to the data map; only reads.",
        minimum_interval_seconds=CHECK_INTERVAL_SECONDS,
        default_status=dg.DefaultSensorStatus.RUNNING,
    )
    def data_map(context: dg.SensorEvaluationContext) -> dg.SensorResult:
        seen = json.loads(context.cursor or "{}")
        events = []
        for key, updated, covered_until in current_state(_engine(database_uri), run_logs):
            name = key.to_user_string()
            old = seen.get(name)
            new = [updated.isoformat(), covered_until, is_fresh(updated)]
            if old == new:
                continue
            seen[name] = new
            metadata = _metadata(updated, covered_until)
            if old is None or old[:2] != new[:2]:
                events.append(dg.AssetMaterialization(asset_key=key, metadata=metadata))
            if key in CHECKED:
                events.append(
                    dg.AssetCheckEvaluation(
                        asset_key=key, check_name=CHECK_NAME, passed=new[2], metadata=metadata
                    )
                )
        return dg.SensorResult(asset_events=events, cursor=json.dumps(seen))

    return data_map
