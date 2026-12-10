"""Acción «Calcular Isócrona…»: diálogo, capas generadas y mensajes.

Los tests usan capas de memoria «MATSim nodes»/«MATSim links» (los títulos
que `session_layers._layer_table` reconoce como mk_nodes/mk_links) y el
núcleo REAL `matsimkit.isochrones` (el import diferido de la acción lo
resuelve vía `matsimkit.graph`).
"""

import sys
from pathlib import Path

import pytest

qgis = pytest.importorskip("qgis")

REPO = Path(__file__).resolve().parents[1]
for _path in (REPO / "src", REPO / "plugin" / "qgis2matsim"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from qgis2matsim import isochrones_actions  # noqa: E402


# ------------------------------------------------------------------ utilidades

class _Bar:
    def __init__(self):
        self.info = []
        self.warning = []
        self.critical = []

    def pushInfo(self, _tag, message):
        self.info.append(message)

    def pushWarning(self, _tag, message):
        self.warning.append(message)

    def pushCritical(self, _tag, message):
        self.critical.append(message)


class _FakeIface:
    def __init__(self):
        self.bar = _Bar()

    def mainWindow(self):
        return None

    def messageBar(self):
        return self.bar


def _fake_plugin():
    plugin = isochrones_actions.IsochroneActions.__new__(
        isochrones_actions.IsochroneActions)
    plugin.iface = _FakeIface()
    return plugin


def _add_nodes_layer(project, nodes):
    from qgis.core import (QgsFeature, QgsGeometry, QgsPointXY,
                           QgsVectorLayer)

    layer = QgsVectorLayer(
        "Point?field=id:string&field=x:double&field=y:double",
        "MATSim nodes", "memory")
    features = []
    for node_id, (x, y) in nodes.items():
        feature = QgsFeature(layer.fields())
        feature.setAttributes([node_id, x, y])
        feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(x, y)))
        features.append(feature)
    layer.dataProvider().addFeatures(features)
    layer.updateExtents()
    project.addMapLayer(layer)
    return layer


def _add_links_layer(project, links):
    from qgis.core import QgsFeature, QgsVectorLayer

    layer = QgsVectorLayer(
        "LineString?field=id:string&field=from_id:string"
        "&field=to_id:string&field=length:double&field=freespeed:double",
        "MATSim links", "memory")
    features = []
    for link_id, src, dst, length, freespeed in links:
        feature = QgsFeature(layer.fields())
        feature.setAttributes([link_id, src, dst, length, freespeed])
        features.append(feature)
    layer.dataProvider().addFeatures(features)
    layer.updateExtents()
    project.addMapLayer(layer)
    return layer


NODES = {
    "a": (0.0, 0.0),
    "b": (100.0, 0.0),
    "c": (0.0, 100.0),
    "d": (200.0, 0.0),
}
LINKS = [
    ("l1", "a", "b", 100.0, 10.0),   # a→b: 10 s
    ("l2", "b", "c", 100.0, 10.0),   # b→c: 10 s
    ("l3", "c", "d", 100.0, 10.0),   # c→d: 10 s
]


@pytest.fixture
def project_layers(qgis_app):
    from qgis.core import QgsProject

    project = QgsProject.instance()
    _add_nodes_layer(project, NODES)
    _add_links_layer(project, LINKS)
    yield project
    for name in ("MATSim nodes", "MATSim links"):
        for layer in project.mapLayersByName(name):
            project.removeMapLayer(layer.id())
    for layer in list(project.mapLayers().values()):
        if layer.name().startswith("Isócrona ("):
            project.removeMapLayer(layer.id())


def _fake_dialog(source, minutes, mode, calls):
    class _Dialog:
        def exec(self):
            calls.append((source, minutes, mode))
            return 1  # Accepted

        def values(self):
            return (source, minutes, mode)

    return _Dialog()


# --------------------------------------------------------------------- tests

