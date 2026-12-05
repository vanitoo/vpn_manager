import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiosqlite

from app import runtime
from app.admin_db import init_admin_tables
from app.admin_user_mutations import set_local_blocked, set_local_active, change_linked_access, revoke_friend
from app.db import init_db, get_active_subscription, upsert_user, seed_plans, list_plans
from app.provisioning import grant, drain
from app.remna_admin import sync_remna_users_to_sqlite
from app.remnawave import RemnawaveClient


class SubscriptionStateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.settings = SimpleNamespace(db_path=directory.name+'/db')
        await init_db(self.settings.db_path)
        await init_admin_tables(self.settings.db_path)
        await seed_plans(self.settings.db_path,[{'slug':'p','title':'Plan','duration_days':30,'price_rub':199}])
        self.plan = (await list_plans(self.settings.db_path))[0]
        self.user = await upsert_user(self.settings.db_path,telegram_id=42,username='user',full_name='User')
        self.now = datetime.now(timezone.utc)
        self.expiry = self.now
        self.client = SimpleNamespace(create_or_extend_user=AsyncMock(side_effect=self.provision_remote))
        self.patcher = patch.object(runtime,'settings',self.settings)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    async def provision_remote(self, *, reserve_expiry, duration_days, **kwargs):
        self.expiry = await reserve_expiry(self.expiry+timedelta(days=duration_days))
        return SimpleNamespace(raw={'expireAt':self.expiry.isoformat()},remnawave_user_id='7',subscription_url='url')

    async def purchase(self, charge):
        return await grant(self.settings,self.user,42,self.plan,charge=charge)

    async def test_renewal_retains_history_and_one_active_row(self):
        with patch('app.provisioning.RemnawaveClient',return_value=self.client):
            first = await self.purchase('1')
            second = await self.purchase('2')
        self.assertEqual(second['expires_at'],(self.now+timedelta(days=60)).isoformat())
        active = await get_active_subscription(self.settings.db_path,telegram_id=42)
        self.assertEqual(active['id'],second['id'])
        async with aiosqlite.connect(self.settings.db_path) as db:
            self.assertEqual(await db.execute_fetchall('SELECT id,status FROM subscriptions ORDER BY id'),
                             [(first['id'],'superseded'),(second['id'],'active')])
            self.assertEqual(await db.execute_fetchall('SELECT subscription_id FROM payments ORDER BY id'),
                             [(first['id'],),(second['id'],)])

    async def test_block_survives_remote_failure_and_preserves_paid_queue(self):
        with patch('app.admin_user_mutations.exact_remote_refs_for_telegram',new=AsyncMock(side_effect=TimeoutError())):
            with self.assertRaises(TimeoutError):
                await change_linked_access(42,enable=False)
        with patch('app.provisioning.RemnawaveClient',return_value=self.client):
            with self.assertRaisesRegex(RuntimeError,'заблокирован'):
                await self.purchase('paid')
            async with aiosqlite.connect(self.settings.db_path) as db:
                db.row_factory=aiosqlite.Row
                await drain(db,self.settings,42)
                self.assertEqual((await db.execute_fetchall('SELECT status FROM payments'))[0][0],'confirmed')
            self.client.create_or_extend_user.assert_not_awaited()
            await set_local_active(42)
            async with aiosqlite.connect(self.settings.db_path) as db:
                db.row_factory=aiosqlite.Row
                await drain(db,self.settings,42)
        self.assertIsNotNone(await get_active_subscription(self.settings.db_path,telegram_id=42))
        self.client.create_or_extend_user.assert_awaited_once()

    async def test_sync_does_not_restore_blocked_access(self):
        with patch('app.provisioning.RemnawaveClient',return_value=self.client):
            await self.purchase('paid')
        await set_local_blocked(42)
        await sync_remna_users_to_sqlite(self.settings.db_path,[
            {'id':7,'telegramId':42,'status':'ACTIVE','expireAt':self.expiry.isoformat(),'subscriptionUrl':'url'}])
        self.assertIsNone(await get_active_subscription(self.settings.db_path,telegram_id=42))
        async with aiosqlite.connect(self.settings.db_path) as db:
            self.assertEqual(await db.execute_fetchall('SELECT status FROM subscriptions'),[('blocked',)])

    async def test_legacy_migration_is_idempotent(self):
        with patch('app.provisioning.RemnawaveClient',return_value=self.client):
            await self.purchase('1')
            await self.purchase('2')
        async with aiosqlite.connect(self.settings.db_path) as db:
            await db.execute("UPDATE subscriptions SET status='active'")
            await db.execute("DELETE FROM app_meta WHERE key='subscription_state_v5'")
            await db.commit()
        await init_admin_tables(self.settings.db_path)
        await init_admin_tables(self.settings.db_path)
        async with aiosqlite.connect(self.settings.db_path) as db:
            self.assertEqual(await db.execute_fetchall("SELECT status FROM subscriptions ORDER BY id"),[('superseded',),('active',)])

    async def test_revoke_gift_preserves_paid_time_and_is_retry_safe(self):
        with patch('app.provisioning.RemnawaveClient',return_value=self.client):
            gift = await grant(self.settings,self.user,42,{**self.plan,'duration_days':10},
                               manual_id='gift',granted_by=1)
            paid = await self.purchase('paid')
        remote = {'id':7,'telegramId':42,'status':'ACTIVE','expireAt':self.expiry.isoformat()}
        async def patch_remote(ref, changes):
            remote['expireAt'] = changes['expireAt']
            if patcher.await_count == 1:
                raise TimeoutError()
        patcher = AsyncMock(side_effect=patch_remote)
        client = SimpleNamespace(patch_user=patcher,_to_iso=RemnawaveClient._to_iso)
        with patch('app.admin_user_mutations.RemnawaveClient',return_value=client) as cls, patch('app.admin_user_mutations.remote_by_ref',new=AsyncMock(side_effect=lambda *a:dict(remote))):
            cls.owns_user.side_effect = RemnawaveClient.owns_user
            with self.assertRaises(TimeoutError):
                await revoke_friend(42)
            target = await revoke_friend(42)
        self.assertAlmostEqual((target-self.now).total_seconds(),30*86400,delta=2)
        current = await get_active_subscription(self.settings.db_path,telegram_id=42)
        self.assertEqual(current['id'],paid['id'])
        self.assertEqual(current['expires_at'],target.isoformat())
        self.assertEqual(patcher.call_args_list[0].args,patcher.call_args_list[1].args)
