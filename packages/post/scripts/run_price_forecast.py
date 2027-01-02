#!/usr/bin/env python
# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later
# ruff: noqa: E402,I001

"""Run the OEDS day-ahead price forecast as a post-run script.

The default mode reads OEDS PostgreSQL schemas and writes derived forecasts to
`price_forecast`. `--self-test` runs the same model on deterministic synthetic
data, which keeps CI and local development independent of source credentials.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import date
import json
import os
import pickle
from pathlib import Path
import sys
import time
from types import SimpleNamespace
import uuid
from zoneinfo import ZoneInfo

# One thread for the numerical libraries, which read this when they are loaded. On a
# virtual machine with a busy host their threads wait for each other: swiss_level took
# 73 s with 8 threads and 4 s with one. The results are the same.
for _variable in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS"):
    os.environ.setdefault(_variable, "1")

import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from oeds_post_scripts.runtime_env import resolve_database_uri
from oeds_price_forecast.extra_models import chakra_level, mlp_boa_first_input_day, mlp_boa_level
from oeds_price_forecast.model import PriceForecastConfig, generate_self_test_series
from oeds_price_forecast.no_exaa import (
    HOME,
    INPUT_DAYS,
    WEATHER_DAYS,
    WEATHER_REGION,
    NoExaaInputs,
    no_exaa_level,
    prepare_swiss_level,
    swiss_no_exaa_level,
)
from oeds_price_forecast.upstream import (
    UPSTREAM_MODEL_NAME,
    UPSTREAM_MODEL_VERSION,
    UpstreamBackendUnavailable,
    backtest_forecast_upstream,
    forecast_day_upstream,
    exaa_is_stale,
    mixed_quantiles,
    own_level_quantiles,
    stale_exaa_shift,
    swiss_gap_too_large,
    swiss_level,
)


BERLIN_TZ = ZoneInfo("Europe/Berlin")
DEFAULT_DATABASE_URI = "postgresql://opendata:opendata@localhost:6432/opendata?options=--search_path="
FORECAST_SCHEMA = "price_forecast"
PERIODS_PER_DAY = 96
API_TRAINING_BUFFER_DAYS = 7
API_MIN_TRAINING_COVERAGE_RATIO = 0.85
# Name of the fit with the Swiss price in price_forecast.model_state.
SWISS_FIT = "no_exaa_swiss"


def _parse_target_date(raw: str | None) -> date:
    if raw:
        return pd.Timestamp(raw).date()
    return (pd.Timestamp.now(tz=BERLIN_TZ).normalize() + pd.DateOffset(days=1)).date()


def _short_sqlalchemy_error(exc: SQLAlchemyError) -> str:
    raw = str(getattr(exc, "orig", None) or exc).strip()
    first_line = raw.splitlines()[0] if raw else exc.__class__.__name__
    return first_line


def _env_default(name: str, fallback: str | None = None) -> str | None:
    value = os.getenv(name)
    return value if value not in {None, ""} else fallback


def _env_int(name: str, fallback: int) -> int:
    value = _env_default(name)
    if value is None:
        return fallback
    try:
        return int(value)
    except ValueError:
        return fallback


def _env_bool(name: str, fallback: bool) -> bool:
    value = _env_default(name)
    if value is None:
        return fallback
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _has_full_day(series: pd.Series, target_date: date) -> bool:
    start = pd.Timestamp(target_date).tz_localize(BERLIN_TZ)
    day = pd.date_range(start, start + pd.DateOffset(days=1), freq="15min", inclusive="left").tz_convert("UTC")
    return bool(day.isin(series.index).all())


def _delivery_bounds(target_date: date, train_days: int) -> tuple[pd.Timestamp, pd.Timestamp]:
    start = pd.Timestamp(target_date).tz_localize(BERLIN_TZ) - pd.Timedelta(days=train_days + 14)
    end = pd.Timestamp(target_date).tz_localize(BERLIN_TZ) + pd.DateOffset(days=1)
    return start.tz_convert("UTC"), end.tz_convert("UTC")


def _market_area_alt(market_area: str) -> str:
    if market_area == "DE_LU":
        return "DE-LU"
    if market_area == "DE-LU":
        return "DE_LU"
    return market_area


def _market_area_params(market_area: str, **extra) -> dict:
    return {
        "market_area": market_area,
        "market_area_alt": _market_area_alt(market_area),
        **extra,
    }


def _existing_tables(conn) -> set[tuple[str, str]]:
    rows = conn.execute(
        text(
            """
            SELECT table_schema, table_name FROM information_schema.tables
            WHERE table_schema IN ('entsoe_files', 'entsoe_api', 'epex_spot', 'open_meteo')
            """
        )
    )
    return {(schema, table) for schema, table in rows}


def _read_series(conn, sql: str, params: dict, value_column: str) -> pd.Series:
    return _series_from_frame(pd.read_sql_query(text(sql), conn, params=params), value_column)


def _series_from_frame(frame: pd.DataFrame, value_column: str) -> pd.Series:
    if frame.empty:
        return pd.Series(dtype=float, name=value_column)
    frame["ts"] = pd.to_datetime(frame["ts"], utc=True, errors="coerce")
    frame[value_column] = pd.to_numeric(frame[value_column], errors="coerce")
    frame = frame.dropna(subset=["ts", value_column]).sort_values("ts")
    if frame.empty:
        return pd.Series(dtype=float, name=value_column)
    series = frame.groupby("ts")[value_column].last().sort_index()
    series.name = value_column
    return series


def _combine_series(name: str, *series_items: pd.Series) -> pd.Series:
    clean_items = [series.rename(name) for series in series_items if series is not None and not series.empty]
    if not clean_items:
        return pd.Series(dtype=float, name=name)
    combined = pd.concat(clean_items).sort_index()
    return combined.groupby(level=0).last().sort_index().rename(name)


def _training_history_window(target_date: date, config: PriceForecastConfig) -> tuple[pd.Timestamp, pd.Timestamp, int]:
    training_end = pd.Timestamp(target_date).tz_localize(BERLIN_TZ).tz_convert("UTC")
    required_days = config.train_days + API_TRAINING_BUFFER_DAYS
    training_start = training_end - pd.Timedelta(days=required_days)
    return training_start, training_end, required_days


def _series_window_rows(series: pd.Series, start: pd.Timestamp, end: pd.Timestamp) -> int:
    if series is None or series.empty:
        return 0
    index = pd.DatetimeIndex(series.index)
    if index.tz is None:
        index = index.tz_localize("UTC")
    else:
        index = index.tz_convert("UTC")
    return int(((index >= start) & (index < end)).sum())


def _coverage_summary(
    series: pd.Series,
    start: pd.Timestamp,
    end: pd.Timestamp,
    required_rows: int,
) -> dict:
    rows = _series_window_rows(series, start, end)
    coverage_ratio = rows / required_rows if required_rows else 0.0
    return {
        "rows": rows,
        "required_rows": required_rows,
        "coverage_ratio": round(float(coverage_ratio), 4),
        "enough": coverage_ratio >= API_MIN_TRAINING_COVERAGE_RATIO,
    }


def _combine_training_fallback_series(
    name: str,
    fms: pd.Series,
    api: pd.Series,
    training_end: pd.Timestamp,
    api_training_ready: bool,
) -> pd.Series:
    if api_training_ready or fms is None or fms.empty:
        return _combine_series(name, fms, api)

    fms_history = fms[fms.index < training_end] if not fms.empty else pd.Series(dtype=float, name=name)
    fms_fresh = fms[fms.index >= training_end] if not fms.empty else pd.Series(dtype=float, name=name)
    api_fresh = api[api.index >= training_end] if api is not None and not api.empty else pd.Series(dtype=float, name=name)
    fresh = _combine_series(name, fms_fresh, api_fresh)
    return _combine_series(name, fms_history, fresh)


def _combine_covariates(*frames: pd.DataFrame) -> pd.DataFrame:
    clean_frames = [frame for frame in frames if frame is not None and not frame.empty]
    if not clean_frames:
        return pd.DataFrame()
    combined = pd.concat(clean_frames, axis=1, sort=True).sort_index()
    result = pd.DataFrame(index=combined.index)
    for column in dict.fromkeys(combined.columns):
        candidates = combined.loc[:, combined.columns == column]
        result[column] = candidates.ffill(axis=1).iloc[:, -1]
    return result


def _load_price_series(
    conn,
    tables: set[tuple[str, str]],
    market_area: str,
    start: pd.Timestamp,
    end: pd.Timestamp,
    target_date: date,
    config: PriceForecastConfig,
) -> tuple[pd.Series, pd.Series, dict]:
    fms_sdac = pd.Series(dtype=float, name="price")
    fms_exaa = pd.Series(dtype=float, name="exaa")
    api_sdac = pd.Series(dtype=float, name="price")
    api_exaa = pd.Series(dtype=float, name="exaa")
    params = _market_area_params(market_area, start=start, end=end)

    if ("entsoe_files", "EnergyPrices") in tables:
        # Sequence 1 (or none) is the SDAC auction, sequence 2 the EXAA auction.
        frame = pd.read_sql_query(
            text(
                """
                SELECT
                    "DateTime(UTC)" AS ts,
                    "Price[Currency/MWh]" AS price,
                    CASE WHEN TRIM(COALESCE("Sequence", '')) = '2' THEN 'EXAA' ELSE 'SDAC' END AS auction
                FROM entsoe_files."EnergyPrices"
                WHERE "AreaDisplayName" IN (:market_area, :market_area_alt)
                  AND "AreaTypeCode" = 'BZN'
                  AND (TRIM(COALESCE("Sequence", '')) IN ('', '2') OR "Sequence" = '1')
                  AND "DateTime(UTC)" >= :start AND "DateTime(UTC)" < :end
                ORDER BY 1
                """
            ),
            conn,
            params=params,
        )
        fms_sdac = _series_from_frame(frame[frame["auction"] == "SDAC"], "price")
        fms_exaa = _series_from_frame(frame[frame["auction"] == "EXAA"], "price")

    if ("entsoe_api", "day_ahead_prices") in tables:
        frame = pd.read_sql_query(
            text(
                """
                SELECT delivery_start_utc AS ts, price_eur_mwh AS price, source_market AS auction
                FROM entsoe_api.day_ahead_prices
                WHERE market_area IN (:market_area, :market_area_alt)
                  AND source_market IN ('SDAC', 'EXAA')
                  AND delivery_start_utc >= :start AND delivery_start_utc < :end
                ORDER BY 1
                """
            ),
            conn,
            params=params,
        )
        api_sdac = _series_from_frame(frame[frame["auction"] == "SDAC"], "price")
        api_exaa = _series_from_frame(frame[frame["auction"] == "EXAA"], "price")

    history_start, training_end, required_days = _training_history_window(target_date, config)
    required_rows = required_days * PERIODS_PER_DAY
    api_price_coverage = _coverage_summary(api_sdac, history_start, training_end, required_rows)
    api_exaa_coverage = _coverage_summary(api_exaa, history_start, training_end, required_rows)
    fms_price_coverage = _coverage_summary(fms_sdac, history_start, training_end, required_rows)
    fms_exaa_coverage = _coverage_summary(fms_exaa, history_start, training_end, required_rows)
    api_training_ready = bool(api_price_coverage["enough"] and api_exaa_coverage["enough"])

    price = _combine_training_fallback_series(
        "price_eur_mwh",
        fms_sdac,
        api_sdac,
        training_end,
        api_training_ready,
    )
    exaa = _combine_training_fallback_series(
        "exaa_price_eur_mwh",
        fms_exaa,
        api_exaa,
        training_end,
        api_training_ready,
    )
    # EPEX publishes the same SDAC price. It only fills quarter-hours without an
    # ENTSO-E price: on 20 and 21 Nov 2026 ENTSO-E had no DE-LU price at all.
    epex_only = 0
    if ("epex_spot", "day_ahead_auction_prices_volumes") in tables:
        epex_sdac = _read_series(
            conn,
            """
            SELECT delivery_start_utc AS ts, value AS price
            FROM epex_spot.day_ahead_auction_prices_volumes
            WHERE market_area IN (:market_area, :market_area_alt) AND metric = 'price'
              AND delivery_start_utc >= :start AND delivery_start_utc < :end
            """,
            params,
            "price",
        )
        epex_only = int((~epex_sdac.index.isin(price.index)).sum())
        price = _combine_series("price_eur_mwh", epex_sdac, price)

    source_summary = {
        "epex_price_rows_filling_gaps": epex_only,
        "api_training_ready": api_training_ready,
        "api_training_history_start_utc": history_start.isoformat(),
        "api_training_history_end_utc": training_end.isoformat(),
        "api_training_required_days": required_days,
        "api_training_required_rows": required_rows,
        "api_price_training_coverage": api_price_coverage,
        "api_exaa_training_coverage": api_exaa_coverage,
        "fms_price_training_coverage": fms_price_coverage,
        "fms_exaa_training_coverage": fms_exaa_coverage,
        "price_source_mode": "api_training" if api_training_ready else "fms_training_api_fresh",
    }
    return price, exaa, source_summary


def _combine_training_fallback_covariates(
    fms: pd.DataFrame,
    api: pd.DataFrame,
    training_end: pd.Timestamp,
    api_training_ready: bool,
) -> pd.DataFrame:
    if api_training_ready or fms is None or fms.empty:
        return _combine_covariates(fms, api)

    fms_history = fms[fms.index < training_end] if not fms.empty else pd.DataFrame()
    fms_fresh = fms[fms.index >= training_end] if not fms.empty else pd.DataFrame()
    api_fresh = api[api.index >= training_end] if api is not None and not api.empty else pd.DataFrame()
    return _combine_covariates(fms_history, _combine_covariates(fms_fresh, api_fresh))


def _load_entsoe_covariate_sources(
    conn,
    tables: set[tuple[str, str]],
    market_area: str,
    start: pd.Timestamp,
    end: pd.Timestamp,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    fms_frames = []
    api_frames = []

    if ("entsoe_files", "DayAheadTotalLoadForecast") in tables:
        load = _read_series(
            conn,
            """
            SELECT "DateTime(UTC)" AS ts, "TotalLoad[MW]" AS load_mw
            FROM entsoe_files."DayAheadTotalLoadForecast"
            WHERE "AreaDisplayName" IN (:market_area, :market_area_alt)
              AND "DateTime(UTC)" >= :start AND "DateTime(UTC)" < :end
            ORDER BY 1
            """,
            _market_area_params(market_area, start=start, end=end),
            "load_mw",
        )
        if not load.empty:
            fms_frames.append(load.to_frame())

    if ("entsoe_api", "load_forecasts") in tables:
        load = _read_series(
            conn,
            """
            SELECT delivery_start_utc AS ts, load_mw
            FROM entsoe_api.load_forecasts
            WHERE market_area IN (:market_area, :market_area_alt)
              AND metric ILIKE '%forecast%'
              AND delivery_start_utc >= :start AND delivery_start_utc < :end
            ORDER BY 1
            """,
            _market_area_params(market_area, start=start, end=end),
            "load_mw",
        )
        if not load.empty:
            api_frames.append(load.to_frame())

    if ("entsoe_files", "GenerationForecastsForWindAndSolar") in tables:
        res_frame = pd.read_sql_query(
            text(
                """
                SELECT
                    "DateTime(UTC)" AS ts,
                    SUM(CASE WHEN "ProductionType" = 'Solar' THEN COALESCE("DayAheadGenerationForecast[MW]", "CurrentGenerationForecast[MW]") ELSE 0 END) AS solar_forecast_mw,
                    SUM(CASE WHEN "ProductionType" IN ('Wind Onshore', 'Wind Offshore') THEN COALESCE("DayAheadGenerationForecast[MW]", "CurrentGenerationForecast[MW]") ELSE 0 END) AS wind_forecast_mw
                FROM entsoe_files."GenerationForecastsForWindAndSolar"
                WHERE "AreaDisplayName" IN (:market_area, :market_area_alt)
                  AND "DateTime(UTC)" >= :start AND "DateTime(UTC)" < :end
                GROUP BY 1
                ORDER BY 1
                """
            ),
            conn,
            params=_market_area_params(market_area, start=start, end=end),
        )
        if not res_frame.empty:
            res_frame["ts"] = pd.to_datetime(res_frame["ts"], utc=True, errors="coerce")
            res_frame = res_frame.set_index("ts").apply(pd.to_numeric, errors="coerce")
            fms_frames.append(res_frame)

    if ("entsoe_api", "wind_solar_forecasts") in tables:
        api_res = pd.read_sql_query(
            text(
                """
                SELECT
                    delivery_start_utc AS ts,
                    SUM(CASE WHEN psr_type ILIKE '%solar%' THEN forecast_mw ELSE 0 END) AS solar_forecast_mw,
                    SUM(CASE WHEN psr_type ILIKE '%wind%' THEN forecast_mw ELSE 0 END) AS wind_forecast_mw
                FROM entsoe_api.wind_solar_forecasts
                WHERE market_area IN (:market_area, :market_area_alt)
                  AND delivery_start_utc >= :start AND delivery_start_utc < :end
                GROUP BY 1
                ORDER BY 1
                """
            ),
            conn,
            params=_market_area_params(market_area, start=start, end=end),
        )
        if not api_res.empty:
            api_res["ts"] = pd.to_datetime(api_res["ts"], utc=True, errors="coerce")
            api_res = api_res.set_index("ts").apply(pd.to_numeric, errors="coerce")
            api_frames.append(api_res)

    return _combine_covariates(*fms_frames), _combine_covariates(*api_frames)


def _load_entsoe_covariates(
    conn,
    tables: set[tuple[str, str]],
    market_area: str,
    start: pd.Timestamp,
    end: pd.Timestamp,
    training_end: pd.Timestamp,
    api_training_ready: bool,
) -> tuple[pd.DataFrame, dict]:
    fms_covariates, api_covariates = _load_entsoe_covariate_sources(conn, tables, market_area, start, end)
    covariates = _combine_training_fallback_covariates(
        fms_covariates,
        api_covariates,
        training_end,
        api_training_ready,
    )
    return covariates, {
        "fms_entsoe_covariate_rows": int(len(fms_covariates)),
        "api_entsoe_covariate_rows": int(len(api_covariates)),
        "entsoe_covariate_source_mode": "api_training" if api_training_ready else "fms_training_api_fresh",
    }


# Weather as known at submission time: for delivery day D (Berlin) the first open_meteo
# run of UTC day D-1 (about 00:45 UTC), which the crawler keeps for every day. Training
# days and the target day thus see forecasts with the same lead time. Three variables
# keep the fit short; in a backtest (Oct/Nov 2026) they neither helped nor hurt
# (RMSE 17.06 vs 17.04 EUR/MWh with the EXAA mean).
WEATHER_COLUMNS = ("temperature_2m_c", "wind_speed_80m_ms", "shortwave_radiation_wm2")


def _load_weather_covariates(
    conn,
    tables: set[tuple[str, str]],
    market_area: str,
    start: pd.Timestamp,
    end: pd.Timestamp,
) -> pd.DataFrame:
    if ("open_meteo", "hourly_forecast") not in tables:
        return pd.DataFrame()

    country_code = "DE" if market_area in {"DE_LU", "DE-LU"} else market_area[:2]
    average = ", ".join(
        f"SUM(hf.{column} * l.aggregation_weight) / NULLIF(SUM(l.aggregation_weight), 0) AS {column}"
        for column in WEATHER_COLUMNS
    )
    frame = pd.read_sql_query(
        text(
            f"""
            WITH daily_runs AS (
                SELECT MIN(retrieved_at) AS retrieved_at
                FROM open_meteo.runs
                GROUP BY (retrieved_at AT TIME ZONE 'UTC')::date
            )
            SELECT hf.forecast_time AS delivery_start_utc,
                   {average}
            FROM open_meteo.hourly_forecast hf
            JOIN daily_runs dr ON dr.retrieved_at = hf.retrieved_at
            JOIN open_meteo.locations l ON l.location_id = hf.location_id
            WHERE l.enabled AND l.country_code = :country_code
              AND (hf.retrieved_at AT TIME ZONE 'UTC')::date
                  = (hf.forecast_time AT TIME ZONE 'Europe/Berlin')::date - 1
              AND hf.forecast_time >= :start AND hf.forecast_time < :end
            GROUP BY hf.forecast_time
            ORDER BY hf.forecast_time
            """
        ),
        conn,
        params={"country_code": country_code, "start": start, "end": end},
    )
    if frame.empty:
        return pd.DataFrame()

    frame["delivery_start_utc"] = pd.to_datetime(frame["delivery_start_utc"], utc=True, errors="coerce")
    frame = frame.dropna(subset=["delivery_start_utc"]).set_index("delivery_start_utc")
    # The model fills days without a covariate from the nearest day with one, so weather
    # is only used once the kept runs reach back to the start of the window (with 364
    # training days from about November 2027 on).
    if frame.index.min() > start + pd.Timedelta(days=1):
        return pd.DataFrame()
    return frame.apply(pd.to_numeric, errors="coerce")


def load_oeds_inputs(
    engine,
    market_area: str,
    target_date: date,
    config: PriceForecastConfig,
) -> tuple[pd.Series, pd.Series, pd.DataFrame, dict]:
    start, end = _delivery_bounds(target_date, config.train_days)
    _, training_end, _ = _training_history_window(target_date, config)
    with engine.connect() as conn:
        tables = _existing_tables(conn)
        price, exaa, price_source_summary = _load_price_series(conn, tables, market_area, start, end, target_date, config)
        entsoe_covariates, entsoe_covariate_summary = _load_entsoe_covariates(
            conn,
            tables,
            market_area,
            start,
            end,
            training_end,
            bool(price_source_summary["api_training_ready"]),
        )
        weather_covariates = _load_weather_covariates(conn, tables, market_area, start, end)
    covariates = _combine_covariates(entsoe_covariates, weather_covariates)
    summary = {
        "window_start_utc": start.isoformat(),
        "window_end_utc": end.isoformat(),
        "price_rows": int(len(price)),
        "exaa_rows": int(len(exaa)),
        "covariate_rows": int(len(covariates)),
        "covariate_columns": list(covariates.columns),
        "weather_covariate_rows": int(len(weather_covariates)),
    } | price_source_summary | entsoe_covariate_summary
    return price, exaa, covariates, summary


def load_swiss_price(engine, start: pd.Timestamp, end: pd.Timestamp) -> pd.Series:
    """Hourly Swiss day-ahead price: File Library history, fresh days from the
    `entsoe_api` job with `country_codes: [CH]` (stored as market area CH)."""
    files = api = pd.Series(dtype=float, name="price")
    params = {"start": start, "end": end}
    with engine.connect() as conn:
        tables = _existing_tables(conn)
        if ("entsoe_files", "EnergyPrices") in tables:
            files = _read_series(
                conn,
                """
                SELECT "DateTime(UTC)" AS ts, AVG("Price[Currency/MWh]") AS price
                FROM entsoe_files."EnergyPrices"
                WHERE "AreaDisplayName" = 'Switzerland (CH)' AND "ContractType" = 'Day-ahead'
                  AND "DateTime(UTC)" >= :start AND "DateTime(UTC)" < :end
                GROUP BY 1
                """,
                params,
                "price",
            )
        if ("entsoe_api", "day_ahead_prices") in tables:
            api = _read_series(
                conn,
                """
                SELECT delivery_start_utc AS ts, price_eur_mwh AS price
                FROM entsoe_api.day_ahead_prices
                WHERE market_area = 'CH' AND delivery_start_utc >= :start AND delivery_start_utc < :end
                """,
                params,
                "price",
            )
    # Hourly means: the File Library has hourly and quarter-hourly Swiss prices.
    hourly = [series.groupby(series.index.floor("h")).mean() for series in (files, api) if not series.empty]
    return _combine_series("swiss_price_eur_mwh", *hourly)


def ensure_forecast_schema(engine, schema: str = FORECAST_SCHEMA) -> None:
    with engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
        conn.execute(
            text(
                f"""
                CREATE TABLE IF NOT EXISTS "{schema}".forecast_runs (
                    run_id text PRIMARY KEY,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    target_date date NOT NULL,
                    market_area text NOT NULL,
                    model_name text NOT NULL,
                    model_version text NOT NULL,
                    variant text NOT NULL,
                    status text NOT NULL,
                    message text,
                    train_start_utc timestamptz,
                    train_end_utc timestamptz,
                    config_json text NOT NULL,
                    source_summary_json text NOT NULL
                )
                """
            )
        )
        conn.execute(
            text(
                f"""
                CREATE TABLE IF NOT EXISTS "{schema}".point_forecasts (
                    run_id text NOT NULL REFERENCES "{schema}".forecast_runs(run_id) ON DELETE CASCADE,
                    market_area text NOT NULL,
                    delivery_start_utc timestamptz NOT NULL,
                    delivery_end_utc timestamptz NOT NULL,
                    value_eur_mwh double precision NOT NULL,
                    PRIMARY KEY (run_id, delivery_start_utc)
                )
                """
            )
        )
        conn.execute(
            text(
                f"""
                CREATE TABLE IF NOT EXISTS "{schema}".quantile_forecasts (
                    run_id text NOT NULL REFERENCES "{schema}".forecast_runs(run_id) ON DELETE CASCADE,
                    market_area text NOT NULL,
                    delivery_start_utc timestamptz NOT NULL,
                    delivery_end_utc timestamptz NOT NULL,
                    quantile double precision NOT NULL,
                    value_eur_mwh double precision NOT NULL,
                    PRIMARY KEY (run_id, delivery_start_utc, quantile)
                )
                """
            )
        )
        conn.execute(
            text(
                f"""
                CREATE TABLE IF NOT EXISTS "{schema}".metrics (
                    run_id text NOT NULL REFERENCES "{schema}".forecast_runs(run_id) ON DELETE CASCADE,
                    target_date date,
                    metric text NOT NULL,
                    value double precision NOT NULL
                )
                """
            )
        )
        # State of a base model that learns online from day to day (extra_models.mlp_boa_level)
        # and the fit prepared for the Swiss price (no_exaa.prepare_swiss_level).
        conn.execute(
            text(
                f"""
                CREATE TABLE IF NOT EXISTS "{schema}".model_state (
                    model text NOT NULL,
                    market_area text NOT NULL,
                    state_day date NOT NULL,
                    updated_at timestamptz NOT NULL DEFAULT now(),
                    payload bytea NOT NULL,
                    PRIMARY KEY (model, market_area)
                )
                """
            )
        )
        conn.execute(
            text(
                f"""
                CREATE INDEX IF NOT EXISTS idx_price_forecast_runs_latest
                ON "{schema}".forecast_runs (market_area, variant, status, created_at DESC)
                """
            )
        )
        conn.execute(
            text(
                f"""
                CREATE INDEX IF NOT EXISTS idx_price_forecast_runs_target
                ON "{schema}".forecast_runs (market_area, target_date, variant, status)
                """
            )
        )
        conn.execute(
            text(
                f"""
                CREATE INDEX IF NOT EXISTS idx_price_forecast_point_delivery
                ON "{schema}".point_forecasts (market_area, delivery_start_utc)
                """
            )
        )
        conn.execute(text("NOTIFY pgrst, 'reload schema'"))


def write_run(
    engine,
    run_id: str,
    target_date: date,
    market_area: str,
    variant: str,
    status: str,
    config: PriceForecastConfig,
    source_summary: dict,
    message: str | None = None,
    train_start_utc: pd.Timestamp | None = None,
    train_end_utc: pd.Timestamp | None = None,
) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                f"""
                INSERT INTO "{FORECAST_SCHEMA}".forecast_runs (
                    run_id, target_date, market_area, model_name, model_version,
                    variant, status, message, train_start_utc, train_end_utc,
                    config_json, source_summary_json
                )
                VALUES (
                    :run_id, :target_date, :market_area, :model_name, :model_version,
                    :variant, :status, :message, :train_start_utc, :train_end_utc,
                    :config_json, :source_summary_json
                )
                """
            ),
            {
                "run_id": run_id,
                "target_date": target_date,
                "market_area": market_area,
                "model_name": UPSTREAM_MODEL_NAME,
                "model_version": UPSTREAM_MODEL_VERSION,
                "variant": variant,
                "status": status,
                "message": message,
                "train_start_utc": train_start_utc,
                "train_end_utc": train_end_utc,
                "config_json": json.dumps(config.__dict__, default=str, sort_keys=True),
                "source_summary_json": json.dumps(source_summary, default=str, sort_keys=True),
            },
        )


def mark_previous_runs_superseded(
    engine,
    run_id: str,
    market_area: str,
    target_date: date,
    variant: str,
) -> int:
    with engine.begin() as conn:
        result = conn.execute(
            text(
                f"""
                UPDATE "{FORECAST_SCHEMA}".forecast_runs
                SET
                    status = 'superseded',
                    message = COALESCE(message, 'Superseded by newer run ' || :run_id)
                WHERE market_area = :market_area
                  AND target_date = :target_date
                  AND variant = :variant
                  AND status = 'completed'
                  AND run_id <> :run_id
                """
            ),
            {
                "run_id": run_id,
                "market_area": market_area,
                "target_date": target_date,
                "variant": variant,
            },
        )
        return int(result.rowcount or 0)


def update_run_status(engine, run_id: str, status: str, message: str | None = None) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                f"""
                UPDATE "{FORECAST_SCHEMA}".forecast_runs
                SET
                    status = :status,
                    message = COALESCE(:message, message)
                WHERE run_id = :run_id
                """
            ),
            {"run_id": run_id, "status": status, "message": message},
        )


def cleanup_old_runs(engine, retention_days: int) -> int:
    if retention_days <= 0:
        return 0

    with engine.begin() as conn:
        return int(
            conn.execute(
                text(
                    f"""
                    WITH deleted AS (
                        DELETE FROM "{FORECAST_SCHEMA}".forecast_runs
                        WHERE created_at < now() - (:retention_days * INTERVAL '1 day')
                        RETURNING 1
                    )
                    SELECT COUNT(*) FROM deleted
                    """
                ),
                {"retention_days": retention_days},
            ).scalar()
            or 0
        )


def write_forecast_result(engine, run_id: str, market_area: str, result, target_date: date) -> None:
    point = result.point_forecast.copy()
    point["run_id"] = run_id
    point["market_area"] = market_area
    point[["run_id", "market_area", "delivery_start_utc", "delivery_end_utc", "value_eur_mwh"]].to_sql(
        "point_forecasts",
        engine,
        schema=FORECAST_SCHEMA,
        if_exists="append",
        index=False,
    )

    quantiles = result.quantile_forecast.copy()
    quantiles["run_id"] = run_id
    quantiles["market_area"] = market_area
    quantiles[["run_id", "market_area", "delivery_start_utc", "delivery_end_utc", "quantile", "value_eur_mwh"]].to_sql(
        "quantile_forecasts",
        engine,
        schema=FORECAST_SCHEMA,
        if_exists="append",
        index=False,
    )

    if not result.metrics.empty:
        metrics = result.metrics.copy()
        metrics["run_id"] = run_id
        metrics["target_date"] = target_date
        metrics[["run_id", "target_date", "metric", "value"]].to_sql(
            "metrics",
            engine,
            schema=FORECAST_SCHEMA,
            if_exists="append",
            index=False,
        )


def _read_model_state(engine, model: str, market_area: str) -> bytes | None:
    with engine.connect() as conn:
        payload = conn.execute(
            text(f'SELECT payload FROM "{FORECAST_SCHEMA}".model_state WHERE model = :model AND market_area = :market_area'),
            {"model": model, "market_area": market_area},
        ).scalar()
    return bytes(payload) if payload is not None else None


def _write_model_state(engine, model: str, market_area: str, state_day: date, payload: bytes) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                f"""
                INSERT INTO "{FORECAST_SCHEMA}".model_state (model, market_area, state_day, payload)
                VALUES (:model, :market_area, :state_day, :payload)
                ON CONFLICT (model, market_area) DO UPDATE
                SET state_day = EXCLUDED.state_day, payload = EXCLUDED.payload, updated_at = now()
                """
            ),
            {"model": model, "market_area": market_area, "state_day": state_day, "payload": payload},
        )


def _state_day(payload: bytes) -> date:
    import io

    import torch

    return torch.load(io.BytesIO(payload), weights_only=False)["day"]


def compute_extra_levels(
    engine,
    market_area: str,
    target_date: date,
    config: PriceForecastConfig,
    price: pd.Series,
    exaa: pd.Series,
    covariates: pd.DataFrame,
) -> tuple[list[pd.Series], dict]:
    """Hourly levels of the further base models (PriceForecastConfig.extra_models)
    that finish within `extra_models_budget_s`; any failure leaves that model out,
    so the forecast falls back to LEAR alone at worst. Returns the levels and a
    status per model for the run's source summary."""
    deadline = time.monotonic() + config.extra_models_budget_s
    levels, status = [], {}
    for name in config.extra_models:
        started = time.monotonic()
        try:
            if started > deadline:
                raise TimeoutError("no time left in extra_models_budget_s")
            if name == "chakra":
                level = chakra_level(price, exaa, covariates, target_date)
            elif name == "mlp_boa":
                state = _read_model_state(engine, name, market_area)
                if state is None and config.extra_models_budget_s < 3600:
                    # The first fit of the networks cannot stop at the deadline.
                    raise RuntimeError("no stored state: start it once by hand with --extra-models-budget-s 20000")
                first_day = mlp_boa_first_input_day(_state_day(state) if state else None)
                inputs = (price, exaa, covariates)
                if price.empty or price.index.min() > pd.Timestamp(first_day).tz_localize(BERLIN_TZ):
                    history = PriceForecastConfig(market_area=market_area, train_days=(target_date - first_day).days)
                    inputs = load_oeds_inputs(engine, market_area, target_date, history)[:3]
                level, state = mlp_boa_level(state, *inputs, target_date, deadline)
                if state is not None:
                    _write_model_state(engine, name, market_area, _state_day(state), state)
                if level is None:
                    raise TimeoutError(f"online learning reached {_state_day(state)} only")
            else:
                raise ValueError(f"unknown model {name!r}")
            if level.isna().any():
                raise ValueError("incomplete level")
            levels.append(level)
            status[name] = f"ok in {time.monotonic() - started:.0f} s"
        except Exception as exc:  # an optional model must never stop the forecast
            status[name] = f"left out: {type(exc).__name__}: {exc}"
        print(f"Base model {name}: {status[name]}")
    return levels, status


