"""Pruebas de la lógica de importación del plugin, sin QGIS.

Importa `plugin/qgis2matsim/import_logic.py` por ruta (no carga el paquete del
plugin, que depende de `qgis.*`) y usa los fixtures de la suite F1. Vive fuera
de `tests/` para no contaminar el núcleo: se ejecuta con
`python -m pytest -q plugin_tests`.
"""

import importlib.util
import os
import sqlite3
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO / "plugin" / "qgis2matsim"
FIXTURES = REPO / "tests" / "fixtures"

if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

_SPEC = importlib.util.spec_from_file_location(
    "qgis2matsim_import_logic", PLUGIN_DIR / "import_logic.py")
import_logic = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(import_logic)

_do_import = import_logic._do_import
gpkg_spatial_layers = import_logic.gpkg_spatial_layers
parse_pop_limit = import_logic.parse_pop_limit
validate_gpkg_target = import_logic.validate_gpkg_target

ESPATIALES = ("mk_facilities", "mk_links", "mk_nodes", "mk_stops")


def test_import_ok_con_crs(tmp_path):
    gpkg = tmp_path / "escenario.gpkg"
    pasos = []
    ok, msg, layers = _do_import(str(FIXTURES / "scenario_min"), "EPSG:2154",
                                 str(gpkg), progress=pasos.append)

    assert ok is True, msg
    assert gpkg.exists()
    assert layers == ESPATIALES
    assert pasos == [10, 90]
    assert "importado" in msg
    assert "CRS no confirmado" not in msg

    conn = sqlite3.connect(str(gpkg))
    try:
        confirmado = conn.execute(
            "SELECT value FROM mk_scenario_meta WHERE key='scenario:crs_confirmed'"
        ).fetchone()[0]
        nodos = conn.execute("SELECT COUNT(*) FROM mk_nodes").fetchone()[0]
    finally:
        conn.close()
    assert confirmado == "True"
    assert nodos > 0


def test_import_sin_crs_no_genera_capas(tmp_path):
    gpkg = tmp_path / "sin_crs.gpkg"
    ok, msg, layers = _do_import(str(FIXTURES / "scenario_min"), None, str(gpkg))

    assert ok is True, msg
    assert layers == ()
    assert "CRS no confirmado" in msg
    assert gpkg_spatial_layers(str(gpkg)) == ()


def test_import_gpkg_existente_respeta_overwrite(tmp_path):
    gpkg = tmp_path / "existente.gpkg"
    ok, msg, layers = _do_import(str(FIXTURES / "scenario_min"), "EPSG:2154",
                                 str(gpkg))
    assert ok is True, msg
    assert layers == ESPATIALES

    ok, msg, layers = _do_import(str(FIXTURES / "scenario_min"), "EPSG:2154",
                                 str(gpkg))
    assert ok is False
    assert "ya existe" in msg
    assert "Reemplazar" in msg
    assert layers == ()

    ok, msg, layers = _do_import(str(FIXTURES / "scenario_min"), "EPSG:2154",
                                 str(gpkg), overwrite=True)
    assert ok is True, msg
    assert layers == ESPATIALES


def test_import_parse_error_no_se_reporta_como_exito(tmp_path):
    gpkg = tmp_path / "corrupto.gpkg"
    ok, msg, layers = _do_import(str(FIXTURES / "corrupt"), "EPSG:2154",
                                 str(gpkg))

    assert ok is False
    assert "parseo" in msg
    assert "broken.xml" in msg
    assert layers == ()
    # matsimkit materializa el GPKG antes de comprobar parse_errors: se avisa
    # de que quedó incompleto en vez de borrarlo por nuestra cuenta.
    assert gpkg.exists()


def test_import_pop_limit_limita_personas(tmp_path):
    """B1.3: el límite llega hasta Scenario.load y recorta ANTES del GPKG."""
    gpkg = tmp_path / "limitado.gpkg"
    ok, msg, layers = _do_import(str(FIXTURES / "scenario_min"), "EPSG:2154",
                                 str(gpkg), pop_limit=1)

    assert ok is True, msg
    assert layers == ESPATIALES
    conn = sqlite3.connect(str(gpkg))
    try:
        personas = conn.execute("SELECT COUNT(*) FROM mk_persons").fetchone()[0]
        planes = conn.execute("SELECT COUNT(*) FROM mk_plans").fetchone()[0]
    finally:
        conn.close()
    assert personas == 1
    assert planes == 1


