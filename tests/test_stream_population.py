"""Streaming persona-a-persona de población: filas idénticas, pico acotado.

El crash OOM real (qgis.bin, 8.1 GB RSS con 936 MB de XML) ocurría en
`xmlmini.parse_stream`: el MiniTree completo pesa ×9-13 el XML. Aquí se fija el
contrato del modo streaming:

- `xmlmini.iter_subtrees` entrega un ``<person>`` por vez y captura la cabecera
  (xml-decl/DOCTYPE/atributos de la raíz) sin construir el árbol;
- `population_rows_stream` produce EXACTAMENTE las filas de `population_rows`
  (misma función de mapeo, mismos dicts e ids);
- `Scenario.load(..., stream_population=True)` materializa mk_persons /
  mk_plans / mk_activities / mk_legs por lotes de FILAS y deja un stub de
  población sin árbol (no se re-parsea: sería el mismo pico);
- el pico de tracemalloc es O(subtrees cerrados en un bloque de 128 KB + lote
  de filas), muy por debajo de 3× el XML;
- las reglas POP-001..007 son todas por persona, así que en streaming se
  evalúan sobre el stream y producen los mismos findings que con árbol; un
  stream truncado emite GEN-001 y no valida limpio.
"""

import gzip
import hashlib
import shutil
import sqlite3
import tracemalloc

import pytest

from matsimkit import Scenario
from matsimkit.io.readers import population_rows, population_rows_stream
from matsimkit.io.xmlmini import MComment, MNode, iter_subtrees, parse_file, parse_header
from matsimkit.session import (STREAM_POPULATION_MB, XML_EXPANSION_FACTOR,
                               ExportBlocked, estimated_uncompressed_bytes,
                               should_stream_population)
from matsimkit.validation import ValidationCtx, exit_code, run_rules

PERSONS = 40000
#: El pico del streaming debe quedar holgadamente por debajo de esto.
PEAK_XML_FACTOR = 3.0
POP_RULES = [f"POP-{i:03d}" for i in range(1, 8)]


def _write_population(directory, persons=PERSONS):
    """Población sintética al estilo del repro (~700 B/persona)."""
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<!DOCTYPE population SYSTEM '
             '"http://www.matsim.org/files/dtd/population_v6.dtd">',
             '<population>']
    for i in range(persons):
        x, y = 1000.0 + (i % 100), 2000.0 + (i % 100)
        wx, wy = 3000.0 + (i % 100), 4000.0 + (i % 100)
        lines.append(
            f'  <person id="p{i}">\n'
            f'    <attributes>\n'
            f'      <attribute name="age" class="java.lang.Integer">'
            f'{18 + i % 60}</attribute>\n'
            f'      <attribute name="carAvail" class="java.lang.String">'
            f'always</attribute>\n'
            f'      <attribute name="sex" class="java.lang.String">male</attribute>\n'
            f'    </attributes>\n'
            f'    <plan selected="yes">\n'
            f'      <activity type="home" x="{x}" y="{y}" end_time="08:00:00"/>\n'
            f'      <leg mode="car" dep_time="08:00:00" trav_time="00:30:00">\n'
            f'        <route type="links">1 2 3 4 5</route>\n'
            f'      </leg>\n'
            f'      <activity type="work" x="{wx}" y="{wy}" '
            f'start_time="08:30:00" end_time="17:00:00"/>\n'
            f'    </plan>\n'
            f'  </person>\n')
    lines.append('</population>\n')
    path = directory / "population.xml"
    path.write_text("".join(lines), encoding="utf-8")
    return path


def _write_network(directory, capacity="100"):
    """Red mínima con un link, para probar el replay junto al streaming."""
    (directory / "network.xml").write_text(f'''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE network SYSTEM "http://www.matsim.org/files/dtd/network_v2.dtd">
<network name="mini">
  <nodes>
    <node id="n1" x="0" y="0"/>
    <node id="n2" x="1" y="0"/>
  </nodes>
  <links>
    <link id="l1" from="n1" to="n2" length="1" freespeed="1"
          capacity="{capacity}" modes="car"/>
  </links>
</network>
''', encoding="utf-8")


