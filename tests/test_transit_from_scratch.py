"""Export de transporte público DESDE CERO (proyecto sin transitSchedule).

Un proyecto creado con `matsimkit.project_setup` no trae ``transitSchedule``:
el editor guarda líneas/rutas/salidas en ``mk_transit_*`` y las paradas en
``mk_stops``. El export debe crear un ``transitSchedule.xml`` válido con
``<transitStops>`` (linkRefId/coordenadas) + la línea/ruta/departures nuevas,
y el resultado debe parsearse con el lector de matsimkit.
"""

import json
import sqlite3
from pathlib import Path

import pytest

from matsimkit import Scenario, project_setup, storage
from matsimkit.io import load_file
from qgis2matsim import transit_actions, transit_panel

WKT_2154 = (
    'PROJCS["RGF93 / Lambert-93",GEOGCS["RGF93",'
    'DATUM["Reseau_Geodesique_Francais_1993",'
    'SPHEROID["GRS 1980",6378137,298.257222101,'
    'AUTHORITY["EPSG","7019"]],AUTHORITY["EPSG","6171"]],'
    'PRIMEM["Greenwich",0,AUTHORITY["EPSG","8901"]],'
    'UNIT["degree",0.0174532925199433,AUTHORITY["EPSG","9122"]],'
    'AUTHORITY["EPSG","4326"]],UNIT["metre",1,'
    'AUTHORITY["EPSG","9001"]],'
    'AUTHORITY["EPSG","2154"]]'
)


def _insert(conn, table, columns, rows):
    placeholders = ", ".join("?" for _ in columns)
    conn.executemany(
        f"INSERT INTO {table}({', '.join(columns)}) VALUES ({placeholders})",
        rows)


@pytest.fixture
def project(tmp_path):
    """Proyecto nuevo (config/network/plans) + red y paradas en el GPKG."""
    paths = project_setup.create_project(
        tmp_path, "Demo", "EPSG:2154", crs_wkt=WKT_2154)
    conn = storage.open_gpkg(paths.gpkg_path)
    try:
        _insert(conn, "mk_nodes", ("id", "x", "y", "attrs_json"),
                [("n1", 0.0, 0.0, "{}"), ("n2", 100.0, 0.0, "{}"),
                 ("n3", 200.0, 0.0, "{}"), ("n4", 300.0, 0.0, "{}")])
        _insert(conn, "mk_links",
                ("id", "from_id", "to_id", "length", "freespeed", "capacity",
                 "permlanes", "modes", "attrs_json"),
                [("l1", "n1", "n2", 100.0, 10.0, 3600.0, 1.0, "car", "{}"),
                 ("l2", "n2", "n3", 100.0, 10.0, 3600.0, 1.0, "car", "{}"),
                 ("l3", "n3", "n4", 100.0, 10.0, 3600.0, 1.0, "car", "{}")])
        _insert(conn, "mk_stops", ("id", "x", "y", "name", "attrs_json"),
                [("s1", 0.0, 0.0, "Origen", '{"linkRefId": "l1"}'),
                 ("s2", 150.0, 0.0, "Intermedia", '{"linkRefId": "l2"}'),
                 ("s3", 300.0, 0.0, "Destino", '{"linkRefId": "l3"}')])
        conn.commit()
    finally:
        conn.close()
    return paths


def _export(project, out_dir, formats=None):
    conn = storage.open_gpkg(project.gpkg_path)
    try:
        scenario = Scenario.load(
            project.project_dir, crs="EPSG:2154", journal=project.gpkg_path)
        try:
            return scenario.export(str(out_dir), formats=formats, conn=conn)
        finally:
            scenario.close()
    finally:
        conn.close()


def _save_plan(project):
    links, stops = transit_actions.read_transit_inputs(project.gpkg_path)
    panel = transit_panel.TransitPanel(links, stops)
    assert panel.set_stops(["s1", "s2", "s3"]) == ["l1", "l2", "l3"]
    panel.add_departures_bands(
        [("06:00", "07:00", 20), ("07:00", "08:00", 30)],
        id_prefix="L10_R10_", vehicle_id_scheme="auto")
    return transit_actions.write_transit_plan(
        project.gpkg_path,
        panel.plan("L10", "R10", line_name="Línea 10", mode="pt"))


