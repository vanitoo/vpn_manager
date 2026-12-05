from aiogram import BaseMiddleware
from aiogram.enums import ChatType
from aiogram.types import CallbackQuery, Message

from app import runtime


def is_private_admin(event: CallbackQuery | Message) -> bool:
    message = event.message if isinstance(event, CallbackQuery) else event
    return bool(
        event.from_user and message and message.chat.type == ChatType.PRIVATE
        and event.from_user.id in runtime.settings.admin_ids
    )


class AccessControlMiddleware(BaseMiddleware):
    """Reject unauthorized callbacks before any menu or service mutation."""

    async def __call__(self, handler, event, data):
        if isinstance(event, CallbackQuery):
            private = event.message and event.message.chat.type == ChatType.PRIVATE
            administrative = (event.data or '').startswith(('admin:', 'friendok:'))
            if not private:
                await event.answer('Откройте личный чат с ботом.', show_alert=True)
                return
            if administrative and not is_private_admin(event):
                await event.answer('Нет доступа', show_alert=True)
                return
        elif isinstance(event, Message):
            command = (event.text or '').split(maxsplit=1)
            if command and command[0].split('@', 1)[0] in {'/admin', '/backup'}:
                if not is_private_admin(event):
                    return
            # VPN subscription links and payment actions belong in private chats.
            if event.chat.type != ChatType.PRIVATE and command and command[0].split('@', 1)[0] in {'/start', '/vpn', '/plans'}:
                return
        return await handler(event, data)
