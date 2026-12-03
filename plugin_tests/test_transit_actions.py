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
        conn.commit()
    finally:
        conn.close()

    links, stops = transit_actions.read_transit_inputs(gpkg)
    panel = transit_panel.TransitPanel(links, stops)
    panel.set_stops(["s1", "s2"])
    summary = transit_actions.write_transit_plan(
        gpkg, panel.plan("L1", "R1"))

    joined = " | ".join(summary["warnings"])
    assert "TransitLine 'L1'" in joined and "NO se actualiza" in joined
    assert "transitRoute 'R1'" in joined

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
