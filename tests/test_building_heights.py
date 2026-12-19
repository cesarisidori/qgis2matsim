"""Alturas de edificios desde 3D-GloBFP (H2b): parser SHP/DBF puro + cadena.

Fixtures SHP/DBF escritas con los escritores puros de `fixtures_shp.py`
(stdlib struct): el lector de `building_heights` ignora el .shx, así que
las fixtures no lo escriben (o escriben uno corrupto para probar el ignore).
"""
import math
import struct
import time

import pytest

pytest.importorskip(
    "shapely", reason="las alturas requieren el extra 'geo' "
                      "(pip install matsimkit[geo])")

import shapely  # noqa: E402

from matsimkit.building_heights import (  # noqa: E402
    GlobfpRecord,
    HeightsReport,
    apply_heights,
    allocate_with_heights,
    read_globfp_shapefile,
)
from matsimkit.building_localization import (  # noqa: E402
    Building,
    Radio,
    allocate_population,
    floors_of,
)
try:
    from fixtures_shp import _box_rings, _polyz_content, _tile
except ImportError:  # pytest importlib-mode: el dir de tests no está en sys.path
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from fixtures_shp import _box_rings, _polyz_content, _tile


# --------------------------------------------------------------------------- #
# Lectura SHP + DBF
# --------------------------------------------------------------------------- #

def test_read_fixture_redondea_poligonos(tmp_path):
    shp = _tile(tmp_path,
                [_box_rings(0, 0, 10, 10), _box_rings(20, 0, 30, 20)],
                [{"height": "24.0"}, {"height": "3.5"}])
    recs = read_globfp_shapefile(shp)
    assert [r.bid for r in recs] == ["globfp:1", "globfp:2"]
    assert [r.height_m for r in recs] == [24.0, 3.5]
    assert shapely.area(recs[0].polygon) == pytest.approx(100.0)
    assert shapely.area(recs[1].polygon) == pytest.approx(200.0)


def test_read_multiparte_es_multipoligono(tmp_path):
    shp = _tile(tmp_path,
                [_box_rings(0, 0, 10, 10) + _box_rings(20, 0, 30, 10)],
                [{"height": "9.0"}])
    recs = read_globfp_shapefile(shp)
    assert isinstance(recs[0].polygon, shapely.MultiPolygon)
    assert shapely.area(recs[0].polygon) == pytest.approx(200.0)


def test_read_hueco_es_poligono_con_agujero(tmp_path):
    shp = _tile(tmp_path,
                [_box_rings(0, 0, 100, 100) + _box_rings(40, 40, 60, 60)],
                [{"height": "12.0"}])
    recs = read_globfp_shapefile(shp)
    assert isinstance(recs[0].polygon, shapely.Polygon)
    assert len(recs[0].polygon.interiors) == 1
    assert shapely.area(recs[0].polygon) == pytest.approx(9600.0)


def test_read_bid_field(tmp_path):
    shp = _tile(tmp_path, [_box_rings(0, 0, 10, 10)],
                [{"height": "9.0", "FID": "abc-7"}],
                fields=(("height", "N", 10, 3), ("FID", "C", 10, 0)))
    recs = read_globfp_shapefile(shp, bid_field="FID")
    assert recs[0].bid == "abc-7"
    # campo de altura case-insensitive
    assert read_globfp_shapefile(shp, height_field="HEIGHT")[0].height_m == 9.0


def test_read_alturas_invalidas_se_omiten_con_nota(tmp_path):
    shp = _tile(tmp_path,
                [_box_rings(0, 0, 10, 10), _box_rings(20, 0, 30, 10),
                 _box_rings(40, 0, 50, 10), _box_rings(60, 0, 70, 10)],
                [{"height": "9.0"}, {"height": "-5.0"},
                 {"height": "nan"}, {"height": ""}])
    notes: list[str] = []
    recs = read_globfp_shapefile(shp, notes=notes)
    assert [r.height_m for r in recs] == [9.0]
    assert len(notes) == 3 and all("GH-W001" in n for n in notes)


