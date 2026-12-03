"""R1/R2: con edición, releer produce el mismo modelo + cambios; diff canónico
muestra solo los cambios."""
import json
from pathlib import Path

from matsimkit import Scenario
from matsimkit.io.xmlmini import parse_file, walk


def canonical(tree) -> list:
    """Elemento a elemento con atributos ordenados (R2)."""
    out = []
    for n in walk(tree.root_elem):
        if n.tag == "#root":
            continue
        out.append((n.tag, tuple(sorted(n.attrs.items())),
                    (n.text or "").strip() if isinstance(n.text, str) else None))
    return out


def test_r1_network_editado_y_releido(tmp_path, fx):
    src = fx / "scenario_min"
    sc = Scenario.load(str(src), crs="EPSG:2154")
    assert sc.edit_attr("network", "l1", "length", "250.5")
    out = tmp_path / "out"
    payload = sc.export(str(out))
    statuses = {e["file"]: e["status"] for e in payload["files"]}
    assert statuses["network.xml"] == "reserialized"
    assert statuses["population.xml"] == "verbatim"  # R0: no se normaliza implícitamente

    # releer: mismo modelo + cambios
    sc2 = Scenario.load(str(out), crs="EPSG:2154")
    assert set(sc2.docs["network"].links) == set(sc.docs["network"].links)
    assert sc2.docs["network"].links["l1"].node.attrs["length"] == "250.5"
    assert sc2.docs["network"].links["l2"].node.attrs["length"] == "200.0"


def test_r2_diff_canonico_solo_cambios(tmp_path, fx):
    src = fx / "scenario_min"
    sc = Scenario.load(str(src), crs="EPSG:2154")
    original = canonical(parse_file(str(src / "network.xml")))
    sc.edit_attr("network", "l1", "length", "250.5")
    out = tmp_path / "out"
    sc.export(str(out))
    exported = canonical(parse_file(str(out / "network.xml")))
    assert len(original) == len(exported)
    diffs = [
        (o, e) for o, e in zip(original, exported)
        if (o[0], o[2]) != (e[0], e[2]) or
           sorted(o[1]) != sorted(e[1])
    ]
    # un solo elemento diff: el link l1 con length editado
    assert len(diffs) == 1, diffs
    o, e = diffs[0]
    assert o[0] == e[0] == "link"
    assert dict(e[1])["length"] == "250.5"


def test_r1_comentarios_y_attributes_class_preservados(tmp_path, fx):
    """Ediciones no borran comentarios ni <attribute name class>.decimales intactos."""
    src = fx / "scenario_min"
    sc = Scenario.load(str(src), crs="EPSG:2154")
    sc.edit_attr("network", "l1", "length", "250.5")
    out = tmp_path / "out"
    sc.export(str(out))
    text = (out / "network.xml").read_text()
    assert "<!-- red lineal de 4 nodos -->" in text
    assert 'class="java.lang.Double">123.456' in text
    assert 'freespeed="13.888888888888889"' in text
    assert 'end_time="08:15:00"' in (out / "population.xml").read_text()


def test_r1_facilities_y_config_editados(tmp_path, fx):
    src = fx / "scenario_min"
    sc = Scenario.load(str(src), crs="EPSG:2154")
    assert sc.edit_attr("facilities", "f2", "x", "501.25")
    assert sc.edit_attr("config", "qsim", "param:endTime", "31:45:00")
    out = tmp_path / "out"
    sc.export(str(out))
    sc2 = Scenario.load(str(out), crs="EPSG:2154")
    f2 = next(e for e in sc2.docs["facilities"].facilities if e.id == "f2")
    assert f2.node.attrs["x"] == "501.25"
    assert sc2.docs["config"].param("qsim", "endTime") == "31:45:00"


def test_r1_transitSchedule_editado(tmp_path, fx):
    src = fx / "scenario_min"
    sc = Scenario.load(str(src), crs="EPSG:2154")
    assert sc.edit_attr("transitSchedule", "s2", "name", "nueva parada")
    out = tmp_path / "out"
    sc.export(str(out))
    sc2 = Scenario.load(str(out), crs="EPSG:2154")
    assert sc2.docs["transitSchedule"].stops["s2"].node.attrs["name"] == "nueva parada"


