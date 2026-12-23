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


def test_clic_real_en_ok_no_recursa(qgis_app, tmp_path):
    """Regresión F4.4: la cadena real de señales
    ``QDialogButtonBox.accepted`` → ``accept()`` (valida) → ``super().accept()``
    NO es recursiva (el `accepted` que emite ``QDialog.done()`` es la señal del
    diálogo, no la del button box). Se prueba con el click nativo del botón
    Aceptar, input válido y capturando el aviso en la entrada inválida.
    """
    from qgis.core import QgsProject, QgsVectorLayer

    # red real: GPKG de sesión con mk_links (lógica pura de matsimkit)
    from matsimkit.session import Scenario

    FIXTURES = REPO / "tests" / "fixtures"
    gpkg = tmp_path / "sesion.gpkg"
    Scenario.load(str(FIXTURES / "scenario_min"), out_gpkg=str(gpkg),
                  crs="EPSG:2154")
    layer = QgsVectorLayer(f"{gpkg}|layername=mk_links", "mk_links", "ogr")
    assert layer.isValid() and layer.featureCount() > 0
    QgsProject.instance().addMapLayer(layer)
    od = tmp_path / "od.csv"
    od.write_text("zona_origen;zona_destino;proposito;viajes\n"
                  "1;3;trabajo;10\n", encoding="utf-8")

    dialog = _dialog_with(
        gpkg=str(gpkg), od=str(od), out=str(tmp_path / "cargas.csv"),
        pyexe=sys.executable)

    warnings = []
    from unittest import mock

    import qgis2matsim.static_assign_actions as mod

    with mock.patch.object(mod, "QMessageBox_cannot",
                           lambda dl, msg: warnings.append(msg)):
        ok = next(b for b in dialog.buttonBox.buttons()
                  if dialog.buttonBox.buttonRole(b)
                  == dialog.buttonBox.AcceptRole)
        ok.click()  # cadena REAL de señales: un bug de recursión explota acá
    assert dialog.result() == dialog.Accepted
    assert not warnings  # input válido: cerró sin aviso

    # entrada inválida por el mismo camino: aviso y NO cierra
    dialog2 = _dialog_with(gpkg=str(gpkg), od=str(od),
                           out=str(od), pyexe=sys.executable)  # out pisa od
    with mock.patch.object(mod, "QMessageBox_cannot",
                           lambda dl, msg: warnings.append(msg)):
        ok2 = next(b for b in dialog2.buttonBox.buttons()
                   if dialog2.buttonBox.buttonRole(b)
                   == dialog2.buttonBox.AcceptRole)
        ok2.click()
    assert any("pisar" in w for w in warnings)
    assert dialog2.result() != dialog2.Accepted


def _dialog_with(*, gpkg, od, out, pyexe):

    from qgis2matsim.static_assign_actions import create_static_assign_dialog

    dialog = create_static_assign_dialog(None)
    dialog.fileRadio.setChecked(True)
    dialog.fileWidget.setFilePath(gpkg)
    dialog.odWidget.setFilePath(od)
    dialog.outWidget.setFilePath(out)
    dialog.pythonEdit.setText(pyexe)
    return dialog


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
