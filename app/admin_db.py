from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import aiosqlite


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def init_admin_tables(db_path: str) -> None:
    async with aiosqlite.connect(db_path) as db:
        await db.executescript('''
        CREATE TABLE IF NOT EXISTS trials (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            telegram_id INTEGER NOT NULL UNIQUE,
            subscription_id INTEGER,
            granted_at TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_trials_telegram_id ON trials(telegram_id);
        CREATE TABLE IF NOT EXISTS access_grants (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            telegram_id INTEGER NOT NULL,
            subscription_id INTEGER NOT NULL,
            plan_id INTEGER NOT NULL,
            kind TEXT NOT NULL DEFAULT 'friend',
            granted_by INTEGER NOT NULL,
            granted_at TEXT NOT NULL,
            revoked_at TEXT,
            status TEXT NOT NULL DEFAULT 'active'
        );
        CREATE INDEX IF NOT EXISTS idx_access_grants_active
            ON access_grants(telegram_id, status);
        ''')
        # Preserve historical payment/grant references, while choosing one current row.
        migrated = await db.execute_fetchall("SELECT 1 FROM app_meta WHERE key='subscription_state_v5'")
        if not migrated:
            await db.execute("""
                UPDATE subscriptions SET status='revoked'
                WHERE status='blocked' AND id IN (SELECT subscription_id FROM access_grants WHERE status='revoked')
            """)
            await db.execute("""
                INSERT OR IGNORE INTO user_blocks(telegram_id,blocked_at)
                SELECT telegram_id,updated_at FROM subscriptions s
                WHERE status IN ('blocked','disabled')
                AND id=(SELECT MAX(id) FROM subscriptions WHERE telegram_id=s.telegram_id)
            """)
            await db.execute("""
                UPDATE subscriptions SET status='superseded'
                WHERE id IN (
                    SELECT id FROM (
                        SELECT id, ROW_NUMBER() OVER (
                            PARTITION BY telegram_id ORDER BY julianday(expires_at) DESC,id DESC
                        ) AS position
                        FROM subscriptions
                        WHERE status IN ('active','blocked','disabled','limited','expired')
                    ) WHERE position>1
                )
            """)
            await db.execute("""
                UPDATE subscriptions SET status='blocked'
                WHERE status IN ('active','disabled','limited','expired')
                AND telegram_id IN (SELECT telegram_id FROM user_blocks)
            """)
            await db.execute("INSERT INTO app_meta(key,value,updated_at) VALUES ('subscription_state_v5','1',?)", (now_iso(),))
        await db.commit()


async def get_active_access_grant(db_path: str, telegram_id: int) -> dict[str, Any] | None:
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute('''
            SELECT g.*, p.title AS plan_title, s.expires_at, s.remnawave_user_id
            FROM access_grants g
            JOIN plans p ON p.id=g.plan_id
            JOIN subscriptions s ON s.id=g.subscription_id
            WHERE g.telegram_id=? AND g.status='active' AND s.status IN ('active','superseded','blocked')
              AND julianday(s.expires_at)>julianday('now')
            ORDER BY g.id DESC LIMIT 1
        ''', (telegram_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def create_access_grant(
    db_path: str, *, telegram_id: int, subscription_id: int, plan_id: int, granted_by: int
) -> int:
    ts = now_iso()
    async with aiosqlite.connect(db_path) as db:
        cursor = await db.execute('''
            INSERT INTO access_grants
                (telegram_id, subscription_id, plan_id, kind, granted_by, granted_at, status)
            VALUES (?, ?, ?, 'friend', ?, ?, 'active')
        ''', (telegram_id, subscription_id, plan_id, granted_by, ts))
        await db.commit()
        return int(cursor.lastrowid)


async def revoke_access_grant(db_path: str, telegram_id: int) -> dict[str, Any] | None:
    grant = await get_active_access_grant(db_path, telegram_id)
    if not grant:
        return None
    ts = now_iso()
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "UPDATE access_grants SET status='revoked', revoked_at=? WHERE id=?",
            (ts, grant['id']),
        )
        await db.execute(
            "UPDATE subscriptions SET status='revoked', updated_at=? WHERE id=?",
            (ts, grant['subscription_id']),
        )
        await db.commit()
    return grant


async def has_other_active_subscription(db_path: str, telegram_id: int, excluded_subscription_id: int) -> bool:
    async with aiosqlite.connect(db_path) as db:
        async with db.execute('''
            SELECT 1 FROM subscriptions
            WHERE telegram_id=? AND id<>? AND status IN ('active','superseded') AND julianday(expires_at)>julianday(?)
            LIMIT 1
        ''', (telegram_id, excluded_subscription_id, now_iso())) as cur:
            return await cur.fetchone() is not None


async def has_used_trial(db_path: str, telegram_id: int) -> bool:
    async with aiosqlite.connect(db_path) as db:
        async with db.execute('SELECT 1 FROM trials WHERE telegram_id=? LIMIT 1', (telegram_id,)) as cur:
            return await cur.fetchone() is not None


async def get_active_trial(db_path: str, telegram_id: int) -> dict[str, Any] | None:
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute('''
            SELECT t.*, s.status AS subscription_status, s.expires_at
            FROM trials t
            JOIN subscriptions s ON s.id=t.subscription_id
            WHERE t.telegram_id=? AND s.status IN ('active','superseded') AND julianday(s.expires_at)>julianday(?)
            LIMIT 1
        ''', (telegram_id, now_iso())) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def mark_trial_used(db_path: str, telegram_id: int, subscription_id: int | None) -> None:
    ts = now_iso()
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            'INSERT OR IGNORE INTO trials (telegram_id, subscription_id, granted_at, created_at) VALUES (?, ?, ?, ?)',
            (telegram_id, subscription_id, ts, ts),
        )
        await db.commit()


