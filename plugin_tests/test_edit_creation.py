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


def _links_layer(ids=(), crs="EPSG:25832"):
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY, QgsVectorLayer

    layer = QgsVectorLayer(
        f"LineString?crs={crs}&field=id:string(20)"
        "&field=from_id:string(20)&field=to_id:string(20)"
        "&field=length:double&field=freespeed:double"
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

                def pushWarning(self, _title, text):
                    guardados.append(text)
            return _Bar()

    import types
    fake_utils = types.ModuleType("qgis.utils")
    fake_utils.iface = _Iface()
    monkeypatch.setitem(sys.modules, "qgis.utils", fake_utils)

    guardados = []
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
    # un alta con from_id NULL también dispara el aviso de guardado directo
    assert len(guardados) == 1
    assert "Registrar" in guardados[0]
    layer.rollBack()


def test_commit_guard_avisa_de_guardado_directo(qgis_app, monkeypatch):
    """El «Guardar» de QGIS con altas/ediciones registrables NO journaliza."""
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY

    from qgis2matsim import layers as layers_module

    guardados = []

    class _Iface:
        def messageBar(self):
            class _Bar:
                def pushCritical(self, _title, text):
                    guardados.append(("critical", text))

                def pushWarning(self, _title, text):
                    guardados.append(("warning", text))
            return _Bar()

    import types
    fake_utils = types.ModuleType("qgis.utils")
    fake_utils.iface = _Iface()
    monkeypatch.setitem(sys.modules, "qgis.utils", fake_utils)

    layer = _links_layer(ids=("1",))
    layers_module.configure_session_editing(layer)
    layer.startEditing()
    # alta válida + edición de un atributo registrable
    feature = QgsFeature(layer.fields())
    feature.setAttributes(["2", "n1", "n2", 3000.0, 13.89, 600.0, 1.0, "car"])
    feature.setGeometry(QgsGeometry.fromPolylineXY(
        [QgsPointXY(0, 0), QgsPointXY(100, 0)]))
    layer.addFeature(feature)
    fid_existing = next(iter(layer.dataProvider().getFeatures())).id()
    layer.changeAttributeValue(fid_existing,
                               layer.fields().indexOf("capacity"), 7200.0)

    layer.beforeCommitChanges.emit(False)
    assert [kind for kind, _ in guardados] == [("warning")]
    text = guardados[0][1]
    assert "1 alta(s) y 1 cambio(s)" in text
    assert "export NO los incluirá" in text
    assert "Registrar ediciones de red" in text

    # el commit del PROPIO «Registrar ediciones de red» no avisa
    layers_module.set_journal_commit(True)
    guardados.clear()
    layer.beforeCommitChanges.emit(False)
    assert guardados == []
    layers_module.set_journal_commit(False)
    layer.rollBack()


# --------------------------------------- autollenado 0.9.4: length/ extremos


def _nodes_layer(ids=("n1", "n2"), positions=None):
    from qgis.core import (QgsFeature, QgsGeometry, QgsPointXY,
                           QgsVectorLayer)

    layer = QgsVectorLayer(
        "Point?crs=EPSG:25832&field=id:string(20)&field=x:double"
        "&field=y:double", "MATSim nodes", "memory")
    assert layer.isValid()
    positions = dict(positions or {"n1": QgsPointXY(0, 0),
                                   "n2": QgsPointXY(100, 0)})
    for node_id in ids:
        point = positions[node_id]
        feature = QgsFeature(layer.fields())
        feature.setAttributes([node_id, point.x(), point.y()])
        feature.setGeometry(QgsGeometry.fromPointXY(point))
        layer.dataProvider().addFeatures([feature])
    layer.updateExtents()
    return layer


@pytest.fixture
def project_pair(qgis_app):
    """«MATSim nodes» + «MATSim links» en el proyecto, limpiadas al salir."""
    from qgis.core import QgsProject

    from qgis2matsim import layers as layers_module

    project = QgsProject.instance()
    nodes = _nodes_layer()
    links = _links_layer()
    layers_module._SESSION_CONFIGURED.clear()
    layers_module._SESSION_SLOTS.clear()
    project.addMapLayers([nodes, links])
    try:
        yield nodes, links
    finally:
        project.removeMapLayers([links.id(), nodes.id()])
        layers_module._SESSION_CONFIGURED.clear()
        layers_module._SESSION_SLOTS.clear()


def test_expresiones_de_autollenado_puras():
    assert edit_logic.next_id_expression("mk_links_1") == (
        "coalesce(to_string(aggregate('mk_links_1', 'max', "
        "to_int(\"id\")) + 1), '1')")
    assert edit_logic.endpoint_node_expression(
        "mk_nodes_9", "start_point", 1) == (
        "aggregate('mk_nodes_9', 'min', \"id\", "
        "filter:=distance($geometry, start_point(geometry(@parent))) <= 1)")
    assert edit_logic.endpoint_node_expression(
        "n", "end_point", 0.01).endswith("<= 0.01)")
    with pytest.raises(ValueError):
        edit_logic.endpoint_node_expression("n", "mid_point", 1)


def test_configure_links_defaults_con_nodos(project_pair):
    from qgis2matsim import layers as layers_module

    nodes, links = project_pair
    assert layers_module.configure_session_editing(links) is True
    fields = links.fields()

    def default(name):
        index = fields.indexOf(name)
        return fields.at(index).defaultValueDefinition().expression()

    assert default("length") == "length($geometry)"
    assert default("id") == edit_logic.next_id_expression(links.id())
    assert default("from_id") == edit_logic.endpoint_node_expression(
        nodes.id(), "start_point", 1.0)
    assert default("to_id") == edit_logic.endpoint_node_expression(
        nodes.id(), "end_point", 1.0)


def test_default_length_planar_en_crs_geografico(qgis_app):
    """REGRESIÓN 0.9.6: el default era ``$length`` (longitud ELLIPSOIDAL),
    que devuelve NaN en escenarios con CRS geográfico y coordenadas
    planares (equil importado en EPSG:4326) y el formulario de alta abría
    con length vacío. Ahora es la longitud planar de la geometría."""
    from qgis.core import QgsGeometry, QgsPointXY, QgsVectorLayerUtils

    from qgis2matsim import layers as layers_module

    layer = _links_layer(crs="EPSG:4326")
    assert layers_module.configure_session_editing(layer) is True
    geometry = QgsGeometry.fromPolylineXY(
        [QgsPointXY(-20000, -5000), QgsPointXY(-19000, -4500)])
    feature = QgsVectorLayerUtils.createFeature(layer, geometry)
    value = feature.attribute("length")
    assert value is not None and value == value, value  # jamás NaN/NULL
    assert value == pytest.approx(1118.033988749895), value


def test_configure_nodes_default_id_consecutivo(qgis_app):
    from qgis.core import QgsPointXY, QgsProject

    from qgis2matsim import layers as layers_module

    project = QgsProject.instance()
    nodes = _nodes_layer(ids=("4", "l1"),
                         positions={"4": QgsPointXY(0, 0),
                                    "l1": QgsPointXY(50, 0)})
    layers_module._SESSION_CONFIGURED.clear()
    layers_module._SESSION_SLOTS.clear()
    project.addMapLayer(nodes)
    try:
        assert layers_module.configure_session_editing(nodes) is True
        fields = nodes.fields()
        definition = fields.at(fields.indexOf("id")).defaultValueDefinition()
        assert definition.expression() == edit_logic.next_id_expression(
            nodes.id())
    finally:
        project.removeMapLayers([nodes.id()])
        layers_module._SESSION_CONFIGURED.clear()
        layers_module._SESSION_SLOTS.clear()


def test_defaults_evaluados_al_crear_un_link(project_pair):
    """FUNCIONAL: la forma de digitalización ve los valores precargados."""
    from qgis.core import QgsGeometry, QgsPointXY, QgsVectorLayerUtils

    from qgis2matsim import layers as layers_module

    nodes, links = project_pair
    layers_module.configure_session_editing(links)
    geometry = QgsGeometry.fromPolylineXY(
        [QgsPointXY(0, 0), QgsPointXY(100, 0)])
    feature = QgsVectorLayerUtils.createFeature(links, geometry)
    assert feature.attribute("id") == "1"  # capa vacía → coalesce → '1'
    assert feature.attribute("from_id") == "n1"
    assert feature.attribute("to_id") == "n2"
    assert feature.attribute("length") == pytest.approx(100.0)
    assert feature.attribute("modes") == "car"


def test_default_id_con_ids_existentes_es_string(project_pair):
    """REGRESIÓN: aggregate('max') devuelve double → id '5', jamás '5.0'."""
    from qgis.core import QgsProject

    from qgis2matsim import layers as layers_module

    nodes, _links = project_pair
    links = _links_layer(ids=("4", "l1"))
    QgsProject.instance().addMapLayer(links)
    layers_module.configure_session_editing(links)
    try:
        from qgis.core import QgsGeometry, QgsPointXY, QgsVectorLayerUtils

        feature = QgsVectorLayerUtils.createFeature(
            links, QgsGeometry.fromPolylineXY(
                [QgsPointXY(0, 0), QgsPointXY(100, 0)]))
        assert feature.attribute("id") == "5"
        assert isinstance(feature.attribute("id"), str)
    finally:
        QgsProject.instance().removeMapLayers([links.id()])


def test_autofill_completa_length_y_extremos(project_pair):
    """Sin formulario: `featureAdded` rellena id/length/from/to del buffer."""
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY

    from qgis2matsim import layers as layers_module

    nodes, links = project_pair
    layers_module.configure_session_editing(links)
    links.startEditing()
    feature = QgsFeature(links.fields())
    feature.setGeometry(QgsGeometry.fromPolylineXY(
        [QgsPointXY(0, 0), QgsPointXY(100, 0)]))
    links.addFeature(feature)  # attrs todos NULL → dispara autofill
    stored = links.getFeature(feature.id())
    assert stored["id"] == "1"
    assert stored["from_id"] == "n1"
    assert stored["to_id"] == "n2"
    assert stored["length"] == pytest.approx(100.0)
    links.rollBack()


def test_autofill_no_pisa_lo_escrito_por_el_usuario(project_pair):
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY

    from qgis2matsim import layers as layers_module

    nodes, links = project_pair
    layers_module.configure_session_editing(links)
    links.startEditing()
    feature = QgsFeature(links.fields())
    feature.setAttributes(["77", "x", "y", 3000.0, None, None, None, None])
    feature.setGeometry(QgsGeometry.fromPolylineXY(
        [QgsPointXY(0, 0), QgsPointXY(100, 0)]))
    links.addFeature(feature)
    stored = links.getFeature(feature.id())
    assert stored["id"] == "77"
    assert stored["from_id"] == "x"
    assert stored["to_id"] == "y"
    assert stored["length"] == pytest.approx(3000.0)  # no recalculada
    links.rollBack()


def test_autofill_extremo_lejos_queda_null(project_pair):
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY

    from qgis2matsim import layers as layers_module

    nodes, links = project_pair
    layers_module.configure_session_editing(links)
    links.startEditing()
    feature = QgsFeature(links.fields())
    feature.setGeometry(QgsGeometry.fromPolylineXY(
        [QgsPointXY(0, 0), QgsPointXY(200, 50)]))
    links.addFeature(feature)
    stored = links.getFeature(feature.id())
    assert stored["from_id"] == "n1"  # el inicio sigue sobre el nodo n1
    assert layers_module._blank(stored["to_id"])  # lejos de todo nodo
    assert stored["length"] == pytest.approx((200 ** 2 + 50 ** 2) ** 0.5)
    links.rollBack()


def test_orden_de_import_completa_los_extremos(qgis_app):
    """REGRESIÓN: el import configura mk_links ANTES que mk_nodes exista.

    add_gpkg_layers añade las tablas en orden y «MATSim links» se configuraba
    sin su hermana: from/to quedaban sin default y el formulario exigía
    llenarlos a mano. El configure de mk_nodes completa (patch) al hermano.
    """
    from qgis.core import (QgsGeometry, QgsPointXY, QgsProject,
                           QgsVectorLayerUtils)

    from qgis2matsim import layers as layers_module

    project = QgsProject.instance()
    nodes = _nodes_layer()
    links = _links_layer()
    layers_module._SESSION_CONFIGURED.clear()
    layers_module._SESSION_SLOTS.clear()
    project.addMapLayer(links)
    try:
        # 1. links primero, sin nodos en el proyecto (como en el import)
        assert layers_module.configure_session_editing(links) is True
        fields = links.fields()
        index = fields.indexOf("from_id")
        assert "geometry(@parent)" not in \
            fields.at(index).defaultValueDefinition().expression()
        # 2. llega la capa de nodos
        project.addMapLayer(nodes)
        assert layers_module.configure_session_editing(nodes) is True
        # 3. el hermano links quedó armado SIN reconfigurarlo (fields se
        # relee: QgsFields es una copia, no una vista viva)
        fields = links.fields()
        assert "geometry(@parent)" in \
            fields.at(index).defaultValueDefinition().expression()
        assert fields.at(fields.indexOf("to_id")) \
            .defaultValueDefinition().expression() == \
            edit_logic.endpoint_node_expression(nodes.id(), "end_point", 1.0)
        # 4. FUNCIONAL: el default ya detecta los extremos
        feature = QgsVectorLayerUtils.createFeature(
            links, QgsGeometry.fromPolylineXY(
                [QgsPointXY(0, 0), QgsPointXY(100, 0)]))
        assert feature.attribute("from_id") == "n1"
        assert feature.attribute("to_id") == "n2"
    finally:
        project.removeMapLayers([links.id(), nodes.id()])
        layers_module._SESSION_CONFIGURED.clear()
        layers_module._SESSION_SLOTS.clear()


def test_defaults_de_nodo_xy_desde_geometria(project_pair):
    """FUNCIONAL: dibujar un nodo trae id y x/y de la geometría ($x/$y)."""
    from qgis.core import QgsGeometry, QgsPointXY, QgsVectorLayerUtils

    from qgis2matsim import layers as layers_module

    nodes, _links = project_pair
    assert layers_module.configure_session_editing(nodes) is True
    fields = nodes.fields()
    assert fields.at(fields.indexOf("x")) \
        .defaultValueDefinition().expression() == "$x"
    assert fields.at(fields.indexOf("y")) \
        .defaultValueDefinition().expression() == "$y"
    feature = QgsVectorLayerUtils.createFeature(
        nodes, QgsGeometry.fromPointXY(QgsPointXY(10, 20)))
    assert feature.attribute("id") == "1"
    assert feature.attribute("x") == pytest.approx(10.0)
    assert feature.attribute("y") == pytest.approx(20.0)


def test_autofill_nodo_completa_xy_sin_formulario(project_pair):
    """Sin formulario: `featureAdded` rellena id, x e y del buffer."""
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY

    from qgis2matsim import layers as layers_module

    nodes, _links = project_pair
    layers_module.configure_session_editing(nodes)
    nodes.startEditing()
    feature = QgsFeature(nodes.fields())
    feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(10, 20)))
    nodes.addFeature(feature)  # attrs NULL → dispara autofill
    stored = nodes.getFeature(feature.id())
    assert stored["id"] == "1"
    assert stored["x"] == pytest.approx(10.0)
    assert stored["y"] == pytest.approx(20.0)
    nodes.rollBack()
