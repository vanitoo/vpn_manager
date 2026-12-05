from __future__ import annotations

import os


def enabled() -> bool:
    return os.getenv('SUPPORT_ENABLED', 'true').strip().lower() in {'1', 'true', 'yes', 'y', 'on'}


def group_id() -> int:
    value = os.getenv('SUPPORT_GROUP_ID', '0').strip()
    return int(value or '0')


def operator_allowed(telegram_id: int, admin_ids: list[int]) -> bool:
    allowed = {int(value.strip()) for value in os.getenv('SUPPORT_OPERATOR_IDS', '').split(',') if value.strip()}
    return telegram_id in allowed or telegram_id in admin_ids
