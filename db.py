"""PostgreSQL connection and migration helpers."""
from __future__ import annotations

import logging
from pathlib import Path

import asyncpg

log = logging.getLogger(__name__)


async def create_pool(database_url: str) -> asyncpg.Pool:
    return await asyncpg.create_pool(
        dsn=database_url,
        min_size=1,
        max_size=10,
        command_timeout=30,
        server_settings={"application_name": "pumpfun-bot"},
    )


async def migrate(pool: asyncpg.Pool) -> None:
    """Apply migrations once, serializing concurrent bot/webhook startup."""
    migration_dir = Path(__file__).parent / "migrations"
    async with pool.acquire() as conn:
        # Both Railway services share this database and may boot simultaneously.
        await conn.execute("SELECT pg_advisory_lock(72419032)")
        try:
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    filename TEXT PRIMARY KEY,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            for path in sorted(migration_dir.glob("*.sql")):
                applied = await conn.fetchval(
                    "SELECT 1 FROM schema_migrations WHERE filename = $1", path.name
                )
                if applied:
                    continue
                sql = path.read_text(encoding="utf-8")
                async with conn.transaction():
                    await conn.execute(sql)
                    await conn.execute(
                        "INSERT INTO schema_migrations(filename) VALUES($1)", path.name
                    )
                log.info("Applied migration %s", path.name)
        finally:
            await conn.execute("SELECT pg_advisory_unlock(72419032)")


async def save_group(pool: asyncpg.Pool, chat_id: int, title: str, user_id: int) -> None:
    await pool.execute("""
        INSERT INTO groups(chat_id,title,owner_user_id,is_active)
        VALUES($1,$2,$3,TRUE)
        ON CONFLICT(chat_id) DO UPDATE SET
          title=EXCLUDED.title, owner_user_id=COALESCE(groups.owner_user_id,EXCLUDED.owner_user_id),
          is_active=TRUE
    """, chat_id, title, user_id)


async def set_tracked_token(pool: asyncpg.Pool, chat_id: int, mint: str) -> str | None:
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT tracked_mint FROM groups WHERE chat_id=$1 FOR UPDATE", chat_id
            )
            if row is None:
                return None
            previous = row["tracked_mint"]
            await conn.execute("""
                UPDATE groups SET tracked_mint=$2,tracked_since=NOW(),is_active=TRUE
                WHERE chat_id=$1
            """, chat_id, mint)
            return previous


async def get_group(pool: asyncpg.Pool, chat_id: int):
    return await pool.fetchrow("SELECT * FROM groups WHERE chat_id=$1", chat_id)


async def list_user_groups(pool: asyncpg.Pool, user_id: int):
    return await pool.fetch("""
        SELECT chat_id,title,tracked_mint FROM groups
        WHERE is_active=TRUE AND owner_user_id=$1 ORDER BY title
    """, user_id)
