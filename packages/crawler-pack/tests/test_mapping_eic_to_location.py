# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import pandas as pd
from sqlalchemy import create_engine, event, text

from crawler.data.mapping_eic_to_location import etl_run


def test_etl_run_refills_table_without_dropping_it(tmp_path):
    # Views of the ENTSO-E availability map depend on eic_geo_location, so
    # PostgreSQL refuses DROP TABLE; the refill must keep the table.
    engine = create_engine(f"sqlite:///{tmp_path / 'main.db'}")
    schema_file = tmp_path / "powerplantmatching.db"

    @event.listens_for(engine, "connect")
    def attach_schema(dbapi_conn, _):
        dbapi_conn.execute(f"ATTACH DATABASE '{schema_file}' AS powerplantmatching")

    statements = []

    @event.listens_for(engine, "before_cursor_execute", retval=True)
    def record(conn, cursor, statement, parameters, *args):
        statements.append(statement)
        # SQLite puts the schema on the index name, PostgreSQL on the table.
        statement = statement.replace(
            "idx_eic_geo_location_eic ON powerplantmatching.",
            "powerplantmatching.idx_eic_geo_location_eic ON ",
        )
        return statement, parameters

    pd.DataFrame(
        {
            "project_id": ["{'ENTSOE': {'11WNEW'}}"],
            "eic_code": [None],
            "lat": [49.0],
            "lon": [8.4],
        }
    ).to_sql("powerplants", engine, schema="powerplantmatching", index=False)
    pd.DataFrame({"eic_code": ["11WOLD"], "lat": [1.0], "lon": [2.0]}).to_sql(
        "eic_geo_location", engine, schema="powerplantmatching", index=False
    )

    etl_run(engine=engine, mapping_file=str(tmp_path / "missing.json"))

    assert not any("DROP TABLE" in s.upper() for s in statements)
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT eic_code, lat, lon FROM powerplantmatching.eic_geo_location")
        ).all()
    assert rows == [("11WNEW", 49.0, 8.4)]
