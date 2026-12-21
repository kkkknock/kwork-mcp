"""Russian reply draft generation based on the project facts and the profile."""

from __future__ import annotations

import html
import logging
import math
import re
from dataclasses import dataclass
from datetime import datetime

from .config import Config
from .filters import Evaluation, detect_topics, estimate_hours, match_normalized, normalize_text, primary_topic
from .models import Project, format_days, format_money

log = logging.getLogger("autopilot.draft")

_GREETING_RE = re.compile(
    r"^(добрый\s+(день|вечер)|доброе\s+утро|здравствуйте|приветствую|привет|всем\s+привет|доброго\s+времени\s+суток)"
    r"[\s!,.:;-]*",
    re.IGNORECASE,
)
_WS_RE = re.compile(r"\s+")

# Plans are 3-5 short steps; the first step is always a clarifying one.
PLANS: dict[str, tuple[str, ...]] = {
    "bot": (
        "Уточняю сценарий, роли и расписание.",
        "Пишу бота на aiogram 3, данные храню в SQLite.",
        "Делаю админку для услуг, слотов и записей.",
        "Прогоняю сценарии записи, отмены и напоминаний.",
        "Ставлю бота на ваш ПК или VPS и передаю инструкцию.",
    ),
    "parser": (
        "Уточняю источник, поля и формат выгрузки.",
        "Пишу парсер на Python с ретраями и сохранением в SQLite.",
        "Добавляю выгрузку в Excel/CSV или Google Sheets.",
        "Настраиваю запуск по расписанию на вашем ПК или VPS.",
    ),
    "site": (
        "Уточняю структуру, тексты и макет.",
        "Верстаю адаптивно на HTML/CSS/JS.",
        "Подключаю форму заявки и уведомления в Telegram.",
        "Проверяю на телефонах и передаю файлы с инструкцией.",
    ),
    "android": (
        "Уточняю экраны и основную логику.",
        "Собираю экраны на Kotlin, данные храню локально.",
        "Подключаю нужные API и уведомления.",
        "Проверяю на устройстве и передаю проект с инструкцией по сборке.",
    ),
    "api": (
        "Уточняю сервисы, документацию и формат обмена.",
        "Пишу интеграцию на Python с ретраями и логами.",
        "Добавляю вебхуки и обработку ошибок.",
        "Ставлю на ваш сервер и передаю инструкцию.",
    ),
    "generic": (
        "Уточняю детали задачи и входные данные.",
        "Пишу решение на Python, разбиваю на небольшие этапы.",
        "Проверяю на реальных примерах.",
        "Передаю код с инструкцией по запуску.",
    ),
}

# (markers that mean the question is already answered, question text).
# The entry with empty markers is the fallback question.
QUESTIONS: dict[str, tuple[tuple[tuple[str, ...], str], ...]] = {
    "bot": (
        (("админк", "администратор"), "Нужна ли админка для управления услугами и расписанием?"),
        (("vps", "сервер", "хостинг", "пк", "компьютер", "размещ"), "На чьём ПК или VPS бот будет работать?"),
        (
            ("оплат", "эквайринг", "юkassa", "юкасса", "касса", "подписк"),
            "Нужна ли онлайн-оплата или достаточно записи и уведомлений?",
        ),
        ((), "Какие услуги и временные слоты нужно выводить в записи?"),
    ),
    "parser": (
        (
            ("excel", "эксель", "csv", "таблиц", "google", "sheets"),
            "В каком виде нужен результат: Excel, CSV или таблица?",
        ),
        (("капч", "авторизац", "логин", "прокси", "вход"), "Нужна ли авторизация или обход капчи на источнике?"),
        ((), "Какой сайт или источник данных нужно разобрать?"),
    ),
    "site": (
        (("макет", "figma", "дизайн"), "Есть ли готовый макет или дизайн?"),
        (("текст", "контент", "фото"), "Тексты и фото уже готовы?"),
        (("форма", "заявк", "обратн"), "Нужна ли форма заявки с уведомлением в Telegram?"),
        ((), "Сколько страниц или экранов планируется?"),
    ),
    "android": (
        (("макет", "дизайн", "тз"), "Есть ли ТЗ или макет приложения?"),
        (("публикац", "rustore", "google play"), "Нужна ли публикация в RuStore или Google Play?"),
        ((), "Какая основная функция приложения?"),
    ),
    "api": (
        (("документац", "openapi", "swagger", "api"), "Есть ли документация к API?"),
        (("сервер", "vps", "хостинг"), "Где будет запускаться интеграция?"),
        ((), "С какими сервисами нужно связать систему?"),
    ),
    "generic": (
        (("тз", "техническое задание", "описан"), "Есть ли подробное ТЗ или примеры?"),
        (("excel", "csv", "таблиц", "формат"), "В каком формате удобнее получить результат?"),
        ((), "Что должно получиться на выходе?"),
    ),
}