def test_export_crea_transit_schedule_valido_desde_cero(project, tmp_path):
    _save_plan(project)

    from qgis2matsim.export_logic import read_gpkg_formats

    assert "transitSchedule" in read_gpkg_formats(project.gpkg_path)

    out = tmp_path / "out"
    payload = _export(project, out)
    entry = next(e for e in payload["files"]
                 if e["file"] == "transitSchedule.xml")
    assert entry["status"] == "reserialized"

    path = out / "transitSchedule.xml"
    assert path.is_file()
    doc = load_file(str(path))
    assert doc.format == "transitSchedule"
    assert set(doc.stops) == {"s1", "s2", "s3"}
    assert doc.stops["s1"].node.get("linkRefId") == "l1"
    assert float(doc.stops["s1"].node.get("x")) == 0.0
    assert [line.id for line in doc.lines] == ["L10"]

    (line, route), = doc.routes()
    assert line.id == "L10" and route.id == "R10"
    route_node = route.node
    assert route_node.get("id") == "R10"
    links_out = [node.get("refId")
                 for node in route_node.find("route").find_all("link")]
    assert links_out == ["l1", "l2", "l3"]
    profile = [(node.get("refId"), node.get("departureOffset"))
               for node in route_node.find("routeProfile").find_all("stop")]
    assert profile == [("s1", "00:00:00"), ("s2", "00:00:10"),
                       ("s3", "00:00:20")]

    departures = doc.departures(route_node)
    times = [dep.node.get("departureTime") for dep in departures]
    assert times == ["06:00:00", "06:20:00", "06:40:00",
                     "07:00:00", "07:30:00"]
    assert times == sorted(set(times))
    assert [dep.node.get("vehicleRefId") for dep in departures] == [
        f"veh_L10_R10_{index}" for index in range(1, 6)]


def test_export_route_profile_ultima_parada_con_arrival_offset(project, tmp_path):
    """MATSim exige arrivalOffset en la última parada del routeProfile: sin
    él el validador oficial marca «The last stop does not contain any
    arrival offset». El plan nuevo lo emite y, para un plan LEGACY guardado
    sin el atributo, el export lo añade igual a su departureOffset."""
    _save_plan(project)
    out = tmp_path / "out"
    payload = _export(project, out)
    doc = load_file(str(out / "transitSchedule.xml"))
    route_node = next(
        route for _, route in doc.routes() if route.id == "R10")
    stops = route_node.node.find("routeProfile").find_all("stop")
    assert [s.get("arrivalOffset") for s in stops] == [
        None, None, "00:00:20"]

    # plan LEGACY: attrs guardados SIN arrivalOffset (transit_merge repone).
    import json as _json
    conn = storage.open_gpkg(project.gpkg_path)
    try:
        attrs = _json.loads(conn.execute(
            "SELECT attrs_json FROM mk_transit_routes WHERE id='R10'"
        ).fetchone()[0])
        for entry in attrs["route_profile"]:
            entry.pop("arrivalOffset", None)
        conn.execute(
            "UPDATE mk_transit_routes SET attrs_json=? WHERE id='R10'",
            (_json.dumps(attrs, ensure_ascii=False),))
        conn.commit()
    finally:
        conn.close()
    out_legacy = tmp_path / "legacy"
    _export(project, out_legacy)
    doc_legacy = load_file(str(out_legacy / "transitSchedule.xml"))
    stops_legacy = next(
        route for _, route in doc_legacy.routes()
        if route.id == "R10").node.find("routeProfile").find_all("stop")
    assert [(s.get("departureOffset"), s.get("arrivalOffset"))
            for s in stops_legacy] == [
        ("00:00:00", None), ("00:00:10", None), ("00:00:20", "00:00:20")]


def test_export_filtrado_a_transit_schedule_crea_el_archivo(project, tmp_path):
    _save_plan(project)
    out = tmp_path / "solo_transit"
    payload = _export(project, out, formats=["transitSchedule"])
    entry = next(e for e in payload["files"]
                 if e["file"] == "transitSchedule.xml")
    assert entry["status"] == "reserialized"
    doc = load_file(str(out / "transitSchedule.xml"))
    assert [line.id for line in doc.lines] == ["L10"]
    assert set(doc.stops) == {"s1", "s2", "s3"}


