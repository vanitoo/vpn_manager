"""Shared confirmation path for buttons and automatic payment reconciliation."""
import asyncio
import logging
from decimal import Decimal, InvalidOperation
from weakref import WeakValueDictionary

import aiosqlite

from app import runtime
from app.db import get_payment, get_plan_by_id, now_iso
from app.keyboards import after_purchase_menu
from app.payments import build_provider

log = logging.getLogger(__name__)
locks = WeakValueDictionary()


def matches_payment(payment, status):
    if not status.paid or status.provider_payment_id != payment['provider_payment_id']:
        return False
    raw = status.raw
    if payment['provider'] == 'yookassa':
        value = raw.get('amount') or {}
        amount, currency = value.get('value'), value.get('currency')
        ref = raw.get('id')
    elif payment['provider'] == 'cryptomus':
        value = raw.get('result') or {}
        amount, currency, ref = value.get('amount'), value.get('currency'), value.get('uuid')
    else:
        return False
    try:
        return (str(ref) == payment['provider_payment_id']
                and str(currency).upper() == payment['currency'].upper()
                and Decimal(str(amount)) == Decimal(payment['amount_rub']))
    except (InvalidOperation, TypeError, ValueError):
        return False


async def confirm_payment(payment_id):
    """Serialize the provider check and enqueue an entitlement only once."""
    lock = locks.setdefault(payment_id, asyncio.Lock())
    async with lock:
        db_path = runtime.settings.db_path
        payment = await get_payment(db_path, payment_id)
        if not payment:
            return 'missing', None
        if payment['subscription_id']:
            return 'already', None
        async with aiosqlite.connect(db_path) as db:
            await db.execute('UPDATE payments SET updated_at=? WHERE id=?', (now_iso(), payment_id))
            await db.commit()
        provider = build_provider(payment['provider'], runtime.settings)
        status = await provider.get_status(payment['provider_payment_id'])
        if not status.paid:
            if status.status in {'canceled', 'cancelled', 'cancel', 'fail', 'expired'}:
                async with aiosqlite.connect(db_path) as db:
                    await db.execute("UPDATE payments SET status='canceled' WHERE id=? AND status='pending'", (payment_id,))
                    await db.commit()
                return 'canceled', None
            return 'pending', None
        if not matches_payment(payment, status):
            log.error('Payment amount/currency/identity mismatch: id=%s', payment_id)
            return 'review', None
        async with aiosqlite.connect(db_path) as db:
            db.row_factory = aiosqlite.Row
            rows = await db.execute_fetchall('SELECT * FROM external_payment_terms WHERE payment_id=?', (payment_id,))
            users = await db.execute_fetchall('SELECT * FROM users WHERE id=? AND telegram_id=?',
                                             (payment['user_id'], payment['telegram_id']))
        plan = await get_plan_by_id(db_path, payment['plan_id'])
        if not plan or not users:
            return 'review', None
        if rows:
            plan.update(dict(rows[0]))
        try:
            subscription = await runtime.provision(dict(users[0]), payment['telegram_id'], plan, payment_id=payment_id)
        except Exception:
            log.exception('Confirmed payment could not be provisioned: id=%s', payment_id)
            return 'confirmed', None
        return 'paid', subscription


async def reconciliation_loop(bot):
    while True:
        try:
            async with aiosqlite.connect(runtime.settings.db_path) as db:
                rows = await db.execute_fetchall("""
                    SELECT id, telegram_id FROM payments WHERE status='pending'
                    AND provider IN ('yookassa','cryptomus') AND subscription_id IS NULL
                    ORDER BY updated_at,id LIMIT 25
                """)
            for payment_id, tid in rows:
                try:
                    outcome, subscription = await confirm_payment(payment_id)
                    if outcome == 'paid':
                        await bot.send_message(tid, '✅ Оплата подтверждена. VPN активирован.',
                                               reply_markup=after_purchase_menu(subscription.get('subscription_url') or ''))
                except Exception:
                    log.exception('Could not reconcile payment %s', payment_id)
        except Exception:
            log.exception('Payment reconciliation failed')
        await asyncio.sleep(60)
