"""Read-only fetcher for the public Kwork projects page (no login, GET only)."""

from __future__ import annotations

import json
import logging
import random
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import requests

from .models import Project, to_iso

log = logging.getLogger("autopilot.fetch")

BASE_URL = "https://kwork.ru/projects"
MAX_PAGES = 31
DEFAULT_TIMEOUT = 20.0
DEFAULT_RETRIES = 3
RETRY_BACKOFF_SECONDS = 1.0
DEFAULT_DELAY_RANGE = (0.3, 0.5)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class FetchError(RuntimeError):
    """Raised when the public project list cannot be fetched or parsed."""


class HttpSession(Protocol):
    def get(self, url: str, **kwargs: Any) -> Any: ...


@dataclass(frozen=True)
class FetchResult:
    """Outcome of :func:`fetch_projects`."""

    projects: list[Project]
    pages_fetched: int
    last_page: int
    cached: bool = False
    warning: str | None = None


def default_headers() -> dict[str, str]:
    return {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
    }


def extract_state_data(html_text: str, marker: str = "window.stateData") -> dict[str, Any] | None:
    """Extract the JSON object assigned to ``window.stateData`` using brace matching.

    Handles braces and quotes inside JSON strings. Returns ``None`` when the marker is
    absent and raises :class:`FetchError` when the JSON is broken or unclosed.
    """
    start_marker = html_text.find(marker)
    if start_marker < 0:
        return None
    index = start_marker + len(marker)
    while index < len(html_text) and html_text[index] in " \t\r\n":
        index += 1
    if index >= len(html_text) or html_text[index] != "=":
        return None
    index += 1
    while index < len(html_text) and html_text[index] in " \t\r\n":
        index += 1
    if index >= len(html_text) or html_text[index] != "{":
        return None

    start = index
    depth = 0
    in_string = False
    escape = False
    while index < len(html_text):
        char = html_text[index]
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
        else:
            if char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    raw = html_text[start : index + 1]
                    try:
                        data = json.loads(raw)
                    except json.JSONDecodeError as exc:
                        raise FetchError(f"stateData не является корректным JSON: {exc}") from exc
                    if not isinstance(data, dict):
                        raise FetchError("stateData не является объектом")
                    return data
        index += 1
    raise FetchError("stateData JSON не закрыт (несбалансированные скобки)")


def extract_pagination(state: Mapping[str, Any]) -> dict[str, Any]:
    """Return ``pagination`` from ``wantsListData`` (or the top level as a fallback)."""
    wants = state.get("wantsListData")
    if isinstance(wants, Mapping):
        pagination = wants.get("pagination")
        if isinstance(pagination, Mapping):
            return dict(pagination)
    pagination = state.get("pagination")
    if isinstance(pagination, Mapping):
        return dict(pagination)
    return {}


def parse_state_projects(state: Mapping[str, Any]) -> tuple[list[Project], int]:
    """Convert the state JSON into projects and the last page number."""
    pagination = extract_pagination(state)
    items = pagination.get("data") or []
    projects: list[Project] = []
    if isinstance(items, list):
        for raw in items:
            if not isinstance(raw, Mapping):
                continue
            try:
                projects.append(Project.from_raw(raw))
            except (ValueError, TypeError, KeyError) as exc:
                log.warning("пропущен некорректный проект: %s", exc)
    try:
        last_page = int(pagination.get("last_page") or 1)
    except (TypeError, ValueError):
        last_page = 1
    return projects, max(1, last_page)


def fetch_page(
    session: HttpSession,
    page: int,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
    backoff: float = RETRY_BACKOFF_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    headers: Mapping[str, str] | None = None,
) -> str:
    """GET one projects page with retries on network errors, 429 and 5xx."""
    params = {"c": "all", "page": page}
    request_headers = dict(headers or default_headers())
    last_error: str = "unknown error"
    attempts = max(1, retries)
    for attempt in range(1, attempts + 1):
        try:
            response = session.get(BASE_URL, params=params, headers=request_headers, timeout=timeout)
        except requests.RequestException as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        else:
            status = int(getattr(response, "status_code", 0))
            if status == 200:
                return str(response.text)
            last_error = f"HTTP {status}"
            if status != 429 and status < 500:
                break
        if attempt < attempts:
            sleep(backoff * (2 ** (attempt - 1)))
    raise FetchError(f"не удалось получить страницу {page}: {last_error}")


def load_cache(cache_path: str | Path) -> list[Project]:
    """Read projects from the JSON cache; returns an empty list when unavailable."""
    path = Path(cache_path)
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("кэш %s не прочитан: %s", path, exc)
        return []
    raw_projects = payload.get("projects") if isinstance(payload, Mapping) else None
    if not isinstance(raw_projects, list):
        return []
    projects: list[Project] = []
    for raw in raw_projects:
        if not isinstance(raw, Mapping):
            continue
        try:
            projects.append(Project.from_dict(raw))
        except (ValueError, TypeError, KeyError):
            continue
    return projects


