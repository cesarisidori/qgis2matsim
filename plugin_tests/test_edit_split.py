"""Corte de links (F5.4) con PyQGIS real: plan y aplicación sobre el GPKG.

Sin QGIS los tests se saltan, igual que `test_edit_flow.py`. Cubren
`split_logic.split_plan` (proyección del clic sobre la geometría, reparto de
la longitud DECLARADA, reuso de nodos y generación de ids) y `apply_split`
(journal + tablas mk_links/mk_nodes + recarga de las capas del proyecto).
"""

import sqlite3
import sys
from pathlib import Path

import pytest

qgis = pytest.importorskip("qgis")

REPO = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = REPO / "plugin"

for _path in (REPO / "src", PLUGIN_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from matsimkit import Scenario  # noqa: E402


def _session_gpkg(tmp_path) -> str:
    fixtures = REPO / "tests" / "fixtures" / "scenario_min"
    gpkg = tmp_path / "esc.gpkg"
    Scenario.load(str(fixtures), out_gpkg=str(gpkg), crs="EPSG:2154").close()
    return str(gpkg)


def _memory_layer(definition: str, name: str):
    from qgis.core import QgsVectorLayer

    layer = QgsVectorLayer(definition, name, "memory")
    assert layer.isValid()
    return layer


def _add(layer, attrs: dict, geometry=None):
    from qgis.core import QgsFeature

    feature = QgsFeature(layer.fields())
    for key, value in attrs.items():
        feature.setAttribute(key, value)
    if geometry is not None:
        feature.setGeometry(geometry)
    assert layer.dataProvider().addFeatures([feature])[0]
    layer.updateExtents()


def _split_layers():
    """Link 26 (0,0)→(100,0) con length declarada 250 y nodos 1/2."""
    from qgis.core import QgsGeometry, QgsPointXY

    nodes = _memory_layer(
        "Point?crs=EPSG:2154&field=id:string&field=x:double&field=y:double",
        "MATSim nodes")
    links = _memory_layer(
        "LineString?crs=EPSG:2154&field=id:string&field=from_id:string"
        "&field=to_id:string&field=length:double",
        "MATSim links")
    _add(nodes, {"id": "1", "x": 0.0, "y": 0.0},
         QgsGeometry.fromPointXY(QgsPointXY(0, 0)))
    _add(nodes, {"id": "2", "x": 100.0, "y": 0.0},
         QgsGeometry.fromPointXY(QgsPointXY(100, 0)))
    _add(links, {"id": "26", "from_id": "1", "to_id": "2", "length": 250.0},
         QgsGeometry.fromPolylineXY([QgsPointXY(0, 0), QgsPointXY(100, 0)]))
    return links, nodes


def test_split_plan_proyecta_y_reparte_la_longitud_declarada(qgis_app):
    from qgis.core import QgsPointXY

    from qgis2matsim.split_logic import split_plan

    links, nodes = _split_layers()
    feature = next(links.getFeatures())
    plan = split_plan(links, nodes, feature, QgsPointXY(40, 5))

    assert plan is not None
    assert plan["reason"] is None
    assert plan["link_id"] == "26"
    assert plan["t"] == pytest.approx(0.4)
    # el nodo se crea en el punto PROYECTADO, no en el clic crudo
    assert (plan["x"], plan["y"]) == pytest.approx((40.0, 0.0))
    # 250 declarada ≠ 100 geométrica: las mitades suman la declarada
    assert plan["length_first"] == pytest.approx(100.0)
    assert plan["length_second"] == pytest.approx(150.0)
    assert plan["create_node"] is True
    assert plan["node_id"] == "3"   # siguiente libre sobre ids 1/2
    assert plan["second_id"] == "27"  # siguiente libre sobre el id 26


def test_split_plan_reusa_un_nodo_interior_cercano(qgis_app):
    from qgis.core import QgsGeometry, QgsPointXY

    from qgis2matsim.split_logic import split_plan

    links, nodes = _split_layers()
    # nodo INTERIOR ya modelado a 0.4 m del corte: se reusa
    _add(nodes, {"id": "3", "x": 40.0, "y": 0.0},
         QgsGeometry.fromPointXY(QgsPointXY(40, 0)))
    feature = next(links.getFeatures())
    plan = split_plan(links, nodes, feature, QgsPointXY(40.4, 0.2))

    assert plan is not None and plan["reason"] is None
    assert plan["create_node"] is False
    assert plan["node_id"] == "3"


def test_split_plan_no_reusa_un_extremo_del_link(qgis_app):
    """B1: reusar el from/to produciría un self-loop; el plan lo rechaza."""
    from qgis.core import QgsPointXY

    from qgis2matsim.split_logic import split_plan

    links, nodes = _split_layers()
    feature = next(links.getFeatures())
    # a 0.4 m del nodo "1", que es el `from` del link
    plan = split_plan(links, nodes, feature, QgsPointXY(0.4, 0.2))

    assert plan is not None
    assert plan["create_node"] is True  # NO se reusa el extremo
    assert plan["node_id"] == "3"  # siguiente id libre (1/2 ocupados)
    assert plan["reason"] and "nodo extremo '1'" in plan["reason"]
    assert "self-loop" in plan["reason"]


def test_split_plan_avisa_si_el_punto_cae_en_un_extremo(qgis_app):
    from qgis.core import QgsPointXY

    from qgis2matsim.split_logic import split_plan

    links, nodes = _split_layers()
    feature = next(links.getFeatures())
    plan = split_plan(links, nodes, feature, QgsPointXY(-10, 0))

    assert plan is not None
    assert plan["t"] == 0.0
    assert plan["reason"] and "extremo" in plan["reason"]


def test_split_plan_devuelve_none_sin_geometria(qgis_app):
    from qgis.core import QgsPointXY

    from qgis2matsim.split_logic import split_plan

    links, nodes = _split_layers()
    empty_links = _memory_layer(
        "LineString?crs=EPSG:2154&field=id:string&field=from_id:string"
        "&field=to_id:string&field=length:double",
        "MATSim links vacía")
    _add(empty_links, {"id": "99", "from_id": "1", "to_id": "2",
                       "length": 10.0})
    feature = next(empty_links.getFeatures())
    assert split_plan(empty_links, nodes, feature, QgsPointXY(1, 1)) is None


def test_nearest_node_id_elige_por_distancia_y_fid(qgis_app):
    """La ÚNICA implementación (session_layers): gana el nodo más cercano y
    empate → fid menor; fuera de tolerancia o tolerancia negativa → None."""
    from qgis.core import QgsPointXY

    from qgis2matsim.session_layers import _nearest_node_id

    _links, nodes = _split_layers()
    assert _nearest_node_id(nodes, QgsPointXY(0.4, 0), 1.0) == "1"
    assert _nearest_node_id(nodes, QgsPointXY(99.6, 0), 1.0) == "2"
    assert _nearest_node_id(nodes, QgsPointXY(200, 200), 1.0) is None
    assert _nearest_node_id(nodes, QgsPointXY(0, 0), -1.0) is None


def test_nearest_link_respeta_la_tolerancia(qgis_app):
    from qgis.core import QgsPointXY

    from qgis2matsim.split_logic import nearest_link

    links, _nodes = _split_layers()
    hit = nearest_link(links, QgsPointXY(40, 5), 10.0)
    assert hit is not None and hit[1]["id"] == "26"
    assert nearest_link(links, QgsPointXY(40, 5), 1.0) is None


def test_nearest_con_indice_equivale_al_barrido_lineal(qgis_app):
    """`setFilterRect` (índice del proveedor) da el MISMO ganador que N distancias.

    Incluye un empate exacto: dos links a la misma distancia; ambos caminos
    rompen por fid ascendente.
    """
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY, QgsVectorLayer

    from qgis2matsim.split_logic import _nearest_node_id, nearest_link

    links = QgsVectorLayer(
        "LineString?crs=EPSG:25830&field=id:string(20)", "links", "memory")
    coords = {
        "a": [(0, 0), (10, 0)],
        "b": [(0, -1), (100, -1)],
        "c": [(0, 1), (100, 1)],   # empate con b en y=0
        "d": [(50, -50), (50, 50)],
    }
    features = []
    for link_id, points in coords.items():
        feature = QgsFeature(links.fields())
        feature.setAttribute("id", link_id)
        feature.setGeometry(QgsGeometry.fromPolylineXY(
            [QgsPointXY(x, y) for x, y in points]))
        features.append(feature)
    links.dataProvider().addFeatures(features)
    links.updateExtents()

    def barrido_lineal(point, tolerance):
        point_geom = QgsGeometry.fromPointXY(point)
        best = best_key = None
        for feature in links.getFeatures():
            geom = feature.geometry()
            if geom is None or geom.isEmpty():
                continue
            distance = point_geom.distance(geom)
            if distance <= tolerance:
                key = (distance, feature.id())
                if best_key is None or key < best_key:
                    best, best_key = feature, key
        return None if best is None else (best.id(), best["id"])

    for point, tolerance in (
        (QgsPointXY(5, 0), 10.0),      # sobre a
        (QgsPointXY(40, 0), 10.0),     # empate b/c
        (QgsPointXY(50, 20), 10.0),    # sobre d
        (QgsPointXY(40, 3), 10.0),     # c (dist 2) gana a a (dist 3)
        (QgsPointXY(40, 4), 1.0),      # fuera de tolerancia
    ):
        hit = nearest_link(links, point, tolerance)
        got = None if hit is None else (hit[0], hit[1]["id"])
        assert got == barrido_lineal(point, tolerance), (point, tolerance)

    nodes = QgsVectorLayer(
        "Point?crs=EPSG:25830&field=id:string(20)", "nodes", "memory")
    node_features = []
    for node_id, (x, y) in (("n1", (0, 0)), ("n2", (10, 0)),
                            ("n3", (50, 5)), ("n4", (50, -5))):
        feature = QgsFeature(nodes.fields())
        feature.setAttribute("id", node_id)
        feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(x, y)))
        node_features.append(feature)
    nodes.dataProvider().addFeatures(node_features)
    nodes.updateExtents()

    def barrido_nodos(point, tolerance):
        point_geom = QgsGeometry.fromPointXY(point)
        best = best_key = None
        for feature in nodes.getFeatures():
            distance = point_geom.distance(feature.geometry())
            if distance <= tolerance:
                key = (distance, feature.id())
                if best_key is None or key < best_key:
                    best, best_key = feature, key
        return None if best is None else best["id"]

    for point, tolerance in (
        (QgsPointXY(50, 0), 10.0),   # empate n3/n4
        (QgsPointXY(9, 1), 10.0),    # n2
        (QgsPointXY(0, 50), 10.0),   # sin nodo
    ):
        assert _nearest_node_id(nodes, point, tolerance) == \
            barrido_nodos(point, tolerance), (point, tolerance)