def test_export_anade_paradas_nuevas_sin_tocar_el_schedule_original(
        tmp_path):
    src = (Path(__file__).resolve().parents[1]
           / "tests" / "fixtures" / "scenario_min")
    gpkg = tmp_path / "sesion.gpkg"
    imported = Scenario.load(str(src), out_gpkg=str(gpkg), crs="EPSG:2154")
    imported.close()

    conn = sqlite3.connect(str(gpkg))
    try:
        conn.execute(
            "INSERT INTO mk_stops(id, x, y, name, attrs_json)"
            " VALUES (?, ?, ?, ?, ?)",
            ("s9", 400.0, 0.0, "Nueva",
             '{"linkRefId": "l3"}'))
        conn.commit()
    finally:
        conn.close()

    out = tmp_path / "out"
    conn = storage.open_gpkg(str(gpkg))
    try:
        scenario = Scenario.load(str(src), crs="EPSG:2154", journal=str(gpkg))
        try:
            payload = scenario.export(str(out), conn=conn)
        finally:
            scenario.close()
    finally:
        conn.close()
    assert any(e["file"] == "transit_schedule.xml"
               and e["status"] == "reserialized" for e in payload["files"])
    doc = load_file(str(out / "transit_schedule.xml"))
    assert {stop_id for stop_id in doc.stops} == {"s1", "s2", "s3", "s9"}
    assert doc.stops["s9"].node.get("linkRefId") == "l3"
    assert doc.stops["s1"].node.get("isBlocking") == "false"  # original intacta


def _save_plan_sin_salidas(project, line_id="L20", route_id="R20", *,
                           mode="pt", attrs=None):
    links, stops = transit_actions.read_transit_inputs(project.gpkg_path)
    panel = transit_panel.TransitPanel(links, stops)
    assert panel.set_stops(["s1", "s2", "s3"]) == ["l1", "l2", "l3"]
    return transit_actions.write_transit_plan(
        project.gpkg_path,
        panel.plan(line_id, route_id, line_name="Sin salidas", mode=mode,
                   attrs=attrs))


def test_ruta_sin_salidas_exporta_los_hijos_obligatorios_del_dtd(
        project, tmp_path):
    """transitRoute exige transportMode/routeProfile/departures (vacíos
    válidos): sin <departures> MATSim rechaza el archivo."""
    _save_plan_sin_salidas(project, mode="",
                           attrs={"operador": "X"})

    out = tmp_path / "out"
    _export(project, out)
    path = out / "transitSchedule.xml"
    text = path.read_text(encoding="utf-8")
    assert "<transportMode>pt</transportMode>" in text
    assert "<routeProfile>" in text
    assert "<departures/>" in text
    assert '<attribute name="operador" class="java.lang.String">X</attribute>' \
        in text

    doc = load_file(str(path))
    (line, route), = doc.routes()
    assert line.id == "L20" and route.id == "R20"
    mode_node = route.node.find("transportMode")
    profile_node = route.node.find("routeProfile")
    departures_node = route.node.find("departures")
    assert mode_node is not None and (mode_node.text or "").strip() == "pt"
    assert profile_node is not None
    assert departures_node is not None
    assert doc.departures(route.node) == []


def test_dos_lineas_con_la_misma_ruta_id_exportan_ambas(project, tmp_path):
    """transitRoute.id es único por línea: L10/R10 y L20/R10 conviven y cada
    una conserva sus propias salidas."""
    links, stops = transit_actions.read_transit_inputs(project.gpkg_path)
    panel = transit_panel.TransitPanel(links, stops)
    assert panel.set_stops(["s1", "s2", "s3"]) == ["l1", "l2", "l3"]
    panel.add_departures_bands(
        [("06:00", "07:00", 20)], id_prefix="L10_R10_")
    transit_actions.write_transit_plan(
        project.gpkg_path, panel.plan("L10", "R10"))

    panel.clear_departures()
    panel.add_departures_bands(
        [("06:00", "07:00", 30)], id_prefix="L20_R10_")
    transit_actions.write_transit_plan(
        project.gpkg_path, panel.plan("L20", "R10"))

    out = tmp_path / "out"
    _export(project, out)
    doc = load_file(str(out / "transitSchedule.xml"))
    assert [line.id for line in doc.lines] == ["L10", "L20"]
    by_line = {
        line.id: [dep.node.get("id") for dep in doc.departures(route.node)]
        for line, route in doc.routes() if route.id == "R10"}
    assert set(by_line) == {"L10", "L20"}
    assert by_line["L10"] == ["L10_R10_1", "L10_R10_2", "L10_R10_3"]
    assert by_line["L20"] == ["L20_R10_1", "L20_R10_2"]


