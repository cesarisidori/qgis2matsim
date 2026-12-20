"""Localización radio → edificio (H2, diseño §5): puro, sin QGIS.

Se salta el módulo entero si falta shapely (extra `geo`), igual que
tests/test_graph_scipy.py con scipy: las geometrías son planares sintéticas
(en metros, sin CRS real — el módulo no transforma).
"""
import math
import random
import time

import pytest

pytest.importorskip(
    "shapely", reason="la localización requiere el extra 'geo' "
                      "(pip install matsimkit[geo])")

import shapely  # noqa: E402

from matsimkit.building_localization import (  # noqa: E402
    DEFAULT_POI_RULES, Building, GeoUnavailable, HouseholdPlace, Poi, Radio,
    allocate_households, allocate_population, classify_buildings,
    distribute_variables, floors_of,
)


def _box(cx, cy, w=10.0, h=10.0):
    return shapely.box(cx - w / 2.0, cy - h / 2.0, cx + w / 2.0, cy + h / 2.0)


def _radio(zone_id, cx, cy, population, side=100.0, **kw):
    return Radio(zone_id, _box(cx, cy, side, side), population, **kw)


def _bld(bid, cx, cy, *, area=100.0, floors=None, height=None, source="overture"):
    side = math.sqrt(area)
    return Building(bid, _box(cx, cy, side, side), height, floors, source)


def _poi(category, x, y):
    return Poi(category, shapely.Point(x, y))


# --------------------------------------------------------------------------- #
# floors_of (§5.2)
# --------------------------------------------------------------------------- #

def test_floors_sin_dato_es_1():
    assert floors_of(_bld("b", 0, 0)) == 1


def test_floors_clamp_minimo_2_5_m():
    assert floors_of(_bld("b", 0, 0, height=1.0)) == 1
    assert floors_of(_bld("b", 0, 0, height=2.5)) == 1
    assert floors_of(_bld("b", 0, 0, height=2.9)) == 1


def test_floors_redondeo_altura_div_3():
    assert floors_of(_bld("b", 0, 0, height=6.0)) == 2
    assert floors_of(_bld("b", 0, 0, height=10.0)) == 3
    assert floors_of(_bld("b", 0, 0, height=100.0)) == 33


def test_floors_explicito_manda_sobre_altura():
    assert floors_of(_bld("b", 0, 0, height=100.0, floors=2)) == 2


def test_area_grande_exige_3_pisos():
    chico = _bld("b1", 0, 0, area=100.0, floors=1)
    grande_2 = _bld("b2", 0, 0, area=600.0, floors=2)
    grande_3 = _bld("b3", 0, 0, area=600.0, floors=3)
    # rectángulo exacto: sqrt(500)**2 roza 500 por redondeo binario.
    limite_500 = Building("b4", shapely.box(0.0, 0.0, 10.0, 50.0),
                          None, 1, "overture")
    tiny = _bld("b5", 0, 0, area=10.0, floors=5)
    out = classify_buildings([chico, grande_2, grande_3, limite_500, tiny])
    assert [b.bid for b in out] == ["b1", "b3", "b4"]


# --------------------------------------------------------------------------- #
# classify_buildings con POIs (§5.2)
# --------------------------------------------------------------------------- #

def test_poi_institucional_a_8m_excluye():
    b = _bld("b", 100, 100)                     # borde del polígono en 95/105
    out = classify_buildings([b], [_poi("education", 106, 100)])
    assert out == []
    out = classify_buildings([b], [_poi("health", 114, 100)])   # a 9 m: fuera
    assert [x.bid for x in out] == ["b"]


def test_poi_comercio_planta_baja_excluye_solo_1_2_pisos():
    b2 = _bld("b2", 100, 100, floors=2)
    b3 = _bld("b3", 300, 100, floors=3)
    out = classify_buildings([b2, b3], [_poi("supermarket", 106, 100)])
    assert [x.bid for x in out] == ["b3"]


def test_poi_otro_excluye_solo_1_piso():
    b1 = _bld("b1", 100, 100, floors=1)
    b2 = _bld("b2", 300, 100, floors=2)
    out = classify_buildings([b1, b2], [_poi("cafe", 106, 100)])
    assert [x.bid for x in out] == ["b2"]


def test_poi_hotel_nunca_excluye():
    b1 = _bld("b1", 100, 100, floors=1)
    out = classify_buildings([b1], [_poi("hotel", 106, 100)])
    assert [x.bid for x in out] == ["b1"]


