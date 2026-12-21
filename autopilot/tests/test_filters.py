"""Tests for autopilot.filters: normalization, keyword matching and skip rules."""

from __future__ import annotations

from autopilot import filters
from autopilot.config import Config
from autopilot.models import Project

from .helpers import FIXED_NOW, make_project


def test_normalize_text() -> None:
    raw = "  <p>Нужен&nbsp;<b>Telegram-бот</b> &laquo;под ключ&raquo; &mdash; срочно!  </p>\nЁлка  "
    normalized = filters.normalize_text(raw)
    assert normalized == 'нужен telegram-бот "под ключ" - срочно! елка'
    assert filters.normalize_text(None) == ""


def test_match_keywords_short_ascii_whole_words() -> None:
    assert filters.match_keywords("формат JSON и javascript", ["js"]) == []
    assert filters.match_keywords("html/css/js", ["js", "css", "html"]) == ["js", "css", "html"]
    assert filters.match_keywords("борьба со спамом", ["spa"]) == []
    assert filters.match_keywords("нужен spa-сайт", ["spa"]) == ["spa"]
    assert filters.match_keywords("вызов api и apify", ["api"]) == ["api"]
    assert filters.match_keywords("php7 и php", ["php"]) == ["php"]


def test_match_keywords_stems_and_boundaries() -> None:
    assert filters.match_keywords("нужен телеграм-бот для записи", ["бот", "телеграм"]) == ["бот", "телеграм"]
    assert filters.match_keywords("работа с заказами", ["бот"]) == []
    assert filters.match_keywords("спарсить товары", ["парс", "спарс"]) == ["спарс"]
    assert filters.match_keywords("вёрстка лендинга", ["верст", "лендинг"]) == ["верст", "лендинг"]
    assert filters.match_keywords("доработка 1С:Предприятие", ["1с"]) == ["1с"]
    assert filters.match_keywords("версия 21с", ["1с"]) == []
    assert filters.match_keywords("нужен C++ разработчик", ["c++"]) == ["c++"]
    assert filters.match_keywords("проект на java", ["java"]) == ["java"]
    assert filters.match_keywords("проект на javascript", ["java"]) == []


def test_skip_low_budget(config: Config) -> None:
    result = filters.evaluate(make_project(budget=900.0), config, now=FIXED_NOW)
    assert result.passed is False
    assert any("бюджет" in reason for reason in result.skip_reasons)
    assert result.score == 0.0


def test_skip_short_deadline(config: Config) -> None:
    result = filters.evaluate(make_project(max_days=1), config, now=FIXED_NOW)
    assert result.passed is False
    assert any("срок" in reason for reason in result.skip_reasons)


def test_skip_too_many_offers(config: Config) -> None:
    result = filters.evaluate(make_project(offers_count=151), config, now=FIXED_NOW)
    assert result.passed is False
    assert any("откликов: 151" in reason for reason in result.skip_reasons)
    assert filters.evaluate(make_project(offers_count=150), config, now=FIXED_NOW).passed is True


def test_skip_little_time_left(config: Config) -> None:
    result = filters.evaluate(make_project(time_left_hours=1.5), config, now=FIXED_NOW)
    assert result.passed is False
    assert any("осталось" in reason for reason in result.skip_reasons)


def test_unknown_time_left_does_not_skip(config: Config) -> None:
    result = filters.evaluate(make_project(time_left_hours=None), config, now=FIXED_NOW)
    assert result.passed is True


def test_skip_inactive_project(config: Config) -> None:
    result = filters.evaluate(make_project(status="archive"), config, now=FIXED_NOW)
    assert result.passed is False
    assert any("не активен" in reason for reason in result.skip_reasons)
    assert result.skip_reasons[0].startswith("не активен")


