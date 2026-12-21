"""Human-like sending limits: rolling window, random gaps, active hours, buyer cooldown."""

from __future__ import annotations

import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

from .config import Config
from .models import Project, get_timezone, now_utc
from .state import State


@dataclass(frozen=True)
class LimitDecision:
    """Result of :func:`can_send`."""

    allowed: bool
    reason: str
    next_at: datetime | None = None


@dataclass(frozen=True)
class SendSlot:
    """A send that happened (or is planned): moment plus the pause that follows it."""

    at: datetime
    gap_minutes: int


def _tz(config: Config) -> tzinfo:
    return get_timezone(config.limits.timezone_name)


def to_local(dt: datetime, config: Config) -> datetime:
    """Convert to the configured timezone (Moscow by default)."""
    return now_utc(dt).astimezone(_tz(config))


def _fmt_dt(dt: datetime, config: Config) -> str:
    return to_local(dt, config).strftime("%d.%m %H:%M МСК")


def in_active_hours(dt: datetime, config: Config) -> bool:
    """True when the local time is inside the configured active window."""
    local = to_local(dt, config).time()
    start = config.limits.active_start
    end = config.limits.active_end
    if start <= end:
        return start <= local < end
    # Overnight window (e.g. 20:00-06:00).
    return local >= start or local < end


def next_active_time(dt: datetime, config: Config) -> datetime:
    """Return ``dt`` if active, otherwise the next active-window start (local timezone)."""
    local = to_local(dt, config)
    start = config.limits.active_start
    end = config.limits.active_end
    current = local.time()
    if start <= end:
        if current < start:
            return local.replace(hour=start.hour, minute=start.minute, second=0, microsecond=0)
        if current >= end:
            nxt = local + timedelta(days=1)
            return nxt.replace(hour=start.hour, minute=start.minute, second=0, microsecond=0)
        return local
    if current >= start or current < end:
        return local
    return local.replace(hour=start.hour, minute=start.minute, second=0, microsecond=0)


def pick_gap_minutes(config: Config, rng: random.Random | None = None) -> int:
    """Random pause in ``[min_gap_minutes, max_gap_minutes]``."""
    generator = rng or random.Random()
    return generator.randint(config.limits.min_gap_minutes, config.limits.max_gap_minutes)


def _earliest_send(existing: Sequence[SendSlot], now: datetime, config: Config) -> datetime:
    """Earliest moment a new send is allowed given already recorded/planned sends."""
    tz = _tz(config)
    limits = config.limits
    t = now_utc(now).astimezone(tz)
    if existing:
        last = existing[-1]
        gap = last.gap_minutes if last.gap_minutes > 0 else limits.min_gap_minutes
        t = max(t, now_utc(last.at).astimezone(tz) + timedelta(minutes=gap))

    window = timedelta(hours=limits.window_hours)
    max_per_window = limits.max_per_window
    for _ in range(50):
        changed = False
        t_utc = t.astimezone(UTC)
        in_window = sorted(now_utc(slot.at) for slot in existing if t_utc - window < now_utc(slot.at) <= t_utc)
        if len(in_window) >= max_per_window:
            # The (len - max)-th oldest send has to leave the rolling window first.
            free_at = in_window[len(in_window) - max_per_window] + window
            if free_at > t_utc:
                t = free_at.astimezone(tz)
                changed = True
        active = next_active_time(t, config)
        if active > t:
            t = active
            changed = True
        if not changed:
            break
    return t


def plan_slots(
    state: State,
    config: Config,
    count: int,
    now: datetime | None = None,
    rng: random.Random | None = None,
) -> list[datetime]:
    """Plan ``count`` future send slots respecting gap, window and active hours.

    Returns an empty list when an unresolved ``unknown`` send blocks everything.
    """
    if count <= 0:
        return []
    if state.has_unknown():
        return []
    moment = now_utc(now)
    existing: list[SendSlot] = [
        SendSlot(at=now_utc(send["sent_at"]), gap_minutes=int(send["gap_minutes"] or 0)) for send in state.sends()
    ]
    slots: list[datetime] = []
    cursor = moment
    for _ in range(count):
        at = _earliest_send(existing, cursor, config)
        gap = pick_gap_minutes(config, rng)
        slots.append(at)
        existing.append(SendSlot(at=at, gap_minutes=gap))
        cursor = at
    return slots


