"""Reference output shape diagnostics, independent from semantic correctness."""

from pydantic import BaseModel, ConfigDict
from sqlglot import exp, parse
from sqlglot.optimizer.qualify import qualify

from agentic_text2sql.contracts.catalog import CatalogSnapshot


class OutputShape(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    width: int
    scalar_aggregate: bool


def output_shape(sql: str, catalog: CatalogSnapshot) -> OutputShape:
    expressions = parse(sql, read="sqlite")
    if len(expressions) != 1 or not isinstance(expressions[0], exp.Query):
        raise ValueError("Expected exactly one query")
    tree = expressions[0]
    # Only wildcard width needs catalog expansion. Invalid owner bindings can still
    # have an observable syntactic projection width; do not disguise it as semantic validity.
    if any(item.is_star for item in tree.selects):
        schema = {
            table.name: {column.name: column.data_type or "TEXT" for column in table.columns}
            for table in catalog.tables
        }
        expanded = qualify(
            tree, schema=schema, dialect="sqlite", validate_qualify_columns=False, identify=False
        )
        if not isinstance(expanded, exp.Query):
            raise ValueError("Wildcard expansion did not produce a query")
        tree = expanded
    scalar = (
        isinstance(tree, exp.Select)
        and not any(tree.args.get(key) for key in ("group", "having", "limit", "offset"))
        and any(
            item.find(exp.AggFunc) is not None
            and item.find(exp.Subquery) is None
            and item.find(exp.Window) is None
            for item in tree.selects
        )
    )
    return OutputShape(width=len(tree.selects), scalar_aggregate=bool(scalar))
