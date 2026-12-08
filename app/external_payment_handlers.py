from __future__ import annotations

import logging
from html import escape

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice, Message, PreCheckoutQuery

from app import runtime
from app.admin_db import has_used_trial
from app.checkout import public_plan, create_stars_invoice, invoice_terms, record_unmatched_stars
from app.subscription_state import blocked_user
from app.db import add_payment, get_active_pending_payment, get_payment, get_plan_by_id, list_plans, upsert_user
from app.keyboards import after_purchase_menu, external_payment_menu, main_menu, plan_menu, plans_menu, payment_methods_menu
from app.payments import build_provider
from app.payment_reconcile import confirm_payment
from app.payments.base import PaymentProviderError

router = Router()
log = logging.getLogger(__name__)
SUPPORTED_LOCAL_PROVIDERS = {'stars', 'yookassa', 'cryptomus'}


def payment_methods_keyboard(plan_id: int) -> InlineKeyboardMarkup:
    providers = [p for p in runtime.settings.payment_providers if p in SUPPORTED_LOCAL_PROVIDERS]
    return payment_methods_menu(plan_id, providers)


@router.callback_query(F.data.regexp(r'^buy:[0-9]+$'))
async def choose_payment(callback: CallbackQuery) -> None:
    await callback.answer()
    plan_id = int(callback.data.split(':', 1)[1])
    if await blocked_user(runtime.settings.db_path, callback.from_user.id):
        await callback.message.answer('Доступ заблокирован.', reply_markup=main_menu(blocked=True))
        return
    plan = await get_plan_by_id(runtime.settings.db_path, plan_id)
    if not public_plan(plan):
        await callback.message.answer('Тариф недоступен.', reply_markup=main_menu())
        return
    if not any(p in SUPPORTED_LOCAL_PROVIDERS for p in runtime.settings.payment_providers):
        await callback.message.answer('Оплата временно недоступна. Обратитесь в поддержку.', reply_markup=main_menu())
        return
    await callback.message.answer(
        f"<b>{escape(plan['title'])}</b> · {plan['duration_days']} дней · {plan['price_rub']} ₽\n\nВыберите способ оплаты:",
        reply_markup=payment_methods_keyboard(plan_id))


@router.callback_query(F.data == 'trial')
async def activate_trial(callback: CallbackQuery) -> None:
    await callback.answer('Создаю тестовый доступ')
    if await blocked_user(runtime.settings.db_path, callback.from_user.id):
        await callback.message.answer('Доступ заблокирован. Обратитесь в поддержку.')
        return
    if await has_used_trial(runtime.settings.db_path, callback.from_user.id):
        await callback.message.answer('Тестовый доступ уже использован.')
        return
    plans = [p for p in await list_plans(runtime.settings.db_path, active_only=True) if public_plan(p)]
    if not plans:
        await callback.message.answer('Нет активного тарифа для тестового доступа.')
        return
    user = await upsert_user(runtime.settings.db_path, telegram_id=callback.from_user.id, username=callback.from_user.username, full_name=callback.from_user.full_name)
    plan = {**plans[0], 'duration_days': runtime.TRIAL_DAYS}
    try:
        subscription = await runtime.provision(user, callback.from_user.id, plan, True)
    except Exception:
        log.exception('Trial activation did not complete')
        await callback.message.answer('Не удалось подтвердить тестовый доступ. Проверьте «Мой VPN» или обратитесь в поддержку.')
        return
    url = subscription.get('subscription_url') or ''
    await callback.message.answer(
        '🎁 <b>Тестовый доступ на 24 часа активирован.</b>\n\nНажмите кнопку ниже, чтобы открыть VPN-подписку.',
        reply_markup=after_purchase_menu(url),
    )


@router.message(F.successful_payment)
async def stars_paid(message: Message) -> None:
    payment = message.successful_payment
    payload = payment.invoice_payload
    plan = await invoice_terms(runtime.settings.db_path, payload, message.from_user.id,
                               payment.currency, payment.total_amount)
    # Already-paid legacy invoices must remain recoverable after upgrading.
    if plan is None and payload.startswith('vpn:') and payload[4:].isdigit():
        legacy = await get_plan_by_id(runtime.settings.db_path, int(payload[4:]))
        if (legacy and legacy.get('is_public', 1) and payment.currency == 'XTR'
                and runtime.stars(legacy['price_rub']) == payment.total_amount):
            plan = legacy
    if plan is None:
        await record_unmatched_stars(runtime.settings.db_path, payment.telegram_payment_charge_id,
                                     message.from_user.id, payload, payment.currency, payment.total_amount)
        log.error('Paid Stars invoice requires manual review: telegram_id=%s', message.from_user.id)
        await message.answer('Оплата получена, но счёт требует проверки специалистом.')
        for admin_id in runtime.settings.admin_ids:
            try:
                await message.bot.send_message(admin_id, f'⚠️ Платёж Stars требует проверки. Telegram ID: {message.from_user.id}')
            except Exception:
                log.exception('Could not notify administrator about unmatched payment')
        return
    user = await upsert_user(runtime.settings.db_path, telegram_id=message.from_user.id, username=message.from_user.username, full_name=message.from_user.full_name)
    try:
        subscription = await runtime.provision(user, message.from_user.id, plan,
                                               charge=message.successful_payment.telegram_payment_charge_id)
    except Exception:
        log.exception('Could not complete Stars grant')
        await message.answer('Оплата получена. Доступ пока не подтверждён. Проверьте раздел «Мой VPN».')
        return
    if subscription is None:
        await message.answer('Этот платёж уже обработан.')
        return
    url = subscription.get('subscription_url') or ''
    await message.answer(
        '✅ <b>Оплата получена. VPN активирован.</b>\n\nНажмите кнопку ниже, чтобы открыть VPN-подписку.',
        reply_markup=after_purchase_menu(url),
    )


