# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Adapter for the upstream `da_price_forecasting` LEAR implementation.

The upstream package is the pinned `price-forecast` extra of oeds-post-scripts.
The adapter keeps OEDS storage and source-data loading local while delegating
reusable feature/model functions upstream.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from functools import partial

import numpy as np
import pandas as pd

from oeds_price_forecast.model import (
    BERLIN_TZ,
    MODEL_VERSION,
    ForecastResult,
    PriceForecastConfig,
    _as_utc_series,
    _metrics,
    _regularize_covariates,
    backtest_forecast,
    quantile_forecast,
)

UPSTREAM_MODEL_NAME = "upstream_lear"
UPSTREAM_MODEL_VERSION = f"da_price_forecasting:{MODEL_VERSION}"


class UpstreamBackendUnavailable(RuntimeError):
    """Raised when the upstream backend cannot be imported or used."""


@dataclass(frozen=True)
class UpstreamModules:
    engineering: object
    lear: object


def load_upstream_modules() -> UpstreamModules:
    try:
        from da_price_forecasting.features import engineering
        from da_price_forecasting.models import lear
    except ImportError as exc:
        raise UpstreamBackendUnavailable(
            "The upstream da_price_forecasting package is not importable. "
            "Install oeds-post-scripts with the price-forecast extra."
        ) from exc
    return UpstreamModules(engineering=engineering, lear=lear)


def _target_daily_index(target_date: date, train_days: int) -> pd.DatetimeIndex:
    start = pd.Timestamp(target_date).tz_localize(BERLIN_TZ) - pd.Timedelta(days=train_days + 14)
    end = pd.Timestamp(target_date).tz_localize(BERLIN_TZ)
    return pd.date_range(start.normalize(), end.normalize(), freq="D", tz=BERLIN_TZ)


def _regular_quarter_frame(series: pd.Series, column: str, index: pd.DatetimeIndex) -> pd.DataFrame:
    clean = _as_utc_series(series, column).reindex(index.union(_as_utc_series(series, column).index)).sort_index()
    clean = clean.ffill(limit=3).reindex(index)
    return clean.tz_convert(BERLIN_TZ).to_frame(column)


def _build_load_features(modules: UpstreamModules, covariates: pd.DataFrame, index: pd.DatetimeIndex) -> pd.DataFrame:
    if covariates.empty or "load_mw" not in covariates.columns:
        return pd.DataFrame(index=_target_daily_index(index[-1].tz_convert(BERLIN_TZ).date(), 0))

    regular = _regularize_covariates(covariates[["load_mw"]], index)
    load = regular["load_mw"].tz_convert(BERLIN_TZ).to_frame("load_fc")
    return modules.engineering.build_load_features(load)


def _build_oeds_weather_feature_block(covariates: pd.DataFrame, index: pd.DatetimeIndex) -> pd.DataFrame:
    if covariates.empty:
        return pd.DataFrame()

    weather_columns = [
        column
        for column in covariates.columns
        if column != "load_mw" and pd.api.types.is_numeric_dtype(covariates[column])
    ]
    if not weather_columns:
        return pd.DataFrame()

    regular = _regularize_covariates(covariates[weather_columns], index)
    local = regular.tz_convert(BERLIN_TZ)
    feature_blocks = []
    work = local.copy()
    work["date_local"] = work.index.floor("D")
    work["mtu"] = work.index.hour * 4 + work.index.minute // 15

    for column in weather_columns:
        pivot = (
            work.pivot_table(index="date_local", columns="mtu", values=column, aggfunc="mean")
            .reindex(columns=range(96))
            .interpolate(axis=1, limit=4, limit_area="inside")
        )
        pivot.columns = [f"oeds_{column}_mtu_{int(mtu):02d}" for mtu in pivot.columns]
        feature_blocks.append(pivot)

    result = pd.concat(feature_blocks, axis=1) if feature_blocks else pd.DataFrame()
    result.index.name = "date"
    return result