def test_sin_pois_no_hay_exclusiones():
    b = _bld("b", 100, 100, floors=1)
    assert [x.bid for x in classify_buildings([b])] == ["b"]
    assert [x.bid for x in classify_buildings([b], [])] == ["b"]


def test_poi_rules_parametrizable_y_validado():
    b = _bld("b", 100, 100, floors=1)
    # "cafe" por default es "other" (excluye 1 piso); regla custom lo salva.
    out = classify_buildings([b], [_poi("cafe", 106, 100)],
                             poi_rules={"cafe": "never"})
    assert [x.bid for x in out] == ["b"]
    with pytest.raises(ValueError, match="poi_rules"):
        classify_buildings([b], [_poi("cafe", 106, 100)],
                           poi_rules={"cafe": "boom"})


def test_default_poi_rules_contenido():
    assert DEFAULT_POI_RULES["health"] == "institutional"
    assert DEFAULT_POI_RULES["supermarket"] == "ground_floor"
    assert DEFAULT_POI_RULES["hotel"] == "never"


# --------------------------------------------------------------------------- #
# allocate_population: conservación y restos mayores (§5.3)
# --------------------------------------------------------------------------- #

def test_reparto_restos_mayores_100_en_3_iguales():
    radios = [_radio("R1", 100, 100, 100)]
    bs = [_bld("b1", 80, 100), _bld("b2", 100, 100), _bld("b3", 120, 100)]
    res = allocate_population(radios, bs)
    got = {p.building_id: p.persons for p in res.placements}
    assert got == {"b1": 34, "b2": 33, "b3": 33}   # empate de resto → bid order
    assert res.report.persons_assigned == 100
    assert res.report.buildings_with_population == 3
    assert res.report.buildings_discarded == 0
    assert res.report.radios_without_aptos == ()
    assert res.report.notes == ()


def test_conservacion_exacta_por_radio_y_total():
    radios = [_radio("R1", 100, 100, 37), _radio("R2", 400, 100, 111),
              _radio("R3", 700, 100, 0)]
    bs = [_bld(f"b{i}", 60 + 10 * i, 100) for i in range(5)]
    bs += [_bld(f"c{i}", 360 + 10 * i, 100, floors=2) for i in range(4)]
    res = allocate_population(radios, bs)
    per_zone: dict[str, int] = {}
    for p in res.placements:
        per_zone[p.zone_id] = per_zone.get(p.zone_id, 0) + p.persons
    assert per_zone == {"R1": 37, "R2": 111}      # R3 pop 0: sin asignación
    assert res.report.persons_assigned == 148
    assert res.report.height_sources == {"overture": 9}


def test_edificio_fuera_de_todo_radio_se_descarta():
    radios = [_radio("R1", 100, 100, 50)]
    bs = [_bld("b1", 100, 100), _bld("afuera", 5000, 5000)]
    res = allocate_population(radios, bs)
    assert {p.building_id for p in res.placements} == {"b1"}
    assert res.report.buildings_discarded == 1
    assert res.report.persons_assigned == 50


def test_edificios_no_aptos_con_contador():
    radios = [_radio("R1", 100, 100, 10)]
    bs = [_bld("ok", 100, 100), _bld("tiny", 130, 100, area=8.0)]
    res = allocate_population(radios, bs)
    assert res.report.buildings_not_apt == 1
    assert res.report.persons_assigned == 10


def test_determinismo_rng_none_y_sembrado():
    radios = [_radio("R1", 100, 100, 97), _radio("R2", 400, 100, 53),
              _radio("R3", 4000, 4000, 21)]
    bs = [_bld(f"b{i:02d}", 60 + 9 * i, 100, area=30.0 + 7 * i)
          for i in range(8)]
    bs += [_bld(f"c{i:02d}", 380 + 9 * i, 100, height=3.0 + i)
           for i in range(6)]
    a = allocate_population(radios, bs)
    b = allocate_population(radios, bs)
    assert a == b                                  # rng=None: idéntico
    s1 = allocate_population(radios, bs, rng=random.Random(42))
    s2 = allocate_population(radios, bs, rng=random.Random(42))
    assert s1 == s2                                # sembrado: reproducible
    assert s1.report.persons_assigned == 171


# --------------------------------------------------------------------------- #
# Fallbacks §5.4
# --------------------------------------------------------------------------- #

