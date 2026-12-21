"""Hito H5: acciones GUI de población (requiere PyQGIS).

Se prueban las partes GUI verificables headless: extracción de capas a datos
planos (con reproyección), guardado de ajustes y el diálogo de validación.
El worker puro ya se prueba en `tests/test_population_logic.py` sin QGIS.
"""

import os
from pathlib import Path

import pytest

pytest.importorskip("qgis.core", reason="requiere PyQGIS instalado")

from qgis.core import (QgsCoordinateReferenceSystem, QgsFeature,
                       QgsField, QgsGeometry, QgsPointXY, QgsProject,
                       QgsVectorLayer)
from qgis.PyQt.QtCore import QVariant

from qgis2matsim import population_actions as pa
from qgis2matsim import population_logic as pl
from qgis2matsim import population_globfp_source as plsrc

try:
    from fixtures_shp import _box_rings, _tile as _write_tile
except ImportError:  # pytest importlib-mode: el dir de tests no está en sys.path
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
    from fixtures_shp import _box_rings, _tile as _write_tile


def _polygon_layer(crs, *, with_attrs=True):
    layer = QgsVectorLayer(
        f"Polygon?crs={crs}", "radios", "memory")
    if with_attrs:
        from qgis.core import QgsFields

        fields = QgsFields()
        fields.append(QgsField("id", QVariant.String))
        fields.append(QgsField("pob", QVariant.Int))
        layer.dataProvider().addAttributes(fields)
        layer.updateFields()
    return layer


def _add_radio(layer, x, y, zone_id, pop, extra=()):
    feature = QgsFeature(layer.fields())
    feature.setGeometry(QgsGeometry.fromPolygonXY([[
        QgsPointXY(x, y), QgsPointXY(x + 500, y),
        QgsPointXY(x + 500, y + 500), QgsPointXY(x, y + 500),
        QgsPointXY(x, y)]]))
    if layer.fields().indexFromName("id") >= 0:
        feature.setAttributes([zone_id, pop, *extra])
    layer.dataProvider().addFeature(feature)
    layer.updateExtents()
    return feature


def test_extract_radios_materializes_wkt_and_attrs(qgis_app):
    layer = _polygon_layer("EPSG:32719")
    _add_radio(layer, 500000.0, 5800000.0, "R1", 100)
    QgsProject.instance().setCrs(QgsCoordinateReferenceSystem("EPSG:32719"))
    rows, attractors, warnings = pa.extract_radios(
        layer, zone_field="id", population_field="pob")
    assert not warnings
    assert len(rows) == 1
    assert rows[0]["zone_id"] == "R1"
    assert rows[0]["population"] == 100
    assert rows[0]["wkt"].startswith("Polygon")
    assert rows[0]["variables"] == {}
    assert attractors == {}


def test_extract_radios_variables_need_explicit_allowlist(qgis_app):
    """Passthrough de variables: SOLO campos con allowlist explícita."""
    from qgis.core import QgsFields

    layer = _polygon_layer("EPSG:32719")
    fields = QgsFields()
    fields.append(QgsField("id", QVariant.String))
    fields.append(QgsField("pob", QVariant.Int))
    fields.append(QgsField("N_HOG_1", QVariant.Int))
    layer.dataProvider().addAttributes(fields)
    layer.updateFields()
    _add_radio(layer, 0.0, 0.0, "R2", 10, extra=[4])
    # sin allowlist: nada pasa (default = semilla degenerada uniforme)
    rows, _, _ = pa.extract_radios(layer, zone_field="id",
                                   population_field="pob")
    assert rows[0]["variables"] == {}
    # con allowlist: solo el campo pedido
    rows, _, _ = pa.extract_radios(
        layer, zone_field="id", population_field="pob",
        variables_fields=("N_HOG_1",))
    assert rows[0]["variables"] == {"N_HOG_1": 4.0}


def test_extract_radios_default_variables_use_indec_prefixes(qgis_app):
    """Default: solo campos PERSONA_/HOGAR_; una lista explícita la reemplaza."""
    from qgis.core import QgsFields

    layer = _polygon_layer("EPSG:32719")
    fields = QgsFields()
    fields.append(QgsField("id", QVariant.String))
    fields.append(QgsField("pob", QVariant.Int))
    fields.append(QgsField("PERSONA_ESTUDIA", QVariant.Int))
    fields.append(QgsField("HOGAR_TOTPOBH_1", QVariant.Int))
    fields.append(QgsField("OTRO_NUM", QVariant.Int))
    layer.dataProvider().addAttributes(fields)
    layer.updateFields()
    _add_radio(layer, 0.0, 0.0, "R2", 10, extra=[3, 7, 99])
    QgsProject.instance().setCrs(QgsCoordinateReferenceSystem("EPSG:32719"))
    rows, _, _ = pa.extract_radios(layer, zone_field="id",
                                   population_field="pob")
    assert rows[0]["variables"] == {
        "PERSONA_ESTUDIA": 3.0, "HOGAR_TOTPOBH_1": 7.0}
    rows2, _, _ = pa.extract_radios(
        layer, zone_field="id", population_field="pob",
        variables_fields=("HOGAR_TOTPOBH_1",))
    assert rows2[0]["variables"] == {"HOGAR_TOTPOBH_1": 7.0}


def test_population_dialog_build_inputs_passes_indec_variable_default(
        qgis_app, tmp_path):
    from qgis.core import QgsFields

    radios = _polygon_layer("EPSG:32719")
    radios.setName("radios_indec")
    fields = QgsFields()
    fields.append(QgsField("id", QVariant.String))
    fields.append(QgsField("pob", QVariant.Int))
    fields.append(QgsField("PERSONA_CONDACT_Ocupado", QVariant.Int))
    fields.append(QgsField("OTRO_NUM", QVariant.Int))
    radios.dataProvider().addAttributes(fields)
    radios.updateFields()
    _add_radio(radios, 0.0, 0.0, "R1", 10, extra=[6, 99])
    buildings = _polygon_layer("EPSG:32719")
    buildings.setName("buildings_indec")
    QgsProject.instance().addMapLayer(radios)
    QgsProject.instance().addMapLayer(buildings)
    QgsProject.instance().setCrs(
        QgsCoordinateReferenceSystem("EPSG:32719"))
    try:
        dialog = pa.PopulationDialog(None, None, settings=_FakeSettings())
        dialog.radiosCombo.setLayer(radios)
        dialog.buildingsCombo.setLayer(buildings)
        dialog.zoneField.setField("id")
        dialog.populationField.setField("pob")
        dialog.heightField.setField("")
        dialog.floorsField.setField("")
        dialog.crsConfirm.setChecked(True)
        dialog.outWidget.setFilePath(str(tmp_path))
        assert "PERSONA_" in dialog.radiosCombo.toolTip()
        assert "HOGAR_" in dialog.radiosCombo.toolTip()
        inputs = dialog._build_inputs()
        assert inputs.radios[0]["variables"] == {
            "PERSONA_CONDACT_Ocupado": 6.0}
        dialog.hide()
    finally:
        QgsProject.instance().removeMapLayer(radios.id())
        QgsProject.instance().removeMapLayer(buildings.id())


def test_extract_radios_rejects_invalid_layer_crs(qgis_app):
    layer = QgsVectorLayer("Polygon?crs=", "radios", "memory")
    with pytest.raises(pl.PopulationError, match="CRS"):
        pa.extract_radios(layer, zone_field="id", population_field="pob")


def test_extract_radios_reprojects_to_project_crs(qgis_app):
    layer = _polygon_layer("EPSG:4326")
    _add_radio(layer, -58.4, -34.6, "R1", 10)
    QgsProject.instance().setCrs(QgsCoordinateReferenceSystem("EPSG:32719"))
    rows, _, warnings = pa.extract_radios(
        layer, zone_field="id", population_field="pob")
    assert not warnings
    import re

    nums = [float(v) for v in re.findall(r"-?\d+\.?\d*", rows[0]["wkt"])]
    # ya no son grados (lat/lon): coordenadas planas UTM en metros
    assert all(abs(n) > 180 for n in nums)


def test_extraction_flags_missing_geometry(qgis_app):
    layer = _polygon_layer("EPSG:32719")
    feature = QgsFeature(layer.fields())
    feature.setAttributes(["R0", 5])
    layer.dataProvider().addFeature(feature)
    layer.updateExtents()
    rows, _, warnings = pa.extract_radios(layer, zone_field="id",
                                          population_field="pob")
    assert rows == []
    assert warnings and "geometría" in warnings[0]


def test_population_pipeline_task_runs_pure_work(qgis_app, tmp_path):
    radios = [{"zone_id": "R1", "population": 10,
               "wkt": "POLYGON((0 0, 500 0, 500 500, 0 500, 0 0))"}]
    buildings = [{"bid": "b1",
                  "wkt": "POLYGON((10 10, 22 10, 22 22, 10 22, 10 10))",
                  "height_m": 9.0}]
    inputs = pl.PopulationInputs(
        radios=tuple(radios), buildings=tuple(buildings),
        crs="EPSG:32719", out_dir=str(tmp_path), crs_confirmed=True)
    results = []
    failures = []

    def done(result):
        results.append(result)

    def fail(error):
        failures.append(error)

    task = pa.PopulationPipelineTask(inputs, done, fail)
    ok = task.run()
    assert ok, str(task.error)
    task.finished(ok)
    assert results and not failures
    assert results[0]["population_path"].endswith(".gz")


# --------------------------------------------------------------------------- settings round-trip

class _FakeSettings:
    def __init__(self):
        self.values = {}

    def value(self, key, default=None, type=None):
        return self.values.get(key, default)

    def setValue(self, key, value):
        self.values[key] = value


def _register_layer(qgis_app, name):
    layer = _polygon_layer("EPSG:32719")
    _add_radio(layer, 0.0, 0.0, "R1", 10)
    layer.setName(name)
    QgsProject.instance().addMapLayer(layer)
    return layer


def _add_building(layer, x0, y0, bid, size=12.0):
    feature = QgsFeature(layer.fields())
    feature.setGeometry(QgsGeometry.fromPolygonXY([[
        QgsPointXY(x0, y0), QgsPointXY(x0 + size, y0),
        QgsPointXY(x0 + size, y0 + size), QgsPointXY(x0, y0 + size),
        QgsPointXY(x0, y0)]]))
    if layer.fields().indexFromName("id") >= 0:
        feature.setAttributes([bid, 0])
    layer.dataProvider().addFeature(feature)
    layer.updateExtents()
    return feature


def _lonlat_box(x0, y0, x1, y1):
    pytest.importorskip("pyproj", reason="reproyección del tile 3D-GloBFP")
    from pyproj import Transformer

    tr = Transformer.from_crs("EPSG:32719", "EPSG:4326", always_xy=True)
    lon0, lat0 = tr.transform(x0, y0)
    lon1, lat1 = tr.transform(x1, y1)
    return min(lon0, lon1), min(lat0, lat1), max(lon0, lon1), max(lat0, lat1)


def test_population_dialog_settings_round_trip(qgis_app, tmp_path):
    """Todos los combos (capas y campos) y el resto del dominio persisten."""
    from qgis.PyQt.QtWidgets import QDialog

    layer = _register_layer(qgis_app, "radios_test")
    try:
        settings = _FakeSettings()
        dialog = pa.PopulationDialog(None, None, settings=settings)
        dialog.radiosCombo.setLayer(layer)
        dialog.zoneField.setField("id")
        dialog.populationField.setField("pob")
        dialog.householdsField.setField("")
        dialog.attractorField.setField("")
        dialog.heightField.setField("")
        dialog.floorsField.setField("")
        dialog.poiCategoryField.setField("")
        dialog.seedSpin.setValue(0)  # seed 0 es válida, nunca falsy
        dialog.odWidget.setFilePath("/tmp/od.csv")
        dialog.outWidget.setFilePath(str(tmp_path))
        dialog.modeCombo.setCurrentText("od")
        dialog._save_settings()

        dialog2 = pa.PopulationDialog(None, None, settings=settings)
        assert dialog2.radiosCombo.currentLayer() is layer
        assert dialog2.zoneField.currentField() == "id"
        assert dialog2.populationField.currentField() == "pob"
        assert dialog2.seedSpin.value() == 0
        assert dialog2.modeCombo.currentText() == "od"
        assert dialog2.odWidget.filePath() == "/tmp/od.csv"
        assert dialog2.outWidget.filePath() == str(tmp_path)
        saved = pl.stored_population_settings(settings)
        assert saved["seed"] == 0 and saved["mode"] == "od"
        dialog.hide()
        dialog2.hide()
    finally:
        QgsProject.instance().removeMapLayer(layer.id())
        del QDialog


