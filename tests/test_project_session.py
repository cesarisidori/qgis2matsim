"""Modo proyecto persistente (``project.json`` junto al GPKG).

Cubre el módulo puro ``matsimkit.project_session``: round-trip
write/read con rutas relativas resueltas, validación de campos y de la
versión de formato, error accionable si falta el GeoPackage, migración
desde un GPKG existente (fixture ``scenario_min`` sin JSON previo) y que
«abrir proyecto» es ``Scenario.edit_session`` sobre el GPKG con el
journal aplicado/diferido correcto, sin reimportar los XML.
"""

import json
import os
import shutil

import pytest

from matsimkit import Scenario, project_setup
from matsimkit.project_session import (PROJECT_FILENAME, ProjectMeta,
                                       discover_project, journal_status,
                                       open_project, project_meta_from_gpkg,
                                       read_project_meta,
                                       write_project_meta,
                                       write_project_meta_from_gpkg)
from matsimkit.storage import (init_gpkg, journal_append, open_gpkg,
                               set_meta)


def _touch(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"<x/>")
    return path


def _imported(tmp_path, fx, dirname="proj"):
    """Escenario copiado + GPKG importado, SIN project.json todavía."""
    proj = tmp_path / dirname
    scenario = proj / "scenario"
    shutil.copytree(fx / "scenario_min", scenario)
    gpkg = proj / "esc.gpkg"
    sc = Scenario.load(str(scenario), out_gpkg=str(gpkg), crs="EPSG:2154")
    sc.close()
    return proj, scenario, gpkg


# -------------------------------------------------------------- write/read

def test_write_read_roundtrip_relativo(tmp_path):
    gpkg = _touch(tmp_path / "esc.gpkg")
    network = _touch(tmp_path / "scenario" / "network.xml")
    meta = ProjectMeta(
        gpkg=str(gpkg), crs="EPSG:2154", crs_confirmed=True, name="demo",
        scenario_dir=str(tmp_path / "scenario"),
        sources={"network": str(network),
                 "config": str(tmp_path / "scenario" / "config.xml")})
    path = write_project_meta(str(tmp_path), meta)
    assert path.endswith(PROJECT_FILENAME)

    payload = json.loads((tmp_path / PROJECT_FILENAME).read_text("utf-8"))
    # Las rutas viajan relativas al propio JSON: la carpeta se puede mover.
    assert payload["gpkg"] == "esc.gpkg"
    assert payload["scenario_dir"] == "scenario"
    assert payload["sources"]["network"].replace("/", os.sep) == os.path.join(
        "scenario", "network.xml")
    assert payload["version"] == 1

    session = read_project_meta(str(tmp_path))
    assert session.gpkg_path == str(gpkg)
    assert session.crs == "EPSG:2154" and session.crs_confirmed is True
    assert session.name == "demo"
    assert session.sources["network"] == str(network)
    assert session.journal_only is False
    # También se puede leer pasando el propio .json.
    assert read_project_meta(path).gpkg_path == str(gpkg)


def test_read_acepta_dict_y_reescribe(tmp_path):
    gpkg = _touch(tmp_path / "esc.gpkg")
    path = write_project_meta(str(tmp_path), {"gpkg": str(gpkg)})
    session = read_project_meta(path)
    assert session.crs is None and session.crs_confirmed is False
    assert session.sources == {} and session.journal_only is True


# ---------------------------------------------------------------- validación

@pytest.mark.parametrize("payload, needle", [
    ({"gpkg": "esc.gpkg"}, "versión"),            # sin version
    ({"version": 99, "gpkg": "esc.gpkg"}, "versión"),
    ({"version": 1}, "'gpkg'"),                   # sin gpkg
    ({"version": 1, "gpkg": ""}, "'gpkg'"),
    ({"version": 1, "gpkg": 3}, "'gpkg'"),
    ({"version": 1, "gpkg": "esc.gpkg", "sources": {"network": 3}}, "sources"),
    ({"version": 1, "gpkg": "esc.gpkg", "crs_confirmed": "sí"}, "crs_confirmed"),
])
def test_read_validacion_de_campos(tmp_path, payload, needle):
    _touch(tmp_path / "esc.gpkg")
    (tmp_path / PROJECT_FILENAME).write_text(json.dumps(payload), "utf-8")
    with pytest.raises(ValueError, match=needle):
        read_project_meta(str(tmp_path))


def test_read_json_roto_es_accionable(tmp_path):
    (tmp_path / PROJECT_FILENAME).write_text("{nope", "utf-8")
    with pytest.raises(ValueError, match="project.json válido"):
        read_project_meta(str(tmp_path))


