# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import pickle
import unittest
from dataclasses import replace
from datetime import date
from unittest.mock import patch

import numpy as np
import pandas as pd
from oeds_price_forecast import no_exaa
from oeds_price_forecast.model import PriceForecastConfig, generate_self_test_series
from oeds_price_forecast.upstream import forecast_day_upstream
from scripts.run_price_forecast import compute_no_exaa_level

# Short windows, the real ones need more than two years of data.
SHORT = {"TRAIN_DAYS": 60, "PAST_DAYS": 14, "RENEWABLES_TRAIN_DAYS": 130, "INPUT_DAYS": 110}


def synthetic_inputs(target: date) -> no_exaa.NoExaaInputs:
    """Price = 20 + 2 EUR/MWh per GW of residual load; wind follows the weather."""
    rng = np.random.default_rng(0)
    start = pd.Timestamp(target).tz_localize("Europe/Berlin").tz_convert("UTC")
    hours = pd.date_range(start - pd.Timedelta(days=200), start + pd.Timedelta(days=1), freq="h", inclusive="left")
    slow = pd.Series(rng.normal(size=len(hours))).rolling(24, min_periods=1).mean().to_numpy() * 5
    speed = pd.Series(8 + slow, hours).clip(1, 20)
    light = pd.Series(np.clip(np.sin((hours.hour - 5) / 14 * np.pi), 0, None) * 400, hours)
    load = pd.Series(50_000 + 8_000 * np.sin((hours.hour - 6) / 24 * 2 * np.pi), hours)
    wind, solar = speed * 1_500, light * 40
    zones = no_exaa.WEATHER_REGION
    price = 20 + 2 * (load - wind - solar) / 1000
    known = hours < start

    runs = {}
    for run in pd.date_range((start - pd.Timedelta(days=198)).ceil("D"), start.floor("D"), freq="D"):
        valid = pd.date_range(run, run + pd.Timedelta(hours=72), freq="3h")
        run_weather = {}
        for region in set(zones.values()):
            run_weather[f"wind_{region}"] = speed.reindex(valid)
            run_weather[f"radiation_{region}"] = light.reindex(valid)
            run_weather[f"temperature_{region}"] = pd.Series(10.0, valid)
        runs[run] = pd.DataFrame(run_weather)
    days = pd.date_range(pd.Timestamp(target) - pd.Timedelta(days=200), pd.Timestamp(target))
    return no_exaa.NoExaaInputs(
        prices=pd.DataFrame({zone: price[known] for zone in no_exaa.PRICE_ZONES}),
        load=pd.DataFrame({zone: load for zone in zones}),
        renewables=pd.DataFrame({(z, k): v[known] for z in zones for k, v in (("wind", wind), ("solar", solar))}),
        weather=pd.concat(runs, names=["run_time", "valid_time"]),
        gas=pd.Series(30.0, days),
        co2=pd.Series(80.0, days),
    )