# Short, factual closing lines used to reach the minimum draft length.
EXTRA_FILLERS: tuple[str, ...] = (
    "Работаю по этапам: после каждого шага показываю результат.",
    "Код передаю с инструкцией по запуску, помогу с установкой на вашем ПК или VPS.",
    "Если в ТЗ что-то останется неясным, задам вопросы до старта.",
    "Начать могу в ближайшее время.",
)

TOPIC_FILLERS: dict[str, tuple[str, ...]] = {
    "bot": ("Бота ставлю на ваш ПК или VPS, у себя не хостю.",),
    "site": ("Адаптив под телефон и планшет проверяю перед сдачей.",),
    "parser": ("Запуск по расписанию настраиваю на вашем ПК или VPS.",),
}


@dataclass(frozen=True)
class Draft:
    """Ready-to-review offer draft. Never sent automatically."""

    text: str
    title: str
    price: float
    duration_days: int
    topic: str
    hours: float

    def __len__(self) -> int:
        return len(self.text)


def offer_title(project: Project) -> str:
    """Offer title for ``submit_offer`` (1..120 chars, single line)."""
    name = _WS_RE.sub(" ", html.unescape(project.name or "")).strip()
    if not name:
        name = f"Отклик на проект #{project.id}"
    if len(name) > 100:
        cut = name[:100]
        if " " in cut:
            cut = cut[: cut.rfind(" ")]
        name = cut.rstrip(" ,;:-")
    return name


def _short_name(name: str, limit: int) -> str:
    text = _WS_RE.sub(" ", html.unescape(name or "")).strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if " " in cut:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip(" ,;:-") + "…"


def _lower_first_cyrillic(text: str) -> str:
    if not text:
        return text
    first = text[0]
    if first.isupper() and "\u0400" <= first <= "\u04ff" and len(text) > 1 and text[1].islower():
        return first.lower() + text[1:]
    return text


def extract_task_sentence(project: Project, max_len: int = 150) -> str:
    """Pull the first meaningful sentence out of the project description."""
    raw = html.unescape(project.description or "")
    raw = re.sub(r"<[^>]+>", " ", raw).replace("\r", "\n")
    lines: list[str] = []
    for chunk in raw.split("\n"):
        line = _WS_RE.sub(" ", chunk).strip(" \t•·*-–—")
        if not line:
            continue
        line = _GREETING_RE.sub("", line).strip()
        if len(line) >= 20:
            lines.append(line)
    if not lines:
        fallback = _WS_RE.sub(" ", project.name or "").strip()
        return fallback or "задача по проекту"
    text = lines[0]
    if len(text) > max_len:
        cut = text[:max_len]
        if " " in cut:
            cut = cut[: cut.rfind(" ")]
        text = cut.rstrip(" ,;:-") + "…"
    text = _lower_first_cyrillic(text)
    if text[-1] not in ".!?…":
        text += "."
    return text


def pick_experience(topic: str, matched_topics: list[str], config: Config) -> list[str]:
    """Primary experience line for the topic plus at most one extra relevant line."""
    experience = config.profile.experience
    lines: list[str] = []
    primary = experience.get(topic) or experience.get("generic")
    if primary:
        lines.append(primary.strip())
    for extra in ("bot", "parser", "site", "api", "android"):
        if len(lines) >= 2:
            break
        if extra == topic or extra not in matched_topics:
            continue
        line = (experience.get(extra) or "").strip()
        if line and line not in lines:
            lines.append(line)
    return lines