def load_no_exaa_inputs(engine, target_date: date, price: pd.Series, covariates: pd.DataFrame) -> NoExaaInputs:
    """Hourly inputs of the model without EXAA. `price` and `covariates` of the regular
    forecast (fresh ENTSO-E API and EPEX rows) come first for DE-LU, the File Library
    fills the longer history and the neighbours."""
    day_start = pd.Timestamp(target_date).tz_localize(BERLIN_TZ)
    end = day_start + pd.DateOffset(days=1)
    zones = (*WEATHER_REGION, "CH")
    params = {
        "start": (day_start - pd.DateOffset(days=INPUT_DAYS)).tz_convert("UTC"),
        "long_start": (day_start - pd.DateOffset(days=WEATHER_DAYS)).tz_convert("UTC"),
        "day_start": day_start.tz_convert("UTC"),
        "end": end.tz_convert("UTC"),
        "zones": list(zones),
    }

    def read(conn, sql: str, values: str, columns: list[str]) -> pd.DataFrame:
        frame = pd.read_sql_query(text(sql), conn, params=params)
        frame["ts"] = pd.to_datetime(frame["ts"], utc=True)
        return frame.pivot(index="ts", columns=columns, values=values).astype(float).sort_index()

    with engine.connect() as conn:
        prices = read(
            conn,
            """
            SELECT date_trunc('hour', "DateTime(UTC)") AS ts, "AreaMapCode" AS zone, AVG("Price[Currency/MWh]") AS price
            FROM entsoe_files."EnergyPrices"
            WHERE "DateTime(UTC)" >= :start AND "DateTime(UTC)" < :day_start AND "AreaMapCode" = ANY(:zones)
              AND "ContractType" = 'Day-ahead' AND TRIM(COALESCE("Sequence", '')) IN ('', '1') AND "Currency" = 'EUR'
            GROUP BY 1, 2
            """,
            "price",
            "zone",
        )
        load = read(
            conn,
            """
            SELECT date_trunc('hour', "DateTime(UTC)") AS ts, "AreaMapCode" AS zone, AVG("TotalLoad[MW]") AS load_mw
            FROM entsoe_files."DayAheadTotalLoadForecast"
            WHERE "DateTime(UTC)" >= :start AND "DateTime(UTC)" < :end AND "AreaMapCode" = ANY(:zones)
              AND "AreaTypeCode" LIKE '%BZN%'
            GROUP BY 1, 2
            """,
            "load_mw",
            "zone",
        )
        renewables = read(
            conn,
            """
            SELECT ts, zone, kind, SUM(mw) AS mw FROM (
                SELECT date_trunc('hour', "DateTime(UTC)") AS ts, "AreaMapCode" AS zone,
                       CASE WHEN "ProductionType" = 'Solar' THEN 'solar' ELSE 'wind' END AS kind,
                       AVG("DayAheadGenerationForecast[MW]") AS mw
                FROM entsoe_files."GenerationForecastsForWindAndSolar"
                WHERE "DateTime(UTC)" >= :long_start AND "DateTime(UTC)" < :day_start
                  AND "AreaMapCode" = ANY(:zones) AND "AreaMapCode" <> 'CH' AND "AreaTypeCode" LIKE '%BZN%'
                GROUP BY 1, 2, 3, "ProductionType"
            ) hourly
            GROUP BY 1, 2, 3
            """,
            "mw",
            ["zone", "kind"],
        )
        weather = pd.read_sql_query(
            text(
                """
                SELECT run_time, valid_time, region, wind_speed_100m_ms AS wind,
                       shortwave_radiation_wm2 AS radiation, temperature_2m_c AS temperature
                FROM ecmwf_ifs.region_forecast
                WHERE run_time >= :long_start AND run_time < :day_start AND EXTRACT(HOUR FROM run_time AT TIME ZONE 'UTC') = 0
                """
            ),
            conn,
            params=params,
        )
        gas = pd.read_sql_query(
            text(
                """
                SELECT gas_day AS day, AVG(value::float) AS value FROM tradinghub.report_values
                WHERE report_id = 'PricesEnergyImbalance' AND measure = 'VTPDailyAveragePrice' GROUP BY 1 ORDER BY 1
                """
            ),
            conn,
        )
        co2 = pd.read_sql_query(
            text("SELECT auction_date AS day, AVG(price_eur_per_t) AS value FROM eex_eua_auctions.eua_daily_price GROUP BY 1 ORDER BY 1"),
            conn,
        )
    for column in ("run_time", "valid_time"):
        weather[column] = pd.to_datetime(weather[column], utc=True)
    weather = weather.pivot(index=["run_time", "valid_time"], columns="region", values=["wind", "radiation", "temperature"])
    weather.columns = [f"{name}_{region}" for name, region in weather.columns]

    def hourly(series: pd.Series, until: pd.Timestamp) -> pd.Series:
        series = series[series.index < until]
        return series.groupby(series.index.floor("h")).mean()

    fresh = pd.DataFrame({HOME: hourly(price, day_start)})
    prices = fresh.combine_first(prices)
    if "load_mw" in covariates.columns:
        load = pd.DataFrame({HOME: hourly(covariates["load_mw"].dropna(), end)}).combine_first(load)
    return NoExaaInputs(
        prices=prices,
        load=load,
        renewables=renewables,
        weather=weather,
        gas=gas.set_index(pd.to_datetime(gas["day"]))["value"],
        co2=co2.set_index(pd.to_datetime(co2["day"]))["value"],
    )


