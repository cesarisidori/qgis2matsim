"""Flujo de deshacer/rehacer ediciones de red (F5.2) con PyQGIS real.

Sin QGIS los tests se saltan, igual que `test_counts_layers.py`. Cubren el
camino exacto del handler `_reapply_network_edits`: una edición registrada
en el journal del GPKG de sesión, la acción «Deshacer ediciones de red» que
revierte el grupo «edit» (`Scenario.undo_group` + `sync_links_table`) y
recarga la capa, y «Rehacer» que reaplica; con la capa en edición se exige
confirmar antes.
"""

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


class _Bar:
    def __init__(self):
        self.success = []
        self.warning = []
        self.critical = []

    def pushSuccess(self, _title, text):
        self.success.append(text)

    def pushWarning(self, _title, text):
        self.warning.append(text)

    def pushCritical(self, _title, text):
        self.critical.append(text)


class _Iface:
    """`iface` mínimo: capa activa y barra de mensajes."""

    def __init__(self, layer):
        self.layer = layer
        self.bar = _Bar()

    def messageBar(self):
        return self.bar

    def activeLayer(self):
        return self.layer


def _session_gpkg(tmp_path) -> str:
    fixtures = REPO / "tests" / "fixtures" / "scenario_min"
    gpkg = tmp_path / "esc.gpkg"
    Scenario.load(str(fixtures), out_gpkg=str(gpkg), crs="EPSG:2154").close()
    return str(gpkg)


def _run_task_inline(task):
    """Ejecuta el `QgsTask` en el hilo del test (sin event loop headless)."""
    result = task.run()
    task.finished(result)


def _capacity(layer, link_id: str):
    for feature in layer.getFeatures():
        if feature["id"] == link_id:
            return feature["capacity"]
    return None


def test_undo_redo_revierte_y_reaplica_el_journal(tmp_path):
    from qgis.core import QgsVectorLayer

    from qgis2matsim.mainPlugin import MatsimPlugin

    gpkg = _session_gpkg(tmp_path)
    layer = QgsVectorLayer(f"{gpkg}|layername=mk_links",
                           "MATSim links", "ogr")
    assert layer.isValid()
    iface = _Iface(layer)
    plugin = MatsimPlugin(iface)

    # una edición registrada (lo que deja «Registrar ediciones de red»)
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.edit_attr("network", "l1", "capacity", "3000")
        sc.sync_links_table()
        sc.conn.commit()
    finally:
        sc.close()
    layer.reload()
    assert _capacity(layer, "l1") == 3000.0

    # undo: la tabla vuelve al valor original y el journal queda revertido
    plugin._undo_network_edits()
    assert iface.bar.critical == []
    assert iface.bar.success and "Deshechas" in iface.bar.success[0]
    layer.reload()
    assert _capacity(layer, "l1") == 3600.0
    conn_sc = Scenario.edit_session(gpkg)
    try:
        assert conn_sc.docs["network"].links["l1"].get("capacity") == "3600"
        assert conn_sc.journal_report["applied"] == 2  # edición + reversión
    finally:
        conn_sc.close()

    # redo: reaplica la edición original
    plugin._redo_network_edits()
    assert iface.bar.critical == []
    assert iface.bar.success and "Reaplicadas" in iface.bar.success[-1]
    layer.reload()
    assert _capacity(layer, "l1") == 3000.0


def test_undo_exige_capa_fuera_de_edicion(tmp_path):
    from qgis.core import QgsVectorLayer
    from qgis2matsim.mainPlugin import MatsimPlugin

    gpkg = _session_gpkg(tmp_path)
    layer = QgsVectorLayer(f"{gpkg}|layername=mk_links",
                           "MATSim links", "ogr")
    iface = _Iface(layer)
    plugin = MatsimPlugin(iface)

    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.edit_attr("network", "l1", "capacity", "3000")
        sc.sync_links_table()
        sc.conn.commit()
    finally:
        sc.close()
    layer.reload()

    assert layer.startEditing()
    plugin._undo_network_edits()
    assert iface.bar.success == []
    assert iface.bar.warning and "está en edición" in iface.bar.warning[0]
    layer.rollBack()


