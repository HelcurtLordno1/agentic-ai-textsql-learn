"""Offline CLI to build a catalog-pinned WarehouseSemanticAtlas from a read-only MySQL snapshot."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Literal, cast

from agentic_text2sql.adapters.mysql import MySQLClient, MySQLTarget
from agentic_text2sql.layer2_grounding.mysql_catalog import inspect_mysql
from agentic_text2sql.layer2_grounding.warehouse_atlas import build_warehouse_atlas


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Build a zero-gold, read-only WarehouseSemanticAtlas JSON for a MySQL schema."
    )
    parser.add_argument("--schema", required=True)
    parser.add_argument("--user", required=True, help="SELECT-only MySQL account (non-root).")
    parser.add_argument("--socket", required=True, help="Local MySQL socket path or named pipe.")
    parser.add_argument("--protocol", choices=("SOCKET", "PIPE"), default="SOCKET")
    parser.add_argument("--defaults-file", type=Path, default=None)
    parser.add_argument("--mysql-executable", type=Path, default=Path("mysql"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--sample-rows", type=int, default=200)
    parser.add_argument("--max-join-probes", type=int, default=160)
    args = parser.parse_args()

    target = MySQLTarget(
        executable=args.mysql_executable,
        schema=args.schema,
        user=args.user,
        socket=args.socket,
        protocol=cast(Literal["PIPE", "SOCKET"], args.protocol),
        defaults_file=args.defaults_file,
    )
    client = MySQLClient(target)
    catalog = inspect_mysql(client)
    atlas = build_warehouse_atlas(
        client,
        catalog,
        sample_rows=args.sample_rows,
        max_join_probes=args.max_join_probes,
    )
    atlas.save(args.output)
    print(
        f"Saved WarehouseSemanticAtlas for {atlas.db_id} "
        f"(tables={len(atlas.tables)}, joins={len(atlas.joins)}, hash={atlas.catalog_hash[:12]}) "
        f"-> {args.output}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
