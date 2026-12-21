"""Domain models and small parsing helpers shared by the autopilot modules."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Moscow has been UTC+3 without DST since 2014. Windows Python often has no tzdata
# package, so a fixed-offset fallback keeps the autopilot working out of the box.
MSK_FIXED = timezone(timedelta(hours=3), "MSK")

_DAYS_RE = re.compile(r"(\d+)\s*д", re.IGNORECASE)
_HOURS_RE = re.compile(r"(\d+)\s*ч", re.IGNORECASE)
_MINUTES_RE = re.compile(r"(\d+)\s*мин", re.IGNORECASE)


def get_timezone(name: str = "Europe/Moscow") -> tzinfo:
    """Return a tzinfo for ``name``; fall back to fixed UTC+3 for Moscow."""
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        if name in ("Europe/Moscow", "MSK", "UTC+3"):
            return MSK_FIXED
        raise


def parse_time_left_hours(text: str | None) -> float | None:
    """Parse Kwork's ``timeLeft`` text like ``2 д. 23 ч.`` into hours.

    Returns ``None`` when the text has no recognizable time units.
    """
    if not text:
        return None
    days = sum(int(m) for m in _DAYS_RE.findall(text))
    hours = sum(int(m) for m in _HOURS_RE.findall(text))
    minutes = sum(int(m) for m in _MINUTES_RE.findall(text))
    total_minutes = days * 24 * 60 + hours * 60 + minutes
    if total_minutes <= 0 and not (_DAYS_RE.search(text) or _HOURS_RE.search(text) or _MINUTES_RE.search(text)):
        return None
    return round(total_minutes / 60.0, 2)


def parse_price(value: Any) -> float:
    """Convert Kwork's string/int prices (``"2000.00"``) into a float."""
    if value is None:
        return 0.0
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    cleaned = str(value).replace("\u00a0", "").replace(" ", "").replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def parse_int(value: Any, default: int = 0) -> int:
    """Convert Kwork's string/int counters into an int."""
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    try:
        return int(float(str(value).replace("\u00a0", "").replace(" ", "").replace(",", ".")))
    except ValueError:
        return default


def parse_kwork_datetime(value: Any) -> datetime | None:
    """Parse Kwork's ``YYYY-MM-DD HH:MM:SS`` timestamps as Moscow time."""
    if not value:
        return None
    text = str(value).strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            naive = datetime.strptime(text[:19], fmt)
        except ValueError:
            continue
        return naive.replace(tzinfo=MSK_FIXED)
    return None


def now_utc(now: datetime | None = None) -> datetime:
    """Return an aware UTC datetime (or normalize the provided one)."""
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


def to_iso(dt: datetime | None) -> str | None:
    """Serialize an aware datetime as UTC ISO-8601 with seconds precision."""
    if dt is None:
        return None
    return now_utc(dt).isoformat(timespec="seconds")