def test_read_sin_json_es_accionable(tmp_path):
    with pytest.raises(FileNotFoundError, match="Abrir proyecto"):
        read_project_meta(str(tmp_path))


def test_read_gpkg_ausente_es_accionable(tmp_path):
    (tmp_path / PROJECT_FILENAME).write_text(
        json.dumps({"version": 1, "gpkg": "perdido.gpkg"}), "utf-8")
    with pytest.raises(FileNotFoundError, match="reimporta el escenario"):
        read_project_meta(str(tmp_path))


def test_write_sin_gpkg_falla(tmp_path):
    with pytest.raises(ValueError, match="'gpkg'"):
        write_project_meta(str(tmp_path), {"sources": {}})


# --------------------------------------------------------- migración desde GPKG

def test_migracion_desde_gpkg_scenario_min(tmp_path, fx):
    proj, scenario, gpkg = _imported(tmp_path, fx)
    assert not (proj / PROJECT_FILENAME).exists()

    meta = project_meta_from_gpkg(str(gpkg))
    assert meta.crs == "EPSG:2154" and meta.crs_confirmed is True
    assert set(meta.sources) >= {"network", "config", "population"}
    assert meta.sources["network"] == str(scenario / "network.xml")
    assert meta.scenario_dir == str(scenario)

    session = write_project_meta_from_gpkg(str(gpkg))
    assert session.journal_only is False
    assert session.sources["network"] == str(scenario / "network.xml")
    # Sin overwrite no pisa el JSON ya creado.
    with pytest.raises(FileExistsError, match="project.json"):
        write_project_meta_from_gpkg(str(gpkg))


def test_create_project_escribe_project_json(tmp_path):
    paths = project_setup.create_project(
        str(tmp_path), "p1", "EPSG:2154")
    session = read_project_meta(paths.project_dir)
    assert session.gpkg_path == paths.gpkg_path
    assert session.crs == "EPSG:2154" and session.crs_confirmed is True
    assert session.sources["network"] == paths.network_path
    assert session.sources["config"] == paths.config_path
    assert session.sources["population"] == paths.plans_path
    assert session.journal_only is False


# ------------------------------------------------------------------- apertura

def test_abrir_es_edit_session_con_journal(tmp_path, fx):
    proj, _scenario, gpkg = _imported(tmp_path, fx)
    write_project_meta_from_gpkg(str(gpkg))

    # Una edición de red (applied al reabrir) y una de config (deferred).
    sc = Scenario.edit_session(str(gpkg))
    assert sc.journal_report == {"applied": 0, "deferred": 0, "ignored": []}
    assert sc.edit_attr("network", "l1", "capacity", "3000")
    sc.conn.commit()
    sc.close()
    conn = open_gpkg(str(gpkg))
    journal_append(conn, "edit", "module", "qsim", None,
                   {"name": "endTime", "value": "31:45:00"})
    conn.commit()
    conn.close()

    opened = open_project(str(proj))
    assert opened.gpkg_path == str(gpkg)
    assert opened.crs == "EPSG:2154" and opened.crs_confirmed is True
    assert opened.journal_report == {"applied": 1, "deferred": 1,
                                     "ignored": []}
    assert opened.journal_only is False and opened.migrated is False
    assert set(opened.spatial_layers) >= {"mk_nodes", "mk_links"}

    # Y la sesión de edición ve el replay, como siempre.
    sc = Scenario.edit_session(str(gpkg))
    try:
        assert sc.docs["network"].links["l1"].get("capacity") == "3000"
    finally:
        sc.close()


def test_abrir_carpeta_movida_resuelve_relativo(tmp_path, fx):
    proj, _scenario, gpkg = _imported(tmp_path, fx)
    write_project_meta_from_gpkg(str(gpkg))
    moved = tmp_path / "otro_sitio"
    shutil.move(str(proj), str(moved))

    opened = open_project(str(moved))
    assert opened.journal_only is False
    assert opened.session.sources["network"] == str(
        moved / "scenario" / "network.xml")
    # edit_session también resuelve vía el JSON (meta absoluta caducada).
    sc = Scenario.edit_session(str(moved / "esc.gpkg"))
    try:
        assert "network" in sc.docs
    finally:
        sc.close()


def test_abrir_sin_json_sin_migrar_avisa_y_migrando_crea(tmp_path, fx):
    proj, _scenario, gpkg = _imported(tmp_path, fx)

    found = discover_project(str(proj))
    assert found.session is None and found.gpkg_path == str(gpkg)

    opened = open_project(str(proj))  # la UI preguntaría antes (Yes/No)
    assert opened.session is None and opened.migrated is False
    assert any("project.json" in w for w in opened.warnings)
    assert not (proj / PROJECT_FILENAME).exists()

    opened = open_project(str(proj), migrate=True)
    assert opened.migrated is True and opened.session is not None
    assert (proj / PROJECT_FILENAME).exists()
    assert opened.journal_only is False