def test_fallback_1_prestamo_del_vecino_cercano():
    radios = [_radio("R1", 100, 100, 40),      # sin edificios
              _radio("R2", 400, 100, 10)]      # vecino con 1 apto a ~250 m
    bs = [_bld("v1", 400, 100, floors=2)]
    res = allocate_population(radios, bs)
    borrowed = [p for p in res.placements if p.zone_id == "R1"]
    assert len(borrowed) == 1 and borrowed[0].building_id == "v1"
    assert borrowed[0].persons == 40
    assert res.report.radios_without_aptos == ("R1",)
    assert any("LO-W001" in n and "R1" in n and "R2" in n
               for n in res.report.notes)
    assert res.report.persons_assigned == 50


def test_fallback_1_respeta_radio_500_m():
    radios = [_radio("R1", 100, 100, 40),
              _radio("R2", 900, 100, 10)]      # polígonos a ~750 m: > 500
    bs = [_bld("v1", 900, 100)]
    res = allocate_population(radios, bs)
    pseudo = [p for p in res.placements if p.zone_id == "R1"]
    assert len(pseudo) == 1 and pseudo[0].building_id == "R1#pseudo"
    assert pseudo[0].persons == 40
    assert any("LO-W002" in n and "R1" in n for n in res.report.notes)
    assert res.report.height_sources.get("pseudo") == 1


def test_fallback_2_pseudo_edificio():
    radios = [_radio("R1", 100, 100, 40),
              _radio("R2", 5000, 5000, 25)]    # aislado, sin edificios
    bs = [_bld("b1", 100, 100)]
    res = allocate_population(radios, bs)
    assert res.report.radios_without_aptos == ("R2",)
    pseudo = [p for p in res.placements if p.zone_id == "R2"]
    assert len(pseudo) == 1 and pseudo[0].building_id == "R2#pseudo"
    assert pseudo[0].persons == 25
    pt = shapely.point_on_surface(radios[1].polygon)
    assert (pseudo[0].x, pseudo[0].y) == (pt.x, pt.y)
    assert any("LO-W002" in n for n in res.report.notes)


def test_radio_poblacion_0_no_genera_nada_ni_nota():
    radios = [_radio("R1", 100, 100, 0), _radio("R2", 400, 100, 5)]
    bs = [_bld("b1", 400, 100)]
    res = allocate_population(radios, bs)
    assert all(p.zone_id == "R2" for p in res.placements)
    assert res.report.radios_without_aptos == ()
    assert res.report.notes == ()


# --------------------------------------------------------------------------- #
# Hogares (§5.3 paso 4)
# --------------------------------------------------------------------------- #

def test_allocate_households_conserva_y_cae_en_edificios():
    radios = [_radio("R1", 100, 100, 10), _radio("R2", 400, 100, 6)]
    bs = [_bld("b1", 90, 100, area=300.0), _bld("b2", 130, 100, area=100.0),
          _bld("c1", 400, 100)]
    res = allocate_population(radios, bs)
    hh = {"R1": [f"h{i}" for i in range(4)],
          "R2": [f"g{i}" for i in range(2)]}
    places = allocate_households(res, hh)
    assert len(places) == 6
    assert all(isinstance(p, HouseholdPlace) for p in places)
    by_zone: dict[str, list[str]] = {}
    for p in places:
        by_zone.setdefault(p.zone_id, []).append(p.building_id)
    assert {z: len(v) for z, v in by_zone.items()} == {
        z: len(v) for z, v in hh.items()}                  # conserva por zona
    valid = {(p.zone_id, p.building_id) for p in res.placements}
    assert all((p.zone_id, p.building_id) in valid for p in places)
    assert {p.household_id for p in places} == {h for v in hh.values()
                                                for h in v}


def test_allocate_households_determinista_y_jitter():
    radios = [_radio("R1", 100, 100, 10)]
    bs = [_bld("b1", 90, 100, area=30.0), _bld("b2", 110, 100, area=10.0)]
    res = allocate_population(radios, bs)
    hh = {"R1": [f"h{i}" for i in range(5)]}
    a = allocate_households(res, hh)
    b = allocate_households(res, hh)
    assert a == b                                   # rng=None: sin jitter
    assert all((p.x, p.y) in {(90.0, 100.0), (110.0, 100.0)} for p in a)
    s1 = allocate_households(res, hh, rng=random.Random(7), jitter_m=0.5)
    s2 = allocate_households(res, hh, rng=random.Random(7), jitter_m=0.5)
    assert s1 == s2                                 # sembrado: reproducible
    bps = {p.building_id: (p.x, p.y) for p in res.placements}
    for p in s1:
        bx, by = bps[p.building_id]
        assert math.hypot(p.x - bx, p.y - by) <= 0.5 + 1e-9
    with pytest.raises(ValueError, match="R9"):
        allocate_households(res, {"R9": ["x1"]})


