"""Offline BEAVER-DW scorer on the published MySQL data, using full result sets."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlglot import exp, parse
from sqlglot.errors import ErrorLevel, SqlglotError

from agentic_text2sql_eval.runtime_checkpoint import atomic_json
from scripts.prepare_beaver_dw import digest

GOLD_SHA256 = "eeb06a60587782f038afe9dc9c28529d92393718cb86afafceb941470c037974"
MYSQL = Path("/mnt/c/Program Files/MySQL/MySQL Server 8.0/bin/mysql.exe")
PIPE = "AgenticText2SQLBeaverDW20261119"
NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"
MAX_BYTES = 64 * 2**20
QUERY_TIMEOUT_MS = 30_000
XML_CONTROL_BYTES = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]")
ESCAPE_PREFIX = "\ue000".encode()
MYSQL_ROOT_ARGS = ["--no-defaults", "--protocol=PIPE", f"--socket={PIPE}", "--user=root"]


@contextmanager
def mysql_instance(local: Path, log_path: Path) -> Iterator[None]:
    """Own a temporary named-pipe-only server using the already imported local data."""
    datadir = subprocess.check_output(
        ["wslpath", "-w", str(local / "mysql8")], text=True, timeout=5
    ).strip()
    basedir = subprocess.check_output(
        ["wslpath", "-w", str(MYSQL.parent.parent)], text=True, timeout=5
    ).strip()
    ping = [str(MYSQL.with_name("mysqladmin.exe")), *MYSQL_ROOT_ARGS, "ping"]
    if subprocess.run(ping, capture_output=True, timeout=5, check=False).returncode == 0:
        raise ValueError("MySQL scoring pipe already occupied")
    command = [
        str(MYSQL.with_name("mysqld.exe")),
        "--no-defaults",
        f"--basedir={basedir}",
        f"--datadir={datadir}",
        "--skip-networking",
        "--named-pipe",
        f"--socket={PIPE}",
        "--innodb-buffer-pool-size=384M",
        "--max-connections=6",
        "--skip-log-bin",
        "--local-infile=0",
        "--console",
    ]
    with (
        log_path.open("ab") as log,
        subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT) as server,
    ):
        owned = False
        try:
            for _ in range(40):
                if server.poll() is not None:
                    raise ValueError("Isolated MySQL scorer failed to start")
                response = subprocess.run(
                    [
                        str(MYSQL),
                        *MYSQL_ROOT_ARGS,
                        "--batch",
                        "--raw",
                        "--skip-column-names",
                        "--execute=SELECT @@datadir",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                if response.returncode == 0:
                    if response.stdout.strip().rstrip("\\/").casefold() != datadir.casefold():
                        raise ValueError("MySQL pipe resolved to another data directory")
                    owned = True
                    break
                time.sleep(0.25)
            if not owned:
                raise TimeoutError("Isolated MySQL scorer remained unavailable")
            yield
        finally:
            try:
                if owned:
                    subprocess.run(
                        [*ping[:-1], "shutdown"],
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        check=True,
                        timeout=30,
                    )
                    server.wait(timeout=10)
            finally:
                if server.poll() is None:
                    server.terminate()


def catalog_queries(local: Path) -> list[dict[str, str]]:
    labels = local / "dev_dw.json"
    if digest(labels) != GOLD_SHA256:
        raise ValueError("DW reference JSON differs from the pinned author release")
    rows = json.loads(labels.read_text(encoding="utf-8"))
    if len(rows) != 121 or any(row["db_id"] != "dw" for row in rows):
        raise ValueError("Unexpected DW cohort")
    return [
        {"case_id": f"dw-{i:03}", "question": row["question"], "sql": row["sql"]}
        for i, row in enumerate(rows, 1)
    ]


def select_statement(sql: str, dialect: str) -> exp.Query:
    trees = parse(sql, read=dialect)
    if len(trees) != 1 or not isinstance(trees[0], exp.Query):
        raise ValueError("Expected exactly one read query")
    tree = trees[0]
    if tree.find(exp.Into, exp.Lock, exp.Command) or any(
        t.catalog or (t.db and t.db.casefold() != "dw") for t in tree.find_all(exp.Table)
    ):
        raise ValueError("Query left the read-only DW scope")
    if any(
        isinstance(f, exp.Anonymous)
        and f.name.casefold() in {"load_file", "sleep", "benchmark", "get_lock", "release_lock"}
        for f in tree.find_all(exp.Func)
    ):
        raise ValueError("Unsafe query function")
    return tree


def evaluate(sql: str, *, ordered: bool, epoch: int) -> dict[str, Any]:
    try:
        return read_result(sql, ordered=ordered, epoch=epoch)
    except ET.ParseError:
        # WSL interop can truncate stdout after a successful native client exit.
        # A second read-only execution with fixed time uses the same query budget.
        result = read_result(sql, ordered=ordered, epoch=epoch)
        return dict(result, xml_transport_retry=True)


def read_result(sql: str, *, ordered: bool, epoch: int) -> dict[str, Any]:
    command = [
        str(MYSQL),
        "--no-defaults",
        "--protocol=PIPE",
        f"--socket={PIPE}",
        "--user=beaver_eval",
        "--database=dw",
        "--binary-mode",
        "--default-character-set=utf8mb4",
        "--local-infile=0",
        "--quick",
        "--xml",
    ]
    prefix = (
        "SET SESSION time_zone = '+00:00'; "
        f"SET SESSION timestamp = {epoch}; "
        f"SET SESSION max_execution_time = {QUERY_TIMEOUT_MS}; START TRANSACTION READ ONLY;\n"
    )
    # A bounded reader stops large results without materializing the tail in memory.
    with subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    ) as proc:
        assert proc.stdin is not None and proc.stdout is not None
        stdin, stdout = proc.stdin, proc.stdout
        expired = threading.Event()

        def expire() -> None:
            expired.set()
            proc.kill()

        deadline = threading.Timer((QUERY_TIMEOUT_MS / 1000) + 10, expire)
        deadline.start()
        try:
            stdin.write((prefix + sql.rstrip().rstrip(";") + ";\n").encode())
            stdin.close()
            data = stdout.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                proc.kill()
                raise ValueError("MySQL result exceeded the 64 MiB limit")
            exit_code = proc.wait(timeout=5)
            if expired.is_set():
                raise TimeoutError("MySQL result exceeded wall budget")
            if exit_code:
                lines = data.decode("utf-8", errors="replace").splitlines()
                raise ValueError(
                    next(
                        (x[:300] for x in lines if x.startswith("ERROR")),
                        f"MySQL client exit {exit_code}",
                    )
                )
        finally:
            deadline.cancel()
            if proc.poll() is None:
                proc.kill()
            deadline.join()
    # mysql.exe emits literal control bytes from anonymized strings in its XML.
    # Protect both those bytes and the escape prefix before XML parsing.
    data = XML_CONTROL_BYTES.sub(
        lambda match: ESCAPE_PREFIX + match[0].hex().encode() + b";",
        data.replace(ESCAPE_PREFIX, ESCAPE_PREFIX + b"X"),
    )
    root = ET.fromstring(data)
    rows = [
        [None if field.get(NIL) == "true" else (field.text or "") for field in row.findall("field")]
        for row in root.findall("row")
    ]
    encoded = [json.dumps(row, ensure_ascii=False, separators=(",", ":")) for row in rows]
    if not ordered:
        encoded.sort()
    return {
        "rows": len(rows),
        "columns": len(rows[0]) if rows else None,
        "sha256": hashlib.sha256("\n".join(encoded).encode()).hexdigest(),
        "ordered": ordered,
    }


def references(local: Path, output: Path, epoch: int, prior: Path | None = None) -> None:
    queries = catalog_queries(local)
    retained: dict[str, Any] = {}
    if prior is not None:
        previous = json.loads(prior.read_text(encoding="utf-8"))
        if (
            previous["finished"] != 121
            or previous["epoch_utc"] != epoch
            or [row["case_id"] for row in previous["results"]]
            != [row["case_id"] for row in queries]
        ):
            raise ValueError("Retry must use the same complete cohort and fixed time")
        retained = {row["case_id"]: row for row in previous["results"] if "error" not in row}
    rows = []
    for row in queries:
        if row["case_id"] in retained:
            rows.append(retained[row["case_id"]])
            continue
        entry: dict[str, Any] = {"case_id": row["case_id"]}
        try:
            tree = select_statement(row["sql"], "mysql")
            entry.update(
                evaluate(row["sql"], ordered=tree.args.get("order") is not None, epoch=epoch)
            )
        except (
            ValueError,
            TimeoutError,
            subprocess.SubprocessError,
            ET.ParseError,
            SqlglotError,
        ) as exc:
            entry["error"] = str(exc)
        rows.append(entry)
        print(entry["case_id"], entry.get("error", entry.get("rows")), flush=True)
        atomic_json(output, {"epoch_utc": epoch, "finished": len(rows), "results": rows})
    atomic_json(output, {"epoch_utc": epoch, "finished": len(rows), "results": rows})


def compare(sql: str | None, expected: dict[str, Any], epoch: int) -> dict[str, Any]:
    if "error" in expected:
        return {"outcome": "reference_error", "error": expected["error"]}
    if not sql:
        return {"outcome": "no_valid_sql"}
    try:
        tree = select_statement(sql, "sqlite")
        converted = tree.sql(dialect="mysql", unsupported_level=ErrorLevel.RAISE)
        select_statement(converted, "mysql")
        actual = evaluate(converted, ordered=expected["ordered"], epoch=epoch)
        matches = all(actual[k] == expected[k] for k in ("rows", "columns", "sha256"))
        return {
            "outcome": ("empty_agreement" if actual["rows"] == 0 else "match")
            if matches
            else "mismatch",
            "rows": actual["rows"],
            "expected_rows": expected["rows"],
        }
    except (
        ValueError,
        TimeoutError,
        subprocess.SubprocessError,
        ET.ParseError,
        SqlglotError,
    ) as exc:
        return {"outcome": "candidate_execution_error", "error": str(exc)}


def score(reference_path: Path, predictions_path: Path, output: Path) -> None:
    refs = json.loads(reference_path.read_text(encoding="utf-8"))
    if refs["finished"] != 121:
        raise ValueError("Reference audit is incomplete")
    predictions = [
        json.loads(line) for line in predictions_path.read_text(encoding="utf-8").splitlines()
    ]
    if not 0 < len(predictions) <= 121:
        raise ValueError("Expected predictions for a nonempty prefix of the fixed cohort")
    records = []
    for expected, prediction in zip(refs["results"], predictions, strict=False):
        if expected["case_id"] != prediction["case_id"]:
            raise ValueError("Predictions differ from fixed cohort order")
        epoch = refs["epoch_utc"]
        reviewed = compare(prediction["sql"], expected, epoch)
        a1_sql = prediction.get("a1_sql", prediction["sql"])
        a1 = reviewed if a1_sql == prediction["sql"] else compare(a1_sql, expected, epoch)
        records.append(
            {
                "case_id": expected["case_id"],
                "model_status": prediction["status"],
                "sql_origin": prediction.get("sql_origin", "a1"),
                "sql_changed": a1_sql != prediction["sql"],
                "a1": a1,
                "reviewed": reviewed,
            }
        )
        atomic_json(
            output,
            {
                "cohort": 121,
                "predictions_scored": len(records),
                "reference_executable": sum("error" not in row for row in refs["results"]),
                "reference_nonempty": sum(row.get("rows", 0) > 0 for row in refs["results"]),
                "counts": {
                    arm: dict(Counter(row[arm]["outcome"] for row in records))
                    for arm in ("a1", "reviewed")
                },
                "gains": [
                    row["case_id"]
                    for row in records
                    if row["a1"]["outcome"] != "match" and row["reviewed"]["outcome"] == "match"
                ],
                "losses": [
                    row["case_id"]
                    for row in records
                    if row["a1"]["outcome"] == "match" and row["reviewed"]["outcome"] != "match"
                ],
                "results": records,
            },
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    reference = commands.add_parser("references")
    reference.add_argument("local", type=Path)
    reference.add_argument("output", type=Path)
    reference.add_argument("--epoch", type=int, required=True)
    reference.add_argument("--retry-errors-from", type=Path)
    scorer = commands.add_parser("score")
    scorer.add_argument("reference", type=Path)
    scorer.add_argument("predictions", type=Path)
    scorer.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.command == "references":
        references(args.local, args.output, args.epoch, args.retry_errors_from)
    else:
        score(args.reference, args.predictions, args.output)


if __name__ == "__main__":
    main()
