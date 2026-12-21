"""Tests for autopilot.fetch (all network access is faked)."""

from __future__ import annotations

import json
import random
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
import requests

from autopilot import fetch
from autopilot.models import MSK_FIXED, Project, parse_time_left_hours

from .helpers import STATE_FIXTURE


class FakeResponse:
    def __init__(self, status_code: int, text: str = "") -> None:
        self.status_code = status_code
        self.text = text


class FakeSession:
    def __init__(self, handler: Any) -> None:
        self.handler = handler
        self.calls: list[dict[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append({"url": url, **kwargs})
        result = self.handler(url, kwargs)
        if isinstance(result, Exception):
            raise result
        return result


def _html_with_state(payload: dict[str, Any]) -> str:
    return (
        "<html><head><script>window.actor_lang='ru';"
        f"window.stateData={json.dumps(payload, ensure_ascii=False)};"
        "window.other=1;</script></head><body></body></html>"
    )


def _page_payload(project_ids: list[int], last_page: int = 3, page: int = 1) -> dict[str, Any]:
    data = [
        {
            "id": pid,
            "name": f"Telegram-бот #{pid}",
            "description": "Нужен Telegram-бот на aiogram 3 для записи клиентов.",
            "priceLimit": "5000.00",
            "possiblePriceLimit": 15000,
            "max_days": "7",
            "kwork_count": 2,
            "timeLeft": "1 д. 5 ч.",
            "category_id": "41",
            "status": "active",
            "date_create": "2026-12-21 10:00:00",
            "files": [],
            "user": {"username": f"buyer_{pid}", "data": {"wants_count": "5", "wants_hired_percent": "50"}},
        }
        for pid in project_ids
    ]
    return {
        "wantsListData": {
            "pagination": {
                "current_page": page,
                "last_page": last_page,
                "per_page": 12,
                "total": len(data),
                "data": data,
            }
        }
    }


def test_extract_state_data_parses_json(state_payload: dict[str, Any]) -> None:
    html = _html_with_state(state_payload)
    data = fetch.extract_state_data(html)
    assert data == state_payload


def test_extract_state_data_allows_spaces_around_equals() -> None:
    html = '<script>window.stateData = {"a": {"b": 1}};</script>'
    assert fetch.extract_state_data(html) == {"a": {"b": 1}}


def test_extract_state_data_handles_braces_and_quotes_inside_strings() -> None:
    tricky = {
        "description": 'Текст с "} и { и \\" кавычками }',
        "nested": {"a": "b", "list": ["}", "{", '\\"']},
        "end": True,
    }
    html = "<script>window.stateData=" + json.dumps(tricky, ensure_ascii=False) + ";</script>"
    assert fetch.extract_state_data(html) == tricky


def test_extract_state_data_missing_marker_returns_none() -> None:
    assert fetch.extract_state_data("<html>no data</html>") is None
    assert fetch.extract_state_data("<html>window.stateData = 42;</html>") is None


def test_extract_state_data_broken_json_raises() -> None:
    with pytest.raises(fetch.FetchError):
        fetch.extract_state_data("window.stateData={broken};")
    with pytest.raises(fetch.FetchError):
        fetch.extract_state_data('window.stateData={"a": 1')


def test_parse_state_projects_fields(state_payload: dict[str, Any]) -> None:
    projects, last_page = fetch.parse_state_projects(state_payload)
    assert last_page == 3
    assert len(projects) == 15
    first = projects[0]
    assert first.id == 900001
    assert first.name == "Telegram-бот записи на приём"
    assert first.budget == 3000.0
    assert first.possible_budget == 9000.0
    assert first.max_days == 10
    assert first.offers_count == 4
    assert first.buyer == "client_bot"
    assert first.buyer_wants == 12
    assert first.buyer_hired == 60
    assert first.category_id == "41"
    assert first.status == "active"
    assert first.time_left == "1 д. 23 ч."
    assert first.time_left_hours == 47.0
    assert first.created_at == datetime(2026, 12, 21, 10, 0, tzinfo=MSK_FIXED)
    assert first.url == "https://kwork.ru/projects/900001"


def test_parse_state_projects_reads_reactivation_time() -> None:
    raw = _page_payload([7])["wantsListData"]["pagination"]["data"][0]
    raw["date_create"] = "2026-01-22 12:43:22"
    raw["date_active"] = "2026-12-21 10:00:00"
    projects, _ = fetch.parse_state_projects({"pagination": {"data": [raw], "last_page": 1}})
    project = projects[0]
    assert project.created_at == datetime(2026, 1, 22, 12, 43, 22, tzinfo=MSK_FIXED)
    assert project.activated_at == datetime(2026, 12, 21, 10, 0, tzinfo=MSK_FIXED)
    assert project.fresh_at == project.activated_at


def test_parse_state_projects_supports_top_level_pagination() -> None:
    state = {"pagination": {"last_page": 2, "data": _page_payload([1, 2])["wantsListData"]["pagination"]["data"]}}
    projects, last_page = fetch.parse_state_projects(state)
    assert [p.id for p in projects] == [1, 2]
    assert last_page == 2


def test_parse_state_projects_skips_malformed_items() -> None:
    state = {"pagination": {"last_page": "oops", "data": [{"name": "no id"}, "junk", {"id": 5, "name": "ok"}]}}
    projects, last_page = fetch.parse_state_projects(state)
    assert [p.id for p in projects] == [5]
    assert last_page == 1


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("23 ч. 59 мин.", 23.98),
        ("2 д. 23 ч.", 71.0),
        ("1 д.", 24.0),
        ("45 мин.", 0.75),
        ("3 д. 5 ч. 10 мин.", 77.17),
        ("", None),
        (None, None),
        ("скоро", None),
    ],
)
def test_parse_time_left_hours(text: str | None, expected: float | None) -> None:
    assert parse_time_left_hours(text) == expected


