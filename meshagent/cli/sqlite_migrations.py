"""Apply versioned room SQLite migrations using atomic SQL batches."""

from dataclasses import dataclass
import hashlib
from pathlib import Path

from meshagent.api import SqliteClient, SqliteSqlCommand, SqliteSqlQuery
from meshagent.api.room_server_client import RoomException


_LEDGER = "_meshagent_deploy_migrations"


@dataclass(frozen=True)
class Migration:
    name: str
    checksum: str
    sql: str


@dataclass(frozen=True)
class DatabaseMigrations:
    database: str
    migrations: list[Migration]

    @classmethod
    def read(cls, database: str, source: Path) -> "DatabaseMigrations":
        migrations = []
        paths = sorted(source.iterdir()) if source.is_dir() else [source]
        for path in paths:
            if path.suffix != ".sql" or not path.is_file():
                continue
            raw = path.read_bytes()
            sql = raw.decode("utf-8")
            if not sql.strip():
                raise ValueError(f"Empty SQLite migration: {path}")
            migrations.append(
                Migration(path.name, hashlib.sha256(raw).hexdigest(), sql)
            )
        if not migrations:
            raise ValueError(f"No SQL migration files at {source}")
        return cls(database, migrations)


async def apply_migrations(client: SqliteClient, plan: DatabaseMigrations) -> int:
    database = client.database(plan.database)
    await database.create_database(mode="create_if_not_exists")
    await database.execute_sql_statement(
        query=f"CREATE TABLE IF NOT EXISTS {_LEDGER} (name TEXT PRIMARY KEY, checksum TEXT NOT NULL)"
    )

    async def read_applied() -> dict[str, str]:
        result = await database.sql(query=f"SELECT name, checksum FROM {_LEDGER}")
        return {row["name"]: row["checksum"] for row in result.to_pylist()}

    applied = await read_applied()
    for migration in plan.migrations:
        if migration.name in applied and applied[migration.name] != migration.checksum:
            raise ValueError(
                f"Applied SQLite migration changed: {plan.database}/{migration.name}"
            )

    count = 0
    for migration in plan.migrations:
        if migration.name in applied:
            continue
        try:
            results = await database.execute_sql_batch(
                commands=[
                    SqliteSqlCommand(
                        f"INSERT INTO {_LEDGER} (name, checksum) VALUES (?, ?)",
                        [migration.name, migration.checksum],
                    ),
                    SqliteSqlCommand(migration.sql),
                ]
            )
        except RoomException as error:
            # A competing deploy or a lost response can leave this migration applied.
            try:
                checksum = (await read_applied()).get(migration.name)
            except RoomException:
                raise error from None
            if checksum == migration.checksum:
                continue
            if checksum is not None:
                raise ValueError(
                    f"Applied SQLite migration changed: {plan.database}/{migration.name}"
                ) from error
            raise
        for result in results:
            if isinstance(result, SqliteSqlQuery):
                await client.close_sql_query(query_id=result.query_id)
        count += 1
    return count
