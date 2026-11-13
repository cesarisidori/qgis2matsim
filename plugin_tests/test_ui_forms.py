"""Carga de los formularios Qt Designer del plugin con `uic.loadUiType`.

Aquí se reproduce el fallo real de F2.2: `dialog_export.ui` declaraba la
propiedad `horizontalHeaderStretchLastSection` en un `QTableWidget`; Designer la
guarda como propiedad y `uic` la traduce a
`setHorizontalHeaderStretchLastSection()`, que no existe en `QTableWidget`, de
modo que `setupUi` lanzaba `AttributeError` al abrir el diálogo.

Los tests de Qt requieren QGIS/PyQGIS: sin él se saltan (`importorskip`) para
que `python -m pytest -q plugin_tests` siga verde en CI. Con QGIS (headless,
`QT_QPA_PLATFORM=offscreen`) instancian los diálogos y el dock reales,
comprueban que `setupUi` no falla y que el estiramiento de la última columna se
aplica desde Python con `horizontalHeader().setStretchLastSection(True)`.
"""

import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = REPO / "plugin"
PLUGIN_DIR = PLUGIN_ROOT / "qgis2matsim"
FORMS = ("dialog_import.ui", "dialog_export.ui", "panel_validation.ui")

for _path in (REPO / "src", PLUGIN_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))


def _require_qgis():
    pytest.importorskip("qgis.PyQt", reason="requiere QGIS/PyQGIS instalado")
    pytest.importorskip("qgis.core", reason="requiere QGIS/PyQGIS instalado")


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


@pytest.fixture(scope="module")
def qgis_app():
    """`QgsApplication` headless compartida por los tests de widgets."""
    _require_qgis()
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


def test_forms_do_not_declare_table_stretch_property():
    """La propiedad de Designer no debe volver a los .ui (uic no la resuelve)."""
    for form in FORMS:
        tree = ET.parse(PLUGIN_DIR / form)
        names = [node.get("name") for node in tree.iter("property")]
        assert "horizontalHeaderStretchLastSection" not in names, form


@pytest.mark.parametrize("form", FORMS)
def test_ui_form_loads_with_uic(qgis_app, form):
    """Los tres .ui se dejan cargar por `uic.loadUiType` sin tocar `setupUi`."""
    from qgis.PyQt import uic

    form_class, base_class = uic.loadUiType(str(PLUGIN_DIR / form))
    assert form_class is not None
    assert base_class is not None


def test_import_dialog_setup_ui(qgis_app):
    """`ImportDialog.setupUi` se ejecuta sin `AttributeError`."""
    from qgis2matsim.dialogs import ImportDialog

    dialog = ImportDialog(None)
    try:
        assert dialog.scenarioDirWidget is not None
        assert dialog.buttonBox is not None
    finally:
        dialog.close()


def test_export_dialog_setup_ui_and_stretch_last_section(qgis_app):
    """`ExportDialog.setupUi` carga y la última columna absorbe el ancho."""
    from qgis2matsim.dialogs import ExportDialog

    dialog = ExportDialog(None)
    try:
        header = dialog.filesTable.horizontalHeader()
        assert header.stretchLastSection() is True
    finally:
        dialog.close()


def test_validation_panel_setup_ui_and_stretch_last_section(qgis_app, monkeypatch):
    """El dock F2.3 carga y aplica el stretch de la última columna en código."""
    from qgis2matsim import panel as panel_module

    # Sin `_restore_settings` no se precarga el GPKG del perfil real (ni se
    # lanza un auto-revalidado desde el test): el test solo valida el setupUi.
    monkeypatch.setattr(
        panel_module.ValidationPanel, "_restore_settings", lambda self: None)
    dock = panel_module.ValidationPanel(None)
    try:
        header = dock.findingsTable.horizontalHeader()
        assert header.stretchLastSection() is True
        assert dock.findingsTable.columnCount() == 4
        assert dock.severityCombo.count() == 4
        assert dock.autoRevalidateCheck is not None
    finally:
        dock.shutdown()
        dock.deleteLater()
