"""Tests for autopilot.state (SQLite schema and transitions)."""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from autopilot.models import to_iso
from autopilot.state import State, StateError

from .helpers import FIXED_NOW, make_project


def test_schema_creates_all_tables(tmp_path: Path) -> None:
    db_path = tmp_path / "nested" / "autopilot.db"
    with State(db_path) as state:
        rows = state.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        tables = {row["name"] for row in rows}
        assert {"projects", "queue", "sends", "buyers", "meta"}.issubset(tables)
        columns = {row["name"] for row in state.conn.execute("PRAGMA table_info(projects)").fetchall()}
        assert {
            "id",
            "title",
            "budget",
            "max_days",
            "offers",
            "buyer",
            "score",
            "status",
            "first_seen",
            "last_seen",
        }.issubset(columns)
        queue_columns = {row["name"] for row in state.conn.execute("PRAGMA table_info(queue)").fetchall()}
        assert {"project_id", "draft_text", "price", "status", "created_at", "due_at"}.issubset(queue_columns)
        send_columns = {row["name"] for row in state.conn.execute("PRAGMA table_info(sends)").fetchall()}
        assert {"project_id", "buyer", "sent_at"}.issubset(send_columns)
        buyer_columns = {row["name"] for row in state.conn.execute("PRAGMA table_info(buyers)").fetchall()}
        assert {"username", "last_offer_at"}.issubset(buyer_columns)


def test_init_schema_migrates_old_projects_table(tmp_path: Path) -> None:
    db_path = tmp_path / "old.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE projects (
            id INTEGER PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
            budget REAL NOT NULL DEFAULT 0, possible_budget REAL NOT NULL DEFAULT 0,
            max_days INTEGER NOT NULL DEFAULT 0, offers INTEGER NOT NULL DEFAULT 0,
            buyer TEXT NOT NULL DEFAULT '', buyer_wants INTEGER NOT NULL DEFAULT 0,
            buyer_hired INTEGER NOT NULL DEFAULT 0, category_id TEXT NOT NULL DEFAULT '',
            time_left TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT '',
            files_count INTEGER NOT NULL DEFAULT 0, score REAL NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'new', skip_reason TEXT NOT NULL DEFAULT '',
            first_seen TEXT NOT NULL, last_seen TEXT NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()
    with State(db_path) as state:
        state.upsert_project(make_project(), score=10.0, now=FIXED_NOW)
        restored = state.project(910000)
        assert restored is not None
        assert restored.id == 910000


def test_schema_is_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "autopilot.db"
    with State(db_path) as first:
        first.upsert_project(make_project(), score=50.0, now=FIXED_NOW)
    with State(db_path) as second:
        row = second.project_row(910000)
        assert row is not None
        assert row["score"] == 50.0


def test_upsert_project_insert_and_update(state: State) -> None:
    project = make_project()
    state.upsert_project(project, score=40.0, status="new", now=FIXED_NOW)
    row = state.project_row(project.id)
    assert row is not None
    assert row["title"] == project.name
    assert row["budget"] == 6000.0
    assert row["offers"] == 3
    assert row["buyer"] == "buyer_one"
    assert row["first_seen"] == row["last_seen"]

    later = FIXED_NOW + timedelta(hours=2)
    updated = make_project(budget=7000.0, offers_count=9)
    state.upsert_project(updated, score=55.0, status="new", now=later)
    row = state.project_row(project.id)
    assert row is not None
    assert row["budget"] == 7000.0
    assert row["offers"] == 9
    assert row["score"] == 55.0
    assert row["first_seen"] < row["last_seen"]


def test_upsert_keeps_queued_and_sent_status(state: State) -> None:
    project = make_project()
    state.upsert_project(project, score=40.0, status="new", now=FIXED_NOW)
    assert state.queue_project(project.id, "draft", 6000.0, due_at=FIXED_NOW, now=FIXED_NOW) is True
    assert state.project_status(project.id) == "queued"

    state.upsert_project(project, score=10.0, status="skipped", skip_reason="бюджет", now=FIXED_NOW)
    assert state.project_status(project.id) == "queued"

    state.mark(project.id, "sent", now=FIXED_NOW, gap_minutes=90)
    state.upsert_project(project, score=10.0, status="skipped", skip_reason="бюджет", now=FIXED_NOW)
    assert state.project_status(project.id) == "sent"


def test_skipped_status_and_reason_are_stored(state: State) -> None:
    state.upsert_project(
        make_project(id=1, budget=100.0), score=0.0, status="skipped", skip_reason="бюджет 100 ₽", now=FIXED_NOW
    )
    row = state.project_row(1)
    assert row is not None
    assert row["status"] == "skipped"
    assert row["skip_reason"] == "бюджет 100 ₽"


