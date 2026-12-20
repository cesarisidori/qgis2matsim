"""crs.py: backend opcional; el import de parse_epsg es intra-paquete.

Incluye el smoke de concurrencia del backend pyproj: PROJ no es thread-safe en
QGIS y ``_PYPROJ_LOCK`` serializa las llamadas. Sin pyproj instalado (CI
`core`) estos dos tests se saltan; el resto del módulo sigue verde.
"""
import importlib.util
import sys
import threading
import types
from pathlib import Path

import pytest

from matsimkit.crs import PyprojBackend
from matsimkit import crs as crs_mod

PLUGIN_IMPORT_LOGIC = (
    Path(__file__).resolve().parents[1] / "plugin" / "qgis2matsim" / "import_logic.py"
)


class _FakeBackend:
    """Backend inyectable mínimo: registra llamadas y no toca PROJ."""

    name = "fake"

    def __init__(self):
        self.calls = []

    def transform(self, x, y, src, dst):
        self.calls.append((x, y, src, dst))
        return x + 1.0, y + 2.0

    def epsg_of(self, crs):
        return 4326

    def to_wkt(self, crs):
        return 'PROJCS["fake"]'


def test_set_backend_inyecta_el_backend_y_transform_point_lo_usa():
    fake = _FakeBackend()
    crs_mod.set_backend(fake)
    try:
        assert crs_mod.get_backend() is fake
        assert crs_mod.require_backend() is fake
        assert crs_mod.transform_point(1.0, 2.0, "EPSG:4326", "EPSG:32720") == (
            2.0, 4.0)
        assert fake.calls == [(1.0, 2.0, "EPSG:4326", "EPSG:32720")]
    finally:
        crs_mod.set_backend(None)


def test_set_backend_none_restaura_el_backend_por_defecto():
    crs_mod.set_backend(_FakeBackend())
    crs_mod.set_backend(None)
    backend = crs_mod.get_backend()
    if importlib.util.find_spec("pyproj") is None:
        assert backend is None
    else:
        assert isinstance(backend, PyprojBackend)


def _load_import_logic():
    """Carga `plugin/qgis2matsim/import_logic.py` sin importar Qt.

    Se hace como submódulo de un paquete sintético para que su import
    relativo de `crs_backend` funcione: cargado como módulo suelto, el
    warm-up caería siempre a pyproj —justo lo que el backend osr evita
    dentro de QGIS.
    """
    package = "qgis2matsim_crs_tests"
    if package not in sys.modules:
        pkg = types.ModuleType(package)
        pkg.__path__ = [str(PLUGIN_IMPORT_LOGIC.parent)]
        sys.modules[package] = pkg
    name = package + ".import_logic"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, PLUGIN_IMPORT_LOGIC)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_epsg_of_sin_pyproj_no_rompe_por_import_relativo():
    # __init__ requiere pyproj (extra `fast`); epsg_of no debe importar más allá
    # del paquete al resolver EPSG directos (auditoría F1, import crs.py:57)
    backend = object.__new__(PyprojBackend)
    assert backend.epsg_of("EPSG:2154") == 2154
    assert backend.epsg_of("2154") == 2154
    assert backend.epsg_of("urn:ogc:def:crs:EPSG::4326") == 4326


def test_epsg_of_concurrente_bajo_lock():
    """N hilos × M llamadas concurrentes: todos los resultados correctos."""
    pytest.importorskip("pyproj", reason="requiere el extra fast (pyproj)")
    backend = PyprojBackend()
    wkt = backend.to_wkt("EPSG:2154")  # llamada real a pyproj (warm-up)

    n_threads = 8
    n_calls = 25
    barrier = threading.Barrier(n_threads)
    failures: list[str] = []

    def worker():
        try:
            barrier.wait(timeout=10)
            for _ in range(n_calls):
                for value in ("2154", "EPSG:2154", wkt):
                    epsg = backend.epsg_of(value)
                    if epsg != 2154:
                        failures.append(f"epsg_of({value[:20]!r}) -> {epsg!r}")
                transform = backend.transform(650000.0, 6860000.0,
                                              "EPSG:2154", "EPSG:4326")
                if not (-5.0 <= transform[0] <= 10.0 and 41.0 <= transform[1] <= 52.0):
                    failures.append(f"transform -> {transform!r}")
        except BaseException as exc:  # noqa: BLE001 - se reporta como fallo
            failures.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=worker, name=f"crs-lock-{i}")
               for i in range(n_threads)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    assert not any(thread.is_alive() for thread in threads)
    assert failures == []


def test_is_geographic_crs_vive_en_crs_y_osm_import_reexporta():
    from matsimkit import osm_import

    assert crs_mod.is_geographic_crs is osm_import.is_geographic_crs
    assert crs_mod.is_geographic_crs("EPSG:4326") is True
    assert crs_mod.is_geographic_crs("EPSG:32719") is False
    assert crs_mod.is_geographic_crs("") is None


# --------------------------------------------------------------------- R2 --
# PROJ no es thread-safe en QGIS: el bloque pyproj de is_geographic_crs y
# proj4_for_crs debe correr bajo _PYPROJ_LOCK (igual que PyprojBackend).


