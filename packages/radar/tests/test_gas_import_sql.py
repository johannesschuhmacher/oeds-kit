# SPDX-FileCopyrightText: Frederik Eickenbusch
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Static checks of the gas import routes / origin SQL and dashboard (no database needed)."""

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SQL_FILE = ROOT / "packages/radar/sql/gas_import_routes.sql"
ORIGIN_SQL = ROOT / "packages/radar/sql/gas_origin.sql"
DASHBOARDS = ROOT / "deploy/data/provisioning/grafana/dashboards/Teamprojekt/Dashboard"


def sql_text(path=SQL_FILE):
    return re.sub(r"--[^\n]*", "", path.read_text(encoding="utf-8")).lower()


@pytest.mark.parametrize("path", [SQL_FILE, ORIGIN_SQL], ids=lambda p: p.name)
def test_idempotent_and_non_destructive(path):
    text = sql_text(path)
    assert "create schema if not exists radar" in text
    assert not re.search(r"\b(drop|truncate|delete|insert|update|grant|alter)\b", text)
    for statement in re.findall(
        r"create\s+[^;(]*?\b(?:view|function|table)\b(?:\s+if\s+not\s+exists)?", text
    ):
        assert "or replace" in statement or "if not exists" in statement, statement


@pytest.mark.parametrize(
    "file, uid",
    [
        ("gas_import_routes.json", "radar-gas-import-routes"),
        ("gas_origin.json", "radar-gas-origin"),
    ],
)
def test_dashboard_uses_only_objects_from_these_files(file, uid):
    created = set(
        re.findall(
            r"create\s+(?:or\s+replace\s+)?(?:view|function|table)\s+(?:if\s+not\s+exists\s+)?(radar\.\w+)",
            sql_text() + sql_text(ORIGIN_SQL),
        )
    )
    raw = (DASHBOARDS / file).read_text(encoding="utf-8")
    dashboard = json.loads(raw)
    assert dashboard["uid"] == uid
    used = {obj.lower() for obj in re.findall(r"radar\.\w+", raw)}
    assert used and used <= created, used - created
    for ds_uid in re.findall(r'"uid": "([^"]+)"', json.dumps(dashboard["panels"])):
        assert ds_uid == "P6EAA63344BCC9F38", ds_uid


def test_every_entsog_country_key_has_a_location():
    """Country keys on cross-border routes in entsog.interconnections (VM, 2026-12-23)."""
    keys = (
        "AL AT BA BE BG BY CH CZ DE DK DZ EE ES FI FR GR HR HU IE IT LT LU LV LY MA MD MK "
        "NL NO PL PT RO RS RU SI SK SM TR UA UK"
    ).split()
    located = set(re.findall(r"\('([A-Z]{2})',", SQL_FILE.read_text(encoding="utf-8")))
    assert set(keys) <= located, set(keys) - located
