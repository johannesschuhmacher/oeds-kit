# SPDX-FileCopyrightText: Frederik Eickenbusch
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Static checks of the financial indicators SQL and dashboard (no database needed).

Run from the repository root: uv run --frozen pytest -q packages/radar/tests/test_financial_sql.py
"""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SQL = ROOT / "packages/radar/sql/financial_indicators.sql"
DASHBOARD = (
    ROOT
    / "deploy/data/provisioning/grafana/dashboards/Teamprojekt/Dashboard/radar_finanzen.json"
)
VIEW = re.compile(
    r"create or replace view (radar\.\w+) as(.*?);", re.IGNORECASE | re.DOTALL
)


def sql_text():
    """File content without -- comments."""
    return re.sub(r"--[^\n]*", "", SQL.read_text(encoding="utf-8"))


def test_non_destructive():
    assert not re.search(
        r"\b(drop|truncate|delete|insert|update|grant|alter)\b", sql_text().lower()
    )


def test_views_are_created_before_use_and_only_staging_reads_sources():
    known = set()
    for name, body in VIEW.findall(sql_text()):
        assert set(re.findall(r"radar\.\w+", body)) <= known, name
        assert bool(re.search(r"entsoe_files\.|tradinghub\.", body)) == name.startswith(
            "radar.stg_"
        ), name
        known.add(name)


def test_dashboard_uses_only_views_of_this_file():
    queries = re.findall(r'"rawSql": "(.*)"', DASHBOARD.read_text(encoding="utf-8"))
    assert queries
    used = set(re.findall(r"radar\.\w+", " ".join(queries)))
    assert used <= {name for name, _ in VIEW.findall(sql_text())}


def threshold_values(field_config):
    return [step["value"] for step in field_config["steps"]]


def test_dashboard_colors_match_configured_thresholds():
    limits = {
        name: float(value)
        for value, name in re.findall(r"(-?[\d.]+)::\w+\s+AS (\w+)", sql_text())
    }
    panels = {
        p["title"]: p
        for p in json.loads(DASHBOARD.read_text(encoding="utf-8"))["panels"]
    }
    change = panels["Strompreis: Änderung gegenüber vor 4 Wochen"]["fieldConfig"]
    assert threshold_values(change["defaults"]["thresholds"]) == [
        None,
        limits["change_relief_pct"],
        limits["change_gelb_pct"],
        limits["change_rot_pct"],
    ]
    overrides = panels["Gaspreis (THE, 7-Tage-Mittel)"]["fieldConfig"]["overrides"]
    level = next(o for o in overrides if o["matcher"]["options"] == "Preisniveau")
    level_steps = next(p for p in level["properties"] if p["id"] == "thresholds")
    assert threshold_values(level_steps["value"]) == [
        None,
        limits["level_elevated_pct"],
        limits["level_high_pct"],
    ]
