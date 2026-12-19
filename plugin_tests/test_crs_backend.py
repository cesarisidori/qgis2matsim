"""Backend CRS ``osr`` (el PROJ que QGIS ya tiene cargado).

Sin osgeo (pytest estándar, CI del plugin sin QGIS) el módulo se salta. Con
QGIS cubre el contrato que evita el ``access violation`` por doble PROJ:
``to_wkt``/``epsg_of``/``transform`` con valores conocidos, el orden de ejes
estilo GIS (x=lon, y=lat, igual que ``always_xy=True`` de pyproj) y el registro
del backend en ``matsimkit.crs`` (el warm-up deja de importar pyproj).
"""

import sys
import threading
from pathlib import Path

import pytest

pytest.importorskip("osgeo.osr", reason="requiere osgeo/osr (QGIS)")

from matsimkit import crs as crs_mod  # noqa: E402
from qgis2matsim import crs_backend  # noqa: E402
from qgis2matsim.crs_backend import (  # noqa: E402
    OsrCrsBackend,
    register_qgis_crs_backend,
)

#: Rosario (Argentina) en UTM 20S y WGS84; calculado con pyproj en otro proceso.
ROSARIO_UTM = (715122.3338175848, 6357452.901166743)
ROSARIO_WGS84 = (-60.7, -32.9)
TOLERANCE = 1e-6


@pytest.fixture(autouse=True)
def _restore_crs_backend():
    """El override es global: cada test arranca y termina con el de matsimkit."""
    crs_mod.set_backend(None)
    yield
    crs_mod.set_backend(None)


@pytest.fixture
def backend():
    return OsrCrsBackend()


def test_to_wkt_es_wkt1_del_epsg(backend):
    wkt = backend.to_wkt("EPSG:32720")
    assert wkt.startswith("PROJCS")
    assert "UTM zone 20S" in wkt


def test_epsg_of_resuelve_el_codigo(backend):
    assert backend.epsg_of("EPSG:32720") == 32720
    assert backend.epsg_of("32720") == 32720
    assert backend.epsg_of(backend.to_wkt("EPSG:32720")) == 32720


def test_epsg_of_no_lanza_con_crs_invalido(backend):
    assert backend.epsg_of("ESPG:32720") is None


def test_transform_32720_a_4326_usa_orden_gis(backend):
    lon, lat = backend.transform(*ROSARIO_UTM, "EPSG:32720", "EPSG:4326")
    assert lon == pytest.approx(ROSARIO_WGS84[0], abs=TOLERANCE)
    assert lat == pytest.approx(ROSARIO_WGS84[1], abs=TOLERANCE)


def test_transform_4326_a_32720_ida_y_vuelta(backend):
    x, y = backend.transform(*ROSARIO_WGS84, "EPSG:4326", "EPSG:32720")
    assert x == pytest.approx(ROSARIO_UTM[0], abs=TOLERANCE)
    assert y == pytest.approx(ROSARIO_UTM[1], abs=TOLERANCE)

    lon, lat = backend.transform(x, y, "EPSG:32720", "EPSG:4326")
    assert lon == pytest.approx(ROSARIO_WGS84[0], abs=TOLERANCE)
    assert lat == pytest.approx(ROSARIO_WGS84[1], abs=TOLERANCE)


def test_transform_reutiliza_la_transformacion_del_hilo(backend):
    for _ in range(3):
        lon, lat = backend.transform(*ROSARIO_UTM, "EPSG:32720", "EPSG:4326")
        assert lon == pytest.approx(ROSARIO_WGS84[0], abs=TOLERANCE)
        assert lat == pytest.approx(ROSARIO_WGS84[1], abs=TOLERANCE)


def test_transform_points_igual_a_transform_por_punto(backend):
    points = [
        ROSARIO_UTM,
        (715000.5, 6357000.25),
        (716123.125, 6358123.875),
    ]
    bulk = backend.transform_points("EPSG:32720", "EPSG:4326", points)
    expected = [backend.transform(x, y, "EPSG:32720", "EPSG:4326")
                for x, y in points]
    assert bulk == expected
    assert points[0] == ROSARIO_UTM      # no muta la entrada
    assert backend.transform_points("EPSG:32720", "EPSG:4326", []) == []


def test_reproject_globfp_bulk_osr_igual_a_por_vertice(backend):
    """Con osr real: reproject_globfp_records (bulk) da WKB idéntico al
    camino viejo por vértice."""
    shapely = pytest.importorskip("shapely")
    from matsimkit.crs import set_backend

    from qgis2matsim import population_logic as pl

    lon0, lat0 = -60.71, -32.91
    square = [(lon0, lat0), (lon0, lat0 + 0.002),
              (lon0 + 0.002, lat0 + 0.002), (lon0 + 0.002, lat0)]
    hole = [(lon0 + 0.0005, lat0 + 0.0005), (lon0 + 0.0005, lat0 + 0.001),
            (lon0 + 0.001, lat0 + 0.001), (lon0 + 0.001, lat0 + 0.0005)]
    other = [(lon0 + 0.01, lat0), (lon0 + 0.01, lat0 + 0.002),
             (lon0 + 0.012, lat0 + 0.002), (lon0 + 0.012, lat0)]
    poly_hole = shapely.Polygon(square, [hole])
    multi = shapely.MultiPolygon([poly_hole, shapely.Polygon(other)])
    records = [
        pl.GlobfpRecord("poly", shapely.Polygon(square), 9.0),
        pl.GlobfpRecord("multi", multi, 12.0),
    ]
    src, dst = "EPSG:4326", "EPSG:32720"
    legacy = []
    for rec in records:
        poly = rec.polygon
        if poly.geom_type == "Polygon":
            new = shapely.Polygon(
                pl._xform_ring(poly.exterior, backend, src, dst),
                [pl._xform_ring(r, backend, src, dst)
                 for r in poly.interiors])
        else:
            parts = [shapely.Polygon(
                pl._xform_ring(sub.exterior, backend, src, dst),
                [pl._xform_ring(r, backend, src, dst)
                 for r in sub.interiors]) for sub in poly.geoms]
            new = parts[0] if len(parts) == 1 else shapely.MultiPolygon(parts)
        legacy.append(new)
    set_backend(backend)
    try:
        out = pl.reproject_globfp_records(records, src, dst)
    finally:
        set_backend(None)
    assert [r.polygon.wkb for r in out] == [g.wkb for g in legacy]
    assert [r.polygon.wkt for r in out] == [g.wkt for g in legacy]


