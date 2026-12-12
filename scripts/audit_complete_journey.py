"""Read-only data quality counts, never model calls or benchmark scoring."""

from __future__ import annotations

import argparse
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from agentic_text2sql.data.complete_journey import atomic_json, sha256_file
from agentic_text2sql.layer2_grounding.introspector import readonly_sqlite_uri

QUERIES = {
    "population": """
        SELECT COUNT(DISTINCT household_key) AS households,
               COUNT(DISTINCT BASKET_ID) AS baskets, MIN(DAY) AS first_day,
               MAX(DAY) AS last_day, MIN(WEEK_NO) AS first_week, MAX(WEEK_NO) AS last_week,
               SUM(QUANTITY=0) AS zero_quantity_rows, SUM(SALES_VALUE=0) AS zero_value_rows,
               SUM(RETAIL_DISC>0) AS positive_retail_discounts,
               SUM(COUPON_DISC>0) AS positive_coupon_discounts,
               SUM(COUPON_MATCH_DISC>0) AS positive_coupon_match_discounts
        FROM transaction_data
    """,
    "households_without_demographics": """
        SELECT COUNT(*) AS households FROM (
            SELECT DISTINCT t.household_key FROM transaction_data t
            LEFT JOIN hh_demographic d ON t.household_key=d.household_key
            WHERE d.household_key IS NULL
        )
    """,
    "transaction_product_orphans": """
        SELECT COUNT(*) AS rows FROM transaction_data t
        LEFT JOIN product p ON t.PRODUCT_ID=p.PRODUCT_ID WHERE p.PRODUCT_ID IS NULL
    """,
    "promotion_product_orphans": """
        SELECT COUNT(*) AS rows FROM causal_data t
        LEFT JOIN product p ON t.PRODUCT_ID=p.PRODUCT_ID WHERE p.PRODUCT_ID IS NULL
    """,
    "coupon_product_orphans": """
        SELECT COUNT(*) AS rows FROM coupon c LEFT JOIN product p ON c.PRODUCT_ID=p.PRODUCT_ID
        WHERE p.PRODUCT_ID IS NULL
    """,
    "campaign_orphans": """
        SELECT
          (SELECT COUNT(*) FROM coupon c LEFT JOIN campaign_desc d ON c.CAMPAIGN=d.CAMPAIGN
           WHERE d.CAMPAIGN IS NULL) AS coupon_rows,
          (SELECT COUNT(*) FROM coupon_redempt c LEFT JOIN campaign_desc d ON c.CAMPAIGN=d.CAMPAIGN
           WHERE d.CAMPAIGN IS NULL) AS redemption_rows,
          (SELECT COUNT(*) FROM campaign_table c LEFT JOIN campaign_desc d ON c.CAMPAIGN=d.CAMPAIGN
           WHERE d.CAMPAIGN IS NULL) AS targeted_household_rows
    """,
    "promotion_key_multiplicity": """
        SELECT COUNT(*) AS repeated_keys, COALESCE(SUM(n-1),0) AS extra_rows, MAX(n) AS max_rows
        FROM (SELECT COUNT(*) AS n FROM causal_data GROUP BY PRODUCT_ID,STORE_ID,WEEK_NO
              HAVING COUNT(*)>1)
    """,
    "coupon_key_multiplicity": """
        SELECT COUNT(*) AS repeated_keys, COALESCE(SUM(n-1),0) AS extra_rows, MAX(n) AS max_rows
        FROM (SELECT COUNT(*) AS n FROM coupon GROUP BY COUPON_UPC,PRODUCT_ID,CAMPAIGN
              HAVING COUNT(*)>1)
    """,
    "redemptions_without_coupon_mapping": """
        SELECT COUNT(*) AS rows FROM coupon_redempt r WHERE NOT EXISTS (
            SELECT 1 FROM coupon c WHERE c.COUPON_UPC=r.COUPON_UPC AND c.CAMPAIGN=r.CAMPAIGN
        )
    """,
    "campaign_type_disagreements": """
        SELECT COUNT(*) AS rows FROM campaign_table c JOIN campaign_desc d USING(CAMPAIGN)
        WHERE c.DESCRIPTION != d.DESCRIPTION
    """,
    "catalog_placeholders": """
        SELECT SUM(trim(CURR_SIZE_OF_PRODUCT)='') AS blank_package_sizes,
               SUM(COMMODITY_DESC='NO COMMODITY DESCRIPTION') AS unspecified_commodities
        FROM product
    """,
    "demographic_unknowns": """
        SELECT SUM(HOMEOWNER_DESC='Unknown') AS unknown_homeownership,
               SUM(MARITAL_STATUS_CODE='U') AS unknown_marital_status,
               SUM(KID_CATEGORY_DESC='None/Unknown') AS ambiguous_kids_category
        FROM hh_demographic
    """,
}


def audit(database: Path, output: Path) -> dict[str, Any]:
    # Only aggregate inspection; source rows are never modified.
    protected = {
        database.resolve(),
        database.with_suffix(database.suffix + ".setup.json").resolve(),
    }
    if output.resolve() in protected:
        raise ValueError("Audit output must not replace the database or its setup identity")
    before = sha256_file(database)
    report: dict[str, Any] = {
        "status": "DATA_AUDIT_ONLY",
        "database_sha256": before,
        "new_model_calls": 0,
        "benchmark_cases_executed": 0,
        "checks": {},
    }
    with sqlite3.connect(readonly_sqlite_uri(database), uri=True) as connection:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA cache_size=-65536")
        connection.execute("PRAGMA mmap_size=0")
        connection.execute("PRAGMA temp_store=FILE")
        connection.execute("PRAGMA threads=1")
        for name, query in QUERIES.items():
            start = time.monotonic()
            connection.set_progress_handler(
                lambda begin=start: int(time.monotonic() - begin > 180), 100_000
            )
            try:
                cursor = connection.execute(query)
                fields = [item[0] for item in cursor.description or []]
                values = cursor.fetchone()
                result: dict[str, Any] = {
                    "status": "OK",
                    "values": dict(zip(fields, values or (), strict=True)),
                }
            except sqlite3.Error as exc:
                result = {"status": "ERROR", "error": str(exc)}
                report["status"] = "DATA_AUDIT_INCOMPLETE"
            result["wall_seconds"] = time.monotonic() - start
            report["checks"][name] = result
            atomic_json(output, report)
            print(name, json.dumps(result), flush=True)
    if sha256_file(database) != before:
        raise RuntimeError("Read-only audit changed the prepared database")
    report["database_unchanged"] = True
    atomic_json(output, report)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database", type=Path, default=Path("data/processed/dunnhumby_complete_journey_v1.sqlite")
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("data/artifacts/enterprise-data-20261117/database-audit.json"),
    )
    args = parser.parse_args()
    result = audit(args.database, args.output)
    if result["status"] != "DATA_AUDIT_ONLY":
        raise SystemExit("Some data checks did not complete; inspect the audit report")


if __name__ == "__main__":
    main()
