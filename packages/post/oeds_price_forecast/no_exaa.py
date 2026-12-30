# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Hourly DE-LU day-ahead price without EXAA, for days on which the EXAA prices
are missing at the time of the forecast (`no_exaa_level`).

1. Own wind and solar forecast of the target day per zone (`renewables_forecast`):
   the forecasts of the TSOs for day D come in the evening before D, after the
   forecast is made. Ridge regression on the ECMWF IFS run of D-1, 00 UTC.
2. Merit-order estimate (`merit_order`): the price at a similar residual load and
   hour in the last weeks.
3. Mean of three gradient boosting models and a ridge regression per hour on the
   residual load, its changes, prices up to D-1 in the neighbouring zones, gas,
   CO2, temperature and calendar.
4. Half of the model's own recent daily error is taken off.

A second fit also takes the Swiss day-ahead price of the target day. It comes out
minutes before the deadline, so the fit is made earlier (`prepare_swiss_level`) and
only evaluated once the price is there (`swiss_no_exaa_level`).

Apart from that price only values known on D-1 at 10:00 UTC enter. All tables below have one row per
local day (Europe/Berlin) and one column per local clock hour 0-23.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date

import numpy as np
import pandas as pd

from oeds_price_forecast.extra_models import _day_hours, is_holiday_de
from oeds_price_forecast.model import BERLIN_TZ

HOME = "DE_LU"
PRICE_ZONES = ("DE_LU", "FR", "NL", "CH", "PL", "DK1", "AT")
NEIGHBOURS = ("FR", "NL", "BE", "DK1", "DK2", "PL", "AT")
# Region of `ecmwf_ifs.region_forecast` whose radiation gives the daily solar curve.
WEATHER_REGION = {"DE_LU": "DE", "FR": "FR", "NL": "NL", "BE": "BE", "DK1": "DK", "DK2": "DK", "PL": "PL", "AT": "AT"}

TRAIN_DAYS = 730
# Out-of-sample forecasts before the target day, refitted every REFIT_DAYS days, behind
# the level correction and the quantiles. The target day has its own fit.
PAST_DAYS = 56
REFIT_DAYS = 14
RENEWABLES_TRAIN_DAYS = 365
RENEWABLES_REFIT_DAYS = 30
MERIT_ORDER_DAYS = 35
# Days of prices, load and renewables, and of weather runs, that no_exaa_level needs.
INPUT_DAYS = TRAIN_DAYS + PAST_DAYS + MERIT_ORDER_DAYS + 7
WEATHER_DAYS = INPUT_DAYS + RENEWABLES_TRAIN_DAYS


@dataclass(frozen=True)
class NoExaaInputs:
    """Hourly values on UTC hours. `prices` and `load`: one column per zone;
    `renewables`: day-ahead forecasts of the TSOs in MW, columns (zone, "wind" or
    "solar"); `weather`: ECMWF IFS 00 UTC runs, index (run_time, valid_time), columns
    "wind_<region>", "radiation_<region>", "temperature_<region>", 3-hourly; `gas`
    (EUR/MWh) and `co2` (EUR/t) per day."""

    prices: pd.DataFrame
    load: pd.DataFrame
    renewables: pd.DataFrame
    weather: pd.DataFrame
    gas: pd.Series
    co2: pd.Series


def _local_table(series: pd.Series, days: pd.DatetimeIndex) -> pd.DataFrame:
    """UTC hours to local days x clock hours: the hour missing in spring is
    interpolated, the doubled hour in autumn averaged."""
    local = series.index.tz_convert(BERLIN_TZ)
    table = pd.Series(series.to_numpy(dtype=float), [local.tz_localize(None).normalize(), local.hour])
    table = table.groupby(level=[0, 1]).mean().unstack()
    return table.reindex(index=days, columns=range(24)).interpolate(axis=1, limit=1)


def _weather_of_delivery_days(weather: pd.DataFrame) -> pd.DataFrame:
    """Weather on the UTC hours of each delivery day D from the run of D-1."""
    parts = []
    for run, values in weather.groupby(level=0):
        values = values.droplevel(0)
        hours = _day_hours((run + pd.Timedelta(days=1)).date())
        hourly = values.reindex(pd.date_range(values.index[0], values.index[-1], freq="h")).interpolate(limit=2)
        parts.append(hourly.reindex(hours))
    return pd.concat(parts).sort_index()


