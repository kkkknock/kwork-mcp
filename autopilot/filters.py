"""Project filtering, skill matching and scoring."""

from __future__ import annotations

import html
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache

from .config import Config
from .models import Project, format_money, format_projects, now_utc

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_DASHES_RE = re.compile(r"[\u2013\u2014\u2212]")
_QUOTES_RE = re.compile(r"[\u00ab\u00bb\u201c\u201d\u201e]")

# Topic detection drives the estimated effort, the draft plan and the draft questions.
TOPIC_PATTERNS: dict[str, tuple[str, ...]] = {
    "bot": ("telegram", "телеграм", "aiogram", "бот", "чат-бот", "тг-бот"),
    "parser": ("парс", "спарс", "скрипт", "автоматиз", "выгрузк", "сбор данн", "собрать данн"),
    "site": (
        "сайт",
        "лендинг",
        "верст",
        "сверст",
        "tilda",
        "тильда",
        "html",
        "html5",
        "css",
        "css3",
        "js",
        "javascript",
        "spa",
        "web",
    ),
    "android": ("android", "kotlin"),
    "api": ("api", "интеграц", "webhook", "вебхук"),
}
TOPIC_PRIORITY: tuple[str, ...] = ("bot", "parser", "android", "site", "api")

TOPIC_BASE_HOURS: dict[str, float] = {
    "bot": 10.0,
    "parser": 8.0,
    "site": 12.0,
    "android": 18.0,
    "api": 10.0,
}
WEBAPP_MARKERS: tuple[str, ...] = (
    "spa",
    "веб-приложен",
    "web-приложен",
    "личный кабинет",
    "маркетплейс",
    "dashboard",
)
COMPLEXITY_MARKERS: tuple[str, ...] = (
    "интеграц",
    "оплат",
    "уведомлен",
    "рассылк",
    "личный кабинет",
    "админк",
    "роль",
    "права доступа",
    "авторизац",
    "многостранич",
    "каталог",
    "корзин",
    "онлайн-запис",
    "расписан",
    "календар",
    "аналитик",
    "отчет",
    "отчёт",
    "выгрузк",
    "экспорт",
)
SIMPLE_MARKERS: tuple[str, ...] = ("прост", "небольш", "минимал", "несложн", "базов")


def normalize_text(text: str | None) -> str:
    """Lowercase, unescape HTML, strip tags and collapse whitespace."""
    if not text:
        return ""
    result = html.unescape(str(text))
    result = _TAG_RE.sub(" ", result)
    result = result.lower().replace("ё", "е")
    result = result.replace("\u00a0", " ")
    result = _DASHES_RE.sub("-", result)
    result = _QUOTES_RE.sub('"', result)
    return _WS_RE.sub(" ", result).strip()


@lru_cache(maxsize=1024)
def _keyword_pattern(keyword: str) -> re.Pattern[str]:
    kw = normalize_text(keyword)
    if not kw:
        raise ValueError("empty keyword")
    escaped = re.escape(kw).replace(r"\ ", r"\s+")
    left = r"(?<![0-9a-zа-я])"
    right = ""
    # Short ASCII tokens (js, api, spa, php, smm, qt) must match as whole words so
    # that "js" does not match "json" and "spa" does not match "spam".
    if kw.isascii() and len(kw) <= 4 and not kw.endswith("+") and not any(ch.isdigit() for ch in kw):
        right = r"(?![0-9a-z])"
    return re.compile(left + escaped + right)


def match_normalized(norm_text: str, keywords: Iterable[str]) -> list[str]:
    """Match keywords against text that is already normalized."""
    matched: list[str] = []
    for keyword in keywords:
        key = normalize_text(keyword)
        if not key or key in matched:
            continue
        if _keyword_pattern(key).search(norm_text):
            matched.append(key)
    return matched


def match_keywords(text: str | None, keywords: Iterable[str]) -> list[str]:
    """Return keywords found in ``text`` (text is normalized internally)."""
    return match_normalized(normalize_text(text), keywords)


def detect_topics(text: str | None) -> list[str]:
    """Return topics found in the text, ordered by :data:`TOPIC_PRIORITY`."""
    norm = normalize_text(text)
    found = [topic for topic in TOPIC_PRIORITY if match_normalized(norm, TOPIC_PATTERNS[topic])]
    return found


