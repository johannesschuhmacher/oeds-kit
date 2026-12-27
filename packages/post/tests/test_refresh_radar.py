# SPDX-FileCopyrightText: Frederik Eickenbusch
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import re
from pathlib import Path

from scripts.refresh_radar import VIEWS

SQL_DIR = Path(__file__).resolve().parents[3] / "packages/radar/sql"
SQL = re.sub(
    r"--[^\n]*",
    "",
    "\n".join(
        path.read_text(encoding="utf-8") for path in sorted(SQL_DIR.glob("*.sql"))
    ),
)
# In creation order: a view can only read views created before it.
CREATED = re.findall(
    r"create\s+materialized\s+view\s+(?:if\s+not\s+exists\s+)?radar\.(\w+)",
    SQL,
    re.IGNORECASE,
)


def test_every_materialized_view_is_in_exactly_one_group():
    listed = [view for views in VIEWS.values() for view in views]
    assert sorted(listed) == sorted(CREATED), (
        "update VIEWS in packages/post/scripts/refresh_radar.py"
    )


def test_views_are_refreshed_in_creation_order():
    for group, views in VIEWS.items():
        assert list(views) == [view for view in CREATED if view in views], group


def test_every_view_has_the_unique_index_for_concurrently():
    for view in CREATED:
        assert re.search(
            rf"create\s+unique\s+index\s+(?:if\s+not\s+exists\s+)?\w+\s+on\s+radar\.{view}\b",
            SQL,
            re.IGNORECASE,
        ), view
