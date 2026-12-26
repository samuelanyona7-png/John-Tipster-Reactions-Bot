"""Database backup helpers used by the PRIME TIPS EMPIRE service."""
from pathlib import Path
from datetime import datetime, timezone, timedelta
import shutil
import subprocess


def latest_database_backup(directory):
    folder = Path(directory)
    if not folder.exists():
        return None
    files = [p for p in folder.iterdir() if p.is_file() and p.name.startswith('prime-tips-')]
    return max(files, key=lambda p: p.stat().st_mtime) if files else None


def create_database_backup(connect_db, directory, use_postgres=False, retention_days=14):
    folder = Path(directory)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    if use_postgres:
        pg_dump = shutil.which('pg_dump')
        import os
        db_url = os.getenv('DATABASE_URL', '').strip()
        if not pg_dump or not db_url:
            raise RuntimeError('PostgreSQL backup requires pg_dump and DATABASE_URL')
        target = folder / f'prime-tips-{stamp}.sql'
        with target.open('wb') as out:
            subprocess.run([pg_dump, '--no-owner', '--no-acl', db_url], stdout=out, check=True)
    else:
        import sqlite3
        target = folder / f'prime-tips-{stamp}.sqlite3'
        with connect_db() as db:
            raw = getattr(db, 'raw', db)
            if not isinstance(raw, sqlite3.Connection):
                raise TypeError('Expected a SQLite connection for local database backup')
            dest = sqlite3.connect(str(target))
            try:
                raw.backup(dest)
            finally:
                dest.close()
    cutoff = datetime.now(timezone.utc) - timedelta(days=max(1, int(retention_days or 14)))
    for old in folder.iterdir():
        if old.is_file() and old.name.startswith('prime-tips-') and old != target:
            try:
                if datetime.fromtimestamp(old.stat().st_mtime, timezone.utc) < cutoff:
                    old.unlink()
            except OSError:
                pass
    return target
