"""Tests for autopilot.limits: active hours, rolling window, gaps, cooldown, dedupe."""

from __future__ import annotations

from datetime import datetime, timedelta

from autopilot import limits
from autopilot.config import Config
from autopilot.models import Project
from autopilot.state import State

from .helpers import FIXED_NOW, make_project, msk


class FixedRng:
    """Deterministic stand-in for random.Random."""

    def __init__(self, value: int) -> None:
        self.value = value

    def randint(self, a: int, b: int) -> int:
        assert a <= self.value <= b, (a, self.value, b)
        return self.value


def add_send(
    state: State,
    project_id: int,
    at: datetime,
    gap_minutes: int = 120,
    buyer: str = "buyer_one",
) -> Project:
    project = make_project(id=project_id, buyer=buyer, name=f"Проект {project_id}")
    state.upsert_project(project, now=at)
    state.queue_project(project_id, "draft", project.budget, due_at=None, now=at)
    state.mark(project_id, "sent", now=at, gap_minutes=gap_minutes)
    return project


def add_pending(state: State, project_id: int = 920000, buyer: str = "buyer_new") -> Project:
    project = make_project(id=project_id, buyer=buyer, name=f"Проект {project_id}")
    state.upsert_project(project, now=FIXED_NOW)
    state.queue_project(project_id, "draft", project.budget, due_at=None, now=FIXED_NOW)
    return project


def test_active_hours_msk(config: Config) -> None:
    assert limits.in_active_hours(msk(2026, 12, 21, 9, 0), config) is True
    assert limits.in_active_hours(msk(2026, 12, 21, 12, 0), config) is True
    assert limits.in_active_hours(msk(2026, 12, 21, 22, 29), config) is True
    assert limits.in_active_hours(msk(2026, 12, 21, 22, 30), config) is False
    assert limits.in_active_hours(msk(2026, 12, 21, 23, 0), config) is False
    assert limits.in_active_hours(msk(2026, 12, 21, 8, 59), config) is False
    # Same instant expressed in UTC: 06:00 UTC = 09:00 MSK.
    assert limits.in_active_hours(datetime(2026, 12, 21, 6, 0), config) is True


def test_next_active_time(config: Config) -> None:
    assert limits.next_active_time(msk(2026, 12, 21, 23, 0), config) == msk(2026, 12, 22, 9, 0)
    assert limits.next_active_time(msk(2026, 12, 21, 7, 15), config) == msk(2026, 12, 21, 9, 0)
    assert limits.next_active_time(msk(2026, 12, 21, 12, 0), config) == msk(2026, 12, 21, 12, 0)
    assert limits.next_active_time(msk(2026, 12, 21, 22, 30), config) == msk(2026, 12, 22, 9, 0)


def test_pick_gap_minutes_range(config: Config) -> None:
    rng = limits.random.Random(12345)
    for _ in range(100):
        gap = limits.pick_gap_minutes(config, rng)
        assert config.limits.min_gap_minutes <= gap <= config.limits.max_gap_minutes
    assert limits.pick_gap_minutes(config, FixedRng(90)) == 90
    assert limits.pick_gap_minutes(config, FixedRng(180)) == 180


def test_next_allowed_without_sends_is_now(config: Config, state: State) -> None:
    assert limits.next_allowed_at(state, config, now=FIXED_NOW) == FIXED_NOW
    assert limits.next_allowed_at(state, config, now=msk(2026, 12, 21, 23, 0)) == msk(2026, 12, 22, 9, 0)


def test_gap_blocks_next_send(config: Config, state: State) -> None:
    add_send(state, 1, at=msk(2026, 12, 21, 12, 0), gap_minutes=120)
    assert limits.next_allowed_at(state, config, now=msk(2026, 12, 21, 12, 30)) == msk(2026, 12, 21, 14, 0)
    assert limits.next_allowed_at(state, config, now=msk(2026, 12, 21, 14, 0)) == msk(2026, 12, 21, 14, 0)
    assert limits.next_allowed_at(state, config, now=msk(2026, 12, 21, 14, 30)) == msk(2026, 12, 21, 14, 30)


def test_gap_falls_back_to_min_gap_when_stored_gap_is_zero(config: Config, state: State) -> None:
    add_send(state, 1, at=msk(2026, 12, 21, 12, 0), gap_minutes=0)
    assert limits.next_allowed_at(state, config, now=msk(2026, 12, 21, 12, 30)) == msk(2026, 12, 21, 13, 30)


def test_gap_after_send_in_evening_moves_to_morning(config: Config, state: State) -> None:
    add_send(state, 1, at=msk(2026, 12, 21, 22, 0), gap_minutes=120)
    assert limits.next_allowed_at(state, config, now=msk(2026, 12, 21, 22, 10)) == msk(2026, 12, 22, 9, 0)