def test_summary_y_facilities_del_link_original(qgis_app, tmp_path):
    from qgis.core import QgsPointXY

    from qgis2matsim.split_logic import (count_referencing_facilities,
                                         format_split_summary, split_plan)

    links, nodes = _split_layers()
    plan = split_plan(links, nodes, next(links.getFeatures()),
                      QgsPointXY(40, 5))
    text = format_split_summary(plan, 3)
    assert "mitad 1: '26' (conserva el id) 1→3" in text
    assert "mitad 2: '27' 3→2" in text
    assert "nodo '3' NUEVO" in text
    assert "3 facility(ies) referencian este link" in text

    # el fixture enlaza f1 → l1 (mk_facility_links)
    gpkg = _session_gpkg(tmp_path)
    assert count_referencing_facilities(gpkg, "l1") == 1
    assert count_referencing_facilities(gpkg, "l2") == 0


def test_apply_split_escribe_journal_tablas_y_recarga(tmp_path, qgis_app):
    from qgis.core import QgsProject, QgsVectorLayer

    from qgis2matsim.split_logic import apply_split

    gpkg = _session_gpkg(tmp_path)
    nodes = QgsVectorLayer(f"{gpkg}|layername=mk_nodes", "MATSim nodes", "ogr")
    links = QgsVectorLayer(f"{gpkg}|layername=mk_links", "MATSim links", "ogr")
    assert nodes.isValid() and links.isValid()
    project = QgsProject.instance()
    project.addMapLayers([nodes, links])
    try:
        plan = {"link_id": "l1", "node_id": "n5", "x": 200.0, "y": 200.5,
                "second_id": "l5", "length_first": 80.0,
                "length_second": 120.0, "create_node": True}
        result = apply_split(gpkg, plan)
        assert result == {"node_id": "n5", "first_id": "l1",
                          "second_id": "l5", "ignored": []}

        conn = sqlite3.connect(gpkg)
        try:
            journal = conn.execute(
                "SELECT entity_type, entity_id, before_json, after_json"
                " FROM mk_journal WHERE group_id = 'edit' ORDER BY gid"
            ).fetchall()
            assert [(row[0], row[1]) for row in journal] == [
                ("link", "l1"), ("node", "n5"), ("link", "l1"),
                ("link", "l5")]
            assert journal[0][2] and journal[0][3] is None
            link_row = conn.execute(
                "SELECT from_id, to_id FROM mk_links WHERE id = 'l1'"
            ).fetchone()
            assert link_row == ("n1", "n5")
            assert conn.execute(
                "SELECT COUNT(*) FROM mk_links").fetchone()[0] == 7
            node_row = conn.execute(
                "SELECT x, y, geom FROM mk_nodes WHERE id = 'n5'").fetchone()
            assert (node_row[0], node_row[1]) == (200.0, 200.5)
            assert node_row[2]  # POINT con el srs_id del GPKG
        finally:
            conn.close()

        links.reload()
        nodes.reload()
        assert links.featureCount() == 7
        assert nodes.featureCount() == 5
        l1 = next(f for f in links.getFeatures() if f["id"] == "l1")
        assert (l1["from_id"], l1["to_id"]) == ("n1", "n5")
        n5 = next(f for f in nodes.getFeatures() if f["id"] == "n5")
        assert (n5["x"], n5["y"]) == (200.0, 200.5)
    finally:
        project.removeMapLayers([nodes.id(), links.id()])


