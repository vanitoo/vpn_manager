from __future__ import annotations

import logging
import re
import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote, urlencode

import aiohttp
from aiohttp import BasicAuth

from app.config import Settings

log = logging.getLogger(__name__)

_SENSITIVE_LOG_KEYS = {
    'authorization', 'cookie', 'password', 'token', 'secret', 'secretkey',
    'apikey', 'accesstoken', 'refreshtoken', 'jwt', 'pubkey', 'sslcert',
    'subscriptionurl', 'subscription_url', 'suburl', 'shortuuid',
    'short_uuid', 'trojanpassword', 'sspassword', 'vlessuuid',
}


def _log_key(value: Any) -> str:
    return re.sub(r'[^a-z0-9_]', '', str(value).lower())


def _redact_for_log(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: '***REDACTED***' if _log_key(key) in _SENSITIVE_LOG_KEYS else _redact_for_log(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_for_log(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_for_log(item) for item in value)
    return value


def _response_summary(data: Any) -> str:
    payload = data.get('response', data) if isinstance(data, dict) else data
    if isinstance(payload, dict):
        parts = []
        if isinstance(payload.get('total'), (int, float)):
            parts.append(f"total={payload['total']}")
        for key in ('users', 'nodes', 'internalSquads', 'squads', 'items', 'data'):
            if isinstance(payload.get(key), list):
                parts.append(f'{key}={len(payload[key])}')
        if payload.get('nextCursor') is not None:
            parts.append('cursor=yes')
        return ' '.join(parts) or f'fields={len(payload)}'
    if isinstance(payload, list):
        return f'items={len(payload)}'
    return f'type={type(payload).__name__}'


_panel_session: ContextVar[aiohttp.ClientSession | None] = ContextVar('panel_session', default=None)


@asynccontextmanager
async def panel_http_session():
    """Own the connection pool for this bot run and its child tasks."""
    existing = _panel_session.get()
    if existing is not None:
        yield existing
        return

    # The monitor polls every minute. Keep idle connections across two polls.
    connector = aiohttp.TCPConnector(keepalive_timeout=90)
    async with aiohttp.ClientSession(connector=connector, cookie_jar=aiohttp.DummyCookieJar()) as session:
        token = _panel_session.set(session)
        try:
            yield session
        finally:
            _panel_session.reset(token)


@dataclass
class RemnawaveAccess:
    remnawave_user_id: str
    subscription_url: str
    raw: dict[str, Any]


class RemnawaveClient:
    """Compatibility client for Remnawave Panel 2.8.x and 3.x.

    API major is auto-detected and cached per client instance. Panel 2 uses user UUIDs;
    Panel 3 uses numeric user IDs and cursor-based /api/users/stream filtering.
    """

    def __init__(self, settings: Settings):
        self.settings = settings
        self.last_error: str = ''
        self._api_major_cache: int | None = None

    @property
    def is_configured(self) -> bool:
        return bool(self.settings.remnawave_base_url and self.settings.remnawave_api_token)

    def _headers(self) -> dict[str, str]:
        headers = {'Authorization': f'Bearer {self.settings.remnawave_api_token}', 'Content-Type': 'application/json'}
        if self.settings.remnawave_nginx_auth_enabled and self.settings.remnawave_nginx_cookie_name and self.settings.remnawave_nginx_cookie_value:
            headers['Cookie'] = f'{self.settings.remnawave_nginx_cookie_name}={self.settings.remnawave_nginx_cookie_value}'
        return headers

    def _basic_auth(self) -> BasicAuth | None:
        if self.settings.remnawave_nginx_auth_enabled and self.settings.remnawave_nginx_basic_login and self.settings.remnawave_nginx_basic_password:
            return BasicAuth(self.settings.remnawave_nginx_basic_login, self.settings.remnawave_nginx_basic_password)
        return None

    def _fallback_access(self, telegram_id: int) -> RemnawaveAccess:
        local_id = f"tg-{telegram_id}-{uuid.uuid4().hex[:8]}"
        base = self.settings.remnawave_subscription_base_url or 'https://example.com/sub'
        log.warning('Remnawave stub access issued for telegram_id=%s', telegram_id)
        return RemnawaveAccess(local_id, f"{base}/{local_id}", {'mode': 'local_stub'})

    @staticmethod
    def _to_iso(dt: datetime) -> str:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')

    @staticmethod
    def _safe_username(value: str | None, telegram_id: int) -> str:
        base = (value or f'tg_{telegram_id}').strip().lower()
        base = re.sub(r'[^a-z0-9_-]', '_', base).strip('_-')
        if not base or not re.match(r'^[a-z0-9]', base):
            base = f'tg_{telegram_id}'
        return base[:32]

    @staticmethod
    def _email_for_user(telegram_id: int) -> str:
        return f'tg{telegram_id}@bot.local'

    async def _request(self, method: str, path: str, *, json_payload: dict[str, Any] | None = None, expected_status: tuple[int, ...] = (200,)) -> tuple[int, dict[str, Any]]:
        if not self.settings.remnawave_base_url:
            raise RuntimeError('REMNAWAVE_BASE_URL is empty')
        url = f"{self.settings.remnawave_base_url}{path}"
        log.info('Remnawave request: %s %s nginx_auth=%s', method, path, self.settings.remnawave_nginx_auth_enabled)
        if json_payload is not None:
            log.debug('Remnawave request payload: %s %s payload=%s', method, path, _redact_for_log(json_payload))
        async with panel_http_session() as session:
            async with session.request(method, url, headers=self._headers(), auth=self._basic_auth(),
                                       json=json_payload, timeout=30) as resp:
                text = await resp.text()
                try:
                    data = await resp.json(content_type=None)
                except Exception:
                    data = {'nonJsonResponse': True, 'length': len(text)}
                log.info('Remnawave response: %s %s -> HTTP %s %s', method, path, resp.status, _response_summary(data))
                log.debug('Remnawave response body: %s %s body=%s', method, path, _redact_for_log(data))
                if resp.status not in expected_status:
                    raise RuntimeError(f'Remnawave API {method} {path} HTTP {resp.status}: {_redact_for_log(data)}')
                return resp.status, data if isinstance(data, dict) else {'response': data}

    @staticmethod
    def _unwrap(data: dict[str, Any]) -> Any:
        return data.get('response') if isinstance(data, dict) and 'response' in data else data

    @classmethod
    def _rows_from_payload(cls, data: dict[str, Any]) -> list[dict[str, Any]]:
        payload = cls._unwrap(data)
        if isinstance(payload, list):
            return [row for row in payload if isinstance(row, dict)]
        if isinstance(payload, dict):
            for key in ('users', 'data', 'items', 'records'):
                value = payload.get(key)
                if isinstance(value, list):
                    return [row for row in value if isinstance(row, dict)]
        return []

    async def api_major(self) -> int:
        if self._api_major_cache in (2, 3):
            return self._api_major_cache

        # /api/keygen is the strongest non-mutating discriminator:
        # Remnawave 2.x returns pubKey, while 3.x returns secretKey.
        try:
            _, data = await self._request('GET', '/api/keygen', expected_status=(200,))
            payload = self._unwrap(data)
            if isinstance(payload, dict):
                if payload.get('secretKey'):
                    self._api_major_cache = 3
                elif payload.get('pubKey'):
                    self._api_major_cache = 2
        except Exception as exc:
            log.warning('Remnawave API version detection via keygen failed: %s', exc)

        # If keygen is unavailable for this token, inspect a returned user object.
        # v2 contains uuid; v3 removed user uuid and uses numeric id.
        if self._api_major_cache is None:
            try:
                _, data = await self._request('GET', '/api/users?start=0&size=1', expected_status=(200,))
                rows = self._rows_from_payload(data)
                if rows:
                    row = rows[0]
                    if row.get('uuid'):
                        self._api_major_cache = 2
                    elif row.get('id') is not None:
                        self._api_major_cache = 3
            except Exception as exc:
                log.warning('Remnawave API version detection via users failed: %s', exc)

        # Final non-mutating probe for empty panels / restricted responses.
        # Do not send a synthetic telegramId filter: v3 may reject it with 400.
        if self._api_major_cache is None:
            try:
                status, _ = await self._request(
                    'GET', '/api/users/stream?size=1', expected_status=(200, 400, 404)
                )
                self._api_major_cache = 3 if status == 200 else 2
            except Exception:
                self._api_major_cache = 2

        log.info('Detected Remnawave API major v%s', self._api_major_cache)
        return self._api_major_cache

    async def _identity_payload(self, user_ref: str | int) -> dict[str, Any]:
        major = await self.api_major()
        if major >= 3:
            try:
                return {'id': int(user_ref)}
            except (TypeError, ValueError) as exc:
                raise RuntimeError(f'Remnawave v3 requires numeric user id, got {user_ref!r}') from exc
        return {'uuid': str(user_ref)}

    async def patch_user(self, user_ref: str | int, changes: dict[str, Any]) -> dict[str, Any]:
        payload = {**await self._identity_payload(user_ref), **changes}
        _, data = await self._request('PATCH', '/api/users', json_payload=payload, expected_status=(200, 201))
        user = self._unwrap(data)
        return user if isinstance(user, dict) else {}

    async def diagnostics(self) -> str:
        if not self.settings.remnawave_base_url:
            return 'REMNAWAVE_BASE_URL пустой'
        if not self.settings.remnawave_api_token:
            return 'REMNAWAVE_API_TOKEN пустой'
        checks = []
        try:
            major = await self.api_major()
            checks.append(f'API: v{major} (auto)')
        except Exception as exc:
            checks.append(f'API: detection error: {exc}')
        checks.append(f"nginx_auth={'on' if self.settings.remnawave_nginx_auth_enabled else 'off'} cookie={self.settings.remnawave_nginx_cookie_name or '-'} basic={'on' if self._basic_auth() else 'off'}")
        for path in ['/api/auth/session', '/api/internal-squads', '/api/users?start=0&size=1', '/api/nodes']:
            try:
                await self._request('GET', path, expected_status=(200, 404))
                checks.append(f'✅ {path}')
            except Exception as exc:
                checks.append(f'❌ {path}: {type(exc).__name__}: {exc}')
        squad = await self.resolve_internal_squad_uuid()
        checks.append(f"Squad: {squad or 'не найден'}")
        return '\n'.join(checks)

    async def list_internal_squads(self) -> list[dict[str, Any]]:
        candidates = ['/api/internal-squads', '/api/internal-squads/all', '/api/squads', '/api/squads/internal']
        for path in candidates:
            try:
                _, data = await self._request('GET', path, expected_status=(200, 404))
                payload = self._unwrap(data)
                if isinstance(payload, dict):
                    items = payload.get('internalSquads') or payload.get('squads') or payload.get('data') or payload.get('items') or []
                else:
                    items = payload
                if isinstance(items, list) and items:
                    log.info('Remnawave squads discovered via %s: count=%s', path, len(items))
                    log.debug('Remnawave squads via %s: %s', path, _redact_for_log(items))
                    return [x for x in items if isinstance(x, dict)]
            except Exception as exc:
                log.warning('Squad discovery failed for %s: %s', path, exc)
        return []

    async def resolve_internal_squad_uuid(self) -> str:
        manual = getattr(self.settings, 'remnawave_internal_squad_uuid', '')
        if manual:
            return manual
        squads = await self.list_internal_squads()
        for item in squads:
            value = item.get('uuid') or item.get('id') or item.get('squadUuid')
            if value:
                log.info('Auto-selected Remnawave internal squad: %s (%s)', value, item.get('name') or item.get('title') or '')
                return str(value)
        return ''

    async def _stream_users_v3(self, *, filters: dict[str, Any] | None = None, limit: int = 3000) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        cursor: Any = None
        size = min(max(limit, 1), 1000)
        while len(result) < limit:
            params: dict[str, Any] = {'size': min(size, limit - len(result))}
            if filters:
                params.update({k: v for k, v in filters.items() if v not in (None, '')})
            if cursor not in (None, ''):
                params['cursor'] = cursor
            _, data = await self._request('GET', '/api/users/stream?' + urlencode(params), expected_status=(200,))
            rows = self._rows_from_payload(data)
            result.extend(rows)
            payload = self._unwrap(data)
            next_cursor = payload.get('nextCursor') if isinstance(payload, dict) else None
            if not rows or next_cursor in (None, '', cursor):
                break
            cursor = next_cursor
        return result[:limit]

    async def _get_user_by_email(self, email: str) -> dict[str, Any] | None:
        if await self.api_major() >= 3:
            rows = await self._stream_users_v3(filters={'email': email}, limit=2)
            exact = [row for row in rows if str(row.get('email') or '').lower() == email.lower()]
            return exact[0] if exact else (rows[0] if len(rows) == 1 else None)
        status, data = await self._request('GET', f'/api/users/by-email/{quote(email)}', expected_status=(200, 404))
        if status == 404:
            return None
        user = self._unwrap(data)
        return user if isinstance(user, dict) else None

    async def _get_user_by_telegram_id(self, telegram_id: int) -> dict[str, Any] | None:
        if await self.api_major() >= 3:
            rows = await self._stream_users_v3(filters={'telegramId': int(telegram_id)}, limit=2)
            exact = [row for row in rows if self._user_telegram_id(row) == int(telegram_id)]
            return exact[0] if exact else (rows[0] if len(rows) == 1 else None)
        status, data = await self._request('GET', f'/api/users/by-telegram-id/{telegram_id}', expected_status=(200, 404))
        if status == 404:
            return None
        user = self._unwrap(data)
        return user if isinstance(user, dict) else None

    async def _get_user_by_username(self, username: str) -> dict[str, Any] | None:
        status, data = await self._request('GET', f'/api/users/by-username/{quote(username)}', expected_status=(200, 404))
        if status == 404:
            return None
        user = self._unwrap(data)
        return user if isinstance(user, dict) else None

    async def _list_users(self, *, limit: int = 3000) -> list[dict[str, Any]]:
        if await self.api_major() >= 3:
            return await self._stream_users_v3(limit=limit)

        result: list[dict[str, Any]] = []
        page = 0
        size = min(max(limit, 1), 1000)
        while len(result) < limit:
            _, data = await self._request('GET', f'/api/users?page={page}&size={size}', expected_status=(200, 404))
            rows = self._rows_from_payload(data)
            if not rows:
                break
            result.extend(rows)
            if len(rows) < size:
                break
            page += 1
        return result[:limit]

    @staticmethod
    def _user_telegram_id(user: dict[str, Any]) -> int | None:
        raw = user.get('telegramId') or user.get('telegram_id')
        try:
            if raw not in (None, ''):
                return int(raw)
        except Exception:
            pass
        email = str(user.get('email') or '')
        match = re.search(r'^tg(\d+)@bot\.local$', email, flags=re.I)
        if match:
            return int(match.group(1))
        return None

    async def _find_existing_user(self, *, telegram_id: int, username: str | None) -> dict[str, Any] | None:
        email = self._email_for_user(telegram_id)
        current = await self._get_user_by_email(email)
        if current:
            log.info('Remnawave user found by bot email: telegram_id=%s id=%s', telegram_id, current.get('id') or current.get('uuid'))
            return current

        current = await self._get_user_by_telegram_id(telegram_id)
        if current:
            log.info('Remnawave user found by telegramId: telegram_id=%s id=%s', telegram_id, current.get('id') or current.get('uuid'))
            return current

        safe_username = self._safe_username(username, telegram_id)
        current = await self._get_user_by_username(safe_username)
        if current:
            log.warning('Remnawave user found by username: telegram_id=%s username=%s id=%s', telegram_id, safe_username, current.get('id') or current.get('uuid'))
            return current

        users = await self._list_users(limit=3000)
        for user in users:
            if self._user_telegram_id(user) == telegram_id:
                log.info('Remnawave user relinked by list telegramId: telegram_id=%s id=%s', telegram_id, user.get('id') or user.get('uuid'))
                return user

        username_matches = [
            user for user in users
            if str(user.get('username') or '').strip().lower() == safe_username.lower()
        ]
        if len(username_matches) == 1:
            user = username_matches[0]
            log.warning('Remnawave user relinked by unique username fallback: telegram_id=%s username=%s id=%s', telegram_id, safe_username, user.get('id') or user.get('uuid'))
            return user
        if len(username_matches) > 1:
            log.error('Multiple Remnawave users match username=%s; refusing automatic relink', safe_username)
        return None

    async def _subscription_url(self, user: dict[str, Any]) -> str:
        direct = user.get('subscriptionUrl') or user.get('subscription_url') or user.get('subUrl')
        if direct:
            return str(direct)
        short_uuid = user.get('shortUuid') or user.get('short_uuid')
        if short_uuid and self.settings.remnawave_subscription_base_url:
            return f"{self.settings.remnawave_subscription_base_url}/{short_uuid}"
        # Numeric v3 user IDs are not valid public subscription paths.
        if await self.api_major() < 3:
            user_uuid = user.get('uuid')
            if user_uuid and self.settings.remnawave_subscription_base_url:
                return f"{self.settings.remnawave_subscription_base_url}/{user_uuid}"
        return ''

    async def create_or_extend_user(self, *, telegram_id: int, username: str | None, duration_days: int, traffic_gb: int, reserve_expiry=None) -> RemnawaveAccess:
        if not self.is_configured:
            self.last_error = 'Remnawave base URL or token is not configured'
            log.warning(self.last_error)
            if reserve_expiry:
                raise RuntimeError(self.last_error)
            return self._fallback_access(telegram_id)

        major = await self.api_major()
        squad_uuid = await self.resolve_internal_squad_uuid()
        if not squad_uuid:
            self.last_error = 'Internal squad UUID not found. Fill REMNAWAVE_INTERNAL_SQUAD_UUID or check API access.'
            log.error(self.last_error)
            if reserve_expiry:
                raise RuntimeError(self.last_error)
            return self._fallback_access(telegram_id)

        email = self._email_for_user(telegram_id)
        current = await self._find_existing_user(telegram_id=telegram_id, username=username)
        expire_at = datetime.now(timezone.utc) + timedelta(days=duration_days)
        if current and current.get('expireAt'):
            try:
                current_expire = datetime.fromisoformat(str(current['expireAt']).replace('Z', '+00:00'))
                if current_expire > datetime.now(timezone.utc):
                    expire_at = current_expire + timedelta(days=duration_days)
            except ValueError:
                log.warning('Cannot parse current expireAt: %s', current.get('expireAt'))

        if reserve_expiry:
            expire_at = await reserve_expiry(expire_at)
            if current and current.get('expireAt'):
                expire_at = max(expire_at, datetime.fromisoformat(current['expireAt'].replace('Z', '+00:00')))

        traffic_limit_bytes = int(traffic_gb) * 1024 * 1024 * 1024 if int(traffic_gb or 0) > 0 else None
        configured_strategy = getattr(self.settings, 'remnawave_traffic_limit_strategy', 'MONTH').upper()
        if configured_strategy not in {'NO_RESET', 'DAY', 'WEEK', 'MONTH'}:
            raise RuntimeError(f'Unsupported REMNAWAVE_TRAFFIC_LIMIT_STRATEGY: {configured_strategy}')

        payload: dict[str, Any] = {
            'status': 'ACTIVE',
            'expireAt': self._to_iso(expire_at),
            'activeInternalSquads': [squad_uuid],
            'email': email,
            'telegramId': int(telegram_id),
            'description': f'Telegram VPN bot user {telegram_id}',
        }
        if not current:
            payload['trafficLimitStrategy'] = configured_strategy
        if traffic_limit_bytes is not None:
            payload['trafficLimitBytes'] = traffic_limit_bytes
        if getattr(self.settings, 'remnawave_hwid_device_limit', 0) > 0:
            payload['hwidDeviceLimit'] = self.settings.remnawave_hwid_device_limit
        if getattr(self.settings, 'remnawave_external_squad_uuid', ''):
            payload['externalSquadUuid'] = self.settings.remnawave_external_squad_uuid

        method = 'PATCH' if current else 'POST'
        if current:
            ref = current.get('id') if major >= 3 else current.get('uuid')
            if ref in (None, ''):
                raise RuntimeError(f'Remnawave v{major} existing user has no valid identifier')
            payload.update(await self._identity_payload(ref))
        else:
            payload['username'] = self._safe_username(username, telegram_id)

        try:
            _, data = await self._request(method, '/api/users', json_payload=payload, expected_status=(200, 201))
        except RuntimeError as exc:
            if method == 'POST' and ('A019' in str(exc) or 'username already exists' in str(exc).lower()):
                safe_username = self._safe_username(username, telegram_id)
                current = await self._get_user_by_username(safe_username)
                if not current:
                    current = await self._find_existing_user(telegram_id=telegram_id, username=username)
                if not current:
                    raise RuntimeError(
                        f'Remnawave reports duplicate username {safe_username}, but the existing user could not be resolved'
                    ) from exc
                payload.pop('username', None)
                payload.pop('trafficLimitStrategy', None)
                payload.pop('uuid', None)
                payload.pop('id', None)
                ref = current.get('id') if major >= 3 else current.get('uuid')
                if ref in (None, ''):
                    raise RuntimeError(f'Remnawave v{major} existing user has no valid identifier') from exc
                payload.update(await self._identity_payload(ref))
                log.warning('POST /api/users duplicate username; retrying PATCH for telegram_id=%s username=%s id=%s', telegram_id, safe_username, ref)
                _, data = await self._request('PATCH', '/api/users', json_payload=payload, expected_status=(200, 201))
            else:
                raise

        user = self._unwrap(data)
        if not isinstance(user, dict):
            raise RuntimeError(f'Remnawave returned unexpected user payload: {data}')
        remnawave_user_id = str(user.get('id') if major >= 3 else user.get('uuid') or user.get('id') or '')
        subscription_url = await self._subscription_url(user)
        log.info('Remnawave user ready: telegram_id=%s api=v%s id=%s subscription_url_set=%s', telegram_id, major, remnawave_user_id, bool(subscription_url))
        return RemnawaveAccess(remnawave_user_id=remnawave_user_id, subscription_url=subscription_url, raw=user)