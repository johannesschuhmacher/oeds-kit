# SPDX-FileCopyrightText: Frederik Eickenbusch
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Gas storage projection with historical analogue years (#78).

Mass balance: projected stock = stock at the data cutoff t0 + the daily net flow
(injection - withdrawal) that an analogue gas year had on the same calendar days.
One path per analogue year; min / median / max across paths form the band.
Persistence (last 7 days' mean net flow) is the benchmark.

Input data: gie_agsi_alsi.daily_inventory (GIE AGSI). gas_in_storage and
working_gas_volume are in TWh, injection and withdrawal in GWh/d.
"""

import argparse
from datetime import date

import numpy as np
import pandas as pd
from sqlalchemy import create_engine, text

HORIZON_DAYS = 182  # reaches 31 March from any winter cutoff
PERSISTENCE_DAYS = 7
LEVEL_WINDOW_DAYS = 28
LEVEL_CLAMP = (0.5, 2.0)
MIN_WITHDRAWAL_TWH = (
    1.0  # below this net withdrawal over the window the level ratio is noise
)
PUBLICATION_LAG_DAYS = (
    2  # AGSI publishes gas day D on D+1 at 19:30 CET; a morning run sees D-2
)
DEFAULT_ANALOGUE_YEARS = [2022, 2023, 2024, 2025]  # gas years (Oct-Sep), post-crisis

SOURCE_SQL = text("""
SELECT gas_day_start AS gas_day,
       gas_in_storage AS stock,
       working_gas_volume AS wgv,
       (injection - withdrawal) / 1000.0 AS net
FROM gie_agsi_alsi.daily_inventory
WHERE platform = 'agsi' AND scope = :area
ORDER BY gas_day_start
""")


def gas_year(day: pd.Timestamp) -> int:
    """Gas year starting 1 October, named after its first calendar year."""
    return day.year if day.month >= 10 else day.year - 1


def persistence(hist: pd.DataFrame, horizon: int = HORIZON_DAYS) -> pd.Series:
    """Continue the mean net flow of the last PERSISTENCE_DAYS days."""
    t0 = hist.index[-1]
    rate = hist["net"].iloc[-PERSISTENCE_DAYS:].mean()
    path = hist["stock"].iloc[-1] + rate * np.arange(1, horizon + 1)
    days = pd.date_range(t0 + pd.Timedelta(days=1), periods=horizon, freq="D")
    return pd.Series(np.clip(path, 0, hist["wgv"].iloc[-1]), index=days)


def level_factor(hist: pd.DataFrame, years_back: int) -> float:
    """Ratio of recent net withdrawal to the analogue's on the same calendar days.

    Returns 1 when either window is not clearly withdrawal-dominated (Oct/Apr sign
    changes, missing data), so the ratio only acts in the heating season.
    """
    # ponytail: heuristic ratio, replace with an HDD-adjusted model once daily temperature exists
    window = hist.index[-LEVEL_WINDOW_DAYS:]
    recent = hist["net"].iloc[-LEVEL_WINDOW_DAYS:].sum()
    past = (
        hist["net"]
        .reindex(window - pd.DateOffset(years=years_back))
        .sum(min_count=LEVEL_WINDOW_DAYS)
    )
    if not (recent < -MIN_WITHDRAWAL_TWH and past < -MIN_WITHDRAWAL_TWH):
        return 1.0
    return float(np.clip(recent / past, *LEVEL_CLAMP))


def project(
    data: pd.DataFrame,
    t0: pd.Timestamp,
    analogue_years: list[int],
    horizon: int = HORIZON_DAYS,
) -> pd.DataFrame:
    """Project stock after t0 with persistence, analogue and level-adjusted analogue bands.

    data: daily index, columns stock (TWh), wgv (TWh), net (TWh/d). t0 must be in the index.
    Returns one row per method and future gas day.
    """
    hist = data.loc[
        :t0
    ]  # the no-look-ahead guarantee: nothing after t0 is visible below
    stock0, wgv = hist["stock"].iloc[-1], hist["wgv"].iloc[-1]
    days = pd.date_range(t0 + pd.Timedelta(days=1), periods=horizon, freq="D")

    paths: dict[str, dict[int, np.ndarray]] = {"analogue": {}, "analogue_adjusted": {}}
    for year in analogue_years:
        years_back = gas_year(t0) - year
        # Days the analogue needs after t0 are missing from hist, so incomplete years drop out here.
        # Feb 29 maps to Feb 28 under DateOffset.
        flows = hist["net"].reindex(days - pd.DateOffset(years=years_back)).to_numpy()
        if years_back < 1 or np.isnan(flows).any():
            continue
        paths["analogue"][year] = np.cumsum(flows)
        paths["analogue_adjusted"][year] = np.cumsum(
            flows * level_factor(hist, years_back)
        )

    bands = [
        _band(
            "persistence", persistence(hist, horizon).to_numpy()[None, :] - stock0, ""
        )
    ] + [
        _band(method, np.vstack(list(by_year.values())), ",".join(map(str, by_year)))
        for method, by_year in paths.items()
        if by_year
    ]
    result = pd.concat(bands, ignore_index=True)
    stock_cols = ["stock_min_twh", "stock_median_twh", "stock_max_twh"]
    result[stock_cols] = np.clip(stock0 + result[stock_cols], 0, wgv)
    result.insert(1, "gas_day", np.tile(days, len(bands)))
    result["wgv_twh"] = wgv
    return result


def _band(method: str, cum_flows: np.ndarray, analogue_years: str) -> pd.DataFrame:
    """min / median / max over paths (rows) of cumulative flow, per horizon day (columns)."""
    return pd.DataFrame(
        {
            "method": method,
            "horizon_days": np.arange(1, cum_flows.shape[1] + 1),
            "stock_min_twh": cum_flows.min(axis=0),
            "stock_median_twh": np.median(cum_flows, axis=0),
            "stock_max_twh": cum_flows.max(axis=0),
            "analogue_years": analogue_years,
        }
    )


def backtest_issue_dates(winter: int) -> pd.DatetimeIndex:
    """Weekly (Monday) issue dates from 1 October to 31 March of gas year `winter`."""
    return pd.date_range(f"{winter}-10-01", f"{winter + 1}-03-31", freq="W-MON")


def load_area(engine, area: str) -> pd.DataFrame:
    data = pd.read_sql(
        SOURCE_SQL, engine, params={"area": area}, parse_dates=["gas_day"]
    )
    return data.set_index("gas_day").asfreq(
        "D"
    )  # gaps become NaN rows, so analogues with gaps drop out


def run(
    engine, mode: str, areas: list[str], analogue_years: list[int], winter: int | None
) -> None:
    created_at = pd.Timestamp.now(tz="UTC")
    for area in areas:
        data = load_area(engine, area)
        if mode == "live":
            issues = [(pd.Timestamp(date.today()), data["stock"].last_valid_index())]
        else:
            issues = [
                (d, d - pd.Timedelta(days=PUBLICATION_LAG_DAYS))
                for d in backtest_issue_dates(winter)
            ]
        frames = []
        for issue_date, t0 in issues:
            if t0 not in data.index or pd.isna(data.loc[t0, "stock"]):
                print(f"{area} {issue_date.date()}: no data for {t0.date()}, skipped")
                continue
            frame = project(data, t0, analogue_years)
            frame.insert(0, "issue_date", issue_date.date())
            frame.insert(1, "data_until", t0.date())
            frames.append(frame)
        if not frames:
            continue
        out = pd.concat(frames, ignore_index=True)
        out.insert(0, "mode", mode)
        out.insert(1, "area", area)
        out["gas_day"] = out["gas_day"].dt.date
        out["created_at"] = created_at
        _write(engine, out)
        print(f"{area}: {len(frames)} issue dates, {len(out)} rows written ({mode})")


def _write(engine, out: pd.DataFrame) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "DELETE FROM radar.storage_projection"
                " WHERE mode = :mode AND area = :area AND issue_date = ANY(:dates)"
            ),
            {
                "mode": out["mode"].iloc[0],
                "area": out["area"].iloc[0],
                "dates": list(out["issue_date"].unique()),
            },
        )
        out.to_sql(
            "storage_projection", conn, schema="radar", if_exists="append", index=False
        )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--mode", choices=["live", "backtest"], default="live")
    parser.add_argument(
        "--areas", default="DE,EU", help="AGSI scopes, e.g. DE,EU,AT,FR,IT,NL"
    )
    parser.add_argument(
        "--analogue-years", default=",".join(map(str, DEFAULT_ANALOGUE_YEARS))
    )
    parser.add_argument(
        "--winter", type=int, help="backtest gas year, e.g. 2024 for winter 2024/25"
    )
    args = parser.parse_args(argv)
    if args.mode == "backtest" and args.winter is None:
        parser.error("--winter is required for --mode backtest")

    # User and password come from PGUSER/PGPASSWORD (source /etc/oeds-gruppe.env on the VM).
    engine = create_engine("postgresql+psycopg2://localhost:6432/opendata")
    run(
        engine,
        args.mode,
        args.areas.split(","),
        [int(y) for y in args.analogue_years.split(",")],
        args.winter,
    )


if __name__ == "__main__":
    main()