def _build_upstream_xy(
    modules: UpstreamModules,
    price: pd.Series,
    exaa: pd.Series | None,
    covariates: pd.DataFrame | None,
    target_date: date,
    config: PriceForecastConfig,
    variant: str,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DatetimeIndex]:
    daily_index = _target_daily_index(target_date, config.train_days)
    start = daily_index.min().tz_convert("UTC")
    end = (daily_index.max() + pd.DateOffset(days=1)).tz_convert("UTC")
    quarter_index = pd.date_range(start, end, freq=config.frequency, inclusive="left", tz="UTC")

    price_frame = _regular_quarter_frame(price, "price_da", quarter_index)
    exaa_frame = _regular_quarter_frame(exaa if exaa is not None else pd.Series(dtype=float), "price_exaa", quarter_index)

    use_exaa_only = variant == "exaa_only"
    use_exaa_vector = variant in {"exaa_only", "exaa"}
    price_features = modules.engineering.build_price_features(
        price_frame,
        df_prices_exaa_15=exaa_frame if use_exaa_vector else None,
        exaa_vector=use_exaa_vector,
        exaa_only=use_exaa_only,
        daily_index=daily_index,
    )

    covariates = covariates if covariates is not None else pd.DataFrame()
    covariate_frame = _regularize_covariates(covariates, quarter_index)
    load_features = _build_load_features(modules, covariate_frame, quarter_index)
    weather_features = _build_oeds_weather_feature_block(covariate_frame, quarter_index)
    time_features = modules.engineering.build_temporal_features(daily_index)

    blocks = [price_features, time_features]
    if not load_features.empty:
        blocks.append(load_features)
    if not weather_features.empty:
        blocks.append(weather_features)
    X = pd.concat(blocks, axis=1).reindex(daily_index)
    X = X.dropna(axis=1, how="all").ffill().bfill()

    Y = modules.engineering.build_y_matrix(price_frame, daily_index)
    return X, Y, daily_index


def _quantiles_from_residual_proxy(
    point: pd.DataFrame,
    price: pd.Series,
    exaa: pd.Series | None,
    config: PriceForecastConfig,
) -> pd.DataFrame:
    price_clean = _as_utc_series(price, "price")
    exaa_clean = _as_utc_series(exaa, "exaa") if exaa is not None else pd.Series(dtype=float)
    residuals = (price_clean - exaa_clean.reindex(price_clean.index)).dropna()
    if residuals.empty:
        residual_offsets = pd.Series(0.0, index=list(config.quantiles))
    else:
        recent = residuals.tail(config.residual_days * 96)
        residual_offsets = recent.quantile(list(config.quantiles))
        # Widen or narrow the offsets with the intraday spread of the target day's EXAA,
        # relative to the past days, see PriceForecastConfig.quantile_exaa_std_power.
        target_exaa = exaa_clean.reindex(pd.DatetimeIndex(point["delivery_start_utc"])).dropna()
        past_exaa = exaa_clean.reindex(recent.index).dropna()
        past_std = past_exaa.groupby(past_exaa.index.tz_convert(BERLIN_TZ).date).std().median()
        if len(target_exaa) > 1 and past_std > 0:
            residual_offsets = residual_offsets * (target_exaa.std() / past_std) ** config.quantile_exaa_std_power

    return quantile_forecast(point, residual_offsets, config.quantiles)


