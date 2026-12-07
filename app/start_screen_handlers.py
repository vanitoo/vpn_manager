from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message, User

from app import runtime
from app.subscription_state import blocked_user
from app.keyboards import main_menu
from app.start_content import DEFAULT_ACTIVE_TEXT, DEFAULT_GUEST_TEXT, get_start_content

router = Router()


async def render_start(message: Message, user: User) -> None:
    telegram_id = user.id
    await runtime.upsert_user(
        runtime.settings.db_path,
        telegram_id=telegram_id,
        username=user.username,
        full_name=user.full_name,
    )
    if await blocked_user(runtime.settings.db_path, telegram_id):
        await message.answer('Доступ заблокирован администратором.', reply_markup=main_menu(blocked=True))
        return
    subscription = await runtime.get_active_subscription(runtime.settings.db_path, telegram_id=telegram_id)
    trial_available = not subscription and not await runtime.has_used_trial(runtime.settings.db_path, telegram_id)
    cfg = await get_start_content(runtime.settings.db_path)

    if cfg.enabled:
        template = cfg.active_text if subscription else cfg.guest_text
    else:
        template = DEFAULT_ACTIVE_TEXT if subscription else DEFAULT_GUEST_TEXT
    expires = str(subscription.get('expires_at') or '')[:10] if subscription else ''
    try:
        text = template.replace('{expires}', expires)
    except Exception:
        text = template
    markup = main_menu(active=bool(subscription), trial_available=trial_available)

    if cfg.enabled and cfg.image_enabled and cfg.image_file_id:
        await message.answer_photo(photo=cfg.image_file_id, caption=text[:1024], reply_markup=markup)
    else:
        await message.answer(text[:4000], reply_markup=markup)


@router.message(CommandStart())
async def start(message: Message, state: FSMContext) -> None:
    if not message.from_user:
        return
    await state.clear()
    await render_start(message, message.from_user)


@router.callback_query(F.data == 'home')
async def home(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not callback.message:
        return
    await callback.answer()
    await state.clear()
    await render_start(callback.message, callback.from_user)