def test_apply_split_revierte_journal_y_tablas_si_falla_el_sync(
        tmp_path, monkeypatch, qgis_app):
    """B2: un fallo de sincronización no deja el journal con el split a medias.

    Sin la atomicidad, el journal ya tendría delete+altas: un reintento vería
    ``l1`` borrado y «dividiría» una mitad inexistente.
    """
    from matsimkit import Scenario

    from qgis2matsim import split_logic

    gpkg = _session_gpkg(tmp_path)

    def boom(self):
        raise RuntimeError("fallo de disco simulado")

    monkeypatch.setattr(Scenario, "sync_links_table", boom)
    plan = {"link_id": "l1", "node_id": "n5", "x": 200.0, "y": 200.5,
            "second_id": "l5", "length_first": 80.0,
            "length_second": 120.0, "create_node": True}
    with pytest.raises(ValueError, match="no se aplicó"):
        split_logic.apply_split(gpkg, plan)

    conn = sqlite3.connect(gpkg)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM mk_journal").fetchone()[0] == 0
        # el rollback descartó también el DELETE/INSERT a medias de mk_links
        assert conn.execute(
            "SELECT from_id, to_id FROM mk_links WHERE id = 'l1'"
        ).fetchone() == ("n1", "n2")
        assert conn.execute(
            "SELECT COUNT(*) FROM mk_nodes WHERE id = 'n5'").fetchone()[0] == 0
    finally:
        conn.close()

    # árbol restaurado: una sesión nueva replaya un journal vacío
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.journal_report["applied"] == 0
        assert sc.journal_report["ignored"] == []
        assert sc.docs["network"].links["l1"].get("to") == "n2"
        assert "l5" not in sc.docs["network"].links
        assert "n5" not in sc.docs["network"].nodes
    finally:
        sc.close()


def test_el_handler_avisa_entradas_ignoradas_del_journal(qgis_app):
    """B3: los reasons del replay de red llegan a la barra de mensajes."""
    from qgis2matsim.mainPlugin import MatsimPlugin

    class _Bar:
        def __init__(self):
            self.warning = []

        def pushWarning(self, _title, text):
            self.warning.append(text)

    class _Iface:
        def __init__(self):
            self.bar = _Bar()

        def messageBar(self):
            return self.bar

    iface = _Iface()
    plugin = MatsimPlugin(iface)
    plugin._warn_ignored_replay({"ignored": [
        {"entity_type": "link", "entity_id": "l8",
         "reason": "nodo from/to inexistente"}]})
    assert len(iface.bar.warning) == 1
    text = iface.bar.warning[0]
    assert "link 'l8'" in text and "nodo from/to inexistente" in text
    assert "desincronizado del journal" in text

    # sin ignored no molesta al usuario
    plugin._warn_ignored_replay({"ignored": []})
    assert len(iface.bar.warning) == 1
