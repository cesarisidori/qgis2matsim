"""Fixtures compartidas de `plugin_tests`.

Una sola `QgsApplication` headless por sesión: crear y destruir varias
instancias Qt en la misma corrida aborta el intérprete (Qt solo admite una
`QApplication`). Los tests que no necesitan QGIS se saltan con `importorskip`.
"""

import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

for _path in (REPO / "src", REPO / "plugin"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))


def _qgis_prefix():
    """Prefijo de instalación de QGIS para `QgsApplication.setPrefixPath`."""
    prefix = os.environ.get("QGIS_PREFIX_PATH", "")
    if prefix and os.path.isdir(prefix):
        return prefix
    import qgis

    candidate = Path(qgis.__file__).resolve().parents[2]
    if (candidate / "resources").is_dir():
        return str(candidate)
    return ""


@pytest.fixture(scope="session")
def qgis_app():
    """`QgsApplication` headless compartida por todos los tests de QGIS."""
    pytest.importorskip("qgis.PyQt", reason="requiere QGIS/PyQGIS instalado")
    pytest.importorskip("qgis.core", reason="requiere QGIS/PyQGIS instalado")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from qgis.PyQt.QtWidgets import QApplication
    from qgis.core import QgsApplication

    existing = QApplication.instance()
    if existing is not None:
        yield existing
        return
    prefix = _qgis_prefix()
    if prefix:
        QgsApplication.setPrefixPath(prefix, True)
    app = QgsApplication([], True)
    app.initQgis()
    try:
        yield app
    finally:
        app.exitQgis()
