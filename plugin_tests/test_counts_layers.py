"""Capas QGIS de calibración (F4) con PyQGIS real.

Sin QGIS los tests se saltan (`importorskip`), igual que `test_ui_forms.py`.
Cubren la resolución de la capa de red, el punto medio interpolado, la capa de
puntos «Conteos», la tabla sin geometría, el join por ``link_id`` verificado
con `QgsExpression` y el renderer por reglas con su regla ELSE gris. La
`QgsApplication` headless es la fixture `qgis_app` de `conftest.py`.
"""

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = REPO / "plugin"

for _path in (REPO / "src", PLUGIN_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))


class _Iface:
    """`iface` mínimo: solo la capa activa."""

    def __init__(self, layer=None):
        self.layer = layer

    def activeLayer(self):
        return self.layer


def _line_layer(name="MATSim links"):
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY, QgsVectorLayer

    layer = QgsVectorLayer(
        "LineString?crs=EPSG:25830&field=id:string(20)"
        "&field=capacity:double&field=freespeed:double", name, "memory")
    assert layer.isValid()
    features = []
    for link_id, start, end in (
        ("l1", (0.0, 0.0), (100.0, 0.0)),
        ("l2", (100.0, 0.0), (100.0, 100.0)),
    ):
        feature = QgsFeature(layer.fields())
        feature.setAttributes([link_id, 3600.0, 13.9])
        feature.setGeometry(QgsGeometry.fromPolylineXY(
            [QgsPointXY(*start), QgsPointXY(*end)]))
        features.append(feature)
    layer.dataProvider().addFeatures(features)
    layer.updateExtents()
    return layer


@pytest.fixture
def project(qgis_app):
    from qgis.core import QgsProject

    project = QgsProject.instance()
    project.removeAllMapLayers()
    yield project
    project.removeAllMapLayers()


def test_es_capa_de_red(project, qgis_app):
    from qgis.core import QgsVectorLayer
    from qgis2matsim import counts_layers

    layer = _line_layer()
    assert counts_layers.is_network_layer(layer)
    assert counts_layers.network_id_field(layer) == "id"
    polygon = QgsVectorLayer("Polygon?field=id:string(10)", "z", "memory")
    assert not counts_layers.is_network_layer(polygon)
    assert not counts_layers.is_network_layer(None)
    plain = QgsVectorLayer("LineString?field=name:string(10)", "y", "memory")
    assert not counts_layers.is_network_layer(plain)


def test_find_network_layer_prioriza_activa_evidencia_y_confirmacion(
        project, qgis_app):
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY, QgsVectorLayer
    from qgis2matsim import counts_layers

    network = _line_layer()
    project.addMapLayer(network)
    other = _line_layer("capa cualquiera")
    project.addMapLayer(other)
    # la activa manda aunque no se llame como la red
    found, field = counts_layers.find_network_layer(_Iface(other))
    assert found is other and field == "id"
    # una activa que no sirve (polígono) cae a la red del proyecto
    polygon = QgsVectorLayer("Polygon?field=id:string(10)", "zona", "memory")
    assert counts_layers.find_network_layer(_Iface(polygon))[0] is network
    # sin evidencia de red no se repinta una capa arbitraria: se pregunta
    project.removeAllMapLayers()
    bare = QgsVectorLayer("LineString?field=id:string(20)", "solo id", "memory")
    feature = QgsFeature(bare.fields())
    feature.setAttributes(["l1"])
    feature.setGeometry(QgsGeometry.fromPolylineXY(
        [QgsPointXY(0, 0), QgsPointXY(10, 0)]))
    bare.dataProvider().addFeatures([feature])
    project.addMapLayer(bare)
    assert counts_layers.has_network_evidence(bare) is False
    assert counts_layers.find_network_layer(_Iface(None))[0] is None
    assert counts_layers.find_network_layer(
        _Iface(None), confirm=lambda _layer: True)[0] is bare
    assert counts_layers.find_network_layer(
        _Iface(None), confirm=lambda _layer: False)[0] is None
    project.removeAllMapLayers()
    assert counts_layers.find_network_layer(_Iface(None)) == (None, None)


def test_punto_medio_interpolado(project, qgis_app):
    from qgis2matsim import counts_layers

    layer = _line_layer()
    points, field = counts_layers.layer_midpoints(layer)
    assert field == "id"
    assert points["l1"] == pytest.approx((50.0, 0.0))
    assert points["l2"] == pytest.approx((100.0, 50.0))


