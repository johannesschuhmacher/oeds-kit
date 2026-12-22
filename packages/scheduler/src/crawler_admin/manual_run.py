# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Start one run of a source by hand, exactly as the scheduler would run it."""

import threading
from pathlib import Path
from typing import Any

from oeds_scheduler_ui.locks import CrawlerLock, lock_engine
from oeds_scheduler_ui.planner import (
    apply_default_config,
    expand_crawler_job_configs,
    job_plan,
)
from oeds_scheduler_ui.runtime import CrawlerJobRunner
from sqlalchemy.exc import SQLAlchemyError

from crawler_admin.config_service import get_config_path


def start_run(root: Path, config: dict[str, Any], crawler: str, job: str | None) -> str | None:
    """Start the run in the background; returns the reason if it cannot start.

    It takes the scheduler's lock, so a source never runs twice at the same time,
    and writes the same kind of log under ``logs/runs``.
    """

    section = apply_default_config(config)[crawler]
    job_config = next(
        item for item in expand_crawler_job_configs(crawler, section) if item.job_name == (job or "default")
    )
    database_uri = job_config.config.get("database_uri") or job_config.config.get("db_uri")
    if not database_uri:
        return "The configuration has no database address."
    try:
        plan = job_plan(job_config)
        lock = CrawlerLock.try_acquire(lock_engine(database_uri), crawler)
    except ValueError as exc:
        return str(exc)
    except SQLAlchemyError:
        return "The database cannot be reached."
    if lock is None:
        return "This source is being loaded right now."

    runner = CrawlerJobRunner(get_config_path(root), logs_dir=root / "logs")

    def run() -> None:
        try:
            runner.run(plan)
        finally:
            lock.release()

    threading.Thread(target=run, daemon=True, name=f"manual-run-{plan.job_id}").start()
    return None