def test_skip_foreign_stack(config: Config) -> None:
    result = filters.evaluate(
        make_project(name="Доработка на 1С", description="Нужна доработка конфигурации 1С и интеграция с Bitrix."),
        config,
        now=FIXED_NOW,
    )
    assert result.passed is False
    assert any(reason.startswith("чужой стек") for reason in result.skip_reasons)


def test_skip_dle_and_other_cms(config: Config) -> None:
    result = filters.evaluate(
        make_project(
            name="Доработать доску объявлений на DLE 22",
            description="Нужно доработать сайт объявлений на DLE 22 версии, нужен разработчик по DLE.",
        ),
        config,
        now=FIXED_NOW,
    )
    assert result.passed is False
    assert any(reason.startswith("чужой стек") for reason in result.skip_reasons)


def test_skip_react_nextjs(config: Config) -> None:
    result = filters.evaluate(
        make_project(name="SPA на React", description="Нужен SPA на React и Next.js с админкой и API."),
        config,
        now=FIXED_NOW,
    )
    assert result.passed is False
    assert any(reason.startswith("чужой стек") for reason in result.skip_reasons)


def test_skip_smm_and_promotion(config: Config) -> None:
    result = filters.evaluate(
        make_project(
            name="SMM-менеджер",
            description="Ищем SMM-менеджера для продвижения канала, лидогенерации и таргета.",
        ),
        config,
        now=FIXED_NOW,
    )
    assert result.passed is False
    assert any(reason.startswith("SMM") for reason in result.skip_reasons)


def test_skip_vacancy(config: Config) -> None:
    result = filters.evaluate(
        make_project(
            name="Python-разработчик",
            description="Вакансия: python-разработчик в штат, оклад и график работы обсуждаются.",
        ),
        config,
        now=FIXED_NOW,
    )
    assert result.passed is False
    assert any(reason.startswith("вакансия") for reason in result.skip_reasons)


def test_skip_vague_dm_without_substance(config: Config) -> None:
    result = filters.evaluate(make_project(name="Сделать бота", description="ТЗ в ЛС. Пишите."), config, now=FIXED_NOW)
    assert result.passed is False
    assert any(reason.startswith("ТЗ в ЛС без сути") for reason in result.skip_reasons)


def test_vague_dm_with_detailed_description_passes(config: Config) -> None:
    description = (
        "Нужен Telegram-бот на aiogram 3 для записи на приём. Подробное ТЗ в ЛС, но основное опишу здесь: "
        "пять услуг, три мастера, расписание по дням, клиент выбирает услугу и время, получает подтверждение, "
        "мастер видит записи в админке, за день до визита отправляется напоминание."
    )
    result = filters.evaluate(make_project(description=description), config, now=FIXED_NOW)
    assert result.passed is True
    assert result.score > 0


def test_skip_payment_outside_kwork(config: Config) -> None:
    result = filters.evaluate(
        make_project(description="Нужен Telegram-бот на Python. Оплата вне Kwork, напрямую на карту."),
        config,
        now=FIXED_NOW,
    )
    assert result.passed is False
    assert any(reason.startswith("оплата вне Kwork") for reason in result.skip_reasons)


def test_skip_off_profile(config: Config) -> None:
    result = filters.evaluate(
        make_project(name="Юрист", description="Требуется опытный юрист для составления протокола разногласий."),
        config,
        now=FIXED_NOW,
    )
    assert result.passed is False
    assert any(reason.startswith("не по профилю") for reason in result.skip_reasons)


def test_skip_whatsapp(config: Config) -> None:
    result = filters.evaluate(
        make_project(name="Бот для WhatsApp", description="Нужен бот для WhatsApp на Python: приём заказов."),
        config,
        now=FIXED_NOW,
    )
    assert result.passed is False
    assert any("WhatsApp" in reason for reason in result.skip_reasons)


