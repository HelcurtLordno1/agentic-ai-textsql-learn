"""Build the DW warehouse evidence bundle from the native snapshot alone."""

from __future__ import annotations

import argparse
from pathlib import Path

from agentic_text2sql.adapters.mysql import MySQLClient, MySQLTarget
from agentic_text2sql.layer2_grounding.mysql_catalog import inspect_mysql
from agentic_text2sql.layer2_grounding.warehouse_evidence import profile_warehouse
from agentic_text2sql_eval.runtime_checkpoint import atomic_json
from scripts.prepare_beaver_dw import digest
from scripts.score_beaver_dw import MYSQL, PIPE, mysql_instance


def build(local: Path, output: Path) -> None:
    if output.exists():
        raise ValueError("Choose a fresh evidence output")
    output.parent.mkdir(parents=True, exist_ok=True)
    snapshot_id = digest(local / "dw_mysql_dump.zip")
    client = MySQLClient(MySQLTarget(MYSQL, "dw", "beaver_eval", PIPE, "PIPE"))
    with mysql_instance(local, output.with_suffix(".mysql.log")):
        evidence = profile_warehouse(client, inspect_mysql(client), snapshot_id)
    atomic_json(output, evidence.model_dump(mode="json"))
    print(
        f"Relationships {len(evidence.relationships)}/{evidence.relation_probes}, "
        f"value domains {len(evidence.domains)}/{evidence.value_probes}, "
        f"failed probes {evidence.failed_probes}",
        flush=True,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("local", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    build(args.local.resolve(), args.output)