def test_la_accion_isocrona_pertenece_al_menu_analisis():
    pytest.importorskip("qgis.core", reason="requiere PyQGIS")
    from qgis2matsim import mainPlugin

    assert isochrones_actions.ISOCHRONE_ACTION == "qgis2matsimIsochrone"
    analisis = dict(mainPlugin.MENU_GROUPS)["Análisis"]
    assert isochrones_actions.ISOCHRONE_ACTION in analisis


def test_diálogo_defaults_y_validación(qgis_app):
    dialog = isochrones_actions.create_isochrone_dialog(None, ["a", "b"])
    try:
        assert dialog.sourceCombo.count() == 2
        assert dialog.sourceCombo.currentText() == "a"
        assert dialog.minutesSpin.value() == 15
        assert dialog.minutesSpin.minimum() == 5
        assert dialog.minutesSpin.maximum() == 120
        assert dialog.modeCombo.currentText() == "car"
        assert dialog.modeCombo.count() == 3
    finally:
        dialog.deleteLater()


def test_validate_fields_rechaza_entrada_vacía_y_fuera_de_rango():
    assert isochrones_actions.validate_fields("a", 15, "car") == ""
    assert "origen" in isochrones_actions.validate_fields("", 15, "car")
    assert "120" in isochrones_actions.validate_fields("a", 121, "car")
    assert "5" in isochrones_actions.validate_fields("a", 4, "car")
    assert isochrones_actions.validate_fields("a", 15, "fly")


def test_diálogo_no_acepta_con_origen_vacío(qgis_app):
    dialog = isochrones_actions.create_isochrone_dialog(None, ["a", "b"])
    try:
        dialog.sourceCombo.setCurrentText("")
        dialog._accept()
        assert dialog.result() != 1  # no se cerró como Accepted
        assert "origen" in dialog.errorLabel.text()
    finally:
        dialog.deleteLater()


def test_cálculo_genera_capas_de_puntos_y_polígono(qgis_app, project_layers,
                                                   monkeypatch):
    calls = []
    monkeypatch.setattr(isochrones_actions, "create_isochrone_dialog",
                        lambda iface, ids: _fake_dialog("a", 15, "car",
                                                        calls))
    plugin = _fake_plugin()
    plugin._open_isochrone()

    assert calls == [("a", 15, "car")]
    assert not plugin.iface.bar.critical
    from qgis.core import QgsProject

    project = QgsProject.instance()
    points = [l for l in project.mapLayersByName(
        "Isócrona (a, 15 min, car): nodos")]
    polygons = project.mapLayersByName("Isócrona (a, 15 min, car)")
    assert len(points) == 1 and len(polygons) == 1
    rows = [(f["id"], f["tiempo_s"]) for f in points[0].getFeatures()]
    assert dict(rows) == {"a": 0.0, "b": 10.0, "c": 20.0, "d": 30.0}
    assert points[0].fields().names()[:2] == ["id", "tiempo_s"]
    hull = next(iter(polygons[0].getFeatures()))
    assert hull.geometry() and not hull.geometry().isEmpty()
    assert hull["nodo"] == "a" and hull["minutos"] == 15 \
        and hull["modo"] == "car"


def test_cálculo_con_menos_de_3_puntos_solo_capa_de_puntos(qgis_app,
                                                          project_layers,
                                                          monkeypatch):
    calls = []
    monkeypatch.setattr(isochrones_actions, "create_isochrone_dialog",
                        lambda iface, ids: _fake_dialog("d", 5, "walk",
                                                        calls))
    # Red a medida: walk (1.1 m/s) no alcanza c desde d en 5 min (909 s).
    from qgis.core import QgsProject

    project = QgsProject.instance()
    for layer in project.mapLayersByName("MATSim links"):
        project.removeMapLayer(layer.id())
    _add_links_layer(project, [
        ("l1", "a", "b", 100.0, 10.0),
        ("l2", "b", "c", 100.0, 10.0),
        ("l3", "c", "d", 1000.0, 10.0),
    ])
    plugin = _fake_plugin()
    plugin._open_isochrone()

    points = project.mapLayersByName("Isócrona (d, 5 min, walk): nodos")
    polygons = project.mapLayersByName("Isócrona (d, 5 min, walk)")
    assert len(points) == 1 and not polygons
    assert plugin.iface.bar.warning
    assert "polígono" in plugin.iface.bar.warning[0]


