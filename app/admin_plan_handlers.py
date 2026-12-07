from __future__ import annotations

import re
from html import escape
from uuid import uuid4

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app import runtime
from app.admin_db import add_plan, delete_unused_plan, plan_usage_counts, update_plan
from app.db import get_plan_by_id
from app.keyboards import admin_plan_menu, admin_plans_menu
from app.db import list_plans
from app.remna_admin import mark_plan_admin_only

router = Router()


def plan_card_text(plan: dict) -> str:
    traffic = 'безлимит' if int(plan.get('traffic_gb') or 0) == 0 else f"{plan['traffic_gb']} ГБ"
    return (
        f"💰 <b>{escape(plan['title'])}</b>\n\n"
        f"Статус: <b>{'включён' if plan['is_active'] else 'выключен'}</b>\n"
        f"Тип: <b>{'публичный' if int(plan.get('is_public', 1)) else 'служебный'}</b>\n"
        f"Цена: <b>{plan['price_rub']} ₽</b>\n"
        f"Срок: <b>{plan['duration_days']} дней</b>\n"
        f"Трафик: <b>{traffic}</b>\n\n"
        f"{escape(plan.get('description') or '')}"
    )


async def show_plan_card(message: Message, plan_id: int) -> None:
    plan = await get_plan_by_id(runtime.settings.db_path, plan_id)
    if not plan:
        await message.answer('Тариф не найден.')
        return
    await message.answer(
        plan_card_text(plan),
        reply_markup=admin_plan_menu(plan_id, bool(plan['is_active'])),
    )


@router.callback_query(F.data.regexp(r'^admin:plan:\d+$'))
async def show_plan(callback: CallbackQuery) -> None:
    if not runtime.admin(callback):
        await callback.answer('Нет доступа', show_alert=True)
        return
    plan_id = int(callback.data.rsplit(':', 1)[1])
    await callback.answer()
    await show_plan_card(callback.message, plan_id)


class EditPlanForm(StatesGroup):
    value = State()


EDIT_FIELDS = {
    'title': ('название', '✏️ Введите новое название тарифа:'),
    'price_rub': ('цену', '💰 Введите новую цену в рублях:'),
    'duration_days': ('срок', '📅 Введите новый срок тарифа в днях:'),
    'traffic_gb': ('трафик', '📶 Введите новый лимит трафика в ГБ:\n\n0 = безлимит.'),
    'description': ('описание', '📝 Введите новое описание тарифа:'),
}


@router.callback_query(F.data.startswith('admin:planedit:'))
async def start_plan_edit(callback: CallbackQuery, state: FSMContext) -> None:
    if not runtime.admin(callback):
        await callback.answer('Нет доступа', show_alert=True)
        return
    parts = callback.data.split(':')
    if len(parts) != 4 or parts[2] not in EDIT_FIELDS:
        await callback.answer('Неизвестное поле тарифа', show_alert=True)
        return
    try:
        plan_id = int(parts[3])
    except ValueError:
        await callback.answer('Некорректный ID тарифа', show_alert=True)
        return
    plan = await get_plan_by_id(runtime.settings.db_path, plan_id)
    if not plan:
        await callback.answer('Тариф не найден', show_alert=True)
        return
    field = parts[2]
    await state.set_state(EditPlanForm.value)
    await state.update_data(plan_edit_field=field, plan_edit_id=plan_id)
    await callback.answer()
    await callback.message.answer(EDIT_FIELDS[field][1])


@router.message(EditPlanForm.value)
async def save_plan_edit(message: Message, state: FSMContext) -> None:
    if not runtime.admin(message):
        return
    data = await state.get_data()
    field = data.get('plan_edit_field')
    plan_id = data.get('plan_edit_id')
    if field not in EDIT_FIELDS or not plan_id:
        await state.clear()
        await message.answer('Не удалось определить редактируемый тариф.')
        return

    raw = (message.text or '').strip()
    if field in {'price_rub', 'duration_days', 'traffic_gb'}:
        try:
            value = int(raw)
        except ValueError:
            await message.answer('Введите целое число.')
            return
        if field == 'duration_days' and value <= 0:
            await message.answer('Срок должен быть больше 0 дней.')
            return
        if field in {'price_rub', 'traffic_gb'} and value < 0:
            await message.answer('Значение не может быть отрицательным.')
            return
    else:
        value = raw
        if field == 'title' and not value:
            await message.answer('Название не может быть пустым.')
            return

    await update_plan(runtime.settings.db_path, int(plan_id), field, value)
    await state.clear()
    label = EDIT_FIELDS[field][0]
    await message.answer(f'✅ Изменено: <b>{label}</b>.')
    await show_plan_card(message, int(plan_id))


