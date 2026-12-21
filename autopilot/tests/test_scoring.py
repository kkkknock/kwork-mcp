"""Tests for the scoring model in autopilot.filters."""

from __future__ import annotations

from datetime import timedelta

from autopilot import filters
from autopilot.config import Config

from .helpers import FIXED_NOW, make_project


def _score(project, config: Config) -> filters.Evaluation:
    return filters.evaluate(project, config, now=FIXED_NOW)


def test_score_bounds(config: Config) -> None:
    for budget in (1000, 3000, 6000, 50000):
        result = _score(make_project(budget=budget), config)
        assert result.passed is True
        assert 0.0 <= result.score <= 100.0
        assert result.parts["rate"] <= 1.0
        assert result.parts["competition"] <= 1.0


def test_higher_budget_raises_rate_component(config: Config) -> None:
    low = _score(make_project(budget=3000.0), config)
    high = _score(make_project(budget=12000.0), config)
    assert high.parts["hourly_rate"] > low.parts["hourly_rate"]
    assert high.parts["rate"] > low.parts["rate"]
    assert high.score > low.score


def test_fewer_offers_raise_competition_component(config: Config) -> None:
    few = _score(make_project(offers_count=2), config)
    many = _score(make_project(offers_count=100), config)
    assert few.parts["competition"] > many.parts["competition"]
    assert few.score > many.score
    assert few.parts["competition"] == round(1 / (1 + 2 / config.scoring.competition_half), 3)


def test_hiring_percent_affects_score(config: Config) -> None:
    good = _score(make_project(buyer_hired=90), config)
    bad = _score(make_project(buyer_hired=10), config)
    assert good.parts["hired"] > bad.parts["hired"]
    assert good.score > bad.score


def test_new_buyer_gets_neutral_hired_component(config: Config) -> None:
    newbie = _score(make_project(buyer_wants=0, buyer_hired=0), config)
    assert newbie.parts["hired"] == 0.5


def test_possible_budget_headroom_raises_budget_component(config: Config) -> None:
    tight = _score(make_project(budget=6000.0, possible_budget=6000.0), config)
    roomy = _score(make_project(budget=6000.0, possible_budget=18000.0), config)
    assert roomy.parts["budget_max"] > tight.parts["budget_max"]
    assert roomy.score > tight.score


def test_freshness_component(config: Config) -> None:
    fresh = _score(make_project(created_at=FIXED_NOW - timedelta(hours=1)), config)
    stale = _score(make_project(created_at=FIXED_NOW - timedelta(hours=40)), config)
    assert fresh.parts["fresh"] > stale.parts["fresh"]
    assert fresh.score > stale.score
    assert fresh.parts["age_hours"] == 1.0


def test_freshness_prefers_reactivation_time(config: Config) -> None:
    project = make_project(
        created_at=FIXED_NOW - timedelta(days=300),
        activated_at=FIXED_NOW - timedelta(hours=1),
    )
    result = _score(project, config)
    assert result.parts["age_hours"] == 1.0
    assert result.parts["fresh"] > 0.9


def test_missing_created_at_uses_neutral_freshness(config: Config) -> None:
    result = _score(make_project(created_at=None), config)
    assert result.passed is True
    assert result.parts["fresh"] == 0.5
    assert all("свежесть" not in line for line in result.why)


def test_estimate_hours_by_topic(config: Config) -> None:
    bot = filters.estimate_hours(make_project(name="Telegram-бот", description="Нужен Telegram-бот на aiogram 3."))
    parser = filters.estimate_hours(make_project(name="Парсер", description="Нужно спарсить товары с сайта."))
    spa = filters.estimate_hours(
        make_project(name="SPA", description="Нужен SPA с личным кабинетом и админкой на HTML/CSS/JS.")
    )
    assert bot >= 10
    assert parser >= 8
    assert spa >= 24
    assert spa > bot > parser


def test_estimate_hours_grows_with_complexity(config: Config) -> None:
    simple = filters.estimate_hours(
        make_project(name="Простой бот", description="Нужен простой Telegram-бот на aiogram 3.")
    )
    complex_project = filters.estimate_hours(
        make_project(
            name="Бот с админкой и оплатой",
            description=(
                "Нужен Telegram-бот на aiogram 3: личный кабинет, админка, роли и права доступа, онлайн-оплата, "
                "интеграция с CRM по API, уведомления, рассылки, календарь и расписание, выгрузка в Excel."
            ),
        )
    )
    assert complex_project > simple
    assert complex_project <= 80.0


def test_estimate_hours_counts_attachments(config: Config) -> None:
    without_files = filters.estimate_hours(make_project(files_count=0))
    with_files = filters.estimate_hours(make_project(files_count=2))
    assert with_files == without_files + 1.0


def test_deadline_penalty(config: Config) -> None:
    tight = _score(make_project(max_days=2, budget=6000.0), config)
    roomy = _score(make_project(max_days=10, budget=6000.0), config)
    assert tight.parts["feasible"] == 0.0
    assert roomy.parts["feasible"] == 1.0
    assert any("срок впритык" in line for line in tight.why)
    assert tight.score < roomy.score


def test_score_is_rounded(config: Config) -> None:
    result = _score(make_project(), config)
    assert result.score == round(result.score, 1)
    assert result.hourly_rate == round(result.hourly_rate, 1)