def test_fetch_page_retries_on_5xx_and_connection_errors() -> None:
    responses: list[Any] = [
        FakeResponse(503),
        requests.ConnectionError("boom"),
        FakeResponse(200, "ok"),
    ]
    session = FakeSession(lambda url, kwargs: responses.pop(0))
    sleeps: list[float] = []
    text = fetch.fetch_page(session, 1, retries=3, backoff=1.0, sleep=sleeps.append)
    assert text == "ok"
    assert len(session.calls) == 3
    assert sleeps == [1.0, 2.0]
    first_call = session.calls[0]
    assert first_call["url"] == fetch.BASE_URL
    assert first_call["params"] == {"c": "all", "page": 1}
    assert "User-Agent" in first_call["headers"]


def test_fetch_page_retries_429() -> None:
    responses: list[Any] = [FakeResponse(429), FakeResponse(200, "ok")]
    session = FakeSession(lambda url, kwargs: responses.pop(0))
    sleeps: list[float] = []
    assert fetch.fetch_page(session, 2, retries=3, sleep=sleeps.append) == "ok"
    assert len(session.calls) == 2
    assert sleeps == [1.0]


def test_fetch_page_does_not_retry_404() -> None:
    session = FakeSession(lambda url, kwargs: FakeResponse(404))
    with pytest.raises(fetch.FetchError, match="HTTP 404"):
        fetch.fetch_page(session, 1, retries=3, sleep=lambda _: None)
    assert len(session.calls) == 1


def test_fetch_page_gives_up_after_retries() -> None:
    session = FakeSession(lambda url, kwargs: requests.Timeout("slow"))
    sleeps: list[float] = []
    with pytest.raises(fetch.FetchError):
        fetch.fetch_page(session, 1, retries=2, sleep=sleeps.append)
    assert len(session.calls) == 2
    assert sleeps == [1.0]


def test_fetch_projects_collects_pages_with_delay_and_cache(tmp_path: Path) -> None:
    def handler(url: str, kwargs: dict[str, Any]) -> FakeResponse:
        page = int(kwargs["params"]["page"])
        return FakeResponse(200, _html_with_state(_page_payload([100 + page], last_page=3, page=page)))

    session = FakeSession(handler)
    sleeps: list[float] = []
    cache = tmp_path / "projects.json"
    result = fetch.fetch_projects(
        pages=2,
        cache_path=cache,
        session=session,
        delay_range=(0.3, 0.5),
        sleep=sleeps.append,
        rng=random.Random(7),
    )
    assert result.cached is False
    assert result.pages_fetched == 2
    assert result.last_page == 3
    assert [p.id for p in result.projects] == [101, 102]
    assert len(sleeps) == 1
    assert 0.3 <= sleeps[0] <= 0.5
    cached = json.loads(cache.read_text(encoding="utf-8"))
    assert cached["last_page"] == 3
    assert cached["pages_fetched"] == 2
    assert [item["id"] for item in cached["projects"]] == [101, 102]


def test_fetch_projects_stops_at_last_page(tmp_path: Path) -> None:
    def handler(url: str, kwargs: dict[str, Any]) -> FakeResponse:
        page = int(kwargs["params"]["page"])
        return FakeResponse(200, _html_with_state(_page_payload([page], last_page=2, page=page)))

    session = FakeSession(handler)
    result = fetch.fetch_projects(pages=None, session=session, delay_range=(0, 0), sleep=lambda _: None)
    assert result.pages_fetched == 2
    assert result.last_page == 2
    assert [p.id for p in result.projects] == [1, 2]
    assert len(session.calls) == 2


def test_fetch_projects_caps_pages_at_max_pages(tmp_path: Path) -> None:
    def handler(url: str, kwargs: dict[str, Any]) -> FakeResponse:
        page = int(kwargs["params"]["page"])
        return FakeResponse(200, _html_with_state(_page_payload([page], last_page=99, page=page)))

    session = FakeSession(handler)
    result = fetch.fetch_projects(pages=None, session=session, delay_range=(0, 0), sleep=lambda _: None)
    assert result.pages_fetched == fetch.MAX_PAGES
    assert len(session.calls) == fetch.MAX_PAGES