@router.callback_query(F.data.startswith('admin:plantoggle:'))
async def toggle_plan(callback: CallbackQuery) -> None:
    if not runtime.admin(callback):
        await callback.answer('Нет доступа', show_alert=True)
        return
    plan_id = int(callback.data.rsplit(':', 1)[1])
    plan = await get_plan_by_id(runtime.settings.db_path, plan_id)
    if not plan:
        await callback.answer('Тариф не найден', show_alert=True)
        return
    await update_plan(runtime.settings.db_path, plan_id, 'is_active', 0 if plan['is_active'] else 1)
    plan = await get_plan_by_id(runtime.settings.db_path, plan_id)
    await callback.answer('Тариф выключен' if not plan['is_active'] else 'Тариф включён')
    await callback.message.answer(plan_card_text(plan), reply_markup=admin_plan_menu(plan_id, bool(plan['is_active'])))


@router.callback_query(F.data.startswith('admin:plandelete:ask:'))
async def ask_delete_plan(callback: CallbackQuery) -> None:
    if not runtime.admin(callback):
        await callback.answer('Нет доступа', show_alert=True)
        return
    plan_id = int(callback.data.rsplit(':', 1)[1])
    plan = await get_plan_by_id(runtime.settings.db_path, plan_id)
    if not plan:
        await callback.answer('Тариф не найден', show_alert=True)
        return
    usage = await plan_usage_counts(runtime.settings.db_path, plan_id)
    if any(usage.values()):
        await callback.answer('Используемый тариф удалить нельзя', show_alert=True)
        await callback.message.answer(
            f"Тариф <b>{plan['title']}</b> используется:\n"
            f"Подписки: <b>{usage['subscriptions']}</b>\n"
            f"Платежи: <b>{usage['payments']}</b>\n"
            f"Бесплатные выдачи: <b>{usage['grants']}</b>\n\n"
            "Его можно выключить, чтобы скрыть из продажи."
        )
        return
    await callback.answer()
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text='🗑 Да, удалить', callback_data=f'admin:plandelete:confirm:{plan_id}')],
        [InlineKeyboardButton(text='← Отмена', callback_data=f'admin:plan:{plan_id}')],
    ])
    await callback.message.answer(f"⚠️ Удалить тариф <b>{plan['title']}</b>?\n\nЭто действие нельзя отменить.", reply_markup=markup)


@router.callback_query(F.data.startswith('admin:plandelete:confirm:'))
async def confirm_delete_plan(callback: CallbackQuery) -> None:
    if not runtime.admin(callback):
        await callback.answer('Нет доступа', show_alert=True)
        return
    plan_id = int(callback.data.rsplit(':', 1)[1])
    deleted = await delete_unused_plan(runtime.settings.db_path, plan_id)
    if not deleted:
        await callback.answer('Тариф уже используется или удалён', show_alert=True)
        return
    await callback.answer('Тариф удалён')
    await callback.message.answer('🗑 Тариф удалён.', reply_markup=admin_plans_menu(await list_plans(runtime.settings.db_path, active_only=False)))


class ServicePlanForm(StatesGroup):
    title = State()
    price = State()
    days = State()
    traffic = State()


@router.callback_query(F.data == 'admin:planadd_service')
async def start_service_plan(callback: CallbackQuery, state: FSMContext) -> None:
    if not runtime.admin(callback):
        await callback.answer('Нет доступа', show_alert=True)
        return
    await callback.answer()
    await state.set_state(ServicePlanForm.title)
    await callback.message.answer('🔒 Название служебного тарифа?\n\nОн не будет показываться пользователям в покупке.')


@router.message(ServicePlanForm.title)
async def service_plan_title(message: Message, state: FSMContext) -> None:
    if not runtime.admin(message):
        return
    await state.update_data(title=message.text or 'Служебный тариф')
    await state.set_state(ServicePlanForm.price)
    await message.answer('Цена в рублях? Можно 0, если тариф только для ручной выдачи.')


@router.message(ServicePlanForm.price)
async def service_plan_price(message: Message, state: FSMContext) -> None:
    if not runtime.admin(message):
        return
    try:
        price = int(message.text or '0')
    except ValueError:
        await message.answer('Нужна цифра. Да, опять эти скучные числа.')
        return
    await state.update_data(price=price)
    await state.set_state(ServicePlanForm.days)
    await message.answer('Срок в днях?')


