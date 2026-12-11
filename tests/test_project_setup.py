"""Proyecto QGIS2MATSim nuevo (Hito 6.1): estructura, GeoPackage y andamiaje.

Cubre la API pura de `matsimkit.project_setup`: reutiliza `storage.init_gpkg`
(se compara el esquema contra un GPKG de referencia), escribe un config MATSim
válido con el módulo `controller` (no el alias `controler`), una red vacía
`network.xml` registrada como fuente de edición, una población vacía
`plans.xml`, y valida nombre, carpeta destino, CRS, sobrescritura con rollback
y el flujo edit_session → journal → export sobre el proyecto recién creado.
"""

import os
import sqlite3
import xml.etree.ElementTree as ET

import pytest

from matsimkit import Scenario, project_setup, storage
from matsimkit.io import load_file
from matsimkit.model import ConfigDoc, NetworkDoc, PopulationDoc
from matsimkit.project_setup import (CONFIG_MODULES, PROJECT_LAYER_TABLES,
                                     ProjectPaths, create_project,
                                     existing_project_entries,
                                     validate_project_name,
                                     validate_project_request)

WKT_2154 = (
    'PROJCS["RGF93 / Lambert-93",GEOGCS["RGF93",'
    'DATUM["Reseau_Geodesique_Francais_1993",'
    'SPHEROID["GRS 1980",6378137,298.257222101,'
    'AUTHORITY["EPSG","7019"]],AUTHORITY["EPSG","6171"]],'
    'PRIMEM["Greenwich",0,AUTHORITY["EPSG","8901"]],'
    'UNIT["degree",0.0174532925199433,AUTHORITY["EPSG","9122"]],'
    'AUTHORITY["EPSG","4326"]],UNIT["metre",1,AUTHORITY["EPSG","9001"]],'
    'AUTHORITY["EPSG","2154"]]'
)


def _open(path):
    return sqlite3.connect(str(path))


def _table_info(conn, table):
    return conn.execute(f"PRAGMA table_info({table})").fetchall()


def _mk_tables(conn):
    return [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'mk_%'"
        " ORDER BY name")]


def _reference_gpkg(path):
    conn = storage.init_gpkg(str(path), srs_id=2154, crs_wkt=WKT_2154,
                             crs_name="EPSG:2154")
    conn.close()


# ----------------------------------------------------------------- estructura

def test_crea_carpeta_gpkg_y_config(tmp_path):
    paths = create_project(tmp_path, "Proyecto Demo", "EPSG:2154",
                           crs_wkt=WKT_2154)

    assert isinstance(paths, ProjectPaths)
    assert paths.name == "Proyecto Demo"
    assert paths.crs == "EPSG:2154" and paths.epsg == 2154
    assert paths.project_dir == str(tmp_path / "Proyecto Demo")
    assert paths.gpkg_path == str(tmp_path / "Proyecto Demo" / "Proyecto Demo.gpkg")
    assert paths.config_path == str(tmp_path / "Proyecto Demo" / "config.xml")
    assert paths.layers == PROJECT_LAYER_TABLES == ("mk_nodes", "mk_links")

    assert os.path.isdir(paths.project_dir)
    assert os.path.isfile(paths.gpkg_path)
    assert os.path.isfile(paths.config_path)
    assert os.path.isfile(paths.network_path)
    assert os.path.isfile(paths.plans_path)
    assert paths.network_path == str(tmp_path / "Proyecto Demo" / "network.xml")
    assert paths.plans_path == str(tmp_path / "Proyecto Demo" / "plans.xml")
    assert sorted(os.listdir(paths.project_dir)) == [
        "Proyecto Demo.gpkg", "config.xml", "network.xml", "plans.xml",
        "project.json"]


def test_carpeta_destino_inexistente_se_crea(tmp_path):
    dest = tmp_path / "nuevos" / "proyectos"
    paths = create_project(dest, "demo", "EPSG:2154", crs_wkt=WKT_2154)
    assert os.path.isdir(dest)
    assert os.path.isfile(paths.gpkg_path)