# --------------------------------------------------------------------------- zonas genéricas y densidad


def _layer_with_fields(name, fields, crs="EPSG:32719", geom="Polygon"):
    from qgis.core import QgsFields

    layer = QgsVectorLayer(f"{geom}?crs={crs}", name, "memory")
    qfields = QgsFields()
    for field_name, field_type in fields:
        qfields.append(QgsField(field_name, field_type))
    layer.dataProvider().addAttributes(qfields)
    layer.updateFields()
    return layer


def _add_poly(layer, x, y, values, *, width=100.0, height=100.0):
    feature = QgsFeature(layer.fields())
    feature.setGeometry(QgsGeometry.fromPolygonXY([[
        QgsPointXY(x, y), QgsPointXY(x + width, y),
        QgsPointXY(x + width, y + height),
        QgsPointXY(x, y + height), QgsPointXY(x, y)]]))
    feature.setAttributes(list(values))
    layer.dataProvider().addFeature(feature)
    layer.updateExtents()
    return feature


def test_report_overture_desde_geojson_de_prepare(qgis_app, tmp_path,
                                                  monkeypatch):
    """Flujo real R4: los edificios del GeoJSON que prepara
    `scripts/prepare_rosario_data.py` (features con `source='overture'`)
    llegan al reporte con la línea «Overture (ODbL)»; sin el tag
    (properties ausente/None en el GeoJSON) NO se atribuye."""
    # GeoJSON de entrada estilo CLI de Overture (sin source, properties
    # {} o null) → el script real lo etiqueta con `_tag_overture_source`
    import importlib.util
    import json as _json

    repo = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location(
        "prepare_rosario_data_flow", repo / "scripts" /
        "prepare_rosario_data.py")
    prepare = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(prepare)

    geojson = {
        "type": "FeatureCollection", "features": [
            {"type": "Feature", "id": "b1",
             "geometry": {"type": "Point", "coordinates": [1, 2]}},
            {"type": "Feature", "id": "b2", "properties": None,
             "geometry": {"type": "Point", "coordinates": [3, 4]}},
        ]}
    QgsProject.instance().setCrs(
        QgsCoordinateReferenceSystem("EPSG:32719"))

    def layer_from(sources, name):
        """Capa de memoria con el campo `source` que sale del GeoJSON."""
        layer = _layer_with_fields(name, [("source", QVariant.String)])
        for i, source in enumerate(sources):
            _add_poly(layer, 10.0 * (i + 1), 10.0, [source], width=12,
                      height=12)
        return layer
    radio = {
        "zone_id": "R1", "population": 10,
        "wkt": "POLYGON((0 0, 500 0, 500 500, 0 500, 0 0))",
    }

    def run_with(rows, out):
        inputs = pl.PopulationInputs(
            radios=(radio,), buildings=tuple(rows), crs="EPSG:32719",
            out_dir=str(out), crs_confirmed=True)
        return pl.run_pipeline(inputs, rng_seed=None)

    # 1) taggeado: el flujo real (script → extract_buildings) atribuye
    tagged_path = tmp_path / "tagged.geojson"
    tagged_path.write_text(_json.dumps(geojson), encoding="utf-8")
    prepare._tag_overture_source(tagged_path)
    tagged = [f["properties"].get("source")
              for f in _json.loads(tagged_path.read_text(
                  encoding="utf-8"))["features"]]
    cases = [("tagged", tagged, True), ("raw", [None, None], False)]
    for label, sources, expect in cases:
        layer = layer_from(sources, f"bld_{label}_prepare")
        rows, _ = pa.extract_buildings(layer, height_field="",
                                       floors_field="")
        assert rows, label
        out = tmp_path / f"out_{label}"
        out.mkdir()
        dialog = pa.PopulationDialog(None, None, settings=_FakeSettings())
        monkeypatch.setattr(pa, "QMessageBox", _FakeMessageBox)
        dialog._show_done(run_with(rows, out))
        text = (out / "population_report.txt").read_text(encoding="utf-8")
        assert ("Overture (ODbL)" in text) is expect, label
        dialog.hide()


def test_extract_radios_density_ha_and_km2_generic_layer(qgis_app):
    QgsProject.instance().setCrs(QgsCoordinateReferenceSystem("EPSG:32719"))
    layer = _layer_with_fields("manzanas", [
        ("zona", QVariant.String),
        ("dens_pob", QVariant.Double),
        ("shape_area", QVariant.Double),
    ])
    # 100×100 m = 10000 m² = 1 ha = 0.01 km²
    _add_poly(layer, 500_000.0, 5_800_000.0, ["M1", 10.0, 10_000.0])
    _add_poly(layer, 500_200.0, 5_800_000.0, ["M2", 1_000.0, 10_000.0])
    suggestion = pl.suggest_zone_fields(layer.fields().names())
    assert suggestion["zone"] == "zona"
    assert suggestion["density"] == "dens_pob"

    rows_ha, _, warn_ha = pa.extract_radios(
        layer, zone_field="zona", population_field="dens_pob",
        population_mode=pl.POPULATION_MODE_DENSITY_HA)
    assert not warn_ha
    assert {r["zone_id"]: r["population"] for r in rows_ha} == {
        "M1": 10, "M2": 1_000}

    rows_km2, _, warn_km2 = pa.extract_radios(
        layer, zone_field="zona", population_field="dens_pob",
        population_mode=pl.POPULATION_MODE_DENSITY_KM2)
    assert not warn_km2
    assert {r["zone_id"]: r["population"] for r in rows_km2} == {
        "M1": 0, "M2": 10}


def test_extract_radios_density_pipeline_generic_zone_layer(
        qgis_app, tmp_path):
    QgsProject.instance().setCrs(QgsCoordinateReferenceSystem("EPSG:32719"))
    x0, y0 = 500_000.0, 5_800_000.0
    for mode, density in (
            (pl.POPULATION_MODE_DENSITY_HA, 10.0),
            (pl.POPULATION_MODE_DENSITY_KM2, 1_000.0)):
        layer = _layer_with_fields(f"hex_{mode}", [
            ("zona", QVariant.String),
            ("dens_pob", QVariant.Double),
        ])
        _add_poly(layer, x0, y0, ["Z1", density])
        rows, _, warnings = pa.extract_radios(
            layer, zone_field="zona", population_field="dens_pob",
            population_mode=mode)
        assert not warnings
        assert rows[0]["population"] == 10
        building = {
            "bid": "b1",
            "wkt": (f"POLYGON(({x0 + 10} {y0 + 10}, {x0 + 22} {y0 + 10}, "
                    f"{x0 + 22} {y0 + 22}, {x0 + 10} {y0 + 22}, "
                    f"{x0 + 10} {y0 + 10}))"),
            "height_m": 9.0,
        }
        inputs = pl.PopulationInputs(
            radios=tuple(rows), buildings=(building,),
            crs="EPSG:32719", out_dir=str(tmp_path / mode),
            crs_confirmed=True)
        result = pl.run_pipeline(inputs, rng_seed=7)
        assert result["report"]["counts"]["radios"] == 1
        assert result["report"]["counts"]["persons"] == 10
        assert result["report"]["counts"]["plans"] == 10


def test_extract_radios_generic_codzon_columns_pipeline(qgis_app, tmp_path):
    QgsProject.instance().setCrs(QgsCoordinateReferenceSystem("EPSG:32719"))
    layer = _layer_with_fields("lotes", [
        ("codzon", QVariant.String),
        ("tot_persona", QVariant.Int),
        ("vivi", QVariant.Int),
    ])
    _add_poly(layer, 500_000.0, 5_800_000.0, ["C1", 100, 40],
              width=500.0, height=500.0)
    assert pl.suggest_zone_fields(layer.fields().names()) == {
        "zone": "codzon", "population": "tot_persona",
        "households": None, "attractor": None, "density": None,
    }
    rows, _, warnings = pa.extract_radios(
        layer, zone_field="codzon", population_field="tot_persona",
        households_field="vivi")
    assert not warnings
    assert rows[0]["population"] == 100
    assert rows[0]["households"] == 40
    building = {
        "bid": "b1",
        "wkt": ("POLYGON((500010 5800010, 500022 5800010, "
                "500022 5800022, 500010 5800022, 500010 5800010))"),
        "height_m": 9.0,
    }
    inputs = pl.PopulationInputs(
        radios=tuple(rows), buildings=(building,), crs="EPSG:32719",
        out_dir=str(tmp_path), crs_confirmed=True)
    result = pl.run_pipeline(inputs, rng_seed=7)
    assert result["report"]["counts"]["persons"] == 100


def test_extract_radios_density_overflow_warns_and_sets_population_none(qgis_app):
    QgsProject.instance().setCrs(QgsCoordinateReferenceSystem("EPSG:32719"))
    layer = _layer_with_fields("dens_overflow", [
        ("zona", QVariant.String),
        ("dens_pob", QVariant.Double),
    ])
    _add_poly(layer, 0.0, 0.0, ["Z1", 1e308], width=1e6, height=1e6)
    rows, _, warnings = pa.extract_radios(
        layer, zone_field="zona", population_field="dens_pob",
        population_mode=pl.POPULATION_MODE_DENSITY_HA)
    assert rows[0]["population"] is None
    assert any("no finita" in w for w in warnings)


def test_extract_radios_density_invalid_warns_and_sets_population_none(qgis_app):
    QgsProject.instance().setCrs(QgsCoordinateReferenceSystem("EPSG:32719"))
    layer = _layer_with_fields("dens_mala", [
        ("zona", QVariant.String),
        ("dens_pob", QVariant.String),
    ])
    _add_poly(layer, 0.0, 0.0, ["Z1", "no-numerica"])
    rows, _, warnings = pa.extract_radios(
        layer, zone_field="zona", population_field="dens_pob",
        population_mode=pl.POPULATION_MODE_DENSITY_HA)
    assert rows[0]["population"] is None
    assert any("densidad" in w for w in warnings)

    line_layer = _layer_with_fields("lineas", [
        ("zona", QVariant.String),
        ("dens_pob", QVariant.Double),
    ], geom="LineString")
    feature = QgsFeature(line_layer.fields())
    feature.setGeometry(QgsGeometry.fromPolylineXY([
        QgsPointXY(0, 0), QgsPointXY(100, 0)]))
    feature.setAttributes(["L1", 100.0])
    line_layer.dataProvider().addFeature(feature)
    line_layer.updateExtents()
    rows_line, _, warnings_line = pa.extract_radios(
        line_layer, zone_field="zona", population_field="dens_pob",
        population_mode=pl.POPULATION_MODE_DENSITY_HA)
    assert rows_line[0]["population"] is None
    assert any("área" in w for w in warnings_line)


