# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import threading

from crawler_admin import manual_run

CONFIG = {
    "default": {"enable": False, "schedule": "0 4 * * *", "database_uri": "postgresql://db/x"},
    "entsoe_api": {"lookback_days": 14, "jobs": {"daily": {"lookback_days": 2}}},
}


def test_manual_run_uses_the_job_and_releases_the_lock(tmp_path, monkeypatch):
    started, released = [], threading.Event()

    class Lock:
        def release(self):
            released.set()

    monkeypatch.setattr(manual_run.CrawlerLock, "try_acquire", lambda engine, crawler: Lock())
    monkeypatch.setattr(manual_run.CrawlerJobRunner, "run", lambda self, plan: started.append(plan))

    assert manual_run.start_run(tmp_path, CONFIG, "entsoe_api", "daily") is None

    assert released.wait(5)
    assert started[0].job_id == "entsoe_api:daily"
    assert started[0].raw_config["lookback_days"] == 2


def test_a_source_that_is_being_loaded_is_not_started_again(tmp_path, monkeypatch):
    monkeypatch.setattr(manual_run.CrawlerLock, "try_acquire", lambda engine, crawler: None)

    assert "right now" in manual_run.start_run(tmp_path, CONFIG, "entsoe_api", "daily")