def test_nombre_se_normaliza_y_se_usa_en_el_archivo(tmp_path):
    paths = create_project(tmp_path, "  Mi Proyecto  ", "EPSG:2154",
                           crs_wkt=WKT_2154)
    assert paths.name == "Mi Proyecto"
    assert os.path.basename(paths.gpkg_path) == "Mi Proyecto.gpkg"


def test_carpeta_existente_vacia_se_acepta(tmp_path):
    project_dir = tmp_path / "vacio"
    project_dir.mkdir()
    paths = create_project(tmp_path, "vacio", "EPSG:2154", crs_wkt=WKT_2154)
    assert paths.project_dir == str(project_dir)
    assert os.path.isfile(paths.config_path)


def test_no_quedan_temporales(tmp_path):
    paths = create_project(tmp_path, "limpio", "EPSG:2154", crs_wkt=WKT_2154)
    assert [name for name in os.listdir(paths.project_dir)
            if name.endswith(".tmp")] == []


# -------------------------------------------------------------- esquema GPKG

def test_gpkg_usa_el_esquema_de_init_gpkg(tmp_path):
    paths = create_project(tmp_path, "esquema", "EPSG:2154", crs_wkt=WKT_2154)
    reference = tmp_path / "referencia.gpkg"
    _reference_gpkg(reference)

    created_conn = _open(paths.gpkg_path)
    reference_conn = _open(reference)
    try:
        reference_tables = _mk_tables(reference_conn)
        created_tables = _mk_tables(created_conn)
        # `create_project` añade mk_scenario_meta (creada por set_meta); el
        # resto del esquema debe ser exactamente el de storage.init_gpkg.
        assert set(created_tables) - set(reference_tables) == {"mk_scenario_meta"}
        assert set(reference_tables) <= set(created_tables)
        for table in reference_tables:
            assert _table_info(created_conn, table) == _table_info(
                reference_conn, table), table
            created_sql = created_conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                (table,)).fetchone()[0]
            reference_sql = reference_conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                (table,)).fetchone()[0]
            assert created_sql == reference_sql, table

        assert created_conn.execute(
            "SELECT table_name, column_name, geometry_type_name, srs_id, z, m"
            " FROM gpkg_geometry_columns ORDER BY table_name").fetchall() == \
            reference_conn.execute(
                "SELECT table_name, column_name, geometry_type_name, srs_id, z, m"
                " FROM gpkg_geometry_columns ORDER BY table_name").fetchall()
    finally:
        created_conn.close()
        reference_conn.close()


def test_mk_nodes_y_mk_links_tienen_columnas_y_tipos_completos(tmp_path):
    paths = create_project(tmp_path, "columnas", "EPSG:2154", crs_wkt=WKT_2154)
    conn = _open(paths.gpkg_path)
    try:
        nodes = {row[1]: (row[2], row[3], row[5])
                 for row in _table_info(conn, "mk_nodes")}
        assert nodes == {
            "fid": ("INTEGER", 0, 1),
            "id": ("TEXT", 1, 0),
            "x": ("REAL", 0, 0),
            "y": ("REAL", 0, 0),
            "geom": ("BLOB", 0, 0),
            "attrs_json": ("TEXT", 0, 0),
        }
        links = {row[1]: (row[2], row[3], row[5])
                 for row in _table_info(conn, "mk_links")}
        assert links == {
            "fid": ("INTEGER", 0, 1),
            "id": ("TEXT", 1, 0),
            "from_id": ("TEXT", 0, 0),
            "to_id": ("TEXT", 0, 0),
            "length": ("REAL", 0, 0),
            "freespeed": ("REAL", 0, 0),
            "capacity": ("REAL", 0, 0),
            "permlanes": ("REAL", 0, 0),
            "modes": ("TEXT", 0, 0),
            "geom": ("BLOB", 0, 0),
            "attrs_json": ("TEXT", 0, 0),
        }
        # AUTOINCREMENT + índice único de id (C3), igual que init_gpkg.
        assert "AUTOINCREMENT" in conn.execute(
            "SELECT sql FROM sqlite_master WHERE name='mk_nodes'").fetchone()[0]
        assert any(row[2] == 1 for row in conn.execute(
            "PRAGMA index_list(mk_nodes)").fetchall())
    finally:
        conn.close()


