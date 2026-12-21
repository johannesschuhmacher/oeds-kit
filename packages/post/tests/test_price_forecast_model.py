# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import unittest

import numpy as np
import pandas as pd
from oeds_price_forecast.model import PriceForecastConfig, generate_self_test_series
from oeds_price_forecast.upstream import (
    _boosted_quantiles,
    _shape_model,
    backtest_forecast_upstream,
    exaa_auction_day,
    exaa_is_stale,
    forecast_day_upstream,
    stale_exaa_shift,
    swiss_gap_too_large,
    swiss_level,
)
from scripts.run_price_forecast import (
    _combine_covariates,
    _combine_training_fallback_series,
    _has_full_day,
)


# The upstream LEAR fit takes several seconds per forecast day, so the tests use
# short training windows and few target days.
class PriceForecastModelTest(unittest.TestCase):
    def test_forecast_day_returns_point_and_quantile_rows(self) -> None:
        target_date = pd.Timestamp("2026-05-18").date()
        price, exaa, covariates = generate_self_test_series(days=35, end_date=target_date)
        config = PriceForecastConfig(train_days=14)

        result = forecast_day_upstream(price, exaa, covariates, target_date, config)

        self.assertEqual(len(result.point_forecast), 96)
        self.assertEqual(str(result.point_forecast["delivery_start_utc"].iloc[0]), "2026-05-17 22:00:00+00:00")
        self.assertEqual(len(result.quantile_forecast), 96 * len(config.quantiles))
        self.assertIn("mae_eur_mwh", set(result.metrics["metric"]))
        self.assertIn("exaa_d0_mtu_00", result.feature_columns)
        self.assertIn("load_d0_mtu_00", result.feature_columns)

    def test_quantile_offsets_scale_with_target_day_exaa_spread(self) -> None:
        target_date = pd.Timestamp("2026-05-19").date()
        price, exaa, covariates = generate_self_test_series(days=35, end_date=target_date)
        day_start = pd.Timestamp(target_date).tz_localize("Europe/Berlin").tz_convert("UTC")
        price = price[price.index < day_start]
        config = PriceForecastConfig(train_days=14, quantile_exaa_std_power=0.5, boosted_quantile_weight=0.0)

        def offsets(exaa_series):
            result = forecast_day_upstream(price, exaa_series, covariates, target_date, config)
            q = result.quantile_forecast.pivot(index="delivery_start_utc", columns="quantile", values="value_eur_mwh")
            return q.sub(result.point_forecast.set_index("delivery_start_utc")["value_eur_mwh"], axis=0).iloc[0]

        # Four times the EXAA spread on the target day, past days unchanged: offsets x 2.
        day = exaa.index >= day_start
        wide = exaa.copy()
        wide[day] = exaa[day].mean() + 4 * (exaa[day] - exaa[day].mean())
        np.testing.assert_allclose(offsets(wide), 2 * offsets(exaa))

    def test_quantiles_mix_residual_and_boosted_quantiles(self) -> None:
        target_date = pd.Timestamp("2026-05-19").date()
        price, exaa, covariates = generate_self_test_series(days=80, end_date=target_date)
        day_start = pd.Timestamp(target_date).tz_localize("Europe/Berlin").tz_convert("UTC")
        price = price[price.index < day_start]
        config = PriceForecastConfig(train_days=14)

        def quantiles(weight):
            config_weight = PriceForecastConfig(train_days=14, boosted_quantile_weight=weight)
            result = forecast_day_upstream(price, exaa, covariates, target_date, config_weight)
            return result.point_forecast, result.quantile_forecast["value_eur_mwh"].to_numpy().reshape(len(config.quantiles), -1)

        point, residual = quantiles(0.0)
        _, mixed = quantiles(0.5)
        boosted = _boosted_quantiles(point, price, exaa, covariates, target_date, config)
        self.assertEqual(boosted.shape, (len(config.quantiles), 96))
        np.testing.assert_allclose(mixed, np.sort(0.5 * residual + 0.5 * boosted, axis=0))
        self.assertTrue((np.diff(mixed, axis=0) >= 0).all())
        # With the Swiss price as further input (late run); None without it for the target day.
        swiss = exaa + 5.0 * np.sin(np.arange(len(exaa)))
        with_swiss = _boosted_quantiles(point, price, exaa, covariates, target_date, config, swiss)
        self.assertEqual(with_swiss.shape, boosted.shape)
        early = swiss[swiss.index < day_start]
        self.assertIsNone(_boosted_quantiles(point, price, exaa, covariates, target_date, config, early))
        # Too little history: residual quantiles only.
        short = price[price.index >= day_start - pd.Timedelta(days=40)]
        self.assertIsNone(_boosted_quantiles(point, short, exaa, covariates, target_date, config))

    def test_shape_model_changes_only_the_shape_within_the_hour(self) -> None:
        target_date = pd.Timestamp("2026-05-19").date()
        price, exaa, covariates = generate_self_test_series(days=80, end_date=target_date)
        day_start = pd.Timestamp(target_date).tz_localize("Europe/Berlin").tz_convert("UTC")
        price = price[price.index < day_start]

        def point(weight):
            config = PriceForecastConfig(train_days=14, boosted_quantile_weight=0.0, shape_model_weight=weight)
            return forecast_day_upstream(price, exaa, covariates, target_date, config).point_forecast

        off, on = point(0.0), point(0.2)
        hour = pd.DatetimeIndex(off["delivery_start_utc"]).floor("h")
        values = lambda frame: frame["value_eur_mwh"].reset_index(drop=True)
        np.testing.assert_allclose(values(on).groupby(hour).mean(), values(off).groupby(hour).mean())
        config = PriceForecastConfig(train_days=14)
        shape = _shape_model(pd.DatetimeIndex(off["delivery_start_utc"]), price, exaa, target_date, config)
        self.assertEqual(shape.shape, (96,))
        np.testing.assert_allclose(pd.Series(shape).groupby(hour).mean(), 0.0, atol=1e-9)
        shape_off = values(off) - values(off).groupby(hour).transform("mean")
        np.testing.assert_allclose(values(on) - values(on).groupby(hour).transform("mean"), 0.8 * shape_off + 0.2 * shape)
        # Too little history: no shape model.
        short = price[price.index >= day_start - pd.Timedelta(days=40)]
        self.assertIsNone(_shape_model(pd.DatetimeIndex(off["delivery_start_utc"]), short, exaa, target_date, config))

    def test_point_forecast_is_mean_of_lear_and_exaa(self) -> None:
        # Tuesday: exaa_weight. Monday (EXAA from Friday): stale_exaa_weight plus the shift.
        for day, weight in (("2026-05-19", 0.7), ("2026-05-18", 0.2)):
            with self.subTest(day=day):
                target_date = pd.Timestamp(day).date()
                price, exaa, covariates = generate_self_test_series(days=35, end_date=target_date)
                config = PriceForecastConfig(train_days=14)
                lear_only = PriceForecastConfig(train_days=14, exaa_weight=0.0, stale_exaa_weight=0.0, stale_spread_weight=0.0)

                lear = forecast_day_upstream(price, exaa, covariates, target_date, lear_only).point_forecast
                mixed = forecast_day_upstream(price, exaa, covariates, target_date, config).point_forecast

                index = pd.DatetimeIndex(mixed["delivery_start_utc"])
                exaa_day = exaa.reindex(index)
                lear = lear.set_index(index)["value_eur_mwh"]
                # The EXAA enters with its hourly mean, within the hour LEAR's shape.
                hourly = lambda s: s.groupby(s.index.floor("h")).transform("mean")
                exaa_used = hourly(exaa_day) + lear - hourly(lear)
                shift = stale_exaa_shift(price, exaa, target_date, config)
                np.testing.assert_allclose(
                    mixed["value_eur_mwh"], (1 - weight) * lear + weight * exaa_used + shift
                )
                quarter_hourly = forecast_day_upstream(
                    price, exaa, covariates, target_date, PriceForecastConfig(train_days=14, exaa_hourly=False)
                ).point_forecast
                np.testing.assert_allclose(
                    quarter_hourly["value_eur_mwh"], (1 - weight) * lear + weight * exaa_day + shift
                )

    def test_extra_levels_enter_the_hourly_level_only(self) -> None:
        target_date = pd.Timestamp("2026-05-19").date()
        price, exaa, covariates = generate_self_test_series(days=35, end_date=target_date)
        config = PriceForecastConfig(
            train_days=14, exaa_weight=0.0, boosted_quantile_weight=0.0, shape_model_weight=0.0
        )
        lear = forecast_day_upstream(price, exaa, covariates, target_date, config).point_forecast
        hours = pd.DatetimeIndex(lear["delivery_start_utc"]).floor("h").unique()
        extra = pd.Series(100.0, index=hours)

        mixed = forecast_day_upstream(price, exaa, covariates, target_date, config, extra_levels=[extra]).point_forecast

        values = lear["value_eur_mwh"].to_numpy()
        hourly = pd.Series(values).groupby(pd.DatetimeIndex(lear["delivery_start_utc"]).floor("h")).transform("mean")
        np.testing.assert_allclose(mixed["value_eur_mwh"], values - hourly + (hourly + 100.0) / 2)

    def test_lear_is_mean_over_training_windows(self) -> None:
        target_date = pd.Timestamp("2026-05-19").date()
        price, exaa, covariates = generate_self_test_series(days=42, end_date=target_date)
        lear = dict(exaa_weight=0.0, stale_exaa_weight=0.0, stale_spread_weight=0.0)

        def point(**kwargs):
            config = PriceForecastConfig(**lear, **kwargs)
            return forecast_day_upstream(price, exaa, covariates, target_date, config).point_forecast["value_eur_mwh"]

        np.testing.assert_allclose(
            point(train_days=21, short_train_days=(14,)),
            (point(train_days=21, short_train_days=()) + point(train_days=14, short_train_days=())) / 2,
        )
        # A guard of 0 replaces every quarter-hour of the short fit by the long one.
        np.testing.assert_allclose(
            point(train_days=21, short_train_days=(14,), window_guard_eur_mwh=0.0),
            point(train_days=21, short_train_days=()),
        )

    def test_forecast_day_covers_local_day_on_clock_changes(self) -> None:
        # LEAR alone: the EXAA mean would give the two 02:xx hours their own values
        # (both days are Sundays, hence also stale_exaa_weight).
        config = PriceForecastConfig(train_days=14, exaa_weight=0.0, stale_exaa_weight=0.0)
        # 25 Oct 2026: 25 hours, 02:00-03:00 twice; 29 Mar 2026: 23 hours, no 02:00.
        for day, rows, first, last in [
            ("2026-10-25", 100, "2026-10-24 22:00:00+00:00", "2026-10-25 22:45:00+00:00"),
            ("2026-03-29", 92, "2026-03-28 23:00:00+00:00", "2026-03-29 21:45:00+00:00"),
        ]:
            with self.subTest(day=day):
                target_date = pd.Timestamp(day).date()
                price, exaa, covariates = generate_self_test_series(
                    days=35, end_date=target_date + pd.Timedelta(days=1)
                )

                point = forecast_day_upstream(price, exaa, covariates, target_date, config).point_forecast

                self.assertEqual(len(point), rows)
                self.assertEqual(str(point["delivery_start_utc"].iloc[0]), first)
                self.assertEqual(str(point["delivery_start_utc"].iloc[-1]), last)
                local_hour = pd.DatetimeIndex(point["delivery_start_utc"]).tz_convert("Europe/Berlin").hour
                if rows == 100:
                    repeated = point.loc[local_hour == 2, "value_eur_mwh"].to_numpy()
                    self.assertEqual(len(repeated), 8)
                    self.assertEqual(list(repeated[:4]), list(repeated[4:]))
                else:
                    self.assertNotIn(2, set(local_hour))

    def test_backtest_returns_aggregate_metrics(self) -> None:
        target_date = pd.Timestamp("2026-05-18").date()
        price, exaa, covariates = generate_self_test_series(days=35, end_date=target_date)
        config = PriceForecastConfig(train_days=14)
        dates = [pd.Timestamp("2026-05-16").date()]

        forecasts, metrics = backtest_forecast_upstream(price, exaa, covariates, dates, config)

        self.assertEqual(len(forecasts), 96)
        self.assertIn("actual_eur_mwh", forecasts.columns)
        self.assertTrue(metrics["target_date"].isna().any())

    def test_training_fallback_uses_fms_history_and_api_fresh_values(self) -> None:
        index = pd.date_range("2026-05-01", periods=6, freq="h", tz="UTC")
        training_end = pd.Timestamp("2026-05-01 03:00", tz="UTC")
        fms = pd.Series([10.0, 11.0, 12.0, 13.0, 14.0, 15.0], index=index)
        api = pd.Series([20.0, 21.0, 22.0, 23.0, 24.0, 25.0], index=index)

        combined = _combine_training_fallback_series(
            "price_eur_mwh",
            fms,
            api,
            training_end,
            api_training_ready=False,
        )

        self.assertEqual(combined.loc[index[1]], 11.0)
        self.assertEqual(combined.loc[index[4]], 24.0)

    def test_covariates_prefer_later_sources_for_overlapping_values(self) -> None:
        index = pd.date_range("2026-05-01", periods=2, freq="h", tz="UTC")
        fms = pd.DataFrame({"load_mw": [1.0, 2.0]}, index=index)
        api = pd.DataFrame({"load_mw": [10.0, None]}, index=index)

        combined = _combine_covariates(fms, api)

        self.assertEqual(combined.loc[index[0], "load_mw"], 10.0)
        self.assertEqual(combined.loc[index[1], "load_mw"], 2.0)


