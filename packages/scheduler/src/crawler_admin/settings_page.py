# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Overview and settings of the data sources without YAML, built with NiceGUI.

Part of the admin UI: ``/sources`` next to the older pages below ``/admin``.
"""

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import FastAPI
from nicegui import ui
from nicegui.run import io_bound

from crawler_admin.app import (
    SCHEDULER_WEEKDAY_OPTIONS,
    _parse_schedule_into_form_state,
    _resolve_scheduler_schedule,
    _send_test_email,
)
from crawler_admin.config_service import (
    get_repo_root,
    parse_yaml_text,
    read_config_text,
)
from crawler_admin.data_flow import flowchart, forecast_is_on, read_dashboards
from crawler_admin.manual_run import start_run
from crawler_admin.settings_form import (
    ACCESS,
    MAIL_VARIABLES,
    SettingPath,
    access_status,
    editable_fields,
    effective,
    field_kind,
    field_label,
    mail_settings,
    save_access,
    save_changes,
    source_name,
    sources_by_topic,
)
from crawler_admin.source_status import (
    Run,
    SourceStatus,
    failed_follow_up,
    failure_reason,
    log_text,
    next_run,
    read_runs,
    source_status,
)

LOCAL_TZ = ZoneInfo("Europe/Berlin")
MODES = {"hourly": "Hourly", "daily": "Daily", "weekly": "Weekly", "advanced": "Other"}
WEEKDAYS = {option["value"]: option["label"][:3] for option in SCHEDULER_WEEKDAY_OPTIONS}
STRIP_DAYS = 7
# Green and red only ever mean "loaded" and "failed"; controls are blue-grey.
CONTROL, OK, FAILED = "#24476b", "#2f7d4f", "#c0321f"
COLUMNS = "grid grid-cols-[1fr_7rem] md:grid-cols-[1fr_11rem_10rem_8rem] gap-x-6 items-center px-2"


# --- text -------------------------------------------------------------------

def ago(moment: datetime, now: datetime) -> str:
    minutes = int((now - moment).total_seconds() // 60)
    if minutes < 2:
        return "just now"
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 48 * 60:
        return f"{round(minutes / 60)} h ago"
    return f"{round(minutes / 60 / 24)} days ago"


def clock(moment: datetime, now: datetime) -> str:
    """Local time, with the day only if it is not today."""

    local, today = moment.astimezone(LOCAL_TZ), now.astimezone(LOCAL_TZ).date()
    if local.date() == today:
        return f"{local:%H:%M}"
    if local.date() == today + timedelta(days=1):
        return f"tomorrow {local:%H:%M}"
    return f"{local:%a %d %b, %H:%M}"


def next_run_text(schedule: str) -> str:
    """The scheduler works in UTC; people read local time."""

    run = next_run(schedule, datetime.now(UTC))
    if run is None:
        return "This is not a valid schedule."
    return f"Next run: {run.astimezone(LOCAL_TZ):%a %d %b, %H:%M} (Berlin time)"


def problem_text(status: SourceStatus, now: datetime) -> str:
    if status.state == "failed" and status.problem.status == "interrupted":
        return f"The run {ago(status.problem.started, now)} was interrupted, for example by a restart."
    if status.state == "failed":
        when, step = ago(status.problem.started, now), failed_follow_up(status.problem)
        if step:
            return f"The data were loaded {when}, but the follow-up step “{step}” failed."
        return f"Failed {when}: {failure_reason(status.problem)}"
    if status.state == "no access":
        return "The access data are missing, so nothing can be loaded."
    return "A scheduled run did not start. Check whether the scheduler is running."


def short_status(status: SourceStatus, now: datetime) -> str:
    if status.running:
        return "Loading now"
    if status.state in {"off", "no access", "failed"}:
        return status.state.capitalize()
    return ago(status.last_success, now) if status.last_success else "Not yet"


# --- shared parts -----------------------------------------------------------

def page_frame(width: str = "max-w-5xl"):
    ui.colors(primary=CONTROL)
    ui.query("body").classes("bg-white text-gray-900").style("font-family: system-ui, sans-serif")
    return ui.column().classes(f"w-full {width} mx-auto px-2 md:px-6 pb-24 gap-0")


def day_strip(runs: list[Run], now: datetime) -> None:
    """One cell per day: the day's last result; details as tooltip."""

    today = now.astimezone(LOCAL_TZ).date()
    with ui.row().classes("gap-1 flex-nowrap"):
        for offset in reversed(range(STRIP_DAYS)):
            day = today - timedelta(days=offset)
            results = [
                run.has_failed for run in runs
                if run.started.astimezone(LOCAL_TZ).date() == day and (run.status == "succeeded" or run.has_failed)
            ]
            cell = ui.element("div").classes(
                "w-5 h-5 rounded-sm flex items-center justify-center text-white text-xs font-bold"
            )
            if not results:
                cell.classes("border border-gray-200")
                text = "no run recorded"
            else:
                failed = sum(results)
                cell.style(f"background: {FAILED if results[0] else OK}")
                if results[0]:
                    with cell:
                        ui.label("×")
                text = f"{len(results) - failed} loaded" + (f", {failed} failed" if failed else "")
            with cell:
                ui.tooltip(f"{day:%a %d %b}: {text}")


