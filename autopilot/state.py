"""SQLite state for the autopilot: projects, queue, sends, buyers, meta."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from .models import Project, from_iso, now_utc, to_iso

VALID_QUEUE_STATUSES: tuple[str, ...] = ("pending", "approved", "prepared", "sent", "skipped", "unknown")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    budget REAL NOT NULL DEFAULT 0,
    possible_budget REAL NOT NULL DEFAULT 0,
    max_days INTEGER NOT NULL DEFAULT 0,
    offers INTEGER NOT NULL DEFAULT 0,
    buyer TEXT NOT NULL DEFAULT '',
    buyer_wants INTEGER NOT NULL DEFAULT 0,
    buyer_hired INTEGER NOT NULL DEFAULT 0,
    category_id TEXT NOT NULL DEFAULT '',
    time_left TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    activated_at TEXT NOT NULL DEFAULT '',
    files_count INTEGER NOT NULL DEFAULT 0,
    score REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'new',
    skip_reason TEXT NOT NULL DEFAULT '',
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL UNIQUE,
    offer_title TEXT NOT NULL DEFAULT '',
    draft_text TEXT NOT NULL,
    price REAL NOT NULL,
    duration_days INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    due_at TEXT
);

CREATE TABLE IF NOT EXISTS sends (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL,
    buyer TEXT NOT NULL DEFAULT '',
    sent_at TEXT NOT NULL,
    gap_minutes INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS buyers (
    username TEXT PRIMARY KEY,
    last_offer_at TEXT
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE INDEX IF NOT EXISTS idx_queue_status ON queue(status);
CREATE INDEX IF NOT EXISTS idx_queue_due ON queue(due_at);
CREATE INDEX IF NOT EXISTS idx_sends_sent_at ON sends(sent_at);
CREATE INDEX IF NOT EXISTS idx_sends_buyer ON sends(buyer);
CREATE INDEX IF NOT EXISTS idx_projects_status ON projects(status);
"""


class StateError(RuntimeError):
    """Raised on invalid state transitions (e.g. marking a project not in the queue)."""


def _rows_to_dicts(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(row) for row in rows]