def test_stale_exaa_shift_is_weighted_mean_spread_of_the_day_before():
    config = PriceForecastConfig(stale_spread_weight=0.5)
    sunday = pd.date_range("2026-11-14 23:00", periods=96, freq="15min", tz="UTC")
    price = pd.Series(110.0, index=sunday)
    exaa = pd.Series(100.0, index=sunday)

    assert stale_exaa_shift(price, exaa, pd.Timestamp("2026-11-16").date(), config) == 5.0
    assert stale_exaa_shift(price, exaa, pd.Timestamp("2026-11-17").date(), config) == 0.0
    assert stale_exaa_shift(price.iloc[1:], exaa, pd.Timestamp("2026-11-16").date(), config) == 0.0


def test_exaa_calendar_matches_observed_auction_days():
    day = lambda text: pd.Timestamp(text).date()
    # No auction on weekends, Good Friday, Whit Monday, 26 Oct, Christmas; auctions on 8 Dec.
    for text in ("2026-11-28", "2026-04-03", "2026-05-25", "2026-10-26", "2026-12-24", "2026-12-31"):
        assert not exaa_auction_day(day(text)), text
    for text in ("2026-11-27", "2026-12-08", "2026-01-06"):
        assert exaa_auction_day(day(text)), text
    # Stale: Sunday, Monday, Tuesday after Whit Monday; fresh: Saturday, Thursday.
    assert [exaa_is_stale(day(t)) for t in ("2026-11-29", "2026-11-30", "2026-05-26", "2026-11-28", "2026-11-26")] == [
        True, True, True, False, False
    ]
    # The spread shift is for Sundays and Mondays only.
    tuesday = pd.date_range("2026-05-24 22:00", periods=96, freq="15min", tz="UTC")
    assert stale_exaa_shift(pd.Series(110.0, index=tuesday), pd.Series(100.0, index=tuesday), day("2026-05-26"), PriceForecastConfig()) == 0.0