def next_allowed_at(
    state: State,
    config: Config,
    now: datetime | None = None,
    rng: random.Random | None = None,
) -> datetime | None:
    """Earliest moment the next offer may be sent, or ``None`` when blocked by ``unknown``."""
    slots = plan_slots(state, config, 1, now=now, rng=rng)
    return slots[0] if slots else None


def _field(project: Project | Mapping[str, Any], name: str, default: Any = None) -> Any:
    if isinstance(project, Mapping):
        return project.get(name, default)
    return getattr(project, name, default)


def can_send(
    project: Project | Mapping[str, Any],
    state: State,
    config: Config,
    now: datetime | None = None,
) -> LimitDecision:
    """Check project-level and time-level rules for sending an offer now."""
    moment = now_utc(now)
    pid = int(_field(project, "id"))
    buyer = str(_field(project, "buyer", "") or "")
    tz = _tz(config)

    if state.has_unknown():
        return LimitDecision(
            False,
            "предыдущая отправка в статусе unknown — сверьте её через reconcile_write и отметьте sent или skipped",
        )
    if state.has_send(pid):
        return LimitDecision(False, f"по проекту #{pid} отклик уже отправлен")
    item = state.queue_item(pid)
    if item and item["status"] in ("prepared", "sent"):
        return LimitDecision(False, f"по проекту #{pid} отклик уже подготовлен или отправлен ({item['status']})")

    if buyer:
        last = state.buyer_last_offer(buyer)
        if last is not None:
            cooldown = timedelta(days=config.limits.buyer_cooldown_days)
            if moment - last < cooldown:
                until = (last + cooldown).astimezone(tz)
                return LimitDecision(
                    False,
                    f"заказчику {buyer} уже писали {_fmt_dt(last, config)}; повтор не раньше {_fmt_dt(until, config)}",
                    until,
                )

    slot = next_allowed_at(state, config, now=moment)
    if slot is None:
        return LimitDecision(False, "отправка заблокирована: есть незавершённая запись unknown")
    if slot > moment:
        return LimitDecision(False, f"лимит: следующий слот {_fmt_dt(slot, config)}", slot.astimezone(tz))
    return LimitDecision(True, "можно отправлять", slot.astimezone(tz))


def limit_status(state: State, config: Config, now: datetime | None = None) -> dict[str, Any]:
    """Snapshot for the ``status`` command."""
    moment = now_utc(now)
    limits = config.limits
    window_start = moment - timedelta(hours=limits.window_hours)
    sends = state.sends()
    in_window = [send for send in sends if send["sent_at"] >= window_start]
    last = sends[-1] if sends else None
    next_at = next_allowed_at(state, config, now=moment)
    return {
        "now": moment.astimezone(_tz(config)),
        "active_now": in_active_hours(moment, config),
        "sends_in_window": len(in_window),
        "max_per_window": limits.max_per_window,
        "window_hours": limits.window_hours,
        "remaining_in_window": max(0, limits.max_per_window - len(in_window)),
        "last_send": last["sent_at"].astimezone(_tz(config)) if last else None,
        "last_gap_minutes": int(last["gap_minutes"]) if last else None,
        "next_allowed": next_at.astimezone(_tz(config)) if next_at else None,
        "blocked_unknown": state.has_unknown(),
        "unknown_projects": state.unknown_projects(),
        "queue_counts": state.queue_counts(),
        "project_counts": state.project_counts(),
        "sends_total": len(sends),
        "buyers_total": state.buyers_count(),
    }