def test_origen_inexistente_mensaje_crítico_sin_capas(qgis_app,
                                                      project_layers,
                                                      monkeypatch):
    calls = []
    monkeypatch.setattr(isochrones_actions, "create_isochrone_dialog",
                        lambda iface, ids: _fake_dialog("zz", 15, "car",
                                                        calls))
    plugin = _fake_plugin()
    plugin._open_isochrone()

    assert calls == [("zz", 15, "car")]
    assert plugin.iface.bar.critical
    assert "zz" in plugin.iface.bar.critical[0]
    from qgis.core import QgsProject

    assert not [l.name() for l in QgsProject.instance().mapLayers().values()
                if l.name().startswith("Isócrona (")]


def test_sin_capas_de_sesión_mensaje_crítico_sin_crash(qgis_app, monkeypatch):
    from qgis.core import QgsProject

    project = QgsProject.instance()
    for layer in list(project.mapLayers().values()):
        if getattr(layer, "name", lambda: "")() in ("MATSim nodes",
                                                    "MATSim links"):
            project.removeMapLayer(layer.id())
    plugin = _fake_plugin()
    plugin._open_isochrone()
    assert plugin.iface.bar.critical
    assert "MATSim" in plugin.iface.bar.critical[0]


def test_link_con_from_id_null_se_descarta_sin_crash(qgis_app, project_layers,
                                                     monkeypatch):
    # Un link sin from_id (NULL) no entra al grafo: no rompe el cálculo ni
    # cuenta en el mensaje informativo (siguen siendo 4 nodos alcanzables).
    from qgis.core import QgsFeature, QgsProject

    project = QgsProject.instance()
    layer = project.mapLayersByName("MATSim links")[0]
    feature = QgsFeature(layer.fields())
    feature.setAttributes(["lx", None, "d", 100.0, 10.0])
    layer.dataProvider().addFeature(feature)

    calls = []
    monkeypatch.setattr(isochrones_actions, "create_isochrone_dialog",
                        lambda iface, ids: _fake_dialog("a", 15, "car",
                                                        calls))
    plugin = _fake_plugin()
    plugin._open_isochrone()

    assert not plugin.iface.bar.critical
    assert len(plugin.iface.bar.info) == 1
    assert "4 nodos alcanzables" in plugin.iface.bar.info[0]


def test_collect_links_acepta_campos_alternativos(qgis_app):
    from qgis.core import QgsFeature, QgsVectorLayer

    layer = QgsVectorLayer(
        "LineString?field=link_id:string&field=from:string&field=to:string"
        "&field=length:double&field=freespeed:double",
        "MATSim links alt", "memory")
    feature = QgsFeature(layer.fields())
    feature.setAttributes(["k1", "a", "b", 100.0, 10.0])
    layer.dataProvider().addFeature(feature)
    layer.updateExtents()

    links = isochrones_actions._collect_links(layer)
    assert links == [("k1", "a", "b", 100.0, 10.0)]


# ------------------------------------------ reconocimiento por fuente/campos

def _write_gpkg_network(gpkg_path, nodes, links):
    """Escribe mk_nodes/mk_links en un GPKG nuevo y devuelve su ruta."""
    from qgis.core import (QgsFeature, QgsGeometry, QgsPointXY,
                           QgsVectorFileWriter, QgsVectorLayer)

    nodes_layer = QgsVectorLayer(
        "Point?field=id:string&field=x:double&field=y:double",
        "nodes", "memory")
    features = []
    for node_id, (x, y) in nodes.items():
        feature = QgsFeature(nodes_layer.fields())
        feature.setAttributes([node_id, x, y])
        feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(x, y)))
        features.append(feature)
    nodes_layer.dataProvider().addFeatures(features)

    options = QgsVectorFileWriter.SaveVectorOptions()
    options.driverName = "GPKG"
    options.layerName = "mk_nodes"
    QgsVectorFileWriter.writeAsVectorFormatV3(
        nodes_layer, gpkg_path,
        nodes_layer.transformContext(), options)

    links_layer = QgsVectorLayer(
        "LineString?field=id:string&field=from_id:string&field=to_id:string"
        "&field=length:double&field=freespeed:double", "links", "memory")
    features = []
    for link_id, src, dst, length, freespeed in links:
        feature = QgsFeature(links_layer.fields())
        feature.setAttributes([link_id, src, dst, length, freespeed])
        p1 = QgsPointXY(*nodes[src])
        p2 = QgsPointXY(*nodes[dst])
        feature.setGeometry(QgsGeometry.fromPolylineXY([p1, p2]))
        features.append(feature)
    links_layer.dataProvider().addFeatures(features)

    options = QgsVectorFileWriter.SaveVectorOptions()
    options.driverName = "GPKG"
    options.layerName = "mk_links"
    options.actionOnExistingFile = \
        QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer
    QgsVectorFileWriter.writeAsVectorFormatV3(
        links_layer, gpkg_path,
        links_layer.transformContext(), options)
    return gpkg_path