def test_capa_de_conteos_en_memoria(project, qgis_app):
    from qgis2matsim import counts_layers

    rows = [{"link_id": "l1", "volumen_observado": 100.0, "hora": 0,
             "x": 50.0, "y": 0.0}]
    layer = counts_layers.create_counts_layer(
        project, rows, _line_layer().crs())
    assert layer is not None and layer.isValid()
    assert layer.name() == "Conteos"
    assert layer.fields().names() == [
        "link_id", "volumen_observado", "hora", "modo"]
    assert layer.crs().authid() == "EPSG:25830"
    features = list(layer.getFeatures())
    assert len(features) == 1
    assert features[0]["link_id"] == "l1"
    assert features[0]["volumen_observado"] == 100.0
    assert features[0]["hora"] == 0
    assert features[0].geometry().asPoint() == pytest.approx((50.0, 0.0))
    # reemplazo: no se duplica la capa
    counts_layers.create_counts_layer(project, rows, _line_layer().crs())
    assert len(project.mapLayersByName("Conteos")) == 1
    assert counts_layers.create_counts_layer(project, [], None) is None


def test_join_y_renderer_por_reglas(project, qgis_app):
    from qgis.core import (QgsExpression, QgsExpressionContext,
                           QgsExpressionContextUtils, QgsRuleBasedRenderer)
    from qgis2matsim import counts_layers

    network = _line_layer()
    project.addMapLayer(network)
    rows = [
        {"link_id": "l1", "observado": 100.0, "modelado": 120.0, "geh": 1.9069,
         "geh_max_hora": 2.5},
        {"link_id": "l2", "observado": 100.0, "modelado": 120.0, "geh": 7.0,
         "geh_max_hora": None},
    ]
    _table = counts_layers.create_geh_layer(project, rows)
    assert _table is not None and _table.isValid()
    assert _table.fields().names() == [
        "link_id", "observado", "modelado", "geh", "geh_max_hora", "modo"]
    assert _table.featureCount() == 2

    assert counts_layers.join_geh_layer(network, _table, "id") is True
    assert "geh" in network.fields().names()
    assert len(network.vectorJoins()) == 1

    context = QgsExpressionContext()
    context.appendScopes(QgsExpressionContextUtils.globalProjectLayerScopes(network))
    values = {}
    for feature in network.getFeatures():
        context.setFeature(feature)
        values[feature["id"]] = QgsExpression('"geh"').evaluate(context)
    assert values["l1"] == pytest.approx(1.9069)
    assert values["l2"] == pytest.approx(7.0)

    renderer = counts_layers.build_geh_renderer(network)
    rules = renderer.rootRule().children()
    assert len(rules) == 4
    assert [rule.label() for rule in rules] == [
        "GEH < 5 (bueno)", "5 ≤ GEH < 10 (revisar)", "GEH ≥ 10 (malo)",
        counts_layers.NO_DATA_LABEL,
    ]
    for rule in rules[:-1]:
        assert QgsExpression(rule.filterExpression()).isValid()
        assert "coalesce" in rule.filterExpression()
    assert rules[-1].isElse() is True

    counts_layers.apply_geh_style(network)
    assert isinstance(network.renderer(), QgsRuleBasedRenderer)

    # repetir el cálculo reemplaza la tabla; QGIS invalida el join al quitar
    # la capa unida y el flujo del plugin vuelve a unirlo acto seguido.
    table = counts_layers.create_geh_layer(project, rows)
    assert len(project.mapLayersByName("Calibración GEH")) == 1
    assert network.vectorJoins() == []
    assert counts_layers.join_geh_layer(network, table, "id") is True
    assert len(network.vectorJoins()) == 1


def test_regla_sin_dato_es_gris(project, qgis_app):
    from qgis2matsim import counts_layers

    network = _line_layer()
    project.addMapLayer(network)
    renderer = counts_layers.build_geh_renderer(network)
    else_rule = renderer.rootRule().children()[-1]
    assert else_rule.symbol().color().name().lower() == "#a0a0a0"


def test_constantes_sincronizadas_con_matsimkit():
    pytest.importorskip("qgis.core", reason="requiere QGIS/PyQGIS instalado")
    from qgis2matsim import counts_layers
    from matsimkit import calibration

    assert counts_layers.GEH_GOOD == calibration.GEH_GOOD
    assert counts_layers.GEH_ACCEPTABLE == calibration.GEH_ACCEPTABLE


def test_persistencia_en_geopackage(project, qgis_app, tmp_path):
    from qgis2matsim import counts_layers

    rows = [{"link_id": "l1", "volumen_observado": 100.0, "hora": 0,
             "x": 50.0, "y": 0.0}]
    layer = counts_layers.create_counts_layer(
        project, rows, _line_layer().crs())
    path = tmp_path / "conteos.gpkg"
    persisted = counts_layers.persist_layer(
        project, layer, str(path), "Conteos")
    assert persisted is not None and persisted.isValid()
    assert path.exists()
    assert persisted.source().startswith(str(path))
    assert persisted.featureCount() == 1
    assert [item.name() for item in project.mapLayersByName("Conteos")] == [
        "Conteos"]
    # reemplazo: reescribe el mismo GPKG sin duplicar capas
    again = counts_layers.create_counts_layer(
        project, rows, _line_layer().crs())
    persisted2 = counts_layers.persist_layer(
        project, again, str(path), "Conteos")
    assert persisted2 is not None and persisted2.featureCount() == 1
    assert len(project.mapLayersByName("Conteos")) == 1