def test_swiss_level_learns_the_gap_between_sdac_and_swiss_price():
    # SDAC is always 10 above the Swiss price, so the level of the target day is CH + 10.
    for target in ("2026-11-30", "2026-11-26"):  # Monday (stale EXAA), Thursday (fresh)
        target_date = pd.Timestamp(target).date()
        price, exaa, covariates = generate_self_test_series(days=200, end_date=target_date)
        swiss = price - 10.0
        day_start = pd.Timestamp(target_date).tz_localize("Europe/Berlin").tz_convert("UTC")
        known = price[price.index < day_start]
        config = PriceForecastConfig(swiss_train_days=196)

        level = swiss_level(known, exaa, swiss, covariates, target_date, config)

        expected = price[price.index >= day_start].groupby(lambda t: t.floor("h")).mean()
        assert len(level) == 24
        np.testing.assert_allclose(level.to_numpy(), expected.to_numpy(), atol=1e-6)
        assert swiss_level(known, exaa, swiss[swiss.index < day_start], covariates, target_date, config) is None
        # Only days of the same kind are trained on: 100 days hold about 29 stale days
        # (too few) but about 71 fresh ones.
        short = swiss_level(known, exaa, swiss, covariates, target_date, PriceForecastConfig(swiss_train_days=100))
        assert (short is None) == (target == "2026-11-30")


def test_swiss_update_is_skipped_upwards_only_on_stale_days():
    config = PriceForecastConfig()
    monday, thursday = pd.Timestamp("2026-11-30").date(), pd.Timestamp("2026-11-26").date()
    assert [swiss_gap_too_large(gap, monday, config) for gap in (-84.0, 30.0, 31.0)] == [False, False, True]
    assert [swiss_gap_too_large(gap, thursday, config) for gap in (-84.0, 30.0, 31.0)] == [True, False, True]


def test_has_full_day_needs_every_quarter_hour_of_the_local_day():
    # 29 Mar 2026: 23-hour day, 92 quarter-hours from 23:00 UTC the day before.
    day = pd.date_range("2026-03-28 23:00", periods=92, freq="15min", tz="UTC")
    exaa = pd.Series(100.0, index=day)
    assert _has_full_day(exaa, pd.Timestamp("2026-03-29").date())
    assert not _has_full_day(exaa.iloc[:-1], pd.Timestamp("2026-03-29").date())
    assert not _has_full_day(exaa, pd.Timestamp("2026-03-30").date())


if __name__ == "__main__":
    unittest.main()

