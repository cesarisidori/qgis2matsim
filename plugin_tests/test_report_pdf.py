"""Reporte de calibración en PDF (`report_pdf_actions`) con PyQGIS real.

Sin QGIS los tests se saltan (`importorskip` vía la fixture `qgis_app` de
`conftest.py`). Cubren la plantilla `QgsPrintLayout` programática (título,
mapa de la red con su simbología, tablas) y el export a PDF con
`QgsLayoutExporter`: el archivo existe, no está vacío y tiene el nº de
páginas esperado (`/Count` del catálogo PDF).
"""

import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = REPO / "plugin"

for _path in (REPO / "src", PLUGIN_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))


def _results(count=3):
    from matsimkit.calibration import CalibrationResult

    return [CalibrationResult(link_id=f"l{i}", observed=100.0 * (i + 1),
                              modelled=90.0 * (i + 1), geh=float(i),
                              hourly=((8, float(i)),), coverage=24)
            for i in range(count)]


def _model(results):
    from matsimkit.calibration import summary
    from qgis2matsim.report_logic import build_pdf_report_model

    return build_pdf_report_model(results, summary(results),
                                  generated="2026-11-18 12:00")


def _network_layer(point=(100.0, 100.0)):
    from qgis.core import (QgsFeature, QgsGeometry, QgsPointXY,
                           QgsVectorLayer)

    layer = QgsVectorLayer(
        "LineString?crs=EPSG:25830&field=id:string(20)"
        "&field=capacity:double", "MATSim links", "memory")
    assert layer.isValid()
    feature = QgsFeature(layer.fields())
    feature.setAttributes(["l0", 3600.0])
    feature.setGeometry(QgsGeometry.fromPolylineXY(
        [QgsPointXY(0.0, 0.0), QgsPointXY(*point)]))
    layer.dataProvider().addFeatures([feature])
    layer.updateExtents()
    return layer


@pytest.fixture
def project(qgis_app):
    from qgis.core import QgsProject

    project = QgsProject.instance()
    project.removeAllMapLayers()
    yield project
    project.removeAllMapLayers()


def _page_count(pdf_path):
    data = Path(pdf_path).read_bytes()
    assert data.startswith(b"%PDF-")
    match = re.search(rb"/Count\s+(\d+)", data)
    assert match, "el PDF no declara /Count en el catálogo"
    return int(match.group(1))


def test_pdf_con_mapa_de_red_y_tablas(project, tmp_path):
    from qgis.core import QgsLayoutItemLabel, QgsLayoutItemMap
    from qgis2matsim.report_pdf_actions import (create_report_layout,
                                                export_report_pdf)

    layer = _network_layer()
    project.addMapLayer(layer)
    model = _model(_results())

    layout = create_report_layout(model, network_layer=layer,
                                  project=project)
    texts = [item.text() for item in layout.items()
             if isinstance(item, QgsLayoutItemLabel)]
    maps = [item for item in layout.items()
            if isinstance(item, QgsLayoutItemMap)]
    assert any(text == "Reporte de calibración" for text in texts)
    assert any("Todos los links" in text for text in texts)
    assert any(text.startswith("Link") for text in texts)  # tabla completa
    assert len(maps) == 1
    assert maps[0].layers() == [layer]

    out = tmp_path / "reporte.pdf"
    assert export_report_pdf(model, str(out), network_layer=layer,
                             project=project) == str(out)
    assert out.stat().st_size > 0
    # portada + gráficos + peores horas + tabla completa = 4 páginas
    assert _page_count(out) == 4


def test_pdf_sin_capa_de_red_genera_igual(project, tmp_path):
    from qgis.core import QgsLayoutItemMap
    from qgis2matsim.report_pdf_actions import (create_report_layout,
                                                export_report_pdf)

    model = _model(_results(count=1))
    layout = create_report_layout(model, network_layer=None,
                                  project=project)
    assert not [item for item in layout.items()
                if isinstance(item, QgsLayoutItemMap)]

    out = tmp_path / "sin_red.pdf"
    export_report_pdf(model, str(out), network_layer=None, project=project)
    assert out.stat().st_size > 0
    assert _page_count(out) == 4


def test_pdf_tabla_completa_se_trocea_por_pagina(project, tmp_path):
    from qgis2matsim.report_pdf_actions import export_report_pdf

    # 45 links > _ROWS_PER_PAGE (40): la tabla ocupa dos páginas.
    out = tmp_path / "grande.pdf"
    export_report_pdf(_model(_results(count=45)), str(out),
                      network_layer=None, project=project)
    assert out.stat().st_size > 0
    assert _page_count(out) == 5
