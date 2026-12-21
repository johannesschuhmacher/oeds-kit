# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Settings page for people who do not want to edit YAML (trial with NiceGUI).

    OEDS_ADMIN_REPO_ROOT=<folder with CRAWLER_CONFIG.yml and crawler/.env> \
        python -m crawler_admin.settings_page --port 3011
"""

import argparse
from datetime import UTC, datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from cron_converter import Cron
from nicegui import ui

from crawler_admin.app import (
    SCHEDULER_WEEKDAY_OPTIONS,
    _parse_schedule_into_form_state,
    _resolve_scheduler_schedule,
)
from crawler_admin.config_service import (
    get_repo_root,
    parse_yaml_text,
    read_config_text,
)
from crawler_admin.settings_form import (
    ACCESS,
    NAMES,
    SettingPath,
    access_status,
    editable_fields,
    effective,
    field_kind,
    field_label,
    save_access,
    save_changes,
)

LOCAL_TZ = ZoneInfo("Europe/Berlin")
MODES = {"hourly": "Hourly", "daily": "Daily", "weekly": "Weekly", "advanced": "Other"}
WEEKDAYS = {option["value"]: option["label"][:3] for option in SCHEDULER_WEEKDAY_OPTIONS}


def next_run_text(schedule: str) -> str:
    """The scheduler works in UTC; people read local time."""

    try:
        run = Cron(schedule).schedule(datetime.now(UTC)).next()
    except Exception:  # cron_converter raises plain exceptions for invalid expressions
        return "This is not a valid schedule."
    return f"Next run: {run.astimezone(LOCAL_TZ):%a %d %b, %H:%M} (Berlin time)"


class SettingsPage:
    """State of one open browser page: loaded configuration and unsaved changes."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.env_path = root / "crawler" / ".env"
        self.changes: dict[str, dict[SettingPath, Any]] = {}
        self.access: dict[str, dict[str, str]] = {}
        self.invalid: set[tuple[str, SettingPath]] = set()
        self.search = ""
        self.load()
        names = list(self.names())
        self.crawler = next(filter(self.is_on, names), names[0])

    def load(self) -> None:
        self.yaml_text = read_config_text(self.root)
        result = parse_yaml_text(self.yaml_text)
        if result.data is None:
            raise ValueError(f"CRAWLER_CONFIG.yml: {result.issues[0].message}")
        self.config = result.data

    # --- values -------------------------------------------------------------

    def names(self) -> dict[str, str]:
        crawlers = [name for name in self.config if name != "default"]
        return dict(sorted(((n, NAMES.get(n, n)) for n in crawlers), key=lambda x: x[1].lower()))

    def jobs(self, crawler: str) -> list[str | None]:
        """Named runs, or ``[None]`` for a crawler with a single run."""

        return list(self.config[crawler].get("jobs") or {}) or [None]

    def original(self, crawler: str, path: SettingPath) -> Any:
        job = path[1] if len(path) == 3 else None
        return effective(self.config, crawler, job, path[-1])

    def value(self, crawler: str, path: SettingPath) -> Any:
        return self.changes.get(crawler, {}).get(path, self.original(crawler, path))

    def change(self, path: SettingPath, value: Any, valid: bool = True) -> None:
        changes = self.changes.setdefault(self.crawler, {})
        if value == self.original(self.crawler, path):
            changes.pop(path, None)
        else:
            changes[path] = value
        key = (self.crawler, path)
        self.invalid.discard(key) if valid else self.invalid.add(key)
        self.crawler_list.refresh()
        self.save_bar.refresh()

    def is_on(self, crawler: str) -> bool:
        return any(self.value(crawler, job_path(job, "enable")) is True for job in self.jobs(crawler))

    def missing_access(self, crawler: str) -> bool:
        entered = self.access.get(crawler, {})
        return any(
            not is_set and not entered.get(name)
            for name, is_set in access_status(self.env_path, crawler).items()
        )

    def pending(self, crawler: str) -> int:
        entered = [value for value in self.access.get(crawler, {}).values() if value]
        return len(self.changes.get(crawler, {})) + len(entered)

    # --- page ---------------------------------------------------------------

    def build(self) -> None:
        ui.colors(primary="#0b5c55")
        ui.query("body").classes("bg-white text-gray-900")
        with ui.left_drawer(bordered=True).props("width=300 breakpoint=800").classes(
            "bg-gray-50 p-0"
        ) as drawer:
            ui.label("Data sources").classes("text-base font-semibold px-4 pt-4")
            ui.input(placeholder="Search", on_change=self.filter).props(
                "dense outlined clearable"
            ).classes("mx-4 self-stretch bg-white")
            self.crawler_list()
        with ui.column().classes("w-full max-w-3xl mx-auto px-4 pb-24 gap-0"):
            ui.button("Data sources", icon="menu", on_click=drawer.toggle).props(
                "flat no-caps dense"
            ).classes("min-[800px]:hidden")
            self.detail()
        self.save_bar()

    def filter(self, event) -> None:
        self.search = (event.value or "").lower()
        self.crawler_list.refresh()

    def select(self, crawler: str) -> None:
        self.crawler = crawler
        self.crawler_list.refresh()
        self.detail.refresh()
        self.save_bar.refresh()

    @ui.refreshable_method
    def crawler_list(self) -> None:
        shown = {n: t for n, t in self.names().items() if self.search in f"{n} {t}".lower()}
        for title, on in (("On", True), ("Off", False)):
            group = {n: t for n, t in shown.items() if self.is_on(n) is on}
            if not group:
                continue
            ui.label(f"{title} ({len(group)})").classes("text-xs text-gray-500 px-4 pt-2")
            with ui.list().props("dense").classes("w-full"):
                for name, label in group.items():
                    item = ui.item(on_click=lambda n=name: self.select(n))
                    if name == self.crawler:
                        item.props("active").classes("bg-teal-50 font-medium")
                    with item:
                        with ui.item_section():
                            ui.item_label(label)
                        with ui.item_section().props("side"):
                            if self.pending(name):
                                ui.label("edited").classes("text-xs text-amber-700")
                            elif on and self.missing_access(name):
                                ui.label("no access").classes("text-xs text-red-700")

    @ui.refreshable_method
    def detail(self) -> None:
        crawler, section = self.crawler, self.config[self.crawler]
        ui.label(NAMES.get(crawler, crawler)).classes("text-2xl font-semibold pt-4")
        if section.get("description"):
            ui.label(section["description"]).classes("text-gray-600")

        if crawler in ACCESS:
            self.access_section()

        jobs = self.jobs(crawler)
        fields, yaml_only = editable_fields(section)
        if jobs == [None]:
            heading("Schedule")
            self.run_controls(None)
            heading("What to load")
            if not fields:
                ui.label("This source has no settings here.").classes(
                    "text-gray-600"
                )
            for key in fields:
                self.setting((key,))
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
            ui.label(f"Only in the YAML editor: {names}").classes("text-sm text-gray-500 pt-6")

    def job_panel(self, job: str, yaml_only: list[str]) -> None:
        section = self.config[self.crawler]["jobs"][job] or {}
        fields, job_yaml_only = editable_fields(section)
        yaml_only.extend(job_yaml_only)
        title = job.replace("_", " ").capitalize()
        on = self.value(self.crawler, job_path(job, "enable")) is True
        if not on and "schedule" not in section and "schedule" not in self.config[self.crawler]:
            # It would get the default schedule, but such a run loads a long history once.
            with row(title, "Started once by hand, not on a schedule."):
                pass
            return
        with ui.expansion(title, caption="On" if on else "Off").classes(
            "w-full border border-gray-200 rounded mb-2"
        ).props("header-class=font-medium") as panel:
            self.run_controls(job, lambda on: panel.props(f"caption={'On' if on else 'Off'}"))
            for key in fields:
                self.setting(job_path(job, key))

    def run_controls(self, job: str | None, on_switch=lambda on: None) -> None:
        path = job_path(job, "enable")

        def switch(on: bool) -> None:
            self.change(path, on)
            on_switch(on)

        with row("Load automatically", "Off: nothing is loaded; existing data stays."):
            ui.switch(
                value=self.value(self.crawler, path) is True, on_change=lambda e: switch(e.value)
            ).props('aria-label="Load automatically"')
        self.schedule_control(job_path(job, "schedule"))

    def schedule_control(self, path: SettingPath) -> None:
        form = _parse_schedule_into_form_state(str(self.value(self.crawler, path) or ""))

        def update(**values) -> None:
            form.update(values)
            schedule, _, errors = _resolve_scheduler_schedule(form)
            text = errors[0] if errors else next_run_text(schedule)
            info.set_text(text)
            if schedule:
                self.change(path, schedule, valid=text.startswith("Next run"))
            else:
                self.change(path, self.original(self.crawler, path), valid=False)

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
                info = ui.label(next_run_text(str(self.value(self.crawler, path) or ""))).classes(
                    "text-sm text-gray-600"
                )

    def setting(self, path: SettingPath) -> None:
        original = self.original(self.crawler, path)
        value = self.value(self.crawler, path)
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
            self.access.setdefault(crawler, {})[name] = (value or "").strip()
            self.crawler_list.refresh()
            self.save_bar.refresh()

        for name, label, secret in variables:
            with row(label, "Saved. Enter a new value to replace it." if status[name] else "Missing"):
                ui.input(
                    placeholder="••••••••" if status[name] else "",
                    value=self.access.get(crawler, {}).get(name, ""),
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
        count = self.pending(self.crawler)
        if not count:
            return
        with ui.page_sticky("bottom", x_offset=0, y_offset=16):
            with ui.row().classes("items-center gap-4 bg-white border border-gray-200 rounded shadow-lg px-4 py-2"):
                ui.label(f"{count} unsaved change{'s' if count > 1 else ''}")
                ui.button("Discard", on_click=self.discard).props("flat no-caps")
                save = ui.button("Save", on_click=self.save).props("unelevated no-caps")
                if any(crawler == self.crawler for crawler, _ in self.invalid):
                    save.disable()

    def discard(self) -> None:
        self.changes.pop(self.crawler, None)
        self.access.pop(self.crawler, None)
        self.invalid = {key for key in self.invalid if key[0] != self.crawler}
        self.select(self.crawler)

    def save(self) -> None:
        changes = self.changes.get(self.crawler, {})
        if changes:
            errors = save_changes(self.root, self.yaml_text, self.crawler, changes)
            if errors:
                ui.notify("Not saved: " + " ".join(errors), type="negative", timeout=0, close_button=True)
                return
            self.load()
        entered = {k: v for k, v in self.access.get(self.crawler, {}).items() if v}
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


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m crawler_admin.settings_page")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=3011)
    args = parser.parse_args()
    root = get_repo_root()

    @ui.page("/")
    def index() -> None:
        SettingsPage(root).build()

    ui.run(host=args.host, port=args.port, title="OEDS settings", reload=False, show=False)


if __name__ == "__main__":
    main()
