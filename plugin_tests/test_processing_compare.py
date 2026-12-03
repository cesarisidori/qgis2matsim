"""Algoritmo «Comparar escenarios A vs B» (Oleada 3), headless con PyQGIS.

Reusa `compare_logic.compare_outputs`, registra el algoritmo en el registry
real y ejecuta con `processing.run` sobre dos carpetas de salida mínimas.
"""

import sys
from pathlib import Path

import pytest

qgis = pytest.importorskip("qgis")

REPO = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO / "plugin" / "qgis2matsim"
for _path in (REPO / "src", PLUGIN_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))


@pytest.fixture
def provider(qgis_app):
    from qgis.core import QgsApplication

    from qgis2matsim.processing_provider import MatsimProvider

    registry = QgsApplication.processingRegistry()
    implementation = MatsimProvider()
    registry.addProvider(implementation)
    yield implementation
    registry.removeProvider(implementation)


def _write(directory: Path, name: str, text: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(text, encoding="utf-8")


def _output(directory: Path, volumes, capacities):
    lines = ['<links capperiod="01:00:00">']
    for link_id, volume in volumes.items():
        lines.append(f'  <link id="{link_id}" vol_car="{volume}"/>')
    lines.append("</links>")
    _write(directory, "output_links.xml", "\n".join(lines))
    net = ['<network><nodes>',
           '  <node id="a" x="0" y="0"/>',
           '  <node id="b" x="100" y="0"/>',
           '  <node id="c" x="200" y="0"/>',
           '</nodes><links capperiod="01:00:00">']
    for index, (link_id, capacity) in enumerate(capacities.items()):
        net.append(f'  <link id="{link_id}" from="a" to="b" '
                   f'capacity="{capacity}"/>')
    net.append("</links></network>")
    _write(directory, "network.xml", "\n".join(net))
    _write(directory, "modestats.txt",
           "TYPE\tcar\tpt\ndistance\t100\t50\ntravTime\t200\t80\n")
    _write(directory, "scorestats.txt",
           "ITERATION\tavg_executed\n0\t-1.5\n1\t-1.0\n")


def test_proveedor_registra_el_comparador(provider):
    from qgis.core import QgsApplication

    registry = QgsApplication.processingRegistry()
    assert registry.algorithmById("qgis2matsim:compare_scenarios") is not None


def test_compare_scenarios_emite_capa_y_tabla(qgis_app, tmp_path, provider):
    import processing

    from qgis.core import QgsProcessingFeedback, QgsVectorLayer

    output_a = tmp_path / "A"
    output_b = tmp_path / "B"
    _output(output_a, {"1": 1000, "2": 500}, {"1": 3600, "2": 1800})
    _output(output_b, {"1": 30000, "2": 500, "3": 900},
            {"1": 3600, "2": 1800, "3": 900})

    diffs = tmp_path / "diferencias.gpkg"
    stats = tmp_path / "estadisticas.gpkg"
    result = processing.run(
        "qgis2matsim:compare_scenarios",
        {"DIR_A": str(output_a), "DIR_B": str(output_b), "K_FACTOR": 0.10,
         "OUTPUT_DIFFS": str(diffs), "OUTPUT_STATS": str(stats)},
        feedback=QgsProcessingFeedback())

    assert "link(s) comparados" in result["STATUS"]
    diffs_path = result["OUTPUT_DIFFS"].split("|", 1)[0]
    stats_path = result["OUTPUT_STATS"].split("|", 1)[0]
    assert Path(diffs_path).exists()
    assert Path(stats_path).exists()

    layer = QgsVectorLayer(result["OUTPUT_DIFFS"], "diferencias", "ogr")
    try:
        assert layer.isValid()
        assert layer.featureCount() == 3
        names = layer.fields().names()
        for field in ("link_id", "vol_a", "vol_b", "delta_vol",
                      "los_a", "los_b", "delta_los", "los_change"):
            assert field in names
        one = next(feature for feature in layer.getFeatures()
                   if feature["link_id"] == "1")
        assert one["delta_vol"] == 29000.0
        assert one["los_change"] == "A\u2192D"
        assert one.hasGeometry() and not one.geometry().isEmpty()
    finally:
        layer = None

    table = QgsVectorLayer(result["OUTPUT_STATS"], "estadisticas", "ogr")
    try:
        assert table.isValid()
        assert table.featureCount() > 0
        # GDAL/QGIS 3.40+ expone `fid` como campo de una capa GPKG; el
        # producto no lo declara, así que se descarta al comparar.
        assert set(table.fields().names()) - {"fid"} == {
            "table", "metric", "column", "a", "b", "delta", "pct_delta"}
    finally:
        table = None
