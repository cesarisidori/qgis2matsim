"""F5.3: «MATSim stops» editable con snapping a links (`linkRefId`).

Crea capas de memoria con los títulos de sesión, dibuja un stop junto a un
link y verifica el autollenado id/x/y/attrs_json que hace `session_layers`.
"""

import json
import sys
from pathlib import Path

import pytest

qgis = pytest.importorskip("qgis")

REPO = Path(__file__).resolve().parents[1]
for _path in (REPO / "src", REPO / "plugin" / "qgis2matsim"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))


def _links_layer():
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY, QgsVectorLayer

    layer = QgsVectorLayer(
        "LineString?crs=EPSG:25830&field=id:string(20)&field=from_id:string(20)"
        "&field=to_id:string(20)&field=length:double&field=freespeed:double"
        "&field=capacity:double&field=permlanes:double&field=modes:string(20)",
        "MATSim links", "memory")
    feature = QgsFeature(layer.fields())
    feature.setAttributes(["l1", "a", "b", 100.0, 10.0, 3600.0, 1.0, "car"])
    feature.setGeometry(QgsGeometry.fromPolylineXY(
        [QgsPointXY(0, 0), QgsPointXY(100, 0)]))
    layer.dataProvider().addFeatures([feature])
    layer.updateExtents()
    return layer


def _stops_layer():
    from qgis.core import QgsVectorLayer

    return QgsVectorLayer(
        "Point?crs=EPSG:25830&field=id:string(20)&field=x:double"
        "&field=y:double&field=name:string(50)&field=attrs_json:string",
        "MATSim stops", "memory")


def test_configure_session_editing_reconoce_mk_stops(qgis_app):
    from qgis.core import QgsProject

    from qgis2matsim.session_layers import configure_session_editing

    stops = _stops_layer()
    QgsProject.instance().addMapLayer(stops)
    try:
        assert configure_session_editing(stops) is True
        # Idempotente en la misma sesión.
        assert configure_session_editing(stops) is False
    finally:
        QgsProject.instance().removeMapLayer(stops.id())


def test_stop_nuevo_rellena_xy_y_linkrefid_del_link_mas_cercano(qgis_app):
    from qgis.core import (QgsFeature, QgsGeometry, QgsPointXY, QgsProject)

    from qgis2matsim import session_layers

    links = _links_layer()
    stops = _stops_layer()
    project = QgsProject.instance()
    project.addMapLayer(links)
    project.addMapLayer(stops)
    try:
        assert session_layers.configure_session_editing(stops) is True
        stops.startEditing()
        feature = QgsFeature(stops.fields())
        feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(50, 2)))
        stops.addFeature(feature)
        fid = feature.id()
        stored = stops.getFeature(fid)

        assert stored["id"] == "1"
        assert stored["x"] == pytest.approx(50.0)
        assert stored["y"] == pytest.approx(2.0)
        attrs = json.loads(stored["attrs_json"])
        assert attrs["linkRefId"] == "l1"
        stops.rollBack()
    finally:
        project.removeMapLayer(stops.id())
        project.removeMapLayer(links.id())