class _SpyLock:
    """Lock real que registra el hilo que lo sostiene (sonda de exclusión)."""

    def __init__(self):
        self._lock = threading.Lock()
        self.owner = None

    def __enter__(self):
        self._lock.acquire()
        self.owner = threading.get_ident()
        return self

    def __exit__(self, *exc):
        self.owner = None
        self._lock.release()
        return False


def _fake_pyproj_bajo_sonda(monkeypatch, spy, violations, calls):
    """Fake de ``pyproj`` cuyo ``from_user_input`` exige el lock del hilo.

    Si ``from_user_input`` corre sin que el HILO LLAMANTE sostenga el lock
    (o sin lock alguno), queda registrado en ``violations``: es la firma del
    defecto R2. Devuelve un CRS proyectado falso para ambos caminos.
    """
    module = types.ModuleType("pyproj")

    class _Obj:
        is_geographic = False
        is_projected = True

        def to_proj4(self):
            return "+proj=merc +units=m +no_defs"

    class _CRS:
        @staticmethod
        def from_user_input(text):
            calls["from_user_input"] += 1
            if spy.owner != threading.get_ident():
                violations.append(text)
            return _Obj()

    module.CRS = _CRS
    monkeypatch.setitem(sys.modules, "pyproj", module)


def test_is_geographic_crs_y_proj4_for_crs_bajo_pyproj_lock(monkeypatch):
    """R2: from_user_input (crs.py y osm_import.py) solo corre bajo el lock."""
    from matsimkit import osm_import as osm_mod

    spy = _SpyLock()
    violations: list[str] = []
    calls = {"from_user_input": 0}
    _fake_pyproj_bajo_sonda(monkeypatch, spy, violations, calls)
    monkeypatch.setattr(crs_mod, "_PYPROJ_LOCK", spy)
    # raising=False: en el árbol sin el fix (falla-antes) osm_import no
    # importa _PYPROJ_LOCK y la sonda debe fallar por la VIOLACIÓN, no por
    # AttributeError del monkeypatch.
    monkeypatch.setattr(osm_mod, "_PYPROJ_LOCK", spy, raising=False)
    # EPSG:2056 no pasa por los caminos rápidos (ni geográfico conocido, ni
    # _KNOWN_PROJ4, ni rangos UTM) ni por osr (backend pyproj → sin osr):
    # cae al fallback pyproj de cada función.
    try:
        assert crs_mod.is_geographic_crs("EPSG:2056") is False
        assert osm_mod.proj4_for_crs("EPSG:2056").startswith("+proj=merc")
    finally:
        crs_mod.set_backend(None)
    assert calls["from_user_input"] == 2
    assert violations == [], f"pyproj fuera del lock: {violations!r}"


def test_is_geographic_crs_concurrente_con_transform_point():
    """R2: 2 hilos × 200 llamadas mezcladas, sin excepción ni deadlock."""
    pytest.importorskip("pyproj", reason="requiere el extra fast (pyproj)")
    crs_mod.set_backend(None)
    backend = PyprojBackend()
    backend.to_wkt("EPSG:2154")  # warm-up, como initGui
    failures: list[str] = []

    def worker():
        try:
            for i in range(200):
                crs = "EPSG:2154" if i % 2 else "EPSG:2056"
                crs_mod.is_geographic_crs(crs)
                lon, lat = backend.transform(650000.0, 6860000.0,
                                             "EPSG:2154", "EPSG:4326")
                if not (2.0 <= lon <= 3.5 and 41.0 <= lat <= 52.0):
                    failures.append(f"transform inesperado: {(lon, lat)!r}")
        except BaseException as exc:  # noqa: BLE001 - se reporta como fallo
            failures.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=worker, name=f"r2-{i}")
               for i in range(2)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        assert not any(thread.is_alive() for thread in threads), \
            "deadlock: un hilo quedó esperando el lock"
        assert failures == []
    finally:
        crs_mod.set_backend(None)


def test_plausible_wgs84_bordes_inclusivos_y_nan():
    assert crs_mod.plausible_wgs84(-180.0, -90.0)
    assert crs_mod.plausible_wgs84(180.0, 90.0)
    assert not crs_mod.plausible_wgs84(180.001, 0.0)
    assert not crs_mod.plausible_wgs84(0.0, 90.001)
    assert not crs_mod.plausible_wgs84(float("nan"), 0.0)


def test_warmup_pyproj_inicializa_proj_en_el_hilo_caller():
    """El warm-up no lanza y una segunda llamada sigue funcionando."""
    if importlib.util.find_spec("osgeo") is None:
        pytest.importorskip("pyproj", reason="requiere pyproj u osgeo")
    import_logic = _load_import_logic()

    crs_mod.set_backend(None)
    try:
        assert import_logic.warmup_pyproj() is None
        assert import_logic.warmup_pyproj() is None
        backend = crs_mod.get_backend()
        assert backend is not None
        wkt = backend.to_wkt(import_logic.WARMUP_CRS)
        assert wkt.startswith("PROJCS") and "Lambert-93" in wkt
    finally:
        # El warm-up puede registrar osr globalmente; no contaminar tests.
        crs_mod.set_backend(None)
