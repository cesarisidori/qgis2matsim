"""UX de creación de nodos/links dibujando (0.9.1).

Defaults de campos, autoid consecutivo y guardia de commit con obligatorios
NULL (`layers.configure_session_editing` + helpers puros de `edit_logic`).
Requiere PyQGIS.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

qgis = pytest.importorskip("qgis")

REPO = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO / "plugin" / "qgis2matsim"

for _path in (REPO / "src", PLUGIN_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

_SPEC = importlib.util.spec_from_file_location(
    "qgis2matsim_edit_logic", PLUGIN_DIR / "edit_logic.py")
edit_logic = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(edit_logic)


def _links_layer(ids=()):
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY, QgsVectorLayer

    layer = QgsVectorLayer(
        "LineString?crs=EPSG:25832&field=id:string(20)&field=from_id:string(20)"
        "&field=to_id:string(20)&field=length:double&field=freespeed:double"
        "&field=capacity:double&field=permlanes:double&field=modes:string(30)",
        "MATSim links", "memory")
    assert layer.isValid()
    for link_id in ids:
        feature = QgsFeature(layer.fields())
        feature.setAttributes([link_id, "n1", "n2", 3000.0, 13.89, 600.0, 1.0,
                               "car"])
        feature.setGeometry(QgsGeometry.fromPolylineXY(
            [QgsPointXY(0, 0), QgsPointXY(100, 0)]))
        layer.dataProvider().addFeatures([feature])
    layer.updateExtents()
    return layer


# ------------------------------------------------------------- helpers puros


def test_next_numeric_id_consecutivo():
    assert edit_logic.next_numeric_id(["5", "l1", None]) == "6"
    assert edit_logic.next_numeric_id([]) == "1"
    assert edit_logic.next_numeric_id(["l1", "x"]) == "1"
    assert edit_logic.next_numeric_id(["10", "3"]) == "11"


def test_mandatory_nulls_por_tabla():
    assert edit_logic.mandatory_nulls(
        {"id": None, "from_id": "n1", "to_id": "n2"}) == ["id"]
    assert edit_logic.mandatory_nulls(
        {"id": "7", "from_id": None, "to_id": "n2"}) == ["from_id"]
    assert edit_logic.mandatory_nulls({"id": "7"}) == []
    assert edit_logic.mandatory_nulls(
        {"id": "", "from_id": "n1", "to_id": ""}) == ["id", "to_id"]


def test_format_commit_blockers_recorta_a_cinco():
    blockers = [{"fid": i, "fields": ["id"]} for i in range(8)]
    text = edit_logic.format_commit_blockers(blockers)
    assert "fid 0" in text and "…y 3 más" in text
    assert edit_logic.format_commit_blockers([]) == ""


# ------------------------------------------------ configuración de la capa


def test_configure_defaults_y_restricciones(qgis_app):
    from qgis.core import (QgsFieldConstraints, QgsVectorLayerUtils)

    from qgis2matsim import layers as layers_module

    layer = _links_layer()
    assert layers_module.configure_session_editing(layer) is True
    fields = layer.fields()
    for name, expected in (("modes", "'car'"), ("capacity", "3600"),
                           ("freespeed", "13.89"), ("permlanes", "1")):
        definition = fields.at(fields.indexOf(name)).defaultValueDefinition()
        assert definition.expression() == expected, name
    for name in ("id", "from_id", "to_id"):
        constraints = layer.fieldConstraints(fields.indexOf(name))
        assert constraints & QgsFieldConstraints.ConstraintNotNull, name
    # idempotente por sesión: segunda llamada no duplica
    assert layers_module.configure_session_editing(layer) is False
    # FUNCIONAL: el default de modes se evalúa (el literal va entre comillas;
    # sin ellas QGIS lo leía como campo y daba NULL).
    prototype = QgsVectorLayerUtils.createFeature(layer)
    assert prototype.attribute("modes") == "car", prototype.attributes()


def test_rearme_tras_reabrir_proyecto(qgis_app):
    """Al reiniciar la sesión (nuevo proyecto), configure vuelve a armar."""
    from qgis2matsim import layers as layers_module

    layer = _links_layer()
    assert layers_module.configure_session_editing(layer) is True
    assert layers_module.configure_session_editing(layer) is False
    # simulación de reinicio de QGIS: registros de sesión vacíos
    layers_module._SESSION_CONFIGURED.clear()
    layers_module._SESSION_SLOTS.clear()
    assert layers_module.configure_session_editing(layer) is True


def test_configure_solo_tablas_de_sesion(qgis_app):
    from qgis.core import QgsVectorLayer

    from qgis2matsim import layers as layers_module

    ajena = QgsVectorLayer("LineString?field=id:string", "otra", "memory")
    assert layers_module.configure_session_editing(ajena) is False


def test_autoid_completa_el_id_null(qgis_app):
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY

    from qgis2matsim import layers as layers_module

    layer = _links_layer(ids=("4", "l1"))
    layers_module.configure_session_editing(layer)
    layer.startEditing()
    feature = QgsFeature(layer.fields())
    feature.setAttributes([None, "n1", "n2", 3000.0, 13.89, 600.0, 1.0, "car"])
    feature.setGeometry(QgsGeometry.fromPolylineXY(
        [QgsPointXY(0, 0), QgsPointXY(100, 0)]))
    layer.addFeature(feature)  # dispara featureAdded → autoid
    stored = layer.getFeature(feature.id())
    assert stored["id"] == "5"  # el máximo numérico era 4
    layer.rollBack()


def test_autoid_respeta_el_id_del_usuario(qgis_app):
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY

    from qgis2matsim import layers as layers_module

    layer = _links_layer(ids=("4",))
    layers_module.configure_session_editing(layer)
    layer.startEditing()
    feature = QgsFeature(layer.fields())
    feature.setAttributes(["77", "n1", "n2", 3000.0, 13.89, 600.0, 1.0, "car"])
    feature.setGeometry(QgsGeometry.fromPolylineXY(
        [QgsPointXY(0, 0), QgsPointXY(100, 0)]))
    layer.addFeature(feature)
    assert feature["id"] == "77"  # el id no NULL no se pisa
    layer.rollBack()


def test_commit_guard_avisa_de_obligatorios_null(qgis_app, monkeypatch):
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY

    from qgis2matsim import layers as layers_module

    avisos = []

    class _Iface:
        def messageBar(self):
            class _Bar:
                def pushCritical(self, _title, text):
                    avisos.append(text)
            return _Bar()

    import types
    fake_utils = types.ModuleType("qgis.utils")
    fake_utils.iface = _Iface()
    monkeypatch.setitem(sys.modules, "qgis.utils", fake_utils)

    layer = _links_layer()
    layers_module.configure_session_editing(layer)
    layer.startEditing()
    feature = QgsFeature(layer.fields())
    feature.setAttributes([None, None, "n2", 3000.0, 13.89, 600.0, 1.0, "car"])
    feature.setGeometry(QgsGeometry.fromPolylineXY(
        [QgsPointXY(0, 0), QgsPointXY(100, 0)]))
    layer.addFeature(feature)
    feature.setAttribute("id", "9")  # simular que el usuario llenó el id a mano

    layer.beforeCommitChanges.emit(False)
    assert len(avisos) == 1
    assert "from_id" in avisos[0]
    assert "fid" in avisos[0]
    layer.rollBack()