@router.callback_query(F.data.startswith('pay:yookassa:') | F.data.startswith('pay:cryptomus:'))
async def create_external_payment(callback: CallbackQuery) -> None:
    await callback.answer('Создаю платёж')
    if await blocked_user(runtime.settings.db_path, callback.from_user.id):
        await callback.message.answer('Доступ заблокирован. Обратитесь в поддержку.')
        return
    _, provider_name, plan_id_raw = callback.data.split(':', 2)
    plan_id = int(plan_id_raw)
    plan = await get_plan_by_id(runtime.settings.db_path, plan_id)
    if not public_plan(plan) or provider_name not in runtime.settings.payment_providers:
        await callback.message.answer('Тариф не найден или отключён.')
        return
    provider = build_provider(provider_name, runtime.settings)
    if not provider.is_configured:
        await callback.message.answer(f'Способ оплаты {provider_name} включён, но реквизиты не настроены в .env.')
        return
    user = await upsert_user(runtime.settings.db_path, telegram_id=callback.from_user.id, username=callback.from_user.username, full_name=callback.from_user.full_name)
    pending = await get_active_pending_payment(runtime.settings.db_path, telegram_id=callback.from_user.id, plan_id=plan_id, ttl_minutes=runtime.settings.pending_payment_ttl_minutes)
    if pending and pending.get('provider') == provider_name and pending.get('payment_url'):
        await callback.message.answer('У вас уже есть незавершённый платёж.', reply_markup=external_payment_menu(int(pending['id']), pending['payment_url'], plan_id))
        return
    receipt_customer = {'email': runtime.settings.receipt_fallback_email} if provider_name == 'yookassa' and runtime.settings.receipt_fallback_email else None
    try:
        created = await provider.create_payment(
            amount_rub=int(plan['price_rub']),
            description=f"VPN: {plan['title']} на {plan['duration_days']} дней",
            return_url=runtime.settings.yookassa_return_url if provider_name == 'yookassa' else runtime.settings.cryptomus_return_url,
            metadata={'telegram_id': callback.from_user.id, 'plan_id': plan_id, 'user_id': user['id']},
            receipt_customer=receipt_customer,
        )
    except PaymentProviderError as exc:
        log.exception('Payment create failed: provider=%s', provider_name)
        await callback.message.answer('Не удалось создать платёж. Попробуйте позже.')
        return
    payment_id = await add_payment(
        runtime.settings.db_path, provider=provider_name, provider_payment_id=created.provider_payment_id,
        user_id=int(user['id']), telegram_id=callback.from_user.id, plan_id=plan_id,
        amount_rub=int(plan['price_rub']), currency=runtime.settings.cryptomus_currency if provider_name == 'cryptomus' else 'RUB', status='pending',
        payment_url=created.payment_url, payload=created.raw, plan_terms=plan,
    )
    await callback.message.answer(
        f"💳 <b>{escape(plan['title'])}</b>\n\nСумма: <b>{plan['price_rub']} ₽</b>\nОплата проверяется автоматически. При необходимости нажмите «Проверить оплату».",
        reply_markup=external_payment_menu(payment_id, created.payment_url, plan_id),
    )


