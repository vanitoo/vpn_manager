import asyncio
import logging
import time
from html import escape

import aiosqlite

from app.remnawave import RemnawaveClient

log = logging.getLogger(__name__)


def connected(node):
    if node.get('isDisabled') or str(node.get('status', '')).lower() == 'disabled':
        return None
    for field in ('isConnected', 'isOnline', 'status'):
        value = str(node.get(field, '')).lower()
        if value in {'true', 'online', 'connected', 'running', 'active'}:
            return True
        if value in {'false', 'offline', 'disconnected', 'stopped'}:
            return False
    return None


async def snapshot(client):
    _, data = await client._request('GET', '/api/nodes', expected_status=(200,))
    rows = data.get('response', data) if isinstance(data, dict) else data
    if isinstance(rows, dict):
        rows = next((rows[k] for k in ('nodes', 'items', 'data', 'records') if isinstance(rows.get(k), list)), None)
    if not isinstance(rows, list):
        raise ValueError('Unexpected Remnawave node list')
    result = {}
    for node in rows:
        key = node.get('uuid') or node.get('id')
        if key is not None:
            result[f'node:{key}'] = (str(node.get('name') or node.get('address') or key), connected(node))
    return result


async def check(bot, settings, client, now):
    try:
        states = await snapshot(client)
        panel_ok = True
    except Exception:
        log.warning('Remnawave node list unavailable', exc_info=True)
        states = {}
        panel_ok = False
    states['panel'] = ('Панель Remnawave', panel_ok)
    async with aiosqlite.connect(settings.db_path) as db:
        previous = await db.execute_fetchall('SELECT source,admin,since,sent FROM node_incidents')
        incidents = {(source, admin): (since, sent) for source, admin, since, sent in previous}
        for source, admin, since, sent in previous:
            if source not in states and (panel_ok or not sent):
                await db.execute('DELETE FROM node_incidents WHERE source=? AND admin=?', (source, admin))
        await db.commit()
        for source, (name, online) in states.items():
            for admin in settings.admin_ids:
                since, sent = incidents.get((source, admin), (now, False))
                args = (source, admin)
                if online is False:
                    await db.execute('INSERT OR IGNORE INTO node_incidents(source,admin,since) VALUES (?,?,?)',
                                     (*args, since))
                    await db.commit()
                    if sent or now - since < settings.node_alert_minutes * 60:
                        continue
                    status = '🔴 Нет связи'
                elif online and sent:
                    status = '🟢 Связь восстановлена'
                else:
                    if args in incidents:
                        await db.execute('DELETE FROM node_incidents WHERE source=? AND admin=?', args)
                        await db.commit()
                    continue
                try:
                    await bot.send_message(admin, f'{status}: <b>{escape(name)}</b>\nДлительность сбоя: {(now-since)//60} мин.')
                except Exception:
                    log.exception('Could not send %s alert to %s', source, admin)
                    continue
                if online:
                    await db.execute('DELETE FROM node_incidents WHERE source=? AND admin=?', args)
                else:
                    await db.execute('UPDATE node_incidents SET sent=1 WHERE source=? AND admin=?', args)
                await db.commit()


async def monitor_loop(bot, settings):
    client = RemnawaveClient(settings)
    while True:
        try:
            await check(bot, settings, client, int(time.time()))
        except Exception:
            log.exception('Node monitor iteration failed')
        await asyncio.sleep(60)
