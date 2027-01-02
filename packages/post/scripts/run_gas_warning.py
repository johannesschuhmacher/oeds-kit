# SPDX-FileCopyrightText: Frederik Eickenbusch
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Early warning for critically low gas storage (not for a gas shortage).

Issued every Monday from storage data up to the Saturday before. Two signals:
- past years: today's fill level plus the daily net flows of every earlier year;
- pace: today's fill level plus the mean net flow of the last 28 days.
Nothing is fitted. Rule, backtest and limits: packages/radar/README.md.
"""

import argparse
import logging
import os
import sys
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import yaml
from sqlalchemy import create_engine, text

from oeds_post_scripts.runtime_env import resolve_database_uri

ROOT = Path(__file__).resolve().parents[1]
CONFIG_FILE = Path(
    os.getenv("OEDS_CRAWLER_CONFIG", ROOT / "CRAWLER_CONFIG.yml")
).expanduser()

# Frozen on 2026-12-31, before the live test. Do not tune these on later results.
WATCH_LINE = 75.0  # % full on 1 Nov; own safety margin, no legal source
SUMMER_LINE = 70.0  # % full on 1 Nov; average implied by the German ordinance
WINTER_LINE = 30.0  # % full, 1 Nov to 31 Mar; ENTSOG check level for 31 March
YEARS_SHARE = 2 / 3  # share of past years below the line that raises the signal
PACE_DAYS = 28
MIN_YEARS = 3
LAG_DAYS = 2  # AGSI publishes gas day D on the evening of D+1
HORIZON_DAYS = 190  # reaches 1 Nov from 1 May and 31 Mar from 1 Oct

ALARM_AREAS = ["DE", "EU"]
AREAS = ["DE", "EU", "AT", "FR", "IT", "NL"]  # the others: projection only
FIRST_BACKTEST_YEAR = 2014  # 2011 to 2013 only serve as past years
FIRST_LIVE_ISSUE = pd.Timestamp("2027-01-04")  # the backtest ends before this day

SOURCE_SQL = text("""
SELECT day,
       full_pct::float8 AS fill,
       (100 * (injection_gwh_d - withdrawal_gwh_d)
           / nullif(1000 * working_gas_volume_twh, 0))::float8 AS net
