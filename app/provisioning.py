"""Durable, ordered entitlement grants for the single polling process."""
import asyncio
import logging
from datetime import datetime, timedelta
from weakref import WeakValueDictionary

import aiosqlite

from app.db import now_iso
from app.remnawave import RemnawaveClient

locks = WeakValueDictionary()
log = logging.getLogger(__name__)


async def grant(settings, user, tid, plan, *, trial=False, payment_id=None, charge=None):
    if sum((trial, payment_id is not None, bool(charge))) != 1:
        raise ValueError('Exactly one grant source is required')
    lock = locks.setdefault(tid, asyncio.Lock())
    async with lock, aiosqlite.connect(settings.db_path) as db:
        db.row_factory = aiosqlite.Row
        if charge:
            ts = now_iso()
            await db.execute("""
                INSERT INTO payments(provider, provider_payment_id, telegram_payment_charge_id,
                    user_id, telegram_id, plan_id, amount_rub, currency, status, created_at, updated_at)
                VALUES ('stars', ?, ?, ?, ?, ?, ?, 'XTR', 'confirmed', ?, ?)
                ON CONFLICT(provider,provider_payment_id) DO NOTHING
            """, (charge, charge, user['id'], tid, plan['id'], plan['price_rub'], ts, ts))
            payment = (await db.execute_fetchall(
                "SELECT * FROM payments WHERE provider='stars' AND provider_payment_id=?", (charge,)))[0]
            if payment['telegram_id'] != tid:
                raise ValueError('Payment owner mismatch')
            if payment['status'] == 'paid' and not payment['subscription_id']:
                # Pre-journal Stars rows were inserted after the grant.
                return None
            payment_id = payment['id']
        if trial:
            prior = await db.execute_fetchall('SELECT subscription_id FROM trials WHERE telegram_id=?', (tid,))
        else:
            prior = await db.execute_fetchall(
                'SELECT subscription_id FROM payments WHERE id=? AND telegram_id=?', (payment_id, tid))
            if not prior:
                raise ValueError('Payment missing')
        if prior and (trial or prior[0][0]):
            rows = await db.execute_fetchall('SELECT * FROM subscriptions WHERE id=?', (prior[0][0],))
            return dict(rows[0]) if rows else None
        key = f'trial:{tid}' if trial else f'payment:{payment_id}'
        await db.execute("""
            INSERT INTO provision_queue(source,telegram_id,user_id,username,plan_id,days,traffic,payment_id)
            VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(source) DO NOTHING
        """, (key, tid, user['id'], user.get('username'), plan['id'], plan['duration_days'],
              plan.get('traffic_gb') or 0, payment_id))
        await db.commit()
        return await drain(db, settings, tid, key)


async def drain(db, settings, tid, requested=None):
    client = RemnawaveClient(settings)
    rows = await db.execute_fetchall('SELECT * FROM provision_queue WHERE telegram_id=? ORDER BY id', (tid,))
    for row in rows:
        async def reserve(proposed):
            target = row['target'] or proposed.isoformat()
            await db.execute('UPDATE provision_queue SET target=? WHERE id=?', (target, row['id']))
            await db.commit()
            return datetime.fromisoformat(target)

        access = await client.create_or_extend_user(
            telegram_id=tid, username=row['username'], duration_days=row['days'],
            traffic_gb=row['traffic'], reserve_expiry=reserve)
        if not access.subscription_url or access.remnawave_user_id in ('', 'None'):
            raise RuntimeError('Remnawave returned incomplete subscription details')
        expires = datetime.fromisoformat(access.raw['expireAt'].replace('Z', '+00:00'))
        ts = now_iso()
        cursor = await db.execute("""
            INSERT INTO subscriptions(user_id,telegram_id,plan_id,starts_at,expires_at,
                traffic_limit_gb,remnawave_user_id,subscription_url,created_at,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?)
        """, (row['user_id'], tid, row['plan_id'], (expires-timedelta(days=row['days'])).isoformat(),
              expires.isoformat(), row['traffic'], access.remnawave_user_id, access.subscription_url, ts, ts))
        sid = cursor.lastrowid
        if row['payment_id']:
            await db.execute("UPDATE payments SET subscription_id=?,status='paid',paid_at=COALESCE(paid_at,?),updated_at=? WHERE id=?",
                             (sid, ts, ts, row['payment_id']))
        else:
            await db.execute('INSERT INTO trials(telegram_id,subscription_id,granted_at,created_at) VALUES (?,?,?,?)',
                             (tid, sid, ts, ts))
        await db.execute('DELETE FROM provision_queue WHERE id=?', (row['id'],))
        await db.commit()
        if row['source'] == requested:
            return dict((await db.execute_fetchall('SELECT * FROM subscriptions WHERE id=?', (sid,)))[0])


async def retry_loop(settings):
    while True:
        try:
            async with aiosqlite.connect(settings.db_path) as db:
                db.row_factory = aiosqlite.Row
                pending = await db.execute_fetchall('SELECT DISTINCT telegram_id FROM provision_queue')
            for (tid,) in pending:
                lock = locks.setdefault(tid, asyncio.Lock())
                try:
                    async with lock, aiosqlite.connect(settings.db_path) as db:
                        db.row_factory = aiosqlite.Row
                        await drain(db, settings, tid)
                except Exception:
                    log.exception('Could not resume VPN grant for %s', tid)
        except Exception:
            log.exception('Could not read provision queue')
        await asyncio.sleep(60)