@router.message(ServicePlanForm.days)
async def service_plan_days(message: Message, state: FSMContext) -> None:
    if not runtime.admin(message):
        return
    try:
        days = int(message.text or '0')
    except ValueError:
        await message.answer('Нужна цифра.')
        return
    await state.update_data(days=days)
    await state.set_state(ServicePlanForm.traffic)
    await message.answer('Трафик в ГБ?\n\n0 = безлимит.')


@router.message(ServicePlanForm.traffic)
async def service_plan_traffic(message: Message, state: FSMContext) -> None:
    if not runtime.admin(message):
        return
    try:
        traffic_gb = int(message.text or '0')
    except ValueError:
        await message.answer('Нужна цифра. 0 = безлимит.')
        return
    data = await state.get_data()
    title = data['title']
    price = int(data['price'])
    days = int(data['days'])
    slug = re.sub(r'[^a-z0-9]+', '-', f'service-{title}-{days}-{price}'.lower()).strip('-') or f'service-{days}'
    plan_id = await add_plan(runtime.settings.db_path, slug=slug, title=title, description='Служебный тариф. Не показывается пользователям.', duration_days=days, price_rub=price, traffic_gb=traffic_gb)
    await mark_plan_admin_only(runtime.settings.db_path, plan_id, True)
    await state.clear()
    traffic_text = 'безлимит' if traffic_gb == 0 else f'{traffic_gb} ГБ'
    await message.answer(
        f'✅ <b>Служебный тариф создан</b>\n\n'
        f'ID: <code>{plan_id}</code>\n'
        f'Название: <b>{title}</b>\n'
        f'Цена: <b>{price} ₽</b>\n'
        f'Срок: <b>{days} дн.</b>\n'
        f'Трафик: <b>{traffic_text}</b>\n'
        f'Показ в продаже: <b>нет</b>',
        reply_markup=admin_plan_menu(plan_id, True),
    )


class PublicPlanForm(StatesGroup):
    title = State()
    price = State()
    days = State()


@router.callback_query(F.data == 'admin:plans')
async def plans_home(callback: CallbackQuery, state: FSMContext) -> None:
    if not runtime.admin(callback):
        await callback.answer('Нет доступа', show_alert=True)
        return
    await callback.answer()
    await state.clear()
    await callback.message.answer('💰 <b>Тарифы</b>', reply_markup=admin_plans_menu(
        await list_plans(runtime.settings.db_path, active_only=False)))


@router.callback_query(F.data == 'admin:planadd')
async def start_public_plan(callback: CallbackQuery, state: FSMContext) -> None:
    if not runtime.admin(callback):
        await callback.answer('Нет доступа', show_alert=True)
        return
    await callback.answer()
    await state.clear()
    await state.set_state(PublicPlanForm.title)
    await callback.message.answer('Название тарифа?')


@router.message(PublicPlanForm.title)
async def public_plan_title(message: Message, state: FSMContext) -> None:
    if not runtime.admin(message):
        return
    title = (message.text or '').strip()
    if not title or len(title) > 32:
        await message.answer('Введите название от 1 до 32 символов.')
        return
    await state.update_data(title=title)
    await state.set_state(PublicPlanForm.price)
    await message.answer('Цена в рублях?')


@router.message(PublicPlanForm.price)
async def public_plan_price(message: Message, state: FSMContext) -> None:
    if not runtime.admin(message):
        return
    try:
        price = int(message.text or '')
        if not 0 <= price <= 2_147_483_647:
            raise ValueError
    except ValueError:
        await message.answer('Введите неотрицательную целую цену.')
        return
    await state.update_data(price=price)
    await state.set_state(PublicPlanForm.days)
    await message.answer('Срок в днях?')


@router.message(PublicPlanForm.days)
async def public_plan_days(message: Message, state: FSMContext) -> None:
    if not runtime.admin(message):
        return
    try:
        days = int(message.text or '')
        if not 1 <= days <= 36500:
            raise ValueError
    except ValueError:
        await message.answer('Введите целое число дней от 1 до 36500.')
        return
    data = await state.get_data()
    plan_id = await add_plan(runtime.settings.db_path, slug=f'plan-{uuid4().hex}',
                             title=data['title'], description='', duration_days=days, price_rub=data['price'])
    await state.clear()
    await message.answer('✅ Публичный тариф создан.')
    await show_plan_card(message, plan_id)
