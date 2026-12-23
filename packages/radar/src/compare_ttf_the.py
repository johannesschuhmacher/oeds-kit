"""Compare the THE daily average gas price (VTP) with the TTF front-month future."""
import io

import pandas as pd
import requests
import yfinance as yf

START, END = "2025-01-01", "2026-12-23"
URL = "https://api.tradinghub.eu/api/dataexport/xmlexport/PricesEnergyImbalance"


def load_the(start, end):
    frames = []
    for month in pd.period_range(start, end, freq="M"):  # long ranges time out
        params = {
            "startDate": max(month.start_time, pd.Timestamp(start)).strftime("%Y-%m-%d"),
            "endDate": min(month.end_time, pd.Timestamp(end)).strftime("%Y-%m-%d"),
        }
        r = requests.get(URL, params=params, headers={"User-Agent": "Mozilla/5.0"}, timeout=120)
        r.raise_for_status()
        frames.append(pd.read_xml(io.BytesIO(r.content))[["Gasday", "VTPDailyAveragePrice"]])
    df = pd.concat(frames).set_axis(["gas_day", "the"], axis=1).dropna()
    df["gas_day"] = pd.to_datetime(df["gas_day"]).astype("datetime64[ns]")
    return df.drop_duplicates("gas_day").sort_values("gas_day")


def load_ttf(start, end):
    first = pd.Timestamp(start) - pd.Timedelta(days=10)  # previous close for the first gas day
    last = pd.Timestamp(end) + pd.Timedelta(days=1)  # yfinance end is exclusive
    close = yf.Ticker("TTF=F").history(start=first, end=last)["Close"].dropna()
    dates = close.index.tz_localize(None).normalize().astype("datetime64[ns]")
    return pd.DataFrame({"date": dates, "ttf": close.to_numpy()})


def metrics(df):
    e = df["the"] - df["ttf"]
    return pd.Series({
        "n": len(df),
        "bias": e.mean(),
        "mae": e.abs().mean(),
        "mae_without_bias": (e - e.mean()).abs().mean(),
        "mape_%": (e.abs() / df["ttf"]).mean() * 100,
        "corr_daily_change": df["the"].diff().corr(df["ttf"].diff()),
    })


the, ttf = load_the(START, END), load_ttf(START, END)
results = {}
for name, same_day in {"previous close": False, "same-day close": True}.items():
    merged = pd.merge_asof(the, ttf, left_on="gas_day", right_on="date", allow_exact_matches=same_day)
    # one row per TTF close, so weekends do not count the same price several times
    merged = merged.dropna().drop_duplicates("date", keep="first")
    results[name, "all"] = metrics(merged)
    for year, group in merged.groupby(merged["gas_day"].dt.year):
        results[name, str(year)] = metrics(group)

print(pd.DataFrame(results).T.round(2).to_string())