# --------------------------------------------------------------------------- #
# Variables (§5.5)
# --------------------------------------------------------------------------- #

def test_distribute_variables_mismo_peso():
    radios = [_radio("R1", 100, 100, 10,
                     variables={"income": 1000.0, "age": 40.0})]
    bs = [_bld("b1", 90, 100, area=300.0), _bld("b2", 130, 100, area=100.0)]
    out = distribute_variables(radios, bs, ["income", "age"])
    # w = área×pisos = 3:1 (áreas exactas al redondeo binario cerca)
    assert out["income"]["b1"] == pytest.approx(750.0)
    assert out["income"]["b2"] == pytest.approx(250.0)
    assert out["age"]["b1"] == pytest.approx(30.0)
    assert out["age"]["b2"] == pytest.approx(10.0)
    assert sum(out["income"].values()) == pytest.approx(1000.0)


def test_distribute_variables_ignora_zonas_sin_variable():
    radios = [_radio("R1", 100, 100, 10, variables={"income": 500.0}),
              _radio("R2", 400, 100, 10)]
    bs = [_bld("b1", 100, 100), _bld("c1", 400, 100)]
    out = distribute_variables(radios, bs, ["income"])
    assert out["income"] == {"b1": 500.0}


# --------------------------------------------------------------------------- #
# Lectores GeoJSON (§5.1)
# --------------------------------------------------------------------------- #

def test_load_radios_geojson(tmp_path):
    from matsimkit.building_localization import load_radios_geojson
    path = tmp_path / "radios.geojson"
    path.write_text("""{"type": "FeatureCollection", "features": [
        {"type": "Feature",
         "properties": {"zone_id": "R1", "population": 42,
                        "households": 12, "income": 900},
         "geometry": {"type": "Polygon", "coordinates":
                      [[[0.0, 0.0], [10.0, 0.0], [10.0, 10.0],
                        [0.0, 10.0], [0.0, 0.0]]]}}]}""", encoding="utf-8")
    radios = load_radios_geojson(str(path))
    assert len(radios) == 1
    r = radios[0]
    assert r.zone_id == "R1" and r.population == 42 and r.households == 12
    assert r.variables == {"income": 900.0}
    assert shapely.area(r.polygon) == pytest.approx(100.0)


def test_load_buildings_geojson(tmp_path):
    from matsimkit.building_localization import load_buildings_geojson
    path = tmp_path / "bld.geojson"
    path.write_text("""{"type": "FeatureCollection", "features": [
        {"type": "Feature", "id": "b1",
         "properties": {"height_m": 12.0, "floors": null},
         "geometry": {"type": "Polygon", "coordinates":
                      [[[0.0, 0.0], [8.0, 0.0], [8.0, 8.0],
                        [0.0, 8.0], [0.0, 0.0]]]}},
        {"type": "Feature",
         "properties": {"bid": "b2", "floors": 4, "source": "gba"},
         "geometry": {"type": "Polygon", "coordinates":
                      [[[20.0, 0.0], [28.0, 0.0], [28.0, 8.0],
                        [20.0, 8.0], [20.0, 0.0]]]}}]}""", encoding="utf-8")
    bs = load_buildings_geojson(str(path))
    assert [b.bid for b in bs] == ["b1", "b2"]
    assert bs[0].height_m == 12.0 and bs[0].floors is None
    assert bs[0].source == "user"              # default: sin source NO se atribuye
    assert bs[1].floors == 4 and bs[1].source == "gba"
    assert floors_of(bs[0]) == 4


def test_load_radios_geojson_errores_accionables(tmp_path):
    from matsimkit.building_localization import load_radios_geojson
    bad = tmp_path / "bad.geojson"
    bad.write_text('{"type": "FeatureCollection", "features": ['
                   '{"type": "Feature", "properties": {"population": 5},'
                   '"geometry": {"type": "Polygon", "coordinates": '
                   '[[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]]}}]}',
                   encoding="utf-8")
    with pytest.raises(ValueError, match="zone_id"):
        load_radios_geojson(str(bad))


