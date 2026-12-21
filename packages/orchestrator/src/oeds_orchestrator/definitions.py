# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Code location for ``dagster dev -m oeds_orchestrator.definitions``."""

import os
from pathlib import Path

from oeds_orchestrator.crawler_jobs import build_definitions

defs = build_definitions(
    Path(os.environ.get("OEDS_CRAWLER_CONFIG", "CRAWLER_CONFIG.yml")).resolve()
)