def test_gpkg_esta_vacio_y_registra_el_crs(tmp_path):
    paths = create_project(tmp_path, "crs", "EPSG:2154", crs_wkt=WKT_2154)
    conn = _open(paths.gpkg_path)
    try:
        for table in ("mk_nodes", "mk_links", "mk_facilities", "mk_stops",
                      "mk_persons", "mk_plans", "mk_config_modules",
                      "mk_journal", "mk_findings"):
            assert conn.execute(
                f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table

        srs = conn.execute(
            "SELECT srs_name, organization, organization_coordsys_id, definition"
            " FROM gpkg_spatial_ref_sys WHERE srs_id=2154").fetchone()
        assert srs == ("EPSG:2154", "EPSG", 2154, WKT_2154)
        geometry = conn.execute(
            "SELECT table_name, geometry_type_name, srs_id"
            " FROM gpkg_geometry_columns ORDER BY table_name").fetchall()
        assert ("mk_links", "LINESTRING", 2154) in geometry
        assert ("mk_nodes", "POINT", 2154) in geometry

        assert storage.get_meta(conn, "scenario:name") == "crs"
        assert storage.get_meta(conn, "scenario:src") == paths.project_dir
        assert storage.get_meta(conn, "scenario:crs") == "EPSG:2154"
        assert storage.get_meta(conn, "scenario:crs_confirmed") == "True"
    finally:
        conn.close()


# ---------------------------------------------------------------- config.xml

def test_config_tiene_modulos_y_estructura_valida(tmp_path):
    paths = create_project(tmp_path, "cfg", "EPSG:2154", crs_wkt=WKT_2154)

    # Lector del propio repo (ConfigDoc) + parseo XML independiente.
    doc = load_file(paths.config_path)
    assert isinstance(doc, ConfigDoc)
    assert doc.tree.root_elem.tag == "config"
    assert doc.tree.schema_version() == "config_v2"
    ET.parse(paths.config_path)  # bien formado para ElementTree también

    assert set(CONFIG_MODULES) <= set(doc.modules)
    assert "controler" not in doc.modules
    assert doc.param("global", "coordinateSystem") == "EPSG:2154"
    assert doc.param("global", "randomSeed") == "4711"
    assert doc.param("network", "inputNetworkFile") == "network.xml"
    assert doc.param("plans", "inputPlansFile") == "plans.xml"
    assert doc.param("qsim", "startTime") == "00:00:00"
    assert doc.param("qsim", "endTime") == "30:00:00"
    assert doc.param("controller", "outputDirectory") == "./output"
    assert doc.param("controller", "firstIteration") == "0"
    assert doc.param("controller", "lastIteration") == "0"
    assert doc.param("controller", "overwriteFiles") == "deleteDirectoryIfExists"


def test_config_es_utf8_con_lf(tmp_path):
    paths = create_project(tmp_path, "eol", "EPSG:2154", crs_wkt=WKT_2154)
    data = open(paths.config_path, "rb").read()
    assert data.startswith(b'<?xml version="1.0" encoding="UTF-8"?>\n')
    assert b"\r\n" not in data
    assert b"config_v2.dtd" in data
    assert data.endswith(b"</config>\n")


# --------------------------------------------------------------- andamiaje XML

def test_network_xml_es_una_red_vacia_editable(tmp_path):
    paths = create_project(tmp_path, "red", "EPSG:2154", crs_wkt=WKT_2154)

    doc = load_file(paths.network_path)
    assert isinstance(doc, NetworkDoc)
    assert doc.tree.schema_version() == "network_v2"
    assert doc.nodes == {} and doc.links == {}
    # `Scenario.edit_session` y `add_node`/`add_link` exigen los contenedores.
    assert doc.root.find("nodes") is not None
    links = doc.root.find("links")
    assert links is not None
    assert links.get("capperiod") == "01:00:00"
    ET.parse(paths.network_path)  # bien formado para ElementTree también


def test_plans_xml_es_una_poblacion_vacia(tmp_path):
    paths = create_project(tmp_path, "poblacion", "EPSG:2154",
                           crs_wkt=WKT_2154)

    doc = load_file(paths.plans_path)
    assert isinstance(doc, PopulationDoc)
    assert doc.tree.schema_version() == "population_v6"
    assert doc.persons == []
    ET.parse(paths.plans_path)


def test_gpkg_registra_los_xml_como_archivos_del_escenario(tmp_path):
    paths = create_project(tmp_path, "registro", "EPSG:2154",
                           crs_wkt=WKT_2154)
    expected = {
        "file:config.xml": ("config", "config_v2", paths.config_path),
        "file:network.xml": ("network", "network_v2", paths.network_path),
        "file:plans.xml": ("population", "population_v6", paths.plans_path),
    }
    conn = _open(paths.gpkg_path)
    try:
        for base, (fmt, version, path) in expected.items():
            assert storage.get_meta(conn, f"{base}:path") == path
            assert storage.get_meta(conn, f"{base}:format") == fmt
            assert storage.get_meta(conn, f"{base}:version") == version
            assert storage.get_meta(conn, f"{base}:kind") == ""
            assert storage.get_meta(conn, f"{base}:edited") == "0"
            assert storage.get_meta(conn, f"{base}:sha256")
    finally:
        conn.close()


def test_flujo_dibujar_red_journal_y_export(tmp_path):
    """Proyecto nuevo → edit_session → altas por journal → export con la red."""
    paths = create_project(tmp_path, "flujo", "EPSG:2154", crs_wkt=WKT_2154)

    sc = Scenario.edit_session(paths.gpkg_path)
    try:
        assert sc.docs["network"].nodes == {}
        assert sc.add_node("n1", {"x": 1000.0, "y": 2000.0})
        assert sc.add_node("n2", {"x": 1100.0, "y": 2000.0})
        assert sc.add_link("l1", {
            "from_id": "n1", "to_id": "n2", "length": 100.0,
            "freespeed": 13.89, "capacity": 600.0, "permlanes": 1.0,
            "modes": "car"})
        sc.sync_nodes_table()
        sc.sync_links_table()
        sc.conn.commit()
    finally:
        sc.close()

    conn = _open(paths.gpkg_path)
    try:
        assert conn.execute(
            "SELECT id FROM mk_nodes ORDER BY id").fetchall() == [
                ("n1",), ("n2",)]
        assert conn.execute(
            "SELECT id FROM mk_links").fetchall() == [("l1",)]
    finally:
        conn.close()

    out_dir = tmp_path / "export"
    loaded = Scenario.load(paths.project_dir, crs=paths.crs,
                           journal=paths.gpkg_path)
    try:
        assert loaded.parse_errors == []
        assert loaded.journal_report == {"applied": 3, "ignored": []}
        payload = loaded.export(str(out_dir))
    finally:
        loaded.close()

    assert payload["crs"] == "EPSG:2154"
    assert payload["crs_confirmed"] is True
    doc = load_file(str(out_dir / "network.xml"))
    assert isinstance(doc, NetworkDoc)
    assert set(doc.nodes) == {"n1", "n2"}
    assert set(doc.links) == {"l1"}
    link = doc.links["l1"]
    assert (link.get("from"), link.get("to")) == ("n1", "n2")
    assert doc.root.find("links").get("capperiod") == "01:00:00"
    assert (out_dir / "config.xml").is_file()
    assert (out_dir / "plans.xml").is_file()


# ------------------------------------------------------------ CRS y validación

def test_acepta_wkt_con_epsg_sin_epsg_explicito(tmp_path):
    paths = create_project(tmp_path, "wkt", WKT_2154)
    assert paths.crs == "EPSG:2154" and paths.epsg == 2154
    conn = _open(paths.gpkg_path)
    try:
        definition = conn.execute(
            "SELECT definition FROM gpkg_spatial_ref_sys WHERE srs_id=2154"
        ).fetchone()[0]
        assert definition == WKT_2154
    finally:
        conn.close()


def test_crs_geografico_se_permite_y_se_marca_confirmado(tmp_path):
    """Decisión de diseño: matsimkit no bloquea grados; la UI es quien avisa."""
    paths = create_project(tmp_path, "grados", "EPSG:4326", crs_wkt=None)
    assert paths.crs == "EPSG:4326" and paths.epsg == 4326
    conn = _open(paths.gpkg_path)
    try:
        assert storage.get_meta(conn, "scenario:crs") == "EPSG:4326"
        assert storage.get_meta(conn, "scenario:crs_confirmed") == "True"
    finally:
        conn.close()
    doc = load_file(paths.config_path)
    assert doc.param("global", "coordinateSystem") == "EPSG:4326"


def test_rechaza_wkt_sin_epsg(tmp_path):
    with pytest.raises(ValueError, match="AUTHORITY/ID"):
        create_project(tmp_path, "sin_epsg",
                       'PROJCS["sin codigo",GEOGCS["x"]]')


@pytest.mark.parametrize("crs", ["", "   ", "no-es-un-crs", "EPSG:", "EPSG:0"])
def test_rechaza_crs_invalido(tmp_path, crs):
    with pytest.raises(ValueError):
        create_project(tmp_path, "crs_malo", crs)


@pytest.mark.parametrize("name", [
    "", "   ", ".", "..", ".oculto", "a/b", r"a\b", "a:b", "a*b", "a?b",
    "a\"b", "a<b", "a|b", "a\x01b", "nombre.", "CON", "con.txt", "NUL",
    "COM1", "LPT9", "x" * 121,
])
def test_rechaza_nombres_inseguros(tmp_path, name):
    with pytest.raises(ValueError):
        create_project(tmp_path, name, "EPSG:2154", crs_wkt=WKT_2154)


def test_validate_project_name_acepta_acentos_espacios_y_guiones():
    assert validate_project_name("  Área Metropolitana-2026  ") == (
        "Área Metropolitana-2026")


def test_rechaza_destino_que_es_archivo(tmp_path):
    dest_file = tmp_path / "archivo.txt"
    dest_file.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="es un archivo"):
        create_project(dest_file, "demo", "EPSG:2154", crs_wkt=WKT_2154)