def test_read_campo_altura_ausente_error_accionable(tmp_path):
    shp = _tile(tmp_path, [_box_rings(0, 0, 10, 10)], [{"height": "9.0"}])
    with pytest.raises(ValueError, match="altura"):
        read_globfp_shapefile(shp, height_field="altura")


def test_read_shape_no_soportado_se_omite_con_nota(tmp_path):
    shp = _tile(tmp_path, [None, _box_rings(0, 0, 10, 10)],
                [{"height": ""}, {"height": "9.0"}])
    notes: list[str] = []
    recs = read_globfp_shapefile(shp, notes=notes)
    assert [r.bid for r in recs] == ["globfp:2"]
    assert len(notes) == 1 and "GH-W002" in notes[0]


def test_read_registro_borrado_se_salta(tmp_path):
    shp = _tile(tmp_path,
                [_box_rings(0, 0, 10, 10), _box_rings(20, 0, 30, 10)],
                ["*", {"height": "9.0"}])
    notes: list[str] = []
    recs = read_globfp_shapefile(shp, notes=notes)
    assert [r.bid for r in recs] == ["globfp:2"]
    assert notes == []


def test_read_ignora_shx(tmp_path):
    shp = _tile(tmp_path, [_box_rings(0, 0, 10, 10)], [{"height": "9.0"}],
                corrupt_shx=True)
    assert read_globfp_shapefile(shp)[0].height_m == 9.0


def test_read_sin_dbf_error_accionable(tmp_path):
    shp = _tile(tmp_path, [_box_rings(0, 0, 10, 10)], [{"height": "9.0"}])
    (tmp_path / "tile.dbf").unlink()
    with pytest.raises(ValueError, match=r"\.dbf"):
        read_globfp_shapefile(shp)


def test_read_sin_shp_error_accionable(tmp_path):
    with pytest.raises(ValueError, match="no existe"):
        read_globfp_shapefile(str(tmp_path / "falta.shp"))


def test_read_shp_truncado_error_accionable(tmp_path):
    shp = _tile(tmp_path,
                [_box_rings(0, 0, 10, 10), _box_rings(20, 0, 30, 10)],
                [{"height": "9.0"}, {"height": "9.0"}])
    data = (tmp_path / "tile.shp").read_bytes()
    (tmp_path / "tile.shp").write_bytes(data[:-40])  # corta el registro 2
    with pytest.raises(ValueError, match="truncado"):
        read_globfp_shapefile(shp)


def test_read_dbf_truncado_error_accionable(tmp_path):
    _tile(tmp_path, [_box_rings(0, 0, 10, 10), _box_rings(20, 0, 30, 10)],
          [{"height": "9.0"}, {"height": "9.0"}])
    data = (tmp_path / "tile.dbf").read_bytes()
    (tmp_path / "tile.dbf").write_bytes(data[:-15])
    with pytest.raises(ValueError, match="truncado"):
        read_globfp_shapefile(str(tmp_path / "tile.shp"))


def test_read_desalineacion_shp_dbf_con_nota(tmp_path):
    shp = _tile(tmp_path, [_box_rings(0, 0, 10, 10)],
                [{"height": "9.0"}, {"height": "5.0"}])
    notes: list[str] = []
    recs = read_globfp_shapefile(shp, notes=notes)
    assert len(recs) == 1
    assert len(notes) == 1 and "GH-W003" in notes[0]


# --------------------------------------------------------------------------- #
# apply_heights: solape y cadena de prioridad
# --------------------------------------------------------------------------- #

def _box(cx, cy, w=10.0, h=10.0):
    return shapely.box(cx - w / 2.0, cy - h / 2.0, cx + w / 2.0, cy + h / 2.0)


def _bld(bid, cx, cy, *, area=100.0, height=None, floors=None, source="overture"):
    side = math.sqrt(area)
    return Building(bid, _box(cx, cy, side, side), height, floors, source)