def test_skip_reasons_collect_multiple(config: Config) -> None:
    result = filters.evaluate(
        make_project(
            name="Сайт на Joomla", description="Нужен сайт на Joomla, бюджет 300, срок 1 день.", budget=300, max_days=1
        ),
        config,
        now=FIXED_NOW,
    )
    assert result.passed is False
    joined = "; ".join(result.skip_reasons)
    assert "бюджет" in joined
    assert "срок" in joined
    assert "чужой стек" in joined


def test_passing_project_has_score_and_why(config: Config) -> None:
    result = filters.evaluate(make_project(), config, now=FIXED_NOW)
    assert result.passed is True
    assert 0 < result.score <= 100
    assert {"telegram", "бот", "aiogram"}.issubset(set(result.matched_keywords))
    why = "; ".join(result.why)
    assert "совпадение" in why
    assert "ставка" in why
    assert "откликов: 3" in why
    assert "заказчик нанимает 60%" in why


def test_evaluate_all_sorts_passed_by_score(config: Config) -> None:
    weak = make_project(id=1, budget=1500, offers_count=100)
    strong = make_project(id=2, budget=20000, offers_count=1)
    skipped = make_project(id=3, budget=100)
    results = filters.evaluate_all([weak, skipped, strong], config, now=FIXED_NOW)
    assert [ev.project.id for ev in results] == [2, 1, 3]
    assert results[0].passed and results[1].passed and not results[2].passed


def test_skip_breakdown(config: Config) -> None:
    projects = [
        make_project(id=1, budget=100),
        make_project(id=2, budget=200),
        make_project(id=3, name="Юрист", description="Требуется опытный юрист для составления документов."),
        make_project(id=4),
    ]
    results = filters.evaluate_all(projects, config, now=FIXED_NOW)
    breakdown = dict(filters.skip_breakdown(results))
    assert breakdown["бюджет"] == 2
    assert breakdown["не по профилю"] == 1


def test_fixture_pass_and_skip_sets(config: Config, fixture_projects: list[Project]) -> None:
    results = {ev.project.id: ev for ev in filters.evaluate_all(fixture_projects, config, now=FIXED_NOW)}
    passed = {pid for pid, ev in results.items() if ev.passed}
    assert passed == {900001, 900002, 900003, 900015}

    assert any(r.startswith("чужой стек") for r in results[900004].skip_reasons)
    assert any(r.startswith("SMM") for r in results[900005].skip_reasons)
    assert any(r.startswith("бюджет") for r in results[900006].skip_reasons)
    assert any(r.startswith("срок") for r in results[900007].skip_reasons)
    assert any(r.startswith("откликов") for r in results[900008].skip_reasons)
    assert any(r.startswith("осталось") for r in results[900009].skip_reasons)
    assert any(r.startswith("ТЗ в ЛС") for r in results[900010].skip_reasons)
    assert any(r.startswith("оплата вне Kwork") for r in results[900011].skip_reasons)
    assert any(r.startswith("чужой стек") for r in results[900012].skip_reasons)
    assert any(r.startswith("не по профилю") for r in results[900013].skip_reasons)
    assert any("WhatsApp" in r for r in results[900014].skip_reasons)


def test_primary_topic_prefers_stronger_signal(fixture_projects: list[Project]) -> None:
    by_id = {p.id: p for p in fixture_projects}
    assert filters.primary_topic(by_id[900001]) == "bot"
    assert filters.primary_topic(by_id[900002]) == "site"
    assert filters.primary_topic(by_id[900003]) == "parser"
    assert filters.primary_topic(by_id[900015]) == "bot"


def test_detect_topics_and_generic() -> None:
    assert filters.detect_topics("Нужен Telegram-бот на aiogram") == ["bot"]
    assert filters.detect_topics("Собрать парсер на Python") == ["parser"]
    generic = make_project(name="Доработка на Python", description="Есть проект на Python, нужно обсудить детали.")
    assert filters.detect_topics(f"{generic.name} {generic.description}") == []
    assert filters.primary_topic(generic) == "generic"
