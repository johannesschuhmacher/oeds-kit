# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import json
from datetime import date, datetime, timezone
from unittest.mock import Mock

import pandas as pd
from sqlalchemy import MetaData

from crawler.jao_core import JaoCoreCrawler


def test_value_rows_are_long_without_empty_values():
    # Hubs that joined Core later are null in older rows; they are not stored.
    rows = [
        {"id": 1, "dateTimeUtc": "2022-06-08T22:00:00Z", "minDE": -12496, "maxDE": 11595, "minDE_NO2_BigHub": None},
        {"id": 2, "dateTimeUtc": "2022-06-08T23:00:00Z", "minDE": -12000, "maxDE": 11000, "minDE_NO2_BigHub": None},
    ]

    frame = JaoCoreCrawler._value_rows(rows)

    assert list(frame.columns) == ["datetime_utc", "name", "value"]
    assert len(frame) == 4
    assert set(frame["name"]) == {"minDE", "maxDE"}
    first = frame[(frame["name"] == "maxDE")].sort_values("datetime_utc").iloc[0]
    assert first["datetime_utc"] == pd.Timestamp("2022-06-08 22:00", tz="UTC")
    assert first["value"] == 11595


def test_cnec_rows_keep_contingencies_and_ptdfs_as_json():
    row = {
        "id": 786274864,
        "dateTimeUtc": "2026-12-15T23:00:00Z",
        "cneEic": "10T-AT-DE-000045",
        "hubFrom": "AT",
        "presolved": True,
        "ram": 349.0,
        "minRamFactor": 38.9,
        "contingencies": [{"number": 1, "branchEic": "10T1001C--00061Y"}],
        "ptdf_DE": 0.12,
        "ptdf_AT": -0.3,
        "ptdf_DE_NO2_BigHub": None,
    }

    frame = JaoCoreCrawler._cnec_rows([row])

    record = frame.iloc[0]
    assert record["cne_eic"] == "10T-AT-DE-000045"
    assert record["hub_from"] == "AT"
    assert record["min_ram_factor"] == 38.9
    assert json.loads(record["ptdf"]) == {"DE": 0.12, "AT": -0.3}
    assert json.loads(record["contingencies"])[0]["branchEic"] == "10T1001C--00061Y"


def test_load_restarts_a_day_before_the_last_step_in_chunks_of_two_days(monkeypatch):
    crawler = object.__new__(JaoCoreCrawler)
    crawler.config = {"request_pause_seconds": 0}
    crawler.logger = Mock()
    crawler.engine = Mock()
    crawler.schema_name = "jao_core"
    crawler.metadata = MetaData(schema="jao_core")
    crawler.tables = {}
    crawler._define_tables()
    crawler._start_day = Mock(return_value=date(2026, 12, 10))
    calls = []
    crawler._fetch = lambda endpoint, start, end: calls.append((start, end)) or []
    monkeypatch.setattr("crawler.jao_core.copy_upsert", lambda *args: 0)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)

    monkeypatch.setattr("crawler.jao_core.datetime", FixedDatetime)

    crawler._load("maxNetPos", "max_net_positions")

    days = [(start.date(), end.date()) for start, end in calls]
    assert days == [
        (date(2026, 12, 10), date(2026, 12, 12)),
        (date(2026, 12, 12), date(2026, 12, 14)),
        (date(2026, 12, 14), date(2026, 12, 16)),
        (date(2026, 12, 16), date(2026, 12, 17)),
    ]


def test_cnec_fetch_reads_all_pages_of_presolved_rows():
    crawler = object.__new__(JaoCoreCrawler)
    crawler.session = Mock()
    pages = [
        {"data": [{"id": 1}, {"id": 2}], "totalRowsWithFilter": 3},
        {"data": [{"id": 3}], "totalRowsWithFilter": 3},
    ]
    crawler.session.get.return_value.json.side_effect = pages

    start = datetime(2026, 12, 15, tzinfo=timezone.utc)
    rows = crawler._fetch("finalComputation", start, start.replace(day=16))

    assert [row["id"] for row in rows] == [1, 2, 3]
    params = crawler.session.get.call_args_list[-1].kwargs["params"]
    assert json.loads(params["Filter"]) == {"Presolved": True}
    assert params["FromUtc"] == "2026-12-15T00:00:00.000Z"
