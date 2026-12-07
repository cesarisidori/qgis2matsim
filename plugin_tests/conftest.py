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


def _add_qgis_plugins_dir() -> None:
    """Hace importable `processing` fuera de la GUI de QGIS.

    `processing` vive en ``apps/<qgis>/python/plugins`` (junto al paquete
    `qgis`) y QGIS lo carga al arrancar; con la GUI cerrada y
    `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1` nadie lo registra. En Windows además
    ``python-qgis.bat`` resetea PYTHONPATH, así que derivamos la ruta de
    ``qgis.__file__`` (``…/python/qgis`` → ``…/python/plugins``).
    """
    try:
        import qgis
    except ImportError:
        return
    plugins = Path(qgis.__file__).resolve().parents[1] / "plugins"
    if plugins.is_dir() and str(plugins) not in sys.path:
        sys.path.append(str(plugins))


_add_qgis_plugins_dir()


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


@pytest.fixture(autouse=True)
def _reset_crs_backend():
    """Restaura el backend de CRS de matsimkit antes y después de cada test.

    `initGui()` registra el backend osr y varios tests instancian el plugin
    directamente: sin el reset, el override global se fugaría al resto de la
    corrida y los tests de pyproj (lock, concurrencia) dejarían de ejercitar
    su camino según el orden.
    """
    try:
        from matsimkit.crs import set_backend
    except ImportError:
        yield
        return
    set_backend(None)
    yield
    set_backend(None)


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
