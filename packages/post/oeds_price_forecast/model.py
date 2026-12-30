# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Shared helpers of the day-ahead price forecast: configuration, input
cleaning, metrics, quantiles, backtests and the synthetic self-test series.

The forecast model itself is the upstream LEAR implementation, see
`oeds_price_forecast.upstream`.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

BERLIN_TZ = ZoneInfo("Europe/Berlin")
UTC_TZ = ZoneInfo("UTC")
MODEL_VERSION = "0.14.0"


@dataclass(frozen=True)
class PriceForecastConfig:
    market_area: str = "DE_LU"
    # A year of training days and an equal-weight mean of LEAR and the EXAA price of
    # the target day: in a backtest from 1 Oct to 10 Nov 2026 this lowered the
    # daily RMSE from 18.4 (56 days, LEAR only) to 17.0 EUR/MWh and the WIS from
    # 9.0 to 8.2 (364 days alone: 17.4 and 8.4; 56 days with EXAA: 17.2 and 8.3).
    train_days: int = 364
    # LEAR is also fitted on these shorter windows (those below `train_days`), and the
    # forecast takes the mean of all fits. The short fits occasionally explode in single
    # quarter-hours (56 days: up to 113 775 EUR/MWh on 3 Mar 2025), so a quarter-hour of
    # a short fit more than `window_guard_eur_mwh` away from the `train_days` fit takes
    # the `train_days` value. Backtest every second day from 1 Oct 2025 to 25 Nov 2026
    # (211 days, with the EXAA weights below): daily RMSE 14.67 -> 14.41 EUR/MWh, better
    # on 65 % of the days, Diebold-Mariano p < 0.001; the same for guards of 50 to 200.
    # Without the guard: 16.49.
    short_train_days: tuple[int, ...] = (56, 112, 182)
    window_guard_eur_mwh: float = 100.0
    # The EXAA enters the mean with its hourly means only; within the hour the
    # quarter-hours follow LEAR (the EXAA's quarter-hour profile misses more often
    # than LEAR's). Backtest every second day from 1 Oct 2025 to 25 Nov 2026 (211
    # days, with the window ensemble and the EXAA weights at 0.5/0.2): daily RMSE
    # 14.41 -> 14.27 EUR/MWh, better on 57 % of the days, p = 0.02; worst day +3.7.
    exaa_hourly: bool = True
    # Further base models (`extra_models.py`): before the EXAA enters, the hourly level
    # is the mean of LEAR's hourly level and those of these models; the quarter-hour
    # shape stays LEAR's. "chakra": ChakraTS-OS-10M with load, calendar and EXAA as
    # known covariates; "mlp_boa": BOA of ten networks with a linear skip connection
    # (El Mahtout and Ziel 2026), trained online every day. Backtest on every second
    # day from Dec 2023 to Nov 2026 (546 days, hourly means, live EXAA weights): daily
    # RMSE of the hourly level 11.38 -> 11.15 EUR/MWh (p < 0.001), on days with stale
    # EXAA 15.61 -> 15.04 (p < 0.001, better on 68 % of them), gains in every year;
    # each model alone is about as good as LEAR (12.22, 11.67 vs 12.17). The EXAA
    # weights stay optimal with the new level (fresh 0.55-0.7, stale 0.15-0.2). A model
    # that fails, lacks the EXAA of the target day or is not done within
    # `extra_models_budget_s` seconds (all of them together) is left out of the mean.
    extra_models: tuple[str, ...] = ("chakra", "mlp_boa")
    extra_models_budget_s: float = 300.0
    # With `exaa_hourly` this is the EXAA weight of the hourly level only. 0.7 instead
    # of 0.5: since Oct 2025 (211 days, quarter-hours) 14.27 -> 14.22 EUR/MWh, p = 0.16;
    # every second day Dec 2023 - Nov 2026 (546 days, hourly means) 11.55 -> 11.46,
    # p < 0.001, better in every year and on 57 % of the days with fresh EXAA.
    # Without `exaa_hourly` (EXAA quarter-hours in the mean) 0.5 was best.
    exaa_weight: float = 0.7
    # Days after a day without EXAA auction (Sundays, Mondays, days after EXAA
    # holidays, see `upstream.exaa_auction_day`) get their EXAA from an earlier
    # auction, two or more days ahead. On these days the forecast takes
    # `stale_exaa_weight` instead of `exaa_weight`; Sundays and Mondays are also
    # shifted by `stale_spread_weight` times the mean SDAC - EXAA of the day before
    # (Saturday, Sunday), whose EXAA came from the same auction and whose SDAC is
    # known. Backtest, daily RMSE in EUR/MWh: Sundays 17.67 -> 15.53 and Mondays
    # 24.42 -> 21.31 (all weekends from March 2025 to November 2026, 90 each),
    # days after holidays 22.70 -> 20.43 (14 days, weight only).
    stale_exaa_weight: float = 0.2
    stale_spread_weight: float = 0.5
    # Days of SDAC - EXAA differences behind the quantile offsets.
    residual_days: int = 56
    # The offsets are multiplied by (EXAA std of the target day / median daily EXAA std
    # of those days) ** power: SDAC - EXAA grows with the intraday spread of the EXAA,
    # which is known at forecast time. Backtest every second day from 1 Oct 2025 to
    # 25 Nov 2026 (211 days), mean pinball loss of the 5 Arena quantiles 3.418 -> 3.362,
    # better on 64 % of the days, Diebold-Mariano p < 0.001 (power 1: 3.377). On
    # 3 Dec 2026 (EXAA std 5 times the usual) the factor would have been 2.3. 0 turns
    # the scaling off.
    quantile_exaa_std_power: float = 0.5
    # The quantiles are the mean of these residual quantiles and quantiles from gradient
    # boosting on SDAC - EXAA (`upstream._boosted_quantiles`), with this weight on the
    # boosted ones; 0 turns them off. Backtest with monthly refits (EXAA level as in
    # 0.7.0), mean pinball loss of the 5 Arena quantiles: every second day from 1 Oct
    # 2025 to 25 Nov 2026 (211 days, quarter-hours) 3.288 -> 3.153, better on 79 % of
    # the days, p < 0.001; Sep 2024 - Nov 2026 (408 days, hourly means) 2.850 -> 2.692.
    # The boosted quantiles alone are too narrow (95 % band hit 90 % of the hours).
    # Weather and intraday prices as further inputs changed nothing; 730 instead of
    # 364 training days 3.138.
    boosted_quantile_weight: float = 0.5
    boosted_quantile_days: int = 364
    # The quarter-hour shape within each hour (value minus hourly mean) is
    # (1 - shape_model_weight) * LEAR's shape + shape_model_weight * the shape from
    # gradient boosting on the SDAC shape of the last `shape_model_days` days
    # (`upstream._shape_model`; inputs EXAA shape, level, ramp and curvature, SDAC shape
    # of the day before and a week before, calendar). The hourly level is unchanged.
    # Backtest with monthly refits on every second day from Jan to Nov 2026 (165 days,
    # training on 15-min SDAC since Oct 2025): RMSE of the shape 8.20 -> 7.97 EUR/MWh,
    # better on 77 % of the days, Diebold-Mariano p = 0.05; days with stale EXAA 9.13 ->
    # 8.63; total RMSE on days with fresh EXAA 14.88 -> 14.82. Weight 0.3: shape 7.93,
    # 0.5: 8.02. Weather as further input changed nothing. 0 turns it off.
    shape_model_weight: float = 0.2
    shape_model_days: int = 364
    # The Swiss day-ahead price of the target day: the Swiss auction (11:00 CET) runs
    # on every day, and ENTSO-E publishes its result shortly before 11:00 UTC, after
    # the regular run (`--swiss-update`). Gradient boosting learns SDAC - CH of each
    # hour on the days of the last `swiss_train_days` days that are of the same kind
    # as the target day (stale or fresh EXAA; `upstream.swiss_level`); the hourly
    # level moves `swiss_weight` of the way to CH + that prediction, the quarter-hour
    # shape stays. The quantiles are recomputed with CH - EXAA of the hour and of the
    # day as further inputs of the boosted quantiles and then moved along. Backtest
    # of the quantiles on every second day from January to November 2026 (165 days,
    # Swiss update applied as live on 133), mean pinball loss of the 5 Arena
    # quantiles 3.094 -> 3.029, better on 62 % of the days, p = 0.001; 95 % band
    # coverage 0.952 -> 0.953.
    # Stale days (Sundays, Mondays, days after EXAA holidays): backtest on all Sundays
    # and Mondays from March 2025 to November 2026 (180 days, monthly refits), daily
    # RMSE of the hourly level 16.62 -> 15.37 EUR/MWh, better on 68 % of the days,
    # p < 0.001; quarter-hours since October 2025 19.18 -> 18.17. Weight 0.7: 15.31,
    # but the worst day +28 instead of +14; 364 training days: 15.61. Weather (ECMWF
    # IFS) as further input: 15.17.
    # Not when the daily mean of CH is more than `swiss_stale_max_gap` EUR/MWh above
    # the EXAA. Backtest on 563 stale days from December 2021 to November 2026
    # (MLP-BOA as base): the update changes the daily RMSE by -1.37 with a gap of at
    # most 30, by +0.1 with CH 30 to 100 above and by +4.5 with CH more than 100 above
    # (27 days). With the limit -0.11 per stale day (158 days until August 2026, base
    # models as live, p 0.04). No limit downwards: such days are rare, and on 7 Dec
    # 2026 (CH 84 below EXAA) the update took the RMSE from 93 to 58.
    # Fresh days: only when the daily means of CH and EXAA are at most
    # `swiss_fresh_max_gap` EUR/MWh apart. On days with a large gap Switzerland is
    # decoupled (24 Oct 2026: SDAC 30, EXAA 26, CH 227) and the model extrapolates.
    # Backtest on 220 fresh days from March 2025 to November 2026: hourly level 9.60
    # -> 9.40 (p < 0.001, worst day +3.3), quarter-hours since October 2025 (147
    # days) 12.78 -> 12.63 (p 0.009); better in every half-year; the update runs on
    # 79 % of the days. Without the guard 9.60 -> 9.60 with single days up to +25;
    # gap 20 about as good as 30.
    swiss_weight: float = 0.5
    swiss_train_days: int = 728
    swiss_fresh_max_gap: float = 30.0
    swiss_stale_max_gap: float = 30.0
    # The model without EXAA, fitted with the Swiss price of the target day
    # (`no_exaa.swiss_no_exaa_level`), then takes this share of the hourly level on
    # days with stale EXAA, whatever the gap between CH and EXAA. Backtest on 177
    # Sundays and Mondays from March 2025 to November 2026: daily RMSE of the hourly
    # level 15.04 -> 14.45 EUR/MWh; 0.2: 14.53, 0.4: 14.47; only when the gap is small
    # enough for the Swiss update 14.67. Not on days with fresh EXAA. Without EXAA
    # prices of the target day that model gives the whole level.
    no_exaa_stale_weight: float = 0.3
    frequency: str = "15min"
    # 0.025 and 0.975 are needed for the Energy Arena quantile challenge.
    quantiles: tuple[float, ...] = (0.025, 0.1, 0.25, 0.5, 0.75, 0.9, 0.975)
    min_training_rows: int = 7 * 96