def test_reexport_sin_ediciones_mantiene_r0(tmp_path):
    """Sin filas nuevas el merge no toca el árbol: passthrough byte a byte,
    también en el segundo export."""
    src = (Path(__file__).resolve().parents[1]
           / "tests" / "fixtures" / "scenario_min")
    gpkg = tmp_path / "sesion.gpkg"
    imported = Scenario.load(str(src), out_gpkg=str(gpkg), crs="EPSG:2154")
    imported.close()
    original = (src / "transit_schedule.xml").read_bytes()

    for name in ("out1", "out2"):
        out = tmp_path / name
        conn = storage.open_gpkg(str(gpkg))
        try:
            scenario = Scenario.load(
                str(src), crs="EPSG:2154", journal=str(gpkg))
            try:
                payload = scenario.export(str(out), conn=conn)
            finally:
                scenario.close()
        finally:
            conn.close()
        entry = next(e for e in payload["files"]
                     if e["file"] == "transit_schedule.xml")
        assert entry["status"] == "verbatim"
        assert (out / "transit_schedule.xml").read_bytes() == original


def test_guardar_dos_veces_y_exportar_no_duplica_salidas(project, tmp_path):
    _save_plan(project)
    _save_plan(project)

    out1 = tmp_path / "out1"
    out2 = tmp_path / "out2"
    _export(project, out1)
    _export(project, out2)
    doc1 = load_file(str(out1 / "transitSchedule.xml"))
    doc2 = load_file(str(out2 / "transitSchedule.xml"))
    (line, route), = doc1.routes()
    ids1 = [dep.node.get("id") for dep in doc1.departures(route.node)]
    ids2 = [dep.node.get("id") for dep in doc2.departures(route.node)]
    assert ids1 == ids2
    assert len(ids1) == len(set(ids1)) == 5


def test_stop_nuevo_con_attrs_extra_usa_attributes_con_class(project, tmp_path):
    """El DTD de stopFacility no admite atributos libres: los extras van al
    hijo <attributes> con class, y los declarados quedan como atributos."""
    conn = sqlite3.connect(str(project.gpkg_path))
    try:
        conn.execute(
            "INSERT INTO mk_stops(id, x, y, name, attrs_json)"
            " VALUES (?, ?, ?, ?, ?)",
            ("s9", 400.0, 0.0, "Nueva",
             '{"linkRefId": "l3", "custom": "valor", "isBlocking": "false"}'))
        conn.commit()
    finally:
        conn.close()

    _save_plan(project)
    out = tmp_path / "out"
    _export(project, out)
    doc = load_file(str(out / "transitSchedule.xml"))
    node = doc.stops["s9"].node
    assert node.get("custom") is None
    assert node.get("isBlocking") == "false"
    attribute = node.find("attributes").find("attribute")
    assert attribute.get("name") == "custom"
    assert attribute.get("class") == "java.lang.String"
    assert attribute.text == "valor"


def test_stop_nuevo_sin_xy_falla_accionable(project, tmp_path):
    conn = sqlite3.connect(str(project.gpkg_path))
    try:
        conn.execute(
            "INSERT INTO mk_stops(id, x, y, name, attrs_json)"
            " VALUES (?, NULL, NULL, ?, ?)",
            ("s9", "Sin coordenadas", '{"linkRefId": "l3"}'))
        conn.commit()
    finally:
        conn.close()

    _save_plan(project)
    with pytest.raises(ValueError, match="no declara 'x'"):
        _export(project, tmp_path / "out")


