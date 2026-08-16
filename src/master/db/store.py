from __future__ import annotations

from contextlib import asynccontextmanager
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import aiosqlite


class Row(dict[str, Any]):
    """Dict subclass for sqlite row access by column name."""

    def __getattr__(self, key: str) -> Any:
        try:
            return self[key]
        except KeyError:
            raise AttributeError(key) from None


def _row_factory(_cursor: aiosqlite.Cursor, row: tuple[Any, ...]) -> Row:
    description = _cursor.description
    return Row({col[0]: val for col, val in zip(description, row)})


class Store:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._db: aiosqlite.Connection | None = None
        self._in_transaction: bool = False

    async def open(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self._path)
        self._db.row_factory = _row_factory
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.execute("PRAGMA foreign_keys=ON")

    async def close(self) -> None:
        if self._db:
            await self._db.close()
            self._db = None

    async def __aenter__(self) -> Store:
        await self.open()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("store not open")
        return self._db

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        await self.db.execute(sql, params)
        if not self._in_transaction:
            await self.db.commit()

    async def execute_many(self, sql: str, rows: list[tuple[Any, ...]]) -> None:
        await self.db.executemany(sql, rows)
        if not self._in_transaction:
            await self.db.commit()

    async def fetch_one(self, sql: str, params: tuple[Any, ...] = ()) -> Row | None:
        cursor = await self.db.execute(sql, params)
        row = await cursor.fetchone()
        return row

    async def fetch_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[Row]:
        cursor = await self.db.execute(sql, params)
        rows = await cursor.fetchall()
        return list(rows)

    async def fetch_val(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        cursor = await self.db.execute(sql, params)
        row = await cursor.fetchone()
        if row is None:
            return None
        return next(iter(row.values()))

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        self._in_transaction = True
        await self.db.execute("BEGIN")
        try:
            yield
            await self.db.execute("COMMIT")
        except BaseException:
            await self.db.execute("ROLLBACK")
            raise
        finally:
            self._in_transaction = False