def test_extract_attractors_curve_geometry_segmentized(qgis_app):
    QgsProject.instance().setCrs(QgsCoordinateReferenceSystem("EPSG:32719"))
    layer = _layer_with_fields("atr_curva", [
        ("cat", QVariant.String),
    ], geom="CurvePolygon")
    feature = QgsFeature(layer.fields())
    feature.setGeometry(QgsGeometry.fromWkt(
        "CURVEPOLYGON(CIRCULARSTRING(0 0, 5 5, 10 0, 5 -5, 0 0))"))
    feature.setAttributes(["hospital"])
    layer.dataProvider().addFeature(feature)
    layer.updateExtents()
    rows, warnings = pa.extract_attractors(
        layer, category_field="cat")
    assert not warnings and len(rows) == 1
    assert rows[0]["wkt"].startswith("Polygon")
    assert "CurvePolygon" not in rows[0]["wkt"]
    assert rows[0]["area_m2"] > 0


def test_extract_radios_curve_geometry_segmentized(qgis_app):
    QgsProject.instance().setCrs(QgsCoordinateReferenceSystem("EPSG:32719"))
    layer = _layer_with_fields("radio_curva", [
        ("zona", QVariant.String),
        ("pob", QVariant.Int),
    ], geom="CircularString")
    feature = QgsFeature(layer.fields())
    feature.setGeometry(QgsGeometry.fromWkt(
        "CIRCULARSTRING(0 0, 5 5, 10 0)"))
    feature.setAttributes(["Z1", 10])
    layer.dataProvider().addFeature(feature)
    layer.updateExtents()
    rows, _, warnings = pa.extract_radios(
        layer, zone_field="zona", population_field="pob")
    assert not warnings and len(rows) == 1
    assert rows[0]["population"] == 10
    assert rows[0]["wkt"].startswith("LineString")
    assert "CircularString" not in rows[0]["wkt"]


def test_extract_attractors_missing_fields_warn_and_degrade(qgis_app):
    layer = _layer_with_fields("atr_campos", [
        ("cat", QVariant.String),
        ("cap", QVariant.Double),
    ])
    _add_poly(layer, 0.0, 0.0, ["hospital", 10.0])
    rows, warnings = pa.extract_attractors(
        layer, category_field="no_cat", capacity_field="no_cap")
    assert len(rows) == 1
    assert rows[0]["category"] == "other"
    assert "capacity" not in rows[0]
    joined = "\n".join(warnings)
    assert "el campo 'no_cat' no existe en la capa 'atr_campos'" in joined
    assert "el campo 'no_cap' no existe en la capa 'atr_campos'" in joined


def test_extract_attractors_invalid_capacities_warn_and_fall_chain(
        qgis_app):
    QgsProject.instance().setCrs(QgsCoordinateReferenceSystem("EPSG:32719"))
    layer = _layer_with_fields("atr_caps", [
        ("cat", QVariant.String),
        ("cap", QVariant.String),
    ], geom="Point")
    for i, value in enumerate(("-5", "0", "nan", "inf", "abc")):
        feature = QgsFeature(layer.fields())
        feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(i, 0)))
        feature.setAttributes(["hospital", value])
        layer.dataProvider().addFeature(feature)
    layer.updateExtents()
    rows, warnings = pa.extract_attractors(
        layer, category_field="cat", capacity_field="cap")
    assert len(rows) == 5
    assert all("capacity" not in row for row in rows)
    assert all(row["category"] == "hospital" for row in rows)
    assert any("5 atractor" in w and "capacity" in w for w in warnings)


def test_extract_attractors_allowlist_capacity_warning_and_area(qgis_app):
    QgsProject.instance().setCrs(QgsCoordinateReferenceSystem("EPSG:32719"))
    points = _layer_with_fields("atr_puntos", [
        ("cat", QVariant.String),
        ("cap", QVariant.String),
        ("extra", QVariant.String),
    ], geom="Point")
    for x, values in (
            (0.0, ["hospital", "250", "x"]),
            (100.0, ["", "abc", "y"]),
            (200.0, ["salud", "5", "z"])):
        feature = QgsFeature(points.fields())
        feature.setAttributes(values)
        if x < 200.0:
            feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(x, 0)))
        points.dataProvider().addFeature(feature)
    points.updateExtents()
    rows, warnings = pa.extract_attractors(
        points, category_field="cat", capacity_field="cap")
    assert len(rows) == 2
    assert rows[0]["category"] == "hospital"
    assert rows[0]["capacity"] == 250.0
    assert "extra" not in rows[0]
    assert rows[1]["category"] == "other"
    assert "capacity" not in rows[1]
    assert any("sin geometría" in w for w in warnings)
    assert any("capacity" in w and "1 atractor" in w for w in warnings)

    polys = _layer_with_fields("atr_polys", [
        ("cat", QVariant.String),
        ("cap", QVariant.String),
    ])
    _add_poly(polys, 10.0, 10.0, ["educacion", ""])
    rows_poly, warnings_poly = pa.extract_attractors(
        polys, category_field="cat", capacity_field="cap")
    assert not warnings_poly
    assert rows_poly[0]["category"] == "educacion"
    assert rows_poly[0]["area_m2"] == pytest.approx(10_000.0)
    assert "capacity" not in rows_poly[0]


# --------------------------------------------------------------------------- diálogo: atractores, densidad y autocompletado


def test_population_dialog_new_settings_round_trip(qgis_app):
    from qgis.PyQt.QtWidgets import QDialog

    radios = _register_layer(qgis_app, "radios_new_settings")
    attractors = _layer_with_fields("atractores_new_settings", [
        ("cat", QVariant.String),
        ("cap", QVariant.Double),
    ])
    _add_poly(attractors, 0.0, 0.0, ["hospital", 100.0])
    QgsProject.instance().addMapLayer(attractors)
    try:
        settings = _FakeSettings()
        dialog = pa.PopulationDialog(None, None, settings=settings)
        dialog.radiosCombo.setLayer(radios)
        dialog.zoneField.setField("id")
        dialog.populationField.setField("pob")
        dialog.populationModeCombo.setCurrentIndex(
            dialog.populationModeCombo.findData(
                pl.POPULATION_MODE_DENSITY_KM2))
        dialog.attractorsCombo.setLayer(attractors)
        dialog.attractorCategoryField.setField("cat")
        dialog.attractorCapacityField.setField("cap")
        dialog._save_settings()

        saved = pl.stored_population_settings(settings)
        assert saved["attractors_layer"] == "atractores_new_settings"
        assert saved["attractor_category_field"] == "cat"
        assert saved["attractor_capacity_field"] == "cap"
        assert saved["population_mode"] == pl.POPULATION_MODE_DENSITY_KM2
        assert settings.values[pl.KEY_POPULATION_MODE] == \
            pl.POPULATION_MODE_DENSITY_KM2

        dialog2 = pa.PopulationDialog(None, None, settings=settings)
        assert dialog2.radiosCombo.currentLayer() is radios
        assert dialog2.populationModeCombo.currentData() == \
            pl.POPULATION_MODE_DENSITY_KM2
        assert dialog2.attractorsCombo.currentLayer() is attractors
        assert dialog2.attractorCategoryField.currentField() == "cat"
        assert dialog2.attractorCapacityField.currentField() == "cap"
        dialog.hide()
        dialog2.hide()
    finally:
        QgsProject.instance().removeMapLayer(radios.id())
        QgsProject.instance().removeMapLayer(attractors.id())


def test_population_dialog_set_current_index_updates_fields_and_attractors(
        qgis_app):
    """setCurrentIndex NO emite layerChanged en QGIS real: igual autocompleta."""
    from qgis.PyQt.QtWidgets import QDialog

    QgsProject.instance().setCrs(QgsCoordinateReferenceSystem("EPSG:32719"))
    radios = _layer_with_fields("indec_radios_idx", [
        ("RADIO_ID", QVariant.String),
        ("POB", QVariant.Int),
        ("HOG", QVariant.Int),
    ], geom="Point")
    other = _layer_with_fields("otra_capa_idx", [
        ("foo", QVariant.String),
    ], geom="Point")
    attractors = _layer_with_fields("atr_idx", [
        ("cat", QVariant.String),
        ("cap", QVariant.Double),
    ])
    for layer in (radios, other, attractors):
        QgsProject.instance().addMapLayer(layer)
    dialog = pa.PopulationDialog(None, None, settings=_FakeSettings())
    try:
        idx_other = dialog.radiosCombo.findText(other.name())
        idx_target = dialog.radiosCombo.findText(radios.name())
        assert idx_other >= 0 and idx_target >= 0
        dialog.radiosCombo.setCurrentIndex(idx_other)
        dialog.radiosCombo.setCurrentIndex(idx_target)
        assert dialog.radiosCombo.currentLayer() is radios
        assert dialog.zoneField.currentField() == "RADIO_ID"
        assert dialog.populationField.currentField() == "POB"
        assert dialog.householdsField.currentField() == "HOG"
        assert dialog.attractorField.currentField() == ""

        idx_atr = dialog.attractorsCombo.findText(attractors.name())
        assert idx_atr >= 0
        dialog.attractorsCombo.setCurrentIndex(idx_atr)
        assert dialog.attractorsCombo.currentLayer() is attractors
        assert dialog.attractorCategoryField.layer() is attractors
        assert dialog.attractorCapacityField.layer() is attractors
    finally:
        dialog.hide()
        del QDialog
        for layer in (radios, other, attractors):
            QgsProject.instance().removeMapLayer(layer.id())


def test_population_dialog_autocomplete_preserves_manual_choice(qgis_app):
    from qgis.PyQt.QtWidgets import QDialog

    QgsProject.instance().setCrs(QgsCoordinateReferenceSystem("EPSG:32719"))
    layer1 = _layer_with_fields("auto_1", [
        ("foo", QVariant.String), ("zona", QVariant.String),
        ("pob_total", QVariant.Int), ("hog", QVariant.Int),
        ("empleo", QVariant.Double),
    ], geom="Point")
    layer2 = _layer_with_fields("auto_2", [
        ("foo", QVariant.String), ("radio", QVariant.String),
        ("poblacion", QVariant.Int), ("HOGARES", QVariant.Int),
        ("atr", QVariant.Double),
    ], geom="Point")
    layer3 = _layer_with_fields("auto_3", [
        ("zona", QVariant.String), ("dens_pob", QVariant.Double),
        ("shape_area", QVariant.Double),
    ], geom="Point")
    layer4 = _layer_with_fields("auto_4", [
        ("bar", QVariant.String), ("zona_nueva", QVariant.String),
        ("poblacion_total", QVariant.Int),
        ("hogares_total", QVariant.Int),
        ("empleo_total", QVariant.Double),
    ], geom="Point")
    for layer in (layer1, layer2, layer3, layer4):
        QgsProject.instance().addMapLayer(layer)
    dialog = pa.PopulationDialog(None, None, settings=_FakeSettings())
    try:
        dialog.radiosCombo.setLayer(layer1)
        assert dialog.zoneField.currentField() == "zona"
        assert dialog.populationField.currentField() == "pob_total"
        assert dialog.householdsField.currentField() == "hog"
        assert dialog.attractorField.currentField() == "empleo"
        assert "autocompleta" in dialog.zoneField.toolTip().lower()

        # elección manual con campo presente: al cambiar de capa NO se pisa
        dialog.zoneField.setField("foo")
        dialog.radiosCombo.setLayer(layer2)
        assert dialog.zoneField.currentField() == "foo"
        assert dialog.populationField.currentField() == "poblacion"
        assert dialog.householdsField.currentField() == "HOGARES"
        assert dialog.attractorField.currentField() == "atr"

        # capa nueva SIN el campo manual "foo": se limpia el flag y se sugiere
        # (no queda el primer campo arbitrario "bar")
        dialog.radiosCombo.setLayer(layer4)
        assert dialog.zoneField.currentField() == "zona_nueva"
        assert dialog.populationField.currentField() == "poblacion_total"
        assert dialog.householdsField.currentField() == "hogares_total"
        assert dialog.attractorField.currentField() == "empleo_total"

        # Fix 2: vaciar un opcional a mano se respeta al cambiar de capa
        dialog2 = pa.PopulationDialog(None, None, settings=_FakeSettings())
        dialog2.radiosCombo.setLayer(layer1)
        assert dialog2.householdsField.currentField() == "hog"
        dialog2.householdsField.setField("")
        dialog2.attractorField.setField("")
        dialog2.radiosCombo.setLayer(layer2)
        assert dialog2.householdsField.currentField() == ""
        assert dialog2.attractorField.currentField() == ""
        assert dialog2.zoneField.currentField() == "radio"
        dialog2.hide()

        # modo densidad autocompleta el campo dens_pob (no manual)
        dialog3 = pa.PopulationDialog(None, None, settings=_FakeSettings())
        dialog3.radiosCombo.setLayer(layer3)
        dialog3.populationModeCombo.setCurrentIndex(
            dialog3.populationModeCombo.findData(
                pl.POPULATION_MODE_DENSITY_HA))
        assert dialog3.populationField.currentField() == "dens_pob"
        assert dialog3.zoneField.currentField() == "zona"
        dialog3.hide()
        dialog.hide()
    finally:
        for layer in (layer1, layer2, layer3, layer4):
            QgsProject.instance().removeMapLayer(layer.id())
        del QDialog