def test_alta_de_link_via_journal_y_undo_la_elimina(tmp_path):
    """Una ALTA registrada (sc.add_link + sync_links_table) sale en el export
    y «Deshacer ediciones de red» la elimina (el XML vuelve al original)."""
    from matsimkit.cli import main
    from qgis.core import QgsVectorLayer

    from qgis2matsim.mainPlugin import MatsimPlugin

    gpkg = _session_gpkg(tmp_path)
    layer = QgsVectorLayer(f"{gpkg}|layername=mk_links",
                           "MATSim links", "ogr")
    iface = _Iface(layer)
    plugin = MatsimPlugin(iface)

    # una alta registrada (lo que deja «Registrar ediciones de red» con un
    # feature dibujado)
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.add_link("l9", {"from_id": "n4", "to_id": "n1",
                                  "length": "300.0", "capacity": "1800"})
        assert sc.sync_links_table() == 7
        sc.conn.commit()
    finally:
        sc.close()
    layer.reload()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    network = (out / "network.xml").read_text(encoding="utf-8")
    assert '<link capacity="1800" from="n4" id="l9" length="300.0" to="n1"/>' \
        in network

    # undo: el link desaparece de la tabla y del journal
    plugin._undo_network_edits()
    assert iface.bar.critical == []
    assert iface.bar.success and "Deshechas" in iface.bar.success[0]
    layer.reload()
    sc = Scenario.edit_session(gpkg)
    try:
        assert "l9" not in sc.docs["network"].links
        assert sc.journal_report["applied"] == 2  # alta + reversión
    finally:
        sc.close()



def _pending_network_layers(gpkg):
    """Capas de sesión hermana con un nodo y un link dibujados pendientes."""
    from qgis.core import (QgsFeature, QgsGeometry, QgsPointXY, QgsProject,
                           QgsVectorLayer)

    nodes = QgsVectorLayer(f"{gpkg}|layername=mk_nodes",
                           "MATSim nodes", "ogr")
    links = QgsVectorLayer(f"{gpkg}|layername=mk_links",
                           "MATSim links", "ogr")
    project = QgsProject.instance()
    project.addMapLayers([nodes, links])
    nodes.startEditing()
    node = QgsFeature(nodes.fields())
    node.setAttribute("id", "n9")
    node.setAttribute("x", 100.0)
    node.setAttribute("y", 100.0)
    node.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(100, 100)))
    assert nodes.addFeature(node)
    links.startEditing()
    link = QgsFeature(links.fields())
    link.setAttribute("id", "l9")
    link.setAttribute("from_id", "n9")
    link.setAttribute("to_id", "n1")
    link.setAttribute("length", 300.0)
    link.setAttribute("freespeed", 13.89)
    link.setAttribute("capacity", 1800.0)
    link.setAttribute("permlanes", 1.0)
    link.setAttribute("modes", "car")
    link.setGeometry(QgsGeometry.fromPolylineXY(
        [QgsPointXY(100, 100), QgsPointXY(0, 0)]))
    assert links.addFeature(link)
    return project, nodes, links


