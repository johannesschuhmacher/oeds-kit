#!/usr/bin/env python
# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Weekly mail: what was submitted to the Energy Arena on the last seven days.

One line per target day, up to tomorrow: submitted, submitted without EXAA, or
no submission recorded. Reads the notes that `oeds-post submit energy-arena`
leaves in `price_forecast.forecast_runs.message`. Uses the mail settings of the
alert mails (`OEDS_EMAIL_*`).
"""

from __future__ import annotations

import argparse
from datetime import date
from email.message import EmailMessage
import os
import re
import smtplib
import sys

import pandas as pd
from sqlalchemy import create_engine, text

from oeds_post_scripts.runtime_env import load_crawler_dotenv, resolve_database_uri
from scripts.submit_energy_arena import BERLIN_TZ, DEFAULT_DATABASE_URI, NOTE_WITH_EXAA, NOTE_WITHOUT_EXAA

DAYS = 7


def load_notes(engine, first: date, last: date) -> dict[date, str]:
    """Note of the last submitted run per target day."""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT DISTINCT ON (target_date) target_date, message
                FROM price_forecast.forecast_runs
                WHERE market_area = 'DE_LU' AND variant = 'day_ahead'
                  AND message IN (:with_exaa, :without_exaa)
                  AND target_date BETWEEN :first AND :last
                ORDER BY target_date, created_at DESC
                """
            ),
            {"with_exaa": NOTE_WITH_EXAA, "without_exaa": NOTE_WITHOUT_EXAA, "first": first, "last": last},
        ).all()
    return {row.target_date: row.message for row in rows}


def build_report(notes: dict[date, str], last: date) -> tuple[str, str]:
    """Subject and text of the mail for the seven target days up to `last`."""
    days = [day.date() for day in pd.date_range(end=last, periods=DAYS)]
    labels = {
        NOTE_WITH_EXAA: "submitted",
        NOTE_WITHOUT_EXAA: "submitted WITHOUT EXAA (EXAA prices missing at ENTSO-E)",
        None: "NO SUBMISSION recorded",
    }
    fallback = sum(notes.get(day) == NOTE_WITHOUT_EXAA for day in days)
    missing = sum(day not in notes for day in days)
    subject = f"Energy Arena week to {last}: {DAYS - missing} of {DAYS} days submitted, {fallback} without EXAA"
    lines = ["Day-ahead price forecast DE_LU, target day and submission:", ""]
    lines += [f"{day:%a %Y-%m-%d}  {labels[notes.get(day)]}" for day in days]
    return subject, "\n".join(lines) + "\n"


def send_mail(subject: str, body: str) -> None:
    settings = {name: os.getenv(f"OEDS_EMAIL_{name}", "").strip() for name in ("MAILHOST", "FROMADDR", "TOADDRS")}
    missing = [f"OEDS_EMAIL_{name}" for name, value in settings.items() if not value]
    if missing:
        raise RuntimeError(f"mail settings missing: {', '.join(missing)}")
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = settings["FROMADDR"]
    message["To"] = ", ".join(part.strip() for part in re.split(r"[,;\n]+", settings["TOADDRS"]) if part.strip())
    message.set_content(body)
    host, _, port = settings["MAILHOST"].partition(":")
    username, password = os.getenv("OEDS_EMAIL_USERNAME", "").strip(), os.getenv("OEDS_EMAIL_PASSWORD", "").strip()
    with smtplib.SMTP(host, int(port or 25), timeout=30) as server:
        if username:
            server.login(username, password)
        server.send_message(message)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mail the Energy Arena submissions of the last seven target days.")
    parser.add_argument(
        "--database-uri",
        default=os.getenv("OEDS_PRICE_FORECAST_DATABASE_URI") or DEFAULT_DATABASE_URI,
    )
    parser.add_argument("--dry-run", action="store_true", help="print the mail instead of sending it")
    args = parser.parse_args(argv)
    load_crawler_dotenv()

    last = (pd.Timestamp.now(tz=BERLIN_TZ).normalize() + pd.DateOffset(days=1)).date()
    first = (pd.Timestamp(last) - pd.Timedelta(days=DAYS - 1)).date()
    engine = create_engine(resolve_database_uri(args.database_uri))
    subject, body = build_report(load_notes(engine, first, last), last)
    print(f"{subject}\n\n{body}")
    if not args.dry_run:
        send_mail(subject, body)
        print("Mail sent.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