def renewables_forecast(weather: pd.DataFrame, renewables: pd.DataFrame, target_date: date) -> pd.DataFrame:
    """Wind and solar forecast (MW) on the hours of `weather` (weather of the delivery
    day), refitted every RENEWABLES_REFIT_DAYS days on the RENEWABLES_TRAIN_DAYS days
    before, so that past days are out of sample too. Learns the TSO forecast; the
    ratio of the last 21 days corrects the level (new plants, curtailment)."""
    from sklearn.linear_model import RidgeCV
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    day = weather.index.tz_convert(BERLIN_TZ).tz_localize(None).normalize()
    wind = weather.filter(regex="^wind_")
    wind = pd.concat([wind, (wind**2).add_suffix("^2"), (wind**3).add_suffix("^3")], axis=1)
    hour = pd.get_dummies(weather.index.hour).set_axis(weather.index).astype(float).add_prefix("hour_")
    trend = pd.Series(np.arange(len(weather)) / 8760, weather.index)
    # Blocks counted back from the target day, which is the last day of its block.
    end = pd.Timestamp(target_date) + pd.Timedelta(days=1)
    n_blocks = (end - day.min()).days // RENEWABLES_REFIT_DAYS
    starts = [end - pd.Timedelta(days=RENEWABLES_REFIT_DAYS * k) for k in range(n_blocks, 0, -1)]

    out = {}
    for zone, kind in renewables.columns:
        y = renewables[(zone, kind)].reindex(weather.index)
        if kind == "wind":
            X, light = wind, None
        else:
            light = weather[f"radiation_{WEATHER_REGION[zone]}"]
            X = pd.concat(
                [
                    weather.filter(regex="^radiation_|^temperature_DE"),
                    hour.mul(light, axis=0),
                    (light * trend).rename("light_trend"),
                ],
                axis=1,
            )
        complete = X.notna().all(axis=1).to_numpy()
        known = complete & y.notna().to_numpy() & (True if light is None else (light > 0).to_numpy())
        parts = []
        for start in starts:
            train = known & (day < start) & (day >= start - pd.Timedelta(days=RENEWABLES_TRAIN_DAYS))
            block = complete & (day >= start) & (day < start + pd.Timedelta(days=RENEWABLES_REFIT_DAYS))
            if train.sum() < 1500 or not block.any():
                continue
            model = make_pipeline(StandardScaler(), RidgeCV(np.logspace(0, 4, 9))).fit(X[train], y[train])
            values = pd.Series(np.clip(model.predict(X[block]), 0, None), X.index[block])
            parts.append(values if light is None else values.where(light[block] > 0, 0.0))
        if not parts:
            raise ValueError(f"not enough weather runs for the {kind} forecast of {zone}")
        forecast = pd.concat(parts)
        forecast_day = forecast.index.tz_convert(BERLIN_TZ).tz_localize(None).normalize()
        own = forecast.groupby(forecast_day).sum()
        tso = y.reindex(forecast.index).groupby(forecast_day).sum(min_count=20)
        ratio = tso.rolling(21, min_periods=7).sum() / own.where(tso.notna()).rolling(21, min_periods=7).sum()
        ratio = ratio.shift(1).clip(0.7, 1.4).fillna(1.0)
        out[(zone, kind)] = forecast * ratio.reindex(forecast_day).to_numpy()
    return pd.concat(out, axis=1)


