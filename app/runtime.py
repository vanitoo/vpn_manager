"""Shared runtime settings and provisioning entry points.

Telegram routes live in their feature modules; app.boot owns startup.
"""
from __future__ import annotations

import math

from app.admin_db import has_used_trial, init_admin_tables
from app.config import Settings
from app.db import get_active_subscription, init_db, seed_plans, upsert_user
from app.provisioning import grant

settings: Settings | None = None
TRIAL_DAYS = 1
DEFAULT_PLANS = [
    {'slug': 'month', 'title': '1 месяц', 'description': 'Доступ VPN на 30 дней.', 'duration_days': 30, 'traffic_gb': 0, 'price_rub': 199, 'sort_order': 10},
    {'slug': 'quarter', 'title': '3 месяца', 'description': 'Доступ VPN на 90 дней.', 'duration_days': 90, 'traffic_gb': 0, 'price_rub': 499, 'sort_order': 20},
]


def stars(value: int) -> int:
    return max(1, math.ceil(value / max(settings.stars_rub_per_star, 0.01)))


def admin(event):
    from app.access_control import is_private_admin
    return is_private_admin(event)


async def provision(u, tid, p, trial=False, *, payment_id=None, charge=None, manual_id=None, granted_by=None):
    return await grant(settings, u, tid, p, trial=trial, payment_id=payment_id, charge=charge,
                       manual_id=manual_id, granted_by=granted_by)


async def main():
    from app.boot import main as boot_main
    await boot_main()


if __name__ == '__main__':
    import asyncio
    asyncio.run(main())
