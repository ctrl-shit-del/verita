from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from sandbox import build_world
from sandbox.simulated_model import SimulatedModel

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=ZoneInfo("Asia/Kolkata"))


# For tests about paying compensation: a UPI transfer's is owed by the beneficiary bank, so only that one pays it.
AT_THE_BENEFICIARY_BANK = pytest.mark.parametrize("world", ["beneficiary_bank"], indirect=True)


@pytest.fixture
def world(request):  # type: ignore[no-untyped-def]
    return build_world(SimulatedModel(), dispute_clock=lambda: NOW,
                       dispute_role=getattr(request, "param", "originator_bank"))