@router.callback_query(F.data.startswith('epay:check:'))
async def check_external_payment(callback: CallbackQuery) -> None:
    await callback.answer('Проверяю оплату')
    payment_id = int(callback.data.rsplit(':', 1)[1])
    payment = await get_payment(runtime.settings.db_path, payment_id)
    if not payment or int(payment['telegram_id']) != callback.from_user.id:
        await callback.message.answer('Платёж не найден.')
        return
    if payment.get('subscription_id'):
        await callback.message.answer('✅ Этот платёж уже обработан.', reply_markup=after_purchase_menu())
        return
    try:
        outcome, subscription = await confirm_payment(payment_id)
    except Exception:
        log.exception('Could not check payment %s', payment_id)
        await callback.message.answer('Проверка временно недоступна. Попробуйте позже.',
                                      reply_markup=external_payment_menu(payment_id, payment['payment_url'], payment['plan_id']))
        return
    if outcome == 'pending':
        await callback.message.answer('Оплата пока не подтверждена.',
                                      reply_markup=external_payment_menu(payment_id, payment['payment_url'], payment['plan_id']))
        return
    if outcome == 'canceled':
        await callback.message.answer('Счёт отменён. Откройте тарифы и создайте новый платёж.', reply_markup=after_purchase_menu())
        return
    if outcome == 'already':
        await callback.message.answer('✅ Этот платёж уже обработан.', reply_markup=after_purchase_menu())
        return
    if outcome == 'confirmed':
        await callback.message.answer('Оплата подтверждена. Активация ещё выполняется. Повторно платить не нужно.', reply_markup=after_purchase_menu())
        return
    if outcome != 'paid':
        await callback.message.answer('Платёж требует проверки. Обратитесь в поддержку.', reply_markup=after_purchase_menu())
        return
    plan = await get_plan_by_id(runtime.settings.db_path, payment['plan_id'])
    url = subscription.get('subscription_url') or ''
    await callback.message.answer(
        '✅ <b>Оплата подтверждена. VPN активирован.</b>\n\n'
        f"Доступ до: <b>{subscription['expires_at'][:16]}</b>\n\n"
        'Нажмите кнопку ниже, чтобы открыть подписку.',
        reply_markup=after_purchase_menu(url),
    )
    if runtime.settings.admin_notify_purchases:
        for admin_id in runtime.settings.admin_ids:
            try:
                await callback.bot.send_message(admin_id, f"💰 Оплата {payment['provider']}\nПользователь: <code>{callback.from_user.id}</code>\nТариф: <b>{plan['title']}</b>\nСумма: <b>{payment['amount_rub']} ₽</b>")
            except Exception:
                log.exception('Cannot notify admin %s about purchase', admin_id)


@router.callback_query(F.data.regexp(r'^pay:stars:[0-9]+$'))
async def stars_invoice(c: CallbackQuery, bot: Bot) -> None:
    await c.answer()
    plan = await get_plan_by_id(runtime.settings.db_path, int(c.data.split(':')[2]))
    if await blocked_user(runtime.settings.db_path, c.from_user.id):
        await c.message.answer('Доступ заблокирован. Обратитесь в поддержку.')
        return
    if 'stars' not in runtime.settings.payment_providers or not public_plan(plan):
        await c.message.answer('Оплата этого тарифа недоступна.')
        return
    amount = runtime.stars(plan['price_rub'])
    payload = await create_stars_invoice(runtime.settings.db_path, c.from_user.id, plan, amount,
                                         runtime.settings.pending_payment_ttl_minutes)
    await bot.send_invoice(chat_id=c.from_user.id, title=plan['title'],
                           description=f"VPN на {plan['duration_days']} дней", payload=payload,
                           provider_token='', currency='XTR', prices=[LabeledPrice(label=plan['title'], amount=amount)])


@router.pre_checkout_query()
async def stars_pre_checkout(q: PreCheckoutQuery) -> None:
    valid = await invoice_terms(runtime.settings.db_path, q.invoice_payload, q.from_user.id,
                                q.currency, q.total_amount, checkout=True)
    if valid and 'stars' in runtime.settings.payment_providers:
        await q.answer(ok=True)
    else:
        await q.answer(ok=False, error_message='Счёт устарел. Выберите тариф и создайте новый счёт.')


async def render_plans(message: Message, telegram_id: int) -> None:
    if await blocked_user(runtime.settings.db_path, telegram_id):
        await message.answer('Доступ заблокирован администратором.', reply_markup=main_menu(blocked=True))
        return
    plans = [p for p in await list_plans(runtime.settings.db_path, active_only=True) if public_plan(p)]
    await message.answer('🛡 <b>Тарифы</b>' if plans else 'Доступных тарифов пока нет.', reply_markup=plans_menu(plans))


@router.message(Command('plans'))
async def plans_command(message: Message, state: FSMContext) -> None:
    if message.from_user:
        await state.clear()
        await render_plans(message, message.from_user.id)


@router.callback_query(F.data == 'plans')
async def plans_callback(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await state.clear()
    await render_plans(callback.message, callback.from_user.id)


@router.callback_query(F.data.regexp(r'^plan:[0-9]+$'))
async def plan_details(callback: CallbackQuery) -> None:
    await callback.answer()
    if await blocked_user(runtime.settings.db_path, callback.from_user.id):
        await callback.message.answer('Доступ заблокирован администратором.', reply_markup=main_menu(blocked=True))
        return
    plan = await get_plan_by_id(runtime.settings.db_path, int(callback.data.split(':')[1]))
    if not public_plan(plan):
        await callback.message.answer('Тариф недоступен.')
        await render_plans(callback.message, callback.from_user.id)
        return
    await callback.message.answer(
        f"<b>{escape(plan['title'])}</b>\n\n{escape(plan['description'] or '')}\n\n"
        f"📅 {plan['duration_days']} дней\n💳 <b>{plan['price_rub']} ₽</b> · {runtime.stars(plan['price_rub'])} ⭐",
        reply_markup=plan_menu(plan['id']))