def test_registrar_links_con_nodos_pendientes_registra_en_un_paso(tmp_path):
    """REGRESIÓN 0.9.6: un link nuevo con extremos dibujados-sin-registrar
    se registra en UNA acción — el alta de los nodos de la hermana
    «MATSim nodes» entra al journal antes que los links y AMBAS capas se
    confirman (antes exigía registrar los nodos primero y el error dejaba
    el flujo del corte de link sin salida)."""
    from qgis2matsim.mainPlugin import MatsimPlugin

    gpkg = _session_gpkg(tmp_path)
    project, nodes, links = _pending_network_layers(gpkg)
    iface = _Iface(links)
    plugin = MatsimPlugin(iface)
    plugin._submit_task = _run_task_inline
    try:
        plugin._register_network_edits()
        assert iface.bar.critical == [], iface.bar.critical
        text = iface.bar.success[0]
        assert "alta(s) de nodos dibujados en «MATSim nodes»" in text
        # ambas capas quedaron confirmadas (buffer vacío, fuera de edición)
        assert not links.isEditable() and not nodes.isEditable()
        # journal: nodo primero, link después; export los lleva al XML
        sc = Scenario.edit_session(gpkg)
        try:
            assert sc.journal_report["applied"] == 2
            assert "n9" in sc.docs["network"].nodes
            assert "l9" in sc.docs["network"].links
        finally:
            sc.close()
        out = tmp_path / "out"
        from matsimkit.cli import main
        assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
        network = (out / "network.xml").read_text(encoding="utf-8")
        assert '<node id="n9" x="100" y="100"/>' in network
        assert 'from="n9" id="l9"' in network
    finally:
        project.removeMapLayers([nodes.id(), links.id()])


def test_registrar_links_con_fallo_parcial_revienta_el_journal(tmp_path):
    """REGRESIÓN B1 (0.9.6): un fallo a mitad (nodo válido ya journalizado
    + nodo inválido) debe revertir DE VERDAD — cada add_* commitea su
    savepoint y close() no deshace nada, así que el reintento no puede
    chocar con ids duplicados."""
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY

    from qgis2matsim.mainPlugin import MatsimPlugin

    gpkg = _session_gpkg(tmp_path)
    project, nodes, links = _pending_network_layers(gpkg)
    iface = _Iface(links)
    plugin = MatsimPlugin(iface)
    plugin._submit_task = _run_task_inline
    try:
        # n9 es válido; n10 llega dibujado SIN coordenadas (se rechaza):
        # el registro journaliza n9 y luego falla por n10.
        junk = QgsFeature(nodes.fields())
        junk.setAttribute("id", "n10")
        junk.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(50, 50)))
        assert nodes.addFeature(junk)

        plugin._register_network_edits()

        assert iface.bar.critical, iface.bar.success
        text = iface.bar.critical[0]
        assert "n10" in text and "alta sin x" in text
        assert "NADA quedó registrado" in text
        # el alta de n9 (journalizada ANTES del fallo) quedó revertida
        sc = Scenario.edit_session(gpkg)
        try:
            assert sc.journal_report["applied"] == 0
            assert "n9" not in sc.docs["network"].nodes
        finally:
            sc.close()
        assert links.isEditable() and nodes.isEditable()

        # Clear message bars for second call
        iface.bar.critical.clear()
        iface.bar.success.clear()

        # reintento tras corregir n10: SIN trampa de «id duplicado»
        for feature in nodes.editBuffer().addedFeatures().values():
            if feature["id"] == "n10":
                fid = feature.id()
                nodes.changeAttributeValue(fid, nodes.fields().indexOf("x"),
                                           50.0)
                nodes.changeAttributeValue(fid, nodes.fields().indexOf("y"),
                                           50.0)
        plugin._register_network_edits()

        assert iface.bar.critical == [], iface.bar.critical
        assert ("alta(s) de nodos dibujados en «MATSim nodes»"
                in iface.bar.success[-1])
        assert not links.isEditable() and not nodes.isEditable()
    finally:
        nodes.rollBack()
        links.rollBack()
        project.removeMapLayers([nodes.id(), links.id()])


