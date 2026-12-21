"""Shared fixtures for autopilot tests (no network access)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from autopilot import fetch
from autopilot.config import Config
from autopilot.models import Project
from autopilot.state import State

from .helpers import STATE_FIXTURE


@pytest.fixture()
def config(tmp_path: Path) -> Config:
    return Config.load(data_dir=tmp_path / "data")


@pytest.fixture()
def state(tmp_path: Path) -> State:
    with State(tmp_path / "autopilot.db") as db:
        yield db


@pytest.fixture()
def state_payload() -> dict[str, Any]:
    return json.loads(STATE_FIXTURE.read_text(encoding="utf-8"))


@pytest.fixture()
def fixture_projects(state_payload: dict[str, Any]) -> list[Project]:
    projects, _ = fetch.parse_state_projects(state_payload)
    return projects