def test_rechaza_ruta_de_proyecto_que_es_archivo(tmp_path):
    (tmp_path / "demo").write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="es un archivo"):
        create_project(tmp_path, "demo", "EPSG:2154", crs_wkt=WKT_2154)


def test_validate_request_no_escribe(tmp_path):
    paths = validate_project_request(tmp_path, "solo_validar", "EPSG:2154",
                                     crs_wkt=WKT_2154)
    assert isinstance(paths, ProjectPaths)
    assert not os.path.exists(paths.project_dir)
    assert existing_project_entries(paths.project_dir) == []


# --------------------------------------------------------------- sobrescritura

def test_segundo_intento_sin_overwrite_falla_y_no_toca_nada(tmp_path):
    paths = create_project(tmp_path, "existente", "EPSG:2154",
                           crs_wkt=WKT_2154)
    conn = _open(paths.gpkg_path)
    try:
        conn.execute("INSERT INTO mk_nodes(id, x, y) VALUES ('n1', 1, 2)")
        conn.commit()
    finally:
        conn.close()
    before = open(paths.config_path, "rb").read()

    with pytest.raises(FileExistsError) as info:
        create_project(tmp_path, "existente", "EPSG:2154", crs_wkt=WKT_2154)
    assert "ya existe" in str(info.value)
    assert paths.project_dir in str(info.value)

    conn = _open(paths.gpkg_path)
    try:
        assert conn.execute("SELECT id FROM mk_nodes").fetchall() == [("n1",)]
    finally:
        conn.close()
    assert open(paths.config_path, "rb").read() == before


