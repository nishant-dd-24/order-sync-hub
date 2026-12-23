import argparse
from pathlib import Path

import psycopg

from hub.config import Settings

SCHEMA = Path(__file__).parent.parent / "db" / "schema.sql"


def migrate(conn: psycopg.Connection) -> bool:
    """Create the tables if they are not there yet. Return whether that was needed."""
    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(hashtext('order-sync-hub migrate'))")
        if conn.execute("select to_regclass('events')").fetchone()[0]:
            return False
        conn.execute(SCHEMA.read_text())
        return True


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m hub")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="create the tables")
    parser.parse_args()

    with psycopg.connect(Settings().database_url) as conn:
        print("Created the tables." if migrate(conn) else "The tables are already there.")


if __name__ == "__main__":
    main()
