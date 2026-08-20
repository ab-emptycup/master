from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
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
        self._lock = asyncio.Lock()
        self._owner: asyncio.Task[Any] | None = None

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

    def _conn(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("store not open")
        return self._db

    @property
    def _in_transaction(self) -> bool:
        return self._owner is not None

    def _is_owner(self) -> bool:
        return self._owner is not None and self._owner is asyncio.current_task()

    @asynccontextmanager
    async def _acquire(self) -> AsyncIterator[None]:
        # the transaction owner already holds the lock for its whole duration
        if self._is_owner():
            yield
            return
        async with self._lock:
            yield

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        async with self._acquire():
            await self._conn().execute(sql, params)
            if not self._in_transaction:
                await self._conn().commit()

    async def execute_returning(
        self, sql: str, params: tuple[Any, ...] = ()
    ) -> int | None:
        async with self._acquire():
            cursor = await self._conn().execute(sql, params)
            if not self._in_transaction:
                await self._conn().commit()
            return cursor.lastrowid

    async def execute_many(self, sql: str, rows: list[tuple[Any, ...]]) -> None:
        async with self._acquire():
            await self._conn().executemany(sql, rows)
            if not self._in_transaction:
                await self._conn().commit()

    async def fetch_one(self, sql: str, params: tuple[Any, ...] = ()) -> Row | None:
        async with self._acquire():
            cursor = await self._conn().execute(sql, params)
            return await cursor.fetchone()

    async def fetch_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[Row]:
        async with self._acquire():
            cursor = await self._conn().execute(sql, params)
            rows = await cursor.fetchall()
            return list(rows)

    async def fetch_val(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        async with self._acquire():
            cursor = await self._conn().execute(sql, params)
            row = await cursor.fetchone()
        if row is None:
            return None
        return next(iter(row.values()))

    async def commit(self) -> None:
        if self._in_transaction:
            raise RuntimeError("cannot commit explicitly inside a transaction")
        async with self._lock:
            await self._conn().commit()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        if self._is_owner():
            raise RuntimeError("nested transactions not supported")
        await self._lock.acquire()
        self._owner = asyncio.current_task()
        try:
            await self._conn().execute("BEGIN")
            try:
                yield
                await self._conn().execute("COMMIT")
            except BaseException:
                await self._conn().execute("ROLLBACK")
                raise
        finally:
            self._owner = None
            self._lock.release()