@dataclass(frozen=True)
class ForecastResult:
    point_forecast: pd.DataFrame
    quantile_forecast: pd.DataFrame
    metrics: pd.DataFrame
    feature_columns: tuple[str, ...]
    train_start_utc: pd.Timestamp
    train_end_utc: pd.Timestamp


def _as_utc_series(series: pd.Series | None, name: str) -> pd.Series:
    if series is None or series.empty:
        return pd.Series(dtype=float, name=name)

    clean = pd.to_numeric(series, errors="coerce").dropna().sort_index()
    index = pd.DatetimeIndex(clean.index)
    if index.tz is None:
        index = index.tz_localize(UTC_TZ)
    else:
        index = index.tz_convert(UTC_TZ)
    clean.index = index
    clean = clean[~clean.index.duplicated(keep="last")]
    clean.name = name
    return clean.astype(float)


def _regularize_covariates(covariates: pd.DataFrame | None, index: pd.DatetimeIndex) -> pd.DataFrame:
    if covariates is None or covariates.empty:
        return pd.DataFrame(index=index)

    frame = covariates.copy()
    frame.index = pd.DatetimeIndex(frame.index)
    if frame.index.tz is None:
        frame.index = frame.index.tz_localize(UTC_TZ)
    else:
        frame.index = frame.index.tz_convert(UTC_TZ)
    frame = frame.sort_index()
    frame = frame[~frame.index.duplicated(keep="last")]
    frame = frame.apply(pd.to_numeric, errors="coerce")
    return frame.reindex(index.union(frame.index)).sort_index().ffill(limit=3).reindex(index)