def nav_link(text: str, target: str) -> None:
    ui.link(text, target).classes("no-underline").style(f"color: {CONTROL}")


def show_log(run: Run) -> None:
    # At page level: the overview refreshes its content every minute.
    with ui.context.client.content, ui.dialog(value=True) as dialog, ui.card().classes("w-full max-w-4xl"):
        with ui.row().classes("w-full items-center justify-between flex-nowrap"):
            ui.label(f"Log of {run.started.astimezone(LOCAL_TZ):%a %d %b, %H:%M}").classes("text-lg font-semibold")
            ui.button(icon="close", on_click=dialog.close).props('flat round dense aria-label="Close"')
        with ui.scroll_area().classes("w-full h-[60vh] bg-gray-50") as area:
            ui.label(log_text(run)).classes("whitespace-pre-wrap break-all font-mono text-xs")
        # The result is at the end of the log.
        ui.timer(0.2, lambda: area.scroll_to(percent=1), once=True)
    dialog.on("hide", dialog.delete)


# --- overview ---------------------------------------------------------------

class OverviewPage:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.search = ""

    def build(self) -> None:
        with page_frame():
            with ui.row().classes("w-full justify-end gap-6 pt-4 px-2 text-sm"):
                nav_link("Data flow", "/data-flow")
                nav_link("Alert mails", "/alert-mails")
                nav_link("Advanced (YAML, gap filling)", "/admin")
            self.content()
        ui.timer(60, lambda: None if self.search else self.content.refresh())

    def filter(self, event) -> None:
        self.search = (event.value or "").lower()
        self.table.refresh()

    @ui.refreshable_method
    def content(self) -> None:
        self.now = datetime.now(UTC)
        config = load_config(self.root)[1]
        self.topics = sources_by_topic(config)
        self.status = all_status(self.root, config, self.now)
        active = [name for name, status in self.status.items() if status.state != "off"]
        problems = [name for name in active if self.status[name].is_problem]

        if not active:
            title = "No data source is switched on yet"
        elif problems:
            title = f"{len(problems)} of {len(active)} data sources need{'s' * (len(problems) == 1)} attention"
        else:
            title = f"All {len(active)} data sources are loading"
        with ui.row().classes("w-full items-end justify-between gap-4 pt-4 pb-6 px-2"):
            with ui.column().classes("gap-1"):
                ui.label(title).classes("text-3xl font-semibold tracking-tight")
                ui.label(
                    "Choose a source below to switch it on." if not active
                    else f"As of {self.now.astimezone(LOCAL_TZ):%H:%M}, Berlin time"
                ).classes("text-gray-600")
            ui.input(placeholder="Find a data source", value=self.search, on_change=self.filter).props(
                'dense outlined clearable aria-label="Find a data source"'
            ).classes("w-64")
        for name in problems:
            self.problem(name)
        self.table()

    def problem(self, name: str) -> None:
        status = self.status[name]
        with ui.row().classes("w-full items-center justify-between gap-4 px-4 py-3 mb-2 bg-red-50 rounded"):
            with ui.column().classes("gap-0 flex-1 min-w-60"):
                ui.label(source_name(name)).classes("font-semibold")
                ui.label(problem_text(status, self.now)).classes("text-sm text-gray-800 break-words")
            with ui.row().classes("gap-1"):
                if status.problem:
                    ui.button("Show log", on_click=lambda: show_log(status.problem)).props("flat no-caps dense")
                ui.button("Open", on_click=lambda: ui.navigate.to(f"/sources/{name}")).props("flat no-caps dense")

    @ui.refreshable_method
    def table(self) -> None:
        shown = {
            topic: [n for n in names if self.search in f"{n} {source_name(n)} {topic}".lower()]
            for topic, names in self.topics.items()
        }
        if not any(shown.values()):
            ui.label("No data source matches.").classes("text-gray-600 px-2 pt-6")
            return
        first = True
        for topic, names in shown.items():
            if not names:
                continue
            with ui.element("div").classes(f"w-full {COLUMNS} pt-8 pb-2 border-b border-gray-300"):
                ui.label(topic).classes("font-semibold")
                if first:
                    self.column_heads()
                first = False
            for name in names:
                self.source_row(name)

    def column_heads(self) -> None:
        today = self.now.astimezone(LOCAL_TZ).date()
        with ui.row().classes("gap-1 flex-nowrap max-md:hidden"):
            for offset in reversed(range(STRIP_DAYS)):
                ui.label(f"{today - timedelta(days=offset):%a}"[:2]).classes(
                    "w-5 text-center text-xs text-gray-500"
                )
        ui.label("Last loaded").classes("text-xs text-gray-500")
        ui.label("Next run").classes("text-xs text-gray-500 max-md:hidden")

    def source_row(self, name: str) -> None:
        status = self.status[name]
        off = status.state == "off"
        with ui.link(target=f"/sources/{name}").classes(
            f"w-full {COLUMNS} py-2 border-b border-gray-100 no-underline hover:bg-gray-50 "
            + ("!text-gray-500" if off else "!text-gray-900")
        ):
            ui.label(source_name(name))
            with ui.element("div").classes("max-md:hidden"):
                if not off:
                    day_strip(status.runs, self.now)
            loaded = ui.label(short_status(status, self.now)).classes("text-sm tabular-nums")
            if status.is_problem:
                loaded.classes("font-semibold").style(f"color: {FAILED}")
            upcoming = clock(status.next_run, self.now) if status.next_run else ""
            ui.label(upcoming).classes("text-sm tabular-nums max-md:hidden")