def compute_no_exaa_level(
    engine, market_area: str, target_date: date, price: pd.Series, covariates: pd.DataFrame
) -> tuple[pd.Series | None, str]:
    """Hourly level of the model without EXAA and a status for the run's source summary.
    Any failure (a missing table, no weather run of today) leaves LEAR without EXAA."""
    if market_area.replace("-", "_") != HOME:
        return None, "left out: DE_LU only"
    started = time.monotonic()
    try:
        level = no_exaa_level(load_no_exaa_inputs(engine, target_date, price, covariates), target_date)
        status = f"ok in {time.monotonic() - started:.0f} s"
    except Exception as exc:  # LEAR without EXAA is the fallback
        level, status = None, f"left out: {type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}"
    print(f"Model without EXAA: {status}")
    return level, status


def run_prepare_swiss(args: argparse.Namespace) -> int:
    """Fit the model without EXAA with the Swiss price of past days and store it for
    `--swiss-update`: that price is out minutes before the deadline, too late for a
    fit of several minutes. Once per target day; any failure only means that the
    update does without this model."""
    target_date = _parse_target_date(args.target_date)
    if args.market_area.replace("-", "_") != HOME:
        print("Swiss fit: DE_LU only; nothing to do.")
        return 0
    engine = create_engine(resolve_database_uri(args.database_uri))
    started = time.monotonic()
    try:
        ensure_forecast_schema(engine)
        stored = _read_model_state(engine, SWISS_FIT, args.market_area)
        if stored is not None and pickle.loads(stored)["day"] == target_date:
            print(f"Swiss fit: already prepared for {target_date}.")
            return 0
        config = PriceForecastConfig(market_area=args.market_area, train_days=args.train_days)
        price, _, covariates, _ = load_oeds_inputs(engine, args.market_area, target_date, config)
        prepared = prepare_swiss_level(load_no_exaa_inputs(engine, target_date, price, covariates), target_date)
        _write_model_state(engine, SWISS_FIT, args.market_area, target_date, pickle.dumps(prepared))
    except Exception as exc:  # optional: the regular forecast is already submitted
        print(f"Swiss fit: left out: {type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}")
        return 0
    print(f"Swiss fit: prepared for {target_date} in {time.monotonic() - started:.0f} s.")
    return 0