def _small_violations(directory):
    """Población pequeña con una violación de cada regla POP (menos POP-005)."""
    (directory / "population.xml").write_text('''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE population SYSTEM "http://www.matsim.org/files/dtd/population_v6.dtd">
<population>
  <person id="ok">
    <plan selected="yes">
      <activity type="home" x="1" y="2" end_time="08:00:00"/>
      <leg mode="car"><route>1 2</route></leg>
      <activity type="work" x="3" y="4" end_time="17:00:00"/>
    </plan>
  </person>
  <person id="sin-plan"><attributes/></person>
  <person id="secuencia">
    <plan selected="no">
      <activity type="home" x="1" y="2"/>
      <activity type="work" x="3" y="4"/>
      <leg mode="bike"/>
    </plan>
  </person>
  <person id="sin-ubicacion">
    <plan selected="no">
      <activity type="home"/>
    </plan>
  </person>
  <person id="leg-sin-mode">
    <plan selected="no">
      <activity type="home" x="1" y="2"/>
      <leg/>
      <activity type="work" x="3" y="4"/>
    </plan>
  </person>
  <person id="sin-endtime">
    <plan selected="no">
      <activity type="home" x="1" y="2"/>
      <leg mode="car"/>
      <activity type="work" x="3" y="4"/>
    </plan>
  </person>
  <person id="dos-planes">
    <plan selected="yes">
      <activity type="home" x="1" y="2" end_time="08:00:00"/>
      <leg mode="car"/>
      <activity type="work" x="3" y="4"/>
    </plan>
    <plan selected="no">
      <activity type="home" x="1" y="2" end_time="08:00:00"/>
      <leg mode="bike"/>
      <activity type="work" x="3" y="4"/>
    </plan>
  </person>
</population>
''', encoding="utf-8")
    (directory / "config.xml").write_text('''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE config SYSTEM "http://www.matsim.org/files/dtd/config_v2.dtd">
<config>
  <module name="global">
    <param name="coordinateSystem" value="EPSG:2154"/>
  </module>
  <module name="routing">
    <param name="networkModes" value="car"/>
  </module>
</config>
''', encoding="utf-8")


def _load_pair(tmp_path, source, **kwargs):
    """Dos loads sobre copias del mismo contenido: streaming vs árbol."""
    tree_dir = tmp_path / "src_tree"
    stream_dir = tmp_path / "src_stream"
    tree_dir.mkdir()
    stream_dir.mkdir()
    for entry in source.iterdir():
        shutil.copyfile(entry, tree_dir / entry.name)
        shutil.copyfile(entry, stream_dir / entry.name)
    tree_gpkg = tmp_path / "tree.gpkg"
    stream_gpkg = tmp_path / "stream.gpkg"
    tree_sc = Scenario.load(str(tree_dir), out_gpkg=str(tree_gpkg), crs="EPSG:2154",
                            stream_population=False, **kwargs)
    stream_sc = Scenario.load(str(stream_dir), out_gpkg=str(stream_gpkg),
                              crs="EPSG:2154", stream_population=True, **kwargs)
    assert tree_sc.streamed_population is False
    assert stream_sc.streamed_population is True
    return tree_sc, stream_sc, tree_gpkg, stream_gpkg


def _dump(gpkg):
    """Filas de las 4 tablas de población, en orden de inserción."""
    conn = sqlite3.connect(str(gpkg))
    try:
        return {
            "mk_persons": conn.execute(
                "SELECT id, attrs_json FROM mk_persons ORDER BY fid").fetchall(),
            "mk_plans": conn.execute(
                "SELECT id, person_id, selected, attrs_json FROM mk_plans"
                " ORDER BY fid").fetchall(),
            "mk_activities": conn.execute(
                "SELECT plan_id, type, link_id, facility_id, x, y, start_time,"
                " end_time, attrs_json FROM mk_activities ORDER BY fid").fetchall(),
            "mk_legs": conn.execute(
                "SELECT plan_id, mode, dep_time, trav_time, attrs_json FROM mk_legs"
                " ORDER BY fid").fetchall(),
        }
    finally:
        conn.close()


