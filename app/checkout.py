"""Persist the offer shown to the buyer before creating a Telegram invoice."""
import uuid
from datetime import datetime, timedelta, timezone

import aiosqlite

from app.db import get_plan_by_id
from app.subscription_state import blocked_user


def public_plan(plan):
    return bool(plan and plan.get('is_active') and plan.get('is_public', 1)
                and plan.get('slug') != 'remna-import' and plan['duration_days'] > 0)


async def create_stars_invoice(db_path, telegram_id, plan, total_stars, ttl_minutes):
    token = uuid.uuid4().hex
    expires = (datetime.now(timezone.utc) + timedelta(minutes=ttl_minutes)).isoformat()
    async with aiosqlite.connect(db_path) as db:
        await db.execute("""
            INSERT INTO stars_invoices(token,telegram_id,plan_id,price_rub,duration_days,traffic_gb,total_stars,expires_at)
            VALUES (?,?,?,?,?,?,?,?)
        """, (token,telegram_id,plan['id'],plan['price_rub'],plan['duration_days'],
              plan.get('traffic_gb') or 0,total_stars,expires))
        await db.commit()
    return f'wvpn:{token}'


async def invoice_terms(db_path, payload, telegram_id, currency, amount, *, checkout=False):
    if currency != 'XTR' or not payload.startswith('wvpn:'):
        return None
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        rows = await db.execute_fetchall('SELECT * FROM stars_invoices WHERE token=?', (payload[5:],))
        if not rows:
            return None
        row = dict(rows[0])
        if row['telegram_id'] != telegram_id or row['total_stars'] != amount:
            return None
        if checkout:
            if await blocked_user(db_path, telegram_id):
                return None
            if row['expires_at'] <= datetime.now(timezone.utc).isoformat():
                return None
            if not public_plan(await get_plan_by_id(db_path, row['plan_id'])):
                return None
            await db.execute('UPDATE stars_invoices SET checkout_at=? WHERE token=?',
                             (datetime.now(timezone.utc).isoformat(), row['token']))
            await db.commit()
        elif not row['checkout_at']:
            return None
        return {**row, 'id': row['plan_id']}


async def record_unmatched_stars(db_path, charge, telegram_id, payload, currency, amount):
    async with aiosqlite.connect(db_path) as db:
        await db.execute("""
            INSERT INTO unmatched_stars(charge,telegram_id,payload,currency,amount)
            VALUES (?,?,?,?,?) ON CONFLICT(charge) DO NOTHING
        """, (charge,telegram_id,payload,currency,amount))
        await db.commit()
