<!--
SPDX-FileCopyrightText: Johannes Schuhmacher

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# EPEX SPOT

German market data from the market-data SFTP service of EPEX SPOT
(`sftp://sftp.marketdata.epexspot.com/germany`): continuous trading statistics,
indices and transactions, the pan-European intraday auctions IDA1, IDA2 and
IDA3, and the quarter-hourly day-ahead (SDAC) auction of DE-LU, each auction
with its aggregated curves and block bids, and the day-ahead indices. With
`include_history` the crawler also loads the archives on the server: the
day-ahead auction since 2005 (DE-AT until September 2018, then DE-LU), the
15-minute intraday call auction (2014 to June 2024), the intraday auctions
since June 2024, continuous results and trades since 2001, indices since July
2020, and the Phelix DE/AT index (October 2018 to September 2025).

| | |
| --- | --- |
| Module | `packages/crawler-pack/src/crawler/epex_spot.py` |
| Schema | `epex_spot` |
| Access | EPEX SPOT SFTP account (`EPEX_SFTP_USERNAME`, `EPEX_SFTP_PASSWORD`) |
| Licence | not stated (metadata: "EPEX SPOT market data account") |
| Resolution | per product (15, 30 or 60 minutes, blocks) |
| Dashboard | `Crawlers/epex_spot.json` |

## Data

The crawler reads CSV files from `Intraday Continuous/EOD/Results`,
`Intraday Continuous/Indices/Intraday indices`, the ZIP archives in
`Intraday Continuous/EOD/Transactions`, the `Current` folders
(`Prices_Volumes`, `Aggregated curves`, `Block bids`) of the three IDA
auctions and of `Day-Ahead Auction/Quarter-hourly`, and
`Day-Ahead Auction/Indices/Current`. The archives loaded with
`include_history` are listed in `HISTORY_SOURCES` in the module: every
`Historical` folder, the `DE-AT` folders and the two Phelix folders.

| Table | Content | Key |
| --- | --- | --- |
| `continuous_statistics` | Low, high, last and volume-weighted average price, buy and sell volume per delivery period; until 2021 also `index_price`, `id3_price` and `id1_price`; `market_area` `DE`, until September 2018 `DE-AT` | `market_area`, `delivery_start_utc`, `delivery_end_utc` |
| `continuous_indices` | `index_price` and `index_volume` per `index_name` and `time_resolution`, `market_area` `DE` | `market_area`, `index_name`, `time_resolution`, `delivery_start_utc`, `delivery_end_utc` |
| `intraday_auction_prices_volumes` | One row per `auction_name` (`IDA1`–`IDA3`, `15-call`), `metric` (`price` in EUR, `volume` in MWH) and quarter hour, `market_area` `DE-LU` (`15-call`: `DE`) | `auction_name`, `market_area`, `metric`, `delivery_start_utc`, `delivery_end_utc` |
| `day_ahead_auction_prices_volumes` | As `intraday_auction_prices_volumes`, `auction_name` `DA` (hourly until September 2025, then quarter-hourly; `market_area` `DE-AT` until September 2018) and `PHELIX` (hourly Phelix DE/AT index, `market_area` `DE-AT`) | as above |
| `day_ahead_indices` | Day-ahead indices of DE-LU (`index_name` such as `DE-LU epex DA ID60`), price and volume | `index_name`, `delivery_start_utc`, `delivery_end_utc` |
| `auction_aggregated_curves` | Aggregated sell and purchase curves per auction and product: `side` (`Sell`, `Purchase`), `point` (step number in the file), `price`, `volume` | `delivery_start_utc`, `delivery_end_utc`, `auction_name`, `market_area`, `side`, `point` |
| `auction_block_bids` | Block bids per auction and delivery day: `block_id`, `block_type`, `block_code_prm`, `execution`, `limit_price`, `mar`, `aar` as in the file, one row per delivery period with a volume other than zero | `auction_name`, `market_area`, `delivery_day`, `block_id`, `delivery_start_utc`, `delivery_end_utc` |
| `continuous_trades` | Single trades since 2021: price, volume, product, execution time, delivery area, trade phase | `trade_id`, `side`, `order_id` |
| `continuous_transactions` | Single trades in the format until January 2022: `product` (hour codes as in the file, e.g. `24qh4` or `12-17` for a block), buy and sell market area, price, volume, execution time | `trade_id` |
| `imported_files` | Remote files already written, with row count | `remote_path`, `file_size`, `file_mtime` |

