# SPDX-FileCopyrightText: Lukas
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Static checks of the Radar 3 gas SQL and dashboard (no database needed).

Run from the repository root: uv run --frozen pytest -q packages/radar/tests/test_gas_sql.py
"""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SQL = ROOT / "packages/radar/sql"
GAS_FILES = [
    "20_gas_storage_staging.sql",
    "30_gas_indicators.sql",
    "40_gas_indicators_ext.sql",
    "45_gas_warning.sql",
]
DASHBOARD = ROOT / "deploy/data/provisioning/grafana/dashboards/Teamprojekt/Dashboard/radar3_gas.json"
SOURCE_SCHEMAS = ("gie_agsi_alsi.",)
CREATED = re.compile(
    r"create\s+(?:or\s+replace\s+)?(?:(?:materialized\s+)?view|table)\s+(?:if\s+not\s+exists\s+)?(radar\.\w+)",
    re.IGNORECASE,
)


def sql_text(name):
    """File content without -- comments."""
    return re.sub(r"--[^\n]*", "", (SQL / name).read_text(encoding="utf-8"))


def created_objects():
    objects = {}
    for name in GAS_FILES:
        for obj in CREATED.findall(sql_text(name)):
            objects[obj.lower()] = name
    return objects


def test_spdx_header():
    for name in GAS_FILES:
        head = (SQL / name).read_text(encoding="utf-8").splitlines()[:3]
        assert head[0].startswith("-- SPDX-FileCopyrightText: "), name
        assert head[2] == "-- SPDX-License-Identifier: AGPL-3.0-or-later", name


def test_only_staging_reads_source_schemas():
    for name in GAS_FILES:
        reads_source = any(schema in sql_text(name) for schema in SOURCE_SCHEMAS)
        assert reads_source == (name == "20_gas_storage_staging.sql"), name


def test_idempotent_and_non_destructive():
    for name in GAS_FILES:
        text = sql_text(name).lower()
        assert "create schema if not exists radar" in text, name
        assert not re.search(r"\b(drop|truncate|delete|insert|update|grant|alter)\b", text), name
        for statement in re.findall(r"create\s+[^;]*?\b(?:view|index|table)\b(?:\s+if\s+not\s+exists)?", text):
            assert "or replace" in statement or "if not exists" in statement, (name, statement)


def test_objects_are_created_before_use():
    """Each file only uses radar objects created by itself or by an earlier file."""
    known = set()
    for name in GAS_FILES:
        text = sql_text(name)
        created_here = {obj.lower() for obj in CREATED.findall(text)}
        used = {obj.lower() for obj in re.findall(r"radar\.\w+", text)}
        missing = used - created_here - known
        assert not missing, (name, missing)
        known |= created_here


def test_dashboard_uses_only_ported_objects():
    dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
    assert dashboard["uid"] == "radar3-gas"
    sql = json.dumps(dashboard)
    used = {obj.lower() for obj in re.findall(r"radar\.\w+", sql)}
    assert used <= set(created_objects()), used - set(created_objects())
    for uid in re.findall(r'"datasource": \{[^}]*"uid": "([^"]+)"', sql):
        assert uid in ("P6EAA63344BCC9F38", "-- Grafana --"), uid


def test_dashboard_time_filter_and_reach_gaps():
    dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
    sql = {panel["id"]: panel["targets"][0]["rawSql"] for panel in dashboard["panels"] if panel.get("targets")}
    assert "$__timeFilter(day)" in sql[101]  # the historic median band follows the dashboard time range
    # least() ignores NULL: without the guard, days without reach would be drawn at the cap
    for column in ("e.reach_days", "e.reach_days_capacity"):
        assert f"case when {column} is not null then least({column}, " in sql[23]