def test_queue_project_dedup_and_project_status(state: State) -> None:
    project = make_project()
    state.upsert_project(project, now=FIXED_NOW)
    assert state.is_queued(project.id) is False
    assert (
        state.queue_project(
            project.id, "текст", 6000.0, due_at=FIXED_NOW, offer_title="Заголовок", duration_days=5, now=FIXED_NOW
        )
        is True
    )
    assert state.queue_project(project.id, "другой", 6000.0, due_at=FIXED_NOW, now=FIXED_NOW) is False
    assert state.is_queued(project.id) is True
    assert state.project_status(project.id) == "queued"
    item = state.queue_item(project.id)
    assert item is not None
    assert item["status"] == "pending"
    assert item["draft_text"] == "текст"
    assert item["price"] == 6000.0
    assert item["offer_title"] == "Заголовок"
    assert item["duration_days"] == 5
    assert item["due_at"] == to_iso(FIXED_NOW)


def test_queue_project_unknown_project_raises(state: State) -> None:
    with pytest.raises(StateError, match="не найден"):
        state.queue_project(123, "draft", 1000.0, due_at=None, now=FIXED_NOW)


def test_mark_lifecycle_and_send_recording(state: State) -> None:
    project = make_project(buyer="buyer_one")
    state.upsert_project(project, now=FIXED_NOW)
    state.queue_project(project.id, "draft", 6000.0, due_at=FIXED_NOW, now=FIXED_NOW)

    assert state.mark(project.id, "approved", now=FIXED_NOW) == "ok"
    assert state.queue_item(project.id)["status"] == "approved"  # type: ignore[index]
    assert state.mark(project.id, "prepared", now=FIXED_NOW) == "ok"
    assert state.queue_item(project.id)["status"] == "prepared"  # type: ignore[index]

    sent_at = FIXED_NOW + timedelta(minutes=10)
    assert state.mark(project.id, "sent", now=sent_at, gap_minutes=137) == "ok"
    assert state.queue_item(project.id)["status"] == "sent"  # type: ignore[index]
    assert state.project_status(project.id) == "sent"
    sends = state.sends()
    assert len(sends) == 1
    assert sends[0]["project_id"] == project.id
    assert sends[0]["buyer"] == "buyer_one"
    assert sends[0]["sent_at"] == sent_at
    assert sends[0]["gap_minutes"] == 137
    assert state.buyer_last_offer("buyer_one") == sent_at
    assert state.buyers_count() == 1


def test_mark_sent_is_idempotent(state: State) -> None:
    project = make_project()
    state.upsert_project(project, now=FIXED_NOW)
    state.queue_project(project.id, "draft", 6000.0, due_at=None, now=FIXED_NOW)
    assert state.mark(project.id, "sent", now=FIXED_NOW, gap_minutes=90) == "ok"
    assert state.mark(project.id, "sent", now=FIXED_NOW + timedelta(minutes=5), gap_minutes=90) == "already"
    assert len(state.sends()) == 1
    assert state.buyer_last_offer("buyer_one") == FIXED_NOW


def test_mark_rejects_unknown_status_and_missing_queue_item(state: State) -> None:
    project = make_project()
    state.upsert_project(project, now=FIXED_NOW)
    with pytest.raises(StateError, match="не стоит в очереди"):
        state.mark(project.id, "sent", now=FIXED_NOW)
    state.queue_project(project.id, "draft", 6000.0, due_at=None, now=FIXED_NOW)
    with pytest.raises(StateError, match="неизвестный статус"):
        state.mark(project.id, "weird", now=FIXED_NOW)


def test_mark_skipped_updates_project(state: State) -> None:
    project = make_project()
    state.upsert_project(project, now=FIXED_NOW)
    state.queue_project(project.id, "draft", 6000.0, due_at=None, now=FIXED_NOW)
    assert state.mark(project.id, "skipped", now=FIXED_NOW) == "ok"
    assert state.queue_item(project.id)["status"] == "skipped"  # type: ignore[index]
    assert state.project_status(project.id) == "skipped"
    assert state.project_row(project.id)["skip_reason"] == "отклонено пользователем"  # type: ignore[index]


def test_mark_sent_cannot_be_rolled_back(state: State) -> None:
    project = make_project()
    state.upsert_project(project, now=FIXED_NOW)
    state.queue_project(project.id, "draft", 6000.0, due_at=None, now=FIXED_NOW)
    state.mark(project.id, "sent", now=FIXED_NOW, gap_minutes=90)
    for status in ("pending", "approved", "prepared", "skipped", "unknown"):
        with pytest.raises(StateError, match="не откатывается"):
            state.mark(project.id, status, now=FIXED_NOW)
    assert state.queue_item(project.id)["status"] == "sent"  # type: ignore[index]
    assert len(state.sends()) == 1


