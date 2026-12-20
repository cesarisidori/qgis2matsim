"""Validación/escape de argumentos SQL en `scripts/prepare_rosario_data.py`."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "prepare_rosario_data", REPO / "scripts" / "prepare_rosario_data.py")
prepare = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(prepare)


# --------------------------------------------------------------- --dept

@pytest.mark.parametrize("dept", ["", "082054", "82", "0"])
def test_validate_dept_acepta_digitos_y_vacio(dept):
    assert prepare.validate_dept(dept) == dept


@pytest.mark.parametrize("dept", ["08a", "082054'", " 82", "82\n", "82;DROP"])
def test_validate_dept_rechaza_no_digitos(dept):
    with pytest.raises(ValueError, match="dept"):
        prepare.validate_dept(dept)


# --------------------------------------------------------------- --bbox

def test_parse_bbox_valido():
    assert prepare.parse_bbox("-60.88,-33.14,-60.60,-32.85") == (
        -60.88, -33.14, -60.60, -32.85)
    assert prepare.parse_bbox(" -180,-90,180,90 ") == (-180.0, -90.0,
                                                       180.0, 90.0)


@pytest.mark.parametrize("text", [
    "1,2,3",                    # 3 floats
    "1,2,3,4,5",                # 5 floats
    "a,0,1,2",                  # no numérico
    "nan,0,1,2",                # no finito
    "0,0,inf,2",                # no finito
    "-181,0,1,2",               # xmin fuera de rango
    "0,0,181,2",                # xmax fuera de rango
    "0,-91,1,2",                # ymin fuera de rango
    "0,0,1,91",                 # ymax fuera de rango
    "2,0,1,2",                  # xmin >= xmax
    "0,2,1,2",                  # ymin >= ymax
    "0,0,0,1",                  # xmin == xmax
])
def test_parse_bbox_rechaza_invalidos(text):
    with pytest.raises(ValueError, match="bbox"):
        prepare.parse_bbox(text)


def test_validate_bbox_directo_rechaza_tupla_invalida():
    with pytest.raises(ValueError, match="bbox"):
        prepare.validate_bbox((-60.0, -33.0, -61.0, -32.0))
    with pytest.raises(ValueError, match="bbox"):
        prepare.validate_bbox((float("nan"), 0.0, 1.0, 1.0))


# --------------------------------------------------------------- SQL

def test_sql_literal_escapa_comilla_simple():
    assert prepare.sql_literal("O'Hara") == "'O''Hara'"
    assert prepare.sql_literal("a'b'c") == "'a''b''c'"
    assert prepare.sql_literal("sin comillas") == "'sin comillas'"
    assert prepare.sql_literal(None) == "''"


def test_clip_departamento_escapa_sql_en_ogr2ogr_y_duckdb(
        tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(prepare, "run", lambda cmd: calls.append(cmd))
    out = tmp_path / "o'brien"
    out.mkdir()
    shp = tmp_path / "sh'p.shp"
    shp.write_bytes(b"x")

    monkeypatch.setattr(
        prepare.shutil, "which",
        lambda name: "/usr/bin/ogr2ogr" if name == "ogr2ogr" else None)
    prepare.clip_departamento(shp, out, "08'2054")
    where = calls[-1][calls[-1].index("-where") + 1]
    assert where == "LINK LIKE '08''2054%'"

    calls.clear()
    monkeypatch.setattr(
        prepare.shutil, "which",
        lambda name: "/usr/bin/duckdb" if name == "duckdb" else None)
    prepare.clip_departamento(shp, out, "082054")
    sql = calls[-1][-1]
    assert "ST_Read('" + str(shp).replace("'", "''") + "')" in sql
    assert "LINK LIKE '082054%'" in sql
    dest_lit = "'" + str(out / "radios_rosario.geojson").replace(
        "'", "''") + "'"
    assert f"TO {dest_lit}" in sql


def test_download_overture_release_configurable_y_sql_escapado(
        tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(prepare, "run", lambda cmd: calls.append(cmd))
    monkeypatch.setattr(
        prepare.shutil, "which",
        lambda name: "/usr/bin/duckdb" if name == "duckdb" else None)
    out = tmp_path / "a'b"
    dest = prepare.download_overture(
        out, (-60.88, -33.14, -60.60, -32.85), release="2030-01-01.0")
    sql = calls[-1][-1]
    assert "release/2030-01-01.0/theme=buildings" in sql
    lit = "'" + str(dest).replace("'", "''") + "'"
    assert f"TO {lit}" in sql
    assert "bbox.xmin >= -60.88" in sql


def test_overture_release_por_cli_default_y_override():
    parser = prepare.build_parser()
    args = parser.parse_args(["--out", "salida"])
    assert args.dept == prepare.DEPARTAMENTO_DEFAULT == "082054"
    assert args.overture_release == prepare.OVERTURE_RELEASE == "2026-12-16.0"
    assert args.bbox is None
    custom = parser.parse_args([
        "--out", "salida",
        "--bbox=-60.88,-33.14,-60.60,-32.85",
        "--dept", "082054",
        "--overture-release", "2030-01-01.0",
    ])
    assert custom.bbox == (-60.88, -33.14, -60.60, -32.85)
    assert custom.overture_release == "2030-01-01.0"
    assert "release/2030-01-01.0" in prepare.overture_s3(
        custom.overture_release)


def test_download_overture_sql_emite_source_overture(tmp_path, monkeypatch):
    """La rama DuckDB selecciona `'overture' AS source`: el reporte de
    atribución ODbL del pipeline necesita el campo en la capa."""
    calls = []
    monkeypatch.setattr(prepare, "run", lambda cmd: calls.append(cmd))
    monkeypatch.setattr(
        prepare.shutil, "which",
        lambda name: "/usr/bin/duckdb" if name == "duckdb" else None)
    dest = prepare.download_overture(tmp_path, (-60.88, -33.14, -60.60, -32.85))
    sql = calls[-1][-1]
    assert "'overture' AS source" in sql


def test_tag_overture_source_agrega_source_al_geojson(tmp_path):
    """El GeoJSON del CLI de Overture queda etiquetado con `source`."""
    dest = tmp_path / "edificios.geojson"
    dest.write_text(
        '{"type": "FeatureCollection", "features": ['
        '{"type": "Feature", "properties": {"id": "b1"},'
        ' "geometry": {"type": "Point", "coordinates": [1, 2]}},'
        '{"type": "Feature", "properties": {"id": "b2", "source": "overture"},'
        ' "geometry": {"type": "Point", "coordinates": [3, 4]}}]}',
        encoding="utf-8")
    prepare._tag_overture_source(dest)
    data = json.loads(dest.read_text(encoding="utf-8"))
    assert [f["properties"]["source"] for f in data["features"]] == \
        ["overture", "overture"]


def test_tag_overture_source_properties_null_o_ausentes(tmp_path):
    """Features con `properties` null o ausente reciben el tag (el dict
    no puede quedar huérfano)."""
    dest = tmp_path / "edificios.geojson"
    dest.write_text(
        '{"type": "FeatureCollection", "features": ['
        '{"type": "Feature", "id": "b1",'
        ' "geometry": {"type": "Point", "coordinates": [1, 2]}},'
        '{"type": "Feature", "id": "b2", "properties": null,'
        ' "geometry": {"type": "Point", "coordinates": [3, 4]}}]}',
        encoding="utf-8")
    prepare._tag_overture_source(dest)
    data = json.loads(dest.read_text(encoding="utf-8"))
    assert data["features"][0]["properties"]["source"] == "overture"
    assert data["features"][1]["properties"]["source"] == "overture"


def test_tag_overture_source_sin_archivo_no_falla(tmp_path):
    prepare._tag_overture_source(tmp_path / "missing.geojson")


def test_cli_rechaza_dept_y_bbox_invalidos():
    parser = prepare.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["--out", "salida", "--dept", "08a"])
    with pytest.raises(SystemExit):
        parser.parse_args(["--out", "salida", "--bbox", "0,0,1"])
