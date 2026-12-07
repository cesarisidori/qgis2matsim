"""Smoke de concurrencia real de pyproj bajo QGIS headless (offscreen).

Reproduce el camino que causaba ``Windows fatal exception: access violation``:
la regla CRS-002 transforma coordenadas con pyproj desde un hilo secundario
(el ``QgsTask`` de import/validación) mientras el hilo principal también usa
pyproj. `matsimkit.crs._PYPROJ_LOCK` serializa esas llamadas y
``warmup_pyproj()`` (llamado en ``initGui``) inicializa PROJ en el hilo GUI.

No se puede demostrar la ausencia de un access violation en general; este test
es un smoke determinista del path concurrente: N iteraciones en el worker
(``epsg_of`` + CRS-002 sobre un mini-escenario) contra llamadas espaciadas de
pyproj en el hilo principal, exigiendo resultados correctos y cero excepciones.

Sin QGIS/PyQt el módulo entero se salta (CI del plugin sin QGIS); con QGIS se
ejecuta con ``QT_QPA_PLATFORM=offscreen``.
"""

import sys
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

for _path in (REPO / "src", REPO / "plugin"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

pytest.importorskip("qgis.core", reason="requiere QGIS/PyQGIS instalado")
pytest.importorskip("pyproj", reason="requiere pyproj en el Python de QGIS")

from matsimkit import Scenario  # noqa: E402
from matsimkit.crs import PyprojBackend  # noqa: E402
from matsimkit.validation import ValidationCtx, run_rules  # noqa: E402

CRS = "EPSG:2154"
ITERATIONS = 30

CONFIG_XML = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <module name="global">
    <param name="coordinateSystem" value="EPSG:2154"/>
  </module>
  <module name="network">
    <param name="inputNetworkFile" value="network.xml"/>
  </module>
</config>
"""

NETWORK_XML = """<?xml version="1.0" encoding="UTF-8"?>
<network name="concurrencia-crs">
  <nodes>
    <node id="n1" x="650000.0" y="6860000.0"/>
    <node id="n2" x="651000.0" y="6861000.0"/>
    <node id="n3" x="652000.0" y="6862000.0"/>
  </nodes>
  <links>
    <link id="l1" from="n1" to="n2" length="1414.2" freespeed="13.9"
          capacity="3600" modes="car" permlanes="1"/>
    <link id="l2" from="n2" to="n3" length="1414.2" freespeed="13.9"
          capacity="3600" modes="car" permlanes="1"/>
  </links>
</network>
"""


@pytest.fixture
def mini_scenario(tmp_path):
    """Escenario mínimo con CRS declarado y nodos en Lambert-93."""
    (tmp_path / "config.xml").write_text(CONFIG_XML, encoding="utf-8")
    (tmp_path / "network.xml").write_text(NETWORK_XML, encoding="utf-8")
    scenario = Scenario.load(str(tmp_path))
    yield scenario
    scenario.close()


def _check_wgs84(lon, lat) -> bool:
    return -180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0


def test_pyproj_concurrente_worker_vs_hilo_principal(mini_scenario):
    """30 iteraciones de epsg_of + CRS-002 en un hilo, pyproj en el principal."""
    backend = PyprojBackend()
    # Igual que initGui: PROJ queda inicializado en el hilo que llama.
    assert backend.to_wkt(CRS).startswith("PROJCS")

    ctx = ValidationCtx(mini_scenario)
    failures: list[str] = []
    results: list[int] = []

    def worker():
        try:
            for _ in range(ITERATIONS):
                for value in ("2154", "EPSG:2154"):
                    epsg = backend.epsg_of(value)
                    results.append(epsg if epsg is not None else -1)
                    if epsg != 2154:
                        failures.append(f"epsg_of({value!r}) -> {epsg!r}")
                findings = run_rules(ctx, rule_ids=["CRS-002"])
                if findings:
                    failures.append(
                        "CRS-002 inesperado: "
                        + ", ".join(f.message for f in findings))
                # pyproj real desde el hilo secundario, como el QgsTask.
                lon, lat = backend.transform(650000.0, 6860000.0, CRS, "EPSG:4326")
                if not _check_wgs84(lon, lat):
                    failures.append(f"transform fuera de rango: {(lon, lat)!r}")
        except BaseException as exc:  # noqa: BLE001 - se reporta como fallo
            failures.append(f"{type(exc).__name__}: {exc}")

    thread = threading.Thread(target=worker, name="crs002-worker", daemon=True)
    thread.start()
    try:
        for _ in range(ITERATIONS):
            wkt = backend.to_wkt(CRS)
            if not wkt.startswith("PROJCS"):
                failures.append("to_wkt en el hilo principal devolvió WKT raro")
            time.sleep(0.002)
    finally:
        thread.join(timeout=120)

    assert not thread.is_alive(), "el worker de CRS-002 no terminó"
    assert len(results) == ITERATIONS * 2
    assert failures == []


def test_warmup_pyproj_bajo_qgis_es_idempotente():
    """Tras el warm-up (como initGui) queda registrado ``osr`` y la 2ª no falla."""
    from matsimkit import crs as crs_mod
    from qgis2matsim.import_logic import WARMUP_CRS, warmup_pyproj

    crs_mod.set_backend(None)
    try:
        assert warmup_pyproj() is None
        assert warmup_pyproj() is None
        assert crs_mod.get_backend().name == "osr"
        wkt = PyprojBackend().to_wkt(WARMUP_CRS)
        assert wkt.startswith("PROJCS") and "Lambert-93" in wkt
    finally:
        # El override es global: no contaminar los tests de pyproj.
        crs_mod.set_backend(None)