# --------------------------------------------------------------------------- alturas 3D-GloBFP (H2b, diálogo)


def _tile_folder(root, *, grid_id="373"):
    sub = root / f"tile_{grid_id}"
    sub.mkdir(parents=True, exist_ok=True)
    (sub / "tile.shp").touch()
    return sub / "tile.shp"


def test_population_dialog_globfp_default_from_last_dir(qgis_app, tmp_path):
    """El default del SHP sale de `globfp/last_dir` con su tile_<grid_id>."""
    shp = _tile_folder(tmp_path)
    settings = _FakeSettings()
    settings.values["QGIS2MATSim/globfp/last_dir"] = str(tmp_path)
    dialog = pa.PopulationDialog(None, None, settings=settings)
    assert dialog.globfpWidget.filePath() == str(shp)
    assert dialog.useGlobfp.isChecked()
    dialog.hide()

    # sin last_dir no hay default: ruta vacía y casilla sin marcar
    dialog2 = pa.PopulationDialog(None, None, settings=_FakeSettings())
    assert dialog2.globfpWidget.filePath() == ""
    assert not dialog2.useGlobfp.isChecked()
    dialog2.hide()

    # preferencia guardada manda sobre el default (case: tile existe pero
    # el usuario desactivó la casilla antes)
    settings3 = _FakeSettings()
    settings3.values["QGIS2MATSim/globfp/last_dir"] = str(tmp_path)
    settings3.values["QGIS2MATSim/population/use_globfp"] = "0"
    dialog3 = pa.PopulationDialog(None, None, settings=settings3)
    assert dialog3.useGlobfp.isChecked() is False
    dialog3.hide()


def test_population_dialog_globfp_settings_round_trip(qgis_app, tmp_path):
    """La ruta del tile y la casilla persisten en `population/*`."""
    layer = _register_layer(qgis_app, "radios_globfp")
    try:
        settings = _FakeSettings()
        dialog = pa.PopulationDialog(None, None, settings=settings)
        dialog.radiosCombo.setLayer(layer)
        dialog.zoneField.setField("id")
        dialog.populationField.setField("pob")
        dialog.seedSpin.setValue(-1)
        tile_shp = tmp_path / "tile.shp"
        tile_shp.touch()
        dialog.globfpWidget.setFilePath(str(tile_shp))
        # edición manual del .shp (setFilePath dispara `fileChanged`)
        dialog.globfpWidget.fileChanged.emit(str(tile_shp))
        dialog.useGlobfp.setChecked(False)
        dialog._save_settings()

        dialog2 = pa.PopulationDialog(None, None, settings=settings)
        assert dialog2.globfpWidget.filePath() == str(tmp_path / "tile.shp")
        assert not dialog2.useGlobfp.isChecked()

        dialog2.useGlobfp.setChecked(True)
        dialog2._save_settings()
        saved = pl.stored_population_settings(settings)
        assert saved["globfp_shp"] == str(tmp_path / "tile.shp")
        assert saved["use_globfp"] is True
        dialog.hide()
        dialog2.hide()
    finally:
        QgsProject.instance().removeMapLayer(layer.id())


def test_resolve_default_globfp_shp_priority(tmp_path):
    """Prioridad pura: guardada existente → last_shp existente → default."""
    saved = _tile_folder(tmp_path / "tile_A")
    last = _tile_folder(tmp_path / "tile_B", grid_id="374")
    assert pa.resolve_default_globfp_shp(
        str(saved), str(last), _FakeSettings()) == str(saved)
    # guardada inexistente no pisa el tile de la última descarga
    assert pa.resolve_default_globfp_shp(
        str(tmp_path / "borrado" / "tile.shp"), str(last),
        _FakeSettings()) == str(last)
    # sin guardada ni last: default desde `last_dir`
    settings = _FakeSettings()
    settings.values[pa.KEY_GLOBFP_LAST_DIR] = str(tmp_path / "tile_B")
    assert pa.resolve_default_globfp_shp(
        "", "", settings) == str(last)
    # guardada CARPETA existente: se respeta (contrato de `globfp_shp`)
    assert pa.resolve_default_globfp_shp(
        str(tmp_path / "tile_A"), "", _FakeSettings()) \
        == str(tmp_path / "tile_A")


def test_globfp_default_despues_de_segunda_descarga(qgis_app, tmp_path):
    """Descarga A → guardado automático de la generación → descarga B:
    el default del diálogo debe reflejar el tile B. Antes, la ruta
    autocompletada A persistida en `globfp_shp` pisaba `last_shp`."""
    shp_a = _tile_folder(tmp_path / "a")
    shp_b = _tile_folder(tmp_path / "b", grid_id="374")
    settings = _FakeSettings()
    settings.values[pa.KEY_GLOBFP_LAST_DIR] = str(tmp_path / "a")
    dialog = pa.PopulationDialog(None, None, settings=settings)
    assert dialog.globfpWidget.filePath() == str(shp_a)
    # guardado automático SIN edición manual del widget: `globfp_shp`
    # no se persiste (el autocompletado no cuenta como elección)
    dialog._save_settings()
    assert pl.stored_population_settings(settings)["globfp_shp"] == ""
    settings.setValue(pa.KEY_GLOBFP_LAST_SHP, str(shp_b))
    dialog.hide()
    dialog2 = pa.PopulationDialog(None, None, settings=settings)
    assert dialog2.globfpWidget.filePath() == str(shp_b)
    dialog2.hide()


def test_globfp_autocompletado_no_marca_edicion(qgis_app, tmp_path):
    """El autocompletado programático no marca `_globfp_shp_edited` y no
    persiste `globfp_shp`."""
    shp = _tile_folder(tmp_path)
    settings = _FakeSettings()
    settings.values[pa.KEY_GLOBFP_LAST_DIR] = str(tmp_path)
    dialog = pa.PopulationDialog(None, None, settings=settings)
    assert dialog.globfpWidget.filePath() == str(shp)
    assert not dialog._globfp_shp_edited
    dialog._save_settings()
    assert pl.stored_population_settings(settings)["globfp_shp"] == ""
    dialog.hide()


def test_globfp_guardada_inexistente_cae_a_last_shp(qgis_app, tmp_path):
    """Una ruta guardada que ya no existe no bloquea el default: cae a
    `last_shp` y, si falta, al default de `last_dir`."""
    shp_b = _tile_folder(tmp_path / "b", grid_id="374")
    settings = _FakeSettings()
    settings.setValue(pa.KEY_GLOBFP_SHP, str(tmp_path / "borrado" / "tile.shp"))
    settings.setValue(pa.KEY_GLOBFP_LAST_SHP, str(shp_b))
    dialog = pa.PopulationDialog(None, None, settings=settings)
    assert dialog.globfpWidget.filePath() == str(shp_b)
    dialog.hide()


def test_population_dialog_globfp_checked_without_shp_rejects(qgis_app):
    """Casilla activada sin ruta ⇒ error accionable de `_build_inputs`."""
    layer = _register_layer(qgis_app, "radios_globfp2")
    try:
        QgsProject.instance().setCrs(
            QgsCoordinateReferenceSystem("EPSG:32719"))
        settings = _FakeSettings()
        dialog = pa.PopulationDialog(None, None, settings=settings)
        dialog.radiosCombo.setLayer(layer)
        dialog.buildingsCombo.setLayer(layer)
        dialog.zoneField.setField("id")
        dialog.populationField.setField("pob")
        dialog.crsConfirm.setChecked(True)
        dialog.useGlobfp.setChecked(True)
        dialog.globfpWidget.setFilePath("")
        with pytest.raises(pl.PopulationError, match="elegí el .shp del"):
            dialog._build_inputs()
        dialog.hide()
    finally:
        QgsProject.instance().removeMapLayer(layer.id())


def test_population_dialog_globfp_flow_wires_inputs_and_pipeline(
        qgis_app, tmp_path):
    """Diálogo → `PopulationInputs.globfp_shp` → `run_pipeline` con tile.

    Casilla marcada con un tile sintético: `_build_inputs` conserva el .shp
    y el pipeline lo aplica (el edificio sin altura toma la del tile).
    Casilla desmarcada: sin `globfp_shp` y sin reporte de alturas.
    """
    x0, y0 = 500000.0, 5800000.0
    QgsProject.instance().setCrs(
        QgsCoordinateReferenceSystem("EPSG:32719"))
    radios = _polygon_layer("EPSG:32719")
    _add_radio(radios, x0, y0, "R1", 100)
    radios.setName("radios_globfp_flow")
    buildings = _polygon_layer("EPSG:32719")
    _add_building(buildings, x0 + 10.0, y0 + 10.0, "B1")
    buildings.setName("buildings_globfp_flow")
    QgsProject.instance().addMapLayer(radios)
    QgsProject.instance().addMapLayer(buildings)
    try:
        tile_dir = tmp_path / "globfp"
        tile_dir.mkdir()
        lon0, lat0, lon1, lat1 = _lonlat_box(
            x0 + 5.0, y0 + 5.0, x0 + 30.0, y0 + 30.0)
        shp = _write_tile(tile_dir, [_box_rings(lon0, lat0, lon1, lat1)],
                          [{"height": "27.0"}])
        dialog = pa.PopulationDialog(None, None, settings=_FakeSettings())
        dialog.radiosCombo.setLayer(radios)
        dialog.buildingsCombo.setLayer(buildings)
        dialog.zoneField.setField("id")
        dialog.populationField.setField("pob")
        dialog.heightField.setField("")
        dialog.floorsField.setField("")
        dialog.crsConfirm.setChecked(True)
        out_pos = tmp_path / "out_pos"
        out_pos.mkdir()
        dialog.outWidget.setFilePath(str(out_pos))
        dialog.useGlobfp.setChecked(True)
        dialog.globfpWidget.setFilePath(shp)

        inputs = dialog._build_inputs()
        assert inputs.globfp_shp == shp
        result = pl.run_pipeline(inputs, rng_seed=7)
        assert result["report"]["heights"].get("globfp", 0) >= 1
        # el reporte de reparto expone la FUENTE de altura del edificio apto:
        # sin altura explícita, queda con la del tile.
        assert result["report"]["allocation"]["height_sources"].get(
            "globfp", 0) >= 1

        # negativo: casilla desmarcada ⇒ sin tile y sin reporte de alturas
        out_neg = tmp_path / "out_neg"
        out_neg.mkdir()
        dialog.useGlobfp.setChecked(False)
        dialog.outWidget.setFilePath(str(out_neg))
        inputs_neg = dialog._build_inputs()
        assert inputs_neg.globfp_shp is None
        result_neg = pl.run_pipeline(inputs_neg, rng_seed=7)
        assert result_neg["report"]["heights"] == {}
        dialog.hide()
    finally:
        QgsProject.instance().removeMapLayer(radios.id())
        QgsProject.instance().removeMapLayer(buildings.id())


# --------------------------------------------------------------------------- GloBFP download (mock urllib)

