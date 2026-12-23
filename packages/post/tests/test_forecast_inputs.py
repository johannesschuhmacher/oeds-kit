# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import re
from pathlib import Path

from oeds_price_forecast import INPUT_SCHEMAS


def test_input_schemas_match_the_queries_of_the_forecast():
    script = Path(__file__).parents[1] / "scripts" / "run_price_forecast.py"
    read = set(re.findall(r"(?:FROM|JOIN) ([a-z_]+)\.", script.read_text(encoding="utf-8")))

    assert set(INPUT_SCHEMAS) == read - {"information_schema"}
