# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import shlex
import sys
from pathlib import Path

import dagster as dg
import pytest

from oeds_orchestrator import crawler_jobs

CRAWL_STUB = """\
import os, sys
print("stub crawl", sys.argv[1:])
sys.exit(int(os.environ["OEDS_TEST_EXIT_CODE"]))
"""

CONFIG = """\
default:
  db_uri: postgresql://unused
stub:
  enabled: true
  schedule: "10 * * * *"
  jobs:
    hourly: {}
    weekly:
      enabled: false
      schedule: "0 4 * * 0"
other:
  enabled: false
not_installed:
  enabled: true
"""


@pytest.fixture
def config_path(tmp_path, monkeypatch):
    stub = tmp_path / "crawl_stub.py"
    stub.write_text(CRAWL_STUB, encoding="utf-8")
    monkeypatch.setenv(
        "OEDS_CRAWL_COMMAND", shlex.join([Path(sys.executable).as_posix(), stub.as_posix()])
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(crawler_jobs, "known_crawler_names", lambda: ("other", "stub"))
    path = tmp_path / "CRAWLER_CONFIG.yml"
    path.write_text(CONFIG, encoding="utf-8")
    return path


def test_every_installed_job_gets_a_stopped_schedule(config_path):
    defs = crawler_jobs.build_definitions(config_path)

    jobs = {job.name for job in defs.resolve_all_job_defs()}
    assert {"stub__hourly", "stub__weekly", "other"} <= jobs
    assert "not_installed" not in jobs

    schedules = {schedule.name: schedule for schedule in defs.schedules}
    assert set(schedules) == {"stub__hourly_schedule", "stub__weekly_schedule"}
    assert schedules["stub__weekly_schedule"].cron_schedule == "0 4 * * 0"
    assert all(
        s.default_status == dg.DefaultScheduleStatus.STOPPED for s in schedules.values()
    )


@pytest.mark.parametrize("exit_code, success", [(0, True), (3, True), (1, False)])
def test_run_follows_crawler_exit_code(config_path, monkeypatch, exit_code, success):
    monkeypatch.setenv("OEDS_TEST_EXIT_CODE", str(exit_code))
    plan = next(
        p for p in crawler_jobs.crawler_plans(
            {"default": {"db_uri": "unused"}, "stub": {"enabled": True}}, {"stub"}
        )
    )
    # No database: the advisory lock is skipped.
    job = crawler_jobs.crawler_job(plan, config_path, database_uri=None)

    result = job.execute_in_process(raise_on_error=False)

    assert result.success is success
    run_logs = list((config_path.parent / "logs" / "runs").glob("stub-default-*.log"))
    assert len(run_logs) == 1