def test_abrir_solo_journal_sin_red(tmp_path):
    gpkg = tmp_path / "huerfano.gpkg"
    conn = init_gpkg(str(gpkg))
    set_meta(conn, "scenario:src", str(tmp_path / "ya_no"))
    set_meta(conn, "scenario:crs", "EPSG:2154")
    set_meta(conn, "scenario:crs_confirmed", "True")
    set_meta(conn, "file:network.xml:path", str(tmp_path / "ya_no" / "network.xml"))
    set_meta(conn, "file:network.xml:format", "network")
    journal_append(conn, "edit", "link", "l1",
                   {"capacity": "3600"}, {"capacity": "3000"})
    conn.commit()
    conn.close()

    opened = open_project(str(tmp_path), migrate=True)
    assert opened.journal_only is True
    assert opened.journal_report == {"applied": 0, "deferred": 1,
                                     "ignored": []}
    assert any("solo-journal" in w for w in opened.warnings)
    assert journal_status(str(gpkg))["deferred"] == 1


def test_discover_acepta_json_y_gpkg(tmp_path, fx):
    proj, _scenario, gpkg = _imported(tmp_path, fx)
    session = write_project_meta_from_gpkg(str(gpkg))
    assert discover_project(session.path).session.gpkg_path == str(gpkg)
    assert discover_project(str(gpkg)).session.gpkg_path == str(gpkg)
    with pytest.raises(FileNotFoundError, match="No existe"):
        discover_project(str(tmp_path / "nada"))
    vacia = tmp_path / "vacia"
    vacia.mkdir()
    with pytest.raises(FileNotFoundError, match="project.json ni ningún"):
        open_project(str(vacia))


def test_segundo_gpkg_en_la_carpeta_no_pisa_el_json_del_primero(tmp_path, fx):
    """Bug 2: el canónico es del primer proyecto; el segundo va a sidecar."""
    proj, _scenario, gpkg = _imported(tmp_path, fx)
    write_project_meta_from_gpkg(str(gpkg))
    canonical_before = (proj / PROJECT_FILENAME).read_text(encoding="utf-8")

    other = proj / "otro.gpkg"
    sc = Scenario.load(str(proj / "scenario"), out_gpkg=str(other),
                       crs="EPSG:2154")
    sc.close()
    session = write_project_meta_from_gpkg(str(other), overwrite=True)

    assert (proj / PROJECT_FILENAME).read_text(encoding="utf-8") == canonical_before
    assert session.path == str(proj / "otro.project.json")
    assert session.gpkg_path == str(other)
    assert read_project_meta(str(proj)).gpkg_path == str(gpkg)


def test_discover_respeta_el_gpkg_seleccionado(tmp_path, fx):
    """Bug 3: un .gpkg explícito manda sobre el JSON de otro proyecto."""
    proj, _scenario, gpkg = _imported(tmp_path, fx)
    write_project_meta_from_gpkg(str(gpkg))  # canónico → esc.gpkg
    other = proj / "otro.gpkg"
    sc = Scenario.load(str(proj / "scenario"), out_gpkg=str(other),
                       crs="EPSG:2154")
    sc.close()

    found = discover_project(str(other))
    assert found.gpkg_path == str(other)
    assert found.session is None  # el canónico es de esc.gpkg: se ignora


def test_red_corrupta_no_es_exito_silencioso(tmp_path, fx):
    """Bug 4: edit_session falla al parsear → warning, no applied a pelo."""
    proj, scenario, gpkg = _imported(tmp_path, fx)
    write_project_meta_from_gpkg(str(gpkg))
    (scenario / "network.xml").write_text("<network><nodes>", encoding="utf-8")

    opened = open_project(str(proj))
    assert opened.journal_report["applied"] == 0
    assert "warning" in opened.journal_report
    assert any("no se pudo reaplicar el journal" in w
               for w in opened.warnings)


@pytest.mark.parametrize("destino", ["", "   ", "esc.gpkg"])
def test_write_rechaza_rutas_invalidas(tmp_path, destino):
    """Bug 9: sin ruta no se escribe en cwd; un .gpkg no es destino."""
    with pytest.raises(ValueError, match="carpeta del proyecto|GeoPackage"):
        write_project_meta(destino, {"gpkg": "esc.gpkg"})
