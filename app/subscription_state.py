"""Shared per-user serialization and persistent administrative access state."""
import asyncio
from weakref import WeakValueDictionary

import aiosqlite

locks = WeakValueDictionary()


def user_lock(telegram_id: int):
    return locks.setdefault(telegram_id, asyncio.Lock())


async def is_blocked(db, telegram_id: int) -> bool:
    rows = await db.execute_fetchall('SELECT 1 FROM user_blocks WHERE telegram_id=?', (telegram_id,))
    return bool(rows)


async def supersede_current(db, telegram_id: int, timestamp: str, *, keep_id=None):
    await db.execute("""
        UPDATE subscriptions SET status='superseded', updated_at=?
        WHERE telegram_id=? AND status IN ('active','blocked','disabled','limited','expired')
        AND (? IS NULL OR id<>?)
    """, (timestamp, telegram_id, keep_id, keep_id))


async def blocked_user(db_path: str, telegram_id: int) -> bool:
    async with aiosqlite.connect(db_path) as db:
        return await is_blocked(db, telegram_id)