def test_window_limits_six_sends_in_16_hours(config: Config, state: State) -> None:
    start = msk(2026, 12, 21, 9, 0)
    for index in range(6):
        add_send(state, index + 1, at=start + timedelta(hours=index), gap_minutes=60, buyer=f"buyer_{index}")
    now = msk(2026, 12, 21, 14, 30)
    # Gap would allow 15:00, but the 6-send window only frees when the 09:00 send expires
    # (01:00 next day, quiet hours) -> next active start 09:00 next day.
    assert limits.next_allowed_at(state, config, now=now) == msk(2026, 12, 22, 9, 0)


def test_five_sends_do_not_hit_window(config: Config, state: State) -> None:
    for index in range(5):
        add_send(
            state,
            index + 1,
            at=msk(2026, 12, 21, 20, 0) + timedelta(minutes=30 * index),
            gap_minutes=30,
            buyer=f"buyer_{index}",
        )
    # 22:00 + 30 min gap = 22:30 (quiet) -> next active 09:00; only 5 sends in the 16h window.
    assert limits.next_allowed_at(state, config, now=msk(2026, 12, 22, 8, 0)) == msk(2026, 12, 22, 9, 0)


def test_window_rolls_forward_after_oldest_expires(config: Config, state: State) -> None:
    times = [
        msk(2026, 12, 21, 20, 0),
        msk(2026, 12, 21, 20, 30),
        msk(2026, 12, 21, 21, 0),
        msk(2026, 12, 21, 21, 30),
        msk(2026, 12, 21, 22, 0),
        msk(2026, 12, 21, 22, 15),
    ]
    for index, at in enumerate(times):
        add_send(state, index + 1, at=at, gap_minutes=30, buyer=f"buyer_{index}")
    # Oldest send at 20:00 expires at 12:00 next day (20:00 + 16h).
    assert limits.next_allowed_at(state, config, now=msk(2026, 12, 22, 8, 0)) == msk(2026, 12, 22, 12, 0)


def test_plan_slots_respects_gap_and_active_hours(config: Config, state: State) -> None:
    slots = limits.plan_slots(state, config, 3, now=msk(2026, 12, 21, 21, 30), rng=FixedRng(120))
    assert slots == [msk(2026, 12, 21, 21, 30), msk(2026, 12, 22, 9, 0), msk(2026, 12, 22, 11, 0)]


def test_plan_slots_uses_random_gap(config: Config, state: State) -> None:
    slots = limits.plan_slots(state, config, 2, now=msk(2026, 12, 21, 12, 0), rng=FixedRng(90))
    assert slots == [msk(2026, 12, 21, 12, 0), msk(2026, 12, 21, 13, 30)]
    slots_wide = limits.plan_slots(state, config, 2, now=msk(2026, 12, 21, 12, 0), rng=FixedRng(180))
    assert slots_wide == [msk(2026, 12, 21, 12, 0), msk(2026, 12, 21, 15, 0)]


def test_plan_slots_respects_window(config: Config, state: State) -> None:
    slots = limits.plan_slots(state, config, 7, now=msk(2026, 12, 21, 9, 0), rng=FixedRng(90))
    assert slots[:6] == [
        msk(2026, 12, 21, 9, 0),
        msk(2026, 12, 21, 10, 30),
        msk(2026, 12, 21, 12, 0),
        msk(2026, 12, 21, 13, 30),
        msk(2026, 12, 21, 15, 0),
        msk(2026, 12, 21, 16, 30),
    ]
    # 7th slot: the 6-send window frees at 09:00 + 16h = 01:00 (quiet) -> 09:00 next day.
    assert slots[6] == msk(2026, 12, 22, 9, 0)


def test_plan_slots_moves_quiet_now_to_morning(config: Config, state: State) -> None:
    slots = limits.plan_slots(state, config, 1, now=msk(2026, 12, 21, 7, 0), rng=FixedRng(90))
    assert slots == [msk(2026, 12, 21, 9, 0)]
    assert limits.plan_slots(state, config, 0, now=FIXED_NOW) == []


def test_can_send_allowed_now(config: Config, state: State) -> None:
    project = add_pending(state)
    decision = limits.can_send(project, state, config, now=FIXED_NOW)
    assert decision.allowed is True
    assert decision.next_at == FIXED_NOW


def test_can_send_blocked_by_gap(config: Config, state: State) -> None:
    add_send(state, 1, at=msk(2026, 12, 21, 12, 0), gap_minutes=120)
    project = add_pending(state, 920001, "buyer_new")
    decision = limits.can_send(project, state, config, now=msk(2026, 12, 21, 13, 0))
    assert decision.allowed is False
    assert "лимит" in decision.reason
    assert decision.next_at == msk(2026, 12, 21, 14, 0)


