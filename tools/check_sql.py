"""Check the packaged planner SQL migration chain and transaction hygiene offline."""

import argparse
import sys
from pathlib import Path

from planner.adapters.postgres.core.sql_hygiene import check_migration_sql, discover_migrations
from planner.kernel.errors import PlannerError

SQL = Path(__file__).resolve().parents[1] / "src/planner/adapters/postgres/migrations/sql"


def check(root: Path) -> int:
    """Discover and validate all SQL migrations under ``root`` without opening a database."""
    chain = discover_migrations(root)
    if not chain:
        raise ValueError("empty migration chain")
    for item in chain:
        if item.kind == "py":
            continue
        source = (root / item.filename).read_text(encoding="utf-8")
        if not source.strip() or "\0" in source:
            raise ValueError(f"{item.filename}: empty SQL or NUL byte")
        check_migration_sql(source, file=item.filename)
    return len(chain)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path)
    args = parser.parse_args()
    try:
        target = SQL if args.root is None else args.root
        count = check(target)
        print(f"Verified {count} migration(s) in {target.name}")
    except (OSError, ValueError, PlannerError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
