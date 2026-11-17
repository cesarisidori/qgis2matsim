"""Ids de link canónicos entre la red de QGIS y los CSV de conteos (F4).

QGIS devuelve ``1.0`` en un campo ``double`` y el CSV puede traer ``1.0``: sin
canonicalizar, `layer_midpoints` y `counts_rows` no casan y «Ningún link del
conteo pertenece a la red» (0 filas) aunque los ids sean los mismos. La
`QgsApplication` headless es la fixture `qgis_app` de `conftest.py`.
"""

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = REPO / "plugin"

for _path in (REPO / "src", PLUGIN_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))


@pytest.fixture
def project(qgis_app):
    from qgis.core import QgsProject

    project = QgsProject.instance()
    project.removeAllMapLayers()
    yield project
    project.removeAllMapLayers()


@pytest.mark.parametrize("value, expected", [
    ("1", "1"),
    (" 1 ", "1"),
    (1, "1"),
    (1.0, "1"),
    ("1.0", "1"),
    ("1.10", "1.1"),
    ("link-1", "link-1"),
    (" link-1 ", "link-1"),
    (None, ""),
    ("", ""),
    ("   ", ""),
])
def test_canonical_link_id(value, expected):
    from qgis2matsim import counts_logic

    assert counts_logic.canonical_link_id(value) == expected


def _network_layer(field_type, cast, ids=(1, 2, 3)):
    from qgis.core import QgsFeature, QgsGeometry, QgsVectorLayer

    layer = QgsVectorLayer(f"LineString?field=id:{field_type}", "links",
                           "memory")
    features = []
    for index in ids:
        feature = QgsFeature(layer.fields())
        feature.setAttribute("id", cast(index))
        feature.setGeometry(QgsGeometry.fromWkt(
            f"LINESTRING(0 {index} 0, 10 {index} 0)"))
        features.append(feature)
    assert layer.dataProvider().addFeatures(features)
    return layer


def _write_counts(path: Path, ids) -> str:
    path.write_text("link_id,volumen_observado\n" + "".join(
        f"{link_id},100\n" for link_id in ids), encoding="utf-8")
    return str(path)


@pytest.mark.parametrize("field_type, cast, csv_ids", [
    ("integer", int, ("1", "2", "3")),
    ("double", float, ("1", "2", "3")),
    ("integer", int, ("1.0", "2.0", "3.0")),
    ("double", float, ("1.0", "2.0", "3.0")),
])
def test_conteos_casan_entre_tipo_de_campo_y_csv(
        tmp_path, qgis_app, field_type, cast, csv_ids):
    from matsimkit import read_counts
    from qgis2matsim import counts_layers, counts_logic

    counts = read_counts(_write_counts(tmp_path / "counts.csv", csv_ids))
    midpoints, field = counts_layers.layer_midpoints(
        _network_layer(field_type, cast))
    assert field == "id"

    rows, missing = counts_logic.counts_rows(counts, midpoints)
    assert len(rows) == 3
    assert missing == []
    assert [row["link_id"] for row in rows] == ["1", "2", "3"]


def test_missing_usa_el_id_canonico(tmp_path, qgis_app):
    from matsimkit import read_counts
    from qgis2matsim import counts_layers, counts_logic

    counts = read_counts(_write_counts(tmp_path / "counts.csv",
                                       ("1.0", "9.0")))
    midpoints, _field = counts_layers.layer_midpoints(
        _network_layer("double", float, ids=(1, 2, 3)))

    rows, missing = counts_logic.counts_rows(counts, midpoints)
    assert [row["link_id"] for row in rows] == ["1"]
    assert missing == ["9"]