def _rec(bid, poly, height=9.0):
    return GlobfpRecord(bid, poly, height)


def test_solape_exacto_toma_altura_globfp():
    b = _bld("b1", 100, 100)
    recs = [_rec("g1", _box(100, 100), 30.0)]
    out, rep = apply_heights([b], records=recs)
    assert out[0].height_m == 30.0 and out[0].floors is None
    assert out[0].source == "globfp" and floors_of(out[0]) == 10
    assert rep.globfp == 1 and rep.height_sources == {"globfp": 1}


def test_solape_parcial_elige_mejor_iou_no_mayor_area():
    # A: solape 50 m² (IoU 1/3); B: 4×10 dentro (IoU 0.4) → gana B por IoU
    b = _bld("b1", 100, 100)
    recs = [_rec("gA", _box(108, 100), 12.0), _rec("gB", _box(99, 100, w=4.0),
                                                    12.0)]
    out, rep = apply_heights([b], records=recs)
    assert out[0].height_m == 12.0 and rep.globfp == 1


def test_empate_iou_resuelve_por_orden_de_entrada():
    b = _bld("b1", 100, 100)
    recs = [_rec("gX", _box(100, 100), 15.0), _rec("gY", _box(100, 100), 9.0)]
    out, rep = apply_heights([b], records=recs)
    assert out[0].height_m == 15.0     # primer registro del empate
    assert rep.globfp == 1


def test_sin_solape_cae_al_default():
    b = _bld("b1", 100, 100)
    out, rep = apply_heights([b], records=[_rec("g1", _box(500, 500), 9.0)])
    assert out[0] == b
    assert rep.default == 1 and rep.globfp == 0
    assert any("GH-W004" in n for n in rep.notes)


def test_cadena_prioridad_completa():
    explicit = _bld("b1", 0, 0, floors=4, source="user")
    con_num = Building("b2", _box(100, 0), 30.0, None, "overture", 5)
    con_altura = _bld("b3", 200, 0, height=27.0)
    vacio = _bld("b4", 300, 0)
    recs = [_rec("g1", _box(0, 0), 99.0), _rec("g2", _box(100, 0), 99.0),
            _rec("g3", _box(300, 0), 6.0)]
    out, rep = apply_heights([explicit, con_num, con_altura, vacio],
                             records=recs)
    assert out[0] == explicit                       # floors manda, source intacto
    assert floors_of(out[0]) == 4
    assert out[1].height_m == 30.0 and out[1].source == "overture"
    assert floors_of(out[1]) == 5                   # num_floors sobre height_m
    assert out[2] == con_altura                     # height_m Overture intacto
    assert out[3].height_m == 6.0 and out[3].source == "globfp"
    assert (rep.explicit_floors, rep.overture, rep.globfp, rep.default) == \
        (1, 2, 1, 0)
    assert rep.total == 4 and rep.height_sources == {
        "explicit_floors": 1, "overture": 2, "globfp": 1}


def test_sin_registros_todo_por_defecto():
    bs = [_bld("b1", 0, 0, height=9.0), _bld("b2", 10, 0)]
    out, rep = apply_heights(bs, records=[])
    assert out == bs and rep.overture == 1 and rep.default == 1
    assert rep.total == 2 and rep.notes == ()
    out2, rep2 = apply_heights(bs)
    assert out2 == bs and rep2.total == 2


def test_registros_en_ruta_shp(tmp_path):
    shp = _tile(tmp_path, [_box_rings(0, 0, 10, 10)], [{"height": "21.0"}])
    b = _bld("b1", 5, 5)
    out, rep = apply_heights([b], records=shp)
    assert out[0].height_m == 21.0 and rep.globfp == 1


def test_no_muta_los_edificios_de_entrada():
    b = _bld("b1", 0, 0)
    out, _ = apply_heights([b], records=[_rec("g1", _box(0, 0), 12.0)])
    assert b.height_m is None and out[0].height_m == 12.0
    assert out[0] is not b


