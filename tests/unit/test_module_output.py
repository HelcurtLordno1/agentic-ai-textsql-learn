from __future__ import annotations

import pytest

from agentic_text2sql.contracts.catalog import CatalogSnapshot, ColumnInfo, TableInfo
from agentic_text2sql_eval.module_output import output_shape


def catalog() -> CatalogSnapshot:
    return CatalogSnapshot(
        db_id="tiny",
        catalog_hash="synthetic",
        tables=(
            TableInfo(
                name="orders",
                columns=(
                    ColumnInfo(name="id", data_type="INT"),
                    ColumnInfo(name="amount", data_type="INT"),
                ),
            ),
        ),
    )


@pytest.mark.parametrize(
    ("sql", "width", "scalar"),
    [
        ("SELECT COUNT(*) FROM orders", 1, True),
        ("SELECT ROUND(AVG(amount),4) FROM orders", 1, True),
        ("SELECT id, COUNT(*) FROM orders GROUP BY id", 2, False),
        ("SELECT * FROM orders", 2, False),
        ("SELECT x.* FROM orders x", 2, False),
        ("SELECT id FROM orders UNION SELECT id FROM orders", 1, False),
        ("WITH t AS (SELECT id FROM orders) SELECT * FROM t", 1, False),
        ("SELECT made_up FROM orders", 1, False),
        ("SELECT COUNT(*) FROM orders HAVING COUNT(*)>2", 1, False),
        ("SELECT COUNT(*) FROM orders LIMIT 0", 1, False),
        ("SELECT (SELECT COUNT(*) FROM orders)", 1, False),
        ("SELECT SUM(amount) OVER () FROM orders", 1, False),
        ("SELECT 1 AS x, 2 AS x", 2, False),
    ],
)
def test_shape_is_not_semantic_equivalence(sql: str, width: int, scalar: bool) -> None:
    shape = output_shape(sql, catalog())
    assert (shape.width, shape.scalar_aggregate) == (width, scalar)


@pytest.mark.parametrize("sql", ["DELETE FROM orders", "SELECT 1; SELECT 2"])
def test_multiple_or_nonqueries_rejected(sql: str) -> None:
    with pytest.raises(ValueError):
        output_shape(sql, catalog())
