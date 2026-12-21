"""Tests for autopilot.draft: structure, length, facts and tone."""

from __future__ import annotations

import re

import pytest

from autopilot import draft, filters
from autopilot.config import Config
from autopilot.models import Project

from .helpers import FIXED_NOW, make_project

FORBIDDEN = (
    "уважаем",
    "надеюсь",
    "плодотворн",
    "рад сотрудничеству",
    "с удовольствием",
    "индивидуальный подход",
    "как вы знаете",
    "в современном мире",
    "не стесняйтесь",
    "уникальн",
    "качественн",
    "😀",
    "🙂",
    "👍",
)


def _draft(project: Project, config: Config) -> draft.Draft:
    evaluation = filters.evaluate(project, config, now=FIXED_NOW)
    assert evaluation.passed, evaluation.skip_reasons
    return draft.generate_draft(project, evaluation, config, now=FIXED_NOW)


def _fixture_by_id(fixture_projects: list[Project]) -> dict[int, Project]:
    return {project.id: project for project in fixture_projects}


@pytest.mark.parametrize("project_id", [900001, 900002, 900003, 900015])
def test_fixture_draft_length_and_tone(config: Config, fixture_projects: list[Project], project_id: int) -> None:
    project = _fixture_by_id(fixture_projects)[project_id]
    generated = _draft(project, config)
    assert config.draft.min_chars <= len(generated.text) <= config.draft.max_chars
    assert len(generated.title) <= 120
    assert "\n" not in generated.title
    assert generated.price == project.budget
    assert 2 <= generated.duration_days <= project.max_days
    lowered = generated.text.lower()
    for phrase in FORBIDDEN:
        assert phrase not in lowered, phrase
    assert generated.text.startswith("Здравствуйте! Посмотрел проект «")
    assert "План:" in generated.text
    assert "Срок:" in generated.text
    assert "Цена:" in generated.text
    assert "Уточните, пожалуйста:" in generated.text
    assert generated.text.endswith("на связи.")


def test_bot_draft_contains_relevant_facts(config: Config, fixture_projects: list[Project]) -> None:
    project = _fixture_by_id(fixture_projects)[900001]
    generated = _draft(project, config)
    text = generated.text
    assert generated.topic == "bot"
    assert "aiogram 3" in text
    assert "14 автотестами" in text
    assert "Telegram-бот" in text
    assert "Цена: 3 000 ₽" in text
    assert "Срок: 5 дней" in text
    assert generated.duration_days == 5
    assert "ПК или VPS" in text


def test_site_draft_uses_site_plan(config: Config, fixture_projects: list[Project]) -> None:
    project = _fixture_by_id(fixture_projects)[900002]
    generated = _draft(project, config)
    text = generated.text
    assert generated.topic == "site"
    assert "HTML/CSS/JS" in text
    assert "Верстаю адаптивно" in text
    assert "Цена: 8 000 ₽" in text
    assert "ландинг" not in text.lower()


def test_parser_draft_uses_parser_plan(config: Config, fixture_projects: list[Project]) -> None:
    project = _fixture_by_id(fixture_projects)[900003]
    generated = _draft(project, config)
    text = generated.text
    assert generated.topic == "parser"
    assert "парсер" in text.lower()
    assert "Excel" in text
    assert "Цена: 2 500 ₽" in text
    assert generated.duration_days == 3


def test_plan_has_three_to_five_numbered_steps(config: Config, fixture_projects: list[Project]) -> None:
    for project in fixture_projects:
        evaluation = filters.evaluate(project, config, now=FIXED_NOW)
        if not evaluation.passed:
            continue
        text = draft.generate_draft(project, evaluation, config, now=FIXED_NOW).text
        steps = re.findall(r"^\d+\. ", text, flags=re.MULTILINE)
        assert 3 <= len(steps) <= 5


def test_draft_asks_one_or_two_questions(config: Config, fixture_projects: list[Project]) -> None:
    for project in fixture_projects:
        evaluation = filters.evaluate(project, config, now=FIXED_NOW)
        if not evaluation.passed:
            continue
        text = draft.generate_draft(project, evaluation, config, now=FIXED_NOW).text
        assert 1 <= text.count("?") <= 2


