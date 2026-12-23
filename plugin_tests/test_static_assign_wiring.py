"""Cableado de «Asignación estática…» (F4.4) — requiere PyQGIS, sin modales.

Verifica la acción en el menú «Análisis», la construcción del diálogo y sus
valores por defecto (algoritmo/propósito/iteraciones/cores).
"""

import sys
from pathlib import Path

import pytest

qgis = pytest.importorskip("qgis")

REPO = Path(__file__).resolve().parents[1]
for _path in (REPO / "src", REPO / "plugin" / "qgis2matsim"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))


class _Iface:
    def mainWindow(self):
        return None

    def addToolBarIcon(self, action):
        pass

    def removeToolBarIcon(self, action):
        pass


def test_menu_registra_la_accion(qgis_app):
    from qgis2matsim import mainPlugin
    from qgis2matsim.static_assign_actions import (
        STATIC_ASSIGN_ACTION,
        STATIC_ASSIGN_TITLE,
    )

    plugin = mainPlugin.MatsimPlugin(_Iface())
    plugin.initGui()
    try:
        by_name = {action.objectName(): action
                   for action in plugin.actions}
        action = by_name[STATIC_ASSIGN_ACTION]
        assert action.text() == STATIC_ASSIGN_TITLE == "Asignación estática…"
        groups = {submenu.title(): [action.text()
                                    for action in submenu.actions()]
                  for submenu in plugin.menu_groups}
        assert STATIC_ASSIGN_TITLE in groups["Análisis"]
        # orden: tras «Cobertura de TP…»
        analisis = groups["Análisis"]
        assert analisis.index(STATIC_ASSIGN_TITLE) \
            == analisis.index("Cobertura de TP…") + 1
    finally:
        plugin.unload()


def test_dialogo_valores_por_defecto(qgis_app):
    from qgis2matsim.static_assign_actions import create_static_assign_dialog

    dialog = create_static_assign_dialog(None)
    assert dialog.windowTitle() == "Asignación estática…"
    assert dialog.purposeValue() == "work"
    assert dialog.algorithmValue() == "all-or-nothing"
    assert dialog.iterationsSpinBox.value() == 20
    assert dialog.coresSpinBox.value() >= 1
    assert dialog.pythonEdit.text().strip() != ""
    # modo capa por defecto: combo habilitado, archivo no
    assert dialog.layersCombo.isEnabled()
    assert not dialog.fileWidget.isEnabled()
    dialog.fileRadio.setChecked(True)
    assert not dialog.layersCombo.isEnabled()
    assert dialog.fileWidget.isEnabled()


def test_dialogo_valida_antes_de_aceptar(qgis_app):
    """Entrada mala: `accept()` avisa y NO cierra el diálogo."""
    from unittest import mock

    import qgis2matsim.static_assign_actions as mod
    from qgis2matsim.static_assign_actions import create_static_assign_dialog

    dialog = create_static_assign_dialog(None)
    called = []
    with mock.patch.object(mod, "QMessageBox_cannot",
                           lambda dialog, msg: called.append(msg)):
        dialog.accept()
    assert called and "Elegí" in called[0]  # sin fuente ni OD: accionable
    assert dialog.result() == 0  # QDialog.Rejected por defecto: no cerró