def test_report_contadores_suman_y_notas_ordenadas():
    bs = [_bld("b1", 0, 0, floors=2), _bld("b2", 10, 0, height=6.0),
          _bld("b3", 20, 0), _bld("b4", 500, 500)]
    out, rep = apply_heights(bs, records=[_rec("g1", _box(20, 0), 9.0)])
    assert rep.total == len(bs) == 4
    assert set(rep.height_sources) == {"explicit_floors", "overture",
                                       "globfp", "default"}


def test_altura_invalida_en_record_manual_se_omite_con_nota():
    b = _bld("b1", 0, 0)
    out, rep = apply_heights([b], records=[GlobfpRecord("g", _box(0, 0),
                                                        float("nan"))])
    assert out == [b] and rep.default == 1
    assert any("GH-W001" in n for n in rep.notes)


def test_floors_of_prefiere_num_floors():
    assert floors_of(Building("b", _box(0, 0), 30.0, None, "overture", 7)) == 7
    assert floors_of(Building("b", _box(0, 0), 30.0, 2, "overture", 7)) == 2


# --------------------------------------------------------------------------- #
# allocate_with_heights (E2E)
# --------------------------------------------------------------------------- #

def _radio(zone_id, x0, y0, x1, y1, population):
    return Radio(zone_id, shapely.box(x0, y0, x1, y1), population)


def test_allocate_with_heights_diferencia_por_altura():
    radios = [_radio("R1", 0, 0, 100, 100, 100)]
    # dos edificios idénticos salvo por la altura que trae GloBFP
    bs = [_bld("b_alto", 20, 50), _bld("b_bajo", 70, 50)]
    recs = [_rec("g_alto", _box(20, 50), 30.0),      # 10 pisos
            _rec("g_bajo", _box(70, 50), 3.0)]       # 1 piso
    res = allocate_with_heights(radios, bs, records=recs)
    persons = {p.building_id: p.persons for p in res.placements}
    assert persons["b_alto"] > persons["b_bajo"]     # peso área×pisos real
    assert res.report.persons_assigned == 100        # conservación EXACTA
    assert res.report.height_sources["globfp"] == 2
    assert res.heights_report is not None
    assert res.heights_report.globfp == 2

    # sin alturas: split 50/50 (misma área) ≠ reparto con alturas
    base = allocate_population(radios, bs)
    base_persons = {p.building_id: p.persons for p in base.placements}
    assert base_persons == {"b_alto": 50, "b_bajo": 50}
    assert persons != base_persons
    assert sum(persons.values()) == 100


def test_allocate_with_heights_sin_registros_iguala_population():
    radios = [_radio("R1", 0, 0, 100, 100, 7)]
    bs = [_bld("b1", 20, 50), _bld("b2", 70, 50)]
    res = allocate_with_heights(radios, bs)
    base = allocate_population(radios, bs)
    assert [(p.building_id, p.persons) for p in res.placements] == \
        [(p.building_id, p.persons) for p in base.placements]
    assert res.heights_report.default == 2


# --------------------------------------------------------------------------- #
# Review: tangencia, paridad de anillos, validaciones SHP/DBF, cadena
# --------------------------------------------------------------------------- #

def test_tangencia_no_asigna_altura():
    """Borde compartido (área de intersección 0) NO asigna altura."""
    b = _bld("b1", 100, 100)                     # 95..105 en x
    recs = [_rec("g1", shapely.box(105.0, 95.0, 115.0, 105.0))]
    out, rep = apply_heights([b], records=recs)
    assert out[0].height_m is None and rep.globfp == 0 and rep.default == 1


