import argparse
import sqlite3
import sys
from pathlib import Path

CACHE_TABLES = (
    "tender_feedback",
    "notification_logs",
    "source_runs",
    "app_settings",
)


def clear_cache_tables(db_path: Path) -> dict[str, int]:
    """Clear cache tables while preserving tenders, sources, users, user_preferences, and filter_rules."""
    if not db_path.exists():
        raise FileNotFoundError(f"Database not found: {db_path}")

    deleted: dict[str, int] = {}
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.cursor()
        existing = {
            row[0]
            for row in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        for tbl in CACHE_TABLES:
            if tbl in existing:
                cur.execute(f"DELETE FROM {tbl}")
                deleted[tbl] = cur.rowcount if cur.rowcount >= 0 else 0
        conn.commit()
    finally:
        conn.close()
    return deleted


def main(argv: list[str] | None = None) -> int:
    default_db = Path(__file__).resolve().parent.parent / "tender_notifier.db"
    parser = argparse.ArgumentParser(description="Clear PNC Tender Portal cache tables.")
    parser.add_argument("--db", type=Path, default=default_db, help="Path to tender_notifier.db")
    args = parser.parse_args(argv)

    try:
        deleted = clear_cache_tables(args.db)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(f"Cleared cache in {args.db}: " + ", ".join(f"{k}={v}" for k, v in deleted.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