# --- data flow --------------------------------------------------------------

class DataFlowPage:
    """Which results depend on which source, and what a failure affects."""

    CONFIG = {
        "theme": "base",
        "themeVariables": {
            "fontFamily": "system-ui, sans-serif",
            "fontSize": "15px",
            "lineColor": "#9ca3af",
        },
        "flowchart": {"nodeSpacing": 30, "rankSpacing": 50, "wrappingWidth": 460},
    }

    def __init__(self, root: Path) -> None:
        self.root = root
        self.chart = None

    def build(self) -> None:
        with page_frame("max-w-6xl"):
            with ui.row().classes("pt-6 px-1"):
                nav_link("← All data sources", "/sources")
            ui.label("Data flow").classes("text-3xl font-semibold tracking-tight pt-3 px-1")
            ui.label(
                "Which forecast and Grafana dashboards use which source. Click a source or a dashboard to open it."
            ).classes("text-gray-600 pb-6 px-1")
            # Only the sources can be opened as a whole box, the dashboards by their titles.
            ui.add_css("""
                .data-flow g.node:is([id*=dashboards_], [id*=price_forecast]) { cursor: default !important }
                .data-flow a { color: #24476b; text-decoration: none }
                .data-flow a:hover { text-decoration: underline }
            """)
            self.content = ui.element("div").classes("data-flow w-full overflow-x-auto")
            with self.content:
                ui.spinner(size="lg")
            self.note = ui.label().classes("text-sm text-gray-600 pt-4 px-1")
        ui.timer(60, self.refresh)

    async def refresh(self) -> None:
        text, grafana_reached = await io_bound(self.read)
        if self.chart is None:
            self.content.clear()
            with self.content:
                self.chart = ui.mermaid(text, config=self.CONFIG, on_node_click=self.open).classes("min-w-[56rem]")
        else:
            self.chart.set_content(text)
        self.note.set_text(
            "Sources that no forecast or dashboard uses are not shown. A dashed border means switched off."
            if grafana_reached else "Grafana cannot be reached, so its dashboards are missing here."
        )

    def read(self) -> tuple[str, bool]:
        now = datetime.now(UTC)
        config = load_config(self.root)[1]
        status = all_status(self.root, config, now)
        texts = {name: short_status(item, now) for name, item in status.items()}
        try:
            dashboards, reached = read_dashboards(config), True
        except OSError:
            dashboards, reached = [], False
        return flowchart(status, texts, dashboards, forecast_is_on(config)), reached

    def open(self, event) -> None:
        if event.node_id in load_config(self.root)[1]:
            ui.navigate.to(f"/sources/{event.node_id}")


