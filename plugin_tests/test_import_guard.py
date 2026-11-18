"""Límite de seguridad de la importación (umbral de RAM) y traceback en el log.

La lógica es pura (sin Qt): el diálogo solo pinta el `QMessageBox` con el texto
de `large_import_warning`, y la tarea registra el traceback con `on_error`.
"""

import importlib.util
import os
import sqlite3
import sys
import pytest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO / "plugin" / "qgis2matsim"

if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

_SPEC = importlib.util.spec_from_file_location(
    "qgis2matsim_import_logic_guard", PLUGIN_DIR / "import_logic.py")
import_logic = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(import_logic)

COMPRESSED_EXPANSION_FACTOR = import_logic.COMPRESSED_EXPANSION_FACTOR
LARGE_IMPORT_MB = import_logic.LARGE_IMPORT_MB
_do_import = import_logic._do_import
compression_kind = import_logic.compression_kind
estimated_xml_bytes = import_logic.estimated_xml_bytes
gpkg_row_counts = import_logic.gpkg_row_counts
large_import_warning = import_logic.large_import_warning
scenario_xml_bytes = import_logic.scenario_xml_bytes
scenario_xml_files = import_logic.scenario_xml_files


def _touch(path, size):
    """Crea un archivo disperso de `size` bytes (sin escribir 50 MB reales)."""
    with open(path, "wb") as fh:
        fh.truncate(size)


def test_scenario_xml_files_solo_xml_de_primer_nivel(tmp_path):
    (tmp_path / "network.xml").write_text("<network/>", encoding="utf-8")
    (tmp_path / "population.xml.gz").write_bytes(b"x")
    (tmp_path / "leeme.txt").write_text("no es xml", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "anidado.xml").write_text("<x/>", encoding="utf-8")

    files = scenario_xml_files(str(tmp_path))
    assert [name for name, _size in files] == ["network.xml", "population.xml.gz"]
    # El .gz de 1 byte se estima como 1×factor (el XML comprime ~8×).
    assert scenario_xml_bytes(str(tmp_path)) == 10 + int(1 * COMPRESSED_EXPANSION_FACTOR)
    assert scenario_xml_files(str(tmp_path / "no_existe")) == []
    assert scenario_xml_bytes(None) == 0


def test_sufijos_reutilizan_la_constante_de_matsimkit():
    """M9: la lista de sufijos no se duplica en el plugin."""
    from matsimkit.io import XML_SUFFIXES

    assert import_logic._scenario_xml_suffixes() == XML_SUFFIXES


def test_scenario_xml_files_ignora_una_entrada_no_medible(tmp_path):
    """M9: un stat() fallido (symlink roto) no oculta los demás XML."""
    (tmp_path / "network.xml").write_text("<network/>", encoding="utf-8")
    (tmp_path / "roto.xml").symlink_to(tmp_path / "no_existe.xml")

    assert [name for name, _size in scenario_xml_files(str(tmp_path))] == [
        "network.xml"]


def test_estimacion_descomprimida_segun_kind():
    """M4: XML comprimido se estima sobre el tamaño descomprimido."""
    assert compression_kind("network.xml") is None
    assert compression_kind("network.xml.GZ") == "gz"
    assert compression_kind("population.xml.bz2") == "bz2"
    assert compression_kind("population.xml.zst") == "zst"

    assert estimated_xml_bytes("network.xml", 1000) == 1000
    esperado = int(1000 * COMPRESSED_EXPANSION_FACTOR)
    assert COMPRESSED_EXPANSION_FACTOR > 1
    assert estimated_xml_bytes("population.xml.gz", 1000) == esperado
    assert estimated_xml_bytes("population.xml.bz2", 1000) == esperado
    assert estimated_xml_bytes("population.xml.zst", 1000) == esperado
    # Sin tamaño negativo (stat corrupto) no se inventan bytes.
    assert estimated_xml_bytes("population.xml.gz", -5) == 0


