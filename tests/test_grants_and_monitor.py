import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiosqlite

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