class State:
    """Thin SQLite wrapper. All timestamps are stored as UTC ISO-8601 strings."""

    def __init__(self, db_path: str | Path) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), timeout=10)
        self.conn.row_factory = sqlite3.Row
        self.init_schema()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> State:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def init_schema(self) -> None:
        with self.conn:
            self.conn.executescript(SCHEMA_SQL)
            # Additive migrations for databases created by earlier versions.
            self._ensure_column("projects", "activated_at", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column("sends", "gap_minutes", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column("queue", "offer_title", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column("queue", "duration_days", "INTEGER NOT NULL DEFAULT 0")

    def _ensure_column(self, table: str, column: str, ddl: str) -> None:
        columns = {str(row["name"]) for row in self.conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in columns:
            self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    # --- projects -----------------------------------------------------------

    def upsert_project(
        self,
        project: Project,
        score: float = 0.0,
        status: str = "new",
        skip_reason: str = "",
        now: datetime | None = None,
    ) -> None:
        """Insert or refresh a project; queued/sent projects keep their status."""
        ts = to_iso(now_utc(now))
        self.conn.execute(
            """
            INSERT INTO projects (
                id, title, description, budget, possible_budget, max_days, offers, buyer,
                buyer_wants, buyer_hired, category_id, time_left, created_at, activated_at, files_count,
                score, status, skip_reason, first_seen, last_seen
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                title = excluded.title,
                description = excluded.description,
                budget = excluded.budget,
                possible_budget = excluded.possible_budget,
                max_days = excluded.max_days,
                offers = excluded.offers,
                buyer = excluded.buyer,
                buyer_wants = excluded.buyer_wants,
                buyer_hired = excluded.buyer_hired,
                category_id = excluded.category_id,
                time_left = excluded.time_left,
                created_at = excluded.created_at,
                activated_at = excluded.activated_at,
                files_count = excluded.files_count,
                score = excluded.score,
                status = CASE
                    WHEN projects.status IN ('queued', 'sent') THEN projects.status
                    ELSE excluded.status
                END,
                skip_reason = CASE
                    WHEN projects.status IN ('queued', 'sent') THEN projects.skip_reason
                    ELSE excluded.skip_reason
                END,
                last_seen = excluded.last_seen
            """,
            (
                project.id,
                project.name,
                project.description,
                project.budget,
                project.possible_budget,
                project.max_days,
                project.offers_count,
                project.buyer,
                project.buyer_wants,
                project.buyer_hired,
                project.category_id,
                project.time_left,
                to_iso(project.created_at) or "",
                to_iso(project.activated_at) or "",
                project.files_count,
                score,
                status,
                skip_reason,
                ts,
                ts,
            ),
        )
        self.conn.commit()

    def project_row(self, project_id: int) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM projects WHERE id = ?", (int(project_id),)).fetchone()
        return dict(row) if row else None

    def project(self, project_id: int) -> Project | None:
        row = self.project_row(project_id)
        return Project.from_state_row(row) if row else None

    def project_status(self, project_id: int) -> str | None:
        row = self.conn.execute("SELECT status FROM projects WHERE id = ?", (int(project_id),)).fetchone()
        return str(row["status"]) if row else None

    def projects_by_status(self, status: str, min_score: float = 0.0) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM projects WHERE status = ? AND score >= ? ORDER BY score DESC, id DESC",
            (status, float(min_score)),
        ).fetchall()
        return _rows_to_dicts(rows)

    def project_counts(self) -> dict[str, int]:
        rows = self.conn.execute("SELECT status, COUNT(*) AS n FROM projects GROUP BY status").fetchall()
        return {str(row["status"]): int(row["n"]) for row in rows}

    # --- queue --------------------------------------------------------------

    def queue_project(
        self,
        project_id: int,
        draft_text: str,
        price: float,
        due_at: datetime | None,
        offer_title: str = "",
        duration_days: int = 0,
        now: datetime | None = None,
    ) -> bool:
        """Add a project to the queue. Returns False when it is already queued or sent."""
        pid = int(project_id)
        if self.project_row(pid) is None:
            raise StateError(f"проект #{pid} не найден в базе (сначала scan)")
        if self.is_queued(pid) or self.has_send(pid):
            return False
        ts = to_iso(now_utc(now))
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO queue (project_id, offer_title, draft_text, price, duration_days, status, created_at, due_at)
                VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (pid, offer_title, draft_text, float(price), int(duration_days), ts, to_iso(due_at)),
            )
            self.conn.execute(
                "UPDATE projects SET status = 'queued', skip_reason = '' WHERE id = ? AND status != 'sent'",
                (pid,),
            )
        return True

    def queue_item(self, project_id: int) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM queue WHERE project_id = ?", (int(project_id),)).fetchone()
        return dict(row) if row else None

    def queue_rows(self, statuses: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
        if statuses:
            placeholders = ", ".join("?" for _ in statuses)
            rows = self.conn.execute(
                f"SELECT * FROM queue WHERE status IN ({placeholders}) ORDER BY COALESCE(due_at, created_at), id",
                statuses,
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM queue ORDER BY COALESCE(due_at, created_at), id").fetchall()
        return _rows_to_dicts(rows)

    def pending_queue(self) -> list[dict[str, Any]]:
        """Queue items that still expect an offer: pending, approved, prepared."""
        return self.queue_rows(("pending", "approved", "prepared"))

    def queue_counts(self) -> dict[str, int]:
        rows = self.conn.execute("SELECT status, COUNT(*) AS n FROM queue GROUP BY status").fetchall()
        return {str(row["status"]): int(row["n"]) for row in rows}

    def is_queued(self, project_id: int) -> bool:
        """True when the project already has any queue entry or a recorded send."""
        row = self.conn.execute(
            "SELECT 1 FROM queue WHERE project_id = ? UNION ALL SELECT 1 FROM sends WHERE project_id = ? LIMIT 1",
            (int(project_id), int(project_id)),
        ).fetchone()
        return row is not None

    def mark(
        self,
        project_id: int,
        status: str,
        now: datetime | None = None,
        gap_minutes: int | None = None,
    ) -> str:
        """Update a queue item status. Returns ``"ok"`` or ``"already"`` (sent twice)."""
        if status not in VALID_QUEUE_STATUSES:
            raise StateError(f"неизвестный статус {status!r}; допустимы: {', '.join(VALID_QUEUE_STATUSES)}")
        pid = int(project_id)
        item = self.queue_item(pid)
        if item is None:
            raise StateError(f"проект #{pid} не стоит в очереди (сначала queue)")
        moment = now_utc(now)
        ts = to_iso(moment)
        if item["status"] == "sent" and status != "sent":
            raise StateError(f"проект #{pid} уже отправлен; статус sent не откатывается")
        if status == "sent":
            if item["status"] == "sent" or self.has_send(pid):
                return "already"
            project = self.project_row(pid)
            buyer = str(project["buyer"] or "") if project else ""
            gap = int(gap_minutes) if gap_minutes is not None else 0
            with self.conn:
                self.conn.execute(
                    "INSERT INTO sends (project_id, buyer, sent_at, gap_minutes) VALUES (?, ?, ?, ?)",
                    (pid, buyer, ts, gap),
                )
                if buyer:
                    self.conn.execute(
                        """
                        INSERT INTO buyers (username, last_offer_at) VALUES (?, ?)
                        ON CONFLICT(username) DO UPDATE SET last_offer_at = excluded.last_offer_at
                        """,
                        (buyer, ts),
                    )
                self.conn.execute("UPDATE queue SET status = 'sent' WHERE project_id = ?", (pid,))
                self.conn.execute("UPDATE projects SET status = 'sent' WHERE id = ?", (pid,))
            return "ok"
        with self.conn:
            self.conn.execute("UPDATE queue SET status = ? WHERE project_id = ?", (status, pid))
            if status == "skipped":
                self.conn.execute(
                    "UPDATE projects SET status = 'skipped', skip_reason = 'отклонено пользователем' "
                    "WHERE id = ? AND status != 'sent'",
                    (pid,),
                )
            elif status in ("pending", "approved", "prepared", "unknown"):
                self.conn.execute("UPDATE projects SET status = 'queued' WHERE id = ? AND status != 'sent'", (pid,))
        return "ok"

    # --- sends / buyers -----------------------------------------------------

    def sends(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM sends ORDER BY sent_at, id").fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["sent_at"] = from_iso(item["sent_at"])
            result.append(item)
        return result

    def last_send(self) -> dict[str, Any] | None:
        sends = self.sends()
        return sends[-1] if sends else None

    def has_send(self, project_id: int) -> bool:
        row = self.conn.execute("SELECT 1 FROM sends WHERE project_id = ? LIMIT 1", (int(project_id),)).fetchone()
        return row is not None

    def was_offered(self, project_id: int) -> bool:
        """True when the offer was sent or prepared for this project."""
        if self.has_send(project_id):
            return True
        item = self.queue_item(project_id)
        return bool(item and item["status"] in ("prepared", "sent"))

    def buyer_last_offer(self, buyer: str) -> datetime | None:
        """Latest offer timestamp for a buyer username (case-insensitive)."""
        if not buyer:
            return None
        candidates: list[datetime] = []
        row = self.conn.execute(
            "SELECT MAX(last_offer_at) AS ts FROM buyers WHERE lower(username) = lower(?)", (buyer,)
        ).fetchone()
        ts = from_iso(row["ts"]) if row and row["ts"] else None
        if ts is not None:
            candidates.append(ts)
        row = self.conn.execute(
            "SELECT MAX(sent_at) AS ts FROM sends WHERE lower(buyer) = lower(?)", (buyer,)
        ).fetchone()
        ts = from_iso(row["ts"]) if row and row["ts"] else None
        if ts is not None:
            candidates.append(ts)
        return max(candidates) if candidates else None

    def buyers_count(self) -> int:
        row = self.conn.execute("SELECT COUNT(*) AS n FROM buyers").fetchone()
        return int(row["n"]) if row else 0

    def has_unknown(self) -> bool:
        row = self.conn.execute("SELECT 1 FROM queue WHERE status = 'unknown' LIMIT 1").fetchone()
        return row is not None

    def unknown_projects(self) -> list[int]:
        rows = self.conn.execute("SELECT project_id FROM queue WHERE status = 'unknown' ORDER BY id").fetchall()
        return [int(row["project_id"]) for row in rows]

    # --- meta ---------------------------------------------------------------

    def set_meta(self, key: str, value: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default

    # --- misc ---------------------------------------------------------------

    def stats(self) -> dict[str, Any]:
        last = self.last_send()
        return {
            "projects": self.project_counts(),
            "queue": self.queue_counts(),
            "sends_total": len(self.sends()),
            "buyers": self.buyers_count(),
            "last_send": last,
            "unknown": self.unknown_projects(),
        }