def test_fetch_projects_dedupes_by_id() -> None:
    def handler(url: str, kwargs: dict[str, Any]) -> FakeResponse:
        page = int(kwargs["params"]["page"])
        return FakeResponse(200, _html_with_state(_page_payload([42, 43], last_page=2, page=page)))

    session = FakeSession(handler)
    result = fetch.fetch_projects(pages=2, session=session, delay_range=(0, 0), sleep=lambda _: None)
    assert [p.id for p in result.projects] == [42, 43]


def test_fetch_projects_limit_stops_early() -> None:
    def handler(url: str, kwargs: dict[str, Any]) -> FakeResponse:
        page = int(kwargs["params"]["page"])
        return FakeResponse(200, _html_with_state(_page_payload([10 * page, 10 * page + 1], last_page=5, page=page)))

    session = FakeSession(handler)
    result = fetch.fetch_projects(pages=5, limit=2, session=session, delay_range=(0, 0), sleep=lambda _: None)
    assert result.pages_fetched == 1
    assert [p.id for p in result.projects] == [10, 11]


def test_fetch_projects_partial_failure_keeps_first_page() -> None:
    def handler(url: str, kwargs: dict[str, Any]) -> FakeResponse:
        page = int(kwargs["params"]["page"])
        if page == 1:
            return FakeResponse(200, _html_with_state(_page_payload([1], last_page=3, page=1)))
        return FakeResponse(500)

    session = FakeSession(handler)
    result = fetch.fetch_projects(pages=3, session=session, retries=1, delay_range=(0, 0), sleep=lambda _: None)
    assert [p.id for p in result.projects] == [1]
    assert result.pages_fetched == 1
    assert result.warning is not None and "страница 2" in result.warning


def test_fetch_projects_falls_back_to_cache(tmp_path: Path, fixture_projects: list[Project]) -> None:
    cache = tmp_path / "projects.json"
    fetch.save_cache(cache, fixture_projects, 3, 1)
    session = FakeSession(lambda url, kwargs: requests.ConnectionError("offline"))
    result = fetch.fetch_projects(cache_path=cache, session=session, retries=1, sleep=lambda _: None)
    assert result.cached is True
    assert len(result.projects) == len(fixture_projects)
    assert result.warning is not None and "кэш" in result.warning


def test_fetch_projects_offline_reads_cache(tmp_path: Path, fixture_projects: list[Project]) -> None:
    cache = tmp_path / "projects.json"
    fetch.save_cache(cache, fixture_projects, 3, 1)
    result = fetch.fetch_projects(offline=True, cache_path=cache, limit=3)
    assert result.cached is True
    assert len(result.projects) == 3
    assert result.pages_fetched == 0


def test_fetch_projects_offline_without_cache_raises(tmp_path: Path) -> None:
    with pytest.raises(fetch.FetchError, match="кэш"):
        fetch.fetch_projects(offline=True, cache_path=tmp_path / "missing.json")


def test_fetch_projects_raises_without_cache_on_failure(tmp_path: Path) -> None:
    session = FakeSession(lambda url, kwargs: requests.ConnectionError("offline"))
    with pytest.raises(fetch.FetchError):
        fetch.fetch_projects(cache_path=tmp_path / "missing.json", session=session, retries=1, sleep=lambda _: None)


def test_load_cache_handles_broken_file(tmp_path: Path) -> None:
    broken = tmp_path / "projects.json"
    broken.write_text("{not json", encoding="utf-8")
    assert fetch.load_cache(broken) == []
    assert fetch.load_cache(tmp_path / "absent.json") == []


def test_load_fixture_json_and_html(tmp_path: Path) -> None:
    projects = fetch.load_fixture(STATE_FIXTURE)
    assert len(projects) == 15
    html_file = tmp_path / "page.html"
    html_file.write_text(_html_with_state(json.loads(STATE_FIXTURE.read_text(encoding="utf-8"))), encoding="utf-8")
    assert [p.id for p in fetch.load_fixture(html_file)] == [p.id for p in projects]


def test_load_fixture_supports_cache_and_list_formats(tmp_path: Path) -> None:
    raw = json.loads(STATE_FIXTURE.read_text(encoding="utf-8"))["wantsListData"]["pagination"]["data"]
    list_file = tmp_path / "list.json"
    list_file.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    assert len(fetch.load_fixture(list_file)) == 15
    cache_file = tmp_path / "cache.json"
    cache_file.write_text(json.dumps({"projects": [Project.from_raw(raw[0]).to_dict()]}), encoding="utf-8")
    assert [p.id for p in fetch.load_fixture(cache_file)] == [900001]


def test_load_fixture_unknown_format_raises(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"nothing": True}), encoding="utf-8")
    with pytest.raises(fetch.FetchError):
        fetch.load_fixture(bad)


def test_project_dict_roundtrip(fixture_projects: list[Project]) -> None:
    project = fixture_projects[0]
    assert Project.from_dict(project.to_dict()) == project
