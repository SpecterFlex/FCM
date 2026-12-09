"""Database access: one async psycopg 3 connection pool (spec section 13.3)."""
from contextlib import asynccontextmanager

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from .config import ENV


def normalize_dsn(url: str) -> str:
    """Accept postgres:// as well as postgresql://; psycopg 3 wants postgresql://."""
    if url.startswith("postgres://"):
        return "postgresql://" + url[len("postgres://"):]
    return url


class Database:
    def __init__(self, url: str | None = None, min_size: int = 2, max_size: int = 12) -> None:
        self._pool = AsyncConnectionPool(
            normalize_dsn(url or ENV.database_url),
            min_size=min_size,
            max_size=max_size,
            kwargs={"row_factory": dict_row, "autocommit": True},
            open=False,
            timeout=30,
        )

    async def open(self) -> None:
        await self._pool.open(wait=True)

    async def close(self) -> None:
        await self._pool.close()

    @asynccontextmanager
    async def connection(self):
        async with self._pool.connection() as conn:
            yield conn

    @asynccontextmanager
    async def transaction(self):
        """Autocommit pool + explicit transaction block."""
        async with self.connection() as conn:
            async with conn.transaction():
                yield conn


db = Database()