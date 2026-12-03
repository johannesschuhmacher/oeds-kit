# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import io
from zipfile import ZipFile

import pandas as pd

from crawler.epex_spot import EpexSpotCrawler


def test_trade_archive_is_read_in_blocks_without_losing_records():
    payload = io.BytesIO()
    with ZipFile(payload, "w") as archive:
        archive.writestr("trades.csv", "# Published 2025-01-01T12:00:00Z\n"
                         "TradeId,OrderID,DeliveryStart,DeliveryEnd,Price,Volume\n"
                         "001,010,2025-01-01T00:00:00Z,2025-01-01T00:15:00Z,-5,2\n"
                         "002,011,2025-01-01T00:15:00Z,2025-01-01T00:30:00Z,10,3\n"
                         "003,012,2025-01-01T00:30:00Z,2025-01-01T00:45:00Z,15,4\n")
    crawler = object.__new__(EpexSpotCrawler)
    crawler.config = {"database_batch_size": 2}

    blocks = list(crawler._parse_continuous_trades_zip(payload.getvalue(), "trades.zip"))

    assert [len(block) for block in blocks] == [2, 1]
    frame = pd.concat(blocks, ignore_index=True)
    assert frame.trade_id.tolist() == ["001", "002", "003"]
    assert frame.price.tolist() == [-5, 10, 15]
    assert frame.volume.sum() == 9
    assert str(frame.delivery_start_utc.dt.tz) == "UTC"
    assert frame.source_file.tolist() == ["trades.zip"] * 3


def test_unchanged_remote_files_are_not_downloaded_again():
    from types import SimpleNamespace
    from unittest.mock import Mock

    crawler = object.__new__(EpexSpotCrawler)
    crawler.logger = Mock()
    old = SimpleNamespace(filename="Continuous_Trades-DE-20260224-20260225T001117027Z.csv.zip",
                          st_size=100, st_mtime=1700000000)
    new = SimpleNamespace(filename="Continuous_Trades-DE-20260225-20260226T001030985Z.csv.zip",
                          st_size=200, st_mtime=1700086400)
    crawler._list_remote_files = Mock(return_value=[old, new])
    crawler._imported_file_keys = Mock(return_value={(f"/trades/{old.filename}", 100, 1700000000)})
    crawler._download_bytes = Mock(return_value=b"payload")
    crawler._filter_delivery_start = Mock(side_effect=lambda frame, start: frame)
    crawler._upsert_dataframe = Mock(return_value=3)
    crawler._mark_imported = Mock()

    rows = crawler._import_remote_files("/trades", "continuous_trades", lambda payload, name: pd.DataFrame({"a": [1, 2, 3]}),
                                        "unique_epex_continuous_trades", pd.Timestamp("2026-01-01", tz="UTC"))

    assert rows == 3
    crawler._download_bytes.assert_called_once_with(f"/trades/{new.filename}")
    crawler._mark_imported.assert_called_once_with(f"/trades/{new.filename}", new, 3)


def test_publication_time_in_repeated_hour_does_not_fail():
    # 25 Oct 2026, 02:30 local exists twice (end of summer time).
    header = "# Published 25/10/2026 02:30:00 AM"

    assert EpexSpotCrawler._publication_time_from_header(header) is None
    assert EpexSpotCrawler._publication_time_from_header("# Published 25/10/2026 03:30:00 AM") == pd.Timestamp(
        "2026-10-25 02:30", tz="UTC"
    )


def test_hourly_auction_file_handles_the_repeated_hour_and_extra_values():
    # Old price files have unnamed block averages after the last header column.
    payload = (b"# 27/10/2018 12:50:00 PM : Prices - EPEX Spot market auction - Germany/Austria\n"
               b"Delivery day,Hour 1,Hour 2,Hour 3A,Hour 3B,Hour 4,Maximum\n"
               b"28/10/2018,10,20,30,31,40,40,99.5,98.5\n")
    crawler = object.__new__(EpexSpotCrawler)

    rows = crawler._parse_auction_file(payload, "auction_spot_prices_germany_austria_2018.csv", "DA")

    assert rows.time_label.tolist() == ["Hour 1", "Hour 2", "Hour 3A", "Hour 3B", "Hour 4"]
    assert rows.value.tolist() == [10, 20, 30, 31, 40]
    assert rows.delivery_start_utc.tolist() == pd.date_range("2018-10-27 22:00", periods=5, freq="h", tz="UTC").tolist()
    assert (rows.delivery_end_utc - rows.delivery_start_utc).eq(pd.Timedelta(hours=1)).all()
    assert set(rows.market_area) == {"DE-AT"} and set(rows.metric) == {"price"}


def test_old_intraday_products_map_to_utc_periods():
    day = pd.Series(pd.to_datetime(["2018-10-28", "2018-01-01", "2018-01-01"]))
    codes = pd.Series(["3Bqh2", "24hh2", "3"])

    start, end = EpexSpotCrawler._code_periods(day, codes)

    assert start.tolist() == [pd.Timestamp("2018-10-28 01:15", tz="UTC"), pd.Timestamp("2018-01-01 22:30", tz="UTC"),
                              pd.Timestamp("2018-01-01 01:00", tz="UTC")]
    assert (end - start).tolist() == [pd.Timedelta(minutes=15), pd.Timedelta(minutes=30), pd.Timedelta(hours=1)]


def test_half_hourly_block_bids_without_block_id():
    payload = (b"# 03.12.2026 Daily Manual Auction Block Bids\n"
               b"# Data type(ST);Delivery Date;Currency;Creation Time;Creation date\n"
               b"# Data type(BB);Execution;Limit Price;Volume H01 Q1;Volume H01 Q2;Volume H02 Q1;Volume H02 Q2\n"
               b"ST;03.12.2026;EUR;13:31:21;02.12.2026\n"
               b"BB;Y;50.5;0;-10;-10;0\n"
               b"AL;5\n")
    crawler = object.__new__(EpexSpotCrawler)

    rows = crawler._parse_block_bids(payload, "all_exchanges_bbof_30_germany_luxembourg_20261203.csv", "DA")

    assert rows.block_id.tolist() == ["#1", "#1"]
    assert rows.time_label.tolist() == ["H01 Q2", "H02 Q1"]
    assert rows.delivery_start_utc.tolist() == [pd.Timestamp("2026-12-02 23:30", tz="UTC"),
                                                pd.Timestamp("2026-12-03 00:00", tz="UTC")]
    assert (rows.delivery_end_utc - rows.delivery_start_utc).eq(pd.Timedelta(minutes=30)).all()
    assert rows.limit_price.tolist() == [50.5, 50.5] and set(rows.currency) == {"EUR"}


def test_xlsx_is_read_only_for_periods_without_csv():
    names = ["intraday_results_germany_2010.xlsx", "intraday_results_germany_2011.xlsx",
             "intraday_results_hours_germany_2011.csv", "trades_2018-01-01.csv", "trades_2018-01-01.xlsx"]

    assert EpexSpotCrawler._without_xlsx_duplicates(names) == [
        "intraday_results_germany_2010.xlsx", "intraday_results_hours_germany_2011.csv", "trades_2018-01-01.csv",
    ]
