import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures"

if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

import pytest


@pytest.fixture(scope="module")
def fx() -> Path:
    return FIXTURES
