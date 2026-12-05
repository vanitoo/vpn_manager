import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiosqlite

from app import runtime
from app.checkout import create_stars_invoice, invoice_terms, public_plan
from app.db import init_db, seed_plans, list_plans, upsert_user, add_payment
from app.payment_reconcile import confirm_payment, matches_payment
from app.payments.base import PaymentStatus


class CheckoutTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = directory.name + '/db'
        await init_db(self.path)
        await seed_plans(self.path, [{'slug':'month','title':'Month','duration_days':30,'price_rub':199,'traffic_gb':10}])
        self.plan = (await list_plans(self.path))[0]

    async def test_stars_terms_remain_frozen_and_bound_to_user(self):
        payload = await create_stars_invoice(self.path, 42, self.plan, 117, 60)
        self.assertIsNone(await invoice_terms(self.path,payload,43,'XTR',117,checkout=True))
        self.assertIsNone(await invoice_terms(self.path,payload,42,'RUB',117,checkout=True))
        self.assertIsNone(await invoice_terms(self.path,payload,42,'XTR',116,checkout=True))
        self.assertIsNone(await invoice_terms(self.path,payload,42,'XTR',117))
        async with aiosqlite.connect(self.path) as db:
            await db.execute('UPDATE plans SET duration_days=1,price_rub=999')
            await db.commit()
        accepted = await invoice_terms(self.path,payload,42,'XTR',117,checkout=True)
        self.assertEqual(accepted['duration_days'],30)
        async with aiosqlite.connect(self.path) as db:
            await db.execute('UPDATE plans SET is_active=0')
            await db.commit()
        self.assertIsNone(await invoice_terms(self.path,payload,42,'XTR',117,checkout=True))
        paid = await invoice_terms(self.path,payload,42,'XTR',117)
        self.assertEqual(paid['price_rub'],199)
        self.assertFalse(public_plan({**self.plan,'is_public':0}))

    async def test_external_payment_validates_and_uses_snapshot(self):
        user = await upsert_user(self.path,telegram_id=42,username='u',full_name='U')
        pid = await add_payment(self.path,provider='yookassa',provider_payment_id='p1',user_id=user['id'],
                                telegram_id=42,plan_id=self.plan['id'],amount_rub=199,currency='RUB',plan_terms=self.plan)
        async with aiosqlite.connect(self.path) as db:
            await db.execute('UPDATE plans SET duration_days=5,traffic_gb=0')
            await db.commit()
        status = PaymentStatus('yookassa','p1','succeeded',True,{'id':'p1','amount':{'value':'199.00','currency':'RUB'}})
        provision = AsyncMock(return_value={'id':1})
        provider = SimpleNamespace(get_status=AsyncMock(return_value=status))
        with patch.object(runtime,'settings',SimpleNamespace(db_path=self.path)), patch.object(runtime,'provision',provision), patch('app.payment_reconcile.build_provider',return_value=provider):
            status.raw['amount']['value']='10'
            self.assertEqual(await confirm_payment(pid),('review',None))
            provision.assert_not_awaited()
            status.raw['amount']['value']='199.00'
            self.assertEqual(await confirm_payment(pid),('paid',{'id':1}))
        plan = provision.call_args.args[2]
        self.assertEqual((plan['duration_days'],plan['traffic_gb']),(30,10))