def _metrics(actual: pd.Series, predicted: pd.Series) -> pd.DataFrame:
    aligned = pd.concat([actual.rename("actual"), predicted.rename("predicted")], axis=1).dropna()
    if aligned.empty:
        return pd.DataFrame(columns=["metric", "value"])

    error = aligned["predicted"] - aligned["actual"]
    values = {
        "mae_eur_mwh": float(error.abs().mean()),
        "rmse_eur_mwh": float(np.sqrt((error**2).mean())),
        "bias_eur_mwh": float(error.mean()),
        "rows": float(len(aligned)),
    }
    return pd.DataFrame([{"metric": metric, "value": value} for metric, value in values.items()])


def quantile_forecast(point: pd.DataFrame, offsets: pd.Series, quantiles: tuple[float, ...]) -> pd.DataFrame:
    """Quantile rows: the point forecast shifted by each quantile's offset, one block per quantile."""
    blocks = [
        point.assign(quantile=float(quantile), value_eur_mwh=point["value_eur_mwh"] + float(offsets.loc[quantile]))
        for quantile in quantiles
    ]
    return pd.concat(blocks, ignore_index=True)[["delivery_start_utc", "delivery_end_utc", "quantile", "value_eur_mwh"]]


def backtest_forecast(
    price: pd.Series,
    exaa: pd.Series | None,
    covariates: pd.DataFrame | None,
    target_dates: list[date],
    config: PriceForecastConfig,
    forecast_fn: Callable[..., ForecastResult],
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Forecast each target date with `forecast_fn` and score it against the raw actual prices."""
    forecast_frames = []
    metric_frames = []

    for target_date in target_dates:
        result = forecast_fn(price, exaa, covariates, target_date, config)
        delivery_index = pd.DatetimeIndex(result.point_forecast["delivery_start_utc"])
        actual = _as_utc_series(price, "actual").reindex(delivery_index)
        forecast = result.point_forecast.copy()
        forecast["target_date"] = target_date
        forecast["actual_eur_mwh"] = actual.to_numpy(dtype=float)
        forecast_frames.append(forecast)

        metrics = _metrics(
            pd.Series(forecast["actual_eur_mwh"].to_numpy(dtype=float), index=forecast["delivery_start_utc"]),
            pd.Series(forecast["value_eur_mwh"].to_numpy(dtype=float), index=forecast["delivery_start_utc"]),
        )
        metrics["target_date"] = target_date
        metric_frames.append(metrics)

    forecasts = pd.concat(forecast_frames, ignore_index=True) if forecast_frames else pd.DataFrame()
    metrics = pd.concat(metric_frames, ignore_index=True) if metric_frames else pd.DataFrame()
    if not metrics.empty:
        aggregate = metrics.groupby("metric", as_index=False)["value"].mean()
        aggregate["target_date"] = None
        metrics = pd.concat([metrics, aggregate], ignore_index=True)
    return forecasts, metrics


def generate_self_test_series(days: int = 120, end_date: date | None = None) -> tuple[pd.Series, pd.Series, pd.DataFrame]:
    end_date = end_date or pd.Timestamp.now(tz=BERLIN_TZ).date()
    start_local = pd.Timestamp(end_date).tz_localize(BERLIN_TZ) - pd.Timedelta(days=days)
    end_local = pd.Timestamp(end_date).tz_localize(BERLIN_TZ) + pd.Timedelta(days=1)
    index = pd.date_range(start_local, end_local, freq="15min", inclusive="left").tz_convert(UTC_TZ)

    local = index.tz_convert(BERLIN_TZ)
    hour = local.hour + local.minute / 60.0
    dow = local.dayofweek
    rng = np.random.default_rng(42)

    daily_shape = 30.0 + 22.0 * np.sin(2 * np.pi * (hour - 7) / 24.0)
    evening_peak = 18.0 * np.exp(-((hour - 19.0) ** 2) / 10.0)
    weekend_discount = np.where(dow >= 5, -8.0, 0.0)
    solar_index = np.clip(np.sin(np.pi * (hour - 5.5) / 14.0), 0, None)
    wind_index = 0.45 + 0.25 * np.sin(2 * np.pi * np.arange(len(index)) / (96 * 4))
    temperature = 10.0 + 8.0 * np.sin(2 * np.pi * np.arange(len(index)) / (96 * 365) - 1.0)
    noise = rng.normal(0.0, 4.0, len(index))

    price = daily_shape + evening_peak + weekend_discount - 18.0 * solar_index - 10.0 * wind_index + noise
    exaa = price + rng.normal(0.0, 5.5, len(index)) + 1.5
    load = 52000 + 8000 * np.sin(2 * np.pi * (hour - 8) / 24.0) - np.where(dow >= 5, 5000, 0)

    covariates = pd.DataFrame(
        {
            "load_mw": load,
            "wind_generation_index": wind_index,
            "solar_generation_index": solar_index,
            "temperature_2m_c": temperature,
            "shortwave_radiation_wm2": 900 * solar_index,
        },
        index=index,
    )
    return (
        pd.Series(price, index=index, name="price_eur_mwh"),
        pd.Series(exaa, index=index, name="exaa_price_eur_mwh"),
        covariates,
    )
