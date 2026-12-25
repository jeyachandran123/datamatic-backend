"""FIXTURE-BASED vector check (synthetic rows, inline in the query; nothing stored).

Query [1,0,0] against C=[1,0,3], A=[2,0,0], B=[1,2,0] with pgvector L2 distance, as the
runtime role. This proves vector support only; it is not a retrieval feature.
"""

from __future__ import annotations

import json

from sqlalchemy import text

from app.datamatic.db import RUNTIME_ROLE
from tests_datamatic.db.conftest import FIXTURES, engine

COUNT_RELATIONS = text(
    "SELECT count(*) FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n"
    " ON n.oid = c.relnamespace WHERE n.nspname IN ('datamatic', 'public')"
)


def test_l2_distance_orders_the_synthetic_fixture_a_b_c() -> None:
    sql = (FIXTURES / "vector_l2.sql").read_text(encoding="utf-8")
    eng = engine(RUNTIME_ROLE)
    try:
        with eng.connect() as conn:
            before = conn.execute(COUNT_RELATIONS).scalar_one()
            rows = [(r[0], float(r[1])) for r in conn.exec_driver_sql(sql).all()]
            after = conn.execute(COUNT_RELATIONS).scalar_one()
    finally:
        eng.dispose()
    assert rows == [("A", 1.0), ("B", 2.0), ("C", 3.0)]
    assert before == after, "the fixture must not create anything"
    print(
        "EVIDENCE "
        + json.dumps(
            {
                "fixture": "vector_l2.sql",
                "query": [1, 0, 0],
                "role": RUNTIME_ROLE,
                "result": rows,
                "relations_created": after - before,
            }
        )
    )
