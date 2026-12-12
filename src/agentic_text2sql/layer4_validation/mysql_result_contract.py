"""Use explicit question grain to check or compile a grouped MySQL query."""

from __future__ import annotations

import re
from dataclasses import dataclass

from sqlglot import exp
from sqlglot.optimizer.scope import Scope, build_scope

_GRAIN = re.compile(r"\b(?P<strict>(?:exactly )?one row per|for each)\s+(?P<label>[^,;.?!]+)", re.I)


def identifier_words(text: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", text.casefold()))


@dataclass(frozen=True)
class GroupGrain:
    grain: exp.Column
    extras: tuple[exp.Column, ...]
    explicit_single_row: bool

    @property
    def message(self) -> str:
        extra = ", ".join(key.sql(dialect="mysql") for key in self.extras)
        return (
            f"The question requests rows per {self.grain.name}. "
            f"Grouping also by {extra} can split that unit. "
            "Check the requested output, aggregation and complete join keys. "
            "When the question requests detail rows and a group total, retain the detail "
            "and compute the total at the named unit with a window or separate aggregate."
        )


def check_group_grain(question: str, tree: exp.Query) -> GroupGrain | None:
    match = _GRAIN.search(question)
    if not match or not isinstance(tree, exp.Select):
        return None
    label = identifier_words(match.group("label"))
    aggregate = tree
    if not tree.args.get("group"):
        scope = build_scope(tree)
        if scope is None or len(scope.selected_sources) != 1:
            return None
        source = next(iter(scope.selected_sources.values()))[1]
        if not isinstance(source, Scope) or not isinstance(source.expression, exp.Select):
            return None
        aggregate = source.expression
    group = aggregate.args.get("group")
    if group is None or not all(isinstance(key, exp.Column) for key in group.expressions):
        return None
    matching = [key for key in group.expressions if identifier_words(key.name) == label]
    if len(matching) != 1 or len(group.expressions) < 2:
        return None
    grain = matching[0]
    extras = tuple(column for column in group.expressions if column != grain)
    if not extras:
        return None
    return GroupGrain(grain, extras, match.group("strict").casefold() != "for each")


def compile_explicit_grain(tree: exp.Query, contract: GroupGrain) -> str | None:
    """Compile the explicitly requested single grain on a direct aggregate SELECT."""
    if not (
        contract.explicit_single_row
        and isinstance(tree, exp.Select)
        and isinstance(tree.args.get("group"), exp.Group)
        and any(isinstance(node, exp.AggFunc) for item in tree.selects for node in item.walk())
    ):
        return None
    if any(
        tree.args.get(key) for key in ("having", "distinct", "order", "limit", "offset", "with_")
    ):
        return None
    if tree.find(exp.Window, exp.Subquery) or any(proj.is_star for proj in tree.selects):
        return None
    extras = {column.name.casefold() for column in contract.extras}
    if any(
        col.name.casefold() in extras for item in tree.selects for col in item.find_all(exp.Column)
    ):
        return None
    grouped = tree.copy()
    grouped.set("group", exp.Group(expressions=[contract.grain.copy()]))
    return grouped.sql(dialect="mysql")
