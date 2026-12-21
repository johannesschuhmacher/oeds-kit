# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Dagster definitions for the crawler jobs in ``CRAWLER_CONFIG.yml``.

Every configured crawler job, enabled or not, becomes one Dagster job; jobs
with a ``schedule`` also get a Dagster schedule. A run executes the
scheduler's ``CrawlerJobRunner`` (an ``oeds-crawl`` subprocess plus the
post-run commands) under the same PostgreSQL advisory lock as the scheduler
daemon and the admin UI, so Dagster can run next to them without starting one
crawler twice at the same time.

All schedules start stopped. Switch one on in the Dagster UI only after
disabling the job in the old scheduler (``enable: false``), otherwise the
crawler runs twice.
"""

import logging
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import dagster as dg

from oeds_orchestrator.data_map import build_assets, build_check, build_sensor
from oeds_scheduler_ui.config import load_scheduler_config
from oeds_scheduler_ui.factory import known_crawler_names
from oeds_scheduler_ui.locks import CrawlerLock, lock_engine
from oeds_scheduler_ui.planner import (
    SchedulerJobPlan,
    apply_default_config,
    expand_crawler_job_configs,
    job_plan,
)
from oeds_scheduler_ui.runtime import CrawlerJobRunner

logger = logging.getLogger(__name__)

# The old scheduler reads cron expressions in the container's local time (UTC).
SCHEDULE_TIMEZONE = "UTC"
# A run whose crawler is busy elsewhere waits up to two hours for the lock.
LOCK_RETRY_SECONDS = 60
LOCK_MAX_RETRIES = 120
# The run log is copied to the op's stdout so the Dagster UI shows it; very
# long logs are cut to their end.
MAX_LOG_CHARS = 2_000_000


def dagster_job_name(plan: SchedulerJobPlan) -> str:
    """``smard`` for a default job, ``entsoe__prices`` for a named job."""

    return re.sub(r"[^A-Za-z0-9_]", "_", plan.display_name.replace(":", "__"))


def crawler_plans(raw_config: Mapping[str, Any], known: set[str]) -> list[SchedulerJobPlan]:
    """Plans for every job of every installed crawler, enabled or not."""

    plans = []
    for crawler_name, crawler_config in apply_default_config(raw_config).items():
        if crawler_name == "default" or crawler_name not in known:
            continue
        if not isinstance(crawler_config, Mapping):
            continue
        for job_config in expand_crawler_job_configs(crawler_name, crawler_config):
            try:
                plans.append(job_plan(job_config))
            except ValueError as exc:
                logger.warning("Skipping %s: %s", job_config.job_id, exc)
    return plans


def crawler_job(
    plan: SchedulerJobPlan, config_path: Path, database_uri: str | None
) -> dg.JobDefinition:
    name = dagster_job_name(plan)

    @dg.op(name=f"{name}_run")
    def run_crawler(context: dg.OpExecutionContext) -> dg.Output:
        lock = None
        if database_uri:
            lock = CrawlerLock.try_acquire(lock_engine(database_uri), plan.crawler_name)
            if lock is None:
                context.log.info(f"{plan.crawler_name} is running elsewhere; waiting for its lock")
                raise dg.RetryRequested(
                    max_retries=LOCK_MAX_RETRIES, seconds_to_wait=LOCK_RETRY_SECONDS
                )
        try:
            result = CrawlerJobRunner(config_path).run(plan)
        finally:
            if lock is not None:
                lock.release()

        log_text = result.log_path.read_text(encoding="utf-8", errors="replace")
        sys.stdout.write(log_text[-MAX_LOG_CHARS:])
        sys.stdout.flush()

        metadata = {
            "status": result.status,
            "duration_seconds": round(result.duration_seconds, 1),
            "log": dg.MetadataValue.path(str(result.log_path)),
        }
        if result.status == "failed":
            failed_post_runs = [r.command for r in result.post_run_results if not r.success]
            description = result.error or "post-run command failed: " + ", ".join(failed_post_runs)
            raise dg.Failure(description=description, metadata=metadata)
        if result.status == "skipped":
            context.log.warning(f"skipped: {result.error}")
        return dg.Output(result.status, metadata=metadata)

    @dg.job(
        name=name,
        description=f"oeds-crawl {plan.crawler_name}"
        + ("" if plan.job_name == "default" else f" --job {plan.job_name}"),
        # dagster.yaml limits runs to one per crawler tag.
        tags={"crawler": plan.crawler_name},
    )
    def job() -> None:
        run_crawler()

    return job


def build_definitions(config_path: Path) -> dg.Definitions:
    raw_config = load_scheduler_config(config_path)
    default_config = raw_config.get("default") or {}
    database_uri = default_config.get("database_uri") or default_config.get("db_uri")

    jobs = []
    schedules = []
    for plan in crawler_plans(raw_config, set(known_crawler_names())):
        job = crawler_job(plan, config_path, database_uri)
        jobs.append(job)
        if plan.schedule:
            schedules.append(
                dg.ScheduleDefinition(
                    name=f"{job.name}_schedule",
                    job=job,
                    cron_schedule=plan.schedule,
                    execution_timezone=SCHEDULE_TIMEZONE,
                    default_status=dg.DefaultScheduleStatus.STOPPED,
                )
            )
    return dg.Definitions(
        jobs=jobs,
        schedules=schedules,
        assets=build_assets(),
        asset_checks=[build_check(database_uri)] if database_uri else [],
        sensors=[build_sensor(database_uri)] if database_uri else [],
    )
