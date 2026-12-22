# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import json
import re
from pathlib import Path

from crawler_admin.data_flow import (
    DASHBOARDS,
    FORECAST,
    SOURCES,
    flowchart,
    forecast_is_on,
)
from crawler_admin.source_status import SourceStatus

ANALYSES = Path(__file__).parents[3] / "deploy/data/provisioning/grafana/dashboards/Analyses"
CRAWLERS = {path.stem for path in (Path(__file__).parents[2] / "crawler-pack/src/crawler").glob("*.py")}


def queries(value) -> str:
    if isinstance(value, dict):
        own = [text for key, text in value.items() if key in {"rawSql", "query", "definition"} and isinstance(text, str)]
        return "\n".join(own + [queries(item) for item in value.values()])
    if isinstance(value, list):
        return "\n".join(queries(item) for item in value)
    return ""


def test_the_list_matches_the_queries_of_the_dashboards():
    used = {}
    for path in ANALYSES.glob("*.json"):
        sql = queries(json.loads(path.read_text(encoding="utf-8")))
        schemas = set(re.findall(r'\b([a-z_]+)"?\."?[A-Za-z_]', sql))
        used[path.stem] = schemas & (CRAWLERS | {FORECAST})

    assert {name: set(inputs) for name, (_, inputs) in DASHBOARDS.items()} == used


def test_a_failed_source_marks_everything_behind_it():
    status = {name: SourceStatus("ok") for name in SOURCES} | {"open_meteo": SourceStatus("failed")}

    chart = flowchart(status, {}, forecast_on=True)

    marked = [line for line in chart.splitlines() if line.endswith(":::problem")]
    titles = ["Open-Meteo weather", "Day-ahead price forecast", "Price forecast", "Energy weather"]
    assert len(marked) == len(titles)
    assert all(title in line for title, line in zip(titles, marked))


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
