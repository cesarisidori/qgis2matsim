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
    assert statuses["population.xml"] == "verbatim"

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