def test_registrar_lanza_tarea_sin_journalizar_en_gui(tmp_path):
    """El registro masivo NO journaliza en el hilo GUI (congelaba QGIS
    con decenas de miles de cambios): lanza un `QgsTask` con los datos
    planos del buffer. Hasta que la tarea corre, el GPKG no tiene filas
    nuevas y la capa sigue sin confirmar; al ejecutarla, journaliza y
    confirma como siempre."""
    from qgis.core import QgsVectorLayer

    from qgis2matsim.mainPlugin import MatsimPlugin

    gpkg = _session_gpkg(tmp_path)
    layer = QgsVectorLayer(f"{gpkg}|layername=mk_links",
                           "MATSim links", "ogr")
    assert layer.isValid()
    iface = _Iface(layer)
    plugin = MatsimPlugin(iface)
    try:
        assert layer.startEditing()
        fid = next(f.id() for f in layer.getFeatures() if f["id"] == "l1")
        layer.changeAttributeValue(
            fid, layer.fields().indexOf("capacity"), 9999.0)
        captured = []
        plugin._submit_task = captured.append  # captura sin ejecutar
        plugin._register_network_edits()
        assert len(captured) == 1
        assert captured[0].description() == "Registrando ediciones de red"
        # la tarea aún no corrió: nada journalizado, capa sin confirmar
        sc = Scenario.edit_session(gpkg)
        try:
            assert sc.journal_report["applied"] == 0
        finally:
            sc.close()
        assert layer.isEditable()
        # al correrla (inline, como hace el task manager en segundo plano)
        _run_task_inline(captured[0])
        assert iface.bar.critical == [], iface.bar.critical
        assert not layer.isEditable()
        assert _capacity(layer, "l1") == 9999.0
        sc = Scenario.edit_session(gpkg)
        try:
            assert sc.journal_report["applied"] == 1
        finally:
            sc.close()
    finally:
        if layer.isEditable():
            layer.rollBack()

def test_undo_sin_gpkg_de_sesion_da_mensaje_critico():
    from qgis.core import QgsVectorLayer

    from qgis2matsim.mainPlugin import MatsimPlugin

    layer = QgsVectorLayer("LineString?field=id:string", "otra", "memory")
    iface = _Iface(layer)
    plugin = MatsimPlugin(iface)
    plugin._undo_network_edits()
    assert iface.bar.success == []
    assert iface.bar.critical and "GeoPackage" in iface.bar.critical[0]


def test_add_gpkg_layers_devuelve_cargadas_y_ausentes(tmp_path):
    """REGRESIÓN: el aviso post-import (mk_links sin extremos) se quedó sin
    `return` y la función devolvía None — el diálogo de import reventaba
    ``added, missing = add_gpkg_layers(...)`` al terminar la tarea."""
    from qgis.core import QgsProject

    from qgis2matsim.layers import add_gpkg_layers

    gpkg = _session_gpkg(tmp_path)
    project = QgsProject.instance()
    before = set(project.mapLayers())
    try:
        loaded, missing = add_gpkg_layers(
            gpkg, ["mk_nodes", "mk_links", "no_existe"])
        assert isinstance(loaded, list) and isinstance(missing, list)
        assert "mk_nodes" in loaded and "mk_links" in loaded
        assert missing == ["no_existe"]
    finally:
        added = set(project.mapLayers()) - before
        if added:
            project.removeMapLayers(list(added))


def test_apply_reconnect_link_journaliza_y_sincroniza(tmp_path):
    """El recableo manual (3.2) via la API del plugin: journal + mk_links."""
    from qgis.core import QgsVectorLayer

    from qgis2matsim.network_edits import apply_reconnect_link

    gpkg = _session_gpkg(tmp_path)
    result = apply_reconnect_link(gpkg, "l1", to_node="n4")
    assert result["link_id"] == "l1"
    assert result["from"] == "n1" and result["to"] == "n4"
    assert result["length"] == "600"
    assert result["ignored"] == []

    layer = QgsVectorLayer(f"{gpkg}|layername=mk_links",
                           "MATSim links", "ogr")
    assert layer.isValid()
    rows = {f["id"]: (f["from_id"], f["to_id"]) for f in layer.getFeatures()}
    assert rows["l1"] == ("n1", "n4")

    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.docs["network"].links["l1"].get("length") == "600"
        entries = sc.journal_report
        assert entries["applied"] == 1
        sc.conn.commit()
    finally:
        sc.close()