async def list_users_page(db_path: str, *, mode: str = 'recent', limit: int = 10, offset: int = 0) -> list[dict[str, Any]]:
    where = ''
    params: list[Any] = []
    if mode == 'active':
        where = "WHERE EXISTS (SELECT 1 FROM subscriptions s WHERE s.telegram_id=u.telegram_id AND s.status='active' AND julianday(s.expires_at)>julianday(?))"
        params.append(now_iso())
    elif mode == 'expired':
        where = "WHERE EXISTS (SELECT 1 FROM subscriptions s WHERE s.telegram_id=u.telegram_id) AND NOT EXISTS (SELECT 1 FROM subscriptions s WHERE s.telegram_id=u.telegram_id AND s.status='active' AND julianday(s.expires_at)>julianday(?))"
        params.append(now_iso())
    query = f'''
        SELECT u.*, 
               (SELECT MAX(expires_at) FROM subscriptions s WHERE s.telegram_id=u.telegram_id AND s.status='active') AS expires_at,
               (SELECT subscription_url FROM subscriptions s WHERE s.telegram_id=u.telegram_id ORDER BY id DESC LIMIT 1) AS subscription_url,
               (SELECT remnawave_user_id FROM subscriptions s WHERE s.telegram_id=u.telegram_id ORDER BY id DESC LIMIT 1) AS remnawave_user_id,
               (SELECT COUNT(*) FROM payments p WHERE p.telegram_id=u.telegram_id AND p.status IN ('paid','succeeded')) AS paid_count
        FROM users u
        {where}
        ORDER BY u.updated_at DESC
        LIMIT ? OFFSET ?
    '''
    params.extend([limit, offset])
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(query, params) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def find_user(db_path: str, query: str) -> dict[str, Any] | None:
    q = query.strip().lstrip('@')
    if not q:
        return None
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        sql = '''
            SELECT u.*, 
                   (SELECT MAX(expires_at) FROM subscriptions s WHERE s.telegram_id=u.telegram_id AND s.status='active') AS expires_at,
                   (SELECT subscription_url FROM subscriptions s WHERE s.telegram_id=u.telegram_id ORDER BY id DESC LIMIT 1) AS subscription_url,
                   (SELECT remnawave_user_id FROM subscriptions s WHERE s.telegram_id=u.telegram_id ORDER BY id DESC LIMIT 1) AS remnawave_user_id,
                   (SELECT COUNT(*) FROM payments p WHERE p.telegram_id=u.telegram_id AND p.status IN ('paid','succeeded')) AS paid_count
            FROM users u
            WHERE CAST(u.telegram_id AS TEXT)=? OR lower(COALESCE(u.username,''))=lower(?)
            LIMIT 1
        '''
        async with db.execute(sql, (q, q)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def set_subscription_status(db_path: str, telegram_id: int, status: str) -> None:
    async with aiosqlite.connect(db_path) as db:
        await db.execute('UPDATE subscriptions SET status=?, updated_at=? WHERE telegram_id=? AND status="active"', (status, now_iso(), telegram_id))
        await db.commit()


async def update_plan(db_path: str, plan_id: int, field: str, value: Any) -> None:
    allowed = {'title', 'description', 'duration_days', 'traffic_gb', 'price_rub', 'is_active', 'sort_order'}
    if field not in allowed:
        raise ValueError('Unsupported plan field')
    async with aiosqlite.connect(db_path) as db:
        await db.execute(f'UPDATE plans SET {field}=?, updated_at=? WHERE id=?', (value, now_iso(), plan_id))
        await db.commit()


async def add_plan(db_path: str, *, slug: str, title: str, description: str, duration_days: int, price_rub: int, traffic_gb: int = 0) -> int:
    ts = now_iso()
    async with aiosqlite.connect(db_path) as db:
        cur = await db.execute('''
            INSERT INTO plans (slug, title, description, duration_days, traffic_gb, price_rub, is_active, sort_order, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 1, 100, ?, ?)
        ''', (slug, title, description, duration_days, traffic_gb, price_rub, ts, ts))
        await db.commit()
        return int(cur.lastrowid)


async def plan_usage_counts(db_path: str, plan_id: int) -> dict[str, int]:
    async with aiosqlite.connect(db_path) as db:
        async def count(table: str) -> int:
            try:
                async with db.execute(f'SELECT COUNT(*) FROM {table} WHERE plan_id=?', (plan_id,)) as cur:
                    row = await cur.fetchone()
                    return int(row[0] or 0)
            except aiosqlite.OperationalError:
                return 0
        return {
            'subscriptions': await count('subscriptions'),
            'payments': await count('payments'),
            'grants': await count('access_grants'),
            'invoices': await count('stars_invoices'),
            'queued': await count('provision_queue'),
        }


async def delete_unused_plan(db_path: str, plan_id: int) -> bool:
    usage = await plan_usage_counts(db_path, plan_id)
    if any(usage.values()):
        return False
    async with aiosqlite.connect(db_path) as db:
        cursor = await db.execute('DELETE FROM plans WHERE id=?', (plan_id,))
        await db.commit()
        return bool(cursor.rowcount)
