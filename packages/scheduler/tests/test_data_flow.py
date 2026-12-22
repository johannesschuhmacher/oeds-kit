# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import json
from pathlib import Path

from crawler_admin import data_flow
from crawler_admin.data_flow import (
    FORECAST,
    Dashboard,
    dashboard_inputs,
    flowchart,
    forecast_is_on,
)
from crawler_admin.source_status import SourceStatus

ANALYSES = Path(__file__).parents[3] / "deploy/data/provisioning/grafana/dashboards/Analyses"


def test_inputs_are_read_from_the_queries_of_a_dashboard():
    schemas = {name: name for name in ("entsoe_files", "epex_spot", "powerplantmatching", "open_meteo", FORECAST)}

    def inputs(name):
        return dashboard_inputs(json.loads((ANALYSES / f"{name}.json").read_text(encoding="utf-8")), schemas)

    assert inputs("entsoe_negative_prices") == ("entsoe_files", "epex_spot")
    assert inputs("energy_weather") == ("entsoe_files", "open_meteo")
    assert inputs("day_ahead_price_forecast") == (FORECAST,)


def test_a_failed_source_marks_everything_behind_it(monkeypatch):
    monkeypatch.setattr(data_flow, "FORECAST_INPUTS", ("entsoe_files", "open_meteo"))
    dashboards = [
        Dashboard("Price forecast", "/d/1", (FORECAST,)),
        Dashboard("Energy weather", "/d/2", ("entsoe_files", "open_meteo")),
        Dashboard('Load "A" <b>', "/d/3", ("entsoe_files",)),
    ]
    status = {"entsoe_files": SourceStatus("ok"), "open_meteo": SourceStatus("failed")}

    chart = flowchart(status, {}, dashboards, forecast_on=True)

    marked = [line for line in chart.splitlines() if line.endswith(":::problem")]
    titles = ["Open-Meteo weather", "Day-ahead price forecast", "Energy weather", "Price forecast"]
    assert len(marked) == len(titles)
    assert all(title in line for title, line in zip(titles, marked))
    assert "Load 'A' &lt;b&gt;" in chart


def test_forecast_is_off_if_no_scheduled_run_calculates_it():
    config = {
        "default": {"enable": False},
        "entsoe_api": {
            "enable": True,
            "post_run_scripts": ["oeds-post forecast day-ahead-price"],
            "jobs": {"daily": {"run_post_scripts": False}},
        },
    }
    assert not forecast_is_on(config)

    config["entsoe_api"]["jobs"]["daily"]["run_post_scripts"] = True
    assert forecast_is_on(config)