# ------------------------------------------------ facilities (F5.2 Camino 2)


def _facilities_layer(gpkg):
    from qgis.core import QgsVectorLayer

    layer = QgsVectorLayer(f"{gpkg}|layername=mk_facilities",
                           "MATSim facilities", "ogr")
    assert layer.isValid()
    return layer


def _facility_rows(layer):
    return {f["id"]: (f["x"], f["y"]) for f in layer.getFeatures()}


def test_registrar_facilities_alta_move_y_baja(tmp_path):
    """La capa «MATSim facilities» entra al flujo de registro: altas,
    movimientos y bajas journalizan y la tabla queda confirmada."""
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY

    from qgis2matsim.mainPlugin import MatsimPlugin

    gpkg = _session_gpkg(tmp_path)
    layer = _facilities_layer(gpkg)
    iface = _Iface(layer)
    plugin = MatsimPlugin(iface)
    plugin._submit_task = _run_task_inline
    try:
        assert layer.startEditing()
        # ALTA: punto nuevo con id/coords explícitos (el autoid de la sesión
        # no corre en este test: el feature viene armado, como tras el
        # autollenado real).
        nueva = QgsFeature(layer.fields())
        nueva.setAttribute("id", "fnew")
        nueva.setAttribute("x", 101.5)
        nueva.setAttribute("y", 202.5)
        nueva.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(101.5, 202.5)))
        assert layer.addFeature(nueva)
        # MOVE: f1 cambia de punto (x/y editados)
        fid_f1 = next(f.id() for f in layer.getFeatures() if f["id"] == "f1")
        fields = layer.fields()
        layer.changeAttributeValue(fid_f1, fields.indexOf("x"), 111.0)
        layer.changeAttributeValue(fid_f1, fields.indexOf("y"), 222.0)
        plugin._register_network_edits()
        assert iface.bar.critical == [], iface.bar.critical
        assert not layer.isEditable()
        rows = _facility_rows(layer)
        assert rows["fnew"] == (101.5, 202.5)
        assert rows["f1"] == (111.0, 222.0)
        assert "fnew" in rows
        # el journal de facilities queda DIFERIDO en edit_session (solo la
        # red se reaplica): la verdad son las entradas y el export.
        import sqlite3 as _sqlite3

        conn = _sqlite3.connect(gpkg)
        journal = conn.execute(
            "SELECT entity_type, entity_id FROM mk_journal"
            " WHERE group_id = 'edit' AND entity_type = 'facility'"
            " ORDER BY gid").fetchall()
        conn.close()
        assert ("facility", "fnew") in journal
        assert ("facility", "f1") in journal
        # BAJA: f2 fuera, con actividad referenciada → aviso en el detalle
        assert layer.startEditing()
        fid_f2 = next(f.id() for f in layer.getFeatures() if f["id"] == "f2")
        layer.deleteFeature(fid_f2)
        plugin._register_network_edits()
        assert iface.bar.critical == [], iface.bar.critical
        assert "f2" not in _facility_rows(layer)
        from matsimkit.cli import main as _cli_main

        out = tmp_path / "out"
        assert _cli_main(["export", "--gpkg", gpkg,
                          "--out-dir", str(out)]) == 0
        facilities = (out / "facilities.xml").read_text(encoding="utf-8")
        assert 'id="fnew"' in facilities
        assert 'id="f2"' not in facilities
        # move_facility conserva el estilo del valor (111.0 float → "111.0")
        assert 'x="111.0"' in facilities
    finally:
        if layer.isEditable():
            layer.rollBack()