# --------------------------------------------------------------------------- #
# Escala (§8 R8): 1_000 radios × 50_000 edificios
# --------------------------------------------------------------------------- #

def test_escala_1000_radios_50000_edificios():
    n_radios, per_radio = 1000, 50
    radios = []
    for i in range(n_radios):
        rx, ry = (i % 40) * 200.0, (i // 40) * 200.0
        radios.append(_radio(f"R{i}", rx + 100, ry + 100, 10 + i % 90,
                             side=200.0))
    buildings = []
    for i in range(n_radios * per_radio):
        ri, k = divmod(i, per_radio)
        rx, ry = (ri % 40) * 200.0, (ri // 40) * 200.0
        buildings.append(_bld(f"b{i}", rx + 4 + (k % 10) * 8.0,
                              ry + 4 + (k // 10) * 8.0, area=64.0))
    total = sum(r.population for r in radios)
    t0 = time.perf_counter()
    res = allocate_population(radios, buildings)
    dt = time.perf_counter() - t0
    assert dt < 5.0, f"allocate_population tardó {dt:.2f} s"
    assert res.report.persons_assigned == total
    # población 10..99 repartida entre 50 edificios: ≤ 1 por edificio
    assert len(res.placements) == sum(min(r.population, per_radio)
                                      for r in radios)
    assert res.report.buildings_discarded == 0

# --------------------------------------------------------------------------- #
# Regression de revisión: pisos en el peso, préstamo de pseudos, validación
# --------------------------------------------------------------------------- #

def test_peso_area_x_pisos_con_altura():
    """Mismo área, pisos distintos: w = área × pisos (4:1), no área sola."""
    radios = [_radio("R1", 100, 100, 50)]
    b1 = _bld("b1", 90, 100, area=100.0, height=12.0)   # 4 pisos → w = 400
    b2 = _bld("b2", 110, 100, area=100.0)               # sin altura → 1 → w = 100
    res = allocate_population(radios, [b1, b2])
    got = {p.building_id: p.persons for p in res.placements}
    assert got == {"b1": 40, "b2": 10}


def test_vecinos_sin_aptos_no_se_prestan_pseudo():
    """Dos radios vecinos sin aptos: cada uno con su PROPIO pseudo-edificio,
    en cualquier orden de entrada; nunca se presta un `R#pseudo` ajeno."""
    rs = [_radio("RA", 100, 100, 40),        # box 50..150
          _radio("RB", 200, 100, 25)]        # box 150..250: adyacentes
    for order in ((0, 1), (1, 0)):
        radios = [rs[i] for i in order]
        res = allocate_population(radios, [])
        by_zone = {p.zone_id: p for p in res.placements}
        assert set(by_zone) == {"RA", "RB"}
        assert by_zone["RA"].building_id == "RA#pseudo"
        assert by_zone["RB"].building_id == "RB#pseudo"
        for r in rs:
            pt = shapely.point_on_surface(r.polygon)
            p = by_zone[r.zone_id]
            assert (p.x, p.y) == (pt.x, pt.y)   # su propio punto, no el ajeno
        assert res.report.persons_assigned == 65
        assert sorted(res.report.radios_without_aptos) == ["RA", "RB"]
        assert len([n for n in res.report.notes if "LO-W002" in n]) == 2


def test_distribute_variables_zona_sin_edificios_error():
    radios = [_radio("R1", 100, 100, 0, variables={"income": 500.0})]
    with pytest.raises(ValueError, match="R1"):
        distribute_variables(radios, [], ["income"])


def test_validacion_de_entradas():
    bowtie = shapely.Polygon([(0, 0), (10, 10), (10, 0), (0, 10)])
    assert not bowtie.is_valid
    with pytest.raises(ValueError, match="population"):
        allocate_population([_radio("R1", 0, 0, -5)], [])
    with pytest.raises(ValueError, match="population"):
        allocate_population([Radio("R1", _box(0, 0, 100), 5.5)], [])
    with pytest.raises(ValueError, match="duplicado"):
        allocate_population([_radio("R1", 0, 0, 5), _radio("R1", 10, 0, 5)],
                            [])
    with pytest.raises(ValueError, match="inválido"):
        allocate_population([Radio("R1", bowtie, 5)], [])
    with pytest.raises(ValueError, match="Polygon"):
        allocate_population([Radio("R1", shapely.Point(0, 0), 5)], [])
    with pytest.raises(ValueError, match="radios"):
        allocate_population([], [])
    with pytest.raises(ValueError, match="duplicado"):
        distribute_variables([_radio("R1", 0, 0, 5),
                              _radio("R1", 10, 0, 5)], [], ["income"])
    with pytest.raises(ValueError, match="bad"):
        classify_buildings([_bld("b1", 0, 0),
                            Building("bad", bowtie, None, None, "overture")])


def test_load_buildings_height_null_fallback(tmp_path):
    """`height_m: null` presente cae a `height` (no se queda en None)."""
    from matsimkit.building_localization import load_buildings_geojson
    path = tmp_path / "bld_height.geojson"
    path.write_text("""{"type": "FeatureCollection", "features": [
        {"type": "Feature",
         "properties": {"bid": "b1", "height_m": null, "height": 9.0},
         "geometry": {"type": "Polygon", "coordinates":
                      [[[0.0, 0.0], [8.0, 0.0], [8.0, 8.0],
                        [0.0, 8.0], [0.0, 0.0]]]}}]}""", encoding="utf-8")
    (bs,) = load_buildings_geojson(str(path))
    assert bs.bid == "b1" and bs.height_m == 9.0
    assert floors_of(bs) == 3


def test_building_metrics_cached_across_classify_zone_split_and_weights(
        monkeypatch):
    import matsimkit.building_localization as bl

    radio = _radio("R1", 0, 0, 100, side=200.0)
    buildings = [_bld(f"b{i}", i * 7.0, 0.0, area=30.0)
                 for i in range(5)]
    for b in buildings:
        assert b.polygon.is_valid
    # sin estado global de módulo: la caché de métricas es un dict LOCAL
    # que las tres etapas comparten explícitamente (como run_pipeline).
    assert not hasattr(bl, "_BUILDING_METRICS")
    metrics_cache = {}
    counted = {"n": 0}

    class _Proxy:
        def __getattr__(self, name):
            if name == "strtree":
                import shapely.strtree as st
                return st
            return getattr(shapely, name)

        def area(self, geom):
            if any(geom is b.polygon for b in buildings):
                counted["n"] += 1
            return shapely.area(geom)

    monkeypatch.setattr(bl, "_shapely", lambda: _Proxy())
    apt = classify_buildings(buildings, metrics_cache=metrics_cache)
    allocate_population([radio], apt, metrics_cache=metrics_cache)
    distribute_variables([radio], apt, [], metrics_cache=metrics_cache)
    # una sola llamada a shapely.area por edificio para las tres etapas
    assert counted["n"] == len(buildings)


def test_building_metrics_cache_isolated_between_runs_by_default(
        monkeypatch):
    """Sin ``metrics_cache`` compartido cada función usa un dict propio:
    dos corridas concurrentes NO comparten estado global (ni hay tabla de
    módulo que retenga edificios)."""
    import matsimkit.building_localization as bl

    radio = _radio("R1", 0, 0, 100, side=200.0)
    buildings = [_bld(f"b{i}", i * 7.0, 0.0, area=30.0) for i in range(3)]
    counted = {"n": 0}

    class _Proxy:
        def __getattr__(self, name):
            if name == "strtree":
                import shapely.strtree as st
                return st
            return getattr(shapely, name)

        def area(self, geom):
            if any(geom is b.polygon for b in buildings):
                counted["n"] += 1
            return shapely.area(geom)

    monkeypatch.setattr(bl, "_shapely", lambda: _Proxy())
    apt = classify_buildings(buildings)
    allocate_population([radio], apt)
    distribute_variables([radio], apt, [])
    # tres etapas independientes ⇒ 3 llamadas a sp.area por edificio
    assert counted["n"] == 3 * len(buildings)


def test_allocate_households_zero_weights_are_uniform_not_last():
    from collections import Counter

    from matsimkit.building_localization import (
        AllocationReport, AllocationResult, BuildingPlacement)

    placements = (
        BuildingPlacement("b1", "R1", 1, 0.0, 0.0, 0.0),
        BuildingPlacement("b2", "R1", 1, 10.0, 0.0, 0.0),
    )
    alloc = AllocationResult(
        placements,
        AllocationReport(persons_assigned=2, buildings_with_population=2))
    hh = {"R1": [f"h{i}" for i in range(4)]}
    places = allocate_households(alloc, hh)
    assert Counter(p.building_id for p in places) == {"b1": 2, "b2": 2}
