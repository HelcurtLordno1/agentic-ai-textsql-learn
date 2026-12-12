"""Data preparation tests: preserve difficult source rows and fail closed."""

from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
from pathlib import Path
from zipfile import ZipFile

import pytest

from agentic_text2sql.data.complete_journey import (
    DATASET_DIR,
    LOAD_ORDER,
    SetupError,
    converted_rows,
    extract_source,
    load_pin,
    prepare_database,
    verify_database,
)
from scripts.audit_complete_journey import audit


@pytest.fixture
def journey_source(tmp_path: Path) -> tuple[Path, Path, Path]:
    template = json.loads((DATASET_DIR / "source_manifest.json").read_text())
    rows = {
        "campaign_desc": [["TypeA", "1", "1", "10"]],
        "product": [["2", "3", "GROCERY", "Private", "UNKNOWN", "X", " "]],
        "hh_demographic": [["65+", "U", "Unknown", "Unknown", "Unknown", "1", "None/Unknown", "4"]],
        "campaign_table": [["TypeA", "5", "1"]],
        "coupon": [["00123", "2", "1"], ["00123", "999", "1"]],
        "coupon_redempt": [["5", "2", "00123", "1"]],
        "transaction_data": [
            ["5", "1234567890123", "2", "2", "0", "1.39", "6", "-0.60", "35", "1", "0", "0"]
        ]
        * 2,
        "causal_data": [["999", "6", "1", "0", "A"]],
    }
    raw = tmp_path / "raw"
    raw.mkdir()
    archive = raw / "source.zip"
    with ZipFile(archive, "w") as bundle:
        for table in LOAD_ORDER:
            name = f"{table}.csv"
            path = raw / name
            headers = template["files"][name]["headers"]
            with path.open("w", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(headers)
                writer.writerows(rows[table])
            payload = path.read_bytes()
            template["files"][name] = {
                "sha256": hashlib.sha256(payload).hexdigest(),
                "bytes": len(payload),
                "rows": len(rows[table]),
                "headers": headers,
            }
            bundle.write(path, name)
    template["archive_sha256"] = hashlib.sha256(archive.read_bytes()).hexdigest()
    manifest = tmp_path / "source.json"
    manifest.write_text(json.dumps(template))
    return raw, manifest, tmp_path / "database.sqlite"


def test_prepare_preserves_missing_demographics_orphans_duplicates_and_values(
    journey_source: tuple[Path, Path, Path],
) -> None:
    raw, manifest, database = journey_source
    original = {path: path.read_bytes() for path in raw.iterdir()}
    report = prepare_database(raw, database, manifest, progress=lambda _: None)
    assert report["benchmark_cases_executed"] == report["new_model_calls"] == 0
    assert report["total_rows"] == 10
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM transaction_data").fetchone() == (2,)
        assert connection.execute(
            "SELECT COUNT(*) FROM coupon WHERE COUPON_UPC='00123'"
        ).fetchone() == (2,)
        assert connection.execute("SELECT CURR_SIZE_OF_PRODUCT FROM product").fetchone() == (" ",)
        assert connection.execute(
            "SELECT RETAIL_DISC, QUANTITY FROM transaction_data LIMIT 1"
        ).fetchone() == (-0.6, 0)
        assert connection.execute("SELECT BASKET_ID FROM transaction_data LIMIT 1").fetchone() == (
            "1234567890123",
        )
        assert connection.execute("PRAGMA foreign_key_check").fetchall()  # preserved, not dropped
        assert connection.execute("SELECT household_key FROM hh_demographic").fetchone() == ("4",)
    assert all(path.read_bytes() == payload for path, payload in original.items())
    assert verify_database(database, manifest)["status"] == "VERIFIED_DATA_ONLY"
    before = database.read_bytes()
    with pytest.raises(SetupError, match="exists"):
        prepare_database(raw, database, manifest)
    assert database.read_bytes() == before


def test_source_tamper_fails_without_publishing(journey_source: tuple[Path, Path, Path]) -> None:
    raw, manifest, database = journey_source
    with (raw / "coupon.csv").open("a") as output:
        output.write("bad,source,row\n")
    with pytest.raises(SetupError, match="identity"):
        prepare_database(raw, database, manifest, progress=lambda _: None)
    assert not database.exists()
    assert not list(database.parent.glob("journey-build-*"))


def test_wrong_declared_row_count_fails(journey_source: tuple[Path, Path, Path]) -> None:
    raw, manifest, database = journey_source
    data = json.loads(manifest.read_text())
    data["files"]["coupon.csv"]["rows"] = 99
    manifest.write_text(json.dumps(data))
    with pytest.raises(SetupError, match="Row count"):
        prepare_database(raw, database, manifest, progress=lambda _: None)
    assert not database.exists()


def test_archive_rejects_traversal_before_writing(journey_source: tuple[Path, Path, Path]) -> None:
    raw, manifest, _ = journey_source
    bad = raw / "bad.zip"
    with ZipFile(bad, "w") as bundle:
        bundle.writestr("../escape.csv", "x\n")
    data = json.loads(manifest.read_text())
    data["archive_sha256"] = hashlib.sha256(bad.read_bytes()).hexdigest()
    manifest.write_text(json.dumps(data))
    target = raw / "extracted"
    with pytest.raises(SetupError, match="members"):
        extract_source(bad, target, load_pin(manifest))
    assert not (raw / "escape.csv").exists()
    assert not list(target.iterdir())


def test_extract_never_replaces_modified_raw(journey_source: tuple[Path, Path, Path]) -> None:
    raw, manifest, _ = journey_source
    target = raw / "coupon.csv"
    target.write_text("user changed this file")
    with pytest.raises(SetupError, match="Existing raw"):
        extract_source(raw / "source.zip", raw, load_pin(manifest))
    assert target.read_text() == "user changed this file"


def test_nan_is_not_an_amount(journey_source: tuple[Path, Path, Path]) -> None:
    raw, manifest, _ = journey_source
    path = raw / "transaction_data.csv"
    path.write_text(path.read_text().replace("1.39", "NaN"))
    with pytest.raises(SetupError, match="numeric"):
        list(converted_rows(path, load_pin(manifest).files[path.name]))


def test_interrupted_build_leaves_no_published_database(
    journey_source: tuple[Path, Path, Path],
) -> None:
    raw, manifest, database = journey_source

    def stop(_: str) -> None:
        raise RuntimeError("deliberate interruption")

    with pytest.raises(RuntimeError, match="interruption"):
        prepare_database(raw, database, manifest, progress=stop)
    assert not database.exists()
    assert not list(database.parent.glob("journey-build-*"))
    prepare_database(raw, database, manifest, progress=lambda _: None)
    assert verify_database(database, manifest)["status"] == "VERIFIED_DATA_ONLY"


def test_verify_rejects_changed_manifest(journey_source: tuple[Path, Path, Path]) -> None:
    raw, manifest, database = journey_source
    prepare_database(raw, database, manifest, progress=lambda _: None)
    data = json.loads(manifest.read_text())
    data["files"]["coupon.csv"]["rows"] += 1
    manifest.write_text(json.dumps(data))
    with pytest.raises(SetupError, match="Manifest"):
        verify_database(database, manifest)


def test_audit_measures_orphans_without_changing_data(
    journey_source: tuple[Path, Path, Path],
) -> None:
    raw, manifest, database = journey_source
    prepare_database(raw, database, manifest, progress=lambda _: None)
    report = audit(database, database.parent / "audit.json")
    assert report["database_unchanged"]
    assert all(check["status"] == "OK" for check in report["checks"].values())
    assert report["checks"]["households_without_demographics"]["values"]["households"] == 1
    assert report["checks"]["promotion_product_orphans"]["values"]["rows"] == 1
    assert report["checks"]["population"]["values"]["baskets"] == 1
    assert report["new_model_calls"] == report["benchmark_cases_executed"] == 0


def test_audit_output_cannot_replace_database(journey_source: tuple[Path, Path, Path]) -> None:
    raw, manifest, database = journey_source
    prepare_database(raw, database, manifest, progress=lambda _: None)
    with pytest.raises(ValueError, match="must not replace"):
        audit(database, database)
    assert verify_database(database, manifest)["status"] == "VERIFIED_DATA_ONLY"
