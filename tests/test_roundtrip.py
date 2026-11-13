"""R0: export sin edición ⇒ sha256 idénticos para todos los archivos (incl .gz/.zst)."""
import hashlib
import json
import os

from matsimkit import Scenario


def sha(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def test_r0_scenario_min(tmp_path, fx):
    src = fx / "scenario_min"
    sc = Scenario.load(str(src), crs="EPSG:2154")
    out = tmp_path / "export"
    payload = sc.export(str(out))
    for info in sc.meta.files.values():
        assert sha(str(src / os.path.basename(info.path))) == sha(str(out / os.path.basename(info.path))), info.name
    entry = {e["file"]: e for e in payload["files"]}
    for name in entry:
        assert entry[name]["status"] == "verbatim", name
    assert entry["counts.xml"]["format"] == "counts"


def test_r0_comprimido_gz_zst(tmp_path, fx):
    src = fx / "scenario_min_gz"
    sc = Scenario.load(str(src), crs="EPSG:2154")
    out = tmp_path / "export_gz"
    payload = sc.export(str(out))
    for info in sc.meta.files.values():
        assert sha(info.path) == sha(str(out / os.path.basename(info.path))), info.name
    statuses = {e["file"]: e["status"] for e in payload["files"]}
    assert statuses["population.xml.zst"] == "verbatim"
    assert statuses["network.xml.gz"] == "verbatim"
    # export.json describe verbatim para todo
    ej = json.loads((out / "export.json").read_text())
    assert ej["crs_confirmed"] is True
    assert all(e["status"] == "verbatim" for e in ej["files"])


def test_r0_bytes_identicos_gz_no_recomprime(tmp_path, fx):
    """El passthrough copia bytes: el .gz de salida es bit a bit el del input."""
    src = fx / "scenario_min_gz"
    sc = Scenario.load(str(src), crs="EPSG:2154")
    out = tmp_path / "export_bit"
    sc.export(str(out))
    assert (out / "population.xml.gz").read_bytes() == (src / "population.xml.gz").read_bytes()


def test_serializa_en_encoding_declarado_latin1():
    """Los bytes se emiten con el encoding declarado, no siempre UTF-8."""
    from io import BytesIO

    from matsimkit.io.xmlmini import parse_stream, serialize_doc

    xml = ('<?xml version="1.0" encoding="ISO-8859-1"?>\n'
           '<network><n name="café"/></network>').encode("ISO-8859-1")
    tree = parse_stream(BytesIO(xml))
    assert tree.encoding == "ISO-8859-1"
    tree.root_elem.find("n").attrs["name"] = "café au lait"
    data = serialize_doc(tree)
    assert b'encoding="ISO-8859-1"' in data
    assert "café au lait".encode("ISO-8859-1") in data
    assert b"caf\xc3\xa9" not in data  # no se cuela UTF-8 bajo una declaración Latin-1
    tree2 = parse_stream(BytesIO(data))
    assert tree2.root_elem.find("n").attrs["name"] == "café au lait"


def test_contenido_no_representable_redeclara_utf8():
    from io import BytesIO

    from matsimkit.io.xmlmini import parse_stream, serialize_doc

    tree = parse_stream(BytesIO(
        b'<?xml version="1.0" encoding="ISO-8859-1"?>\n<root><n v="x"/></root>'))
    tree.root_elem.find("n").attrs["v"] = "precio 5\u20ac"  # € no existe en latin-1
    data = serialize_doc(tree)
    assert b'encoding="UTF-8"' in data
    assert "precio 5\u20ac".encode("utf-8") in data
    assert parse_stream(BytesIO(data)).root_elem.find("n").attrs["v"] == "precio 5\u20ac"


def test_atributos_con_control_y_refs_reparsean():
    """\\n/\\t en atributos se emiten como referencias y sobreviven al reparseo."""
    from io import BytesIO

    from matsimkit.io.xmlmini import parse_stream, serialize_doc

    tree = parse_stream(BytesIO(b'<root><a v="x&#10;y"/></root>'))
    assert tree.root_elem.find("a").attrs["v"] == "x\ny"
    # una referencia &#10; del input se preserva como referencia al reemitir
    assert b"&#10;" in serialize_doc(tree)
    tree.root_elem.find("a").attrs["v"] = "a\nb\tc"
    data = serialize_doc(tree)
    assert b"&#10;" in data and b"&#9;" in data
    again = parse_stream(BytesIO(data))
    assert again.root_elem.find("a").attrs["v"] == "a\nb\tc"


def test_export_latin1_declara_y_emite_latin1(tmp_path, fx):
    """Un fixture Latin-1 editado se reescribe declarando y usando ISO-8859-1."""
    from matsimkit.io.xmlmini import parse_file

    src = fx / "latin1" / "network.xml"
    assert b"caf\xe9" in src.read_bytes()  # el fixture es Latin-1 de verdad
    sc = Scenario.load(str(src), crs="EPSG:2154")
    assert sc.edit_attr("network", "l1", "length", "250.0")
    out = tmp_path / "out"
    sc.export(str(out))

    raw = (out / "network.xml").read_bytes()
    assert b'encoding="ISO-8859-1"' in raw
    assert b"caf\xe9" in raw and b"caf\xc3\xa9" not in raw
    tree = parse_file(str(out / "network.xml"))
    assert tree.root_elem.attrs["name"] == "red café"
    assert tree.root_elem.find("links").find("link").attrs["length"] == "250.0"