def from_iso(value: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp stored in SQLite/cache into aware UTC."""
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def format_money(value: float) -> str:
    """Format a ruble amount like ``3 000 ₽``."""
    return f"{round(value):,}".replace(",", " ") + " ₽"


def plural(count: int, one: str, few: str, many: str) -> str:
    """Pick the Russian plural form for ``count``."""
    n = abs(int(count))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return few
    return many


def format_days(days: int) -> str:
    """Russian plural form for a number of days."""
    return f"{abs(int(days))} {plural(days, 'день', 'дня', 'дней')}"


def format_projects(count: int) -> str:
    """Russian plural form for a number of projects."""
    return f"{abs(int(count))} {plural(count, 'проект', 'проекта', 'проектов')}"


@dataclass(frozen=True)
class Project:
    """A Kwork exchange project as published on the public projects page."""

    id: int
    name: str
    description: str
    budget: float
    possible_budget: float
    max_days: int
    offers_count: int
    buyer: str
    buyer_wants: int
    buyer_hired: int
    category_id: str
    status: str
    time_left: str
    time_left_hours: float | None
    created_at: datetime | None
    files_count: int = 0
    activated_at: datetime | None = None

    @property
    def url(self) -> str:
        return f"https://kwork.ru/projects/{self.id}"

    @property
    def fresh_at(self) -> datetime | None:
        """Moment the project became (or was re-activated as) active."""
        return self.activated_at or self.created_at

    @classmethod
    def from_raw(cls, raw: Mapping[str, Any]) -> Project:
        """Build a Project from a raw ``wantsListData.pagination.data`` item."""
        project_id = parse_int(raw.get("id"))
        if project_id <= 0:
            raise ValueError("project item has no id")
        user = raw.get("user")
        if not isinstance(user, Mapping):
            user = {}
        user_data = user.get("data")
        if not isinstance(user_data, Mapping):
            user_data = {}
        files = raw.get("files")
        files_count = len(files) if isinstance(files, list) else 0
        time_left = str(raw.get("timeLeft") or "").strip()
        created_at = parse_kwork_datetime(raw.get("date_create"))
        activated_at = parse_kwork_datetime(raw.get("date_active"))
        return cls(
            id=project_id,
            name=str(raw.get("name") or "").strip(),
            description=str(raw.get("description") or "").strip(),
            budget=parse_price(raw.get("priceLimit")),
            possible_budget=parse_price(raw.get("possiblePriceLimit")),
            max_days=parse_int(raw.get("max_days")),
            offers_count=parse_int(raw.get("kwork_count")),
            buyer=str(user.get("username") or "").strip().lower(),
            buyer_wants=parse_int(user_data.get("wants_count")),
            buyer_hired=parse_int(user_data.get("wants_hired_percent")),
            category_id=str(raw.get("category_id") or ""),
            status=str(raw.get("status") or "active").strip().lower(),
            time_left=time_left,
            time_left_hours=parse_time_left_hours(time_left),
            created_at=created_at,
            files_count=files_count,
            activated_at=activated_at,
        )

    @classmethod
    def from_state_row(cls, row: Mapping[str, Any]) -> Project:
        """Rebuild a Project from a row of the local ``projects`` table."""
        time_left = str(row["time_left"] or "")
        activated_raw = row.get("activated_at", "")
        return cls(
            id=int(row["id"]),
            name=str(row["title"]),
            description=str(row["description"] or ""),
            budget=float(row["budget"]),
            possible_budget=float(row["possible_budget"]),
            max_days=int(row["max_days"]),
            offers_count=int(row["offers"]),
            buyer=str(row["buyer"] or ""),
            buyer_wants=int(row["buyer_wants"] or 0),
            buyer_hired=int(row["buyer_hired"] or 0),
            category_id=str(row["category_id"] or ""),
            status="active",
            time_left=time_left,
            time_left_hours=parse_time_left_hours(time_left),
            created_at=from_iso(str(row["created_at"] or "")),
            files_count=int(row["files_count"] or 0),
            activated_at=from_iso(str(activated_raw or "")),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize for the JSON cache in ``data/projects.json``."""
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "budget": self.budget,
            "possible_budget": self.possible_budget,
            "max_days": self.max_days,
            "offers_count": self.offers_count,
            "buyer": self.buyer,
            "buyer_wants": self.buyer_wants,
            "buyer_hired": self.buyer_hired,
            "category_id": self.category_id,
            "status": self.status,
            "time_left": self.time_left,
            "time_left_hours": self.time_left_hours,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "files_count": self.files_count,
            "activated_at": self.activated_at.isoformat() if self.activated_at else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Project:
        """Inverse of :meth:`to_dict`."""
        if "offers_count" in data or "buyer" in data:
            created = data.get("created_at")
            activated = data.get("activated_at")
            return cls(
                id=int(data["id"]),
                name=str(data.get("name") or ""),
                description=str(data.get("description") or ""),
                budget=float(data.get("budget") or 0.0),
                possible_budget=float(data.get("possible_budget") or 0.0),
                max_days=int(data.get("max_days") or 0),
                offers_count=int(data.get("offers_count") or 0),
                buyer=str(data.get("buyer") or ""),
                buyer_wants=int(data.get("buyer_wants") or 0),
                buyer_hired=int(data.get("buyer_hired") or 0),
                category_id=str(data.get("category_id") or ""),
                status=str(data.get("status") or "active"),
                time_left=str(data.get("time_left") or ""),
                time_left_hours=data.get("time_left_hours"),
                created_at=from_iso(created) if created else None,
                files_count=int(data.get("files_count") or 0),
                activated_at=from_iso(activated) if activated else None,
            )
        return cls.from_raw(data)
