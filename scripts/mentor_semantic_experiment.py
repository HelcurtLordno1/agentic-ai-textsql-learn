"""Offline mentor experiment CLI; runtime defaults and historical outputs stay intact."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from agentic_text2sql_eval.saved_sql_intervention import prepare, replay, score


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "baseline", "replay", "score"))
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--no-model", action="store_true", default=True)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    config = args.config.resolve()
    if args.command == "prepare":
        result = prepare(root, config)
    elif args.command == "replay":
        result = replay(root, config)
    else:
        result = score(root, config, baseline_only=args.command == "baseline")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
