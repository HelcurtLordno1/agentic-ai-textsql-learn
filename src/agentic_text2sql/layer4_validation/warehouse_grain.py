"""Positive catalog evidence for a possible omitted composite-key component."""

from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

from agentic_text2sql.contracts.catalog import CatalogSnapshot
from agentic_text2sql.layer2_grounding.warehouse_relations import declared_relationships


def composite_key_warnings(tree: exp.Query, catalog: CatalogSnapshot) -> list[str]:
    """Flag partial explicit FK matches. Filters can still make the join intentional."""
    edges = [edge for edge in declared_relationships(catalog) if len(edge.pairs) > 1]
    if not edges:
        return []
    warnings: set[str] = set()
    for scope in traverse_scope(tree):
        physical = {
            alias.casefold(): source.name.casefold()
            for alias, (_, source) in scope.selected_sources.items()
            if isinstance(source, exp.Table)
        }
        if not isinstance(scope.expression, exp.Select):
            continue
        for join in scope.expression.args.get("joins", ()):
            on = join.args.get("on")
            if on is None:
                continue
            bindings: dict[tuple[str, str], set[tuple[str, str]]] = {}
            tests = [on]
            while tests:
                test = tests.pop()
                if isinstance(test, exp.And):
                    tests.extend((test.this, test.expression))
                    continue
                if not isinstance(test, exp.EQ):
                    continue
                left, right = test.this, test.expression
                if not isinstance(left, exp.Column) or not isinstance(right, exp.Column):
                    continue
                a, b = left.table.casefold(), right.table.casefold()
                if a == b or a not in physical or b not in physical:
                    continue
                bindings.setdefault((a, b), set()).add(
                    (left.name.casefold(), right.name.casefold())
                )
                bindings.setdefault((b, a), set()).add(
                    (right.name.casefold(), left.name.casefold())
                )
            for (a, b), pairs in bindings.items():
                for edge in edges:
                    if physical[a] != edge.source_table.casefold() or (
                        physical[b] != edge.target_table.casefold()
                    ):
                        continue
                    required = {(x.casefold(), y.casefold()) for x, y in edge.pairs}
                    if required & pairs and not required <= pairs:
                        warnings.add(
                            f"PARTIAL_COMPOSITE_FK:{edge.source_table}->{edge.target_table}"
                        )
    return sorted(warnings)
