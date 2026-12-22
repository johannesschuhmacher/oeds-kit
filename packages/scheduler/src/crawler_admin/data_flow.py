# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Which results depend on which data source, as a Mermaid flowchart.

The dashboards and the sources they read come from Grafana, so a new or changed
dashboard shows up without a change here.
"""

import json
import os
import re
from dataclasses import dataclass
from html import escape
from typing import Any
from urllib.request import urlopen

from crawler_admin import POST_INSTALLED
from crawler_admin.settings_form import effective, source_name
from crawler_admin.source_status import SourceStatus

if POST_INSTALLED:
    from oeds_price_forecast import INPUT_SCHEMAS as FORECAST_INPUTS
else:
    FORECAST_INPUTS = ()

FORECAST = "price_forecast"
FORECAST_NAME = "Day-ahead price forecast"
FORECAST_COMMAND = "oeds-post forecast day-ahead-price"
# These dashboards show the tables of one crawler each, which adds nothing to the chart.
CRAWLER_FOLDER = "Crawlers"

STYLES = """
classDef ok fill:#e6f3ea,stroke:#2f7d4f,color:#111827
classDef problem fill:#fdecea,stroke:#c0321f,color:#111827,stroke-width:2px
classDef off fill:#ffffff,stroke:#9ca3af,color:#4b5563,stroke-dasharray:4 3
classDef dot fill:#9ca3af,stroke:#9ca3af
classDef result fill:#ffffff,stroke:#24476b,color:#111827
"""


@dataclass(frozen=True)
class Dashboard:
    title: str
    url: str
    inputs: tuple[str, ...]  # crawlers, or FORECAST


def queries(value: Any) -> str:
    """All queries of a dashboard's panels and variables."""

    if isinstance(value, dict):
        own = [text for key, text in value.items() if key in {"rawSql", "query", "definition"} and isinstance(text, str)]
        return "\n".join(own + [queries(item) for item in value.values()])
    if isinstance(value, list):
        return "\n".join(queries(item) for item in value)
    return ""


def dashboard_inputs(dashboard: dict[str, Any], schemas: dict[str, str]) -> tuple[str, ...]:
    """The crawlers whose tables a dashboard reads; ``schemas`` maps schema to crawler."""

    used = set(re.findall(r'\b(\w+)"?\."?[A-Za-z_]', queries(dashboard)))
    return tuple(crawler for schema, crawler in schemas.items() if schema in used)


def read_dashboards(config: dict[str, Any]) -> list[Dashboard]:
    """Dashboards that Grafana shows without a login and that read a known source."""

    server = os.getenv("OEDS_GRAFANA_INTERNAL_URL", "http://grafana:3000")
    browser = os.getenv("OEDS_GRAFANA_URL", "http://localhost:3006").rstrip("/")

    def get(path: str) -> Any:
        with urlopen(server + path, timeout=10) as response:
            return json.load(response)

    schemas = {name: name for name in FORECAST_INPUTS} | {
        effective(config, name, None, "schema_name") or name: name for name in config if name != "default"
    } | {FORECAST: FORECAST}
    dashboards = []
    for item in get("/api/search?type=dash-db&limit=5000"):
        if item.get("folderTitle") == CRAWLER_FOLDER:
            continue
        inputs = dashboard_inputs(get(f"/api/dashboards/uid/{item['uid']}")["dashboard"], schemas)
        if inputs:
            dashboards.append(Dashboard(item["title"], browser + item["url"], inputs))
    return dashboards


def forecast_is_on(config: dict[str, Any]) -> bool:
    """Whether a scheduled run of any source calculates the forecast afterwards."""

    return any(
        effective(config, crawler, job, "enable") is True
        and effective(config, crawler, job, "run_post_scripts") is not False
        and any(FORECAST_COMMAND in str(command) for command in effective(config, crawler, job, "post_run_scripts") or [])
        for crawler in config if crawler != "default"
        for job in (config[crawler].get("jobs") or [None])
    )


def flowchart(
    status: dict[str, SourceStatus], texts: dict[str, str], dashboards: list[Dashboard], forecast_on: bool
) -> str:
    """Sources -> forecast -> dashboards. ``texts`` holds the second line of each source."""

    # One box for all dashboards with the same inputs, otherwise the arrows get tangled.
    boxes: dict[tuple[str, ...], list[Dashboard]] = {}
    for dashboard in sorted(dashboards, key=lambda item: item.title.lower()):
        boxes.setdefault(dashboard.inputs, []).append(dashboard)
    # Mermaid places the boxes by the order of the arrows; the forecast goes to the bottom.
    ordered = sorted(boxes, key=lambda inputs: (FORECAST in inputs, -len(boxes[inputs]), inputs))
    used = [*FORECAST_INPUTS, *(name for inputs in ordered for name in inputs if name != FORECAST)]

    affected = {name for name, item in status.items() if item.is_problem}
    lines = ["flowchart LR"]

    def node(key: str, title: str, text: str, style: str) -> None:
        second = f"<br/><small>{text}</small>" if text else ""
        lines.append(f'{key}["{title}{second}"]:::{style}')

    def result(key: str, kind: str, title: str, inputs: tuple[str, ...], off: bool = False) -> None:
        title = f"<small>{kind}</small><br/>{title}"
        if off:
            node(key, title, "Off", "off")
        elif affected.intersection(inputs):
            affected.add(key)
            node(key, title, "May be out of date", "problem")
        else:
            node(key, title, "", "result")

    for name in dict.fromkeys(used):
        item = status.get(name)
        style = "off" if item is None or item.state == "off" else "problem" if item.is_problem else "ok"
        node(name, source_name(name), texts.get(name, "Not set up"), style)
    if FORECAST_INPUTS:
        result(FORECAST, "Calculated", FORECAST_NAME, FORECAST_INPUTS, off=not forecast_on)
    for number, inputs in enumerate(ordered):
        items = boxes[inputs]
        titles = "<br/>".join(f"<a href='{escape(item.url)}' target='_blank'>{label(item.title)}</a>" for item in items)
        kind = "Grafana dashboard" + "s" * (len(items) > 1)
        result(f"dashboards_{number}", kind, titles, inputs, off=inputs == (FORECAST,) and not forecast_on)
        # The lines meet in a dot before the box; without it they run behind the boxes next to it.
        # The longer line (----) skips the column of the forecast.
        dot = f"in_dashboards_{number}"
        lines += [f"{dot}@{{ shape: f-circ }}", f"{dot}:::dot", f"{dot} --> dashboards_{number}"]
        lines += [f"{name} {'---' if name == FORECAST else '----'} {dot}" for name in reversed(inputs)]
    lines += [f"{name} --> {FORECAST}" for name in reversed(FORECAST_INPUTS)]
    return "\n".join(lines) + STYLES


def label(text: str) -> str:
    """Dashboard titles are free text; quotes and backticks would end a Mermaid label."""

    return escape(text.replace('"', "'").replace("`", "'"), quote=False)
