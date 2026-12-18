"""Hito H5: acciones GUI de población (requiere PyQGIS).

Se prueban las partes GUI verificables headless: extracción de capas a datos
planos (con reproyección), guardado de ajustes y el diálogo de validación.
El worker puro ya se prueba en `tests/test_population_logic.py` sin QGIS.
"""

import os

import pytest

pytest.importorskip("qgis.core", reason="requiere PyQGIS instalado")

from qgis.core import (QgsCoordinateReferenceSystem, QgsFeature,
                       QgsField, QgsGeometry, QgsPointXY, QgsProject,
                       QgsVectorLayer)
from qgis.PyQt.QtCore import QVariant

from qgis2matsim import population_actions as pa
from qgis2matsim import population_logic as pl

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
        dialog.globfpWidget.setFilePath(str(tmp_path / "tile.shp"))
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
    import urllib.request

    listing = [{"name": "373_-61.25_-33.75_-60.0_-32.5_AR.zip",
                "download_url": "https://ndownloader.figshare.com/files/59226989",
                "size": 1}]

    monkeypatch.setattr(pl, "fetch_globfp_index",
                        lambda ids=None, timeout=60.0: listing)
    calls = []

    def fake_urlopen(request, timeout=60):
        return _FakeResponse(_tile_zip_bytes(), calls)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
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
    import urllib.request

    listing = [{"name": "373_-61.25_-33.75_-60.0_-32.5_AR.zip",
                "download_url": "https://ndownloader.figshare.com/files/59226989",
                "size": 1}]
    monkeypatch.setattr(pl, "fetch_globfp_index",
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

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    task = pa.GlobfpDownloadTask(
        (-60.5, -33.7, -60.1, -33.0), str(tmp_path),
        cache_dir=str(tmp_path / "cache"))

    # isCanceled() responde True desde la primera consulta de descarga
    task.isCanceled = lambda: True
    ok = task.run()
    assert not ok
    assert task.error_msg == "Descarga cancelada."
    assert not os.path.exists(os.path.join(str(tmp_path), "globfp_373.zip"))

def test_globfp_download_persists_last_shp_as_dialog_default(
        qgis_app, tmp_path, monkeypatch):
    """El .shp concreto descargado (`last_shp`) es el default del diálogo.

    Aunque `last_dir` tenga 2 tiles (su resolución es ambigua ⇒ default "")
    y haya un `globfp_shp` viejo guardado, `_restore_settings` usa
    `last_shp`, lo pre-marca y la casilla queda habilitada.
    """
    import io
    import urllib.request
    import zipfile as zf

    listing = [{"name": "373_-61.25_-33.75_-60.0_-32.5_AR.zip",
                "download_url": "https://ndownloader.figshare.com/files/59226989",
                "size": 1}]
    monkeypatch.setattr(pl, "fetch_globfp_index",
                        lambda ids=None, timeout=60.0: listing)
    buffer = io.BytesIO()
    with zf.ZipFile(buffer, "w") as archive:
        archive.writestr("tile_373.shp", b"shp")
        archive.writestr("tile_373.dbf", b"dbf")
    payload = buffer.getvalue()
    monkeypatch.setattr(
        urllib.request, "urlopen",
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

    dialog = pa.PopulationDialog(None, None, settings=settings)
    assert dialog.globfpWidget.filePath() == last_shp
    assert dialog.useGlobfp.isChecked()
    assert dialog.useGlobfp.isEnabled()
    dialog.hide()
