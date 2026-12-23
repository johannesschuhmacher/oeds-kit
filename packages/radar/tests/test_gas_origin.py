# SPDX-FileCopyrightText: Frederik Eickenbusch
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Proportional flow tracing on toy networks with hand-computed results (no database)."""

import pandas as pd
import pytest

from energy_radar.gas_origin import trace, with_alsi_lng

EXTERNAL = {("NO", None): "NO", ("TR", "GR"): "AZ", ("TR", "BG"): "RU"}


def run(rows):
    entries = pd.DataFrame(
        rows, columns=["kind", "country", "from_country", "flow_gwh_d"]
    )
    mix, balance = trace(entries, EXTERNAL)
    shares = {
        (c, o): s
        for c, o, s in mix[["country", "origin", "share"]].itertuples(index=False)
    }
    return shares, mix, balance.set_index("country")


def test_mixing_passes_on_to_neighbours():
    # NO -> DE 100, LNG into DE 100, DE -> CZ 50
    shares, mix, balance = run(
        [
            ("pipeline", "DE", "NO", 100),
            ("lng", "DE", "DE", 100),
            ("pipeline", "CZ", "DE", 50),
        ]
    )
    assert shares == pytest.approx(
        {("DE", "NO"): 0.5, ("DE", "LNG"): 0.5, ("CZ", "NO"): 0.5, ("CZ", "LNG"): 0.5}
    )
    retained = mix.set_index(["country", "origin"])["retained_gwh_d"]
    assert retained["DE", "NO"] == pytest.approx(75)  # (200 - 50 exported) * 0.5
    assert balance.loc["DE", "exports_gwh_d"] == pytest.approx(50)


def test_loop_between_two_countries():
    # A produces 100, A -> B 60, B -> A 20, LNG into B 20.
    # a = (100 + 20 b) / 120, b = 60 a / 80  ->  a = 100/105, b = 0.75 a
    shares, _, _ = run(
        [
            ("production", "A", "A", 100),
            ("pipeline", "B", "A", 60),
            ("pipeline", "A", "B", 20),
            ("lng", "B", "B", 20),
        ]
    )
    assert shares["A", "A"] == pytest.approx(100 / 105)
    assert shares["B", "A"] == pytest.approx(0.75 * 100 / 105)
    for country in ("A", "B"):
        assert sum(s for (c, _), s in shares.items() if c == country) == pytest.approx(
            1
        )


def test_exports_without_inflow_become_unknown():
    shares, _, balance = run([("pipeline", "Y", "X", 30)])
    assert shares == pytest.approx({("X", "unknown"): 1.0, ("Y", "unknown"): 1.0})
    assert balance.loc["X", "unknown_gwh_d"] == pytest.approx(30)


def test_external_origin_per_route():
    shares, _, _ = run(
        [
            ("pipeline", "GR", "TR", 10),
            ("pipeline", "BG", "TR", 10),
            ("storage", "BG", "BG", 10),
        ]
    )
    assert shares == pytest.approx(
        {("GR", "AZ"): 1.0, ("BG", "RU"): 0.5, ("BG", "storage"): 0.5}
    )


def test_alsi_fills_only_countries_without_entsog_lng():
    entries = pd.DataFrame(
        [("lng", "DE", "DE", 300.0), ("storage", "FR", "FR", 100.0)],
        columns=["kind", "country", "from_country", "flow_gwh_d"],
    )
    alsi = pd.DataFrame(
        {"country": ["DE", "FR", "IT"], "flow_gwh_d": [322.0, 796.0, 0.0]}
    )
    out = with_alsi_lng(entries, alsi)
    lng = out[out["kind"] == "lng"].set_index("country")["flow_gwh_d"]
    assert lng.to_dict() == {
        "DE": 300.0,
        "FR": 796.0,
    }  # DE keeps ENTSOG, IT has no flow