def _primary_topic_norm(norm: str) -> str:
    best_topic = "generic"
    best_count = 0
    for topic in TOPIC_PRIORITY:
        count = len(match_normalized(norm, TOPIC_PATTERNS[topic]))
        if count > best_count:
            best_topic = topic
            best_count = count
    return best_topic


def primary_topic(project: Project) -> str:
    """Primary topic used for the draft plan and questions.

    The topic with the most keyword hits wins; ties fall back to :data:`TOPIC_PRIORITY`.
    This keeps a landing that mentions "уведомление в Telegram" a site project.
    """
    return _primary_topic_norm(normalize_text(f"{project.name} {project.description}"))


def estimate_hours(project: Project) -> float:
    """Heuristic effort estimate in hours (conservative, clamped to 3..80)."""
    norm = normalize_text(f"{project.name} {project.description}")
    base = TOPIC_BASE_HOURS.get(_primary_topic_norm(norm), 10.0)
    if match_normalized(norm, WEBAPP_MARKERS):
        base = max(base, 24.0)
    desc_norm = normalize_text(project.description)
    hours = base + min(8.0, len(desc_norm) / 400.0)
    complexity = match_normalized(norm, COMPLEXITY_MARKERS)
    hours += min(7.5, 1.5 * len(complexity))
    if match_normalized(norm, SIMPLE_MARKERS):
        hours -= 2.0
    hours += min(3, max(0, project.files_count)) * 0.5
    return round(min(80.0, max(3.0, hours)), 1)


@dataclass(frozen=True)
class Evaluation:
    """Result of filtering and scoring a single project."""

    project: Project
    passed: bool
    skip_reasons: tuple[str, ...] = field(default_factory=tuple)
    why: tuple[str, ...] = field(default_factory=tuple)
    matched_keywords: tuple[str, ...] = field(default_factory=tuple)
    score: float = 0.0
    parts: dict[str, float] = field(default_factory=dict)
    estimated_hours: float = 0.0
    hourly_rate: float = 0.0


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _check_skips(project: Project, config: Config) -> tuple[list[str], list[str]]:
    """Apply hard skip rules; returns (skip_reasons, matched_positive_keywords)."""
    reasons: list[str] = []
    if project.status != "active":
        reasons.append(f"не активен: {project.status}")
    if project.budget < config.min_price:
        reasons.append(f"бюджет: {format_money(project.budget)} < {format_money(config.min_price)}")
    if project.max_days < config.max_days_min:
        reasons.append(f"срок: {project.max_days} дн. < {config.max_days_min} дн.")
    if project.offers_count > config.max_offers:
        reasons.append(f"откликов: {project.offers_count} > {config.max_offers}")
    if project.time_left_hours is not None and project.time_left_hours < config.min_time_left_hours:
        reasons.append(f"осталось: {project.time_left_hours:g} ч < {config.min_time_left_hours:g} ч")

    norm = normalize_text(f"{project.name} {project.description}")
    desc_norm = normalize_text(project.description)

    for group in config.skip_groups:
        hits = match_normalized(norm, group.keywords)
        if hits:
            reasons.append(f"{group.reason}: {', '.join(hits[:3])}")

    payment_hits = match_normalized(norm, config.payment_outside)
    if payment_hits:
        reasons.append(f"оплата вне Kwork: {', '.join(payment_hits[:3])}")

    vague_hits = match_normalized(desc_norm, config.vague_dm_phrases)
    if vague_hits and len(desc_norm) < config.vague_dm_max_chars:
        reasons.append(f"ТЗ в ЛС без сути: {', '.join(vague_hits[:2])}")

    matched = match_normalized(norm, config.positive_keywords)
    if len(matched) < config.min_positive_matches:
        reasons.append("не по профилю: нет совпадений по навыкам")
    return reasons, matched