class _FakeResponse:
    """urlopen de juguete: contexto + read() del ZIP completo."""

    def __init__(self, payload, calls):
        self._payload = payload
        self._calls = calls

    def __enter__(self):
        self._calls.append("open")
        return self

    def __exit__(self, *args):
        return False

    def read(self, size=-1):
        if not self._payload:
            return b""
        data, self._payload = self._payload, None
        return data


def _tile_zip_bytes():
    import io

    import zipfile as zf

    buffer = io.BytesIO()
    with zf.ZipFile(buffer, "w") as archive:
        archive.writestr("tile_373.shp", b"shp")
        # miembro con path traversal: extractall de la stdlib lo neutraliza
        archive.writestr("../evil.shp", b"evil")
    return buffer.getvalue()


def test_globfp_download_task_end_to_end(qgis_app, tmp_path, monkeypatch):
    """Índice (mock) + ZIP (mock) → SHP en subcarpeta, zip borrado, sin fuga."""

    listing = [{"name": "373_-61.25_-33.75_-60.0_-32.5_AR.zip",
                "download_url": "https://ndownloader.figshare.com/files/59226989",
                "size": 1}]

    monkeypatch.setattr(plsrc, "fetch_globfp_index",
                        lambda ids=None, timeout=60.0: listing)
    calls = []

    def fake_urlopen(request, timeout=60):
        return _FakeResponse(_tile_zip_bytes(), calls)

    monkeypatch.setattr(pa, "_open_url", fake_urlopen)
    task = pa.GlobfpDownloadTask(
        (-60.5, -33.7, -60.1, -33.0), str(tmp_path),
        cache_dir=str(tmp_path / "cache"))
    ok = task.run()
    assert ok, task.error_msg
    assert task.grid_id == 373
    # extractall neutraliza ../: AMBOS .shp quedan DENTRO de la subcarpeta
    extract_dir = os.path.join(str(tmp_path), "tile_373")
    assert all(os.path.dirname(p) == extract_dir for p in task.shp_paths)
    assert any(os.path.basename(p) == "tile_373.shp"
               for p in task.shp_paths)
    # el miembro ../evil.shp NO escapó del directorio de extracción
    assert not os.path.exists(os.path.join(str(tmp_path), "evil.shp"))
    # el ZIP se eliminó tras extraer
    assert not os.path.exists(os.path.join(str(tmp_path), "globfp_373.zip"))
    # caché del índice escrito
    assert os.path.isfile(pl.globfp_cache_path(str(tmp_path / "cache")))


def test_globfp_download_task_cancellation(qgis_app, tmp_path, monkeypatch):
    """Cancelación → _cancelled(): sin error crítico, ZIP parcial borrado."""

    listing = [{"name": "373_-61.25_-33.75_-60.0_-32.5_AR.zip",
                "download_url": "https://ndownloader.figshare.com/files/59226989",
                "size": 1}]
    monkeypatch.setattr(plsrc, "fetch_globfp_index",
                        lambda ids=None, timeout=60.0: listing)

    class CancelledResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, size=-1):
            task.task_cancel_hint = True
            return b"PAR"  # parcial: la tarea ve isCanceled() y corta

    def fake_urlopen(request, timeout=60):
        return CancelledResponse()

    monkeypatch.setattr(pa, "_open_url", fake_urlopen)
    task = pa.GlobfpDownloadTask(
        (-60.5, -33.7, -60.1, -33.0), str(tmp_path),
        cache_dir=str(tmp_path / "cache"))

    # isCanceled() responde True desde la primera consulta de descarga
    task.isCanceled = lambda: True
    ok = task.run()
    assert not ok
    assert task.error_msg == "Descarga cancelada."
    assert not os.path.exists(os.path.join(str(tmp_path), "globfp_373.zip"))

def _small_zip(path, names=("a.shp", "b.shp", "c.shp")):
    import zipfile as zf

    with zf.ZipFile(path, "w") as archive:
        for name in names:
            archive.writestr(name, name.encode("utf-8"))
    return str(path)


def test_globfp_unzip_cancelado_a_mitad_limpia_temporal_y_conserva_destino(
        qgis_app, tmp_path):
    zip_path = _small_zip(tmp_path / "tile.zip")
    target = tmp_path / "tile_373"
    target.mkdir()
    (target / "previo.shp").write_bytes(b"previo")
    task = pa.GlobfpDownloadTask(
        (-60.5, -33.7, -60.1, -33.0), str(tmp_path))
    calls = {"n": 0}

    def is_canceled():
        calls["n"] += 1
        return calls["n"] >= 2  # cancela en el segundo miembro

    task.isCanceled = is_canceled
    assert task._unzip(zip_path, str(target)) == []
    assert task.error_msg == "Descarga cancelada."
    assert (target / "previo.shp").read_bytes() == b"previo"
    assert not any(p.name.startswith(".tile_373.")
                   for p in tmp_path.iterdir())


def test_globfp_unzip_swap_reemplaza_carpeta_destino(qgis_app, tmp_path):
    zip_path = _small_zip(tmp_path / "tile.zip", ("nuevo.shp", "nuevo.dbf"))
    target = tmp_path / "tile_373"
    target.mkdir()
    (target / "viejo.shp").write_bytes(b"viejo")
    task = pa.GlobfpDownloadTask(
        (-60.5, -33.7, -60.1, -33.0), str(tmp_path))
    result = task._unzip(zip_path, str(target))
    assert [os.path.basename(p) for p in result] == ["nuevo.shp"]
    assert all(os.path.dirname(p) == str(target) for p in result)
    assert (target / "nuevo.shp").read_bytes() == b"nuevo.shp"
    assert (target / "nuevo.dbf").read_bytes() == b"nuevo.dbf"
    assert not (target / "viejo.shp").exists()
    assert not any(p.name.startswith(".tile_373.")
                   for p in tmp_path.iterdir())


def test_globfp_run_fallo_unzip_conserva_tile_preexistente(
        qgis_app, tmp_path, monkeypatch):
    """Un fallo de `_unzip` no borra el `tile_<id>` que ya existía."""
    import io
    import zipfile as zf

    listing = [{"name": "373_-61.25_-33.75_-60.0_-32.5_AR.zip",
                "download_url": "https://ndownloader.figshare.com/files/59226989",
                "size": 1}]
    monkeypatch.setattr(plsrc, "fetch_globfp_index",
                        lambda ids=None, timeout=60.0: listing)
    buffer = io.BytesIO()
    with zf.ZipFile(buffer, "w") as archive:
        archive.writestr("solo.dbf", b"dbf")  # sin .shp ⇒ _unzip falla
    monkeypatch.setattr(
        pa, "_open_url",
        lambda request, timeout=60: _FakeResponse(buffer.getvalue(), []))

    target = tmp_path / "tile_373"
    target.mkdir()
    (target / "viejo.shp").write_bytes(b"viejo")
    task = pa.GlobfpDownloadTask(
        (-60.5, -33.7, -60.1, -33.0), str(tmp_path),
        cache_dir=str(tmp_path / "cache"))
    ok = task.run()
    assert not ok
    assert "no contiene un .shp" in task.error_msg
    assert (target / "viejo.shp").read_bytes() == b"viejo"
    assert not (tmp_path / "globfp_373.zip").exists()
    assert not any(p.name.startswith(".tile_373.")
                   for p in tmp_path.iterdir())


def test_globfp_unzip_fallo_restauracion_conserva_backup(
        qgis_app, tmp_path, monkeypatch):
    """Si el rename de restauración falla, el backup del tile sobrevive."""
    zip_path = _small_zip(tmp_path / "tile.zip", ("nuevo.shp",))
    target = tmp_path / "tile_373"
    target.mkdir()
    (target / "viejo.shp").write_bytes(b"viejo")
    task = pa.GlobfpDownloadTask(
        (-60.5, -33.7, -60.1, -33.0), str(tmp_path))
    real_replace = os.replace
    target_abs = os.path.abspath(str(target))

    def flaky_replace(src, dst):
        if os.path.abspath(str(dst)) == target_abs:
            raise OSError("replace simulado (swap/restauración)")
        return real_replace(src, dst)

    monkeypatch.setattr(pa.os, "replace", flaky_replace)
    with pytest.raises(OSError, match="replace simulado"):
        task._unzip(zip_path, str(target))
    # restauración por copia: destino con el tile anterior y backup intacto
    assert (target / "viejo.shp").read_bytes() == b"viejo"
    backups = [
        p for p in tmp_path.iterdir()
        if p.name.startswith(".tile_373.") and p.name.endswith(".old")
    ]
    assert len(backups) == 1
    assert (backups[0] / "viejo.shp").read_bytes() == b"viejo"
    # staging temporal eliminado
    assert not any(
        p.name.startswith(".tile_373.") and not p.name.endswith(".old")
        for p in tmp_path.iterdir())


def test_globfp_unzip_cancelado_antes_del_swap_no_lo_comitea(
        qgis_app, tmp_path):
    """Cancelación en la ventana post-extracción/pre-swap: sin swap."""
    zip_path = _small_zip(tmp_path / "tile.zip", ("nuevo.shp",))
    target = tmp_path / "tile_373"
    target.mkdir()
    (target / "viejo.shp").write_bytes(b"viejo")
    task = pa.GlobfpDownloadTask(
        (-60.5, -33.7, -60.1, -33.0), str(tmp_path))
    calls = {"n": 0}

    def is_canceled():
        calls["n"] += 1
        # 1) miembro, 2) post-extracción, 3) pre-swap
        return calls["n"] >= 3

    task.isCanceled = is_canceled
    assert task._unzip(zip_path, str(target)) == []
    assert task.error_msg == "Descarga cancelada."
    assert (target / "viejo.shp").read_bytes() == b"viejo"
    assert not (target / "nuevo.shp").exists()
    assert not any(p.name.startswith(".tile_373.")
                   for p in tmp_path.iterdir())


def test_globfp_download_persists_last_shp_as_dialog_default(
        qgis_app, tmp_path, monkeypatch):
    """Prioridad del default GloBFP: manual guardado > `last_shp` > `last_dir`.

    `_restore_settings` respeta la selección manual persistida
    (`globfp_shp`); sin ella usa el `.shp` concreto del último tile
    descargado (`last_shp`), aunque `last_dir` tenga 2 tiles (ambiguo ⇒
    default "").
    """
    import io
    import zipfile as zf

    listing = [{"name": "373_-61.25_-33.75_-60.0_-32.5_AR.zip",
                "download_url": "https://ndownloader.figshare.com/files/59226989",
                "size": 1}]
    monkeypatch.setattr(plsrc, "fetch_globfp_index",
                        lambda ids=None, timeout=60.0: listing)
    buffer = io.BytesIO()
    with zf.ZipFile(buffer, "w") as archive:
        archive.writestr("tile_373.shp", b"shp")
        archive.writestr("tile_373.dbf", b"dbf")
    payload = buffer.getvalue()
    monkeypatch.setattr(
        pa, "_open_url",
        lambda request, timeout=60: _FakeResponse(payload, []))

    target = tmp_path / "descargas"
    settings = _FakeSettings()
    settings.values[pl.KEY_GLOBFP_LAST_DIR] = str(target)
    settings.values[pl.KEY_GLOBFP_SHP] = str(tmp_path / "viejo.shp")
    task = pa.GlobfpDownloadTask(
        (-60.5, -33.7, -60.1, -33.0), str(target),
        cache_dir=str(tmp_path / "cache"), settings=settings)
    ok = task.run()
    assert ok, task.error_msg
    task.finished(ok)
    last_shp = settings.values[pl.KEY_GLOBFP_LAST_SHP]
    assert last_shp == task.shp_paths[0]
    assert os.path.isfile(last_shp)

    # segundo tile en la misma carpeta: `last_dir` queda ambiguo (default "")
    (target / "tile_999").mkdir()
    (target / "tile_999" / "otro.shp").touch()
    assert pa.default_globfp_shp(settings) == ""

    # selección manual guardada (si EXISTE en disco): pisa al last_shp
    # del último tile; una guardada inexistente cae a `last_shp`
    (tmp_path / "viejo.shp").touch()
    dialog = pa.PopulationDialog(None, None, settings=settings)
    assert dialog.globfpWidget.filePath() == str(tmp_path / "viejo.shp")
    assert dialog.useGlobfp.isChecked()
    dialog.hide()
    # sin selección manual guardada, el default es el .shp concreto del tile
    del settings.values[pl.KEY_GLOBFP_SHP]
    dialog2 = pa.PopulationDialog(None, None, settings=settings)
    assert dialog2.globfpWidget.filePath() == last_shp
    assert dialog2.useGlobfp.isChecked()
    assert dialog2.useGlobfp.isEnabled()
    dialog2.hide()
    # guardada inexistente: no pisa al tile de la última descarga
    settings.values[pl.KEY_GLOBFP_SHP] = str(tmp_path / "borrado" / "t.shp")
    dialog3 = pa.PopulationDialog(None, None, settings=settings)
    assert dialog3.globfpWidget.filePath() == last_shp
    dialog3.hide()