def _gpkg_links_layer(tmp_path, link_ids=("L1", "L2", "L3"),
                      fids=(1001, 1002, 1003)):
    """Red real como `mk_links` en un GeoPackage temporal (provider ogr).

    El esquema del GPKG (``fid INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT,
    ...``, ver `src/matsimkit/storage.py`) deja el id de link en la posición 1.
    Una capa `memory` no vale para reproducir el bug: su provider ignora el
    subset de atributos y devuelve todo; OGR sí rellena con ``None`` lo no
    pedido, que es justo lo que rompía ``attributes()[0]``.
    """
    from qgis.core import (QgsCoordinateTransformContext, QgsFeature,
                           QgsGeometry, QgsVectorFileWriter, QgsVectorLayer)

    source = QgsVectorLayer(
        "LineString?crs=EPSG:4326&field=fid:integer&field=id:string"
        "&field=from_id:string&field=to_id:string&field=length:double"
        "&field=freespeed:double&field=capacity:double&field=modes:string"
        "&field=attrs_json:string", "flat", "memory")
    features = []
    for position, (fid, link_id) in enumerate(zip(fids, link_ids), start=1):
        feature = QgsFeature(source.fields())
        feature.setAttribute("fid", fid)
        feature.setAttribute("id", link_id)
        feature.setAttribute("from_id", f"n{position}")
        feature.setAttribute("to_id", f"n{position + 1}")
        feature.setAttribute("length", 10.0)
        feature.setAttribute("freespeed", 13.9)
        feature.setAttribute("capacity", 1800.0)
        feature.setAttribute("modes", "car")
        feature.setAttribute("attrs_json", "{}")
        feature.setGeometry(QgsGeometry.fromWkt(
            f"LINESTRING(0 {position} 0, 10 {position} 0)"))
        features.append(feature)
    assert source.dataProvider().addFeatures(features)

    path = tmp_path / "mk_links.gpkg"
    options = QgsVectorFileWriter.SaveVectorOptions()
    options.driverName = "GPKG"
    options.layerName = "mk_links"
    error, message, _path, _layer = QgsVectorFileWriter.writeAsVectorFormatV3(
        source, str(path), QgsCoordinateTransformContext(), options)
    assert error == QgsVectorFileWriter.NoError, message

    layer = QgsVectorLayer(f"{path}|layername=mk_links", "mk_links", "ogr")
    assert layer.isValid()
    return layer


def test_midpoints_usa_el_campo_id_y_no_la_posicion(tmp_path, qgis_app):
    """Con `fid` en la posición 0, las claves son los ids, no los fid."""
    from qgis2matsim import counts_layers

    layer = _gpkg_links_layer(tmp_path)
    assert layer.providerType() == "ogr"
    assert layer.fields().names()[0] == "fid"
    assert layer.fields().indexOf("id") == 1

    midpoints, field = counts_layers.layer_midpoints(layer)
    assert field == "id"
    assert sorted(midpoints) == ["L1", "L2", "L3"]
    assert "1001" not in midpoints and "1002" not in midpoints
    assert midpoints["L1"] == (5.0, 1.0)  # punto a media longitud


def test_cruce_end_to_end_con_ids_textuales(tmp_path, qgis_app):
    """El cruce con CSV resuelve aunque el id no esté en la posición 0."""
    from matsimkit import read_counts
    from qgis2matsim import counts_layers, counts_logic

    counts = read_counts(_write_counts(tmp_path / "counts.csv",
                                       ("L1", "L2", "L3")))
    midpoints, _field = counts_layers.layer_midpoints(
        _gpkg_links_layer(tmp_path))

    rows, missing = counts_logic.counts_rows(counts, midpoints)
    assert len(rows) == 3
    assert missing == []
    assert [row["link_id"] for row in rows] == ["L1", "L2", "L3"]


def test_geh_casa_con_red_textual_aunque_el_conteo_traiga_decimales(
        project, tmp_path, qgis_app):
    """results ``1.0``/``2.0``/``3.0`` + red GPKG con id TEXT ``1``/``2``/``3``.

    `geh_rows` emite el id canónico, así que la tabla GEH y el join usan los
    mismos valores que la capa «Conteos»: antes el join comparaba ``"1.0"``
    con ``"1"`` y no casaba ninguna fila.
    """
    from matsimkit.calibration import CalibrationResult
    from qgis2matsim import counts_layers, counts_logic

    network = _gpkg_links_layer(tmp_path, link_ids=("1", "2", "3"))
    project.addMapLayer(network)
    assert network.fields().field("id").typeName().lower() == "string"

    results = [CalibrationResult(f"{number}.0", 100, 110.0, 1.0)
               for number in (1, 2, 3)]
    rows = counts_logic.geh_rows(results)
    assert [row["link_id"] for row in rows] == ["1", "2", "3"]

    table = counts_layers.build_geh_table(project, rows, network, "id")
    assert table is not None
    assert table.fields().field("link_id").typeName().lower().startswith("string")
    assert sorted(str(feature["link_id"]) for feature in table.getFeatures()) == [
        "1", "2", "3"]

    assert counts_layers.join_geh_layer(network, table, "id") is True
    assert counts_layers.verify_geh_join(network) is True

    index = network.fields().lookupField("observado")
    matched = [feature.attributes()[index] for feature in network.getFeatures()]
    assert sorted(str(value) for value in matched) == ["100.0"] * 3
