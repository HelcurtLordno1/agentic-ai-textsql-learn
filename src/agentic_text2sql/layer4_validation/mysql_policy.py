"""MySQL read-query admission. The native engine binds columns and aliases."""

from __future__ import annotations

import re

import sqlglot
from sqlglot import exp
from sqlglot.errors import OptimizeError
from sqlglot.optimizer.scope import Scope, traverse_scope

from agentic_text2sql.contracts.catalog import CatalogSnapshot
from agentic_text2sql.contracts.validation import ErrorClass, PolicyDecision

# Anonymous functions are unresolved by the parser. Only built-ins with
# read-only behavior are admitted. Native grants remain a separate boundary.
_READ_BUILTINS = {
    "ASCII",
    "BIN",
    "CHAR_LENGTH",
    "CRC32",
    "DATEDIFF",
    "DAYOFMONTH",
    "ELT",
    "FIND_IN_SET",
    "FROM_DAYS",
    "HEX",
    "INET6_NTOA",
    "INET_NTOA",
    "JSON_LENGTH",
    "JSON_KEYS",
    "JSON_TYPE",
    "LEFT",
    "LOCATE",
    "MD5",
    "MONTHNAME",
    "OCT",
    "QUARTER",
    "REPEAT",
    "RIGHT",
    "SHA",
    "SHA1",
    "SHA2",
    "SIGN",
    "SPACE",
    "STRCMP",
    "TIME_TO_SEC",
    "TO_DAYS",
    "UNHEX",
    "WEEKDAY",
    "WEEKOFYEAR",
    "YEARWEEK",
}
_BLOCKED = (
    exp.Into,
    exp.Lock,
    exp.Command,
    exp.DML,
    exp.DDL,
    exp.Parameter,
    exp.SessionParameter,
    exp.PropertyEQ,
    exp.Hint,
)
_CLIENT_COMMAND = re.compile(r"(?im)^\s*(?:delimiter\b|\\)")


def parse_mysql_read(sql: str) -> exp.Query:
    if not sql.strip() or len(sql.encode()) > 48_000:
        raise ValueError("Query is empty or exceeds the SQL size budget")
    if "\x00" in sql or "/*" in sql or _CLIENT_COMMAND.search(sql):
        raise PermissionError("SQL comments, hints and client commands are forbidden")
    try:
        tokens = sqlglot.Dialect.get_or_raise("mysql").tokenize(sql)
        if any(token.comments for token in tokens):
            raise PermissionError("SQL comments are forbidden")
        trees = sqlglot.parse(sql, read="mysql")
    except sqlglot.errors.SqlglotError as exc:
        raise ValueError("Invalid MySQL syntax") from exc
    if len(trees) != 1:
        raise ValueError("Expected one MySQL query")
    tree = trees[0]
    if not isinstance(tree, exp.Query) or tree.find(*_BLOCKED):
        raise PermissionError("Only read queries without session side effects are supported")
    for function in tree.find_all(exp.Anonymous):
        if function.name.upper() not in _READ_BUILTINS:
            raise PermissionError("Unresolved or side-effectful MySQL function")
    return tree


def physical_sources(tree: exp.Query) -> tuple[exp.Table, ...]:
    sources: list[exp.Table] = []
    for scope in traverse_scope(tree):
        for reference, source in scope.selected_sources.values():
            if isinstance(source, Scope):
                if isinstance(reference, exp.Table) and (reference.db or reference.catalog):
                    raise PermissionError("Qualified CTE references are forbidden")
            elif isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier):
                sources.append(source)
            else:
                raise PermissionError("Unsupported query source")
    return tuple(sources)


class MySQLSafetyPolicy:
    def evaluate(
        self, sql: str, catalog: CatalogSnapshot, *, require_source: bool = True
    ) -> PolicyDecision:
        try:
            tree = parse_mysql_read(sql)
            sources = physical_sources(tree)
        except PermissionError as exc:
            return PolicyDecision(
                allowed=False, error_class=ErrorClass.POLICY_VIOLATION, safe_message=str(exc)
            )
        except (ValueError, OptimizeError) as exc:
            return PolicyDecision(
                allowed=False, error_class=ErrorClass.SYNTAX_ERROR, safe_message=str(exc)
            )
        allowed = {t.name.casefold() for t in catalog.tables}
        if any(
            t.catalog or (t.db and t.db.casefold() != catalog.db_id.casefold()) for t in sources
        ):
            return PolicyDecision(
                allowed=False,
                error_class=ErrorClass.POLICY_VIOLATION,
                safe_message="Query references a schema outside the configured catalog",
            )
        for table in sources:
            if table.name.casefold() not in allowed:
                return PolicyDecision(
                    allowed=False,
                    error_class=ErrorClass.UNKNOWN_TABLE,
                    safe_message=f"Unknown catalog relation: {table.name}",
                )
        # A catalog reference in an unused CTE does not ground a constant result.
        if require_source:
            reachable: list[Scope] = []
            scopes = traverse_scope(tree)
            if scopes:
                reachable.append(scopes[-1])
            elif not sources:
                reachable = []
            seen: set[int] = set()
            has_source = False
            while reachable and not has_source:
                scope = reachable.pop()
                if id(scope) in seen:
                    continue
                seen.add(id(scope))
                for _, source in scope.selected_sources.values():
                    if isinstance(source, exp.Table):
                        has_source = True
                    elif isinstance(source, Scope):
                        reachable.append(source)
                reachable.extend(scope.union_scopes + scope.subquery_scopes)
            if not has_source:
                return PolicyDecision(
                    allowed=False,
                    error_class=ErrorClass.MISSING_EVIDENCE,
                    safe_message="Answer has no reachable catalog relation",
                )
        # Preserve native SQL exactly. The AST is used for admission only.
        return PolicyDecision(allowed=True, normalized_sql=sql.strip())
