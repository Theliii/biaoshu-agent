"""Run the SQLite schema migration as an explicit deployment step."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from api.main import resolve_database_path
from infrastructure import migrate_database


def run_migration(*, data_dir: Path | str | None = None) -> dict[str, object]:
    """Migrate the deployment database and return a log-safe result summary."""
    database_path = resolve_database_path(data_dir)
    version = migrate_database(database_path)
    return {
        "action": "migrate",
        "schema_version": version,
        "database_filename": database_path.name,
        "result": "succeeded",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Migrate the deployment SQLite database.")
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Data directory holding the SQLite database. Defaults to BID_AGENT_DATA_DIR.",
    )
    args = parser.parse_args()

    data_dir = args.data_dir or os.environ.get("BID_AGENT_DATA_DIR")
    result = run_migration(data_dir=data_dir)
    print(json.dumps(result, ensure_ascii=True, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