def test_questions_skip_already_answered_topics(config: Config, fixture_projects: list[Project]) -> None:
    project = _fixture_by_id(fixture_projects)[900001]
    text = _draft(project, config).text
    # The project already mentions админка and says online payment is not needed.
    assert "Нужна ли админка для управления услугами и расписанием?" not in text
    assert "Нужна ли онлайн-оплата или достаточно записи и уведомлений?" not in text
    assert "На чьём ПК или VPS бот будет работать?" in text
    assert "Какие услуги и временные слоты нужно выводить в записи?" in text


def test_task_sentence_skips_greetings(config: Config) -> None:
    project = make_project(description="Добрый день!\nНужен Telegram-бот на aiogram 3 для записи клиентов на приём.")
    sentence = draft.extract_task_sentence(project)
    assert sentence == "нужен Telegram-бот на aiogram 3 для записи клиентов на приём."


def test_task_sentence_falls_back_to_name(config: Config) -> None:
    project = make_project(name="Telegram-бот записи", description="Добрый день!")
    assert draft.extract_task_sentence(project) == "Telegram-бот записи"


def test_task_sentence_is_truncated(config: Config) -> None:
    long_text = "Нужно " + "очень " * 80 + "много работы."
    project = make_project(description=long_text)
    sentence = draft.extract_task_sentence(project, max_len=60)
    assert len(sentence) <= 62
    assert sentence.endswith("…")


def test_task_sentence_handles_html_entities(config: Config) -> None:
    project = make_project(
        description="<p>Нужен бот&nbsp;на aiogram 3 &mdash; запись клиентов &laquo;под ключ&raquo;.</p>"
    )
    sentence = draft.extract_task_sentence(project)
    assert "<p>" not in sentence
    assert "&nbsp;" not in sentence
    assert "запись клиентов" in sentence


def test_offer_title_is_shortened() -> None:
    project = make_project(name="Очень длинное название проекта " * 10)
    title = draft.offer_title(project)
    assert 1 <= len(title) <= 100
    assert "\n" not in title
    short = make_project(name="  Telegram-бот   записи  ")
    assert draft.offer_title(short) == "Telegram-бот записи"


@pytest.mark.parametrize(
    ("name", "description", "topic"),
    [
        ("Нужен парсер", "Нужно спарсить каталог и выгрузить в CSV.", "parser"),
        ("Сайт-визитка", "Нужна вёрстка адаптивного лендинга на HTML/CSS/JS.", "site"),
        ("Android-приложение", "Нужно приложение для Android на Kotlin: справочник категорий.", "android"),
        ("Интеграция с API", "Настроить обмен заказами между сайтом и CRM через API.", "api"),
        ("Доработка на Python", "Есть небольшой проект на Python, нужно обсудить детали и сроки.", "generic"),
        ("Нужен Telegram-бот", "Нужен бот на aiogram 3 для записи на приём.", "bot"),
    ],
)
def test_draft_length_for_every_topic(config: Config, name: str, description: str, topic: str) -> None:
    project = make_project(id=930000, name=name, description=description)
    generated = _draft(project, config)
    assert generated.topic == topic
    assert config.draft.min_chars <= len(generated.text) <= config.draft.max_chars
    assert 3 <= len(re.findall(r"^\d+\. ", generated.text, flags=re.MULTILINE)) <= 5
    assert generated.text.count("?") >= 1


def test_draft_is_deterministic(config: Config, fixture_projects: list[Project]) -> None:
    project = _fixture_by_id(fixture_projects)[900015]
    first = _draft(project, config)
    second = _draft(project, config)
    assert first.text == second.text
    assert first.title == second.title
    assert first.duration_days == second.duration_days


def test_duration_is_capped_by_buyer_deadline(config: Config) -> None:
    project = make_project(max_days=2, budget=5000.0)
    generated = _draft(project, config)
    assert generated.duration_days == 2
    assert "Срок: 2 дня" in generated.text


def test_experience_adds_second_relevant_line(config: Config) -> None:
    project = make_project(
        name="Telegram-бот с лендингом",
        description="Нужен Telegram-бот на aiogram 3 и лендинг на HTML/CSS/JS для записи клиентов.",
    )
    generated = _draft(project, config)
    assert "14 автотестами" in generated.text
    assert "HTML/CSS/JS" in generated.text


def test_price_is_formatted_with_spaces(config: Config) -> None:
    project = make_project(budget=12500.0, description="Нужен Telegram-бот на aiogram 3 для записи клиентов на приём.")
    generated = _draft(project, config)
    assert "Цена: 12 500 ₽" in generated.text
    assert generated.price == 12500.0
