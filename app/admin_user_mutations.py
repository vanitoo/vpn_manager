from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import aiosqlite
from aiogram import F, Router
from aiogram.types import CallbackQuery

from app import runtime
from app.admin_db import (
    get_active_access_grant,
)
from app.admin_remna_handlers import PENDING_ACTIONS, remna_user_menu
from app.keyboards import admin_user_menu
from app.remna_admin import remna_users
from app.remnawave import RemnawaveClient
from app.subscription_state import user_lock, supersede_current, is_blocked

router = Router()


def esc(value: Any) -> str:
    return str(value or '').replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def remote_ref(row: dict[str, Any]) -> str:
    return str(row.get('id') or row.get('uuid') or '')


def remote_tg(row: dict[str, Any]) -> int | None:
    raw = row.get('telegramId') or row.get('telegram_id')
    try:
        if raw not in (None, ''):
            return int(raw)
    except (TypeError, ValueError):
        pass
    for value in (row.get('email'), row.get('username')):
        match = re.search(r'tg(\d+)@', str(value or ''), flags=re.I)
        if match:
            return int(match.group(1))
    return None


def remote_expire(row: dict[str, Any]) -> float:
    value = row.get('expireAt') or row.get('expiresAt') or row.get('expire_at')
    if not value:
        return 0.0
    try:
        dt = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def remote_rank(row: dict[str, Any]) -> tuple[float, int]:
    try:
        numeric_id = int(row.get('id') or 0)
    except (TypeError, ValueError):
        numeric_id = 0
    return remote_expire(row), numeric_id


def squad_ids(row: dict[str, Any]) -> set[str]:
    result: set[str] = set()
    values = row.get('activeInternalSquads') or row.get('internalSquads') or []
    if isinstance(values, dict):
        values = values.get('squads') or values.get('items') or []
    if not isinstance(values, list):
        values = [values]
    for item in values:
        if isinstance(item, dict):
            value = item.get('uuid') or item.get('id') or item.get('squadUuid')
        else:
            value = item
        if value not in (None, ''):
            result.add(str(value))
    return result


async def latest_local_subscription(telegram_id: int) -> dict[str, Any] | None:
    async with aiosqlite.connect(runtime.settings.db_path) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            '''
            SELECT id, telegram_id, status, expires_at, remnawave_user_id
            FROM subscriptions
            WHERE telegram_id=?
            ORDER BY id DESC
            LIMIT 1
            ''',
            (telegram_id,),
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def set_local_blocked(telegram_id: int) -> int:
    ts = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(runtime.settings.db_path) as db:
        await db.execute('INSERT OR IGNORE INTO user_blocks VALUES (?,?)', (telegram_id, ts))
        cur = await db.execute(
            "UPDATE subscriptions SET status='blocked', updated_at=? WHERE telegram_id=? AND status IN ('active','disabled','limited','expired')",
            (ts, telegram_id),
        )
        await db.commit()
        return int(cur.rowcount or 0)


async def set_local_active(telegram_id: int) -> int:
    ts = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(runtime.settings.db_path) as db:
        cur = await db.execute("""
            UPDATE subscriptions SET status='active', updated_at=?
            WHERE id=(SELECT id FROM subscriptions WHERE telegram_id=? AND status IN ('blocked','disabled','limited','expired')
                      ORDER BY julianday(expires_at) DESC,id DESC LIMIT 1)
        """, (ts, telegram_id))
        if cur.rowcount:
            await supersede_current(db, telegram_id, ts, keep_id=(await db.execute_fetchall(
                "SELECT id FROM subscriptions WHERE telegram_id=? AND status='active' ORDER BY id DESC LIMIT 1",
                (telegram_id,)))[0][0])
        await db.execute('DELETE FROM user_blocks WHERE telegram_id=?', (telegram_id,))
        await db.commit()
        return int(cur.rowcount or 0)


async def all_remote_users(client: RemnawaveClient) -> list[dict[str, Any]]:
    return await remna_users(client, limit=3000)


async def remote_by_ref(client: RemnawaveClient, user_ref: str) -> dict[str, Any] | None:
    for row in await all_remote_users(client):
        if remote_ref(row) == str(user_ref):
            return row
    return None


