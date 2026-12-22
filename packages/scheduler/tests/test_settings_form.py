# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from pathlib import Path

import yaml
from crawler.common.local_env import run_environment
from crawler_admin.settings_form import (
    MAIL_VARIABLES,
    access_status,
    apply_changes,
    mail_settings,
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


def test_mail_settings_in_env_go_before_the_yaml_file(tmp_path, monkeypatch):
    for name in MAIL_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / ".env"
    env.write_text('OEDS_EMAIL_TOADDRS="a@example.org"\n', encoding="utf-8")
    config = {"default": {"email": {"toaddrs": ["old@example.org"], "mailhost": "smtp.example.org"}}}

    settings = mail_settings(config, env)

    assert settings["OEDS_EMAIL_TOADDRS"] == "a@example.org"
    assert settings["OEDS_EMAIL_MAILHOST"] == "smtp.example.org"


def test_a_run_gets_the_saved_key_but_keeps_the_installation_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("EIA_API_KEY", "old")
    monkeypatch.setenv("OEDS_DB_HOST", "open-data")
    (tmp_path / "crawler").mkdir()
    (tmp_path / "crawler" / ".env").write_text('EIA_API_KEY="new"\nOEDS_DB_HOST="x"\n', encoding="utf-8")

    environment = run_environment(tmp_path)

    assert environment["EIA_API_KEY"] == "new"
    assert environment["OEDS_DB_HOST"] == "open-data"