def _boosted_quantiles(
    point: pd.DataFrame,
    price: pd.Series,
    exaa: pd.Series | None,
    covariates: pd.DataFrame | None,
    target_date: date,
    config: PriceForecastConfig,
    swiss: pd.Series | None = None,
) -> np.ndarray | None:
    """Quantiles from gradient boosting, shape (quantiles, quarter-hours of `point`).

    One model per quantile (quantile loss) learns SDAC - EXAA of each hour from what
    is known at forecast time: the EXAA of the day (level, daily mean, spread and
    ramps), the load forecast, SDAC - EXAA of the days before, hour, weekday,
    season and stale EXAA. Trained on the hours of the last
    `boosted_quantile_days` days. The quarter-hour quantile is the EXAA hourly mean
    plus the predicted quantile plus the point forecast's deviation from its own
    hourly mean. None without EXAA for the target day or with fewer than 56
    training days. With the Swiss day-ahead price (`swiss`, known only in the late
    run) CH - EXAA of the hour and of the day are further inputs, see
    PriceForecastConfig.swiss_weight.
    """
    from sklearn.ensemble import HistGradientBoostingRegressor

    index_utc = pd.DatetimeIndex(point["delivery_start_utc"])
    end = index_utc[-1].floor("h") + pd.Timedelta(hours=1)
    # 8 more days for the lags of the first training day
    hours = pd.date_range(end - pd.Timedelta(days=config.boosted_quantile_days + 10), end, freq="h", inclusive="left")

    def hourly(series: pd.Series | None) -> pd.Series:
        clean = _as_utc_series(series, "value")
        if clean.empty:
            return pd.Series(np.nan, index=hours)
        return clean.groupby(clean.index.floor("h")).mean().reindex(hours)

    load = covariates["load_mw"] if covariates is not None and "load_mw" in covariates.columns else None
    sdac, ex, load = hourly(price), hourly(exaa), hourly(load)
    local = hours.tz_convert(BERLIN_TZ)
    day = pd.Series(local.tz_localize(None).normalize(), index=hours)
    target = pd.Timestamp(target_date)
    dev = sdac - ex
    is_target = (day == target).to_numpy()
    if ex[is_target].isna().any():
        return None

    X = pd.DataFrame(index=hours)
    X["hour"] = local.hour
    X["dow"] = local.dayofweek
    X["doy_sin"] = np.sin(2 * np.pi * local.dayofyear / 365.25)
    X["doy_cos"] = np.cos(2 * np.pi * local.dayofyear / 365.25)
    X["stale"] = day.map({d: float(exaa_is_stale(d.date())) for d in day.unique()})
    by_day = ex.groupby(day)
    X["exaa"] = ex
    for stat in ("mean", "std", "min", "max"):
        X[f"exaa_{stat}"] = by_day.transform(stat)
    X["exaa_rel"] = ex - X["exaa_mean"]
    X["exaa_ramp_in"] = ex - ex.shift(1)
    X["exaa_ramp_out"] = ex.shift(-1) - ex
    X["load"] = load
    X["load_rel"] = load - load.groupby(day).transform("mean")
    X["load_d1"] = load - load.shift(24)
    # `hours` is a complete hourly range, so shift(24) is the same UTC hour of the day before.
    X["dev_d1_h"] = dev.shift(24)
    daily_dev = dev.groupby(day).mean()
    X["spread_d1"] = day.map(daily_dev.shift(1))
    X["spread_d7"] = day.map(daily_dev.shift(1).rolling(7, min_periods=4).mean())
    X["sdac_d1_mean"] = day.map(sdac.groupby(day).mean().shift(1))
    X["exaa_minus_sdac_d1"] = X["exaa_mean"] - X["sdac_d1_mean"]

    train = dev.notna() & (day < target) & (day >= target - pd.Timedelta(days=config.boosted_quantile_days))
    if swiss is not None:
        X["ch_gap"] = (hourly(swiss) - ex).clip(-100, 100)
        X["ch_gap_day"] = X["ch_gap"].groupby(day).transform("mean")
        if X.loc[is_target, "ch_gap"].isna().any():
            return None
        train = train & X["ch_gap"].notna()
    train = train.to_numpy()
    if train.sum() < 56 * 24:
        return None
    predicted = np.sort(
        [
            HistGradientBoostingRegressor(
                loss="quantile",
                quantile=quantile,
                max_iter=300,
                learning_rate=0.03,
                max_leaf_nodes=15,
                min_samples_leaf=100,
                random_state=0,
            )
            .fit(X[train], dev[train])
            .predict(X[is_target])
            for quantile in config.quantiles
        ],
        axis=0,
    )
    # Hourly values onto the quarter-hours, around the point forecast's quarter-hour shape.
    target_hours = hours[is_target]
    position = target_hours.get_indexer(index_utc.floor("h"))
    level = (ex[is_target].to_numpy() + predicted)[:, position]
    point_values = point["value_eur_mwh"].to_numpy(dtype=float)
    shape = point_values - pd.Series(point_values).groupby(index_utc.floor("h")).transform("mean").to_numpy()
    return level + shape


