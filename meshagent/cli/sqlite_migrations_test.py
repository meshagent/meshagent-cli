from pathlib import Path
import sqlite3

import pyarrow
import pytest

from meshagent.api import SqliteSqlCommand
from meshagent.api.room_server_client import RoomException
from meshagent.cli.sqlite_migrations import DatabaseMigrations, apply_migrations


class LocalDatabase:
    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection
        self.created = False

    def database(self, name: str) -> "LocalDatabase":
        assert name == "tasks"
        return self

    async def create_database(self, *, mode: str) -> None:
        assert mode == "create_if_not_exists"
        self.created = True

    async def execute_sql_statement(self, *, query: str) -> None:
        assert self.created
        self.connection.execute(query)

    async def sql(self, *, query: str) -> pyarrow.Table:
        return pyarrow.Table.from_pylist(
            [dict(row) for row in self.connection.execute(query)]
        )

    async def execute_sql_batch(self, *, commands: list[SqliteSqlCommand]) -> list:
        try:
            with self.connection:
                self.connection.execute("BEGIN")
                for command in commands:
                    self.connection.execute(command.query, command.params or ())
        except sqlite3.Error as error:
            raise RoomException(str(error)) from error
        return []


@pytest.mark.asyncio
async def test_sqlite_migrations_apply_once_and_rollback_failed_files(tmp_path: Path):
    first = tmp_path / "001_create.sql"
    second = tmp_path / "002_insert.sql"
    bad = tmp_path / "003_invalid.sql"
    first.write_text("CREATE TABLE tasks (id INTEGER NOT NULL)")
    second.write_text("INSERT INTO tasks VALUES (42)")

    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    client = LocalDatabase(connection)
    try:
        plan = DatabaseMigrations.read("tasks", tmp_path)
        assert [file.name for file in plan.migrations] == [first.name, second.name]
        assert await apply_migrations(client, plan) == 2
        assert await apply_migrations(client, plan) == 0
        assert connection.execute("SELECT id FROM tasks").fetchone()[0] == 42

        bad.write_text("INSERT INTO absent VALUES (0)")
        with pytest.raises(RoomException, match="no such table"):
            await apply_migrations(client, DatabaseMigrations.read("tasks", tmp_path))
        bad.write_text("INSERT INTO tasks VALUES (43)")
        assert (
            await apply_migrations(client, DatabaseMigrations.read("tasks", tmp_path))
            == 1
        )

        second.write_text("INSERT INTO tasks VALUES (99)")
        with pytest.raises(ValueError, match="Applied SQLite migration changed"):
            await apply_migrations(client, DatabaseMigrations.read("tasks", tmp_path))
        assert [row[0] for row in connection.execute("SELECT id FROM tasks")] == [
            42,
            43,
        ]
    finally:
        connection.close()
