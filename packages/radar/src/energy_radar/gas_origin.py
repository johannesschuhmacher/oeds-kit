# SPDX-FileCopyrightText: Frederik Eickenbusch
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Gas origin per country by proportional flow tracing over ENTSOG entries (monthly).

Each country is a node. Local sources have a known origin: LNG send-out ('LNG'), own
production (the country itself), storage withdrawal ('storage') and pipelines listed in
radar.cfg_gas_external_origin (e.g. NO, DZ, TAP = AZ). Flows between traced countries carry
the exporter's mix. Assuming complete mixing inside a country, for every node c:

    I_c * x_c = L_c + sum_j F[j, c] * x_j      ->      (diag(I) - F^T) X = L

I_c: total inflow, L_c: local sources by origin, F[j, c]: flow j -> c, x_c: origin shares.
Exports above a node's recorded inflow (missing entries, data errors) are added as origin
'unknown', so every node balances.

Assumptions (an estimate, not checked against measured origin data):
- Steady state per month: monthly mean flows stand in for the hourly flows; travel time and
  the order of flows within a month are ignored. Months are UTC calendar months, not gas days.
- Complete mixing inside a country, across all its TSOs and market areas.
- Gas that does not leave to a traced neighbour (consumption, storage injection, exits not in
  ENTSOG) counts as retained and is not split further.
- Domestic production has the country itself as origin. Storage withdrawal is its own origin
  ('storage'); what was injected earlier is not traced.
- radar.cfg_gas_external_origin is read once per run and applied to every month: route origins
  are assumed constant over time.
- 'unknown' only shows where exports exceed recorded inflows. Missing inflows smaller than the
  exports stay invisible and shift the mix towards the recorded sources.
- The system is solvable only if every closed loop of flows has a local source somewhere; a
  loop of countries with no local source at all makes np.linalg.solve fail.

Run with PGHOST/PGPORT/PGDATABASE/PGUSER/PGPASSWORD set (on the VM: source /etc/oeds-gruppe.env):
    uv run --package oeds-radar python -m energy_radar.gas_origin --start 2024-01
"""

import argparse
from collections import defaultdict
from datetime import datetime, timezone

import numpy as np
import pandas as pd
from sqlalchemy import create_engine, text

# Entries flagged as double-reported and entries without flow in the window are left out.
ENTRIES_SQL = text("""
SELECT kind, country, from_country, flow_gwh_d
FROM radar.gas_entries(:p_from, :p_to)
WHERE NOT flow_duplicate AND flow_gwh_d > 0
""")
EXTERNAL_SQL = text(
    "SELECT from_country, to_country, origin FROM radar.cfg_gas_external_origin"
)
# GIE ALSI send-out per area (scopes configured in the gie_agsi_alsi crawler, EU aggregate excluded).
ALSI_SQL = text("""
SELECT area AS country, avg(send_out_gwh_d) AS flow_gwh_d
FROM radar.v_lng_utilisation
WHERE gas_day >= :p_from AND gas_day < :p_to AND area <> 'EU'
GROUP BY area
""")
LOCAL_ORIGIN = {"lng": "LNG", "storage": "storage"}  # production: the country itself


def with_alsi_lng(entries: pd.DataFrame, alsi: pd.DataFrame) -> pd.DataFrame:
    """Add GIE ALSI send-out as LNG entry for countries without any ENTSOG LNG flow.

    ENTSOG on the VM has no flows for the French terminals (checked 2026-12-23), ALSI has.
    Assumptions: ALSI area codes equal ENTSOG country keys. A country with any ENTSOG LNG flow
    counts as fully covered by ENTSOG, so ALSI is not added there even if ENTSOG misses a terminal.
    """
    has_lng = set(entries.loc[entries["kind"] == "lng", "country"])
    missing = alsi[~alsi["country"].isin(has_lng) & (alsi["flow_gwh_d"] > 0)]
    extra = missing.assign(kind="lng", from_country=missing["country"])
    return pd.concat([entries, extra[entries.columns]], ignore_index=True)


def trace(entries: pd.DataFrame, external: dict) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Origin shares per country.

    entries: columns kind, country, from_country, flow_gwh_d (one mean flow per entry).
    external: {(from_country, to_country or None): origin} for pipelines with a known origin.
    Returns (mix: country, origin, share, retained_gwh_d; balance: one row per country).
    """
    local = defaultdict(float)  # (country, origin) -> GWh/d
    flows = defaultdict(float)  # (from, to) -> GWh/d
    for kind, country, from_country, q in entries.itertuples(index=False):
        if kind != "pipeline":
            local[country, LOCAL_ORIGIN.get(kind, country)] += q
            continue
        # A route-specific entry (from, to) takes precedence over the generic (from, None).
        origin = external.get(
            (from_country, country), external.get((from_country, None))
        )
        if origin:
            local[country, origin] += q
        else:
            flows[from_country, country] += q

    nodes = sorted({c for c, _ in local} | {n for pair in flows for n in pair})
    idx = {n: i for i, n in enumerate(nodes)}
    f = np.zeros((len(nodes), len(nodes)))
    for (a, b), q in flows.items():
        f[idx[a], idx[b]] += q
    local_total = np.array(
        [sum(q for (c, _), q in local.items() if c == n) for n in nodes]
    )
    imports, exports = f.sum(axis=0), f.sum(axis=1)
    unknown = np.maximum(exports - local_total - imports, 0)
    for n in nodes:
        if unknown[idx[n]] > 0:
            local[n, "unknown"] += unknown[idx[n]]

    origins = sorted({o for _, o in local})
    big_l = np.zeros((len(nodes), len(origins)))
    for (c, o), q in local.items():
        big_l[idx[c], origins.index(o)] += q
    inflow = big_l.sum(axis=1) + imports
    shares = np.linalg.solve(np.diag(inflow) - f.T, big_l)
    retained = inflow - exports

    mix = pd.DataFrame(
        [
            (n, o, shares[i, k], shares[i, k] * retained[i])
            for n, i in idx.items()
            for k, o in enumerate(origins)
            # Shares <= 1e-9 are numerical noise; the rest sums to 1 only up to that.
            if shares[i, k] > 1e-9
        ],
        columns=["country", "origin", "share", "retained_gwh_d"],
    )
    balance = pd.DataFrame(
        {
            "country": nodes,
            "local_gwh_d": local_total,
            "imports_gwh_d": imports,
            "exports_gwh_d": exports,
            "unknown_gwh_d": unknown,
            "retained_gwh_d": retained,
        }
    )
    return mix, balance