def test_session_layers_encuentra_capas_por_fuente_con_nombres_alterados(
        qgis_app, tmp_path):
    from qgis.core import QgsProject, QgsVectorLayer

    gpkg = _write_gpkg_network(str(tmp_path / "sesion.gpkg"), NODES, LINKS)
    project = QgsProject.instance()
    try:
        nodes_layer = QgsVectorLayer(gpkg + "|layername=mk_nodes",
                                     "Resultados", "ogr")
        links_layer = QgsVectorLayer(gpkg + "|layername=mk_links",
                                     "Output Network", "ogr")
        assert nodes_layer.isValid() and links_layer.isValid()
        project.addMapLayer(nodes_layer)
        project.addMapLayer(links_layer)

        found_nodes, found_links = isochrones_actions._session_layers()
        assert found_nodes is nodes_layer
        assert found_links is links_layer
    finally:
        for layer in list(project.mapLayers().values()):
            if layer.source().startswith(gpkg):
                project.removeMapLayer(layer.id())


def test_session_layers_encuentra_capas_memory_por_campos(qgis_app):
    # Sin nombres especiales («MATSim nodes»/«MATSim links») ni fuente
    # mk_*: se reconocen por los campos id/x/y e id/from_id/to_id.
    from qgis.core import (QgsFeature, QgsPointXY, QgsProject, QgsGeometry,
                           QgsVectorLayer)

    project = QgsProject.instance()
    nodes_layer = QgsVectorLayer(
        "Point?field=id:string&field=x:double&field=y:double",
        "Resultados", "memory")
    feature = QgsFeature(nodes_layer.fields())
    feature.setAttributes(["a", 0.0, 0.0])
    feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(0.0, 0.0)))
    nodes_layer.dataProvider().addFeature(feature)
    links_layer = QgsVectorLayer(
        "LineString?field=id:string&field=from_id:string&field=to_id:string"
        "&field=length:double&field=freespeed:double",
        "Output Network", "memory")
    feature = QgsFeature(links_layer.fields())
    feature.setAttributes(["l1", "a", "b", 100.0, 10.0])
    links_layer.dataProvider().addFeature(feature)
    project.addMapLayer(nodes_layer)
    project.addMapLayer(links_layer)
    try:
        found_nodes, found_links = isochrones_actions._session_layers()
        assert found_nodes is nodes_layer
        assert found_links is links_layer
    finally:
        project.removeMapLayer(nodes_layer.id())
        project.removeMapLayer(links_layer.id())


