# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import os
from datetime import datetime, timedelta, timezone

import dagster as dg

from oeds_orchestrator import data_map


def test_sensor_reports_each_change_once_and_old_data_not_as_fresh(monkeypatch):
    now = datetime.now(timezone.utc)
    prices = dg.AssetKey(["entsoe_api", "day_ahead_prices"])
    load = dg.AssetKey(["entsoe_api", "load_forecasts"])
    state = [(prices, now - timedelta(hours=1), "2026-12-22"), (load, now - timedelta(days=3), "")]
    monkeypatch.setattr(data_map, "current_state", lambda engine, run_logs: iter(state))
    sensor = data_map.build_sensor("postgresql://u:p@localhost/unused")

    first = sensor(dg.build_sensor_context())
    assert [(type(e), e.asset_key) for e in first.asset_events] == [
        (dg.AssetMaterialization, prices),
        (dg.AssetObservation, load),
    ]

    second = sensor(dg.build_sensor_context(cursor=first.cursor))
    assert second.asset_events == []

    state[1] = (load, now, "")
    third = sensor(dg.build_sensor_context(cursor=first.cursor))
    assert [(type(e), e.asset_key) for e in third.asset_events] == [
        (dg.AssetMaterialization, load)
    ]


def test_last_successful_run_skips_failed_and_running(tmp_path):
    lines = ["# finished: succeeded", "# finished: failed", "still running"]
    for hour, line in enumerate(lines):
        log = tmp_path / f"entsoe_api-forecast_daily-2026122{hour}-123500.log"
        log.write_text(f"text\n{line}\n", encoding="utf-8")
        os.utime(log, (hour * 3600, hour * 3600))

    assert data_map.last_successful_run("entsoe_api", tmp_path) == datetime.fromtimestamp(
        0, timezone.utc
    )
    assert data_map.last_successful_run("epex_spot", tmp_path) is None