def save_cache(
    cache_path: str | Path,
    projects: list[Project],
    last_page: int,
    pages_fetched: int,
    fetched_at: datetime | None = None,
) -> None:
    """Atomically write ``data/projects.json``."""
    path = Path(cache_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "fetched_at": to_iso(fetched_at or datetime.now(UTC)),
        "last_page": last_page,
        "pages_fetched": pages_fetched,
        "projects": [project.to_dict() for project in projects],
    }
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp_path.replace(path)


def fetch_projects(
    pages: int | None = None,
    limit: int | None = None,
    cache_path: str | Path | None = None,
    session: HttpSession | None = None,
    delay_range: tuple[float, float] = DEFAULT_DELAY_RANGE,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
    backoff: float = RETRY_BACKOFF_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    rng: random.Random | None = None,
    offline: bool = False,
) -> FetchResult:
    """Collect active projects from ``/projects?c=all&page=N`` (read-only GET).

    ``pages=None`` fetches every page up to ``last_page`` (capped at 31).
    ``limit`` caps the number of collected projects.
    On network failure the JSON cache is used as a fallback when available.
    """
    if offline:
        cached_projects = load_cache(cache_path) if cache_path else []
        if not cached_projects:
            raise FetchError("офлайн-режим: кэш пуст или не найден, выполните scan без --offline")
        trimmed = cached_projects[:limit] if limit else cached_projects
        return FetchResult(trimmed, 0, 0, cached=True, warning="офлайн-режим: данные из кэша")

    client = session or requests.Session()
    generator = rng or random.Random()
    collected: dict[int, Project] = {}
    pages_fetched = 0
    last_page = 1
    total_pages: int | None = None
    warning: str | None = None
    page = 1
    while page <= MAX_PAGES:
        try:
            html_text = fetch_page(
                client,
                page,
                timeout=timeout,
                retries=retries,
                backoff=backoff,
                sleep=sleep,
            )
            state = extract_state_data(html_text)
            if state is None:
                raise FetchError("в ответе нет window.stateData")
            page_projects, page_last = parse_state_projects(state)
        except FetchError as exc:
            if page == 1:
                cached_projects = load_cache(cache_path) if cache_path else []
                if cached_projects:
                    trimmed = cached_projects[:limit] if limit else cached_projects
                    return FetchResult(
                        trimmed,
                        0,
                        0,
                        cached=True,
                        warning=f"сайт недоступен ({exc}); использован кэш",
                    )
                raise
            warning = f"страница {page} не получена ({exc}); собрано страниц: {pages_fetched}"
            break

        pages_fetched += 1
        for project in page_projects:
            collected.setdefault(project.id, project)
        if page == 1:
            last_page = max(1, page_last)
            total_pages = min(pages, last_page) if pages and pages > 0 else last_page
            total_pages = min(total_pages, MAX_PAGES)
        if limit and len(collected) >= limit:
            break
        if total_pages is not None and page >= total_pages:
            break
        page += 1
        if delay_range[1] > 0:
            sleep(generator.uniform(delay_range[0], delay_range[1]))

    projects = list(collected.values())
    if limit:
        projects = projects[:limit]
    if not projects:
        cached_projects = load_cache(cache_path) if cache_path else []
        if cached_projects:
            trimmed = cached_projects[:limit] if limit else cached_projects
            return FetchResult(
                trimmed, pages_fetched, last_page, cached=True, warning="проекты не найдены; использован кэш"
            )
        raise FetchError("не найдено ни одного активного проекта")
    if cache_path:
        try:
            save_cache(cache_path, projects, last_page, pages_fetched)
        except OSError as exc:
            log.warning("не удалось сохранить кэш %s: %s", cache_path, exc)
    return FetchResult(projects, pages_fetched, last_page, cached=False, warning=warning)


def load_fixture(path: str | Path) -> list[Project]:
    """Load projects from a JSON/HTML fixture (state JSON, list of items or cache)."""
    fixture_path = Path(path)
    if not fixture_path.is_file():
        raise FetchError(f"фикстура не найдена: {fixture_path}")
    text = fixture_path.read_text(encoding="utf-8")
    try:
        payload: Any = json.loads(text)
    except json.JSONDecodeError:
        state = extract_state_data(text)
        if state is None:
            raise FetchError(f"не удалось разобрать фикстуру {fixture_path}") from None
        projects, _ = parse_state_projects(state)
        return projects
    if isinstance(payload, list):
        return [Project.from_raw(item) for item in payload if isinstance(item, Mapping)]
    if isinstance(payload, Mapping):
        if "wantsListData" in payload or "pagination" in payload:
            projects, _ = parse_state_projects(payload)
            return projects
        if isinstance(payload.get("projects"), list):
            return [Project.from_dict(item) for item in payload["projects"] if isinstance(item, Mapping)]
        if isinstance(payload.get("data"), list):
            return [Project.from_raw(item) for item in payload["data"] if isinstance(item, Mapping)]
    raise FetchError(f"неизвестный формат фикстуры {fixture_path}")