def test_mark_unknown_blocks_and_resolves(state: State) -> None:
    project = make_project()
    state.upsert_project(project, now=FIXED_NOW)
    state.queue_project(project.id, "draft", 6000.0, due_at=None, now=FIXED_NOW)
    state.mark(project.id, "unknown", now=FIXED_NOW)
    assert state.has_unknown() is True
    assert state.unknown_projects() == [project.id]
    assert state.queue_item(project.id)["status"] == "unknown"  # type: ignore[index]
    state.mark(project.id, "sent", now=FIXED_NOW + timedelta(minutes=1), gap_minutes=90)
    assert state.has_unknown() is False
    assert state.unknown_projects() == []
    assert len(state.sends()) == 1


def test_pending_queue_orders_by_due_at(state: State) -> None:
    for pid, due_offset in ((1, 3), (2, 1), (3, 2)):
        project = make_project(id=pid, buyer=f"buyer_{pid}")
        state.upsert_project(project, now=FIXED_NOW)
        state.queue_project(
            project.id, f"draft {pid}", 5000.0, due_at=FIXED_NOW + timedelta(hours=due_offset), now=FIXED_NOW
        )
    project4 = make_project(id=4, buyer="buyer_4")
    state.upsert_project(project4, now=FIXED_NOW)
    state.queue_project(project4.id, "draft 4", 5000.0, due_at=FIXED_NOW, now=FIXED_NOW)
    state.mark(4, "skipped", now=FIXED_NOW)

    pending = state.pending_queue()
    assert [item["project_id"] for item in pending] == [2, 3, 1]
    assert state.queue_counts() == {"pending": 3, "skipped": 1}


def test_was_offered_only_for_prepared_or_sent(state: State) -> None:
    project = make_project()
    state.upsert_project(project, now=FIXED_NOW)
    state.queue_project(project.id, "draft", 6000.0, due_at=None, now=FIXED_NOW)
    assert state.was_offered(project.id) is False
    state.mark(project.id, "approved", now=FIXED_NOW)
    assert state.was_offered(project.id) is False
    state.mark(project.id, "prepared", now=FIXED_NOW)
    assert state.was_offered(project.id) is True
    assert state.is_queued(project.id) is True


def test_buyer_last_offer_is_case_insensitive_and_uses_max(state: State) -> None:
    project = make_project(id=1, buyer="Buyer_Mixed")
    state.upsert_project(project, now=FIXED_NOW)
    state.queue_project(1, "draft", 5000.0, due_at=None, now=FIXED_NOW)
    state.mark(1, "sent", now=FIXED_NOW, gap_minutes=90)
    assert state.buyer_last_offer("buyer_mixed") == FIXED_NOW
    assert state.buyer_last_offer("BUYER_MIXED") == FIXED_NOW
    assert state.buyer_last_offer("other") is None
    assert state.buyer_last_offer("") is None


def test_meta_get_set(state: State) -> None:
    assert state.get_meta("cursor") is None
    assert state.get_meta("cursor", "0") == "0"
    state.set_meta("cursor", "42")
    state.set_meta("cursor", "43")
    assert state.get_meta("cursor") == "43"


def test_project_from_state_row_roundtrip(state: State) -> None:
    project = make_project(files_count=2)
    state.upsert_project(project, score=70.0, now=FIXED_NOW)
    restored = state.project(project.id)
    assert restored == project


def test_projects_by_status_filters_and_sorts(state: State) -> None:
    state.upsert_project(make_project(id=1), score=10.0, status="new", now=FIXED_NOW)
    state.upsert_project(make_project(id=2), score=80.0, status="new", now=FIXED_NOW)
    state.upsert_project(make_project(id=3), score=90.0, status="skipped", now=FIXED_NOW)
    rows = state.projects_by_status("new")
    assert [row["id"] for row in rows] == [2, 1]
    assert [row["id"] for row in state.projects_by_status("new", min_score=50.0)] == [2]
    assert state.project_counts() == {"new": 2, "skipped": 1}
    assert state.project(999) is None


def test_stats_snapshot(state: State) -> None:
    project = make_project()
    state.upsert_project(project, score=50.0, now=FIXED_NOW)
    state.queue_project(project.id, "draft", 6000.0, due_at=None, now=FIXED_NOW)
    state.mark(project.id, "sent", now=FIXED_NOW, gap_minutes=95)
    stats = state.stats()
    assert stats["queue"] == {"sent": 1}
    assert stats["sends_total"] == 1
    assert stats["buyers"] == 1
    assert stats["last_send"]["project_id"] == project.id
    assert stats["unknown"] == []


def test_reopening_database_keeps_data(tmp_path: Path) -> None:
    db_path = tmp_path / "autopilot.db"
    with State(db_path) as state:
        state.upsert_project(make_project(), score=42.0, now=FIXED_NOW)
        state.set_meta("last_scan", FIXED_NOW.isoformat())
    with sqlite3.connect(db_path) as conn:
        count = conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0]
        assert count == 1