def merit_order(
    price: pd.DataFrame, past_load: pd.DataFrame, load: pd.DataFrame, days: int, halflife: float, bandwidth_mw: float
) -> pd.DataFrame:
    """Price at the residual load `load` of each day and hour: weighted median of the
    prices of the last `days` days, with more weight on recent days (exp(-age /
    halflife)), similar hours (Gaussian, 2.5 h) and similar residual loads `past_load`
    (Gaussian, `bandwidth_mw`)."""
    p_all, r_all, x_all = price.to_numpy(), past_load.to_numpy(), load.to_numpy()
    gap = np.abs(np.arange(24)[:, None] - np.arange(24)[None, :])
    hour_weight = np.exp(-0.5 * (np.minimum(gap, 24 - gap) / 2.5) ** 2)
    age_weight = np.exp(-np.arange(days, 0, -1) / halflife)[:, None]
    out = np.full(x_all.shape, np.nan)
    for i in range(days, len(out)):
        p, r = p_all[i - days : i], r_all[i - days : i]
        known = ~(np.isnan(p) | np.isnan(r))
        if not known.any():
            continue
        order = np.argsort(p[known])
        for h in np.flatnonzero(~np.isnan(x_all[i])):
            distance = r - x_all[i, h]
            weight = age_weight * hour_weight[h] * np.exp(-0.5 * (distance / bandwidth_mw) ** 2)
            # Loads never seen in the window: the nearest ones decide.
            weight = weight + 1e-9 * np.exp(-np.abs(distance) / 2000)
            cumulated = np.cumsum(weight[known][order])
            out[i, h] = p[known][order][np.searchsorted(cumulated, 0.5 * cumulated[-1])]
    return pd.DataFrame(out, price.index, price.columns)


def _features(inputs: NoExaaInputs, target_date: date) -> pd.DataFrame:
    """One row per (day, hour) with the inputs of the price models and the price `y`."""
    target = pd.Timestamp(target_date)
    days = pd.date_range(target - pd.Timedelta(days=INPUT_DAYS), target)

    def table(series: pd.Series) -> pd.DataFrame:
        return _local_table(series, days)

    def per_day(values) -> pd.DataFrame:
        return pd.DataFrame(np.repeat(np.asarray(values, dtype=float)[:, None], 24, axis=1), days, range(24))

    weather = _weather_of_delivery_days(inputs.weather)
    own = renewables_forecast(weather, inputs.renewables, target_date)
    price = {zone: table(inputs.prices[zone]) for zone in PRICE_ZONES}
    load = {zone: table(inputs.load[zone]) for zone in (HOME, *NEIGHBOURS)}
    tso = {column: table(inputs.renewables[column]) for column in inputs.renewables.columns}
    # Past days without a weather run take the TSO forecast.
    new = {column: table(own[column]).combine_first(tso[column]) for column in own.columns}

    def residual_load(zones, renewables: dict, load_lag: int) -> pd.DataFrame:
        total = sum(load[zone].shift(load_lag) for zone in zones)
        return total - sum(values.fillna(0) for (zone, _), values in renewables.items() if zone in zones)

    p = price[HOME]
    p1 = p.shift(1)
    # Residual load with the TSO forecasts (known for days up to D-1) and with the own one.
    rl_tso = load[HOME] - tso[(HOME, "wind")] - tso[(HOME, "solar")]
    rl = load[HOME] - new[(HOME, "wind")] - new[(HOME, "solar")]
    rl1 = rl_tso.shift(1)
    # The neighbours' load forecast of D is not complete yet: that of D-7.
    neighbours = residual_load(NEIGHBOURS, new, 7)
    calendar = pd.date_range(days[0] - pd.Timedelta(days=30), days[-1])
    # Marginal cost of a gas plant (50 % efficiency, 0.404 t CO2/MWh), gas day and auction of D-2 or before.
    gas_cost = inputs.gas.reindex(calendar).ffill() / 0.5 + 0.404 * inputs.co2.reindex(calendar).ffill()

    f = {
        "sdac_d1": p1, "sdac_d2": p.shift(2), "sdac_d7": p.shift(7),
        "d1_mean": per_day(p1.mean(axis=1)), "d1_max": per_day(p1.max(axis=1)), "d1_min": per_day(p1.min(axis=1)),
        "d1_last": per_day(p1.iloc[:, 20:].mean(axis=1)), "d7_mean": per_day(p.rolling(7).mean().shift(1).mean(axis=1)),
        "load": load[HOME], "load_chg1": load[HOME] - load[HOME].shift(1), "load_chg7": load[HOME] - load[HOME].shift(7),
        "rl": rl, "rl_chg1": rl - rl1, "rl_chg7": rl - rl_tso.shift(7),
        "rl_mean": per_day(rl.mean(axis=1)), "rl_min": per_day(rl.min(axis=1)), "rl_max": per_day(rl.max(axis=1)),
        "rl_mean_chg": per_day(rl.mean(axis=1) - rl1.mean(axis=1)),
        "rl_ramp": rl - rl.shift(1, axis=1).bfill(axis=1), "rl_ramp2": rl.shift(-1, axis=1).ffill(axis=1) - rl,
        "wind": new[(HOME, "wind")], "solar": new[(HOME, "solar")],
        "nb_rl": neighbours, "nb_chg": neighbours - residual_load(NEIGHBOURS, tso, 0).shift(1),
        "fr_wind": new[("FR", "wind")], "fr_wind_chg": new[("FR", "wind")] - tso[("FR", "wind")].shift(1),
        "gas": per_day(gas_cost.shift(2).reindex(days)),
        "dow": per_day(days.dayofweek), "month": per_day(days.month),
        "hol": per_day([is_holiday_de(d.date()) for d in days]),
        "hol_d1": per_day([is_holiday_de(d.date()) for d in days - pd.Timedelta(days=1)]),
        "xmas": per_day(((days.month == 12) & (days.day >= 24)) | ((days.month == 1) & (days.day == 1))),
        "hour": pd.DataFrame(np.tile(np.arange(24.0), (len(days), 1)), days, range(24)),
        "y": p,
    }  # fmt: skip
    for zone in PRICE_ZONES[1:]:
        f[f"spr_{zone}"] = price[zone].shift(1) - p1
    for region in ("DE", "FR"):
        temperature = table(weather[f"temperature_{region}"])
        f[f"t_{region}"], f[f"t_{region}_chg"] = (temperature, temperature - temperature.shift(1))
    for name, setup in {"mo": (MERIT_ORDER_DAYS, 10.0, 3500.0), "mo_fast": (12, 3.0, 4500.0)}.items():
        f[name] = merit_order(p, rl_tso, rl, *setup)
        f[f"{name}_d1err"] = p1 - merit_order(p, rl_tso, rl_tso, *setup).shift(1)
    f["mo_d1err_m"] = per_day(f["mo_d1err"].mean(axis=1))
    return pd.concat({name: values.stack(future_stack=True) for name, values in f.items()}, axis=1)