def compute_swiss_no_exaa_level(
    engine, market_area: str, target_date: date, swiss: pd.Series
) -> tuple[pd.Series | None, str]:
    """Hourly level of the prepared fit (`run_prepare_swiss`) for the Swiss price of
    the target day, and a status for the run's source summary."""
    try:
        stored = _read_model_state(engine, SWISS_FIT, market_area)
        prepared = pickle.loads(stored) if stored is not None else None
        if prepared is None or prepared["day"] != target_date:
            raise ValueError(f"not prepared for {target_date}")
        level = swiss_no_exaa_level(prepared, swiss)
        if level.reindex(swiss.index).isna().any():
            raise ValueError("incomplete level")
        status = "ok"
    except Exception as exc:  # the update does without this model
        level, status = None, f"left out: {type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}"
    print(f"Model without EXAA, with the Swiss price: {status}")
    return level, status


def _backtest_dates(target_date: date, days: int) -> list[date]:
    if days <= 0:
        return []
    end = pd.Timestamp(target_date) - pd.Timedelta(days=1)
    start = end - pd.Timedelta(days=days - 1)
    return [stamp.date() for stamp in pd.date_range(start, end, freq="D")]


def run_self_test(args: argparse.Namespace) -> int:
    config = PriceForecastConfig(
        market_area=args.market_area,
        train_days=args.train_days,
    )
    target_date = _parse_target_date(args.target_date)
    price, exaa, covariates = generate_self_test_series(days=max(args.train_days + args.backtest_days + 20, 120), end_date=target_date)
    result = forecast_day_upstream(price, exaa, covariates, target_date, config, variant=args.upstream_variant)
    print(f"Self-test forecast rows: {len(result.point_forecast)}")
    print(result.metrics.to_string(index=False))

    dates = _backtest_dates(target_date, args.backtest_days)
    if dates:
        _, metrics = backtest_forecast_upstream(price, exaa, covariates, dates, config, variant=args.upstream_variant)
        aggregate = metrics[metrics["target_date"].isna()] if "target_date" in metrics.columns else metrics
        print("Self-test backtest aggregate:")
        print(aggregate.to_string(index=False))
    return 0