# --- one source -------------------------------------------------------------

def load_config(root: Path) -> tuple[str, dict[str, Any]]:
    yaml_text = read_config_text(root)
    result = parse_yaml_text(yaml_text)
    if result.data is None:
        raise ValueError(f"CRAWLER_CONFIG.yml: {result.issues[0].message}")
    return yaml_text, result.data


def missing_access(root: Path, crawler: str) -> bool:
    return not all(access_status(root / "crawler" / ".env", crawler).values())


def all_status(root: Path, config: dict[str, Any], now: datetime) -> dict[str, SourceStatus]:
    runs = read_runs(root, config)
    return {
        name: source_status(config, name, runs.get(name, []), missing_access(root, name), now)
        for name in config if name != "default"
    }


class SourcePage:
    """One open settings page: loaded configuration and unsaved changes."""

    def __init__(self, root: Path, crawler: str) -> None:
        self.root = root
        self.crawler = crawler
        self.env_path = root / "crawler" / ".env"
        self.reset()

    def reset(self) -> None:
        self.yaml_text, self.config = load_config(self.root)
        self.changes: dict[SettingPath, Any] = {}
        self.access: dict[str, str] = {}
        self.invalid: set[SettingPath] = set()

    def original(self, path: SettingPath) -> Any:
        job = path[1] if len(path) == 3 else None
        return effective(self.config, self.crawler, job, path[-1])

    def value(self, path: SettingPath) -> Any:
        return self.changes.get(path, self.original(path))

    def change(self, path: SettingPath, value: Any, valid: bool = True) -> None:
        if value == self.original(path):
            self.changes.pop(path, None)
        else:
            self.changes[path] = value
        self.invalid.discard(path) if valid else self.invalid.add(path)
        self.save_bar.refresh()

    def build(self) -> None:
        with page_frame("max-w-3xl"):
            with ui.row().classes("pt-6 px-1"):
                nav_link("← All data sources", "/sources")
            self.content()
        self.save_bar()
        ui.timer(3, self.watch_runs)

    def watch_runs(self) -> None:
        """Show a started or finished run without touching the form."""

        current = [(run.path, run.status) for run in read_runs(self.root, self.config, self.crawler).get(self.crawler, [])]
        if current != self.shown_runs:
            self.header.refresh()
            self.history.refresh()

    async def load_now(self, job: str | None) -> None:
        if self.changes or self.access:
            ui.notify("Save or discard your changes first.", type="warning")
        elif missing_access(self.root, self.crawler):
            ui.notify("Enter the access data first.", type="warning")
        elif reason := await io_bound(start_run, self.root, self.config, self.crawler, job):
            ui.notify(f"Not started: {reason}", type="negative")
        else:
            ui.notify("Started")

    @ui.refreshable_method
    def content(self) -> None:
        self.header()
        with ui.tabs().props("no-caps align=left dense").classes("mt-4 w-full border-b border-gray-200") as tabs:
            settings = ui.tab("Settings")
            history = ui.tab("Runs")
        with ui.tab_panels(tabs, value=settings).props(":animated=false").classes("w-full bg-transparent"):
            with ui.tab_panel(settings).classes("p-0 gap-0"):
                self.settings(self.config[self.crawler])
            with ui.tab_panel(history).classes("p-0 gap-0"):
                self.history()

    @ui.refreshable_method
    def header(self) -> None:
        section = self.config[self.crawler]
        now = datetime.now(UTC)
        runs = read_runs(self.root, self.config, self.crawler).get(self.crawler, [])
        self.shown_runs = [(run.path, run.status) for run in runs]
        status = source_status(self.config, self.crawler, runs, missing_access(self.root, self.crawler), now)
        with ui.row().classes("w-full items-center justify-between gap-4 pt-3 px-1"):
            ui.label(source_name(self.crawler)).classes("text-3xl font-semibold tracking-tight")
            if self.jobs() == [None]:
                button = ui.button("Load now", on_click=lambda: self.load_now(None)).props("outline no-caps")
                if status.running:
                    button.disable()
        if section.get("description"):
            ui.label(section["description"]).classes("text-gray-600 px-1")
        with ui.row().classes("w-full items-center justify-between gap-4 pt-4 px-1"):
            if status.running:
                ui.label(f"Loading since {clock(status.running.started, now)}.")
            elif status.is_problem:
                ui.label(problem_text(status, now)).classes("flex-1 min-w-60 break-words").style(f"color: {FAILED}")
            else:
                ui.label(self.state_text(status, now))
            if runs or status.state != "off":
                day_strip(runs, now)

    def jobs(self) -> list[str | None]:
        """Named runs, or ``[None]`` for a source with a single run."""

        return list(self.config[self.crawler].get("jobs") or {}) or [None]

    def state_text(self, status: SourceStatus, now: datetime) -> str:
        if status.state == "off":
            return "This source is switched off."
        loaded = f"Loaded {ago(status.last_success, now)}." if status.last_success else "Not loaded yet."
        return loaded + (f" Next run {clock(status.next_run, now)}." if status.next_run else "")

    @ui.refreshable_method
    def history(self) -> None:
        now = datetime.now(UTC)
        runs = read_runs(self.root, self.config, self.crawler).get(self.crawler, [])
        if not runs:
            ui.label("No runs recorded yet.").classes("text-gray-600 pt-6 px-1")
        several = len({run.job for run in runs}) > 1
        for run in runs[:30]:
            seconds = int(run.duration.total_seconds())
            took = f"{seconds} s" if seconds < 120 else f"{seconds // 60} min"
            with ui.row().classes("w-full items-center justify-between py-1 px-1 border-b border-gray-100 flex-nowrap"):
                ui.label(clock(run.started, now)).classes("w-36 tabular-nums")
                if several:
                    ui.label(run.job.replace("_", " ").capitalize()).classes("flex-1")
                result = ui.label({"succeeded": "Loaded"}.get(run.status, run.status.capitalize())).classes("w-20")
                if run.has_failed:
                    result.classes("font-semibold").style(f"color: {FAILED}")
                ui.label("" if run.status == "running" else took).classes("w-16 text-right tabular-nums text-gray-600")
                ui.button("Log", on_click=lambda r=run: show_log(r)).props("flat no-caps dense")

    def settings(self, section: dict[str, Any]) -> None:
        if self.crawler in ACCESS:
            self.access_section()
        jobs = self.jobs()
        fields, yaml_only = editable_fields(section)
        if jobs == [None]:
            heading("Schedule")
            self.run_controls(None)
            if fields:
                heading("What to load")
        else:
            heading("Runs", "This source has several runs, each with its own schedule.")
            for job in jobs:
                self.job_panel(job, yaml_only)
            if fields:
                heading("For all runs", "A run can have its own value, which then wins.")
        for key in fields:
            self.setting((key,))
        if yaml_only:
            names = ", ".join(dict.fromkeys(field_label(key)[0] for key in yaml_only))
            with ui.row().classes("text-sm text-gray-600 pt-6 px-1 gap-1"):
                ui.label(f"Set in the YAML editor: {names}.")
                nav_link("Open the editor", "/admin/editor")

    def job_panel(self, job: str, yaml_only: list[str]) -> None:
        section = self.config[self.crawler]["jobs"][job] or {}
        fields, job_yaml_only = editable_fields(section)
        yaml_only.extend(job_yaml_only)
        title = job.replace("_", " ").capitalize()
        on = self.value(job_path(job, "enable")) is True
        if not on and "schedule" not in section and "schedule" not in self.config[self.crawler]:
            # It would get the default schedule, but such a run loads a long history once.
            with row(title, "Loads the history once. Started by hand, not on a schedule."):
                ui.button("Load now", on_click=lambda: self.confirm_long_run(job)).props("outline no-caps dense")
            return
        with ui.expansion(title, caption="On" if on else "Off").classes(
            "w-full border border-gray-200 rounded mb-2"
        ).props("header-class=font-medium") as panel:
            self.run_controls(job, lambda on: panel.props(f"caption={'On' if on else 'Off'}"))
            with row("Load now", "One run with the saved settings."):
                ui.button("Load now", on_click=lambda: self.load_now(job)).props("outline no-caps dense")
            for key in fields:
                self.setting(job_path(job, key))

    def confirm_long_run(self, job: str) -> None:
        async def start() -> None:
            dialog.close()
            await self.load_now(job)

        with ui.dialog(value=True) as dialog, ui.card():
            ui.label("Load the whole history?").classes("text-lg font-semibold")
            ui.label("This can take hours and a lot of disk space. Until it is done, this source loads nothing else.")
            with ui.row().classes("w-full justify-end"):
                ui.button("Cancel", on_click=dialog.close).props("flat no-caps")
                ui.button("Load history", on_click=start).props("unelevated no-caps")

    def run_controls(self, job: str | None, on_switch=lambda on: None) -> None:
        path = job_path(job, "enable")

        def switch(on: bool) -> None:
            self.change(path, on)
            on_switch(on)

        with row("Load automatically", "Off: nothing is loaded; existing data stays."):
            ui.switch(
                value=self.value(path) is True, on_change=lambda e: switch(e.value)
            ).props('aria-label="Load automatically"')
        self.schedule_control(job_path(job, "schedule"))

    def schedule_control(self, path: SettingPath) -> None:
        form = _parse_schedule_into_form_state(str(self.value(path) or ""))

        def update(**values) -> None:
            form.update(values)
            schedule, _, errors = _resolve_scheduler_schedule(form)
            text = errors[0] if errors else next_run_text(schedule)
            info.set_text(text)
            if schedule:
                self.change(path, schedule, valid=text.startswith("Next run"))
            else:
                self.change(path, self.original(path), valid=False)

        def set_time(prefix: str, value: str | None) -> None:
            hour, _, minute = (value or "").partition(":")
            if len(hour) == 2 and len(minute) == 2:
                update(**{f"{prefix}_hour": str(int(hour)), f"{prefix}_minute": str(int(minute))})

        def time_input(prefix: str) -> None:
            value = f"{int(form[f'{prefix}_hour']):02d}:{int(form[f'{prefix}_minute']):02d}"
            ui.input("Time (UTC)", value=value, on_change=lambda e: set_time(prefix, e.value)).props(
                "dense outlined mask=time"
            ).classes("w-32")

        @ui.refreshable
        def details() -> None:
            mode = form["scheduler_mode"]
            if mode == "hourly":
                number_input("Every … hours", form["hourly_interval_hours"], 1, 23,
                             lambda v: update(hourly_interval_hours=v))
                number_input("At minute", form["hourly_minute"], 0, 59, lambda v: update(hourly_minute=v))
            elif mode == "daily":
                time_input("daily")
            elif mode == "weekly":
                ui.select(WEEKDAYS, multiple=True, value=form["weekly_days"], label="Days",
                          on_change=lambda e: update(weekly_days=list(e.value))).props(
                    "dense outlined"
                ).classes("min-w-40")
                time_input("weekly")
            else:
                ui.input("Cron expression (UTC)", value=form["advanced_schedule"],
                         on_change=lambda e: update(advanced_schedule=e.value or "")).props(
                    "dense outlined"
                ).classes("w-48")

        def set_mode(mode: str) -> None:
            update(scheduler_mode=mode)
            details.refresh()

        with row("How often", ""):
            with ui.column().classes("items-end gap-2"):
                ui.toggle(MODES, value=form["scheduler_mode"], on_change=lambda e: set_mode(e.value)).props(
                    "no-caps unelevated dense padding='4px 12px' color=grey-2 text-color=grey-9"
                )
                with ui.row().classes("gap-2 justify-end"):
                    details()
                info = ui.label(next_run_text(str(self.value(path) or ""))).classes(
                    "text-sm text-gray-600"
                )

    def setting(self, path: SettingPath) -> None:
        original = self.original(path)
        value = self.value(path)
        label, help_text = field_label(path[-1])
        kind = field_kind(original)

        def set_number(new: float | None) -> None:
            if new is not None and isinstance(original, int) and float(new).is_integer():
                new = int(new)
            self.change(path, new, valid=new is not None)

        aria = f'dense outlined aria-label="{label}"'
        with row(label, help_text, wide=kind == "list"):
            if kind == "switch":
                ui.switch(value=value, on_change=lambda e: self.change(path, e.value)).props(
                    f'aria-label="{label}"'
                )
            elif kind == "number":
                ui.number(value=value, min=0, on_change=lambda e: set_number(e.value)).props(aria).classes("w-32")
            elif kind == "date":
                ui.input(value=value, on_change=lambda e: self.change(path, e.value, bool(e.value))).props(f"type=date {aria}").classes("w-44")
            elif kind == "list":
                ui.input_chips(
                    value=list(value),
                    on_change=lambda e: self.change(path, list(e.value or []), bool(e.value)),
                ).props(aria).classes("w-full").tooltip("Type and press Enter to add")
            else:
                ui.input(
                    value=value, on_change=lambda e: self.change(path, e.value, bool(e.value))
                ).props(aria).classes("w-56")

    def access_section(self) -> None:
        crawler = self.crawler
        link, variables = ACCESS[crawler]
        status = access_status(self.env_path, crawler)
        heading("Access")

        def enter(name: str, value: str | None) -> None:
            self.access[name] = (value or "").strip()
            self.save_bar.refresh()

        for name, label, secret in variables:
            with row(label, "Saved. Enter a new value to replace it." if status[name] else "Missing"):
                ui.input(
                    placeholder="••••••••" if status[name] else "",
                    value=self.access.get(name, ""),
                    password=secret,
                    password_toggle_button=secret,
                    on_change=lambda e, n=name: enter(n, e.value),
                ).props(
                    f'dense outlined autocomplete=off aria-label="{label}"'
                ).classes("w-72")
        if link and not all(status.values()):
            ui.link("Get access from the provider", link, new_tab=True).classes("text-sm")

    @ui.refreshable_method
    def save_bar(self) -> None:
        count = len(self.changes) + sum(bool(value) for value in self.access.values())
        # The browser asks before leaving a page with unsaved changes.
        ui.run_javascript(f"window.onbeforeunload = {'() => true' if count else 'null'}")
        if not count:
            return
        with ui.page_sticky("bottom", x_offset=0, y_offset=16):
            with ui.row().classes("items-center gap-4 bg-white border border-gray-200 rounded shadow-lg px-4 py-2"):
                ui.label(f"{count} unsaved change{'s' if count > 1 else ''}")
                ui.button("Discard", on_click=self.discard).props("flat no-caps")
                save = ui.button("Save", on_click=self.save).props("unelevated no-caps")
                if self.invalid:
                    save.disable()

    def discard(self) -> None:
        self.reset()
        self.content.refresh()
        self.save_bar.refresh()

    def save(self) -> None:
        if self.changes:
            errors = save_changes(self.root, self.yaml_text, self.crawler, self.changes)
            if errors:
                ui.notify("Not saved: " + " ".join(errors), type="negative", timeout=0, close_button=True)
                return
        entered = {name: value for name, value in self.access.items() if value}
        if entered:
            save_access(self.env_path, entered)
        self.discard()
        ui.notify("Saved", type="positive")


