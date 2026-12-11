# SPDX-FileCopyrightText: Frederik Eickenbusch
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import numpy as np
import pandas as pd
import pytest
from energy_radar.storage_projection import level_factor, persistence, project

T0 = pd.Timestamp("2025-12-01")  # gas year 2025


def make_data(net=-1.0, start="2020-10-01", end="2027-03-31", stock0=500.0, wgv=1000.0):
    """Daily synthetic storage data whose stock follows the net flow and equals stock0 at T0."""
    days = pd.date_range(start, end, freq="D")
    net = pd.Series(net, index=days, dtype=float)
    stock = stock0 + net.cumsum() - net.cumsum()[T0]
    return pd.DataFrame({"stock": stock, "wgv": wgv, "net": net})


def band(result, method):
    return result[result["method"] == method].set_index("horizon_days")


def test_constant_flow_gives_linear_path():
    data = make_data(net=-1.0)
    result = project(data, T0, analogue_years=[2022, 2023, 2024])
    stock0 = data.loc[T0, "stock"]
    for method in ["analogue", "analogue_adjusted", "persistence"]:
        b = band(result, method)
        assert b.loc[30, "stock_median_twh"] == pytest.approx(stock0 - 30)
        assert b.loc[90, "stock_min_twh"] == pytest.approx(stock0 - 90)


def test_paths_are_clipped_to_zero_and_capacity():
    empty = project(make_data(net=-50.0), T0, [2024])
    full = project(make_data(net=50.0), T0, [2024])
    assert empty["stock_min_twh"].min() == 0
    assert full["stock_max_twh"].max() == 1000


def test_no_look_ahead():
    data = make_data(net=-1.0)
    changed = data.copy()
    changed.loc[T0 + pd.Timedelta(days=1) :, ["stock", "net"]] = 999.0
    pd.testing.assert_frame_equal(
        project(data, T0, [2023, 2024]), project(changed, T0, [2023, 2024])
    )


def test_analogue_without_complete_past_data_is_skipped():
    # Gas year 2025 is the current one: its days after T0 lie in the future.
    result = project(make_data(), T0, analogue_years=[2025])
    assert set(result["method"]) == {"persistence"}
    # Gas year 2019 starts before the data does.
    result = project(make_data(), T0, analogue_years=[2019, 2024])
    assert set(result.loc[result["method"] == "analogue", "analogue_years"]) == {"2024"}


def test_level_factor_scales_clamps_and_falls_back():
    data = make_data(net=-1.0)
    data.loc[
        "2025-11-04":T0, "net"
    ] = -1.5  # last 28 days withdraw 1.5x as much as a year ago
    assert level_factor(data.loc[:T0], 1) == pytest.approx(1.5)
    data.loc["2025-11-04":T0, "net"] = -10.0
    assert level_factor(data.loc[:T0], 1) == 2.0
    data.loc["2025-11-04":T0, "net"] = 0.5  # injecting: ratio is meaningless
    assert level_factor(data.loc[:T0], 1) == 1.0


def test_persistence_uses_mean_of_last_seven_days():
    data = make_data(net=-1.0)
    data.loc["2025-11-25":T0, "net"] = -3.0
    path = persistence(data.loc[:T0], horizon=10)
    assert path.iloc[0] == pytest.approx(data.loc[T0, "stock"] - 3.0)
    assert len(path) == 10


def test_band_is_ordered():
    rng = np.random.default_rng(0)
    data = make_data(
        net=-rng.uniform(0, 3, size=len(pd.date_range("2020-10-01", "2027-03-31")))
    )
    result = project(data, T0, [2020, 2021, 2022, 2023, 2024])
    assert (result["stock_min_twh"] <= result["stock_median_twh"]).all()
    assert (result["stock_median_twh"] <= result["stock_max_twh"]).all()