def test_isla_dentro_de_hueco_area_6800(tmp_path):
    """Paridad de profundidad: shell 100², hueco 60², isla 20² → 6800 m²."""
    shp = _tile(tmp_path,
                [_box_rings(0, 0, 100, 100) + _box_rings(20, 20, 80, 80)
                 + _box_rings(40, 40, 60, 60)],
                [{"height": "12.0"}])
    recs = read_globfp_shapefile(shp)
    assert shapely.area(recs[0].polygon) == pytest.approx(6800.0)
    assert isinstance(recs[0].polygon, shapely.MultiPolygon)


def test_anillos_coincidentes_error_accionable(tmp_path):
    """Estructura degenerada (dos anillos coincidentes) → error, no área
    equivocada."""
    shp = _tile(tmp_path,
                [_box_rings(0, 0, 10, 10) + _box_rings(0, 0, 10, 10)],
                [{"height": "9.0"}])
    with pytest.raises(ValueError, match="degenerados"):
        read_globfp_shapefile(shp)


def test_poligonz_tipo_15_se_lee(tmp_path):
    shp = _tile(tmp_path, [_polyz_content(_box_rings(0, 0, 10, 10))],
                [{"height": "24.0"}])
    recs = read_globfp_shapefile(shp)
    assert recs[0].height_m == 24.0
    assert shapely.area(recs[0].polygon) == pytest.approx(100.0)


def test_registro_tipo5_corto_error_accionable(tmp_path):
    shp = _tile(tmp_path, [struct.pack("<i", 5) + b"\x00" * 20],
                [{"height": "9.0"}])
    with pytest.raises(ValueError, match="corrupto"):
        read_globfp_shapefile(shp)


def test_trailing_bytes_pequenos_nota_grandes_error(tmp_path):
    shp = _tile(tmp_path, [_box_rings(0, 0, 10, 10)], [{"height": "9.0"}])
    notes: list[str] = []
    (tmp_path / "tile.shp").write_bytes(
        (tmp_path / "tile.shp").read_bytes() + b"\x00\x00\x00")
    assert len(read_globfp_shapefile(shp, notes=notes)) == 1
    assert any("GH-W005" in n for n in notes)
    (tmp_path / "tile.shp").write_bytes(
        (tmp_path / "tile.shp").read_bytes() + b"\x00" * 9)
    with pytest.raises(ValueError, match="corrupto"):
        read_globfp_shapefile(shp)


def test_dbf_sin_registros(tmp_path):
    shp = _tile(tmp_path, [_box_rings(0, 0, 10, 10)], [])
    notes: list[str] = []
    assert read_globfp_shapefile(shp, notes=notes) == []
    assert any("GH-W003" in n for n in notes)


def test_dbf_campos_duplicados_error_accionable(tmp_path):
    shp = _tile(tmp_path, [_box_rings(0, 0, 10, 10)], [{"height": "9.0"}],
                fields=(("height", "N", 10, 3), ("HEIGHT", "N", 10, 3)))
    with pytest.raises(ValueError, match="duplicado"):
        read_globfp_shapefile(shp)


def test_dbf_campo_memo_error_accionable(tmp_path):
    shp = _tile(tmp_path, [_box_rings(0, 0, 10, 10)], [{"height": "9.0"}],
                fields=(("height", "N", 10, 3), ("nota", "M", 10, 0)))
    with pytest.raises(ValueError, match="memo"):
        read_globfp_shapefile(shp)


def test_dbf_record_len_incoherente_error_accionable(tmp_path):
    shp = _tile(tmp_path, [_box_rings(0, 0, 10, 10)], [{"height": "9.0"}])
    data = bytearray((tmp_path / "tile.dbf").read_bytes())
    data[10:12] = struct.pack("<H", 3)           # record_len imposible
    (tmp_path / "tile.dbf").write_bytes(bytes(data))
    with pytest.raises(ValueError, match="record_len"):
        read_globfp_shapefile(shp)