def pick_questions(topic: str, project: Project, limit: int = 2) -> list[str]:
    """Pick 1-2 questions that are not already answered in the description."""
    norm = normalize_text(f"{project.name} {project.description}")
    picked: list[str] = []
    fallback: list[str] = []
    for markers, text in QUESTIONS.get(topic, QUESTIONS["generic"]):
        if not markers:
            fallback.append(text)
            continue
        if match_normalized(norm, markers):
            continue
        picked.append(text)
        if len(picked) >= limit:
            break
    for text in fallback:
        if len(picked) >= limit:
            break
        picked.append(text)
    return picked[:limit]


def estimate_duration_days(project: Project, hours: float, config: Config) -> int:
    """Realistic duration within the buyer's deadline."""
    daily = max(config.profile.daily_hours, 0.5)
    needed = max(2, math.ceil(hours / daily))
    max_days = project.max_days if project.max_days >= 2 else needed
    return max(2, min(max_days, needed))


def _compose(
    head: str,
    task_line: str,
    experience: list[str],
    plan: tuple[str, ...],
    terms: str,
    fillers: list[str],
    questions: list[str],
    closing: str,
) -> str:
    plan_block = "План:\n" + "\n".join(f"{index}. {step}" for index, step in enumerate(plan, 1))
    blocks: list[str] = [head, task_line, " ".join(experience), plan_block, terms]
    if fillers:
        blocks.append(" ".join(fillers))
    if questions:
        blocks.append("Уточните, пожалуйста: " + " ".join(questions))
    if closing:
        blocks.append(closing)
    return "\n\n".join(block for block in blocks if block).strip()


def generate_draft(
    project: Project,
    evaluation: Evaluation,
    config: Config,
    now: datetime | None = None,
) -> Draft:
    """Build a 700-1200 char Russian reply draft from project facts and the profile."""
    del now  # kept for API symmetry; drafts do not depend on the clock
    topic = primary_topic(project)
    matched_topics = detect_topics(f"{project.name} {project.description}")
    hours = evaluation.estimated_hours or estimate_hours(project)
    price = project.budget
    days = estimate_duration_days(project, hours, config)
    title = offer_title(project)

    greeting = config.profile.greeting.strip() or "Здравствуйте!"
    head = f"{greeting} Посмотрел проект «{_short_name(project.name, 70)}»."
    experience = pick_experience(topic, matched_topics, config)
    plan = PLANS.get(topic, PLANS["generic"])
    questions = pick_questions(topic, project, limit=2)
    terms = f"Срок: {format_days(days)}. Цена: {format_money(price)}."
    closing = config.profile.closing.strip()

    filler_pool = list(EXTRA_FILLERS) + list(TOPIC_FILLERS.get(topic, ()))
    fillers: list[str] = []
    task_limit = 150
    text = ""
    for _ in range(16):
        task_line = "Понял задачу так: " + extract_task_sentence(project, max_len=task_limit)
        text = _compose(head, task_line, experience, plan, terms, fillers, questions, closing)
        if len(text) > config.draft.max_chars:
            if fillers:
                fillers = []
            elif len(experience) > 1:
                experience = experience[:1]
            elif len(questions) > 1:
                questions = questions[:1]
            elif task_limit > 60:
                task_limit -= 30
            else:
                break
            continue
        if len(text) < config.draft.min_chars:
            next_filler = next((item for item in filler_pool if item not in fillers), None)
            if next_filler is None:
                break
            fillers = [*fillers, next_filler]
            continue
        break

    if len(text) > config.draft.max_chars:
        log.warning("draft for project #%s is %d chars, trimming", project.id, len(text))
        text = text[: config.draft.max_chars - 1].rstrip() + "…"
    elif len(text) < config.draft.min_chars:
        log.warning("draft for project #%s is %d chars (< %d)", project.id, len(text), config.draft.min_chars)

    return Draft(
        text=text,
        title=title,
        price=price,
        duration_days=days,
        topic=topic,
        hours=hours,
    )