# --------------------------------------------------------------------------- #
# Ola 2: persistencia, UI, atribución y hardening de tareas
# --------------------------------------------------------------------------- #

class _FakeMessageBox:
    """Captura texto/detalle del QMessageBox de `_show_done`."""

    last = None

    def __init__(self, parent=None):
        self.icon = None
        self.title = ""
        self.text = ""
        self.detailed = ""
        self.executed = False
        type(self).last = self

    def setIcon(self, icon):
        self.icon = icon

    def setWindowTitle(self, title):
        self.title = title

    def setText(self, text):
        self.text = text

    def setDetailedText(self, detailed):
        self.detailed = detailed

    def exec(self):
        self.executed = True
        return 0


def _pipeline_result(tmp_path, **overrides):
    """Resultado real de `run_pipeline` con una radio y un edificio."""
    inputs = pl.PopulationInputs(
        radios=({"zone_id": "R1", "population": 10,
                 "wkt": "POLYGON((0 0, 500 0, 500 500, 0 500, 0 0))"},),
        buildings=({"bid": "b1",
                    "wkt": "POLYGON((10 10, 22 10, 22 22, 10 22, 10 10))",
                    "height_m": 9.0, "source": "overture"},),
        crs="EPSG:32719", out_dir=str(tmp_path), crs_confirmed=True)
    result = pl.run_pipeline(inputs, rng_seed=None)
    report = result["report"]
    for key, value in overrides.items():
        if key == "heights":
            report["heights"] = dict(value)
        elif key == "warnings":
            report["warnings"] = list(value)
        else:
            report[key] = value
    return result


def test_show_done_report_sections_attribution_and_message(
        qgis_app, tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    result = _pipeline_result(
        out, heights={"globfp": 2, "overture": 1},
        warnings=["aviso uno", "aviso dos"])
    dialog = pa.PopulationDialog(None, None, settings=_FakeSettings())
    monkeypatch.setattr(pa, "QMessageBox", _FakeMessageBox)
    dialog._show_done(result)
    box = _FakeMessageBox.last
    assert box is not None and box.executed
    report_text = (out / "population_report.txt").read_text(
        encoding="utf-8")
    for expected in (
            "Alturas:", "globfp: 2", "Atractores:",
            "no aptos:", "descartados fuera de radios:",
            "Filas OD:", "Planes y modos:", "home=", "work=",
            "education=", "walk=", "car=",
            "CC BY 4.0 (3D-GloBFP)", "Overture (ODbL)",
            "Avisos: 2", "- aviso uno", "- aviso dos"):
        assert expected in report_text, expected
    assert "Avisos: 2" in box.text
    assert "ver population_report.txt" in box.text
    assert "CC BY 4.0 (3D-GloBFP)" in box.detailed
    dialog.hide()


def test_show_done_falls_back_to_xml_for_plan_and_mode_counts(
        qgis_app, tmp_path, monkeypatch):
    import gzip

    out = tmp_path / "out_xml"
    out.mkdir()
    pop = out / "population.xml.gz"
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<population>\n'
        '  <person id="p1"><plan selected="yes">'
        '<activity type="home" x="0" y="0" end_time="08:00:00"/>'
        '<leg mode="walk"/>'
        '<activity type="work" x="1" y="1" end_time="16:00:00"/>'
        '<leg mode="walk"/>'
        '<activity type="home" x="0" y="0"/>'
        '</plan></person>\n'
        '</population>\n')
    with gzip.open(pop, "wt", encoding="utf-8") as fh:
        fh.write(xml)
    result = {
        "population_path": str(pop),
        "report": {
            "counts": {"radios": 1, "buildings_apt": 1, "households": 1,
                       "persons": 1, "plans": 1, "od_rows": 0},
            "allocation": {"buildings_not_apt": 0,
                           "buildings_discarded": 0},
            "heights": {},
            "warnings": [],
        },
    }
    dialog = pa.PopulationDialog(None, None, settings=_FakeSettings())
    monkeypatch.setattr(pa, "QMessageBox", _FakeMessageBox)
    dialog._show_done(result)
    report_text = (out / "population_report.txt").read_text(
        encoding="utf-8")
    assert "- planes: 1" in report_text
    assert "home=2, work=1, education=0" in report_text
    assert "walk=2, car=0" in report_text
    assert "CC BY 4.0 (3D-GloBFP)" not in report_text
    assert "Overture (ODbL)" not in report_text
    assert "Avisos: 0" in _FakeMessageBox.last.text
    dialog.hide()


def test_show_done_omits_report_reference_when_write_fails(
        qgis_app, tmp_path, monkeypatch):
    missing_dir = tmp_path / "no_existe"
    result = {
        "population_path": str(missing_dir / "population.xml.gz"),
        "report": {
            "counts": {"radios": 1, "buildings_apt": 1, "households": 1,
                       "persons": 1, "plans": 1, "od_rows": 0},
            "allocation": {"buildings_not_apt": 0,
                           "buildings_discarded": 0},
            "warnings": ["un aviso"],
        },
    }
    dialog = pa.PopulationDialog(None, None, settings=_FakeSettings())
    monkeypatch.setattr(pa, "QMessageBox", _FakeMessageBox)
    dialog._show_done(result)
    box = _FakeMessageBox.last
    assert "Avisos: 1" in box.text
    assert "ver population_report.txt" not in box.text
    assert not (missing_dir / "population_report.txt").exists()
    dialog.hide()


def test_extract_buildings_source_field_controls_overture_attribution(
        qgis_app, tmp_path, monkeypatch):
    """Sólo `source="overture"` en la capa habilita la atribución ODbL."""
    QgsProject.instance().setCrs(
        QgsCoordinateReferenceSystem("EPSG:32719"))
    bld_overture = _layer_with_fields("bld_overture", [
        ("source", QVariant.String)])
    _add_poly(bld_overture, 10.0, 10.0, ["overture"], width=12, height=12)
    bld_other = _layer_with_fields("bld_other", [
        ("source", QVariant.String)])
    _add_poly(bld_other, 10.0, 10.0, ["osm"], width=12, height=12)
    bld_none = _layer_with_fields("bld_none", [
        ("altura", QVariant.Double)])
    _add_poly(bld_none, 10.0, 10.0, [9.0], width=12, height=12)

    rows_over, _ = pa.extract_buildings(
        bld_overture, height_field="", floors_field="")
    rows_other, _ = pa.extract_buildings(
        bld_other, height_field="", floors_field="")
    rows_none, _ = pa.extract_buildings(
        bld_none, height_field="", floors_field="")
    assert rows_over[0]["source"] == "overture"
    assert rows_other[0]["source"] == "user"
    assert rows_none[0]["source"] == "user"

    radio = {
        "zone_id": "R1", "population": 10,
        "wkt": "POLYGON((0 0, 500 0, 500 500, 0 500, 0 0))",
    }

    def run_with(rows, out):
        inputs = pl.PopulationInputs(
            radios=(radio,), buildings=tuple(rows), crs="EPSG:32719",
            out_dir=str(out), crs_confirmed=True)
        return pl.run_pipeline(inputs, rng_seed=None)

    dialog = pa.PopulationDialog(None, None, settings=_FakeSettings())
    monkeypatch.setattr(pa, "QMessageBox", _FakeMessageBox)
    out_over = tmp_path / "out_over"
    out_over.mkdir()
    dialog._show_done(run_with(rows_over, out_over))
    text_over = (out_over / "population_report.txt").read_text(
        encoding="utf-8")
    assert "Overture (ODbL)" in text_over

    out_none = tmp_path / "out_none"
    out_none.mkdir()
    result_none = run_with(rows_none, out_none)
    result_none["report"]["heights"] = {"globfp": 1}
    dialog._show_done(result_none)
    text_none = (out_none / "population_report.txt").read_text(
        encoding="utf-8")
    assert "Overture (ODbL)" not in text_none
    assert "CC BY 4.0 (3D-GloBFP)" in text_none
    dialog.hide()


def test_qt_compat_standard_helpers_are_public_single_source(qgis_app):
    from qgis2matsim import eqasim_actions as ea
    from qgis2matsim import qt_compat

    assert qt_compat._standard_icon is qt_compat.standard_icon
    assert qt_compat._standard_button is qt_compat.standard_button
    assert pa.standard_icon is qt_compat.standard_icon
    assert pa.standard_button is qt_compat.standard_button
    assert ea.standard_button is qt_compat.standard_button
    assert ea._standard_button is qt_compat.standard_button
    assert qt_compat.standard_icon("Information")
    assert qt_compat.standard_button("Yes") != qt_compat.standard_button("No")


def test_attractors_layer_change_guard_ignores_duplicate_signal(qgis_app):
    layer = _layer_with_fields("atr_guard", [
        ("cat", QVariant.String), ("cap", QVariant.Double)])
    QgsProject.instance().addMapLayer(layer)
    dialog = pa.PopulationDialog(None, None, settings=_FakeSettings())
    try:
        idx = dialog.attractorsCombo.findText(layer.name())
        assert idx >= 0
        dialog.attractorsCombo.setCurrentIndex(idx)
        assert dialog._last_attractors_layer is layer
        dialog.attractorCategoryField.setField("cap")
        # segundo disparo para la MISMA capa: no re-ancla ni pisa el campo
        dialog._on_attractors_layer_changed(layer)
        assert dialog.attractorCategoryField.currentField() == "cap"
    finally:
        dialog.hide()
        QgsProject.instance().removeMapLayer(layer.id())


def test_globfp_dialog_headless_submit_runs_callbacks(
        qgis_app, tmp_path, monkeypatch):
    class _FakeTask:
        fallo = False

        def __init__(self, *args, **kwargs):
            self.shp_paths = [str(tmp_path / "tile.shp")]
            self.finished_with = None

        def run(self):
            return not type(self).fallo

        def finished(self, result):
            self.finished_with = result

    monkeypatch.setattr(pa, "GlobfpDownloadTask", _FakeTask)
    dialog = pa.GlobfpDialog(None, None, settings=_FakeSettings())
    calls = []
    dialog._on_done = lambda: calls.append("done")
    dialog._on_fail = lambda: calls.append("fail")
    dialog.dirWidget.setFilePath(str(tmp_path))
    dialog._submit((-60.5, -33.7, -60.1, -33.0))
    assert calls == ["done"]
    dialog.task = None
    _FakeTask.fallo = True
    dialog._submit((-60.5, -33.7, -60.1, -33.0))
    assert calls == ["done", "fail"]
    dialog.hide()


