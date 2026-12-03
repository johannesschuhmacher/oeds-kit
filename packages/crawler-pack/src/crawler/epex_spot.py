# SPDX-FileCopyrightText: Johannes Schuhmacher, Andre Meyer
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
EPEX SPOT market data crawler.

The crawler imports German EPEX SPOT intraday market data from the market-data
SFTP service into PostgreSQL:

- Intraday Continuous end-of-day statistics
- Intraday Continuous indices
- Intraday Continuous transaction ZIP files
- Pan-European intraday auction prices and volumes for IDA1, IDA2, and IDA3
- Day-ahead (SDAC) auction prices and volumes of DE-LU
- Day-ahead indices, and the aggregated curves and block bids of the auctions

With ``include_history`` it also loads the archives on the server once: the
day-ahead auction since 2005 (DE-AT until Sep 2018), the 15-minute intraday call
auction, intraday continuous results, indices and transactions since 2001, and
the Phelix DE/AT index.
"""

from __future__ import annotations

import gzip
import io
import os
import re
import stat
import tempfile
import warnings
import zipfile
from typing import Callable, Iterator

import pandas as pd
import paramiko
from dotenv import load_dotenv
from sqlalchemy import (
    BigInteger, Column, Date, DateTime, Float, Integer, MetaData, String, Table, UniqueConstraint, inspect, text,
)

from crawler.common.crawler_utils import copy_upsert
from crawler.common.kit_base import KitCrawler
from crawler.common.local_env import load_crawler_dotenv


EPEX_SOURCE_URL = "sftp://sftp.marketdata.epexspot.com/germany"
DEFAULT_HOST = "sftp.marketdata.epexspot.com"
DEFAULT_PORT = 22
DEFAULT_MARKET_AREA = "DE"
BERLIN_TZ = "Europe/Berlin"

CONTINUOUS_STATISTICS_DIR = "/germany/Intraday Continuous/EOD/Results"
CONTINUOUS_INDEX_DIR = "/germany/Intraday Continuous/Indices/Intraday indices"
CONTINUOUS_TRADES_DIR = "/germany/Intraday Continuous/EOD/Transactions"

IDA_CURRENT_PRICE_VOLUME_DIRS = {
    "IDA1": "/germany/Intraday Auction/Pan-European IDA1/Current/Prices_Volumes",
    "IDA2": "/germany/Intraday Auction/Pan-European IDA2/Current/Prices_Volumes",
    "IDA3": "/germany/Intraday Auction/Pan-European IDA3/Current/Prices_Volumes",
}

DAY_AHEAD_PRICE_VOLUME_DIR = "/germany/Day-Ahead Auction/Quarter-hourly/Current/Prices_Volumes"
DAY_AHEAD_INDEX_DIR = "/germany/Day-Ahead Auction/Indices/Current"

# Auction name and folder of the files that are still updated daily.
CURRENT_CURVE_DIRS = {
    "DA": "/germany/Day-Ahead Auction/Quarter-hourly/Current/Aggregated curves",
    "IDA1": "/germany/Intraday Auction/Pan-European IDA1/Current/Aggregated curves",
    "IDA2": "/germany/Intraday Auction/Pan-European IDA2/Current/Aggregated curves",
    "IDA3": "/germany/Intraday Auction/Pan-European IDA3/Current/Aggregated curves",
}
CURRENT_BLOCK_BID_DIRS = {
    "DA": "/germany/Day-Ahead Auction/Quarter-hourly/Current/Block bids",
    "IDA1": "/germany/Intraday Auction/Pan-European IDA1/Current/Block bids",
    "IDA2": "/germany/Intraday Auction/Pan-European IDA2/Current/Block bids",
    "IDA3": "/germany/Intraday Auction/Pan-European IDA3/Current/Block bids",
}

# Archives that no longer change: (folder, kind of file, auction name). The kind
# selects the parser; each file is imported once and then listed in imported_files.
_DA_HOURLY = "/germany/Day-Ahead Auction/Hourly/Historical"
_DA_QUARTER = "/germany/Day-Ahead Auction/Quarter-hourly/Historical"
_CALL_15 = "/germany/Intraday Auction/15 call DE Auction/Historical"
_IDA = "/germany/Intraday Auction/Pan-European {}/Historical"
HISTORY_SOURCES = [
    ("/germany/DE-AT Day-Ahead Auction/Prices_Volumes", "auction", "DA"),
    (f"{_DA_HOURLY}/Prices_volumes", "auction", "DA"),
    (f"{_DA_QUARTER}/Prices_Volumes", "auction", "DA"),
    (f"{_CALL_15}/Prices_volumes", "auction", "15-call"),
    *[(f"{_IDA.format(name)}/Prices_Volumes", "auction", name) for name in ("IDA1", "IDA2", "IDA3")],
    ("/germany/Phelix/Historical/Prices_Volumes", "phelix", "PHELIX"),
    ("/germany/Phelix/Prices_Volumes", "phelix", "PHELIX"),
    ("/germany/DE-AT Intraday Continuous/Results", "statistics", None),
    ("/germany/Intraday Continuous/EOD/Historical/Results", "statistics", None),
    ("/germany/Intraday Continuous/Indices/Historical/Intraday indices", "indices", None),
    ("/germany/DE-AT Day-Ahead Auction/Block bids", "block_bids", "DA"),
    (f"{_DA_HOURLY}/Block bids", "block_bids", "DA"),
    (f"{_DA_QUARTER}/Block bids", "block_bids", "DA"),
    (f"{_CALL_15}/Block bids", "block_bids", "15-call"),
    *[(f"{_IDA.format(name)}/Block bids", "block_bids", name) for name in ("IDA1", "IDA2", "IDA3")],
    ("/germany/DE-AT Intraday Continuous/Transactions", "trades", None),
    ("/germany/Intraday Continuous/EOD/Historical/Transactions", "trades", None),
    ("/germany/DE-AT Day-Ahead Auction/Aggregated curves", "curves", "DA"),
    (f"{_DA_HOURLY}/Aggregated curves", "curves", "DA"),
    (f"{_DA_QUARTER}/Aggregated curves", "curves", "DA"),
    (f"{_CALL_15}/Aggregated curves", "curves", "15-call"),
    *[(f"{_IDA.format(name)}/Aggregated curves", "curves", name) for name in ("IDA1", "IDA2", "IDA3")],
]

DATASET_CONTINUOUS_STATISTICS = "continuous_statistics"
DATASET_CONTINUOUS_INDICES = "continuous_indices"
DATASET_CONTINUOUS_TRADES = "continuous_trades"
DATASET_INTRADAY_AUCTIONS = "intraday_auctions"
DATASET_DAY_AHEAD_AUCTION = "day_ahead_auction"
DATASET_DAY_AHEAD_INDICES = "day_ahead_indices"
DATASET_AUCTION_CURVES = "auction_curves"
DATASET_AUCTION_BLOCK_BIDS = "auction_block_bids"
DATASET_HISTORY = "history"
ALL_DATASETS = {
    DATASET_DAY_AHEAD_AUCTION,
    DATASET_CONTINUOUS_STATISTICS,
    DATASET_CONTINUOUS_INDICES,
    DATASET_CONTINUOUS_TRADES,
    DATASET_INTRADAY_AUCTIONS,
    DATASET_DAY_AHEAD_INDICES,
    DATASET_AUCTION_CURVES,
    DATASET_AUCTION_BLOCK_BIDS,
    DATASET_HISTORY,
}

# Product columns of the auction files: "Hour 3B Q2", "Hour 3A", "Hour1" (XLSX,
# Phelix) and "Volume H03A Q2" (block bids). Hour 3A/3B is the repeated hour of
# the end of summer time.
AUCTION_PRODUCT_COLUMN_RE = re.compile(
    r"^(?:Volume )?H(?:our ?)?(?P<hour>\d{1,2})(?P<suffix>[AB]?)(?: Q(?P<part>[1-4]))?$"
)
# Products of the old intraday files (until 2021): "24", "3B", "24qh4", "24hh2".
PRODUCT_CODE_RE = re.compile(
    r"^(?P<hour>\d{1,2})(?P<suffix>[AB]?)(?:(?P<kind>qh|hh)(?P<part>[1-4]))?$", re.IGNORECASE
)

# Columns of the old "Hour Values" / "Block Values" intraday results.
LEGACY_STATISTICS_COLUMNS = {
    "Volume Buy (MW)": "volume_buy",
    "Volume Buy (MWh)": "volume_buy",
    "Volume Sell (MW)": "volume_sell",
    "Volume Sell (MWh)": "volume_sell",
    "Low Price (EUR/MWh)": "low_price",
    "High Price (EUR/MWh)": "high_price",
    "Last Price (EUR/MWh)": "last_price",
    "Time Stamp of Last Price": "last_price_timestamp_utc",
    "Weighted Average Price": "weighted_average_price",
    "Average Price (EUR)": "weighted_average_price",
    "Index Price": "index_price",
    "ID3-Price": "id3_price",
    "ID1-Price": "id1_price",
    "Currency": "currency",
}


class EpexSpotCrawler(KitCrawler):
    """Crawler for German EPEX SPOT intraday market data."""

    def __init__(self, crawler_name: str, config: dict):
        load_crawler_dotenv()
        load_dotenv(override=False)
        super().__init__(crawler_name, config)

        self.metadata = MetaData(schema=self.schema_name)
        self.tables: dict[str, Table] = {}
        self.sftp: paramiko.SFTPClient | None = None
        self.transport: paramiko.Transport | None = None
        self._define_tables()

    def get_db_uri(self):
        # Prefer the scheduler/admin configuration. This prevents a stale local
        # EPEX_DATABASE_URI from silently redirecting scheduled writes.
        try:
            return super().get_db_uri()
        except KeyError:
            configured = os.getenv("EPEX_DATABASE_URI") or os.getenv("OEDS_EPEX_DATABASE_URI")
            if configured:
                return configured
            raise

    def _configured_start_time(self, key: str = "start_date") -> pd.Timestamp:
        configured = self.config.get(key) or self.config.get("start_date")
        if configured:
            start = pd.Timestamp(configured)
        else:
            start = pd.Timestamp(year=1970, month=1, day=1, tz=BERLIN_TZ)

        if start.tzinfo is None:
            return start.tz_localize(BERLIN_TZ).tz_convert("UTC")
        return start.tz_convert("UTC")

    def _update_interval(self) -> pd.Timedelta:
        return pd.Timedelta(days=int(self.config.get("update_interval_days", 14)))

    def _enabled_datasets(self) -> set[str]:
        configured = self.config.get("target_datasets")
        if configured:
            requested = {str(item) for item in configured}
            unknown = requested - ALL_DATASETS
            if unknown:
                raise ValueError(f"Unknown EPEX dataset(s): {', '.join(sorted(unknown))}")
            return requested

        enabled = set()
        if self.config.get("include_continuous_statistics", True):
            enabled.add(DATASET_CONTINUOUS_STATISTICS)
        if self.config.get("include_continuous_indices", True):
            enabled.add(DATASET_CONTINUOUS_INDICES)
        if self.config.get("include_intraday_auctions", True):
            enabled.add(DATASET_INTRADAY_AUCTIONS)
        if self.config.get("include_day_ahead_auction", True):
            enabled.add(DATASET_DAY_AHEAD_AUCTION)
        if self.config.get("include_continuous_trades", True):
            enabled.add(DATASET_CONTINUOUS_TRADES)
        if self.config.get("include_day_ahead_indices", True):
            enabled.add(DATASET_DAY_AHEAD_INDICES)
        if self.config.get("include_auction_curves", True):
            enabled.add(DATASET_AUCTION_CURVES)
        if self.config.get("include_auction_block_bids", True):
            enabled.add(DATASET_AUCTION_BLOCK_BIDS)
        if self.config.get("include_history", False):
            enabled.add(DATASET_HISTORY)
        return enabled

    def _get_secret(self, env_name: str, config_key: str) -> str | None:
        value = os.getenv(env_name)
        if value:
            return value
        configured = self.config.get(config_key)
        return str(configured) if configured else None

    def _define_tables(self) -> None:
        self.tables["continuous_statistics"] = Table(
            "continuous_statistics",
            self.metadata,
            Column("market_area", String, nullable=False),
            Column("delivery_start_utc", DateTime(timezone=True), nullable=False),
            Column("delivery_end_utc", DateTime(timezone=True), nullable=False),
            Column("low_price", Float),
            Column("high_price", Float),
            Column("last_price", Float),
            Column("weighted_average_price", Float),
            Column("currency", String),
            Column("last_price_timestamp_utc", DateTime(timezone=True)),
            Column("volume_buy", Float),
            Column("volume_sell", Float),
            Column("volume_unit", String),
            Column("source_file", String, nullable=False),
            Column("publication_time_utc", DateTime(timezone=True)),
            Column("download_time_utc", DateTime(timezone=True), nullable=False),
            # Only in the files until 2021.
            Column("index_price", Float),
            Column("id3_price", Float),
            Column("id1_price", Float),
            UniqueConstraint(
                "market_area",
                "delivery_start_utc",
                "delivery_end_utc",
                name="unique_epex_continuous_statistics",
            ),
        )

        self.tables["continuous_indices"] = Table(
            "continuous_indices",
            self.metadata,
            Column("market_area", String, nullable=False),
            Column("index_name", String, nullable=False),
            Column("time_resolution", String, nullable=False),
            Column("delivery_start_utc", DateTime(timezone=True), nullable=False),
            Column("delivery_end_utc", DateTime(timezone=True), nullable=False),
            Column("index_price", Float),
            Column("currency", String),
            Column("index_volume", Float),
            Column("volume_unit", String),
            Column("source_file", String, nullable=False),
            Column("publication_time_utc", DateTime(timezone=True)),
            Column("download_time_utc", DateTime(timezone=True), nullable=False),
            UniqueConstraint(
                "market_area",
                "index_name",
                "time_resolution",
                "delivery_start_utc",
                "delivery_end_utc",
                name="unique_epex_continuous_indices",
            ),
        )

        # The intraday auctions and the day-ahead auction share the file format.
        for table_name, constraint_name in (
            ("intraday_auction_prices_volumes", "unique_epex_intraday_auction_prices_volumes"),
            ("day_ahead_auction_prices_volumes", "unique_epex_day_ahead_auction_prices_volumes"),
        ):
            self.tables[table_name] = Table(
                table_name,
                self.metadata,
                Column("auction_name", String, nullable=False),
                Column("market_area", String, nullable=False),
                Column("metric", String, nullable=False),
                Column("delivery_day", Date, nullable=False),
                Column("delivery_start_utc", DateTime(timezone=True), nullable=False),
                Column("delivery_end_utc", DateTime(timezone=True), nullable=False),
                Column("time_label", String),
                Column("value", Float),
                Column("currency", String),
                Column("volume_unit", String),
                Column("source_file", String, nullable=False),
                Column("publication_time_utc", DateTime(timezone=True)),
                Column("download_time_utc", DateTime(timezone=True), nullable=False),
                UniqueConstraint(
                    "auction_name",
                    "market_area",
                    "metric",
                    "delivery_start_utc",
                    "delivery_end_utc",
                    name=constraint_name,
                ),
            )

        self.tables["continuous_trades"] = Table(
            "continuous_trades",
            self.metadata,
            Column("trade_id", String, nullable=False),
            Column("remote_trade_id", String),
            Column("side", String, nullable=False),
            Column("product", String),
            Column("delivery_start_utc", DateTime(timezone=True), nullable=False),
            Column("delivery_end_utc", DateTime(timezone=True), nullable=False),
            Column("execution_time_utc", DateTime(timezone=True), nullable=False),
            Column("delivery_area", String),
            Column("trade_phase", String),
            Column("user_defined_block", String),
            Column("self_trade", String),
            Column("price", Float),
            Column("currency", String),
            Column("volume", Float),
            Column("volume_unit", String),
            Column("order_id", String, nullable=False),
            Column("source_file", String, nullable=False),
            Column("publication_time_utc", DateTime(timezone=True)),
            Column("download_time_utc", DateTime(timezone=True), nullable=False),
            UniqueConstraint(
                "trade_id",
                "side",
                "order_id",
                name="unique_epex_continuous_trades",
            ),
        )

        # Trades in the format until 2022 ("Transaction Values"): one row per trade.
        self.tables["continuous_transactions"] = Table(
            "continuous_transactions",
            self.metadata,
            Column("trade_id", String, nullable=False),
            Column("product", String),
            Column("delivery_start_utc", DateTime(timezone=True), nullable=False),
            Column("delivery_end_utc", DateTime(timezone=True), nullable=False),
            Column("market_area_buy", String),
            Column("market_area_sell", String),
            Column("price", Float),
            Column("volume", Float),
            Column("execution_time_utc", DateTime(timezone=True)),
            Column("source_file", String, nullable=False),
            Column("publication_time_utc", DateTime(timezone=True)),
            Column("download_time_utc", DateTime(timezone=True), nullable=False),
            UniqueConstraint("trade_id", name="unique_epex_continuous_transactions"),
        )

        self.tables["day_ahead_indices"] = Table(
            "day_ahead_indices",
            self.metadata,
            Column("index_name", String, nullable=False),
            Column("modality", String),
            Column("business_product", String),
            Column("reference_index", String),
            Column("delivery_profile", String),
            Column("delivery_start_utc", DateTime(timezone=True), nullable=False),
            Column("delivery_end_utc", DateTime(timezone=True), nullable=False),
            Column("index_price", Float),
            Column("currency", String),
            Column("index_volume", Float),
            Column("volume_unit", String),
            Column("source_file", String, nullable=False),
            Column("download_time_utc", DateTime(timezone=True), nullable=False),
            UniqueConstraint(
                "index_name", "delivery_start_utc", "delivery_end_utc", name="unique_epex_day_ahead_indices",
            ),
        )

        # About 1000 points per curve and product; kept narrow (no file columns),
        # imported_files records the source.
        self.tables["auction_aggregated_curves"] = Table(
            "auction_aggregated_curves",
            self.metadata,
            Column("auction_name", String, nullable=False),
            Column("market_area", String, nullable=False),
            Column("delivery_start_utc", DateTime(timezone=True), nullable=False),
            Column("delivery_end_utc", DateTime(timezone=True), nullable=False),
            Column("side", String, nullable=False),
            Column("point", Integer, nullable=False),
            Column("price", Float),
            Column("volume", Float),
            UniqueConstraint(
                # Delivery start first, so MAX(delivery_start_utc) and time ranges use the index.
                "delivery_start_utc", "delivery_end_utc", "auction_name", "market_area", "side", "point",
                name="unique_epex_auction_aggregated_curves",
            ),
        )

        # One row per block bid and delivery period with a volume other than zero.
        self.tables["auction_block_bids"] = Table(
            "auction_block_bids",
            self.metadata,
            Column("auction_name", String, nullable=False),
            Column("market_area", String, nullable=False),
            Column("delivery_day", Date, nullable=False),
            Column("block_id", String, nullable=False),
            Column("block_type", String),
            Column("block_code_prm", String),
            Column("execution", String),
            Column("limit_price", Float),
            Column("currency", String),
            Column("mar", Float),
            Column("aar", Float),
            Column("delivery_start_utc", DateTime(timezone=True), nullable=False),
            Column("delivery_end_utc", DateTime(timezone=True), nullable=False),
            Column("time_label", String),
            Column("volume", Float),
            Column("source_file", String, nullable=False),
            UniqueConstraint(
                "auction_name", "market_area", "delivery_day", "block_id", "delivery_start_utc", "delivery_end_utc",
                name="unique_epex_auction_block_bids",
            ),
        )

        # Remote files already written to the database, identified by path, size and
        # modification time. Trade archives are 1M+ rows each and never change once
        # published; without this every run re-imported the whole update window.
        self.tables["imported_files"] = Table(
            "imported_files",
            self.metadata,
            Column("remote_path", String, primary_key=True),
            Column("file_size", BigInteger, primary_key=True),
            Column("file_mtime", BigInteger, primary_key=True),
            Column("rows", BigInteger, nullable=False),
            Column("imported_at", DateTime(timezone=True), nullable=False),
        )

    def _ensure_tables(self) -> None:
        self.metadata.create_all(self.engine)
        # The trade table grows by about 1M rows a day. Without this index every run
        # (MAX(delivery_start_utc)) and every dashboard query scans the whole table.
        with self.engine.begin() as conn:
            for table in ("continuous_trades", "continuous_transactions"):
                conn.execute(text(
                    f'CREATE INDEX IF NOT EXISTS idx_epex_{table}_delivery_start '
                    f'ON "{self.schema_name}".{table} (delivery_start_utc)'
                ))
            # create_all does not add columns to an existing table. ALTER TABLE locks the
            # table even when the column exists, so it only runs for a missing column.
            existing = {
                column["name"]
                for column in inspect(conn).get_columns("continuous_statistics", schema=self.schema_name)
            }
            for column in ("index_price", "id3_price", "id1_price"):
                if column not in existing:
                    conn.execute(text(
                        f'ALTER TABLE "{self.schema_name}".continuous_statistics ADD COLUMN {column} double precision'
                    ))

    def _upsert_dataframe(self, table_name: str, df: pd.DataFrame, constraint_name: str) -> int:
        table = self.tables[table_name]
        constraint = next(c for c in table.constraints if c.name == constraint_name)
        return copy_upsert(self.engine, table, df, constraint_name, list(constraint.columns.keys()))

    def _upsert(self, table_name: str, df: pd.DataFrame) -> int:
        table = self.tables[table_name]
        constraint = next(c for c in table.constraints if isinstance(c, UniqueConstraint))
        return self._upsert_dataframe(table_name, df, constraint.name)

    def _imported_file_keys(self, remote_dir: str) -> set[tuple[str, int, int]]:
        prefix = remote_dir.rstrip("/") + "/"
        with self.engine.connect() as conn:
            rows = conn.execute(
                text(
                    f'SELECT remote_path, file_size, file_mtime FROM "{self.schema_name}".imported_files '
                    "WHERE starts_with(remote_path, :prefix)"
                ),
                {"prefix": prefix},
            )
            return {(path, int(size), int(mtime)) for path, size, mtime in rows}

    def _mark_imported(self, remote_path: str, entry: paramiko.SFTPAttributes, rows: int) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    f'INSERT INTO "{self.schema_name}".imported_files '
                    "(remote_path, file_size, file_mtime, rows, imported_at) "
                    "VALUES (:path, :size, :mtime, :rows, now()) ON CONFLICT DO NOTHING"
                ),
                {"path": remote_path, "size": int(entry.st_size or 0),
                 "mtime": int(entry.st_mtime or 0), "rows": rows},
            )

    def _latest_delivery_start(self, table_name: str) -> pd.Timestamp | None:
        table = self.tables[table_name]
        with self.engine.connect() as conn:
            result = conn.execute(
                text(f'SELECT MAX(delivery_start_utc) FROM "{self.schema_name}"."{table.name}"')
            ).scalar()
        if result is None:
            return None
        return pd.Timestamp(result).tz_convert("UTC")

    def _effective_start_time(self, table_name: str, config_key: str = "start_date") -> pd.Timestamp:
        configured_start = self._configured_start_time(config_key)
        latest = self._latest_delivery_start(table_name)
        if latest is None:
            return configured_start
        return max(configured_start, latest - self._update_interval())

    def _connect_sftp(self) -> None:
        username_env = str(self.config.get("username_env", "EPEX_SFTP_USERNAME"))
        password_env = str(self.config.get("password_env", "EPEX_SFTP_PASSWORD"))
        host = str(os.getenv("EPEX_SFTP_HOST") or self.config.get("sftp_host") or DEFAULT_HOST)
        port = int(os.getenv("EPEX_SFTP_PORT") or self.config.get("sftp_port") or DEFAULT_PORT)
        username = self._get_secret(username_env, "sftp_username")
        password = self._get_secret(password_env, "sftp_password")

        if not username or not password:
            raise RuntimeError(
                f"EPEX SFTP credentials are missing. Set {username_env} and {password_env}."
            )

        self.transport = paramiko.Transport((host, port))
        self.transport.banner_timeout = 30
        self.transport.auth_timeout = 30
        self.transport.connect(username=username, password=password)
        self.transport.set_keepalive(30)
        self.sftp = paramiko.SFTPClient.from_transport(self.transport)
        self.logger.info("Connected to EPEX SPOT SFTP host %s:%s", host, port)

    def _disconnect_sftp(self) -> None:
        if self.sftp is not None:
            self.sftp.close()
            self.sftp = None
        if self.transport is not None:
            self.transport.close()
            self.transport = None

    def _list_remote_files(self, remote_dir: str) -> list[paramiko.SFTPAttributes]:
        if self.sftp is None:
            raise RuntimeError("SFTP connection is not open.")

        # The server sometimes answers "Path not found" for an existing folder.
        entries = self._with_reconnect(lambda: self.sftp.listdir_attr(remote_dir), remote_dir, 3)
        files = [entry for entry in entries if not stat.S_ISDIR(entry.st_mode)]
        return sorted(files, key=lambda entry: entry.filename)

    def _download_bytes(self, remote_path: str, attempts: int = 3) -> bytes:
        def read() -> bytes:
            with self.sftp.open(remote_path, "rb") as remote_file:
                return remote_file.read()

        return self._with_reconnect(read, remote_path, attempts)

    def _download_file(self, remote_path: str, local_path: str, attempts: int = 3) -> None:
        self._with_reconnect(lambda: self.sftp.get(remote_path, local_path), remote_path, attempts)

    def _with_reconnect(self, action, remote_path: str, attempts: int):
        """Run one SFTP read; reconnect and retry when the server drops the session.

        The EPEX SFTP server closes idle or long sessions ("Socket is closed"
        in the middle of a run), which otherwise fails the whole run.
        """
        if self.sftp is None:
            raise RuntimeError("SFTP connection is not open.")

        for attempt in range(1, attempts + 1):
            try:
                return action()
            except (OSError, EOFError, paramiko.SSHException) as exc:
                if attempt == attempts:
                    raise
                self.logger.warning(
                    "SFTP read of %s failed (%s); reconnecting (attempt %s of %s)",
                    remote_path, exc, attempt + 1, attempts,
                )
                self._disconnect_sftp()
                self._connect_sftp()
        raise RuntimeError("unreachable")

    @staticmethod
    def _join_remote_path(remote_dir: str, filename: str) -> str:
        return f"{remote_dir.rstrip('/')}/{filename}"

    @staticmethod
    def _file_period(filename: str) -> tuple[pd.Timestamp, pd.Timestamp] | None:
        day_match = re.search(r"(20\d{2})(\d{2})(\d{2})", filename)
        if day_match:
            year, month, day = (int(part) for part in day_match.groups())
            try:
                start = pd.Timestamp(year=year, month=month, day=day, tz=BERLIN_TZ).tz_convert("UTC")
            except ValueError:
                return None
            return start, start + pd.DateOffset(days=1)

        dashed_match = re.search(r"(20\d{2})-(\d{2})-(\d{2})", filename)
        if dashed_match:
            year, month, day = (int(part) for part in dashed_match.groups())
            start = pd.Timestamp(year=year, month=month, day=day, tz=BERLIN_TZ).tz_convert("UTC")
            return start, start + pd.DateOffset(days=1)

        year_match = re.search(r"(20\d{2})", filename)
        if year_match:
            year = int(year_match.group(1))
            start = pd.Timestamp(year=year, month=1, day=1, tz=BERLIN_TZ).tz_convert("UTC")
            return start, start + pd.DateOffset(years=1)

        return None

    @staticmethod
    def _first_line(payload: bytes) -> str:
        if not payload:
            return ""
        return payload.splitlines()[0].decode("utf-8-sig", errors="replace")

    @staticmethod
    def _publication_time_from_header(header: str) -> pd.Timestamp | None:
        iso_match = re.search(
            r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)",
            header,
        )
        if iso_match:
            return pd.to_datetime(iso_match.group(1), utc=True)

        local_match = re.search(
            r"(\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2} [AP]M)",
            header,
        )
        if local_match:
            local_time = pd.to_datetime(
                local_match.group(1),
                format="%d/%m/%Y %I:%M:%S %p",
                errors="coerce",
            )
            if pd.isna(local_time):
                return None
            # Only stored as metadata; a header time in the repeated or skipped hour
            # of a clock change is not unique, so it stays empty instead of failing the file.
            local_time = local_time.tz_localize(BERLIN_TZ, ambiguous="NaT", nonexistent="NaT")
            if pd.isna(local_time):
                return None
            return local_time.tz_convert("UTC")

        return None

    @staticmethod
    def _read_csv_payload(payload: bytes) -> tuple[str, pd.DataFrame]:
        header = EpexSpotCrawler._first_line(payload)
        df = pd.read_csv(io.BytesIO(payload), comment="#")
        return header, df

    @staticmethod
    def _timestamp_utc(series: pd.Series) -> pd.Series:
        return pd.to_datetime(series, utc=True, errors="coerce")

    @staticmethod
    def _numeric(series: pd.Series) -> pd.Series:
        return pd.to_numeric(series, errors="coerce")

    @staticmethod
    def _market_area(filename: str, default: str = DEFAULT_MARKET_AREA) -> str:
        lower = filename.lower()
        if "austria" in lower:
            return "DE-AT"
        if "luxembourg" in lower:
            return "DE-LU"
        return default

    @staticmethod
    def _delivery_days(series: pd.Series) -> pd.Series:
        """Delivery days as naive dates; CSV files write 31/12/2018, XLSX files real dates."""
        if pd.api.types.is_datetime64_any_dtype(series):
            days = series
        elif series.map(lambda value: isinstance(value, str)).any():
            days = pd.to_datetime(series.astype(str).str.strip(), format="%d/%m/%Y", errors="coerce")
        else:
            days = pd.to_datetime(series, errors="coerce")
        return days.dt.normalize()

    @staticmethod
    def _berlin_timestamps_utc(series: pd.Series) -> pd.Series:
        """Local times as in 31/12/2017 15:44:00; a time in the repeated hour stays empty."""
        if pd.api.types.is_datetime64_any_dtype(series):
            local = series
        else:
            local = pd.to_datetime(series, format="%d/%m/%Y %H:%M:%S", errors="coerce")
        return local.dt.tz_localize(BERLIN_TZ, ambiguous="NaT", nonexistent="NaT").dt.tz_convert("UTC")

    @staticmethod
    def _product_codes(series: pd.Series) -> pd.Series:
        return series.astype(str).str.strip().str.replace(r"\.0$", "", regex=True)

    @staticmethod
    def _id_strings(series: pd.Series) -> pd.Series:
        if pd.api.types.is_numeric_dtype(series):
            return series.astype("Int64").astype("string")
        return series.astype("string").str.strip()

    @staticmethod
    def _berlin_periods(
        day: pd.Series,
        hour: pd.Series,
        suffix: pd.Series,
        offset_minutes: pd.Series,
        minutes: pd.Series,
    ) -> tuple[pd.Series, pd.Series]:
        """UTC start and end of products given as delivery day, hour 1-24 and a part of that hour.

        Suffix B marks the second (winter time) pass of the repeated hour at the end
        of summer time. Products in the hour skipped at its start get no time.
        """
        local = day + pd.to_timedelta((hour - 1) * 60 + offset_minutes, unit="min")
        start = local.dt.tz_localize(
            BERLIN_TZ, ambiguous=(suffix != "B").to_numpy(), nonexistent="NaT"
        ).dt.tz_convert("UTC")
        return start, start + pd.to_timedelta(minutes, unit="min")

    @classmethod
    def _label_periods(
        cls, day: pd.Series, labels: pd.Series, part_minutes: int = 15,
    ) -> tuple[pd.Series, pd.Series]:
        """Periods of auction product columns ("Hour 3B Q2", "Hour 3A", "H01").

        Q numbers quarter hours, except in the half-hourly block bid files (part_minutes 30).
        """
        parts = labels.str.extract(AUCTION_PRODUCT_COLUMN_RE)
        part = pd.to_numeric(parts["part"], errors="coerce")
        minutes = part.notna().map({True: part_minutes, False: 60})
        return cls._berlin_periods(
            day, pd.to_numeric(parts["hour"], errors="coerce"), parts["suffix"].fillna(""),
            (part.fillna(1) - 1) * part_minutes, minutes,
        )

    @classmethod
    def _code_periods(cls, day: pd.Series, codes: pd.Series) -> tuple[pd.Series, pd.Series]:
        """Periods of old intraday products ("24", "3B", "24qh4", "24hh2")."""
        parts = codes.str.extract(PRODUCT_CODE_RE)
        minutes = parts["kind"].str.lower().map({"qh": 15, "hh": 30}).fillna(60)
        part = pd.to_numeric(parts["part"], errors="coerce").fillna(1)
        return cls._berlin_periods(
            day, pd.to_numeric(parts["hour"], errors="coerce"), parts["suffix"].fillna("").str.upper(),
            (part - 1) * minutes, minutes,
        )

    @staticmethod
    def _read_xlsx(payload: bytes) -> dict[str, pd.DataFrame]:
        """All sheets of an EPEX workbook; the first row is the title, the second the header.

        Some workbooks write cell references as "$A$1", which openpyxl rejects, so the
        "$" are removed from the sheet XML first.
        """
        fixed = io.BytesIO()
        with (
            zipfile.ZipFile(io.BytesIO(payload)) as source,
            zipfile.ZipFile(fixed, "w", zipfile.ZIP_DEFLATED) as target,
        ):
            for item in source.infolist():
                data = source.read(item)
                if item.filename.startswith("xl/worksheets/"):
                    data = re.sub(
                        rb'\b(r|ref)="([^"]*)"',
                        lambda match: match.group(1) + b'="' + match.group(2).replace(b"$", b"") + b'"',
                        data,
                    )
                target.writestr(item, data)
        return pd.read_excel(fixed, sheet_name=None, header=1)

    @staticmethod
    def _filter_delivery_start(df: pd.DataFrame, start_time: pd.Timestamp) -> pd.DataFrame:
        if df.empty:
            return df
        return df[df["delivery_start_utc"] >= start_time].copy()

    def _parse_continuous_statistics(self, payload: bytes, filename: str) -> pd.DataFrame:
        header, df = self._read_csv_payload(payload)
        if df.empty:
            return df

        df = df.rename(
            columns={
                "DeliveryStart": "delivery_start_utc",
                "DeliveryEnd": "delivery_end_utc",
                "LowPrice": "low_price",
                "HighPrice": "high_price",
                "LastPrice": "last_price",
                "WeightedAveragePrice": "weighted_average_price",
                "Currency": "currency",
                "LastPriceTimestamp": "last_price_timestamp_utc",
                "VolumeBuy": "volume_buy",
                "VolumeSell": "volume_sell",
                "VolumeUnit": "volume_unit",
            }
        )

        for column in ("delivery_start_utc", "delivery_end_utc", "last_price_timestamp_utc"):
            if column in df.columns:
                df[column] = self._timestamp_utc(df[column])

        for column in (
            "low_price",
            "high_price",
            "last_price",
            "weighted_average_price",
            "volume_buy",
            "volume_sell",
        ):
            if column in df.columns:
                df[column] = self._numeric(df[column])

        df["market_area"] = DEFAULT_MARKET_AREA
        df["source_file"] = filename
        df["publication_time_utc"] = self._publication_time_from_header(header)
        df["download_time_utc"] = pd.Timestamp.now(tz="UTC")
        return df

    def _parse_continuous_indices(self, payload: bytes, filename: str) -> pd.DataFrame:
        header, df = self._read_csv_payload(payload)
        if df.empty:
            return df

        df = df.rename(
            columns={
                "IndexName": "index_name",
                "TimeResolution": "time_resolution",
                "DeliveryStart": "delivery_start_utc",
                "DeliveryEnd": "delivery_end_utc",
                "IndexPrice": "index_price",
                "Currency": "currency",
                "IndexVolume": "index_volume",
                "Volume": "index_volume",
                "VolumeUnit": "volume_unit",
            }
        )
        if "time_resolution" in df.columns:
            # Files until 2021 write H, HH and QH.
            df["time_resolution"] = df["time_resolution"].replace(
                {"H": "60min", "HH": "30min", "QH": "15min", "BASE": "Base", "PEAK": "Peak"}
            )

        for column in ("delivery_start_utc", "delivery_end_utc"):
            if column in df.columns:
                df[column] = self._timestamp_utc(df[column])
        for column in ("index_price", "index_volume"):
            if column in df.columns:
                df[column] = self._numeric(df[column])

        df["market_area"] = DEFAULT_MARKET_AREA
        df["source_file"] = filename
        df["publication_time_utc"] = self._publication_time_from_header(header)
        df["download_time_utc"] = pd.Timestamp.now(tz="UTC")
        return df

    def _parse_continuous_trades_zip(self, payload: bytes, filename: str) -> Iterator[pd.DataFrame]:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            for member in archive.namelist():
                if not member.lower().endswith(".csv"):
                    continue
                with archive.open(member) as csv_file:
                    header = csv_file.readline().decode("utf-8-sig", errors="replace")
                    csv_file.seek(0)
                    # Trade archives can expand to several GB; normalize and write one block at a time.
                    batch_size = int(self.config.get("database_batch_size", 100000))
                    for df in pd.read_csv(csv_file, comment="#", chunksize=batch_size,
                                          dtype={"TradeId": "string", "RemoteTradeId": "string", "OrderID": "string"}):
                        df = df.rename(columns={
                            "TradeId": "trade_id", "RemoteTradeId": "remote_trade_id",
                            "Side": "side", "Product": "product",
                            "DeliveryStart": "delivery_start_utc", "DeliveryEnd": "delivery_end_utc",
                            "ExecutionTime": "execution_time_utc", "DeliveryArea": "delivery_area",
                            "TradePhase": "trade_phase", "UserDefinedBlock": "user_defined_block",
                            "SelfTrade": "self_trade", "Price": "price", "Currency": "currency",
                            "Volume": "volume", "VolumeUnit": "volume_unit", "OrderID": "order_id",
                        })
                        for column in ("delivery_start_utc", "delivery_end_utc", "execution_time_utc"):
                            if column in df.columns:
                                df[column] = self._timestamp_utc(df[column])
                        for column in ("price", "volume"):
                            if column in df.columns:
                                df[column] = self._numeric(df[column])
                        for column in ("trade_id", "remote_trade_id", "order_id"):
                            if column in df.columns:
                                df[column] = df[column].astype("string")
                        df["source_file"] = filename
                        df["publication_time_utc"] = self._publication_time_from_header(header)
                        df["download_time_utc"] = pd.Timestamp.now(tz="UTC")
                        yield df

    def _parse_auction_file(self, payload: bytes, filename: str, auction_name: str) -> pd.DataFrame:
        """Auction prices or volumes in the wide format with one column per product."""
        market_area = self._market_area(filename)
        if filename.lower().endswith(".xlsx"):
            frames = [
                self._auction_rows(
                    wide, auction_name, market_area, "price" if "price" in sheet.lower() else "volume", filename, None,
                )
                for sheet, wide in self._read_xlsx(payload).items()
            ]
            return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

        header = self._first_line(payload)
        with warnings.catch_warnings():
            # Older price files have more values per row than header columns (unnamed
            # block averages at the end); index_col=False drops them.
            warnings.simplefilter("ignore", pd.errors.ParserWarning)
            wide = pd.read_csv(io.BytesIO(payload), comment="#", index_col=False)
        metric = "price" if "price" in filename.lower() else "volume"
        return self._auction_rows(
            wide, auction_name, market_area, metric, filename, self._publication_time_from_header(header),
        )

    def _auction_rows(
        self,
        wide: pd.DataFrame,
        auction_name: str,
        market_area: str,
        metric: str,
        filename: str,
        publication_time: pd.Timestamp | None,
    ) -> pd.DataFrame:
        day_column = next(
            (column for column in wide.columns if str(column).strip().lower() in ("delivery day", "delivery date")),
            None,
        )
        labels = [column for column in wide.columns if AUCTION_PRODUCT_COLUMN_RE.match(str(column).strip())]
        if day_column is None or not labels:
            return pd.DataFrame()

        rows = wide.melt(id_vars=[day_column], value_vars=labels, var_name="time_label", value_name="value")
        rows["value"] = self._numeric(rows["value"])
        rows["delivery_day"] = self._delivery_days(rows[day_column])
        rows = rows.dropna(subset=["value", "delivery_day"])
        if rows.empty:
            return pd.DataFrame()
        rows["time_label"] = rows["time_label"].astype(str).str.strip()
        rows["delivery_start_utc"], rows["delivery_end_utc"] = self._label_periods(
            rows["delivery_day"], rows["time_label"]
        )
        rows = rows.dropna(subset=["delivery_start_utc"]).drop(columns=[day_column])
        rows["delivery_day"] = rows["delivery_day"].dt.date
        rows["auction_name"] = auction_name
        rows["market_area"] = market_area
        rows["metric"] = metric
        rows["currency"] = "EUR" if metric == "price" else None
        rows["volume_unit"] = "MWH" if metric == "volume" else None
        rows["source_file"] = filename
        rows["publication_time_utc"] = publication_time
        rows["download_time_utc"] = pd.Timestamp.now(tz="UTC")
        return rows.reset_index(drop=True)

    @staticmethod
    def _semicolon_records(payload: bytes, record_type: str) -> tuple[list[str] | None, list[str], list[list[str]]]:
        """Header, "ST" record and the records of one type of the semicolon files (block bids, Phelix).

        The header is the comment line "# Data type(<type>);..."; the "ST" record holds
        the delivery day (dd.mm.yyyy) and the currency.
        """
        columns, settings, records = None, [], []
        for line in payload.decode("utf-8-sig", errors="replace").splitlines():
            fields = [field.strip() for field in line.split(";")]
            if line.startswith("#") and f"Data type({record_type})" in line:
                columns = fields[1:]
            elif fields[0] == "ST":
                settings = fields[1:]
            elif fields[0] == record_type and columns:
                records.append((fields[1:] + [""] * len(columns))[: len(columns)])
        return columns, settings, records

    def _parse_phelix(self, payload: bytes, filename: str) -> pd.DataFrame:
        """Phelix DE/AT index files: one record "IL" with the hourly values of the day."""
        labels, settings, records = self._semicolon_records(payload, "IL")
        if not records or not settings:
            return pd.DataFrame()
        day = settings[0].replace(".", "/")
        wide = pd.DataFrame([[day, *record] for record in records], columns=["Delivery day", *labels])
        return self._auction_rows(wide, "PHELIX", self._market_area(filename), "price", filename, None)

    def _parse_block_bids(self, payload: bytes, filename: str, auction_name: str) -> pd.DataFrame:
        """Block bid files: each "BB" record is one block with its volume per period."""
        columns, settings, records = self._semicolon_records(payload, "BB")
        if not records or not settings:
            return pd.DataFrame()
        delivery_day = pd.to_datetime(settings[0], format="%d.%m.%Y", errors="coerce")
        if pd.isna(delivery_day):
            return pd.DataFrame()

        blocks = pd.DataFrame(records, columns=columns)
        if "BlockID" not in blocks.columns:
            # Files until 2018 have no block id; the position in the file identifies the block.
            blocks["BlockID"] = [f"#{number}" for number in range(1, len(blocks) + 1)]
        volume_columns = [column for column in columns if AUCTION_PRODUCT_COLUMN_RE.match(column)]
        rows = blocks.melt(
            id_vars=[column for column in blocks.columns if column not in volume_columns],
            value_vars=volume_columns,
            var_name="time_label",
            value_name="volume",
        )
        rows["volume"] = self._numeric(rows["volume"])
        rows = rows[rows["volume"].fillna(0) != 0].copy()
        if rows.empty:
            return pd.DataFrame()
        rows["time_label"] = rows["time_label"].str.removeprefix("Volume ")
        # Files with Q1 and Q2 only are half-hourly.
        parts_per_hour = pd.to_numeric(
            pd.Series(volume_columns).str.extract(AUCTION_PRODUCT_COLUMN_RE)["part"], errors="coerce"
        ).max()
        rows["delivery_start_utc"], rows["delivery_end_utc"] = self._label_periods(
            pd.Series(delivery_day, index=rows.index),
            rows["time_label"],
            60 // int(parts_per_hour) if pd.notna(parts_per_hour) else 15,
        )
        rows = rows.dropna(subset=["delivery_start_utc"]).rename(columns={
            "BlockID": "block_id", "Block Type": "block_type", "BlockCodePRM": "block_code_prm",
            "Execution": "execution", "Limit Price": "limit_price", "MAR": "mar", "AAR": "aar",
        })
        for column in ("limit_price", "mar", "aar"):
            if column in rows.columns:
                rows[column] = self._numeric(rows[column])
        for column in ("block_type", "block_code_prm", "execution"):
            if column in rows.columns:
                rows[column] = rows[column].replace("", None)
        rows["auction_name"] = auction_name
        rows["market_area"] = self._market_area(filename)
        rows["delivery_day"] = delivery_day.date()
        rows["currency"] = settings[1] if len(settings) > 1 and settings[1] else None
        rows["source_file"] = filename
        return rows.reset_index(drop=True)

    def _parse_aggregated_curves(self, payload: bytes, filename: str, auction_name: str) -> pd.DataFrame:
        """Aggregated sell and purchase curves; point numbers the steps of one curve in file order."""
        _, df = self._read_csv_payload(payload)
        if df.empty or "Sale/Purchase" not in df.columns:
            return pd.DataFrame()
        codes = self._product_codes(df["Hour"])
        if "Quarter hour" in df.columns:
            codes = codes + "qh" + self._product_codes(df["Quarter hour"])
        elif "Half hour" in df.columns:
            codes = codes + "hh" + self._product_codes(df["Half hour"])
        start, end = self._code_periods(self._delivery_days(df["Date"]), codes)
        curves = pd.DataFrame({
            "auction_name": auction_name,
            "market_area": self._market_area(filename),
            "delivery_start_utc": start,
            "delivery_end_utc": end,
            "side": df["Sale/Purchase"].astype(str).str.strip(),
            "price": self._numeric(df["Price"]),
            "volume": self._numeric(df["Volume"]),
        }).dropna(subset=["delivery_start_utc"])
        curves["point"] = curves.groupby(["delivery_start_utc", "delivery_end_utc", "side"], sort=False).cumcount()
        return curves.reset_index(drop=True)

    def _parse_day_ahead_indices(self, payload: bytes, filename: str) -> pd.DataFrame:
        _, df = self._read_csv_payload(payload)
        if df.empty:
            return df
        df = df.rename(columns={
            "IndexName": "index_name", "Modality": "modality", "BusinessProduct": "business_product",
            "ReferenceIndex": "reference_index", "DeliveryProfile": "delivery_profile",
            "DeliveryStart": "delivery_start_utc", "DeliveryEnd": "delivery_end_utc", "IndexPrice": "index_price",
            "Currency": "currency", "IndexAuctionVolume": "index_volume", "VolumeUnit": "volume_unit",
        })
        for column in ("delivery_start_utc", "delivery_end_utc"):
            df[column] = self._timestamp_utc(df[column])
        for column in ("index_price", "index_volume"):
            if column in df.columns:
                df[column] = self._numeric(df[column])
        df["source_file"] = filename
        df["download_time_utc"] = pd.Timestamp.now(tz="UTC")
        return df

    def _parse_legacy_statistics(self, payload: bytes, filename: str) -> pd.DataFrame:
        """Intraday results until 2021: hours and blocks as separate CSV files or XLSX sheets."""
        if filename.lower().endswith(".xlsx"):
            parts = [
                (frame, sheet.lower().startswith("block"), None)
                for sheet, frame in self._read_xlsx(payload).items()
            ]
        else:
            header, frame = self._read_csv_payload(payload)
            parts = [(frame, "Block Values" in header, self._publication_time_from_header(header))]
        frames = [self._legacy_statistics_rows(frame, is_block, filename, time) for frame, is_block, time in parts]
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    def _legacy_statistics_rows(
        self,
        frame: pd.DataFrame,
        is_block: bool,
        filename: str,
        publication_time: pd.Timestamp | None,
    ) -> pd.DataFrame:
        day_column = next(
            (column for column in frame.columns if str(column).strip().lower() in ("delivery day", "delivery date")),
            None,
        )
        if day_column is None or frame.empty:
            return pd.DataFrame()
        volume_unit = "MWH" if any("(MWh)" in str(column) for column in frame.columns) else "MW"
        if "Volume (MW)" in frame.columns:
            # Files until 2009 give one traded volume for both sides.
            frame = frame.assign(**{"Volume Buy (MW)": frame["Volume (MW)"], "Volume Sell (MW)": frame["Volume (MW)"]})
        frame = frame.rename(columns=LEGACY_STATISTICS_COLUMNS)
        for column in (
            "volume_buy", "volume_sell", "low_price", "high_price", "last_price",
            "weighted_average_price", "index_price", "id3_price", "id1_price",
        ):
            if column in frame.columns:
                frame[column] = self._numeric(frame[column])
        # Products without trades are listed with prices of zero.
        frame = frame[frame["volume_buy"].fillna(0).ne(0) | frame["volume_sell"].fillna(0).ne(0)].copy()
        frame["product_from"] = self._product_codes(frame["Hour from"])
        frame["product_to"] = self._product_codes(frame["Hour to"])
        if is_block:
            # A block over a single hour would replace the statistics of that hour.
            frame = frame[frame["product_from"] != frame["product_to"]].copy()
        if frame.empty:
            return pd.DataFrame()

        days = self._delivery_days(frame[day_column])
        frame["delivery_start_utc"], _ = self._code_periods(days, frame["product_from"])
        _, frame["delivery_end_utc"] = self._code_periods(days, frame["product_to"])
        frame = frame.dropna(subset=["delivery_start_utc", "delivery_end_utc"])
        if "last_price_timestamp_utc" in frame.columns:
            frame["last_price_timestamp_utc"] = self._berlin_timestamps_utc(frame["last_price_timestamp_utc"])
        if "currency" not in frame.columns:
            frame["currency"] = "EUR"
        frame["volume_unit"] = volume_unit
        frame["market_area"] = self._market_area(filename)
        frame["source_file"] = filename
        frame["publication_time_utc"] = publication_time
        frame["download_time_utc"] = pd.Timestamp.now(tz="UTC")
        return frame

    def _parse_legacy_transactions(self, payload: bytes, filename: str) -> pd.DataFrame:
        """Trades until 2022 ("Transaction Values"): one row per trade with both market areas."""
        if filename.lower().endswith(".xlsx"):
            parts = [(frame, None) for frame in self._read_xlsx(payload).values()]
        else:
            header = self._first_line(payload)
            frame = pd.read_csv(io.BytesIO(payload), comment="#", dtype={"Trade ID": "string"}, low_memory=False)
            parts = [(frame, self._publication_time_from_header(header))]

        frames = []
        for frame, publication_time in parts:
            day_column = next((c for c in ("Date", "Delivery day", "Delivery Date") if c in frame.columns), None)
            if frame.empty or day_column is None:
                continue
            product_from = self._product_codes(frame["Hour from"])
            product_to = self._product_codes(frame["Hour to"])
            days = self._delivery_days(frame[day_column])
            start, _ = self._code_periods(days, product_from)
            _, end = self._code_periods(days, product_to)
            # The oldest files (2001) have no trade id; the row in the file identifies the trade.
            row_ids = pd.Series([f"{filename}#{row}" for row in range(1, len(frame) + 1)], index=frame.index)
            trade_id = self._id_strings(frame["Trade ID"]).fillna(row_ids) if "Trade ID" in frame.columns else row_ids
            market_area = self._market_area(filename)
            volume = frame["Volume (MW)"] if "Volume (MW)" in frame.columns else frame["Quantity (MW)"]
            rows = pd.DataFrame({
                "trade_id": trade_id,
                "product": product_from.where(product_from == product_to, product_from + "-" + product_to),
                "delivery_start_utc": start,
                "delivery_end_utc": end,
                "market_area_buy": frame.get("Market Area Buy", market_area),
                "market_area_sell": frame.get("Market Area Sell", market_area),
                "price": self._numeric(frame["Price (EUR)"]),
                "volume": self._numeric(volume),
                "execution_time_utc": self._berlin_timestamps_utc(frame["Time Stamp"]),
            }).dropna(subset=["delivery_start_utc", "delivery_end_utc"])
            rows["source_file"] = filename
            rows["publication_time_utc"] = publication_time
            rows["download_time_utc"] = pd.Timestamp.now(tz="UTC")
            frames.append(rows)
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    def _parse_archive_member(
        self, kind: str, auction_name: str | None, name: str, payload: bytes,
    ) -> Iterator[tuple[str, pd.DataFrame]]:
        """Table and rows of one file of the archives in HISTORY_SOURCES."""
        lower = name.lower()
        if kind == "auction":
            table = "day_ahead_auction_prices_volumes" if auction_name == "DA" else "intraday_auction_prices_volumes"
            yield table, self._parse_auction_file(payload, name, auction_name)
        elif kind == "phelix":
            yield "day_ahead_auction_prices_volumes", self._parse_phelix(payload, name)
        elif kind == "curves":
            yield "auction_aggregated_curves", self._parse_aggregated_curves(payload, name, auction_name)
        elif kind == "block_bids":
            yield "auction_block_bids", self._parse_block_bids(payload, name, auction_name)
        elif kind == "statistics":
            if lower.startswith("continuous_statistics"):
                yield "continuous_statistics", self._parse_continuous_statistics(payload, name)
            else:
                yield "continuous_statistics", self._parse_legacy_statistics(payload, name)
        elif kind == "indices":
            yield "continuous_indices", self._parse_continuous_indices(payload, name)
        elif kind == "trades":
            if lower.endswith(".csv.zip"):
                for frame in self._parse_continuous_trades_zip(payload, name):
                    yield "continuous_trades", frame
            else:
                yield "continuous_transactions", self._parse_legacy_transactions(payload, name)
        else:
            raise ValueError(f"Unknown EPEX archive kind: {kind}")

    def _import_remote_files(
        self,
        remote_dir: str,
        table_name: str,
        parser: Callable[[bytes, str], pd.DataFrame | Iterator[pd.DataFrame]],
        constraint_name: str,
        start_time: pd.Timestamp,
    ) -> int:
        affected = 0
        skipped = 0
        files = self._list_remote_files(remote_dir)
        imported = self._imported_file_keys(remote_dir)
        for entry in files:
            period = self._file_period(entry.filename)
            if period is not None and period[1] < start_time:
                continue

            remote_path = self._join_remote_path(remote_dir, entry.filename)
            if (remote_path, int(entry.st_size or 0), int(entry.st_mtime or 0)) in imported:
                skipped += 1
                continue
            payload = self._download_bytes(remote_path)
            parsed = parser(payload, entry.filename)
            frames = [parsed] if isinstance(parsed, pd.DataFrame) else parsed
            rows = 0
            for frame in frames:
                frame = self._filter_delivery_start(frame, start_time)
                rows += self._upsert_dataframe(table_name, frame, constraint_name)
            affected += rows
            self._mark_imported(remote_path, entry, rows)
            self.logger.info("Imported %s rows from %s", rows, remote_path)
        if skipped:
            self.logger.info("Skipped %s unchanged file(s) in %s", skipped, remote_dir)
        return affected

    def _import_continuous_statistics(self) -> int:
        start_time = self._effective_start_time("continuous_statistics")
        return self._import_remote_files(
            CONTINUOUS_STATISTICS_DIR,
            "continuous_statistics",
            self._parse_continuous_statistics,
            "unique_epex_continuous_statistics",
            start_time,
        )

    def _import_continuous_indices(self) -> int:
        start_time = self._effective_start_time("continuous_indices")
        return self._import_remote_files(
            CONTINUOUS_INDEX_DIR,
            "continuous_indices",
            self._parse_continuous_indices,
            "unique_epex_continuous_indices",
            start_time,
        )

    def _import_continuous_trades(self) -> int:
        start_time = self._effective_start_time("continuous_trades", "continuous_trades_start_date")
        return self._import_remote_files(
            CONTINUOUS_TRADES_DIR,
            "continuous_trades",
            self._parse_continuous_trades_zip,
            "unique_epex_continuous_trades",
            start_time,
        )

    def _import_intraday_auctions(self) -> int:
        start_time = self._effective_start_time(
            "intraday_auction_prices_volumes",
            "intraday_auction_start_date",
        )
        affected = 0
        for auction_name, remote_dir in IDA_CURRENT_PRICE_VOLUME_DIRS.items():
            parser = lambda payload, filename, name=auction_name: self._parse_auction_file(
                payload,
                filename,
                name,
            )
            affected += self._import_remote_files(
                remote_dir,
                "intraday_auction_prices_volumes",
                parser,
                "unique_epex_intraday_auction_prices_volumes",
                start_time,
            )
        return affected

    def _import_day_ahead_auction(self) -> int:
        start_time = self._effective_start_time(
            "day_ahead_auction_prices_volumes",
            "day_ahead_auction_start_date",
        )
        return self._import_remote_files(
            DAY_AHEAD_PRICE_VOLUME_DIR,
            "day_ahead_auction_prices_volumes",
            lambda payload, filename: self._parse_auction_file(payload, filename, "DA"),
            "unique_epex_day_ahead_auction_prices_volumes",
            start_time,
        )

    def _import_day_ahead_indices(self) -> int:
        return self._import_remote_files(
            DAY_AHEAD_INDEX_DIR,
            "day_ahead_indices",
            self._parse_day_ahead_indices,
            "unique_epex_day_ahead_indices",
            self._effective_start_time("day_ahead_indices"),
        )

    def _import_auction_dirs(
        self,
        dirs: dict[str, str],
        table_name: str,
        parser: Callable[[bytes, str, str], pd.DataFrame],
    ) -> int:
        start_time = self._effective_start_time(table_name)
        affected = 0
        for auction_name, remote_dir in dirs.items():
            affected += self._import_remote_files(
                remote_dir,
                table_name,
                lambda payload, filename, name=auction_name: parser(payload, filename, name),
                f"unique_epex_{table_name}",
                start_time,
            )
        return affected

    @staticmethod
    def _without_xlsx_duplicates(names: list[str]) -> list[str]:
        """EPEX often publishes a day or a year both as CSV and as XLSX; the XLSX is
        read only for periods without a CSV."""
        def is_xlsx(name: str) -> bool:
            return name.lower().endswith(".xlsx")

        csv_periods = {EpexSpotCrawler._file_period(name) for name in names if not is_xlsx(name)}
        return [name for name in names if not is_xlsx(name) or EpexSpotCrawler._file_period(name) not in csv_periods]

    def _archive_members(self, path: str) -> Iterator[tuple[str, bytes]]:
        """Name and content of a downloaded file, or of each file in it if it is a ZIP archive."""
        if not path.lower().endswith(".zip"):
            with open(path, "rb") as file:
                yield os.path.basename(path), file.read()
            return
        with zipfile.ZipFile(path) as archive:
            members = [member for member in archive.namelist() if not member.endswith("/")]
            for member in self._without_xlsx_duplicates(members):
                payload = archive.read(member)
                name = os.path.basename(member)
                if name.lower().endswith(".gz"):
                    payload, name = gzip.decompress(payload), name[:-3]
                yield name, payload

    def _import_archive_dir(self, remote_dir: str, kind: str, auction_name: str | None) -> int:
        files = self._list_remote_files(remote_dir)
        imported = self._imported_file_keys(remote_dir)
        wanted = set(self._without_xlsx_duplicates([entry.filename for entry in files]))
        affected = 0
        for entry in files:
            remote_path = self._join_remote_path(remote_dir, entry.filename)
            key = (remote_path, int(entry.st_size or 0), int(entry.st_mtime or 0))
            if entry.filename not in wanted or key in imported:
                continue
            rows = 0
            # Archives of up to 5 GB: download to disk and read one member at a time.
            with tempfile.TemporaryDirectory(dir=self.config.get("download_dir")) as directory:
                local_path = os.path.join(directory, entry.filename)
                self._download_file(remote_path, local_path)
                for name, payload in self._archive_members(local_path):
                    for table_name, frame in self._parse_archive_member(kind, auction_name, name, payload):
                        rows += self._upsert(table_name, frame)
            self._mark_imported(remote_path, entry, rows)
            self.logger.info("Imported %s rows from %s", rows, remote_path)
            affected += rows
        return affected

    def _import_history(self) -> int:
        return sum(
            self._import_archive_dir(remote_dir, kind, auction_name)
            for remote_dir, kind, auction_name in HISTORY_SOURCES
        )

    def run(self) -> None:
        self._ensure_tables()
        self.set_metadata(
            {
                "schema_name": self.schema_name,
                "data_source": EPEX_SOURCE_URL,
                "license": "EPEX SPOT market data account",
                "description": "German EPEX SPOT intraday market data",
                "contact": "OEDS maintainers",
            }
        )

        enabled = self._enabled_datasets()
        self.logger.info("Starting EPEX SPOT import for datasets: %s", ", ".join(sorted(enabled)))
        self._connect_sftp()
        try:
            if DATASET_CONTINUOUS_STATISTICS in enabled:
                self._import_continuous_statistics()
            if DATASET_CONTINUOUS_INDICES in enabled:
                self._import_continuous_indices()
            if DATASET_INTRADAY_AUCTIONS in enabled:
                self._import_intraday_auctions()
            if DATASET_DAY_AHEAD_AUCTION in enabled:
                self._import_day_ahead_auction()
            if DATASET_DAY_AHEAD_INDICES in enabled:
                self._import_day_ahead_indices()
            if DATASET_AUCTION_BLOCK_BIDS in enabled:
                self._import_auction_dirs(CURRENT_BLOCK_BID_DIRS, "auction_block_bids", self._parse_block_bids)
            if DATASET_CONTINUOUS_TRADES in enabled:
                self._import_continuous_trades()
            if DATASET_AUCTION_CURVES in enabled:
                self._import_auction_dirs(
                    CURRENT_CURVE_DIRS, "auction_aggregated_curves", self._parse_aggregated_curves
                )
            if DATASET_HISTORY in enabled:
                self._import_history()
        finally:
            self._disconnect_sftp()