def test_r1_tail_con_ampersand_y_menor_reparsea():
    """Los tails se escapan al serializar: & y < no producen XML malformado."""
    from io import BytesIO

    from matsimkit.io.xmlmini import parse_stream, serialize_doc

    tree = parse_stream(BytesIO(b"<root><a/>uno &amp; dos &lt;tres&gt;</root>"))
    data = serialize_doc(tree)
    assert b"&amp;" in data and b"&lt;" in data
    # el re-parseo devuelve exactamente el mismo texto (R1)
    tree2 = parse_stream(BytesIO(data))
    assert tree2.root_elem.find("a").tail == "uno & dos <tres>"


def test_population_v5_act_en_rows(fx):
    """population_v5.dtd usa <act>: las actividades llegan a population_rows."""
    from matsimkit.io.readers import population_rows

    sc = Scenario.load(str(fx / "population_v5.xml"), crs="EPSG:2154")
    rows = list(population_rows(sc.docs["population"]))
    kinds = [k for k, _ in rows]
    assert kinds.count("person") == 2
    assert kinds.count("plan") == 2
    assert kinds.count("activity") == 4
    assert kinds.count("leg") == 2
    acts = [r for k, r in rows if k == "activity"]
    assert {a["type"] for a in acts} == {"home", "work"}


def test_population_coordenadas_invalidas_no_rompen_load(tmp_path):
    """x inválida, y ausente o sin coordenadas: NaN en la fila, sin abortar load."""
    import math
    import sqlite3

    from matsimkit.io.readers import population_rows

    src = tmp_path / "pop_coords"
    src.mkdir()
    (src / "population.xml").write_text('''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE population SYSTEM "http://www.matsim.org/files/dtd/population_v5.dtd">
<population>
  <person id="p-bad">
    <plan selected="yes"><act type="a-bad" x="abc" y="2"/></plan>
  </person>
  <person id="p-x">
    <plan selected="yes"><act type="a-x" x="1"/></plan>
  </person>
  <person id="p-link">
    <plan selected="yes"><act type="a-link" link="l1"/></plan>
  </person>
  <person id="p-out">
    <plan selected="yes"><act type="a-out" x="100" y="100"/></plan>
  </person>
  <person id="p-in">
    <plan selected="yes"><act type="a-in" x="10" y="20"/></plan>
  </person>
</population>
''')
    gpkg = tmp_path / "pop.gpkg"
    sc = Scenario.load(str(src), out_gpkg=str(gpkg), crs="EPSG:2154")

    rows = list(population_rows(sc.docs["population"]))
    acts = {r["type"]: r for kind, r in rows if kind == "activity"}
    assert set(acts) == {"a-bad", "a-x", "a-link", "a-out", "a-in"}
    assert math.isnan(acts["a-bad"]["x"]) and acts["a-bad"]["y"] == 2.0
    assert acts["a-x"]["x"] == 1.0 and math.isnan(acts["a-x"]["y"])
    assert math.isnan(acts["a-link"]["x"]) and math.isnan(acts["a-link"]["y"])
    assert (acts["a-in"]["x"], acts["a-in"]["y"]) == (10.0, 20.0)

    # ROI: solo personas con ambas coordenadas finitas y dentro del bbox
    roi_persons = [r["id"] for kind, r in
                   population_rows(sc.docs["population"], roi=(5, 5, 15, 25))
                   if kind == "person"]
    assert roi_persons == ["p-in"]

    # mismo filtro por el camino completo de load (ROI + materialización GPKG)
    gpkg_roi = tmp_path / "pop_roi.gpkg"
    Scenario.load(str(src), out_gpkg=str(gpkg_roi), crs="EPSG:2154",
                  roi=(5, 5, 15, 25))
    conn_roi = sqlite3.connect(str(gpkg_roi))
    assert conn_roi.execute("SELECT COUNT(*) FROM mk_persons").fetchone()[0] == 1
    assert conn_roi.execute(
        "SELECT COUNT(*) FROM mk_activities WHERE type='a-in'").fetchone()[0] == 1
    conn_roi.close()

    conn = sqlite3.connect(str(gpkg))
    assert conn.execute("SELECT COUNT(*) FROM mk_activities").fetchone()[0] == 5
    assert conn.execute("SELECT COUNT(*) FROM mk_activities WHERE x IS NULL").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM mk_activities WHERE y IS NULL").fetchone()[0] == 2
    conn.close()