def test_globfp_dialog_done_message_points_to_dialog_field(
        qgis_app, tmp_path, monkeypatch):
    dialog = pa.GlobfpDialog(None, None, settings=_FakeSettings())

    class _FakeTask:
        shp_paths = [str(tmp_path / "tile.shp")]

    dialog.task = _FakeTask()
    shown = []
    monkeypatch.setattr(
        pa.QMessageBox, "information",
        staticmethod(lambda parent, title, text: shown.append(text)))
    dialog._on_done()
    assert shown
    assert "Alturas 3D-GloBFP (.shp, opcional)" in shown[0]
    dialog.hide()


def test_population_dialog_button_text_and_fast_field_validation(
        qgis_app, tmp_path, monkeypatch):
    QgsProject.instance().setCrs(QgsCoordinateReferenceSystem("EPSG:32719"))
    radios = _layer_with_fields("radios_fast", [
        ("id", QVariant.String), ("pob", QVariant.Int)])
    _add_poly(radios, 0.0, 0.0, ["R1", 10])
    buildings = _layer_with_fields("buildings_fast", [
        ("bid", QVariant.String)])
    _add_poly(buildings, 10.0, 10.0, ["B1"])
    QgsProject.instance().addMapLayer(radios)
    QgsProject.instance().addMapLayer(buildings)
    called = []

    def fake_extract_radios(*args, **kwargs):
        called.append(True)
        return [], {}, []

    monkeypatch.setattr(pa, "extract_radios", fake_extract_radios)
    dialog = pa.PopulationDialog(None, None, settings=_FakeSettings())
    try:
        assert dialog.okButton.text() == "Generar población"
        dialog.radiosCombo.setLayer(radios)
        dialog.buildingsCombo.setLayer(buildings)
        dialog.crsConfirm.setChecked(True)
        dialog.outWidget.setFilePath(str(tmp_path))
        dialog.zoneField.setField("")
        dialog.populationField.setField("pob")
        with pytest.raises(pl.PopulationError, match="zone id"):
            dialog._build_inputs()
        assert called == []
        dialog.zoneField.setField("id")
        dialog.populationField.setField("")
        with pytest.raises(pl.PopulationError, match="población"):
            dialog._build_inputs()
        assert called == []
        dialog.hide()
    finally:
        QgsProject.instance().removeMapLayer(radios.id())
        QgsProject.instance().removeMapLayer(buildings.id())


def test_callback_task_detach_skips_callbacks(qgis_app):
    from qgis2matsim.plugin_tasks import _CallbackTask

    done, failed = [], []
    task = _CallbackTask("prueba", lambda: 42,
                         done.append, failed.append)
    task.detach()
    assert task.run() is True
    task.finished(True)
    assert done == [] and failed == []


def test_population_dialog_shutdown_uses_public_detach_and_cancel(qgis_app):
    class _FakeTask:
        detach_called = False
        cancel_called = False

        def detach(self):
            self.detach_called = True

        def cancel(self):
            self.cancel_called = True

    dialog = pa.PopulationDialog(None, None, settings=_FakeSettings())
    fake = _FakeTask()
    dialog.task = fake
    dialog.shutdown()
    assert fake.detach_called and fake.cancel_called
    assert dialog.task is None
    dialog.hide()


def test_globfp_run_logs_outside_worker(qgis_app, tmp_path, monkeypatch):
    logs = []
    monkeypatch.setattr(
        pa.QgsMessageLog, "logMessage",
        staticmethod(lambda *args, **kwargs: logs.append(args)))

    def boom(*_args, **_kwargs):
        raise RuntimeError("red caída")

    monkeypatch.setattr(pa, "cached_globfp_index", boom)
    task = pa.GlobfpDownloadTask(
        (-60.5, -33.7, -60.1, -33.0), str(tmp_path))
    assert task.run() is False
    assert logs == []  # worker sin QgsMessageLog
    assert "red caída" in task.error_msg
    task.finished(False)
    assert logs and "falló" in logs[0][0]


def test_globfp_rejects_bad_url_before_network_and_cached_local(
        qgis_app, tmp_path, monkeypatch):
    import json

    opened = []
    monkeypatch.setattr(
        pa, "_open_url",
        lambda *args, **kwargs: opened.append(args) or (_ for _ in ()).throw(
            AssertionError("no debió abrir la URL")))
    task = pa.GlobfpDownloadTask(
        (-60.5, -33.7, -60.1, -33.0), str(tmp_path))
    with pytest.raises(pl.PopulationError, match="URL de descarga"):
        task._download(
            "http://ndownloader.figshare.com/files/1",
            str(tmp_path / "tile.zip"))
    assert opened == []
    # caché local manipulada: se valida antes de consultar la red
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    (cache_dir / "globfp_index.json").write_text(json.dumps([{
        "name": "373_-61.25_-33.75_-60.0_-32.5_AR.zip",
        "download_url": "https://evil.example/files/1", "size": 1,
    }]), encoding="utf-8")

    def must_not_fetch(*_args, **_kwargs):
        raise AssertionError("no debió consultar la red")

    monkeypatch.setattr(plsrc, "fetch_globfp_index", must_not_fetch)
    task2 = pa.GlobfpDownloadTask(
        (-60.5, -33.7, -60.1, -33.0), str(tmp_path / "out"),
        cache_dir=str(cache_dir))
    assert task2.run() is False
    assert "host no permitido" in task2.error_msg or \
        "URL de descarga" in task2.error_msg
    assert opened == []


def test_globfp_download_validates_size_with_tolerance(
        qgis_app, tmp_path, monkeypatch):
    import io
    import zipfile as zf

    buffer = io.BytesIO()
    with zf.ZipFile(buffer, "w") as archive:
        archive.writestr("tile_373.shp", b"shp")
    payload = buffer.getvalue()
    listing = [{"name": "373_-61.25_-33.75_-60.0_-32.5_AR.zip",
                "download_url": "https://ndownloader.figshare.com/files/1",
                "size": len(payload) + 50_000}]
    monkeypatch.setattr(plsrc, "fetch_globfp_index",
                        lambda ids=None, timeout=60.0: listing)
    monkeypatch.setattr(
        pa, "_open_url",
        lambda request, timeout=60: _FakeResponse(payload, []))
    target = tmp_path / "download"
    task = pa.GlobfpDownloadTask(
        (-60.5, -33.7, -60.1, -33.0), str(target),
        cache_dir=str(tmp_path / "cache1"))
    assert task.run() is False
    assert "tamaño" in task.error_msg and "bytes" in task.error_msg
    assert not (target / "globfp_373.zip").exists()

    listing[0]["size"] = len(payload) + 500  # dentro de la tolerancia (1 KiB)
    target2 = tmp_path / "download2"
    task2 = pa.GlobfpDownloadTask(
        (-60.5, -33.7, -60.1, -33.0), str(target2),
        cache_dir=str(tmp_path / "cache2"))
    ok = task2.run()
    assert ok, task2.error_msg
    assert task2.shp_paths


def test_globfp_unzip_limits_and_extension_filter(
        qgis_app, tmp_path, monkeypatch):
    zip_path = _small_zip(tmp_path / "tile.zip",
                          ("a.shp", "a.dbf", "a.shx", "a.prj", "a.cpg",
                           "README.txt", "payload.exe"))
    task = pa.GlobfpDownloadTask(
        (-60.5, -33.7, -60.1, -33.0), str(tmp_path))
    target = tmp_path / "tile_373"
    result = task._unzip(zip_path, str(target))
    assert [os.path.basename(p) for p in result] == ["a.shp"]
    assert sorted(p.name for p in target.iterdir()) == [
        "a.cpg", "a.dbf", "a.prj", "a.shp", "a.shx"]
    assert not (target / "README.txt").exists()
    assert not (target / "payload.exe").exists()

    # demasiados miembros → error de zip bomb
    monkeypatch.setattr(pa, "GLOBFP_ZIP_MAX_FILES", 2)
    with pytest.raises(pl.PopulationError, match="miembros"):
        task._unzip(zip_path, str(tmp_path / "tile_otro"))
    monkeypatch.setattr(pa, "GLOBFP_ZIP_MAX_FILES", 500)
    # tamaño descomprimido excesivo → error de zip bomb
    monkeypatch.setattr(pa, "GLOBFP_ZIP_MAX_TOTAL_UNCOMPRESSED_BYTES", 3)
    with pytest.raises(pl.PopulationError, match="descomprimido"):
        task._unzip(zip_path, str(tmp_path / "tile_otro2"))
    monkeypatch.setattr(
        pa, "GLOBFP_ZIP_MAX_TOTAL_UNCOMPRESSED_BYTES",
        2 * 1024 * 1024 * 1024)
    # sin .shp (solo extensiones ignoradas) → error accionable existente
    no_shp = _small_zip(tmp_path / "nosshp.zip",
                        ("README.txt", "payload.exe"))
    with pytest.raises(pl.PopulationError, match="no contiene un .shp"):
        task._unzip(no_shp, str(tmp_path / "tile_sin_shp"))


def test_globfp_unzip_streaming_rejects_falsified_file_size(
        qgis_app, tmp_path, monkeypatch):
    """Un ZIP cuyo header miente sobre ``file_size`` no engaña al tope: el
    límite se aplica sobre los bytes REALES escritos en streaming.

    Antes del fix el chequeo usaba SOLO los metadatos del header: con el
    header falsificado (file_size=1) el ZIP de 1000 bytes pasaba la
    validación y se extraía completo. Ahora `_unzip` aborta con
    `PopulationError`.
    """
    import copy
    import io
    import zipfile as zf

    buffer = io.BytesIO()
    with zf.ZipFile(buffer, "w") as archive:
        archive.writestr("tile_373.shp", b"x" * 1000)
    payload = buffer.getvalue()

    class _LyingZipFile(zf.ZipFile):
        """Header falsificado: ``infolist`` declara 1 byte por miembro (el
        chequeo por metadatos pasa), pero ``open`` lee el flujo REAL."""

        def infolist(self):
            out = []
            for zi in super().infolist():
                lying = copy.copy(zi)
                lying.file_size = 1
                out.append(lying)
            return out

        def open(self, name, mode="r", pwd=None, force_zip64=False):
            if isinstance(name, zf.ZipInfo):
                # resuelve el info HONESTO (CRC y largo reales) para leer
                name = self.getinfo(name.filename)
            return super().open(name, mode, pwd=pwd, force_zip64=force_zip64)

    monkeypatch.setattr(pa.zipfile, "ZipFile", _LyingZipFile)
    monkeypatch.setattr(pa, "GLOBFP_ZIP_MAX_TOTAL_UNCOMPRESSED_BYTES", 10)
    zip_path = tmp_path / "lying.zip"
    zip_path.write_bytes(payload)
    task = pa.GlobfpDownloadTask(
        (-60.5, -33.7, -60.1, -33.0), str(tmp_path))
    with pytest.raises(pl.PopulationError, match="REALES"):
        task._unzip(str(zip_path), str(tmp_path / "tile_373"))
    # sin staging residual ni archivo parcial
    assert not (tmp_path / "tile_373").exists()
    assert not any(p.name.startswith(".tile_373.")
                   for p in tmp_path.iterdir())