PRICE_INPUTS = [
    "sdac_d1", "sdac_d2", "sdac_d7", "d1_mean", "d1_max", "d1_min", "d1_last", "d7_mean", "mo", *(f"spr_{z}" for z in PRICE_ZONES[1:]),
]  # fmt: skip


SWISS_PRICE_INPUTS = ["ch", "ch_chg", "ch_mean", "ch_mean_chg", "ch_rel", "ch_mo", "sdac_d1_ch_chg"]


def _swiss_features(rows: pd.DataFrame, swiss: pd.DataFrame) -> pd.DataFrame:
    """Swiss day-ahead price of the day itself (`swiss`: local days x clock hours)."""
    change, mean = swiss - swiss.shift(1), swiss.mean(axis=1)

    def on_rows(table: pd.DataFrame) -> np.ndarray:
        return table.stack(future_stack=True).reindex(rows.index).to_numpy()

    day = rows.index.get_level_values(0)
    ch, ch_change = on_rows(swiss), on_rows(change)
    return pd.DataFrame(
        {
            "ch": ch,
            "ch_chg": ch_change,
            "ch_mean": mean.reindex(day).to_numpy(),
            "ch_mean_chg": mean.diff().reindex(day).to_numpy(),
            "ch_rel": ch - mean.reindex(day).to_numpy(),
            "ch_mo": ch - rows["mo"],
            "sdac_d1_ch_chg": rows["sdac_d1"] + ch_change,
        },
        rows.index,
    )