def mixed_quantiles(
    point: pd.DataFrame,
    price: pd.Series,
    exaa: pd.Series | None,
    covariates: pd.DataFrame | None,
    target_date: date,
    config: PriceForecastConfig,
    swiss: pd.Series | None = None,
) -> pd.DataFrame:
    """Quantile forecast around `point`: residual quantiles, mixed with the boosted
    quantiles (`boosted_quantile_weight`) when these can be computed."""
    quantiles = _quantiles_from_residual_proxy(point, price, exaa, config)
    boosted = (
        _boosted_quantiles(point, price, exaa, covariates, target_date, config, swiss)
        if config.boosted_quantile_weight > 0
        else None
    )
    if boosted is not None:
        # quantile_forecast stacks one block of len(point) rows per quantile, in order.
        residual = quantiles["value_eur_mwh"].to_numpy(dtype=float).reshape(len(config.quantiles), len(point))
        mixed = (1 - config.boosted_quantile_weight) * residual + config.boosted_quantile_weight * boosted
        quantiles["value_eur_mwh"] = np.sort(mixed, axis=0).ravel()
    return quantiles


def own_level_quantiles(
    point: pd.DataFrame, price: pd.Series, own_level: pd.Series, config: PriceForecastConfig
) -> pd.DataFrame:
    """Residual quantiles around `point` from SDAC - `own_level` (hourly level of the
    model without EXAA, with its forecasts of the past weeks) instead of SDAC - EXAA."""
    last = pd.DatetimeIndex(point["delivery_start_utc"])[-1]
    quarter_hours = pd.date_range(own_level.index[0], last, freq=config.frequency)
    own = pd.Series(own_level.reindex(quarter_hours.floor("h")).to_numpy(), quarter_hours)
    return _quantiles_from_residual_proxy(point, price, own, config)


def _shape_model(
    index_utc: pd.DatetimeIndex,
    price: pd.Series,
    exaa: pd.Series | None,
    target_date: date,
    config: PriceForecastConfig,
) -> np.ndarray | None:
    """Quarter-hour shape of the target day (value minus hourly mean) from gradient boosting.

    One model (absolute error) learns the SDAC shape of each quarter-hour of the last
    `shape_model_days` days from the EXAA of the day (shape, hourly level, daily mean,
    ramp and curvature of the hourly level, slope within the hour), the SDAC shape of
    the same quarter-hour one and seven days before, quarter, hour, weekday and stale
    EXAA. Returns the prediction on `index_utc` with zero mean in every hour, or None
    without EXAA for the target day or with fewer than 56 training days.
    """
    from sklearn.ensemble import HistGradientBoostingRegressor

    end = index_utc[-1] + pd.Timedelta(minutes=15)
    # 8 more days for the lags of the first training day
    grid = pd.date_range(end - pd.Timedelta(days=config.shape_model_days + 9), end, freq="15min", inclusive="left")
    hour = grid.floor("h")
    sdac = _as_utc_series(price, "price").reindex(grid)
    ex = _as_utc_series(exaa, "exaa").reindex(grid)
    local = grid.tz_convert(BERLIN_TZ)
    day = pd.Series(local.tz_localize(None).normalize(), index=grid)
    target = pd.Timestamp(target_date)
    is_target = (day == target).to_numpy()
    if ex[is_target].isna().any():
        return None

    # Only hours with all four quarter-hours have a shape (SDAC was hourly before Oct 2025).
    sdac = sdac.where(sdac.groupby(hour).transform("count") == 4)
    sdac_shape = sdac - sdac.groupby(hour).transform("mean")
    ex_hourly = ex.groupby(hour).mean()
    by_hour = ex.groupby(hour)
    X = pd.DataFrame(index=grid)
    X["quarter"] = grid.minute // 15
    X["hour"] = local.hour
    X["dow"] = local.dayofweek
    X["stale"] = day.map({d: float(exaa_is_stale(d.date())) for d in day.unique()})
    X["exaa_shape"] = ex - by_hour.transform("mean")
    X["exaa_hour"] = by_hour.transform("mean")
    X["exaa_day"] = ex.groupby(day).transform("mean")
    X["ramp"] = (ex_hourly.shift(-1) - ex_hourly.shift(1)).reindex(hour).to_numpy()
    X["curvature"] = (ex_hourly.shift(-1) - 2 * ex_hourly + ex_hourly.shift(1)).reindex(hour).to_numpy()
    X["exaa_slope"] = (by_hour.transform("last") - by_hour.transform("first")).to_numpy()
    # `grid` is a complete 15-min range, so shift(96) is the same UTC quarter-hour of the day before.
    X["sdac_shape_d1"] = sdac_shape.shift(96)
    X["sdac_shape_d7"] = sdac_shape.shift(7 * 96)

    train = (sdac_shape.notna() & (day < target) & (day >= target - pd.Timedelta(days=config.shape_model_days))).to_numpy()
    if train.sum() < 56 * 96:
        return None
    model = HistGradientBoostingRegressor(
        loss="absolute_error", max_depth=4, learning_rate=0.05, max_iter=300, min_samples_leaf=200, random_state=0
    ).fit(X[train], sdac_shape[train])
    shape = pd.Series(model.predict(X[is_target]), index=grid[is_target])
    shape = shape - shape.groupby(shape.index.floor("h")).transform("mean")
    return shape.reindex(index_utc).to_numpy()


