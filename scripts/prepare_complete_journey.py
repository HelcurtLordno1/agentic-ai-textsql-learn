"""Prepare or verify data only. This command has no model/benchmark entrypoint."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from agentic_text2sql.data.complete_journey import (
    download_archive,
    extract_source,
    load_pin,
    prepare_database,
    verify_database,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "verify"))
    parser.add_argument("--download", action="store_true")
    parser.add_argument("--raw", type=Path, default=Path("data/raw/dunnhumby_complete_journey_v1"))
    parser.add_argument(
        "--database", type=Path, default=Path("data/processed/dunnhumby_complete_journey_v1.sqlite")
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=Path("datasets/dunnhumby_complete_journey/source_manifest.json"),
    )
    args = parser.parse_args()
    if args.action == "verify":
        if args.download:
            parser.error("verify is read-only; --download is only valid for prepare")
        result = verify_database(args.database, args.manifest)
    else:
        pin = load_pin(args.manifest)
        archive = args.raw / pin.archive_filename
        if args.download:
            download_archive(archive, pin)
        extract_source(archive, args.raw, pin)
        result = prepare_database(args.raw, args.database, args.manifest)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