def test_join_verifica_coincidencias_y_no_da_exito_vacio(project, qgis_app):
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY, QgsVectorLayer
    from qgis2matsim import counts_layers

    network = QgsVectorLayer(
        "LineString?field=id:integer&field=capacity:double&field=freespeed:double",
        "red entera", "memory")
    feature = QgsFeature(network.fields())
    feature.setAttributes([1001, 1000.0, 13.0])
    feature.setGeometry(QgsGeometry.fromPolylineXY(
        [QgsPointXY(0, 0), QgsPointXY(1, 0)]))
    network.dataProvider().addFeatures([feature])
    project.addMapLayer(network)

    good = counts_layers.build_geh_table(
        project, [{"link_id": "1001", "observado": 1, "modelado": 2,
                   "geh": 0.5, "geh_max_hora": None}], network, "id")
    assert good is not None
    assert good.fields().field("link_id").typeName() == "integer"
    assert counts_layers.join_geh_layer(network, good, "id") is True
    assert counts_layers.verify_geh_join(network) is True

    # 0/0 es una coincidencia válida aunque el GEH sea NULL
    zero = counts_layers.build_geh_table(
        project, [{"link_id": "1001", "observado": 0.0, "modelado": 0.0,
                   "geh": None, "geh_max_hora": None}], network, "id")
    while network.vectorJoins():
        network.removeJoin(network.vectorJoins()[0].joinLayerId())
    assert counts_layers.join_geh_layer(network, zero, "id") is True
    assert counts_layers.verify_geh_join(network) is True
    network.removeJoin(network.vectorJoins()[0].joinLayerId())

    bad = counts_layers.build_geh_table(
        project, [{"link_id": "otro", "observado": 1, "modelado": 2,
                   "geh": 0.5, "geh_max_hora": None}], network, "id")
    # 'otro' no es numérico: la tabla cae a string y el join no coincide
    assert counts_layers.join_geh_layer(network, bad, "id") is False
    assert network.vectorJoins() == []
    assert counts_layers.verify_geh_join(network) is False


def test_estilo_previo_sobrevive_a_restaurar_y_recalibrar(project, qgis_app):
    """apply → restore → apply → restore conserva SIEMPRE el original."""
    from qgis.core import QgsRuleBasedRenderer, QgsSingleSymbolRenderer
    from qgis.PyQt.QtGui import QColor
    from qgis2matsim import counts_layers

    network = _line_layer()
    project.addMapLayer(network)
    symbol = network.renderer().symbol().clone()
    symbol.setColor(QColor("#123456"))
    network.setRenderer(QgsSingleSymbolRenderer(symbol))
    original_color = "#123456"

    def restore_color():
        return network.renderer().symbol().color().name().lower()

    assert restore_color() == original_color
    counts_layers.apply_geh_style(network)
    assert isinstance(network.renderer(), QgsRuleBasedRenderer)
    assert network.customProperty(counts_layers.GEH_STYLE_PROPERTY) is True
    assert "coalesce" in network.renderer().rootRule().children()[0].filterExpression()

    assert counts_layers.restore_previous_style(network) is True
    assert not isinstance(network.renderer(), QgsRuleBasedRenderer)
    assert restore_color() == original_color
    # el estilo actual es un estilo normal, NO la captura original
    manager = network.styleManager()
    assert manager.currentStyle() != counts_layers.PREV_STYLE_NAME
    assert manager.currentStyle() == counts_layers.RESTORED_STYLE_NAME

    # recalibrar tras restaurar no puede destruir la captura original
    counts_layers.apply_geh_style(network)
    assert isinstance(network.renderer(), QgsRuleBasedRenderer)
    assert counts_layers.restore_previous_style(network) is True
    assert not isinstance(network.renderer(), QgsRuleBasedRenderer)
    assert restore_color() == original_color

    # y la copia guardada sigue siendo la original
    assert counts_layers.PREV_STYLE_NAME in manager.styles()
    assert manager.setCurrentStyle(counts_layers.PREV_STYLE_NAME) is True
    assert restore_color() == original_color


def test_capas_con_estilo_geh_sin_datos(project, qgis_app):
    from qgis2matsim import counts_layers

    network = _line_layer()
    project.addMapLayer(network)
    assert counts_layers.layers_with_stale_geh_style(project) == []
    network.setCustomProperty(counts_layers.GEH_STYLE_PROPERTY, True)
    assert counts_layers.layers_with_stale_geh_style(project) == [
        network.name()]


