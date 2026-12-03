import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures"

if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
# `tests/test_changesets.py` importa `qgis2matsim` (código puro del plugin). Sin
# esto la suite falla al COLECTAR cuando se corre `pytest tests` o el `pytest`
# por defecto (testpaths=["tests"]): solo `plugin_tests/conftest.py` añadía
# `plugin/` y ese conftest no se carga si ese directorio no es un argumento.
if str(REPO / "plugin") not in sys.path:
    sys.path.insert(0, str(REPO / "plugin"))

import pytest


@pytest.fixture(scope="module")
def fx() -> Path:
    return FIXTURES
