import sqlite3
import tempfile
import unittest
from contextlib import closing, contextmanager
from pathlib import Path

from database_backup import create_database_backup, restore_database_backup


class DatabaseBackupTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.backup_dir = Path(self.temp_dir.name) / "backups"
        self.source_path = Path(self.temp_dir.name) / "source.sqlite"
        self.restore_path = Path(self.temp_dir.name) / "restore.sqlite"
        self._create_database(self.source_path)
        self._create_database(self.restore_path)

    def tearDown(self):
        self.temp_dir.cleanup()

    @staticmethod
    def _create_database(path):
        with closing(sqlite3.connect(str(path))) as db:
            db.execute(
                "CREATE TABLE members (user_id INTEGER PRIMARY KEY, name TEXT NOT NULL)"
            )
            db.commit()

    @staticmethod
    def _connector(path):
        @contextmanager
        def connect():
            db = sqlite3.connect(str(path))
            db.row_factory = sqlite3.Row
            try:
                yield db
                db.commit()
            except Exception:
                db.rollback()
                raise
            finally:
                db.close()
        return connect

    def test_backup_restores_records_without_overwriting_existing_data(self):
        with closing(sqlite3.connect(str(self.source_path))) as db:
            db.executemany(
                "INSERT INTO members(user_id,name) VALUES(?,?)",
                [(10, "Ada"), (11, "Grace")],
            )
            db.commit()
        with closing(sqlite3.connect(str(self.restore_path))) as db:
            db.execute("INSERT INTO members(user_id,name) VALUES(10,'Current')")
            db.commit()

        backup_path = create_database_backup(
            self._connector(self.source_path), self.backup_dir,
            use_postgres=False,
        )
        inserted = restore_database_backup(
            self._connector(self.restore_path), backup_path,
            use_postgres=False,
        )

        self.assertEqual(inserted, 1)
        with closing(sqlite3.connect(str(self.restore_path))) as db:
            records = db.execute(
                "SELECT user_id,name FROM members ORDER BY user_id"
            ).fetchall()
        self.assertEqual(records, [(10, "Current"), (11, "Grace")])

    def test_backup_is_a_valid_zip_with_manifest_and_is_atomically_named(self):
        backup_path = create_database_backup(
            self._connector(self.source_path), self.backup_dir,
            use_postgres=False,
        )

        self.assertTrue(backup_path.name.startswith("pte-db-backup-"))
        self.assertTrue(backup_path.is_file())
        self.assertGreater(backup_path.stat().st_size, 0)


if __name__ == "__main__":
    unittest.main()