def test_floors_negativo_rechazado_en_ambas_entradas():
    """floors = -1 ya no rompe la conservación en silencio: error accionable
    en apply_heights y en allocate_population."""
    bad = _bld("b", 0, 0, floors=-1)
    with pytest.raises(ValueError, match="floors"):
        apply_heights([bad])
    radios = [_radio("R1", 0, 0, 100, 100, 10)]
    with pytest.raises(ValueError, match="floors"):
        allocate_population(radios, [bad])
    with pytest.raises(ValueError, match="num_floors"):
        allocate_population(radios, [Building("b", _box(0, 0), None, None,
                                              "overture", 0)])


def test_altura_presente_bloquea_globfp():
    b = _bld("b3", 0, 0, height=27.0)
    out, rep = apply_heights([b], records=[_rec("g1", _box(0, 0), 99.0)])
    assert out[0].height_m == 27.0 and rep.overture == 1 and rep.globfp == 0
    assert rep.notes == ()


def test_num_floors_preserva_source_original():
    b = Building("b", _box(0, 0), 30.0, None, "gba", 5)
    out, rep = apply_heights([b])
    assert out[0].source == "gba"                # no se reescribe a "overture"
    assert rep.overture == 1                     # el bucket marca la rama


def test_crs_wgs84_sin_reproyectar_nota_y_default(tmp_path):
    """CRS realista: edificio en metros cerca del origen, tile en WGS84 →
    0 solapes + nota GH-W004 (el módulo NO transforma)."""
    shp = _tile(tmp_path, [_box_rings(-60.9, -33.0, -60.89, -32.99)],
                [{"height": "9.0"}])
    b = _bld("b1", 0, 0)
    out, rep = apply_heights([b], records=shp)
    assert out[0].height_m is None and rep.globfp == 0 and rep.default == 1
    assert any("GH-W004" in n for n in rep.notes)


def test_read_un_anillo_vectorizado_igual_a_polygon(tmp_path):
    """El camino vectorizado (shapely 2) produce el MISMO Polygon (WKB) que
    `Polygon(ring)`, incluso con un anillo degenerado de 3 puntos."""
    from matsimkit.building_heights import _rings_to_geom

    ring_ok = [[(0.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0)]]
    ring_3pt = [[(1.0, 1.0), (2.0, 1.0), (1.0, 1.0)]]
    ring_3pt_open = [[(5.0, 5.0), (7.0, 5.0), (7.0, 7.0)]]
    shp = _tile(tmp_path, [ring_ok, ring_3pt, ring_3pt_open],
                [{"height": "9.0"}, {"height": "8.0"}, {"height": "7.0"}])
    recs = read_globfp_shapefile(shp)
    assert len(recs) == 3
    assert recs[0].polygon.wkb == _rings_to_geom(
        [[(0.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0), (0.0, 0.0)]],
        shapely).wkb
    assert recs[1].polygon.wkb == _rings_to_geom(
        [[(1.0, 1.0), (2.0, 1.0), (1.0, 1.0)]], shapely).wkb
    assert recs[2].polygon.wkb == _rings_to_geom(
        [[(5.0, 5.0), (7.0, 5.0), (7.0, 7.0), (5.0, 5.0)]],
        shapely).wkb


# --------------------------------------------------------------------------- #
# Escala: 20 000 edificios × 5 000 registros < 3 s
# --------------------------------------------------------------------------- #

def test_read_dbf_decodes_only_requested_fields(tmp_path):
    from matsimkit.building_heights import _read_dbf

    fields = (("height", "N", 10, 3), ("bid", "C", 12, 0),
              ("ruido", "C", 20, 0))
    shp = _tile(tmp_path, [_box_rings(0, 0, 10, 10)],
                [{"height": "9.5", "bid": "abc", "ruido": "x" * 10}],
                fields=fields)
    all_fields, rows = _read_dbf(str(tmp_path / "tile.dbf"),
                                 keep_fields={"height"})
    assert [f.name for f in all_fields] == ["height", "bid", "ruido"]
    assert list(rows[0]) == ["height"]
    assert rows[0]["height"].strip() == "9.5"
    recs = read_globfp_shapefile(shp, bid_field="bid")
    assert len(recs) == 1 and recs[0].bid == "abc"
    assert recs[0].height_m == 9.5