def _easter_sunday(year: int) -> date:
    # Anonymous Gregorian algorithm (Meeus/Jones/Butcher).
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def exaa_auction_day(day: date) -> bool:
    """Whether the EXAA holds its day-ahead auction on `day`.

    The EXAA trades on working days except its own holidays. Read from the
    publication times of EXAA prices at ENTSO-E (Oct 2024 - Nov 2026): no auction
    on 1 Jan, Good Friday, Easter Monday, 1 May, Ascension, Whit Monday, 26 Oct
    and 24, 25, 26 and 31 Dec; auctions on 6 Jan, 15 Aug, 1 Nov, 8 Dec and
    Corpus Christi.
    """
    if day.weekday() >= 5:
        return False
    easter = _easter_sunday(day.year)
    holidays = {date(day.year, month, d) for month, d in ((1, 1), (5, 1), (10, 26), (12, 24), (12, 25), (12, 26), (12, 31))}
    holidays |= {easter + timedelta(days=offset) for offset in (-2, 1, 39, 50)}
    return day not in holidays


def exaa_is_stale(target_date: date) -> bool:
    """No EXAA auction on the day before: the target day's EXAA comes from an
    earlier auction, two or more days ahead (Sundays, Mondays, after holidays)."""
    return not exaa_auction_day(target_date - timedelta(days=1))


def stale_exaa_shift(
    price: pd.Series,
    exaa: pd.Series | None,
    target_date: date,
    config: PriceForecastConfig,
) -> float:
    """Level shift for a Sunday or Monday: `stale_spread_weight` times the mean
    SDAC - EXAA of the day before.

    The day before (Saturday, Sunday) got its EXAA from the same Friday auction,
    and its SDAC is known when the forecast is made, so the spread shows how far
    that auction missed. After a holiday the day before is the holiday itself,
    and its spread made the forecast worse (14 cases from May 2025 to Oct 2026),
    so other days get no shift. 0 as well when a quarter-hour of the day before
    is missing.
    """
    if target_date.weekday() not in (6, 0):
        return 0.0
    start = pd.Timestamp(target_date).tz_localize(BERLIN_TZ) - pd.DateOffset(days=1)
    day_before = pd.date_range(start, start + pd.DateOffset(days=1), freq=config.frequency, inclusive="left").tz_convert("UTC")
    spread = _as_utc_series(price, "price").reindex(day_before) - _as_utc_series(exaa, "exaa").reindex(day_before)
    if spread.isna().any():
        return 0.0
    return config.stale_spread_weight * float(spread.mean())