def test_umbral_usa_el_tamano_descomprimido_estimado(tmp_path):
    """Un .gz de 20 MB (~160 MB descomprimidos) avisa aunque ocupe <50 MB."""
    _touch(tmp_path / "population.xml.gz", 20 * 1024 * 1024)
    assert large_import_warning(str(tmp_path)) is not None

    # 4 MB comprimidos ×10 = 40 MB estimados: por debajo del umbral.
    (tmp_path / "population.xml.gz").unlink()
    _touch(tmp_path / "population.xml.gz", 4 * 1024 * 1024)
    assert large_import_warning(str(tmp_path)) is None


def test_umbral_de_aviso_50_mb(tmp_path):
    _touch(tmp_path / "population.xml", int(LARGE_IMPORT_MB * 1024 * 1024) - 1)
    assert large_import_warning(str(tmp_path)) is None

    _touch(tmp_path / "population.xml", int(LARGE_IMPORT_MB * 1024 * 1024) + 1)
    warning = large_import_warning(str(tmp_path))
    assert warning is not None
    assert "El XML es grande" in warning
    assert "¿Continuar?" in warning
    assert "pop_limit" in warning

    # El umbral es configurable para tests/uso programático.
    assert large_import_warning(str(tmp_path), limit_mb=1e9) is None


def test_gpkg_row_counts_tolera_ausente_y_roto(tmp_path):
    assert gpkg_row_counts(str(tmp_path / "no_existe.gpkg")) == {}
    roto = tmp_path / "roto.gpkg"
    roto.write_bytes(b"no es sqlite")
    assert gpkg_row_counts(str(roto)) == {}


@pytest.mark.skipif(os.name == "nt",
                    reason="`?` es ilegal en rutas de Windows/NTFS: el archivo "
                           "del fixture no se puede crear; el caso solo existe "
                           "en sistemas POSIX.")
def test_gpkg_row_counts_escapa_ruta_con_signos(tmp_path):
    """M10: `?`/`#` en la ruta no pueden truncar la URI de solo lectura."""
    gpkg = tmp_path / "a?b#c.gpkg"
    conn = sqlite3.connect(str(gpkg))
    try:
        conn.execute("CREATE TABLE mk_persons (id TEXT)")
        conn.execute("INSERT INTO mk_persons VALUES ('p1')")
        conn.commit()
    finally:
        conn.close()

    assert gpkg_row_counts(str(gpkg)) == {"mk_persons": 1}


def test_do_import_entrega_traceback_inesperado(tmp_path, monkeypatch):
    import matsimkit

    def boom(*_args, **_kwargs):
        raise RuntimeError("fallo simulado de matsimkit")

    monkeypatch.setattr(matsimkit.Scenario, "load", staticmethod(boom))
    captured = []
    ok, msg, layers = _do_import(
        str(tmp_path), "EPSG:2154", str(tmp_path / "salida.gpkg"),
        on_error=captured.append)

    assert ok is False
    assert "inesperado" in msg and "fallo simulado" in msg
    assert layers == ()
    assert len(captured) == 1
    assert "Traceback (most recent call last)" in captured[0]
    assert "RuntimeError: fallo simulado de matsimkit" in captured[0]


def test_do_import_entrega_traceback_de_error_catalogado(tmp_path, monkeypatch):
    """Un fallo esperado (GPKG existente) también deja su traceback en el log."""
    import matsimkit

    def boom(*_args, **_kwargs):
        raise FileExistsError("simulado")

    monkeypatch.setattr(matsimkit.Scenario, "load", staticmethod(boom))
    captured = []
    ok, msg, _layers = _do_import(
        str(tmp_path), "EPSG:2154", str(tmp_path / "salida.gpkg"),
        on_error=captured.append)

    assert ok is False and "ya existe" in msg
    assert captured and "FileExistsError: simulado" in captured[0]


def test_do_import_sin_hook_no_falla_sin_excepcion(tmp_path):
    """Sin `on_error` el contrato (ok, mensaje, capas) no cambia."""
    gpkg = tmp_path / "sin_crs.gpkg"
    ok, msg, layers = _do_import(str(REPO / "tests" / "fixtures" / "scenario_min"),
                                 None, str(gpkg))
    assert ok is True, msg
    assert layers == ()
    assert os.path.exists(gpkg)
