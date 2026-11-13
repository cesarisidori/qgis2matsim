"""Pruebas de la lógica de exportación del plugin, sin QGIS.

`export_logic.do_export` replica el flujo de `matsimkit export`: lee el
escenario origen del GPKG de sesión, carga con `journal=gpkg`, exporta y resume
`export.json`. Los fixtures son los de la suite F1, así que el resultado
contrastado es el comportamiento real de `session.py` (sin ediciones ⇒
verbatim; con journal ⇒ reserialized).
"""

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO / "plugin" / "qgis2matsim"
FIXTURES = REPO / "tests" / "fixtures"
SCENARIO = FIXTURES / "scenario_min"

if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

_SPEC = importlib.util.spec_from_file_location(
    "qgis2matsim_export_logic", PLUGIN_DIR / "export_logic.py")
export_logic = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(export_logic)

do_export = export_logic.do_export
read_gpkg_formats = export_logic.read_gpkg_formats
read_gpkg_source = export_logic.read_gpkg_source
validate_export_paths = export_logic.validate_export_paths

from matsimkit import Scenario, storage  # noqa: E402 - tras fijar sys.path


def _load_session(tmp_path, crs="EPSG:2154", name="sesion.gpkg"):
    """GPKG de sesión real (mismo camino que el diálogo de importación)."""
    gpkg = tmp_path / name
    sc = Scenario.load(str(SCENARIO), out_gpkg=str(gpkg), crs=crs)
    sc.close()
    return gpkg


def test_export_sin_ediciones_es_verbatim(tmp_path):
    gpkg = _load_session(tmp_path)
    out_dir = tmp_path / "out"
    pasos = []
    ok, msg, summary = do_export(str(gpkg), str(out_dir), progress=pasos.append)

    assert ok is True, msg
    assert pasos == [10, 30, 70, 90]
    assert summary["export_json"] == str(out_dir / "export.json")
    assert summary["crs"] == "EPSG:2154"
    assert (out_dir / "network.xml").read_bytes() == (
        SCENARIO / "network.xml").read_bytes()
    statuses = {entry["file"]: entry["status"] for entry in summary["files"]}
    assert statuses["network.xml"] == "verbatim"
    assert set(statuses.values()) == {"verbatim"}
    assert summary["counts"]["verbatim"] == len(summary["files"])
    # GPKG sin journal: el replay se ejecuta y no aplica nada.
    assert summary["journal"] == {"applied": 0, "ignored": []}
    assert "verbatim" in msg and "aplicado=0" in msg


def test_export_con_journal_reserializa(tmp_path):
    gpkg = _load_session(tmp_path)
    sc = Scenario.load(str(SCENARIO), crs="EPSG:2154")
    sc.conn = storage.open_gpkg(str(gpkg))
    try:
        assert sc.edit_attr("network", "l1", "length", "321.0")
        assert sc.edit_attr("config", "qsim", "param:endTime", "31:45:00")
        sc.conn.commit()
    finally:
        sc.close()

    out_dir = tmp_path / "out"
    ok, msg, summary = do_export(str(gpkg), str(out_dir))
    assert ok is True, msg
    statuses = {entry["file"]: entry["status"] for entry in summary["files"]}
    assert statuses["network.xml"] == "reserialized"
    assert statuses["config.xml"] == "reserialized"
    assert statuses["population.xml"] == "verbatim"
    assert summary["journal"]["applied"] == 2
    assert summary["journal"]["ignored"] == []
    assert "aplicado=2" in msg

    exported = Scenario.load(str(out_dir), crs="EPSG:2154")
    try:
        assert exported.docs["network"].links["l1"].node.attrs["length"] == "321.0"
        assert exported.docs["config"].param("qsim", "endTime") == "31:45:00"
    finally:
        exported.close()


def test_export_dir_no_vacio_exige_overwrite(tmp_path):
    gpkg = _load_session(tmp_path)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    (out_dir / "previo.txt").write_text("no tocar", encoding="utf-8")

    ok, msg, summary = do_export(str(gpkg), str(out_dir))
    assert ok is False
    assert summary is None
    assert "no está vacío" in msg and "Permitir" in msg
    assert (out_dir / "previo.txt").exists()

    ok, msg, summary = do_export(str(gpkg), str(out_dir), overwrite=True)
    assert ok is True, msg
    assert summary["counts"]["verbatim"] > 0
    assert (out_dir / "export.json").exists()