def _assert_same_node(got, want, where="person"):
    """Subárbol idéntico al del árbol, incluidos text/tail (fidelidad del stream)."""
    assert isinstance(got, MNode) and isinstance(want, MNode), where
    assert got.tag == want.tag, where
    assert got.attrs == want.attrs, where
    assert got.text == want.text, f"{where}: text {got.text!r} != {want.text!r}"
    assert got.tail == want.tail, f"{where}: tail {got.tail!r} != {want.tail!r}"
    assert len(got.children) == len(want.children), where
    for index, (g, w) in enumerate(zip(got.children, want.children)):
        child_where = f"{where}/{getattr(w, 'tag', '#comment')}[{index}]"
        if isinstance(w, MComment):
            assert isinstance(g, MComment), child_where
            assert g.data == w.data, child_where
            assert g.tail == w.tail, child_where
        else:
            _assert_same_node(g, w, child_where)


# ---------------------------------------------------------------- decisión

def test_decision_de_streaming_es_testeable(tmp_path):
    plain = tmp_path / "population.xml"
    with open(plain, "wb") as fh:
        fh.truncate(2 * 1024 * 1024)
    compressed = tmp_path / "population.xml.gz"
    with open(compressed, "wb") as fh:
        fh.truncate(1024 * 1024)

    # Auto por tamaño descomprimido estimado (umbral configurable).
    assert should_stream_population(str(plain), None, limit_mb=1) is True
    assert should_stream_population(str(plain), None, limit_mb=100) is False
    assert STREAM_POPULATION_MB == 50.0
    # Explícito gana siempre.
    assert should_stream_population(str(plain), True, limit_mb=1000) is True
    assert should_stream_population(str(plain), False, limit_mb=0) is False
    # .gz: ×10 sobre el tamaño comprimido (el XML comprime ~8×; 10 no subestima).
    assert estimated_uncompressed_bytes(str(compressed)) == int(
        1024 * 1024 * XML_EXPANSION_FACTOR)
    assert should_stream_population(str(compressed), None, limit_mb=2) is True
    # Un archivo inexistente no activa streaming; el parseo reportará el error.
    assert should_stream_population(str(tmp_path / "no.xml"), None, limit_mb=0) is False


def test_stream_population_sin_gpkg_no_construye_arbol(tmp_path):
    """Sin destino GPKG no hay filas, pero el modo sigue evitando el árbol."""
    src = tmp_path / "src"
    src.mkdir()
    _write_population(src, persons=2)

    sc = Scenario.load(str(src), crs="EPSG:2154", stream_population=True)
    try:
        assert sc.gpkg_path is None
        assert sc.streamed_population is True
        assert sc.docs["population"].streamed is True
        with pytest.raises(RuntimeError, match="streaming"):
            _ = sc.docs["population"].persons
    finally:
        sc.close()


def test_journal_con_ediciones_de_persona_desactiva_streaming(tmp_path):
    from matsimkit import storage

    src = tmp_path / "src"
    src.mkdir()
    _write_population(src, persons=3)
    journal = tmp_path / "ediciones.gpkg"
    conn = storage.init_gpkg(str(journal))
    storage.journal_append(conn, "edit", "person", "p0", {}, {"x": "1"})
    conn.commit()
    conn.close()

    # Explícito: el replay necesita los nodos del árbol ⇒ error claro.
    with pytest.raises(ValueError, match="journal"):
        Scenario.load(str(src), out_gpkg=str(tmp_path / "x.gpkg"), crs="EPSG:2154",
                      stream_population=True, journal=str(journal))

    # Auto: se degrada a modo árbol (el replay aplica la edición).
    sc = Scenario.load(str(src), out_gpkg=str(tmp_path / "auto.gpkg"),
                       crs="EPSG:2154", journal=str(journal))
    try:
        assert sc.streamed_population is False
        assert sc.journal_report["applied"] == 1
    finally:
        sc.close()


def test_journal_solo_network_no_desactiva_streaming(tmp_path):
    """Ediciones que no son de persona: el stream sigue y el replay se aplica."""
    from matsimkit import storage

    src = tmp_path / "src"
    src.mkdir()
    _write_population(src, persons=3)
    _write_network(src)
    journal = tmp_path / "ediciones.gpkg"
    conn = storage.init_gpkg(str(journal))
    storage.journal_append(conn, "edit", "link", "l1",
                           {"capacity": "100"}, {"capacity": "300"})
    conn.commit()
    conn.close()

    sc = Scenario.load(str(src), out_gpkg=str(tmp_path / "sesion.gpkg"),
                       crs="EPSG:2154", stream_population=True,
                       journal=str(journal))
    try:
        assert sc.streamed_population is True
        assert sc.journal_report == {"applied": 1, "ignored": []}
        assert sc.docs["network"].links["l1"].get("capacity") == "300"
        assert sc.meta.files["network.xml"].edited is True
    finally:
        sc.close()