def test_overwrite_recrea_gpkg_y_config_y_conserva_otros_archivos(tmp_path):
    paths = create_project(tmp_path, "rehacer", "EPSG:2154",
                           crs_wkt=WKT_2154)
    conn = _open(paths.gpkg_path)
    try:
        conn.execute("INSERT INTO mk_nodes(id, x, y) VALUES ('viejo', 1, 2)")
        conn.commit()
    finally:
        conn.close()
    marker = os.path.join(paths.project_dir, "notas.txt")
    open(marker, "w", encoding="utf-8").write("mío")

    again = create_project(tmp_path, "rehacer", "EPSG:3857",
                           crs_wkt=None, overwrite=True)

    assert again.gpkg_path == paths.gpkg_path
    assert again.crs == "EPSG:3857"
    conn = _open(again.gpkg_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM mk_nodes").fetchone()[0] == 0
        assert conn.execute(
            "SELECT srs_id FROM gpkg_geometry_columns WHERE table_name='mk_nodes'"
        ).fetchone()[0] == 3857
    finally:
        conn.close()
    assert os.path.isfile(marker)
    doc = load_file(again.config_path)
    assert doc.param("global", "coordinateSystem") == "EPSG:3857"


def test_conflicto_por_archivo_ajeno_sin_overwrite(tmp_path):
    project_dir = tmp_path / "ajeno"
    project_dir.mkdir()
    (project_dir / "leeme.txt").write_text("x", encoding="utf-8")
    with pytest.raises(FileExistsError) as info:
        create_project(tmp_path, "ajeno", "EPSG:2154", crs_wkt=WKT_2154)
    assert "leeme.txt" in str(info.value)
    assert not os.path.exists(project_dir / "ajeno.gpkg")


def test_overwrite_fallido_restaura_gpkg_y_config_anteriores(
        tmp_path, monkeypatch):
    """Si el segundo replace falla, no queda config nuevo con GPKG viejo."""
    paths = create_project(tmp_path, "rollback", "EPSG:2154",
                           crs_wkt=WKT_2154)
    conn = _open(paths.gpkg_path)
    try:
        conn.execute("INSERT INTO mk_nodes(id, x, y) VALUES ('viejo', 1, 2)")
        conn.commit()
    finally:
        conn.close()
    old_gpkg = open(paths.gpkg_path, "rb").read()
    old_config = open(paths.config_path, "rb").read()
    real_replace = os.replace

    def flaky_replace(src, dst):
        if str(src).endswith("config.xml.tmp") \
                and str(dst).endswith("config.xml"):
            raise OSError("simulado: config.xml bloqueado")
        return real_replace(src, dst)

    monkeypatch.setattr(project_setup.os, "replace", flaky_replace)
    with pytest.raises(OSError, match="restaur"):
        create_project(tmp_path, "rollback", "EPSG:3857", crs_wkt=None,
                       overwrite=True)

    assert open(paths.gpkg_path, "rb").read() == old_gpkg
    assert open(paths.config_path, "rb").read() == old_config
    conn = _open(paths.gpkg_path)
    try:
        assert conn.execute("SELECT id FROM mk_nodes").fetchall() == [
            ("viejo",)]
    finally:
        conn.close()
    # Ni temporales ni respaldos huérfanos tras el rollback.
    assert [name for name in os.listdir(paths.project_dir)
            if name.endswith((".tmp", ".bak"))] == []
