"""Editor de transporte público (Oleada 3): lectura y escritura del GPKG.

Sin PyQGIS: `transit_actions` importa Qt a demanda; `read_transit_inputs` y
`write_transit_plan` se prueban contra un GPKG real de matsimkit. El dock se
cubre en los tests de cableado con `qgis_app`.
"""

import json
import sqlite3
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
for _path in (REPO / "src", REPO / "plugin" / "qgis2matsim"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from matsimkit import Scenario, storage  # noqa: E402
from qgis2matsim import transit_actions, transit_panel  # noqa: E402


def _insert(conn, table, columns, rows):
    placeholders = ", ".join("?" for _ in columns)
    conn.executemany(
        f"INSERT INTO {table}({', '.join(columns)}) VALUES ({placeholders})",
        rows)


@pytest.fixture
def gpkg(tmp_path):
    """Sesión mínima: l1→l2→l3 y dos paradas sobre los extremos."""
    path = tmp_path / "sesion.gpkg"
    conn = storage.init_gpkg(str(path))
    _insert(conn, "mk_links",
            ("id", "from_id", "to_id", "length", "freespeed", "capacity",
             "permlanes", "modes"),
            [("l1", "a", "b", 100.0, 10.0, 3600.0, 1.0, "car"),
             ("l2", "b", "c", 100.0, 10.0, 3600.0, 1.0, "car"),
             ("l3", "c", "d", 100.0, 10.0, 3600.0, 1.0, "car")])
    _insert(conn, "mk_nodes", ("id", "x", "y", "attrs_json"),
            [("a", 0.0, 0.0, "{}"), ("b", 100.0, 0.0, "{}"),
             ("c", 200.0, 0.0, "{}"), ("d", 300.0, 0.0, "{}")])
    _insert(conn, "mk_stops", ("id", "x", "y", "name", "attrs_json"),
            [("s1", 0.0, 0.0, "Origen",
              json.dumps({"linkRefId": "l1"})),
             ("s2", 100.0, 0.0, "Destino",
              json.dumps({"linkRefId": "l3"}))])
    conn.commit()
    conn.close()
    return str(path)


def test_read_transit_inputs_mapea_links_y_stops(gpkg):
    links, stops = transit_actions.read_transit_inputs(gpkg)
    assert [link["id"] for link in links] == ["l1", "l2", "l3"]
    assert stops["s1"]["linkRefId"] == "l1"
    assert stops["s1"]["name"] == "Origen"


def test_write_transit_plan_persiste_linea_ruta_y_salidas(gpkg):
    links, stops = transit_actions.read_transit_inputs(gpkg)
    panel = transit_panel.TransitPanel(links, stops)
    assert panel.set_stops(["s1", "s2"]) == ["l1", "l2", "l3"]
    panel.add_departures("06:00", 10, "07:00")
    plan = panel.plan("L1", "R1", line_name="Línea 1", mode="pt")

    summary = transit_actions.write_transit_plan(gpkg, plan)
    assert summary == {"line_id": "L1", "route_id": "R1",
                       "links": 3, "departures": 6, "warnings": []}

    conn = sqlite3.connect(gpkg)
    try:
        line = conn.execute(
            "SELECT name FROM mk_transit_lines WHERE id='L1'").fetchone()
        route = conn.execute(
            "SELECT line_id, mode, attrs_json FROM mk_transit_routes"
            " WHERE id='R1'").fetchone()
        departures = conn.execute(
            "SELECT COUNT(*) FROM mk_departures WHERE route_id='R1'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert line == ("Línea 1",)
    assert route[0] == "L1" and route[1] == "pt"
    attrs = json.loads(route[2])
    assert attrs["route_links"] == ["l1", "l2", "l3"]
    assert [entry["refId"] for entry in attrs["route_profile"]] == ["s1", "s2"]
    assert departures == 6


def test_write_reemplaza_las_salidas_de_la_ruta(gpkg):
    links, stops = transit_actions.read_transit_inputs(gpkg)
    panel = transit_panel.TransitPanel(links, stops)
    panel.set_stops(["s1", "s2"])
    panel.add_departures("06:00", 10, "07:00")
    transit_actions.write_transit_plan(
        gpkg, panel.plan("L1", "R1"))
    transit_actions.write_transit_plan(
        gpkg, panel.plan("L1", "R1"))
    conn = sqlite3.connect(gpkg)
    try:
        count = conn.execute(
            "SELECT COUNT(*) FROM mk_departures WHERE route_id='R1'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert count == 6  # no se duplican al guardar dos veces


def test_write_transit_plan_crea_tablas_si_faltan(tmp_path):
    path = tmp_path / "vacio.gpkg"
    sqlite3.connect(str(path)).close()
    plan = {
        "transit_line": {"id": "L9", "name": "", "attrs_json": "{}"},
        "transit_route": {"id": "R9", "line_id": "L9", "mode": "pt",
                          "attrs_json": "{}"},
        "departures": [],
        "route_links": ["x"],
        "route_profile": [],
    }
    transit_actions.write_transit_plan(str(path), plan)
    conn = sqlite3.connect(str(path))
    try:
        names = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert {"mk_transit_lines", "mk_transit_routes", "mk_departures"} <= names


def test_write_transit_plan_rechaza_plan_sin_ids(gpkg):
    with pytest.raises(transit_actions.TransitWriteError):
        transit_actions.write_transit_plan(gpkg, {
            "transit_line": {"id": "", "name": ""},
            "transit_route": {"id": "R1"},
        })


def test_write_transit_plan_avisa_al_reutilizar_id_original(tmp_path, gpkg):
    """El merge del export solo añade ids nuevos: reutilizar el id de una
    línea/ruta del transitSchedule ORIGINAL guarda la versión nueva en el
    GPKG pero el XML exportado queda con la original; el guardado avisa."""
    scenario = tmp_path / "escenario"
    scenario.mkdir()
    (scenario / "transit_schedule.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<transitSchedule>\n'
        '  <transitStops/>\n'
        '  <transitLine id="L1" name="original">\n'
        '    <transitRoute id="R1"/>\n'
        '  </transitLine>\n'
        '</transitSchedule>\n', encoding="utf-8")
    conn = sqlite3.connect(gpkg)
    try:
        storage.set_meta(conn, "scenario:src", str(scenario))
        storage.set_meta(conn, "file:transit_schedule.xml:format",
                         "transitSchedule")
        storage.set_meta(conn, "file:transit_schedule.xml:path",
                         str(scenario / "transit_schedule.xml"))
        conn.commit()
    finally:
        conn.close()

    links, stops = transit_actions.read_transit_inputs(gpkg)
    panel = transit_panel.TransitPanel(links, stops)
    panel.set_stops(["s1", "s2"])
    summary = transit_actions.write_transit_plan(
        gpkg, panel.plan("L1", "R1"))

    joined = " | ".join(summary["warnings"])
    assert "TransitLine 'L1'" in joined and "se ACTUALIZA" in joined
    assert "transitRoute 'R1'" in joined and "se ACTUALIZA" in joined

    # Con ids nuevos no hay avisos.
    summary_new = transit_actions.write_transit_plan(
        gpkg, panel.plan("L9", "R9"))
    assert summary_new["warnings"] == []


def test_aviso_reutilizado_requiere_escenario_con_transit(tmp_path, gpkg):
    """GPKG sin ``scenario:src`` apuntando a un transitSchedule legible:
    no hay aviso posible y el guardado sigue funcionando."""
    links, stops = transit_actions.read_transit_inputs(gpkg)
    panel = transit_panel.TransitPanel(links, stops)
    panel.set_stops(["s1", "s2"])
    summary = transit_actions.write_transit_plan(
        gpkg, panel.plan("L1", "R1"))
    assert summary["warnings"] == []


def test_write_dos_lineas_con_la_misma_ruta_no_se_pierden(gpkg):
    """El DTD exige unicidad de transitRoute.id solo DENTRO de la línea:
    guardar L2/R1 no puede borrar L1/R1 ni colgarle las salidas."""
    links, stops = transit_actions.read_transit_inputs(gpkg)
    panel = transit_panel.TransitPanel(links, stops)
    panel.set_stops(["s1", "s2"])
    panel.add_departures("06:00", 30, "07:00")
    transit_actions.write_transit_plan(gpkg, panel.plan("L1", "R1"))
    summary = transit_actions.write_transit_plan(
        gpkg, panel.plan("L2", "R1", line_name="Línea 2"))

    conn = sqlite3.connect(gpkg)
    try:
        lines = {row[0] for row in conn.execute(
            "SELECT line_id FROM mk_transit_routes WHERE id='R1'")}
        per_line = dict(conn.execute(
            "SELECT line_id, COUNT(*) FROM mk_departures WHERE route_id='R1'"
            " GROUP BY line_id").fetchall())
    finally:
        conn.close()
    assert lines == {"L1", "L2"}
    assert per_line == {"L1": 2, "L2": 2}
    joined = " | ".join(summary["warnings"])
    assert "'R1'" in joined and "'L1'" in joined


def test_write_renombra_salidas_repetidas_dentro_de_la_linea(gpkg):
    """departure.id es único por línea: la segunda ruta de la misma línea
    prefija sus ids en vez de romper el DTD al exportar."""
    links, stops = transit_actions.read_transit_inputs(gpkg)
    first = transit_panel.TransitPanel(links, stops)
    first.set_stops(["s1", "s2"])
    first.add_departures("06:00", 30, "07:00")
    transit_actions.write_transit_plan(gpkg, first.plan("L1", "R1"))

    second = transit_panel.TransitPanel(links, stops)
    second.set_stops(["s1", "s2"])
    second.add_departures("06:00", 30, "07:00")  # mismos ids d1, d2
    summary = transit_actions.write_transit_plan(
        gpkg, second.plan("L1", "R2"))

    conn = sqlite3.connect(gpkg)
    try:
        ids = {row[0] for row in conn.execute(
            "SELECT id FROM mk_departures WHERE line_id='L1'")}
    finally:
        conn.close()
    assert ids == {"d1", "d2", "R2_d1", "R2_d2"}
    assert "chocaban" in " | ".join(summary["warnings"])


def test_write_respeta_vehicle_ref_id_de_primer_nivel(gpkg):
    """Las filas planas de `TransitPanel.plan` llevan vehicleRefId de primer
    nivel (además de attrs_json): el volcado no puede perderlo."""
    links, stops = transit_actions.read_transit_inputs(gpkg)
    panel = transit_panel.TransitPanel(links, stops)
    panel.set_stops(["s1", "s2"])
    panel.add_departures("06:00", 60, "07:00")
    plan = panel.plan("L1", "R1")
    plan["departure_attributes"] = []
    plan["departures"][0]["vehicleRefId"] = "veh_manual"

    transit_actions.write_transit_plan(gpkg, plan)

    conn = sqlite3.connect(gpkg)
    try:
        raw = conn.execute(
            "SELECT attrs_json FROM mk_departures"
            " WHERE id='d1' AND route_id='R1'").fetchone()[0]
    finally:
        conn.close()
    assert json.loads(raw)["vehicleRefId"] == "veh_manual"


def test_register_transit_file_anota_path_y_edited_coherentes(tmp_path, gpkg):
    """Sin transitSchedule original, la meta no puede quedar a medias: se
    anotan format/path/edited del archivo que el export creará."""
    scenario = tmp_path / "escenario"
    scenario.mkdir()
    conn = sqlite3.connect(gpkg)
    try:
        storage.set_meta(conn, "scenario:src", str(scenario))
        conn.commit()
    finally:
        conn.close()

    links, stops = transit_actions.read_transit_inputs(gpkg)
    panel = transit_panel.TransitPanel(links, stops)
    panel.set_stops(["s1", "s2"])
    transit_actions.write_transit_plan(gpkg, panel.plan("L1", "R1"))

    conn = sqlite3.connect(gpkg)
    try:
        meta = dict(conn.execute(
            "SELECT key, value FROM mk_scenario_meta"))
    finally:
        conn.close()
    assert meta["file:transitSchedule.xml:format"] == "transitSchedule"
    assert meta["file:transitSchedule.xml:path"] == str(
        scenario / "transitSchedule.xml")
    assert meta["file:transitSchedule.xml:edited"] == "1"


def test_plan_guardado_llega_al_xml_exportado(tmp_path):
    """Ciclo del plugin: sesión importada → editor → export → transitSchedule.

    La línea original (L1/R1) sigue intacta y la nueva (L2/R2) aparece con
    routeProfile/route/departures válidos. Sin PyQGIS: solo matsimkit + las
    funciones puras de `transit_actions`.
    """
    src = REPO / "tests" / "fixtures" / "scenario_min"
    gpkg = tmp_path / "sesion.gpkg"
    imported = Scenario.load(str(src), out_gpkg=str(gpkg), crs="EPSG:2154")
    imported.close()

    links, stops = transit_actions.read_transit_inputs(str(gpkg))
    panel = transit_panel.TransitPanel(links, stops)
    assert panel.set_stops(["s1", "s2", "s3"]) == ["l1", "l2", "l3"]
    panel.add_departures("06:00", 10, "07:00")
    transit_actions.write_transit_plan(
        str(gpkg), panel.plan("L2", "R2", line_name="Línea nueva", mode="pt"))

    conn = storage.open_gpkg(str(gpkg))
    try:
        scenario = Scenario.load(str(src), crs="EPSG:2154", journal=str(gpkg))
        try:
            out = tmp_path / "out"
            payload = scenario.export(str(out), conn=conn)
        finally:
            scenario.close()
    finally:
        conn.close()

    entry = next(e for e in payload["files"]
                 if e["file"] == "transit_schedule.xml")
    assert entry["status"] == "reserialized"
    text = (out / "transit_schedule.xml").read_text(encoding="utf-8")
    assert '<transitLine id="L1" name="linea 1">' in text
    assert '<departure id="d2" departureTime="06:10:00"/>' in text
    assert '<transitLine id="L2" name="Línea nueva">' in text
    assert '<transitRoute id="R2">' in text
    assert '<routeProfile>' in text
    assert '<stop refId="s1" departureOffset="00:00:00"/>' in text
    assert '<link refId="l3"/>' in text
    assert '<departure id="d1" departureTime="06:00:00"/>' in text

    exported = Scenario.load(str(out), crs="EPSG:2154")
    try:
        doc = exported.docs["transitSchedule"]
        assert [line.id for line in doc.lines] == ["L1", "L2"]
        new_routes = [route for _line, route in doc.routes()
                      if route.id == "R2"]
        assert len(new_routes) == 1
        assert len(doc.departures(new_routes[0].node)) == 6
    finally:
        exported.close()


# ------------------------------------------------- dock QGIS (F5.3)
#
# Importan Qt/QGIS dentro de cada test con `importorskip`: en la suite sin
# QGIS el módulo sigue colectando los tests puros de arriba.

class _RecordingBar:
    def __init__(self):
        self.calls = []

    def _push(self, level, title, message):
        self.calls.append((level, f"{title}: {message}"))

    def pushInfo(self, title, message, duration=3):
        self._push("info", title, message)

    def pushSuccess(self, title, message, duration=3):
        self._push("success", title, message)

    def pushWarning(self, title, message, duration=3):
        self._push("warning", title, message)

    def pushCritical(self, title, message, duration=3):
        self._push("critical", title, message)

    def messages(self):
        return " | ".join(text for _level, text in self.calls)


class _IfaceStub:
    def __init__(self, canvas):
        self._canvas = canvas
        self.bar = _RecordingBar()
        self.removed = []

    def mapCanvas(self):
        return self._canvas

    def messageBar(self):
        return self.bar

    def removeDockWidget(self, dock):
        self.removed.append(dock)

    def activeLayer(self):
        return None


class _FakeBand:
    def __init__(self):
        self.reset_calls = 0
        self.geometry = None
        self.layer = None

    def reset(self, *args):
        self.reset_calls += 1
        self.geometry = None
        self.layer = None

    def setToGeometry(self, geometry, layer=None):
        self.geometry = geometry
        self.layer = layer


def _make_dock(qgis_app, gpkg, monkeypatch, band):
    from qgis.gui import QgsMapCanvas

    monkeypatch.setattr(
        transit_actions, "_new_rubber_band", lambda canvas: band)
    canvas = QgsMapCanvas()
    canvas.resize(400, 300)
    iface = _IfaceStub(canvas)
    dock = transit_actions.create_transit_dock(iface, None)
    dock._active_gpkg = lambda: gpkg
    dock.refresh()
    return dock, iface, canvas, band


def test_dock_lista_ordenada_recalcula_ruta_y_longitud(
        qgis_app, gpkg, monkeypatch):
    from qgis.core import QgsPointXY

    band = _FakeBand()
    dock, iface, _canvas, band = _make_dock(qgis_app, gpkg, monkeypatch, band)
    try:
        dock.stopIdEdit.setText("s1")
        dock._add_stop_by_id()
        dock.stopIdEdit.setText("s2")
        dock._add_stop_by_id()

        assert dock._stop_ids_from_view() == ["s1", "s2"]
        assert dock.panel.stop_ids == ["s1", "s2"]
        assert dock.panel.route_links == ["l1", "l2", "l3"]
        assert "Longitud total: 300 m" in dock.lengthLabel.text()
        assert band.geometry is not None

        dock.stopsView.setCurrentRow(1)
        dock._move_selected_stop(-1)
        assert dock._stop_ids_from_view() == ["s2", "s1"]
        # La red es de sentido único: el orden inverso no tiene ruta y el
        # editor lo avisa sin traceback, dejando la lista como la dejó el usuario.
        assert dock.panel.route_links == []
        assert "No se pudo calcular la ruta" in dock.statusLabel.text()

        dock.stopsView.setCurrentRow(1)
        dock._move_selected_stop(-1)
        assert dock._stop_ids_from_view() == ["s1", "s2"]
        assert dock.panel.route_links == ["l1", "l2", "l3"]

        dock.stopsView.setCurrentRow(0)
        dock._remove_selected_stop()
        assert dock._stop_ids_from_view() == ["s2"]
        assert dock.panel.route_links == ["l3"]

        dock._clear_stops()
        assert dock._stop_ids_from_view() == []
        assert dock.panel.route_links == [] and dock.panel.stop_ids == []
        assert band.geometry is None

        # Pegar varios ids (coma/espacio) respeta el orden de la lista.
        dock.stopIdEdit.setText("s1, s2")
        dock._add_stop_by_id()
        assert dock._stop_ids_from_view() == ["s1", "s2"]
        assert dock.panel.route_links == ["l1", "l2", "l3"]
        dock._clear_stops()

        # El clic sobre la misma parada se avisa y no duplica la fila.
        dock._handle_map_click(QgsPointXY(0.0, 0.0))
        dock._handle_map_click(QgsPointXY(0.0, 0.0))
        assert dock._stop_ids_from_view() == ["s1"]
        assert "ya está en la lista" in iface.bar.messages()
    finally:
        dock.cleanup()
        dock.deleteLater()


def test_dock_map_tool_entrega_clic_y_esc_cancela(qgis_app):
    from qgis.core import QgsPointXY, QgsRectangle
    from qgis.gui import QgsMapCanvas
    from qgis.PyQt.QtCore import QPoint, Qt

    from qgis2matsim.transit_stops_tool import TransitStopsTool

    canvas = QgsMapCanvas()
    canvas.resize(400, 300)
    canvas.setExtent(QgsRectangle(-50.0, -50.0, 350.0, 50.0))
    clicks, cancels = [], []
    tool = TransitStopsTool(canvas, clicks.append,
                            lambda: cancels.append(True))

    pixel = canvas.mapSettings().mapToPixel().transform(QgsPointXY(0.0, 0.0))

    class _Click:
        def pos(self):
            return QPoint(int(round(pixel.x())), int(round(pixel.y())))

        def button(self):
            return Qt.MouseButton.LeftButton

    tool.canvasReleaseEvent(_Click())
    assert len(clicks) == 1
    tolerance = 12.0 * canvas.mapSettings().mapUnitsPerPixel()
    assert abs(clicks[0].x()) <= tolerance
    assert abs(clicks[0].y()) <= tolerance

    class _Escape:
        def key(self):
            return Qt.Key.Key_Escape

    tool.keyPressEvent(_Escape())
    assert cancels == [True]


def test_dock_genera_salidas_por_franjas_y_limpia(qgis_app, gpkg, monkeypatch):
    band = _FakeBand()
    dock, iface, _canvas, _band = _make_dock(qgis_app, gpkg, monkeypatch, band)
    try:
        dock.stopIdEdit.setText("s1")
        dock._add_stop_by_id()
        dock.stopIdEdit.setText("s2")
        dock._add_stop_by_id()
        dock.lineIdEdit.setText("L10")
        dock.routeIdEdit.setText("R10")
        dock.bandsView.setRowCount(0)
        dock._add_band_row("06:00", "07:00", 20)
        dock._add_band_row("07:00", "08:00", 30)
        dock.vehicleModeCombo.setCurrentIndex(1)  # autogenerado
        dock._generate_departures()

        assert dock.departuresView.count() == 5
        assert [d["id"] for d in dock.panel.departures] == [
            "L10_R10_1", "L10_R10_2", "L10_R10_3", "L10_R10_4",
            "L10_R10_5"]
        assert dock.panel.departures[0]["vehicleRefId"] == "veh_L10_R10_1"

        dock._clear_departures()
        assert dock.departuresView.count() == 0
        assert dock.panel.departures == []

        # Franja inválida: aviso accionable, sin traceback ni cambio de panel.
        dock.bandsView.setRowCount(0)
        dock._add_band_row("06:00", "07:00", "no-es-numero")
        dock._generate_departures()
        assert "no es un número" in dock.statusLabel.text()
    finally:
        dock.cleanup()
        dock.deleteLater()


def test_dock_guarda_el_plan_como_hoy(qgis_app, gpkg, monkeypatch):
    band = _FakeBand()
    dock, iface, _canvas, _band = _make_dock(qgis_app, gpkg, monkeypatch, band)
    try:
        dock.stopIdEdit.setText("s1")
        dock._add_stop_by_id()
        dock.stopIdEdit.setText("s2")
        dock._add_stop_by_id()
        dock.lineIdEdit.setText("L7")
        dock.routeIdEdit.setText("R7")
        dock.bandsView.setRowCount(0)
        dock._add_band_row("06:00", "08:00", 60)
        dock._generate_departures()
        dock._save()

        conn = sqlite3.connect(gpkg)
        try:
            line = conn.execute(
                "SELECT name FROM mk_transit_lines WHERE id='L7'").fetchone()
            routes = conn.execute(
                "SELECT COUNT(*) FROM mk_transit_routes WHERE id='R7'"
            ).fetchone()[0]
            departures = conn.execute(
                "SELECT COUNT(*) FROM mk_departures WHERE route_id='R7'"
            ).fetchone()[0]
        finally:
            conn.close()
        assert line == ("",)
        assert routes == 1 and departures == 2
        assert "guardadas en el GPKG" in iface.bar.messages()
    finally:
        dock.cleanup()
        dock.deleteLater()


def test_dock_map_tool_activa_anade_por_clic_y_restaura_la_previa(
        qgis_app, gpkg, monkeypatch):
    from qgis.core import QgsPointXY, QgsRectangle
    from qgis.gui import QgsMapToolEmitPoint
    from qgis.PyQt.QtCore import QPoint, Qt

    band = _FakeBand()
    dock, _iface, canvas, _band = _make_dock(
        qgis_app, gpkg, monkeypatch, band)
    try:
        canvas.setExtent(QgsRectangle(-50.0, -50.0, 350.0, 50.0))
        previous = QgsMapToolEmitPoint(canvas)
        canvas.setMapTool(previous)

        dock.addStopButton.setChecked(True)
        assert dock._tool is not None
        assert canvas.mapTool() is dock._tool

        pixel = canvas.mapSettings().mapToPixel().transform(
            QgsPointXY(0.0, 0.0))

        class _Click:
            def pos(self):
                return QPoint(int(round(pixel.x())), int(round(pixel.y())))

            def button(self):
                return Qt.MouseButton.LeftButton

        dock._tool.canvasReleaseEvent(_Click())
        assert dock._stop_ids_from_view() == ["s1"]
        assert dock.panel.route_links == ["l1"]

        class _Escape:
            def key(self):
                return Qt.Key.Key_Escape

        dock._tool.keyPressEvent(_Escape())
        assert canvas.mapTool() is previous
        assert dock.addStopButton.isChecked() is False
    finally:
        dock.cleanup()
        dock.deleteLater()


def test_dock_genera_salidas_invalidas_sin_perder_las_previas(
        qgis_app, gpkg, monkeypatch):
    """Antes se limpiaba antes de validar: una franja inválida borraba las
    salidas ya generadas."""
    band = _FakeBand()
    dock, iface, _canvas, _band = _make_dock(qgis_app, gpkg, monkeypatch, band)
    try:
        dock.stopIdEdit.setText("s1, s2")
        dock._add_stop_by_id()
        dock.lineIdEdit.setText("L10")
        dock.routeIdEdit.setText("R10")
        dock.bandsView.setRowCount(0)
        dock._add_band_row("06:00", "07:00", 30)
        dock._generate_departures()
        previous = dock.panel.departures
        assert [d["id"] for d in previous] == ["d1", "d2"]

        dock.bandsView.setRowCount(0)
        dock._add_band_row("08:00", "07:00", 10)  # franja sin duración
        dock._generate_departures()

        assert dock.panel.departures == previous
        assert dock.departuresView.count() == 2
        assert "No se pudieron generar las salidas" in dock.statusLabel.text()
    finally:
        dock.cleanup()
        dock.deleteLater()


def test_dock_pasa_el_crs_de_la_sesion_al_rubber_band(
        qgis_app, gpkg, monkeypatch):
    from qgis.core import QgsCoordinateReferenceSystem

    band = _FakeBand()
    dock, _iface, _canvas, band = _make_dock(qgis_app, gpkg, monkeypatch, band)
    crs = QgsCoordinateReferenceSystem("EPSG:2154")
    monkeypatch.setattr(dock, "_session_crs", lambda: crs)
    try:
        dock.stopIdEdit.setText("s1, s2")
        dock._add_stop_by_id()
        assert band.geometry is not None
        assert band.layer is crs
    finally:
        dock.cleanup()
        dock.deleteLater()


def test_dock_no_pisa_una_herramienta_cambiada_a_mano(
        qgis_app, gpkg, monkeypatch):
    from qgis.gui import QgsMapToolEmitPoint

    band = _FakeBand()
    dock, _iface, canvas, _band = _make_dock(qgis_app, gpkg, monkeypatch, band)
    try:
        dock.addStopButton.setChecked(True)
        manual = QgsMapToolEmitPoint(canvas)
        canvas.setMapTool(manual)

        dock.addStopButton.setChecked(False)

        assert canvas.mapTool() is manual
        assert dock._tool is None
        assert dock.addStopButton.isChecked() is False
    finally:
        dock.cleanup()
        dock.deleteLater()


def test_dock_reactiva_su_tool_si_el_canvas_cambio(
        qgis_app, gpkg, monkeypatch):
    """Botón «on» con la tool desactivada por un cambio manual: reactivarla."""
    from qgis.gui import QgsMapToolEmitPoint

    band = _FakeBand()
    dock, _iface, canvas, _band = _make_dock(qgis_app, gpkg, monkeypatch, band)
    try:
        dock.addStopButton.setChecked(True)
        tool = dock._tool
        canvas.setMapTool(QgsMapToolEmitPoint(canvas))

        dock._activate_stop_tool()

        assert canvas.mapTool() is tool
        assert dock.addStopButton.isChecked() is True
    finally:
        dock.cleanup()
        dock.deleteLater()


def test_stops_tool_entrega_el_clic_en_el_crs_objetivo(qgis_app):
    from qgis.core import (QgsCoordinateReferenceSystem,
                           QgsCoordinateTransform, QgsPointXY, QgsProject,
                           QgsRectangle)
    from qgis.gui import QgsMapCanvas
    from qgis.PyQt.QtCore import QPoint, Qt

    from qgis2matsim.transit_stops_tool import TransitStopsTool

    canvas = QgsMapCanvas()
    canvas.resize(400, 300)
    canvas.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:2154"))
    canvas.setExtent(QgsRectangle(649000.0, 6861000.0,
                                  651000.0, 6863000.0))
    clicks = []
    tool = TransitStopsTool(
        canvas, clicks.append, lambda: None,
        QgsCoordinateReferenceSystem("EPSG:4326"))

    map_point = QgsPointXY(650000.0, 6862000.0)
    pixel = canvas.mapSettings().mapToPixel().transform(map_point)

    class _Click:
        def pos(self):
            return QPoint(int(round(pixel.x())), int(round(pixel.y())))

        def button(self):
            return Qt.MouseButton.LeftButton

    tool.canvasReleaseEvent(_Click())
    expected = QgsCoordinateTransform(
        QgsCoordinateReferenceSystem("EPSG:2154"),
        QgsCoordinateReferenceSystem("EPSG:4326"),
        QgsProject.instance()).transform(map_point)
    assert len(clicks) == 1
    assert abs(clicks[0].x() - expected.x()) < 1e-6
    assert abs(clicks[0].y() - expected.y()) < 1e-6


def test_close_transit_editor_suelta_la_tool_activa(qgis_app, gpkg,
                                                    monkeypatch):
    from qgis.gui import QgsMapToolEmitPoint

    band = _FakeBand()
    dock, iface, canvas, _band = _make_dock(qgis_app, gpkg, monkeypatch, band)
    previous = QgsMapToolEmitPoint(canvas)
    canvas.setMapTool(previous)
    dock.addStopButton.setChecked(True)

    class _Actions(transit_actions.TransitActions):
        pass

    actions = _Actions()
    actions.iface = iface
    actions.transit_dock = dock
    actions._close_transit_editor()

    assert actions.transit_dock is None
    assert dock._tool is None
    assert canvas.mapTool() is previous
    assert iface.removed == [dock]


def test_close_transit_editor_retira_el_dock_aunque_falle_cleanup(qgis_app):
    class _FailingDock:
        def __init__(self):
            self.deleted = False

        def cleanup(self):
            raise RuntimeError("cleanup roto")

        def deleteLater(self):
            self.deleted = True

    class _Actions(transit_actions.TransitActions):
        pass

    iface = _IfaceStub(None)
    dock = _FailingDock()
    actions = _Actions()
    actions.iface = iface
    actions.transit_dock = dock

    actions._close_transit_editor()

    assert dock.deleted is True
    assert iface.removed == [dock]
    assert actions.transit_dock is None


def test_dock_conserva_la_ruta_si_un_link_no_declara_length(
        qgis_app, gpkg, monkeypatch):
    conn = sqlite3.connect(gpkg)
    try:
        conn.execute("UPDATE mk_links SET length=NULL WHERE id='l2'")
        conn.commit()
    finally:
        conn.close()

    band = _FakeBand()
    dock, iface, _canvas, band = _make_dock(qgis_app, gpkg, monkeypatch, band)
    try:
        dock.stopIdEdit.setText("s1, s2")
        dock._add_stop_by_id()

        assert dock.panel.route_links == ["l1", "l2", "l3"]
        assert band.geometry is not None
        assert "Longitud desconocida" in dock.lengthLabel.text()
        assert "longitud desconocida" in dock.statusLabel.text()
        assert "se conserva" in iface.bar.messages()
    finally:
        dock.cleanup()
        dock.deleteLater()


def test_aviso_original_solo_lee_el_transit_schedule_registrado(
        tmp_path, gpkg):
    """No se re-parsea el escenario: un transitSchedule del directorio que no
    está registrado en mk_scenario_meta no produce avisos."""
    scenario = tmp_path / "escenario"
    scenario.mkdir()
    (scenario / "otro_transit.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<transitSchedule><transitStops/>\n'
        '  <transitLine id="L1"><transitRoute id="R1"/></transitLine>\n'
        '</transitSchedule>\n', encoding="utf-8")
    conn = sqlite3.connect(gpkg)
    try:
        storage.set_meta(conn, "scenario:src", str(scenario))
        conn.commit()
    finally:
        conn.close()

    links, stops = transit_actions.read_transit_inputs(gpkg)
    panel = transit_panel.TransitPanel(links, stops)
    panel.set_stops(["s1", "s2"])
    summary = transit_actions.write_transit_plan(
        gpkg, panel.plan("L1", "R1"))
    assert summary["warnings"] == []
