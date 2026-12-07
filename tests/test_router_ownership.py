import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.types import CallbackQuery, Chat, Message, User

from app import start_screen_handlers, user_vpn_handlers
from app.boot import VPN_ROUTERS
from app.keyboards import admin_menu, admin_plan_menu, admin_users_menu, main_menu, node_manage_menu


USER = User(id=123, is_bot=False, first_name='Test')


def message(text=None):
    return Message(message_id=1, date=datetime.now(timezone.utc),
                   chat=Chat(id=123, type='private'), from_user=USER, text=text)


def callback(data):
    return CallbackQuery(id='1', from_user=USER, chat_instance='test',
                         message=message(), data=data)


def routers():
    for router in VPN_ROUTERS:
        yield from router.chain_tail


async def owners(event_type, event):
    result = []
    for router in routers():
        for handler in router.observers[event_type].handlers:
            matched, _ = await handler.check(event, raw_state=None, bot=SimpleNamespace())
            if matched:
                result.append(handler.callback.__module__ + '.' + handler.callback.__name__)
    return result


class RouterOwnershipTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_owner_for_legacy_and_current_callbacks(self):
        expected = {
            'home': 'app.start_screen_handlers.home',
            'my_vpn': 'app.user_vpn_handlers.my_vpn',
            'help': 'app.support.user.',
            'trial': 'app.external_payment_handlers.activate_trial',
            'plans': 'app.external_payment_handlers.plans_callback',
            'plan:1': 'app.external_payment_handlers.plan_details',
            'buy:1': 'app.external_payment_handlers.choose_payment',
            'pay:stars:1': 'app.external_payment_handlers.stars_invoice',
            'pay:yookassa:1': 'app.external_payment_handlers.',
            'pay:cryptomus:1': 'app.external_payment_handlers.',
            'epay:check:1': 'app.external_payment_handlers.',
            'admin:remna:block:8': 'app.admin_user_mutations.',
            'admin:remna:activate:8': 'app.admin_user_mutations.',
            'admin:remna:set_squad:key': 'app.admin_user_mutations.',
            'admin:friend:revoke:123': 'app.admin_user_mutations.',
            'admin:block:123': 'app.admin_user_mutations.',
            'admin:activate:123': 'app.admin_user_mutations.',
            'admin:system': 'app.admin_ops.admin_system',
            'admin:stats': 'app.admin_ops.admin_dashboard',
            'admin:servers': 'app.admin_ops.admin_nodes_home',
            'admin:node:card:key': 'app.admin_ops.admin_node_card',
            'admin:planadd': 'app.admin_plan_handlers.start_public_plan',
            'admin:planadd_service': 'app.admin_plan_handlers.start_service_plan',
            'servers': 'app.admin_remna_handlers.user_servers',
        }
        for data, module in expected.items():
            with self.subTest(data=data):
                found = await owners('callback_query', callback(data))
                self.assertEqual(len(found), 1, found)
                self.assertTrue(found[0].startswith(module), found)

    async def test_all_main_menu_buttons_have_one_owner(self):
        menus = [main_menu(), main_menu(active=True), main_menu(blocked=True),
                 admin_menu(), admin_plan_menu(1, True), admin_users_menu(),
                 node_manage_menu('key')]
        for menu in menus:
            for row in menu.inline_keyboard:
                for button in row:
                    if button.callback_data:
                        with self.subTest(data=button.callback_data):
                            self.assertEqual(len(await owners('callback_query', callback(button.callback_data))), 1)

    async def test_commands_have_one_owner_and_no_admin_catchall(self):
        for command in ('/start', '/vpn', '/plans', '/admin', '/cancel', '/backup'):
            with self.subTest(command=command):
                self.assertEqual(len(await owners('message', message(command))), 1)
        self.assertEqual(await owners('callback_query', callback('admin:unknown')), [])
        self.assertEqual(await owners('callback_query', callback('plan:garbage')), [])
        self.assertEqual(sum(len(r.pre_checkout_query.handlers) for r in routers()), 1)

    async def test_start_and_home_share_renderer_and_actor(self):
        state = SimpleNamespace(clear=AsyncMock())
        cb = SimpleNamespace(from_user=USER, message=message(), answer=AsyncMock())
        msg = message('/start')
        with patch.object(start_screen_handlers, 'render_start', new=AsyncMock()) as render:
            await start_screen_handlers.start(msg, state)
            await start_screen_handlers.home(cb, state)
            self.assertEqual(render.await_args_list[0].args, (msg, USER))
            self.assertEqual(render.await_args_list[1].args, (cb.message, USER))

    async def test_vpn_command_and_button_share_renderer_and_actor(self):
        state = SimpleNamespace(clear=AsyncMock())
        cb = SimpleNamespace(from_user=USER, message=message(), answer=AsyncMock())
        msg = message('/vpn')
        with patch.object(user_vpn_handlers, 'render_vpn', new=AsyncMock()) as render:
            await user_vpn_handlers.vpn_command(msg, state)
            await user_vpn_handlers.my_vpn(cb, state)
            self.assertEqual(render.await_args_list[0].args, (msg, USER))
            self.assertEqual(render.await_args_list[1].args, (cb.message, USER))
