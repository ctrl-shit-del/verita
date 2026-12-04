from __future__ import annotations

import pytest
from gw_helpers import FakeConnector, make_gateway

from verita_gateway import Gateway, InMemoryEvidenceStore


@pytest.fixture
def gw() -> tuple[Gateway, InMemoryEvidenceStore, FakeConnector]:
    return make_gateway()
