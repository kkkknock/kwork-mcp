"""Test helpers: fixed clock, project factory, fixture paths."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from autopilot.models import MSK_FIXED, Project

FIXTURES = Path(__file__).parent / "fixtures"
STATE_FIXTURE = FIXTURES / "projects_state.json"

# A fixed "now" used across tests: 2026-12-21 12:00 MSK = 09:00 UTC (active hours).
FIXED_NOW = datetime(2026, 12, 21, 12, 0, tzinfo=MSK_FIXED)


def msk(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=MSK_FIXED)


def make_project(**overrides: Any) -> Project:
    """Build a Project with sensible defaults for tests."""
    base: dict[str, Any] = {
        "id": 910000,
        "name": "Telegram-бот записи на приём",
        "description": "Нужен Telegram-бот на aiogram 3 для записи клиентов на приём, услуги и расписание мастеров.",
        "budget": 6000.0,
        "possible_budget": 18000.0,
        "max_days": 10,
        "offers_count": 3,
        "buyer": "buyer_one",
        "buyer_wants": 10,
        "buyer_hired": 60,
        "category_id": "41",
        "status": "active",
        "time_left": "1 д. 23 ч.",
        "time_left_hours": 47.0,
        "created_at": msk(2026, 12, 21, 9, 0),
        "files_count": 0,
    }
    base.update(overrides)
    return Project(**base)


def utc_now() -> datetime:
    return datetime.now(UTC)


def minutes_ago(minutes: float) -> datetime:
    return utc_now() - timedelta(minutes=minutes)