def job_path(job: str | None, key: str) -> SettingPath:
    return (key,) if job is None else ("jobs", job, key)


def heading(text: str, help_text: str = "") -> None:
    ui.label(text).classes("text-lg font-semibold pt-8")
    ui.label(help_text).classes("text-sm text-gray-600 pb-2").set_visibility(bool(help_text))


def row(label: str, help_text: str, wide: bool = False):
    """One setting: text on the left, the control returned for ``with`` on the right."""

    with ui.element("div").classes(
        "w-full border-b border-gray-200 py-3 px-1 flex gap-x-6 gap-y-2 "
        + ("flex-col" if wide else "flex-wrap items-center justify-between")
    ):
        with ui.column().classes("gap-0 max-w-sm"):
            ui.label(label)
            if help_text:
                ui.label(help_text).classes("text-sm text-gray-600")
        return ui.element("div")


def number_input(label: str, value: str, low: int, high: int, on_change) -> None:
    ui.number(
        label, value=int(value), min=low, max=high,
        on_change=lambda e: on_change("" if e.value is None else str(int(e.value))),
    ).props("dense outlined").classes("w-32")


# --- alert mails ------------------------------------------------------------

class MailPage:
    """Who gets a mail when a source fails. Stored in crawler/.env, not in the YAML file."""

    FIELDS = (
        ("OEDS_EMAIL_TOADDRS", "Recipients", "Separate several addresses with commas."),
        ("OEDS_EMAIL_FROMADDR", "Sender", ""),
        ("OEDS_EMAIL_MAILHOST", "Mail server", "For example smtp.example.org."),
        ("OEDS_EMAIL_USERNAME", "User name", "Only if the mail server asks for a login."),
        ("OEDS_EMAIL_PASSWORD", "Password", ""),
    )

    def __init__(self, root: Path) -> None:
        self.env_path = root / "crawler" / ".env"
        self.saved = mail_settings(load_config(root)[1], self.env_path)
        self.entered: dict[str, str] = {}

    def build(self) -> None:
        with page_frame("max-w-3xl"):
            with ui.row().classes("pt-6 px-1"):
                nav_link("← All data sources", "/sources")
            ui.label("Alert mails").classes("text-3xl font-semibold tracking-tight pt-3 px-1")
            ui.label("When a run fails, the recipients get a mail, at most one per hour and source.").classes(
                "text-gray-600 pb-4 px-1"
            )
            for name, label, help_text in self.FIELDS:
                secret = name.endswith("PASSWORD")
                with row(label, "Saved. Enter a new value to replace it." if secret and self.saved[name] else help_text):
                    ui.input(
                        value="" if secret else self.saved[name],
                        placeholder="••••••••" if secret and self.saved[name] else "",
                        password=secret,
                        on_change=lambda e, n=name: self.entered.update({n: (e.value or "").strip()}),
                    ).props(f'dense outlined autocomplete=off aria-label="{label}"').classes("w-80")
            with ui.row().classes("pt-6 gap-3 px-1"):
                ui.button("Save", on_click=self.save).props("unelevated no-caps")
                ui.button("Send test mail", on_click=self.send_test).props("outline no-caps")

    def save(self) -> bool:
        values = {name: value for name, value in self.entered.items() if value != self.saved[name]}
        if not values.get("OEDS_EMAIL_PASSWORD"):
            values.pop("OEDS_EMAIL_PASSWORD", None)  # an empty field keeps the saved password
        recipients = re.split(r"[,;\s]+", values.get("OEDS_EMAIL_TOADDRS", ""))
        if any(address and "@" not in address for address in recipients):
            ui.notify("Not saved: a recipient is not a mail address.", type="negative")
            return False
        if values:
            save_access(self.env_path, values)
            self.saved.update(values)
        ui.notify("Saved", type="positive")
        return True

    async def send_test(self) -> None:
        if not self.save():
            return
        email = {key: self.saved[name] for name, key in MAIL_VARIABLES.items()}
        email["toaddrs"] = [address for address in re.split(r"[,;\s]+", email["toaddrs"]) if address]
        try:
            await io_bound(_send_test_email, "test", {"email": email})
        except Exception as exc:  # the mail server's answer is what the user needs to see
            ui.notify(f"No mail sent: {exc}", type="negative", timeout=0, close_button=True)
        else:
            ui.notify(f"Test mail sent to {', '.join(email['toaddrs'])}", type="positive")


def add_pages(app: FastAPI) -> None:
    root = get_repo_root()

    @ui.page("/sources")
    def overview() -> None:
        OverviewPage(root).build()

    @ui.page("/sources/{crawler}")
    def source(crawler: str) -> None:
        if crawler == "default" or crawler not in load_config(root)[1]:
            ui.navigate.to("/sources")
            return
        SourcePage(root, crawler).build()

    @ui.page("/data-flow")
    def data_flow() -> None:
        DataFlowPage(root).build()

    @ui.page("/alert-mails")
    def alert_mails() -> None:
        MailPage(root).build()

    ui.run_with(app, title="OEDS data sources", show_welcome_message=False)
