import csv
import io
import json
import os
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path


BACKUP_PREFIX = "pte-db-backup-"
BACKUP_FORMAT_VERSION = 1


def _quote_identifier(identifier):
    return '"' + str(identifier).replace('"', '""') + '"'


def _table_names(db, use_postgres):
    if use_postgres:
        rows = db.execute(
            "SELECT tablename AS table_name FROM pg_tables "
            "WHERE schemaname='public' ORDER BY tablename"
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT name AS table_name FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    return [row["table_name"] for row in rows]


def latest_database_backup(backup_directory):
    directory = Path(backup_directory)
    if not directory.is_dir():
        return None
    backups = [
        path for path in directory.glob(BACKUP_PREFIX + "*.zip")
        if path.is_file()
    ]
    return max(backups, key=lambda path: path.stat().st_mtime) if backups else None


def _prune_backups(directory, retention_days, keep_path):
    cutoff = datetime.now(timezone.utc).timestamp() - retention_days * 86400
    for path in directory.glob(BACKUP_PREFIX + "*.zip"):
        if path == keep_path:
            continue
        if path.is_file() and path.stat().st_mtime < cutoff:
            path.unlink()


def create_database_backup(db_connect, backup_directory, use_postgres=True,
                           retention_days=7):
    if retention_days < 1:
        raise ValueError("Backup retention must be at least one day.")

    directory = Path(backup_directory).expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        directory.chmod(0o700)

    created_at = datetime.now(timezone.utc)
    filename = BACKUP_PREFIX + created_at.strftime("%Y%m%dT%H%M%SZ") + ".zip"
    destination = directory / filename
    temp_path = None
    manifest = {
        "format_version": BACKUP_FORMAT_VERSION,
        "created_at": created_at.isoformat(),
        "database": "postgresql" if use_postgres else "sqlite",
        "tables": [],
    }

    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", suffix=".tmp", prefix=BACKUP_PREFIX,
            dir=str(directory), delete=False,
        ) as temp_file:
            temp_path = Path(temp_file.name)

        with zipfile.ZipFile(
            str(temp_path), "w", compression=zipfile.ZIP_DEFLATED,
            compresslevel=6,
        ) as archive:
            with db_connect() as db:
                for table_name in _table_names(db, use_postgres):
                    cursor = db.execute(
                        "SELECT * FROM " + _quote_identifier(table_name)
                    )
                    headers = [column[0] for column in cursor.description]
                    row_count = 0
                    entry_name = "tables/" + table_name + ".csv"
                    with archive.open(entry_name, "w") as raw_entry:
                        with io.TextIOWrapper(
                            raw_entry, encoding="utf-8", newline=""
                        ) as text_entry:
                            writer = csv.writer(text_entry)
                            writer.writerow(headers)
                            while True:
                                rows = cursor.fetchmany(500)
                                if not rows:
                                    break
                                writer.writerows(
                                    [[row[column] for column in headers] for row in rows]
                                )
                                row_count += len(rows)
                    manifest["tables"].append({
                        "name": table_name,
                        "file": entry_name,
                        "rows": row_count,
                    })
            archive.writestr(
                "manifest.json",
                json.dumps(manifest, indent=2, sort_keys=True),
            )

        os.replace(str(temp_path), str(destination))
        temp_path = None
        if os.name != "nt":
            destination.chmod(0o600)
        _prune_backups(directory, retention_days, destination)
        return destination
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass


def restore_database_backup(db_connect, backup_path, use_postgres=True):
    backup_path = Path(backup_path).expanduser().resolve()
    inserted_rows = 0
    with zipfile.ZipFile(str(backup_path), "r") as archive:
        manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
        if manifest.get("format_version") != BACKUP_FORMAT_VERSION:
            raise ValueError("Unsupported database backup format.")

        with db_connect() as db:
            allowed_tables = set(_table_names(db, use_postgres))
            for table in manifest.get("tables", []):
                table_name = table.get("name")
                entry_name = table.get("file")
                if table_name not in allowed_tables or entry_name != "tables/" + table_name + ".csv":
                    raise ValueError("Backup contains an unknown or unsafe table entry.")

                with archive.open(entry_name, "r") as raw_entry:
                    with io.TextIOWrapper(
                        raw_entry, encoding="utf-8", newline=""
                    ) as text_entry:
                        reader = csv.reader(text_entry)
                        headers = next(reader, None)
                        if not headers:
                            continue
                        cursor = db.execute(
                            "SELECT * FROM " + _quote_identifier(table_name) + " LIMIT 0"
                        )
                        existing_columns = {column[0] for column in cursor.description}
                        if not set(headers).issubset(existing_columns):
                            raise ValueError(
                                "Backup columns do not match the current schema for "
                                + table_name
                            )

                        columns = ", ".join(_quote_identifier(name) for name in headers)
                        placeholders = ", ".join("?" for _ in headers)
                        statement = (
                            "INSERT INTO " + _quote_identifier(table_name)
                            + " (" + columns + ") VALUES (" + placeholders + ") "
                            "ON CONFLICT DO NOTHING"
                        )
                        for values in reader:
                            if len(values) != len(headers):
                                raise ValueError(
                                    "Invalid row in database backup for " + table_name
                                )
                            cursor = db.execute(statement, tuple(values))
                            inserted_rows += max(0, cursor.rowcount)
                if use_postgres:
                    qualified_table = '"public".' + _quote_identifier(table_name)
                    for column in headers:
                        sequence = db.execute(
                            "SELECT pg_get_serial_sequence(?,?) AS sequence",
                            (qualified_table, column),
                        ).fetchone()["sequence"]
                        if sequence:
                            quoted_column = _quote_identifier(column)
                            quoted_table = _quote_identifier(table_name)
                            db.execute(
                                "SELECT setval(?, "
                                f"GREATEST(COALESCE((SELECT MAX({quoted_column}) "
                                f"FROM {quoted_table}),1),1), "
                                f"EXISTS(SELECT 1 FROM {quoted_table} "
                                f"WHERE {quoted_column} IS NOT NULL))",
                                (sequence,),
                            )
    return inserted_rows
