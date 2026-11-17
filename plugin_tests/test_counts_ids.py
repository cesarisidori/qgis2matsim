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