FROM radar.stg_gas_storage_daily
WHERE country = :area
ORDER BY day
""")


def past_paths(data: pd.DataFrame, t0: pd.Timestamp) -> pd.DataFrame:
    """Fill level after t0 (rows) if each earlier year (columns) repeated itself."""
    seen = data["net"].loc[:t0]  # no look-ahead: nothing after t0 is used
    days = pd.date_range(t0 + pd.Timedelta(days=1), periods=HORIZON_DAYS)
    paths = {}
    for years_back in range(1, t0.year - data.index[0].year + 1):
        flows = seen.reindex(days - pd.DateOffset(years=years_back)).to_numpy()
        if not np.isnan(flows).any():
            paths[t0.year - years_back] = data.at[t0, "fill"] + np.cumsum(flows)
    return pd.DataFrame(paths, index=days)


def pace_path(data: pd.DataFrame, t0: pd.Timestamp) -> pd.Series:
    """Fill level after t0 if the mean net flow of the last PACE_DAYS days continued."""
    last = data["net"].loc[:t0].iloc[-PACE_DAYS:]
    rate = last.mean() if last.count() == PACE_DAYS else np.nan
    days = pd.date_range(t0 + pd.Timedelta(days=1), periods=HORIZON_DAYS)
    return data.at[t0, "fill"] + rate * pd.Series(
        np.arange(1, HORIZON_DAYS + 1), index=days
    )


def first_below(path: pd.Series, line: float):
    below = path.index[path < line]
    return below[0].date() if len(below) else None


def evaluate(
    data: pd.DataFrame, issue: pd.Timestamp, alarm: bool = True
) -> tuple[dict, pd.DataFrame | None]:
    """Warning row and projection for one issue date.

    data: daily index, columns fill (% full) and net (injection - withdrawal, % of the
    working gas volume per day). The projection is None without enough data.
    """
    t0 = issue - pd.Timedelta(days=LAG_DAYS)
    row = {
        "issue_date": issue.date(),
        "data_until": t0.date(),
        "fill_pct": None,
        "level": "no_data",
        "n_years": 0,
        "watch": False,
        "summer_warning": False,
        "winter_warning": False,
        "years_below_watch_line": None,
        "pace_nov1_pct": None,
        "years_below_winter_line": None,
        "pace_winter_min_pct": None,
        "median_crossing_date": None,
        "pace_crossing_date": None,
    }
    if t0 not in data.index or pd.isna(data.at[t0, "fill"]):
        return row, None
    paths, pace = past_paths(data, t0), pace_path(data, t0)
    row["fill_pct"], row["n_years"] = float(data.at[t0, "fill"]), paths.shape[1]
    if paths.shape[1] < MIN_YEARS or pace.isna().any():
        return row, None

    enough = YEARS_SHARE * paths.shape[1] - 1e-9
    if 5 <= issue.month <= 10:
        nov1 = pd.Timestamp(issue.year, 11, 1)
        below = int((paths.loc[nov1] < WATCH_LINE).sum())
        row["years_below_watch_line"] = below
        row["pace_nov1_pct"] = float(pace[nov1])
        row["watch"] = below >= enough
        row["summer_warning"] = bool(issue.month >= 6 and pace[nov1] < SUMMER_LINE)
    if issue.month >= 10 or issue.month <= 3:
        year = issue.year if issue.month >= 10 else issue.year - 1
        nov1, mar31 = pd.Timestamp(year, 11, 1), pd.Timestamp(year + 1, 3, 31)
        already = bool((data["fill"].loc[nov1:t0] < WINTER_LINE).any())
        future, pace_winter = paths.loc[nov1:mar31], pace.loc[nov1:mar31]
        median = future.median(axis=1)
        below = paths.shape[1] if already else int((future.min() < WINTER_LINE).sum())
        row["years_below_winter_line"] = below
        row["pace_winter_min_pct"] = float(pace_winter.min())
        row["median_crossing_date"] = first_below(median, WINTER_LINE)
        row["pace_crossing_date"] = first_below(pace_winter, WINTER_LINE)
        row["winter_warning"] = bool(
            already or below >= enough or pace_winter.min() < WINTER_LINE
        )

    if not alarm:
        row["watch"] = row["summer_warning"] = row["winter_warning"] = False
    if not alarm or issue.month == 4:
        row["level"] = "off"
    elif row["summer_warning"] or row["winter_warning"]:
        row["level"] = "warning"
    else:
        row["level"] = "watch" if row["watch"] else "none"

    projection = pd.DataFrame(
        {
            "pace_pct": pace,
            "past_min_pct": paths.min(axis=1),
            "past_median_pct": paths.median(axis=1),
            "past_max_pct": paths.max(axis=1),
        }
    ).clip(0, 100)  # for display only; the signals use the unclipped paths
    return row, projection.rename_axis("gas_day").reset_index()


def latest_monday(day: date) -> pd.Timestamp:
    day = pd.Timestamp(day)
    return day - pd.Timedelta(days=day.weekday())


def score(rows: pd.DataFrame, data: pd.DataFrame) -> pd.DataFrame:
    """One line per gas year: what happened and when each signal first came on."""

    def first(signal: str, start: pd.Timestamp, end: pd.Timestamp):
        days = rows.index[rows[signal].astype(bool)]
        days = days[(days >= start) & (days <= end)]
        return days[0] if len(days) else pd.NaT

    lines = []
    for year in range(FIRST_BACKTEST_YEAR, rows.index[-1].year + 1):
        nov1, mar31 = pd.Timestamp(year, 11, 1), pd.Timestamp(year + 1, 3, 31)
        winter = data["fill"].loc[nov1:mar31]
        low = winter.index[winter < WINTER_LINE]
        event = low[0] if len(low) else pd.NaT
        last = event - pd.Timedelta(days=1) if len(low) else mar31
        warning = first("winter_warning", pd.Timestamp(year, 10, 1), last)
        lines.append(
            {
                "winter": year,
                "complete": data.index[-1] >= mar31,
                "fill_nov1": data["fill"].get(nov1, np.nan),
                "watch": first("watch", pd.Timestamp(year, 5, 1), nov1),
                "summer_warning": first(
                    "summer_warning", pd.Timestamp(year, 6, 1), nov1
                ),
                "event": event,
                "winter_warning": warning,
                "lead_days": (event - warning).days
                if len(low) and not pd.isna(warning)
                else np.nan,
            }
        )
    return pd.DataFrame(lines).set_index("winter")


def failed_criteria(area: str, table: pd.DataFrame) -> list[str]:
    """Pass criteria fixed with the thresholds; they catch bugs and drift, not luck."""
    done = table[table["complete"]].loc[:2025]
    events, calm = done[done["event"].notna()], done[done["event"].isna()]
    checks = {
        "every winter event caught": events["winter_warning"].notna().all(),
        "lead time of at least 42 days": (events["lead_days"] >= 42).all(),
        "false-alarm winters": calm["winter_warning"].notna().sum()
        <= {"DE": 1, "EU": 3}[area],
        "no summer warning 2014 to 2025": done["summer_warning"].isna().all(),
    }
    if area == "DE":
        checks["2026 watch by 31 May"] = table.at[2026, "watch"] <= pd.Timestamp(
            "2026-05-31"
        )
        checks["2026 summer warning by 30 June"] = table.at[
            2026, "summer_warning"
        ] <= pd.Timestamp("2026-06-30")
    return [name for name, ok in checks.items() if not ok]


def projection_errors(
    data: pd.DataFrame, projections: dict[pd.Timestamp, pd.DataFrame]
) -> pd.DataFrame:
    """Mean absolute error in percentage points, 7, 30 and 90 days after the issue date."""
    lines = []
    for issue, projection in projections.items():
        paths = projection.set_index("gas_day")
        for days in (7, 30, 90):
            day = issue + pd.Timedelta(days=days)
            actual = data["fill"].get(day, np.nan)
            today = data.at[issue - pd.Timedelta(days=LAG_DAYS), "fill"]
            lines.append(
                {
                    "days": days,
                    "pace": abs(paths.at[day, "pace_pct"] - actual),
                    "past_median": abs(paths.at[day, "past_median_pct"] - actual),
                    "no_change": abs(today - actual),
                }
            )
    return pd.DataFrame(lines).groupby("days").mean()


def load(engine, area: str) -> pd.DataFrame:
    data = pd.read_sql(
        SOURCE_SQL, engine, params={"area": area}, parse_dates=["day"]
    ).set_index("day")
    return data.asfreq("D")  # missing days become NaN


def store(engine, mode: str, area: str, rows: list[dict], projection=None) -> int:
    """Insert rows; an existing live row is never changed. Returns the new rows."""
    columns = ["mode", "area", *rows[0]]
    insert = text(
        f"INSERT INTO radar.gas_warning ({', '.join(columns)})"
        f" VALUES ({', '.join(':' + c for c in columns)}) ON CONFLICT DO NOTHING"
    )
    keys = {"mode": mode, "area": area}
    with engine.begin() as conn:
        if mode == "backtest":
            conn.execute(
                text(
                    "DELETE FROM radar.gas_warning WHERE mode = :mode AND area = :area"
                ),
                keys,
            )
        new = sum(conn.execute(insert, keys | row).rowcount for row in rows)
        if projection is not None and new:
            projection.assign(area=area, issue_date=rows[0]["issue_date"]).to_sql(
                "gas_projection",
                conn,
                schema="radar",
                if_exists="append",
                index=False,
                method="multi",
            )
    return new


def run_live(engine, today: date, dry_run: bool) -> int:
    issue, failed = latest_monday(today), 0
    for area in AREAS:
        row, projection = evaluate(load(engine, area), issue, area in ALARM_AREAS)
        if row["level"] == "no_data":
            # Not stored, so the next daily run tries this Monday again.
            logging.error("%s %s: not enough data, no warning", area, issue.date())
            failed = 1
            continue
        new = 0 if dry_run else store(engine, "live", area, [row], projection)
        logging.info("%s %s: %s (%d new)", area, issue.date(), row["level"], new)
    return failed


def run_backtest(engine, dry_run: bool) -> int:
    failed = 0
    for area in ALARM_AREAS:
        data = load(engine, area)
        last = min(
            data.index[-1] + pd.Timedelta(days=LAG_DAYS),
            FIRST_LIVE_ISSUE - pd.Timedelta(days=1),
        )
        rows, projections = [], {}
        for issue in pd.date_range(f"{FIRST_BACKTEST_YEAR}-05-01", last, freq="W-MON"):
            row, projection = evaluate(data, issue)
            rows.append(row)
            if projection is not None:
                projections[issue] = projection
        frame = pd.DataFrame(
            rows, index=pd.to_datetime([r["issue_date"] for r in rows])
        )
        table = score(frame, data)
        print(f"\n{area}\n{table.to_string()}")
        for name, part in (
            ("development 2014-2020", table.loc[:2020]),
            ("check 2021-2025", table.loc[2021:2025]),
        ):
            event, warned = part["event"].notna(), part["winter_warning"].notna()
            print(
                f"{name}: caught {(event & warned).sum()}/{event.sum()},"
                f" false-alarm winters {(~event & warned).sum()}/{(~event).sum()}"
            )
        print(f"mean error in pp\n{projection_errors(data, projections).round(1)}")
        problems = failed_criteria(area, table)
        print(f"criteria: {'FAILED: ' + ', '.join(problems) if problems else 'passed'}")
        failed |= bool(problems)
        if not dry_run:
            store(engine, "backtest", area, rows)
    return int(failed)


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="oeds-post forecast gas-warning", description=__doc__
    )
    parser.add_argument("--mode", choices=["live", "backtest"], default="live")
    parser.add_argument("--dry-run", action="store_true", help="write nothing")
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO, format="[%(asctime)s] %(levelname)s %(message)s"
    )

    config = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8"))
    engine = create_engine(
        f"{resolve_database_uri(config['default']['database_uri'])}radar"
    )
    if args.mode == "backtest":
        return run_backtest(engine, args.dry_run)
    return run_live(engine, date.today(), args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