The columns ending in `_utc` are `timestamp with time zone`. Currency and volume
unit of the continuous data are stored as given in the files (`currency`,
`volume_unit`). For the auctions, `delivery_day` is the delivery date in
Europe/Berlin and `time_label` the original product column (`Hour 3B Q2`).
Every row keeps `source_file`, `publication_time_utc` (from the file header)
and `download_time_utc`. Each run updates the row of `epex_spot` in
`public.metadata`.

## Configuration

```yaml
epex_spot:
  enable: false
  schema_name: epex_spot
  database_uri: postgresql://opendata:opendata@127.0.0.1:6432/opendata?options=--search_path=
  description: Crawls EPEX SPOT Germany intraday market data via SFTP
  schedule: 20 * * * *
  start_date: '1970-01-01'
  update_interval_days: 14
  database_batch_size: 100000
  include_continuous_statistics: true
  include_continuous_indices: true
  include_intraday_auctions: true
  include_day_ahead_auction: true
  include_continuous_trades: true
  include_day_ahead_indices: true
  include_auction_curves: true
  include_auction_block_bids: true
  include_history: false
```

`start_date` is read as Europe/Berlin time when it has no offset;
`continuous_trades_start_date`, `intraday_auction_start_date` and
`day_ahead_auction_start_date` override it for those datasets.
`target_datasets` (a list of `continuous_statistics`, `continuous_indices`,
`intraday_auctions`, `day_ahead_auction`, `continuous_trades`,
`day_ahead_indices`, `auction_curves`, `auction_block_bids`, `history`)
replaces the `include_*` switches. `download_dir` is the folder for the
archive downloads of `include_history` (default: the system temporary folder;
the largest archive has 4.7 GB). `database_batch_size` is the number of trade rows written
at a time. `sftp_host`, `sftp_port`, `sftp_username` and `sftp_password` can be
set in the config; the environment variables `EPEX_SFTP_HOST`,
`EPEX_SFTP_PORT`, `EPEX_SFTP_USERNAME` and `EPEX_SFTP_PASSWORD` take
precedence. `username_env` and `password_env` rename the two credential
variables.

## Run by hand

```bash
docker exec oeds-scheduler oeds-crawl epex_spot
```

## Notes

- Each dataset starts at `update_interval_days` before its newest stored
  delivery start, or at `start_date` when the table is empty. Files whose day
  or year in the name ends before that start are not opened, and rows with an
  earlier delivery start are dropped.
- The day-ahead prices are the SDAC prices of DE-LU, the same as in
  `entsoe_api.day_ahead_prices`. The price forecast uses them where ENTSO-E
  has no price (on 20 and 21 Nov 2026 ENTSO-E published none for DE-LU).
- Files listed in `imported_files` with the same size and modification time are
  skipped, so unchanged trade archives are not imported again.
- Trade archives are read in chunks of `database_batch_size` rows. With
  `start_date: '1970-01-01'` the first run loads every file on the server and
  takes much longer than later runs.
- The SFTP session is reopened and a file read retried up to three times when
  the server drops the connection.
- The archives (`include_history`) are read without a start date and listed in
  `imported_files` like the current files, so each archive is imported once.
  The first run loads about 36 GB of ZIP files and takes many hours; the
  database grows by several hundred GB, mostly trades and aggregated curves.
- Many archives hold the same data as CSV and as XLSX. An XLSX file is read
  only for a day or year without a CSV file. The yearly day-ahead files of
  DE-AT each contain all years since 2005.
- Times in the old files are Europe/Berlin. Hour 3A and 3B are the two passes
  of the repeated hour at the end of summer time. Old intraday products are
  coded as hour, quarter hour (`qh`) or half hour (`hh`); a block from hour
  `12` to `17` runs from 11:00 to 17:00 local time.
- Old intraday results list products without trades with prices of zero; these
  rows are not stored. Blocks over a single hour are skipped there, because
  they would replace the statistics of that hour.
- Trades in the oldest files (2001) have no trade id; `trade_id` is then
  the file name and the row number.
- In the half-hourly block bid files (`bbof_30`) Q1 and Q2 are the two half hours.
