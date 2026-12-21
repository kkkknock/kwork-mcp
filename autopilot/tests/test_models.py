"""Tests for small helpers in autopilot.models."""

from __future__ import annotations

from datetime import datetime, timedelta

from autopilot.models import (
    format_days,
    format_money,
    format_projects,
    from_iso,
    get_timezone,
    parse_int,
    parse_kwork_datetime,
    parse_price,
    parse_time_left_hours,
    plural,
    to_iso,
)

from .helpers import msk


def test_format_helpers() -> None:
    assert format_money(3000) == "3 000 ₽"
    assert format_money(12500.4) == "12 500 ₽"
    assert format_money(999.6) == "1 000 ₽"
    assert format_days(1) == "1 день"
    assert format_days(2) == "2 дня"
    assert format_days(5) == "5 дней"
    assert format_days(11) == "11 дней"
    assert format_days(21) == "21 день"
    assert format_days(22) == "22 дня"
    assert format_projects(1) == "1 проект"
    assert format_projects(3) == "3 проекта"
    assert format_projects(5) == "5 проектов"
    assert format_projects(11) == "11 проектов"
    assert format_projects(21) == "21 проект"
    assert plural(0, "день", "дня", "дней") == "дней"


def test_parse_helpers() -> None:
    assert parse_price("2000.00") == 2000.0
    assert parse_price("1 500,50") == 1500.5
    assert parse_price(None) == 0.0
    assert parse_price("abc") == 0.0
    assert parse_price(True) == 0.0
    assert parse_int("12") == 12
    assert parse_int(3.9) == 3
    assert parse_int(None, 7) == 7
    assert parse_int("oops") == 0
    assert parse_time_left_hours("23 ч. 59 мин.") == 23.98


def test_parse_kwork_datetime() -> None:
    parsed = parse_kwork_datetime("2026-12-21 10:00:00")
    assert parsed == msk(2026, 12, 21, 10, 0)
    assert parse_kwork_datetime("2026-12-21") == msk(2026, 12, 21, 0, 0)
    assert parse_kwork_datetime("not a date") is None
    assert parse_kwork_datetime(None) is None


def test_iso_roundtrip() -> None:
    moment = msk(2026, 12, 21, 12, 0)
    assert to_iso(moment) == "2026-12-21T09:00:00+00:00"
    assert from_iso("2026-12-21T09:00:00+00:00") == moment
    assert from_iso("2026-12-21T09:00:00Z") == moment
    assert from_iso("2026-12-21T09:00:00") == moment
    assert from_iso("garbage") is None
    assert from_iso(None) is None
    assert to_iso(None) is None
    naive_parsed = from_iso("2026-12-21T09:00:00")
    assert naive_parsed is not None
    assert naive_parsed.utcoffset() == timedelta(0)


def test_get_timezone_falls_back_to_fixed_msk() -> None:
    tz = get_timezone("Europe/Moscow")
    assert tz.utcoffset(datetime(2026, 12, 21, 12, 0)) == timedelta(hours=3)