async def remote_action(client: RemnawaveClient, user_ref: str, action: str) -> None:
    if action not in {'disable', 'enable'}:
        raise ValueError(f'Unsupported Remnawave user action: {action}')
    major = await client.api_major()
    if major >= 3:
        try:
            path_ref = str(int(user_ref))
        except (TypeError, ValueError) as exc:
            raise RuntimeError(f'Remnawave v3 requires numeric user id, got {user_ref!r}') from exc
    else:
        path_ref = str(user_ref)
    await client._request(  # noqa: SLF001 - centralized compatibility client request wrapper
        'POST',
        f'/api/users/{path_ref}/actions/{action}',
        expected_status=(200, 201, 204),
    )


async def verify_remote_status(
    client: RemnawaveClient,
    user_ref: str,
    expected: str,
    *,
    attempts: int = 4,
) -> dict[str, Any]:
    expected = expected.upper()
    last: dict[str, Any] | None = None
    for attempt in range(attempts):
        last = await remote_by_ref(client, user_ref)
        if last and str(last.get('status') or '').upper() == expected:
            return last
        if attempt + 1 < attempts:
            await asyncio.sleep(0.35)
    actual = str((last or {}).get('status') or 'NOT_FOUND')
    raise RuntimeError(f'Remnawave verification failed for user {user_ref}: expected {expected}, got {actual}')


async def exact_remote_refs_for_telegram(
    client: RemnawaveClient,
    telegram_id: int,
    preferred_ref: str = '',
) -> tuple[list[str], list[dict[str, Any]]]:
    rows = await all_remote_users(client)
    exact = [row for row in rows if RemnawaveClient.owns_user(row, telegram_id)]
    refs = [remote_ref(row) for row in exact if remote_ref(row)]
    if preferred_ref and preferred_ref not in refs:
        if any(remote_ref(row) == preferred_ref and RemnawaveClient.owns_user(row, telegram_id) for row in rows):
            refs.append(preferred_ref)
    return list(dict.fromkeys(refs)), exact


async def choose_primary_ref(
    client: RemnawaveClient,
    telegram_id: int,
    preferred_ref: str = '',
) -> str:
    rows = await all_remote_users(client)
    if preferred_ref and any(remote_ref(row) == preferred_ref and RemnawaveClient.owns_user(row, telegram_id) for row in rows):
        return preferred_ref
    exact = [row for row in rows if RemnawaveClient.owns_user(row, telegram_id) and remote_ref(row)]
    if not exact:
        return ''
    return remote_ref(max(exact, key=remote_rank))


async def change_linked_access(telegram_id: int, *, enable: bool, preferred_ref: str = ''):
    """Serialize administrative changes with purchases and background retries."""
    async with user_lock(telegram_id):
        local = await latest_local_subscription(telegram_id)
        preferred_ref = preferred_ref or str((local or {}).get('remnawave_user_id') or '')
        client = RemnawaveClient(runtime.settings)
        if not enable:
            # Persist the block intent before contacting the panel. If the panel fails,
            # the bot must still refuse any new grants.
            changed = await set_local_blocked(telegram_id)
            refs, _ = await exact_remote_refs_for_telegram(client, telegram_id, preferred_ref)
            if preferred_ref and not refs:
                raise RuntimeError('Связанный пользователь Remnawave не найден')
            for ref in refs:
                await remote_action(client, ref, 'disable')
                await verify_remote_status(client, ref, 'DISABLED')
            return changed, refs

        ref = await choose_primary_ref(client, telegram_id, preferred_ref)
        if preferred_ref and not ref:
            raise RuntimeError('Связанный пользователь Remnawave не найден')
        if ref:
            await remote_action(client, ref, 'enable')
            await verify_remote_status(client, ref, 'ACTIVE')
        return await set_local_active(telegram_id), [ref] if ref else []


async def linked_access_callback(callback: CallbackQuery, *, enable: bool):
    if not runtime.admin(callback):
        await callback.answer('Нет доступа', show_alert=True)
        return
    telegram_id = int(callback.data.rsplit(':', 1)[1])
    await callback.answer('Активирую…' if enable else 'Блокирую…')
    try:
        changed, refs = await change_linked_access(telegram_id, enable=enable)
    except Exception as exc:
        note = 'Блокировка Bot сохраняется до подтверждения активации.' if enable else 'Bot заблокирован, отключение в Remnawave пока не подтверждено. Повторите блокировку.'
        await callback.message.answer(f'⚠️ {note}\n<code>{esc(str(exc))[:1200]}</code>')
        return
    await callback.message.answer(
        f"{'✅ Активирован' if enable else '🚫 Заблокирован'}: <code>{telegram_id}</code>\n"
        f"Remnawave: {len(refs)} записей; SQLite: {changed}",
        reply_markup=admin_user_menu(telegram_id, enable))


