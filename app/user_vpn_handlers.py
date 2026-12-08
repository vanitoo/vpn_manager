from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, User

from app import runtime
from app.subscription_state import blocked_user
from app.admin_db import has_used_trial
from app.db import get_active_subscription, upsert_user
from app.keyboards import main_menu
from app.user_account import get_user_account, list_user_payments

router = Router()


def esc(value: str) -> str:
    return value.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def subscription_page_url(url: str) -> str:
    url = (url or '').strip()
    if not url:
        return ''
    if url.startswith('happ://add/'):
        url = url[len('happ://add/'):]
    if '://' in url and not url.startswith(('http://', 'https://')):
        return ''
    if url.startswith('http://') or url.startswith('https://'):
        return url
    base = runtime.settings.remnawave_subscription_base_url.rstrip('/') if runtime.settings.remnawave_subscription_base_url else ''
    return f'{base}/{url.lstrip("/")}' if base.startswith(('http://', 'https://')) else ''


def connect_menu(subscription_url: str) -> InlineKeyboardMarkup:
    page = subscription_page_url(subscription_url)
    rows: list[list[InlineKeyboardButton]] = []
    if page:
        rows.append([InlineKeyboardButton(text='⚡ Подключить VPN', url=page)])
    rows += [
        [InlineKeyboardButton(text='💳 Продлить', callback_data='plans')],
        [InlineKeyboardButton(text='🧾 История платежей', callback_data='payment_history')],
        [InlineKeyboardButton(text='❓ Помощь', callback_data='help')],
        [InlineKeyboardButton(text='⌂ Главное меню', callback_data='home')],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def payment_history_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text='← Мой VPN', callback_data='my_vpn')],
        [InlineKeyboardButton(text='⌂ Главное меню', callback_data='home')],
    ])


async def render_vpn(message: Message, user: User) -> None:
    telegram_id = user.id
    await upsert_user(
        runtime.settings.db_path,
        telegram_id=telegram_id,
        username=user.username,
        full_name=user.full_name,
    )
    if await blocked_user(runtime.settings.db_path, telegram_id):
        await message.answer('Доступ заблокирован администратором.', reply_markup=main_menu(blocked=True))
        return
    sub = await get_active_subscription(runtime.settings.db_path, telegram_id=telegram_id)
    if not sub:
        trial_available = not await has_used_trial(runtime.settings.db_path, telegram_id)
        await message.answer('🔑 Нет активного доступа.', reply_markup=main_menu(active=False, trial_available=trial_available))
        return

    account = await get_user_account(runtime.settings.db_path, telegram_id=telegram_id) or {}
    page = subscription_page_url(sub.get('subscription_url') or '')
    expires = esc(str(sub['expires_at'])[:10])
    name = esc(str(account.get('full_name') or user.full_name or 'Пользователь'))
    balance = int(account.get('balance_rub') or 0)
    key_block = f'\n\n🔗 <b>Ваш ключ 🔽 ✅</b>\n<code>{esc(page)}</code>' if page else ''
    text = (
        '🔑 <b>Мой VPN</b>\n\n'
        f'👤 Имя: <b>{name}</b>\n' +
        (f'💰 Баланс: <b>{balance} ₽</b>\n' if balance else '') +
        f'🟢 Активен до <b>{expires}</b>'
        f'{key_block}\n\n'
        + ('Нажмите «⚡ Подключить VPN», установите Happ при необходимости и добавьте подписку.'
           if page else 'Подписка активна, но ссылка подключения пока недоступна. Обратитесь в поддержку.')
    )
    await message.answer(text, reply_markup=connect_menu(page))


@router.message(Command('vpn'))
async def vpn_command(message: Message, state: FSMContext) -> None:
    if message.from_user:
        await state.clear()
        await render_vpn(message, message.from_user)


@router.callback_query(F.data == 'my_vpn')
async def my_vpn(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await state.clear()
    await render_vpn(callback.message, callback.from_user)


@router.callback_query(F.data == 'payment_history')
async def payment_history(callback: CallbackQuery) -> None:
    await callback.answer()
    payments = await list_user_payments(runtime.settings.db_path, telegram_id=callback.from_user.id, limit=10)
    if not payments:
        await callback.message.answer(
            '🧾 <b>История платежей</b>\n\nПлатежей пока нет.',
            reply_markup=payment_history_menu(),
        )
        return

    status_labels = {
        'paid': '✅ Оплачен',
        'succeeded': '✅ Оплачен',
        'pending': '⏳ Ожидает оплаты',
        'confirmed': '⏳ Оплачен, активация выполняется',
        'failed': '❌ Ошибка',
        'canceled': '❌ Отменён',
        'cancelled': '❌ Отменён',
    }
    provider_labels = {
        'stars': 'Telegram Stars',
        'yookassa': 'Карта / СБП',
        'cryptomus': 'Cryptomus',
    }
    lines = ['🧾 <b>История платежей</b>', '', 'Последние 10 платежей:']
    for item in payments:
        status = status_labels.get(str(item.get('status') or '').lower(), esc(str(item.get('status') or '—')))
        provider = provider_labels.get(str(item.get('provider') or '').lower(), esc(str(item.get('provider') or '—')))
        date_value = str(item.get('paid_at') or item.get('created_at') or '')[:10] or '—'
        plan_title = esc(str(item.get('plan_title') or 'VPN'))
        amount = int(item.get('amount_rub') or 0)
        currency = esc(str(item.get('currency') or 'RUB'))
        amount_text = f'{amount} ₽' if currency == 'RUB' else f'{amount} {currency}'
        lines.append(f'\n{status} · <b>{amount_text}</b>')
        lines.append(f'{date_value} · {plan_title} · {provider}')

    await callback.message.answer('\n'.join(lines), reply_markup=payment_history_menu())
