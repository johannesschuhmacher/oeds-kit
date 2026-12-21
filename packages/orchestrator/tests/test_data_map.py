# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import os
from datetime import datetime, timedelta, timezone

import dagster as dg

from oeds_orchestrator import data_map


def _summary(result):
    return [
        (e.asset_key.path[-1], e.passed if isinstance(e, dg.AssetCheckEvaluation) else "new data")
        for e in result.asset_events
    ]


def test_sensor_reports_new_data_once_and_overdue_data_as_failed(monkeypatch):
    now = datetime.now(timezone.utc)
    prices = dg.AssetKey(["entsoe_api", "day_ahead_prices"])
    state = [(prices, now - timedelta(hours=1), "2026-12-22")]
    monkeypatch.setattr(data_map, "current_state", lambda engine, run_logs: iter(state))
    sensor = data_map.build_sensor("postgresql://u:p@localhost/unused")

    first = sensor(dg.build_sensor_context())
    assert _summary(first) == [("day_ahead_prices", "new data"), ("day_ahead_prices", True)]

    second = sensor(dg.build_sensor_context(cursor=first.cursor))
    assert _summary(second) == []

    # No new data for longer than the limit: only the check changes.
    monkeypatch.setattr(data_map, "FRESH_WITHIN", timedelta(minutes=30))
    third = sensor(dg.build_sensor_context(cursor=second.cursor))
    assert _summary(third) == [("day_ahead_prices", False)]


def test_check_gives_no_result_for_assets_without_data(monkeypatch):
    prices = dg.AssetKey(["entsoe_api", "day_ahead_prices"])
    state = [(prices, datetime.now(timezone.utc), "")]
    monkeypatch.setattr(data_map, "current_state", lambda engine, run_logs: iter(state))
    check = data_map.build_check("postgresql://u:p@localhost/unused")

    job = dg.define_asset_job("checks", selection=dg.AssetSelection.all_asset_checks())
    defs = dg.Definitions(asset_checks=[check], jobs=[job])
    result = defs.resolve_job_def("checks").execute_in_process()

    assert [(e.asset_key, e.passed) for e in result.get_asset_check_evaluations()] == [
        (prices, True)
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