def test_read_bbox_discards_outside_and_matches_full_bbox(tmp_path):
    shp = _tile(tmp_path,
                [_box_rings(0, 0, 10, 10),
                 _box_rings(100, 100, 110, 110)],
                [{"height": "9.0"}, {"height": "15.0"}])
    base = read_globfp_shapefile(shp)
    full = read_globfp_shapefile(
        shp, bbox_wgs84=(-50.0, -50.0, 200.0, 200.0))
    assert [r.bid for r in full] == [r.bid for r in base]
    assert [r.height_m for r in full] == [r.height_m for r in base]
    assert [r.polygon.wkb for r in full] == [r.polygon.wkb for r in base]
    clipped = read_globfp_shapefile(
        shp, bbox_wgs84=(-5.0, -5.0, 20.0, 20.0))
    assert [r.bid for r in clipped] == ["globfp:1"]
    assert clipped[0].height_m == 9.0
    with pytest.raises(ValueError, match="bbox_wgs84"):
        read_globfp_shapefile(shp, bbox_wgs84=(10.0, 0.0, 0.0, 10.0))


def test_read_corrupt_single_ring_isolated_goes_to_notes(tmp_path):
    nan = float("nan")
    corrupt = [[(nan, 0.0), (1.0, 0.0), (1.0, 1.0), (nan, 0.0)]]
    shp = _tile(tmp_path,
                [_box_rings(0, 0, 10, 10), corrupt,
                 _box_rings(20, 0, 30, 10)],
                [{"height": "9.0"}, {"height": "8.0"},
                 {"height": "7.0"}])
    notes: list[str] = []
    recs = read_globfp_shapefile(shp, notes=notes)
    assert [r.bid for r in recs] == ["globfp:1", "globfp:3"]
    assert [r.height_m for r in recs] == [9.0, 7.0]
    assert len(notes) == 1 and "GH-W002" in notes[0]
    assert "registro 2" in notes[0] and "anillo corrupto" in notes[0]


def test_apply_heights_record_areas_lazy_only_for_hits(monkeypatch):
    import matsimkit.building_heights as bh

    records = [
        GlobfpRecord(f"g{i}", _box(i * 20.0, 0.0, 5.0, 5.0), 9.0)
        for i in range(60)
    ]
    buildings = [_bld("b1", 30 * 20.0, 0.0, area=16.0)]
    counted = {"n": 0}

    class _Proxy:
        def __getattr__(self, name):
            if name == "strtree":
                import shapely.strtree as st
                return st
            return getattr(shapely, name)

        def area(self, geom):
            if any(geom is rec.polygon for rec in records):
                counted["n"] += 1
            return shapely.area(geom)

    monkeypatch.setattr(bh, "_shapely", lambda: _Proxy())
    out, rep = apply_heights(buildings, records=records)
    assert out[0].source == "globfp" and rep.globfp == 1
    assert counted["n"] == 1, (
        "solo debe calcularse el área del registro que realmente es candidato")


def test_escala_20k_edificios_5k_registros():
    step = 12.0
    buildings = [
        Building(f"b{i}", shapely.box((i % 200) * step, (i // 200) * step,
                                      (i % 200) * step + 10.0,
                                      (i // 200) * step + 10.0))
        for i in range(20_000)
    ]
    # 1 de cada 4 edificios tiene huella GloBFP exacta
    records = [
        GlobfpRecord(f"g{i}", buildings[i * 4].polygon, 9.0)
        for i in range(5_000)
    ]
    start = time.perf_counter()
    out, rep = apply_heights(buildings, records=records)
    elapsed = time.perf_counter() - start
    assert len(out) == 20_000
    assert rep.globfp == 5_000 and rep.default == 15_000
    assert rep.total == 20_000
    assert elapsed < 3.0, f"apply_heights tardó {elapsed:.2f} s (límite 3 s)"