def test_export_sin_crs_bloqueado(tmp_path):
    gpkg = _load_session(tmp_path, crs=None, name="sin_crs.gpkg")
    ok, msg, summary = do_export(str(gpkg), str(tmp_path / "out"))

    assert ok is False
    assert summary is None
    assert "CRS-001" in msg and "CRS" in msg
    assert not (tmp_path / "out" / "export.json").exists()


def test_export_formats_filtra_y_marca_orphan(tmp_path):
    gpkg = _load_session(tmp_path)
    out_dir = tmp_path / "out"
    ok, msg, summary = do_export(str(gpkg), str(out_dir),
                                 formats=["network", "config"])

    assert ok is True, msg
    assert (out_dir / "network.xml").exists()
    assert not (out_dir / "population.xml").exists()
    orphans = [entry["file"] for entry in summary["files"]
               if entry["status"] == "orphan"]
    assert "population.xml" in orphans
    assert summary["counts"]["orphan"] == len(orphans)
    payload = json.loads((out_dir / "export.json").read_text(encoding="utf-8"))
    assert [entry["file"] for entry in payload["files"]
            if entry["status"] == "orphan"] == orphans


def test_export_ok_aunque_no_se_relea_export_json(tmp_path, monkeypatch):
    """P4: el payload de `sc.export` manda; la relectura es solo verificación."""
    gpkg = _load_session(tmp_path)
    out_dir = tmp_path / "out"

    def boom(*_args, **_kwargs):
        raise ValueError("json ilegible")

    monkeypatch.setattr(export_logic.json, "load", boom)

    ok, msg, summary = do_export(str(gpkg), str(out_dir))

    assert ok is True, msg
    assert "Aviso" in msg and "en memoria" in msg
    assert (out_dir / "export.json").exists()
    assert summary["files"]
    assert summary["counts"]["verbatim"] == len(summary["files"])


def test_validaciones_de_entrada(tmp_path):
    out_dir = tmp_path / "out"

    ok, msg, _ = do_export("", str(out_dir))
    assert ok is False and "GeoPackage" in msg

    ok, msg, _ = do_export(str(tmp_path / "no_existe.gpkg"), str(out_dir))
    assert ok is False and "no existe" in msg

    gpkg = _load_session(tmp_path)
    ok, msg, _ = do_export(str(gpkg), "")
    assert ok is False and "directorio de salida" in msg

    archivo = tmp_path / "archivo.txt"
    archivo.write_text("x", encoding="utf-8")
    ok, msg, _ = do_export(str(gpkg), str(archivo))
    assert ok is False and "no es un directorio" in msg

    falso = tmp_path / "falso.gpkg"
    sqlite3.connect(str(falso)).close()
    ok, msg, _ = do_export(str(falso), str(out_dir))
    assert ok is False and "escenario registrado" in msg


def test_read_gpkg_source_y_formatos(tmp_path):
    gpkg = _load_session(tmp_path)
    assert read_gpkg_source(str(gpkg)) == str(SCENARIO)
    formats = read_gpkg_formats(str(gpkg))
    assert "network" in formats and "config" in formats and "population" in formats
    assert formats == tuple(sorted(formats))
    assert "unknown" not in formats
    assert read_gpkg_formats("") == ()
    assert read_gpkg_formats(str(tmp_path / "no_existe.gpkg")) == ()
    assert read_gpkg_source(str(tmp_path / "no_existe.gpkg")) is None


def test_read_gpkg_source_distingue_corrupto(tmp_path):
    """P6: un sqlite corrupto/bloqueado no es un GPKG "sin escenario"."""
    corrupto = tmp_path / "corrupto.gpkg"
    corrupto.write_text("no es un gpkg", encoding="utf-8")

    with pytest.raises(export_logic.GpkgReadError):
        read_gpkg_source(str(corrupto))

    msg = validate_export_paths(str(corrupto), str(tmp_path / "out"))
    assert "bloqueado o corrupto" in msg
    assert "escenario registrado" not in msg


def test_validate_export_paths(tmp_path):
    gpkg = _load_session(tmp_path)
    out_dir = tmp_path / "out"

    assert "GeoPackage" in validate_export_paths("", str(out_dir))
    assert "no existe" in validate_export_paths(str(tmp_path / "no.gpkg"), str(out_dir))
    assert "directorio de salida" in validate_export_paths(str(gpkg), "")
    assert validate_export_paths(str(gpkg), str(out_dir)) is None

    out_dir.mkdir()
    (out_dir / "x.txt").write_text("x", encoding="utf-8")
    assert "no está vacío" in validate_export_paths(str(gpkg), str(out_dir))
    assert validate_export_paths(str(gpkg), str(out_dir), overwrite=True) is None
