# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from crawler_admin.source_status import (
    Run,
    failed_follow_up,
    failure_reason,
    log_text,
    read_runs,
    source_status,
)

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
CONFIG = {
    "default": {"enable": False, "schedule": "0 4 * * *"},
    "smard": {"enable": True},
    "entsoe_api": {"jobs": {
        "daily": {"enable": True, "schedule": "0 4 * * *"},
        "weekly": {"enable": True, "schedule": "0 5 * * 0"},
        "by_hand": {},
    }},
}


def run(hours_ago: float, status: str, job: str = "default") -> Run:
    return Run(job, NOW - timedelta(hours=hours_ago), status, Path())


@pytest.mark.parametrize(("runs", "access_missing", "state"), [
    ([run(8, "succeeded")], False, "ok"),
    ([run(8, "failed"), run(32, "succeeded")], False, "failed"),
    ([run(0.1, "running"), run(8, "failed")], False, "failed"),
    ([run(32, "succeeded")], False, "overdue"),
    ([], False, "waiting"),
    ([run(8, "succeeded")], True, "no access"),
])
def test_state_of_a_source_with_one_run(runs, access_missing, state):
    assert source_status(CONFIG, "smard", runs, access_missing, NOW).state == state


def test_a_failed_run_is_not_hidden_by_another_run_that_succeeded():
    runs = [run(8, "succeeded", "daily"), run(31, "failed", "weekly")]

    status = source_status(CONFIG, "entsoe_api", runs, False, NOW)

    assert status.state == "failed"
    assert status.problem.job == "weekly"
    assert status.next_run == datetime(2026, 12, 22, 4, 0, tzinfo=UTC)


def test_failed_log_gives_step_and_reason_without_keys(tmp_path):
    logs = tmp_path / "logs" / "runs"
    logs.mkdir(parents=True)
    (logs / "mastr-default-20261221-070000.log").write_text(
        "# mastr:default started 2026-12-21 07:00:00\n"
        "[2026-12-21 07:00:01] INFO     requests: GET https://example.org/v2?api_key=abc123&offset=0\n"
        "# post-run: oeds-post refresh map\n"
        "oeds-post: error: unknown command: refresh map\n"
        "# finished: failed\n",
        encoding="utf-8",
    )

    [failed] = read_runs(tmp_path, {})["mastr"]

    assert failed.status == "failed"
    assert failed_follow_up(failed) == "oeds-post refresh map"
    assert failure_reason(failed) == "oeds-post: error: unknown command: refresh map"
    assert "abc123" not in log_text(failed)
    assert "api_key=***&offset=0" in log_text(failed)