@router.callback_query(F.data.startswith('admin:block:'))
async def block_linked_user(callback: CallbackQuery):
    await linked_access_callback(callback, enable=False)


@router.callback_query(F.data.startswith('admin:activate:'))
async def activate_linked_user(callback: CallbackQuery):
    await linked_access_callback(callback, enable=True)


async def direct_access_callback(callback: CallbackQuery, *, enable: bool):
    if not runtime.admin(callback):
        await callback.answer('Нет доступа', show_alert=True)
        return
    user_ref = callback.data.split(':', 3)[3]
    await callback.answer('Активирую…' if enable else 'Блокирую…')
    client = RemnawaveClient(runtime.settings)
    try:
        row = await remote_by_ref(client, user_ref)
        if not row:
            raise RuntimeError('Пользователь Remnawave не найден')
        tg = remote_tg(row)
        if tg:
            if not RemnawaveClient.owns_user(row, tg):
                raise RuntimeError('Конфликт идентификаторов')
            await change_linked_access(tg, enable=enable, preferred_ref=user_ref)
        else:
            await remote_action(client, user_ref, 'enable' if enable else 'disable')
            await verify_remote_status(client, user_ref, 'ACTIVE' if enable else 'DISABLED')
    except Exception as exc:
        await callback.message.answer(f'⚠️ Операция не подтверждена: <code>{esc(str(exc))[:1200]}</code>')
        return
    await callback.message.answer('✅ Пользователь активирован.' if enable else '🚫 Пользователь заблокирован.',
                                  reply_markup=remna_user_menu(user_ref))


@router.callback_query(F.data.startswith('admin:remna:block:'))
async def block_direct_remna_user(callback: CallbackQuery):
    await direct_access_callback(callback, enable=False)


@router.callback_query(F.data.startswith('admin:remna:activate:'))
async def activate_direct_remna_user(callback: CallbackQuery):
    await direct_access_callback(callback, enable=True)


@router.callback_query(F.data.startswith('admin:remna:set_squad:'))
async def set_direct_remna_squad(callback: CallbackQuery) -> None:
    if not runtime.admin(callback):
        await callback.answer('Нет доступа', show_alert=True)
        return
    key = callback.data.split(':', 3)[3]
    user_ref, squad_id = PENDING_ACTIONS.pop(key, ('', ''))
    if not user_ref or not squad_id:
        await callback.answer('Действие устарело', show_alert=True)
        return
    await callback.answer('Меняю squad в Remnawave…')
    client = RemnawaveClient(runtime.settings)
    try:
        await client.patch_user(user_ref, {'activeInternalSquads': [squad_id]})
        row = await remote_by_ref(client, user_ref)
        if not row or squad_id not in squad_ids(row):
            raise RuntimeError('Remnawave не подтвердил новый Internal Squad после PATCH')
    except Exception as exc:
        await callback.message.answer(f'❌ Ошибка смены squad: <code>{esc(type(exc).__name__ + ": " + str(exc))[:1400]}</code>')
        return
    await callback.message.answer(
        f'✅ Squad изменён и проверен в Remnawave.\n<code>{esc(squad_id)}</code>\n\n'
        'Статус пользователя при смене squad теперь не меняется.',
        reply_markup=remna_user_menu(user_ref),
    )