def test_globfp_unzip_streaming_limit_is_linear_not_quadratic(
        qgis_app, tmp_path, monkeypatch):
    """El tope streaming acumula bytes REALES una vez por chunk (no el
    acumulado del miembro en cada chunk: eso abortaba un tile real tras
    ~64 MiB con tope 2 GiB). Fixture: 3 chunks de 2 bytes (total 6) con
    tope 7 — post-fix pasa (6 < 7); pre-fix el conteo cuadrático daba
    2+4+6=12 > 7 y abortaba. FALLO PRE-FIX verificado en el diseño."""
    import copy
    import io
    import zipfile as zf

    buffer = io.BytesIO()
    with zf.ZipFile(buffer, "w") as archive:
        archive.writestr("tile_373.shp", b"x" * 6)
    zip_path = tmp_path / "tile_lin.zip"
    zip_path.write_bytes(buffer.getvalue())
    monkeypatch.setattr(pa, "GLOBFP_UNZIP_CHUNK_BYTES", 2)
    monkeypatch.setattr(pa, "GLOBFP_ZIP_MAX_TOTAL_UNCOMPRESSED_BYTES", 7)
    task = pa.GlobfpDownloadTask(
        (-60.5, -33.7, -60.1, -33.0), str(tmp_path))
    result = task._unzip(str(zip_path), str(tmp_path / "tile_373"))
    assert [os.path.basename(p) for p in result] == ["tile_373.shp"]
    assert (tmp_path / "tile_373" / "tile_373.shp").read_bytes() == b"x" * 6
    # el tope sigue aplicando: header falsificado (1 byte) para que el
    # chequeo por metadatos pase y el corte venga del STREAMING real
    class _LyingZipFile(zf.ZipFile):
        def infolist(self):
            out = []
            for zi in super().infolist():
                lying = copy.copy(zi)
                lying.file_size = 1
                out.append(lying)
            return out

        def open(self, name, mode="r", pwd=None, force_zip64=False):
            if isinstance(name, zf.ZipInfo):
                name = self.getinfo(name.filename)
            return super().open(name, mode, pwd=pwd, force_zip64=force_zip64)

    monkeypatch.setattr(pa.zipfile, "ZipFile", _LyingZipFile)
    monkeypatch.setattr(pa, "GLOBFP_ZIP_MAX_TOTAL_UNCOMPRESSED_BYTES", 5)
    task2 = pa.GlobfpDownloadTask(
        (-60.5, -33.7, -60.1, -33.0), str(tmp_path))
    with pytest.raises(pl.PopulationError, match="REALES"):
        task2._unzip(str(zip_path), str(tmp_path / "tile_otro"))


def test_globfp_unzip_flattens_shp_in_subfolder(
        qgis_app, tmp_path, monkeypatch):
    """Un tile empaquetado como ``tile_373/*.shp`` NO rompe la extracción:
    los miembros se aplanan a la raíz del staging conservando sidecars."""
    import io
    import zipfile as zf

    buffer = io.BytesIO()
    with zf.ZipFile(buffer, "w") as archive:
        archive.writestr("tile_373/tile.shp", b"shp")
        archive.writestr("tile_373/tile.dbf", b"dbf")
        archive.writestr("tile_373/tile.shx", b"shx")
        archive.writestr("tile_373/tile.prj", b"prj")
        archive.writestr("tile_373/tile.cpg", b"cpg")
    zip_path = tmp_path / "tile_sub.zip"
    zip_path.write_bytes(buffer.getvalue())
    task = pa.GlobfpDownloadTask(
        (-60.5, -33.7, -60.1, -33.0), str(tmp_path))
    target = tmp_path / "tile_373"
    result = task._unzip(str(zip_path), str(target))
    assert [os.path.basename(p) for p in result] == ["tile.shp"]
    assert sorted(p.name for p in target.iterdir()) == [
        "tile.cpg", "tile.dbf", "tile.prj", "tile.shp", "tile.shx"]
    assert not (target / "tile_373").is_dir()


def test_fetch_globfp_index_rejects_insecure_redirect(qgis_app, monkeypatch):
    """`fetch_globfp_index` usa el MISMO opener endurecido que el ZIP: un
    302 a ``http://`` (degradación) o a un host fuera de la allowlist ⇒
    `PopulationError` (pre-fix usaba `urllib.request.urlopen`, que sigue
    la cadena sin validar los saltos)."""
    real_handler = pl._GlobfpRedirectHandler()

    def fake_open(request, timeout=60.0):
        return real_handler.redirect_request(
            request, None, 302, "Found", {},
            "http://evil-redirect.example/index.json")

    monkeypatch.setattr(plsrc, "_open_url", fake_open)
    with pytest.raises(pl.PopulationError, match="no segura"):
        pl.fetch_globfp_index((12345,), timeout=1.0)


def test_globfp_redirect_url_validation_allows_figshare_s3_only():
    """Allowlist de redirecciones verificada en vivo: el 302 de
    ndownloader.figshare.com apunta a un S3 de figshare
    (``s3-eu-west-1.amazonaws.com``). https a figshare o ``*.amazonaws.com``
    pasa; ``http://`` (degradación) y cualquier otro host se rechazan."""
    ok = pl.validate_globfp_redirect_url(
        "https://s3-eu-west-1.amazonaws.com/"
        "figshare-production-eu/49784802/tile.zip"
        "?X-Amz-Algorithm=AWS4-HMAC-SHA256")
    assert ok.endswith("X-Amz-Algorithm=AWS4-HMAC-SHA256")
    ok2 = pl.validate_globfp_redirect_url(
        "https://ndownloader.figshare.com/files/59226989")
    assert ok2.endswith("files/59226989")
    with pytest.raises(pl.PopulationError, match="no segura"):
        pl.validate_globfp_redirect_url(
            "http://s3-eu-west-1.amazonaws.com/figshare/tile.zip")
    with pytest.raises(pl.PopulationError, match="host no permitido"):
        pl.validate_globfp_redirect_url(
            "https://evil.example/files/1")
    # loopback/privados: fuera de la allowlist
    for url in ("http://127.0.0.1/x", "http://localhost/x",
                "http://10.0.0.1/x", "https://127.0.0.1/x"):
        with pytest.raises(pl.PopulationError):
            pl.validate_globfp_redirect_url(url)


def test_globfp_redirect_handler_blocks_each_hop(qgis_app):
    """El handler valida CADA salto: degradación a http:// o host fuera de
    la allowlist ⇒ `PopulationError` (antes del fix el handler default de
    `urllib` seguía saltos https→http sin examen)."""
    import urllib.request as ur

    handler = pl._GlobfpRedirectHandler()
    req = ur.Request("https://ndownloader.figshare.com/files/1")
    with pytest.raises(pl.PopulationError, match="no segura"):
        handler.redirect_request(
            req, None, 302, "Found", {}, "http://127.0.0.1/evil")
    with pytest.raises(pl.PopulationError, match="host no permitido"):
        handler.redirect_request(
            req, None, 302, "Found", {}, "https://evil.example/files/1")
    followed = handler.redirect_request(
        req, None, 302, "Found", {},
        "https://s3-eu-west-1.amazonaws.com/figshare/tile.zip")
    assert followed.full_url == \
        "https://s3-eu-west-1.amazonaws.com/figshare/tile.zip"


def test_extract_buildings_source_field_is_case_insensitive(qgis_app):
    """El campo de fuente se reconoce en cualquier caso: ``SOURCE`` y
    ``Source`` habilitan la atribución Overture igual que ``source``."""
    from qgis.PyQt.QtCore import QVariant

    for name in ("SOURCE", "Source"):
        layer = _layer_with_fields(f"bld_{name}", [(name, QVariant.String)])
        _add_poly(layer, 10.0, 10.0, ["overture"], width=12, height=12)
        rows, _ = pa.extract_buildings(
            layer, height_field="", floors_field="")
        assert rows[0]["source"] == "overture", name


def test_counts_summary_appends_other_activities_and_modes_with_count():
    """Además de home/work/education y walk/car, el reporte lista
    dinámicamente cualquier otra actividad/modo con conteo > 0."""
    line = pa._counts_summary(
        {"home": 4, "work": 1, "education": 1, "leisure": 2},
        "home", "work", "education")
    assert line == "home=4, work=1, education=1, leisure=2"
    modes = pa._counts_summary(
        {"walk": 2, "car": 1, "pt": 3}, "walk", "car")
    assert modes == "walk=2, car=1, pt=3"
    # claves con conteo 0 no aparecen como extras
    assert pa._counts_summary(
        {"home": 1, "other": 0}, "home") == "home=1"


def test_show_done_report_lists_extra_activities_and_modes(
        qgis_app, tmp_path, monkeypatch):
    """`_show_done` imprime actividades/modos adicionales (conteo > 0) en
    el reporte, sin listas fijas hardcodeadas."""
    dialog = pa.PopulationDialog(None, None, settings=_FakeSettings())
    monkeypatch.setattr(pa, "QMessageBox", _FakeMessageBox)
    out = tmp_path / "out_extra"
    out.mkdir()
    result = {
        "population_path": str(out / "population.xml.gz"),
        "report": {
            "counts": {"plans": 3},
            "allocation": {},
            "heights": {},
            "plan_summary": {
                "plans": 3,
                "activities": {"home": 4, "work": 1, "leisure": 2},
                "modes": {"car": 1, "walk": 2, "pt": 3},
            },
        },
    }
    dialog._show_done(result)
    text = (out / "population_report.txt").read_text(encoding="utf-8")
    assert "home=4, work=1, education=0" in text
    assert "leisure=2" in text
    assert "walk=2, car=1, pt=3" in text
    dialog.hide()


def _done_result(tmp_path, subdir="out_done"):
    """Resultado dict liviano (sin correr el pipeline) para `done()`."""
    out = tmp_path / subdir
    out.mkdir()
    return {
        "population_path": str(out / "population.xml.gz"),
        "report": {
            "counts": {"plans": 1, "radios": 1, "buildings_apt": 1,
                       "households": 1, "persons": 1, "od_rows": 0},
            "allocation": {},
            "warnings": ["un aviso"],
        },
    }


def test_done_writes_report_even_when_dialog_closed(
        qgis_app, tmp_path, monkeypatch):
    """Regresión: `done()` escribe population_report.txt aunque el diálogo
    ya esté cerrado (carrera de cierre sobre el callback); en ese caso NO
    se crea ningún QMessageBox."""
    result = _done_result(tmp_path)
    dialog = pa.PopulationDialog(None, None, settings=_FakeSettings())
    _FakeMessageBox.last = None
    monkeypatch.setattr(pa, "QMessageBox", _FakeMessageBox)
    dialog._closed = True
    dialog.done(result)
    out = Path(result["population_path"]).parent
    assert (out / "population_report.txt").exists()
    assert _FakeMessageBox.last is None


def test_done_logs_failed_report_write(qgis_app, tmp_path, monkeypatch):
    """Regresión: el OSError al escribir el reporte se reporta en el log de
    QGIS (no se traga en silencio) y el resumen igual se muestra, sin
    referenciar el reporte que no existe."""
    bloqueo = tmp_path / "no_carpeta"
    bloqueo.write_text("un archivo donde iría la carpeta", encoding="utf-8")
    result = _done_result(tmp_path)
    result["population_path"] = str(
        bloqueo / "population.xml.gz")
    log = []
    monkeypatch.setattr(pa.QgsMessageLog, "logMessage",
                        lambda msg, tag, level: log.append(msg))
    dialog = pa.PopulationDialog(None, None, settings=_FakeSettings())
    monkeypatch.setattr(pa, "QMessageBox", _FakeMessageBox)
    dialog.done(result)
    assert len(log) == 1 and "population_report.txt" in log[0]
    box = _FakeMessageBox.last
    assert box is not None and box.executed
    assert "Avisos: 1" in box.text
    assert "ver population_report.txt" not in box.text
    dialog.hide()


def test_population_dialog_intro_label(qgis_app):
    """El diálogo declara de entrada qué produce y que NO auto-importa."""
    dialog = pa.PopulationDialog(None, None, settings=_FakeSettings())
    intro = dialog.findChild(pa.QLabel, "populationIntroLabel")
    assert intro is not None
    texto = intro.text()
    assert "population.xml.gz" in texto
    assert "Importar MATSim" in texto
    dialog.hide()


def test_population_action_title():
    """El título del menú distingue el flujo propio del lanzador Eqasim."""

    class Plugin:
        def _open_population_generate(self, _checked=False):
            pass

        def _open_globfp_download(self, _checked=False):
            pass

    specs = pa.action_specs(Plugin())
    assert specs[0]["title"] == "Generar población (flujo propio)…"
    assert specs[0]["object_name"] == "qgis2matsimPopulationGenerate"
    assert pa.ACTION_TITLE == "Generar población (flujo propio)…"
