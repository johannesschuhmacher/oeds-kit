# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd
import pytest

from scripts import submit_energy_arena
from scripts.report_energy_arena import build_report
from scripts.submit_energy_arena import (
    ARENA_QUANTILES,
    NOTE_WITH_EXAA,
    NOTE_WITHOUT_EXAA,
    build_payloads,
    submission_deadline,
)


def _forecast(target_date: date, quantiles=(0.025, 0.1, 0.25, 0.5, 0.75, 0.9, 0.975)):
    start = pd.Timestamp(target_date).tz_localize("Europe/Berlin")
    slots = pd.date_range(start, start + pd.DateOffset(days=1), freq="15min", inclusive="left").tz_convert("UTC")
    point = pd.DataFrame({"delivery_start_utc": slots, "value_eur_mwh": [100.0 + i + 0.004 for i in range(len(slots))]})
    rows = [
        {"delivery_start_utc": slot, "quantile": q, "value_eur_mwh": value + 1000 * q}
        for slot, value in zip(slots, point["value_eur_mwh"])
        for q in quantiles
    ]
    # Unordered rows, as read from the database.
    return point.iloc[::-1], pd.DataFrame(rows).sample(frac=1, random_state=0)


def test_payloads_for_an_ordinary_day():
    point, quantiles = _forecast(date(2026, 11, 8))

    point_payload, quantile_payload = build_payloads(point, quantiles, date(2026, 11, 8))

    assert point_payload["challenge_id"] == "2"
    assert point_payload["target_start"] == "2026-11-08T00:00:00+01:00"
    assert len(point_payload["values"]) == 96
    assert point_payload["values"][:2] == [100.0, 101.0]
    assert quantile_payload["challenge_id"] == "8"
    assert quantile_payload["target_start"] == "2026-11-08T00:00:00+01:00"
    assert quantile_payload["values"][0] == [round(100.004 + 1000 * q, 2) for q in ARENA_QUANTILES]


def test_clock_change_days_have_100_and_92_values():
    autumn = build_payloads(*_forecast(date(2026, 10, 25)), date(2026, 10, 25))
    spring = build_payloads(*_forecast(date(2026, 3, 29)), date(2026, 3, 29))

    assert autumn[0]["target_start"] == "2026-10-25T00:00:00+02:00"
    assert len(autumn[0]["values"]) == len(autumn[1]["values"]) == 100
    assert len(spring[0]["values"]) == len(spring[1]["values"]) == 92


def test_missing_values_are_refused():
    point, quantiles = _forecast(date(2026, 11, 8))
    with pytest.raises(ValueError, match="point forecast misses 1"):
        build_payloads(point.iloc[1:], quantiles, date(2026, 11, 8))

    _, old_quantiles = _forecast(date(2026, 11, 8), quantiles=(0.1, 0.25, 0.5, 0.75, 0.9))
    with pytest.raises(ValueError, match="quantile forecast misses"):
        build_payloads(point, old_quantiles, date(2026, 11, 8))


def test_deadline_is_noon_berlin_on_the_day_before():
    assert submission_deadline(date(2026, 11, 8)).isoformat() == "2026-11-07T12:00:00+01:00"
    assert submission_deadline(date(2026, 7, 1)).isoformat() == "2026-06-30T12:00:00+02:00"


@pytest.mark.parametrize(
    ("minutes_left", "exaa_complete", "note"),
    [(80, False, None), (20, False, NOTE_WITHOUT_EXAA), (20, True, NOTE_WITH_EXAA)],
)
def test_forecast_without_exaa_is_submitted_only_shortly_before_the_deadline(monkeypatch, minutes_left, exaa_complete, note):
    target_date = date(2026, 12, 29)
    now = submission_deadline(target_date) - pd.Timedelta(minutes=minutes_left)
    run = SimpleNamespace(run_id="run", created_at=now)
    posted, notes = [], []
    monkeypatch.setenv("ENERGY_ARENA_API_KEY", "test")
    monkeypatch.setattr(submit_energy_arena, "create_engine", lambda uri: MagicMock())
    monkeypatch.setattr(submit_energy_arena.pd.Timestamp, "now", lambda tz=None: now, raising=False)
    exaa = (exaa_complete, now - pd.Timedelta(minutes=5) if exaa_complete else None)
    monkeypatch.setattr(submit_energy_arena, "exaa_status", lambda *args: exaa)
    monkeypatch.setattr(submit_energy_arena, "load_latest_run", lambda *args: (run, *_forecast(target_date)))
    monkeypatch.setattr(submit_energy_arena, "post_submission", lambda payload, *args: posted.append(payload) or {})
    monkeypatch.setattr(submit_energy_arena, "note_submission", lambda engine, run_id, text: notes.append(text))

    assert submit_energy_arena.main(["--target-date", str(target_date)]) == 0
    assert notes == ([note] if note else [])
    assert len(posted) == (2 if note else 0)


def test_weekly_report_names_days_without_exaa_and_without_submission():
    notes = {date(2026, 12, day): NOTE_WITH_EXAA for day in (24, 25, 26, 27)} | {date(2026, 12, 28): NOTE_WITHOUT_EXAA}

    subject, body = build_report(notes, date(2026, 12, 29))

    assert subject == "Energy Arena week to 2026-12-29: 5 of 7 days submitted, 1 without EXAA"
    assert "Mon 2026-12-28  submitted WITHOUT EXAA" in body
    assert "Tue 2026-12-29  NO SUBMISSION recorded" in body
    assert "Wed 2026-12-23  NO SUBMISSION recorded" in body
