import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher, F, Router
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from app import runtime
from app.access_control import AccessControlMiddleware
from app.admin_user_mutations import exact_remote_refs_for_telegram, choose_primary_ref
from app.remnawave import RemnawaveClient


class IdentityTests(unittest.IsolatedAsyncioTestCase):
    async def test_username_never_proves_ownership(self):
        client = RemnawaveClient(SimpleNamespace())
        client._get_user_by_email = AsyncMock(return_value=None)
        client._get_user_by_telegram_id = AsyncMock(return_value=None)
        other = {'id': 7, 'telegramId': 999, 'username': 'reused'}
        client._get_user_by_username = AsyncMock(return_value=other)
        client._list_users = AsyncMock(return_value=[other])
        self.assertIsNone(await client._find_existing_user(telegram_id=123, username='reused'))
        client._get_user_by_username.assert_not_called()

    async def test_conflicting_identifiers_rejected(self):
        client = RemnawaveClient(SimpleNamespace())
        client._get_user_by_email = AsyncMock(return_value={'id': 7, 'telegramId': 999, 'email': 'tg123@bot.local'})
        with self.assertRaises(RuntimeError):
            await client._find_existing_user(telegram_id=123, username='reused')

    async def test_nonmatching_v3_result_ignored(self):
        client = RemnawaveClient(SimpleNamespace())
        client.api_major = AsyncMock(return_value=3)
        client._stream_users_v3 = AsyncMock(return_value=[{'id': 7, 'telegramId': 999, 'email': 'other@example.org'}])
        self.assertIsNone(await client._get_user_by_email('tg123@bot.local'))
        self.assertIsNone(await client._get_user_by_telegram_id(123))

    async def test_admin_stale_reference_does_not_select_other_account(self):
        rows = [{'id': 7, 'telegramId': 999}, {'id': 8, 'telegramId': 123}]
        with patch('app.admin_user_mutations.all_remote_users', new=AsyncMock(return_value=rows)):
            refs, _ = await exact_remote_refs_for_telegram(None, 123, '7')
            self.assertEqual(refs, ['8'])
            self.assertEqual(await choose_primary_ref(None, 123, '7'), '8')

    async def test_duplicate_username_cannot_patch_another_account(self):
        client = RemnawaveClient(SimpleNamespace(
            remnawave_base_url='https://panel.invalid', remnawave_api_token='token'))
        client.api_major = AsyncMock(return_value=3)
        client.resolve_internal_squad_uuid = AsyncMock(return_value='squad')
        client._find_existing_user = AsyncMock(return_value=None)
        client._get_user_by_username = AsyncMock(return_value={'id':7, 'telegramId':999})
        client._request = AsyncMock(side_effect=RuntimeError('A019 username already exists'))
        with self.assertRaisesRegex(RuntimeError, 'username collision'):
            await client.create_or_extend_user(telegram_id=123, username='reused', duration_days=30, traffic_gb=0)
        client._request.assert_awaited_once()
        self.assertEqual(client._request.call_args.args[0], 'POST')

    def test_legacy_bot_email_and_uuid(self):
        self.assertTrue(RemnawaveClient.owns_user({'uuid':'legacy', 'email':'tg123@bot.local'}, 123))
        self.assertFalse(RemnawaveClient.owns_user({'username':'tg_123'}, 123))


class AccessTests(unittest.IsolatedAsyncioTestCase):
    async def test_dispatcher_blocks_admin_callbacks_and_group_actions(self):
        router = Router()
        handler = AsyncMock()
        async def handle(event):
            await handler(event)

        router.callback_query.register(handle, F.data.startswith(('admin:', 'friendok:')))
        dp = Dispatcher()
        dp.callback_query.outer_middleware(AccessControlMiddleware())
        dp.include_router(router)
        async with Bot('123456:TEST') as bot:
            with patch.object(runtime, 'settings', SimpleNamespace(admin_ids=[123])), patch.object(CallbackQuery, 'answer', new=AsyncMock()):
                for uid, chat_type, payload in [(999, 'private', 'admin:logs:tail'),
                                                 (999, 'private', 'friendok:123:1:id'),
                                                 (123, 'group', 'admin:users')]:
                    user = User(id=uid, is_bot=False, first_name='Test')
                    message = Message(message_id=1, date=datetime.now(timezone.utc),
                                      chat=Chat(id=uid, type=chat_type))
                    callback = CallbackQuery(id=str(uid), from_user=user, chat_instance='test', message=message, data=payload)
                    await dp.feed_update(bot, Update(update_id=1, callback_query=callback))
                handler.assert_not_awaited()
                user = User(id=123, is_bot=False, first_name='Admin')
                message = Message(message_id=2, date=datetime.now(timezone.utc), chat=Chat(id=123, type='private'))
                await dp.feed_update(bot, Update(update_id=2, callback_query=CallbackQuery(
                    id='ok', from_user=user, chat_instance='test', message=message, data='admin:logs:tail')))
                handler.assert_awaited_once()