def test_crs_personalizado_se_conserva(project, qgis_app):
    from qgis.core import QgsCoordinateReferenceSystem
    from qgis2matsim import counts_layers

    custom = QgsCoordinateReferenceSystem.fromProj(
        "+proj=longlat +a=6371000 +b=6371000 +no_defs")
    assert custom.isValid() and not custom.authid()
    rows = [{"link_id": "l1", "volumen_observado": 1.0, "hora": 0,
             "x": 1.0, "y": 2.0}]
    layer = counts_layers.create_counts_layer(project, rows, custom)
    assert layer.crs().isValid()
    assert layer.crs() == custom


def test_coercion_int8_e_integer64():
    pytest.importorskip("qgis.core", reason="requiere QGIS/PyQGIS instalado")
    from qgis.core import QgsVectorLayer
    from qgis2matsim import counts_layers

    rows = [{"link_id": "1001"}]
    big = QgsVectorLayer("LineString?field=id:int8", "big", "memory")
    assert counts_layers.link_id_spec(big, "id", rows) == ("int8", int)
    normal = QgsVectorLayer("LineString?field=id:integer", "normal", "memory")
    assert counts_layers.link_id_spec(normal, "id", rows) == ("integer", int)


# ------------------------------------------------------- hover (Map Tips)


def _calibrated_network(project):
    """Red con tabla GEH unida y estilo de calibración aplicado."""
    from qgis2matsim import counts_layers

    network = _line_layer()
    project.addMapLayer(network)
    table = counts_layers.build_geh_table(
        project, [
            {"link_id": "l1", "observado": 113.0, "modelado": 100.0,
             "geh": 1.2649110640673518, "geh_max_hora": None},
        ], network, "id")
    assert counts_layers.join_geh_layer(network, table, "id") is True
    counts_layers.apply_geh_style(network)
    return network


def _evaluate_display_expression(layer, feature):
    from qgis.core import QgsExpression, QgsExpressionContext

    expression = QgsExpression(layer.displayExpression())
    assert expression.isValid(), expression.parserErrorString()
    context = QgsExpressionContext()
    context.setFeature(feature)
    return expression.evaluate(context)


def test_map_tip_se_activa_con_el_estilo_geh(project, qgis_app):
    pytest.importorskip("qgis.core", reason="requiere QGIS/PyQGIS instalado")
    from qgis.core import QgsExpression
    from qgis2matsim import counts_layers

    network = _calibrated_network(project)
    assert network.displayExpression() == counts_layers.geh_map_tip_expression()
    assert network.customProperty(
        counts_layers.MAP_TIPS_PROPERTY) is True
    assert QgsExpression(network.displayExpression()).isValid()


def test_map_tip_coincide_con_la_tabla_de_calibracion(project, qgis_app):
    pytest.importorskip("qgis.core", reason="requiere QGIS/PyQGIS instalado")
    from qgis2matsim import counts_layers

    network = _calibrated_network(project)
    feature = next(network.getFeatures("\"id\" = 'l1'"))
    # mismos valores que la tabla «Calibración GEH»: obs 113, sim 100
    assert _evaluate_display_expression(network, feature) == (
        "GEH: 1.26 · Simulado: 100 · Observado: 113")


def test_map_tip_sin_geh_muestra_sentinel_y_no_rompe(project, qgis_app):
    """Red calibrada SIN join: el tooltip muestra «—», nunca NULL ni traceback."""
    pytest.importorskip("qgis.core", reason="requiere QGIS/PyQGIS instalado")
    from qgis2matsim import counts_layers

    network = _line_layer()
    project.addMapLayer(network)
    counts_layers.apply_geh_style(network)  # sin join: la red no trae campos GEH
    assert network.displayExpression() == counts_layers.geh_map_tip_expression()
    feature = next(network.getFeatures("\"id\" = 'l2'"))
    assert _evaluate_display_expression(network, feature) == (
        "GEH: — · Simulado: — · Observado: —")


def test_restaurar_apaga_el_map_tip(project, qgis_app):
    pytest.importorskip("qgis.core", reason="requiere QGIS/PyQGIS instalado")
    from qgis2matsim import counts_layers

    network = _calibrated_network(project)
    assert counts_layers.restore_previous_style(network) is True
    assert network.customProperty(
        counts_layers.MAP_TIPS_PROPERTY) is False
    # QGIS normaliza una expresión vacía al campo de visualización ('"id"'):
    # lo que apaga el hover es showMapTips=False; la expresión ya no es la del GEH.
    assert network.displayExpression() != counts_layers.geh_map_tip_expression()
