"""SQLAlchemy Core async PostgreSQL store.

Postgres schema is managed outside this Python process (existing production DB/migrations).
This adapter intentionally reuses the SQLite query layer because the table contract is
text-first and already mirrors the TS persistence schema. Only SQLite-specific rowid /
INSERT OR IGNORE behavior is replaced with PostgreSQL equivalents.
"""

from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from backend.persistence.migrate import load_migrations
from backend.persistence.records import Migration
from backend.persistence.sqlite_store import SqliteEaStore


class PostgresEaStore(SqliteEaStore):
    def __init__(self, dsn: str) -> None:
        self._path = dsn
        # Production PostgreSQL lives behind a Tailscale link (~74 ms per round trip), so
        # bursty EA traffic (7 timeframe uploads + patrol/strategic work) needs headroom
        # beyond the 5+10 default or requests die with QueuePool timeouts.
        self._engine = create_async_engine(
            _sqlalchemy_asyncpg_url(dsn),
            pool_pre_ping=True,
            pool_size=10,
            max_overflow=20,
        )
        self._schema_ready = False

    async def ensure_schema(self) -> None:
        """Apply bundled migrations once before serving PostgreSQL-backed traffic."""
        if self._schema_ready:
            return
        async with self._engine.begin() as conn:
            await conn.execute(text("SELECT pg_advisory_xact_lock(71649512013001)"))
            await conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS schema_migrations (
                      version INTEGER PRIMARY KEY,
                      name TEXT NOT NULL,
                      applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
            )
            result = await conn.execute(text("SELECT version FROM schema_migrations"))
            applied_versions = {row[0] for row in result.fetchall()}
            for migration in load_migrations():
                if migration.version in applied_versions:
                    continue
                for statement in _postgres_migration_statements(migration):
                    await conn.execute(text(statement))
                await conn.execute(
                    text(
                        """
                        INSERT INTO schema_migrations (version, name, applied_at)
                        VALUES (:version, :name, CURRENT_TIMESTAMP)
                        """
                    ),
                    {"version": migration.version, "name": migration.name},
                )
        self._schema_ready = True

    def _connect(self) -> AsyncConnection:
        return self._engine.connect()

    @property
    def _row_order_column(self) -> str:
        # 生产 position_states / ea_snapshots 无 id 列(migration 0003 主键是复合键);
        # ctid 是 PG 物理行标识,等价 SQLite rowid,用于"变体并存取最早行"的确定性排序。
        return "ctid"

    @property
    def _snapshot_stamp_sql(self) -> str:
        # 与 SQLite 侧一致:微秒精度字符串,保证 updated_at 可排序。
        # 带 +00 后缀与历史 CURRENT_TIMESTAMP 写入的格式对齐,避免同列混两种格式。
        return "to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS.US') || '+00'"

    @property
    def _insert_token_account_ignore_sql(self) -> str:
        return "INSERT INTO token_accounts (token, account_id) VALUES (:token, :account) ON CONFLICT DO NOTHING"


def _sqlalchemy_asyncpg_url(dsn: str) -> str:
    trimmed = dsn.strip()
    if trimmed.startswith("postgresql+asyncpg://"):
        url = trimmed
    elif trimmed.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + trimmed[len("postgresql://") :]
    elif trimmed.startswith("postgres://"):
        url = "postgresql+asyncpg://" + trimmed[len("postgres://") :]
    else:
        url = trimmed

    parts = urlsplit(url)
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key != "sslmode"]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _postgres_migration_statements(migration: Migration) -> list[str]:
    sql = migration.sql
    # AUTOINCREMENT → BIGSERIAL (strategy_memory_logs id column is version 18)
    if migration.version in {5, 11, 18}:
        sql = sql.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY")
    if migration.version in {8, 9, 10, 20}:
        sql = sql.replace("ADD COLUMN ", "ADD COLUMN IF NOT EXISTS ")
    # SQLite partial-index WHERE clause is PG-compatible; no rewrite needed.
    # SQLite REAL → PG DOUBLE PRECISION is semantically equivalent; no rewrite needed.
    uncommented = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
    return [statement.strip() for statement in uncommented.split(";") if statement.strip()]