def test_can_send_blocked_by_window(config: Config, state: State) -> None:
    start = msk(2026, 12, 21, 9, 0)
    for index in range(6):
        add_send(state, index + 1, at=start + timedelta(hours=index), gap_minutes=60, buyer=f"buyer_{index}")
    project = add_pending(state, 920001, "buyer_new")
    decision = limits.can_send(project, state, config, now=msk(2026, 12, 21, 14, 30))
    assert decision.allowed is False
    assert decision.next_at == msk(2026, 12, 22, 9, 0)


def test_can_send_blocked_by_quiet_hours(config: Config, state: State) -> None:
    project = add_pending(state)
    decision = limits.can_send(project, state, config, now=msk(2026, 12, 21, 23, 0))
    assert decision.allowed is False
    assert decision.next_at == msk(2026, 12, 22, 9, 0)


def test_can_send_blocks_duplicate_project(config: Config, state: State) -> None:
    project = add_pending(state)
    assert limits.can_send(project, state, config, now=FIXED_NOW).allowed is True
    state.mark(project.id, "prepared", now=FIXED_NOW)
    blocked = limits.can_send(project, state, config, now=FIXED_NOW)
    assert blocked.allowed is False
    assert "подготовлен" in blocked.reason
    state.mark(project.id, "sent", now=FIXED_NOW, gap_minutes=90)
    sent = limits.can_send(project, state, config, now=FIXED_NOW + timedelta(hours=5))
    assert sent.allowed is False
    assert "уже отправлен" in sent.reason


def test_can_send_accepts_state_row_mapping(config: Config, state: State) -> None:
    project = add_pending(state)
    row = state.project_row(project.id)
    assert row is not None
    assert limits.can_send(row, state, config, now=FIXED_NOW).allowed is True


def test_buyer_cooldown_30_days(config: Config, state: State) -> None:
    sent_at = msk(2026, 12, 1, 12, 0)
    add_send(state, 1, at=sent_at, gap_minutes=90, buyer="buyer_one")
    same_buyer = add_pending(state, 920001, "BUYER_ONE")
    decision = limits.can_send(same_buyer, state, config, now=msk(2026, 12, 11, 12, 0))
    assert decision.allowed is False
    assert "buyer_one" in decision.reason.lower()
    assert decision.next_at == sent_at + timedelta(days=30)
    after = limits.can_send(same_buyer, state, config, now=sent_at + timedelta(days=30, minutes=1))
    assert after.allowed is True


def test_other_buyer_is_not_blocked_by_cooldown(config: Config, state: State) -> None:
    add_send(state, 1, at=msk(2026, 12, 20, 12, 0), gap_minutes=90, buyer="buyer_one")
    other = add_pending(state, 920002, "buyer_two")
    decision = limits.can_send(other, state, config, now=msk(2026, 12, 21, 12, 0))
    assert decision.allowed is True


def test_unknown_status_blocks_everything(config: Config, state: State) -> None:
    project = add_pending(state)
    state.mark(project.id, "unknown", now=FIXED_NOW)
    assert limits.plan_slots(state, config, 3, now=FIXED_NOW) == []
    assert limits.next_allowed_at(state, config, now=FIXED_NOW) is None
    decision = limits.can_send(project, state, config, now=FIXED_NOW)
    assert decision.allowed is False
    assert "unknown" in decision.reason
    state.mark(project.id, "skipped", now=FIXED_NOW)
    assert limits.plan_slots(state, config, 1, now=FIXED_NOW) == [FIXED_NOW]


def test_limit_status_snapshot(config: Config, state: State) -> None:
    add_send(state, 1, at=FIXED_NOW - timedelta(hours=2), gap_minutes=90, buyer="buyer_a")
    add_send(state, 2, at=FIXED_NOW - timedelta(hours=1), gap_minutes=90, buyer="buyer_b")
    add_pending(state, 920001, "buyer_c")
    snapshot = limits.limit_status(state, config, now=FIXED_NOW)
    assert snapshot["active_now"] is True
    assert snapshot["sends_in_window"] == 2
    assert snapshot["max_per_window"] == 6
    assert snapshot["remaining_in_window"] == 4
    assert snapshot["last_send"] == FIXED_NOW - timedelta(hours=1)
    assert snapshot["next_allowed"] == FIXED_NOW + timedelta(minutes=30)
    assert snapshot["blocked_unknown"] is False
    assert snapshot["queue_counts"] == {"pending": 1, "sent": 2}
    assert snapshot["sends_total"] == 2
    assert snapshot["buyers_total"] == 2


def test_limit_status_reports_unknown(config: Config, state: State) -> None:
    project = add_pending(state)
    state.mark(project.id, "unknown", now=FIXED_NOW)
    snapshot = limits.limit_status(state, config, now=FIXED_NOW)
    assert snapshot["blocked_unknown"] is True
    assert snapshot["unknown_projects"] == [project.id]
    assert snapshot["next_allowed"] is None
