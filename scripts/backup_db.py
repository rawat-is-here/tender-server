import argparse
import sqlite3
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

from app.config import settings


def _resolve_sqlite_path(database_url: str) -> Path:
    prefix = "sqlite:///"
    if not database_url.startswith(prefix):
        raise ValueError(f"Not a SQLite URL: {database_url}")
    raw = database_url[len(prefix) :]
    if raw.startswith("/"):
        # Handle sqlite:////abs/path on POSIX vs sqlite:///C:/path on Windows
        return Path(raw)
    return Path(raw).resolve()


def backup_sqlite(source_path: Path, backup_dir: Path, keep: int = 14) -> Path:
    if not source_path.exists():
        raise FileNotFoundError(f"SQLite database not found: {source_path}")
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    dest = backup_dir / f"tender_notifier_{stamp}.db"

    with sqlite3.connect(source_path) as src_conn, sqlite3.connect(dest) as dst_conn:
        src_conn.backup(dst_conn)

    backups = sorted(backup_dir.glob("tender_notifier_*.db"), key=lambda p: p.stat().st_mtime)
    for stale in backups[:-keep] if keep > 0 else []:
        stale.unlink(missing_ok=True)
    return dest


def backup_postgres(database_url: str, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    dest = backup_dir / f"tender_notifier_{stamp}.sql"
    pg_url = database_url.replace("postgresql+psycopg://", "postgresql://", 1)
    parsed = urlparse(pg_url)
    if not parsed.hostname:
        raise ValueError("Invalid PostgreSQL URL")
    subprocess.run(["pg_dump", pg_url, "-f", str(dest)], check=True)
    return dest


def run_backup(database_url: str, backup_dir: Path, keep: int = 14) -> Path:
    if database_url.startswith("sqlite:///"):
        return backup_sqlite(_resolve_sqlite_path(database_url), backup_dir, keep=keep)
    if database_url.startswith("postgresql"):
        return backup_postgres(database_url, backup_dir)
    raise ValueError(f"Unsupported database URL for backup: {database_url}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Back up Tender Notifier database.")
    parser.add_argument("--backup-dir", type=Path, default=Path("backups"))
    parser.add_argument("--keep", type=int, default=14, help="Number of SQLite backups to retain")
    args = parser.parse_args()

    out = run_backup(settings.database_url, args.backup_dir, keep=args.keep)
    print(f"Backup created: {out}")


if __name__ == "__main__":
    main()