def run_db_forecast(args: argparse.Namespace) -> int:
    target_date = _parse_target_date(args.target_date)
    config = PriceForecastConfig(
        market_area=args.market_area,
        train_days=args.train_days,
    )
    if args.extra_models_budget_s is not None:
        config = replace(config, extra_models_budget_s=args.extra_models_budget_s)
    engine = create_engine(resolve_database_uri(args.database_uri))
    try:
        ensure_forecast_schema(engine)
        price, exaa, covariates, source_summary = load_oeds_inputs(engine, args.market_area, target_date, config)
    except SQLAlchemyError as exc:
        print(f"Price forecast could not connect to the OEDS database: {_short_sqlalchemy_error(exc)}", file=sys.stderr)
        return 2
    run_id = str(uuid.uuid4())

    variant = args.upstream_variant
    own_level, own_status = None, "not needed"
    if variant in {"exaa", "exaa_only"} and not _has_full_day(exaa, target_date):
        # Without the EXAA of the target day the feature row is forward-filled from the
        # day before, so LEAR would read yesterday's EXAA as today's (14 Nov 2026, EXAA
        # published at 13:55 UTC: RMSE 47.9 against 12.0 of the EXAA). Use LEAR
        # without EXAA inputs instead, with the hourly level of the model without EXAA.
        print("EXAA of the target day is incomplete: forecasting with variant 'base'.")
        variant = "base"
        own_level, own_status = compute_no_exaa_level(engine, args.market_area, target_date, price, covariates)
    # The further base models were tested with the EXAA of the target day only.
    extra_levels, extra_status = [], {}
    if variant in {"exaa", "exaa_only"} and config.extra_models:
        extra_levels, extra_status = compute_extra_levels(
            engine, args.market_area, target_date, config, price, exaa, covariates
        )
    source_summary = source_summary | {"extra_models": extra_status, "no_exaa_model": own_status}
    try:
        result = forecast_day_upstream(
            price, exaa, covariates, target_date, config, variant=variant, extra_levels=extra_levels, own_level=own_level
        )
    except UpstreamBackendUnavailable as exc:
        write_run(
            engine,
            run_id,
            target_date,
            args.market_area,
            "day_ahead",
            "failed",
            config,
            source_summary,
            message=str(exc),
        )
        print(f"Price forecast failed: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        write_run(
            engine,
            run_id,
            target_date,
            args.market_area,
            "day_ahead",
            "skipped",
            config,
            source_summary,
            message=str(exc),
        )
        print(f"Price forecast skipped: {exc}")
        return 0 if args.skip_if_insufficient_data else 1

    shift = 0.0
    if variant in {"exaa", "exaa_only"} and exaa_is_stale(target_date):
        shift = stale_exaa_shift(price, exaa, target_date, config)
        print(
            f"EXAA of the target day is from an earlier auction: EXAA weight {config.stale_exaa_weight}, "
            f"shift {shift:+.1f} EUR/MWh from the day before's SDAC - EXAA."
        )
    source_summary = source_summary | {"upstream_variant": variant, "stale_exaa_shift_eur_mwh": shift}
    write_run(
        engine,
        run_id,
        target_date,
        args.market_area,
        "day_ahead",
        "writing",
        config,
        source_summary,
        train_start_utc=result.train_start_utc,
        train_end_utc=result.train_end_utc,
    )
    try:
        write_forecast_result(engine, run_id, args.market_area, result, target_date)
    except Exception as exc:
        update_run_status(engine, run_id, "failed", str(exc))
        raise
    update_run_status(engine, run_id, "completed")
    superseded_count = mark_previous_runs_superseded(engine, run_id, args.market_area, target_date, "day_ahead")
    print(f"Price forecast written: run_id={run_id}, rows={len(result.point_forecast)}")
    if superseded_count:
        print(f"Superseded previous day-ahead forecast runs: {superseded_count}")

    dates = _backtest_dates(target_date, args.backtest_days)
    if dates:
        backtest_run_id = str(uuid.uuid4())
        _, metrics = backtest_forecast_upstream(price, exaa, covariates, dates, config, variant=args.upstream_variant)
        write_run(
            engine,
            backtest_run_id,
            target_date,
            args.market_area,
            "backtest",
            "writing",
            config,
            source_summary | {"backtest_days": args.backtest_days},
        )
        metrics = metrics.copy()
        metrics["run_id"] = backtest_run_id
        try:
            metrics[["run_id", "target_date", "metric", "value"]].to_sql(
                "metrics",
                engine,
                schema=FORECAST_SCHEMA,
                if_exists="append",
                index=False,
            )
        except Exception as exc:
            update_run_status(engine, backtest_run_id, "failed", str(exc))
            raise
        update_run_status(engine, backtest_run_id, "completed")
        backtest_superseded_count = mark_previous_runs_superseded(
            engine,
            backtest_run_id,
            args.market_area,
            target_date,
            "backtest",
        )
        print(f"Backtest metrics written: run_id={backtest_run_id}, days={args.backtest_days}")
        if backtest_superseded_count:
            print(f"Superseded previous backtest runs: {backtest_superseded_count}")

    deleted_count = cleanup_old_runs(engine, args.retention_days)
    if deleted_count:
        print(f"Deleted old price forecast runs beyond retention: {deleted_count}")

    return 0


