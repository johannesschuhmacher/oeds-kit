#!/usr/bin/env python3
# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Flow-based market coupling data of the Core region from the JAO publication tool."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import re
import time

import pandas as pd
from sqlalchemy import BigInteger, Boolean, Column, DateTime, Float, MetaData, String, Table, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB

from crawler.common.crawler_utils import build_session, copy_upsert
from crawler.common.kit_base import KitCrawler


API_ENDPOINT = "https://publicationtool.jao.eu/core/api/data/"
# Core flow-based day-ahead market coupling went live for business day 2022-06-09.
DEFAULT_START_DATE = "2022-06-08"
# The API rejects ranges of more than two days.
MAX_CHUNK_DAYS = 2
DEFAULT_REQUEST_PAUSE_SECONDS = 0.5
REQUEST_TIMEOUT_SECONDS = 120
PAGE_SIZE = 100000

# API endpoint -> table. Each row of these endpoints is one time step with one
# column per zone, hub or border; they are stored long, one row per column.
VALUE_PRODUCTS = {
    "maxNetPos": "max_net_positions",
    "maxExchanges": "max_exchanges",
    "referenceNetPosition": "reference_net_positions",
    "d2cf": "d2cf",
    "atc": "atc",
    "allocationConstraint": "allocation_constraints",
}

# Critical network elements and contingencies, only the presolved ones (the
# constraints of the flow-based domain); all CNECs are about 20,000 rows an hour.
CNEC_PRODUCTS = {
    "finalComputation": "final_computation_presolved",
    "preFinalComputation": "prefinal_computation_presolved",
}

CNEC_COLUMNS = {
    "isDfp": Boolean,
    "domainStatus": String,
    "tso": String,
    "cneName": String,
    "cneStatus": String,
    "cneEic": String,
    "direction": String,
    "hubFrom": String,
    "hubTo": String,
    "substationFrom": String,
    "substationTo": String,
    "elementType": String,
    "fmaxType": String,
    "contTso": String,
    "contName": String,
    "presolved": Boolean,
    "cnec": Boolean,
    "ram": Float,
    "minRamFactor": Float,
    "minRamTarget": Float,
    "justification": String,
    "imax": Float,
    "u": Float,
    "fmax": Float,
    "frm": Float,
    "frefInit": Float,
    "fnrao": Float,
    "fref": Float,
    "fcore": Float,
    "fall": Float,
    "fuaf": Float,
    "amr": Float,
    "cva": Float,
    "iva": Float,
    "ftotalLtn": Float,
    "fltn": Float,
}

metadata_info = {
    "schema_name": "jao_core",
    "data_source": "https://publicationtool.jao.eu/core/",
    "license": "https://www.jao.eu/terms-conditions",
    "description": "Flow-based market coupling data of the Core region (JAO publication tool).",
    "contact": "",
}


