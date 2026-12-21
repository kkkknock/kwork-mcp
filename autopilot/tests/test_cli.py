"""End-to-end CLI tests using the JSON fixture (no network)."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from autopilot import cli, fetch
from autopilot.models import to_iso
from autopilot.state import State

from .helpers import FIXED_NOW, STATE_FIXTURE

NOW = "2026-12-21T09:00:00+00:00"  # 12:00 MSK


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    data_dir = tmp_path / "data"
    monkeypatch.setenv("AUTOPILOT_DATA_DIR", str(data_dir))
    return {"db": tmp_path / "autopilot.db", "data_dir": data_dir}


def run_cli(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = cli.main(list(args))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def scan_fixture(capsys: pytest.CaptureFixture[str], env: dict[str, Any]) -> None:
    code, out, err = run_cli(capsys, "--db", str(env["db"]), "scan", "--fixture", str(STATE_FIXTURE), "--now", NOW)
    assert code == 0, err
    assert "Прошло фильтры: 4" in out


def test_scan_fixture_writes_db_and_prints_top(capsys: pytest.CaptureFixture[str], env: dict[str, Any]) -> None:
    code, out, err = run_cli(capsys, "--db", str(env["db"]), "scan", "--fixture", str(STATE_FIXTURE), "--now", NOW)
    assert code == 0, err
    assert "Режим: dry-run" in out
    assert "Собрано заказов: 15" in out
    assert "Прошло фильтры: 4, отсеяно: 11" in out
    assert "Причины отсева:" in out
    assert "Топ-4:" in out
    assert "#900015" in out and "#900002" in out
    assert "почему:" in out
    assert "Дальше: python -m autopilot queue" in out
    with State(env["db"]) as state:
        assert state.project_counts() == {"new": 4, "skipped": 11}
        assert state.project_status(900001) == "new"
        assert state.project_status(900004) == "skipped"
        assert state.project_status(900011) == "skipped"


def test_scan_limit_and_top(capsys: pytest.CaptureFixture[str], env: dict[str, Any]) -> None:
    code, out, _ = run_cli(
        capsys,
        "--db",
        str(env["db"]),
        "scan",
        "--fixture",
        str(STATE_FIXTURE),
        "--top",
        "1",
        "--limit",
        "3",
        "--now",
        NOW,
    )
    assert code == 0
    assert "Собрано заказов: 3" in out
    assert "Топ-1:" in out


def test_scan_offline_reads_cache(capsys: pytest.CaptureFixture[str], env: dict[str, Any]) -> None:
    projects = fetch.load_fixture(STATE_FIXTURE)
    cache = env["data_dir"] / "projects.json"
    fetch.save_cache(cache, projects, 3, 1)
    code, out, err = run_cli(capsys, "--db", str(env["db"]), "scan", "--offline", "--now", NOW)
    assert code == 0, err
    assert "кэш" in out
    assert "Прошло фильтры: 4" in out


def test_scan_offline_without_cache_fails(capsys: pytest.CaptureFixture[str], env: dict[str, Any]) -> None:
    code, _, err = run_cli(capsys, "--db", str(env["db"]), "scan", "--offline", "--now", NOW)
    assert code == 1
    assert "Ошибка:" in err


def test_scan_network_error_returns_1(
    capsys: pytest.CaptureFixture[str], env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(**kwargs: Any) -> Any:
        raise fetch.FetchError("нет сети")

    monkeypatch.setattr(fetch, "fetch_projects", boom)
    code, _, err = run_cli(capsys, "--db", str(env["db"]), "scan", "--now", NOW)
    assert code == 1
    assert "нет сети" in err


def test_bad_config_returns_2(capsys: pytest.CaptureFixture[str], env: dict[str, Any], tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("profile: {}\n", encoding="utf-8")
    code, _, err = run_cli(capsys, "--config", str(bad), "status")
    assert code == 2
    assert "Ошибка конфигурации" in err


def test_queue_without_scan(capsys: pytest.CaptureFixture[str], env: dict[str, Any]) -> None:
    code, out, _ = run_cli(capsys, "--db", str(env["db"]), "queue", "--now", NOW)
    assert code == 0
    assert "Нет подходящих проектов" in out


def test_next_with_empty_queue(capsys: pytest.CaptureFixture[str], env: dict[str, Any]) -> None:
    code, out, _ = run_cli(capsys, "--db", str(env["db"]), "next", "--now", NOW)
    assert code == 0
    assert "Очередь пуста" in out


def test_status_initial(capsys: pytest.CaptureFixture[str], env: dict[str, Any]) -> None:
    code, out, _ = run_cli(capsys, "--db", str(env["db"]), "status", "--now", NOW)
    assert code == 0
    assert "Профиль:" in out
    assert "Лимит: 0 / 6 за 16 ч" in out
    assert "Очередь: пусто" in out
    assert "dry-run" in out


def test_full_queue_next_mark_flow(capsys: pytest.CaptureFixture[str], env: dict[str, Any]) -> None:
    db = str(env["db"])
    scan_fixture(capsys, env)

    code, out, err = run_cli(capsys, "--db", db, "queue", "--top", "4", "--now", NOW)
    assert code == 0, err
    assert "Добавлено в очередь: 4" in out
    assert "Отклики не отправлялись" in out

    with State(env["db"]) as state:
        rows = state.pending_queue()
        assert len(rows) == 4
        first = rows[0]
        second = rows[1]
        assert first["status"] == "pending"
        assert first["price"] > 0
        assert 700 <= len(first["draft_text"]) <= 1200
        assert first["duration_days"] >= 2
        assert first["offer_title"]
        # First slot is "now"; the rest are spaced by a random 90-180 min gap.
        assert first["due_at"] == to_iso(FIXED_NOW)
        second_due = second["due_at"]
        assert second_due is not None

    code, out, err = run_cli(capsys, "--db", db, "next", "--now", NOW)
    assert code == 0, err
    first_id = first["project_id"]
    assert f"Следующий отклик: #{first_id}" in out
    assert "--- ЧЕРНОВИК" in out
    assert "--- КОНЕЦ ЧЕРНОВИКА ---" in out
    assert f"project_id: {first_id}" in out
    assert f"price: {round(first['price'])}" in out
    assert f"duration_days: {first['duration_days']}" in out
    assert "prepare_write" in out
    assert "commit_write" in out
    assert "https://kwork.ru/projects/" in out

    # Draft is already prepared -> next should not offer it again.
    code, out, err = run_cli(capsys, "--db", db, "mark", str(first_id), "prepared", "--now", NOW)
    assert code == 0, err
    assert f"Проект #{first_id}: статус → prepared" in out

    code, out, _ = run_cli(capsys, "--db", db, "next", "--now", NOW)
    assert code == 0
    assert "Сейчас отправлять нельзя." in out
    assert f"#{first_id}: по проекту #{first_id} отклик уже подготовлен" in out

    code, out, err = run_cli(capsys, "--db", db, "mark", str(first_id), "sent", "--now", NOW)
    assert code == 0, err
    assert "Отправка записана" in out
    assert "Следующий отклик не раньше" in out

    with State(env["db"]) as state:
        sends = state.sends()
        assert len(sends) == 1
        assert sends[0]["project_id"] == first_id
        assert 90 <= sends[0]["gap_minutes"] <= 180
        assert state.queue_item(first_id)["status"] == "sent"  # type: ignore[index]

    # Same moment: gap blocks the second item.
    code, out, _ = run_cli(capsys, "--db", db, "next", "--now", NOW)
    assert code == 0
    assert "Сейчас отправлять нельзя." in out
    assert "Следующий слот:" in out

    # Four hours later the gap (<= 3h) has passed and the second slot is due.
    later = (FIXED_NOW + timedelta(hours=4)).isoformat()
    code, out, _ = run_cli(capsys, "--db", db, "next", "--now", later)
    assert code == 0
    assert f"Следующий отклик: #{second['project_id']}" in out

    code, out, _ = run_cli(capsys, "--db", db, "status", "--now", NOW)
    assert code == 0
    assert "Лимит: 1 / 6 за 16 ч" in out
    assert "Очередь: pending: 3, prepared: 1, sent: 1" in out or "Очередь: pending: 3, sent: 1" in out
    assert "Всего отправок: 1" in out


def test_mark_unknown_blocks_next(capsys: pytest.CaptureFixture[str], env: dict[str, Any]) -> None:
    db = str(env["db"])
    scan_fixture(capsys, env)
    code, _, err = run_cli(capsys, "--db", db, "queue", "--top", "1", "--now", NOW)
    assert code == 0, err
    with State(env["db"]) as state:
        project_id = state.pending_queue()[0]["project_id"]

    code, out, err = run_cli(capsys, "--db", db, "mark", str(project_id), "unknown", "--now", NOW)
    assert code == 0, err
    assert "unknown" in out

    code, out, _ = run_cli(capsys, "--db", db, "next", "--now", NOW)
    assert code == 1
    assert "unknown" in out

    code, out, _ = run_cli(capsys, "--db", db, "status", "--now", NOW)
    assert code == 0
    assert "БЛОК" in out

    code, out, _ = run_cli(capsys, "--db", db, "queue", "--top", "1", "--now", NOW)
    assert code == 1
    assert "unknown" in out


def test_mark_missing_queue_item_returns_1(capsys: pytest.CaptureFixture[str], env: dict[str, Any]) -> None:
    code, _, err = run_cli(capsys, "--db", str(env["db"]), "mark", "999999", "sent", "--now", NOW)
    assert code == 1
    assert "не стоит в очереди" in err


def test_no_dry_run_is_ignored(capsys: pytest.CaptureFixture[str], env: dict[str, Any]) -> None:
    code, out, _ = run_cli(capsys, "--db", str(env["db"]), "--no-dry-run", "status", "--now", NOW)
    assert code == 0
    assert "не отправляет отклики" in out
    assert "dry-run" in out


def test_verbose_flag_logs_to_stderr(capsys: pytest.CaptureFixture[str], env: dict[str, Any]) -> None:
    code, _, _ = run_cli(capsys, "--db", str(env["db"]), "--verbose", "status", "--now", NOW)
    assert code == 0


def test_queue_min_score_filters(capsys: pytest.CaptureFixture[str], env: dict[str, Any]) -> None:
    scan_fixture(capsys, env)
    code, out, _ = run_cli(capsys, "--db", str(env["db"]), "queue", "--top", "4", "--min-score", "99", "--now", NOW)
    assert code == 0
    assert "Нет подходящих проектов" in out
