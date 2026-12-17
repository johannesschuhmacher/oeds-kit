<!--
SPDX-FileCopyrightText: Johannes Schuhmacher

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# JAO Core

Flow-based day-ahead market coupling data of the Core region from the
[JAO publication tool](https://publicationtool.jao.eu/core/), read through its
public API (`https://publicationtool.jao.eu/core/api/data/<endpoint>`, no
account). Data starts with the go-live of Core flow-based market coupling for
delivery day 2022-06-09.

| | |
| --- | --- |
| Module | `packages/crawler-pack/src/crawler/jao_core.py` |
| Schema | `jao_core` |
| Access | none |
| Licence | not stated |
| Resolution | as published: 1 hour; `atc` and `allocation_constraints` 15 minutes since the 15-minute day-ahead market (October 2025) |

## Data

| Table | API endpoint | Content |
| --- | --- | --- |
| `max_net_positions` | `maxNetPos` | Minimum and maximum net position of each Core bidding zone and hub (`minDE`, `maxDE`, `minDE_NO2_BigHub`, ...) |
| `max_exchanges` | `maxExchanges` | Maximum bilateral exchange per Core border (`border_DE_FR`, ...) |
| `reference_net_positions` | `referenceNetPosition` | Reference net positions of the zones around Core (`globalNetPosition_CH`, ...) |
| `d2cf` | `d2cf` | Two-days-ahead congestion forecast: vertical load, generation and Core net position per country and per German TSO (`verticalLoad_DE`, `generation_Amprion`, `coreNetPosition_DE`, ...) |
| `atc` | `atc` | ATC of the borders outside the flow-based domain (`border_FR_ES`, `border_DE_DK1_VH_DK1_DE`, ...) |
| `allocation_constraints` | `allocationConstraint` | Allocation constraints of BE and PL (`limitUp_BE`, `limitDown_PL`, ...) |
| `final_computation_presolved` | `finalComputation` | Presolved CNECs of the final flow-based domain, only with `include_cnecs` |
| `prefinal_computation_presolved` | `preFinalComputation` | Presolved CNECs of the pre-final flow-based domain, only with `include_cnecs` |

The first six tables are long: `datetime_utc` (start of the time step),
`name` (the column name of the API, unchanged) and `value` (MW), unique per
`datetime_utc` and `name`. Empty values, e.g. of hubs before they joined Core,
are not stored.

The CNEC tables have one row per CNEC and hour, keyed by the API `id`. The
scalar fields of the API are columns in snake case (`cne_eic`, `hub_from`,
`ram`, `fmax`, `min_ram_factor`, ...). `contingencies` is the list of outages
as JSON, `ptdf` the PTDFs as a JSON object by zone or hub (`{"DE": 0.12, ...}`).
Only the presolved CNECs are loaded, about 170 an hour; all CNECs are about
20,000 an hour.

## Configuration

```yaml
jao_core:
  enable: false
  schema_name: jao_core
  description: Loads Core flow-based market coupling data from the JAO publication tool
  schedule: 0 8,11,18 * * *
  default_start_date: '2022-06-08'
  include_cnecs: false
  request_pause_seconds: 0.5
```

`default_start_date` sets where an empty table starts. Later runs start one day
before the last stored time step and load up to the end of the next day.
`include_cnecs` adds the two CNEC tables. `request_pause_seconds` is the pause
between requests; `chunk_days` (default and maximum 2, the API limit) the
number of days per request.

## Notes

- D2CF for the next day is published at about 07:30 Europe/Berlin, the final
  flow-based results at about 10:45; the schedule above loads both on the same
  morning.
- The first run loads the history since June 2022, about 650 requests per
  table.

## Run by hand

```bash
docker exec oeds-scheduler oeds-crawl jao_core
```