def test_parse_pop_limit_vacio_es_sin_limite():
    assert parse_pop_limit("") is None
    assert parse_pop_limit(None) is None
    assert parse_pop_limit("   ") is None
    assert parse_pop_limit(" 7 ") == 7


@pytest.mark.parametrize("texto", ["0", "-1", "abc", "1.5", "1e3"])
def test_parse_pop_limit_rechaza_invalidos(texto):
    with pytest.raises(ValueError):
        parse_pop_limit(texto)


def test_validaciones_de_entrada(tmp_path):
    gpkg = tmp_path / "x.gpkg"
    ok, msg, _ = _do_import(str(tmp_path / "no_existe"), "EPSG:2154", str(gpkg))
    assert ok is False and "no existe" in msg

    ok, msg, _ = _do_import("", "EPSG:2154", str(gpkg))
    assert ok is False and "directorio" in msg.lower()

    ok, msg, _ = _do_import(str(FIXTURES / "scenario_min"), "EPSG:2154", "")
    assert ok is False and "GeoPackage" in msg

    ok, msg, _ = _do_import(str(FIXTURES / "scenario_min"), "EPSG:2154",
                            str(tmp_path / "x.sqlite"))
    assert ok is False and ".gpkg" in msg


def test_gpkg_spatial_layers_tolera_ausente(tmp_path):
    assert gpkg_spatial_layers(str(tmp_path / "no_existe.gpkg")) == ()
    roto = tmp_path / "roto.gpkg"
    roto.write_bytes(b"no es un sqlite")
    assert gpkg_spatial_layers(str(roto)) == ()


def test_validate_gpkg_target(tmp_path):
    assert "Elige" in validate_gpkg_target("  ")

    assert ".gpkg" in validate_gpkg_target(str(tmp_path / "x.sqlite"))

    nuevo = tmp_path / "nuevo.gpkg"
    assert validate_gpkg_target(str(nuevo)) is None

    existente = tmp_path / "existente.gpkg"
    existente.write_bytes(b"")
    error = validate_gpkg_target(str(existente))
    assert "ya existe" in error and "Reemplazar" in error
    assert validate_gpkg_target(str(existente), overwrite=True) is None


def test_suggested_import_gpkg_normaliza_y_respeta_existente(tmp_path):
    scenario = tmp_path / "red"
    scenario.mkdir()
    expected = os.path.normpath(os.path.abspath(str(scenario))) + ".gpkg"
    assert import_logic.suggested_import_gpkg(str(scenario)) == expected
    Path(expected).write_bytes(b"")
    assert import_logic.suggested_import_gpkg(str(scenario)) == ""


def test_auto_import_fallback_reason_gpkg_existente(tmp_path):
    scenario = tmp_path / "red"
    scenario.mkdir()
    gpkg = Path(str(scenario) + ".gpkg")
    gpkg.write_bytes(b"")

    # `suggested_import_gpkg` devuelve "" cuando el destino ya existe: el
    # motivo debe deducir la ruta para no auto-importar sin confirmación.
    assert "ya existe" in import_logic.auto_import_fallback_reason(
        str(scenario), "")
    assert "ya existe" in import_logic.auto_import_fallback_reason(
        str(scenario), str(gpkg))


def test_auto_import_fallback_reason_normal(tmp_path):
    scenario = tmp_path / "red"
    scenario.mkdir()
    (scenario / "network.xml").write_text("<network/>", encoding="utf-8")
    gpkg = str(scenario) + ".gpkg"

    assert import_logic.auto_import_fallback_reason(str(scenario), gpkg) == ""
    assert import_logic.auto_import_fallback_reason(str(scenario), "") == ""


def test_auto_import_fallback_reason_escenario_grande(tmp_path, monkeypatch):
    scenario = tmp_path / "red"
    scenario.mkdir()
    monkeypatch.setattr(import_logic, "large_import_warning",
                        lambda *args, **kwargs: "aviso de RAM")
    reason = import_logic.auto_import_fallback_reason(
        str(scenario), str(scenario) + ".gpkg")
    assert "confirmación" in reason
