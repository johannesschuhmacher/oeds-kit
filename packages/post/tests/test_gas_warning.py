# SPDX-FileCopyrightText: Frederik Eickenbusch
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from datetime import date

import numpy as np
import pandas as pd
import pytest

from scripts.run_gas_warning import evaluate, latest_monday, pace_path, past_paths

T = pd.Timestamp


def make_data(fill, net=0.0, start="2011-01-01", end="2027-12-31"):
    """Synthetic storage: fill level `fill` on every day, net flow in pp per day."""
    days = pd.date_range(start, end)
    return pd.DataFrame({"fill": float(fill), "net": net}, index=days, dtype=float)


def level(data, issue):
    return evaluate(data, T(issue))[0]["level"]


def test_no_look_ahead():
    data = make_data(50, net=-0.1)
    changed = data.copy()
    changed.loc["2026-12-06":] = 999.0  # the day after the cutoff
    row, projection = evaluate(data, T("2026-12-07"))
    row_changed, projection_changed = evaluate(changed, T("2026-12-07"))
    assert row == row_changed
    pd.testing.assert_frame_equal(projection, projection_changed)


def test_constant_flow_gives_straight_lines():
    data, t0 = make_data(50, net=-0.2), T("2026-12-05")
    assert pace_path(data, t0).iloc[29] == pytest.approx(50 - 30 * 0.2)
    paths = past_paths(data, t0)
    assert paths.shape[1] == 15
    assert paths.iloc[29].to_numpy() == pytest.approx(50 - 30 * 0.2)


@pytest.mark.parametrize("years_low, expected", [(1, "none"), (2, "warning")])
def test_two_of_three_past_years_raise_the_signal(years_low, expected):
    data = make_data(50, start="2022-12-01", end="2025-12-06")
    for year in range(2022, 2022 + years_low):
        data.loc[f"{year}-12-10" : f"{year}-12-19", "net"] = -3.0  # 50 % -> 20 %
    row, _ = evaluate(data, T("2025-12-08"))
    assert (row["n_years"], row["years_below_winter_line"]) == (3, years_low)
    assert row["level"] == expected


def test_seasons():
    # 65 % and no flow: below both 1 Nov lines, far above the winter line
    data = make_data(65)
    assert level(data, "2026-04-30") == "off"
    assert level(data, "2026-05-01") == "watch"
    assert level(data, "2026-06-01") == "warning"  # beats the watch
    assert level(data, "2026-10-31") == "warning"
    assert level(data, "2026-11-01") == "none"
    # 72 %: below the watch line only
    assert level(make_data(72), "2026-08-03") == "watch"
    # 80 % and a pace that reaches 30 % before 31 March: winter rule from 1 October
    data = make_data(80)
    data.loc["2026-08-01":, "net"] = -0.4
    assert not evaluate(data, T("2026-09-30"))[0]["winter_warning"]
    assert evaluate(data, T("2026-10-01"))[0]["winter_warning"]


def test_each_winter_signal_is_enough_alone():
    pace_only = make_data(50)
    pace_only.loc["2026-11-01":, "net"] = -0.5
    row, _ = evaluate(pace_only, T("2026-12-07"))
    assert (row["years_below_winter_line"], row["level"]) == (0, "warning")

    years_only = make_data(50, net=-0.5)
    years_only.loc["2026-11-01":, "net"] = 0.1
    row, _ = evaluate(years_only, T("2026-12-07"))
    assert row["pace_winter_min_pct"] > 30
    assert (row["years_below_winter_line"], row["level"]) == (15, "warning")


def test_warning_stays_on_after_the_line_was_crossed():
    data = make_data(40, net=0.1)
    data.loc["2027-01-10", "fill"] = 29.0
    assert level(data, "2027-01-11") == "none"  # cutoff 9 January
    assert level(data, "2027-03-29") == "warning"
    assert level(data, "2027-03-31") == "warning"


def test_missing_data_is_never_green():
    short = make_data(90, start="2025-01-01")
    assert level(short, "2026-12-07") == "no_data"
    for column in ("fill", "net"):
        gap = make_data(90)
        gap.loc["2026-12-05", column] = np.nan
        assert level(gap, "2026-12-07") == "no_data"
    assert level(make_data(90, end="2026-12-01"), "2026-12-07") == "no_data"


def test_areas_without_alarm_get_a_projection_only():
    row, projection = evaluate(make_data(20), T("2026-12-07"), alarm=False)
    assert row["level"] == "off"
    assert not row["winter_warning"]
    assert len(projection) == 190


def test_leap_day():
    data = make_data(50, net=-0.1)
    assert evaluate(data, T("2024-03-02"))[0]["data_until"] == date(2024, 2, 29)
    assert past_paths(data, T("2024-02-28")).notna().all().all()


def test_issue_date_is_the_latest_monday():
    assert latest_monday(date(2027, 1, 4)) == T("2027-01-04")
    assert latest_monday(date(2027, 1, 5)) == T("2027-01-04")
    assert latest_monday(date(2027, 1, 10)) == T("2027-01-04")
