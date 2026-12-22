# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""State of each data source, from the scheduler's run logs and the configuration."""

import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from cron_converter import Cron
from oeds_scheduler_ui.runtime import last_log_line

from crawler_admin.runtime_service import (
    SCHEDULER_LOG_FOOTER,
    running_crawlers,
    tail_log_lines,
)
from crawler_admin.settings_form import effective

# A run may wait for free slots or a long run before it; only then it is overdue.
OVERDUE_AFTER = timedelta(hours=2)
RUN_LOG_NAME = re.compile(r"(\w+)-(.+)-(\d{8}-\d{6})")
SECRET_IN_LOG = re.compile(r"((?:api_?key|token|password|secret)[\"']?\s*[=:]\s*[\"']?)[^\s&\"',)]+", re.IGNORECASE)


@dataclass(frozen=True)
class Run:
    job: str
    started: datetime
    status: str  # "succeeded", "failed", "skipped", "running" or "interrupted"
    path: Path

    @property
    def has_failed(self) -> bool:
        return self.status in {"failed", "interrupted"}

    @property
    def duration(self) -> timedelta:
        return datetime.fromtimestamp(self.path.stat().st_mtime, UTC) - self.started


@dataclass
class SourceStatus:
    state: str  # "ok", "failed", "no access", "overdue", "waiting" or "off"
    last_success: datetime | None = None
    next_run: datetime | None = None
    problem: Run | None = None  # the failed run
    running: Run | None = None
    runs: list[Run] = field(default_factory=list)  # newest first

    @property
    def is_problem(self) -> bool:
        return self.state in {"failed", "no access", "overdue"}


def read_runs(root: Path, config: dict[str, Any], crawler: str = "") -> dict[str, list[Run]]:
    """Runs of all crawlers or of one, newest first.

    File names carry the scheduler's local time; the admin runs in the same time zone.
    """

    runs: dict[str, list[Run]] = {}
    for path in (root / "logs" / "runs").glob(f"{crawler}-*.log" if crawler else "*.log"):
        match = RUN_LOG_NAME.fullmatch(path.stem)
        if match is None:
            continue
        crawler, job, started = match.groups()
        last_line = last_log_line(path) or ""
        finished = last_line.startswith(SCHEDULER_LOG_FOOTER)
        runs.setdefault(crawler, []).append(Run(
            job,
            datetime.strptime(started, "%Y%m%d-%H%M%S").astimezone(UTC),
            last_line.removeprefix(SCHEDULER_LOG_FOOTER) if finished else "running",
            path,
        ))
    for crawler_runs in runs.values():
        crawler_runs.sort(key=lambda run: run.started, reverse=True)

    # A log without a result belongs to a run that is active or that died with its container.
    unfinished = [name for name, items in runs.items() if any(run.status == "running" for run in items)]
    if unfinished:
        active = running_crawlers((config.get("default") or {}).get("database_uri"), unfinished)
        for name in unfinished:
            runs[name] = [
                replace(run, status="interrupted")
                if run.status == "running" and (index > 0 or (active is not None and name not in active))
                else run
                for index, run in enumerate(runs[name])
            ]
    return runs


def next_run(schedule: Any, after: datetime) -> datetime | None:
    try:
        return Cron(schedule).schedule(after).next()
    except Exception:  # cron_converter raises plain exceptions for invalid expressions
        return None


def source_status(
    config: dict[str, Any], crawler: str, runs: list[Run], access_missing: bool, now: datetime
) -> SourceStatus:
    jobs = [
        job for job in (config[crawler].get("jobs") or [None])
        if effective(config, crawler, job, "enable") is True
    ]
    status = SourceStatus("off", runs=runs)
    status.running = next((run for run in runs[:1] if run.status == "running"), None)
    status.last_success = next((run.started for run in runs if run.status == "succeeded"), None)
    if not jobs:
        return status

    status.state = "ok" if status.last_success else "waiting"
    overdue = False
    for job in jobs:
        schedule = effective(config, crawler, job, "schedule")
        upcoming = next_run(schedule, now)
        if upcoming and (status.next_run is None or upcoming < status.next_run):
            status.next_run = upcoming
        job_runs = [run for run in runs if run.job == (job or "default")]
        if not job_runs:
            continue
        due = next_run(schedule, job_runs[0].started)
        overdue |= due is not None and due + OVERDUE_AFTER < now and job_runs[0].status != "running"
        latest = next((run for run in job_runs if run.status == "succeeded" or run.has_failed), None)
        if latest and latest.has_failed:
            status.problem = latest
    if access_missing:
        status.state = "no access"
    elif status.problem:
        status.state = "failed"
    elif overdue:
        status.state = "overdue"
    return status


def log_text(run: Run, lines: int = 300) -> str:
    """End of a run log. Request URLs in it can hold keys, so those are masked."""

    return SECRET_IN_LOG.sub(r"\1***", "\n".join(tail_log_lines(run.path, lines)))


def failed_follow_up(run: Run) -> str | None:
    """The follow-up command that failed after the data were loaded, if that was the cause."""

    steps = re.findall(r"^# post-run: (.+)$", log_text(run), re.MULTILINE)
    return steps[-1] if steps else None


def failure_reason(run: Run) -> str:
    """The last message of a failed run, without time stamp and logger name."""

    lines = [line.strip() for line in log_text(run, 50).splitlines()]
    lines = [line for line in lines if line and not line.startswith("#")]
    reason = next((line for line in reversed(lines) if "error" in line.lower()), lines[-1] if lines else "")
    reason = re.sub(r"^\[[^\]]+\]\s+[A-Z]+\s+\S+:\s*", "", reason)
    return reason if len(reason) <= 200 else reason[:199] + "…"