def _fit_boosting(train: pd.DataFrame, start: pd.Timestamp, base: str, loss: str):
    """Gradient boosting on price - `base` with weights exp(-age / 1 year)."""
    from sklearn.ensemble import HistGradientBoostingRegressor

    y = train["y"] - train[base]
    if loss == "squared_error":
        y = y.clip(-80, 80)
    age = (start - train.index.get_level_values(0)).days
    model = HistGradientBoostingRegressor(
        loss=loss, max_iter=400, learning_rate=0.04, max_leaf_nodes=20, min_samples_leaf=60, l2_regularization=5, max_features=0.4, random_state=0
    )  # fmt: skip
    return model.fit(train.drop(columns="y"), y, sample_weight=np.exp(-age / 365))


def _ridge_inputs(rows: pd.DataFrame) -> pd.DataFrame:
    X = rows.drop(columns=["y", "hour", "month", "dow"])
    prices = [name for name in (*PRICE_INPUTS, *SWISS_PRICE_INPUTS) if name in X]
    X[prices] = np.arcsinh(X[prices] / 40)
    X["rl2"], X["rl_gas"] = rows["rl"] ** 2, rows["rl"] * rows["gas"]
    for weekday in range(6):
        X[f"dow_{weekday}"] = (rows["dow"] == weekday).astype(float)
    return X


def _fit_ridge(train: pd.DataFrame, start: pd.Timestamp) -> list[tuple]:
    """Ridge regression per hour on asinh(price / 40) of the last 364 days: scaler,
    model and the last known inputs, which fill gaps, of each hour."""
    from sklearn.linear_model import Ridge
    from sklearn.preprocessing import StandardScaler

    train = train[train.index.get_level_values(0) >= start - pd.Timedelta(days=364)]
    X = _ridge_inputs(train)
    fits = []
    for hour in range(24):
        x = X.xs(hour, level=1).ffill()
        last, x = x.iloc[-1], x.fillna(0)
        y = np.arcsinh(train["y"].xs(hour, level=1) / 40)
        scaler = StandardScaler().fit(x)
        model = Ridge(alpha=60.0).fit(scaler.transform(x), y, sample_weight=np.exp(-(start - x.index).days / 180))
        fits.append((scaler, model, last))
    return fits


def _fit_models(train: pd.DataFrame, start: pd.Timestamp) -> dict:
    return {
        "mo_fast": _fit_boosting(train, start, "mo_fast", "absolute_error"),
        "sdac_d1": _fit_boosting(train, start, "sdac_d1", "absolute_error"),
        "mo": _fit_boosting(train, start, "mo", "squared_error"),
        "ridge": _fit_ridge(train, start),
    }


def _predict(models: dict, rows: pd.DataFrame) -> pd.Series:
    """Mean of the four models on `rows`."""
    values = [rows[base] + models[base].predict(rows.drop(columns="y")) for base in ("mo_fast", "sdac_d1", "mo")]
    X = _ridge_inputs(rows)
    parts = []
    for hour, (scaler, model, last) in enumerate(models["ridge"]):
        x = X.xs(hour, level=1).ffill().fillna(last).fillna(0)
        z = np.clip(model.predict(scaler.transform(x).clip(-5, 5)), -3, 3.5)
        parts.append(pd.Series(40 * np.sinh(z), pd.MultiIndex.from_product([x.index, [hour]])))
    return pd.concat([*values, pd.concat(parts).reindex(rows.index)], axis=1).mean(axis=1)


def _complete_rows(inputs: NoExaaInputs, target_date: date) -> pd.DataFrame:
    rows = _features(inputs, target_date)
    required = ["load", "wind", "solar", "sdac_d1", "sdac_d7", "mo", "mo_fast"]
    missing = [name for name in required if rows.loc[pd.Timestamp(target_date), name].isna().any()]
    if missing:
        raise ValueError(f"inputs of the target day are incomplete: {', '.join(missing)}")
    return rows.dropna(subset=required)


def _fit_block(train: pd.DataFrame, test: pd.DataFrame, start: pd.Timestamp) -> tuple[dict, pd.Series]:
    models = _fit_models(train, start)
    return models, _predict(models, test)


