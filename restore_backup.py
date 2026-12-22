import argparse
import os

import main
from database_backup import restore_database_backup


def main_cli():
    parser = argparse.ArgumentParser(
        description="Safely restore missing rows from a PRIME TIPS EMPIRE backup."
    )
    parser.add_argument("archive", help="Path to a pte-db-backup-*.zip archive")
    args = parser.parse_args()

    if not main.DATABASE_URL:
        parser.error("DATABASE_URL must point to the PostgreSQL database to restore.")
    if main.psycopg2 is None:
        parser.error("Install project dependencies before restoring a database.")
    if not os.path.isfile(args.archive):
        parser.error("The specified backup archive does not exist.")

    main.init_db()
    inserted = restore_database_backup(
        main.connect_db, args.archive, use_postgres=main.USE_POSTGRES
    )
    print(f"Restored {inserted} missing rows from {os.path.basename(args.archive)}.")


if __name__ == "__main__":
    main_cli()
