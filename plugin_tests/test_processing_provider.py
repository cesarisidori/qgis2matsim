"""Proveedor de Processing «MATSim» (0.9.1): registro y ejecución headless.

Los tres algoritmos (`qgis2matsim:import_scenario`, `export_scenario`,
`validate_scenario`) reusan las funciones puras de la GUI; aquí se registran
en el registry real de QGIS y se ejecutan con `processing.run` contra el
fixture mínimo. Requiere PyQGIS.
"""

import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

qgis = pytest.importorskip("qgis")

REPO = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO / "plugin" / "qgis2matsim"
SCENARIO = REPO / "tests" / "fixtures" / "scenario_min"

for _path in (REPO / "src", PLUGIN_DIR,
           "/usr/share/qgis/python/plugins"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))


@pytest.fixture
def provider(qgis_app):
    from qgis.core import QgsApplication
    from qgis2matsim.processing_provider import MatsimProvider

    reg = QgsApplication.processingRegistry()
    prov = MatsimProvider()
    reg.addProvider(prov)
    yield prov
    reg.removeProvider(prov)


def test_proveedor_registra_cuatro_algoritmos(provider):
    from qgis.core import QgsApplication

    reg = QgsApplication.processingRegistry()
    for alg_id in ("qgis2matsim:import_scenario",
                   "qgis2matsim:export_scenario",
                   "qgis2matsim:validate_scenario",
                   "qgis2matsim:compare_scenarios"):
        assert reg.algorithmById(alg_id) is not None, alg_id
    assert provider.id() == "qgis2matsim"


def test_import_scenario_de_scenario_min(qgis_app, tmp_path, provider):
    import processing

    from qgis.core import QgsProcessingFeedback

    gpkg = tmp_path / "sesion.gpkg"
    result = processing.run(
        "qgis2matsim:import_scenario",
        {"SCENARIO_DIR": str(SCENARIO), "OUTPUT_GPKG": str(gpkg),
         "CRS": "EPSG:2154", "OVERWRITE": False},
        feedback=QgsProcessingFeedback())
    assert gpkg.exists()
    assert "MK_LINKS" in result["LAYERS"].upper()
    conn = sqlite3.connect(str(gpkg))
    try:
        links = conn.execute("SELECT COUNT(*) FROM mk_links").fetchone()[0]
    finally:
        conn.close()
    assert links == 6


def test_import_scenario_falla_con_dir_ajeno(qgis_app, tmp_path, provider):
    import processing

    from qgis.core import (QgsFeedback, QgsProcessingException,
                           QgsProcessingFeedback)

    with pytest.raises(QgsProcessingException):
        processing.run(
            "qgis2matsim:import_scenario",
            {"SCENARIO_DIR": str(tmp_path), "OUTPUT_GPKG": str(tmp_path / "x.gpkg"),
             "CRS": "EPSG:2154", "OVERWRITE": False},
            feedback=QgsProcessingFeedback())


def test_export_y_validate_sobre_gpkg_importado(qgis_app, tmp_path, provider):
    import processing

    from qgis.core import QgsProcessingFeedback

    gpkg = tmp_path / "sesion.gpkg"
    processing.run("qgis2matsim:import_scenario",
                   {"SCENARIO_DIR": str(SCENARIO), "OUTPUT_GPKG": str(gpkg),
                    "CRS": "EPSG:2154", "OVERWRITE": False},
                   feedback=QgsProcessingFeedback())

    out = tmp_path / "salida"
    result = processing.run("qgis2matsim:export_scenario",
                            {"SESSION_GPKG": str(gpkg), "OUTPUT_DIR": str(out),
                             "OVERWRITE": False},
                            feedback=QgsProcessingFeedback())
    assert (out / "network.xml").exists()
    assert "verbatim" in result["STATUS"] or "reserialized" in result["STATUS"]

    result = processing.run("qgis2matsim:validate_scenario",
                            {"SESSION_GPKG": str(gpkg)},
                            feedback=QgsProcessingFeedback())
    # scenario_min sin errores: 0 findings de error y 0 waived
    assert result["ERRORS"] == 0
    assert result["WARNS"] >= 0