def test_registrar_facilities_rechaza_edicion_de_attrs_json(tmp_path):
    """Los cambios de attrs_json (y de otros campos no x/y) se rechazan con
    motivo accionable y NADA se journaliza."""
    from qgis2matsim.mainPlugin import MatsimPlugin

    gpkg = _session_gpkg(tmp_path)
    layer = _facilities_layer(gpkg)
    iface = _Iface(layer)
    plugin = MatsimPlugin(iface)
    plugin._submit_task = _run_task_inline
    try:
        assert layer.startEditing()
        fid = next(f.id() for f in layer.getFeatures() if f["id"] == "f1")
        layer.changeAttributeValue(fid, layer.fields().indexOf("attrs_json"),
                                   '{"otro": "1"}')
        plugin._register_network_edits()
        # sin altas/moves/bajas no hay fallo: el rechazo viaja en el DETALLE
        # del aviso y la capa queda sin confirmar (el usuario corrige).
        assert iface.bar.critical == [], iface.bar.critical
        text = " ".join(iface.bar.warning + iface.bar.success)
        assert "attrs_json" in text
        assert "NADA quedó registrado" in text
        assert layer.isEditable()  # sin confirmar
    finally:
        if layer.isEditable():
            layer.rollBack()


def test_registrar_facilities_cambia_link_id(tmp_path):
    """El ``linkId`` referenciado es editable en la tabla: edit_attr sobre
    el doc facilities journaliza el cambio y el export lo aplica."""
    from qgis2matsim.mainPlugin import MatsimPlugin

    gpkg = _session_gpkg(tmp_path)
    layer = _facilities_layer(gpkg)
    iface = _Iface(layer)
    plugin = MatsimPlugin(iface)
    plugin._submit_task = _run_task_inline
    try:
        assert layer.startEditing()
        fid = next(f.id() for f in layer.getFeatures() if f["id"] == "f1")
        layer.changeAttributeValue(
            fid, layer.fields().indexOf("link_id"), "l2")
        plugin._register_network_edits()
        assert iface.bar.critical == [], iface.bar.critical
        assert not layer.isEditable()
        rows = {f["id"]: f["link_id"] for f in layer.getFeatures()}
        assert rows["f1"] == "l2"
        from matsimkit.cli import main as _cli_main

        out = tmp_path / "out"
        assert _cli_main(["export", "--gpkg", gpkg,
                          "--out-dir", str(out)]) == 0
        facilities = (out / "facilities.xml").read_text(encoding="utf-8")
        assert 'id="f1" x="100.0" y="200.5" linkId="l2"' in facilities
    finally:
        if layer.isEditable():
            layer.rollBack()


def test_registrar_facilities_baja_avisa_referencias(tmp_path):
    """Borrar una facility con actividades de la población que la
    referencian deja el aviso en el detalle del registro."""
    import sqlite3

    from qgis2matsim.mainPlugin import MatsimPlugin

    gpkg = _session_gpkg(tmp_path)
    conn = sqlite3.connect(gpkg)
    with conn:
        conn.execute(
            "INSERT INTO mk_activities (plan_id, type, link_id, facility_id,"
            " x, y) VALUES ('p1', 'home', 'l1', 'f1', 100.0, 200.5)")
    conn.close()
    layer = _facilities_layer(gpkg)
    iface = _Iface(layer)
    plugin = MatsimPlugin(iface)
    plugin._submit_task = _run_task_inline
    try:
        assert layer.startEditing()
        fid = next(f.id() for f in layer.getFeatures() if f["id"] == "f1")
        layer.deleteFeature(fid)
        plugin._register_network_edits()
        assert iface.bar.critical == [], iface.bar.critical
        text = " ".join(iface.bar.warning + iface.bar.success)
        assert "actividad(es) de la población" in text
        assert "f1" not in _facility_rows(layer)
    finally:
        if layer.isEditable():
            layer.rollBack()