def run_swiss_update(args: argparse.Namespace) -> int:
    """Bring the Swiss day-ahead price of the target day into the latest forecast and
    write the result as a new run. The quarter-hour shape does not change, the hourly
    level does:

    - with EXAA: `swiss_weight` of the way to swiss_level, unless CH and EXAA are too
      far apart (swiss_gap_too_large); on days with stale EXAA then
      `no_exaa_stale_weight` of the way to the model without EXAA (run_prepare_swiss);
    - without EXAA: the level of the model without EXAA.

    Exit code 0 without a new run when the forecast was already updated, the Swiss
    price is not out yet (the job runs once a minute until it is there) or no step
    applies."""
    target_date = _parse_target_date(args.target_date)
    config = PriceForecastConfig(market_area=args.market_area)
    engine = create_engine(resolve_database_uri(args.database_uri))
    with engine.connect() as conn:
        run = conn.execute(
            text(
                f"""
                SELECT run_id, source_summary_json, train_start_utc, train_end_utc
                FROM "{FORECAST_SCHEMA}".forecast_runs
                WHERE market_area = :market_area AND target_date = :target_date
                  AND variant = 'day_ahead' AND status = 'completed'
                ORDER BY created_at DESC
                LIMIT 1
                """
            ),
            {"market_area": args.market_area, "target_date": target_date},
        ).one_or_none()
        if run is None:
            print(f"Swiss update: no completed forecast for {target_date} yet; nothing to do.")
            return 0
        summary = json.loads(run.source_summary_json)
        if "swiss_update_of" in summary:
            print(f"Swiss update: forecast run {run.run_id} already holds the Swiss price; nothing to do.")
            return 0
        with_exaa = summary.get("upstream_variant") in {"exaa", "exaa_only"}
        point = pd.read_sql_query(
            text(
                f'SELECT delivery_start_utc, delivery_end_utc, value_eur_mwh FROM "{FORECAST_SCHEMA}".point_forecasts '
                "WHERE run_id = :run_id ORDER BY delivery_start_utc"
            ),
            conn,
            params={"run_id": run.run_id},
        )

    history = PriceForecastConfig(market_area=args.market_area, train_days=config.swiss_train_days)
    start, end = _delivery_bounds(target_date, config.swiss_train_days)
    swiss = load_swiss_price(engine, start, end)
    day_start = pd.Timestamp(target_date).tz_localize(BERLIN_TZ)
    target_hours = pd.date_range(day_start, day_start + pd.DateOffset(days=1), freq="h", inclusive="left").tz_convert("UTC")
    if swiss.reindex(target_hours).isna().any():
        print(f"Swiss update: the Swiss day-ahead price of {target_date} is not published yet.")
        return 0
    own, own_status = None, "not needed"
    if not with_exaa or exaa_is_stale(target_date):
        own, own_status = compute_swiss_no_exaa_level(engine, args.market_area, target_date, swiss.reindex(target_hours))
    price, exaa, covariates, _ = load_oeds_inputs(engine, args.market_area, target_date, history)

    level = None
    if with_exaa:
        # Only when Switzerland is not decoupled from the EXAA.
        exaa_day = exaa[(exaa.index >= target_hours[0]) & (exaa.index < target_hours[-1] + pd.Timedelta(hours=1))]
        gap = float(swiss.reindex(target_hours).mean() - exaa_day.mean())
        if swiss_gap_too_large(gap, target_date, config):
            print(f"Swiss update: CH - EXAA of {target_date} is {gap:+.0f} EUR/MWh, too far apart for the Swiss model.")
        else:
            level = swiss_level(price, exaa, swiss, covariates, target_date, config)
            if level is None:
                print(f"Swiss update: not enough data for the Swiss model of {target_date}.")
    if level is None and own is None:
        print("Swiss update: forecast unchanged.")
        return 0

    point["delivery_start_utc"] = pd.to_datetime(point["delivery_start_utc"], utc=True)
    hour = pd.DatetimeIndex(point["delivery_start_utc"]).floor("h")
    current = point["value_eur_mwh"].groupby(hour).transform("mean").to_numpy()
    updated = current
    if level is not None:
        updated = (1 - config.swiss_weight) * updated + config.swiss_weight * level.reindex(hour).to_numpy()
    if own is not None:
        weight = config.no_exaa_stale_weight if with_exaa else 1.0
        updated = (1 - weight) * updated + weight * own.reindex(hour).to_numpy()
    shift = pd.Series(updated - current, index=point["delivery_start_utc"])
    if with_exaa:
        # Quantiles: recomputed around the forecast before the shift, with the Swiss
        # price as further input of the boosted quantiles when the Swiss model applies,
        # then moved along with the point forecast.
        quantiles = mixed_quantiles(
            point, price, exaa, covariates, target_date, config, swiss if level is not None else None
        )
        quantiles["value_eur_mwh"] = quantiles["value_eur_mwh"] + shift.reindex(quantiles["delivery_start_utc"]).to_numpy()
        point["value_eur_mwh"] = point["value_eur_mwh"] + shift.to_numpy()
    else:
        point["value_eur_mwh"] = point["value_eur_mwh"] + shift.to_numpy()
        quantiles = own_level_quantiles(point, price, own, config)

    run_id = str(uuid.uuid4())
    summary = summary | {
        "swiss_update_of": run.run_id,
        "swiss_level_shift_mean_eur_mwh": round(float(shift.mean()), 2),
        "swiss_model": "ok" if level is not None else "left out",
        "no_exaa_swiss_model": own_status,
    }
    write_run(
        engine,
        run_id,
        target_date,
        args.market_area,
        "day_ahead",
        "writing",
        config,
        summary,
        train_start_utc=run.train_start_utc,
        train_end_utc=run.train_end_utc,
    )
    result = SimpleNamespace(point_forecast=point, quantile_forecast=quantiles, metrics=pd.DataFrame())
    try:
        write_forecast_result(engine, run_id, args.market_area, result, target_date)
    except Exception as exc:
        update_run_status(engine, run_id, "failed", str(exc))
        raise
    update_run_status(engine, run_id, "completed")
    mark_previous_runs_superseded(engine, run_id, args.market_area, target_date, "day_ahead")
    print(
        f"Swiss update: hourly level moved by {shift.mean():+.1f} EUR/MWh on average, "
        f"run_id={run_id} replaces {run.run_id}."
    )
    if args.submit:
        from scripts.submit_energy_arena import main as submit_energy_arena

        return submit_energy_arena(["--market-area", args.market_area, "--target-date", str(target_date)])
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run OEDS day-ahead price forecast.")
    parser.add_argument("--database-uri", default=_env_default("OEDS_PRICE_FORECAST_DATABASE_URI", DEFAULT_DATABASE_URI))
    parser.add_argument("--market-area", default=_env_default("OEDS_PRICE_FORECAST_MARKET_AREA", "DE_LU"))
    parser.add_argument("--target-date")
    parser.add_argument("--train-days", type=int, default=_env_int("OEDS_PRICE_FORECAST_TRAIN_DAYS", 364))
    parser.add_argument("--backtest-days", type=int, default=_env_int("OEDS_PRICE_FORECAST_BACKTEST_DAYS", 0))
    parser.add_argument("--retention-days", type=int, default=_env_int("OEDS_PRICE_FORECAST_RETENTION_DAYS", 180))
    parser.add_argument(
        "--upstream-variant",
        choices=["exaa_only", "exaa"],
        default=_env_default("OEDS_PRICE_FORECAST_UPSTREAM_VARIANT", "exaa_only"),
    )
    parser.add_argument(
        "--extra-models-budget-s",
        type=float,
        help="seconds for the further base models (default PriceForecastConfig.extra_models_budget_s); "
        "a large value lets the online-learning model catch up, e.g. on its first run",
    )
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument(
        "--swiss-update",
        action="store_true",
        help="bring the Swiss day-ahead price into the latest forecast (no LEAR run)",
    )
    parser.add_argument(
        "--prepare-swiss",
        action="store_true",
        help="fit the model without EXAA for --swiss-update ahead of the Swiss price (several minutes)",
    )
    parser.add_argument("--submit", action="store_true", help="with --swiss-update: submit a new run to the Energy Arena")
    parser.add_argument(
        "--skip-if-insufficient-data",
        dest="skip_if_insufficient_data",
        action="store_true",
        default=_env_bool("OEDS_PRICE_FORECAST_SKIP_IF_INSUFFICIENT_DATA", True),
    )
    parser.add_argument(
        "--fail-if-insufficient-data",
        dest="skip_if_insufficient_data",
        action="store_false",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.self_test:
        return run_self_test(args)
    if args.prepare_swiss:
        return run_prepare_swiss(args)
    if args.swiss_update:
        return run_swiss_update(args)
    return run_db_forecast(args)


if __name__ == "__main__":
    sys.exit(main())
