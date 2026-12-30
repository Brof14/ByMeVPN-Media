"""SQLite-backed aiogram FSM storage. Dialogs survive process restarts."""
from __future__ import annotations

import json
import os
from collections.abc import Mapping
from typing import Any

import aiosqlite
from aiogram.exceptions import DataNotDictLikeError
from aiogram.fsm.state import State
from aiogram.fsm.storage.base import BaseStorage, DefaultKeyBuilder, StateType, StorageKey


class SQLiteStorage(BaseStorage):
    def __init__(self, path: str) -> None:
        self.path = path
        self.key_builder = DefaultKeyBuilder(
            prefix="media-fsm", with_bot_id=True,
            with_business_connection_id=True, with_destiny=True,
        )
        self._ready = False

    async def setup(self) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        async with aiosqlite.connect(self.path, timeout=30) as db:
            await db.execute("PRAGMA journal_mode = WAL")
            await db.execute("PRAGMA busy_timeout = 30000")
            await db.execute("""
                CREATE TABLE IF NOT EXISTS fsm_sessions (
                    storage_key TEXT PRIMARY KEY,
                    state TEXT,
                    data_json TEXT NOT NULL DEFAULT '{}',
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            await db.commit()
        self._ready = True

    async def _ensure_ready(self) -> None:
        if not self._ready:
            await self.setup()

    def _key(self, key: StorageKey) -> str:
        return self.key_builder.build(key)

    async def set_state(self, key: StorageKey, state: StateType = None) -> None:
        await self._ensure_ready()
        value = state.state if isinstance(state, State) else state
        async with aiosqlite.connect(self.path, timeout=30) as db:
            await db.execute("PRAGMA busy_timeout = 30000")
            await db.execute("""
                INSERT INTO fsm_sessions(storage_key, state, data_json, updated_at)
                VALUES (?, ?, '{}', CURRENT_TIMESTAMP)
                ON CONFLICT(storage_key) DO UPDATE SET
                    state=excluded.state, updated_at=CURRENT_TIMESTAMP
            """, (self._key(key), value))
            await db.commit()

    async def get_state(self, key: StorageKey) -> str | None:
        await self._ensure_ready()
        async with aiosqlite.connect(self.path, timeout=30) as db:
            cursor = await db.execute(
                "SELECT state FROM fsm_sessions WHERE storage_key=?", (self._key(key),)
            )
            row = await cursor.fetchone()
            await cursor.close()
        return row[0] if row else None

    async def set_data(self, key: StorageKey, data: Mapping[str, Any]) -> None:
        await self._ensure_ready()
        if not isinstance(data, Mapping):
            raise DataNotDictLikeError(f"Data must be a mapping, got {type(data).__name__}")
        serialized = json.dumps(dict(data), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        async with aiosqlite.connect(self.path, timeout=30) as db:
            await db.execute("PRAGMA busy_timeout = 30000")
            await db.execute("""
                INSERT INTO fsm_sessions(storage_key, state, data_json, updated_at)
                VALUES (?, NULL, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(storage_key) DO UPDATE SET
                    data_json=excluded.data_json, updated_at=CURRENT_TIMESTAMP
            """, (self._key(key), serialized))
            await db.commit()

    async def get_data(self, key: StorageKey) -> dict[str, Any]:
        await self._ensure_ready()
        async with aiosqlite.connect(self.path, timeout=30) as db:
            cursor = await db.execute(
                "SELECT data_json FROM fsm_sessions WHERE storage_key=?", (self._key(key),)
            )
            row = await cursor.fetchone()
            await cursor.close()
        if not row:
            return {}
        try:
            result = json.loads(row[0])
        except (TypeError, json.JSONDecodeError):
            return {}
        return result if isinstance(result, dict) else {}

    async def close(self) -> None:
        self._ready = False