def run_month(engine, month: pd.Timestamp, external: dict) -> None:
    """Trace one month and replace its rows in radar.gas_origin_monthly / _balance_monthly."""
    # The current month ends now: a partial month, replaced on the next run.
    p_to = min(month + pd.offsets.MonthBegin(1), pd.Timestamp.now(tz="UTC"))
    entries = pd.read_sql(ENTRIES_SQL, engine, params={"p_from": month, "p_to": p_to})
    if entries.empty:
        return
    alsi = pd.read_sql(
        ALSI_SQL, engine, params={"p_from": month.date(), "p_to": p_to.date()}
    )
    entries = with_alsi_lng(entries, alsi)
    mix, balance = trace(entries, external)
    stamp = {"month": month.date(), "created_at": datetime.now(timezone.utc)}
    with engine.begin() as conn:
        for table in ("gas_origin_monthly", "gas_origin_balance_monthly"):
            conn.execute(
                text(f"DELETE FROM radar.{table} WHERE month = :m"), {"m": month.date()}
            )
        mix.assign(**stamp).to_sql(
            "gas_origin_monthly", conn, schema="radar", if_exists="append", index=False
        )
        balance.assign(**stamp).to_sql(
            "gas_origin_balance_monthly",
            conn,
            schema="radar",
            if_exists="append",
            index=False,
        )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--start",
        default="2024-01",
        help="first month, YYYY-MM (ENTSOG flows start 2024-01)",
    )
    parser.add_argument(
        "--end", help="last month, YYYY-MM (default: current, partial month)"
    )
    args = parser.parse_args(argv)

    # Connection from libpq environment variables (PGHOST, PGPORT, PGDATABASE, PGUSER, PGPASSWORD).
    engine = create_engine("postgresql+psycopg2://")
    with engine.connect() as conn:
        external = {(a, b): o for a, b, o in conn.execute(EXTERNAL_SQL)}
    end = pd.Timestamp(args.end or pd.Timestamp.now().strftime("%Y-%m"), tz="UTC")
    for month in pd.date_range(pd.Timestamp(args.start, tz="UTC"), end, freq="MS"):
        run_month(engine, month, external)
        print(f"{month:%Y-%m} done")


if __name__ == "__main__":
    main()
