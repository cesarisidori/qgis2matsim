"""Regresión del incidente pyproj (access violation en ``crs.py:72``).

El crash se reportó al validar desde un ``QgsTask``: el frame era
``Transformer.from_crs`` dentro de ``PyprojBackend.transform``. PROJ no es
thread-safe en QGIS y ``matsimkit.crs._PYPROJ_LOCK`` debe envolver **todas**
las llamadas nativas (import, ``CRS``, ``Transformer``, ``to_epsg``,
``to_wkt``); además el ``Transformer`` cacheado es *por hilo* (pyproj no
comparte sus objetos nativos entre hilos).

Estos tests son deterministas y rápidos: no dependen de reproducir un
``access violation`` (imposible de garantizar), sino de verificar el contrato
que lo previene:

1. Ninguna llamada a pyproj ocurre fuera del lock (sonda que falla si el lock
   no está tomado) y ``epsg_of`` no toca pyproj cuando el EPSG es directo.
2. Una validación tipo ``ValidationTask`` (reglas CRS-002 en un hilo, sin Qt:
   el ``QgsTask`` real exige bucle de eventos y no aporta nada al contrato)
   corre concurrente con CRS en el hilo principal N iteraciones sin excepción
   ni resultados erróneos, contando adquisiciones del lock.
3. El ``Transformer`` se reutiliza dentro del hilo (1 ``from_crs`` para N
   puntos) y no se comparte entre hilos.

Sin QGIS/pyproj el módulo se salta (CI del plugin sin QGIS).
"""

import sys
import threading
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

