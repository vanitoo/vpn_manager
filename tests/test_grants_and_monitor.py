import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiosqlite

from app.admin_db import init_admin_tables
from app.db import init_db
from app.node_monitor import check
from app.provisioning import grant


class GrantAndMonitorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.settings = SimpleNamespace(db_path=directory.name+'/db', admin_ids=[1], node_alert_minutes=30)
        await init_db(self.settings.db_path)

    async def test_retry_after_remote_write_and_concurrent_duplicate(self):
        expires = datetime.now(timezone.utc)
        original = expires
        attempts = 0

        async def remote(*, reserve_expiry, **kwargs):
            nonlocal expires, attempts
            expires = await reserve_expiry(expires + timedelta(days=30))
            attempts += 1
            if attempts == 1:
                raise TimeoutError()
            return SimpleNamespace(raw={'expireAt':expires.isoformat()}, remnawave_user_id='1', subscription_url='url')

        async def pay():
            return await grant(self.settings, {'id':10}, 10, {'id':1,'duration_days':30,'price_rub':100}, charge='charge')

        with patch('app.provisioning.RemnawaveClient') as client:
            client.return_value.create_or_extend_user = remote
            with self.assertRaises(TimeoutError):
                await pay()
            first, second = await asyncio.gather(pay(), pay())
        self.assertEqual(first['id'], second['id'])
        self.assertEqual(expires, original + timedelta(days=30))
        async with aiosqlite.connect(self.settings.db_path) as db:
            self.assertEqual(await db.execute_fetchall('SELECT status, subscription_id FROM payments'), [('paid', first['id'])])
            self.assertEqual(await db.execute_fetchall('SELECT * FROM provision_queue'), [])

    async def test_manual_retry_extension_and_audit(self):
        await init_admin_tables(self.settings.db_path)
        expires = datetime.now(timezone.utc)
        original = expires
        attempts = 0

        async def remote(*, reserve_expiry, **kwargs):
            nonlocal expires, attempts
            expires = await reserve_expiry(expires + timedelta(days=10))
            attempts += 1
            if attempts == 1:
                raise TimeoutError()
            return SimpleNamespace(raw={'expireAt':expires.isoformat()}, remnawave_user_id='7', subscription_url='link')

        async def confirm(token):
            return await grant(self.settings, {'id':4}, 42, {'id':8,'duration_days':10},
                               manual_id=token, granted_by=23)

        with patch('app.provisioning.RemnawaveClient') as client:
            client.return_value.create_or_extend_user = remote
            with self.assertRaises(TimeoutError):
                await confirm('first')
            first, same = await asyncio.gather(confirm('first'), confirm('first'))
            second = await confirm('second')
            replay = await confirm('first')
        self.assertEqual(first['id'], same['id'])
        self.assertEqual(first['id'], replay['id'])
        self.assertEqual(first['expires_at'], (original + timedelta(days=10)).isoformat())
        self.assertEqual(second['expires_at'], (original + timedelta(days=20)).isoformat())
        self.assertEqual(attempts, 3)
        async with aiosqlite.connect(self.settings.db_path) as db:
            audit = await db.execute_fetchall('SELECT granted_by,telegram_id,status FROM access_grants ORDER BY id')
            self.assertEqual(audit, [(23,42,'superseded'), (23,42,'active')])
            self.assertEqual(await db.execute_fetchall('SELECT * FROM trials'), [])
            self.assertEqual(await db.execute_fetchall('SELECT * FROM payments'), [])

    async def test_threshold_recovery_and_panel_outage(self):
        bot = SimpleNamespace(send_message=AsyncMock())
        client = SimpleNamespace(_request=AsyncMock())
        node = {'id':1,'name':'A','isConnected':False}
        client._request.return_value = (200, {'response':[node]})
        for instant in [0, 1799]:
            await check(bot, self.settings, client, instant)
        bot.send_message.assert_not_called()
        for instant in [1800, 1860]:
            await check(bot, self.settings, client, instant)
        self.assertEqual(bot.send_message.await_count, 1)
        node['isConnected'] = True
        await check(bot, self.settings, client, 1920)
        self.assertIn('восстановлена', bot.send_message.call_args.args[1])
        client._request.side_effect = TimeoutError()
        with self.assertLogs('app.node_monitor'):
            for instant in [2000, 3800, 3900]:
                await check(bot, self.settings, client, instant)
        self.assertEqual(bot.send_message.await_count, 3)
        self.assertIn('Панель', bot.send_message.call_args.args[1])
