"""Build the project SQLite copy from the pinned BEAVER DW MySQL dump."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sqlite3
import zipfile
from contextlib import closing
from pathlib import Path

ARCHIVE_SHA256 = "34dd9d1dd4e644e24ac95be58c20bbc512a7681b9e25f2679950e91fab293b39"
MEMBER = "new_dw_indexed.sql"
COLUMN = re.compile(rb"  `([A-Za-z0-9_]+)` (varchar\(\d+\)|int|float) DEFAULT NULL,?\n")
INDEX = re.compile(rb"  KEY `([A-Za-z0-9_]+)` \((`[A-Za-z0-9_]+`(?:,`[A-Za-z0-9_]+`)*)\),?\n")
TABLE = re.compile(rb"CREATE TABLE `([A-Za-z0-9_]+)` \(\n")
INSERT = re.compile(rb"INSERT INTO `([A-Za-z0-9_]+)` VALUES (\(.*\));\n")
STRING = re.compile(rb"'[^'\\]*(?:\\.[^'\\]*)*'")
ESCAPE = re.compile(rb"\\(.)")
MYSQL_ESCAPES = {
    b"0": b"\x00",
    b"b": b"\x08",
    b"n": b"\n",
    b"r": b"\r",
    b"t": b"\t",
    b"Z": b"\x1a",
    b"'": b"'",
    b'"': b'"',
    b"\\": b"\\",
}


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def mysql_literal(match: re.Match[bytes]) -> bytes:
    literal = ESCAPE.sub(lambda escape: MYSQL_ESCAPES[escape[1]], match[0][1:-1])
    if b"\x00" in literal:
        return b"CAST(X'" + literal.hex().encode() + b"' AS TEXT)"
    return b"'" + literal.replace(b"'", b"''") + b"'"


def prepare(archive: Path, destination: Path, staging: Path) -> dict[str, object]:
    if digest(archive) != ARCHIVE_SHA256:
        raise ValueError("MySQL dump did not match pinned SHA-256")
    temporary = destination.with_suffix(".building")
    if destination.exists() or temporary.exists() or staging.exists():
        raise FileExistsError("Use a fresh destination; inspect any interrupted .building file")
    counts: dict[str, int] = {}
    ddl: list[str] = []
    indexes: list[str] = []
    current: str | None = None
    columns = 0
    with (
        zipfile.ZipFile(archive) as source,
        source.open(MEMBER) as stream,
        closing(sqlite3.connect(staging, cached_statements=0)) as db,
    ):
        # The unpublished staging database can be discarded on interruption.
        db.execute("PRAGMA journal_mode=OFF")
        db.execute("PRAGMA locking_mode=EXCLUSIVE")
        db.execute("PRAGMA cache_size=-65536")
        db.execute("PRAGMA temp_store=FILE")
        for line in stream:
            if header := TABLE.fullmatch(line):
                current = header[1].decode()
                ddl = []
            elif current is not None and (column := COLUMN.fullmatch(line)):
                name, mysql_type = column[1].decode(), column[2].decode()
                sqlite_type = {"int": "INTEGER", "float": "REAL"}.get(
                    mysql_type, "TEXT COLLATE NOCASE"
                )
                ddl.append(f'"{name}" {sqlite_type}')
                columns += 1
            elif current is not None and (index := INDEX.fullmatch(line)):
                # MySQL index names are table-local. SQLite index names are database-wide.
                indexes.append(
                    f'CREATE INDEX "{current}__{index[1].decode()}" '
                    f'ON "{current}" ({index[2].decode()})'
                )
            elif current is not None and line.startswith(b") ENGINE=InnoDB "):
                definition = ", ".join(ddl)
                db.execute(f'CREATE TABLE "{current}" ({definition})')
                counts[current] = 0
                current = None
            elif current is not None:
                raise ValueError(f"Unsupported DDL for {current} at column {len(ddl) + 1}")
            elif insert := INSERT.fullmatch(line):
                table = insert[1].decode()
                prior = db.total_changes
                values = STRING.sub(mysql_literal, insert[2]).decode("utf-8")
                db.execute(f'INSERT INTO "{table}" VALUES {values}')
                counts[table] += db.total_changes - prior
            elif line.strip() and not line.startswith(
                (
                    b"--",
                    b"/*!",
                    b"CREATE DATABASE ",
                    b"USE ",
                    b"LOCK TABLES ",
                    b"UNLOCK TABLES;",
                    b"DROP TABLE IF EXISTS ",
                )
            ):
                raise ValueError("Unsupported top-level statement in pinned dump")
        if current is not None or (len(counts), columns, len(indexes)) != (97, 1530, 192):
            raise ValueError("Unexpected DW schema dimensions")
        db.commit()
        for statement in indexes:
            db.execute(statement)
        db.commit()
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite quick_check failed")
    shutil.copyfile(staging, temporary)
    sqlite_sha256 = digest(staging)
    if digest(temporary) != sqlite_sha256:
        raise ValueError("Copied SQLite database did not match the verified staging file")
    temporary.replace(destination)
    staging.unlink()
    return {
        "archive_sha256": ARCHIVE_SHA256,
        "sqlite_sha256": sqlite_sha256,
        "tables": len(counts),
        "columns": columns,
        "indexes": len(indexes),
        "rows": sum(counts.values()),
        "rows_by_table": counts,
        "collation": "SQLite NOCASE (ASCII), source MySQL utf8mb4_0900_ai_ci",
        "sqlite_version": sqlite3.sqlite_version,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("local_dir", type=Path)
    parser.add_argument("--staging", type=Path, required=True)
    args = parser.parse_args()
    report = prepare(
        args.local_dir / "dw_mysql_dump.zip", args.local_dir / "dw.sqlite", args.staging
    )
    (args.local_dir / "sqlite-import.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(json.dumps({k: v for k, v in report.items() if k != "rows_by_table"}))


if __name__ == "__main__":
    main()