def test_session_layers_prefiere_fuente_sobre_campos(qgis_app, tmp_path):
    # Orden de preferencia: fuente mk_* > campos (el caso antiguo con
    # capas «MATSim nodes/links» de memoria sigue resolviéndose).
    from qgis.core import QgsProject, QgsVectorLayer

    gpkg = _write_gpkg_network(str(tmp_path / "sesion.gpkg"), NODES, LINKS)
    project = QgsProject.instance()
    ogr_nodes = QgsVectorLayer(gpkg + "|layername=mk_nodes",
                               "Resultados", "ogr")
    ogr_links = QgsVectorLayer(gpkg + "|layername=mk_links",
                               "Output Network", "ogr")
    mem_nodes = _add_nodes_layer(project, NODES)
    mem_links = _add_links_layer(project, LINKS)
    try:
        project.addMapLayer(ogr_nodes)
        project.addMapLayer(ogr_links)
        assert ogr_nodes.isValid() and ogr_links.isValid()

        found_nodes, found_links = isochrones_actions._session_layers()
        assert found_nodes is ogr_nodes
        assert found_links is ogr_links
    finally:
        for layer in list(project.mapLayers().values()):
            if layer.source().startswith(gpkg) \
                    or layer in (mem_nodes, mem_links):
                project.removeMapLayer(layer.id())


def _add_links_layer_with_geometry(project, links, nodes):
    """Capa memory de links CON geometría de línea (extremos reales)."""
    from qgis.core import (QgsFeature, QgsGeometry, QgsPointXY,
                           QgsVectorLayer)

    layer = QgsVectorLayer(
        "LineString?field=id:string&field=from_id:string"
        "&field=to_id:string&field=length:double&field=freespeed:double",
        "Output Network", "memory")
    features = []
    for link_id, src, dst, length, freespeed in links:
        feature = QgsFeature(layer.fields())
        feature.setAttributes([link_id, src, dst, length, freespeed])
        p1 = QgsPointXY(*nodes[src])
        p2 = QgsPointXY(*nodes[dst])
        feature.setGeometry(QgsGeometry.fromPolylineXY([p1, p2]))
        features.append(feature)
    layer.dataProvider().addFeatures(features)
    layer.updateExtents()
    project.addMapLayer(layer)
    return layer


def test_isocrona_con_solo_capa_de_links_con_geometria(qgis_app,
                                                      monkeypatch):
    # Solo la capa de links («Output Network», memory, con polilíneas
    # reales): los nodos se derivan de los EXTREMOS de los links.
    from qgis.core import QgsProject

    project = QgsProject.instance()
    links_layer = _add_links_layer_with_geometry(project, LINKS, NODES)
    try:
        found_nodes, found_links = isochrones_actions._session_layers()
        assert found_nodes is None
        assert found_links is links_layer

        calls = []
        monkeypatch.setattr(
            isochrones_actions, "create_isochrone_dialog",
            lambda iface, ids: _fake_dialog("a", 15, "car", calls))
        plugin = _fake_plugin()
        plugin._open_isochrone()

        assert calls == [("a", 15, "car")]
        assert not plugin.iface.bar.critical
        assert "4 nodos alcanzables" in plugin.iface.bar.info[0]
        points = project.mapLayersByName(
            "Isócrona (a, 15 min, car): nodos")
        assert len(points) == 1
        coords = {f["id"]: (f.geometry().asPoint().x(),
                            f.geometry().asPoint().y())
                  for f in points[0].getFeatures()}
        # Coordenadas de los EXTREMOS de los links (primer seen gana).
        assert coords == {"a": (0.0, 0.0), "b": (100.0, 0.0),
                          "c": (0.0, 100.0), "d": (200.0, 0.0)}
    finally:
        project.removeMapLayer(links_layer.id())
        for layer in list(project.mapLayers().values()):
            if layer.name().startswith("Isócrona ("):
                project.removeMapLayer(layer.id())


def test_sin_capas_de_sesion_mensaje_explica_como_cargar(qgis_app,
                                                        monkeypatch):
    from qgis.core import QgsProject

    project = QgsProject.instance()
    for layer in list(project.mapLayers().values()):
        name = getattr(layer, "name", lambda: "")()
        if name in ("MATSim nodes", "MATSim links"):
            project.removeMapLayer(layer.id())
    plugin = _fake_plugin()
    plugin._open_isochrone()
    assert plugin.iface.bar.critical
    assert "GeoPackage de la sesión" in plugin.iface.bar.critical[0]
    assert "mk_nodes/mk_links" in plugin.iface.bar.critical[0]
    assert plugin.iface.bar.critical[0] \
        == isochrones_actions.NO_SESSION_NETWORK_MESSAGE
