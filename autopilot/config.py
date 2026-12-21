"""Typed loader for ``autopilot/config.yaml``."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import time
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG_PATH = Path(__file__).with_name("config.yaml")
DEFAULT_DATA_DIR = Path(__file__).with_name("data")
ENV_CONFIG = "AUTOPILOT_CONFIG"
ENV_DATA_DIR = "AUTOPILOT_DATA_DIR"


class ConfigError(ValueError):
    """Raised when config.yaml is missing fields or internally inconsistent."""


def _require(mapping: Mapping[str, Any], key: str, where: str) -> Any:
    if key not in mapping:
        raise ConfigError(f"{where}: missing key {key!r}")
    return mapping[key]


def _parse_hhmm(value: Any, where: str) -> time:
    text = str(value).strip()
    parts = text.split(":")
    if len(parts) != 2:
        raise ConfigError(f"{where}: expected HH:MM, got {value!r}")
    try:
        hour, minute = int(parts[0]), int(parts[1])
        return time(hour, minute)
    except ValueError as exc:
        raise ConfigError(f"{where}: expected HH:MM, got {value!r}") from exc


def _as_tuple(values: Any, where: str) -> tuple[str, ...]:
    if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
        raise ConfigError(f"{where}: expected a list of strings")
    return tuple(v.strip() for v in values if v.strip())


@dataclass(frozen=True)
class LimitsConfig:
    """Human-like sending limits."""

    max_per_window: int
    window_hours: float
    min_gap_minutes: int
    max_gap_minutes: int
    active_start: time
    active_end: time
    quiet_start: time
    quiet_end: time
    buyer_cooldown_days: int
    timezone_name: str = "Europe/Moscow"


@dataclass(frozen=True)
class ScoringWeights:
    rate: float
    competition: float
    hired: float
    budget_max: float
    fresh: float


@dataclass(frozen=True)
class ScoringConfig:
    hourly_min: float
    hourly_target: float
    competition_half: float
    freshness_half_hours: float
    feasibility_penalty: float
    weights: ScoringWeights


@dataclass(frozen=True)
class DraftConfig:
    min_chars: int
    max_chars: int


@dataclass(frozen=True)
class SkipGroup:
    reason: str
    keywords: tuple[str, ...]


@dataclass(frozen=True)
class ProfileConfig:
    name: str
    greeting: str
    closing: str
    hours_per_week: float
    daily_hours: float
    about: str
    contacts: tuple[str, ...]
    experience: Mapping[str, str]


@dataclass(frozen=True)
class Config:
    """Full autopilot configuration."""

    profile: ProfileConfig
    min_price: float
    max_days_min: int
    max_offers: int
    min_time_left_hours: float
    limits: LimitsConfig
    scoring: ScoringConfig
    draft: DraftConfig
    positive_keywords: tuple[str, ...]
    min_positive_matches: int
    skip_groups: tuple[SkipGroup, ...]
    payment_outside: tuple[str, ...]
    vague_dm_phrases: tuple[str, ...]
    vague_dm_max_chars: int
    path: Path
    data_dir: Path

    def db_path(self) -> Path:
        return self.data_dir / "autopilot.db"

    def cache_path(self) -> Path:
        return self.data_dir / "projects.json"

    @classmethod
    def load(cls, path: str | Path | None = None, data_dir: str | Path | None = None) -> Config:
        """Load and validate config.yaml (or ``AUTOPILOT_CONFIG``)."""
        config_path = Path(path or os.environ.get(ENV_CONFIG) or DEFAULT_CONFIG_PATH)
        if not config_path.is_file():
            raise ConfigError(f"файл конфигурации не найден: {config_path}")
        try:
            raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise ConfigError(f"{config_path}: некорректный YAML: {exc}") from exc
        if not isinstance(raw, Mapping):
            raise ConfigError(f"{config_path}: ожидался словарь верхнего уровня")

        profile_raw = _require(raw, "profile", "config")
        if not isinstance(profile_raw, Mapping):
            raise ConfigError("profile: expected a mapping")
        experience_raw = profile_raw.get("experience") or {}
        if not isinstance(experience_raw, Mapping):
            raise ConfigError("profile.experience: expected a mapping of topic -> text")
        experience = {str(k): str(v) for k, v in experience_raw.items()}
        if "generic" not in experience:
            raise ConfigError("profile.experience: 'generic' fallback text is required")
        profile = ProfileConfig(
            name=str(_require(profile_raw, "name", "profile")),
            greeting=str(profile_raw.get("greeting") or "Здравствуйте!"),
            closing=str(profile_raw.get("closing") or ""),
            hours_per_week=float(profile_raw.get("hours_per_week") or 20),
            daily_hours=float(profile_raw.get("daily_hours") or 3),
            about=str(profile_raw.get("about") or "").strip(),
            contacts=_as_tuple(profile_raw.get("contacts") or [], "profile.contacts"),
            experience=experience,
        )
        if profile.hours_per_week <= 0 or profile.daily_hours <= 0:
            raise ConfigError("profile.hours_per_week and profile.daily_hours must be positive")

        rules = _require(raw, "rules", "config")
        if not isinstance(rules, Mapping):
            raise ConfigError("rules: expected a mapping")
        limits_raw = _require(rules, "limits", "rules")
        if not isinstance(limits_raw, Mapping):
            raise ConfigError("rules.limits: expected a mapping")
        active_start = _parse_hhmm(_require(limits_raw, "active_start", "rules.limits"), "rules.limits.active_start")
        active_end = _parse_hhmm(_require(limits_raw, "active_end", "rules.limits"), "rules.limits.active_end")
        quiet_raw = limits_raw.get("quiet_hours") or {}
        if not isinstance(quiet_raw, Mapping):
            raise ConfigError("rules.limits.quiet_hours: expected a mapping")
        quiet_start = _parse_hhmm(quiet_raw.get("start", "00:00"), "rules.limits.quiet_hours.start")
        quiet_end = _parse_hhmm(quiet_raw.get("end", "00:00"), "rules.limits.quiet_hours.end")
        if quiet_start != active_end or quiet_end != active_start:
            raise ConfigError(
                "rules.limits.quiet_hours must be the complement of active hours: "
                f"quiet {quiet_start:%H:%M}-{quiet_end:%H:%M} vs active {active_start:%H:%M}-{active_end:%H:%M}"
            )
        if active_start == active_end:
            raise ConfigError("rules.limits: active_start and active_end must differ")
        limits = LimitsConfig(
            max_per_window=int(_require(limits_raw, "max_per_window", "rules.limits")),
            window_hours=float(_require(limits_raw, "window_hours", "rules.limits")),
            min_gap_minutes=int(_require(limits_raw, "min_gap_minutes", "rules.limits")),
            max_gap_minutes=int(_require(limits_raw, "max_gap_minutes", "rules.limits")),
            active_start=active_start,
            active_end=active_end,
            quiet_start=quiet_start,
            quiet_end=quiet_end,
            buyer_cooldown_days=int(limits_raw.get("buyer_cooldown_days", 30)),
            timezone_name=str(limits_raw.get("timezone") or "Europe/Moscow"),
        )
        if limits.max_per_window < 1 or limits.window_hours <= 0:
            raise ConfigError("rules.limits: max_per_window and window_hours must be positive")
        if limits.min_gap_minutes < 1 or limits.max_gap_minutes < limits.min_gap_minutes:
            raise ConfigError("rules.limits: need 1 <= min_gap_minutes <= max_gap_minutes")
        if limits.buyer_cooldown_days < 0:
            raise ConfigError("rules.limits.buyer_cooldown_days must be >= 0")

        scoring_raw = rules.get("scoring") or {}
        if not isinstance(scoring_raw, Mapping):
            raise ConfigError("rules.scoring: expected a mapping")
        weights_raw = scoring_raw.get("weights") or {}
        if not isinstance(weights_raw, Mapping):
            raise ConfigError("rules.scoring.weights: expected a mapping")
        weights = ScoringWeights(
            rate=float(weights_raw.get("rate", 0.35)),
            competition=float(weights_raw.get("competition", 0.25)),
            hired=float(weights_raw.get("hired", 0.15)),
            budget_max=float(weights_raw.get("budget_max", 0.10)),
            fresh=float(weights_raw.get("fresh", 0.15)),
        )
        weight_sum = weights.rate + weights.competition + weights.hired + weights.budget_max + weights.fresh
        if not 0.99 <= weight_sum <= 1.01:
            raise ConfigError(f"rules.scoring.weights must sum to 1.0, got {weight_sum:.3f}")
        scoring = ScoringConfig(
            hourly_min=float(scoring_raw.get("hourly_min", 200)),
            hourly_target=float(scoring_raw.get("hourly_target", 600)),
            competition_half=float(scoring_raw.get("competition_half", 25)),
            freshness_half_hours=float(scoring_raw.get("freshness_half_hours", 12)),
            feasibility_penalty=float(scoring_raw.get("feasibility_penalty", 15)),
            weights=weights,
        )
        if scoring.hourly_min <= 0 or scoring.hourly_target <= scoring.hourly_min:
            raise ConfigError("rules.scoring: need 0 < hourly_min < hourly_target")
        if scoring.competition_half <= 0 or scoring.freshness_half_hours <= 0:
            raise ConfigError("rules.scoring: competition_half and freshness_half_hours must be positive")

        draft_raw = rules.get("draft") or {}
        if not isinstance(draft_raw, Mapping):
            raise ConfigError("rules.draft: expected a mapping")
        draft = DraftConfig(
            min_chars=int(draft_raw.get("min_chars", 700)),
            max_chars=int(draft_raw.get("max_chars", 1200)),
        )
        if not 0 < draft.min_chars < draft.max_chars:
            raise ConfigError("rules.draft: need 0 < min_chars < max_chars")

        keywords_raw = _require(raw, "keywords", "config")
        if not isinstance(keywords_raw, Mapping):
            raise ConfigError("keywords: expected a mapping")
        positive = _as_tuple(_require(keywords_raw, "positive", "keywords"), "keywords.positive")
        if not positive:
            raise ConfigError("keywords.positive must not be empty")

        groups_raw = keywords_raw.get("skip_groups") or []
        if not isinstance(groups_raw, list):
            raise ConfigError("keywords.skip_groups: expected a list")
        groups: list[SkipGroup] = []
        for index, item in enumerate(groups_raw):
            if not isinstance(item, Mapping):
                raise ConfigError(f"keywords.skip_groups[{index}]: expected a mapping")
            groups.append(
                SkipGroup(
                    reason=str(_require(item, "reason", f"keywords.skip_groups[{index}]")),
                    keywords=_as_tuple(
                        _require(item, "keywords", f"keywords.skip_groups[{index}]"),
                        f"keywords.skip_groups[{index}].keywords",
                    ),
                )
            )

        resolved_data_dir = Path(data_dir or os.environ.get(ENV_DATA_DIR) or DEFAULT_DATA_DIR)

        return cls(
            profile=profile,
            min_price=float(_require(rules, "min_price", "rules")),
            max_days_min=int(_require(rules, "max_days_min", "rules")),
            max_offers=int(_require(rules, "max_offers", "rules")),
            min_time_left_hours=float(rules.get("min_time_left_hours", 2)),
            limits=limits,
            scoring=scoring,
            draft=draft,
            positive_keywords=positive,
            min_positive_matches=int(keywords_raw.get("min_positive_matches", 1)),
            skip_groups=tuple(groups),
            payment_outside=_as_tuple(keywords_raw.get("payment_outside") or [], "keywords.payment_outside"),
            vague_dm_phrases=_as_tuple(keywords_raw.get("vague_dm_phrases") or [], "keywords.vague_dm_phrases"),
            vague_dm_max_chars=int(keywords_raw.get("vague_dm_max_chars", 160)),
            path=config_path,
            data_dir=resolved_data_dir,
        )
