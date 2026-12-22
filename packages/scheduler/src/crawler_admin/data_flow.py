# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Which results depend on which data source, as a Mermaid flowchart."""

from typing import Any

from crawler_admin.settings_form import effective, source_name
from crawler_admin.source_status import SourceStatus

FORECAST = "price_forecast"
FORECAST_NAME = "Day-ahead price forecast"
FORECAST_COMMAND = "oeds-post forecast day-ahead-price"
# Read by scripts/run_price_forecast.py in packages/post.
FORECAST_INPUTS = ("entsoe_files", "entsoe_api", "epex_spot", "open_meteo")
# Dashboards in the Grafana folder "Analyses"; a test compares this with their queries.
DASHBOARDS = {
    "day_ahead_price_forecast": ("Price forecast", (FORECAST,)),
    "energy_weather": ("Energy weather", ("entsoe_files", "open_meteo")),
    "entsoe_negative_prices": ("Negative prices", ("entsoe_files", "epex_spot")),
    "entsoe_country_comparator": ("Country comparator", ("entsoe_files", "powerplantmatching")),
    "entsoe_cross_border_price_spreads": ("Cross-border price spreads", ("entsoe_files", "powerplantmatching")),
    "entsoe_forecast_accuracy": ("Forecast accuracy", ("entsoe_files", "powerplantmatching")),
    "entsoe_plant_availability": ("Power plants and availability", ("entsoe_files", "powerplantmatching")),
    "entsoe_stress_cockpit": ("System stress cockpit", ("entsoe_files", "powerplantmatching")),
}
SOURCES = tuple(dict.fromkeys(
    name for inputs in (FORECAST_INPUTS, *(inputs for _, inputs in DASHBOARDS.values()))
    for name in inputs if name != FORECAST
))

STYLES = """
classDef ok fill:#e6f3ea,stroke:#2f7d4f,color:#111827
classDef problem fill:#fdecea,stroke:#c0321f,color:#111827,stroke-width:2px
classDef off fill:#ffffff,stroke:#9ca3af,color:#4b5563,stroke-dasharray:4 3
classDef result fill:#ffffff,stroke:#24476b,color:#111827
"""


def forecast_is_on(config: dict[str, Any]) -> bool:
    """Whether a scheduled run of any source calculates the forecast afterwards."""

    return any(
        effective(config, crawler, job, "enable") is True
        and effective(config, crawler, job, "run_post_scripts") is not False
        and any(FORECAST_COMMAND in str(command) for command in effective(config, crawler, job, "post_run_scripts") or [])
        for crawler in config if crawler != "default"
        for job in (config[crawler].get("jobs") or [None])
    )


def flowchart(status: dict[str, SourceStatus], texts: dict[str, str], forecast_on: bool) -> str:
    """Sources -> forecast -> dashboards. ``texts`` holds the second line of each source."""

    affected = {name for name, item in status.items() if item.is_problem}
    lines = ["flowchart LR"]

    def node(key: str, title: str, text: str, style: str) -> None:
        second = f"<br/><small>{text}</small>" if text else ""
        lines.append(f'{key}["{title}{second}"]:::{style}')

    def result(key: str, kind: str, titles: list[str], inputs: tuple[str, ...], off: bool = False) -> None:
        title = f"<small>{kind}</small><br/>" + "<br/>".join(titles)
        if off:
            node(key, title, "Off", "off")
        elif affected.intersection(inputs):
            affected.add(key)
            node(key, title, "May be out of date", "problem")
        else:
            node(key, title, "", "result")

    for name in SOURCES:
        item = status.get(name)
        style = "off" if item is None or item.state == "off" else "problem" if item.is_problem else "ok"
        node(name, source_name(name), texts.get(name, "Not set up"), style)
    result(FORECAST, "Calculated", [FORECAST_NAME], FORECAST_INPUTS, off=not forecast_on)
    # One box for all dashboards with the same inputs, otherwise the arrows get tangled.
    boxes: dict[tuple[str, ...], list[str]] = {}
    for title, inputs in DASHBOARDS.values():
        boxes.setdefault(inputs, []).append(title)
    for number, (inputs, titles) in enumerate(boxes.items()):
        kind = "Grafana dashboard" + "s" * (len(titles) > 1)
        result(f"dashboards_{number}", kind, titles, inputs, off=inputs == (FORECAST,) and not forecast_on)

    # Mermaid places the boxes by the order of the arrows; in this order none runs behind a box.
    # The longer arrow (--->) skips the column of the forecast.
    for number, inputs in reversed(list(enumerate(boxes))):
        lines += [
            f"{name} {'-->' if name == FORECAST else '--->'} dashboards_{number}" for name in reversed(inputs)
        ]
    lines += [f"{name} --> {FORECAST}" for name in reversed(FORECAST_INPUTS)]
    return "\n".join(lines) + STYLES
