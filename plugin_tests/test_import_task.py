"""Wiring del `pop_limit` de la importación: diálogo → tarea → `Scenario.load`.

`ImportScenarioTask.run()` es el mismo código que ejecuta el hilo de trabajo de
QGIS; ejecutarlo síncrono aquí comprueba que el límite llega a matsimkit y
recorta las personas materializadas. Requiere PyQGIS (se salta sin él).
"""

import shutil
import sqlite3
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCENARIO = REPO / "tests" / "fixtures" / "scenario_min"


def test_task_importa_con_pop_limit(qgis_app, tmp_path):
    from qgis2matsim.tasks import ImportScenarioTask

    src = tmp_path / "escenario"
    shutil.copytree(SCENARIO, src)
    gpkg = tmp_path / "sesion.gpkg"

    task = ImportScenarioTask(str(src), "EPSG:2154", str(gpkg), False,
                              pop_limit=1)
    assert task.pop_limit == 1

    assert task.run() is True, task.error_msg
    assert task.finished_ok is True

    conn = sqlite3.connect(str(gpkg))
    try:
        personas = conn.execute("SELECT COUNT(*) FROM mk_persons").fetchone()[0]
    finally:
        conn.close()
    assert personas == 1