async def revoke_friend(telegram_id: int):
    db_path = runtime.settings.db_path
    async with user_lock(telegram_id), aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        now = datetime.now(timezone.utc)
        pending = await db.execute_fetchall('SELECT * FROM friend_revocations WHERE telegram_id=?', (telegram_id,))
        grant = await get_active_access_grant(db_path, telegram_id)
        if not pending and not grant:
            return None
        if not pending and await db.execute_fetchall(
            'SELECT 1 FROM provision_queue WHERE telegram_id=? AND target IS NOT NULL', (telegram_id,)
        ):
            raise RuntimeError('Сначала дождитесь завершения предыдущей операции выдачи')
        client = RemnawaveClient(runtime.settings)
        ref = str(pending[0]['remote_ref'] if pending else grant['remnawave_user_id'])
        remote = await remote_by_ref(client, ref)
        if not remote or not RemnawaveClient.owns_user(remote, telegram_id):
            raise RuntimeError('Remnawave ownership could not be verified')
        if pending:
            target = datetime.fromisoformat(pending[0]['target'])
        else:
            gifts = await db.execute_fetchall("""
                SELECT s.starts_at,s.expires_at FROM access_grants g
                JOIN subscriptions s ON s.id=g.subscription_id
                WHERE g.telegram_id=? AND g.kind='friend' AND g.status IN ('active','superseded')
            """, (telegram_id,))
            remaining = timedelta()
            for gift in gifts:
                start = datetime.fromisoformat(gift['starts_at'])
                end = datetime.fromisoformat(gift['expires_at'])
                remaining += max(timedelta(), end-max(now,start))
            if not remote_expire(remote):
                raise RuntimeError('Не удалось получить срок Remnawave')
            target = max(now, datetime.fromtimestamp(remote_expire(remote), timezone.utc)-remaining)
            await db.execute('INSERT INTO friend_revocations VALUES (?,?,?)', (telegram_id,target.isoformat(),ref))
            await db.commit()
        if target <= now:
            await remote_action(client, ref, 'disable')
            await verify_remote_status(client, ref, 'DISABLED')
        await client.patch_user(ref, {'expireAt': client._to_iso(target)})
        confirmed = await remote_by_ref(client, ref)
        if not confirmed or abs(remote_expire(confirmed)-target.timestamp()) > 1:
            raise RuntimeError('Remnawave не подтвердил новый срок')
        ts = now.isoformat()
        current = await db.execute_fetchall("""
            SELECT id FROM subscriptions WHERE telegram_id=? AND status IN ('active','blocked','superseded')
            AND id NOT IN (SELECT subscription_id FROM access_grants WHERE telegram_id=? AND kind='friend')
            ORDER BY julianday(expires_at) DESC,id DESC LIMIT 1
        """, (telegram_id,telegram_id))
        await db.execute("""
            UPDATE subscriptions SET status='revoked',updated_at=? WHERE id IN
            (SELECT subscription_id FROM access_grants WHERE telegram_id=? AND kind='friend' AND status IN ('active','superseded'))
        """, (ts,telegram_id))
        await db.execute("""
            UPDATE access_grants SET status='revoked',revoked_at=?
            WHERE telegram_id=? AND kind='friend' AND status IN ('active','superseded')
        """, (ts,telegram_id))
        if target > now and (current or grant):
            sid = current[0]['id'] if current else grant['subscription_id']
            await supersede_current(db, telegram_id, ts, keep_id=sid)
            status = 'blocked' if await is_blocked(db, telegram_id) else 'active'
            await db.execute('UPDATE subscriptions SET status=?,expires_at=?,updated_at=? WHERE id=?',
                             (status,target.isoformat(),ts,sid))
        else:
            await supersede_current(db, telegram_id, ts)
        await db.execute('DELETE FROM friend_revocations WHERE telegram_id=?', (telegram_id,))
        await db.commit()
        return target


@router.callback_query(F.data.startswith('admin:friend:revoke:'))
async def revoke_friend_access_safely(callback: CallbackQuery):
    if not runtime.admin(callback):
        await callback.answer('Нет доступа', show_alert=True)
        return
    telegram_id = int(callback.data.rsplit(':', 1)[1])
    await callback.answer('Отзываю бесплатный доступ…')
    try:
        target = await revoke_friend(telegram_id)
    except Exception as exc:
        await callback.message.answer(f'⚠️ Отзыв не подтверждён. Повторите операцию. <code>{esc(str(exc))[:1200]}</code>',
                                      reply_markup=admin_user_menu(telegram_id, True, True))
        return
    if target is None:
        await callback.message.answer('Активная бесплатная выдача не найдена.')
        return
    await callback.message.answer(f'✅ Бесплатные дни отозваны. Доступ до <b>{target.isoformat()[:16]}</b>.',
                                  reply_markup=admin_user_menu(telegram_id,target>datetime.now(timezone.utc),False))
