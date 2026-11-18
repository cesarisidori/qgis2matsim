"""R0: export sin edición ⇒ sha256 idénticos para todos los archivos (incl .gz/.zst)."""
import hashlib
import json
import os

from matsimkit import Scenario


def sha(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def test_r0_scenario_min(tmp_path, fx):
    """R0: passthrough verbatim y serializador fiel, también con EOL CRLF.

    expat normaliza CRLF/CR a LF al parsear (obligatorio por la spec XML), así
    que xmlmini restituye el estilo EOL original: un documento CRLF (el del
    checkout Windows) se vuelve a serializar byte a byte idéntico.

    ``enrich=False``: el post-proceso del config (activityParams/estrategias,
    `test_config_enrich.py`) reescribe el config a propósito; aquí se verifica
    la fidelidad R0 pura del passthrough y del serializador.
    """
    from io import BytesIO

    from matsimkit.io.xmlmini import parse_file, parse_stream, serialize_doc
    from matsimkit.session import _same_document

    src = fx / "scenario_min"
    sc = Scenario.load(str(src), crs="EPSG:2154")
    out = tmp_path / "export"
    payload = sc.export(str(out), enrich=False)
    for info in sc.meta.files.values():
        assert sha(str(src / os.path.basename(info.path))) == sha(str(out / os.path.basename(info.path))), info.name
    entry = {e["file"]: e for e in payload["files"]}
    for name in entry:
        assert entry[name]["status"] == "verbatim", name
    assert entry["counts.xml"]["format"] == "counts"

    # el árbol del fixture reproduce sus bytes, sea cual sea su estilo EOL
    raw = (src / "network.xml").read_bytes()
    tree = parse_file(str(src / "network.xml"))
    assert tree.eol == ("crlf" if b"\r\n" in raw else "lf")
    assert serialize_doc(tree) == raw
    assert _same_document(serialize_doc(tree), raw)

    # documento CRLF sintético (permlanes + DTD v2): round-trip byte a byte
    crlf_doc = (b'<?xml version="1.0" encoding="UTF-8"?>\r\n'
                b'<!DOCTYPE network SYSTEM '
                b'"http://www.matsim.org/files/dtd/network_v2.dtd">\r\n'
                b'<network name="t">\r\n  <links>\r\n'
                b'    <link id="l1" permlanes="1"/>\r\n  </links>\r\n</network>\r\n')
    crlf_path = tmp_path / "crlf.xml"
    crlf_path.write_bytes(crlf_doc)
    assert serialize_doc(parse_file(str(crlf_path))) == crlf_doc

    # CR aislado y LF: mismos bytes que el original
    cr_doc = crlf_doc.replace(b"\r\n", b"\r")
    assert serialize_doc(parse_stream(BytesIO(cr_doc))) == cr_doc
    lf_doc = crlf_doc.replace(b"\r\n", b"\n")
    assert serialize_doc(parse_stream(BytesIO(lf_doc))) == lf_doc


def test_r0_comprimido_gz_zst(tmp_path, fx):
    """R0 byte a byte de .gz/.zst (sin el post-proceso del config: ver R0 arriba)."""
    src = fx / "scenario_min_gz"
    sc = Scenario.load(str(src), crs="EPSG:2154")
    out = tmp_path / "export_gz"
    payload = sc.export(str(out), enrich=False)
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


def test_comentarios_del_prologo_sobreviven_al_roundtrip():
    """R1: un comentario antes (y después) de la raíz se re-emite en su orden.

    `parse_stream` cuelga esos comentarios del contenedor virtual `tree.root`;
    `serialize_doc` los recorre junto con el elemento raíz (con sus tails), así
    que un config con cabecera `<!-- ... -->` llega íntegro a la copia.
    """
    from io import BytesIO

    from matsimkit.io.xmlmini import parse_stream, serialize_doc
    from matsimkit.session import _same_document

    doc = (b'<?xml version="1.0" encoding="UTF-8"?>\n'
           b'<!-- cabecera: config generado por QGIS2MATSim -->\n'
           b'<config>\n'
           b'  <!-- comentario interno -->\n'
           b'  <module name="controler">\n'
           b'    <param name="outputDirectory" value="/viejo"/>\n'
           b'  </module>\n'
           b'</config>\n')
    tree = parse_stream(BytesIO(doc))
    assert [type(c).__name__ for c in tree.root.children] == ["MComment", "MNode"]
    out = serialize_doc(tree)
    assert out == doc
    assert b"<!-- cabecera" in out and b"<!-- comentario interno -->" in out
    # el documento re-serializado sigue siendo el MISMO documento
    assert _same_document(out, doc)
    assert _same_document(serialize_doc(parse_stream(BytesIO(out))), doc)

    # comentario tras la raíz: se emite después del elemento raíz. El
    # whitespace entre ambos es Misc exterior (expat no lo entrega), así que
    # aquí se exige conservación semántica, no byte a byte.
    tail_doc = (b'<?xml version="1.0" encoding="UTF-8"?>\n'
                b'<config>\n</config>\n'
                b'<!-- fin -->\n')
    tail_out = serialize_doc(parse_stream(BytesIO(tail_doc)))
    assert tail_out.index(b"</config>") < tail_out.index(b"<!-- fin -->")
    assert tail_out.endswith(b"\n")
    again = parse_stream(BytesIO(tail_out))
    assert [type(c).__name__ for c in again.root.children] == ["MNode", "MComment"]