def _score_parts(
    project: Project, config: Config, matched: Sequence[str], now: datetime
) -> tuple[float, dict[str, float], list[str]]:
    sc = config.scoring
    hours = estimate_hours(project)
    price = max(project.budget, 0.0)
    hourly = price / hours if hours > 0 else 0.0

    rate_span = max(1.0, sc.hourly_target - sc.hourly_min)
    rate_comp = _clamp((hourly - sc.hourly_min) / rate_span)
    comp_comp = 1.0 / (1.0 + max(0, project.offers_count) / sc.competition_half)
    hired_comp = 0.5 if project.buyer_wants <= 0 else _clamp(project.buyer_hired / 100.0)

    possible = project.possible_budget if project.possible_budget > 0 else project.budget
    max_hourly = possible / hours if hours > 0 else 0.0
    budget_comp = _clamp((max_hourly - sc.hourly_min) / rate_span)

    fresh_at = project.fresh_at
    if fresh_at is not None:
        age_hours = max(0.0, (now_utc(now) - now_utc(fresh_at)).total_seconds() / 3600.0)
    else:
        age_hours = sc.freshness_half_hours
    fresh_comp = 1.0 / (1.0 + age_hours / sc.freshness_half_hours)

    w = sc.weights
    score = 100.0 * (
        w.rate * rate_comp
        + w.competition * comp_comp
        + w.hired * hired_comp
        + w.budget_max * budget_comp
        + w.fresh * fresh_comp
    )

    capacity = config.profile.daily_hours * project.max_days if project.max_days > 0 else 0.0
    feasible = capacity <= 0 or hours <= capacity
    if not feasible:
        score -= sc.feasibility_penalty
    score = round(_clamp(score, 0.0, 100.0), 1)

    parts: dict[str, float] = {
        "rate": round(rate_comp, 3),
        "competition": round(comp_comp, 3),
        "hired": round(hired_comp, 3),
        "budget_max": round(budget_comp, 3),
        "fresh": round(fresh_comp, 3),
        "estimated_hours": hours,
        "hourly_rate": round(hourly, 1),
        "age_hours": round(age_hours, 1),
        "feasible": 1.0 if feasible else 0.0,
    }

    why: list[str] = []
    if matched:
        why.append(f"совпадение: {', '.join(matched[:4])}")
    why.append(f"ставка ~{format_money(hourly)}/ч (оценка {hours:g} ч)")
    why.append(f"откликов: {project.offers_count}")
    if project.buyer_wants > 0:
        why.append(f"заказчик нанимает {project.buyer_hired}% ({format_projects(project.buyer_wants)})")
    else:
        why.append("новый заказчик без истории")
    why.append(f"бюджет {format_money(project.budget)}, максимум {format_money(possible)}")
    if fresh_at is not None:
        why.append(f"свежесть: {age_hours:.1f} ч назад")
    if not feasible:
        why.append(f"срок впритык: {hours:g} ч > {capacity:g} ч до дедлайна")
    return score, parts, why


def evaluate(project: Project, config: Config, now: datetime | None = None) -> Evaluation:
    """Filter and score one project."""
    moment = now_utc(now)
    reasons, matched = _check_skips(project, config)
    hours = estimate_hours(project)
    hourly = project.budget / hours if hours > 0 else 0.0
    if reasons:
        return Evaluation(
            project=project,
            passed=False,
            skip_reasons=tuple(reasons),
            matched_keywords=tuple(matched),
            estimated_hours=hours,
            hourly_rate=round(hourly, 1),
        )
    score, parts, why = _score_parts(project, config, matched, moment)
    return Evaluation(
        project=project,
        passed=True,
        why=tuple(why),
        matched_keywords=tuple(matched),
        score=score,
        parts=parts,
        estimated_hours=hours,
        hourly_rate=round(hourly, 1),
    )


def evaluate_all(projects: Iterable[Project], config: Config, now: datetime | None = None) -> list[Evaluation]:
    """Evaluate many projects; passed ones first, ordered by score descending."""
    moment = now_utc(now)
    evaluations = [evaluate(project, config, now=moment) for project in projects]
    evaluations.sort(key=lambda ev: (not ev.passed, -ev.score, -ev.project.id))
    return evaluations


def skip_breakdown(evaluations: Iterable[Evaluation]) -> list[tuple[str, int]]:
    """Count skipped projects by the first skip reason, most frequent first."""
    counts: dict[str, int] = {}
    for ev in evaluations:
        if ev.passed or not ev.skip_reasons:
            continue
        first = ev.skip_reasons[0].split(":", 1)[0].strip()
        counts[first] = counts.get(first, 0) + 1
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))