def snake_case(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()


class JaoCoreCrawler(KitCrawler):
    def __init__(self, crawler_name: str, config: dict):
        super().__init__(crawler_name, config)
        self.session = build_session(retries=5, backoff_factor=2.0)
        self.metadata = MetaData(schema=self.schema_name)
        self.tables: dict[str, Table] = {}
        self._define_tables()

    def _define_tables(self) -> None:
        for table_name in VALUE_PRODUCTS.values():
            self.tables[table_name] = Table(
                table_name,
                self.metadata,
                Column("datetime_utc", DateTime(timezone=True), nullable=False),
                Column("name", String, nullable=False),
                Column("value", Float),
                UniqueConstraint("datetime_utc", "name", name=f"unique_jao_{table_name}"),
            )
        for table_name in CNEC_PRODUCTS.values():
            self.tables[table_name] = Table(
                table_name,
                self.metadata,
                Column("id", BigInteger, nullable=False),
                Column("datetime_utc", DateTime(timezone=True), nullable=False),
                *(Column(snake_case(name), kind) for name, kind in CNEC_COLUMNS.items()),
                Column("contingencies", JSONB),
                Column("ptdf", JSONB),
                UniqueConstraint("id", name=f"unique_jao_{table_name}"),
            )

    def _products(self) -> dict[str, str]:
        products = dict(VALUE_PRODUCTS)
        if self.config.get("include_cnecs", False):
            products.update(CNEC_PRODUCTS)
        return products

    def _fetch(self, endpoint: str, start: datetime, end: datetime) -> list[dict]:
        params = {
            "FromUtc": start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "ToUtc": end.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        }
        if endpoint in CNEC_PRODUCTS:
            params["Filter"] = json.dumps({"Presolved": True})
            params["Take"] = PAGE_SIZE
        rows: list[dict] = []
        while True:
            if endpoint in CNEC_PRODUCTS:
                params["Skip"] = len(rows)
            response = self.session.get(f"{API_ENDPOINT}{endpoint}", params=params, timeout=REQUEST_TIMEOUT_SECONDS)
            response.raise_for_status()
            payload = response.json()
            page = payload.get("data") or []
            rows.extend(page)
            total = payload.get("totalRowsWithFilter")
            if total is None or not page or len(rows) >= total:
                return rows

    @staticmethod
    def _value_rows(rows: list[dict]) -> pd.DataFrame:
        """One row per time step and column; empty values (zones or hubs not yet in Core) are dropped."""
        if not rows:
            return pd.DataFrame(columns=["datetime_utc", "name", "value"])
        frame = pd.DataFrame(rows).drop(columns="id", errors="ignore")
        frame = frame.melt(id_vars="dateTimeUtc", var_name="name", value_name="value")
        frame["value"] = pd.to_numeric(frame["value"], errors="coerce")
        frame = frame.dropna(subset=["value"])
        frame["datetime_utc"] = pd.to_datetime(frame.pop("dateTimeUtc"), utc=True)
        return frame[["datetime_utc", "name", "value"]]

    @staticmethod
    def _cnec_rows(rows: list[dict]) -> pd.DataFrame:
        records = []
        for row in rows:
            record = {"id": row["id"], "datetime_utc": row["dateTimeUtc"]}
            record.update({snake_case(name): row.get(name) for name in CNEC_COLUMNS})
            record["contingencies"] = json.dumps(row.get("contingencies"))
            ptdf = {key[len("ptdf_"):]: value for key, value in row.items() if key.startswith("ptdf_") and value is not None}
            record["ptdf"] = json.dumps(ptdf)
            records.append(record)
        frame = pd.DataFrame(records)
        if not frame.empty:
            frame["datetime_utc"] = pd.to_datetime(frame["datetime_utc"], utc=True)
        return frame

    def _start_day(self, table_name: str) -> date:
        """The day before the last stored time step, so a day published in parts is completed."""
        fallback = pd.Timestamp(str(self.config.get("default_start_date", DEFAULT_START_DATE))).date()
        with self.engine.connect() as conn:
            latest = conn.execute(text(f'SELECT max(datetime_utc) FROM "{self.schema_name}"."{table_name}"')).scalar()
        if latest is None:
            return fallback
        return max(fallback, pd.Timestamp(latest).tz_convert("UTC").date() - timedelta(days=1))

    def _load(self, endpoint: str, table_name: str) -> None:
        table = self.tables[table_name]
        constraint = next(c for c in table.constraints if isinstance(c, UniqueConstraint))
        key_columns = list(constraint.columns.keys())
        chunk_days = min(int(self.config.get("chunk_days", MAX_CHUNK_DAYS)), MAX_CHUNK_DAYS)
        pause = float(self.config.get("request_pause_seconds", DEFAULT_REQUEST_PAUSE_SECONDS))
        # Day-ahead data: the next delivery day is published in the morning of the day before.
        end_day = datetime.now(timezone.utc).date() + timedelta(days=2)
        day = self._start_day(table_name)
        written = 0
        while day < end_day:
            next_day = min(day + timedelta(days=chunk_days), end_day)
            start = datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc)
            end = datetime.combine(next_day, datetime.min.time(), tzinfo=timezone.utc)
            rows = self._fetch(endpoint, start, end)
            frame = self._cnec_rows(rows) if endpoint in CNEC_PRODUCTS else self._value_rows(rows)
            written += copy_upsert(self.engine, table, frame, constraint.name, key_columns)
            day = next_day
            if day < end_day and pause > 0:
                time.sleep(pause)
        self.logger.info("JAO Core %s: %s rows written", table_name, written)

    def run(self):
        self.metadata.create_all(self.engine)
        for endpoint, table_name in self._products().items():
            self._load(endpoint, table_name)

        metadata = dict(metadata_info, schema_name=self.schema_name, data_date=date.today().isoformat())
        metadata["temporal_start"] = str(self.config.get("default_start_date", DEFAULT_START_DATE))
        metadata["temporal_end"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        self.set_metadata(metadata)
