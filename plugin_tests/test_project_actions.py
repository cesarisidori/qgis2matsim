"""Acción «Nuevo Proyecto QGIS2MATSim…» (Hito 6.1).

La parte pura (contrato de `action_specs`/`ProjectRequest`) se prueba sin
QGIS. El diálogo y la carga real de capas requieren PyQGIS: en CI sin QGIS se
saltan con `importorskip`, y en una instalación de QGIS se ejecutan contra el
GeoPackage creado por `matsimkit.project_setup`.
"""

import os
import sqlite3
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
for _path in (REPO / "src", REPO / "plugin"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from matsimkit import project_setup
from matsimkit.project_setup import create_project  # noqa: E402
from qgis2matsim import project_actions  # noqa: E402


class _FakePlugin(project_actions.ProjectSetupActions):
    def __init__(self):
        class _Bar:
            def __init__(self):
                self.success = []
                self.warning = []
                self.critical = []

            def pushSuccess(self, _tag, message):
                self.success.append(message)

            def pushWarning(self, _tag, message):
                self.warning.append(message)

            def pushCritical(self, _tag, message):
                self.critical.append(message)

            def pushInfo(self, _tag, message):
                self.warning.append(message)

        class _Iface:
            def __init__(self):
                self.bar = _Bar()

            def mainWindow(self):
                return None

            def messageBar(self):
                return self.bar

            def mapCanvas(self):
                return None

            def activeLayer(self):
                return None

        self.iface = _Iface()


# ------------------------------------------------------------------- parte pura

def test_constantes_de_integracion():
    assert project_actions.NEW_PROJECT_ACTION == "qgis2matsimNewProject"
    assert project_actions.NEW_PROJECT_TITLE == "Nuevo Proyecto QGIS2MATSim…"
    assert project_actions.DIALOG_ATTRS == ("new_project_dialog",)


def test_action_specs_expone_slot_bound_y_va_primera_en_datos():
    plugin = _FakePlugin()
    specs = project_actions.action_specs(plugin)
    by_name = {spec["object_name"]: spec for spec in specs}

    assert set(by_name) == {project_actions.NEW_PROJECT_ACTION,
                            project_actions.DEMO_ACTION,
                            project_actions.OPEN_PROJECT_ACTION}
    spec = by_name[project_actions.NEW_PROJECT_ACTION]
    assert spec["title"] == "Nuevo Proyecto QGIS2MATSim…"
    assert spec["checkable"] is False
    assert spec["slot"] == plugin._new_project
    assert spec["slot"].__self__ is plugin
    assert by_name[project_actions.DEMO_ACTION]["slot"] == plugin._load_demo_scenario
    open_spec = by_name[project_actions.OPEN_PROJECT_ACTION]
    assert open_spec["title"] == "Abrir proyecto…"
    assert open_spec["slot"] == plugin._open_project
    assert open_spec["checkable"] is False


def test_project_request_es_inmutable_y_tiene_defaults():
    request = project_actions.ProjectRequest(
        name="demo", dest_dir=str(REPO), crs="EPSG:2154")
    assert request.crs_wkt is None and request.overwrite is False
    with pytest.raises(Exception):
        request.name = "otro"


# --------------------------------------------------------------- con PyQGIS

def _qgis():
    pytest.importorskip("qgis", reason="requiere QGIS/PyQGIS instalado")
    pytest.importorskip("qgis.core", reason="requiere QGIS/PyQGIS instalado")


def _clear_project_layers():
    from qgis.core import QgsProject

    QgsProject.instance().removeAllMapLayers()


def test_dialogo_parte_del_crs_del_proyecto_y_pide_los_tres_campos(
        qgis_app, tmp_path):
    _qgis()
    from qgis.core import QgsCoordinateReferenceSystem, QgsProject
    from qgis.PyQt.QtWidgets import QLineEdit

    QgsProject.instance().setCrs(QgsCoordinateReferenceSystem("EPSG:2154"))
    dialog = project_actions.create_new_project_dialog(
        None, parent=None, dest_dir=str(tmp_path), crs=None)
    try:
        assert dialog.nameEdit.text() == project_actions.DEFAULT_PROJECT_NAME
        assert dialog.destEdit.text() == str(tmp_path)
        assert dialog.crsWidget.crs().authid() == "EPSG:2154"
        assert dialog.findChild(QLineEdit, "projectNameEdit") is dialog.nameEdit

        dialog.nameEdit.setText("  Demo nuevo  ")
        request = dialog.request()
        assert request.name == "Demo nuevo"
        assert request.dest_dir == str(tmp_path)
        assert request.crs == "EPSG:2154"
        assert request.crs_wkt and "PROJ" in request.crs_wkt.upper()
        assert request.overwrite is False
    finally:
        dialog.deleteLater()


def test_load_project_layers_carga_nodes_y_links(qgis_app, tmp_path):
    _qgis()
    from qgis.core import QgsProject, QgsVectorLayer

    paths = create_project(tmp_path, "capas", "EPSG:2154", crs_wkt=None)
    _clear_project_layers()
    try:
        loaded, missing = project_actions.load_project_layers(paths)
        assert loaded == ["mk_nodes", "mk_links"]
        assert missing == []
        layers = QgsProject.instance().mapLayers().values()
        by_name = {layer.name(): layer for layer in layers
                   if isinstance(layer, QgsVectorLayer)}
        assert set(by_name) == {"MATSim nodes", "MATSim links"}
        for layer in by_name.values():
            assert layer.isValid()
            assert os.path.basename(paths.gpkg_path) in layer.source()
            assert "layername=" in layer.source()
    finally:
        _clear_project_layers()


def test_slot_crea_el_proyecto_y_lo_carga(qgis_app, tmp_path, monkeypatch):
    _qgis()
    from qgis.core import (QgsCoordinateReferenceSystem, QgsProject,
                           QgsVectorLayer)
    from qgis.PyQt.QtWidgets import QDialog

    wkt = QgsCoordinateReferenceSystem("EPSG:2154").toWkt()
    request = project_actions.ProjectRequest(
        name="Nuevo", dest_dir=str(tmp_path), crs="EPSG:2154",
        crs_wkt=wkt, overwrite=False)

    class _Dialog:
        def exec(self):
            return QDialog.DialogCode.Accepted

        def request(self):
            return request

    monkeypatch.setattr(project_actions, "create_new_project_dialog",
                        lambda *args, **kwargs: _Dialog())
    _clear_project_layers()
    plugin = _FakePlugin()
    try:
        plugin._new_project()
        paths = tmp_path / "Nuevo"
        assert (paths / "Nuevo.gpkg").is_file()
        assert (paths / "config.xml").is_file()
        assert (paths / "network.xml").is_file()
        assert (paths / "plans.xml").is_file()
        assert plugin.new_project_dialog is not None

        layers = [layer for layer in QgsProject.instance().mapLayers().values()
                  if isinstance(layer, QgsVectorLayer)]
        assert {layer.name() for layer in layers} == {
            "MATSim nodes", "MATSim links"}
        assert len(plugin.iface.bar.success) == 1
        assert "Nuevo" in plugin.iface.bar.success[0]
        assert not plugin.iface.bar.critical
    finally:
        _clear_project_layers()


def test_slot_cancelado_no_crea_nada(qgis_app, tmp_path, monkeypatch):
    _qgis()
    from qgis.PyQt.QtWidgets import QDialog

    class _Dialog:
        def exec(self):
            return QDialog.DialogCode.Rejected

        def request(self):
            raise AssertionError("no debe pedirse la petición al cancelar")

    monkeypatch.setattr(project_actions, "create_new_project_dialog",
                        lambda *args, **kwargs: _Dialog())
    plugin = _FakePlugin()
    plugin._new_project()
    assert os.listdir(tmp_path) == []


def test_slot_confirma_sobrescritura_si_aparece_una_carrera(
        qgis_app, tmp_path, monkeypatch):
    """El diálogo ya confirmó, pero otro proceso creó la carpeta después."""
    _qgis()
    from qgis.core import QgsCoordinateReferenceSystem
    from qgis.PyQt.QtWidgets import QDialog

    wkt = QgsCoordinateReferenceSystem("EPSG:2154").toWkt()
    request = project_actions.ProjectRequest(
        name="Carrera", dest_dir=str(tmp_path), crs="EPSG:2154",
        crs_wkt=wkt, overwrite=False)
    create_project(tmp_path, "Carrera", "EPSG:2154", crs_wkt=wkt)

    class _Dialog:
        def exec(self):
            return QDialog.DialogCode.Accepted

        def request(self):
            return request

    monkeypatch.setattr(project_actions, "create_new_project_dialog",
                        lambda *args, **kwargs: _Dialog())
    monkeypatch.setattr(project_actions.ProjectSetupActions,
                        "_confirm_project_overwrite",
                        lambda self, parent, message: True)
    _clear_project_layers()
    plugin = _FakePlugin()
    try:
        plugin._new_project()
        assert not plugin.iface.bar.critical
        assert len(plugin.iface.bar.success) == 1
    finally:
        _clear_project_layers()


def test_slot_overwrite_libera_las_capas_del_gpkg_antes_de_crear(
        qgis_app, tmp_path, monkeypatch):
    """Windows: el GPKG cargado bloquea os.replace si no se quitan sus capas."""
    _qgis()
    from qgis.core import QgsCoordinateReferenceSystem, QgsProject
    from qgis.PyQt.QtWidgets import QDialog

    wkt = QgsCoordinateReferenceSystem("EPSG:2154").toWkt()
    paths = create_project(tmp_path, "Reemplazo", "EPSG:2154", crs_wkt=wkt)
    _clear_project_layers()
    loaded, missing = project_actions.load_project_layers(paths)
    assert loaded == ["mk_nodes", "mk_links"] and missing == []

    request = project_actions.ProjectRequest(
        name="Reemplazo", dest_dir=str(tmp_path), crs="EPSG:2154",
        crs_wkt=wkt, overwrite=True)

    class _Dialog:
        def exec(self):
            return QDialog.DialogCode.Accepted

        def request(self):
            return request

    monkeypatch.setattr(project_actions, "create_new_project_dialog",
                        lambda *args, **kwargs: _Dialog())
    real_create = project_setup.create_project
    sources_at_create = []

    def guarded_create(*args, **kwargs):
        sources_at_create.append([
            layer.source()
            for layer in QgsProject.instance().mapLayers().values()])
        return real_create(*args, **kwargs)

    monkeypatch.setattr(project_setup, "create_project", guarded_create)
    plugin = _FakePlugin()
    try:
        plugin._new_project()
        assert not plugin.iface.bar.critical
        assert len(plugin.iface.bar.success) == 1
        assert sources_at_create
        assert sources_at_create[0] == []  # el GPKG quedó sin capas abiertas
        # Las capas se recargan sobre el GeoPackage recién creado.
        names = {layer.name()
                 for layer in QgsProject.instance().mapLayers().values()}
        assert names == {"MATSim nodes", "MATSim links"}
    finally:
        _clear_project_layers()


def test_load_project_layers_no_deja_la_conexion_sqlite_abierta(
        qgis_app, tmp_path):
    """Regresión (WinError 32 al reemplazar el GPKG): la conexión temporal
    de la migración `ensure_columns` debe cerrarse al salir. En Python 3.12
    `Connection.execute` crea un cursor que forma un ciclo con la conexión,
    así que sin `close()` el archivo queda retenido hasta que pase el GC."""
    _qgis()
    import gc
    import sqlite3 as _sqlite3

    paths = create_project(str(tmp_path), "Migracion", "EPSG:2154")
    _clear_project_layers()
    gc.disable()
    try:
        gc.collect()
        loaded, missing = project_actions.load_project_layers(paths)
        assert loaded == ["mk_nodes", "mk_links"] and missing == []
        removed = project_actions.release_project_gpkg(paths)
        assert removed == 2
        # Sin GC en vuelo: la conexión de la migración solo dejó de
        # retener el GPKG si se cerró (refcounting), no si se esperó al GC.
        os.replace(paths.gpkg_path, paths.gpkg_path + ".probe")
        os.replace(paths.gpkg_path + ".probe", paths.gpkg_path)
        assert not [o for o in gc.get_objects()
                    if isinstance(o, _sqlite3.Connection)]
    finally:
        gc.enable()
        _clear_project_layers()


def test_dialogo_pide_confirmacion_antes_de_crear_con_crs_geografico(
        qgis_app, tmp_path, monkeypatch):
    _qgis()
    from qgis.core import QgsCoordinateReferenceSystem
    from qgis.PyQt.QtWidgets import QMessageBox

    dialog = project_actions.create_new_project_dialog(
        None, parent=None, dest_dir=str(tmp_path),
        crs=QgsCoordinateReferenceSystem("EPSG:4326"))
    try:
        dialog.nameEdit.setText("Geo")
        warnings = []

        def refuse(_parent, title, text, *_args, **_kwargs):
            warnings.append((title, text))
            return QMessageBox.StandardButton.No

        monkeypatch.setattr(QMessageBox, "warning", staticmethod(refuse))
        dialog.accept()
        assert warnings and "geográfico" in warnings[0][1]
        assert dialog._request is None  # no insistió: no se crea nada

        monkeypatch.setattr(
            QMessageBox, "warning",
            staticmethod(lambda *args, **kwargs:
                         QMessageBox.StandardButton.Yes))
        dialog.accept()
        request = dialog.request()
        assert request.name == "Geo"
        assert request.crs == "EPSG:4326"
    finally:
        dialog.deleteLater()