def test_transit_stops_se_inserta_respetando_el_orden_del_dtd(tmp_path):
    """(attributes?, transitStops?, minimalTransferTimes?, transitLine*)."""
    from matsimkit.io import load_file
    from matsimkit.transit_merge import _merge_stops

    path = tmp_path / "schedule.xml"
    path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<transitSchedule>\n'
        '  <attributes>\n'
        '    <attribute name="op" class="java.lang.String">X</attribute>\n'
        '  </attributes>\n'
        '  <minimalTransferTimes/>\n'
        '  <transitLine id="L1">\n'
        '    <transitRoute id="R1">\n'
        '      <transportMode>pt</transportMode>\n'
        '      <routeProfile/>\n'
        '      <route/>\n'
        '      <departures/>\n'
        '    </transitRoute>\n'
        '  </transitLine>\n'
        '</transitSchedule>\n', encoding="utf-8")
    doc = load_file(str(path))

    assert _merge_stops(doc, [{"id": " s1 ", "x": 1.0, "y": 2.0,
                               "name": "", "attrs_json": "{}"}])
    assert [child.tag for child in doc.root.children] == [
        "attributes", "transitStops", "minimalTransferTimes", "transitLine"]
    assert "s1" in doc.stops
    # Comparación sin espacios: la misma parada no se duplica.
    assert _merge_stops(doc, [{"id": "s1", "x": 1.0, "y": 2.0,
                               "name": "", "attrs_json": "{}"}]) is False


def test_rutas_huerfanas_no_crean_un_transit_schedule(tmp_path):
    from matsimkit.transit_merge import build_transit_schedule_doc

    path = tmp_path / "sesion.gpkg"
    conn = storage.init_gpkg(str(path))
    try:
        conn.execute(
            "INSERT INTO mk_transit_lines(id, name, attrs_json)"
            " VALUES ('L1', 'Línea', '{}')")
        conn.execute(
            "INSERT INTO mk_transit_routes(id, line_id, mode, attrs_json)"
            " VALUES ('R1', 'LX', 'pt', '{}')")
        conn.commit()
        assert build_transit_schedule_doc(conn) is None
    finally:
        conn.close()
def _import_scenario_min(tmp_path):
    """Escenario con transitSchedule original importado a un GPKG de sesión."""
    src = (Path(__file__).resolve().parents[1]
           / "tests" / "fixtures" / "scenario_min")
    gpkg = tmp_path / "sesion.gpkg"
    imported = Scenario.load(str(src), out_gpkg=str(gpkg), crs="EPSG:2154")
    imported.close()
    return src, gpkg


def _edit_existing_route(gpkg, *, line_id="L1", route_id="R1",
                         line_name="linea 1 editada"):
    """Guarda una versión editada de la ruta existente vía el editor real."""
    links, stops = transit_actions.read_transit_inputs(gpkg)
    panel = transit_panel.TransitPanel(links, stops)
    assert panel.set_stops(["s1", "s2", "s3"]) == ["l1", "l2", "l3"]
    panel.add_departures_bands(
        [("06:00", "07:00", 20)], id_prefix="L1_R1_", vehicle_id_scheme="auto")
    return transit_actions.write_transit_plan(
        gpkg, panel.plan(line_id, route_id, line_name=line_name))


def _export_imported(src, gpkg, out_dir):
    conn = storage.open_gpkg(str(gpkg))
    try:
        scenario = Scenario.load(str(src), crs="EPSG:2154", journal=str(gpkg))
        try:
            return scenario.export(str(out_dir), conn=conn)
        finally:
            scenario.close()
    finally:
        conn.close()


