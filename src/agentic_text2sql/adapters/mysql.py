"""Bounded MySQL 8 query adapter through the local native client.

A preconfigured SELECT-only account is required. Session setup and the query use
one connection. The client runs in binary mode with local infile disabled.
"""

from __future__ import annotations

import re
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from agentic_text2sql.contracts.validation import ErrorClass, ResultPreview
from agentic_text2sql.exceptions import Text2SQLError

_NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"
# mysql.exe emits literal XML 1.0 control bytes. Escape them reversibly.
_CONTROL = re.compile(rb"[\x00-\x08\x0b-\x0d\x0e-\x1f]")
_ESCAPE = "\ue000"
_UNESCAPE = re.compile(_ESCAPE + r"(X|[0-9a-f]{2};)")
_ERROR = re.compile(rb"(?m)^ERROR (\d+)\b")
_IDENT_RE = rb"([A-Za-z_][A-Za-z0-9_]{0,63}(?:\.[A-Za-z_][A-Za-z0-9_]{0,63}){0,2})"
_UNKNOWN_COLUMN = re.compile(rb"Unknown column '" + _IDENT_RE + rb"'")
_AMBIGUOUS_COLUMN = re.compile(rb"Column '" + _IDENT_RE + rb"' in .+ is ambiguous")
_GROUP_BY_COLUMN = re.compile(rb"contains nonaggregated column '" + _IDENT_RE + rb"'")
_UNKNOWN_TABLE = re.compile(
    rb"Table '([A-Za-z_][A-Za-z0-9_]{0,63}(?:\.[A-Za-z_][A-Za-z0-9_]{0,63})?)' doesn't exist"
)
_UNKNOWN_FUNCTION = re.compile(
    rb"FUNCTION ([A-Za-z_][A-Za-z0-9_]{0,63}(?:\.[A-Za-z_][A-Za-z0-9_]{0,63})?) does not exist"
)
_SYNTAX_NEAR = re.compile(rb"syntax to use near '([^'\r\n]{1,64})' at line (\d+)")
MYSQL_ERRORS = {
    1052: ErrorClass.AMBIGUOUS_COLUMN,
    1054: ErrorClass.UNKNOWN_COLUMN,
    1055: ErrorClass.AGGREGATION_ERROR,
    1064: ErrorClass.SYNTAX_ERROR,
    1111: ErrorClass.AGGREGATION_ERROR,
    1140: ErrorClass.AGGREGATION_ERROR,
    1146: ErrorClass.UNKNOWN_TABLE,
    1235: ErrorClass.DIALECT_ERROR,
    1248: ErrorClass.DIALECT_ERROR,
    1250: ErrorClass.DIALECT_ERROR,
    1305: ErrorClass.TYPE_OR_FUNCTION_ERROR,
    1356: ErrorClass.POLICY_VIOLATION,
    1370: ErrorClass.POLICY_VIOLATION,
    1142: ErrorClass.POLICY_VIOLATION,
    3024: ErrorClass.TIMEOUT,
    3593: ErrorClass.DIALECT_ERROR,
}


class MySQLQueryError(Text2SQLError):
    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        category: ErrorClass,
        identifier: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.category = category
        self.identifier = identifier


@dataclass(frozen=True)
class MySQLTarget:
    executable: Path
    schema: str
    user: str
    socket: str
    protocol: Literal["PIPE", "SOCKET"] = "SOCKET"
    defaults_file: Path | None = None

    def __post_init__(self) -> None:
        if not self.schema or not self.user or not self.socket:
            raise ValueError("MySQL requires a schema, SELECT-only user, and local socket")
        if self.user.casefold() == "root":
            raise ValueError("Use a SELECT-only account for query execution")


@dataclass
class MySQLRows:
    columns: list[str]
    rows: list[list[str | None]]
    elapsed_ms: float = 0


def quote_mysql(identifier: str) -> str:
    return "`" + identifier.replace("`", "``") + "`"


def parse_mysql_xml(payload: bytes, *, windows_newlines: bool = False) -> MySQLRows:
    # Remove Windows formatting CRLF before protecting literal control bytes.
    # Windows translates every output LF, including those inside a cell.
    if windows_newlines:
        payload = payload.replace(b"\r\n", b"\n")
    payload = payload.replace(_ESCAPE.encode(), (_ESCAPE + "X").encode())
    protected = _CONTROL.sub(lambda m: _ESCAPE.encode() + m[0].hex().encode() + b";", payload)
    root = ET.fromstring(protected)
    if root.tag != "resultset":
        raise ET.ParseError("Expected exactly one MySQL result set")

    def restore(value: str) -> str:
        return _UNESCAPE.sub(lambda m: _ESCAPE if m[1] == "X" else chr(int(m[1][:-1], 16)), value)

    columns: list[str] = []
    rows: list[list[str | None]] = []
    for row in root.findall("row"):
        fields = row.findall("field")
        names = [restore(field.attrib["name"]) for field in fields]
        if not rows:
            columns = names
        elif columns != names:
            raise ET.ParseError("MySQL result column metadata changed")
        rows.append(
            [None if field.get(_NIL) == "true" else restore(field.text or "") for field in fields]
        )
    return MySQLRows(columns, rows)