def swiss_gap_too_large(gap: float, target_date: date, config: PriceForecastConfig) -> bool:
    """Whether the Swiss update is skipped, from the daily mean CH - EXAA of the target
    day: on days with stale EXAA only when CH is too far above, on fresh days in both
    directions (`swiss_stale_max_gap`, `swiss_fresh_max_gap`)."""
    if exaa_is_stale(target_date):
        return gap > config.swiss_stale_max_gap
    return abs(gap) > config.swiss_fresh_max_gap


def swiss_level(
    price: pd.Series,
    exaa: pd.Series,
    swiss: pd.Series,
    covariates: pd.DataFrame | None,
    target_date: date,
    config: PriceForecastConfig,
) -> pd.Series | None:
    """Hourly SDAC level of the target day from the Swiss day-ahead price of that day.

    Gradient boosting (absolute error) learns SDAC - CH of each hour on the days of
    the last `swiss_train_days` days with the same EXAA kind as the target day
    (stale or fresh, `exaa_is_stale`), from the Swiss price (level,
    daily mean, gap to the EXAA, SDAC - CH of the day before), the EXAA of the day,
    the SDAC and SDAC - EXAA of the day before, the load forecast and the calendar.
    Returns CH + predicted SDAC - CH per UTC hour of the target day; None when the
    Swiss price or the EXAA of the target day is incomplete or fewer than 50 days
    can be trained on.
    """
    from sklearn.ensemble import HistGradientBoostingRegressor

    end = (pd.Timestamp(target_date).tz_localize(BERLIN_TZ) + pd.DateOffset(days=1)).tz_convert("UTC")
    # 2 more days for the lags of the first training day
    hours = pd.date_range(end - pd.Timedelta(days=config.swiss_train_days + 2), end, freq="h", inclusive="left")

    def hourly(series: pd.Series | None) -> pd.Series:
        clean = _as_utc_series(series, "value")
        if clean.empty:
            return pd.Series(np.nan, index=hours)
        return clean.groupby(clean.index.floor("h")).mean().reindex(hours)

    load = covariates["load_mw"] if covariates is not None and "load_mw" in covariates.columns else None
    sdac, ex, ch, load = hourly(price), hourly(exaa), hourly(swiss), hourly(load)
    local = hours.tz_convert(BERLIN_TZ)
    day = pd.Series(local.tz_localize(None).normalize(), index=hours)
    target = pd.Timestamp(target_date)
    is_target = (day == target).to_numpy()
    if ex[is_target].isna().any() or ch[is_target].isna().any():
        return None

    # `hours` is a complete hourly range, so shift(24) is the same UTC hour of the day before.
    dev = sdac - ex
    X = pd.DataFrame(index=hours)
    X["hour"] = local.hour
    X["dow"] = local.dayofweek
    X["doy_sin"] = np.sin(2 * np.pi * local.dayofyear / 365.25)
    X["doy_cos"] = np.cos(2 * np.pi * local.dayofyear / 365.25)
    X["exaa"] = ex
    X["exaa_mean"] = ex.groupby(day).transform("mean")
    X["exaa_std"] = ex.groupby(day).transform("std")
    X["exaa_rel"] = ex - X["exaa_mean"]
    X["sdac_d1_h"] = sdac.shift(24)
    X["sdac_d1_mean"] = day.map(sdac.groupby(day).mean().shift(1))
    X["sdac_d1_std"] = day.map(sdac.groupby(day).std().shift(1))
    X["dev_d1_h"] = dev.shift(24)
    X["spread_d1"] = day.map(dev.groupby(day).mean().shift(1))
    X["exaa_minus_sdac_d1"] = X["exaa_mean"] - X["sdac_d1_mean"]
    X["load"] = load
    X["load_mean"] = load.groupby(day).transform("mean")
    X["load_rel"] = load - X["load_mean"]
    X["load_d1"] = load - load.shift(24)
    X["ch"] = ch
    X["ch_mean"] = ch.groupby(day).transform("mean")
    X["ch_rel"] = ch - X["ch_mean"]
    X["ch_minus_exaa"] = ch - ex
    X["ch_minus_exaa_mean"] = X["ch_mean"] - X["exaa_mean"]
    X["sdac_ch_d1"] = day.map((sdac - ch).groupby(day).mean().shift(1))
    X["sdac_ch_d1_h"] = (sdac - ch).shift(24)

    y = sdac - ch
    same_kind = day.map({d: exaa_is_stale(d.date()) == exaa_is_stale(target_date) for d in day.unique()}).astype(bool)
    window = (day < target) & (day >= target - pd.Timedelta(days=config.swiss_train_days))
    train = (y.notna() & X["spread_d1"].notna() & same_kind & window).to_numpy()
    if train.sum() < 50 * 24:
        return None
    model = HistGradientBoostingRegressor(
        loss="absolute_error",
        max_iter=300,
        learning_rate=0.03,
        max_leaf_nodes=15,
        min_samples_leaf=50,
        random_state=0,
    ).fit(X[train], y[train])
    return pd.Series(ch[is_target].to_numpy() + model.predict(X[is_target]), index=hours[is_target])


