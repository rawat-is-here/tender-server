import argparse
import sqlite3
import subprocess
from pathlib import Path

from app.config import settings
from scripts.backup_db import _resolve_sqlite_path


def restore_sqlite(backup_file: Path, target_path: Path) -> Path:
    if not backup_file.exists():
        raise FileNotFoundError(f"Backup file not found: {backup_file}")
    target_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(backup_file) as src_conn, sqlite3.connect(target_path) as dst_conn:
        src_conn.backup(dst_conn)
    return target_path


def restore_postgres(backup_file: Path, database_url: str) -> None:
    if not backup_file.exists():
        raise FileNotFoundError(f"Backup file not found: {backup_file}")
    pg_url = database_url.replace("postgresql+psycopg://", "postgresql://", 1)
    subprocess.run(["psql", pg_url, "-f", str(backup_file)], check=True)


def run_restore(backup_file: Path, database_url: str) -> Path | None:
    if database_url.startswith("sqlite:///"):
        return restore_sqlite(backup_file, _resolve_sqlite_path(database_url))
    if database_url.startswith("postgresql"):
        restore_postgres(backup_file, database_url)
        return None
    raise ValueError(f"Unsupported database URL for restore: {database_url}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Restore Tender Notifier database from backup.")
    parser.add_argument("backup_file", type=Path, help="Path to backup .db or .sql file")
    args = parser.parse_args()

    restored = run_restore(args.backup_file, settings.database_url)
    print(f"Restore completed: {restored or settings.database_url}")


if __name__ == "__main__":
    main()