class MySQLClient:
    def __init__(self, target: MySQLTarget, *, epoch: int | None = None) -> None:
        if epoch is not None and not 1 <= epoch <= 2**31 - 1:
            raise ValueError("MySQL session timestamp is outside the supported range")
        self.target = target
        self.epoch = epoch

    @staticmethod
    def _parse_mysql_error(data: bytes) -> MySQLQueryError:
        """Extract sanitized error code, category, and syntax/identifier token from CLI output."""
        match = _ERROR.search(data)
        code = int(match[1]) if match else None
        identifier: str | None = None
        if match is not None:
            pattern = {
                1052: _AMBIGUOUS_COLUMN,
                1054: _UNKNOWN_COLUMN,
                1055: _GROUP_BY_COLUMN,
                1146: _UNKNOWN_TABLE,
                1305: _UNKNOWN_FUNCTION,
            }.get(code or 0)
            if pattern is not None:
                detail = pattern.search(data, match.start())
                if detail is not None:
                    identifier = detail[1].decode("ascii", errors="replace")
            elif code == 1064:
                syn = _SYNTAX_NEAR.search(data, match.start())
                if syn is not None:
                    snippet = syn[1].decode("ascii", errors="replace")
                    line_no = syn[2].decode("ascii", errors="replace")
                    identifier = f"near '{snippet}' (line {line_no})"
        return MySQLQueryError(
            f"MySQL query failed ({code if code is not None else 'client'})",
            code=code,
            identifier=identifier,
            category=MYSQL_ERRORS.get(code or 0, ErrorClass.UNKNOWN_RUNTIME_ERROR),
        )

    def fetch(
        self,
        sql: str,
        *,
        timeout_seconds: float = 10,
        max_bytes: int = 2_000_000,
        preview_limit: int | None = None,
    ) -> MySQLRows:
        """Execute trusted, already policy-checked SQL with byte and wall bounds."""
        if not 0 < timeout_seconds <= 120 or not 0 < max_bytes <= 64 * 2**20:
            raise ValueError("MySQL query exceeds supported resource bounds")
        if preview_limit is not None and not 2 <= preview_limit <= 201:
            raise ValueError("Invalid session preview limit")
        t = self.target
        command = [
            str(t.executable),
            f"--defaults-file={t.defaults_file}" if t.defaults_file else "--no-defaults",
            f"--protocol={t.protocol}",
            f"--socket={t.socket}",
            f"--user={t.user}",
            f"--database={t.schema}",
            "--connect-timeout=3",
            "--default-character-set=utf8mb4",
            "--binary-mode",
            "--local-infile=0",
            "--quick",
            "--xml",
            "--skip-force",
        ]
        prefix = (
            "SET SESSION time_zone = '+00:00';"
            "SET SESSION sql_mode = 'ONLY_FULL_GROUP_BY,STRICT_TRANS_TABLES,"
            "NO_ZERO_IN_DATE,NO_ZERO_DATE,ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION';"
            f"SET SESSION max_execution_time = {max(1, int(timeout_seconds * 1000))};"
            + (f"SET SESSION timestamp = {self.epoch};" if self.epoch is not None else "")
            + (f"SET SESSION sql_select_limit = {preview_limit};" if preview_limit else "")
            + "START TRANSACTION READ ONLY;\n"
        )
        request = (prefix + sql.rstrip().removesuffix(";") + ";\n").encode()
        started = time.monotonic()
        expired = threading.Event()
        try:
            with subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
            ) as proc:
                assert proc.stdin is not None and proc.stdout is not None

                def expire() -> None:
                    expired.set()
                    proc.kill()

                deadline = threading.Timer(timeout_seconds + 3, expire)
                deadline.start()
                try:
                    try:
                        proc.stdin.write(request)
                        proc.stdin.close()
                    except BrokenPipeError:
                        pass
                    data = proc.stdout.read(max_bytes + 1)
                    if expired.is_set():
                        raise MySQLQueryError(
                            "MySQL client exceeded wall deadline", category=ErrorClass.TIMEOUT
                        )
                    if len(data) > max_bytes:
                        raise MySQLQueryError(
                            "MySQL result exceeded its byte budget",
                            category=ErrorClass.RESULT_LIMIT,
                        )
                    if proc.wait(timeout=3):
                        raise self._parse_mysql_error(data)
                finally:
                    deadline.cancel()
                    deadline.join()
                    if proc.poll() is None:
                        proc.kill()
        except subprocess.TimeoutExpired as exc:
            raise MySQLQueryError(
                "MySQL client exceeded wall deadline", category=ErrorClass.TIMEOUT
            ) from exc
        except OSError as exc:
            raise MySQLQueryError(
                "MySQL client could not be started", category=ErrorClass.UNKNOWN_RUNTIME_ERROR
            ) from exc
        try:
            result = parse_mysql_xml(data, windows_newlines=t.executable.suffix.lower() == ".exe")
        except (ET.ParseError, KeyError) as exc:
            raise MySQLQueryError(
                "MySQL result transport was incomplete or invalid",
                category=ErrorClass.UNKNOWN_RUNTIME_ERROR,
            ) from exc
        result.elapsed_ms = (time.monotonic() - started) * 1000
        return result

    def preview(
        self, sql: str, *, timeout_seconds: float = 10, max_rows: int = 200
    ) -> ResultPreview:
        if not 1 <= max_rows <= 200 or not 0 < timeout_seconds <= 30:
            raise ValueError("Invalid MySQL preview row or timeout budget")
        result = self.fetch(sql, timeout_seconds=timeout_seconds, preview_limit=max_rows + 1)
        return ResultPreview(
            columns=result.columns,
            rows=[list(row) for row in result.rows[:max_rows]],
            truncated=len(result.rows) > max_rows,
            elapsed_ms=result.elapsed_ms,
        )