def forecast_day_upstream(
    price: pd.Series,
    exaa: pd.Series | None,
    covariates: pd.DataFrame | None,
    target_date: date,
    config: PriceForecastConfig,
    variant: str = "exaa_only",
    extra_levels: list[pd.Series] | None = None,
    own_level: pd.Series | None = None,
) -> ForecastResult:
    """`extra_levels`: hourly levels of the further base models on the UTC hours of
    the target day (see PriceForecastConfig.extra_models), complete ones only.
    `own_level`: hourly level of the model without EXAA for the target day and the
    weeks before (`no_exaa.no_exaa_level`). It replaces LEAR's level, and its past
    errors give the quantiles; only without EXAA prices of the target day."""
    modules = load_upstream_modules()
    X, Y, _ = _build_upstream_xy(modules, price, exaa, covariates, target_date, config, variant)
    forecast_day_index = pd.DatetimeIndex([pd.Timestamp(target_date).tz_localize(BERLIN_TZ)])
    # LEAR cannot train on a day without a complete price curve (a gap in the data,
    # or a day before the price history starts); scikit-learn then fails with
    # "Input y contains NaN". Drop such days; the target day itself has no prices yet.
    usable = Y.notna().all(axis=1) | (Y.index == forecast_day_index[0])
    X, Y = X[usable], Y[usable]
    train_rows = X[(X.index >= forecast_day_index[0] - pd.Timedelta(days=config.train_days)) & (X.index < forecast_day_index[0])]
    if len(train_rows) < max(7, config.min_training_rows // 96):
        raise ValueError(
            f"Insufficient upstream LEAR training days: {len(train_rows)} < {max(7, config.min_training_rows // 96)}."
        )

    # Mean of LEAR fits over several training windows (`train_days` and the shorter
    # `short_train_days`), see PriceForecastConfig.
    windows = sorted({days for days in config.short_train_days if days < config.train_days} | {config.train_days})
    forecasts = []
    for days in windows:
        forecast_df, _, _, _, _ = modules.lear.rolling_point_forecast(
            X=X,
            Y=Y,
            forecast_days=forecast_day_index,
            train_days=days,
            lars_start_date=pd.Timestamp("2100-01-01", tz=BERLIN_TZ),
        )
        if forecast_df.empty:
            raise ValueError(f"Upstream LEAR ({days} training days) did not return forecast rows.")
        forecasts.append(forecast_df["y_pred"].to_numpy(dtype=float))

    # LEAR returns 96 values per local wall-clock MTU (4 * hour + minute // 15; the
    # upstream feature pivots average the repeated hour and interpolate the skipped
    # one) but labels them local midnight + 15 min * MTU, which is shifted by one hour
    # after a clock change. Deliver every quarter-hour from local midnight to the next
    # local midnight instead and look up its wall-clock MTU: on the 25-hour day both
    # 02:xx instances get the 02:xx value, on the 23-hour day 02:xx does not exist.
    delivery_local = pd.date_range(
        forecast_day_index[0],
        forecast_day_index[0] + pd.DateOffset(days=1),
        freq=config.frequency,
        inclusive="left",
    )
    mtu = delivery_local.hour * 4 + delivery_local.minute // 15
    # `windows` is sorted, so the last fit is the `train_days` one.
    fits = np.array(forecasts)
    fits = np.where(np.abs(fits - fits[-1]) <= config.window_guard_eur_mwh, fits, fits[-1])
    y_pred = fits.mean(axis=0)[mtu]
    y_true = forecast_df["y_true"].to_numpy(dtype=float)[mtu]
    index_utc = delivery_local.tz_convert("UTC")
    if extra_levels:
        # Hourly level: mean of LEAR's and the further models'; quarter-hour shape from LEAR.
        hour = index_utc.floor("h")
        lear_hourly = pd.Series(y_pred).groupby(hour).transform("mean").to_numpy()
        levels = [lear_hourly] + [level.reindex(hour).to_numpy(dtype=float) for level in extra_levels]
        y_pred = y_pred - lear_hourly + np.mean(levels, axis=0)
    if own_level is not None:
        hour = index_utc.floor("h")
        y_pred = y_pred - pd.Series(y_pred).groupby(hour).transform("mean").to_numpy() + own_level.reindex(hour).to_numpy()
    # Mean with the EXAA price of the target day; quarter-hours without EXAA keep LEAR.
    exaa_day = _as_utc_series(exaa, "exaa").reindex(index_utc).to_numpy(dtype=float)
    exaa_missing = np.isnan(exaa_day)
    if config.exaa_hourly:
        # EXAA hourly mean + LEAR's deviation from its own hourly mean (see PriceForecastConfig).
        hourly_mean = lambda values: pd.Series(values).groupby(index_utc.floor("h")).transform("mean").to_numpy()
        exaa_day = hourly_mean(exaa_day) + y_pred - hourly_mean(y_pred)
    stale = variant in {"exaa", "exaa_only"} and exaa_is_stale(target_date)
    weight = config.stale_exaa_weight if stale else config.exaa_weight
    y_pred = np.where(exaa_missing, y_pred, (1 - weight) * y_pred + weight * exaa_day)
    if stale:
        y_pred = y_pred + stale_exaa_shift(price, exaa, target_date, config)
    if config.shape_model_weight > 0:
        shape = _shape_model(index_utc, price, exaa, target_date, config)
        if shape is not None:
            # Hourly level unchanged, quarter-hour shape partly from the shape model.
            hourly = pd.Series(y_pred).groupby(index_utc.floor("h")).transform("mean").to_numpy()
            y_pred = hourly + (1 - config.shape_model_weight) * (y_pred - hourly) + config.shape_model_weight * shape
    point = pd.DataFrame(
        {
            "delivery_start_utc": index_utc,
            "delivery_end_utc": list(index_utc[1:]) + [index_utc[-1] + pd.Timedelta(config.frequency)],
            "value_eur_mwh": y_pred,
        }
    )
    actual = pd.Series(y_true, index=index_utc)
    predicted = pd.Series(y_pred, index=index_utc)
    metrics = _metrics(actual, predicted)
    if own_level is None:
        quantiles = mixed_quantiles(point, price, exaa, covariates, target_date, config)
    else:
        quantiles = own_level_quantiles(point, price, own_level, config)
    return ForecastResult(
        point_forecast=point,
        quantile_forecast=quantiles,
        metrics=metrics,
        feature_columns=tuple(str(column) for column in X.columns),
        train_start_utc=train_rows.index.min().tz_convert("UTC"),
        train_end_utc=train_rows.index.max().tz_convert("UTC"),
    )


def backtest_forecast_upstream(
    price: pd.Series,
    exaa: pd.Series | None,
    covariates: pd.DataFrame | None,
    target_dates: list[date],
    config: PriceForecastConfig,
    variant: str = "exaa_only",
) -> tuple[pd.DataFrame, pd.DataFrame]:
    return backtest_forecast(
        price,
        exaa,
        covariates,
        target_dates,
        config,
        forecast_fn=partial(forecast_day_upstream, variant=variant),
    )
