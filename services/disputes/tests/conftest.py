from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from sandbox import build_world
from sandbox.simulated_model import SimulatedModel

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=ZoneInfo("Asia/Kolkata"))


@pytest.fixture
def world():  # type: ignore[no-untyped-def]
    return build_world(SimulatedModel(), dispute_clock=lambda: NOW)