def test_ruta_existente_editada_se_actualiza_en_el_export(tmp_path):
    """Merge de existentes: la ruta con autoría del editor reemplaza a la
    original (profile/horarios/salidas, incluidas bajas) sin duplicar."""
    src, gpkg = _import_scenario_min(tmp_path)
    summary = _edit_existing_route(gpkg)
    assert summary["warnings"], "el editor avisa que la línea ya existe"

    out = tmp_path / "out"
    _export_imported(src, gpkg, out)
    path = out / "transit_schedule.xml"
    doc = load_file(str(path))
    assert [line.id for line in doc.lines] == ["L1"]
    line = doc.lines[0]
    assert line.node.get("name") == "linea 1 editada"
    routes = list(line.node.find_all("transitRoute"))
    assert [r.get("id") for r in routes] == ["R1"]  # sin duplicados
    route_node = routes[0]
    # el esperado sale de la fila que el editor guardó (offsets calculados
    # por el panel sobre la red), no de constantes del test
    conn = sqlite3.connect(str(gpkg))
    try:
        (attrs_raw,) = conn.execute(
            "SELECT attrs_json FROM mk_transit_routes WHERE id='R1'").fetchone()
    finally:
        conn.close()
    expected = [(e["refId"], e["departureOffset"])
                for e in json.loads(attrs_raw)["route_profile"]]
    profile = [(n.get("refId"), n.get("departureOffset"))
               for n in route_node.find("routeProfile").find_all("stop")]
    assert profile == expected
    departures = doc.departures(route_node)
    assert [d.node.get("departureTime") for d in departures] == [
        "06:00:00", "06:20:00", "06:40:00"]
    assert [d.node.get("id") for d in departures] == [
        "L1_R1_1", "L1_R1_2", "L1_R1_3"]
    # las salidas originales d1/d2 desaparecen (bajas propagadas desde GPKG)
    assert {d.node.get("id") for d in departures}.isdisjoint({"d1", "d2"})

    # re-export: el merge es no-op, bytes idénticos (idempotencia R0-R2)
    out2 = tmp_path / "out2"
    _export_imported(src, gpkg, out2)
    assert (out2 / "transit_schedule.xml").read_bytes() == path.read_bytes()

    # baja posterior de una salida en el editor (GPKG) se propaga al XML
    conn = sqlite3.connect(str(gpkg))
    try:
        conn.execute(
            "DELETE FROM mk_departures WHERE id='L1_R1_3'")
        conn.commit()
    finally:
        conn.close()
    out3 = tmp_path / "out3"
    _export_imported(src, gpkg, out3)
    doc3 = load_file(str(out3 / "transit_schedule.xml"))
    route3 = next(route for _, route in doc3.routes() if route.id == "R1")
    assert [d.node.get("id") for d in doc3.departures(route3.node)] == [
        "L1_R1_1", "L1_R1_2"]


def test_ruta_importada_sin_edicion_del_editor_queda_intacta(tmp_path):
    """Una ruta del XML sin attrs_json.route_profile NO se toca: solo se
    añaden salidas ausentes (comportamiento previo, sin regresiones)."""
    src, gpkg = _import_scenario_min(tmp_path)
    conn = sqlite3.connect(str(gpkg))
    try:
        conn.execute(
            "INSERT INTO mk_departures(id, route_id, line_id, "
            "departure_time, attrs_json) VALUES ('d9', 'R1', 'L1',"
            " '07:00:00', '{}')")
        conn.commit()
    finally:
        conn.close()
    out = tmp_path / "out"
    _export_imported(src, gpkg, out)
    doc = load_file(str(out / "transit_schedule.xml"))
    line = next(line for line in doc.lines if line.id == "L1")
    assert line.node.get("name") == "linea 1"  # original intacta
    route_node = next(r for r in line.node.find_all("transitRoute")
                      if r.get("id") == "R1")
    profile = [n.get("departureOffset")
               for n in route_node.find("routeProfile").find_all("stop")]
    assert profile == ["00:00:00", "00:02:00", "00:05:00"]  # original intacta
    times = [d.node.get("departureTime")
             for d in doc.departures(route_node)]
    assert times == ["06:00:00", "06:10:00", "07:00:00"]
    assert [d.node.get("id") for d in doc.departures(route_node)] == [
        "d1", "d2", "d9"]


def test_parada_existente_actualiza_atributos_del_gpkg(tmp_path):
    """mk_stops manda para los atributos que declara; los extras del XML
    original (isBlocking) no se tocan."""
    src, gpkg = _import_scenario_min(tmp_path)
    conn = sqlite3.connect(str(gpkg))
    try:
        conn.execute(
            "UPDATE mk_stops SET y=205.5, name='Origen movida' WHERE id='s1'")
        conn.commit()
    finally:
        conn.close()
    out = tmp_path / "out"
    _export_imported(src, gpkg, out)
    doc = load_file(str(out / "transit_schedule.xml"))
    node = doc.stops["s1"].node
    assert node.get("y") == "205.5"
    assert node.get("name") == "Origen movida"
    assert node.get("isBlocking") == "false"  # extra del original intacto
    assert node.get("linkRefId") == "l1"
