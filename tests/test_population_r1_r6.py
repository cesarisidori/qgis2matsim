"""Remediación R1 + R6 de la revisión fresca (BACKLOG e573b9d).

R1: el ``metrics_cache`` de `run_pipeline` solo sirve a
`classify_buildings` + `allocate_population`, pero retiene las claves
`Building` (con sus polígonos) después del ``del`` que libera el pico de
RAM. Falla-antes: los edificios siguen vivos (retidos por el cache) cuando
arranca H4; pasa-después: `metrics_cache.clear()` los deja colectables.

R6: en `_scenario_bbox_wgs84` la llamada a `require_backend` estaba fuera
del ``try`` → sin backend registrado se escapaba la `NoCrsBackendError`
cruda en vez de `PopulationError`. Falla-antes: NoCrsBackendError;
passa-después: PopulationError con el mensaje del handler. Además el
escenario vacío (radios sin geometría + buildings vacío) devuelve ``None``
(test de protección).

Ambos módulos son puros (sin imports de qgis/PyQt): pytest estándar.
"""
from __future__ import annotations

import gc
import weakref

import pytest

from qgis2matsim import population_pipeline as plpipe
from qgis2matsim import population_globfp_reproject as plrep

pytest.importorskip("shapely")

from matsimkit.building_localization import Radio
from matsimkit.crs import NoCrsBackendError

CRS = "EPSG:32719"  # UTM 19S (proyectado, metros)


def _radio(zone, x0, y0, pop):
    wkt = (f"POLYGON(({x0} {y0}, {x0 + 500} {y0}, {x0 + 500} {y0 + 500}, "
           f"{x0} {y0 + 500}, {x0} {y0}))")
    return {"zone_id": zone, "population": pop, "wkt": wkt}


def _building(bid, x0, y0, **extra):
    wkt = (f"POLYGON(({x0} {y0}, {x0 + 12} {y0}, {x0 + 12} {y0 + 12}, "
           f"{x0} {y0 + 12}, {x0} {y0}))")
    return {"bid": bid, "wkt": wkt, **extra}


def _inputs(tmp_path, *, radios=None, buildings=None, **kw):
    radios = radios or [
        _radio("R1", 0.0, 0.0, 100),
        _radio("R2", 1000.0, 0.0, 50),
    ]
    buildings = buildings or [
        _building(f"b{i}", 10.0 + i * 40, 10.0, height_m=9.0)
        for i in range(6)
    ]
    from qgis2matsim import population_logic as pl
    data = {"crs": CRS, "out_dir": str(tmp_path), "crs_confirmed": True}
    data.update(kw)
    return pl.PopulationInputs(
        radios=tuple(radios), buildings=tuple(buildings), **data)


# --------------------------------------------------------------------------- R1

def test_run_pipeline_does_not_retain_buildings_via_metrics_cache(
        tmp_path, monkeypatch):
    """Falla antes del fix: el cache retiene los `Building` (y sus polígonos)
    después del ``del buildings, enriched, records, apt``, prolongando el
    pico de RAM durante H4. Pasa después: ``metrics_cache.clear()`` los
    deja colectables cuando arranca H4 (se sondea en el gancho
    ``resolve_indec_dims``, la primera etapa tras el ``del``)."""
    from qgis2matsim import population_logic as pl

    # fuentes MEZCLADAS: el reporte debe contar por OCURRENCIAS (revisión);
    # un set de fuentes daría 1 por fuente y pegaría este conteo falso
    rows = [
        _building(f"b{i}", 10.0 + i * 40, 10.0, height_m=9.0)
        for i in range(4)
    ] + [
        _building(f"o{i}", 10.0 + (4 + i) * 40, 10.0, height_m=9.0,
                  source="overture")
        for i in range(2)
    ]
    inputs = _inputs(tmp_path, buildings=rows)
    assert inputs.buildings, "el escenario necesita edificios"

    refs: list[weakref.ref] = []

    original = plpipe._buildings_from_dicts

    def spy_buildings(rows):
        buildings = original(rows)
        refs.extend(weakref.ref(b) for b in buildings)
        return buildings

    monkeypatch.setattr(plpipe, "_buildings_from_dicts", spy_buildings)

    original_indec = plpipe.resolve_indec_dims

    def spy_indec(*args, **kwargs):
        # aquí YA corrió el ``del`` (y, con el fix, el ``clear()``)
        gc.collect()
        alive = [r() for r in refs if r() is not None]
        assert not alive, (
            f"{len(alive)} Building siguen vivos tras el ``del``: el "
            "metrics_cache del pipeline retiene sus claves (R1).")
        return original_indec(*args, **kwargs)

    monkeypatch.setattr(plpipe, "resolve_indec_dims", spy_indec)

    result = pl.run_pipeline(inputs, rng_seed=7)
    assert result["population_path"]
    sources = result["report"]["building_sources"]
    assert sources == {"user": 4, "overture": 2}, (
        f"conteo de fuentes por fuente única en vez de por ocurrencias "
        f"(R1, revisión): {sources!r}")


# --------------------------------------------------------------------------- R6

def test_scenario_bbox_without_backend_raises_population_error(monkeypatch):
    """Falla antes del fix: `require_backend()` fuera del ``try`` dejaba
    escapar la `NoCrsBackendError` cruda. Pasa después: `PopulationError`
    con el mensaje del handler del bbox."""
    import matsimkit.crs as crs_mod

    def no_backend():
        return None

    monkeypatch.setattr(crs_mod, "get_backend", no_backend)
    from matsimkit.building_localization import _shapely  # import perezoso
    sp = _shapely()
    poly = sp.from_wkt(_radio("R1", 0.0, 0.0, 100)["wkt"])
    radios = [Radio("R1", poly, 1)]
    try:
        plrep._scenario_bbox_wgs84(radios, CRS)
    except plrep.PopulationError as exc:
        assert "no hay backend de CRS" in str(exc)
    except NoCrsBackendError as exc:  # pragma: no cover - pre-fix
        pytest.fail(f"escapó la NoCrsBackendError cruda (R6): {exc!r}")
    else:  # pragma: no cover - pre-fix
        pytest.fail("sin backend: se esperaba PopulationError")


def test_scenario_bbox_empty_scenario_returns_none():
    """Protección: radios sin geometría + buildings vacío ⇒ None, sin
    lanzar (y sin exigir backend)."""
    radios = [Radio("R1", None, 1), Radio("R2", None, 0)]
    assert plrep._scenario_bbox_wgs84(radios, CRS, buildings=()) is None


def test_scenario_bbox_backend_failure_inside_try(monkeypatch):
    """Protección del handler vivo: un backend que falla DENTRO del ``try``
    (durante ``transform_points``) también se convierte en
    `PopulationError` con el mensaje compartido."""

    class ExplodingBackend:
        def transform_points(self, src, dst, points):
            raise NoCrsBackendError()

    monkeypatch.setattr(plrep, "require_backend", ExplodingBackend)
    from matsimkit.building_localization import _shapely
    sp = _shapely()
    poly = sp.from_wkt(_radio("R1", 0.0, 0.0, 100)["wkt"])
    radios = [Radio("R1", poly, 1)]
    with pytest.raises(plrep.PopulationError, match="no hay backend de CRS"):
        plrep._scenario_bbox_wgs84(radios, CRS, buildings=())
