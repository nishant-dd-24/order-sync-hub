"""What the tests share. Postgres is always real."""

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from hub.__main__ import migrate
from hub.config import Settings


@contextmanager
def fresh_schema() -> Iterator[str]:
    """An empty copy of the tables in the database hub_test. Yields its connection string."""
    server = make_conninfo(Settings().database_url, dbname="hub_test")
    name = f"test_{uuid4().hex}"
    url = make_conninfo(server, options=f"-c search_path={name}")
    with psycopg.connect(server, autocommit=True) as admin:
        admin.execute(sql.SQL("create schema {}").format(sql.Identifier(name)))
        try:
            with psycopg.connect(url) as conn:
                migrate(conn)
            yield url
        finally:
            admin.execute(sql.SQL("drop schema {} cascade").format(sql.Identifier(name)))