class NoExaaTest(unittest.TestCase):
    def test_merit_order_returns_the_price_at_a_similar_residual_load(self) -> None:
        days = pd.date_range("2026-01-01", periods=40)
        load = pd.DataFrame(np.random.default_rng(1).uniform(20_000, 60_000, (40, 24)), days, range(24))
        estimate = no_exaa.merit_order(load / 1000, load, load, days=35, halflife=10.0, bandwidth_mw=1000.0)
        self.assertTrue(estimate.iloc[:35].isna().all().all())
        self.assertLess((estimate - load / 1000).iloc[35:].abs().mean().mean(), 2.0)

    def test_level_on_a_clock_change_day_follows_the_weather(self) -> None:
        target = date(2026, 10, 25)
        inputs = synthetic_inputs(target)
        with patch.multiple(no_exaa, **SHORT):
            level = no_exaa.no_exaa_level(inputs, target)
            # Without the weather run of the day before there is no forecast.
            last_run = inputs.weather.index.get_level_values(0).max()
            with self.assertRaisesRegex(ValueError, "incomplete: wind, solar"):
                no_exaa.no_exaa_level(replace(inputs, weather=inputs.weather.drop(last_run)), target)

        day = level[level.index >= pd.Timestamp(target).tz_localize("Europe/Berlin")]
        self.assertEqual(len(day), 25)
        self.assertFalse(level.isna().any())
        speed = inputs.weather.loc[last_run, "wind_DE"].reindex(day.index).interpolate()
        light = inputs.weather.loc[last_run, "radiation_DE"].reindex(day.index).interpolate()
        truth = 20 + 2 * (inputs.load["DE_LU"].reindex(day.index) - speed * 1_500 - light * 40) / 1000
        self.assertLess((day - truth).abs().mean(), 6.0)

    def test_prepared_fit_follows_the_swiss_price(self) -> None:
        # DE-LU is always 10 EUR/MWh below CH, with a random daily level that no other input shows.
        target = date(2026, 5, 19)
        inputs = synthetic_inputs(target)
        start = pd.Timestamp(target).tz_localize("Europe/Berlin").tz_convert("UTC")
        hours = pd.date_range(inputs.prices.index[0], start + pd.Timedelta(days=1), freq="h", inclusive="left")
        day = hours.tz_convert("Europe/Berlin").normalize()
        level = pd.Series(np.random.default_rng(2).normal(0, 30, day.nunique()), day.unique())
        level.iloc[-1] = 40.0
        load = inputs.load["DE_LU"].reindex(hours)
        price = load / 1000 + level.reindex(day).to_numpy()
        prices = pd.DataFrame({zone: price[hours < start] for zone in no_exaa.PRICE_ZONES}).assign(CH=price[hours < start] + 10)
        with patch.multiple(no_exaa, **SHORT):
            without = no_exaa.no_exaa_level(replace(inputs, prices=prices), target)
            prepared = no_exaa.prepare_swiss_level(replace(inputs, prices=prices), target)
        prepared = pickle.loads(pickle.dumps(prepared))
        swiss = price[hours >= start] + 10
        with_swiss = no_exaa.swiss_no_exaa_level(prepared, swiss)

        self.assertTrue(with_swiss.index.equals(without.index))
        error = lambda forecast: (forecast - price).reindex(swiss.index).abs().mean()
        self.assertLess(error(with_swiss), 0.5 * error(without))
        with self.assertRaisesRegex(ValueError, "Swiss price of the target day is incomplete"):
            no_exaa.swiss_no_exaa_level(prepared, swiss.iloc[:12])

    def test_own_level_replaces_lear_and_gives_the_quantiles(self) -> None:
        target = date(2026, 5, 19)
        price, exaa, covariates = generate_self_test_series(days=35, end_date=target)
        start = pd.Timestamp(target).tz_localize("Europe/Berlin").tz_convert("UTC")
        price, exaa = price[price.index < start], exaa[exaa.index < start]
        hours = pd.date_range(start - pd.Timedelta(days=14), start + pd.Timedelta(days=1), freq="h", inclusive="left")
        past = price.groupby(price.index.floor("h")).mean().reindex(hours)
        # Past forecasts 10 EUR/MWh too low; a flat 77 on the target day.
        own = (past - 10).fillna(77.0)
        config = PriceForecastConfig(train_days=14, quantile_exaa_std_power=0.0)
        result = forecast_day_upstream(price, exaa, covariates, target, config, variant="base", own_level=own)

        point = result.point_forecast.set_index("delivery_start_utc")["value_eur_mwh"]
        np.testing.assert_allclose(point.groupby(point.index.floor("h")).mean(), 77.0)
        median = result.quantile_forecast.query("quantile == 0.5").set_index("delivery_start_utc")["value_eur_mwh"]
        self.assertAlmostEqual((median - point).mean(), 10.0, delta=2.0)

    def test_a_failure_leaves_lear_without_exaa(self) -> None:
        price, _, covariates = generate_self_test_series(days=35, end_date=date(2026, 5, 19))
        with patch("scripts.run_price_forecast.load_no_exaa_inputs", side_effect=RuntimeError("no table")):
            level, status = compute_no_exaa_level(None, "DE_LU", date(2026, 5, 19), price, covariates)
        self.assertIsNone(level)
        self.assertEqual(status, "left out: RuntimeError: no table")


if __name__ == "__main__":
    unittest.main()