def _fit_blocks(rows: pd.DataFrame, target: pd.Timestamp) -> list[tuple[dict, pd.Series]]:
    """Models and forecasts of the PAST_DAYS days before the target day in blocks of
    REFIT_DAYS days, then of the target day; each fitted on earlier days only.

    One process with one thread per block: the threads of a single gradient boosting
    fit slow each other down on a busy host."""
    from joblib import Parallel, delayed, parallel_config

    day = rows.index.get_level_values(0)
    blocks = []
    for age in range(PAST_DAYS, -1, -REFIT_DAYS):
        start = target - pd.Timedelta(days=age)
        test = rows[(day >= start) & (day < start + pd.Timedelta(days=REFIT_DAYS))]
        train = rows[(day < start) & (day >= start - pd.Timedelta(days=TRAIN_DAYS)) & rows["y"].notna()]
        if not test.empty:
            blocks.append(delayed(_fit_block)(train, test, start))
    with parallel_config(backend="loky", inner_max_num_threads=1):
        return Parallel(n_jobs=min(len(blocks), os.cpu_count() or 1), max_nbytes=None)(blocks)


def _corrected_level(level: pd.Series, y: pd.Series, target_date: date) -> pd.Series:
    """`level` minus half of its own recent daily error, on UTC hours."""
    error = (level - y.reindex(level.index)).groupby(level=0).mean().clip(-40, 40)
    error = error.reindex(pd.date_range(error.index[0], pd.Timestamp(target_date)))
    correction = 0.5 * error.ewm(halflife=4, ignore_na=True).mean().shift(1).fillna(0)
    level = level - correction.reindex(level.index.get_level_values(0)).to_numpy()

    hours = pd.date_range(_day_hours(level.index[0][0].date())[0], _day_hours(target_date)[-1], freq="h")
    local = hours.tz_convert(BERLIN_TZ)
    return pd.Series(level.reindex([local.tz_localize(None).normalize(), local.hour]).to_numpy(), hours)


def no_exaa_level(inputs: NoExaaInputs, target_date: date) -> pd.Series:
    """Forecast on the UTC hours of the target day and of the PAST_DAYS days before
    it, the latter from models fitted on earlier days only.

    Backtest (January 2025 to December 2026) in docs/energy_arena.md.
    """
    rows = _complete_rows(inputs, target_date)
    level = pd.concat([forecast for _, forecast in _fit_blocks(rows, pd.Timestamp(target_date))])
    return _corrected_level(level, rows["y"], target_date)


def prepare_swiss_level(inputs: NoExaaInputs, target_date: date) -> dict:
    """Everything of the fit with the Swiss price but the price of the target day:
    the fitted models, the target day's other inputs and the forecasts of the
    PAST_DAYS days before. Can be pickled; takes as long as `no_exaa_level`."""
    target = pd.Timestamp(target_date)
    rows = _complete_rows(inputs, target_date)
    swiss = _local_table(inputs.prices["CH"], pd.date_range(rows.index[0][0] - pd.Timedelta(days=1), target))
    both = pd.concat([rows, _swiss_features(rows, swiss)], axis=1)
    day = both.index.get_level_values(0)
    both = both[both["ch"].notna() | (day == target)]
    blocks = _fit_blocks(both, target)
    past = pd.concat([forecast for _, forecast in blocks[:-1]])
    return {
        "day": target_date,
        "models": blocks[-1][0],
        "rows": rows.loc[[target]],
        "swiss_day_before": swiss.iloc[-2:-1],
        "past": past,
        "past_price": rows["y"].reindex(past.index),
    }


def swiss_no_exaa_level(prepared: dict, swiss: pd.Series) -> pd.Series:
    """Like `no_exaa_level`, with the hourly Swiss price of the target day."""
    target = pd.Timestamp(prepared["day"])
    day_table = _local_table(swiss, pd.DatetimeIndex([target]))
    if day_table.isna().any(axis=None):
        raise ValueError("the Swiss price of the target day is incomplete")
    rows = prepared["rows"]
    features = _swiss_features(rows, pd.concat([prepared["swiss_day_before"], day_table]))
    level = pd.concat([prepared["past"], _predict(prepared["models"], pd.concat([rows, features], axis=1))])
    return _corrected_level(level, prepared["past_price"], prepared["day"])