def test_auto_activa_streaming_segun_umbral(tmp_path, monkeypatch):
    """`stream_population=None` decide por tamaño y esa decisión llega a load."""
    import matsimkit.session_gpkg as session_mod

    src = tmp_path / "src"
    src.mkdir()
    _write_population(src, persons=4)

    # Umbral por defecto (50 MB): una población pequeña NO usa streaming.
    small = Scenario.load(str(src), out_gpkg=str(tmp_path / "small.gpkg"),
                          crs="EPSG:2154")
    try:
        assert small.streamed_population is False
    finally:
        small.close()

    # Umbral mínimo: el mismo archivo pasa a streaming sin tocar la API.
    monkeypatch.setattr(session_mod, "STREAM_POPULATION_MB", 1e-9)
    auto = Scenario.load(str(src), out_gpkg=str(tmp_path / "auto.gpkg"),
                         crs="EPSG:2154")
    try:
        assert auto.streamed_population is True
        assert auto.docs["population"].streamed is True
    finally:
        auto.close()


# ---------------------------------------------------------------- iterador

def test_iter_subtrees_entrega_personas_y_cabecera(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    population = _write_population(src, persons=5)

    header = parse_header(str(population))
    assert header.root_tag == "population"
    assert header.schema_version() == "population_v6"
    assert header.doctype_sysid.endswith("population_v6.dtd")

    stream = iter_subtrees(str(population), "person")
    try:
        nodes = list(stream)
        # La cabecera se captura al vuelo (misma info que el árbol).
        assert stream.header.root_tag == "population"
        assert stream.header.schema_version() == "population_v6"
    finally:
        stream.close()
    assert [n.get("id") for n in nodes] == [f"p{i}" for i in range(5)]
    # Los subtrees conservan estructura/atributos y text/tail de la ruta de
    # árbol. `tree.root` es el contenedor virtual: las personas cuelgan del
    # elemento raíz real (`root_elem`), no de `root`.
    tree = parse_file(str(population))
    assert tree.root_elem.tag == "population"
    expected = list(tree.root_elem.find_all("person"))
    assert len(expected) == len(nodes)
    for got, want in zip(nodes, expected):
        _assert_same_node(got, want)
    # El eol se detecta sobre los bytes crudos: comparar con el árbol (y no
    # contra el default "lf") evita un assert vacuo.
    assert stream.header.eol == tree.eol
    assert stream.header.trailing == tree.trailing


def test_iter_subtrees_admite_gz(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    population = _write_population(src, persons=3)
    gz = src / "population.xml.gz"
    gz.write_bytes(gzip.compress(population.read_bytes()))
    population.unlink()

    with iter_subtrees(str(gz), "person") as stream:
        ids = [n.get("id") for n in stream]
        assert stream.header.schema_version() == "population_v6"
    assert ids == ["p0", "p1", "p2"]


def test_iter_subtrees_eol_y_misc_igual_que_parse_stream(tmp_path):
    """CRLF y whitespace posterior a la raíz se capturan igual que en el árbol."""
    doc = ('<?xml version="1.0"?>\r\n<root>\r\n'
           '  <person id="a"><plan/></person>\r\n</root>\r\n')
    path = tmp_path / "pop_crlf.xml"
    path.write_bytes(doc.encode("utf-8"))

    with iter_subtrees(str(path), "person") as stream:
        ids = [n.get("id") for n in stream]
        assert ids == ["a"]
        eol, trailing = stream.header.eol, stream.header.trailing

    tree = parse_file(str(path))
    assert eol == tree.eol == "crlf"
    assert trailing == tree.trailing


def test_iter_subtrees_bloque_configurable_conserva_fidelidad(tmp_path):
    """El bloque (64-256 KB) cambia el lote, no los nodos entregados."""
    src = tmp_path / "src"
    src.mkdir()
    population = _write_population(src, persons=20)
    tree = parse_file(str(population))
    expected = list(tree.root_elem.find_all("person"))
    for block in (64 * 1024, 256 * 1024):
        with iter_subtrees(str(population), "person", block_size=block) as stream:
            nodes = list(stream)
        assert len(nodes) == len(expected)
        for got, want in zip(nodes, expected):
            _assert_same_node(got, want)


def test_population_rows_stream_igual_que_arbol(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    population = _write_population(src, persons=40)
    tree = parse_file(str(population))
    from matsimkit.model import FileInfo, typed_doc_for

    info = FileInfo(path=str(population), name="population.xml", format="population",
                    kind=None, schema_version=tree.schema_version(), sha256="", size=0)
    doc = typed_doc_for(tree, info)
    assert list(population_rows_stream(str(population))) == list(population_rows(doc))
    roi = (999.5, 1999.5, 1000.5, 2000.5)
    assert (list(population_rows_stream(str(population), roi=roi))
            == list(population_rows(doc, roi=roi)))
    assert (list(population_rows_stream(str(population), limit=3))
            == list(population_rows(doc, limit=3)))


# ---------------------------------------------------------------- counts

def test_counts_y_filas_identicos_tree_vs_stream(tmp_path):
    source = tmp_path / "origen"
    source.mkdir()
    population = _write_population(source)
    assert population.stat().st_size > 20 * 1024 * 1024

    tree_sc, stream_sc, tree_gpkg, stream_gpkg = _load_pair(tmp_path, source)
    try:
        tree_rows = _dump(tree_gpkg)
        stream_rows = _dump(stream_gpkg)
        assert {k: len(v) for k, v in stream_rows.items()} == {
            "mk_persons": PERSONS,
            "mk_plans": PERSONS,
            "mk_activities": 2 * PERSONS,
            "mk_legs": PERSONS,
        }
        assert stream_rows == tree_rows
        # El doc de población va en streaming y sin árbol (stub de cabecera).
        assert stream_sc.docs["population"].streamed is True
        assert stream_sc.docs["population"].tree_loaded is False
        assert stream_sc.meta.files["population.xml"].schema_version == "population_v6"
        assert tree_sc.docs["population"].streamed is False
    finally:
        tree_sc.close()
        stream_sc.close()


# ---------------------------------------------------------------- pico

@pytest.mark.slow
def test_pico_streaming_muy_por_debajo_de_3x_xml(tmp_path):
    source = tmp_path / "origen"
    source.mkdir()
    population = _write_population(source)
    xml_bytes = population.stat().st_size

    tracemalloc.start()
    tracemalloc.reset_peak()
    sc = Scenario.load(str(source), out_gpkg=str(tmp_path / "stream.gpkg"),
                       crs="EPSG:2154", stream_population=True)
    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    try:
        assert sc.streamed_population is True
        conn = sqlite3.connect(str(tmp_path / "stream.gpkg"))
        try:
            assert conn.execute("SELECT COUNT(*) FROM mk_persons").fetchone()[0] == PERSONS
        finally:
            conn.close()
    finally:
        sc.close()

    limite = PEAK_XML_FACTOR * xml_bytes
    # El diseño da O(subtrees cerrados en un bloque de 128 KB + lote de filas),
    # no O(XML × 13).
    assert peak < limite, (
        f"pico tracemalloc {peak / (1024 * 1024):.1f} MB ≥ "
        f"{PEAK_XML_FACTOR}×XML ({limite / (1024 * 1024):.1f} MB)")


# ---------------------------------------------------------------- limit/roi

def test_streaming_respeta_limit_y_roi(tmp_path):
    source = tmp_path / "origen"
    source.mkdir()
    _write_population(source, persons=1000)

    limited = Scenario.load(str(source), out_gpkg=str(tmp_path / "limit.gpkg"),
                            crs="EPSG:2154", stream_population=True, pop_limit=7)
    limited.close()
    conn = sqlite3.connect(str(tmp_path / "limit.gpkg"))
    try:
        assert conn.execute("SELECT COUNT(*) FROM mk_persons").fetchone()[0] == 7
        assert conn.execute("SELECT COUNT(*) FROM mk_plans").fetchone()[0] == 7
        assert conn.execute("SELECT COUNT(*) FROM mk_activities").fetchone()[0] == 14
        assert conn.execute("SELECT COUNT(*) FROM mk_legs").fetchone()[0] == 7
    finally:
        conn.close()

    roi = (999.5, 1999.5, 1000.5, 2000.5)
    roi_sc = Scenario.load(str(source), out_gpkg=str(tmp_path / "roi.gpkg"),
                           crs="EPSG:2154", stream_population=True, roi=roi)
    roi_sc.close()
    conn = sqlite3.connect(str(tmp_path / "roi.gpkg"))
    try:
        ids = [r[0] for r in conn.execute("SELECT id FROM mk_persons ORDER BY id")]
        acts = conn.execute("SELECT COUNT(*) FROM mk_activities").fetchone()[0]
    finally:
        conn.close()
    assert ids == [f"p{i}" for i in range(0, 1000, 100)]
    assert acts == 2 * len(ids)  # el filtro decide la persona, no sus actividades


# ---------------------------------------------------------------- export R0

def test_export_streamed_es_verbatim_con_sha256(tmp_path):
    source = tmp_path / "origen"
    source.mkdir()
    population = _write_population(source, persons=300)
    expected_sha = hashlib.sha256(population.read_bytes()).hexdigest()

    sc = Scenario.load(str(source), out_gpkg=str(tmp_path / "sesion.gpkg"),
                       crs="EPSG:2154", stream_population=True)
    try:
        assert sc.meta.files["population.xml"].sha256 == expected_sha
        out = tmp_path / "export"
        payload = sc.export(str(out))
    finally:
        sc.close()

    entry = next(e for e in payload["files"] if e["file"] == "population.xml")
    assert entry["status"] == "verbatim"
    assert entry["sha256"] == expected_sha
    exported = out / "population.xml"
    assert exported.read_bytes() == population.read_bytes()
    assert hashlib.sha256(exported.read_bytes()).hexdigest() == expected_sha


def test_stub_de_poblacion_no_reparsea(tmp_path):
    source = tmp_path / "origen"
    source.mkdir()
    _write_population(source, persons=5)

    sc = Scenario.load(str(source), out_gpkg=str(tmp_path / "sesion.gpkg"),
                       crs="EPSG:2154", stream_population=True)
    try:
        doc = sc.docs["population"]
        assert doc.streamed is True and doc.tree_loaded is False
        with pytest.raises(RuntimeError, match="streaming"):
            _ = doc.tree
        with pytest.raises(RuntimeError, match="streaming"):
            _ = doc.persons
        # La población es read-only: editar no encuentra nodo (no hay árbol).
        assert sc.edit_attr("population", "p0", "x", "1") is False
    finally:
        sc.close()


def test_stub_sin_gpkg_guarda_tree_root_y_rows(tmp_path):
    """Sin `out_gpkg` el stub sigue en memoria: pedir árbol/filas debe lanzar."""
    source = tmp_path / "origen"
    source.mkdir()
    _write_population(source, persons=5)

    sc = Scenario.load(str(source), crs="EPSG:2154", stream_population=True)
    try:
        doc = sc.docs["population"]
        assert doc.streamed is True
        with pytest.raises(RuntimeError, match="streaming"):
            _ = doc.tree
        with pytest.raises(RuntimeError, match="streaming"):
            _ = doc.root
        with pytest.raises(RuntimeError, match="streaming"):
            population_rows(doc)
    finally:
        sc.close()


def test_export_bloquea_poblacion_streamed_editada(tmp_path):
    """El stub nunca se serializa como `<population/>` en un export editado."""
    source = tmp_path / "origen"
    source.mkdir()
    _write_population(source, persons=5)

    sc = Scenario.load(str(source), out_gpkg=str(tmp_path / "sesion.gpkg"),
                       crs="EPSG:2154", stream_population=True)
    try:
        # La API no permite editar population, pero un journal/metadato corrupto
        # podría marcar `edited=1`: el export debe bloquearse, no emitir el stub.
        sc.meta.files["population.xml"].edited = True
        with pytest.raises(ExportBlocked, match="streaming"):
            sc.export(str(tmp_path / "export"))
    finally:
        sc.close()


# ---------------------------------------------------------------- fallos

def test_xml_roto_a_mitad_de_stream_no_deja_filas(tmp_path):
    source = tmp_path / "origen"
    source.mkdir()
    population = _write_population(source, persons=50)
    data = population.read_text(encoding="utf-8")
    population.write_text(data.replace("</population>\n", "  <person id=\"roto\">\n"),
                          encoding="utf-8")

    sc = Scenario.load(str(source), out_gpkg=str(tmp_path / "sesion.gpkg"),
                       crs="EPSG:2154", stream_population=True)
    try:
        assert any(name == "population.xml" for name, _err in sc.parse_errors)
        assert "population" not in sc.docs
        assert sc.streamed_population is False
        conn = sqlite3.connect(str(tmp_path / "sesion.gpkg"))
        try:
            assert conn.execute("SELECT COUNT(*) FROM mk_persons").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM mk_plans").fetchone()[0] == 0
        finally:
            conn.close()
    finally:
        sc.close()


def test_xml_truncado_sin_gpkg_falla_en_load(tmp_path):
    """B1: sin `out_gpkg` el stream se drena al cargar y el XML roto se reporta."""
    source = tmp_path / "origen"
    source.mkdir()
    population = _write_population(source, persons=5)
    population.write_text(population.read_text(encoding="utf-8").replace(
        "</population>\n", ""), encoding="utf-8")

    sc = Scenario.load(str(source), crs="EPSG:2154", stream_population=True)
    try:
        assert any(name == "population.xml" for name, _err in sc.parse_errors)
        assert "population" not in sc.docs
        assert sc.streamed_population is False
        assert "population.xml" not in sc.meta.files
        findings = run_rules(ValidationCtx(sc), rule_ids=["GEN-001"])
        assert findings and all(f.rule_id == "GEN-001" for f in findings)
        assert exit_code(findings) == 1
    finally:
        sc.close()


def test_gen001_emite_fallo_de_stream_en_validate(tmp_path):
    """B1: si el archivo se rompe tras `load`, el stream falla y GEN-001 se emite.

    Antes el finding se guardaba en `_collect_pop_findings` bajo GEN-001 pero
    `_pop_findings` solo devolvía claves POP: se construía y se descartaba, y el
    XML truncado validaba con 0 findings y exit 0.
    """
    source = tmp_path / "origen"
    source.mkdir()
    population = _write_population(source, persons=5)

    sc = Scenario.load(str(source), crs="EPSG:2154", stream_population=True)
    try:
        assert sc.streamed_population is True
        data = population.read_text(encoding="utf-8")
        population.write_text(data[:data.index("</population>")], encoding="utf-8")
        findings = run_rules(ValidationCtx(sc), rule_ids=["GEN-001"])
        assert findings, "un stream truncado no puede validar limpio"
        assert all(f.rule_id == "GEN-001" for f in findings)
        assert findings[0].entity_id == "population.xml"
        assert exit_code(findings) == 1
    finally:
        sc.close()


# ---------------------------------------------------------------- reglas POP

def _pop_findings(sc):
    findings = run_rules(ValidationCtx(sc), rule_ids=POP_RULES)
    return [(f.rule_id, f.severity, f.entity_type, f.entity_id, f.message)
            for f in findings]


def test_reglas_pop_identicas_en_streaming(tmp_path):
    source = tmp_path / "origen"
    source.mkdir()
    _small_violations(source)

    tree_sc, stream_sc, _tree_gpkg, _stream_gpkg = _load_pair(tmp_path, source)
    try:
        tree_findings = _pop_findings(tree_sc)
        stream_findings = _pop_findings(stream_sc)
    finally:
        tree_sc.close()
        stream_sc.close()

    assert stream_findings == tree_findings
    fired = {f[0] for f in stream_findings}
    # Ninguna regla POP se salta en streaming: todas son por persona.
    assert {"POP-001", "POP-002", "POP-003", "POP-004", "POP-005", "POP-006",
            "POP-007"} <= fired
    by_rule = {}
    for rid, _sev, _etype, eid, _msg in stream_findings:
        by_rule.setdefault(rid, []).append(eid)
    assert "sin-plan" in by_rule["POP-002"]
    assert "secuencia" in by_rule["POP-001"]
    assert "sin-ubicacion" in by_rule["POP-003"]
    assert "leg-sin-mode" in by_rule["POP-004"]
    assert "secuencia" in by_rule["POP-005"]  # leg mode="bike" fuera de car
    assert "sin-endtime" in by_rule["POP-006"]
    summary = next(f for f in stream_findings if f[0] == "POP-007")
    assert summary[4] == "población: 7 personas, 2 con plan seleccionado"