def test_crs_invalido_es_un_error_claro(backend):
    with pytest.raises(ValueError):
        backend.to_wkt("ESPG:32720")
    with pytest.raises(ValueError):
        backend.transform(0.0, 0.0, "ESPG:32720", "EPSG:4326")


def test_lock_de_osr_backend_es_el_mismo_objeto_que_osr_lock():
    """OsrCrsBackend.lock y transform* comparten el MISMO lock del proceso."""
    assert OsrCrsBackend.lock is crs_backend._OSR_LOCK
    assert OsrCrsBackend().lock is crs_backend._OSR_LOCK


def test_concurrencia_transform_points_y_is_geographic_crs(backend):
    """Dos hilos (transform_points + is_geographic_crs) usan un único lock.

    `is_geographic_crs` con un WKT (no atajo por EPSG) consulta osr a través
    de `_host_osr()`; el backend registrado debe exponer el mismo lock que
    serializa las transformaciones, sin errores bajo concurrencia.
    """
    from matsimkit import osm_import

    crs_mod.set_backend(backend)
    osr, lock = osm_import._host_osr()
    assert osr is not None
    assert lock is crs_backend._OSR_LOCK
    wkt = backend.to_wkt("EPSG:32720")
    errors = []
    barrier = threading.Barrier(2)

    def worker_transform():
        try:
            barrier.wait(timeout=5)
            for _ in range(30):
                out = backend.transform_points(
                    "EPSG:32720", "EPSG:4326", [ROSARIO_UTM] * 4)
                assert len(out) == 4
                lon, lat = out[0]
                assert lon == pytest.approx(
                    ROSARIO_WGS84[0], abs=TOLERANCE)
                assert lat == pytest.approx(
                    ROSARIO_WGS84[1], abs=TOLERANCE)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def worker_geo():
        try:
            barrier.wait(timeout=5)
            for _ in range(30):
                assert osm_import.is_geographic_crs(wkt) is False
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [
        threading.Thread(target=worker_transform),
        threading.Thread(target=worker_geo),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == []


def test_register_instala_osr_en_matsimkit():
    assert register_qgis_crs_backend() == ""
    assert crs_mod.get_backend().name == "osr"


def test_transform_point_usa_el_backend_registrado():
    register_qgis_crs_backend()
    lon, lat = crs_mod.transform_point(*ROSARIO_UTM, "EPSG:32720", "EPSG:4326")
    assert lon == pytest.approx(ROSARIO_WGS84[0], abs=TOLERANCE)
    assert lat == pytest.approx(ROSARIO_WGS84[1], abs=TOLERANCE)


def test_register_es_idempotente():
    assert register_qgis_crs_backend() == ""
    assert register_qgis_crs_backend() == ""
    assert crs_mod.get_backend().name == "osr"


def test_warmup_registra_osr_y_no_importa_pyproj(monkeypatch):
    """Con osr registrado, el warm-up no debe importar pyproj (doble PROJ)."""
    from qgis2matsim import import_logic

    # Bloquear pyproj: si el warm-up lo importara, fallaría con ImportError.
    monkeypatch.setitem(sys.modules, "pyproj", None)

    assert import_logic.warmup_pyproj() is None
    assert crs_mod.get_backend().name == "osr"
    # El calentamiento construyó un CRS real con el motor de QGIS.
    wkt = crs_mod.get_backend().to_wkt(import_logic.WARMUP_CRS)
    assert wkt.startswith("PROJCS") and "Lambert-93" in wkt


def test_do_import_sin_pyproj_usa_osr(qgis_app, monkeypatch, tmp_path):
    """El crash real: ``Scenario.load`` en el worker con pyproj bloqueado.

    Camino completo de ``_do_import`` con ``pyproj`` ausente de sys.modules:
    el backend osr registrado alimenta ``_build_gpkg`` (WKT del CRS) y la
    importación termina ``ok`` — antes moría con access violation dentro de
    pyproj cuando el wheel pip chocaban contra el PROJ de QGIS.
    """
    from qgis2matsim import crs_backend, import_logic

    crs_backend.register_qgis_crs_backend()
    monkeypatch.setitem(sys.modules, "pyproj", None)

    ok, msg, layers = import_logic._do_import(
        str(Path("tests/fixtures/scenario_min")), "EPSG:32720",
        str(tmp_path / "salida.gpkg"), overwrite=True)
    try:
        assert ok is True, msg
        from qgis2matsim import crs_backend as _cb  # noqa: F401
        import matsimkit.crs as crs_mod

        assert crs_mod.get_backend().name == "osr"
        assert (tmp_path / "salida.gpkg").is_file()
    finally:
        from matsimkit.crs import set_backend

        set_backend(None)
