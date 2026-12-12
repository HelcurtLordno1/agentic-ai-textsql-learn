"""Bounded, model-free preparation of the pinned Complete Journey CSV snapshot."""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import shutil
import sqlite3
import tempfile
import time
import urllib.request
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zipfile import ZipFile

from pydantic import BaseModel, ConfigDict, Field

from agentic_text2sql.layer2_grounding.introspector import SQLiteIntrospector, readonly_sqlite_uri

DATASET_DIR = Path("datasets/dunnhumby_complete_journey")
LOAD_ORDER = (
    "campaign_desc",
    "product",
    "hh_demographic",
    "campaign_table",
    "coupon",
    "coupon_redempt",
    "transaction_data",
    "causal_data",
)
INTEGER_COLUMNS = frozenset({"START_DAY", "END_DAY", "DAY", "QUANTITY", "TRANS_TIME", "WEEK_NO"})
MONEY_COLUMNS = frozenset({"SALES_VALUE", "RETAIL_DISC", "COUPON_DISC", "COUPON_MATCH_DISC"})


class SetupError(ValueError):
    """A source, identity, or bounded setup check failed."""


class FilePin(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    bytes: int = Field(gt=0, le=800 * 1024 * 1024)
    rows: int = Field(gt=0, le=40_000_000)
    headers: list[str]


class DatasetPin(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    dataset_id: str
    snapshot_version: int = Field(ge=1)
    source_url: str
    download_url: str
    source_owner: str
    mirror_owner: str
    license: str
    redistribution: bool
    archive_filename: str
    archive_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    files: dict[str, FilePin]
    provenance_notes: list[str]


def sha256_file(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            value.update(block)
    return value.hexdigest()


def load_pin(path: Path) -> DatasetPin:
    pin = DatasetPin.model_validate_json(path.read_text())
    if set(pin.files) != {f"{name}.csv" for name in LOAD_ORDER}:
        raise SetupError("The source pin must contain exactly the eight reviewed CSVs")
    if Path(pin.archive_filename).name != pin.archive_filename:
        raise SetupError("Unsafe archive filename")
    return pin


def download_archive(destination: Path, pin: DatasetPin) -> None:
    """No credentials, auto-registration, model services, or unbounded download."""
    if destination.exists():
        if sha256_file(destination) != pin.archive_sha256:
            raise SetupError("Existing archive differs; refusing replacement")
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(prefix="download-", dir=destination.parent)
    temporary = Path(filename)
    try:
        with (
            os.fdopen(fd, "wb") as output,
            urllib.request.urlopen(pin.download_url, timeout=60) as response,
        ):
            size = 0
            start = time.monotonic()
            while block := response.read(1024 * 1024):
                size += len(block)
                if size > 400 * 1024 * 1024 or time.monotonic() - start > 600:
                    raise SetupError("Download byte/time bound exceeded")
                output.write(block)
            output.flush()
            os.fsync(output.fileno())
        if sha256_file(temporary) != pin.archive_sha256:
            raise SetupError("Downloaded archive SHA256 mismatch")
        # Publish without overwriting another setup's source.
        os.link(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def extract_source(archive: Path, raw: Path, pin: DatasetPin) -> None:
    """Allow only pinned flat members; preserve CSV bytes including whitespace."""
    if sha256_file(archive) != pin.archive_sha256:
        raise SetupError("Archive SHA256 mismatch")
    raw.mkdir(parents=True, exist_ok=True)
    with ZipFile(archive) as bundle:
        members = bundle.infolist()
        if len(members) != len(pin.files) or {m.filename for m in members} != set(pin.files):
            raise SetupError("Archive members differ from the eight reviewed files")
        for member in members:
            contract = pin.files[member.filename]
            if member.file_size != contract.bytes:
                raise SetupError(f"Uncompressed size differs: {member.filename}")
            target = raw / member.filename
            if target.exists():
                if (
                    target.stat().st_size != contract.bytes
                    or sha256_file(target) != contract.sha256
                ):
                    raise SetupError(f"Existing raw file differs: {member.filename}")
                continue
            fd, filename = tempfile.mkstemp(prefix="extract-", dir=raw)
            temporary = Path(filename)
            try:
                with os.fdopen(fd, "wb") as output, bundle.open(member) as source:
                    remaining = contract.bytes
                    while block := source.read(min(1024 * 1024, remaining + 1)):
                        remaining -= len(block)
                        if remaining < 0:
                            raise SetupError("Archive expansion exceeds manifest")
                        output.write(block)
                if remaining or sha256_file(temporary) != contract.sha256:
                    raise SetupError(f"Extracted bytes differ: {member.filename}")
                os.link(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)


def converted_rows(path: Path, contract: FilePin) -> Iterator[tuple[str | int | float, ...]]:
    """Preserve IDs/labels verbatim; type numeric fields without changing signs."""
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream)
        if next(reader, None) != contract.headers:
            raise SetupError(f"Header mismatch: {path.name}")
        count = 0
        for row in reader:
            count += 1
            if len(row) != len(contract.headers):
                raise SetupError(f"Row width mismatch: {path.name}:{count}")
            values: list[str | int | float] = []
            for column, value in zip(contract.headers, row, strict=True):
                try:
                    if column in INTEGER_COLUMNS:
                        values.append(int(value))
                    elif column in MONEY_COLUMNS:
                        number = float(value)
                        if not math.isfinite(number):
                            raise ValueError("nonfinite amount")
                        values.append(number)
                    else:
                        values.append(value)
                except ValueError as exc:
                    raise SetupError(
                        f"Invalid numeric field: {path.name}:{count}:{column}"
                    ) from exc
            yield tuple(values)
        if count != contract.rows:
            raise SetupError(f"Row count mismatch: {path.name}: {count} != {contract.rows}")


def _insert(
    connection: sqlite3.Connection,
    raw: Path,
    pin: DatasetPin,
    table: str,
    deadline: float,
    progress: Callable[[str], None],
) -> int:
    contract = pin.files[f"{table}.csv"]
    source = raw / f"{table}.csv"
    if source.stat().st_size != contract.bytes or sha256_file(source) != contract.sha256:
        raise SetupError(f"Source identity differs before import: {source.name}")
    placeholders = ",".join("?" for _ in contract.headers)
    count = 0
    batch: list[tuple[str | int | float, ...]] = []
    with connection:
        for row in converted_rows(source, contract):
            batch.append(row)
            if len(batch) == 5000:
                if time.monotonic() > deadline:
                    raise SetupError("Setup deadline exceeded")
                connection.executemany(f'INSERT INTO "{table}" VALUES ({placeholders})', batch)
                count += len(batch)
                batch.clear()
                if count % 1_000_000 == 0:
                    progress(f"{table}: {count:,}/{contract.rows:,}")
        if batch:
            connection.executemany(f'INSERT INTO "{table}" VALUES ({placeholders})', batch)
            count += len(batch)
    if sha256_file(source) != contract.sha256:
        raise SetupError(f"Source changed during import: {source.name}")
    progress(f"{table}: imported {count:,}")
    return count


def atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(prefix="json-", dir=path.parent)
    temporary = Path(filename)
    try:
        with os.fdopen(fd, "w") as output:
            json.dump(payload, output, ensure_ascii=False, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def prepare_database(
    raw: Path,
    database: Path,
    manifest: Path,
    *,
    dataset_dir: Path = DATASET_DIR,
    progress: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Build all rows once, atomically; never run a model or evaluation."""
    pin = load_pin(manifest)
    database.parent.mkdir(parents=True, exist_ok=True)
    if database.exists() or database.with_suffix(database.suffix + ".setup.json").exists():
        raise SetupError("Database or setup report exists; use verify, never silently rebuild")
    if shutil.disk_usage(database.parent).free < 5 * 1024**3:
        raise SetupError("Setup requires at least 5 GiB free disk")
    start = time.monotonic()
    deadline = start + 3600
    schema = dataset_dir / "schema.sql"
    indexes = dataset_dir / "indexes.sql"
    identities = {
        str(path): sha256_file(path) for path in (manifest, schema, indexes, Path(__file__))
    }
    with tempfile.TemporaryDirectory(prefix="journey-build-", dir=database.parent) as directory:
        staging = Path(directory) / "database.sqlite"
        connection = sqlite3.connect(staging)
        try:
            connection.executescript(
                "PRAGMA cache_size=-65536; PRAGMA mmap_size=0; PRAGMA threads=1; "
                "PRAGMA temp_store=FILE; PRAGMA synchronous=FULL; PRAGMA journal_mode=DELETE;"
            )
            # Keep source orphans. Declared FK edges are documented relationships,
            # with completeness audited rather than repaired through row deletion.
            connection.execute("PRAGMA foreign_keys=OFF")
            connection.set_progress_handler(lambda: int(time.monotonic() > deadline), 100_000)
            connection.executescript(schema.read_text())
            counts = {
                table: _insert(connection, raw, pin, table, deadline, progress)
                for table in LOAD_ORDER
            }
            progress("Building bounded single-thread SQL indexes")
            connection.executescript(indexes.read_text())
            if connection.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise SetupError("SQLite quick_check failed")
            actual = {
                table: int(connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
                for table in LOAD_ORDER
            }
            if actual != counts:
                raise SetupError("Imported and stored row counts differ")
            connection.commit()
        finally:
            connection.close()
        if any(sha256_file(Path(path)) != digest for path, digest in identities.items()):
            raise SetupError("Source/config identity changed while preparing data")
        catalog = SQLiteIntrospector().inspect(staging, "dunnhumby-complete-journey-v1")
        report: dict[str, Any] = {
            "status": "DATA_PREPARED_BENCHMARK_NOT_RUN",
            "created_at_utc": datetime.now(UTC).isoformat(),
            "database": str(database.resolve()),
            "database_sha256": sha256_file(staging),
            "row_counts": counts,
            "total_rows": sum(counts.values()),
            "catalog": catalog.model_dump(mode="json"),
            "source_identities": identities,
            "source_archive_sha256": pin.archive_sha256,
            "wall_seconds": time.monotonic() - start,
            "new_model_calls": 0,
            "benchmark_cases_executed": 0,
            "not_done": ["question/reference review", "model index", "end-to-end benchmark"],
            "provenance_notes": pin.provenance_notes,
            "limits": {
                "workers": 1,
                "insert_batch": 5000,
                "sqlite_cache_mib": 64,
                "sqlite_mmap": 0,
                "deadline_seconds": 3600,
            },
        }
        # A concurrent builder cannot clobber an existing database.
        os.link(staging, database)
        atomic_json(database.with_suffix(database.suffix + ".setup.json"), report)
    return report


def verify_database(database: Path, manifest: Path) -> dict[str, Any]:
    """Read-only identity and counts verification; no SQL benchmark questions."""
    report = json.loads(database.with_suffix(database.suffix + ".setup.json").read_text())
    pin = load_pin(manifest)
    if sha256_file(database) != report["database_sha256"]:
        raise SetupError("Prepared database bytes changed")
    if pin.archive_sha256 != report["source_archive_sha256"]:
        raise SetupError("Dataset identity changed")
    if report["source_identities"].get(str(manifest)) != sha256_file(manifest):
        raise SetupError("Manifest identity changed")
    with sqlite3.connect(readonly_sqlite_uri(database), uri=True) as connection:
        connection.execute("PRAGMA query_only=ON")
        for table in LOAD_ORDER:
            count = connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
            if count != pin.files[f"{table}.csv"].rows:
                raise SetupError(f"Prepared row count differs: {table}")
    return {"status": "VERIFIED_DATA_ONLY", "database_sha256": report["database_sha256"]}