for _path in (REPO / "src", REPO / "plugin"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

pytest.importorskip("qgis.core", reason="requiere QGIS/PyQGIS instalado")
pytest.importorskip("pyproj", reason="requiere pyproj en el Python de QGIS")

from matsimkit import Scenario  # noqa: E402
from matsimkit import crs as crs_mod  # noqa: E402
from matsimkit.crs import PyprojBackend  # noqa: E402
from matsimkit.validation import ValidationCtx, run_rules  # noqa: E402

LAMBERT93 = "EPSG:2154"
WGS84 = "EPSG:4326"
POINT = (652000.0, 6862000.0)
ITERATIONS = 12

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
<network name="lock-regresion">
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
    (tmp_path / "config.xml").write_text(CONFIG_XML, encoding="utf-8")
    (tmp_path / "network.xml").write_text(NETWORK_XML, encoding="utf-8")
    scenario = Scenario.load(str(tmp_path))
    yield scenario
    scenario.close()


@pytest.fixture(autouse=True)
def _sin_transformers_cacheados():
    """Cada test arranca con la caché del hilo limpia (estado nativo aislado)."""
    crs_mod._thread_transformers().clear()
    yield
    crs_mod._thread_transformers().clear()


def _lock_held(lock) -> bool:
    """``True`` si ``lock`` está tomado en este hilo (sondeo no bloqueante)."""
    if lock.acquire(blocking=False):
        lock.release()
        return False
    return True


class _ProbeTransformer:
    """``Transformer`` falso que exige el lock en cada uso."""

    def __init__(self, calls):
        self.calls = calls

    def transform(self, x, y):
        assert _lock_held(crs_mod._PYPROJ_LOCK), "transform fuera del lock"
        self.calls["transform"] += 1
        return x + 1.0, y + 1.0


class _ProbeTransformerFactory:
    def __init__(self, calls):
        self.calls = calls

    def from_crs(self, src, dst, always_xy):
        assert _lock_held(crs_mod._PYPROJ_LOCK), "from_crs fuera del lock"
        assert always_xy is True
        self.calls["from_crs"] += 1
        return _ProbeTransformer(self.calls)


class _ProbeCRS:
    """``CRS`` falso que exige el lock en construcción y en sus métodos."""

    def __init__(self, crs, calls):
        assert _lock_held(crs_mod._PYPROJ_LOCK), "CRS(...) fuera del lock"
        assert crs in (LAMBERT93, "+proj=longlat +datum=WGS84")
        self.calls = calls
        self.calls["crs"] += 1

    def to_epsg(self):
        assert _lock_held(crs_mod._PYPROJ_LOCK), "to_epsg fuera del lock"
        self.calls["to_epsg"] += 1
        return 2154

    def to_wkt(self, version):
        assert _lock_held(crs_mod._PYPROJ_LOCK), "to_wkt fuera del lock"
        assert version == "WKT1_GDAL"
        self.calls["to_wkt"] += 1
        return 'PROJCS["Lambert-93"]'


class _ProbePyproj:
    """Doble de pyproj: verifica el lock, no necesita PROJ real."""

    def __init__(self):
        self.calls = {"crs": 0, "to_epsg": 0, "to_wkt": 0,
                      "from_crs": 0, "transform": 0}
        self.Transformer = _ProbeTransformerFactory(self.calls)

    def CRS(self, crs):  # noqa: N802 - espeja la API de pyproj
        return _ProbeCRS(crs, self.calls)


def test_toda_llamada_a_pyproj_va_bajo_el_lock():
    """Sonda: si una ruta llamara a pyproj sin el lock, el assert fallaría."""
    backend = object.__new__(PyprojBackend)  # sin import real de pyproj
    probe = _ProbePyproj()
    backend._pyproj = probe

    assert backend.transform(1.0, 2.0, LAMBERT93, WGS84) == (2.0, 3.0)
    assert backend.to_wkt(LAMBERT93) == 'PROJCS["Lambert-93"]'
    # EPSG directo: parse_epsg responde y NO abre CRS (camino sin pyproj).
    assert backend.epsg_of(LAMBERT93) == 2154
    assert probe.calls["crs"] == 1  # solo el de to_wkt
    # Definición no directa: sí construye CRS bajo el lock.
    assert backend.epsg_of("+proj=longlat +datum=WGS84") == 2154
    assert probe.calls == {"crs": 2, "to_epsg": 1, "to_wkt": 1,
                           "from_crs": 1, "transform": 1}


class _CountingLock:
    """``threading.Lock`` que cuenta adquisiciones (para el contrato del lock)."""

    def __init__(self):
        self._lock = threading.Lock()
        self.acquired = 0

    def __enter__(self):
        self._lock.acquire()
        self.acquired += 1  # bajo el lock: sin carrera entre hilos
        return self

    def __exit__(self, *exc):
        self._lock.release()
        return False


def test_validacion_en_hilo_secundario_concurrente_con_crs_principal(
        mini_scenario, monkeypatch):
    """``ValidationTask`` (CRS-002) en un hilo contra CRS del hilo principal."""
    counting = _CountingLock()
    monkeypatch.setattr(crs_mod, "_PYPROJ_LOCK", counting)

    backend = PyprojBackend()
    backend.to_wkt(LAMBERT93)  # warm-up, como initGui

    ctx = ValidationCtx(mini_scenario)
    failures: list[str] = []
    findings_seen: list[int] = []
    ready = threading.Event()

    def validation_worker():
        """Equivalente a ``ValidationTask.run``: solo reglas, sin Qt/GUI."""
        try:
            ready.set()
            for _ in range(ITERATIONS):
                findings = run_rules(ctx, rule_ids=["CRS-002"])
                findings_seen.append(len(findings))
        except BaseException as exc:  # noqa: BLE001 - se reporta como fallo
            failures.append(f"validación: {type(exc).__name__}: {exc}")

    thread = threading.Thread(target=validation_worker, name="validation-task")
    thread.start()
    ready.wait(timeout=10)
    try:
        for i in range(ITERATIONS):
            lon, lat = backend.transform(POINT[0] + i, POINT[1] + i,
                                         LAMBERT93, WGS84)
            if not (2.0 <= lon <= 3.5 and 48.0 <= lat <= 49.5):
                failures.append(f"transform inesperado: {(lon, lat)!r}")
            if not backend.to_wkt(LAMBERT93).startswith("PROJCS"):
                failures.append("to_wkt devolvió un WKT inesperado")
    finally:
        thread.join(timeout=120)

    assert not thread.is_alive(), "el hilo de validación no terminó"
    assert failures == []
    assert findings_seen == [0] * ITERATIONS  # sin hallazgos CRS-002
    # CRS-002 (12) + transform (12) + to_wkt (13, warm-up incluido) -> el lock
    # se toma al menos una vez por llamada nativa del hilo principal.
    assert counting.acquired >= ITERATIONS * 2


def test_transformer_cacheado_por_hilo_y_reutilizado():
    """N puntos del mismo par usan un solo ``Transformer``; otro hilo, otro."""
    backend = PyprojBackend()
    real = backend._pyproj
    calls = {"from_crs": 0}

    class _CountingFactory:
        def from_crs(self, src, dst, always_xy):
            calls["from_crs"] += 1
            return real.Transformer.from_crs(src, dst, always_xy=always_xy)

    class _Wrapped:
        Transformer = _CountingFactory()
        CRS = staticmethod(real.CRS)

    backend._pyproj = _Wrapped()

    for i in range(10):
        lon, lat = backend.transform(POINT[0] + i, POINT[1] + i,
                                     LAMBERT93, WGS84)
        assert 2.0 <= lon <= 3.5 and 48.0 <= lat <= 49.5
    assert calls["from_crs"] == 1

    # Otro hilo no hereda la caché: construye su propio Transformer.
    seen: list[int] = []

    def worker():
        backend.transform(*POINT, LAMBERT93, WGS84)
        seen.append(calls["from_crs"])

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join(timeout=60)
    assert not thread.is_alive()
    assert seen == [2]


def test_warmup_avisa_de_pyproj_que_mezcla_versiones(monkeypatch):
    """`warmup_pyproj` devuelve el aviso de mezcla (lo loguea initGui).

    Con osr disponible el warm-up ya no toca pyproj, así que el test fuerza la
    caída al backend pyproj (registro osr fallido), que es donde vive el aviso.
    """
    import pyproj

    from qgis2matsim import crs_backend
    from qgis2matsim.import_logic import warmup_pyproj

    monkeypatch.setattr(crs_backend, "register_qgis_crs_backend",
                        lambda: "osgeo/osr no disponible en el test")
    crs_mod.set_backend(None)

    # El aviso compara ambos lados del desalineo. pyproj 3.6.1 (Debian) no
    # expone `__proj_compiled_version__`, así que falsear solo la instalada
    # deja la comparación vacía y el aviso nunca aparece; el lado compilado
    # solo se fija si falta, para no depender del build de pyproj.
    monkeypatch.setattr(pyproj, "__proj_version__", "9.6.2-incompatible")
    if not getattr(pyproj, "__proj_compiled_version__", ""):
        monkeypatch.setattr(pyproj, "__proj_compiled_version__",
                            "9.6.1-compatible", raising=False)
    mensaje = warmup_pyproj()
    assert mensaje is not None
    assert "mezcla versiones de PROJ" in mensaje
    assert pyproj.__proj_compiled_version__ in mensaje
    assert "--only-binary=:all:" in mensaje
