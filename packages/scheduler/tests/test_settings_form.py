# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from pathlib import Path

import yaml
from crawler_admin.settings_form import (
    access_status,
    apply_changes,
    save_access,
    save_changes,
)

CONFIG = """\
default:
  enable: false
  schedule: 0 4 * * *
entsoe_api:
  enable: false
  schema_name: entsoe_api
  # keep this comment
  lookback_days: 14
  jobs:
    versions:
      enable: false
      schedule: 30 8 * * *
      country_codes:
      - FR
      - BE
"""


def write_config(root: Path) -> Path:
    path = root / "CRAWLER_CONFIG.yml"
    path.write_text(CONFIG, encoding="utf-8")
    return path


def test_changes_touch_only_the_given_settings_and_keep_comments():
    text = apply_changes(CONFIG, "entsoe_api", {
        ("lookback_days",): 7,
        ("jobs", "versions", "enable"): True,
        ("jobs", "versions", "country_codes"): ["FR", "NL"],
    })

    expected = yaml.safe_load(CONFIG)
    expected["entsoe_api"]["lookback_days"] = 7
    expected["entsoe_api"]["jobs"]["versions"].update(enable=True, country_codes=["FR", "NL"])
    assert yaml.safe_load(text) == expected
    assert "# keep this comment" in text


def test_invalid_schedule_is_not_saved(tmp_path):
    path = write_config(tmp_path)

    errors = save_changes(tmp_path, CONFIG, "entsoe_api", {("jobs", "versions", "enable"): True,
                                                         ("jobs", "versions", "schedule"): "99 8 * * *"})

    assert errors
    assert path.read_text(encoding="utf-8") == CONFIG


def test_a_change_made_by_someone_else_is_not_overwritten(tmp_path):
    path = write_config(tmp_path)
    other = CONFIG.replace("lookback_days: 14", "lookback_days: 30")
    path.write_text(other, encoding="utf-8")

    assert save_changes(tmp_path, CONFIG, "entsoe_api", {("lookback_days",): 7})
    assert path.read_text(encoding="utf-8") == other


def test_template_values_count_as_missing_access(tmp_path):
    env = tmp_path / ".env"
    env.write_text('ENTSOE_API_KEY="your_security_token"\nOTHER="x"\n', encoding="utf-8")
    assert access_status(env, "entsoe_api") == {"ENTSOE_API_KEY": False}

    save_access(env, {"ENTSOE_API_KEY": "a'b c#d"})

    assert access_status(env, "entsoe_api") == {"ENTSOE_API_KEY": True}
    assert 'OTHER="x"' in env.read_text(encoding="utf-8")
